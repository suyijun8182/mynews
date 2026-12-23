"""早报 / 午间报 / 晚报：划时间窗口 → 同步新闻源 → 分类与本地精选 → （可选）AI 选题、抓原文、总结 → 存成一期 → 按渠道排版拆分推送。

时间窗口按文章入库时间算：
- 早报 / 午间报 / 晚报：从上一个已开启的推送时间到本次推送时间。三期都开时，早报覆盖前一天 20:00～今天 08:00，
  午间报覆盖 08:00～12:00，晚报覆盖 12:00～20:00；只开一个时覆盖 24 小时。
- 立即推送：从上一期的结束时间到现在（最多往前 24 小时）。
同一篇文章只推一次：进了某一期就记下 first_issue，之后各期都跳过它（网页预览不记）。

一期保存全部报道、本地分类精选及可选的 AI 总结；推送每个类别最多 8 件事（开启 AI 时附今日要点与分类总结）。
"""
import json
import re
import secrets
import time
from datetime import datetime, timedelta

from sqlalchemy import delete, select

from app import ai, feeds, freshrss, highlights, notify, prefs
from app.config import get_settings
from app.models import Article, Delivery, Issue, Setting

KIND_NAME = {"morning": "早报", "noon": "午间报", "evening": "晚报", "manual": "即时推送", "flash": "播报"}
WEEKDAY = "一二三四五六日"
UNCATEGORIZED = "未分类"
MANUAL_MAX = 86400


def upgrade(db):
    """只在首次启用快讯时调整三报。没开 AI 的老用户仍按原时间收报。"""
    if db.get(Setting, "flash") is not None:
        return
    if db.get(Setting, "freshrss") is None or prefs.get("ai")["enabled"]:
        prefs.raw_set(db, "schedule", {**prefs.get("schedule"), **{k + "_on": False for k in prefs.EDITIONS}})
    prefs.raw_set(db, "flash", prefs.DEFAULTS["flash"])
    db.commit()


def has_fresh():
    fr = prefs.get("freshrss")
    return bool(fr["url"] and fr["username"] and fr["api_password"])


def has_source():
    return has_fresh() or bool(feeds.enabled())


def _tz():
    return get_settings().zone


def _at(day: datetime, hm: str) -> datetime:
    h, m = (int(x) for x in hm.split(":"))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def slots(sched: dict) -> list[str]:
    """已开启的推送时间（HH:MM），去重排序"""
    out = {sched[k] for k in prefs.EDITIONS if sched.get(k + "_on") and sched.get(k)}
    return sorted(out)


def window(kind: str, now: float | None = None, sched: dict | None = None, last_end: int | None = None) -> tuple[int, int]:
    """一期覆盖的时间段 [start, end)（秒）"""
    now = now or time.time()
    if kind == "manual":
        start = max(int(last_end or 0), int(now) - MANUAL_MAX)
        return start, int(now)
    sched = sched or prefs.get("schedule")
    cur = datetime.fromtimestamp(now, _tz())
    end = _at(cur, sched[kind])
    if end > cur + timedelta(minutes=5):   # 补发昨天错过的那一期时，end 落在今天会是未来
        end -= timedelta(days=1)
    times = slots(sched) or [sched[kind]]
    prev = max(t for t in (_at(end - timedelta(days=d), hm) for d in (0, 1) for hm in times) if t < end)
    return int(prev.timestamp()), int(end.timestamp())


def sync(db, since: int, client: freshrss.Client | None = None, now=None) -> int:
    """把 since 之后进入 FreshRSS 的文章存进本地缓存，返回新增条数"""
    cfg = prefs.get("freshrss")
    own = client is None
    try:
        client = client or freshrss.Client(cfg["url"], cfg["username"], cfg["api_password"])
        items = client.items_since(since)
    except freshrss.FreshRSSError:
        raise
    except Exception as e:  # 地址错误或服务端返回的条目格式异常
        raise freshrss.FreshRSSError(f"读取 FreshRSS 失败：{type(e).__name__}") from e
    finally:
        if own and client is not None:
            client.close()
    return _store(db, items, int(now if now is not None else time.time()))


