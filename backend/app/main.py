import ipaddress
import logging
import os
from contextlib import asynccontextmanager, contextmanager
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database import run_migrations
from app.logging_config import (
    RequestIdFilter,
    StructuredFormatter,
    setup_logging,
)
from app.observability import render_metrics, request_logging_middleware
from app.routers import (
    admin,
    attendance,
    auth,
    backups,
    classlog,
    homework,
    meta,
    mobile,
    quizzes,
    students,
    uploads,
    workbench,
)
from app.security import decode_token
from app.tenant import reset_tenant, set_tenant  # 导入即注册 ORM 租户隔离事件
from app.upload_serving import SafeUploadsStaticFiles

# 基础日志配置（结构化单行日志 + request-id）
LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs")
os.makedirs(LOG_DIR, exist_ok=True)
setup_logging()


def _setup_file_logging() -> None:
    """把日志落盘到 backend/logs/teachhub.log（按天滚动，保留 30 天）。

    必须在 run_migrations() 之后调用：alembic 的 command.upgrade 会重置
    root logger 的 handler，若在此之前 addHandler 会被清空。

    同时显式把文件 handler 挂到 teachhub.access，并解除 uvicorn dictConfig
    （disable_existing_loggers=True）对该 logger 的禁用，确保访问日志落盘。
    """
    handler = TimedRotatingFileHandler(
        os.path.join(LOG_DIR, "teachhub.log"),
        when="midnight",
        interval=1,
        backupCount=30,
        encoding="utf-8",
    )
    handler.setFormatter(StructuredFormatter())
    handler.addFilter(RequestIdFilter())
    handler.setLevel(logging.INFO)

    root = logging.getLogger()
    if not any(isinstance(h, TimedRotatingFileHandler) for h in root.handlers):
        root.addHandler(handler)

    # 访问日志 logger：强制启用并直接挂 handler，避免被 uvicorn 禁用
    access = logging.getLogger("teachhub.access")
    access.disabled = False
    access.propagate = False
    access.setLevel(logging.INFO)
    if not any(isinstance(h, TimedRotatingFileHandler) for h in access.handlers):
        access.addHandler(handler)

    # 迁移（alembic fileConfig）会重置 root handler/level，这里重新统一安装，
    # 确保控制台 handler 也带结构化 formatter + request-id filter。
    setup_logging()


logger = logging.getLogger("teachhub")

# 确保上传目录存在
os.makedirs(settings.UPLOAD_DIR, exist_ok=True)


