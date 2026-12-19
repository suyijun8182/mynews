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


def test_select_fetch_then_write(monkeypatch):
    asked = []

    def fetch(urls, limit, transport=None):
        asked.extend(urls)
        return {"https://n.example/5": "原文：涨幅放缓至5.7%"}
    monkeypatch.setattr(fulltext, "fetch_many", fetch)
    tr = model({"top": [{"refs": [5, 6]}, {"refs": [2]}], "categories": {"金融": [5, 2]}},
               {"points": [{"text": "涨幅放缓至5.7%", "refs": [5]}, {"text": "事件B落地", "refs": [2]}], "categories": {"金融": "涨幅放缓"}})
    points, _, cats, choice = ai.summarize(CFG, arts(), transport=tr)
    assert asked == [f"https://n.example/{i}" for i in (5, 6, 2)]      # 只抓入选的
    assert "原文：涨幅放缓至5.7%" in tr.seen[1] and "事件L" not in tr.seen[1]
    assert points == [{"text": "涨幅放缓至5.7%", "refs": [5]}, {"text": "事件B落地", "refs": [2]}]
    assert cats == {"💰 金融": "涨幅放缓"} and choice == {"💰 金融": [5, 2]}   # 模型漏写表情符号也能对上


def test_bad_points_fall_back_to_headline():
    tr = model({"top": [{"refs": [1]}, {"refs": [2]}, {"refs": [3]}, {"refs": [4]}]},
               {"points": [{"text": "下跌99%", "refs": [1]},                 # 数字没有依据
                           {"text": "两件事拼在一起", "refs": [2, 3]},       # 跨事件
                           {"text": "没有依据", "refs": [77]}],
                "categories": {"💰 金融": "上涨88%"}})
    points, _, cats, _ = ai.summarize(CFG, arts(), transport=tr)
    assert points == [{"text": f"事件{c}", "refs": [i]} for i, c in enumerate("ABCD", 1)]
    assert cats == {}


def test_number_grounding():
    assert ai._grounded("跌1.62%，共2,320亿", "下跌 1.62％ 规模2320亿")
    assert not ai._grounded("跌1.6%", "跌1.62%")


def test_truncated_json_is_an_error_not_news():
    assert ai.parse_summary('{"points": [\n{"text": "甲", "refs": [1]},\n{"text": "乙', 5) == ([], {})
    with pytest.raises(ai.AIError, match="截断"):
        ai.summarize(CFG, arts(2), transport=model('{"points": [{"text": "甲'))


def test_unusable_selection_uses_local_order():
    tr = model("抱歉", {"points": [{"text": "事件A", "refs": [1]}], "categories": {}})
    points, _, _, choice = ai.summarize(CFG, arts(), transport=tr)
    assert points == [{"text": "事件A", "refs": [1]}] and choice == {}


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
