"""AI 作业批改：触发、执行、结果落库、降级。

链路：**教师点击「AI 批改」** → `homework_service.ai_grade_*`（校验班级归属）
→ `request_grading`（校验总开关/学校闸/凭证/额度）→ 线程池 →
`_run_grading`（**新 session + 显式租户上下文**）→ 写 `ai_grading_results`。

🔴 **批改是纯手动触发，学生提交不产生任何外呼**：
`homework_service.submit` 里**没有**批改调用 —— 教学场景中教师需要先看学生交了没有、
交了什么，再决定是否花额度批改；自动批改还会在「学生反复重交」时重复烧额度。

三条硬约束（docs/AI-GRADING-PRD.md §6 F3 / §7.2）：

1. **不阻塞请求**：批改全部在后台线程执行；触发线程只做几次廉价的配置读取
   （开关 / 凭证 / 限额），不做任何网络调用，接口立即返回。
2. **降级彻底**：超时、5xx、未配置凭证、总开关关闭、额度耗尽、附件解析失败 —— 任一情形下
   都只把原因记进结果行给教师看，**不影响学生提交，也不向学生暴露任何 AI 错误**。
3. 🔴 **后台线程必须显式设置租户上下文**：HTTP 中间件只作用于请求线程，
   线程池里 `ContextVar` 可能是空的或残留别的租户。不设置会导致 ORM 过滤失效
   （跨校串数据）或查不到数据。这是本项目最易踩的坑。
"""
import hashlib
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit
from app.config import settings
from app.crypto import decrypt_secret
from app.models import (
    AiCredential,
    AiGradingResult,
    AiUsageDaily,
    AiUsageDailySchool,
    Assignment,
    Submission,
    User,
)
from app.models.ai import STATUS_FAILED, STATUS_PENDING, STATUS_SUCCESS
from app.platform_settings import (
    get_ai_auto_publish_owner,
    get_ai_daily_limit,
    get_ai_max_tokens,
    is_ai_auto_publish_enabled,
    is_ai_grading_enabled,
)
from app.school_settings import (
    get_school_ai_daily_limit,
    is_school_ai_grading_enabled,
)
from app.services.ai_attachments import (
    IMAGE_SKIPPED_MARKER,
    extract_attachment,
    extract_inline_images,
)
from app.services.ai_client import AiClientError, chat_completion
from app.services.excellent_service import create_excellent, find_of_submission
from app.tenant import tenant_scope
from app.utils import db_today as _db_today

logger = logging.getLogger("teachhub.ai")

# 「AI 凭证未配置」的统一文案：`can_grade`（触发前闸门）与 `grade_submission`
# （批改执行时的凭证缺失兜底）必须逐字一致 —— 由同一常量保证，改一处即两处同步。
_CRED_NOT_CONFIGURED_REASON = "AI 凭证未配置、未启用或密钥不可用"

# 后台批改线程数：批改是 I/O 密集（等模型返回），2 个并发足以消化一个班的提交量，
# 又不会把上游服务打爆或抢占太多连接。
_MAX_WORKERS = 2


def _new_executor() -> ThreadPoolExecutor:
    """创建批改线程池（唯一构造点，保证参数一致）。"""
    return ThreadPoolExecutor(max_workers=_MAX_WORKERS, thread_name_prefix="ai-grading")


# 模块级线程池。**允许为 None**：应用 lifespan 结束时由 `shutdown_grading_executor`
# 关闭并置空，下次 `trigger_grading` 再按需重建。这样「关闭 → 再次触发」是安全的
# —— 测试进程里 TestClient 会反复起停 lifespan，若关闭后不可重建，第二个用例起
# `trigger_grading` 就会抛 `RuntimeError: cannot schedule new tasks after shutdown`。
_executor: ThreadPoolExecutor | None = _new_executor()


def _ensure_executor() -> ThreadPoolExecutor:
    """取当前线程池；已被关闭（置 None）则重建。"""
    global _executor
    if _executor is None:
        _executor = _new_executor()
    return _executor


def shutdown_grading_executor(wait: bool = False) -> None:
    """优雅关闭批改线程池（由应用 lifespan 的清理阶段调用）。

    幂等：重复调用不会报错；关闭后把模块级引用置 None，后续 ``trigger_grading``
    会重建一个，因此本函数不会把"进程还能不能继续批改"作为副作用泄漏出去。

    Args:
        wait: 是否等待排队中的任务跑完。进程退出路径用 ``False``（不等，避免
            阻塞关闭）；测试或需要确定性时可用 ``True``。
    """
    global _executor
    executor = _executor
    if executor is None:
        return
    _executor = None
    executor.shutdown(wait=wait)


_SYSTEM_PROMPT = """你是一位经验丰富的中小学教师，正在批改学生的上机作业。

【评价依据】
只依据本条消息中的【作业要求】、【任务附件】、【学生提交内容】、【附件内容】，以及随消息附上的图片
进行评价。不得引入外部知识去臆测提交中并不存在的内容。

【关于「任务单模板」的重要说明】
上机任务常要求学生在教师下发的任务单文档里直接作答后交回。因此【附件内容】中与【任务附件】
逐字相同的段落属于**模板原文**，不是学生的成果；这类段落可能已被系统折叠为
「（此处 N 段为任务单模板原文，已折叠）」标记 —— 这是正常现象，不代表学生没有内容。
- 请**只评价学生新增、修改、填写的内容**，不要拿模板原文充当学生的完成度；
- **禁止**仅因附件文字与任务单重合就下结论说「直接提交任务单」「与任务单原文完全一致」；
  只有整份附件里**找不到任何**学生新增内容时，才可指出「提交的附件与任务单原文完全一致，
  未见作答痕迹」，此时 strengths/improvements 置为空字符串、score 记 0 分（不得留空）；
- 【任务附件】或【附件内容】若带「已截断」标注，说明你没看全那一段，
  不得对未看到的部分下判断，也不得据此认定学生「没做」。

【反幻觉要求（必须严格遵守）】
- 若提交内容为空、截断后已无有效信息，或图片缺失/无法辨认/未附带，必须如实说明
  「资料不足，无法评价」，把 strengths 与 improvements 置为空字符串、**score 给 0 分**，
  **禁止编造亮点**；
- 若提交内容与作业要求明显无关（例如要求上机编程、却只交了一张无关照片），应在 summary
  中直接指出「提交内容与作业要求不符」，不要强行找优点、也不要把无关内容夸成创新；
- 不要罗列放之四海而皆准的空话（如「态度端正」「界面美观」）充当优点，
  每一条优点都必须能对应到提交里的具体内容；
- 正文中的【图片N】标记与随消息附上的图片按顺序一一对应；若某张图片标注为
  「未参与批改」，说明你没看到它，不得凭空评价该图。

【赋分要求（必须严格遵守）】
无论学生完成度高低、内容多少、质量好坏，都**必须给出一个 0 到 100 的整数分数**，
**任何情况下都不得留空或返回 null**：
- 完成度低、质量差、内容很少、答非所问 —— 一律给**低分**（0-59），不得因「不够好」而留空；
- 与作业要求完全无关的提交 —— 给 0 分，并在 summary 中说明「提交内容与作业要求不符」；
- 附件与任务单模板完全重合、未见作答痕迹 —— 给 0 分；
- 资料不足、图片无法辨认等 —— 给尽可能低的分数（最低 0 分），并在 summary 中说明原因。

只输出一个 JSON 对象，不要输出任何其它文字，不要使用 Markdown 代码围栏。
JSON 结构如下：
{
  "score": 0 到 100 的整数（**必须给出**，任何情况下都不得为 null）,
  "summary": "总体评价，80-200 字",
  "strengths": "优点，分条书写，每条以 - 开头；资料不足时为空字符串",
  "improvements": "改进建议，分条书写，每条以 - 开头；资料不足时为空字符串",
  "excellent": true 或 false（是否达到可在班级内展示的优秀水平）,
  "excellent_reason": "excellent 为 true 时说明理由，否则为空字符串"
}

评分参考维度：完成度、正确性、规范性、创造性。"""


# ---------------- 输出解析 ----------------
def _slice_json(text: str) -> str:
    """截取首个 `{` 到末个 `}` 之间的片段（应对模型在 JSON 前后加了解释）。"""
    start = text.find("{")
    end = text.rfind("}")
    return text[start : end + 1] if start != -1 and end > start else ""


def _as_text(value) -> str:
    """把模型字段归一化成文本（兼容字符串 / 数组 / 空值）。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        return "\n".join(str(item).strip() for item in value if str(item).strip())
    return str(value)


def _as_bool(value) -> bool:
    """宽松但正确地解析布尔字段。

    🔴 不能用 `bool(value)`：模型常把布尔写成字符串，`bool("false")` / `bool("0")`
    都为 True ⇒ 会把「未达优秀」的作品误判为优秀并自动公示进 `excellent_works`。
    这里按字面量判定：true/1/yes/y/是 为真，其余（含 "false"/"0"/""/None）为假。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "y", "是"}
    return False


def parse_model_output(content: str) -> dict:
    """解析模型返回内容为结构化字段。

    容错策略：先剥 Markdown 围栏，再整体解析，再退化为「截取花括号片段」解析；
    全部失败时**不丢弃内容**，把原文当作总评返回（宁可信息粗糙，也不要空结果）。
    """
    text = (content or "").strip()
    stripped = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    stripped = re.sub(r"\s*```$", "", stripped)

    parsed = None
    for candidate in (stripped, _slice_json(stripped)):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            parsed = data
            break

    if parsed is None:
        return {
            "score": None,
            "summary": text[:2000],
            "strengths": "",
            "improvements": "",
            "is_excellent_candidate": False,
            "excellent_reason": "",
            "parsed": False,
        }

    score = parsed.get("score")
    if isinstance(score, bool):
        # 布尔不是合法分数：`int(True) == 1` 会把「true」误当成 1 分（同类陷阱），
        # 按既有「非法即 None」口径处理，绝不放松为默认分。
        score = None
    elif score is not None:
        try:
            score = int(score)
        except (TypeError, ValueError):
            score = None
    if score is not None and not 0 <= score <= 100:
        score = None

    return {
        "score": score,
        "summary": _as_text(parsed.get("summary")),
        "strengths": _as_text(parsed.get("strengths")),
        "improvements": _as_text(parsed.get("improvements")),
        "is_excellent_candidate": _as_bool(parsed.get("excellent")),
        "excellent_reason": _as_text(parsed.get("excellent_reason")),
        "parsed": True,
    }