# =========================================================================== #
# 应用生命周期（FA-01）
#
# 🔴 启动副作用只能在 FastAPI 的 lifespan（Lifespan Events）里跑，**禁止回到 import 期**：
# import 期执行会让任何 `import app.main` 的进程（脚本、`pytest --collect-only`、alembic
# 自身）都跑一遍数据库迁移（这正是 `start.sh` 里「只能 workers=1」的根因），且没有对应的
# "结束"钩子释放 engine / 批改线程池，迁移失败还会抛在 uvicorn loader 里难以定位。
# 顺序固定 迁移 → 日志 → 对账；`yield` 之后补清理 engine / 线程池。
# =========================================================================== #
@contextmanager
def _migration_lock():
    """跨进程互斥的迁移锁（尽力而为，失败即退化为无锁）。

    ``uvicorn --workers N`` 会为**每个** worker 进程各跑一次 lifespan；若不加锁，
    N 个进程会并发 ``alembic upgrade head`` —— MySQL 下表现为 DDL 死锁或
    ``duplicate column`` 之类错误，worker 启动失败后被反复重启（表现为服务抖动）。

    只用 POSIX 的 ``fcntl.flock``：Windows 无该模块（开发机通常是 Windows + SQLite、
    单进程，本来就不需要锁），ImportError 时退化为无锁，不引入跨平台依赖。
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows 开发环境
        yield
        return

    lock_path = os.path.join(LOG_DIR, ".migrate.lock")
    handle = open(lock_path, "w", encoding="utf-8")  # noqa: SIM115 - 需与 flock 同生命周期
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _should_run_startup_migrations() -> bool:
    """启动时是否执行 Alembic 迁移（**默认执行**）。

    只有显式设置 ``SKIP_STARTUP_MIGRATIONS=1`` 才跳过。用途仅限测试进程：
    ``tests/conftest.py`` 用 ``Base.metadata.create_all`` 直接建库（schema 由模型
    定义、与 Alembic 版本表无关），再跑一遍迁移链既慢又会与已存在的表冲突。

    **生产不设该变量 ⇒ 行为与改动前完全一致（fail-fast 迁移）。**
    """
    return os.getenv("SKIP_STARTUP_MIGRATIONS", "").strip().lower() not in ("1", "true", "yes")


def _run_startup_tasks() -> None:
    """启动副作用：迁移 → 日志落盘 → 对账（顺序不可调换）。"""
    if _should_run_startup_migrations():
        with _migration_lock():
            run_migrations()
    else:
        logger.info("SKIP_STARTUP_MIGRATIONS 已设置：跳过 Alembic 迁移（仅测试环境应出现）")

    # 必须在迁移之后：alembic 的 fileConfig 会重置 root handler
    _setup_file_logging()

    _reconcile_interrupted_grading()


def _run_shutdown_tasks() -> None:
    """关闭副作用：释放批改线程池与数据库连接池（幂等）。"""
    from app.database import engine
    from app.services import ai_grading

    # 不等待排队任务：关闭路径不能被一次慢模型调用阻塞（进程本来就要退出了）
    ai_grading.shutdown_grading_executor(wait=False)
    engine.dispose()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """应用生命周期钩子（替代原来的 import 期副作用）。

    Args:
        _app: FastAPI 实例（Starlette 传入，本函数不使用）。
    """
    _run_startup_tasks()
    try:
        yield
    finally:
        _run_shutdown_tasks()


def _docs_kwargs(env: str) -> dict:
    """按运行环境决定 FastAPI 交互式文档的开关（纯函数，便于单测）。

    production 下返回 ``docs_url=None, redoc_url=None`` 关闭 /docs 与 /redoc，
    避免对外暴露完整 API 结构；其他环境返回空 dict，保持默认行为（文档开启）。
    """
    if env == "production":
        return {"docs_url": None, "redoc_url": None}
    return {}


app = FastAPI(
    title=f"{settings.APP_NAME} API",
    description="""
## TeachHub —— 教学与班主任一体化工作平台

三大功能模块：

- **作业提交平台**（学生端）：学生登录后发布/提交作业、优秀作品互评、编程练习推荐
- **教师工作台**（管理端）：学生、成绩、考勤、积分、沟通、资源、试卷、座位
- **班级日志**（管理端）：工作日志、计划总结、课程表、活动、谈心、返校、表现、评语

### 权限说明

- `student` 学生 —— 仅能访问作业提交平台
- `teacher` 教师 / `school_admin` 学校管理员 —— 通过 `/admin` 进入后台，管理本校功能
- `super_admin` 平台超管 —— 跨学校管理全部租户

