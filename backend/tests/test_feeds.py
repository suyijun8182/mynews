"""订阅解析、受限下载和跨源去重，全程使用本地样例。"""
import hashlib
import json
import xml.etree.ElementTree as ET
from datetime import datetime

import httpx
import pytest

from app import digest, feeds, fulltext, prefs
from app.models import Article
from fake import FakeFreshRSS, item
from test_digest import TZ, ts
from test_summary import dns

NOW = ts(2026, 12, 20, 10, 30)
SRC = {"name": "自建源", "url": "http://rsshub:1200/feed?key=secret", "category": "财经"}
URL = "https://example.com/a?x=1&y=2"
RSS = f"""<rss><channel><item><title><![CDATA[<img onerror=bad>标题]]></title>
<link>{URL}</link><description>&lt;b&gt;摘\x03要&lt;/b&gt;</description>
<pubDate>Sun, 20 Dec 2026 02:00:00 GMT</pubDate></item></channel></rss>"""
FETCH = feeds.fetch


def test_rss_clean_and_repair():
    a, = feeds.parse(RSS, SRC, NOW)
    assert a["title"] == "标题" and a["summary"] == "摘要" and a["url"] == URL
    assert a["published"] == NOW - 1800 and a["id"] == "rss:" + hashlib.sha1(URL.encode()).hexdigest()
    for bad in (RSS.replace(URL, "javascript:x"), RSS.replace("标题", ""), RSS.replace("20 Dec", "19 Dec")):
        assert not feeds.parse(bad, SRC, NOW)
    with pytest.raises(ET.ParseError):
        feeds.parse("<rss><item>", SRC, NOW)
    with pytest.raises(fulltext.FetchError, match="ENTITY"):
        feeds.parse('<!DOCTYPE rss [<!ENT\x00ITY x "abc">]><rss/>', SRC, NOW)


def test_atom_and_rdf():
    a, = feeds.parse("""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>快讯</title>
      <link href="https://x/self" rel="self"/><link href="https://x/a"/><content>内容</content>
      <updated>2026-12-21T00:00:00Z</updated></entry></feed>""", SRC, NOW)
    assert a["published"] == NOW and a["url"] == "https://x/a" and a["summary"] == "内容"
    b, = feeds.parse("""<rdf:RDF xmlns:rdf="urn:rdf" xmlns="urn:rss" xmlns:dc="urn:dc"><item>
      <title>标题</title><link>http://x</link><dc:date>2026-12-20T10:00:00</dc:date></item></rdf:RDF>""", SRC, NOW)
    assert b["published"] == NOW - 1800


def test_download_all_and_errors(monkeypatch):
    dns(monkeypatch, {"rsshub": "10.0.0.4", "internal": "127.0.0.1"})
    seen = []

    def handler(req):
        assert req.url.host == "10.0.0.4" and req.headers["host"] == "rsshub:1200"
        seen.append(req.url.path)
        if req.url.path == "/redirect":
            return httpx.Response(302, headers={"location": "http://internal/private"})
        if req.url.path == "/bad":
            raise httpx.ReadError(str(req.url))
        return httpx.Response(200, content=RSS.encode("gbk"), headers={"content-type": "application/rss+xml; charset=gbk"})

    cfg = {"off": [f["id"] for f in feeds.BUILTIN], "custom": [
        SRC, *[{**SRC, "name": k, "url": SRC["url"].replace("feed", k)} for k in ("redirect", "bad")]]}
    a, = FETCH(NOW, cfg, httpx.MockTransport(handler))
    assert a["title"] == "标题" and len(seen) == 3 and feeds.STATUS["自建源"]["count"] == 1
    assert "公网" in feeds.STATUS["redirect"]["error"] and not feeds.STATUS["bad"]["ok"]
    assert "secret" not in str(feeds.STATUS)
    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(fulltext.FetchError):
            fulltext.download(c, SRC["url"], xml=True)
        with pytest.raises(fulltext.FetchError):
            fulltext.download(c, SRC["url"], custom=True)
    raw = '<?xml version="1.0" encoding="gb2312"?><rss>新闻</rss>'.encode("gbk")
    assert "新闻" in fulltext._decode(raw, "text/xml", xml=True)
    assert "新闻" in fulltext._decode(raw.replace(b"gb2312", b"utf-8"), "text/xml; charset=gbk", xml=True)