def _store(db, items, now):
    if not items:
        return 0
    have = {}
    for i in range(0, len(items), 500):
        have.update((a.id, a) for a in db.scalars(select(Article).where(Article.id.in_([x["id"] for x in items[i:i + 500]]))))
    pending = {}
    for x in items:
        old = have.get(x["id"])
        if old is None:
            pending[x["id"]] = x
        elif old.first_issue is None:      # 还没推过：标题、摘要、分类跟着源站更新；入库时间不动，免得跑到别的窗口
            for k, v in x.items():
                if k not in ("id", "crawled"):
                    setattr(old, k, v)
    db.flush()
    if not pending:
        return 0

    # 先更新旧文章的分类。库里和本批次中，只有会被收录的文章才占用链接。
    chosen = prefs.get("freshrss").get("categories") or []
    recent = select(Article.id, Article.url, Article.category, Article.categories).where(Article.crawled >= now - 172800)
    links = {a.url for a in db.execute(recent) if a.url and _category(a, chosen)}
    new = 0
    for x in pending.values():
        if x["url"] in links:
            continue
        a = Article(**x)
        if a.url and _category(a, chosen):
            links.add(a.url)
        db.add(a)
        new += 1
    db.flush()
    return new


def gather(db, since, client=None, strict=True, now=None):
    def failed(name, error):
        # 只记录本轮失败，避免网址查询参数和换行进入日志。
        name = " ".join(name.partition("?")[0].split())
        reason = " ".join(str(error).partition("?")[0].split())[:120]
        print(f"[feeds] {name} 失败：{reason}", flush=True)

    now = int(now if now is not None else time.time())
    if client is not None or has_fresh():
        try:
            sync(db, since, client, now)
        except freshrss.FreshRSSError as e:
            failed("FreshRSS", e)
            if strict:
                raise
    known = set(db.scalars(select(Article.source).where(Article.id.like("rss:%")).distinct()))
    items = feeds.fetch(now, known=known, on_error=failed)
    if items:
        for x in items:
            if x["source"] not in known:
                x["crawled"] = x["published"] if x["published"] is not None else now - 86400
        _store(db, items, now)


def _category(a: Article, chosen: list[str]) -> str:
    """文章归到哪个分类：有多个分类时，优先归到用户勾选的；一个都没勾中返回空"""
    if a.id.startswith("rss:"):
        return a.category
    cats = json.loads(a.categories) if a.categories else [a.category or UNCATEGORIZED]
    return next((c for c in cats if not chosen or c in chosen), "")


def collect(db, start: int, end: int) -> list[Article]:
    """窗口内所选分类的全部未推文章；事件去重仅用于精选，不删网页版文章。"""
    cats = prefs.get("freshrss").get("categories") or []
    rows = db.scalars(select(Article).where(Article.crawled >= start, Article.crawled < end, Article.first_issue.is_(None))
                      .order_by(Article.crawled.desc(), Article.id.desc())).all()
    out = []
    for a in rows:
        if _category(a, cats):
            out.append(a)
    return out


def recent(db, hours: int = 24) -> list[dict]:
    """最近收到的文章（不管推没推过），按分类分组；测试 AI 总结用"""
    chosen = prefs.get("freshrss").get("categories") or []
    rows = db.scalars(select(Article).where(Article.crawled >= int(time.time()) - hours * 3600).order_by(Article.crawled.desc())).all()
    return group([a for a in rows if _category(a, chosen)])


def _item(a: Article) -> dict:
    return {"id": a.id, "title": a.title, "url": a.url or "", "source": a.source or "", "summary": a.summary or "",
            "crawled": a.crawled, "published": a.published}


def group(articles: list[Article]) -> list[dict]:
    """按分类分组：文章多的分类在前，同样多按名字"""
    chosen = prefs.get("freshrss").get("categories") or []
    by: dict[str, list] = {}
    for a in articles:
        by.setdefault(_category(a, chosen) or a.category or UNCATEGORIZED, []).append(_item(a))
    return [{"category": k, "items": v} for k, v in sorted(by.items(), key=lambda kv: (-len(kv[1]), kv[0]))]


