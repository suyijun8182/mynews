"""播报的判断、收录、排版和设置。"""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app import ai, database, digest, feeds, flash, freshrss, fulltext, notify, prefs, scheduler
from app.main import app
from app.models import Article, Issue
from fake import FakeFreshRSS, item
from test_api import login
from test_digest import TZ, ts
from test_feeds import NOW, RSS, SRC
from test_summary import CFG, arts, model

TOP = {"top": [{"refs": [1], "score": 9}]}
POINT = {"title": "央行宣布降息", "text": "央行公布了利率决议。", "why": "贷款成本下降。", "refs": [1]}
WRITE = {"sections": [{"title": POINT["title"], "facts": [{"text": POINT["text"], "refs": [1]}], "refs": [1]}]}


def enable(db, schedule=False):
    prefs.put(db, "ai", {**CFG, "enabled": True})
    prefs.put(db, "schedule", {"morning_on": schedule, "noon_on": False, "evening_on": False})
    db.commit()


@pytest.mark.parametrize("old,enabled,keep", [(False, False, False), (True, False, True), (True, True, False)])
def test_upgrade_once(db, old, enabled, keep):
    if old:
        prefs.put(db, "freshrss", {"url": "http://rss"})
    prefs.put(db, "ai", {"enabled": enabled})
    prefs.put(db, "schedule", {"morning": "06:10", "noon_on": False})
    db.commit()
    digest.upgrade(db)
    s = prefs.get("schedule")
    assert s["morning"] == "06:10" and s["morning_on"] == s["evening_on"] == keep and not s["noon_on"]
    assert prefs.raw_get("flash") == prefs.DEFAULTS["flash"]
    prefs.put(db, "schedule", {**s, "noon_on": True})
    db.commit()
    digest.upgrade(db)
    assert prefs.get("schedule")["noon_on"]


def test_quiet_and_morning_backlog(db, monkeypatch):
    night = ts(2026, 12, 19, 23)
    morning = ts(2026, 12, 20, 7)
    assert flash.run(db, night, client=FakeFreshRSS([item(1, night)]).client())["result"] == "quiet"
    assert db.query(Article).one().checked is None
    assert flash.run(db, morning - 1)["result"] == "quiet"
    assert flash.run(db, night, force=True)["result"] == "no_ai"
    assert not flash.quiet({**prefs.get("flash"), "quiet_start": "07:00"}, morning)
    enable(db)
    limits = []

    def choose(cfg, articles, pushed, limit, *args):
        assert not db.in_transaction()
        limits.append(limit)
        return [], articles

    monkeypatch.setattr(ai, "flash", choose)
    assert flash.run(db, morning)["result"] == "nothing"
    assert flash.run(db, morning + 1800)["result"] == "empty"
    assert limits == [8] and db.query(Article).one().checked == morning
    assert not db.query(Issue).count()


@pytest.mark.parametrize("bad", [("不是 JSON",), ('{"top": [',), ({"top": None},), (TOP, {"points": []}),
                                  ({"top": [{"refs": [1], "score": True}]},),
                                  ({"top": [{"refs": [1]}, {"score": 9, "refs": [99]}]},)])
def test_retry_after_bad_ai(db, bad):
    enable(db)
    result = flash.run(db, NOW, client=FakeFreshRSS([item(1, NOW)]).client(), ai_transport=model(*bad))
    assert result["result"] == "error" and result["error"] and not db.query(Issue).count()
    assert db.query(Article).one().checked is None
    assert flash.run(db, NOW + 60, ai_transport=model({"top": []}))["result"] == "nothing"
    assert flash.run(db, NOW + 120, ai_transport=model())["result"] == "empty"
    assert not db.query(Issue).count()


@pytest.mark.parametrize("schedule", [True, False])
def test_inclusion_push_and_no_repeat(db, monkeypatch, schedule):
    enable(db, schedule)
    notify.save_config(db, {"bark": {"enabled": True, "urls": ["https://example.com/key"]}})
    db.commit()
    seen = []

    def send(t, cfg, title, text, fmt):
        with database.session() as other:
            assert other.query(Issue).one().status == "pending"
            assert other.query(Article).filter(Article.checked.is_(None)).count() == 1
        seen.append(title)

    monkeypatch.setattr(notify, "_send_rich", send)
    client = FakeFreshRSS([item(1, NOW, title="央行公布最新利率决议并宣布降息"), item(2, NOW - 5, title="新书上市"),
                           item(3, NOW - 50000, title="昨晚新闻")]).client()
    result = flash.run(db, NOW, client=client, ai_transport=model(TOP, WRITE))
    assert result == {"ts": NOW, "result": "sent", "candidates": 2, "picked": 1, "error": ""}
    assert seen == ["播报 · 央行宣布降息"]
    issue = db.query(Issue).one()
    assert issue.kind == "flash" and issue.total == (1 if schedule else 3) and digest.last_end(db) is None
    assert db.query(Article).filter_by(first_issue=issue.id).count() == issue.total
    assert len(digest.collect(db, NOW - 86400, NOW + 1)) == (2 if schedule else 0)
    dup = FakeFreshRSS([item(4, NOW + 1, title="央行公布最新利率决议并宣布降息！")]).client()
    assert flash.run(db, NOW + 30, client=dup, ai_transport=model())["result"] == "nothing"
    assert db.query(Issue).count() == 1 and len(seen) == 1


