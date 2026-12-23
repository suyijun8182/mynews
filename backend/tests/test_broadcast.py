"""新闻播报的分层、核对、跨期前情和各渠道排版。"""
import json

import pytest
from fastapi.testclient import TestClient

from app import ai, digest, flash, fulltext, prefs
from app.main import app
from app.models import Article, Issue
from fake import FakeFreshRSS, item
from test_feeds import NOW
from test_flash import TOP, WRITE, enable
from test_summary import CFG, arts, brief, model


def scores(*values):
    return {"top": [{"refs": [i], "score": v} for i, v in enumerate(values, 1)]}


def fact(text, *refs):
    return {"text": text, "refs": list(refs)}


@pytest.mark.parametrize("limit,short", [(6, 12), (8, 15)])
def test_limits_and_overflow(monkeypatch, limit, short):
    asked = []
    monkeypatch.setattr(fulltext, "fetch_many", lambda urls, size: asked.extend(urls) or {})
    tr = model(scores(*([9] * 10 + [6] * 15)), {**WRITE, "others": [fact("简讯", i) for i in range(1, 26)]})
    b, picked = ai.flash(CFG, arts(25), [], limit, 8, tr)
    assert asked == [a["url"] for a in picked[:limit]]
    assert len(b["sections"]) == limit and len(b["others"]) == short
    assert [x["refs"] for x in b["others"]] == [[i] for i in range(limit + 1, limit + short + 1)]


def test_only_others(db, monkeypatch):
    enable(db)
    monkeypatch.setattr(fulltext, "fetch_many", lambda *args: pytest.fail("简讯不应抓原文"))
    client = FakeFreshRSS([item(i, NOW) for i in range(4)]).client()
    tr = model(scores(6, 7, "6", 5))
    assert flash.run(db, NOW, client=client, ai_transport=tr)["result"] == "nothing"
    assert len(tr.seen) == 1 and all(a.checked == NOW for a in db.query(Article))
    client = FakeFreshRSS([item(i, NOW + 1) for i in range(4, 8)]).client()
    tr = model(scores(7, 6, 6, 6), {"sections": [], "others": [fact("首条简讯", 1)]})
    # 四件达到选题门槛，但模型只写了一条，不能拿另三篇的原标题凑数。
    assert flash.run(db, NOW + 2, client=client, ai_transport=tr)["picked"] == 1
    d = digest.issue_dict(db.query(Issue).one())
    assert not d["broadcast"]["sections"] and len(d["ai_points"]) == 1
    assert all(set(p) == {"text", "refs"} for p in d["ai_points"])
    assert digest.messages(d, "bark", {})[0][0] == "播报 · 首条简讯"
    assert "首条简讯" in digest.messages(d, "wecom", {"mode": "app", "msg_type": "textcard"})[0][1]


