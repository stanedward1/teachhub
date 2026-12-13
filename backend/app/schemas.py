from datetime import date, datetime
from typing import Any, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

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


def _annotation_has_numeric(ann) -> bool:
    """注解是否含 int/float（递归穿透 ``list``/``dict``/联合等泛型参数，排除 bool）。

    ``bool`` 是 ``int`` 子类，因此**必须先判 bool 再判 int**，否则真 bool 字段
    （如 ``AiGradingSettingIn.enabled``）会被误杀。

    🔴 容器必须**递归**而不是一律放行：实测 ``list[int]`` 上的 ``[True]`` 在 Pydantic
    lax 模式下同样落成 ``[1]``（``StudentBatchPasswordIn(student_ids=[True])`` ⇒ 改 1 号
    学生密码），「内层由子模型自己校验」只对 ``list[SubModel]`` 成立，对 ``list[int]`` /
    ``list[int | str]`` 这类标量元素容器不成立。递归对 ``list[SubModel]`` 无害：子模型不是
    int/float，返回 False，仍由它自己的 model_validator 负责；``list[dict]``（裸 dict，
    如 ``PromotionExecuteIn.classes``）参数里没有数值注解，同样返回 False（已知例外）。

    Args:
        ann: 字段的 ``FieldInfo.annotation``（可能是裸类型、``X | None`` 联合、
            ``list[...]`` / ``dict[...]`` 容器或 ``Any``）。

    Returns:
        注解（含泛型参数递归）里出现 int/float 时为 True；``Any``、纯 str/bool 容器、
        ``list[SubModel]``、``list[dict]`` 均为 False。
    """
    if ann is bool:
        return False
    if ann in (int, float):
        return True
    args = get_args(ann)
    if args:
        return any(_annotation_has_numeric(a) for a in args)
    return False


def _bool_misuse(value, ann) -> bool:
    """``value`` 是否落在「注解要求数值、实为 bool」的位置（递归穿透容器）。

    Args:
        value: 请求里的原始字段值（可能嵌套 list / dict）。
        ann: 该位置的字段注解（容器元素位置传入**元素注解**）。

    Returns:
        命中「bool 冒充数值」时为 True。

    Notes:
        - ``list[SubModel]`` 的元素是 dict，本函数不深入子模型 —— 由子模型自己的
          ``model_validator`` 负责（``AttendanceCheckinIn.records`` 即此路径）。
        - ``list[dict]``（裸 dict，``PromotionExecuteIn.classes``）取不到内层注解，
          返回 False（已知例外，由 service 层校验）。
    """
    if isinstance(value, bool):
        return _annotation_has_numeric(ann)
    if isinstance(value, (list, tuple)):
        args = get_args(ann)
        item_ann = args[0] if args else Any
        return any(_bool_misuse(v, item_ann) for v in value)
    if isinstance(value, dict):
        args = get_args(ann)
        val_ann = args[1] if len(args) > 1 else Any
        return any(_bool_misuse(v, val_ann) for v in value.values())
    return False


class StrictNumericIn(BaseModel):
    """所有 ``*In`` 的基类：拒绝 bool 冒充数值（RDB-97）。

    为什么放在基类：62 个数值字段逐个挂 ``field_validator`` 既易漏又易漂；
    统一在 ``model_validator(mode="before")`` 里按**注解**判定，新增字段自动纳入。
    嵌套模型（如 ``AttendanceRecordIn``）若也继承本类，则 ``records=[{...}]`` 的内层
    同样受保护。

    背景：Pydantic v2 lax 模式会把 ``True`` 强转成 ``1``（``bool`` 是 ``int`` 子类），
    故 ``ScoreIn(student_id=True)`` 能写到 1 号学生。必须在转换**之前**拦下。

    ⚠️ 各 ``*In`` 上既有的 ``@field_validator`` **保留不动**：它们是第二层防线，
    且给了更具体的字段级文案（本类的文案到不了前端，见 :func:`_reject_bool`）。
    """

    @model_validator(mode="before")
    @classmethod
    def _reject_bool_fields(cls, data):
        """按字段注解拦下「bool 冒充数值」（⇒ ValidationError / 422）。

        判定走 :func:`_bool_misuse`，因此 ``records=[{...}]`` 这类**容器内层**同样覆盖
        （``list[int]`` / ``list[int | str]`` 的标量元素、``dict`` 的值都在范围内）。
        """
        if not isinstance(data, dict):
            return data
        for name, field in cls.model_fields.items():
            if name in data and _bool_misuse(data[name], field.annotation):
                raise ValueError(f"{name} 不能是布尔值")
        return data


class LoginIn(StrictNumericIn):
    username: str = Field(..., min_length=1, description="教师=用户名，学生=姓名")
    password: str = Field(..., min_length=1, description="密码")
    class_id: int | None = Field(None, description="学生登录时的班级 ID")
    school_id: int | None = Field(None, description="学校 ID（教师/学校管理员/学生登录必填）")


class RegisterIn(StrictNumericIn):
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


class PasswordIn(StrictNumericIn):
    old_password: str
    # 密码强度由 security.validate_password_strength 校验（至少8位+字母+数字）
    new_password: str = Field(..., min_length=1, max_length=50)


class RegistrationSettingIn(StrictNumericIn):
    """平台级「学生自助注册」总开关请求体（平台超管）。

    allow_registration=True 开放注册；False 关闭注册（登录页隐藏入口 + 后端拒绝注册）。
    """

    allow_registration: bool = Field(..., description="是否开放学生自助注册")


class StudentDeviceSettingIn(StrictNumericIn):
    """平台级「学生单设备在线」开关请求体（平台超管）。

    student_single_device=True 时，学生每次登录都会作废该账号此前的全部会话
    （同一时间只能一台设备在线，后登录的挤掉先登录）；False 则恢复多设备并存。
    仅约束学生，教师 / 学校管理员 / 平台超管不受影响。
    """

    student_single_device: bool = Field(..., description="是否限制学生单设备在线")


class StudentBatchPasswordIn(StrictNumericIn):
    """学生批量改密请求体。

    与单个改密（`PUT /api/students/{id}/password`）语义一致：
    - `password` 缺省 / 空 ⇒ 重置为默认口令 `123456`；
    - 弱口令（不满足强度要求）会把 `must_change_password` 置 True，强制下次登录修改。

    `student_ids` 用 `max_length=500` 限幅，避免一次请求携带过多目标导致事务过长；
    前端多选跨页累计也远达不到这个量级。
    """

    student_ids: list[int] = Field(..., min_length=1, max_length=500, description="目标学生档案 ID 列表")
    password: str | None = Field(None, max_length=50, description="新密码；留空则重置为 123456")


