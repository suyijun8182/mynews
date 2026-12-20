import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import __version__, database, digest, scheduler
from app.config import get_settings
from app.routers import auth, issues, settings, setup
from app.security import ensure_admin, forget_secret, setup_code

FRONTEND_DIR = os.environ.get("FRONTEND_DIR", os.path.join(os.path.dirname(__file__), "..", "frontend_dist"))


def _on_db_ready():
    """数据库连接成功后（启动时或安装向导保存后）：建管理员、按保存的时间排早晚报、补发停机时错过的"""
    forget_secret()
    ensure_admin()
    with database.session() as db:
        digest.upgrade(db)
    scheduler.reschedule()
    scheduler.catch_up_soon()
    print("[startup] 数据库已连接", flush=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    database.add_ready_hook(_on_db_ready)
    scheduler.start(run_jobs=not os.environ.get("MYNEWS_NO_JOBS"), wait_for_db=True)   # 先启动调度器，连库升级后再按设置排期
    if database.is_configured():
        _on_db_ready()
    elif database.configured_url():
        # 放到后台连接，网页可以立刻打开（MySQL 未就绪时会重试约 1 分钟，之后由定时重连接手）
        asyncio.get_running_loop().run_in_executor(None, lambda: database.connect_from_saved(force=True, retries=20))
    else:
        print("[startup] 未配置数据库，请在网页安装向导中填写 MySQL 信息", flush=True)
    print(f"[startup] 我的新闻 {__version__} 已启动，Web 端口 {s.http_port}", flush=True)
    print(f"[startup] 首次设置的安装码：{setup_code()}（只有从公网地址打开安装向导时才需要；内网访问不用）", flush=True)
    yield
    scheduler.stop()


app = FastAPI(title="MyNews", version=__version__, lifespan=lifespan)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("X-Timezone", get_settings().tz)     # 网页按推送所用的时区显示时间
    return resp


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    # 详情只进日志；返回给客户端的只有异常类型，避免带出内部路径 / SQL 等信息
    print(f"[error] {request.method} {request.url.path}: {exc!r}", flush=True)
    return JSONResponse(status_code=500, content={"detail": f"服务器内部错误：{type(exc).__name__}"})


for r in (setup.router, auth.router, settings.router, issues.router):
    app.include_router(r)


@app.get("/api/health")
def health():
    return {"ok": True, "version": __version__, "db": database.is_configured()}


if os.path.isdir(FRONTEND_DIR):
    app.mount("/assets", StaticFiles(directory=os.path.join(FRONTEND_DIR, "assets")), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        root = os.path.realpath(FRONTEND_DIR)
        f = os.path.realpath(os.path.join(root, path))
        if path and f.startswith(root + os.sep) and os.path.isfile(f):
            return FileResponse(f)
        if path.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))
