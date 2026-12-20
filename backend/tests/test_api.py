"""接口：安装向导、登录、设置（密钥遮挡与加密存储）、推送渠道、各期与公开只读页。"""
import time

from fastapi.testclient import TestClient

from app import digest, feeds, notify, prefs
from app.main import app
from app.models import Article, Setting
from fake import FakeFreshRSS, item


def login(c):
    if not c.get("/api/auth/status").json()["initialized"]:
        r = c.post("/api/auth/setup", json={"username": "admin", "password": "secret1"})
        assert r.status_code == 200
    tok = c.post("/api/auth/login", json={"username": "admin", "password": "secret1"}).json()["token"]
    return {"Authorization": "Bearer " + tok}


def test_auth_flow(db):
    with TestClient(app) as c:
        hp = c.get("/api/health")
        assert hp.status_code == 200 and hp.json()["db"] is True
        assert hp.headers["x-content-type-options"] == "nosniff"
        assert hp.headers["x-frame-options"] == "DENY"
        assert hp.headers["referrer-policy"] == "no-referrer"
        assert c.get("/api/overview").status_code == 401
        assert c.get("/api/setup/status").json()["configured"] is True
        h = login(c)
        assert c.post("/api/auth/setup", json={"username": "x", "password": "secret2"}).status_code == 400
        assert c.post("/api/auth/login", json={"username": "admin", "password": "bad"}).status_code == 401
        assert c.get("/api/auth/me", headers=h).json() == {"username": "admin"}
        r = c.post("/api/auth/password", json={"old_password": "secret1", "new_password": "secret9"}, headers=h).json()
        assert c.get("/api/auth/me", headers=h).status_code == 401          # 旧令牌失效
        assert c.get("/api/auth/me", headers={"Authorization": "Bearer " + r["token"]}).status_code == 200


def test_settings_mask_and_encrypt(db):
    with TestClient(app) as c:
        h = login(c)
        r = c.put("/api/settings/freshrss", headers=h, json={"url": "https://rss.example.com/", "username": "me",
                                                             "api_password": "supersecret", "categories": ["科技"]}).json()
        assert r["api_password"] == "supe…" and r["url"] == "https://rss.example.com"
        raw = db.get(Setting, "freshrss").value
        assert "supersecret" not in raw and "enc:" in raw
        # 原样提交遮挡值：沿用原密码
        c.put("/api/settings/freshrss", headers=h, json={**r, "categories": []})
        assert prefs.get("freshrss")["api_password"] == "supersecret"
        # 改了地址还提交遮挡值：拒绝，免得把密码送到别的服务器
        bad = c.put("/api/settings/freshrss", headers=h, json={**r, "url": "https://evil.example.com"})
        assert bad.status_code == 400 and "重新填写" in bad.json()["detail"]

        r = c.put("/api/settings/ai", headers=h, json={"enabled": False, "base_url": "https://api.deepseek.com/v1",
                                                       "api_key": "sk-1234567890", "model": "deepseek-chat"}).json()
        assert r["api_key"] == "sk-1…" and prefs.get("ai")["api_key"] == "sk-1234567890"
        assert c.put("/api/settings/ai", headers=h, json={"enabled": True, "base_url": "", "api_key": "", "model": ""}).status_code == 400

        s = c.put("/api/settings/schedule", headers=h, json={"morning_on": True, "morning": "07:30", "evening_on": True,
                                                             "evening": "07:30", "per_category": 10})
        assert s.status_code == 400
        s = c.put("/api/settings/schedule", headers=h, json={"morning_on": True, "morning": "07:30", "evening_on": False,
                                                             "evening": "20:00", "per_category": 5}).json()
        assert s["morning"] == "07:30" and s["per_category"] == 8
        assert c.put("/api/settings/site", headers=h, json={"public_url": "news.me", "retention_days": 10}).status_code == 400