def _format_ai_points(points: list[dict], picked: list[dict]) -> list[dict]:
    return [{**{k: p[k] for k in ("theme", "title", "text", "why") if p.get(k)}, "refs": [{"title": picked[r - 1]["title"], "url": picked[r - 1]["url"]}
                                         for r in p["refs"]]} for p in points]


def _ai_articles(sections: list[dict], end: int) -> list[dict]:
    """喂给 AI 的文章：每件事只留一篇代表报道，各分类内按本地排序"""
    rows = {str(x.get("id")): {**x, "category": s.get("category") or UNCATEGORIZED} for s in sections for x in s.get("items") or []}
    return [rows[str(h["id"])] for s in highlights.select(sections, end, None) for h in s["items"]]


def _apply_choice(sections: list[dict], end: int, picked: list[dict], choice: dict[str, list[int]]) -> list[dict]:
    """分类精选改用 AI 的选题和顺序，不足 8 条的按本地排序补齐"""
    local = {s["category"]: s["items"] for s in highlights.select(sections, end)}
    out = []
    for s in highlights.select(sections, end, None):
        rank = {str(picked[r - 1]["id"]): i for i, r in enumerate(choice.get(s["category"]) or [])}
        for x in local.get(s["category"], []):     # 没选上的按本地精选（已分散来源）补齐
            rank.setdefault(str(x["id"]), len(rank))
        items = sorted(s["items"], key=lambda x: rank.get(str(x["id"]), len(rank)))
        out.append({**s, "items": items[:highlights.PER_CATEGORY]})
    return out


def build(db, kind: str, start: int, end: int, ai_transport=None) -> dict:
    """生成一期的内容（不存库）：{kind, window, total, sections, highlights, ai_points, ai_brief, ai_error}"""
    # 手动检查要包含刚刚抓到的订阅，定时三报仍用左闭右开的窗口。
    arts = collect(db, start, end + 1 if kind == "manual" else end)
    data = {"kind": kind, "window_start": start, "window_end": end, "total": len(arts),
            "sections": group(arts), "ai_points": None, "ai_brief": None, "ai_categories": None, "ai_error": None,
            "_ids": [a.id for a in arts]}
    data["highlights"] = highlights.select(data["sections"], end)
    cfg = prefs.get("ai")
    if cfg.get("enabled") and arts:
        try:
            points, picked, brief, choice = ai.summarize(cfg, _ai_articles(data["sections"], end), transport=ai_transport)
            data["highlights"] = _apply_choice(data["sections"], end, picked, choice)
            data["ai_points"] = _format_ai_points(points, picked) or None
            data["ai_brief"] = brief or None
        except ai.AIError as e:
            data["ai_error"] = str(e)[:300]
    return data


def save(db, data: dict) -> Issue:
    """存成一期，并把这些文章标记为已推过"""
    payload = {"sections": data["sections"], "highlights": data.get("highlights")}
    for key in ("ai_brief", "broadcast"):
        if data.get(key):
            payload[key] = data[key]
    it = Issue(kind=data["kind"], window_start=data["window_start"], window_end=data["window_end"],
               created=int(time.time()), total=data["total"],
               content=json.dumps(payload, ensure_ascii=False),
               ai_points=json.dumps(data["ai_points"], ensure_ascii=False) if data["ai_points"] is not None else None,
               ai_error=data["ai_error"], token=secrets.token_urlsafe(12), status="pending" if data["total"] else "empty")
    db.add(it)
    db.flush()
    ids = data.get("_ids") or []
    for i in range(0, len(ids), 500):
        db.query(Article).filter(Article.id.in_(ids[i:i + 500])).update({Article.first_issue: it.id}, synchronize_session="evaluate")
    return it