class AiCredentialSettingIn(StrictNumericIn):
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


class AiCredentialTestSettingIn(StrictNumericIn):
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


class AiGradingSettingIn(StrictNumericIn):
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


class SchoolAiSettingIn(StrictNumericIn):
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


class AiCompanionAskIn(StrictNumericIn):
    """AI 学伴提问请求体（学生）。

    🔴 只接受 `question` 一个字段 —— 题干 / 历史 / 开关**一律由服务端自取**（D2），
    前端禁止传入（多传字段会被 Pydantic 忽略，但设计上明确不开放这些入口）。

    🔴 **类型校验铁律**：`question` **不加 `min_length` / `max_length`**，以保住
    「字段缺省仍 200 / 服务层空值仍 400」的既有口径 —— 空值/超长的具体判定（含
    **显式排除 `bool`**）在 service 层做，避免把「缺省」变成 422。
    """

    question: str | None = Field(None, description="学生本轮提问（1..1500 字）")


# ============ 成绩 ============
# 分数上下界取 `app.constants.SCORE_MIN/SCORE_MAX`（与归段同源于 `constants.py`，但是**两套
# 值**：`segment_index` 只比较 `band["min"]`，不引用这两个常量）。
# ⚠️ 别写回裸数值。RBT-37 当时是**三处不一致**（看板闭区间遍历 / 导入不校验上界 /
# `segment_index` 越界语义相反），105/120 分能入库却在看板消失；三处统一到
# `SCORE_MIN/SCORE_MAX` + `segment_index` 后才收口。
class ScoreIn(StrictNumericIn):
    student_id: int = Field(..., gt=0)
    subject: str = Field("未分类", max_length=50)
    score: float = Field(..., ge=SCORE_MIN, le=SCORE_MAX)
    # 列宽 String(100)：超长在 MySQL STRICT 模式下抛 DataError → 500，故提前拦成 422
    exam_name: str | None = Field(None, max_length=100)


class ScoreUpdateIn(StrictNumericIn):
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


class LeaveIn(StrictNumericIn):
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


class LeaveUpdateIn(StrictNumericIn):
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
class StudentIn(StrictNumericIn):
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


class StudentUpdateIn(StrictNumericIn):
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
class WorkLogIn(StrictNumericIn):
    date: str | None = None
    content: str = ""
    # 学校级归属：平台超管必须显式指定；教师/校管由服务层忽略并取自身 school_id
    school_id: int | None = Field(None, description="归属学校 ID（仅平台超管需要）")


class ReturnRecordIn(StrictNumericIn):
    student_id: int = Field(..., gt=0)
    return_date: str | None = None
    reason: str | None = None
    note: str | None = None


class TalkIn(StrictNumericIn):
    student_id: int = Field(..., gt=0)
    content: str = ""
    images: list[str] | None = None


class PerformanceIn(StrictNumericIn):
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
class CommunicationIn(StrictNumericIn):
    student_id: int = Field(..., gt=0, description="学生 ID")
    method: str = Field("电话", max_length=20, description="沟通方式：电话/微信/面谈/其他")
    content: str = Field("", description="沟通内容（支持 Markdown 图文混排）")
    feedback: str = Field("", description="家长反馈")


# ============ 教学资源 ============
class ResourceIn(StrictNumericIn):
    name: str = Field(..., min_length=1, max_length=200, description="资源名称")
    category: str = Field("其他", max_length=50)
    # 列宽 filename(255) / filepath(500)：与 StudentUpdateIn 同理（RBT-80）
    filename: str | None = Field(None, max_length=255)
    filepath: str | None = Field(None, max_length=500)
    # 学校级实体归属：平台超管必须显式指定；教师/校管由服务层忽略并取自身 school_id
    school_id: int | None = Field(None, description="归属学校 ID（仅平台超管需要）")


# ============ 试卷 ============
class ExamUpdateIn(StrictNumericIn):
    title: str | None = Field(None, max_length=200)
    exam_type: str | None = Field(None, max_length=50)


# ============ 座位表 ============
class SeatSaveIn(StrictNumericIn):
    class_id: int = Field(..., gt=0, description="班级 ID")
    layout: list = Field(default_factory=list, description="座位布局二维数组")
    columns: int = Field(6, ge=1, le=20)


# ============ 周报 ============
class ReportSaveIn(StrictNumericIn):
    id: int | None = Field(None, description="周报 ID，传入则更新，否则新建")
    title: str = Field(..., min_length=1, max_length=200)
    class_id: int | None = None
    content: str = ""
    week_start: str | None = None
    week_end: str | None = None
    data_snapshot: dict = Field(default_factory=dict)


# ============ 学生标签 ============
class StudentTagIn(StrictNumericIn):
    tag: str = Field(..., min_length=1, max_length=50, description="标签文本")
    category: str = Field("自定义", max_length=20, description="学业/品德/技能/自定义")


# ============ 考勤 ============
class AttendanceRecordIn(StrictNumericIn):
    student_id: int = Field(..., gt=0)
    status: str = "出勤"


class AttendanceCheckinIn(StrictNumericIn):
    class_id: int = Field(..., gt=0)
    date: str = Field(..., min_length=1)
    records: list[AttendanceRecordIn] = Field(default_factory=list)


# ============ 作业提交 ============
class SubmissionIn(StrictNumericIn):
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


class SubmissionCommentIn(StrictNumericIn):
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

class PeerReviewAssignIn(StrictNumericIn):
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


class PeerReviewSubmitIn(StrictNumericIn):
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


class GroupRenameIn(StrictNumericIn):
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

class _ReadOut(BaseModel):
    """读接口响应模型基类：忽略未知字段（漂移由用例把关，不靠运行时炸 500）。

    ⚠️ `extra="ignore"` 意味着「服务层新增但模型没声明」的字段会被**静默丢弃**：
    接口照样 200、日志干净，只是前端拿到的数据缺一块。这不是可以放任的 ——
    `tests/test_response_contract_list_out.py` 用「字段集合双向一致」把漂移钉死。
    **新增字段时序列化器与模型两处一起改。**
    """
    model_config = ConfigDict(extra="ignore")


class _ORMOut(BaseModel):
    """响应模型基类：允许从 ORM 对象直接取值，并忽略未知字段。"""
    model_config = ConfigDict(from_attributes=True, extra="ignore")