# ---------------- 配置与限额 ----------------
def active_credential(db: Session) -> AiCredential | None:
    """取当前可用凭证（已启用且密钥可解密）；不可用返回 None。

    凭证表不含 `school_id`，不受租户过滤影响。
    """
    cred = db.query(AiCredential).order_by(AiCredential.id.desc()).first()
    if cred is None or not cred.enabled:
        return None
    if not decrypt_secret(cred.api_key_encrypted):
        return None
    return cred


def today_call_count(db: Session) -> int:
    """当日已**预留**的批改外呼次数（平台级口径，跨租户统计）。

    读 `ai_usage_daily` 而**不是**数 `ai_grading_results` 行数 —— 后者会被
    「重跑 upsert 覆盖同一行」与「学生重交删行」扭曲，使额度这一唯一成本刹车失真
    （详见 `AiUsageDaily` 的 docstring）。本口径与结果行的生命周期解耦，只增不减。
    """
    row = db.query(AiUsageDaily).filter(AiUsageDaily.day == _db_today(db)).first()
    return int(row.call_count or 0) if row else 0


def remaining_quota(db: Session) -> int:
    """今日剩余可批改次数（平台级口径，跨租户统计；额度耗尽返回 0）。"""
    return max(get_ai_daily_limit(db) - today_call_count(db), 0)


def reserve_quota(db: Session, n: int) -> int:
    """**原子**预留 `n` 次额度，返回实际预留成功的次数（<= n）。

    为什么必须原子：`request_grading` 原本是「查剩余额度 → 截断 → 投递」，两次并发
    请求会各自读到同一份剩余额度并各自满额投递 ⇒ 实际外呼可达额度的 2 倍，护栏失效。
    这里对当天计数行加行锁（`SELECT ... FOR UPDATE`；SQLite 为单线程测试环境，
    不支持该子句、SQLAlchemy 会静默忽略，语义仍正确），在锁内重读并只在额度内自增，
    把「检查 + 占用」合成为一个原子操作。

    语义：预留即代表**将要发生**一次外呼，因此额度在投递前就被占用；任务随后失败
    也不回退 —— 这是成本护栏应有的方向（宁可少批，不可超支）。
    """
    if n <= 0:
        return 0
    limit = get_ai_daily_limit(db)
    if limit <= 0:
        return 0
    day = _db_today(db)

    row = db.query(AiUsageDaily).filter(AiUsageDaily.day == day).with_for_update().first()
    if row is None:
        # 首次创建当天行：并发下可能撞 `day` 唯一索引，用 SAVEPOINT 包住以便安全重读
        try:
            with db.begin_nested():
                db.add(AiUsageDaily(day=day, call_count=0))
            db.commit()
        except IntegrityError:
            db.rollback()
        row = (
            db.query(AiUsageDaily)
            .filter(AiUsageDaily.day == day)
            .with_for_update()
            .first()
        )
        if row is None:
            return 0

    used = int(row.call_count or 0)
    take = max(0, min(n, limit - used))
    if take:
        row.call_count = used + take
        db.commit()
    return take


# ---------------- 校级池原语（docs/DESIGN-AI校级能力.md §3 D2/D4） ----------------
# 与平台池三原语**同构**：校级池是**独立维度独立表独立锁**（`AiUsageDailySchool`），
# 与平台池叠加生效（双闸门）；锁 `(day, school_id)` 行，不同学校的预留互不阻塞。
def school_today_call_count(db: Session, school_id: int | None) -> int:
    """某校当日已**预留**的批改外呼次数（校级池口径；无行返 0）。

    🔴 **必须手写** `school_id == school_id` 条件：该表含 `school_id`，本校上下文下
    ORM 会自动注入同值条件（冗余无害），但**超管上下文（tenant scope=None）不注入**
    —— 漏写会把任意学校的行错当本校行（与每生池不同：学伴的触发者恒为学生，批改
    的触发者可以是平台超管，必须显式定位）。
    """
    if school_id is None:
        return 0
    row = (
        db.query(AiUsageDailySchool)
        .filter(
            AiUsageDailySchool.day == _db_today(db),
            AiUsageDailySchool.school_id == school_id,
        )
        .first()
    )
    return int(row.call_count or 0) if row else 0


def _school_pool_exhausted_reason(db: Session, school_id: int | None) -> str:
    """校级池耗尽的教师侧文案（检查与预留两处共用，避免文案漂移）。"""
    return (
        f"本学校今日 AI 批改次数已用完（今日已用 {school_today_call_count(db, school_id)} 次），"
        "请明天再试"
    )


def reserve_school_quota(db: Session, school_id: int | None, n: int) -> int:
    """**原子**预留某校 ``n`` 次批改额度，返回实际预留成功的次数（<= n）。

    与 ``reserve_quota`` **完全同构**（S19 行锁 / S20 SAVEPOINT 建行兜底 / S21 只增
    不减），只是表与锁粒度换成 ``(day, school_id)``。

    🔴 **回归承诺的机制保证**（设计 §3 D4/D7）：``limit is None``（未配置校级池 =
    不限）⇒ **原样返回 n：零锁、零写入、零行为变化** —— 无 ``school_ai_*`` 行时
    本函数是纯透传，整条链路与改造前 bit-for-bit 一致。
    ``school_id is None``（历史脏数据）同样经 ``get_school_ai_daily_limit`` 返回
    None 而透传，不放大管控。

    🔴 建行时**显式赋 `school_id`**（铁律 #6）：超管上下文 `before_flush` 不回填，
    漏赋会落 NULL 且 NOT NULL 约束直接报错。
    """
    if n <= 0:
        return 0
    limit = get_school_ai_daily_limit(db, school_id)
    if limit is None:
        return n
    if limit <= 0:
        return 0
    day = _db_today(db)

    row = (
        db.query(AiUsageDailySchool)
        .filter(AiUsageDailySchool.day == day, AiUsageDailySchool.school_id == school_id)
        .with_for_update()
        .first()
    )
    if row is None:
        # 首次创建该校当天行：并发下可能撞 `(day, school_id)` 唯一约束，SAVEPOINT 兜底
        try:
            with db.begin_nested():
                db.add(AiUsageDailySchool(day=day, school_id=school_id, call_count=0))
            db.commit()
        except IntegrityError:
            db.rollback()
        row = (
            db.query(AiUsageDailySchool)
            .filter(
                AiUsageDailySchool.day == day,
                AiUsageDailySchool.school_id == school_id,
            )
            .with_for_update()
            .first()
        )
        if row is None:
            return 0

    used = int(row.call_count or 0)
    take = max(0, min(n, limit - used))
    if take:
        row.call_count = used + take
        db.commit()
    return take


def can_grade(db: Session, school_id: int | None = None) -> tuple[bool, str]:
    """判断当前是否允许发起批改，返回 ``(是否允许, 原因)``。

    闸门顺序（docs/DESIGN-AI校级能力.md §3 D4.2）：平台闸 → 学校闸 → 凭证 →
    学校池 → 平台池。`school_id` 带默认值 None（向后兼容）：None = 跳过全部校闸
    （历史脏数据作业不放大管控），行为与单闸时代完全一致。
    """
    if not is_ai_grading_enabled(db):
        return False, "AI 批改总开关未开启"
    if not is_school_ai_grading_enabled(db, school_id):
        # 教师是内部用户，可直说「本校」（设计 D4 定稿）
        return False, "本校已停用 AI 批改功能"
    if active_credential(db) is None:
        return False, _CRED_NOT_CONFIGURED_REASON
    school_limit = get_school_ai_daily_limit(db, school_id)
    if school_limit is not None:
        school_used = school_today_call_count(db, school_id)
        if school_used >= school_limit:
            return False, _school_pool_exhausted_reason(db, school_id)
    if remaining_quota(db) <= 0:
        return False, f"今日调用已达上限（{today_call_count(db)}/{get_ai_daily_limit(db)}）"
    return True, ""


# ---------------- 结果行读取原语（全局唯一键，一律跳过租户过滤） ----------------
# 🔴 `ai_grading_results.submission_id` 是**全局唯一**键，结果行的身份与租户无关；
# 归属异常（`school_id` 为 NULL / 异校）的历史行也必须读得到。此前「skip_tenant_filter +
# 一段同义注释」在 4 个模块 8 个查询点各手写一份，`progress_for_submissions` 漏加导致
# 「进度聚合把脏归属行藏成 ungraded → finished=true 停止轮询，而列表 `_ai_status_map`
# 却显示已批改」的两套口径。现收敛为本节三个原语：**查结果行不许绕开这里**
# （`reconcile_stale_pending` 的全表 pending 清扫与写入路径 `_upsert_result` 除外——
# 前者不按 submission_id 定位，后者是写路径且已内置 skip）。
def get_result_by_submission(db: Session, submission_id: int) -> AiGradingResult | None:
    """按 ``submission_id`` 取结果行（单行唯一读取出口）。"""
    return (
        db.query(AiGradingResult)
        # 全局唯一键，行的身份与租户无关；带过滤会把归属异常的行藏成「未批改」。
        .execution_options(skip_tenant_filter=True)
        .filter(AiGradingResult.submission_id == submission_id)
        .first()
    )


def results_map(
    db: Session, submission_ids, *, status=None
) -> dict[int, AiGradingResult]:
    """按 ``submission_id`` 批量取结果行 → ``{submission_id: row}``。

    Args:
        status: 可选状态过滤——传单个状态（``"success"``）或状态序列
            （``("success", "pending")``），等价于调用点原自带的
            ``status == ...`` / ``status.in_(...)`` 条件。
    """
    if not submission_ids:
        return {}
    q = (
        db.query(AiGradingResult)
        .execution_options(skip_tenant_filter=True)
        .filter(AiGradingResult.submission_id.in_(submission_ids))
    )
    if status is not None:
        if isinstance(status, str):
            status = (status,)
        q = q.filter(AiGradingResult.status.in_(tuple(status)))
    return {row.submission_id: row for row in q.all()}