def issue_dict(it: Issue, with_token: bool = False) -> dict:
    content = json.loads(it.content or "{}")
    sections = content.get("sections") or []
    broadcast = content.get("broadcast")
    if broadcast:
        broadcast.pop("threads", None)     # 主线只供下期接续
    out = {"id": it.id, "kind": it.kind, "window_start": it.window_start, "window_end": it.window_end,
           "created": it.created, "total": it.total, "sections": sections,
           "highlights": content.get("highlights") if content.get("highlights") is not None else highlights.select(sections, it.window_end),
           "ai_points": json.loads(it.ai_points) if it.ai_points else None,
           "broadcast": None if content.get("ai_brief") else broadcast,
           "ai_brief": content.get("ai_brief") or None,              # 总览和主题；0.1.6 及以前的期没有
           "ai_categories": content.get("ai_categories") or None,    # 只有旧的期才有
           "ai_error": it.ai_error, "status": it.status, "has_previous": bool(content.get("previous"))}
    if with_token:
        out["token"] = it.token
    return out


def _summary_of(it: Issue, content: dict) -> dict:
    return {"ai_points": it.ai_points, "ai_error": it.ai_error,
            "ai_brief": content.get("ai_brief"), "ai_categories": content.get("ai_categories"), "highlights": content.get("highlights")}


def restore_summary(db, it: Issue) -> dict:
    """换回重新生成之前的总结；再点一次又换回来"""
    content = json.loads(it.content or "{}")
    prev = content.get("previous")
    if not prev:
        return issue_dict(it)
    content["previous"] = _summary_of(it, content)
    it.ai_points, it.ai_error = prev["ai_points"], prev["ai_error"]
    for k in ("ai_brief", "ai_categories", "highlights"):
        if prev.get(k) is None:
            content.pop(k, None)
        else:
            content[k] = prev[k]
    it.content = json.dumps(content, ensure_ascii=False)
    db.commit()
    return issue_dict(it)


def summarize_issue(db, it: Issue, ai_transport=None) -> dict:
    """对已生成的一期手动执行 / 刷新 AI 总结并写回数据库"""
    content = json.loads(it.content or "{}")
    sections = content.get("sections") or []
    articles = _ai_articles(sections, it.window_end)
    if not articles:
        return issue_dict(it)
    points, picked, brief, choice = ai.summarize(prefs.get("ai"), articles, transport=ai_transport)
    content["previous"] = _summary_of(it, content)
    content["highlights"] = _apply_choice(sections, it.window_end, picked, choice)
    fmt_points = _format_ai_points(points, picked)
    it.ai_points = json.dumps(fmt_points, ensure_ascii=False) if fmt_points else None
    it.ai_error = None
    content["ai_brief"] = brief
    content.pop("ai_categories", None)
    it.content = json.dumps(content, ensure_ascii=False)
    db.commit()
    return issue_dict(it)


# ---------------- 排版与拆分 ----------------
def headline(d: dict) -> str:
    when = datetime.fromtimestamp(d["window_end"], _tz())
    if d.get("broadcast"):
        hours = (d["broadcast"].get("gap") or 0) // 3600
        gap = f"（距上一期 {hours} 小时）" if hours else ""
        return f"新闻播报 · {when.month}月{when.day}日 周{WEEKDAY[when.weekday()]} {when:%H:%M}{gap}"
    if d["kind"] == "flash" and not d.get("ai_brief"):
        return f"快讯 · {when.month}月{when.day}日 {when:%H:%M}"
    return f"我的新闻 · {KIND_NAME.get(d['kind'], d['kind'])} · {when.month}月{when.day}日 周{WEEKDAY[when.weekday()]}"


def public_link(d: dict, token: str | None) -> str:
    base = (prefs.get("site").get("public_url") or "").strip().rstrip("/")
    return f"{base}/i/{d['id']}?t={token}" if base and token and d.get("id") else ""


def _esc(s: str, fmt: str) -> str:
    if fmt == "html":
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if fmt == "slack":
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if fmt == "md":
        return re.sub(r"([\[\]])", r"\\\1", s)
    return s


