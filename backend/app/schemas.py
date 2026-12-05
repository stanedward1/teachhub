from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.constants import PEER_REVIEW_N_DEFAULT, PEER_REVIEW_N_MAX, PEER_REVIEW_N_MIN, SCORE_MAX, SCORE_MIN


def _reject_bool(value, message: str = "必须是数字"):
    """`True/False` 不是数字：在类型转换**之前**拦下（⇒ 422）。

    🔴 Pydantic v2 lax 模式会把 `True`/`False` 强转成 `1`/`0`（`bool` 是 `int` 子类），
    等到了 service 层再做 `isinstance(v, bool)` 已经晚了 —— 「bool 冒充数值」必须在
    `mode="before"` 阶段拦下。handler 内的 `isinstance` 检查仍要保留，作为 service 被
    直接调用时的防线。

    ⚠️ ``message`` 只对日志与开发可见：``main.py`` 的 ``RequestValidationError`` 处理器
    会把所有字段错误改写成「参数校验失败：<字段名>」，到不了前端。想让用户看到具体原因，
    校验与文案都得留在 service 层（见 ``backup_service.restore_backup`` 的 ``confirm``）。

    Args:
        value: 待校验的原始输入。
        message: 拒绝时的说明，用于区分不同字段（默认通用文案）。

    Returns:
        原样返回（不是 bool 时）。
    """
    if isinstance(value, bool):
        raise ValueError(message)
    return value


class LoginIn(BaseModel):
    username: str = Field(..., min_length=1, description="教师=用户名，学生=姓名")
    password: str = Field(..., min_length=1, description="密码")
    class_id: int | None = Field(None, description="学生登录时的班级 ID")
    school_id: int | None = Field(None, description="学校 ID（教师/学校管理员/学生登录必填）")


class RegisterIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=50, description="学生姓名（作为用户名）")
    # 去掉「默认 123456」：密码必须显式传入（缺省改为 422，不再静默使用弱口令）。
    # 强度不在 schema 层拒绝，而由 auth_service.register 复用 validate_password_strength
    # 判定，弱口令置 must_change_password=True 强制登录后修改（与教师建号口径一致）。
    password: str = Field(..., min_length=6, max_length=50, description="密码")
    class_id: int | None = Field(None, description="班级 ID")

    @field_validator("name")
    @classmethod
    def _reject_formula_prefix(cls, value: str) -> str:
        """拒绝形如电子表格公式的姓名（SEC2-01 / CWE-1236 的输入侧）。

        姓名会被写进导出的 Excel 花名册，而 Excel 系软件会把以 ``= + - @``、
        TAB、CR 开头的单元格当公式/特殊值处理。即使导出侧已经强制 inlineStr
        （见 ``app.utils.safe_append``），**输入侧也不该接受**这种姓名：
        它是可疑数据的信号，且下游还有别的落地形态（CSV、邮件、打印）。
        ``-`` 与 ``+`` 看起来像"名字以短横线开头"（外籍姓名合法），但那类姓名
        在本系统里不是真实场景，且前端注册表单同样没有提示，宁可显式拒绝。

        Args:
            value: 待校验的姓名。

        Returns:
            原样返回（校验通过时）。

        Raises:
            ValueError: 姓名以危险字符开头时。
        """
        if value[:1] in ("=", "+", "-", "@", "\t", "\r"):
            raise ValueError("姓名不能以 = + - @ 等字符开头")
        return value


class PasswordIn(BaseModel):
    old_password: str
    # 密码强度由 security.validate_password_strength 校验（至少8位+字母+数字）
    new_password: str = Field(..., min_length=1, max_length=50)


class RegistrationSettingIn(BaseModel):
    """平台级「学生自助注册」总开关请求体（平台超管）。

    allow_registration=True 开放注册；False 关闭注册（登录页隐藏入口 + 后端拒绝注册）。
    """

    allow_registration: bool = Field(..., description="是否开放学生自助注册")


class StudentDeviceSettingIn(BaseModel):
    """平台级「学生单设备在线」开关请求体（平台超管）。

    student_single_device=True 时，学生每次登录都会作废该账号此前的全部会话
    （同一时间只能一台设备在线，后登录的挤掉先登录）；False 则恢复多设备并存。
    仅约束学生，教师 / 学校管理员 / 平台超管不受影响。
    """

    student_single_device: bool = Field(..., description="是否限制学生单设备在线")


class StudentBatchPasswordIn(BaseModel):
    """学生批量改密请求体。

    与单个改密（`PUT /api/students/{id}/password`）语义一致：
    - `password` 缺省 / 空 ⇒ 重置为默认口令 `123456`；
    - 弱口令（不满足强度要求）会把 `must_change_password` 置 True，强制下次登录修改。

    `student_ids` 用 `max_length=500` 限幅，避免一次请求携带过多目标导致事务过长；
    前端多选跨页累计也远达不到这个量级。
    """

    student_ids: list[int] = Field(..., min_length=1, max_length=500, description="目标学生档案 ID 列表")
    password: str | None = Field(None, max_length=50, description="新密码；留空则重置为 123456")


class AiCredentialSettingIn(BaseModel):
    """平台级 AI 服务凭证请求体（平台超管）。

    只写不回显：`api_key` 留空表示「保持原密钥不变」，读接口永远只返回掩码。
    """

    provider: str = Field("deepseek", max_length=50, description="服务商标识（仅作展示）")
    base_url: str = Field(
        ..., min_length=1, max_length=255, description="服务地址，如 https://api.deepseek.com"
    )
    model: str = Field(..., min_length=1, max_length=100, description="模型名，如 deepseek-chat")
    api_key: str | None = Field(None, max_length=500, description="API Key；留空表示不修改")
    vision_enabled: bool | None = Field(None, description="是否让图片附件按多模态送入；留空则由服务商与模型自动推断")
    enabled: bool = Field(True, description="该凭证是否启用")


