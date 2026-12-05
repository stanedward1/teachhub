"""应用配置中心：基于 pydantic-settings 统一从环境变量 / backend/.env 读取。

设计要点：
- 保留全部既有属性名与默认值（全局存在大量 ``settings.XXX`` 引用）。
- ``.env`` 使用绝对路径加载，避免受当前工作目录影响。
- ``CORS_ORIGINS`` 兼容「逗号分隔字符串」与「列表」两种形态。
- 生产环境强制校验 ``SECRET_KEY``（弱密钥 / 短密钥直接启动失败）。
"""
import logging
import os
from typing import Annotated

from dotenv import load_dotenv
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

logger = logging.getLogger(__name__)

# 兼容既有语义：把 .env 注入 os.environ，供其他仍使用 os.getenv 的模块（如 database.py）读取
load_dotenv()

# 仅供本地开发兜底，生产环境禁止使用
_DEV_SECRET_KEY = "teachhub-dev-secret-key"

# 🔴 历史上被 ``start.sh`` 硬编码写进 .env、且随仓库公开的字面量。
# 它一旦被用作 ``SECRET_KEY``，**任何读过仓库的人都能**：
#   ① 伪造任意身份的 access token（`security.py` 用它签 JWT，已实测可伪造 super_admin）；
#   ② 由 ``crypto._fernet()`` 的回落规则离线解开 ``ai_credentials`` 里的 API Key 明文。
# 因此它不只是「弱口令」，而是**已泄露的密钥**——任何环境都应拒绝，生产环境直接启动失败。
# `_DEV_SECRET_KEY` 同样随仓库公开，一并列入（作为「值」黑名单，与它「开发兜底」的角色不冲突：
# 兜底仍会生效，只是在生产环境会被拒绝、在开发环境会告警）。
# 🔴 R13-①（2026-11-27）：从 frozenset 精确匹配改为**标记串包含匹配** —— 精确匹配可被
# 「公开串 + 40 个 0」绕过（实测：长度 ≥32 过长度关、lower() 后不在集合里过黑名单关）。
_LEAKED_SECRET_MARKERS = ("teachhub-dev-secret-key",)

# 生产环境 SECRET_KEY 的最小长度（32 字符 ≈ 128 bit 熵的最低门槛）
_MIN_PROD_SECRET_KEY_LEN = 32


def _secret_weakness_reason(raw: str) -> str | None:
    """密钥泄露 / 弱熵检测，返回拒绝原因；``None`` = 通过。

    🔴 与 ``start.sh::preflight_prod_env`` 保持**同一套判据**（三重）：
    ① 包含公开串标记；② 最长连续重复字符 <8；③ 唯一字符数 ≥10。
    随机 64 位 hex 串的最长连续重复几乎必然 <8、唯一字符 12~16 —— 三条判据对
    正常随机密钥**零误伤**；而「公开串+40 个 0」的最长重复 = 40，必中。
    两边只允许实现不同（bash / python），**不允许口径不同**。
    """
    low = raw.lower()
    if any(marker in low for marker in _LEAKED_SECRET_MARKERS):
        return "包含随仓库公开的字面量（等同于密钥已泄露）"
    max_run = 1
    cur = 1
    for i in range(1, len(raw)):
        cur = cur + 1 if raw[i] == raw[i - 1] else 1
        if cur > max_run:
            max_run = cur
    if max_run >= 8:
        return "含大片重复字符（疑似「真串+填充」的绕过形态）"
    if len(set(raw)) < 10:
        return "字符种类过少（熵不足）"
    return None

# 学生积分初始基础分（每个学生默认 100 分，加减分在此基础上累加）
BASE_POINTS = 100

# 允许上传的文件扩展名白名单
ALLOWED_UPLOAD_EXTS = {
    # 图片
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
    # 文档
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    # 文本 / 压缩包
    ".txt", ".md", ".zip", ".rar", ".7z",
    # 代码 / 作业
    ".c", ".cpp", ".py", ".java", ".js", ".ts", ".html", ".css",
    # 网络实验：Cisco Packet Tracer 工程文件（二进制，浏览器按 octet-stream 下载）
    ".pkt",
}

# backend/.env 绝对路径
_ENV_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")