def _link(title: str, url: str, fmt: str) -> str:
    t = _esc(title, fmt)
    if not url:
        return t
    if fmt == "html":
        return f'<a href="{url.replace(chr(34), "%22")}">{t}</a>'
    if fmt == "md":
        return f"[{t}]({url.replace(')', '%29').replace(' ', '%20')})"
    if fmt == "slack":
        return f"<{url.replace('|', '%7C').replace('>', '%3E')}|{t}>"
    return t


def _bold(s: str, fmt: str) -> str:
    return {"html": f"<b>{_esc(s, fmt)}</b>", "md": f"**{s}**", "slack": f"*{s}*"}.get(fmt, s)


def _sources(p: dict, fmt: str, sep: str = "、") -> str:
    """要点末尾的原文链接"""
    urls = [r["url"] for r in p.get("refs") or [] if r.get("url")]
    if fmt == "text":
        return "".join(f"\n   {u}" for u in urls)
    return "（" + sep.join(_link("原文" if len(urls) == 1 else f"原文{n}", u, fmt) for n, u in enumerate(urls, 1)) + "）" if urls else ""


BULLET = "▪ "


def _brief_units(d: dict, brief: dict, fmt: str, br: str) -> list[tuple[str, str]]:
    """总览 + 各主题：脉络在前，下面是这个主题里的每件事"""
    out = []
    if brief.get("overview"):
        out += [("ai", _bold("【今日总览】", fmt)), ("ai", _esc(brief["overview"], fmt))]
    for th in brief["themes"]:
        sec = "theme:" + th["name"]
        out.append((sec, _bold(f"【{th['name']}】", fmt)))
        if th.get("insight"):
            out.append((sec, _esc(th["insight"], fmt)))
        for p in d["ai_points"]:
            if p.get("theme") == th["name"]:
                body = f"{br}{_esc(p['text'], fmt)}" if p.get("title") else ""
                out.append((sec, _bold(BULLET + (p.get("title") or p["text"]), fmt) + body + _sources(p, fmt)))
    return out


def _broadcast_units(d, fmt, br, with_header):
    b = d["broadcast"]
    out = []
    if with_header:
        out.append(("", _bold(headline(d), fmt)))
    if b.get("opening"):
        out.append(("", _bold("开场：", fmt) + _esc(b["opening"], fmt)))

    def bullet(f):
        names = "、".join(f.get("sources") or [])
        return "• " + _esc(f["text"] + (f" [{names}]" if names else ""), fmt)

    for i, s in enumerate(b["sections"]):
        lines = [_bold(s["emoji"] + " " + s["title"], fmt)]
        if s.get("context"):
            lines.append(_esc("前情：" + s["context"], fmt))
        lines.extend(bullet(f) for f in s["facts"])
        for key, label in (("analysis", "解读："), ("relevant", "与你相关：")):
            if s.get(key):
                lines.append(_bold(label, fmt) + _esc(s[key], fmt))
        links = _sources(s, fmt, br).strip()
        if links:
            lines.append(links)
        out.append((f"broadcast:{i}", br.join(lines)))
    if b.get("others"):
        lines = [_bold("📋 其他", fmt)] + [bullet(p) + _sources(p, fmt, br) for p in b["others"]]
        out.append(("broadcast:others", br.join(lines)))
    if b.get("takeaways"):
        lines = [_bold("📌 这段时间改变了什么", fmt)]
        lines.extend(n + "、" + _esc(t, fmt) for n, t in zip("一二三", b["takeaways"]))
        out.append(("broadcast:changes", br.join(lines)))
    return out


