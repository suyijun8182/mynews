"""内建和自定义新闻源。并发下载、解析，数据库读写留给调用方。"""
import hashlib
import json
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import httpx

from app import freshrss, fulltext, prefs
from app.config import get_settings

BUILTIN = [dict(id=i, name=n, url=u, category=c, lang=l) for i, n, u, c, l in (
    ("cns-world", "中新网国际", "https://www.chinanews.com.cn/rss/world.xml", "国际大事", "zh"),
    ("bbc-zh", "BBC中文", "https://feeds.bbci.co.uk/zhongwen/simp/rss.xml", "国际大事", "zh"),
    ("dw", "德国之声中文", "https://rss.dw.com/xml/rss-chi-all", "国际大事", "zh"),
    ("rfi", "法广中文", "https://www.rfi.fr/cn/rss", "国际大事", "zh"),
    ("bbc-world", "BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml", "国际大事", "en"),
    ("aljazeera", "Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml", "国际大事", "en"),
    ("france24", "France 24", "https://www.france24.com/en/rss", "国际大事", "en"),
    ("nyt-world", "NYT World", "https://rss.nytimes.com/services/xml/rss/nyt/World.xml", "国际大事", "en"),
    ("scmp", "SCMP", "https://www.scmp.com/rss/91/feed", "国际大事", "en"),
    ("cns-top", "中新网要闻", "https://www.chinanews.com.cn/rss/importnews.xml", "国内大事", "zh"),
    ("cns-china", "中新网国内", "https://www.chinanews.com.cn/rss/china.xml", "国内大事", "zh"),
    ("cns-finance", "中新网财经", "https://www.chinanews.com.cn/rss/finance.xml", "财经", "zh"),
    ("wallstreetcn", "华尔街见闻", "https://dedicated.wallstreetcn.com/rss.xml", "财经", "zh"),
    ("bloomberg", "Bloomberg Markets", "https://feeds.bloomberg.com/markets/news.rss", "财经", "en"),
    ("cnbc", "CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html", "财经", "en"),
    ("ft", "FT", "https://www.ft.com/rss/home", "财经", "en"),
    ("nyt-business", "NYT Business", "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml", "财经", "en"),
    ("fed", "美联储", "https://www.federalreserve.gov/feeds/press_all.xml", "财经", "en"),
    ("ithome", "IT之家", "https://www.ithome.com/rss/", "科技", "zh"),
    ("tmtpost", "钛媒体", "https://www.tmtpost.com/rss.xml", "科技", "zh"),
    ("solidot", "Solidot", "https://www.solidot.org/index.rss", "科技", "zh"),
    ("techcrunch", "TechCrunch", "https://techcrunch.com/feed/", "科技", "en"),
    ("verge", "The Verge", "https://www.theverge.com/rss/index.xml", "科技", "en"),
    ("ars", "Ars Technica", "https://feeds.arstechnica.com/arstechnica/index", "科技", "en"),
)]
SINA = dict(id="sina-7x24", name="新浪财经", kind="sina", category="财经", lang="zh",
            url="https://zhibo.sina.com.cn/api/zhibo/feed")
BUILTIN.append(SINA)
STATUS: dict[str, dict] = {}


def enabled(cfg=None):
    cfg = cfg if cfg is not None else prefs.get("feeds")
    return [f for f in BUILTIN if f["id"] not in cfg["off"]] + cfg["custom"]


