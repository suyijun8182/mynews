"""AI 总结的质量约束：选题 → 抓原文 → 总结 → 核对；以及原文抓取的安全与解析、午间报。"""
import json
import socket

import httpx
import pytest

from app import ai, digest, fulltext, prefs
from test_digest import ts

CFG = {"base_url": "http://127.0.0.1:1/v1", "model": "m", "fulltext": True}


def arts(n=12, cat="💰 金融"):
    return [{"id": str(i), "title": f"事件{chr(64 + i)}", "summary": "", "category": cat, "url": f"https://n.example/{i}"}
            for i in range(1, n + 1)]


def model(*replies):
    """依次返回 replies；记下每次的用户消息"""
    seen = []

    def handler(req):
        seen.append(json.loads(req.content)["messages"][1]["content"])
        r = replies[len(seen) - 1]
        return httpx.Response(200, json={"choices": [{"message": {"content": r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)}}]})
    t = httpx.MockTransport(handler)
    t.seen = seen
    return t


def brief(*themes, overview=""):
    return {"overview": overview, "themes": [{"name": n, "insight": i, "items": items} for n, i, items in themes]}


def top(*events):
    return {"top": [{"refs": list(e)} for e in events]}


def test_select_fetch_then_write(monkeypatch):
    asked = []

    def fetch(urls, limit, transport=None):
        asked.extend(urls)
        return {"https://n.example/5": "原文：涨幅放缓至5.7%"}
    monkeypatch.setattr(fulltext, "fetch_many", fetch)
    tr = model(top([5, 6], [2], [9], [10]),
               brief(("通胀", "两件事都与物价有关。涨了88%。", [{"title": "放缓", "text": "涨幅放缓至5.7%", "refs": [5]}, {"text": "事件I落地", "refs": [9]}]),
                     ("治理", "只有一件事时不用写。", [{"text": "事件B落地", "refs": [2]}]), overview="通胀放缓是主线。失业率为9.9%。"))
    points, _, b, choice = ai.summarize(CFG, arts(20), transport=tr)
    assert asked == [f"https://n.example/{i}" for i in (5, 6, 2, 9, 10)]      # 只抓入选的
    assert "原文：涨幅放缓至5.7%" in tr.seen[1] and "事件L" not in tr.seen[1]
    assert [(p["theme"], p["refs"]) for p in points] == [("通胀", [5]), ("通胀", [9]), ("治理", [2]), ("💰 金融", [10])]   # 漏写的补在最后
    assert b == {"overview": "通胀放缓是主线。", "themes": [{"name": "通胀", "insight": "两件事都与物价有关。"},
                                                          {"name": "治理", "insight": ""}, {"name": "💰 金融", "insight": ""}]}
    assert choice == {"💰 金融": [5, 2, 9, 10]}


def test_bad_points_fall_back_to_headline():
    tr = model(top([1], [2], [3], [4]), brief(("甲", "", [
        {"text": "下跌99%", "refs": [1]},                 # 数字没有依据
        {"text": "两件事拼在一起", "refs": [2, 3]},       # 跨事件
        {"text": "没有依据", "refs": [77]}])))
    points, *_ = ai.summarize(CFG, arts(20), transport=tr)
    assert [(p["text"], p["refs"]) for p in points] == [(f"事件{c}", [i]) for i, c in enumerate("ABCD", 1)]


def test_every_category_gets_its_share():
    """模型只选国际新闻时，财经也要有保底名额；总数不超"""
    news = arts(20, "国际") + [{**a, "id": "f" + a["id"], "title": f"财经第{i}号公告发布"} for i, a in enumerate(arts(20, "金融"))]
    picked = ai._pick(news, 40)
    intl = [i for i, a in enumerate(picked, 1) if a["category"] == "国际"]
    out = ai._balance([[i] for i in intl[:14]], picked)
    cats = [picked[ev[0] - 1]["category"] for ev in out]
    assert len(out) == 14 and cats.count("金融") == 4 and [ev[0] for ev in out[:10]] == intl[:10]


def test_comments_about_the_material_are_removed():
    assert ai._keep_grounded("胡塞称袭击电站。资料仅记录了这一说法，未提供更多细节。公开资料显示已接入。", "") == "胡塞称袭击电站。公开资料显示已接入。"