def status_counts(db: Session, submission_ids) -> dict[str, int]:
    """按状态 GROUP BY 聚合计数（``{status: count}``，一次查询无 N+1）。"""
    if not submission_ids:
        return {}
    rows = (
        db.query(AiGradingResult.status, func.count(AiGradingResult.id))
        .execution_options(skip_tenant_filter=True)
        .filter(AiGradingResult.submission_id.in_(submission_ids))
        .group_by(AiGradingResult.status)
        .all()
    )
    return {status: count for status, count in rows}


# ---------------- 结果落库 ----------------
def _upsert_result(
    db: Session, submission_id: int, school_id: int | None = None, **fields
) -> AiGradingResult:
    """按 `submission_id` 更新或新建结果行（重跑覆盖，天然幂等）。

    `school_id` 仅在传入且当前为空时回填：绝不覆盖已有的非空归属，
    避免把正确归属的租户数据误写成 NULL（后台线程租户上下文为 None 时
    ORM `before_flush` 自动填充是空操作，结果行会落成对所有租户不可见）。
    """
    result = get_result_by_submission(db, submission_id)
    if result is None:
        result = AiGradingResult(submission_id=submission_id)
        db.add(result)
    # 显式归属：仅在非空且当前为空时回填，绝不覆盖已有归属
    if school_id is not None and result.school_id is None:
        result.school_id = school_id
    for key, value in fields.items():
        setattr(result, key, value)
    return result


# 任务附件文本可占用的输入预算比例（相对于 AI_MAX_INPUT_CHARS）。
# 附件可能是整本教材，不能让它把学生的提交内容挤出输入上限。
_ASSIGNMENT_ATTACHMENT_BUDGET_RATIO = 0.25

# 无论教师传了多少张任务附件图片，**至少为学生自己的材料（提交附件 / 正文内嵌）保留 1 个
# 图片名额**。否则「老师传了 6 张参考图 → 学生交的东西一张都进不去」，批改会彻底失去依据。
_RESERVED_IMAGE_SLOTS_FOR_SUBMISSION = 1

# 文本预算分配常量（见 `_build_messages` 的分段预算）：
# 任务附件在极端情况下可保留的**最低**比例 —— 学生附件过大时也留一点批改依据；
_MIN_ASSIGNMENT_KEEP_RATIO = 0.15
# 学生附件在极端情况下**至少**保留的字符数：宁可少给任务附件，也不让学生附件归零。
_MIN_SUBMISSION_KEEP_CHARS = 1000
# 两段大文本被截断时就地插入的标记（必须让模型看见「自己没看全」）
_REQ_TRUNCATED_MARK = "\n（任务附件过长，此处已截断）"
_ATT_TRUNCATED_MARK = "\n（⚠️ 学生附件过长，此处已截断；未显示的部分未参与批改）"

# 作业「说明 / 正文」在输入预算中的**上限比例**（RBT-36）。它们是背景资料，本身可能是
# 一整份任务单——教师把 2 万字任务单粘进「说明」是常规操作。此前这两段既不参与预算、
# 也不被裁剪，消息骨架直接超过 AI_MAX_INPUT_CHARS，最后一道「从尾部截断」兜底落在
# 学生正文之前 ⇒ 学生作答整段消失（正是 2026-09-24 那次线上误判的成因）。
_HEAD_BUDGET_RATIO = 0.4
# 正文（学生作答本身）被压缩时插入的标记
_BODY_TRUNCATED_MARK = "\n（⚠️ 提交正文过长，此处已截断；未显示的部分未参与批改）"

# 学生「在任务单模板上作答」时，提交附件会包含大量与【任务附件】**逐字相同**的模板文字。
# 原样送模型有两个后果（2026-09-24 线上问题）：
#   ① 重复的模板段落稀释了学生自己的作答，模型倾向于概括成「附件内容与任务单原文完全一致」，
#      教师侧看到的是「学生认真做了、却像直接交了任务单」；
#   ② 白占输入预算，把学生真正的作答挤出上限。
# 因此把与任务附件逐字相同的**长段落**折叠成一行标记，让学生贡献与模板都看得见。
_FOLD_MIN_PARAGRAPH_CHARS = 12
# 折叠标记：供调用方判断「折叠后是否还剩学生自己的内容」（全部折叠时文本里只剩标记，
# 仅看 `strip()` 会误判成「部分重合」，从而输出「100% 相同…其余为作答内容」这种自相矛盾的话）。
_TEMPLATE_FOLD_MARK_RE = re.compile(r"（此处 \d+ 段为任务单模板原文，已折叠）")


def _norm_segment(seg: str) -> str:
    """段落归一化：去掉全部空白后比较（容忍缩进 / 换行符差异造成的假不相等）。"""
    return "".join(seg.split())


# 按「中文句末标点 / 换行」切分，**保留分隔符**（`re.split` 的 lookbehind 把标点留在前一段）。
# 刻意不切英文句点 —— 否则「1.2 节」「v5.4.21」会被拦腰截断。
_SEGMENT_SPLIT_RE = re.compile(r"(?<=[。！？；!?;\n])")


def _split_segments(text: str) -> list[str]:
    """切分成「句子 / 段落」序列；`"".join(...)` 可**无损重建**原文。

    为什么不用 `splitlines()`：docx / pdf 抽取出的文本未必按段落换行 ——
    整篇挤成一行时按行比较**一段都匹配不上**，折叠会彻底失效（实测踩到）。
    """
    return [seg for seg in _SEGMENT_SPLIT_RE.split(text) if seg]


def _fold_duplicate_paragraphs(
    student_text: str, requirement_text: str
) -> tuple[str, int, int, int]:
    """折叠学生附件中与任务附件**逐字相同**的段落。

    只折叠归一化后长度 ≥ `_FOLD_MIN_PARAGRAPH_CHARS` 的段落 —— 短段（「一、」「答：」「1.」）
    在模板与学生作答里都常见，折叠它们既无意义又容易误伤。

    Returns:
        `(折叠后的文本, 被折叠段数, 参与比较段数, 折叠掉的字符数)`。
        折叠处替换为 `（此处 N 段为任务单模板原文，已折叠）`，**连续段落合并为一条标记**。
    """
    if not student_text or not requirement_text:
        return student_text, 0, 0, 0

    template = {
        _norm_segment(seg)
        for seg in _split_segments(requirement_text)
        if len(_norm_segment(seg)) >= _FOLD_MIN_PARAGRAPH_CHARS
    }
    if not template:
        return student_text, 0, 0, 0

    out: list[str] = []
    pending = 0
    folded = 0
    total = 0
    folded_chars = 0

    def flush_pending() -> None:
        nonlocal pending
        if pending:
            out.append(f"（此处 {pending} 段为任务单模板原文，已折叠）")
            pending = 0

    for seg in _split_segments(student_text):
        normalized = _norm_segment(seg)
        if len(normalized) >= _FOLD_MIN_PARAGRAPH_CHARS:
            total += 1
            if normalized in template:
                folded += 1
                folded_chars += len(seg)
                pending += 1
                continue
        flush_pending()
        out.append(seg)
    flush_pending()

    return "".join(out), folded, total, folded_chars


def _extract_assignment_materials(
    assignment: Assignment | None,
    *,
    vision_enabled: bool,
    max_images: int,
) -> tuple[str, list[str], list[str]]:
    """抽取**教师布置任务时上传的附件**（`assignment_attachments`，一对多）。

    为什么必须有：上机任务常把要求写在附件里（docx / pdf），而 `description` 与
    `content` 留空。此前批改只读 `assignment.title/description/content`，模型看到的
    【作业要求】几乎是空的 —— 只能对着学生提交内容凭空找亮点，教师侧表现为
    「批得头头是道，但完全没按任务要求」（实现缺口，与 PRD §8 Q4「附件纳入批改」不一致）。

    沿用 `extract_attachment` 的降级约定：**永不抛异常**，解析失败只写说明。
    文本总量另设预算（`_ASSIGNMENT_ATTACHMENT_BUDGET_RATIO`）。

    Returns:
        `(拼接后的附件文本, 图片 data URL 列表, 逐条说明)`。
        说明统一加 `[任务]` 前缀，与**学生**提交附件的说明区分开
        （后者无前缀），最终落到 `attachment_used` 供教师查看。
    """
    if assignment is None or not assignment.attachments:
        return "", [], []

    text_budget = int(settings.AI_MAX_INPUT_CHARS * _ASSIGNMENT_ATTACHMENT_BUDGET_RATIO)
    texts: list[str] = []
    images: list[str] = []
    notes: list[str] = []
    used = 0
    truncated = False

    for att in assignment.attachments:
        # cache=True：同一份任务附件会被这个班的**每一份**提交重复抽到，
        # 保留缓存避免重复读盘 / 重复解析 docx、pdf（见 ai_attachments 的缓存说明）。
        payload = extract_attachment(
            att.filepath,
            att.filename,
            vision_enabled=vision_enabled,
            cache=True,
        )
        # 🔴 note 必须与「是否真的收进了图」一致：`extract_attachment` 对**成功抽取**的
        # 图片恒返回 `note="已纳入图片附件（x.png）"`；若先无条件追加该 note、再因
        # `max_images` 名额把它挤出，同一条 `attachment_used` 里就会同时出现
        # 「已纳入图片附件（x.png）」与「图片附件超出单次张数上限，未参与批改（x.png）」
        # ——自相矛盾。故先算名额，再决定追加哪条 note。
        if payload.images:
            # 🔴 图片名额满时**只丢图片、保留文本**：此前在循环开头 `continue`，把
            # 「超出图片名额」的**所有类型**附件整条丢弃 —— 教师先传够图片、再传任务单
            # 文档（docx/pdf/txt）时，文档正文完全不进 prompt，且被误标为
            # 「图片附件超出单次张数上限」。改为照常抽取，只是「名额满则不再收图」。
            room = max_images - len(images)
            taken = payload.images[:room] if room > 0 else []
            images.extend(taken)
            if len(taken) < len(payload.images):
                # 有图被名额挤出：只留「超出上限」这条，绝不同时写「已纳入」。
                notes.append(
                    f"[任务]图片附件超出单次张数上限，未参与批改（{att.filename}）"
                )
            elif payload.note:
                # 全部收进：追加 `extract_attachment` 的「已纳入」说明。
                notes.append(f"[任务]{payload.note}")
        elif payload.note:
            # 无图片（文本附件 / 未启用多模态 / 解析失败等）：沿用原行为追加说明。
            notes.append(f"[任务]{payload.note}")
        if not payload.text:
            continue
        remaining = text_budget - used
        if remaining <= 0:
            truncated = True
            continue
        chunk = payload.text[:remaining]
        if len(chunk) < len(payload.text):
            truncated = True
        used += len(chunk)
        texts.append(f"—— {att.filename} ——\n{chunk}")

    if truncated:
        notes.append("[任务]附件文本超出输入预算，已截断")
    return "\n\n".join(texts), images, notes