# ============================================================
# DELETE 类接口的统一回执模型（补 28 个 DELETE 的 0 契约缺口）
#
# 背景：本轮之前 **28 个 DELETE 全部没有 `response_model`**，OpenAPI 里 200 响应体是
# `{}` —— 前端只能靠 `res.data.ok` 猜，服务层一旦改形状（`{"ok": true}` → `{}`）无人
# 察觉。这里按**真实返回形状**收口，绝不「凭想象套一个模型」：
# 本项目 `_ReadOut` / `_ORMOut` 都是 `extra="ignore"`，所以「模型声明得比真实返回少」
# 不会报错，只会静默丢字段（接口 200、日志干净、前端少一块数据）—— 历史上反复踩过。
# 因此三处模型与 service 层 `return` 的键集合必须逐字对齐：
#   - `OkOut`            ← 26 个 DELETE 的 `return {"ok": True}`
#   - `CompanionDeleteOut` ← `DELETE /api/homework/assignments/{id}/companion` 的 `{"deleted": n}`
#   - `BackupDeleteOut`  ← `DELETE /api/admin/backups/{name}` 的 `{"ok", "name", "removed"}`
# ============================================================


class OkOut(BaseModel):
    """DELETE 类接口的统一回执：``{"ok": true}``。

    28 个 DELETE 原本 0 契约，响应体形状只有这一种时可一次收口。
    `ok` 声明为必填（非 `bool | None`）：所有挂载它的路由都**必定**返回该键，
    若哪天服务层漏了 `ok`，这里应当以 `ResponseValidationError` 炸出来，
    而不是被 `extra="ignore"` + 可选默认值一起吞掉。
    """
    model_config = ConfigDict(extra="ignore")

    ok: bool


class CompanionDeleteOut(BaseModel):
    """``DELETE /api/homework/assignments/{assignment_id}/companion`` 的回执。

    与其余 DELETE **形状不同**（见 `ai_companion.clear` 的三条返回路径）：
    `deleted` 是本次真正删掉的会话消息条数，幂等场景（无学生会话 / 无会话行）为 0。
    🔴 不能复用 `OkOut` —— 那会把 `deleted` 静默丢掉，前端「已清空 N 条」变成 undefined。
    """
    model_config = ConfigDict(extra="ignore")

    deleted: int


class BackupDeleteOut(BaseModel):
    """``DELETE /api/admin/backups/{name}`` 的回执。

    `removed` 表示磁盘上的备份文件是否真的被删除（文件已被人工移走时为 False，
    但调用仍是 200 —— 语义是「删除动作幂等成功」，不是「文件确实存在」）。
    🔴 不能复用 `OkOut`：`name` / `removed` 是前端刷新列表与提示文案要用的字段。
    """
    model_config = ConfigDict(extra="ignore")

    ok: bool
    name: str
    removed: bool


class ScoreOut(_ORMOut):
    """成绩的一行（`scores_service`，写接口回显 + `GET /api/scores` 列表共用）。

    `school_id` / `student_name` / `student_no` 均**不是**前端表单字段，但服务层会产出：
    - `school_id`：`to_dict()` 输出全部表列（含租户列）；
    - `student_name` / `student_no`：列表路径由 `audit.serialize_list_with_students`
      批量补键，写接口路径由 `audit.attach_student` 补键。
    少声明任何一个 ⇒ `extra="ignore"` 静默丢弃（接口 200、日志干净、前端缺一块）。
    """

    id: int | None = None
    student_id: int | None = None
    # 租户归属列：`to_dict()` 会带出来，必须声明（见类文档）
    school_id: int | None = None
    subject: str | None = None
    score: float | None = None
    exam_name: str | None = None
    created_at: datetime | None = None
    # 序列化时由 audit.attach_student / serialize_list_with_students 附加
    student_name: str | None = None
    student_no: str | None = None


class ScoreListOut(_ReadOut):
    """`GET /api/scores` 的分页响应体（`scores_service.list_scores`）。"""

    items: list[ScoreOut] = Field(default_factory=list)
    total: int = 0


class LeaveOut(_ORMOut):
    """请假/考勤记录的一行（`leaves_service`）。字段来源同上：`to_dict()` + 学生补键。"""

    id: int | None = None
    student_id: int | None = None
    school_id: int | None = None
    reason: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    status: str | None = None
    image: str | None = None
    created_at: datetime | None = None
    student_name: str | None = None
    student_no: str | None = None


class LeaveListOut(_ReadOut):
    """`GET /api/leaves` 的分页响应体（`leaves_service.list_leaves`）。"""

    items: list[LeaveOut] = Field(default_factory=list)
    total: int = 0


class CommunicationOut(_ORMOut):
    """家校沟通记录的一行（`communications_service`）。"""

    id: int | None = None
    student_id: int | None = None
    school_id: int | None = None
    method: str | None = None
    content: str | None = None
    feedback: str | None = None
    created_at: datetime | None = None
    student_name: str | None = None
    student_no: str | None = None


class CommunicationListOut(_ReadOut):
    """`GET /api/communications` 的分页响应体（`communications_service.list_communications`）。"""

    items: list[CommunicationOut] = Field(default_factory=list)
    total: int = 0


class PerformanceOut(_ORMOut):
    """学生表现的一行（`classlog_service`）。

    `image`：`models.classlog.Performance.image` 列（单图路径），`to_dict()` 会带出来；
    列表接口当前前端不渲染，但仍必须声明 —— 否则契约审计会红（服务层多、模型少）。
    """

    id: int | None = None
    student_id: int | None = None
    school_id: int | None = None
    ptype: str | None = None
    content: str | None = None
    points: int | None = None
    image: str | None = None
    created_at: datetime | None = None
    student_name: str | None = None
    student_no: str | None = None


class PerformanceListOut(_ReadOut):
    """`GET /api/performances` 的分页响应体（`classlog_service.list_performances`）。

    ⚠️ `GET /api/performances/summary` 是复合统计体（不是本模型的形状），**不挂**本模型。
    """

    items: list[PerformanceOut] = Field(default_factory=list)
    total: int = 0


class TalkOut(_ORMOut):
    """师生谈心的一行（`classlog_service`）。

    `images`：库里存 JSON 数组字符串，序列化时由 `_serialize_talk` 解析成 `list[str]`，
    因此这里声明为字符串列表而不是 `str`。
    """

    id: int | None = None
    student_id: int | None = None
    teacher_id: int | None = None
    school_id: int | None = None
    content: str | None = None
    images: list[str] | None = None
    created_at: datetime | None = None
    student_name: str | None = None
    student_no: str | None = None