def _split_csv(value):
    """把「逗号分隔字符串」或序列统一成去空白后的字符串列表（供各列表型配置复用）。"""
    if value is None:
        return value
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return value


class Settings(BaseSettings):
    """全局配置项。"""

    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    APP_NAME: str = "TeachHub"
    APP_VERSION: str = "1.0.0"
    ENV: str = "development"  # development / production

    # 未配置时开发环境用兜底值；生产环境在下方强制校验
    SECRET_KEY: str = _DEV_SECRET_KEY
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440
    # 刷新令牌有效期（天）。F3：access token 过期后用它静默换取新的令牌对（轮换）。
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30

    # 数据库连接串：默认 MySQL（生产/开发统一），切换只需改此环境变量
    #   MySQL:      mysql+pymysql://user:pass@localhost:3306/teachhub?charset=utf8mb4
    #   SQLite:     sqlite:///./teachhub.db
    #   PostgreSQL: postgresql://user:pass@localhost:5432/teachhub
    DATABASE_URL: str = "mysql+pymysql://root:root@127.0.0.1:3306/teachhub?charset=utf8mb4"
    # 慢 SQL 日志阈值（秒）：单条语句执行耗时超过该值记 WARNING（见 app/database.py 的事件监听）
    SLOW_SQL_THRESHOLD_SECONDS: float = 1.0
    UPLOAD_DIR: str = os.path.join(os.path.dirname(os.path.dirname(__file__)), "uploads")
    # 头像存储目录：统一派生自 UPLOAD_DIR，避免「avatars」在三处硬编码。
    # 注意：这是磁盘路径，与前端访问的 URL 前缀「/uploads/avatars/」无关。
    AVATAR_DIR: str = os.path.join(UPLOAD_DIR, "avatars")

    # ---------------- 数据库备份 ----------------
    # 备份文件落盘目录。**默认与 uploads 分开**：备份是整库快照（含全部租户数据），
    # 而 uploads 目录会被 `/uploads` 静态路由对外下发 —— 两者混放等于把数据库
    # 明文备份公开下载（任何人都能 GET 到）。分开是这里唯一的硬要求。
    BACKUP_DIR: str = os.path.join(os.path.dirname(os.path.dirname(__file__)), "backups")
    # 保留最近的 N 份备份，超出后自动删最旧的。0 或负数表示不自动清理。
    BACKUP_KEEP: int = 20
    # 单次备份允许的最大行数保护：超过则拒绝（防止误把 GB 级库拖进内存）。
    # 备份走纯 Python 逐表导出，需要把表数据读进内存拼 SQL。
    BACKUP_MAX_ROWS: int = 2_000_000

    # ---------------- 前端静态产物托管（生产单端口部署） ----------------
    # 开启后由本服务直接下发 `frontend/dist`（含 GZip 与带哈希资源的长缓存），
    # 关闭时后端只提供 API —— 开发态仍由 Vite dev server 承载，行为不变。
    # 为什么需要：Vite dev server 按模块原样下发、无压缩、Cache-Control: no-cache，
    # 首屏实测 23 个请求 / 4.5MB；同一份代码构建后 gzip 首屏约 570KB。
    SERVE_FRONTEND: bool = False
    FRONTEND_DIST: str = os.path.normpath(
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "..", "frontend", "dist")
    )

    # 上传约束
    MAX_UPLOAD_SIZE: int = 20 * 1024 * 1024  # 默认 20MB
    ALLOWED_UPLOAD_EXTS: set[str] = ALLOWED_UPLOAD_EXTS

    # ---------------- AI 批改（docs/AI-GRADING-PRD.md） ----------------
    # 凭证加密主密钥（可选）。留空则由 SECRET_KEY 派生（开箱即用）；
    # 生产环境建议显式设置，以便日后轮换登录签名密钥时不牵连已存凭证的加解密。
    AI_CREDENTIAL_KEY: str = ""
    # 单次模型调用超时（秒）。批改在后台线程执行，不占用学生提交响应。
    AI_REQUEST_TIMEOUT: int = 60
    # 「任务 AI 综合分析」的单次调用超时（秒）。它与批改的**关键差异是同步**：教师在
    # 弹窗里线性等待这次响应，没有进度轮询兜底，因此**必须与前端该请求的等待上限对齐**：
    #
    #     最坏耗时 = 2 × AI_ANALYSIS_TIMEOUT（截断重试最多 2 次外呼）
    #               < frontend/src/api/index.js::ANALYSIS_TIMEOUT_MS（180000）
    #
    # 默认 60 ⇒ 最坏 120 秒，留 60 秒给建连 / 传输 / JSON 解析。若把本值调大，**必须
    # 同步调大前端常量**，否则会退回 2026-11 审计前那种必然路径：前端先超时 → 教师
    # 按提示重试 → 后端其实还在跑 → 再扣 1~2 次额度却拿不到任何结果。
    # （在途去重只挡「同一任务的并发分析」，挡不住客户端先于服务端放弃。）
    AI_ANALYSIS_TIMEOUT: int = 60
    # 每日调用次数上限（成本护栏）。总开关是平台级的，限额是唯一的成本刹车。
    AI_DEFAULT_DAILY_LIMIT: int = 200
    # 单次调用 max_tokens 上限（控制单次成本与超长输出）。
    # 推理模型（如 deepseek-flash）的思考 token 与正文 content 共用同一 max_tokens 预算，
    # 思考会挤占正文空间；批改已默认关闭思考（见 AI_THINKING_MODE），此处 2048 给正文留足余量。
    AI_DEFAULT_MAX_TOKENS: int = 2048
    # 思考模式开关：下发到请求体 ``thinking.type``；``disabled`` 关闭思考
    # （批改是有界抽取类任务，不需要长思考，且思考会挤占正文预算）。
    # 空串 = 不发送该字段，交由服务商默认行为。
    AI_THINKING_MODE: str = "disabled"
    # 思考强度：下发 ``reasoning_effort``（low/high/max）；空串 = 不发送，交由服务商默认。
    AI_REASONING_EFFORT: str = ""
    # 思考控制字段（``thinking`` / ``reasoning_effort``）的**下发白名单**：
    # 逗号分隔的 base_url 关键词（大小写不敏感，忽略空段）。这些是 DeepSeek 风格的
    # 专有字段，对不支持的 OpenAI 兼容端点发未知 body 字段可能直接 400，因此
    # **只对白名单内的端点下发**（不做自动能力探测——探测一次即一次真实外呼）。
    # 缺省仅 ``deepseek``，与白名单化之前的行为逐字一致；其他同样采用该字段形态的
    # 端点（如智谱 GLM）由运维把关键词追加进来即可，无需改代码、不新增 UI/DB 设置。
    AI_THINKING_HOST_KEYWORDS: str = "deepseek"
    # 截断重试时单次 max_tokens 的上限，防止重试把成本放大到不可控。
    AI_MAX_TOKENS_CEILING: int = 8192
    # 送入模型的输入字符上限（作业要求 + 正文 + 附件合并后截断）
    AI_MAX_INPUT_CHARS: int = 8000
    # 单个附件抽取出的文本字符上限
    AI_MAX_ATTACHMENT_CHARS: int = 6000
    # 单张图片送入多模态的字节上限。base64 后体积约 ×1.37，需明显小于 MAX_UPLOAD_SIZE，
    # 否则请求体会被上游拒收（20MB 图片 base64 后约 27MB，几乎必然失败）。
    AI_MAX_IMAGE_BYTES: int = 4 * 1024 * 1024
    # 一次批改最多送入模型的图片张数（附件图片 + 正文内嵌图片，全局合计）
    AI_MAX_IMAGES: int = 6
    # 图片预缩放的上限边长（像素）。官方每图 token 上限 1024，1300×1300 与 5000×5000
    # 消耗完全相同，原图直送纯浪费；仅在长边超过此值时缩到该值（绝不放大）。
    AI_IMAGE_MAX_SIDE: int = 1600
    # JPEG 编码质量（1-95）。有损压缩大幅减小体积，对模型识别几乎无损。
    AI_IMAGE_JPEG_QUALITY: int = 85
    # 整批图片（data URL）总字节护栏。官方请求体上限 48MiB，base64 后体积约 ×1.37，
    # 故留足余量限制在 24MiB，避免把整条请求撑爆被上游拒收。
    AI_IMAGE_MAX_TOTAL_BYTES: int = 24 * 1024 * 1024
    # 透传给 image_url.detail：original 保留原图，low 缩到 512×512 省 token，
    # auto 当前等价 original。置空字符串则不带该字段。
    AI_IMAGE_DETAIL: str = "original"

    # ---------------- AI 学伴（docs/DESIGN-AI学伴.md） ----------------
    # 单次模型调用超时（秒）。学伴是**同步阻塞**调用（学生当场等回答），与批改的
    # 后台线程范式不同：必须明显小于前端 axios 的 30000ms（``frontend/src/api/request.js``），
    # 否则会出现「后端刚好返回、前端已断连」的最坏状态 —— 后端算成功、额度已扣、
    # 消息已落库，而前端报超时、学生重试 ⇒ 双扣 + 双落库。
    # 压到 25s 即预留 5s 给网络与序列化（连接、TLS、服务端排队、DB、附件抽取）。
    # ⚠️ 因此本值**必须** < 30（前端超时毫秒数换算为秒）；调大前须同步调整前端该接口超时。
    AI_COMPANION_TIMEOUT: int = 25
    # 学伴每日调用次数上限缺省值（**平台池**，与批改的 AI_DEFAULT_DAILY_LIMIT=200 相互独立）。
    # 额度单位不同：批改额度单位是「份提交」（教师一点即 N 份，突发大额、可预估）；
    # 学伴额度单位是「次提问」（学生个体、小额、高频）。学伴使用独立计数表
    # ``ai_usage_daily_companion``，与批改的 ``ai_usage_daily`` 互不挤占（各自的成本刹车）。
    # ⚠️ 本值是**全平台**一天的总次数（成本刹车，跨所有学生），与下方
    # ``AI_COMPANION_DEFAULT_PER_STUDENT_DAILY_LIMIT``（**单个学生**的上限）叠加生效。
    # 6000 ≈ 支撑约 300 个满额学生（6000 / 20），由平台超管在 ``ai_companion_daily_limit``
    # 配置项中按真实用量校准（**保守工程估算起点，非实测最优值**）。
    AI_COMPANION_DEFAULT_DAILY_LIMIT: int = 6000
    # 每个学生的 AI 学伴每日次数上限缺省值（docs/DESIGN-AI学伴配额.md D3）。
    # 与平台池 ``AI_COMPANION_DEFAULT_DAILY_LIMIT`` **语义/单位/量级都不同**：
    # 平台池 = 全平台成本刹车；本值 = 单个学生的公平性上限。二者**叠加生效（双闸门）**。
    # 20 为保守工程估算（非实测）：一次正常作业求助约 3–8 次问答即足够，20 给足 2–3 轮
    # 卡壳余量，同时挡住「把学伴当搜索引擎刷」的滥用。由超管在
    # ``ai_companion_per_student_daily_limit`` 配置项按用量校准。
    # ⚠️ 需与平台池保持量级协调：平台池缺省 / 本值 ≈ 可满额使用的学生数（6000 / 20 ≈ 300）。
    AI_COMPANION_DEFAULT_PER_STUDENT_DAILY_LIMIT: int = 20

    # CORS：默认放行本地开发端口，生产通过环境变量收敛（逗号分隔或 JSON 列表）
    CORS_ORIGINS: Annotated[list[str], NoDecode] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]

    # 是否信任反向代理传来的 `X-Forwarded-For`（用于按**真实客户端 IP** 限流）。
    # ⚠️ 默认 False。该头可被客户端伪造：只有部署在**自己可控的**反向代理之后、
    # 且代理会重写该头时才可开启，否则攻击者可伪造 IP 绕过 / 干扰限流计数。
    TRUST_PROXY_HEADERS: bool = False

    # ---------------- 认证接口限流（slowapi） ----------------
    # 限流是**按客户端 IP 计数**的。校园网 / 机房 / 企业出口普遍是 NAT 共享 IP，
    # 几十上百名师生从同一 IP 登录会互相挤占配额 —— 阈值定得太小，第六个登录的人
    # 就会收到 429「操作过于频繁」。因此这里把阈值放宽到「一个人一天正常操作也远远
    # 用不完」的量级；防爆破的主力仍是**账号维度**的失败锁定（15 次错口令锁 15 分钟，
    # 见 auth_service.MAX_FAILED_ATTEMPTS），IP 限流只兜底「同一出口高频轮询」。
    # 这些值均可通过环境变量覆盖，部署到不同规模的环境时无需改代码。
    AUTH_LOGIN_RATE_LIMIT: str = "30/minute"       # 登录
    AUTH_REGISTER_RATE_LIMIT: str = "30/minute"    # 学生自助注册
    AUTH_REFRESH_RATE_LIMIT: str = "120/minute"    # 刷新令牌（前端静默续期，调用最频繁）
    AUTH_LOGOUT_RATE_LIMIT: str = "60/minute"      # 登出

    @field_validator("SECRET_KEY", mode="before")
    @classmethod
    def _fill_default_secret_key(cls, value):
        """空串 / None 回落到开发兜底值（保持与旧 ``os.getenv(...) or 兜底`` 一致）。"""
        if value is None:
            return _DEV_SECRET_KEY
        if isinstance(value, str) and not value.strip():
            return _DEV_SECRET_KEY
        return value

    @field_validator("ENV", mode="before")
    @classmethod
    def _normalize_env(cls, value):
        """``ENV`` 规范化：去空白 + 转小写。

        🔴 必须在这里收口，而不是在每个消费点各写一次：口径一旦分叉
        （``self.ENV == "production"`` 大小写敏感 vs ``run.py`` 里 ``_env`` 的
        ``.strip().lower()``），``ENV=Production`` 就会**静默跳过**生产密钥校验，
        而 ``main.py`` 仍把 ``/docs`` 当生产关掉，行为自相矛盾。
        规范化后 ``settings.ENV`` 只可能是 ``development`` / ``production`` 这类全小写值，
        ``main.py::_docs_kwargs``（``/docs`` 开关）与 ``main.py::root``（``/`` 返回体里的
        ``docs`` 链接）一并受益。
        """
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _split_list_setting(cls, value):
        """兼容逗号分隔字符串（默认形态），也兼容已是 list/tuple/set 的情况。"""
        return _split_csv(value)

    @model_validator(mode="after")
    def _enforce_production_secret(self):
        """生产环境安全校验：必须显式设置强随机 SECRET_KEY，否则启动失败。

        三层判据（任一命中即失败）：
        1. 命中 ``_secret_weakness_reason``（含公开串标记 / 最长连续重复 ≥8 / 唯一字符 <10，
           「为空」与「等于开发兜底值」分别被第 3 层长度关与判据①覆盖）；
        2. 长度不足 ``_MIN_PROD_SECRET_KEY_LEN``。

        非生产环境只对判据 1 告警不阻断 —— 开发机用公开串跑起来不影响功能，但必须
        让人看见「你正在用一把公开密钥」，否则问题会被一路带到生产。
        """
        raw = (self.SECRET_KEY or "").strip()
        # 🔴 R13-①：弱熵/泄露检测改为三重判据（见 _secret_weakness_reason），
        # 原「lower() 后精确比对集合」可被「公开串+40 个 0」绕过。
        weakness = _secret_weakness_reason(raw)
        is_prod = self.ENV == "production"

        if weakness:
            if is_prod:
                raise RuntimeError(
                    f"生产环境 SECRET_KEY 不合格（{weakness}；该值可用于伪造任意身份"
                    "并解密库内 AI 凭证）。请用 `python scripts/rotate_secrets.py` 生成随机密钥。"
                )
            logger.warning(
                "SECRET_KEY 不合格（%s），任何人都能据此伪造 JWT / 解密 AI 凭证。"
                "仅限本地开发使用；上线前请执行 `python scripts/rotate_secrets.py` 换钥。",
                weakness,
            )

        if is_prod:
            if not raw:
                raise RuntimeError(
                    "生产环境必须通过环境变量设置强随机的 SECRET_KEY，且不得使用开发默认值。"
                )
            if len(raw) < _MIN_PROD_SECRET_KEY_LEN:
                raise RuntimeError(
                    f"生产环境 SECRET_KEY 长度不足 {_MIN_PROD_SECRET_KEY_LEN} 位，"
                    "请使用强随机密钥（如 `secrets.token_hex(32)`）。"
                )
        return self


settings = Settings()
