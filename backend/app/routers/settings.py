"""设置页：FreshRSS、早晚报、AI 摘要、站点、推送渠道、版本更新。全部要登录。"""
import re
import time
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import __version__, ai, digest, feeds, flash, freshrss, notify, prefs, scheduler
from app.database import get_db
from app.security import current_user

router = APIRouter(prefix="/api", tags=["settings"], dependencies=[Depends(current_user)])
HM = r"^([01]\d|2[0-3]):[0-5]\d$"


def _url_ok(u: str, name: str):
    if u and not re.match(r"^https?://", u.strip()):
        raise HTTPException(400, f"{name}要以 http:// 或 https:// 开头")


# ---------------- FreshRSS ----------------
class FreshIn(BaseModel):
    url: str = Field("", max_length=500)
    username: str = Field("", max_length=128)
    api_password: str = Field("", max_length=256)
    categories: list[str] = Field(default_factory=list, max_length=500)


def _fresh_client(req: FreshIn) -> freshrss.Client:
    old = prefs.get("freshrss")
    pw = req.api_password
    if pw.endswith("…"):
        # 沿用已保存的密码：地址或用户名改了就不行，免得把地址改成别处套出已保存的密码
        if req.url.strip().rstrip("/") != old["url"].strip().rstrip("/") or req.username != old["username"]:
            raise HTTPException(400, "改了地址或用户名，请重新填写 API 密码")
        pw = old["api_password"]
    return freshrss.Client(req.url, req.username, pw)


@router.get("/settings/freshrss")
def get_fresh():
    return prefs.masked("freshrss")


@router.post("/settings/freshrss/test")
def test_fresh(req: FreshIn):
    """测试连接（可以是还没保存的配置），成功时返回分类列表"""
    _url_ok(req.url, "FreshRSS 地址")
    try:
        with _fresh_client(req) as c:
            c.login()
            cats = c.categories()
    except freshrss.FreshRSSError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "categories": cats}


@router.put("/settings/freshrss")
def put_fresh(req: FreshIn, db: Session = Depends(get_db)):
    _url_ok(req.url, "FreshRSS 地址")
    old = prefs.get("freshrss")
    if req.api_password.endswith("…") and (req.url.strip().rstrip("/") != old["url"].strip().rstrip("/")
                                           or req.username != old["username"]):
        raise HTTPException(400, "改了地址或用户名，请重新填写 API 密码")
    v = prefs.put(db, "freshrss", {**req.model_dump(), "url": req.url.strip().rstrip("/"),
                                    "categories": [c for c in req.categories if c][:500]})
    db.commit()
    return prefs.masked("freshrss", v)


# ---------------- 新闻源与播报 ----------------
class CustomFeed(BaseModel):
    name: str = Field(max_length=255)
    url: str = Field(max_length=1000)
    category: str = Field(max_length=255)


class FeedsIn(BaseModel):
    off: list[str] = Field(default_factory=list)
    custom: list[CustomFeed] = Field(default_factory=list, max_length=50)


def _feeds_cfg(req):
    names = {f["name"].casefold() for f in feeds.BUILTIN}
    custom = []
    for f in req.custom:
        name, url, category = f.name.strip(), f.url.strip(), f.category.strip()
        if not name or not category:
            raise HTTPException(400, "请填写新闻源名称和分类")
        if name.casefold() in names:
            raise HTTPException(400, "新闻源名称重复")
        names.add(name.casefold())
        try:
            u = httpx.URL(url)
            if u.scheme not in ("http", "https") or not u.host or re.search(r"\s", url) or (u.port is not None and not 1 <= u.port <= 65535):
                raise ValueError
        except (ValueError, httpx.InvalidURL):
            raise HTTPException(400, "请填写有效的 HTTP 或 HTTPS 订阅地址")
        custom.append({"name": name, "url": url, "category": category})
    return {"off": [f["id"] for f in feeds.BUILTIN if f["id"] in req.off], "custom": custom}


