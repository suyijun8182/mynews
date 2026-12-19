"""多目标重试、企业微信卡片、多分类与文章更新、分页上限、总结版本、来源分散、时区。"""
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import digest, freshrss, highlights, main, notify, prefs, scheduler
from app.models import Article, Delivery
from fake import FakeFreshRSS, ai_transport, item
from test_api import login
from test_reliability import add_issue, setup_prefs, ts


@pytest.fixture
def net(monkeypatch):
    """假网络：记下每次 POST；bad 里的地址返回 500"""
    calls, bad = [], set()

    def handler(req):
        url = str(req.url)
        calls.append((url, json.loads(req.content or b"{}")))
        return httpx.Response(500 if url in bad else 200, json={"code": 200, "errcode": 0, "access_token": "t"})
    real = httpx.Client
    monkeypatch.setattr(notify.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler)))
    calls_of = lambda u: [b for x, b in calls if x == u]  # noqa: E731
    return type("Net", (), {"calls": calls, "bad": bad, "of": staticmethod(calls_of)})


A, B = "https://a.example/k", "https://b.example/k"


# ---------------- 多个目标 ----------------
@pytest.mark.parametrize("order", [[A, B], [B, A]])
def test_working_target_gets_each_part_once(net, order):
    net.bad.add(B)
    r = notify.deliver("bark", {"urls": order}, [("1", "一"), ("2", "二")])
    assert [b["body"] for b in net.of(A)] == ["一", "二"]        # 不重复，也不因 B 失败而少收
    assert len(net.of(B)) == notify.RETRIES
    assert r["ok"] is False and "1/2" in r["error"] and r["done"] == [notify.target_id(A)]


def test_webhook_retries_are_not_multiplied(net):
    net.bad.add(B)
    notify.deliver("webhook", {"urls": [B], "max_retries": 3}, [("t", "x")])
    assert len(net.of(B)) == 4


def test_repush_skips_targets_that_already_got_it(db, net):
    notify.save_config(db, {"bark": {"enabled": True, "urls": [A, B]}})
    it = add_issue(db)
    net.bad.add(B)
    digest.push(db, it)
    db.commit()
    assert it.status == "failed" and len(net.of(A)) == 1
    assert A not in (db.query(Delivery).one().done or "")          # 地址可能就是密钥，不能明文存
    net.bad.clear()
    net.calls.clear()
    with TestClient(main.app) as c:
        h = login(c)
        assert c.post(f"/api/issues/{it.id}/repush", headers=h, json={}).json()["status"] == "sent"
        assert len(net.of(A)) == 0 and len(net.of(B)) == 1
        c.post(f"/api/issues/{it.id}/repush", headers=h, json={"channels": ["bark"]})   # 明确「再推一次」：都发
        assert len(net.of(A)) == 1 and len(net.of(B)) == 2


# ---------------- 企业微信卡片 ----------------
def test_wecom_card_links_to_full_issue(db, net):
    card = {"mode": "app", "msg_type": "textcard", "corp_id": "c", "secret": "s", "agent_id": "1"}
    secs = [{"category": "科技", "items": [{"id": str(i), "title": f"第{i}号卫星成功进入预定轨道" * 2, "url": "https://x.com/1", "crawled": 1} for i in range(8)]}]
    it = add_issue(db, content=json.dumps({"sections": secs}), total=8)
    notify.save_config(db, {"wecom": {"enabled": True, **card}})
    db.commit()
    sent = lambda: [b for _, b in net.calls if "msgtype" in b]  # noqa: E731
    digest.push(db, it)                                            # 没有可跳转的地址：改发完整文本
    assert {b["msgtype"] for b in sent()} == {"text"} and "第7号" in "".join(b["text"]["content"] for b in sent())
    prefs.put(db, "site", {"public_url": "https://news.example"})
    db.commit()
    net.calls.clear()
    digest.push(db, it)
    body = sent()[0]["textcard"]
    assert len(sent()) == 1 and body["url"] == f"https://news.example/i/{it.id}?t={it.token}"
    assert len(body["description"].encode()) <= 512 and body["description"].endswith("预定轨道") and "https" not in body["description"]
    assert "早报" in body["title"]


def test_long_category_never_exceeds_limit():
    us = [("长" * 250, "【" + "长" * 250 + "】")] + [("长" * 250, "条" * 900) for _ in range(3)]
    assert all(len(x) <= 1000 for x in digest.split(us, (1000, "chars"), "text"))


