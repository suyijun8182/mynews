"""AI 新闻总结：OpenAI 兼容的 /chat/completions（OpenAI、DeepSeek、通义千问、Kimi、Ollama 及各类中转接口都能用）。

把本期文章编号后交给模型，一次调用同时提炼：
1. 5～8 条跨分类「今日要点」（带依据的文章编号，用来在消息和网页里附原文链接）；
2. 每个分类的一两句核心总结（categories）。

兼容不同模型输出：优先解析结构化 JSON 对象，其次兼容纯 JSON 数组，最后按行兜底拆分；
调用失败抛 AIError，由调用方记录错误后照常推送本地分类精选。
"""
import ipaddress
import json
import re
from urllib.parse import urlsplit

import httpx

MAX_INPUT = 150      # 最多给模型多少条（按分类轮流取，免得被某一个大分类占满）
TIMEOUT = 90.0

PROMPT = """你是专业新闻编辑。下面是本期从订阅源收集的新闻，每行格式为「编号. [分类] 标题 —— 摘要」。
请完成两项任务：
1. 提炼 5 到 8 条跨分类「今日要点」（points）：合并重复报道，优先重要、影响面广的事件，每条用一两句简洁中文概括，并附上最相关的 1～3 条新闻编号（refs）。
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


def _pick(articles: list[dict]) -> list[dict]:
    by_cat: dict[str, list] = {}
    for a in articles:
        by_cat.setdefault(a.get("category") or "", []).append(a)
    out, i = [], 0
    while len(out) < MAX_INPUT and any(i < len(v) for v in by_cat.values()):
        for v in by_cat.values():
            if i < len(v) and len(out) < MAX_INPUT:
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


def parse_summary(text: str, n: int, valid_categories: set[str] | None = None) -> tuple[list[dict], dict[str, str]]:
    """解析模型输出：优先 JSON 对象 {points, categories}；兼容 JSON 数组；最后按行拆分。"""
    s = (text or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S).strip()

    # 1. 优先尝试 JSON 对象
    for m in (re.search(r"\{.*\}", s, re.S),):
        if m:
            try:
                obj = json.loads(m.group(0))
                if isinstance(obj, dict) and ("points" in obj or "categories" in obj):
                    pts = _clean_points(obj.get("points") or [], n) if isinstance(obj.get("points"), list) else []
                    cats = _clean_categories(obj.get("categories"), valid_categories)
                    if pts or cats:
                        return pts, cats
            except (ValueError, TypeError):
                pass

    # 2. 兼容旧格式 JSON 数组 [{"text": ..., "refs": [...]}]
    m = re.search(r"\[.*\]", s, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
            if isinstance(data, list):
                pts = _clean_points(data, n)
                if pts:
                    return pts, {}
        except (ValueError, TypeError):
            pass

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


def summarize(cfg: dict, articles: list[dict], transport=None) -> tuple[list[dict], list[dict], dict[str, str]]:
    """返回 (今日要点, 交给模型的文章列表, 分类总结)：要点里的 refs 是文章列表的 1 起编号"""
    base_url = (cfg.get("base_url") or "").strip()
    api_key = (cfg.get("api_key") or "").strip()
    model = (cfg.get("model") or "").strip()
    if not base_url or not model or (not api_key and not is_local_url(base_url)):
        raise AIError("AI 总结没有配置完整（接口地址、API Key、模型）")
    picked = _pick(articles)
    if not picked:
        return [], [], {}
    cats = {(a.get("category") or "未分类") for a in picked}
    lines = [f"{i}. [{a.get('category') or '未分类'}] {a['title']} —— {a.get('summary') or ''}"[:300]
             for i, a in enumerate(picked, 1)]
    sys_prompt = PROMPT
    extra = (cfg.get("prompt") or "").strip()
    if extra:
        sys_prompt += f"\n\n额外要求：{extra}"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        with httpx.Client(timeout=TIMEOUT, transport=transport) as c:
            r = c.post(endpoint(base_url), headers=headers, json={
                "model": model, "temperature": 0.3,
                "messages": [{"role": "system", "content": sys_prompt}, {"role": "user", "content": "\n".join(lines)}]})
    except httpx.HTTPError as e:
        raise AIError(f"连不上 AI 接口：{type(e).__name__}") from e
    if r.status_code >= 400:
        raise AIError(f"AI 接口返回 HTTP {r.status_code}：{_extract_error(r)}")
    try:
        content = r.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise AIError("AI 接口返回格式不对（请确认是 OpenAI 兼容接口）") from e
    points, categories = parse_summary(content, len(picked), valid_categories=cats)
    if not points and not categories:
        raise AIError("AI 没有返回有效的总结内容")
    return points, picked, categories