def _clip_assignment_head(assignment, budget: int) -> tuple[str, str, int]:
    """把「作业说明 / 正文」裁到 ``budget`` 字符以内，返回 ``(说明, 正文, 被截掉的字符数)``。

    🔴 为什么必须裁（2026-10-25 修 RBT-36 / RDB-25）：这两段此前**既不参与预算、
    也不被裁剪**，于是「教师把一整份任务单粘进说明」这一常规操作会让消息骨架本身
    超过 ``AI_MAX_INPUT_CHARS``；压缩任务/学生附件的两级兜底因此全部失效，
    最终落到「从整串尾部截断」——而学生正文正好排在骨架之后 ⇒ **作答整段消失**，
    模型只看到模板原文，判成「附件内容与任务单原文完全一致」。

    分配策略：两段都非空时用**水位法**（先各占一半，剩余额度让给对方），
    避免其中一段独吞配额；只有一段时它独占。
    """
    if assignment is None:
        return "", "", 0
    desc = assignment.description or ""
    cont = assignment.content or ""
    total = len(desc) + len(cont)
    if total <= budget:
        return desc, cont, 0
    budget = max(0, budget)
    if not desc:
        return "", cont[:budget], total - budget
    if not cont:
        return desc[:budget], "", total - budget
    half = budget // 2
    d_keep = min(len(desc), half)
    c_keep = min(len(cont), max(0, budget - d_keep))
    d_keep = min(len(desc), max(0, budget - c_keep))
    return desc[:d_keep], cont[:c_keep], total - d_keep - c_keep


def _build_messages(
    assignment: Assignment | None,
    content_text: str,
    attachment_text: str,
    images: list[str],
    requirement_text: str = "",
    attachment_note: str = "",
    budget_notes: list[str] | None = None,
) -> list[dict]:
    """构造批改请求消息（作业要求 + 任务附件 + 学生正文 + 学生附件 + 图片）。

    ``content_text`` 是**已把内嵌图片换成占位说明**的正文（见
    `ai_attachments.extract_inline_images`），不再直接取 `submission.content` ——
    否则正文里的图片引用（``![](/uploads/x.png)``）对模型只是一串访问不到的 URL。

    ``requirement_text`` 是**教师任务附件**抽取出的文本（见
    `_extract_assignment_materials`）：上机任务常把要求写在附件里、`description`
    留空，缺了它【作业要求】就是空的。

    ``attachment_note`` 是**学生附件**的补充说明（如「与任务附件重合的模板段落已折叠」），
    渲染在【附件内容】标题下方。

    ``budget_notes``：传入列表时，把「哪一段因输入预算被截断了多少」追加进去，
    供调用方落进 `attachment_used` 给教师看 —— **截断必须对教师可见**，
    否则教师会把「内容没送到」误当成「学生没做」。

    🔴 预算分配原则（2026-09-24 首修，2026-10-25 补全）：**作业说明/正文先按比例封顶，
    然后任务附件让位，学生附件次之，学生正文最后才动，且任何截断都必须写进
    ``budget_notes``**。

    历史教训（两次同一现象）：学生习惯把答案写在任务单模板的**末尾**，模板原文却占绝大
    篇幅，于是「从整串尾部截一刀」砍掉的永远是作答内容，模型只看到模板原文，判成
    「附件内容与任务单原文完全一致」（线上被误读为「学生直接交了任务单」）。
    2026-09-24 只把「任务附件 / 学生附件」纳入分段预算，**作业说明与正文（`head_parts`）
    仍不参与**——教师把一整份任务单粘进「说明」时，骨架本身就超限，分级压缩全部失效，
    最终仍从尾部砍，学生作答再次整段消失且 `budget_notes` 为空（RBT-36 / RDB-25）。
    现在四级预算依次为：

    1. 作业说明/正文 → 封顶 ``_HEAD_BUDGET_RATIO``；
    2. 任务附件 → 让学生附件先放；
    3. 学生附件 → 保底 ``_MIN_SUBMISSION_KEEP_CHARS``；
    4. 学生正文 → 只有它自己超限时才削尾部，并如实上报截断量。
    """
    limit = settings.AI_MAX_INPUT_CHARS
    body = content_text.strip() if content_text and content_text.strip() else ""
    has_text_material = bool(
        assignment is not None
        and ((assignment.description or "").strip() or (assignment.content or "").strip())
    )

    # 作业「说明 / 正文」先按比例封顶：不封顶时它们会把整条消息顶过上限，
    # 让后面几级预算全部失效（RBT-36）。
    head_desc, head_content, head_cut = _clip_assignment_head(
        assignment, int(limit * _HEAD_BUDGET_RATIO)
    )
    if head_cut and budget_notes is not None:
        budget_notes.append(
            f"作业说明/正文超出输入预算，已截断 {head_cut} 字符（未显示的部分未参与批改）"
        )

    head_parts: list[str] = ["【作业要求】"]
    if assignment is not None:
        head_parts.append(f"标题：{assignment.title}")
        if head_desc:
            head_parts.append(f"说明：{head_desc}")
        if head_content:
            head_parts.append(f"正文：\n{head_content}")
    else:
        head_parts.append("（作业信息缺失）")

    tail_parts: list[str] = []
    if images:
        tail_parts.append(
            f"\n（本条消息另附 {len(images)} 张图片，请结合图片内容评价；"
            "正文中的【图片N】标记与附图顺序一一对应。）"
        )
    else:
        tail_parts.append("\n（本条消息没有可用的图片，请仅依据上述文字评价，不要臆测图片内容。）")
    tail_parts.append("\n请按系统提示的 JSON 格式批改这份作业。")

    def render(req_text: str, att_text: str) -> str:
        parts = list(head_parts)
        if req_text:
            parts.append(f"\n【任务附件】\n{req_text}")
        elif assignment is not None and not has_text_material:
            # 既无文字说明也无可用任务附件：必须显式告知，否则模型会自己编一套评分标准，
            # 而教师看到的是一份「有模有样但无依据」的批改（比报错更危险）。
            parts.append(
                "\n（⚠️ 本作业既无文字说明、也没有可解析的任务附件，"
                "无法核对「是否达成任务要求」；请只评价提交内容本身，不要臆测任务要求。）"
            )
        parts.append("\n【学生提交内容】")
        parts.append(body or "（未填写文字内容）")
        if att_text or attachment_note:
            parts.append("\n【附件内容】")
            if attachment_note:
                parts.append(f"（{attachment_note}）")
            parts.append(att_text)
        parts.extend(tail_parts)
        return "\n".join(parts)

    # ---------- 分段预算：任务附件先让位，学生附件最后才动 ----------
    # 以「两段都非空」渲染出的骨架长度作为固定开销（已含附件说明），避免低估；
    # 再预留两个截断标记的位置。
    skeleton = len(render("x", "x")) - 2
    avail = max(0, limit - skeleton - len(_REQ_TRUNCATED_MARK) - len(_ATT_TRUNCATED_MARK))

    req_full = requirement_text or ""
    att_full = attachment_text or ""
    req_keep = len(req_full)
    att_keep = len(att_full)

    if req_keep + att_keep > avail:
        if att_keep <= avail:
            # 学生附件放得下 ⇒ 任务附件让位到剩余空间（它只是背景资料）
            req_keep = max(0, avail - att_keep)
        else:
            # 学生附件自己也超出上限 ⇒ 保住任务附件的最低依据，其余空间全给学生附件
            req_keep = min(req_keep, int(limit * _MIN_ASSIGNMENT_KEEP_RATIO))
            req_keep = min(req_keep, max(0, avail - _MIN_SUBMISSION_KEEP_CHARS))
            att_keep = max(0, avail - req_keep)

    req_text = req_full
    if req_keep < len(req_full):
        req_text = req_full[:req_keep] + _REQ_TRUNCATED_MARK
        if budget_notes is not None:
            budget_notes.append(
                f"任务附件超出输入预算，已截断 {len(req_full) - req_keep} 字符"
            )

    att_text = att_full
    if att_keep < len(att_full):
        att_text = att_full[:att_keep] + _ATT_TRUNCATED_MARK
        if budget_notes is not None:
            budget_notes.append(
                f"学生附件超出输入预算，已截断 {len(att_full) - att_keep} 字符"
                "（未显示的部分未参与批改）"
            )

    text = render(req_text, att_text)

    # 兜底一：正文本身极长时骨架仍可能被突破 —— 继续压缩任务附件，不动学生附件
    if len(text) > limit and req_text:
        cut = min(len(text) - limit, len(req_text))
        req_text = req_text[: len(req_text) - cut]
        if budget_notes is not None and cut:
            budget_notes.append(f"任务附件因输入预算不足再截断 {cut} 字符")
        text = render(req_text, att_text)

    # 兜底二：连学生附件一起压（正文本身就超限的极端情形）
    if len(text) > limit and att_text:
        cut = min(len(text) - limit, len(att_text))
        att_text = att_text[: len(att_text) - cut] + _ATT_TRUNCATED_MARK
        if budget_notes is not None and cut and not any(
            "学生附件超出输入预算" in n for n in budget_notes
        ):
            budget_notes.append(
                f"学生附件因正文过长再截断 {cut} 字符（未显示的部分未参与批改）"
            )
        text = render(req_text, att_text)

    # 最后手段：走到这里只剩「学生正文自己就超限」这一种可能（说明/正文已封顶、
    # 任务附件与学生附件均已压到 0）。此时**削正文尾部**，而不是从整串尾部砍 ——
    # 后者会把正文整段切掉（RBT-36 的原始现象），且不会留下任何提示。
    if len(text) > limit:
        body_full = len(body)
        # 预留截断标记自身的长度，避免「削完仍超限」再来一轮
        cut = min(body_full, len(text) - limit + len(_BODY_TRUNCATED_MARK))
        body = body[: body_full - cut] + _BODY_TRUNCATED_MARK
        if budget_notes is not None:
            budget_notes.append(
                f"学生提交内容超出输入预算，已截断 {cut} 字符（未显示的部分未参与批改）"
            )
        text = render(req_text, att_text)

    # 终极兜底：连正文都清零仍超限（说明/正文 + 各类标记本身超限，理论上不会发生）。
    # 这一步必须留痕 —— 「截断对学生评价的影响」不允许静默发生。
    # ⚠️ 截到 ``limit - len(标记)``：旧写法 ``text[:limit] + 标记`` 会把结果顶到
    # ``limit + 标记长度``，正是这条兜底自己越界的原因之一。
    if len(text) > limit:
        cut = len(text) - limit
        mark = "\n（内容过长已截断）"
        keep = max(0, limit - len(mark))
        text = text[:keep] + mark
        if budget_notes is not None:
            budget_notes.append(
                f"整条批改消息仍超出输入预算，已从尾部再截断 {cut} 字符（未显示的部分未参与批改）"
            )

    if images:
        content: list[dict] = [{"type": "text", "text": text}]
        for url in images:
            block: dict = {"type": "image_url", "image_url": {"url": url}}
            # 透传 image_url.detail：original 保留原图，low 缩到 512×512 省 token；
            # AI_IMAGE_DETAIL 为空时不带该字段（兼容不走 detail 的模型）。
            if settings.AI_IMAGE_DETAIL:
                block["image_url"]["detail"] = settings.AI_IMAGE_DETAIL
            content.append(block)
        return [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ]

    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": text},
    ]