# ---------------- 分类、更新、分页 ----------------
def test_second_category_is_matched(db):
    x = item(1, ts(29, 7), cat="国际")
    x["categories"].append("user/-/label/金融")
    prefs.put(db, "freshrss", {"url": "https://rss.example.com", "username": "me", "api_password": "apipass", "categories": ["金融"]})
    db.commit()
    digest.sync(db, 0, FakeFreshRSS([x]).client())
    arts = digest.collect(db, 0, ts(29, 8))
    assert len(arts) == 1 and digest.group(arts)[0]["category"] == "金融"


def test_unsent_article_follows_source_updates(db):
    setup_prefs(db)
    digest.sync(db, 0, FakeFreshRSS([item(1, ts(29, 7), title="旧标题"), item(2, ts(29, 7), title="已推过")]).client())
    db.query(Article).filter(Article.title == "已推过").update({Article.first_issue: 1})
    db.commit()
    assert digest.sync(db, 0, FakeFreshRSS([item(1, ts(29, 7), title="新标题"), item(2, ts(29, 7), title="改了")]).client()) == 0
    db.commit()
    assert {a.title for a in db.query(Article)} == {"新标题", "已推过"}


def test_page_limit_is_reported(monkeypatch, capsys):
    monkeypatch.setattr(freshrss, "MAX_PAGES", 2)
    rows = [item(i, ts(29, 7) + i) for i in range(1, 6)]
    assert len(FakeFreshRSS(rows).client().items_since(0)) == 4 and "没有收录" in capsys.readouterr().out
    assert len(FakeFreshRSS(rows[:4]).client().items_since(0)) == 4 and capsys.readouterr().out == ""


# ---------------- 总结版本、来源、时区、失败重试 ----------------
def test_previous_summary_can_be_restored(db):
    prefs.put(db, "ai", {"enabled": True, "base_url": "http://127.0.0.1:1/v1", "model": "m"})
    db.commit()
    it = add_issue(db, ai_points=json.dumps([{"text": "旧总结", "refs": []}]))
    assert digest.issue_dict(it)["has_previous"] is False
    new = digest.summarize_issue(db, it, ai_transport=ai_transport())
    assert new["ai_points"][0]["text"] == "要点一：重要进展" and new["has_previous"]
    with TestClient(main.app) as c:
        h = login(c)
        back = lambda: c.post(f"/api/issues/{it.id}/summary/restore", headers=h).json()  # noqa: E731
        old = back()
        assert old["ai_points"][0]["text"] == "旧总结" and old["ai_categories"] is None
        assert back()["ai_points"] == new["ai_points"]
        assert c.post(f"/api/issues/{it.id}/summary/restore").status_code == 401


def test_one_publisher_cannot_fill_a_category():
    def rows(host, n, age):
        return [{"id": f"{host}{i}", "title": f"{host}第{i}号卫星成功进入预定轨道", "url": f"https://{host}.com/{i}", "crawled": 100000 - age} for i in range(n)]
    top = lambda items: [x["url"].split("/")[2] for x in highlights.select([{"category": "c", "items": items}], 100000)[0]["items"]]  # noqa: E731
    assert top(rows("aaa", 10, 0) + rows("bbb", 6, 50000)).count("aaa.com") == 4
    assert top(rows("aaa", 10, 0) + rows("bbb", 1, 50000)).count("aaa.com") == 7     # 别家不够：放宽
    assert len(top(rows("aaa", 10, 0))) == 8


def test_timezone_header(db):
    with TestClient(main.app) as c:
        assert c.get("/api/health").headers["x-timezone"] == "Asia/Shanghai"


def test_failed_edition_is_retried(db, monkeypatch):
    """到点时 FreshRSS 还没启动好：过一会儿自动再试"""
    tries = []

    def run(kind, wait=True):
        tries.append(kind)
        if len(tries) == 1:
            raise RuntimeError("FreshRSS down")
    setup_prefs(db)
    monkeypatch.setattr(scheduler, "RETRY_AFTER", 0.05)
    monkeypatch.setattr(scheduler, "run_issue", run)
    monkeypatch.setattr(scheduler, "missed", lambda: ["noon"] if len(tries) == 1 else [])
    scheduler.start()
    try:
        scheduler._safe(scheduler._job("noon"), "noon")()
        end = time.time() + 2
        while time.time() < end and len(tries) < 2:
            time.sleep(0.02)
    finally:
        scheduler.stop()
    assert tries == ["noon", "noon"]