class TalkListOut(_ReadOut):
    """`GET /api/talks` 的分页响应体（`classlog_service.list_talks`）。"""

    items: list[TalkOut] = Field(default_factory=list)
    total: int = 0


class ReturnRecordOut(_ORMOut):
    """学生返校记录的一行（`classlog_service`）。"""

    id: int | None = None
    student_id: int | None = None
    school_id: int | None = None
    return_date: date | None = None
    reason: str | None = None
    note: str | None = None
    created_at: datetime | None = None
    student_name: str | None = None
    student_no: str | None = None


class ReturnRecordListOut(_ReadOut):
    """`GET /api/return-records` 的分页响应体（`classlog_service.list_return_records`）。"""

    items: list[ReturnRecordOut] = Field(default_factory=list)
    total: int = 0


class StudentCommentOut(_ORMOut):
    """学生评语的一行（`classlog_service`）。

    `updated_at`：`models.classlog.StudentComment` 有 `onupdate=func.now()` 列，
    `to_dict()` 会带出来；不声明会被静默丢弃，前端看不出「改过没改过」。
    """

    id: int | None = None
    student_id: int | None = None
    school_id: int | None = None
    content: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    student_name: str | None = None
    student_no: str | None = None


class StudentCommentListOut(_ReadOut):
    """`GET /api/student-comments` 的分页响应体（`classlog_service.list_student_comments`）。

    ⚠️ `GET /api/student-comments/suggest` 返回评语草稿（不是本模型的形状），**不挂**本模型。
    """

    items: list[StudentCommentOut] = Field(default_factory=list)
    total: int = 0


# ============================================================
# 读接口响应模型（SMP-50 试点，2026-11-04）
#
# 现状（2026-12 实测，含批 4a）：202 个 operation 里仅 **20 个**声明了 response_model
#   = 10 个写接口（回显刚写的那一行）+ 3 个读接口（本节这 3 个试点）
#   + 7 个列表接口（`ScoreListOut` / `LeaveListOut` / `CommunicationListOut` /
#     `TalkListOut` / `ReturnRecordListOut` / `PerformanceListOut` / `StudentCommentListOut`）；
# 其余（列表/详情）在 OpenAPI 里响应体为空 —— 渐进推进，不一次性铺开。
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
#
# 注：基类 `_ReadOut` 定义在本节之上（`_ORMOut` 之前）—— 工作台/班级日志的 7 个列表包装
# 模型（`ScoreListOut` … `StudentCommentListOut`）与 item 模型同处一段，需要更早就可用。
# ============================================================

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
    # 🔴 口径（R3 契约审计）：**仅学生视角产出**，教师 / 学校管理员 / 超管视角
    # `list_assignments` 恒不下发该键（教师看的是 `submission_count`，没有「我交了没」的概念）。
    # 因此这里必须是可选 + 默认 None：声明成必填会让教师端作业列表直接 500。
    # 反向也不成立 —— 前端不得把 `my_submitted is None` 读成「未提交」，那只是「该视角无此概念」。
    my_submitted: bool | None = None


class AssignmentListOut(_ReadOut):
    items: list[AssignmentOut] = Field(default_factory=list)
    total: int = 0


# ============================================================
# 批 4b（🟠-2）：作业域读接口响应模型（6 条 GET）
#
# 覆盖：
#   GET /api/homework/assignments/{id}                -> AssignmentDetailOut
#   GET /api/homework/assignments/{id}/submissions    -> SubmissionListOut
#   GET /api/homework/submissions/{id}                -> SubmissionDetailOut
#   GET /api/homework/my-submissions                  -> MySubmissionListOut
#   GET /api/homework/excellent                       -> ExcellentWorkListOut
#   GET /api/homework/excellent/{id}                  -> ExcellentWorkDetailOut
#
# 三条约定（与既有 `*_Out` 一致，勿各自发明）：
# 1. 字段**全部可选**且带默认值：服务层返回的 dict 里个别键可能缺省
#    （如学生端的 `my_submitted` 只对学生角色出现），缺省不该变成 500；
# 2. 日期/时间字段**声明成原生类型**（`date` / `datetime`）而不是 `str` —— 这些读接口
#    不经过 `stringify_dates`，声明 `str` 会在 Pydantic v2 上直接抛
#    `ResponseValidationError`（FA-13 踩过的坑）；
# 3. 🔴 `extra="ignore"` ⇒「服务层有、模型没声明」的键会被**静默丢弃**（接口 200、
#    日志干净、前端少一块数据）。因此 `school_id` 这类 `to_dict()` 带出的租户列必须声明；
#    字段集合的**双向**一致由 `tests/test_response_contract_homework_out.py` 钉住。
#
# ⚠️ 嵌套字段的处理（本批**刻意**不做子模型）：`attachments` / `submission` / `comments` /
# `teacher_comments` / `ai_grading` 都是子列表或子对象，其中 `ai_grading` 在**学生端**缺
# `models.ai.AiGradingResult.error`（`_ai_grading_out(for_student=True)` 有意不下发），
# 即「同一路由在不同角色下子结构不同」。为避免发明一套未经确认的嵌套契约，这些字段一律
# 声明为不透明的 `dict` / `list[dict]`：值原样透传（`dict` 不丢任何键），顶层键集合仍受
# 双向断言保护；子结构的字段契约留待单独批次（需按角色分模型）。
# ============================================================

class AssignmentDetailOut(_ORMOut):
    """`GET /api/homework/assignments/{assignment_id}` 的响应体（作业详情）。

    字段 = `assignments` 全表列（`to_dict()`）+ 服务层补的 `class_name` / `creator_name` /
    `attachments` / `ai_companion_enabled`。**不是** `AssignmentOut` 的形状：列表路径有
    `attachment_count` / `submission_count` / `my_submitted`，详情路径没有；详情有
    `attachments` / `ai_companion_enabled`，列表没有 —— 两者不可混用。
    """

    id: int | None = None
    title: str | None = None
    description: str | None = None
    content: str | None = None
    # `assignments.deadline` 是 String(50) 列（不是 Date/DateTime），故声明为 `str`
    deadline: str | None = None
    created_by: int | None = None
    class_id: int | None = None
    # 租户归属列：`to_dict()` 会带出来，必须声明（漏了会被静默丢弃）
    school_id: int | None = None
    short_name: str | None = None
    peer_review_n: int | None = None
    group_seed: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 服务层附加
    class_name: str | None = None
    creator_name: str | None = None
    # 不透明子列表：[{id, filename, filepath}]（见本节顶部「嵌套字段」说明）
    attachments: list[dict] | None = None
    # 平台 AND 学校合并后的学伴开关（docs/DESIGN-AI校级能力.md §3 D6）
    ai_companion_enabled: bool | None = None