@router.get("/settings/feeds")
def get_feeds():
    cfg = prefs.get("feeds")
    builtin = [{**f, "on": f["id"] not in cfg["off"]} for f in feeds.BUILTIN]
    return {**cfg, "builtin": builtin, "status": feeds.STATUS.copy()}


@router.put("/settings/feeds")
def put_feeds(req: FeedsIn, db: Session = Depends(get_db)):
    prefs.put(db, "feeds", _feeds_cfg(req))
    db.commit()
    return get_feeds()


@router.post("/settings/feeds/test")
def test_feeds(req: FeedsIn | None = None):
    cfg = _feeds_cfg(req) if req else prefs.get("feeds")
    feeds.fetch(int(time.time()), {**cfg, "off": []})
    return feeds.STATUS.copy()


class FlashIn(BaseModel):
    on: bool = True
    interval: Literal[15, 30, 60, 120] = 30
    quiet_on: bool = True
    quiet_start: str = Field("23:00", pattern=HM)
    quiet_end: str = Field("07:00", pattern=HM)
    min_score: Literal[7, 8, 9] = 8
    focus: str = Field("", max_length=200)


@router.get("/settings/flash")
def get_flash():
    return {**prefs.get("flash"), "next": scheduler.next_runs().get("flash"), "last": flash.last,
            "ai": prefs.get("ai")["enabled"]}


@router.put("/settings/flash")
def put_flash(req: FlashIn, db: Session = Depends(get_db)):
    prefs.put(db, "flash", req.model_dump())
    db.commit()
    scheduler.reschedule()
    return get_flash()


# ---------------- 早晚报 ----------------
class ScheduleIn(BaseModel):
    morning_on: bool = True
    morning: str = Field("08:00", pattern=HM)
    noon_on: bool = True
    noon: str = Field("12:00", pattern=HM)
    evening_on: bool = True
    evening: str = Field("20:00", pattern=HM)
    per_category: int = Field(8, ge=1, le=50)  # 兼容旧客户端传参，实际固定为 8 件事


@router.get("/settings/schedule")
def get_schedule():
    return {**prefs.get("schedule"), "per_category": 8, "next": scheduler.next_runs()}


@router.put("/settings/schedule")
def put_schedule(req: ScheduleIn, db: Session = Depends(get_db)):
    times = [getattr(req, k) for k in prefs.EDITIONS if getattr(req, k + "_on")]
    if len(set(times)) < len(times):
        raise HTTPException(400, "早报、午间报和晚报的时间不能相同")
    prefs.put(db, "schedule", {**req.model_dump(), "per_category": 8})
    db.commit()
    scheduler.reschedule()
    return get_schedule()


# ---------------- AI 总结（OpenAI 兼容接口） ----------------
class AIIn(BaseModel):
    enabled: bool = False
    base_url: str = Field("", max_length=500)
    api_key: str = Field("", max_length=500)
    model: str = Field("", max_length=128)
    prompt: str = Field("", max_length=1000)
    timeout: int = Field(180, ge=15, le=600)
    max_articles: int = Field(150, ge=10, le=200)
    disable_thinking: bool = True
    fulltext: bool = True


def _ai_cfg(req: AIIn) -> dict:
    old = prefs.get("ai")
    key = req.api_key
    if key.endswith("…"):
        if req.base_url.strip().rstrip("/") != old["base_url"].strip().rstrip("/"):
            raise HTTPException(400, "改了接口地址，请重新填写 API Key")
        key = old["api_key"]
    return {**req.model_dump(), "base_url": req.base_url.strip().rstrip("/"), "api_key": key,
            "model": req.model.strip(), "prompt": req.prompt.strip()}


@router.get("/settings/ai")
def get_ai():
    return prefs.masked("ai")