def test_first_fetch_duplicates_and_categories(db, monkeypatch):
    prefs.put(db, "freshrss", {"categories": ["科技"]})
    db.commit()
    xml = RSS.replace("</channel>", "<item><title>无日期</title><link>https://x/b</link></item></channel>")
    monkeypatch.setattr(feeds, "fetch", lambda now, **kw: feeds.parse(xml, SRC, now))
    digest.gather(db, NOW - 86400, now=NOW)
    assert sorted(a.crawled for a in db.query(Article)) == [NOW - 86400, NOW - 1800]
    xml = xml.replace("https://x/b", "https://x/c")
    fake = FakeFreshRSS([item(1, NOW, url=URL), item(2, NOW, url="https://x/d")])
    digest.gather(db, NOW - 86400, client=fake.client(), now=NOW + 1)
    assert db.query(Article).count() == 4
    assert db.query(Article).filter_by(url="https://x/c").one().crawled == NOW + 1
    assert len(digest.collect(db, NOW - 86400, NOW + 2)) == 4
    xml = xml.replace("https://x/c", "https://x/d")
    digest.gather(db, NOW - 86400, now=NOW + 2)
    assert db.query(Article).count() == 4


def test_unselected_fresh_does_not_block_builtin(db, monkeypatch):
    prefs.put(db, "freshrss", {"categories": ["科技"]})
    db.commit()
    monkeypatch.setattr(feeds, "fetch", lambda now, **kw: feeds.parse(RSS, feeds.BUILTIN[0], now))
    client = FakeFreshRSS([item(1, NOW, cat="财经", url=URL)]).client()
    digest.gather(db, NOW - 86400, client=client, now=NOW)
    a, = digest.collect(db, NOW - 86400, NOW + 1)
    assert a.id.startswith("rss:") and a.url == URL and a.category == "国际大事"


def test_same_batch_only_selected_links_block_duplicates(db):
    prefs.put(db, "freshrss", {"categories": ["科技"]})
    db.commit()
    client = FakeFreshRSS([item(1, NOW, cat="财经", url=URL), item(2, NOW - 1, cat="科技", url=URL),
                           item(3, NOW - 2, cat="科技", url=URL)]).client()
    digest.sync(db, NOW - 86400, client, NOW)
    a, = digest.collect(db, NOW - 86400, NOW + 1)
    assert a.title == "新闻标题 2" and a.url == URL


def test_manual_preview_includes_current_poll(db, monkeypatch):
    monkeypatch.setattr(feeds, "fetch", lambda now, **kw: feeds.parse(RSS, SRC, now))
    digest.gather(db, NOW - 86400, now=NOW)
    db.commit()
    monkeypatch.setattr(feeds, "fetch", lambda now, **kw: feeds.parse(RSS.replace(URL, "https://x/new"), SRC, now))
    data = digest.preview(db, now=NOW + 60)
    assert data["total"] == 2 and data["sections"][0]["items"][0]["url"] == "https://x/new"


SINA_CFG = {"off": [f["id"] for f in feeds.BUILTIN if f["id"] != "sina-7x24"], "custom": []}