class SubmissionOut(_ORMOut):
    """作业提交列表的一行（`homework_service.list_submissions`，教师/管理员/学生共用）。

    字段 = `submissions` 全表列 + 服务层批量补的姓名/头像/评优/互评均分/AI 批改状态。
    学生路径同样会走同一循环补键，故三种角色的键集合一致。
    """

    id: int | None = None
    assignment_id: int | None = None
    student_id: int | None = None
    school_id: int | None = None
    content: str | None = None
    filename: str | None = None
    filepath: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # audit.batch_student_map / batch_student_avatar_map 批量补键
    student_name: str | None = None
    student_avatar: str | None = None
    # 是否入选优秀作品
    is_excellent: bool | None = None
    # 互评均分（仅统计有效互评；无有效互评为 None）
    peer_avg_score: float | None = None
    # AI 批改状态三件套（无结果行时 status/score 为 None、候选位为 False）
    ai_grading_status: str | None = None
    ai_score: float | None = None
    ai_excellent_candidate: bool | None = None


class SubmissionListOut(_ReadOut):
    """`GET /api/homework/assignments/{assignment_id}/submissions` 的分页响应体。"""

    items: list[SubmissionOut] = Field(default_factory=list)
    total: int = 0


class MySubmissionOut(_ORMOut):
    """「我的提交」列表的一行（`homework_service.my_submissions`，学生端）。

    ⚠️ 比教师侧 `SubmissionOut` **少**5 个键（姓名/头像/互评均分/AI 分数/优秀候选），
    多一个 `assignment_title`；不可复用同一个模型 —— 复用会让「模型有、服务层无」的
    那批字段在响应里恒为 null（双向断言会红）。
    """

    id: int | None = None
    assignment_id: int | None = None
    student_id: int | None = None
    school_id: int | None = None
    content: str | None = None
    filename: str | None = None
    filepath: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 服务层补键
    assignment_title: str | None = None
    is_excellent: bool | None = None
    ai_grading_status: str | None = None


class MySubmissionListOut(_ReadOut):
    """`GET /api/homework/my-submissions` 的响应体（全量列表，非分页）。"""

    items: list[MySubmissionOut] = Field(default_factory=list)
    total: int = 0


class SubmissionDetailOut(_ORMOut):
    """`GET /api/homework/submissions/{submission_id}` 的响应体（提交详情）。

    含完整正文 + 教师点评列表 + AI 批改结果 + 互评均分（学生端未解锁时为 None）。
    """

    id: int | None = None
    assignment_id: int | None = None
    student_id: int | None = None
    school_id: int | None = None
    content: str | None = None
    filename: str | None = None
    filepath: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 服务层附加
    student_name: str | None = None
    student_avatar: str | None = None
    assignment_title: str | None = None
    is_excellent: bool | None = None
    excellent_id: int | None = None
    excellent_note: str | None = None
    # 不透明子列表：点评行（to_dict(SubmissionComment) + teacher_name）
    comments: list[dict] | None = None
    # 不透明子对象：AI 批改结果；🔴 学生端**没有** `error` 键（服务层有意不下发），
    # 故不能用「一种形状」的嵌套模型覆盖两种角色
    ai_grading: dict | None = None
    # 互评均分（学生端未解锁为 None）
    peer_avg_score: float | None = None


class ExcellentWorkOut(_ORMOut):
    """优秀作品列表的一行（`excellent_service.list_excellent`）。"""

    id: int | None = None
    note: str | None = None
    created_at: datetime | None = None
    # 不透明子对象：被评作品（to_dict(Submission)，整表列）
    submission: dict | None = None
    assignment_title: str | None = None
    assignment_id: int | None = None
    student_name: str | None = None
    student_avatar: str | None = None
    class_name: str | None = None
    # 该作品的互动评论数
    comment_count: int | None = None


class ExcellentWorkListOut(_ReadOut):
    """`GET /api/homework/excellent` 的分页响应体（`excellent_service.list_excellent`）。"""

    items: list[ExcellentWorkOut] = Field(default_factory=list)
    total: int = 0


class ExcellentWorkDetailOut(_ORMOut):
    """`GET /api/homework/excellent/{excellent_id}` 的响应体（优秀作品详情）。

    比列表行多三块：`comments`（作品评论，含 user_name/avatar）、`teacher_comments`
    （该提交的教师点评聚合，含 teacher_name）、`ai_grading`（AI 批改意见）。
    """

    id: int | None = None
    note: str | None = None
    created_at: datetime | None = None
    submission: dict | None = None
    assignment_title: str | None = None
    assignment_id: int | None = None
    student_name: str | None = None
    student_avatar: str | None = None
    class_name: str | None = None
    # 不透明子列表（见本节顶部「嵌套字段」说明；ai_grading 在行内注释里同款）
    comments: list[dict] | None = None
    teacher_comments: list[dict] | None = None
    ai_grading: dict | None = None


# ============================================================
# 批 4c：在线测验域读接口响应模型（6 条 GET）
#
# 覆盖：
#   GET /api/quizzes                              -> QuizListOut（items: QuizOut）
#   GET /api/quizzes/{id}                         -> QuizDetailOut
#   GET /api/quizzes/{id}/attempts                -> QuizAttemptListOut（items: QuizAttemptOut）
#   GET /api/quizzes/{id}/attempts/{aid}          -> QuizAttemptDetailOut
#   GET /api/quizzes/{id}/stats                   -> QuizStatsOut
#   GET /api/quizzes/{id}/result                  -> QuizResultOut（学生自测结果）
#
# 与前几批同源的四条约定（勿各自发明）：
# 1. 字段**全部可选**且带默认值：服务层返回的 dict 里个别键可能缺省（如 `my_attempt`
#    在教师端恒为 None），缺省不该变成 500；
# 2. 日期/时间字段**声明成原生类型**（`datetime`）而不是 `str` —— 这些读接口不经过
#    `stringify_dates`，声明 `str` 会在 Pydantic v2 上直接抛 `ResponseValidationError`（FA-13）；
# 3. 🔴 `extra="ignore"` ⇒「服务层有、模型没声明」的键会被**静默丢弃**（接口 200、日志干净、
#    前端少一块数据）。本域最易漏的是 `_quiz_out(detail=True)` 才带的 `school_id`、以及
#    `_attempt_out()` 后置补的 `overtime` / `deadline`；字段集合的**双向**一致由
#    `tests/test_response_contract_quiz_out.py` 钉住；
# 4. 嵌套结构（题目列表 / 逐题明细 / 分数分布 / 内嵌 quiz+attempt）一律声明为不透明透传：
#    `dict` / `list[dict]`，**不发明**子模型。理由见批 4b 段落：顶层双向断言已能杜绝隐形
#    丢字段，而题目在「学生取卷」与「教师详情」两种路径下键集合不同（后者多 `answer` /
#    `analysis`，且 `manual` 只在判分详情里出现），单一子模型覆盖不了两种形状。
#
# ⚠️ 列表包装层不是一律 `{items, total}`：`quiz_service.list_quizzes` 额外返回
# `page` / `page_size`，`quiz_service.list_attempts` 还返回 `pending`（未交卷名单）与
# `question_count`。这些键**必须**在包装层声明 —— 只写 items+total 会让 `pending` 被
# `extra="ignore"` 静默丢弃，`QuizAttempts.vue` 的「未交卷」区块随即消失（前端读
# `res.pending`）。包装层因此逐路由对齐真实顶层键，不做统一化。
# ============================================================