class AiCredentialTestSettingIn(BaseModel):
    """AI 凭证**连通性测试**请求体（全部可选；仅 `/admin/platform/ai-credential/test` 使用）。

    与保存用的 `AiCredentialSettingIn` **字段同名、`max_length` 同约束**，但**全部可省**：
    - `base_url` + `model` **同时非空** ⇒ 走「未保存配置试连」（必须自带 `api_key`，
      绝不把已保存密钥发往自定义地址 —— 防密钥外泄 / SSRF）；
    - 全省略（``{}`` / ``null`` / 无 body）⇒ 回退**已保存**凭证。

    🔴 保存用的 `AiCredentialSettingIn` **必填校验一个字不改**：`PUT .../ai-credential`
    传 ``{}`` 仍必须 422（否则保存路径会被「无 base_url/model」的脏数据击穿）。
    ⚠️ 本 schema **不带** `min_length=1`：空串按「未提供」处理（由 service 的
    `.strip()` 判定），而不是 422 —— 测试端点的语义是「省略即回退」，不是「校验」。
    """

    provider: str | None = Field(None, max_length=50, description="服务商标识（测试场景不使用）")
    base_url: str | None = Field(None, max_length=255, description="服务地址；留空则测试已保存凭证")
    model: str | None = Field(None, max_length=100, description="模型名；留空则用已保存凭证")
    api_key: str | None = Field(None, max_length=500, description="API Key；自定义地址必须自带")
    vision_enabled: bool | None = Field(None, description="与保存体同名（测试场景不使用）")
    enabled: bool | None = Field(None, description="与保存体同名（测试场景不使用）")


class AiGradingSettingIn(BaseModel):
    """平台级 AI 批改 / 学伴开关请求体（平台超管）。

    总开关为**平台级**（无按校粒度），因此 `daily_limit` 是唯一的成本刹车。

    AI 学伴（docs/DESIGN-AI学伴.md）复用本端点：新增 `companion_enabled` 与
    `companion_daily_limit`。学伴额度与批改额度**相互独立**（两个独立的成本刹车，
    见设计 §13.1 DC-1），故 `companion_daily_limit` 采用与 `daily_limit` 一致的
    `ge`/`le` 风格，缺省值 600（`settings.AI_COMPANION_DEFAULT_DAILY_LIMIT`）。
    """

    enabled: bool = Field(..., description="AI 批改总开关")
    auto_publish_excellent: bool = Field(
        False, description="优秀作品是否自动入库（默认候选制，需教师确认）"
    )
    daily_limit: int = Field(..., ge=1, le=100000, description="每日调用次数上限")
    max_tokens: int = Field(1200, ge=64, le=32000, description="单次调用 max_tokens 上限")
    companion_enabled: bool = Field(False, description="AI 学伴总开关（平台级，缺省关闭）")
    companion_daily_limit: int = Field(
        6000, ge=1, le=100000, description="AI 学伴每日调用次数上限（**平台池**；与批改额度、每生上限均相互独立）"
    )
    # 每个学生的每日次数上限（**每生独立配额**，docs/DESIGN-AI学伴配额.md D3）：
    # 与上方 companion_daily_limit（**全平台**总次数，成本刹车）语义/单位/量级都不同，
    # 二者**叠加生效（双闸门）**。
    # ⚠️ 风格取舍（设计 §5.3）：本字段**跟随既有 `companion_daily_limit` 的 `ge/le` 风格**
    # （带等价默认值 20）。硬约束 #3「不加 ge/le」针对**新增写接口**，本 schema 是既有的
    # `AiGradingSettingIn`，为不与既有字段冲突而保持一致；带默认值保住「字段缺省仍 200」。
    companion_per_student_daily_limit: int = Field(
        20, ge=1, le=100000, description="每个学生的 AI 学伴每日次数上限（与平台池 companion_daily_limit 不同）"
    )


class SchoolAiSettingIn(BaseModel):
    """校级 AI 能力配置请求体（平台超管专用，docs/DESIGN-AI校级能力.md §3 D5 / T04）。

    **部分更新三态语义**（判定必须用 `model_fields_set`，禁止 `if not body.x` ——
    那会把显式 `False`/`null` 误判成「未传」）：

    - 字段**未传** → 不动该配置；
    - 显式 **null** → 清除覆盖（删 school 级行：开关恢复跟随平台闸、上限恢复不限）；
    - 非空值 → 写入覆盖（开关写 `"1"`/`"0"`；上限写十进制字符串，`0` 合法）。

    🔴 铁律 #3：4 个字段全部带等价默认值 `None` ⇒ 空 body `{}` 也 200 且零变化；
    数值字段**不加 `ge`/`le`** —— 显式传入的数值（含 **bool 排除**：`bool` 是
    `int` 子类）在 service 层手工校验（负数 ⇒ 400，见 `ai_admin_service.set_school_ai_setting`）。
    既有的 `AiGradingSettingIn` 带 `ge/le` 是历史风格，本 schema 不跟随。
    """

    grading_enabled: bool | None = Field(None, description="本校 AI 批改开关；null=清除覆盖（跟随平台闸）")
    grading_daily_limit: int | None = Field(None, description="本校批改每日调用次数上限；null=不限")
    companion_enabled: bool | None = Field(None, description="本校 AI 学伴开关；null=清除覆盖（跟随平台闸）")
    companion_daily_limit: int | None = Field(None, description="本校学伴每日调用次数上限；null=不限")

    @field_validator("grading_daily_limit", "companion_daily_limit", mode="before")
    @classmethod
    def _reject_bool_for_limits(cls, v):
        """在类型转换**之前**拒绝 bool（⇒ 422）；实现见模块级 :func:`_reject_bool`。"""
        return _reject_bool(v, "每日调用次数上限不能是布尔值，请传非负整数")