def _date(raw, now):
    if not raw:
        return None
    try:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=get_settings().zone)
        return min(now, int(dt.timestamp()))
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def parse(xml: str, source: dict, now: int) -> list[dict]:
    xml = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", xml)
    if "<!ENTITY" in xml.upper():
        raise fulltext.FetchError("订阅源包含 ENTITY 声明")
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        root = ET.fromstring(re.sub(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[\da-fA-F]+;)", "&amp;", xml))
    kind = root.tag.split("}")[-1]
    if kind not in ("rss", "RDF", "feed"):
        raise fulltext.FetchError("无法识别的订阅格式")

    def field(item, *names):
        for name in names:
            node = item.find("{*}" + name)
            if node is not None:
                value = "".join(node.itertext()).strip()
                if value:
                    return value
        return ""

    out = []
    for item in root.findall(".//{*}" + ("entry" if kind == "feed" else "item")):
        title = freshrss.clean_text(field(item, "title"), 500)
        link = next((x.get("href") for x in item.findall("{*}link") if x.get("href") and x.get("rel", "alternate") == "alternate"), "")
        url = freshrss.safe_url(link or field(item, "link"))
        published = _date(field(item, "pubDate", "published", "date", "updated"), now)
        if not title or not url or (published is not None and published < now - 86400):
            continue
        out.append({"id": "rss:" + hashlib.sha1(url.encode()).hexdigest(), "title": title, "url": url,
                    "source": source["name"], "category": source["category"], "published": published, "crawled": now,
                    "summary": freshrss.clean_text(field(item, "description", "summary", "encoded", "content"))})
    return out


def _sina(client, now, first):
    """新浪财经 7×24 按北京时间倒序排列，首次多取一些供早间播报。"""
    beijing = timezone(timedelta(hours=8))
    since = now - (12 if first else 2) * 3600
    out = []
    for page in range(1, 5):
        url = f"{SINA['url']}?page={page}&page_size=50&zhibo_id=152&tag_id=0&dire=f&dpc=1"
        raw = fulltext.download(client, url, json_feed=True)
        try:
            items = json.loads(raw)["result"]["data"]["feed"]["list"]
            if not isinstance(items, list):
                raise ValueError
        except (ValueError, KeyError, TypeError) as e:
            raise fulltext.FetchError("JSON 格式错误") from e
        if not items:
            break
        for item in items:
            dt = datetime.fromisoformat(item["create_time"]).replace(tzinfo=beijing)
            published = min(now, int(dt.timestamp()))
            if published < since:
                return out
            tags = item.get("tag") or []
            if isinstance(tags, str):
                try:
                    tags = json.loads(tags)
                except ValueError:     # 也有直接拼成字符串的标签
                    pass
            names = " ".join(str(t.get("name", t) if isinstance(t, dict) else t) for t in tags) if isinstance(tags, list) else str(tags)
            if "观点" in names:
                continue
            text = freshrss.clean_text(item.get("rich_text"), 2000)
            if not text:
                continue
            head = re.search(r"【([^】]+)】", text)
            if head:
                title = head[1].strip()[:500]
                body = text[:head.start()] + text[head.end():]
            else:
                title = re.split(r"[。！？]|(?<!\d)\.(?=\s|$)", text, 1)[0][:60].strip()
                body = text[len(title):].lstrip(" 。！？.")
            if not title:
                continue
            link = freshrss.safe_url(item.get("docurl"))
            key = link or "sina:" + str(item["id"])
            out.append({"id": "rss:" + hashlib.sha1(key.encode()).hexdigest(), "title": title, "url": link,
                        "source": SINA["name"], "category": "国际大事" if "国际" in names else "财经",
                        "published": published, "crawled": now, "summary": freshrss.clean_text(body, 400)})
    return out


def fetch(now: int, cfg=None, transport=None, *, known=None, on_error=None) -> list[dict]:
    sources = enabled(cfg)
    if not sources:
        return []
    with httpx.Client(timeout=fulltext.TIMEOUT, trust_env=False, transport=transport,
                      headers={"User-Agent": "Mozilla/5.0 (compatible; mynews)"}) as client:
        def one(source):
            try:
                if source is SINA:
                    return _sina(client, now, SINA["name"] not in (known or ())), ""
                xml = fulltext.download(client, source["url"], xml=True, custom="id" not in source)
                return parse(xml, source, now), ""
            except ET.ParseError:
                return [], "XML 格式错误"
            except Exception as e:  # 第三方异常可能包含完整网址和令牌
                return [], str(e).split("?")[0][:100] if isinstance(e, fulltext.FetchError) else type(e).__name__

        out = []
        with ThreadPoolExecutor(8) as pool:
            for source, (items, error) in zip(sources, pool.map(one, sources)):
                STATUS[source["name"]] = {"ok": not error, "count": len(items), "error": error, "ts": int(time.time())}
                if error and on_error:
                    on_error(source["name"], error)
                out.extend(items)
        return out
