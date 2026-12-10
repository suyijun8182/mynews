"""AI 新闻总结：OpenAI 兼容的 /chat/completions（OpenAI、DeepSeek、通义千问、Kimi、Ollama、llama.cpp / vLLM 等都能用）。

把本期文章编号后交给模型，一次调用同时提炼：
1. 最多 8 条跨分类「今日要点」（带依据的文章编号，用来在消息和网页里附原文链接）；
2. 每个分类的一两句核心总结（categories）。

兼容不同模型输出：过滤 <think> 及孤立 </think> 推理块，使用 JSONDecoder 稳健提取 JSON 对象/数组，最后按行兜底拆分；
默认支持通过 reasoning_effort="none" 关闭推理思考以加速总结（不识别该参数的服务端自动降级重试）；
兼容不支持自定义 temperature / max_tokens 的推理模型，连接超时与读取超时分离，ReadTimeout 不重复排队。
"""
import ipaddress
import json
import re
import time
from urllib.parse import urlsplit

import httpx

MAX_INPUT = 80       # 默认最多给模型多少条（优先去重精选，再按分类轮流补位，适配本地模型上下文）
TIMEOUT = 180.0
CONNECT_TIMEOUT = 15.0
CHECK_TIMEOUT = 30.0
RETRY_DELAY = 1.5
_RETRY_STATUSES = {429, 500, 502, 503, 504}

PROMPT = """你是专业新闻编辑。下面是本期从订阅源收集的新闻，每行格式为「编号. [分类] 标题 —— 摘要」。
请完成两项任务：
1. 提炼 5 到 8 条跨分类「今日要点」（points；输入新闻不足 5 条时按实际条数提炼，不要编造）：合并重复报道，优先重要、影响面广的事件，每条用一两句简洁中文概括，并附上最相关的 1～3 条新闻编号（refs）。
2. 为输入中出现的每个分类写一句简明中文总结（categories）：概括该分类本期最值得关注的动态，不超过 80 字。

只输出合法 JSON 对象，不要输出任何额外说明或 Markdown 代码块，格式：
{"points": [{"text": "要点内容", "refs": [1, 3]}], "categories": {"分类名": "该分类本期核心动态总结"}}"""


class AIError(RuntimeError):
    pass


def endpoint(base_url: str) -> str:
    """兼容填 https://api.openai.com/v1 或直接填完整 /chat/completions 地址"""
    u = (base_url or "").strip().rstrip("/")
    if u.endswith("/chat/completions"):
        return u
    return u + "/chat/completions"


def models_endpoint(base_url: str) -> str:
    """推导 OpenAI 兼容的 /models 接口地址"""
    u = (base_url or "").strip().rstrip("/")
    if u.endswith("/chat/completions"):
        u = u[: -len("/chat/completions")]
    elif u.endswith("/models"):
        return u
    return u + "/models"


def is_local_url(base_url: str) -> bool:
    """本地 / 局域网接口（如 Ollama、vLLM、LM Studio）可不填 API Key"""
    host = (urlsplit((base_url or "").strip()).hostname or "").lower()
    if not host:
        return False
    if host in ("localhost", "host.docker.internal") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _no_temperature(model: str) -> bool:
    name = (model or "").strip().lower().rsplit("/", 1)[-1]
    return bool(re.match(r"^(o[134](?:$|[-.])|gpt-5(?:$|[-.]))", name) or "reasoner" in name)


def _pick(articles: list[dict], limit: int = MAX_INPUT) -> list[dict]:
    limit = max(1, int(limit or MAX_INPUT))
    by_cat: dict[str, list] = {}
    for a in articles:
        by_cat.setdefault(a.get("category") or "", []).append(a)
    out, i = [], 0
    while len(out) < limit and any(i < len(v) for v in by_cat.values()):
        for v in by_cat.values():
            if i < len(v) and len(out) < limit:
                out.append(v[i])
        i += 1
    return out


def _clean_points(items: list, n: int) -> list[dict]:
    pts = []
    for x in items:
        if isinstance(x, dict) and str(x.get("text") or "").strip():
            refs = [int(r) for r in x.get("refs") or [] if str(r).isdigit() and 1 <= int(r) <= n]
            pts.append({"text": str(x["text"]).strip()[:300], "refs": refs[:3]})
        elif isinstance(x, str) and x.strip():
            pts.append({"text": x.strip()[:300], "refs": []})
    return pts[:8]


def _clean_categories(raw, valid: set[str] | None = None) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        name = str(k or "").strip()
        text = str(v or "").strip()
        if not name or not text:
            continue
        if valid is not None and name not in valid:
            continue
        out[name] = text[:300]
    return out


def _strip_think(text: str) -> str:
    """去掉 Qwen / DeepSeek-R1 等推理模型的 <think>...</think> 思考块（也兼容模板预填起始标签导致的孤立 </think>）"""
    s = re.sub(r"(?is)<think>.*?</think>", "", text or "")
    if "</think>" in s.lower():
        s = re.split(r"(?i)</think>", s)[-1]
    return s.strip()


