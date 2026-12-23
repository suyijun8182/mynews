"""各期内容：本期 / 历史、预览、立即推送、重新推送，以及「查看全部」的只读公开页。"""
import hmac

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import ai, digest, flash, freshrss, notify, prefs, scheduler
from app.database import get_db
from app.models import Delivery, Issue
from app.security import current_user

router = APIRouter(prefix="/api", tags=["issues"])
auth = [Depends(current_user)]


def _deliveries(db, issue_id: int) -> list[dict]:
    rows = db.scalars(select(Delivery).where(Delivery.issue_id == issue_id).order_by(Delivery.id)).all()
    return [{"channel": d.channel, "ok": bool(d.ok), "error": d.error, "attempts": d.attempts, "parts": d.parts, "ts": d.ts}
            for d in rows]


def _summary(it: Issue) -> dict:
    return {"id": it.id, "kind": it.kind, "window_start": it.window_start, "window_end": it.window_end,
            "created": it.created, "total": it.total, "status": it.status, "has_ai": bool(it.ai_points)}


@router.get("/overview", dependencies=auth)
def overview(db: Session = Depends(get_db)):
    """首页报头用：配置是否齐全、下次推送时间、最近一期"""
    last = db.scalar(select(Issue).order_by(Issue.id.desc()).limit(1))
    return {"freshrss": digest.has_fresh(), "sources": digest.has_source(), "flash": {**prefs.get("flash"), "last": flash.last},
            "channels": notify.enabled_types(), "ai": bool(prefs.get("ai").get("enabled")),
            "next": scheduler.next_runs(), "last": _summary(last) if last else None}


@router.get("/issues", dependencies=auth)
def list_issues(limit: int = Query(60, ge=1, le=500), db: Session = Depends(get_db)):
    rows = db.scalars(select(Issue).order_by(Issue.id.desc()).limit(limit)).all()
    dl: dict[int, list] = {}
    if rows:
        for d in db.scalars(select(Delivery).where(Delivery.issue_id.in_([r.id for r in rows])).order_by(Delivery.id)):
            dl.setdefault(d.issue_id, []).append(d)
    out = []
    for r in rows:
        latest = {}
        for d in dl.get(r.id, []):
            latest[d.channel] = {"channel": d.channel, "ok": bool(d.ok), "error": d.error}
        out.append({**_summary(r), "deliveries": list(latest.values())})
    return out


@router.get("/issues/{issue_id}", dependencies=auth)
def get_issue(issue_id: int, db: Session = Depends(get_db)):
    it = db.get(Issue, issue_id)
    if it is None:
        raise HTTPException(404, "这一期不存在（可能已超过保留天数被清理）")
    return {**digest.issue_dict(it), "deliveries": _deliveries(db, it.id), "link": digest.public_link(
        digest.issue_dict(it), it.token)}


class KindIn(BaseModel):
    kind: str = Field("manual", pattern="^(morning|noon|evening|manual)$")


def _need_source():
    if not digest.has_source():
        raise HTTPException(400, "请先在设置中启用新闻源或连接 FreshRSS")


@router.post("/flash/run", dependencies=auth)
def run_flash():
    _need_source()
    try:
        return scheduler.run_flash(force=True)
    except scheduler.Busy as e:
        raise HTTPException(409, str(e))


@router.post("/issues/preview", dependencies=auth)
def preview(req: KindIn, db: Session = Depends(get_db)):
    """按现在的数据生成一期看看（不存、不推、不标记已推过）"""
    _need_source()
    try:
        return digest.preview(db, req.kind)
    except freshrss.FreshRSSError as e:
        raise HTTPException(502, str(e))