def test_brief_is_spaced_and_fits_small_channels():
    d = {"kind": "noon", "window_end": ts(2026, 10, 29, 12), "total": 2, "sections": [], "highlights": [],
         "ai_brief": {"overview": "总览。", "themes": [{"name": "主题", "insight": "脉络。"}]},
         "ai_points": [{"theme": "主题", "title": f"结论{i}", "text": "经过。", "refs": [{"title": "a", "url": "https://x/a"}]} for i in (1, 2)]}
    body = digest.split(digest.units(d, "html"), None, "html")[0]
    link = '（<a href="https://x/a">原文</a>）'
    assert body.endswith(f"<b>【今日总览】</b>\n总览。\n\n<b>【主题】</b>\n脉络。\n\n<b>▪ 结论1</b>\n经过。{link}\n\n<b>▪ 结论2</b>\n经过。{link}")
    card = digest._card({**d, "ai_brief": {**d["ai_brief"], "overview": "长" * 300}})
    assert "结论2" in card and len(card.encode()) <= 512


def test_number_grounding():
    assert ai._grounded("跌1.62%，共2,320亿", "下跌 1.62％ 规模2320亿")
    assert not ai._grounded("跌1.6%", "跌1.62%")


def test_truncated_json_is_an_error_not_news():
    assert ai.parse_summary('{"points": [\n{"text": "甲", "refs": [1]},\n{"text": "乙', 5) == ([], {})
    with pytest.raises(ai.AIError, match="截断"):
        ai.summarize(CFG, arts(2), transport=model('{"points": [{"text": "甲'))


def test_unusable_selection_uses_local_order():
    tr = model("抱歉", brief(("甲", "", [{"text": "事件A", "refs": [1]}])))
    points, *_ = ai.summarize(CFG, arts(20), transport=tr)
    assert [p["refs"] for p in points] == [[i] for i in range(1, 15)]


def test_choice_reorders_highlights():
    items = [{"id": str(i), "title": f"第{i}号卫星成功进入预定轨道", "url": "", "source": "", "crawled": 100} for i in range(12)]
    secs = [{"category": "科技", "items": items}]
    picked = digest._ai_articles(secs, 200)
    out = digest._apply_choice(secs, 200, picked, {"科技": [12, 3]})[0]["items"]
    assert [x["id"] for x in out[:2]] == [picked[11]["id"], picked[2]["id"]]
    assert len(out) == 8 and len({x["id"] for x in out}) == 8


def test_all_sources_are_linked():
    d = {"kind": "noon", "window_end": ts(2026, 10, 29, 12), "total": 2, "sections": [], "highlights": [],
         "ai_points": [{"text": "要点", "refs": [{"title": "a", "url": "https://x/a"}, {"title": "b", "url": "https://x/b"}]}]}
    out = digest.units(d, "md")
    assert "午间报" in out[0][1] and out[-1][1] == "1. 要点（[原文1](https://x/a)、[原文2](https://x/b)）"


def test_noon_window():
    s = {**prefs.DEFAULTS["schedule"]}
    at = lambda h: ts(2026, 10, 29, h)  # noqa: E731
    assert digest.window("noon", at(12) + 5, s) == (at(8), at(12))
    assert digest.window("evening", at(20) + 5, s) == (at(12), at(20))
    assert digest.window("evening", at(20) + 5, {**s, "noon_on": False}) == (at(8), at(20))


# ---------------- 抓原文 ----------------
BODY = "这是新闻正文的一个完整段落，包含足够多的文字内容。" * 4


def dns(monkeypatch, table):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", (table[host], port))])


def test_extract_skips_navigation_and_links():
    page = (f"<html><body><nav>{'导航' * 200}</nav><ul>" + f"<li><a href=x>{'推荐阅读标题' * 5}</a></li>" * 30 +
            f"</ul><article><p>{BODY}</p><p>第二段<br>继续写一些正文。</p></article><script>var a='{'x' * 900}'</script></body></html>")
    text = fulltext.extract(page)
    assert text.startswith("这是新闻正文") and "第二段 继续写" in text
    assert "导航" not in text and "推荐" not in text and "xxx" not in text
    assert fulltext.extract("<html><body><div id=app></div></body></html>") == ""
    ld = json.dumps({"@graph": [{"articleBody": BODY}]}, ensure_ascii=False)
    assert fulltext.extract(f'<script type="application/ld+json">{ld}</script><div id=app></div>') == BODY


def test_extract_reads_article_hidden_in_textarea():
    page = (f"<textarea class=aid>{'4T39g6QJZ1r' * 20}</textarea>"
            f"<textarea class=article-content>&lt;article&gt;&lt;p&gt;{BODY}&lt;/p&gt;&lt;/article&gt;</textarea>")
    assert fulltext.extract(page) == BODY