class AiCompanionAskIn(BaseModel):
    """AI 学伴提问请求体（学生）。

    🔴 只接受 `question` 一个字段 —— 题干 / 历史 / 开关**一律由服务端自取**（D2），
    前端禁止传入（多传字段会被 Pydantic 忽略，但设计上明确不开放这些入口）。

    🔴 **类型校验铁律**：`question` **不加 `min_length` / `max_length`**，以保住
    「字段缺省仍 200 / 服务层空值仍 400」的既有口径 —— 空值/超长的具体判定（含
    **显式排除 `bool`**）在 service 层做，避免把「缺省」变成 422。
    """

    question: str | None = Field(None, description="学生本轮提问（1..1500 字）")


# ============ 成绩 ============
# 分数上下界取 `app.constants.SCORE_MIN/SCORE_MAX`（唯一真源，与统计分段共用同一区间）。
# ⚠️ 此前这里是裸 `le=150`，而统计分段只覆盖 0-100 ⇒ 105/120 分能入库却在看板消失（RBT-37）。
class ScoreIn(BaseModel):
    student_id: int = Field(..., gt=0)
    subject: str = Field("未分类", max_length=50)
    score: float = Field(..., ge=SCORE_MIN, le=SCORE_MAX)
    # 列宽 String(100)：超长在 MySQL STRICT 模式下抛 DataError → 500，故提前拦成 422
    exam_name: str | None = Field(None, max_length=100)


class ScoreUpdateIn(BaseModel):
    student_id: int | None = Field(None, gt=0)
    subject: str | None = Field(None, max_length=50)
    score: float | None = Field(None, ge=SCORE_MIN, le=SCORE_MAX)
    exam_name: str | None = Field(None, max_length=100)


# ============ 请假 ============
# 合法状态全集（models/workbench.py Leave.status 注释 + 前端 Leaves.vue/LeaveList.vue
# 实际使用 + seed.py）：仅「登记 / 已销假」两个值。只校验入参，不改历史数据。
LEAVE_STATUS = ("登记", "已销假")


def _check_leave_status(v: str | None) -> str | None:
    if v is not None and v not in LEAVE_STATUS:
        raise ValueError("请假状态仅支持：登记、已销假")
    return v


class LeaveIn(BaseModel):
    student_id: int = Field(..., gt=0)
    # 列宽 String(255)：与 StudentUpdateIn 同理（RBT-80），超长在 MySQL 会变成 500
    reason: str | None = Field(None, max_length=255)
    start_date: str | None = None
    end_date: str | None = None
    status: str = "登记"
    image: str | None = None

    @field_validator("status")
    @classmethod
    def _status_in_whitelist(cls, v):
        return _check_leave_status(v)


class LeaveUpdateIn(BaseModel):
    reason: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    status: str | None = None
    image: str | None = None

    @field_validator("status")
    @classmethod
    def _status_in_whitelist(cls, v):
        return _check_leave_status(v)


# ============ 学生 ============
class StudentIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)
    student_no: str = Field(..., min_length=1, max_length=50)
    class_id: int | None = None
    gender: str = "男"
    birth_date: str | None = None
    major: str | None = None
    parent_name: str | None = None
    parent_phone: str | None = None
    student_type: str = "day"
    school_id: int | None = None
    is_dropped_out: bool = False


class StudentUpdateIn(BaseModel):
    """学生信息编辑请求体（`PUT /api/students/{id}`）。

    🔴 **`max_length` 必须与列宽一一对齐**（RBT-80）：创建侧 `StudentIn` 早有限制、
    编辑侧原先全是裸类型，于是「改名传 200 字」→ Pydantic 放行 → MySQL 在
    `STRICT_TRANS_TABLES` 下抛 `DataError` → 全局兜底成 **500**，而 SQLite 不校验长度，
    所以测试永远是绿的。下面每个 `max_length` 都对应 `models/school.py` 的一个列宽：

    ==============  ==========  ======
    字段            列宽        位置
    ==============  ==========  ======
    name            String(50)
    gender          String(10)
    major           String(100)
    parent_name     String(50)
    parent_phone    String(20)
    student_type    String(20)
    student_no      String(50)
    ==============  ==========  ======

    其余三个字段不加：`class_id` 是整数、`is_dropped_out` 是布尔（无长度语义），
    `birth_date` 是 `Date` 列且服务层统一走 `parse_date_or_400`（格式非法 → **400**，
    已是有语义的客户端错误，无需再靠 422）。

    🔴 `student_no` 曾经**不在**本类里（RBT-120）：前端编辑弹窗允许改学号并整行提交，
    Pydantic 默认忽略未知字段 ⇒ 接口 200、前端弹「保存成功」、库里学号不变，教师
    以为改好了。学号**不是登录名**（学生 username 恒等于姓名，见
    `students_service._sync_account_identity`），所以补这个字段不需要动账号；
    唯一性口径 `uq_student_school_no` = `(school_id, student_no)`，由服务层
    `update_student` 在改值前按**目标学校**判重，冲突 → 409。
    """

    name: str | None = Field(None, max_length=50)
    student_no: str | None = Field(None, max_length=50)
    gender: str | None = Field(None, max_length=10)
    birth_date: str | None = None
    class_id: int | None = None
    major: str | None = Field(None, max_length=100)
    parent_name: str | None = Field(None, max_length=50)
    parent_phone: str | None = Field(None, max_length=20)
    student_type: str | None = Field(None, max_length=20)
    is_dropped_out: bool | None = None


# ============ 班级日志 ============
class WorkLogIn(BaseModel):
    date: str | None = None
    content: str = ""
    # 学校级归属：平台超管必须显式指定；教师/校管由服务层忽略并取自身 school_id
    school_id: int | None = Field(None, description="归属学校 ID（仅平台超管需要）")


