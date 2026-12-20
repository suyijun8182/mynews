"""可靠性与安全：停机补发、先存后推、重推范围、AI 报错不外泄、密钥遮挡、SMTP 加密、标题长度。"""
import json
import smtplib
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app import database, digest, feeds, freshrss, main, notify, prefs, scheduler
from app.models import Article, Delivery, Issue
from fake import FakeFreshRSS, ai_transport, item
from test_api import login

TZ = ZoneInfo("Asia/Shanghai")


def ts(d, h, mi=0):
    return int(datetime(2026, 10, d, h, mi, tzinfo=TZ).timestamp())


def setup_prefs(db, **schedule):
    prefs.put(db, "freshrss", {"url": "https://rss.example.com", "username": "me", "api_password": "apipass", "categories": []})
    prefs.put(db, "schedule", schedule)
    db.commit()


def add_issue(db, **kw):
    it = Issue(**{"kind": "morning", "window_start": 1, "window_end": 2, "created": int(time.time()), "total": 1,
                  "content": json.dumps({"sections": [{"category": "科技", "items": [
                      {"id": "1", "title": "标题", "url": "https://x.com/1", "crawled": 1}]}]}),
                  "token": "tokentoken", "status": "pending", **kw})
    db.add(it)
    db.commit()
    return it


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(notify, "_send_rich", lambda t, c, title, text, fmt: out.append((t, text)))
    return out


# ---------------- 1. 停机补发 ----------------
def _start_after_downtime(monkeypatch, done=1.5):
    """模拟服务启动、数据库就绪，返回这次启动后自动生成的期别"""
    ran = []
    monkeypatch.setattr(scheduler, "run_issue", lambda kind, wait=True: ran.append(kind))
    scheduler.start()
    try:
        main._on_db_ready()
        end = time.time() + done
        while time.time() < end and not ran:
            time.sleep(0.02)
        time.sleep(0.1)
    finally:
        scheduler.stop()
    return ran


def test_restart_catches_up_missed_edition(db, monkeypatch):
    at = (datetime.now(TZ) - timedelta(minutes=10)).strftime("%H:%M")
    setup_prefs(db, morning_on=False, noon_on=True, noon=at, evening_on=False)
    assert _start_after_downtime(monkeypatch) == ["noon"]


def test_restart_does_not_repeat_existing_edition(db, monkeypatch):
    at = datetime.now(TZ).replace(second=0, microsecond=0) - timedelta(minutes=10)
    setup_prefs(db, morning_on=False, noon_on=True, noon=at.strftime("%H:%M"), evening_on=False)
    add_issue(db, kind="noon", window_end=int(at.timestamp()), status="sent")
    assert _start_after_downtime(monkeypatch, done=0.5) == []


def test_missed_window_edges(db):
    setup_prefs(db, morning="08:00", noon="08:30", evening="23:30")
    assert scheduler.missed(ts(29, 8, 45)) == ["morning", "noon"]      # 按时间先后
    assert scheduler.missed(ts(29, 9, 0)) == ["morning", "noon"]       # 正好 1 小时
    assert scheduler.missed(ts(29, 9, 1)) == ["noon"]
    assert scheduler.missed(ts(29, 7, 58)) == []                       # 还没到时间，不能提前推
    assert scheduler.missed(ts(30, 0, 10)) == ["evening"]              # 跨零点：昨晚那一期
    setup_prefs(db, morning="08:00", noon="08:30", noon_on=False)
    assert scheduler.missed(ts(29, 8, 45)) == ["morning"]              # 关掉的不补
    prefs.put(db, "freshrss", {"url": ""})
    prefs.put(db, "feeds", {"off": [f["id"] for f in feeds.BUILTIN]})
    db.commit()
    assert scheduler.missed(ts(29, 8, 45)) == []                       # 所有新闻源都已关闭


def test_catch_up_failure_does_not_block_next(db, monkeypatch):
    ran = []

    def run(kind, wait=True):
        ran.append(kind)
        raise RuntimeError("boom")
    monkeypatch.setattr(scheduler, "missed", lambda: ["morning", "noon"])
    monkeypatch.setattr(scheduler, "run_issue", run)
    scheduler._catch_up()
    assert ran == ["morning", "noon"]


# ---------------- 2. 先存后推 ----------------
def _run_with_failing_commit(db, monkeypatch, nth):
    """让推送 / 存期相关的第 nth 次 commit 失败"""
    real, n = db.commit, []

    def commit():
        n.append(1)
        if len(n) == nth:
            raise RuntimeError("db gone")
        real()
    monkeypatch.setattr(db, "commit", commit)
    fake = FakeFreshRSS([item(1, ts(29, 7))])
    with pytest.raises(RuntimeError, match="db gone"):
        digest.run(db, "morning", now=ts(29, 8) + 5, client=fake.client())
    db.rollback()
    monkeypatch.setattr(db, "commit", real)
    return fake