def test_grounding_and_fallback():
    news = arts(10)
    for a, name in zip(news, ["甲", "甲", "乙", "丙", "丁", "戊", "己", "庚", "辛", "壬"]):
        a["source"] = name
    news[0]["summary"] = "油价上涨 3%。"
    news[1]["summary"] = "气价下跌 4%。"
    news[4]["summary"] = "物流企业发布数据。"
    news[6]["summary"] = "运费增加 15%。"
    section = {"emoji": "abc123 错误", "title": "价格" * 20, "refs": [1, 2, 3, 4],
               "facts": [fact("上涨 3% [假来源]", 1), fact("跌了 4%", 1), fact("不能借用其他", 7),
                         fact("多地价格变化", 1, 2, 3, 4), fact("历史涨幅 12%", 1)],
               "context": "上次说到油价涨了12%，现在上涨3%。运费增加15%。",
               "analysis": "解读：成本压力上升。将涨至99元。资料未提供细节。", "relevant": "物流成本或有变化。涨幅88%。"}
    obj = {"opening": "市场波动。大涨99%。",
           "sections": [section, {"refs": [5], "facts": [fact("共500家", 5)]},
                        {"refs": [6, 11], "facts": [fact("越界", 6)]}],
           "others": [fact("重点", 1), fact("运费增加15%", 7), fact("重复", 7), fact("增长99%", 8)],
           "takeaways": ["变化。增长77%。", "资料未提供细节。", "趋势", "后续", "多余"],
           "threads": [{"name": "油气价格", "state": "上涨3%。上涨66%。"}, {"name": "编造", "state": "涨至66元。"}]}
    tr = model(scores(*([9] * 6 + [6] * 4)), obj)
    b, _ = ai.flash(CFG, news, ["昨天的标题"], 6, 8, tr, ["油价：上次上涨12%"], "仓储物流")
    assert all(x in tr.seen[1] for x in ("油价：上次上涨12%", "昨天的标题", "仓储物流", "运费增加 15%"))
    first, bad, missing = b["sections"]
    assert first["emoji"] == "📰" and len(first["title"]) == 30
    assert first["facts"] == [{"text": "上涨 3%", "sources": ["甲"]}, {"text": "多地价格变化", "sources": ["甲", "乙"]}]
    assert first["context"] == "上次说到油价涨了12%，现在上涨3%。"
    assert first["analysis"] == "成本压力上升。" and first["relevant"] == "物流成本或有变化。"
    assert bad["title"] == "事件E" and bad["facts"] == [{"text": "物流企业发布数据。", "sources": ["丁"]}]
    assert missing["title"] == "事件F" and missing["refs"] == [6]
    assert [x["text"] for x in b["others"]] == ["运费增加15%", "事件H"]
    assert b["opening"] == "市场波动。" and b["takeaways"] == ["变化。", "趋势", "后续"]
    assert b["threads"] == [{"name": "油气价格", "state": "上涨3%。"}]


def test_sections_merge_and_overlap_in_model_order():
    news = arts(10)
    news[0]["title"] = "Trump says ‘no immediate plan’ to change the current policy"
    news[4]["title"] = "长标题" * 40
    top = {"top": [{"refs": ev, "score": 9 if ev[0] < 6 else 6}
                   for ev in ([1], [2, 3], [4], [5], [6, 7], [8], [9], [10])]}
    obj = {"sections": [
        {"title": "写坏的重点", "refs": [5, 8], "facts": [fact("增加99%", 5)]},
        {"title": "合并报道", "refs": [4, 6], "facts": [fact("共同进展", 4, 6)]},
        {"title": "保留新进展", "refs": [4, 7, 2],
         "facts": [fact("重复", 4), fact("同一事件的另一篇", 7), fact("夹带重复", 7, 2), fact("新消息", 2)]},
        {"title": "整节重复", "refs": [3], "facts": [fact("另一篇报道", 3)]}],
        "others": [fact("已经合并", 7), fact("保留简讯", 8), fact("上涨99%", 9), fact("重复", 9)]}
    b, _ = ai.flash(CFG, news, [], 6, 8, model(top, obj))
    assert [s["title"] for s in b["sections"]] == ["合并报道", "保留新进展", news[0]["title"], news[4]["title"][:80]]
    assert [s["refs"] for s in b["sections"]] == [[4, 6, 7], [2, 3], [1], [5]]
    assert [f["text"] for f in b["sections"][1]["facts"]] == ["新消息"]
    assert [(p["text"], p["refs"]) for p in b["others"]] == [("保留简讯", [8]), ("事件I", [9])]


def test_invalid_section_title_keeps_full_original():
    news = arts(1)
    news[0]["title"] = "A complete original headline longer than thirty characters"
    obj = {"sections": [{"title": "上涨99%", "refs": [1], "facts": [fact("价格上涨", 1)]}]}
    b, _ = ai.flash(CFG, news, [], 6, 8, model(TOP, obj))
    assert b["sections"][0]["title"] == news[0]["title"]
    assert b["sections"][0]["facts"][0]["text"] == "价格上涨"