class ReturnRecordIn(BaseModel):
    student_id: int = Field(..., gt=0)
    return_date: str | None = None
    reason: str | None = None
    note: str | None = None


class TalkIn(BaseModel):
    student_id: int = Field(..., gt=0)
    content: str = ""
    images: list[str] | None = None


class PerformanceIn(BaseModel):
    """学生表现登记请求体（`POST /api/performances`）。

    字段全部可选并带**等价默认值**，保持「缺省仍返回 200」的既有语义；
    仅做**类型**校验：`points` 非数字 → 422（原先会写库时抛 `DataError` → 500）。

    刻意不在 schema 层加 `ge`/`le`：默认分值由服务层按类型决定（积极 +1 / 消极 -1），
    加了范围会让「留空」先撞 422，破坏既有语义。

    ⚠️ **代价与兜底（RBT-82）**：schema 放行 ≠ 值域无限制。原实现让 `points` 原样入库，
    一条 ±21 亿的记录就能把 `sum(Performance.points)` 算出来的班级积分排名永久拉满。
    现在由 `utils.clamp_points` 在**写库前**钳到
    :data:`~app.constants.POINTS_PER_RECORD_MIN` ~ ``POINTS_PER_RECORD_MAX``（±100），
    越界不报错、按边界入库 —— 这是「注释只写了为什么不加范围、没写加了会怎样」的补课。
    """

    student_id: int | None = Field(None, description="学生 ID")
    ptype: str | None = Field("积极", description="表现类型：积极 / 消极")
    content: str | None = Field("", description="表现内容")
    points: int | None = Field(None, description="积分；留空按类型默认（积极 +1 / 消极 -1）")
    image: str | None = Field(None, description="关联图片路径")


# ============ 家校沟通 ============
class CommunicationIn(BaseModel):
    student_id: int = Field(..., gt=0, description="学生 ID")
    method: str = Field("电话", max_length=20, description="沟通方式：电话/微信/面谈/其他")
    content: str = Field("", description="沟通内容（支持 Markdown 图文混排）")
    feedback: str = Field("", description="家长反馈")


# ============ 教学资源 ============
class ResourceIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=200, description="资源名称")
    category: str = Field("其他", max_length=50)
    # 列宽 filename(255) / filepath(500)：与 StudentUpdateIn 同理（RBT-80）
    filename: str | None = Field(None, max_length=255)
    filepath: str | None = Field(None, max_length=500)
    # 学校级实体归属：平台超管必须显式指定；教师/校管由服务层忽略并取自身 school_id
    school_id: int | None = Field(None, description="归属学校 ID（仅平台超管需要）")


# ============ 试卷 ============
class ExamUpdateIn(BaseModel):
    title: str | None = Field(None, max_length=200)
    exam_type: str | None = Field(None, max_length=50)


# ============ 座位表 ============
class SeatSaveIn(BaseModel):
    class_id: int = Field(..., gt=0, description="班级 ID")
    layout: list = Field(default_factory=list, description="座位布局二维数组")
    columns: int = Field(6, ge=1, le=20)


# ============ 周报 ============
class ReportSaveIn(BaseModel):
    id: int | None = Field(None, description="周报 ID，传入则更新，否则新建")
    title: str = Field(..., min_length=1, max_length=200)
    class_id: int | None = None
    content: str = ""
    week_start: str | None = None
    week_end: str | None = None
    data_snapshot: dict = Field(default_factory=dict)


# ============ 学生标签 ============
class StudentTagIn(BaseModel):
    tag: str = Field(..., min_length=1, max_length=50, description="标签文本")
    category: str = Field("自定义", max_length=20, description="学业/品德/技能/自定义")


# ============ 考勤 ============
class AttendanceRecordIn(BaseModel):
    student_id: int = Field(..., gt=0)
    status: str = "出勤"


class AttendanceCheckinIn(BaseModel):
    class_id: int = Field(..., gt=0)
    date: str = Field(..., min_length=1)
    records: list[AttendanceRecordIn] = Field(default_factory=list)


# ============ 作业提交 ============
class SubmissionIn(BaseModel):
    """学生提交作业请求体（`POST /api/homework/assignments/{id}/submissions`）。

    原先路由用裸 `payload: dict`，带来两个问题（见
    `docs/REVIEW-2026-09-25-code-audit.md` P0-A，均已探针实证）：
    ① `filepath` 未做**路径安全**校验，穿越路径会一路带到「重交时删旧附件」与
       「附件抽取读盘」，学生即可删除/读取上传目录之外的任意文件；
    ② `content` 传非字符串时 `(x or "").strip()` 抛 AttributeError → 500。

    本模型只做**类型**校验 + **路径安全**校验：
    - 字段全部可选并带**等价默认值**，保持「缺省仍 200」的既有语义；
    - `filepath` 允许上传目录内的相对路径（含 `not/exist/missing.pdf` 这类子目录形态，
      以保证「附件缺失」仍走 200 + 说明文案），**只拒绝逃出上传目录**的路径（→ 422）。
    """

    content: str | None = Field("", description="作业正文")
    filename: str | None = Field(None, description="附件原始文件名")
    filepath: str | None = Field(None, description="附件相对路径（必须位于上传目录内）")

    @field_validator("filepath")
    @classmethod
    def _validate_filepath(cls, v):
        if v is None or not str(v).strip():
            return v
        from app.uploads import resolve_upload_path

        try:
            resolve_upload_path(v)
        except ValueError as exc:
            raise ValueError("文件路径非法：只能引用上传目录内的文件") from exc
        return v


class SubmissionCommentIn(BaseModel):
    """教师作业点评请求体（`POST /api/homework/submissions/{id}/comments`）。

    字段可选并带**等价默认值**，保持「缺省仍可提交、由服务层判空返回 400」的语义；
    仅做**类型**校验：`score` 非数字 → 422（原先服务层 `int()` 抛 `ValueError` → 500）。
    0-100 范围校验保留在服务层，此处刻意不加 `ge`/`le`，以免把既有的 400 变成 422。
    """

    content: str | None = Field("", description="点评内容")
    score: int | None = Field(None, description="可选评分（0-100）")