def _iter_json(s: str):
    """用 JSONDecoder 逐个提取文本里合法的 JSON 对象或数组，避免贪婪正则被正文里的花括号破坏"""
    dec = json.JSONDecoder()
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch in "{[":
            try:
                obj, end = dec.raw_decode(s, i)
                yield obj
                i = end
                continue
            except ValueError:
                pass
        i += 1


def parse_summary(text: str, n: int, valid_categories: set[str] | None = None) -> tuple[list[dict], dict[str, str]]:
    """解析模型输出：过滤思考块 → 优先 JSON 对象 {points, categories} → 兼容 JSON 数组 → 按行拆分。"""
    s = _strip_think(text)
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S).strip()

    parsed = list(_iter_json(s))
    # 1. 优先尝试 JSON 对象
    for obj in parsed:
        if isinstance(obj, dict) and ("points" in obj or "categories" in obj):
            pts = _clean_points(obj.get("points") or [], n) if isinstance(obj.get("points"), list) else []
            cats = _clean_categories(obj.get("categories"), valid_categories)
            if pts or cats:
                return pts, cats

    # 2. 兼容旧格式 JSON 数组 [{"text": ..., "refs": [...]}]
    for obj in parsed:
        if isinstance(obj, list):
            pts = _clean_points(obj, n)
            if pts:
                return pts, {}

    # 3. 纯文本按行兜底
    lines = [re.sub(r"^\s*(\d+[.、)]|[-*•])\s*", "", ln).strip() for ln in s.splitlines()]
    return [{"text": ln[:300], "refs": []} for ln in lines if ln][:8], {}


def parse_points(text: str, n: int) -> list[dict]:
    """解析模型输出的要点列表（兼容旧调用）"""
    pts, _ = parse_summary(text, n)
    return pts


def _extract_error(r: httpx.Response) -> str:
    try:
        err = r.json().get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:150]
        if isinstance(err, str) and err:
            return err[:150]
    except ValueError:
        pass
    return (r.text or "")[:150]


def _http_err_msg(r: httpx.Response) -> str:
    detail = _extract_error(r)
    if r.status_code in (401, 403):
        return f"API Key 无效或无权限（HTTP {r.status_code}）：{detail}"
    if r.status_code == 404:
        return f"接口地址或模型不存在（HTTP 404，请检查 Base URL 是否需要带 /v1 及模型名是否正确）：{detail}"
    return f"AI 接口返回 HTTP {r.status_code}：{detail}"


def _connect_err_msg(e: httpx.HTTPError) -> str:
    detail = str(e).strip()[:120]
    return f"连不上 AI 接口：{type(e).__name__}" + (f"（{detail}）" if detail else "")


def _client_timeout(read_s: float) -> httpx.Timeout:
    return httpx.Timeout(connect=CONNECT_TIMEOUT, read=read_s, write=30.0, pool=CONNECT_TIMEOUT)


def _post_chat(client: httpx.Client, url: str, headers: dict, payload: dict,
               timeout_msg: str = "AI 推理超时：可在「设置 → AI 总结」增大超时时间、开启关闭推理思考或减少送入文章数") -> httpx.Response:
    """发一次 /chat/completions：瞬态连接错误或 5xx/429 重试 1 次；ReadTimeout 不重试；
    遇到服务端不支持 reasoning_effort / temperature / max_tokens 时自动降级参数重试"""
    transient_used = False
    for _ in range(4):
        try:
            r = client.post(url, headers=headers, json=payload)
        except httpx.ReadTimeout as e:
            raise AIError(timeout_msg) from e
        except httpx.HTTPError as e:
            if not transient_used:
                transient_used = True
                if RETRY_DELAY > 0:
                    time.sleep(RETRY_DELAY)
                continue
            raise AIError(_connect_err_msg(e)) from e
        if r.status_code == 400:
            err = _extract_error(r).lower()
            if "reasoning_effort" in payload and ("reasoning_effort" in err or "unknown" in err or "unrecognized" in err or "extra" in err):
                payload = {k: v for k, v in payload.items() if k != "reasoning_effort"}
                continue
            if "temperature" in payload and "temperature" in err:
                payload = {k: v for k, v in payload.items() if k != "temperature"}
                continue
            if "max_tokens" in payload and "max_completion_tokens" in err:
                payload = {**{k: v for k, v in payload.items() if k != "max_tokens"},
                           "max_completion_tokens": payload["max_tokens"]}
                continue
        if r.status_code in _RETRY_STATUSES and not transient_used:
            transient_used = True
            if RETRY_DELAY > 0:
                time.sleep(RETRY_DELAY)
            continue
        return r
    raise AIError("AI 接口请求失败")


def _extract_content(data: dict) -> str:
    msg = data["choices"][0]["message"]
    content = msg.get("content")
    if isinstance(content, list):
        content = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    text = str(content or "").strip()
    if not text and (msg.get("reasoning_content") or msg.get("reasoning")):
        raise AIError("模型思考过程耗尽输出长度，未生成正文总结（建议开启「关闭推理思考」或提高服务端 max_tokens）")
    return text