def units(d: dict, fmt: str, per_category: int = highlights.PER_CATEGORY, link: str = "", with_header: bool = True) -> list[tuple[str, str]]:
    """一期拆成排版好的小块 [(所属段落标题, 文本)]，拆分消息时按块装箱；段落标题用于续页时重复小标题"""
    br = "\n\n" if fmt == "md" else "\n"     # 钉钉 / 企业微信的 Markdown 要空一行才换行
    footer = [("", f"查看全部 {d['total']} 条 → " + (_link(link, link, fmt) if fmt != "text" else link))] if link else []
    if d.get("broadcast"):
        return _broadcast_units(d, fmt, br, with_header) + footer
    out: list[tuple[str, str]] = []
    flash = d["kind"] == "flash" and not d.get("ai_brief")
    sections = [] if flash else d.get("highlights")
    if sections is None:
        sections = highlights.select(d["sections"], d["window_end"])
    cats = len(sections)
    count = sum(len(s["items"][:highlights.PER_CATEGORY]) for s in sections)
    brief = d.get("ai_brief") if d.get("ai_points") else None
    stat = f"共 {d['total']} 篇报道，来自 {cats} 个分类，" + (
        f"归纳为 {len(brief['themes'])} 个主题、{len(d['ai_points'])} 件事" if brief else f"精选 {count} 件事")
    if flash:
        if with_header:
            out.append(("", _bold(headline(d), fmt)))
    else:
        out.append(("", (_bold(headline(d), fmt) + br if with_header else "") + _esc(stat, fmt)))
    if brief:
        out += _brief_units(d, brief, fmt, br)
        sections = []                 # 每件事已经写在主题里，不再列一遍标题
    elif d.get("ai_points"):
        if not flash:
            out.append(("ai", _bold("【今日要点】", fmt)))
        for i, p in enumerate(d["ai_points"], 1):
            if p.get("title"):
                line = f"{_bold(f'{i}. ' + p['title'], fmt)}{br}{_esc(p['text'], fmt)}"
                if p.get("why"):
                    line += f"{br}{_bold('影响：', fmt)}{_esc(p['why'], fmt)}"
            else:                                 # 旧的一期，或改用报道原标题的要点
                line = f"{i}. {_esc(p['text'], fmt)}"
            out.append(("" if flash else "ai", line + _sources(p, fmt)))
    elif d.get("ai_error"):   # 原因可能带供应商的原始报错，只在登录后的网页上显示
        out.append(("", _esc("（AI 总结失败，本期仅列分类精选）", fmt)))
    ai_cats = d.get("ai_categories") or {}
    for s in sections:
        head = f"【{s['category']}】"
        out.append((s["category"], _bold(head, fmt)))
        if ai_cats.get(s["category"]):
            out.append((s["category"], _esc(f"总结：{ai_cats[s['category']]}", fmt)))
        for i, it in enumerate(s["items"][:highlights.PER_CATEGORY], 1):
            line = f"{i}. {_link(it['title'], it['url'], fmt)}"
            if fmt == "text" and it.get("url"):
                line += "\n   " + it["url"]
            out.append((s["category"], line))
    return out + footer


def _size(s: str, unit: str) -> int:
    return len(s.encode("utf-8")) if unit == "bytes" else len(s)


def _cut(s: str, n: int, unit: str) -> str:
    if _size(s, unit) <= n:
        return s
    if unit == "bytes":
        return s.encode("utf-8")[: n - 3].decode("utf-8", "ignore") + "…"
    return s[: n - 1] + "…"