def test_fresh_failure(db, monkeypatch, capsys):
    enable(db)
    client = FakeFreshRSS([]).client(password="bad")
    monkeypatch.setattr(feeds, "fetch", lambda now, **kw: feeds.parse(RSS, SRC, now))
    with pytest.raises(freshrss.FreshRSSError):
        digest.preview(db, now=NOW, client=client)
    assert capsys.readouterr().out.startswith("[feeds] FreshRSS 失败：登录失败")
    result = flash.run(db, NOW, client=client, ai_transport=model(TOP, WRITE))
    assert capsys.readouterr().out.startswith("[feeds] FreshRSS 失败：登录失败")
    assert result["picked"] == 1 and result["result"] == "nochannel"
    assert db.query(Issue).one().total == 1


def test_score_filter_and_order(monkeypatch):
    tr = model({"top": [{"refs": [1]}, {"refs": [2], "score": "9分"}, {"refs": [3], "score": 7},
                        {"refs": [4], "score": 8}, {"refs": [5], "score": "9"}, {"refs": [6, 7], "score": 10}]},
               {"sections": [{"refs": [5], "facts": []}, {"refs": [6], "facts": []}],
                "others": [{"refs": [4], "text": "超额重点"}, {"refs": [3], "text": "简讯"}]})
    asked = []
    monkeypatch.setattr(fulltext, "fetch_many", lambda urls, limit: asked.extend(urls) or {})
    b, _ = ai.flash(CFG, arts(), ["昨日新闻"], 2, 8, tr)
    assert [p["refs"] for p in b["sections"]] == [[6, 7], [5]]
    assert [p["refs"] for p in b["others"]] == [[4], [3]]   # 超额重点和门槛以下的简讯
    assert "昨日新闻" in tr.seen[0] and asked == [f"https://n.example/{i}" for i in (6, 7, 5)]
    assert not ai.flash(CFG, arts(), [], 5, 9, model({"top": [{"refs": [1], "score": 8}]}))[0]


@pytest.mark.parametrize("source,zh", [("$90 billion", "900亿美元"), ("1.5bn", "15亿"), ("2 million", "200万"),
                                       ("3m", "300万"), ("one trillion", "1万亿"), ("$2tn", "2万亿"),
                                       ("200 thousand", "20万"), ("240k", "24万"), ("200,000", "20万"),
                                       ("December twelve", "12月12日"), ("Jan. two", "1月2日")])
def test_evidence(source, zh):
    assert ai._keep_grounded(zh + "。另有987人。", source) == zh + "。"
    assert not ai._grounded("90 billion", "900亿")


@pytest.mark.parametrize("source,zh", [
    ("0.25 percentage point", "25个基点"), ("0.25 percentage points", "25个基点"), ("0.25%", "25个基点"),
    ("quarter-point", "0.25个百分点，即25个基点"), ("quarter of a percentage point", "0.25个百分点，即25个基点"),
    ("half-point", "0.5个百分点，即50个基点"), ("half a percentage point", "0.5个百分点，即50个基点"),
    ("7 p.m.", "19时"), ("7:30 pm", "19时30分"), ("12 p.m.", "12时"), ("May", "5月"),
])
def test_rate_and_time_evidence(source, zh):
    assert ai._keep_grounded(zh + "。另有77人。", source) == zh + "。"


def test_evidence_limits():
    assert not ai._grounded("5月", "The Fed may cut rates.")
    assert not ai._grounded("24时", "12 p.m.")
    assert not ai._grounded("19时", "7 a.m.")
    assert not ai._grounded("0.25%", "25个基点")
    assert not ai._grounded("7 p.m.", "19时")