# ============ 作品互评（docs/ARCH-2026-11-28-PEER-REVIEW.md §3.4） ============
# 分工与在线测验一致：schema 只做类型层，业务规则（N 范围 2~5 / score 钳位 0~100 /
# comment 长度上限）由 service 层判定，报错文案不重叠。
# 常量唯一真源见 app.constants.PEER_REVIEW_*（约定 6），这里只引用默认值。

class PeerReviewAssignIn(BaseModel):
    """教师发起互评分配请求体（`POST /api/homework/assignments/{id}/peer-reviews`）。

    `n` 缺省取 `PEER_REVIEW_N_DEFAULT`（3）；范围 2~5 由 service 层校验（非法 400），
    此处刻意不加 `ge/le`，保持项目「范围校验归 service」的既有口径。
    """

    n: int | None = Field(
        PEER_REVIEW_N_DEFAULT,
        description=f"每人互评份数（{PEER_REVIEW_N_MIN}~{PEER_REVIEW_N_MAX}，缺省 {PEER_REVIEW_N_DEFAULT}）",
    )

    @field_validator("n", mode="before")
    @classmethod
    def _n_no_bool(cls, value):
        return _reject_bool(value, "互评份数不能是布尔值")


class PeerReviewSubmitIn(BaseModel):
    """学生提交互评请求体（`POST /api/homework/peer-reviews/{id}/submit`）。

    - `score` 必填但缺省为 None：由 service 层判空返回 400（口径同 `SubmissionCommentIn.score`）；
      越界值由 service 层 `_clamp_peer_score` 钳到 0~100 入库（不报错）。
    - `comment` 可选，≤1000 字由 service 层拦截（对齐 WorkComment 口径）。
    """

    score: int | None = Field(None, description="评分（0-100，越界按边界钳位入库）")
    comment: str | None = Field(None, description="评语（可选，最多 1000 字）")

    @field_validator("score", mode="before")
    @classmethod
    def _score_no_bool(cls, value):
        return _reject_bool(value, "评分必须是数字")


class GroupRenameIn(BaseModel):
    """学生修改组名请求体（`PUT /api/homework/assignments/{id}/group/rename`）。

    docs/ARCH-2026-11-29-GROUPS.md §7 共享知识 3：组名非法（空 / 超 20 字）= 400、
    重复用改名机会 = 409，均为 service 层判定 —— schema 只做类型校验（name 必填字符串），
    刻意不加 `min_length`/`max_length`，避免把服务层的 400 文案变成 422。
    """

    name: str = Field(..., description="新组名（非空、1~20 字，service 层校验）")


# ============================================================
# 响应模型（Out）：补全 OpenAPI 文档与响应序列化校验。
# 使用 from_attributes=True 使 ORM 对象可直接被 response_model 序列化；
# 字段均为可选，避免与 to_dict 返回的实际字段不一致导致校验报错。
# ============================================================

class _ORMOut(BaseModel):
    """响应模型基类：允许从 ORM 对象直接取值，并忽略未知字段。"""
    model_config = ConfigDict(from_attributes=True, extra="ignore")


class ScoreOut(_ORMOut):
    id: int | None = None
    student_id: int | None = None
    subject: str | None = None
    score: float | None = None
    exam_name: str | None = None
    created_at: datetime | None = None
    # 序列化时由 audit.attach_student 附加
    student_name: str | None = None
    student_no: str | None = None


class LeaveOut(_ORMOut):
    id: int | None = None
    student_id: int | None = None
    reason: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    status: str | None = None
    image: str | None = None
    created_at: datetime | None = None
    student_name: str | None = None
    student_no: str | None = None


class CommunicationOut(_ORMOut):
    id: int | None = None
    student_id: int | None = None
    method: str | None = None
    content: str | None = None
    feedback: str | None = None
    created_at: datetime | None = None
    student_name: str | None = None
    student_no: str | None = None


class PerformanceOut(_ORMOut):
    id: int | None = None
    student_id: int | None = None
    ptype: str | None = None
    content: str | None = None
    points: int | None = None
    created_at: datetime | None = None
    student_name: str | None = None
    student_no: str | None = None


class TalkOut(_ORMOut):
    id: int | None = None
    student_id: int | None = None
    teacher_id: int | None = None
    content: str | None = None
    images: list[str] | None = None
    created_at: datetime | None = None
    student_name: str | None = None
    student_no: str | None = None


class ReturnRecordOut(_ORMOut):
    id: int | None = None
    student_id: int | None = None
    return_date: date | None = None
    reason: str | None = None
    note: str | None = None
    created_at: datetime | None = None
    student_name: str | None = None
    student_no: str | None = None


class StudentCommentOut(_ORMOut):
    id: int | None = None
    student_id: int | None = None
    content: str | None = None
    created_at: datetime | None = None
    student_name: str | None = None
    student_no: str | None = None


