"""抓取新闻原文：给 AI 总结提供正文依据。只用标准库 + httpx；任何一篇失败都只是回退到 RSS 摘要。

链接来自订阅源，不可信：只连公网地址（先解析域名，再固定连接到检查过的 IP，防止指到内网），
每次跳转都重新检查，并限制大小和耗时。
"""
import html
import ipaddress
import json
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.parse import urljoin

import httpx

TIMEOUT = 10.0
TOTAL_TIMEOUT = 20.0          # 单篇总耗时上限，防止对方一点一点地慢慢发
MAX_BYTES = 3_000_000
MAX_REDIRECTS = 4
WORKERS = 6
MIN_CHARS = 80                # 比这还短的多半是占位页或验证页
_SKIP = {"script", "style", "noscript", "nav", "footer", "header", "aside", "form", "button", "select", "svg", "iframe", "template"}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_BLOCK = {"p", "div", "section", "article", "main", "li", "td", "h1", "h2", "h3", "h4", "blockquote", "body"}


# Clash / sing-box 等代理的 fake-ip 网段（RFC 2544 测试保留地址，不会是真实的内网主机）
_FAKE_IP = ipaddress.ip_network("198.18.0.0/15")


class FetchError(RuntimeError):
    pass


def _public_ip(host: str, port: int, allow_private: bool = False) -> str:
    """解析域名并返回要连接的 IP（优先 IPv4）；不是公网地址就拒绝"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise FetchError("域名解析失败") from e
    ips = [str(i[4][0]).split("%", 1)[0] for i in infos]
    ip = next((x for x in ips if ":" not in x), ips[0] if ips else "")
    addr = ipaddress.ip_address(ip) if ip else None
    if addr is None or addr.is_multicast or not (allow_private or addr.is_global or addr in _FAKE_IP):
        raise FetchError("不是公网地址")
    return ip


def _decode(raw: bytes, content_type: str, xml: bool = False) -> str:
    if xml and not re.search(r"charset\s*=", content_type, re.I):
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            return raw.decode("utf-16")
        m = re.search(rb"""<\?xml[^>]*encoding\s*=\s*['"]([\w.-]+)""", raw[:512], re.I)
        content_type = "charset=" + (m.group(1).decode("ascii") if m else "utf-8")
    elif xml:
        content_type = re.sub(r"charset\s*=\s*", "charset=", content_type, flags=re.I)
    m = re.search(r"charset=[\"']?([\w-]+)", content_type, re.I)
    name = m.group(1) if m else ""
    if not name:
        m = re.search(rb"<meta[^>]+charset=[\"']?\s*([\w-]+)", raw[:4096], re.I)
        name = m.group(1).decode("ascii") if m else "utf-8"
    if name.lower() in ("gb2312", "gbk"):
        name = "gb18030"
    try:
        return raw.decode(name, "replace")
    except LookupError:
        return raw.decode("utf-8", "replace")


def download(client: httpx.Client, url: str, *, xml: bool = False, custom: bool = False, json_feed: bool = False) -> str:
    deadline = time.monotonic() + TOTAL_TIMEOUT
    for hop in range(MAX_REDIRECTS + 1):
        if (xml or json_feed) and time.monotonic() > deadline:
            raise FetchError("读取超时")
        try:
            u = httpx.URL(url)
        except httpx.InvalidURL as e:
            raise FetchError("链接格式不对") from e
        local = xml and custom and hop == 0   # 只信任管理员填写的首跳地址
        if u.scheme not in ("http", "https") or not u.host or (not local and u.port not in (None, 80, 443)):
            raise FetchError("不支持的链接")
        ip = _public_ip(u.host, u.port or (443 if u.scheme == "https" else 80), local)
        host = u.netloc.decode("ascii")
        # 连接检查过的 IP，证书仍按原域名校验
        with client.stream("GET", u.copy_with(host=ip), headers={"Host": host},
                           extensions={"sni_hostname": u.raw_host.decode("ascii")}) as r:
            if r.is_redirect:
                url = urljoin(url, r.headers.get("location") or "")
                continue
            if r.status_code != 200:
                raise FetchError(f"HTTP {r.status_code}")
            ctype = r.headers.get("content-type") or ""
            if xml and ctype and not any(t in ctype.lower() for t in ("xml", "html", "text/plain", "octet-stream")):
                raise FetchError("不是 XML 订阅源")
            if json_feed and ctype and ctype.partition(";")[0].strip().lower() not in ("application/json", "text/plain", "text/html"):
                raise FetchError("不是 JSON 订阅源")
            if not xml and not json_feed and ctype and "html" not in ctype.lower():
                raise FetchError("不是网页")
            raw = b""
            for chunk in r.iter_bytes():
                raw += chunk
                if len(raw) > MAX_BYTES:
                    raise FetchError("网页过大")
                if time.monotonic() > deadline:
                    raise FetchError("读取超时")
            return _decode(raw, ctype, xml)
    raise FetchError("跳转次数过多")


class _Parser(HTMLParser):
    """把文字归到最近的块级元素，再按父容器汇总；链接文字多的块（导航、推荐列表）不计"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, int]] = []
        self.blocks: dict[int, dict] = {}
        self.ld: list[str] = []
        self.n = 0
        self._ld = False

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.handle_data("\n")
        if tag in _VOID:
            return
        if tag == "script":
            self._ld = (dict(attrs).get("type") or "").lower() == "application/ld+json"
            if self._ld:
                self.ld.append("")
        self.n += 1
        self.stack.append((tag, self.n))

    def handle_endtag(self, tag):
        if tag == "script":
            self._ld = False
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if self._ld:
            self.ld[-1] += data
            return
        tags = [t for t, _ in self.stack]
        if not data or _SKIP & set(tags):
            return
        chain = [(t, i) for t, i in self.stack if t in _BLOCK]
        if not chain:
            return
        tag, key = chain[-1]
        # <p> 归到它的父容器；直接写在 div 里的文字归到这个 div
        group = chain[-2][1] if tag in ("p", "li", "blockquote", "h2", "h3") and len(chain) > 1 else key
        b = self.blocks.setdefault(key, {"group": group, "text": "", "link": 0})
        b["text"] += data
        if "a" in tags:
            b["link"] += len(data.strip())


def _ld_body(raw: str) -> str:
    try:
        todo = [json.loads(raw)]
    except ValueError:
        return ""
    while todo:
        x = todo.pop()
        if isinstance(x, list):
            todo += x
        elif isinstance(x, dict):
            if isinstance(x.get("articleBody"), str):
                return re.sub(r"<[^>]+>", " ", x["articleBody"])
            todo += [v for v in x.values() if isinstance(v, (list, dict))]
    return ""


def extract(page: str) -> str:
    """网页 HTML → 正文纯文本；找不到像样的正文时返回空字符串"""
    # 有的网站（如环球网）把正文 HTML 转义后放在隐藏的 textarea 里，其余 textarea 都是编号、图片之类的杂项
    hidden: list[str] = []

    def lift(m):
        body = html.unescape(m.group(1))
        if re.search(r"<p[\s>]", body, re.I):
            hidden.append(extract(re.sub(r"(?i)</?textarea[^>]*>", "", body)))
        return " "
    page = re.sub(r"(?is)<textarea[^>]*>(.*?)</textarea>", lift, page)
    p = _Parser()
    p.feed(page)
    p.close()
    groups: dict[int, list[str]] = {}
    for b in p.blocks.values():
        text = re.sub(r"\s+", " ", b["text"]).strip()
        if len(text) >= 10 and b["link"] <= len(text) * 0.4:
            groups.setdefault(b["group"], []).append(text)
    found = [" ".join(v) for v in groups.values()] + [re.sub(r"\s+", " ", _ld_body(x)).strip() for x in p.ld] + hidden
    best = max(found, key=len, default="")
    return best if len(best) >= MIN_CHARS else ""


def fetch_many(urls: list[str], limit: int, transport=None) -> dict[str, str]:
    """并发抓取，返回 {链接: 正文前 limit 字}；失败的不在结果里，原因写进日志"""
    urls = list(dict.fromkeys(u for u in urls if u))
    if not urls:
        return {}
    out, failed = {}, []
    with httpx.Client(timeout=TIMEOUT, transport=transport, trust_env=False,
                      headers={"User-Agent": "Mozilla/5.0 (compatible; mynews)", "Accept": "text/html"}) as client:
        def one(url):
            try:
                text = extract(download(client, url))
                return url, text, "" if text else "没有找到正文"
            except (FetchError, httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
                return url, "", str(e)[:80] if isinstance(e, FetchError) else type(e).__name__
        with ThreadPoolExecutor(WORKERS) as pool:
            for url, text, err in pool.map(one, urls):
                if text:
                    out[url] = text[:limit]
                else:
                    failed.append(f"{httpx.URL(url).host if '://' in url else url[:40]}（{err}）")
    print(f"[fulltext] 抓到原文 {len(out)}/{len(urls)} 篇" + (f"；失败：{'、'.join(failed)}" if failed else ""), flush=True)
    return out