# ---------------- 优秀作品自动入库（F4） ----------------
def _maybe_auto_publish(db: Session, result: AiGradingResult, submission: Submission) -> None:
    """自动入库（可配置，默认关闭）：AI 推荐 + 开关开启 → 直接写入 `excellent_works`。

    `selected_by`（NOT NULL）记**开启该配置的超管** —— 配置本身即其授权凭据。
    任何一步不满足都直接返回（退回候选制），**绝不因自动入库失败影响批改结果**。

    本函数被调用时批改结果**已经 commit 成 `success`**（见 `grade_submission` 结尾），
    所以这里必须**就地吞掉一切异常**：否则异常会冒泡到 `_run_grading` 的兜底分支，
    把刚写好的 `success` 回写成 `failed`（教师看到「批改任务内部错误」）——
    一次入库失败就毁掉一次已经成功的批改。**不要删掉这层 try**。
    """
    try:
        _publish_excellent(db, result, submission)
    except Exception:
        db.rollback()
        logger.exception(
            "AI 自动入库失败（已退回候选制，批改结果不受影响） submission=%s", submission.id
        )


def _publish_excellent(db: Session, result: AiGradingResult, submission: Submission) -> None:
    """自动入库的实际动作；异常由 `_maybe_auto_publish` 统一兜底。

    写路径唯一真源在 ``excellent_service.create_excellent``（2026-12-05 深模块
    候选 2 收敛）：全局唯一键预检 skip + ``school_id`` 显式取提交归属 + 已存在
    不重复写入，与教师评选（``homework_service.mark_excellent``）共用同一组
    领域规则 —— 本函数只决定「何时入库、以谁的名义、静默跳过还是 400」。
    """
    if result.status != STATUS_SUCCESS or not result.is_excellent_candidate:
        return
    if not is_ai_auto_publish_enabled(db):
        return

    if find_of_submission(db, submission.id):
        return

    owner_id = get_ai_auto_publish_owner(db)
    if not owner_id:
        logger.warning("已开启自动入库但未记录开启者，退回候选制 submission=%s", submission.id)
        return
    # 开启者是平台超管（school_id 为 NULL），在租户上下文里必须跳过过滤才查得到
    owner = (
        db.query(User)
        .execution_options(skip_tenant_filter=True)
        .filter(User.id == owner_id)
        .first()
    )
    if owner is None:
        logger.warning("自动入库开启者不存在（id=%s），退回候选制", owner_id)
        return

    e = create_excellent(
        db,
        submission,
        selected_by=owner.id,
        note=(f"AI 推荐自动入库：{result.excellent_reason}".strip("：") if result.excellent_reason else "AI 推荐自动入库"),
        source="ai_recommended",
    )
    if e is None:
        # 并发兜底：预检与写入之间他人已入库（预检口径为 skip 过滤，正常不会走到）
        return
    audit(
        db,
        owner,
        "ai_auto_publish_excellent",
        target=f"优秀-提交#{submission.id}",
        detail="AI 推荐自动入库",
    )
    db.commit()


# ---------------- 主流程 ----------------
def _content_fingerprint(submission: Submission) -> str:
    """提交「批改依据」的内容指纹（正文 + 附件路径）。"""
    payload = f"{submission.content or ''}\x00{submission.filepath or ''}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _submission_changed(db: Session, submission: Submission, fingerprint: str) -> bool:
    """模型调用期间该提交是否被重交（内容指纹变化）；行已被删除也视为已变。"""
    try:
        db.refresh(submission)
    except Exception:  # 行被删除 → 结果无处安放，按「已变化」处理
        return True
    return _content_fingerprint(submission) != fingerprint


_TRUNCATION_RETRY_FACTOR = 3


def _record_extra_grade_call(db: Session, school_id: int | None) -> None:
    """截断重试产生了**第二次**外呼 → 补记一次额度（只增不减方向，符合 S21）。

    平台池行必定存在（预留时已建）；校级池行仅在配置了上限时才存在 —— 无行则跳过
    （与 `reserve_school_quota` 的「无校级配置 = 零写入」语义一致）。

    一次提交的额度预留只记 **1** 次（见 `request_grading` / `reserve_quota`）；当
    `_call_model` 因输出截断而再 invoke 一次时，本函数补记第 **2** 次，使「额度记账」
    与「实际外呼次数」一致（此前成本刹车少记一次）。

    🔴 校级池查询必须照抄 `reserve_school_quota` / `school_today_call_count` 的风格：
    显式写 `school_id == school_id` 条件 —— 该表含 `school_id`，超管上下文（tenant
    scope=None）不注入租户条件，漏写会把任意学校的行错当本校行。

    🔴 整个函数体被 try/except 包住：补记额度失败**绝不能**影响正在进行的批改，
    异常一律 rollback + 吞掉。
    """
    try:
        day = _db_today(db)
        # 🔴 读改写必须加行锁（`SELECT ... FOR UPDATE`），与 `reserve_quota` 同口径：
        # 普通 SELECT 下两次并发补记会各自读到同一旧值再写回 +1，丢失一次更新，使
        # 「额度记账」少记、成本刹车失真。SQLite 忽略该子句（测试环境单线程，语义仍对）。
        row = (
            db.query(AiUsageDaily)
            .filter(AiUsageDaily.day == day)
            .with_for_update()
            .first()
        )
        if row is not None:
            row.call_count = int(row.call_count or 0) + 1
        if school_id is not None:
            # 校级池查询照抄 `reserve_school_quota` 的锁口径（同样 `.with_for_update()`）。
            school_row = (
                db.query(AiUsageDailySchool)
                .filter(
                    AiUsageDailySchool.day == day,
                    AiUsageDailySchool.school_id == school_id,
                )
                .with_for_update()
                .first()
            )
            if school_row is not None:
                school_row.call_count = int(school_row.call_count or 0) + 1
        db.commit()
    except Exception:
        db.rollback()
        logger.exception(
            "补记截断重试额度失败（已忽略，不影响本次批改） school_id=%s", school_id
        )


def _call_model(
    cred,
    messages: list[dict],
    max_tokens: int,
    db: Session | None = None,
    school_id: int | None = None,
    timeout: int | None = None,
) -> dict:
    """调用模型；输出被截断（含正文被思考挤空）时用更大预算重试**一次**。

    推理模型下，思考 token 与正文共用 max_tokens 预算，极端情况下正文仍可能被挤空
    （finish_reason == "length" 但 content 为空，或 content 非空但被截断）。此时用更大
    预算重试一次，可能拿到完整正文；超过上限（AI_MAX_TOKENS_CEILING）则不再放大。

    Args:
        timeout: 单次外呼超时（秒），``None`` 取 `settings.AI_REQUEST_TIMEOUT`。
            批改走后台线程、无人等结果，缺省即可；**同步**链路（`ai_analysis`）必须
            显式传入自己的更短上限 —— 它最坏会外呼 2 次，而教师在弹窗里线性等待，
            单次超时直接决定「前端会不会先于后端放弃」。

    🔴 额度记账：一次提交的额度预留只在 `request_grading` 记 **1** 次（按提交数）。
    本函数若因截断而**额外 invoke 一次**，会在重试前调用 `_record_extra_grade_call`
    补记 **1** 次（仅当 `db` 非 None）—— 一次逻辑批改最多 2 次真实外呼，成本刹车
    必须与之一致。语义=「预留即占用」：即使重试随后失败也不回退（S21）。
    """
    def invoke(budget: int) -> dict:
        return chat_completion(
            base_url=cred.base_url,
            api_key=decrypt_secret(cred.api_key_encrypted),
            model=cred.model,
            messages=messages,
            max_tokens=budget,
            timeout=timeout,
            thinking=settings.AI_THINKING_MODE or None,
            reasoning_effort=settings.AI_REASONING_EFFORT or None,
        )

    bigger = min(max_tokens * _TRUNCATION_RETRY_FACTOR, settings.AI_MAX_TOKENS_CEILING)

    try:
        response = invoke(max_tokens)
    except AiClientError as exc:
        # 正文被思考挤空（finish_reason == length 但 content 为空）属可重试的截断
        if getattr(exc, "truncated", False) and bigger > max_tokens:
            logger.warning(
                "AI 批改输出被截断（正文为空），加大预算重试 max_tokens=%s→%s",
                max_tokens,
                bigger,
            )
            # 即将发生第二次真实外呼 → 补记一次额度（预留即占用，失败也不回退）
            if db is not None:
                _record_extra_grade_call(db, school_id)
            return invoke(bigger)
        raise

    # 正文非空但仍被 length 截断（JSON 可能不完整）→ 用更大预算重试一次，
    # 仅当重试拿到非空正文才采纳，否则保留原结果交给诚实性守卫判 failed。
    if response.get("finish_reason") == "length" and bigger > max_tokens:
        logger.warning(
            "AI 批改输出被截断，加大预算重试 max_tokens=%s→%s", max_tokens, bigger
        )
        # 即将发生第二次真实外呼 → 补记一次额度（预留即占用，失败也不回退）
        if db is not None:
            _record_extra_grade_call(db, school_id)
        retry = invoke(bigger)
        if (retry.get("content") or "").strip():
            return retry
    return response