# ============================================================
# 读接口响应模型（SMP-50 试点，2026-11-04）
#
# 背景（2026-11-23 实测）：185 个 operation 里有 **13 个**声明了 response_model
#   = 10 个写接口（回显刚写的那一行）+ 3 个读接口（本节这 3 个试点）
# 其余 172 个（列表/详情）在 OpenAPI 里响应体为空 —— 渐进推进，不一次性铺开。
# 注：在线测验（11）+ 数据库备份（6）新增的 22 个 operation 均未声明 response_model，
#     故分子仍是 13、分母从 163 涨到 185。补契约时同步改这两个数字。
# 复核（改数字前请先跑，别照抄）：
#   python -c "from app.main import app; s=app.openapi(); print(sum(1 for p in s['paths'].values() for m,o in p.items() if m in ('get','post','put','delete','patch') and (o.get('responses',{}).get('200') or {}).get('content',{}).get('application/json',{}).get('schema')))"
# 本节先给**前端最依赖的 3 个读接口**补契约：
#
#   GET /api/students               -> StudentListOut
#   GET /api/classrooms             -> ClassroomListOut
#   GET /api/homework/assignments   -> AssignmentListOut
#
# 两条约定（与既有 *_Out 一致，勿各自发明）：
# 1. 字段**全部可选**且给默认值：服务层返回的 dict 里个别键可能缺省（如学生端的
#    `my_submitted` 只对学生角色出现），缺省不该变成 500；
# 2. 日期字段**声明成原生类型**（`date` / `datetime`），而不是 `str`：这 3 个读接口
#    不经过 `stringify_dates`（它是给「写接口 + to_dict」准备的），声明 `str` 会在
#    Pydantic v2 上直接抛 `ResponseValidationError`。原生类型的 JSON 形态与
#    `jsonable_encoder` 输出完全一致（ISO 8601），前端无感。
#
# ⚠️ `extra="ignore"` 意味着「服务层新增但模型没声明」的字段会被**静默丢弃**。
# 这不是可以放任的：`tests/test_audit_2026_11_04_r6.py` 有一条「字段集合双向一致」的
# 用例，序列化器与模型任何一方漂移都会红。新增字段时**两处一起改**。
# ============================================================

class _ReadOut(BaseModel):
    """读接口响应模型基类：忽略未知字段（漂移由用例把关，不靠运行时炸 500）。"""
    model_config = ConfigDict(extra="ignore")


class StudentOut(_ReadOut):
    """学生列表的一行（`students_service` → `student_serialization.students_out`）。"""
    id: int | None = None
    school_id: int | None = None
    class_id: int | None = None
    name: str | None = None
    gender: str | None = None
    birth_date: date | None = None
    student_no: str | None = None
    major: str | None = None
    parent_name: str | None = None
    parent_phone: str | None = None
    student_type: str | None = None
    status: str | None = None
    is_dropped_out: bool | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 序列化时附加（非 students 表列）
    class_name: str | None = None
    avatar: str | None = None


class StudentListOut(_ReadOut):
    items: list[StudentOut] = Field(default_factory=list)
    total: int = 0


class ClassroomOut(_ReadOut):
    """班级列表的一行（`students_service.list_classrooms`）。"""
    id: int | None = None
    school_id: int | None = None
    name: str | None = None
    code: str | None = None
    major: str | None = None
    grade: str | None = None
    teacher_id: int | None = None
    is_graduated: bool | None = None
    created_at: datetime | None = None
    # 序列化时附加
    teacher_name: str | None = None
    student_count: int | None = None


class ClassroomListOut(_ReadOut):
    items: list[ClassroomOut] = Field(default_factory=list)
    total: int = 0


class AssignmentOut(_ReadOut):
    """作业列表的一行（`homework_service.list_assignments`）。

    `my_submitted` 仅学生角色出现，因此必须可选 —— 声明成必填会让教师端列表 500。
    """
    id: int | None = None
    title: str | None = None
    description: str | None = None
    content: str | None = None
    deadline: str | None = None
    created_by: int | None = None
    class_id: int | None = None
    school_id: int | None = None
    short_name: str | None = None
    # 作品互评份数（NULL=未开启互评，2~5）：models.homework.Assignment 新增列，
    # 🔴 必须在此声明 —— AssignmentOut 走 extra="ignore"，漏声明会被静默丢弃，
    # 契约审计（test_audit_2026_11_04_r6 双向一致用例）会红。
    peer_review_n: int | None = None
    # 分组种子（docs/ARCH-2026-11-29-GROUPS.md，NULL=未启用分组）：同上必须声明，
    # 否则契约审计会红（服务层 to_dict 多出 group_seed 而模型没声明）。
    group_seed: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 序列化时附加
    class_name: str | None = None
    creator_name: str | None = None
    attachment_count: int | None = None
    submission_count: int | None = None
    my_submitted: bool | None = None


class AssignmentListOut(_ReadOut):
    items: list[AssignmentOut] = Field(default_factory=list)
    total: int = 0


# ============ 刷新令牌（F3） ============
class RefreshIn(BaseModel):
    """刷新 / 登出请求体：携带登录或刷新接口返回的长期刷新令牌。

    不加最小长度约束：空串 / 无效令牌统一走「按 hash 未命中 → 401」分支，
    与刷新接口的错误语义保持一致。
    """

    refresh_token: str


# ============ 在线测验请求体（R-6，2026-11-26） ============
# 背景：这批接口原先一律 `payload: dict`，OpenAPI 里请求体是 `{}`（前端无从对照），
# 类型错误要到 service 才报，`isinstance(x, bool)` 这类坑还得每个字段重写一遍。
#
# 分工：**schema 只做类型层**；业务规则（选项 key 唯一、答案必须落在选项内、分值钳位、
# 及格分不超满分）继续由 service 判定，两者的报错文案不重叠。
#
# 两条刻意为之的写法：
# 1. 所有字段都有默认值且**不加 ge/le** —— 与项目既有约定一致（「留空按默认」不能被
#    schema 拦成 422）。数值字段允许 `str`，因为前端输入框清空时会送 `""`。
# 2. 数值字段一律 `mode="before"` 拒绝 bool（模块级 `_reject_bool`）—— Pydantic 在 lax
#    模式下会把 `True` 转成 1，等于让「传布尔」这种畸形输入静默通过（service 层的
#    isinstance 守卫会失效）。


