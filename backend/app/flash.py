"""快讯：定时抓取，有重要新闻才生成一期并推送。"""
import json
import time
from datetime import datetime

from sqlalchemy import select

from app import ai, digest, highlights, prefs
from app.config import get_settings
from app.models import Issue

last = None


def quiet(cfg, now):
    hm = datetime.fromtimestamp(now, get_settings().zone).strftime("%H:%M")
    a, b = cfg["quiet_start"], cfg["quiet_end"]
    return cfg["quiet_on"] and (a <= hm < b if a <= b else hm >= a or hm < b)


def _candidates(db, rows, now):
    pushed, titles, urls = [], set(), set()
    recent = select(Issue.ai_points).where(Issue.kind == "flash", Issue.window_end >= now - 86400)
    for raw in db.scalars(recent):
        for p in json.loads(raw or "[]"):
            title = p.get("title") or p["text"]
            pushed.append(title)
            titles.add(highlights._norm(title))
            for r in p["refs"]:
                titles.add(highlights._norm(highlights.clean_title(r["title"])))
                if r.get("url"):
                    urls.add(r["url"])
    articles = []
    for a in digest._ai_articles(digest.group(rows), now):
        title = highlights._norm(highlights.clean_title(a["title"], a["source"]))
        if a["url"] not in urls and not any(highlights._same(title, t) for t in titles):
            articles.append(a)
    return articles, pushed


def run(db, now=None, force=False, client=None, ai_transport=None):
    now = int(now if now is not None else time.time())
    rows = []

    def finish(result, picked=0, error=""):
        global last
        last = {"ts": now, "result": result, "candidates": len(rows), "picked": picked, "error": error}
        return last

    digest.gather(db, now - 86400, client, strict=False, now=now)
    db.commit()
    cfg = prefs.get("flash")
    if not force and quiet(cfg, now):
        return finish("quiet")
    model = prefs.get("ai")
    if not model["enabled"]:
        return finish("no_ai")

    # 包括本轮刚入库的文章。读完就结束事务，AI 调用期间不占连接。
    rows = [a for a in digest.collect(db, now - 43200, now + 1) if a.checked is None]
    if not rows:
        db.commit()
        return finish("empty")
    articles, pushed = _candidates(db, rows, now)
    limit = 10 if min(a.crawled for a in rows) < now - 10800 else 5
    db.commit()
    try:
        points, picked = ai.flash(model, articles, pushed, limit, cfg["min_score"], ai_transport) if articles else ([], [])
    except ai.AIError as e:
        return finish("error", error=str(e)[:300])
    except Exception as e:  # 接口地址或返回格式异常时也留给下一轮
        return finish("error", error=f"快讯生成失败：{type(e).__name__}")

    for a in rows:
        a.checked = now
    if not points:
        db.commit()
        return finish("nothing")

    if digest.slots(prefs.get("schedule")):
        ids = {picked[r - 1]["id"] for p in points for r in p["refs"]}
        include = [a for a in rows if a.id in ids]
        start = now - 43200
    else:
        start = now - 86400
        include = digest.collect(db, start, now + 1)
    issue = digest.save(db, {"kind": "flash", "window_start": start, "window_end": now, "total": len(include),
                             "sections": digest.group(include), "highlights": [], "_ids": [a.id for a in include],
                             "ai_points": digest._format_ai_points(points, picked), "ai_error": None})
    db.commit()
    digest.push(db, issue)
    db.commit()
    return finish(issue.status, len(points))