def test_notify_channels(db, monkeypatch):
    with TestClient(app) as c:
        h = login(c)
        r = c.put("/api/notify", headers=h, json={"config": {"bark": {"enabled": True, "urls": ["https://api.day.app/KEY1234567890abc"]}}})
        assert r.status_code == 200 and r.json()["enabled"] == ["bark"]
        assert r.json()["config"]["bark"]["urls"][0].endswith("…")
        raw = db.get(Setting, "notify_config").value
        assert "KEY1234567890abc" not in raw
        assert notify.load_config()["bark"]["urls"] == ["https://api.day.app/KEY1234567890abc"]
        bad = c.put("/api/notify", headers=h, json={"config": {"telegram": {"enabled": True}}})
        assert bad.status_code == 400 and "bot_token" in bad.json()["detail"]
        sent = []
        monkeypatch.setattr(notify, "send_one", lambda t, cfg, title, text: sent.append((t, cfg["urls"])))
        assert c.post("/api/notify/test", headers=h, json={"channel": "bark", "config": r.json()["config"]["bark"]}).json()["ok"]
        assert sent == [("bark", ["https://api.day.app/KEY1234567890abc"])]


def test_issues_and_public_page(db, monkeypatch):
    prefs.put(db, "freshrss", {"url": "https://rss.example.com", "username": "me", "api_password": "apipass", "categories": []})
    prefs.put(db, "site", {"public_url": "https://news.me", "retention_days": 10})
    notify.save_config(db, {"bark": {"enabled": True, "urls": ["https://api.day.app/K"]}})
    db.commit()
    sent = []
    monkeypatch.setattr(notify, "_send_rich", lambda t, c, title, text, fmt: sent.append((title, text)))
    fake = FakeFreshRSS([item(i, int(time.time()) - 600 + i) for i in range(1, 4)])
    it = digest.run(db, "manual", client=fake.client())
    assert sent and sent[0][0].startswith("我的新闻 · 即时推送") and f"https://news.me/i/{it.id}?t={it.token}" in sent[0][1]
    with TestClient(app) as c:
        h = login(c)
        lst = c.get("/api/issues", headers=h).json()
        assert lst[0]["id"] == it.id and lst[0]["deliveries"][0] == {"channel": "bark", "ok": True, "error": None}
        full = c.get(f"/api/issues/{it.id}", headers=h).json()
        assert full["total"] == 3 and full["link"].endswith(it.token) and full["sections"][0]["category"] == "科技"
        assert c.get(f"/api/public/issues/{it.id}", params={"t": "wrongtoken"}).status_code == 404
        pub = c.get(f"/api/public/issues/{it.id}", params={"t": it.token}).json()
        assert pub["total"] == 3 and "token" not in pub and "deliveries" not in pub
        assert pub["highlights"] == full["highlights"]
        r = c.post(f"/api/issues/{it.id}/repush", headers=h, json={"channels": ["bark"]}).json()
        assert r["status"] == "sent" and len(sent) == 2
        ov = c.get("/api/overview", headers=h).json()
        assert ov["freshrss"] is True and ov["channels"] == ["bark"] and ov["last"]["id"] == it.id


def test_push_requires_config(db):
    prefs.put(db, "feeds", {"off": [f["id"] for f in feeds.BUILTIN]})
    db.commit()
    with TestClient(app) as c:
        h = login(c)
        r = c.post("/api/issues/push", headers=h, json={"kind": "manual"})
        assert r.status_code == 400 and "FreshRSS" in r.json()["detail"]
        assert c.post("/api/issues/preview", headers=h, json={"kind": "manual"}).status_code == 400