class QuizQuestionIn(BaseModel):
    """组卷时的单题。字段全部可选：缺省由 service 的 ``build_question`` 补齐
    （题型默认 ``single``、分值默认 5）。"""

    qtype: str | None = None
    content: str | None = None
    score: float | str | None = None
    options: list[dict] | str | None = None
    answer: str | None = None
    analysis: str | None = None

    @field_validator("score", mode="before")
    @classmethod
    def _score_no_bool(cls, value):
        return _reject_bool(value)


class QuizCreateIn(BaseModel):
    """创建测验（草稿）。"""

    class_id: int | None = Field(None, description="必须是已存在的班级")
    title: str | None = None
    subject: str | None = None
    description: str | None = None
    duration_minutes: int | str | None = Field(None, description="限时（分钟），留空 = 不限时")
    start_at: str | None = Field(None, description="YYYY-MM-DDTHH:MM")
    end_at: str | None = Field(None, description="YYYY-MM-DDTHH:MM")
    shuffle_questions: bool | None = None
    show_result: bool | None = None
    pass_score: float | str | None = None
    questions: list[QuizQuestionIn] | None = None

    @field_validator("class_id", "duration_minutes", "pass_score", mode="before")
    @classmethod
    def _number_no_bool(cls, value):
        return _reject_bool(value)


class QuizUpdateIn(QuizCreateIn):
    """更新测验。语义同创建，但**只更新出现过的字段** ——
    router 用 ``model_dump(exclude_unset=True)`` 保住这个区别（service 靠 ``"title" in
    payload`` 判断是否要改，全量 dump 会把未传的字段一并置空）。"""


class QuizAnswerIn(BaseModel):
    question_id: int
    answer: str | None = None

    @field_validator("question_id", mode="before")
    @classmethod
    def _qid_no_bool(cls, value):
        return _reject_bool(value)


class QuizSubmitIn(BaseModel):
    """交卷。判分权在服务端：这里**没有** score / is_correct 字段。"""

    answers: list[QuizAnswerIn] | None = None
    # 仅为兼容旧前端而保留；服务端一律用 started_at 自己算真实时长（R-1）
    duration_seconds: int | str | None = Field(None, description="已废弃：服务端自行计算")

    @field_validator("duration_seconds", mode="before")
    @classmethod
    def _dur_no_bool(cls, value):
        return _reject_bool(value)


class GradeItemIn(BaseModel):
    question_id: int
    score: float | str | None = None
    comment: str | None = None

    @field_validator("question_id", "score", mode="before")
    @classmethod
    def _grade_no_bool(cls, value):
        return _reject_bool(value)


class GradeIn(BaseModel):
    """教师给主观题判分。"""

    grades: list[GradeItemIn] | None = None


# ============ 数据库备份请求体 ============
class BackupNoteIn(BaseModel):
    """立即备份的请求体（可选）。备注长度仍由 router 截断，避免超长直接 422。"""

    note: str = Field("", description="备注，仅记录在审计与返回值里")


class RestoreIn(BaseModel):
    """恢复请求体。

    ``confirm`` 必须是「恢复」二字 —— 不可回滚操作，前端让用户手输。

    🔴 这里**只声明类型、不做取值校验**，由 ``backup_service.restore_backup``
    抛 400 并给出中文文案。原因：``main.py:230`` 的 ``RequestValidationError`` 处理器
    会把所有 Pydantic 错误统一改写成「参数校验失败：confirm」，具体 msg 到不了前端 ——
    而这条提示恰恰要告诉用户「请输哪两个字」，不能丢。同理也没用
    ``Literal["恢复"]``（它同样会被归一）。
    """

    confirm: str = Field("", description="必须原样填「恢复」，由 service 校验并提示")


# ============ dict-body 迁移请求模型（2026-12-05 APIFLASK 审查 🟠，25 端点） ============
# 范式（与上方 RestoreIn 同一哲学）：**模型只声明类型、不做取值校验**——
# 取值/业务校验（400 + 中文文案，被测试/前端依赖）全部留在 service 层；
# 类型不合规 ⇒ main.py:230 全局处理器统一 422「参数校验失败：字段」。
# 🔴 路由侧一律 ``payload.model_dump(exclude_unset=True)`` 传 service：
# 「键存在 vs 缺失」「显式 null vs 缺失」语义由此保留（复制任务的
# ``"deadline" in payload``、班级更新 ``"teacher_id" in payload`` 清空语义均靠它）。
# 🔴 id 类字段声明 ``int | str``——实测语义（pydantic 2.9.2 探针，2026-12-05 B 评审勘误）：
# lax 模式把 ``True`` 强转 ``1``（bool 是 int 子类）——强转后**不再是 bool**，
# service 的 ``isinstance(x, bool)`` 检查不会命中：bool 入参按数值 1 继续走，
# 由后续业务防线（目标班级不存在/权限/与源班相同）拦截，**与裸 dict 时代
# （isinstance 400）不同**；数字字符串 ``"5"`` **保留 str**（union 不归一），
# 由 service 的 ``int()`` 归一。service 的 isinstance/int() 防线**不是死代码**
# ——它们是 service 被内部直调时的防线，勿删。


class AssignmentCreateIn(BaseModel):
    """POST /assignments（作业下发）。title/content/class_id 的空值 400 由 service 抛。"""

    title: str | None = None
    content: str | None = None
    class_id: int | str | None = None
    description: str | None = None
    deadline: str | None = None
    short_name: str | None = None
    attachments: list[dict] | None = None


class AssignmentUpdateIn(BaseModel):
    """PUT /assignments/{id}（编辑，整行原样提交）。缺键=不改，显式 null=不改（service 口径）。"""

    title: str | None = None
    description: str | None = None
    content: str | None = None
    deadline: str | None = None
    short_name: str | None = None
    class_id: int | str | None = None
    attachments: list[dict] | None = None


class AssignmentCopyIn(BaseModel):
    """POST /assignments/{id}/copy。``deadline`` 缺键=继承源任务、键存在=null=显式不限。"""

    target_class_id: int | str | None = None
    deadline: str | None = None