class QuizOut(_ReadOut):
    """测验列表的一行（`quiz_service.list_quizzes`，教师/管理员/学生共用）。

    字段 = `_quiz_out(quiz, detail=False)` 的 16 个键 + 服务层补的 `class_name` /
    `question_count` / `attempt_count` / `my_attempt`。**没有** `school_id`：列表路径
    走 `detail=False`，租户列不下发（详情路径才有）。
    三种角色的键集合实测一致（`my_attempt` 教师端为 None，但键始终存在），故可共用。
    """

    id: int | None = None
    title: str | None = None
    subject: str | None = None
    description: str | None = None
    class_id: int | None = None
    # draft / published / closed
    status: str | None = None
    # 限时（分钟），NULL = 不限时
    duration_minutes: int | None = None
    # 全局开放窗口（DateTime 列 ⇒ 原生 datetime，不能写 str）
    start_at: datetime | None = None
    end_at: datetime | None = None
    shuffle_questions: bool | None = None
    show_result: bool | None = None
    total_score: float | None = None
    pass_score: float | None = None
    created_by: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 服务层附加
    class_name: str | None = None
    question_count: int | None = None
    attempt_count: int | None = None
    # 不透明子对象：当前用户自己的作答摘要（`_attempt_out()` 的 10 个键，未作答为 None）
    my_attempt: dict | None = None


class QuizListOut(_ReadOut):
    """`GET /api/quizzes` 的分页响应体（`quiz_service.list_quizzes`）。

    比作业域列表多 `page` / `page_size` 两个游标键（服务层真实返回，见本节顶部说明）。
    """

    items: list[QuizOut] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 0


class QuizDetailOut(_ReadOut):
    """`GET /api/quizzes/{quiz_id}` 的响应体（教师侧测验详情）。

    字段 = `_quiz_out(quiz, detail=True)`（列表行的 16 键 **+ `school_id`**）+ 服务层补的
    `questions` / `attempt_count` / `class_name`。与 `QuizOut` **不可互换**：详情有
    `questions` / `school_id`，列表有 `question_count` / `my_attempt`。
    """

    id: int | None = None
    title: str | None = None
    subject: str | None = None
    description: str | None = None
    class_id: int | None = None
    status: str | None = None
    duration_minutes: int | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None
    shuffle_questions: bool | None = None
    show_result: bool | None = None
    total_score: float | None = None
    pass_score: float | None = None
    created_by: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 租户归属列：仅 detail=True 时由 `_quiz_out` 带出，必须声明（漏了会被静默丢弃）
    school_id: int | None = None
    # 服务层附加
    class_name: str | None = None
    attempt_count: int | None = None
    # 不透明子列表：题目行（含 `answer` / `analysis`，教师视角才下发）
    questions: list[dict] | None = None


class QuizAttemptOut(_ReadOut):
    """交卷列表的一行（`quiz_service.list_attempts`，教师侧）。

    字段 = `_attempt_out(attempt, quiz)` 的 10 个键 + 服务层批量补的
    `student_id` / `student_name` / `student_no` / `student_avatar`。
    """

    id: int | None = None
    # in_progress / submitted / graded
    status: str | None = None
    started_at: datetime | None = None
    submitted_at: datetime | None = None
    objective_score: float | None = None
    subjective_score: float | None = None
    total_score: float | None = None
    duration_seconds: int | None = None
    # 是否超出限时（`_attempt_out()` 按 quiz.duration_minutes 后置计算，键恒存在）
    overtime: bool | None = None
    # started_at + 限时（不限时则 None）
    deadline: datetime | None = None
    # audit.batch_student_map / batch_student_avatar_map 批量补键
    student_id: int | None = None
    student_name: str | None = None
    student_no: str | None = None
    student_avatar: str | None = None


class QuizAttemptListOut(_ReadOut):
    """`GET /api/quizzes/{quiz_id}/attempts` 的分页响应体。

    除分页三件套外还有两个统计键，**必须**声明：
    - `pending`：本班未交卷学生名单（`[{id, name, student_no}]`，不透明子列表）——
      `QuizAttempts.vue` 的「未交卷」区块直接读它，漏声明即整个区块消失；
    - `question_count`：该测验题量。
    """

    items: list[QuizAttemptOut] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 0
    # 不透明子列表：未交卷学生 [{id, name, student_no}]
    pending: list[dict] | None = None
    question_count: int | None = None


class QuizAttemptDetailOut(_ReadOut):
    """`GET /api/quizzes/{quiz_id}/attempts/{attempt_id}` 的响应体（教师判分详情）。

    字段 = `_attempt_out()` 的 10 键 + 服务层补的 `student_id` / `student_name` /
    `student_no` / `quiz_title` / `max_score` / `details`（`total_score` 与 `_attempt_out`
    同名，只声明一次）。
    """

    id: int | None = None
    status: str | None = None
    started_at: datetime | None = None
    submitted_at: datetime | None = None
    objective_score: float | None = None
    subjective_score: float | None = None
    total_score: float | None = None
    duration_seconds: int | None = None
    overtime: bool | None = None
    deadline: datetime | None = None
    # 服务层附加
    student_id: int | None = None
    student_name: str | None = None
    student_no: str | None = None
    quiz_title: str | None = None
    # 该测验满分（quiz.total_score）
    max_score: float | None = None
    # 不透明子列表：逐题判分明细（题目 + my_answer/is_correct/got_score/comment/manual）
    details: list[dict] | None = None