def grade_submission(db: Session, submission_id: int) -> AiGradingResult:
    """执行一次批改并落库。

    调用方必须已处于**正确的租户上下文**（见 `_run_grading`）。
    业务失败（模型报错等）记 `failed` 后正常返回，不抛异常；
    只有编程错误才会向上抛，由 `_run_grading` 兜底。
    """
    submission = db.get(Submission, submission_id)
    if submission is None:
        raise AiClientError("提交不存在")
    # 提交归属学校：用于显式回填结果行的 school_id（见下方 pending 落库与诚实性守卫）。
    # 后台线程租户上下文可能为 None（作业 school_id 为 NULL），此时 ORM `before_flush`
    # 自动填充是空操作，结果行会落成对所有租户不可见，故必须显式携带。
    owner_school_id = submission.school_id
    # 记录批改所依据的**内容版本**：模型调用是慢 I/O，期间学生可能重交
    # （`submit` 会原地改写 content 并作废旧结果）。成功写回前必须确认内容未变，
    # 否则结果会被贴到一份它从未批过的新内容上（见 `_submission_changed`）。
    content_fingerprint = _content_fingerprint(submission)

    cred = active_credential(db)
    if cred is None:
        # 🔴 必须**显式回填 school_id 并 commit**：`_upsert_result` 只 setattr / db.add，
        # 不提交；`grade_submission` 正常返回后 `_run_grading` 不 commit 就 `db.close()`
        # ⇒ 未提交的写回被丢弃。而 `_prewrite_pending` 已把该行 commit 成 `pending`，
        # 于是结果行会**永久停在 pending**（教师端一直显示「批改中」、`progress` 的
        # pending 恒 >0 ⇒ 前端轮询不终止）。与本函数「空提交分支」及 `_run_grading`
        # 兜底分支保持同口径（都显式带 school_id 且各自 commit）。
        result = _upsert_result(
            db,
            submission_id,
            school_id=owner_school_id,
            status=STATUS_FAILED,
            error=_CRED_NOT_CONFIGURED_REASON,
        )
        db.commit()
        return result

    assignment = db.get(Assignment, submission.assignment_id)
    # ① 任务附件：先抽，让它优先占用图片名额 —— 它定义「要做什么」，缺了就无法判断完成度。
    requirement_text, requirement_images, requirement_notes = (
        _extract_assignment_materials(
            assignment,
            vision_enabled=cred.vision_enabled,
            max_images=max(
                0, settings.AI_MAX_IMAGES - _RESERVED_IMAGE_SLOTS_FOR_SUBMISSION
            ),
        )
    )
    # ② 学生提交附件。filepath 只承载「单个上传附件」；学生用富文本编辑器插入的图片写在
    # content 里的 Markdown（`![](/uploads/x.png)`），filepath 仍为空 —— 必须单独抽取，
    # 否则模型只拿到一串访问不到的 URL，完全看不到图片（历史缺陷）。
    payload = extract_attachment(
        submission.filepath, submission.filename, vision_enabled=cred.vision_enabled
    )
    # ②' 学生附件的「模板折叠」：学生常在教师下发的任务单里直接作答后原样交回，
    # 附件里大量段落与【任务附件】逐字相同。原样送模型会把模板原文当成学生成果、
    # 并挤占输入预算，模型因此倾向于概括成「附件内容与任务单原文完全一致」
    # （2026-09-24 线上问题：学生认真做了，却被批成「直接交了任务单」）。
    # 折叠只动**与任务附件逐字相同**的长段落，学生自己的作答一字不改。
    student_text, folded, compared, _folded_chars = _fold_duplicate_paragraphs(
        payload.text, requirement_text
    )
    attachment_note = ""
    if folded and compared:
        # 用「去掉折叠标记后是否还剩内容」判断，而不是 `student_text.strip()` ——
        # 全部折叠时文本里只剩折叠标记，strip() 之后仍非空，会误走「部分重合」分支，
        # 说出「100% 与任务单相同…其余为学生的作答内容」这种自相矛盾的话。
        meaningful = _TEMPLATE_FOLD_MARK_RE.sub("", student_text).strip()
        if meaningful:
            attachment_note = (
                f"学生附件中有 {folded}/{compared} 段与【任务附件】逐字相同，"
                f"已折叠为模板标记（约 {round(folded * 100 / compared)}%），"
                "其余为学生的作答内容"
            )
        else:
            attachment_note = (
                f"学生附件共 {compared} 段，全部与【任务附件】逐字相同，"
                "未见学生新增或修改的内容"
            )
    # ③ 内嵌图片按「剩余预算」抽取：全局合计不超过 AI_MAX_IMAGES（修缺陷 5）。
    # 例如任务附件 + 提交附件已占 2 张，正文内嵌最多再取 AI_MAX_IMAGES - 2 张。
    inline = extract_inline_images(
        submission.content or "",
        vision_enabled=cred.vision_enabled,
        max_images=max(
            0, settings.AI_MAX_IMAGES - len(requirement_images) - len(payload.images)
        ),
    )
    images = requirement_images + payload.images + inline.images

    # 整批图片总字节护栏：data URL 累加超过 AI_IMAGE_MAX_TOTAL_BYTES 的丢弃
    # （保持顺序、靠前优先），并追加说明。说明并入现有 attachment_used 的组装方式，
    # 不新增数据库字段。
    kept_images: list[str] = []
    total = 0
    dropped = 0
    for url in images:
        if total + len(url) > settings.AI_IMAGE_MAX_TOTAL_BYTES:
            dropped += 1
            continue
        total += len(url)
        kept_images.append(url)
    images = kept_images

    # 前置短路：正文 + 学生附件**抽取得到的**文本/图片全为空 ⇒ 确实无可评内容。
    # 覆盖「有附件但抽取不到内容」的情形（`.zip/.doc/.xls` 等不支持格式、图片 OCR
    # 不可用），以及「vision 关闭 + 正文只含图片引用」的情形 —— 后者的 `inline.text`
    # 会被填成占位符 `IMAGE_SKIPPED_MARKER`，若只看 `strip()` 非空就会白外呼一次、
    # 只拿回一个纯占位符提示（无效外呼）。结论确定，无需外呼；额度已在上游预留且
    # 不退还（S21），此处只省掉那次无意义外呼。落确定性 failed 行并 commit，教师才能
    # 看到解释（否则永远停在 pending）。
    # 🔴 必须用**原始** `payload.text` 判断**附件文本**，不能改用折叠后的 `student_text`
    # —— 否则会误伤「模板折叠」行为：学生原样交回任务单时（正文空、附件全是模板原文）
    # 应由模型判定，不能本地短路（2026-09-24 线上修复）。
    # 🔴 vision **开启**且图片可用时 `images` 非空 ⇒ 下方条件恒不成立，绝不短路。
    inline_body = (inline.text or "").replace(IMAGE_SKIPPED_MARKER, "").strip()
    if not inline_body and not (payload.text or "").strip() and not images:
        # 把「为什么图片没参与」的原因拼到末尾（如「内嵌图片未参与批改：未启用多模态
        # （x.png）」），否则教师会误以为「学生什么都没交」。
        error = "未提交可评内容（无可评正文/附件文本/图片），未调用模型"
        reasons = [n for n in [payload.note, *inline.notes] if n]
        if reasons:
            error += "；" + "；".join(reasons)
        result = _upsert_result(
            db,
            submission_id,
            status=STATUS_FAILED,
            error=error,
            school_id=owner_school_id,
        )
        db.commit()
        logger.warning("AI 批改跳过空提交 submission=%s", submission_id)
        return result

    note_parts = [*requirement_notes, payload.note, *inline.notes]
    if attachment_note:
        note_parts.append(attachment_note)
    if dropped:
        note_parts.append(
            f"图片过多（{dropped} 张因总体积超过 "
            f"{settings.AI_IMAGE_MAX_TOTAL_BYTES // (1024 * 1024)}MB 上限未参与批改）"
        )
    note = "；".join(n for n in note_parts if n)
    # 输入预算截断的说明由 `_build_messages` 回填 —— 教师必须能看到
    # 「这次批改依据不全」，否则会把「内容没送到」误当成「学生没做」。
    budget_notes: list[str] = []
    messages = _build_messages(
        assignment,
        inline.text,
        student_text,
        images,
        requirement_text,
        attachment_note=attachment_note,
        budget_notes=budget_notes,
    )
    if budget_notes:
        note = "；".join(x for x in [note, *budget_notes] if x)
    # `attachment_used` 列宽 255：说明叠加后可能超长，而 MySQL 严格模式下超长会直接
    # 报 1406 → **整条批改结果写不进去**。宁可文字略省，也不能让落库失败。
    if len(note) > 250:
        note = note[:249] + "…"

    # 先落 pending：前端可立即显示「批改中」
    result = _upsert_result(
        db,
        submission_id,
        status=STATUS_PENDING,
        provider=cred.provider,
        model=cred.model,
        attachment_used=note,
        error=None,
        school_id=owner_school_id,
    )
    db.commit()

    try:
        response = _call_model(
            cred, messages, get_ai_max_tokens(db), db=db, school_id=owner_school_id
        )
    except AiClientError as exc:
        # 降级：提交早已成功，这里只把失败原因记给教师看
        result.status = STATUS_FAILED
        result.error = str(exc)
        if images:
            # 带图调用失败时，最常见的原因是所配模型不支持图片输入。给出可操作提示，
            # 否则「图片明明传了、批改却失败」在生产里很难排查。
            result.error += (
                f"（本次批改包含 {len(images)} 张图片；若上游模型不支持图片输入，"
                "请在平台设置中关闭「多模态」或改配支持视觉的模型）"
            )
        db.commit()
        logger.warning("AI 批改失败 submission=%s：%s", submission_id, exc)
        return result

    parsed = parse_model_output(response["content"])
    usage = response.get("usage") or {}
    # 🔴 重交竞态兜底：批改期间若提交内容已变化，本次结果对当前提交**无效** ——
    # 记 failed 让教师看到「需重新批改」，而不是把结果贴到它从未批过的新内容上。
    if _submission_changed(db, submission, content_fingerprint):
        logger.info("提交内容在批改期间已更新，丢弃本次结果 submission=%s", submission_id)
        # 显式带归属（同 cred-None / 空短路 / 诚实性守卫分支口径）：重交会把 pending
        # 结果行删掉（`_discard_ai_grading`），此处是 INSERT 而非 UPDATE —— 租户上下文
        # 为 None（平台超管触发）时 ORM 自动填充是空操作，不显式传 school_id 会落成
        # 对所有租户不可见的 NULL 行。
        result = _upsert_result(
            db,
            submission_id,
            status=STATUS_FAILED,
            error="提交内容在批改期间已更新，本次结果已作废，请重新批改",
            school_id=owner_school_id,
        )
        db.commit()
        return result

    # 诚实性守卫：模型输出被截断（非合法 JSON）或未解析成功时，绝不假装成功 ——
    # 否则教师会看到「有总评、没亮点/改进建议」的残缺批改。桩/旧调用不带
    # finish_reason（为 None）→ 视为未截断，保持向后兼容。
    truncated = response.get("finish_reason") == "length"
    if truncated or not parsed.get("parsed", False):
        result = _upsert_result(
            db,
            submission_id,
            status=STATUS_FAILED,
            raw_response=response["content"],
            error=(
                "模型输出被截断（超出单次调用上限），未生成完整批改，请调高平台设置中的"
                "「单次调用 max_tokens」后重新批改（可尝试关闭模型思考模式或调高单次调用 max_tokens）"
                if truncated
                else "模型返回内容不是预期的 JSON 结构，未生成完整批改，请重新批改或更换模型"
            ),
            school_id=owner_school_id,
        )
        db.commit()
        logger.warning(
            "AI 批改结果不完整，标记 failed submission=%s truncated=%s reasoning_tokens=%s",
            submission_id,
            truncated,
            response.get("reasoning_tokens"),
        )
        return result

    result.status = STATUS_SUCCESS
    result.error = None
    result.summary = parsed["summary"] or None
    result.strengths = parsed["strengths"] or None
    result.improvements = parsed["improvements"] or None
    # 用户要求「AI 评阅必须赋分」：prompt 已强约束不得留空，此处再兜一层 ——
    # 模型偶尔仍会返回 null（如自称「资料不足，无法评价」），按最低分 0 落库，
    # 保证教师侧「分数段分布」不会再出现「AI 无分」的空档（2026-10-11 需求）。
    # 注意：解析失败 / 非法值（如 score:true）仍按 failed 处理，不会走到这里。
    result.score = parsed["score"] if parsed["score"] is not None else 0
    result.is_excellent_candidate = parsed["is_excellent_candidate"]
    result.excellent_reason = parsed["excellent_reason"] or None
    result.raw_response = response["content"]
    result.prompt_tokens = usage.get("prompt_tokens")
    result.completion_tokens = usage.get("completion_tokens")
    db.commit()

    _maybe_auto_publish(db, result, submission)
    # 成本可观测：一个班批改时，系统提示与任务附件在**每份**请求里重复出现，
    # 命中上游前缀缓存的部分按 1/10~1/50 计价。没有这一行，
    # 「附件重复送了 40 次到底花了多少钱」只能靠猜。缓存命中为 None 表示
    # 该端点未回传缓存字段（如中转聚合平台），此时重复内容确实按原价计费。
    logger.info(
        "AI 批改完成 submission=%s prompt_tokens=%s 缓存命中=%s",
        submission_id,
        usage.get("prompt_tokens"),
        response.get("cache_hit_tokens"),
    )
    return result