def split(us: list[tuple[str, str]], limit: tuple[int, str] | None, fmt: str) -> list[str]:
    """按渠道上限把小块装箱成几条消息；换条时如果正处在某个分类中间，重复它的小标题并注明“续”"""
    sep = "\n\n"

    def gap(prev_sec, sec, text=""):
        """段落之间、主题里的每件事之间空一行；同一段里的其它条目紧挨着（Markdown 要空行才换行，照样空一行）"""
        return "\n" if fmt != "md" and sec and sec == prev_sec and BULLET not in text[:8] else sep
    if not limit:
        out, prev = "", None
        for sec, text in us:
            out = (out + gap(prev, sec, text) + text) if out else text
            prev = sec
        return [out]
    n, unit = limit
    n -= 40   # 给“（续 2/3）”留位置

    def blocks():
        for sec, text in us:
            if not sec.startswith("broadcast:") or _size(text, unit) <= n:
                yield sec, text
                continue
            # 只有整节装不下才按行拆，沿用续页小标题。单行超长时保留余下正文。
            for line in text.splitlines():
                while line and _size(line, unit) > n:
                    prefix = _cut(line, n, unit)[:-1]
                    if not prefix:
                        break
                    yield sec, prefix
                    line = line[len(prefix):]
                if line:
                    yield sec, line

    parts, cur, cur_sec, heads = [], "", None, {}
    for sec, text in blocks():
        if sec and sec not in heads:
            heads[sec] = text          # 每段第一块就是小标题
        text = _cut(text, n, unit)
        cand = (cur + gap(cur_sec, sec, text) + text) if cur else text
        if _size(cand, unit) <= n:
            cur, cur_sec = cand, sec
            continue
        parts.append(cur)
        cur = text
        if sec and sec == cur_sec and heads.get(sec) and heads[sec] != text:
            again = heads[sec].rstrip() + _esc("（续）", fmt) + gap(sec, sec) + text
            cur = again if _size(again, unit) <= n else text      # 加上小标题就超长的话，宁可不加
        cur_sec = sec
    if cur:
        parts.append(cur)
    return parts


CARD_BYTES = 500     # 企业微信卡片描述上限 512 字节


def _card(d: dict) -> str:
    """卡片里的摘要：放得下几条就放几条，不把一条截成半句"""
    out = ""
    if d.get("broadcast"):
        b = d["broadcast"]
        lines = [s["emoji"] + " " + s["title"] for s in b["sections"]] or [p["text"] for p in b["others"]]
        return _cut("\n".join(lines), CARD_BYTES, "bytes")
    if d.get("ai_brief"):      # 总览留出位置给各主题的标题
        d = {**d, "ai_brief": {**d["ai_brief"], "overview": _cut(d["ai_brief"].get("overview") or "", 200, "bytes")}}
    for sec, text in units({**d, "ai_points": [{**p, "refs": []} for p in d.get("ai_points") or []]}, "text", with_header=False):
        line = text.split("\n", 1)[0]          # 只要标题，不要网址
        cand = f"{out}\n{line}" if out else line
        if _size(cand, "bytes") > CARD_BYTES:
            break
        out = cand
    return out


def messages(d: dict, t: str, c: dict, token: str | None = None) -> list[tuple[str, str]]:
    """一期在某个渠道上的消息列表 [(标题, 正文)]"""
    title = headline(d)
    flash = d["kind"] == "flash" and not d.get("ai_brief")
    if d.get("broadcast"):
        b = d["broadcast"]
        items = b["sections"] or b["others"]
        first = items[0].get("title") or items[0]["text"][:30]
        title = "播报 · " + first + (f" 等 {len(items)} 件" if len(items) > 1 else "")
    elif flash and d.get("ai_points") and (t in notify.TITLE_FIELD or notify.is_card(t, c)):
        first, n = d["ai_points"][0], len(d["ai_points"])
        title = "快讯 · " + (first.get("title") or first["text"]) + (f" 等 {n} 条" if n > 1 else "")
    if notify.is_card(t, c):
        return [(title, _card(d))]
    fmt = notify.fmt_of(t, c)
    with_header = flash or t not in notify.TITLE_FIELD
    bodies = split(units(d, fmt, link=public_link(d, token), with_header=with_header), notify.limit_of(t, c), fmt)
    if len(bodies) == 1:
        return [(title, bodies[0])]
    total = len(bodies)
    out = []
    for i, b in enumerate(bodies, 1):
        mark = f"（{i}/{total}）"
        out.append((title + mark, b if (i == 1 or not with_header) else _esc(mark, fmt) + "\n" + b))
    return out


# ---------------- 推送 ----------------
def _channel_conf(t: str, c: dict, link: str) -> dict:
    """企业微信卡片要有地方看全文：跳到本期页面；没有可跳转的地址时改发完整文本"""
    if notify.is_card(t, c):
        url = link or c.get("card_url")
        return {**c, "card_url": url} if url else {**c, "msg_type": "text"}
    return c