def test_nothing_pushed_when_issue_cannot_be_saved(db, monkeypatch, sent):
    setup_prefs(db)
    notify.save_config(db, {"discord": {"enabled": True, "url": "https://discord.example/hook"}})
    db.commit()
    _run_with_failing_commit(db, monkeypatch, 1)
    assert sent == []


def test_issue_kept_and_not_repushed_when_result_cannot_be_saved(db, monkeypatch, sent):
    setup_prefs(db)
    notify.save_config(db, {"discord": {"enabled": True, "url": "https://discord.example/hook"}})
    db.commit()
    fake = _run_with_failing_commit(db, monkeypatch, 2)
    assert len(sent) == 1
    with database.session() as other:
        it = other.query(Issue).one()
        assert it.status == "pending" and other.query(Article).filter(Article.first_issue == it.id).count() == 1
    digest.run(db, "morning", now=ts(29, 8) + 60, client=fake.client())
    assert len(sent) == 1


def test_repush_refused_while_issue_is_being_pushed(db, sent):
    """先提交后，正在推送的一期在网页上已经可见：这时点重推会发两遍"""
    notify.save_config(db, {"discord": {"enabled": True, "url": "https://discord.example/hook"}})
    it = add_issue(db)
    with TestClient(main.app) as c:
        h = login(c)
        with scheduler._run_lock:
            assert c.post(f"/api/issues/{it.id}/repush", headers=h, json={}).status_code == 409
        assert sent == []
        assert c.post(f"/api/issues/{it.id}/repush", headers=h, json={}).status_code == 200   # 中断留下的可以手动补推


# ---------------- 3. 重推范围 ----------------
def test_repush_only_enabled_and_failed(db, sent):
    hook = "https://hook.example/x"
    notify.save_config(db, {"discord": {"enabled": True, "url": hook}, "slack": {"enabled": False, "url": hook}})
    it = add_issue(db, status="partial")
    db.add_all([Delivery(issue_id=it.id, channel="discord", ok=1), Delivery(issue_id=it.id, channel="slack", ok=0)])
    db.commit()
    with TestClient(main.app) as c:
        h = login(c)

        def repush(channels=None):
            return c.post(f"/api/issues/{it.id}/repush", headers=h, json={"channels": channels})
        r = repush()                                   # 失败的 Slack 已停用：不能改成全部重推
        assert r.status_code == 400 and "slack" in r.json()["detail"] and sent == []
        assert repush(["slack"]).status_code == 400 and sent == []       # 明确指定了停用的渠道
        assert repush([]).status_code == 400 and sent == []
        assert repush(["slack", "discord"]).status_code == 200           # 只推其中启用的
        assert [t for t, _ in sent] == ["discord"]
        assert repush(["nope"]).status_code == 400
        db.query(Delivery).filter(Delivery.channel == "slack").delete()
        db.commit()
        assert repush().status_code == 200 and len(sent) == 2            # 都成功过：全部重推


# ---------------- 4. AI 报错不外泄 ----------------
def test_ai_error_detail_only_for_admin(db, sent):
    setup_prefs(db)
    prefs.put(db, "ai", {"enabled": True, "base_url": "https://api.openai.com/v1", "api_key": "sk-test", "model": "m"})
    notify.save_config(db, {"discord": {"enabled": True, "url": "https://discord.example/hook"}})
    db.commit()
    it = digest.run(db, "morning", now=ts(29, 8) + 5, client=FakeFreshRSS([item(1, ts(29, 7))]).client(),
                    ai_transport=ai_transport(status=429))
    assert "AI 总结失败" in sent[0][1] and "quota exceeded" not in sent[0][1] and "429" not in sent[0][1]
    with TestClient(main.app) as c:
        pub = c.get(f"/api/public/issues/{it.id}", params={"t": it.token})
        assert pub.json()["ai_error"] and "quota exceeded" not in pub.text and "429" not in pub.text
        assert "quota exceeded" in c.get(f"/api/issues/{it.id}", headers=login(c)).json()["ai_error"]


# ---------------- 5. 密钥遮挡 ----------------
@pytest.mark.parametrize("secret", ["abc", "hunter2pass", "123456789012", "1234567890123"])
def test_mask_never_returns_most_of_a_secret(secret):
    got = notify.mask({"email": {"password": secret}, "webhook": {"urls": [secret], "headers": [{"key": "A", "value": secret}]}})
    for v in (got["email"]["password"], got["webhook"]["urls"][0], got["webhook"]["headers"][0]["value"]):
        assert v.endswith("…") and len(v) - 1 <= len(secret) / 2
        assert notify.unmask({"password": v}, {"password": secret})["password"] == secret    # 原样提交沿用原值
    assert notify.mask({"email": {"password": ""}})["email"]["password"] == ""


OLD_GOTIFY = {"server": "https://gotify.example.com", "token": "Atoken1234567890"}


@pytest.mark.parametrize("server", ["https://gotify.example.co", "https://g", "", "https://evil.example/…"])
def test_unmask_rejects_changed_address(server):
    with pytest.raises(ValueError, match="重新填写"):
        notify.unmask({"server": server, "token": "Atoken…"}, OLD_GOTIFY)