@router.put("/settings/ai")
def put_ai(req: AIIn, db: Session = Depends(get_db)):
    _url_ok(req.base_url, "接口地址")
    cfg = _ai_cfg(req)
    if cfg["enabled"]:
        if not (cfg["base_url"] and cfg["model"]) or (not cfg["api_key"] and not ai.is_local_url(cfg["base_url"])):
            raise HTTPException(400, "开启 AI 总结需要填写接口地址、API Key 和模型")
    v = prefs.put(db, "ai", cfg)
    db.commit()
    return prefs.masked("ai", v)


@router.post("/settings/ai/check")
def check_ai(req: AIIn):
    """快速测试接口地址、API Key 和模型名是否填写正确"""
    _url_ok(req.base_url, "接口地址")
    try:
        return ai.check_connection(_ai_cfg(req))
    except ai.AIError as e:
        raise HTTPException(400, str(e))


@router.post("/settings/ai/models")
def list_ai_models(req: AIIn):
    """从 OpenAI 兼容 /models 拉取模型列表（支持未保存配置与遮挡 Key）"""
    _url_ok(req.base_url, "接口地址")
    try:
        return {"ok": True, "models": ai.list_models(_ai_cfg(req))}
    except ai.AIError as e:
        raise HTTPException(400, str(e))


@router.post("/settings/ai/test")
def test_ai(req: AIIn, db: Session = Depends(get_db)):
    """用最近 24 小时的真实新闻完整跑一遍（选题、抓原文、总结），不存也不推；还没有新闻时用示例"""
    _url_ok(req.base_url, "接口地址")
    sample = [
        {"title": "示例：某地发布新一轮城市更新与轨交建设计划", "summary": "计划覆盖老旧小区改造与三条新地铁线路。", "category": "国内", "url": ""},
        {"title": "示例：开源社区发布新版本编程语言与编译器", "summary": "新版本带来显著性能改进和并发语法支持。", "category": "科技", "url": ""},
        {"title": "示例：新一代开源大模型发布，推理速度提升两倍", "summary": "支持更长上下文并在消费级显卡上可本地运行。", "category": "科技", "url": ""},
    ]
    real = digest._ai_articles(digest.recent(db), int(time.time()))
    try:
        points, picked, brief, _ = ai.summarize(_ai_cfg(req), real or sample)
    except ai.AIError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "points": digest._format_ai_points(points, picked), "brief": brief or None, "articles": len(real)}


# ---------------- 站点 ----------------
class SiteIn(BaseModel):
    public_url: str = Field("", max_length=500)
    retention_days: int = Field(10, ge=1, le=365)


@router.get("/settings/site")
def get_site():
    return prefs.get("site")


@router.put("/settings/site")
def put_site(req: SiteIn, db: Session = Depends(get_db)):
    _url_ok(req.public_url, "外部访问地址")
    v = prefs.put(db, "site", {**req.model_dump(), "public_url": req.public_url.strip().rstrip("/")})
    db.commit()
    return v


# ---------------- 推送渠道（同 EasySub / ROS-DPI） ----------------
class NotifyIn(BaseModel):
    config: dict[str, dict] = {}


class NotifyTest(BaseModel):
    channel: str
    config: dict | None = None   # 未保存的配置也能测试


NAMES = {"wecom": "企业微信", "dingtalk": "钉钉", "feishu": "飞书", "qq": "QQ", "bark": "Bark", "telegram": "Telegram",
         "email": "Email", "pushplus": "Pushplus", "serverchan": "Server酱", "ntfy": "ntfy", "gotify": "Gotify",
         "discord": "Discord", "slack": "Slack", "webhook": "Webhook"}