class QuizStatsOut(_ReadOut):
    """`GET /api/quizzes/{quiz_id}/stats` 的响应体（教师侧统计）。

    复合统计体：交卷情况计数 + 分数五段分布（已折算百分制）+ 逐题正确率。
    `distribution` / `questions` / `quiz` 均为不透明透传（见本节顶部第 4 条）。
    """

    # 不透明子对象：内嵌 `_quiz_out(quiz, detail=True)`
    quiz: dict | None = None
    class_name: str | None = None
    class_size: int | None = None
    started: int | None = None
    submitted: int | None = None
    graded: int | None = None
    pending_grading: int | None = None
    unstarted: int | None = None
    avg_score: float | None = None
    max_score: float | None = None
    min_score: float | None = None
    avg_percent: float | None = None
    # 及格线未配置时为 None（⇒ 不做及格统计）
    pass_score: float | None = None
    passed: int | None = None
    pass_rate: float | None = None
    # 不透明子列表：[{key, label, name, count}] × 5 段
    distribution: list[dict] | None = None
    # 不透明子列表：逐题正确率 [{id, order_no, qtype, content, score, answered, correct,
    # correct_rate, avg_score}]
    questions: list[dict] | None = None


class QuizResultOut(_ReadOut):
    """`GET /api/quizzes/{quiz_id}/result` 的响应体（学生自测结果）。

    `reveal=False`（未开启「交卷即出分」且教师尚未判完）时 `details` 恒为空列表，
    即**同一路由两种形状**；子结构一律不透明透传，故不受影响。
    """

    # 不透明子对象：内嵌 quiz（detail 形状）与 attempt（`_attempt_out()`）
    quiz: dict | None = None
    attempt: dict | None = None
    # 是否可以向学生披露分数与答案
    reveal: bool | None = None
    # 不透明子列表：逐题明细（含 answer/analysis/my_answer/is_correct/got_score/comment）
    details: list[dict] | None = None


# ============ 刷新令牌（F3） ============
class RefreshIn(StrictNumericIn):
    """刷新 / 登出请求体：携带登录或刷新接口返回的长期刷新令牌。

    不加最小长度约束：空串 / 无效令牌统一走「按 hash 未命中 → 401」分支，
    与刷新接口的错误语义保持一致。
    """

    refresh_token: str


# ============ 在线测验请求体（R-6，2026-11-26） ============
# 分工：**schema 只做类型层**；业务规则（选项 key 唯一、答案必须落在选项内、分值钳位、
# 及格分不超满分）继续由 service 判定，两者的报错文案不重叠。
#
# 两条刻意为之的写法：
# 1. 所有字段都有默认值且**不加 ge/le** —— 与项目既有约定一致（「留空按默认」不能被
#    schema 拦成 422）。数值字段允许 `str`，因为前端输入框清空时会送 `""`。
# 2. 数值字段一律 `mode="before"` 拒绝 bool（模块级 `_reject_bool`）—— Pydantic 在 lax
#    模式下会把 `True` 转成 1，等于让「传布尔」这种畸形输入静默通过（service 层的
#    isinstance 守卫会失效）。


class QuizQuestionIn(StrictNumericIn):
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


class QuizCreateIn(StrictNumericIn):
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


class QuizAnswerIn(StrictNumericIn):
    question_id: int
    answer: str | None = None

    @field_validator("question_id", mode="before")
    @classmethod
    def _qid_no_bool(cls, value):
        return _reject_bool(value)


class QuizSubmitIn(StrictNumericIn):
    """交卷。判分权在服务端：这里**没有** score / is_correct 字段。"""

    answers: list[QuizAnswerIn] | None = None
    # 仅为兼容旧前端而保留；服务端一律用 started_at 自己算真实时长（R-1）
    duration_seconds: int | str | None = Field(None, description="已废弃：服务端自行计算")

    @field_validator("duration_seconds", mode="before")
    @classmethod
    def _dur_no_bool(cls, value):
        return _reject_bool(value)


class GradeItemIn(StrictNumericIn):
    question_id: int
    score: float | str | None = None
    comment: str | None = None

    @field_validator("question_id", "score", mode="before")
    @classmethod
    def _grade_no_bool(cls, value):
        return _reject_bool(value)


class GradeIn(StrictNumericIn):
    """教师给主观题判分。"""

    grades: list[GradeItemIn] | None = None


# ============ 数据库备份请求体 ============
class BackupNoteIn(StrictNumericIn):
    """立即备份的请求体（可选）。备注长度仍由 router 截断，避免超长直接 422。"""

    note: str = Field("", description="备注，仅记录在审计与返回值里")


class RestoreIn(StrictNumericIn):
    """恢复请求体。

    ``confirm`` 必须是「恢复」二字 —— 不可回滚操作，前端让用户手输。

    🔴 这里**只声明类型、不做取值校验**，由 ``backup_service.restore_backup``
    抛 400 并给出中文文案。原因：``main.py::validation_exception_handler`` 会把所有
    Pydantic 错误统一改写成「参数校验失败：confirm」，具体 msg 到不了前端 ——
    而这条提示恰恰要告诉用户「请输哪两个字」，不能丢。同理也没用
    ``Literal["恢复"]``（它同样会被归一）。
    """

    confirm: str = Field("", description="必须原样填「恢复」，由 service 校验并提示")


# ============ dict-body 迁移请求模型（2026-12-05 APIFLASK 审查 🟠，25 端点） ============
# 范式（与上方 RestoreIn 同一哲学）：**模型只声明类型、不做取值校验**——
# 取值/业务校验（400 + 中文文案，被测试/前端依赖）全部留在 service 层；
# 类型不合规 ⇒ ``main.py::validation_exception_handler`` 统一 422「参数校验失败：字段」。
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


class AssignmentCreateIn(StrictNumericIn):
    """POST /assignments（作业下发）。title/content/class_id 的空值 400 由 service 抛。"""

    title: str | None = None
    content: str | None = None
    class_id: int | str | None = None
    description: str | None = None
    deadline: str | None = None
    short_name: str | None = None
    attachments: list[dict] | None = None


class AssignmentUpdateIn(StrictNumericIn):
    """PUT /assignments/{id}（编辑，整行原样提交）。缺键=不改，显式 null=不改（service 口径）。"""

    title: str | None = None
    description: str | None = None
    content: str | None = None
    deadline: str | None = None
    short_name: str | None = None
    class_id: int | str | None = None
    attachments: list[dict] | None = None