def push(db, it: Issue, types: list[str] | None = None, resume: bool = False) -> list[dict]:
    """把一期推到已启用的渠道（types 给了就只推这些），记录结果、更新这一期的状态。

    resume：补推上次失败的渠道，已经完整收到的目标不再发
    """
    cfg = notify.load_config()
    todo = [t for t in (types or notify.enabled_types()) if t in cfg and not notify.missing(t, cfg[t])]
    d = issue_dict(it)
    results = []
    for t in todo:
        skip: set[str] = set()
        if resume:
            for raw in db.scalars(select(Delivery.done).where(Delivery.issue_id == it.id, Delivery.channel == t)):
                skip |= set(json.loads(raw or "[]"))
        c = _channel_conf(t, cfg[t], public_link(d, it.token))
        r = notify.deliver(t, c, messages(d, t, c, it.token), skip)
        done = r.pop("done")
        db.add(Delivery(issue_id=it.id, channel=t, ok=int(r["ok"]), error=r["error"] or None,
                        attempts=r["attempts"], parts=r["parts"], done=json.dumps(done) if done else None, ts=int(time.time())))
        results.append(r)
    db.flush()   # 会话关了 autoflush：先把刚记的结果写进去，下面才查得到
    latest = {}
    for dv in db.scalars(select(Delivery).where(Delivery.issue_id == it.id).order_by(Delivery.id)):
        latest[dv.channel] = dv.ok
    if not latest:
        it.status = "nochannel"
    elif all(latest.values()):
        it.status = "sent"
    elif any(latest.values()):
        it.status = "partial"
    else:
        it.status = "failed"
    return results


def last_end(db) -> int | None:
    return db.scalar(select(Issue.window_end).where(Issue.kind != "flash").order_by(Issue.window_end.desc()).limit(1))


def run(db, kind: str, now: float | None = None, client=None, ai_transport=None) -> Issue:
    """生成并推送一期（定时任务和「立即推送」都走这里）。没有新文章时只记一期“空”，不推送"""
    start, end = window(kind, now, last_end=last_end(db) if kind == "manual" else None)
    if kind != "manual":
        # 同一期已经生成过（服务重启后补跑、手动又点了一次）：不重复推送
        done = db.scalar(select(Issue).where(Issue.kind == kind, Issue.window_end == end))
        if done is not None:
            return done
    gather(db, start - 60, client, now=end if kind == "manual" else now)
    data = build(db, kind, start, end, ai_transport)
    it = save(db, data)
    db.commit()   # 先存好再推：推完才存的话，存失败就会丢记录，下次又推一遍
    if data["total"]:
        push(db, it)
        db.commit()
    return it


def preview(db, kind: str = "manual", now: float | None = None, client=None, ai_transport=None) -> dict:
    """网页预览：同样同步、生成，但不存期、不标记已推"""
    start, end = window(kind, now, last_end=last_end(db) if kind == "manual" else None)
    gather(db, start - 60, client, now=end if kind == "manual" else now)
    db.commit()
    data = build(db, kind, start, end, ai_transport)
    data.pop("_ids", None)
    return {**data, "id": None, "created": int(time.time()), "status": "preview"}


def cleanup(db) -> dict:
    """删掉超过保留天数的期、推送记录和文章缓存"""
    days = max(1, int(prefs.get("site").get("retention_days") or 10))
    cut = int(time.time()) - days * 86400
    old = list(db.scalars(select(Issue.id).where(Issue.created < cut)))
    n_del = 0
    for i in range(0, len(old), 500):
        n_del += db.execute(delete(Delivery).where(Delivery.issue_id.in_(old[i:i + 500]))).rowcount or 0
    n_issue = db.execute(delete(Issue).where(Issue.created < cut)).rowcount or 0
    n_art = db.execute(delete(Article).where(Article.crawled < cut)).rowcount or 0
    db.commit()
    return {"issues": n_issue, "deliveries": n_del, "articles": n_art}