def test_only_invalid_others_retry(db):
    enable(db)
    client = FakeFreshRSS([item(i, NOW) for i in range(4)]).client()
    tr = model(scores(6, 6, 6, 6), {"others": [fact("错误编号", 99)]})
    assert flash.run(db, NOW, client=client, ai_transport=tr)["result"] == "error"
    assert not db.query(Issue).count() and all(a.checked is None for a in db.query(Article))
    tr = model(scores(6, 6, 6, 6), {"others": [fact("有效简讯", 1)]})
    assert flash.run(db, NOW + 60, ai_transport=tr)["picked"] == 1


def test_context_focus_and_threads():
    s = {**WRITE["sections"][0], "context": "上次说到降息。", "relevant": "与你有关。", "emoji": " abc👩‍💻🛢"}
    threads = [{"name": "主线" + k * 12, "state": "持续" * 40} for k in "甲乙丙丁戊己庚辛壬"]
    tr = model(TOP, {"sections": [s], "threads": threads})
    b, _ = ai.flash(CFG, arts(), ["旧快讯"], 6, 8, tr)
    entry, = b["sections"]
    assert entry["emoji"] == "👩‍💻" and not entry["context"] and not entry["relevant"]
    tr = model(TOP, {"sections": [s]})
    unrelated, _ = ai.flash(CFG, arts(), [], 6, 8, tr, ["航运：港口关闭"])
    assert not unrelated["sections"][0]["context"]
    assert len(b["threads"]) == 8 and all(len(t["name"]) == 10 and len(t["state"]) == 60 for t in b["threads"])


def test_history_windows_and_legacy(db):
    def save(age, name, state, title, kind="flash"):
        point = {"title": title, "text": "内容", "refs": []}
        b = {"threads": [{"name": name, "state": state}], "sections": [point], "others": [{"text": title + "简讯", "refs": []}]}
        digest.save(db, {"kind": kind, "window_start": 0, "window_end": NOW - age, "total": 1, "sections": [],
                         "ai_points": [point], "broadcast": b if name else None, "ai_error": None})

    save(72 * 3600 + 1, "过期", "旧事", "旧闻")
    assert flash._history(db, NOW) == ([], [], 72 * 3600 + 1)
    save(72 * 3600, "航运", "暂停", "报道甲")
    save(86401, "油价", "下跌", "报道乙")
    save(86400, "油价", "上涨", "报道丙")
    save(3600, "", "", "旧快讯")
    save(60, "早报", "无关", "早报新闻", "morning")
    points, threads, gap = flash._history(db, NOW)
    assert threads == ["油价：上涨", "航运：暂停"] and gap == 3600
    assert flash._candidates([], NOW, points)[1] == ["旧快讯", "报道丙", "报道丙简讯"]
    for i in range(14):
        save(i, f"主线{i}", "状态", f"新闻{i}")
    assert flash._history(db, NOW)[1] == [f"主线{i}：状态" for i in range(12)]


def test_saved_broadcast_public_page_and_restore(db):
    enable(db)
    prefs.put(db, "flash", {"focus": "利率"})
    db.commit()
    tr = model(TOP, {**WRITE, "threads": [{"name": "利率", "state": "央行降息"}]})
    flash.run(db, NOW, client=FakeFreshRSS([item(1, NOW)]).client(), ai_transport=tr)
    it = db.query(Issue).one()
    b = json.loads(it.content)["broadcast"]
    assert b["gap"] is None and b["threads"][0]["name"] == "利率"
    assert "利率" in tr.seen[1] and "利率" not in tr.seen[0]
    d = digest.issue_dict(it)
    s, = d["broadcast"]["sections"]
    assert s["facts"][0]["sources"] == ["示例源"] and s["refs"][0]["url"] == "https://news.example.com/1"
    assert d["ai_points"] == [{"title": s["title"], "text": s["facts"][0]["text"], "refs": s["refs"]}]
    with TestClient(app) as c:
        public = c.get(f"/api/public/issues/{it.id}", params={"t": it.token}).json()
        assert public["broadcast"] == d["broadcast"] and "threads" not in public["broadcast"]
    tr = model(brief(("利率", "", [fact("主题总结", 1)]), overview="今日总览"))
    changed = digest.summarize_issue(db, it, tr)
    assert not changed["broadcast"] and changed["ai_brief"]["overview"] == "今日总览"
    tr = model(TOP, WRITE)
    flash.run(db, NOW + 7200, client=FakeFreshRSS([item(2, NOW + 1)]).client(), ai_transport=tr)
    assert "利率：央行降息" in tr.seen[1] and s["title"] in tr.seen[0] and "主题总结" not in tr.seen[0]
    assert digest.issue_dict(db.query(Issue).order_by(Issue.id.desc()).first())["broadcast"]["gap"] == 7200
    assert digest.restore_summary(db, it)["broadcast"] == d["broadcast"]


