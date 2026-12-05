"""作业访问权限与作业域共享辅助（中立模块）。

此前 ``check_teacher_assignment_access`` 住在 ``homework_service``，而
``homework_service`` 在模块顶层 import ``peer_review_service`` 与
``group_service``，导致后两者要用这个判据只能在**函数体内延迟导入**
（防循环 import）。学生档案定位函数更是在互评与分组两个模块各手抄一份
``_get_student_or_404``（2026-11-28「退学生未拦互评」缺陷的根源）。

本模块只依赖 ``app.models`` / ``app.permissions`` / ``fastapi`` /
``sqlalchemy``，**不 import 任何业务 service**，因此可以被
``homework_service`` / ``peer_review_service`` / ``group_service`` /
``ai_companion_teacher`` 任意一方顶层导入而零循环风险：

- ``check_teacher_assignment_access``：教师能否操作这份任务/提交的唯一判据
  （创建者 ∪ 班主任 ∪ 科任），``homework_service`` 保留同名转发兼容既有调用点；
- ``get_student_or_404``：学生登录账号 → 学生档案（退学拦截 403），
  **全仓唯一一份**；互评/分组侧经 ``functools.partial`` 绑定各自的 403 文案；
- ``ensure_student_in_class``：学生侧「任务 ↔ 档案」判班唯一入口（跨班 403，
  判班必须用档案 class_id 的理由注释真源）；
- ``_teacher_score_map`` / ``_ai_score_map``：教师终评 / AI 批改分的提交维度
  映射（作业统计与分组总览共用），同样因循环依赖从 ``homework_service``
  下沉至此（``group_service`` 顶层导入，延迟导入清零）；
- ``display_score_rows``：展示层分数合成**唯一入口**（终评→AI→未评分 /
  未提交单独标记，D7/D9 口径真源）—— 分数段分布与小组总览两条管线的
  合成规则此前各写一份，口径演进漏一处＝同一学生两个页面分数不一样。

2026-12-05 起本模块有**唯一**的业务 service 依赖：``ai_grading``（AI 结果行
读取原语 results_map 的属主——``submission_id`` 全局唯一键跳过租户过滤的
口径收口在那里）；``ai_grading`` 自身不 import 任何业务 service，依赖链
仍然无环。除此之外本模块保持中立。
"""
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models import Assignment, Student, Submission, SubmissionComment, User
from app.models.ai import STATUS_SUCCESS
from app.permissions import get_student_by_account, is_teacher_class_owner
from app.services import ai_grading


# ---------------- 教师侧作业访问判据 ----------------

def check_teacher_assignment_access(db: Session, user: User, assignment: Assignment):
    """教师可访问「自己负责班级」的作业/提交，或**自己创建**的作业；管理员不受限。

    🔴 「创建者保留管理权」（2026-10-09 用户拍板）：``assignment.created_by`` 与
    「班主任 ∪ 科任」（``is_teacher_class_owner``）**并列**为放行条件，满足其一即可。
    理由：写路径本来就认创建者（``update_assignment`` / ``delete_assignment`` 里的
    ``a.created_by != user.id and not is_any_admin(user)`` 判断），读路径若不认，会出现
    「能改能删、却打不开」的自相矛盾（同类缺陷模式见 D-403-1）。
    ⚠️ 非越权：``school_id`` 仍由 ORM 事件注入，跨校不可见。
    ⚠️ 副作用：创建者即使已不带该班，也**能触发该作业的 AI 批改**（消耗学校/平台额度）
    —— 与写路径「能改能删」一致，属「创建者保留管理权」口径的必然结果。
    """
    if assignment is None:
        return
    if user.role == "teacher":
        if is_teacher_class_owner(db, user.id, assignment.class_id):
            return
        if assignment.created_by is not None and assignment.created_by == user.id:
            return
        raise HTTPException(status_code=403, detail="无权访问其他班级的任务")


# ---------------- 学生档案定位（全仓唯一一份） ----------------

def get_student_or_404(db: Session, user, *, detail_403: str) -> Student:
    """学生登录账号 → 学生档案；档案不存在（未建档/教师误入）404。

    🔴 退学生一并拦截（403）：与测验侧 ``quiz.common._student_self`` 的
    ``is_dropped_out`` 口径对齐 —— 退学生不应继续参与互评 / 查看小组等学生侧操作。
    本函数是互评与分组模块学生侧端点的**唯一**档案收口，拦这里即全拦。

    Args:
        db: 数据库会话（租户过滤由 ORM 事件注入）。
        user: 当前学生登录账号（User）。
        detail_403: 退学命中时的 403 文案，**由调用方传入**（互评「无法参与互评」、
            分组「无法查看小组」—— 既有文案被测试/前端依赖，不能擅自统一成一句）。

    Raises:
        HTTPException: 404 「学生档案不存在」；403 ``detail_403``（已退学）。
    """
    stu = get_student_by_account(db, user)
    if not stu:
        raise HTTPException(status_code=404, detail="学生档案不存在")
    if stu.is_dropped_out:
        raise HTTPException(status_code=403, detail=detail_403)
    return stu


def ensure_student_in_class(assignment: Assignment, student: Student) -> None:
    """学生侧「任务 ↔ 档案」判班**唯一入口**（跨班 403）。

    🔴 判班必须用**档案** ``student.class_id``，不能用 ``user.class_id``：
    转班瞬间 ``User.class_id`` 与档案可能短暂不同步，user 字段预判会出现
    「同一请求两处结论不一致」—— 此理由注释原散落在
    ``group_service.my_group`` / ``peer_review_service.received_peer_reviews``
    内联注释里（已漂移），现收敛为唯一真源（REVIEW-2026-12-05-APIFLASK 🟡-1）。
    403 文案「无权访问其他班级的任务」被前端/测试依赖，不得改动。
    教师侧判据不同（班主任 ∪ 科任 ∪ 创建者），见 ``check_teacher_assignment_access``。
    """
    if assignment.class_id != student.class_id:
        raise HTTPException(status_code=403, detail="无权访问其他班级的任务")