class AssignmentCopyIn(StrictNumericIn):
    """POST /assignments/{id}/copy。``deadline`` 缺键=继承源任务、键存在=null=显式不限。"""

    target_class_id: int | str | None = None
    deadline: str | None = None


class ExcellentMarkIn(StrictNumericIn):
    """POST /submissions/{id}/excellent（教师评选优秀）。"""

    note: str | None = None
    from_ai: bool | None = None


class ExcellentCommentIn(StrictNumericIn):
    """POST /excellent/{id}/comments。长度/空值 400 由 service 抛。"""

    content: str | None = None


class AdminUserCreateIn(StrictNumericIn):
    """POST /admin/users（管理员建教师/学生账号）。role 缺省 teacher、gender 缺省 男 在 service。"""

    username: str | None = None
    password: str | None = None
    name: str | None = None
    role: str | None = None
    school_id: int | str | None = None
    class_id: int | str | None = None
    phone: str | None = None
    gender: str | None = None


class AdminUserUpdateIn(StrictNumericIn):
    """PUT /admin/users/{id}（部分更新：缺键=不改，service 口径）。"""

    name: str | None = None
    phone: str | None = None
    role: str | None = None
    class_id: int | str | None = None


class AdminPasswordResetIn(StrictNumericIn):
    """PUT /admin/users/{id}/password。强度校验与缺值 400 在 service。"""

    password: str | None = None


class SettingValueIn(StrictNumericIn):
    """PUT /settings/{key}。``value`` 用 ``Any``：grade_sequence 等设置值本身是 JSON 数组/对象。"""

    value: Any = None


class PromotionExecuteIn(StrictNumericIn):
    """POST /admin/promotion/execute。两者都可省略=本校全部班级；new_grade 不采纳（不声明）。

    🔴 ``classes`` 是生产主路径（前端回传预览的 ``[{class_id, grade}]``）：
    ``"grade" in item`` 键存在性承载 409 乐观并发防线（防连点双升档），item 结构
    （class_id 必须合法 int、grade 键语义）全部由 service ``_parse_target`` 400 校验，
    模型只声明「对象数组」外壳。
    """

    class_ids: list[int | str] | None = None
    # 🔴 内层为裸 dict，bool 无法在此拦截，由 service 层负责（`_parse_target` 校验
    # class_id 必须合法 int；RDB-97 的 `StrictNumericIn` 只覆盖声明了 int/float 注解的字段，
    # `list[dict]` 的内层没有注解可依，属已知例外）。
    classes: list[dict] | None = None
    school_id: int | str | None = None


class WorkLogUpdateIn(StrictNumericIn):
    """PUT /work-logs/{id}（部分更新）。date 由 service parse_date_or_400 解析。"""

    date: str | None = None
    content: str | None = None


class PlanCreateIn(StrictNumericIn):
    """POST /class-plans 与 /teacher-plans（路由工厂共用）。title 空 400 在 service。"""

    title: str | None = None
    school_id: int | str | None = None
    plan_type: str | None = None
    content: str | None = None


class PlanUpdateIn(StrictNumericIn):
    """PUT /class-plans/{id} 与 /teacher-plans/{id}（路由工厂共用，部分更新）。"""

    title: str | None = None
    plan_type: str | None = None
    content: str | None = None


class ScheduleCreateIn(StrictNumericIn):
    """POST /schedules。day_of_week/period 缺省 1 在 service；冲突 409 在 service。"""

    class_id: int | str | None = None
    day_of_week: int | str | None = None
    period: int | str | None = None
    subject: str | None = None
    teacher_name: str | None = None


class ScheduleUpdateIn(StrictNumericIn):
    """PUT /schedules/{id}。``class_id`` 不可改（service 400）；subject/teacher_name 显式 null=置空。"""

    class_id: int | str | None = None
    day_of_week: int | str | None = None
    period: int | str | None = None
    subject: str | None = None
    teacher_name: str | None = None


class ActivityCreateIn(StrictNumericIn):
    """POST /activities。title/class_id 空 400 在 service。"""

    title: str | None = None
    class_id: int | str | None = None
    content: str | None = None
    filepath: str | None = None


class StudentCommentCreateIn(StrictNumericIn):
    """POST /student-comments。student_id 空 400 在 service；points 由 clamp_points 钳位。"""

    student_id: int | str | None = None
    ptype: str | None = None
    content: str | None = None
    points: int | float | str | None = None
    image: str | None = None


class StudentCommentUpdateIn(StrictNumericIn):
    """PUT /student-comments/{id}（部分更新）。"""

    content: str | None = None


class SchoolCreateIn(StrictNumericIn):
    """POST /schools（平台超管建校）。name/code 空值与判重 400/409 在 service。"""

    name: str | None = None
    code: str | None = None
    address: str | None = None
    phone: str | None = None
    admin_username: str | None = None
    admin_password: str | None = None
    admin_name: str | None = None


class SchoolUpdateIn(StrictNumericIn):
    """PUT /schools/{id}（部分更新）。code 判重 409 在 service。"""

    name: str | None = None
    code: str | None = None
    address: str | None = None
    phone: str | None = None
    status: str | None = None


class SchoolStatusIn(StrictNumericIn):
    """PUT /schools/{id}/status。非法值 400「状态值应为 active 或 disabled」在 service（勿用 Literal，会被 422 归一）。"""

    status: str | None = None


class ClassroomCreateIn(StrictNumericIn):
    """POST /classrooms。name/code 空值与判重 400/409 在 service。"""

    name: str | None = None
    code: str | None = None
    school_id: int | str | None = None
    major: str | None = None
    grade: str | None = None
    teacher_id: int | str | None = None
    is_graduated: bool | None = None


class ClassroomUpdateIn(StrictNumericIn):
    """PUT /classrooms/{id}。🔴 ``teacher_id`` 缺键=不改、键存在（含 null）=清空班主任（exclude_unset 承载）。"""

    name: str | None = None
    code: str | None = None
    major: str | None = None
    grade: str | None = None
    is_graduated: bool | None = None
    teacher_id: int | str | None = None


class ClassTeacherIn(StrictNumericIn):
    """POST /classrooms/{id}/teachers。教师存在性与角色 400 在 service。"""

    teacher_id: int | str | None = None


class StudentPasswordResetIn(StrictNumericIn):
    """PUT /students/{id}/password。缺省 123456 在 service（弱口令触发首登强制改密）。"""

    password: str | None = None

