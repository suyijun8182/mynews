"""定时任务：快讯、早报 / 午间报 / 晚报按网页上设的时间推送，每天清理过期数据，数据库断开时自动重连。"""
import threading
import time
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import select

from app import database, digest, flash, prefs
from app.config import get_settings
from app.models import Issue

CATCH_UP = 3600   # 服务在推送时间停着：这么多秒内起来还会补发
RETRY_AFTER = 300   # 生成失败（如 FreshRSS 还没启动好）：隔几秒再试，直到超过 CATCH_UP
_sched: BackgroundScheduler | None = None
_run_lock = threading.Lock()   # 早晚报、立即推送不同时跑：都要改 first_issue，同时跑会把同一篇推两次


def _safe(fn, name):
    def run():
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            print(f"[job] {name} 失败：{type(e).__name__}: {e}", flush=True)
    return run


class Busy(RuntimeError):
    """已有一次生成或推送在进行中（路由层转成 HTTP 409）"""


def run_issue(kind: str, wait: bool = True):
    """生成并推送一期；返回这一期。wait=False 时并发调用立即抛 Busy"""
    if not _run_lock.acquire(blocking=wait):
        raise Busy("正在生成或推送一期新闻，请稍候")
    try:
        with database.session() as db:
            it = digest.run(db, kind)
            print(f"[digest] {digest.KIND_NAME.get(kind, kind)} #{it.id}：{it.total} 条，状态 {it.status}", flush=True)
            return it
    finally:
        _run_lock.release()


def run_flash(force=False):
    if not _run_lock.acquire(blocking=not force):
        raise Busy("正在生成或推送一期新闻，请稍候")
    try:
        if not force and not prefs.get("flash")["on"]:
            return
        with database.session() as db:
            return flash.run(db, force=force)
    finally:
        _run_lock.release()


def is_running_issue() -> bool:
    """是否正在生成或推送一期"""
    return _run_lock.locked()


def _run_or_retry(kind: str):
    try:
        run_issue(kind)
    except Exception:
        _retry_later()
        raise


def _job(kind: str):
    def run():
        if database.is_configured() and digest.has_source():
            if kind == "flash":
                run_flash()
            else:
                _run_or_retry(kind)
    return run


def missed(now: float | None = None) -> list[str]:
    """最近 1 小时内到了时间、却没有生成的期别，按时间先后"""
    now = now or time.time()
    if not database.is_configured() or not digest.has_source():
        return []
    s = prefs.get("schedule")
    due = []
    for kind in prefs.EDITIONS:
        if s.get(kind + "_on") and s.get(kind):
            end = digest.window(kind, now, s)[1]
            if 0 <= now - end <= CATCH_UP:
                due.append((end, kind))
    with database.session() as db:
        return [kind for end, kind in sorted(due)
                if db.scalar(select(Issue.id).where(Issue.kind == kind, Issue.window_end == end).limit(1)) is None]


def _catch_up():
    for kind in missed():
        print(f"[digest] 补发错过的{digest.KIND_NAME[kind]}", flush=True)
        _safe(lambda k=kind: _run_or_retry(k), f"补发{digest.KIND_NAME[kind]}")()


def _retry_later():
    if _sched is not None and _sched.running:
        _sched.add_job(_safe(_catch_up, "catch-up"), "date", run_date=datetime.now(_sched.timezone) + timedelta(seconds=RETRY_AFTER),
                       id="catch-up-retry", replace_existing=True, misfire_grace_time=None)


def catch_up_soon():
    """在后台检查并补发（数据库就绪后调用）。排程只在内存里，重启后 APScheduler 不知道错过了什么，要自己查库。
    生成一期可能要几分钟，不能占着数据库连接流程；重复调用没关系，已生成的期不会再生成"""
    if _sched is not None:
        _sched.add_job(_safe(_catch_up, "catch-up"), id="catch-up", replace_existing=True, misfire_grace_time=None)


def _cleanup():
    if database.is_configured():
        with database.session() as db:
            res = digest.cleanup(db)
        if any(res.values()):
            print(f"[cleanup] 已清理过期数据：{res}", flush=True)


def _reconnect():
    if not database.is_configured() and database.configured_url():
        database.connect_from_saved(force=True)


def reschedule():
    """按网页上的早晚报设置重排任务（保存设置后调用）"""
    if _sched is None:
        return
    try:
        s = prefs.get("schedule")
        f = prefs.get("flash")
    except Exception:  # noqa: BLE001
        # 启动时数据库在后台连接：引擎已建好、表还没建完就会查失败。先按默认时间排，连好后 _on_db_ready 会再排一次
        s = prefs.DEFAULTS["schedule"]
        f = prefs.DEFAULTS["flash"]
    if _sched.get_job("flash"):
        _sched.remove_job("flash")
    if f["on"]:
        step = f["interval"]
        _sched.add_job(_safe(_job("flash"), "flash"), "cron", id="flash", hour="*/2" if step == 120 else "*",
                       minute=0 if step >= 60 else f"*/{step}", max_instances=1, coalesce=True)
    for kind in prefs.EDITIONS:
        if _sched.get_job(kind):
            _sched.remove_job(kind)
        if s.get(kind + "_on") and s.get(kind):
            h, m = (int(x) for x in s[kind].split(":"))
            # 进程还在、只是没能准点执行（如系统休眠）：由这里补跑；进程重启过的由 catch_up_soon 补
            _sched.add_job(_safe(_job(kind), kind), "cron", id=kind, hour=h, minute=m,
                           misfire_grace_time=CATCH_UP, coalesce=True, max_instances=1)


def next_runs() -> dict:
    if _sched is None:
        return {}
    out = {}
    now = datetime.now(_sched.timezone)
    for kind in (*prefs.EDITIONS, "flash"):
        j = _sched.get_job(kind)
        # 调度器没启动时（测试）任务还没有 next_run_time，直接问触发器
        nxt = j.trigger.get_next_fire_time(None, now) if j else None
        out[kind] = int(nxt.timestamp()) if nxt else None
    return out


def start(run_jobs: bool = True, wait_for_db: bool = False):
    global _sched
    _sched = BackgroundScheduler(timezone=get_settings().tz)
    _sched.add_job(_safe(_cleanup, "cleanup"), "cron", hour=3, minute=30, max_instances=1, coalesce=True)
    _sched.add_job(_safe(_reconnect, "db-reconnect"), "interval", seconds=30, max_instances=1, coalesce=True)
    if not wait_for_db:
        reschedule()
    if run_jobs:
        _sched.start()


def stop():
    if _sched is not None and _sched.running:
        _sched.shutdown(wait=False)