def test_ai_settings_test_and_issue_summarize(db, monkeypatch):
    from app import ai
    with TestClient(app) as c:
        h = login(c)
        # 缺必填项开启失败
        assert c.put("/api/settings/ai", headers=h, json={"enabled": True, "base_url": "https://api.openai.com/v1",
                                                          "api_key": "", "model": "gpt-4o-mini"}).status_code == 400
        # 完整 OpenAI 配置可以开启
        r = c.put("/api/settings/ai", headers=h, json={"enabled": True, "base_url": "https://api.openai.com/v1",
                                                       "api_key": "sk-openai-secret", "model": "gpt-4o-mini",
                                                       "prompt": "简洁中文"}).json()
        assert r["enabled"] is True and r["api_key"] == "sk-o…" and r["prompt"] == "简洁中文"
        assert c.get("/api/settings/ai", headers=h).json()["enabled"] is True
        assert c.get("/api/overview", headers=h).json()["ai"] is True
        # 改了接口地址仍提交遮挡 Key：拒绝
        assert c.put("/api/settings/ai", headers=h, json={**r, "base_url": "https://evil.example.com/v1"}).status_code == 400
        # 本地 Ollama / llama.cpp / vLLM 允许不填 API Key，支持自定义超时和最大文章数
        loc = c.put("/api/settings/ai", headers=h, json={"enabled": True, "base_url": "http://127.0.0.1:11434/v1",
                                                         "api_key": "", "model": "qwen4-35b-a3b-unbound",
                                                         "timeout": 300, "max_articles": 60})
        assert loc.status_code == 200 and loc.json()["enabled"] is True
        assert loc.json()["timeout"] == 300 and loc.json()["max_articles"] == 60

        # 快速连接检查、模型列表拉取与示例测试
        monkeypatch.setattr(ai, "check_connection", lambda cfg, transport=None: {"ok": True, "model": cfg["model"], "latency_ms": 420, "reply": "OK"})
        chk = c.post("/api/settings/ai/check", headers=h, json=loc.json())
        assert chk.status_code == 200 and chk.json()["ok"] is True and chk.json()["latency_ms"] == 420
        monkeypatch.setattr(ai, "list_models", lambda cfg, transport=None: ["gpt-4o-mini", "deepseek-chat"])
        m = c.post("/api/settings/ai/models", headers=h, json=loc.json())
        assert m.status_code == 200 and m.json() == {"ok": True, "models": ["gpt-4o-mini", "deepseek-chat"]}
        monkeypatch.setattr(
            ai, "summarize",
            lambda cfg, arts, transport=None: (
                [{"text": "AI 要点", "refs": [1]}],
                arts,
                {"overview": "总览", "themes": [{"name": "", "insight": ""}]},
                {},
            ),
        )
        t = c.post("/api/settings/ai/test", headers=h, json=loc.json())
        assert t.status_code == 200
        assert t.json()["points"][0]["text"] == "AI 要点" and t.json()["brief"]["overview"] == "总览"
        assert t.json()["articles"] == 0             # 还没有新闻：用示例
        db.add(Article(id="r1", title="真实新闻", category="科技", url="https://x.com/r", crawled=int(time.time()) - 60))
        db.commit()
        t = c.post("/api/settings/ai/test", headers=h, json=loc.json()).json()
        assert t["articles"] == 1 and t["points"][0]["refs"] == [{"title": "真实新闻", "url": "https://x.com/r"}]
        db.query(Article).delete()
        db.commit()

        # 对已有期别手动生成 AI 总结，列表 has_ai 与公开页同步更新
        prefs.put(db, "ai", {"enabled": False, "base_url": "http://127.0.0.1:11434/v1", "api_key": "", "model": "qwen2.5:7b"})
        prefs.put(db, "freshrss", {"url": "https://rss.example.com", "username": "me", "api_password": "apipass", "categories": []})
        db.commit()
        fake = FakeFreshRSS([item(1, int(time.time()) - 600, title="新发布", cat="科技")])
        it = digest.run(db, "manual", client=fake.client())
        assert c.get("/api/issues", headers=h).json()[0]["has_ai"] is False
        s = c.post(f"/api/issues/{it.id}/summarize", headers=h)
        assert s.status_code == 200
        body = s.json()
        assert body["ai_points"][0]["text"] == "AI 要点" and body["ai_brief"]["overview"] == "总览"
        assert c.get("/api/issues", headers=h).json()[0]["has_ai"] is True
        pub = c.get(f"/api/public/issues/{it.id}", params={"t": it.token}).json()
        assert pub["ai_points"][0]["text"] == "AI 要点" and pub["ai_brief"]["overview"] == "总览"

        # 并发立即推送返回 409
        from app import scheduler
        notify.save_config(db, {"bark": {"enabled": True, "urls": ["https://api.day.app/K"]}})
        db.commit()
        monkeypatch.setattr(scheduler, "run_issue", lambda kind, wait=True: (_ for _ in ()).throw(scheduler.Busy("busy")))
        assert c.post("/api/issues/push", headers=h, json={"kind": "manual"}).status_code == 409