def sina_item(i, age, text="市场开盘。今日走势", tags=(), link=""):
    return {"id": i, "create_time": datetime.fromtimestamp(NOW - age, TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "rich_text": text, "tag": tags, "docurl": link}


def test_sina_paging_and_first_fetch(db, monkeypatch):
    dns(monkeypatch, {"zhibo.sina.com.cn": "8.8.8.8"})
    intl = [{"name": "国际"}]
    pages = [[sina_item(1, 300, "【油价回升】<b>涨</b>" + "幅" * 410, intl, URL),
              sina_item(2, 600, tags=json.dumps(intl), link="javascript:x"),
              sina_item(3, 7200, tags=[{"name": "观点"}, *intl])],
             [sina_item(4, 7200, "甲" * 70), sina_item(5, 7201)],
             [sina_item(6, 43200), sina_item(7, 43201)]]
    seen = []

    def handler(req):
        assert req.headers["host"] == "zhibo.sina.com.cn" and req.url.path == "/api/zhibo/feed"
        page = int(req.url.params["page"])
        assert req.url.query.decode() == f"page={page}&page_size=50&zhibo_id=152&tag_id=0&dire=f&dpc=1"
        seen.append(page)
        return httpx.Response(200, json={"result": {"data": {"feed": {"list": pages[page - 1]}}}})

    def fetch(now, **kwargs):
        return FETCH(now, SINA_CFG, httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(feeds, "fetch", fetch)
    digest.gather(db, NOW - 86400, now=NOW)
    assert seen == [1, 2, 3] and feeds.STATUS["新浪财经"]["count"] == 5
    a, b, c, d, e = digest.collect(db, NOW - 86400, NOW + 1)
    assert a.title == "油价回升" and a.summary.startswith("涨 幅") and len(a.summary) == 400
    assert a.category == b.category == "国际大事" and a.url == URL and a.crawled == NOW - 300
    assert a.id == "rss:" + hashlib.sha1(URL.encode()).hexdigest()
    assert b.id == "rss:" + hashlib.sha1(b"sina:2").hexdigest() and not b.url
    assert (b.title, b.summary) == ("市场开盘", "今日走势")
    assert c.category == "财经" and len(c.title) == 60 and c.summary == "甲" * 10
    assert d.published == NOW - 7201 and e.published == NOW - 43200
    db.commit()
    seen.clear()
    digest.gather(db, NOW - 86400, now=NOW)
    assert seen == [1, 2] and feeds.STATUS["新浪财经"]["count"] == 3
    pages[:] = [[sina_item(i, i * 60)] for i in range(1, 6)]
    seen.clear()
    assert len(fetch(NOW, known=set())) == 4 and seen == [1, 2, 3, 4]


def test_gather_logs_current_failures_without_query(db, monkeypatch, capsys):
    cfg = {**SINA_CFG, "custom": [SRC, {**SRC, "name": "正常源", "url": "https://example.com/rss"}]}

    def download(client, url, **kwargs):
        if kwargs.get("json_feed"):
            return "{"
        if url == SRC["url"]:
            raise fulltext.FetchError("读取失败\n" + url)
        return RSS

    monkeypatch.setattr(fulltext, "download", download)
    monkeypatch.setattr(feeds, "fetch", lambda now, **kw: FETCH(now, cfg, **kw))
    digest.gather(db, NOW - 86400, now=NOW)
    assert capsys.readouterr().out.splitlines() == [
        "[feeds] 新浪财经 失败：JSON 格式错误",
        "[feeds] 自建源 失败：读取失败 http://rsshub:1200/feed",
    ]
    assert db.query(Article).one().source == "正常源"
    # 关闭失败源后，之前保留在状态表里的错误不能重打。
    cfg["off"] = [f["id"] for f in feeds.BUILTIN]
    cfg["custom"] = cfg["custom"][1:]
    digest.gather(db, NOW - 86400, now=NOW + 60)
    assert not capsys.readouterr().out


@pytest.mark.parametrize("raw", ["{", "{}", '{"result":{"data":{"feed":{"list":null}}}}'])
def test_sina_bad_json_isolated(monkeypatch, raw):
    dns(monkeypatch, {"zhibo.sina.com.cn": "8.8.8.8", "rsshub": "10.0.0.4"})

    def handler(req):
        if req.url.host == "10.0.0.4":
            return httpx.Response(200, text=RSS)
        return httpx.Response(200, text=raw, headers={"content-type": "application/json"})

    tr = httpx.MockTransport(handler)
    article, = FETCH(NOW, {**SINA_CFG, "custom": [SRC]}, tr)
    assert article["source"] == SRC["name"] and not feeds.STATUS["新浪财经"]["ok"]
    assert "JSON" in feeds.STATUS["新浪财经"]["error"]
    with httpx.Client(transport=tr) as c:
        for opts in ({}, {"xml": True, "custom": True}):
            with pytest.raises(fulltext.FetchError):
                fulltext.download(c, feeds.SINA["url"], **opts)
