"""订阅解析、受限下载和跨源去重，全程使用本地样例。"""
import hashlib
import xml.etree.ElementTree as ET

import httpx
import pytest

from app import digest, feeds, fulltext, prefs
from app.models import Article
from fake import FakeFreshRSS, item
from test_digest import ts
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
    monkeypatch.setattr(feeds, "fetch", lambda now: feeds.parse(xml, SRC, now))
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
    monkeypatch.setattr(feeds, "fetch", lambda now: feeds.parse(RSS, feeds.BUILTIN[0], now))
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
    monkeypatch.setattr(feeds, "fetch", lambda now: feeds.parse(RSS, SRC, now))
    digest.gather(db, NOW - 86400, now=NOW)
    db.commit()
    monkeypatch.setattr(feeds, "fetch", lambda now: feeds.parse(RSS.replace(URL, "https://x/new"), SRC, now))
    data = digest.preview(db, now=NOW + 60)
    assert data["total"] == 2 and data["sections"][0]["items"][0]["url"] == "https://x/new"