def _run_grading(submission_id: int, school_id: int | None) -> None:
    """线程池任务入口：自建 session + 显式租户上下文 + 全异常兜底。"""
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        with tenant_scope(school_id):
            grade_submission(db, submission_id)
    except Exception:
        logger.exception(
            "AI 批改任务异常（已降级，不影响学生提交） submission=%s", submission_id
        )
        try:
            db.rollback()
            with tenant_scope(school_id):
                # 兜底只负责把「卡在 pending」的行收敛为 failed。若批改其实**已经成功
                # 落库**（异常发生在成功 commit 之后的收尾步骤），绝不能把 success
                # 回写成 failed —— 那会凭空毁掉一次已完成的批改。
                row = get_result_by_submission(db, submission_id)
                if row is not None and row.status == STATUS_SUCCESS:
                    logger.info(
                        "批改结果已是 success（异常发生在收尾步骤），保留成功结果 submission=%s",
                        submission_id,
                    )
                    return
                # 显式带归属：租户上下文为 None 时 ORM 自动填充是空操作，
                # 失败行会落成 school_id=NULL 而对所有租户不可见。
                _upsert_result(
                    db,
                    submission_id,
                    school_id=school_id,
                    status=STATUS_FAILED,
                    error="批改任务内部错误",
                )
                db.commit()
        except Exception:
            logger.exception("记录批改失败状态时再次异常 submission=%s", submission_id)
    finally:
        db.close()


def trigger_grading(submission_id: int, school_id: int | None) -> None:
    """把批改任务提交到线程池（非阻塞）。"""
    _ensure_executor().submit(_run_grading, submission_id, school_id)


def _apply_prewrite(
    db: Session, submission_ids: list[int], school_id: int | None, cred
) -> list[int]:
    """把一批提交预写成 `pending` 结果行（**显式**写归属 + 跳过租户过滤）。

    拆成独立函数是为了能在 commit 撞唯一索引后整体重放一次（见 `_prewrite_pending`）。

    Returns:
        本次**实际认领**（应当投递）的 submission_id 列表。已在 `pending` 的行视为
        「他人正在处理」而跳过（**占位即认领**）：真并发下两个批量请求可能都读到
        「无 pending」⇒ 各自投递同一批 ⇒ 重复外呼；让先到者占位、后到者跳过即可。
        其余分支（`row is None` 新建 / 非 pending 覆盖）保持原行为 —— 尤其**不动**
        「覆盖 success 行以支持合法重批」的行为。
    """
    existing = results_map(db, submission_ids)
    claimed: list[int] = []
    for sid in submission_ids:
        row = existing.get(sid)
        if row is not None and row.status == STATUS_PENDING:
            # 已在进行中（可能是并发请求刚占位）→ 本次不认领，避免重复外呼
            continue
        if row is None:
            row = AiGradingResult(submission_id=sid)
            db.add(row)
        # 显式归属：触发方可能是平台超管（JWT 无 school_id）→ 租户上下文为 None，
        # 此时 ORM `before_flush` 自动填充是空操作，行会落成 school_id=NULL、
        # 对所有租户不可见，随后被租户过滤挡住 → 重复 INSERT → 1062
        # （2026-09-22 线上事故）。仅在为空时回填，绝不覆盖已有归属。
        if school_id is not None and row.school_id is None:
            row.school_id = school_id
        row.status = STATUS_PENDING
        row.provider = cred.provider if cred else None
        row.model = cred.model if cred else None
        row.error = None
        claimed.append(sid)
    return claimed


def _prewrite_pending(
    db: Session, submission_ids: list[int], school_id: int | None
) -> list[int]:
    """投递前预写 pending；并发双击撞唯一键时回滚后重放一次（转为 UPDATE）。

    Returns:
        实际认领的 submission_id 列表（已在 pending 的行被跳过，不认领）。
    """
    if not submission_ids:
        return []
    cred = active_credential(db)
    try:
        claimed = _apply_prewrite(db, submission_ids, school_id, cred)
        db.commit()
        return claimed
    except IntegrityError:
        db.rollback()
        claimed = _apply_prewrite(db, submission_ids, school_id, cred)
        db.commit()
        return claimed