def _clean(t: str, c: dict, old: dict) -> dict:
    """只保留该渠道认识的字段，类型按默认值转换；以“…”结尾的密钥沿用原值"""
    base = notify.DEFAULTS[t]
    try:
        c = notify.unmask(c, old)
    except ValueError as e:
        raise HTTPException(400, f"{NAMES[t]}：{e}") from None
    out = {"enabled": bool(c.get("enabled"))}
    for k, dv in base.items():
        v = c.get(k, dv)
        if isinstance(dv, bool):
            v = bool(v)
        elif isinstance(dv, list):
            v = [x for x in (v or []) if (x.get("key") if isinstance(x, dict) else str(x).strip())]
            if k != "headers":
                v = [str(x).strip() for x in v]
        elif isinstance(dv, int):
            try:
                v = int(v)
            except (TypeError, ValueError):
                v = dv
        else:
            v = str(v or "").strip()
        out[k] = v
    if t == "wecom":
        if out["mode"] not in ("webhook", "app"):
            out["mode"] = "webhook"
        if out["msg_type"] not in ("text", "markdown", "textcard"):
            out["msg_type"] = "markdown"
    for k in ("url", "server", "card_url", "icon"):
        if out.get(k) and not str(out[k]).startswith(("http://", "https://")):
            raise HTTPException(400, f"{NAMES[t]}：地址要以 http:// 或 https:// 开头")
    for u in out.get("urls") or []:
        if not u.startswith(("http://", "https://")):
            raise HTTPException(400, f"{NAMES[t]}：地址要以 http:// 或 https:// 开头")
    if out["enabled"] and notify.missing(t, out):
        raise HTTPException(400, f"{NAMES[t]}：请先填写 {', '.join(notify.missing(t, out))}")
    return out


@router.get("/notify")
def get_notify():
    return {"config": notify.mask(notify.load_config()), "types": list(notify.CHANNEL_TYPES),
            "last": notify.last_results(), "enabled": notify.enabled_types()}


@router.put("/notify")
def put_notify(req: NotifyIn, db: Session = Depends(get_db)):
    """一次保存所有渠道（和 EasySub 一样）"""
    old = notify.load_config()
    cfg = {t: _clean(t, req.config.get(t) or old[t], old[t]) for t in notify.CHANNEL_TYPES}
    notify.save_config(db, cfg)
    db.commit()
    return get_notify()


@router.post("/notify/test")
def test_notify(req: NotifyTest):
    """测试一个渠道；带了 config 就用这份（可以是还没保存的），密钥以“…”结尾时沿用已保存的值"""
    if req.channel not in notify.DEFAULTS:
        raise HTTPException(400, "未知的渠道")
    old = notify.load_config()[req.channel]
    c = _clean(req.channel, {**(req.config or old), "enabled": True}, old)
    res = notify.send("我的新闻 测试消息", "收到这条消息，说明推送渠道配置正确。", types=[req.channel], config={req.channel: c})
    if not res[0]["ok"]:
        raise HTTPException(502, res[0]["error"])
    return {"ok": True}


def _draft(channel: str, config: dict | None) -> dict:
    old = notify.load_config()[channel]
    return _clean(channel, {**(config or old), "enabled": False}, old)


@router.post("/notify/telegram/{action}")
def telegram_helper(action: str, req: NotifyTest):
    """同 EasySub：「验证机器人」= getMe，「获取 Chat ID」= getUpdates（先给机器人发一条消息）"""
    method = {"me": "getMe", "updates": "getUpdates"}.get(action)
    if not method:
        raise HTTPException(404, "未知操作")
    try:
        return notify.telegram_call(_draft("telegram", req.config), method)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, notify.scrub_error(f"Telegram {method} 失败：{e}"))


@router.post("/notify/wecom/check")
def wecom_check(req: NotifyTest):
    """校验企业微信自建应用：拉取 access_token 并读取应用名与可见范围"""
    conf = _draft("wecom", req.config)
    if conf.get("mode") != "app":
        raise HTTPException(400, "只有自建应用模式需要校验")
    try:
        return {"ok": True, "agent": notify.wecom_agent_info(conf)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, notify.scrub_error(str(e)))


# ---------------- 版本 ----------------
@router.get("/system/version")
def version():
    from app import selfupdate
    return selfupdate.status(__version__)


@router.post("/system/update")
def update():
    from app import selfupdate
    try:
        return selfupdate.perform(__version__)
    except selfupdate.Busy as e:
        raise HTTPException(409, str(e))
    except RuntimeError as e:
        raise HTTPException(400, str(e))