@pytest.mark.parametrize("bad", ["不是播报", '{"sections":[', {"sections": []}, {"sections": "正文"}, {"others": [7]},
                                 {"sections": [{"refs": [1]}]}])
def test_bad_write_retries_next_round(db, bad):
    enable(db)
    result = flash.run(db, NOW, client=FakeFreshRSS([item(1, NOW)]).client(), ai_transport=model(TOP, bad))
    assert result["result"] == "error" and db.query(Article).one().checked is None
    assert flash.run(db, NOW + 60, ai_transport=model(TOP, WRITE))["picked"] == 1
    assert db.query(Article).one().checked == NOW + 60


def issue():
    section = {"emoji": "🛢", "title": "油价回升", "context": "上次说到减产。",
               "facts": [{"text": "价格<上月", "sources": ["新浪财经", "另一家"]}],
               "analysis": "关注供给。", "relevant": "运费或有变化。", "refs": [{"title": "来源", "url": "https://x/a"}]}
    b = {"opening": "市场变化。", "gap": 10800, "sections": [section, {**section, "title": "气价下跌"}],
         "others": [{"text": "公司合并", "sources": ["财经"], "refs": []}], "takeaways": ["供给减少", "需求上升"]}
    return {"kind": "flash", "window_end": NOW, "broadcast": b, "total": 10}


@pytest.mark.parametrize("channel,bold,link", [
    ("bark", "🛢 油价回升", "https://x/a"), ("telegram", "<b>🛢 油价回升</b>", '<a href="https://x/a">原文</a>'),
    ("dingtalk", "**🛢 油价回升**", "[原文](https://x/a)"), ("slack", "*🛢 油价回升*", "<https://x/a|原文>")])
def test_channels_and_gap(channel, bold, link):
    d = issue()
    title, body = digest.messages(d, channel, {})[0]
    assert title == "播报 · 油价回升 等 2 件" and bold in body and link in body
    assert "新闻播报 · 12月20日 周日 10:30（距上一期 3 小时）" in body
    assert all(s in body for s in ["开场：", "前情：", "解读：", "与你相关：", "📋 其他", "📌 这段时间改变了什么", "一、供给减少", "二、需求上升"])
    assert "[新浪财经、另一家]" in body.replace("\\", "")
    if channel in ("telegram", "slack"):
        assert "价格&lt;上月" in body
    assert digest.messages(d, "wecom", {"mode": "app", "msg_type": "textcard"})[0][0] == title
    d["broadcast"]["gap"] = 3599
    assert "距上一期" not in digest.headline(d)
    d["broadcast"]["gap"] = 3600
    assert "距上一期 1 小时" in digest.headline(d)


def test_split_keeps_sections_and_long_content():
    d = issue()
    blocks = digest.units(d, "text")
    sections = [text for _, text in blocks if "🛢" in text]
    parts = digest.split(blocks, (len(sections[0]) + 45, "chars"), "text")
    assert len(sections) == 2 and all(any(s in part for part in parts) for s in sections)
    d["broadcast"]["sections"][0]["analysis"] = "长" * 400
    parts = digest.split(digest.units(d, "text"), (220, "bytes"), "text")
    assert all(len(p.encode()) <= 180 for p in parts)
    assert "".join(parts).count("长") == 400 and "需求上升" in parts[-1]