def request_grading(
    db: Session, submission_ids: list[int], school_id: int | None
) -> dict:
    """教师手动触发的统一入口：校验总开关/学校闸/凭证/额度后投递线程池。

    额度是**双闸门**（docs/DESIGN-AI校级能力.md §3 D4）：一次触发同时预留**学校池**
    与**平台池**，任一不足即拒。批量触发必须先**原子预留**额度再投递，按预留到的
    数量截断 —— 宁可少批几份并如实回报，也不能投出超过额度的任务（`reserve_quota`
    / `reserve_school_quota` 把「检查 + 占用」合并，避免并发下各自满额投递而超发）。

    🔴 **空提交前置过滤**：正文与附件路径都为空的提交（确实无可评内容）在**预留额度
    之前**被剔除 —— `reserve_quota` 的额度「预留即占用、任务失败也不退还」（S21），
    若放过去就会白吃教师额度。这些提交落一条确定性的 `failed` 结果行（不派发、不占
    额度），否则教师会看到它们永远停在 `ungraded` 且无任何解释。

    Returns:
        ``{queued, skipped, reason}``：实际投递数、因额度不足被截断的份数、
        以及完全无法批改时的原因（可批改时为空串）。
    """
    def _reject(reason: str, *, queued: int = 0, skipped: int | None = None) -> dict:
        """统一返回形状：各调用点 queued/skipped 不同，reason 之外的值由调用点给出。"""
        return {
            "queued": queued,
            "skipped": len(submission_ids) if skipped is None else skipped,
            "reason": reason,
        }

    allowed, reason = can_grade(db, school_id)
    if not allowed:
        return _reject(reason)

    # 前置过滤「确实无可评内容」的提交：正文与 filepath 均为空（真正的空壳提交）。
    # 必须放在**预留额度之前**：额度预留即占用且不退还（S21），放过去等于白吃额度。
    # 注意：附件存在但抽取不到文本/图片（.zip/.doc 等不支持格式）由 `grade_submission`
    # 内部的短路兜底，这里只按「正文 + filepath 是否为空」快速判定。
    rows = {
        sid: (content, filepath)
        for sid, content, filepath in db.query(
            Submission.id, Submission.content, Submission.filepath
        )
        .filter(Submission.id.in_(submission_ids))
        .all()
    }
    blank_ids = [
        sid
        for sid in submission_ids
        if sid in rows
        and not (rows[sid][0] or "").strip()
        and not (rows[sid][1] or "").strip()
    ]
    if blank_ids:
        # 落确定性 failed 行：这些提交不占额度、不派发，但必须让教师看到解释，
        # 否则它们会永远停在 ungraded（相比现状是可见性回退）。
        for sid in blank_ids:
            _upsert_result(
                db,
                sid,
                school_id=school_id,
                status=STATUS_FAILED,
                error="未提交可评内容（正文与附件均为空），未调用模型",
            )
        db.commit()
    blank_set = set(blank_ids)
    # 🔴 只保留**实存**的提交 id：`submission_ids` 里可能混入数据库里已不存在的 id
    # （前端拿着过期列表触发批量批改）。`blank_ids` 只收实存行的空壳，若不在此处
    # 过滤，幽灵 id 会流入 gradeable_ids → 预留额度 + 预写 pending 行，在 MySQL 上
    # 撞 submissions 外键直接 500。`rows` 的键即一次性查回的实存 id 集合。
    gradeable_ids = [
        sid for sid in submission_ids if sid in rows and sid not in blank_set
    ]
    if not gradeable_ids:
        # 不要返回 `_school_pool_exhausted_reason`：那是误导（额度根本没动）。
        return _reject("提交无可评内容（正文与附件均为空）")

    # 🔴 先**原子预留**额度，再按预留到的数量投递：把「查额度 → 截断 → 投递」三步
    # 合成一个原子操作，消除并发批量触发各自按同一份剩余额度满额投递导致的超发
    # （超发即护栏失效）。
    # 预留顺序按设计 §3 D4：**学校池先扣（细粒度先扣，与学伴一致）→ 平台池后扣**，
    # 平台池预留上限取学校池已给到的量（min 截断）。无校级配置（limit=None）时
    # `reserve_school_quota` 零锁零写入原样放行，行为与单池时代完全一致。
    take_school = reserve_school_quota(db, school_id, len(gradeable_ids))
    if take_school <= 0:
        # 竞态兜底：can_grade 通过后、预留前校池被并发占满（或显式上限 0）
        return _reject(_school_pool_exhausted_reason(db, school_id))

    # 平台池预留（上限为学校池已给到的量）。并发导致平台池实给不足时，学校池多扣
    # 的 (take_school - take) 次**不退还**（S21：宁可少批，不可超发，勿顺手退还）。
    take = reserve_quota(db, take_school)
    if take <= 0:
        # 平台池在 `can_grade` 通过后、预留前被并发吃空：必须给准确原因，否则路由层
        # 拿空 reason 抛 400「无法发起批改」，与真实原因（额度耗尽）不符。
        # 文案与 `can_grade` 的平台池分支保持一致；学校池已扣份额按 S21 不退还。
        return _reject(
            f"今日调用已达上限（{today_call_count(db)}/{get_ai_daily_limit(db)}）"
        )
    queued = gradeable_ids[:take]

    # 投递前预写 pending：进程重启/重载时，尚未开跑的排队任务若一行痕迹都没有，
    # 会静默消失且无可兜底；这里先落 pending + provider/model，便于恢复与对账。
    # 🔴 占位即认领：真并发下两个批量请求可能都读到「无 pending」而各自投递同一批，
    # `_prewrite_pending` 只返回**本次实际认领**的 id（已在 pending 的行被跳过 ⇒ 他人
    # 已占位），只对认领到的份额派发，消除重复外呼。被他人占位的份额其已预留额度
    # **按 S21 不退还**（宁可少批，不可重复外呼 —— 勿顺手退还）。
    claimed = _prewrite_pending(db, queued, school_id)
    if len(claimed) < len(queued):
        claimed_set = set(claimed)
        logger.warning(
            "AI 批改跳过 %s 份已在批改中的提交（并发占位，不重复外呼）submission_ids=%s",
            len(queued) - len(claimed),
            [sid for sid in queued if sid not in claimed_set],
        )

    if take > 0 and not claimed:
        # 并发第二击：额度已预留，但份额全被**他人占位**（占位即认领）。
        # 必须给出准确原因 —— 否则路由层 `homework_service.ai_grade_*` 会拿空 reason
        # 抛 400「无法发起批改」，误导教师（真实原因是「其余提交正在批改中」）。
        # 🔴 已预留的额度**按 S21 不退还**（宁可少批，不可重复外呼）—— 不要顺手退还。
        return _reject("其余提交正在批改中，请稍候")

    for submission_id in claimed:
        trigger_grading(submission_id, school_id)
    logger.info(
        "AI 批改已投递 %s 份（跳过 %s 份）", len(claimed), len(submission_ids) - len(claimed)
    )
    return _reject(
        "", queued=len(claimed), skipped=len(submission_ids) - len(claimed)
    )


def progress_for_submissions(db: Session, submission_ids: list[int]) -> dict:
    """统计一批提交的 AI 批改状态分布（作业维度进度聚合）。

    进度全部**从数据库状态推导**（`ai_grading_results.status`），不依赖任何内存
    计数器 —— 因此刷新页面、切换标签页后重新查询依然正确，也不会因进程重启丢失。

    用**一次 GROUP BY 聚合**取三种状态计数，不做 N+1，也不把结果行拉回内存统计。
    🔴 读取走 ``status_counts``（跳过租户过滤）：结果行按全局唯一 ``submission_id``
    定位，归属异常（``school_id`` 为 NULL/异校）的历史行也必须计入 —— 否则进度会把
    脏归属行藏成 ``ungraded`` → ``pending=0 → finished=true``（前端停止轮询），而同页
    列表 ``_ai_status_map``（跳过滤）却显示「已批改」，两套口径
    （2026-12-05 收敛前 ``progress_for_submissions`` 即漏加 skip 的实证分裂点）。
    `submission_ids` 为空时直接返回全 0，不发 SQL。

    Args:
        db: 数据库会话。
        submission_ids: 待统计的提交 id 列表。

    Returns:
        ``{total, success, failed, pending, ungraded, done}``：
        `total` 为提交数；`success` / `failed` / `pending` 为已落库结果行的状态计数；
        `ungraded` 为尚无结果行的提交数（负数兜 0）；`done` = success + failed。
    """
    total = len(submission_ids)
    # 零值骨架提前建好：空列表直接返回它；非空路径只 update 状态计数，避免两份同形 dict
    progress = {
        "total": total,
        "success": 0,
        "failed": 0,
        "pending": 0,
        "ungraded": 0,
        "done": 0,
    }
    if total == 0:
        return progress

    counts = status_counts(db, submission_ids)
    success = int(counts.get("success", 0))
    failed = int(counts.get("failed", 0))
    pending = int(counts.get("pending", 0))
    done = success + failed
    ungraded = total - success - failed - pending
    if ungraded < 0:
        ungraded = 0
    progress.update(
        {"success": success, "failed": failed, "pending": pending, "ungraded": ungraded, "done": done}
    )
    return progress


# ---------------- 启动兜底：清理中断的 pending ----------------
def _parse_db_datetime(value) -> datetime | None:
    """把数据库时钟归一化成 `datetime`。

    不同驱动的 `func.now()` 返回类型不一致：MySQL 返回 `datetime`，SQLite 返回
    字符串（如 ``"2026-09-22 21:00:00"``，可能带小数秒）。统一成 `datetime`
    便于与结果行的时间戳比较，避免把 Python 本地时间与数据库服务端时间混用。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)  # noqa: DTZ001
    s = str(value).strip().replace("T", " ")
    if "." in s:
        s = s.split(".", 1)[0]
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")  # noqa: DTZ007
    except ValueError:
        return None


def reconcile_stale_pending(db: Session, older_than_seconds: int = 600) -> int:
    """把上次进程中断遗留的 `pending` 批改标记为失败，避免教师永远看到「批改中」。

    必须与调用方租户上下文无关：`status == "pending"` 的查询用
    `skip_tenant_filter=True`，否则租户上下文为空时查不到任何行、兜底失效。

    两侧时间**都用数据库时钟**（`func.now()` 与行时间戳同库同源），不掺入 Python
    本地时间。任何内部异常都吞掉并返回 0，绝不能影响应用启动。

    Returns:
        被标记为失败的行数。
    """
    try:
        raw_now = db.execute(select(func.now())).scalar()
        db_now = _parse_db_datetime(raw_now)
        if db_now is None:
            return 0
        cutoff = db_now - timedelta(seconds=older_than_seconds)

        rows = (
            db.query(AiGradingResult)
            .execution_options(skip_tenant_filter=True)
            .filter(AiGradingResult.status == STATUS_PENDING)
            .all()
        )
        count = 0
        for row in rows:
            ts = _parse_db_datetime(row.updated_at) or _parse_db_datetime(row.created_at)
            if ts is not None and ts < cutoff:
                row.status = STATUS_FAILED
                row.error = "批改中断（服务重启），请重新发起批改"
                count += 1
        if count:
            db.commit()
        return count
    except Exception:
        logger.exception("清理中断的 AI 批改 pending 行失败（忽略）")
        return 0