# ---------------- 分数映射（作业统计 / 分组总览共用） ----------------

def _teacher_score_map(db: Session, sub_by_student: dict) -> dict[int, int]:
    """教师点评分（submission_id -> 最新一条非空 score，按提交维度聚合）。"""
    teacher_scores: dict[int, int] = {}
    if not sub_by_student:
        return teacher_scores
    comment_rows = (
        db.query(SubmissionComment.submission_id, SubmissionComment.score)
        .filter(
            SubmissionComment.submission_id.in_(sub_by_student.values()),
            SubmissionComment.score.isnot(None),
        )
        .order_by(SubmissionComment.submission_id, SubmissionComment.id.desc())
        .all()
    )
    for sub_id, score in comment_rows:
        teacher_scores.setdefault(sub_id, score)  # 降序遍历，首次即最新
    return teacher_scores


def _ai_score_map(db: Session, sub_by_student: dict) -> dict[int, int]:
    """AI 批改分（submission_id -> score）。

    🔴 只有 status=success 且 score 非空才算「有效 AI 分」：pending（批改中）/ failed
    （失败，error 里可能有中间分）都不得当作成绩参与分段与展示（2026-10-11 契约修复）。
    🔴 读取走 ``ai_grading.results_map``（全局唯一键跳过租户过滤的唯一原语）：
    归属异常的历史行也要可见，否则「明明批过、这里却没分」与进度/列表口径分裂。
    """
    if not sub_by_student:
        return {}
    rows = ai_grading.results_map(
        db, sub_by_student.values(), status=STATUS_SUCCESS
    )
    return {sid: row.score for sid, row in rows.items() if row.score is not None}


# ---------------- 展示层分数合成（唯一入口） ----------------

# 分数来源标识（展示层合成口径，供前端/测试断言；none = 未评分或未提交）
SCORE_SOURCE_TEACHER = "teacher"
SCORE_SOURCE_AI = "ai"
SCORE_SOURCE_NONE = "none"


def display_score_rows(
    db: Session, student_ids, assignment_id: int
) -> dict[int, dict]:
    """展示层分数合成**唯一入口**（终评→AI→未评分 / 未提交单独标记）。

    🔴 「有效分」口径（GLOSSARY 评分节，PRD D7/D9，全站唯一真源）：
    教师终评（``_teacher_score_map``：SubmissionComment 最新一条非空 score）
    → AI 分（``_ai_score_map``：status=success 且 score 非空）→ ``None``（未评分）；
    无 Submission ⇒ ``is_unsubmitted=True``（未提交学生单列 / 前端标红，D7）。

    此前「终评兜底」合成规则在 ``homework_service._classify_scored_students``
    （分数段分布）与 ``group_service._display_score_map``（小组总览）各写一份 ——
    口径演进（如未提交从 0 分改「未交」）要同步改多处，漏一处＝同一学生在两个
    页面分数不一样。现收敛为本函数，两条管线各挂自己的展示层（分数段加归段
    计数层、小组加完成率聚合层）。纯展示层，**绝不写库**。

    Args:
        db: 数据库会话（租户过滤由 ORM 事件注入；AI 结果行按全局唯一
            submission_id 对应，与 ``_ai_score_map`` 同口径跳过租户过滤）。
        student_ids: 学生档案 id 集合（仅对这些学生合成；None 值自动忽略）。
        assignment_id: 作业任务 id。

    Returns:
        ``{student_id: {submitted, submission_id, teacher_score, ai_score,
        score, score_source, is_unsubmitted}}``。``score`` 为有效分（未评分 /
        未提交均为 ``None``，小组管线展示时把未提交映射为 0 分标红）；
        ``score_source`` ∈ teacher/ai/none 供测试断言。
    """
    ids = [i for i in (student_ids or []) if i is not None]
    if not ids:
        return {}
    subs = (
        db.query(Submission.id, Submission.student_id)
        .filter(
            Submission.assignment_id == assignment_id,
            Submission.student_id.in_(ids),
        )
        .all()
    )
    sub_by_student = {sid: sub_id for sub_id, sid in subs}
    teacher_scores = _teacher_score_map(db, sub_by_student)
    ai_scores = _ai_score_map(db, sub_by_student)

    rows: dict[int, dict] = {}
    for stu_id in ids:
        sub_id = sub_by_student.get(stu_id)
        if sub_id is None:
            rows[stu_id] = {
                "submitted": False,
                "submission_id": None,
                "teacher_score": None,
                "ai_score": None,
                "score": None,
                "score_source": SCORE_SOURCE_NONE,
                "is_unsubmitted": True,
            }
            continue
        t = teacher_scores.get(sub_id)
        ai = ai_scores.get(sub_id)
        if t is not None:
            score, source = t, SCORE_SOURCE_TEACHER
        elif ai is not None:
            score, source = ai, SCORE_SOURCE_AI
        else:
            score, source = None, SCORE_SOURCE_NONE
        rows[stu_id] = {
            "submitted": True,
            "submission_id": sub_id,
            "teacher_score": t,
            "ai_score": ai,
            "score": score,
            "score_source": source,
            "is_unsubmitted": False,
        }
    return rows