def _require_cfg(cfg: dict) -> tuple[str, str, str]:
    base_url = (cfg.get("base_url") or "").strip()
    api_key = (cfg.get("api_key") or "").strip()
    model = (cfg.get("model") or "").strip()
    if not base_url or not model or (not api_key and not is_local_url(base_url)):
        raise AIError("AI 总结没有配置完整（请填写接口地址、API Key 和模型；本地地址可不填 Key）")
    return base_url, api_key, model


def check_connection(cfg: dict, transport=None) -> dict:
    """快速验证接口地址、API Key 与模型名是否填写正确（极简探测请求，通常 1～3 秒完成）"""
    base_url, api_key, model = _require_cfg(cfg)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    payload: dict = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply OK"}],
        "max_tokens": 16,
    }
    if cfg.get("disable_thinking", True):
        payload["reasoning_effort"] = "none"
    t0 = time.monotonic()
    with httpx.Client(timeout=_client_timeout(CHECK_TIMEOUT), transport=transport) as c:
        r = _post_chat(c, endpoint(base_url), headers, payload,
                       timeout_msg="连接已建立但模型超过 30 秒未响应（请确认模型已加载或勾选「关闭推理思考」）")
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if r.status_code >= 400:
        raise AIError(_http_err_msg(r))
    try:
        data = r.json()
        msg = data["choices"][0]["message"]
        reply = str(msg.get("content") or msg.get("reasoning_content") or "").strip()[:40]
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise AIError("接口已连通，但返回不是 OpenAI 兼容格式（请检查接口地址是否正确）") from e
    return {"ok": True, "model": str(data.get("model") or model), "latency_ms": elapsed_ms, "reply": reply}


def list_models(cfg: dict, transport=None) -> list[str]:
    """从 OpenAI 兼容 /models 拉取可用模型 ID 列表"""
    base_url = (cfg.get("base_url") or "").strip()
    api_key = (cfg.get("api_key") or "").strip()
    if not base_url or (not api_key and not is_local_url(base_url)):
        raise AIError("请先填写接口地址和 API Key（本地 Ollama 可不填 Key）")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        with httpx.Client(timeout=_client_timeout(20.0), transport=transport) as c:
            r = c.get(models_endpoint(base_url), headers=headers)
    except httpx.HTTPError as e:
        raise AIError(_connect_err_msg(e)) from e
    if r.status_code >= 400:
        raise AIError(_http_err_msg(r))
    try:
        raw = r.json().get("data") or []
    except (ValueError, AttributeError) as e:
        raise AIError("模型列表返回格式不对（该服务可能不支持 /models 接口，请手动输入模型名）") from e
    ids = sorted({str(m.get("id") or "").strip() for m in raw if isinstance(m, dict) and str(m.get("id") or "").strip()})
    if not ids:
        raise AIError("未获取到任何可用模型，请手动填写模型名")
    return ids[:300]


def summarize(cfg: dict, articles: list[dict], transport=None) -> tuple[list[dict], list[dict], dict[str, str]]:
    """返回 (今日要点, 交给模型的文章列表, 分类总结)：要点里的 refs 是文章列表的 1 起编号"""
    base_url, api_key, model = _require_cfg(cfg)
    limit = max(10, min(int(cfg.get("max_articles") or MAX_INPUT), 200))
    timeout = max(15.0, min(float(cfg.get("timeout") or TIMEOUT), 600.0))
    picked = _pick(articles, limit)
    if not picked:
        return [], [], {}
    cats = {(a.get("category") or "未分类") for a in picked}
    lines = [f"{i}. [{a.get('category') or '未分类'}] {a['title']} —— {a.get('summary') or ''}"[:240]
             for i, a in enumerate(picked, 1)]
    sys_prompt = PROMPT
    extra = (cfg.get("prompt") or "").strip()
    if extra:
        sys_prompt += f"\n\n额外要求：{extra}"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    payload: dict = {
        "model": model,
        "messages": [{"role": "system", "content": sys_prompt}, {"role": "user", "content": "\n".join(lines)}],
    }
    if not _no_temperature(model):
        payload["temperature"] = 0.3
    if cfg.get("disable_thinking", True):
        payload["reasoning_effort"] = "none"
    with httpx.Client(timeout=_client_timeout(timeout), transport=transport) as c:
        r = _post_chat(c, endpoint(base_url), headers, payload)
    if r.status_code >= 400:
        raise AIError(_http_err_msg(r))
    try:
        content = _extract_content(r.json())
    except AIError:
        raise
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise AIError("AI 接口返回格式不对（请确认是 OpenAI 兼容接口）") from e
    points, categories = parse_summary(content, len(picked), valid_categories=cats)
    if not points and not categories:
        raise AIError("AI 没有返回有效的总结内容")
    return points, picked, categories