def test_unmask_allows_same_address_and_new_secret():
    assert notify.unmask({"server": "https://gotify.example.com/ ", "token": "A…"}, OLD_GOTIFY)["token"] == OLD_GOTIFY["token"]
    assert notify.unmask({"server": "https://new.example", "token": "typed"}, OLD_GOTIFY)["token"] == "typed"
    # 代理本身也是密钥：遮挡值沿用；清空代理只是改回直连，不必重填令牌
    tg = {"bot_token": "123:abcdefghijkl", "api_base": "", "proxy": "http://u:p@proxy.lan:8080"}
    assert notify.unmask({**tg, "bot_token": "123…", "proxy": "http…"}, tg) == tg
    assert notify.unmask({**tg, "bot_token": "123…", "proxy": ""}, tg)["bot_token"] == tg["bot_token"]
    with pytest.raises(ValueError):
        notify.unmask({**tg, "bot_token": "123…", "proxy": "http://evil.example"}, tg)


def test_unmask_webhook_headers_bound_to_urls():
    old = {"urls": ["https://mine.example/hook"], "secret": "", "headers": [{"key": "Authorization", "value": "Bearer topsecret"}]}
    masked = [{"key": "Authorization", "value": "Bear…"}]
    assert notify.unmask({"urls": ["https://min…"], "headers": masked}, old)["headers"] == old["headers"]
    for urls in (["https://evil.example"], ["https://min…", "https://evil.example"], ["https://min…", "https://evil.example/…"]):
        with pytest.raises(ValueError, match="重新填写"):
            notify.unmask({"urls": urls, "headers": masked}, old)
    typed = [{"key": "Authorization", "value": "new"}]
    assert notify.unmask({"urls": ["https://other.example"], "headers": typed}, old)["headers"] == typed


# ---------------- 6. SMTP ----------------
@pytest.mark.parametrize("error", [smtplib.SMTPNotSupportedError("no STARTTLS"), smtplib.SMTPResponseException(454, b"TLS unavailable"), None])
def test_smtp_aborts_without_starttls(monkeypatch, error):
    calls = []

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def login(self, *a): calls.append("login")
        def sendmail(self, *a): calls.append("sendmail")

        def starttls(self, context=None):
            if error:
                raise error
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    conf = {"host": "smtp.example.com", "port": 587, "ssl": False, "username": "me@example.com", "password": "pw", "to": "you@example.com"}
    if error:
        with pytest.raises(RuntimeError, match="STARTTLS"):
            notify._send_email(conf, "标题", "正文")
        assert calls == []
    else:
        notify._send_email(conf, "标题", "正文")
        assert calls == ["login", "sendmail"]


# ---------------- 7. 标题长度 ----------------
def test_title_fits_column():
    limit = Article.title.type.length
    assert len(freshrss.parse_item(item(1, 1, title="长" * limit))["title"]) == limit
    title = freshrss.parse_item(item(1, 1, title="长" * (limit + 1)))["title"]
    assert len(title) == limit and title.endswith("…")


# ---------------- 多个地址 / 请求头：遮住的旧值按编号找回 ----------------
KEYS = [f"https://api.day.app/key{i}-abcdefgh" for i in (1, 2, 3)]


def test_delete_or_reorder_urls_keeps_the_right_ones():
    old = {"urls": KEYS}
    shown = notify.mask({"bark": old})["bark"]["urls"]
    assert len(set(shown)) == 3                                             # 开头相同也分得清是哪一个
    assert notify.unmask({"urls": shown[1:]}, old)["urls"] == KEYS[1:]      # 删掉第一个
    assert notify.unmask({"urls": [shown[0], shown[2]]}, old)["urls"] == [KEYS[0], KEYS[2]]
    assert notify.unmask({"urls": shown[::-1]}, old)["urls"] == KEYS[::-1]
    assert notify.unmask({"urls": ["https://new.example/x", shown[1]]}, old)["urls"] == ["https://new.example/x", KEYS[1]]


def test_delete_header_keeps_the_right_one():
    old = {"urls": ["https://a.example/hook"], "headers": [{"key": "X-A", "value": "secret-aaaaaaaaaa"}, {"key": "X-B", "value": "secret-bbbbbbbbbb"}]}
    shown = notify.mask({"webhook": old})["webhook"]
    assert notify.unmask({**shown, "headers": shown["headers"][1:]}, old)["headers"] == old["headers"][1:]


@pytest.mark.parametrize("value", ["https://api. #9…", "https://zzz. #1…", "https://api.…", "https://typed.example/…"])
def test_unknown_masked_value_is_refused(value):
    """另一个页面已经改过列表，或对不上号：报错，不能猜，也不能把带“…”的文字存成地址"""
    with pytest.raises(ValueError, match="刷新"):
        notify.unmask({"urls": [value]}, {"urls": KEYS})