class ExcellentMarkIn(BaseModel):
    """POST /submissions/{id}/excellent（教师评选优秀）。"""

    note: str | None = None
    from_ai: bool | None = None


class ExcellentCommentIn(BaseModel):
    """POST /excellent/{id}/comments。长度/空值 400 由 service 抛。"""

    content: str | None = None


class AdminUserCreateIn(BaseModel):
    """POST /admin/users（管理员建教师/学生账号）。role 缺省 teacher、gender 缺省 男 在 service。"""

    username: str | None = None
    password: str | None = None
    name: str | None = None
    role: str | None = None
    school_id: int | str | None = None
    class_id: int | str | None = None
    phone: str | None = None
    gender: str | None = None


class AdminUserUpdateIn(BaseModel):
    """PUT /admin/users/{id}（部分更新：缺键=不改，service 口径）。"""

    name: str | None = None
    phone: str | None = None
    role: str | None = None
    class_id: int | str | None = None


class AdminPasswordResetIn(BaseModel):
    """PUT /admin/users/{id}/password。强度校验与缺值 400 在 service。"""

    password: str | None = None


class SettingValueIn(BaseModel):
    """PUT /settings/{key}。``value`` 用 ``Any``：grade_sequence 等设置值本身是 JSON 数组/对象。"""

    value: Any = None


class PromotionExecuteIn(BaseModel):
    """POST /admin/promotion/execute。两者都可省略=本校全部班级；new_grade 不采纳（不声明）。

    🔴 ``classes`` 是生产主路径（前端回传预览的 ``[{class_id, grade}]``）：
    ``"grade" in item`` 键存在性承载 409 乐观并发防线（防连点双升档），item 结构
    （class_id 必须合法 int、grade 键语义）全部由 service ``_parse_target`` 400 校验，
    模型只声明「对象数组」外壳。
    """

    class_ids: list[int | str] | None = None
    classes: list[dict] | None = None
    school_id: int | str | None = None


class WorkLogUpdateIn(BaseModel):
    """PUT /work-logs/{id}（部分更新）。date 由 service parse_date_or_400 解析。"""

    date: str | None = None
    content: str | None = None


class PlanCreateIn(BaseModel):
    """POST /class-plans 与 /teacher-plans（路由工厂共用）。title 空 400 在 service。"""

    title: str | None = None
    school_id: int | str | None = None
    plan_type: str | None = None
    content: str | None = None


class PlanUpdateIn(BaseModel):
    """PUT /class-plans/{id} 与 /teacher-plans/{id}（路由工厂共用，部分更新）。"""

    title: str | None = None
    plan_type: str | None = None
    content: str | None = None


class ScheduleCreateIn(BaseModel):
    """POST /schedules。day_of_week/period 缺省 1 在 service；冲突 409 在 service。"""

    class_id: int | str | None = None
    day_of_week: int | str | None = None
    period: int | str | None = None
    subject: str | None = None
    teacher_name: str | None = None


class ScheduleUpdateIn(BaseModel):
    """PUT /schedules/{id}。``class_id`` 不可改（service 400）；subject/teacher_name 显式 null=置空。"""

    class_id: int | str | None = None
    day_of_week: int | str | None = None
    period: int | str | None = None
    subject: str | None = None
    teacher_name: str | None = None


class ActivityCreateIn(BaseModel):
    """POST /activities。title/class_id 空 400 在 service。"""

    title: str | None = None
    class_id: int | str | None = None
    content: str | None = None
    filepath: str | None = None


class StudentCommentCreateIn(BaseModel):
    """POST /student-comments。student_id 空 400 在 service；points 由 clamp_points 钳位。"""

    student_id: int | str | None = None
    ptype: str | None = None
    content: str | None = None
    points: int | float | str | None = None
    image: str | None = None


class StudentCommentUpdateIn(BaseModel):
    """PUT /student-comments/{id}（部分更新）。"""

    content: str | None = None


class SchoolCreateIn(BaseModel):
    """POST /schools（平台超管建校）。name/code 空值与判重 400/409 在 service。"""

    name: str | None = None
    code: str | None = None
    address: str | None = None
    phone: str | None = None
    admin_username: str | None = None
    admin_password: str | None = None
    admin_name: str | None = None


class SchoolUpdateIn(BaseModel):
    """PUT /schools/{id}（部分更新）。code 判重 409 在 service。"""

    name: str | None = None
    code: str | None = None
    address: str | None = None
    phone: str | None = None
    status: str | None = None


class SchoolStatusIn(BaseModel):
    """PUT /schools/{id}/status。非法值 400「状态值应为 active 或 disabled」在 service（勿用 Literal，会被 422 归一）。"""

    status: str | None = None


class ClassroomCreateIn(BaseModel):
    """POST /classrooms。name/code 空值与判重 400/409 在 service。"""

    name: str | None = None
    code: str | None = None
    school_id: int | str | None = None
    major: str | None = None
    grade: str | None = None
    teacher_id: int | str | None = None
    is_graduated: bool | None = None


class ClassroomUpdateIn(BaseModel):
    """PUT /classrooms/{id}。🔴 ``teacher_id`` 缺键=不改、键存在（含 null）=清空班主任（exclude_unset 承载）。"""

    name: str | None = None
    code: str | None = None
    major: str | None = None
    grade: str | None = None
    is_graduated: bool | None = None
    teacher_id: int | str | None = None


class ClassTeacherIn(BaseModel):
    """POST /classrooms/{id}/teachers。教师存在性与角色 400 在 service。"""

    teacher_id: int | str | None = None


class StudentPasswordResetIn(BaseModel):
    """PUT /students/{id}/password。缺省 123456 在 service（弱口令触发首登强制改密）。"""

    password: str | None = None