def test_layout(db):
    d = {"kind": "flash", "window_end": NOW, "total": 20, "sections": [], "id": 1,
         "ai_points": [{**POINT, "refs": [{"title": "报道", "url": "https://x/1"}]}, {"text": "另一条"}],
         "highlights": [{"category": "科技", "items": [{"title": "不要显示"}]}]}
    prefs.put(db, "site", {"public_url": "https://example.com"})
    db.commit()
    title, body = digest.messages(d, "bark", {}, "token")[0]
    assert title == "快讯 · 央行宣布降息 等 2 条"
    assert digest.messages(d, "wecom", {"mode": "app", "msg_type": "textcard"})[0][0] == title
    assert all(x in body for x in ("快讯 · 12月20日 10:30", POINT["text"], POINT["why"], "https://x/1", "查看全部 20 条"))
    assert not any(x in body for x in ("今日要点", "共 20 篇", "不要显示"))
    d["ai_brief"] = {"overview": "概述", "themes": []}
    assert "今日总览" in digest.messages(d, "bark", {})[0][1]


def test_api(db, monkeypatch):
    with TestClient(app) as c:
        for method, path in [("get", "settings/feeds"), ("put", "settings/feeds"), ("post", "settings/feeds/test"),
                             ("get", "settings/flash"), ("put", "settings/flash"), ("post", "flash/run")]:
            assert c.request(method, "/api/" + path, json={}).status_code == 401
        c.headers.update(login(c))
        assert c.get("/api/overview").json()["sources"]
        assert c.post("/api/issues/preview", json={}).status_code == 200
        path = "/api/settings/feeds"
        builtin = c.get(path).json()["builtin"]
        assert len(builtin) == 25 and all(f["on"] for f in builtin)
        for bad in ({"name": " "}, {"name": builtin[0]["name"]}, {"url": "file:///tmp"}, {"url": "https://"}, {"category": ""}):
            assert c.put(path, json={"custom": [{**SRC, **bad}]}).status_code == 400
        cfg = {"custom": [SRC], "off": [f["id"] for f in builtin]}
        assert c.put(path, json=cfg).json()["custom"] == [SRC]
        assert feeds.enabled() == [SRC]
        monkeypatch.setattr(feeds, "fetch", lambda now, cfg=None, **kw: feeds.parse(RSS, SRC, now))
        assert c.post(path + "/test").status_code == 200 and not db.query(Article).count()
        path = "/api/settings/flash"
        for bad in ({"interval": 20}, {"min_score": 6}, {"quiet_end": "24:01"}):
            assert c.put(path, json=bad).status_code == 422
        assert c.get(path).json()["focus"] == ""
        assert c.put(path, json={"focus": "甲" * 201}).status_code == 422
        r = c.put(path, json={"interval": 120, "focus": "甲" * 200}).json()
        assert c.get(path).json()["focus"] == r["focus"] == "甲" * 200
        dt = datetime.fromtimestamp(r["next"], TZ)
        assert dt.hour % 2 == dt.minute == 0 and not r["ai"]
        assert c.put(path, json={"on": False}).json()["next"] is None
        with scheduler._run_lock:
            assert c.post("/api/flash/run").status_code == 409
        assert c.post("/api/flash/run").json()["result"] == "no_ai"
        assert c.get("/api/overview").json()["flash"]["last"] == c.get(path).json()["last"]


@pytest.mark.parametrize("interval", [15, 30, 60, 120])
def test_flash_cron(db, interval, monkeypatch):
    prefs.put(db, "flash", {"interval": interval})
    db.commit()
    scheduler.start(run_jobs=False)
    try:
        job = scheduler._sched.get_job("flash")
        assert job.max_instances == 1 and job.coalesce
        start = datetime(2026, 12, 20, 0, 1, tzinfo=TZ)
        due = job.trigger.get_next_fire_time(None, start)
        assert due.hour * 60 + due.minute == interval
        prefs.put(db, "flash", {"on": False})
        db.commit()
        scheduler.reschedule()
        assert scheduler.next_runs()["flash"] is None
        monkeypatch.setattr(flash, "run", lambda *a, **kw: pytest.fail("关闭后不应抓取"))
        scheduler._job("flash")()
    finally:
        scheduler.stop()


def test_batch_selection():
    tr = model({"top": []}, TOP, {"sections": [{"refs": [11], "facts": []}]})
    b, picked = ai.flash({**CFG, "max_articles": 10}, arts(12), [], 6, 8, tr)
    assert b["sections"][0]["refs"] == [11] and len(picked) == 12
    assert "事件K" not in tr.seen[0] and "事件K" in tr.seen[1] and "事件K" in tr.seen[2]