@pytest.mark.parametrize("ip", ["127.0.0.1", "192.168.1.1", "169.254.169.254", "::1"])
def test_private_addresses_are_refused(monkeypatch, ip):
    dns(monkeypatch, {"evil.example": ip})
    with httpx.Client(transport=httpx.MockTransport(lambda r: pytest.fail("不应发出请求"))) as c:
        with pytest.raises(fulltext.FetchError, match="公网"):
            fulltext.download(c, "http://evil.example/")


def test_proxy_fake_ip_is_allowed(monkeypatch):
    dns(monkeypatch, {"news.example": "198.18.9.201"})
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, html=BODY))) as c:
        assert fulltext.download(c, "https://news.example/") == BODY


def test_redirect_is_rechecked_and_connection_is_pinned(monkeypatch):
    dns(monkeypatch, {"ok.example": "93.184.216.34", "inner.example": "10.0.0.1"})
    seen = []

    def handler(req):
        seen.append((req.url.host, req.headers["host"], req.extensions["sni_hostname"]))
        if req.url.path == "/jump":
            return httpx.Response(302, headers={"location": "http://inner.example/"})
        return httpx.Response(200, headers={"content-type": "text/html"},
                              content=f'<meta charset="gb2312"><p>{BODY}</p>'.encode("gb18030"))
    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        assert BODY in fulltext.download(c, "https://ok.example/a")     # GBK 网页不乱码
        assert seen == [("93.184.216.34", "ok.example", "ok.example")]
        with pytest.raises(fulltext.FetchError, match="公网"):
            fulltext.download(c, "https://ok.example/jump")


def test_string_and_single_refs_are_not_split():
    """refs 写成 "12" 或 2 时，不能拆成第 1、2 篇，也不能报错"""
    assert ai.parse_points('{"points": [{"text": "a", "refs": "12"}, {"text": "b", "refs": 2}]}', 20) == \
        [{"text": "a", "refs": [12]}, {"text": "b", "refs": [2]}]


def test_empty_summary_falls_back_to_content():
    from app import freshrss
    x = freshrss.parse_item({"id": "a/1", "title": "标题", "summary": {"content": ""}, "content": {"content": "<p>正文在这里</p>"}})
    assert x["summary"] == "正文在这里"


def test_detailed_points_drop_only_unsupported_sentences():
    """标题 + 详情 + 影响：数字没有依据的句子单独删掉，其余保留；标题不对时换成原标题"""
    news = [{"title": "美国11月PPI同比上涨5.7%", "summary": "低于10月的6.1%。", "category": "金融", "url": ""},
            {"title": "某公司发布财报", "summary": "营收增长。", "category": "金融", "url": ""}]
    tr = model({"points": [
        {"title": "PPI涨幅放缓至5.7%", "text": "11月同比上涨5.7%，低于10月的6.1%。市场预期为9.9%。", "why": "降息概率升至88%。", "refs": [1]},
        {"title": "营收大增40%", "text": "公司营收增长。", "why": "", "refs": [2]}],
        "categories": {"金融": "PPI涨幅放缓至5.7%。股指上涨3.3%。"}})
    points, _, b, _ = ai.summarize(CFG, news, transport=tr)      # 模型没按主题写：按分类归拢
    assert [{k: v for k, v in p.items() if k != "theme"} for p in points] == [{"title": "PPI涨幅放缓至5.7%", "text": "11月同比上涨5.7%，低于10月的6.1%。", "refs": [1]},
                      {"title": "某公司发布财报", "text": "公司营收增长。", "refs": [2]}]
    assert b["themes"] == [{"name": "金融", "insight": "PPI涨幅放缓至5.7%。"}]


def test_fallback_keeps_the_opening_of_the_report():
    news = [{"title": f"标题{i}", "summary": "第一句。" + "长" * 170 + "。", "category": "c", "url": ""} for i in (1, 2)]
    points, *_ = ai.summarize(CFG, news, transport=model({"points": [{"title": "x", "text": "下跌99%。", "refs": [1]}], "categories": {}}))
    assert points[0] == {"title": "标题1", "text": "第一句。", "refs": [1], "theme": "c"}


def test_detailed_points_are_pushed():
    d = {"kind": "morning", "window_end": 1, "total": 1, "sections": [], "highlights": [],
         "ai_points": [{"title": "结论", "text": "详情。", "why": "后续。", "refs": [{"title": "a", "url": "https://x/a"}]}]}
    body = lambda fmt: digest.units(d, fmt)[-1][1]  # noqa: E731
    assert body("text") == "1. 结论\n详情。\n影响：后续。\n   https://x/a"
    assert body("html").startswith("<b>1. 结论</b>\n详情。\n<b>影响：</b>后续。")