数据按 `school_id` 租户隔离，由 ORM 层自动为查询注入过滤（含 `db.get`），跨校访问返回 404。
""",
    version=settings.APP_VERSION,
    **_docs_kwargs(settings.ENV),
    lifespan=lifespan,
)

# ⚠️ 中间件注册顺序有硬约束（Starlette「后注册 = 更外层」；此处指**用户中间件**共 5 层，
# 注册由内到外，更外层还有框架自带的 `ServerErrorMiddleware`）：
# 租户 → GZip → CORS → 前端缓存头 → 日志。CORS 若早于租户注册，租户对旧 token 的早期
# 401 会缺 `Access-Control-Allow-Origin`（探针实测）；日志必须最后注册才在最外层。
# GZip 先于 CORS 只是沿用既有约定 —— 二者正交（GZip 只改 body 与 `Content-Encoding`、
# CORS 只改 header），互换注册顺序后跨域头与压缩均正常（探针实测），别写成「压缩会吃
# 跨域头」。逐层理由见各自的注册点。

# 限流：复用 auth 模块创建的 limiter 实例（slowapi 要求所有被 @limiter.limit 装饰的
# 路由共享同一个 Limiter 实例，否则计数会各自独立、限流失效）。
app.state.limiter = auth.limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc: RequestValidationError):
    """把 Pydantic 校验错误转为友好提示（否则前端只能拿到英文结构体）。"""
    errors = exc.errors()
    if errors:
        loc = [str(x) for x in errors[0].get("loc", []) if x not in ("body", "query", "path")]
        field = ".".join(loc) or "参数"
        return JSONResponse(status_code=422, content={"detail": f"参数校验失败：{field}"})
    return JSONResponse(status_code=422, content={"detail": "参数校验失败"})


@app.exception_handler(IntegrityError)
async def integrity_error_handler(request, exc: IntegrityError):
    """数据库完整性约束冲突 → 409，而不是笼统的 500。

    唯一性约束现在是**最后一道防线**：应用层会先做「先查后插」的友好校验（返回 400），
    但并发提交、批量导入、多条写入路径并存时仍可能撞上约束。这里统一收敛为 409 +
    中文提示，既避免把驱动的原始报错（含表名、字段名）泄漏给前端，也保证并发场景下
    用户看到的是可理解的提示而不是「服务器内部错误」。
    """
    raw = str(getattr(exc, "orig", exc))
    # ⚠️ 不同方言的报错文本形态不同，两边的特征串都要认，否则会静默落到通用分支：
    # - MySQL：`(1062, "Duplicate entry 'staff:1-x' for key 'users.uq_user_scope_username'")`
    #   报的是**索引名**，注意它含 `scope_username` 但**不含** `username_scope`；
    # - SQLite：`UNIQUE constraint failed: users.username_scope, users.username`
    #   报的是**列名**。
    if any(
        token in raw
        for token in ("uq_user_scope_username", "username_scope", "uq_user_class_username")
    ):
        detail = "该账号在本校（或本班）内已存在，请更换用户名"
    elif "foreign key" in raw.lower():
        detail = "数据冲突：关联的记录已不存在，请刷新后重试"
    else:
        detail = "数据冲突：已存在重复记录，请检查后重试"
    logger.warning("数据库完整性约束冲突: %s %s -> %s", request.method, request.url.path, raw)
    return JSONResponse(status_code=409, content={"detail": detail})


def _cors_headers(request: Request) -> dict:
    """为**绕过 CORSMiddleware** 的响应手工补上跨域头。

    `@app.exception_handler(Exception)` 由 Starlette 的 `ServerErrorMiddleware` 执行，
    而它位于**所有用户中间件之外**（含 CORSMiddleware）—— 未捕获异常向上冒泡时直接
    绕过了 CORS，因此 500 响应会缺少 `Access-Control-Allow-Origin`，浏览器按 CORS 失败
    处理，前端只能看到笼统的网络错误而拿不到真实状态码。这里按白名单回显 Origin 补上。
    """
    origin = request.headers.get("origin")
    if not origin:
        return {}
    allowed = settings.CORS_ORIGINS or []
    if origin in allowed or "*" in allowed:
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Vary": "Origin",
        }
    return {}


@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc: Exception):
    """兜底异常处理：记录完整堆栈，返回统一的 500 结构，避免泄漏内部细节。"""
    logger.exception("未处理的异常: %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "服务器内部错误，请稍后重试"},
        headers=_cors_headers(request),
    )


@app.middleware("http")
async def tenant_context_middleware(request, call_next):
    """从 JWT 解析 school_id 写入租户上下文，供 ORM 层自动隔离使用。

    - 无 Authorization：公开接口（登录/注册/学校列表），不加过滤
    - 平台超管：school_id 为 NULL，不加过滤（跨租户）
    - 其余账号：按 school_id 过滤
    - 旧版 token（payload 无 school_id 字段）：直接 401，强制重新登录
    """
    header = request.headers.get("authorization", "")
    tokens = None
    if header.lower().startswith("bearer "):
        try:
            payload = decode_token(header.split(" ", 1)[1].strip())
        except Exception:
            payload = None
        if payload is not None:
            if "school_id" not in payload:
                return JSONResponse(
                    status_code=401, content={"detail": "登录已过期，请重新登录"}
                )
            if payload.get("sub"):
                tokens = set_tenant(payload.get("school_id"))
    try:
        return await call_next(request)
    finally:
        if tokens is not None:
            reset_tenant(tokens)


# GZip 注册在 CORS **之前**：Starlette 是「后注册 = 更外层」，这样 CORS 保持在最外层。
# ⚠️ 别写成「压缩会吃掉跨域头」—— 二者正交（GZip 改 body/`Content-Encoding`、CORS 只改
# header），互换注册顺序后 ACAO 与 gzip 均正常（探针实测）。前端静态产物（单文件 1.3MB）
# 靠它把传输量压到约 1/7，也是线上「页面加载不出来」的首要修复项（docs/DEVELOPMENT.md §7.1）。
app.add_middleware(GZipMiddleware, minimum_size=1024)


# CORS 中间件必须注册在租户中间件**之后**：Starlette 是「后注册 = 更外层」，
# 这样 CORS 才在租户中间件外层，租户中间件对旧版 token 的早期 401 也会带上 CORS 头。
# 仍注册在日志中间件之前，日志保持最外层、可记录到所有请求的最终状态与耗时。
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _frontend_cache_headers(request: Request, call_next):
    """给前端静态产物补缓存头（仅在 `SERVE_FRONTEND` 开启时有意义）。

    - `/assets/*` 的文件名带内容哈希 ⇒ 可长期缓存，构建变化时 URL 自然改变；
    - `index.html` / SPA 回落出的 HTML ⇒ 必须 `no-cache`，否则发版后用户仍按旧清单
      去请求已删除的旧 chunk，表现为白屏或「页面卡住不动」。
    """
    response = await call_next(request)
    if not settings.SERVE_FRONTEND:
        return response
    path = request.url.path
    if path.startswith("/assets/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path in ("", "/") or path.endswith(".html"):
        response.headers["Cache-Control"] = "no-cache"
    return response


# 访问日志 + 指标中间件（置于最外层，确保能记录到所有请求的最终状态与耗时）
app.middleware("http")(request_logging_middleware)


# 上传目录的静态直读。**不能**换回裸 `StaticFiles`（RBT-78）：
# 白名单里有 .html/.js/.css（网页/编程课的作业类型，不能拒收），同源直出即可执行任意 JS
# 并读走 localStorage 里的令牌。`SafeUploadsStaticFiles` 对可渲染类型强制
# `Content-Disposition: attachment` + `nosniff` + `CSP: sandbox`（见 app/upload_serving.py）。
app.mount("/uploads", SafeUploadsStaticFiles(directory=settings.UPLOAD_DIR), name="uploads")

app.include_router(auth.router)
app.include_router(meta.router)
app.include_router(homework.router)
app.include_router(quizzes.router)
app.include_router(students.router)
app.include_router(mobile.router)
app.include_router(attendance.router)
app.include_router(workbench.router)
app.include_router(classlog.router)
app.include_router(admin.router)
app.include_router(uploads.router)
app.include_router(backups.router)

# 🔴 这里**不再**执行 run_migrations() / _setup_file_logging() / 启动对账：三者已迁到
# 上方 `lifespan`（FA-01，理由见那里的说明），顺序与依赖关系不变（见 `_run_startup_tasks`）。


def _reconcile_interrupted_grading() -> None:
    """启动兜底：把上次进程中断遗留的 pending 批改标记为失败。

    由 ``lifespan`` 的启动阶段调用（必须在 ``_setup_file_logging`` 之后，
    这样这里的 WARNING 才会落盘）。
    """
    from app.database import SessionLocal
    from app.services import ai_grading
    from app.tenant import tenant_scope

    db = SessionLocal()
    try:
        with tenant_scope(None):
            n = ai_grading.reconcile_stale_pending(db)
        if n:
            logger.warning("启动兜底：%s 条中断的 AI 批改已标记为失败", n)
    except Exception:
        logger.exception("启动兜底清理 AI 批改 pending 行失败（忽略）")
    finally:
        db.close()


@app.get("/", tags=["运维"])
def root():
    # 单端口部署时根路径必须给前端入口：否则用户打开域名看到的是下面这段 JSON。
    # 注意 FastAPI 按**注册顺序**匹配：此路由在 import 期注册，早于 `_mount_frontend()`
    # 里的 SPA 回落（`/{full_path:path}`），因此不会被后者覆盖。
    if settings.SERVE_FRONTEND:
        index = Path(settings.FRONTEND_DIST).resolve() / "index.html"
        if index.is_file():
            return FileResponse(index)
    info = {"name": settings.APP_NAME, "version": settings.APP_VERSION}
    if settings.ENV != "production":
        info["docs"] = "/docs"
    return info


@app.get("/health", tags=["运维"])
def health():
    """健康检查（公开）。

    被 `start.sh` 的就绪探测依赖，
    因此**必须保持公开**；且只返回 `{"status": "ok"}`，不含任何敏感信息。
    """
    return {"status": "ok"}


# /metrics 仅允许「内网 / 回环」来源访问。为何不是 require_super_admin：
# Prometheus 抓取无法方便地携带会过期的 super_admin JWT，加该鉴权会直接打断
# README/ARCHITECTURE 已记录的 Prometheus 接入；而 Prometheus 通常与本服务同处
# 内网或本机，用网段白名单既能挡住公网探测，又不破坏既有抓取。
# ⚠️ 局限：若前面挂了对公网暴露的反向代理，源地址会变成代理 IP（可能落进内网段），
# 此时应在代理层再限制 /metrics，或改为带鉴权的抓取。
_METRICS_ALLOWED_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),      # IPv4 回环
    ipaddress.ip_network("::1/128"),          # IPv6 回环
    ipaddress.ip_network("10.0.0.0/8"),       # 私有网段
    ipaddress.ip_network("172.16.0.0/12"),    # 私有网段
    ipaddress.ip_network("192.168.0.0/16"),   # 私有网段
    ipaddress.ip_network("fc00::/7"),         # IPv6 唯一本地地址
    ipaddress.ip_network("fe80::/10"),        # IPv6 链路本地
)


def _is_internal_client(request: Request) -> bool:
    """判断请求来源是否为内网 / 回环地址（无法解析出 IP 时一律视为非内网）。"""
    client = request.client
    if client is None or not client.host:
        return False
    try:
        ip = ipaddress.ip_address(client.host)
    except ValueError:
        return False
    return any(ip in net for net in _METRICS_ALLOWED_NETWORKS)


@app.get("/metrics", tags=["运维"])
def metrics(request: Request):
    """Prometheus 指标端点：供 Prometheus / Grafana 抓取。

    暴露路径级请求量与状态码分布（潜在信息泄露面），故仅限内网 / 回环来源访问，
    非内网一律 403（`/health` 保持公开，见 `health()`）。
    """
    from fastapi.responses import PlainTextResponse

    if not _is_internal_client(request):
        raise HTTPException(status_code=403, detail="仅允许内网访问")
    return PlainTextResponse(render_metrics(), media_type="text/plain; version=0.0.4")


# ---------------- 前端静态产物托管（生产单端口部署，SERVE_FRONTEND=1 时启用） ----------------
def _mount_frontend() -> None:
    """把 `frontend/dist` 挂到后端根路径，替代生产环境里的 Vite dev server。

    设计要点：
    - `/assets` 交给 StaticFiles 直出（文件名带内容哈希，配合长缓存）；
    - 其余非 API 路径统一回落到 `index.html`，保证 `/students` 这类前端路由可直接刷新
      （SPA history 模式否则会 404 —— 这是切到静态托管后最容易漏的一步）；
    - 只在 `SERVE_FRONTEND` 开启时注册，开发态与测试态的路由表完全不变。
    """
    dist = Path(settings.FRONTEND_DIST).resolve()
    index = dist / "index.html"
    if not index.is_file():
        logger.warning(
            "SERVE_FRONTEND 已开启，但未找到构建产物 %s —— 请先执行 `npm run build`", dist
        )
        return

    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="spa-assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str):
        """SPA 回落：真实存在的静态文件直接返回，其余（前端路由）交给 index.html。"""
        if full_path:
            candidate = (dist / full_path).resolve()
            # 防目录穿越：realpath 之后仍须落在 dist 之内
            if candidate.is_file() and str(candidate).startswith(str(dist) + os.sep):
                return FileResponse(candidate)
        return FileResponse(index)


if settings.SERVE_FRONTEND:
    _mount_frontend()