@router.post("/issues/push", dependencies=auth)
def push_now(req: KindIn):
    """立即生成并推送一期（默认「即时推送」：上一期之后的新文章）"""
    _need_source()
    if not notify.enabled_types():
        raise HTTPException(400, "还没有启用任何推送渠道：请先到 设置 → 推送渠道 配置")
    try:
        it = scheduler.run_issue(req.kind, wait=False)
    except scheduler.Busy as e:
        raise HTTPException(409, str(e))
    except freshrss.FreshRSSError as e:
        raise HTTPException(502, str(e))
    return _summary(it)


class RepushIn(BaseModel):
    channels: list[str] | None = None   # 不给：只重推上次失败的渠道；都成功过就全部重推


@router.post("/issues/{issue_id}/repush", dependencies=auth)
def repush(issue_id: int, req: RepushIn, db: Session = Depends(get_db)):
    it = db.get(Issue, issue_id)
    if it is None:
        raise HTTPException(404, "这一期不存在")
    if not it.total:
        raise HTTPException(400, "这一期没有文章，不需要推送")
    if it.status == "pending" and scheduler.is_running_issue():
        raise HTTPException(409, "这一期正在推送，请稍候")
    enabled = notify.enabled_types()
    want, resume = req.channels, False
    if want is None:
        latest = {d["channel"]: d["ok"] for d in _deliveries(db, it.id)}
        failed = [t for t, ok in latest.items() if not ok]
        want, resume = failed or enabled, bool(failed)
    bad = [t for t in want if t not in notify.CHANNEL_TYPES]
    if bad:
        raise HTTPException(400, f"未知的渠道：{', '.join(bad)}")
    types = [t for t in want if t in enabled]   # 已停用的渠道不推
    if want and not types:
        raise HTTPException(400, f"要重推的渠道已停用或没配置完整：{', '.join(want)}。请先到 设置 → 推送渠道 启用")
    if not types:   # 不能把空列表交给 push：那表示推全部渠道
        raise HTTPException(400, "没有可推送的渠道：请先到 设置 → 推送渠道 启用")
    res = digest.push(db, it, types, resume=resume)
    db.commit()
    return {"status": it.status, "results": res}


@router.post("/issues/{issue_id}/summarize", dependencies=auth)
def summarize(issue_id: int, db: Session = Depends(get_db)):
    """用已配置的 OpenAI 兼容接口对这一期新闻重新生成 AI 总结"""
    it = db.get(Issue, issue_id)
    if it is None:
        raise HTTPException(404, "这一期不存在")
    if not it.total:
        raise HTTPException(400, "这一期没有文章，不需要总结")
    try:
        d = digest.summarize_issue(db, it)
    except ai.AIError as e:
        raise HTTPException(400, str(e))
    return {**d, "deliveries": _deliveries(db, it.id), "link": digest.public_link(d, it.token)}


@router.post("/issues/{issue_id}/summary/restore", dependencies=auth)
def restore_summary(issue_id: int, db: Session = Depends(get_db)):
    """换回重新生成之前的 AI 总结"""
    it = db.get(Issue, issue_id)
    if it is None:
        raise HTTPException(404, "这一期不存在")
    d = digest.restore_summary(db, it)
    return {**d, "deliveries": _deliveries(db, it.id), "link": digest.public_link(d, it.token)}


@router.get("/public/issues/{issue_id}")
def public_issue(issue_id: int, t: str = Query(..., min_length=8, max_length=64), db: Session = Depends(get_db)):
    """推送消息里「查看全部」链接打开的只读页：凭令牌访问，不用登录"""
    it = db.get(Issue, issue_id)
    if it is None or not it.token or not hmac.compare_digest(it.token, t):
        raise HTTPException(404, "链接无效或这一期已过期")
    d = digest.issue_dict(it)
    if d["ai_error"]:   # 详情可能带供应商的原始报错，只给登录的管理员看
        d["ai_error"] = "AI 服务暂时不可用"
    return {k: d[k] for k in ("id", "kind", "window_start", "window_end", "created", "total", "sections",
                              "highlights", "ai_points", "ai_brief", "broadcast", "ai_categories", "ai_error")}

