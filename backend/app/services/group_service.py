"""作业自动分组业务服务层（docs/ARCH-2026-11-29-GROUPS.md §3.3）。

承载「发布即分组 / 转学生补入 / 学生视角我的小组 / 一次改名 / 教师总览」的全部
业务逻辑与数据访问。分层模式复刻 ``services/peer_review_service.py``：router 留在
``routers/homework.py``（薄路由），本模块独立成文件 —— 分组有独立算法（固定种子
洗牌均分）与查询聚合，内聚性高，不应继续膨胀已 1600+ 行的 homework_service。

与 homework_service 的耦合只有一个方向的**运行期**调用：
- homework_service.create_assignment（commit 后）→ ``auto_group``；
- homework_service.submit（首次提交，同事务）→ ``join_smallest_group``。
- 反方向（本模块需要 ``_teacher_score_map`` / ``_ai_score_map`` / 
  ``check_teacher_assignment_access``）刻意做成**函数内延迟导入**：
  homework_service 在模块顶层 import 本模块，顶层互引会循环 import；所有调用点都
  在请求期执行，届时两个模块均已加载完毕，延迟导入零开销。

事务契约（设计 §7 共享知识 6）：
- ``auto_group`` **自含 commit**（挂在 create_assignment 自己的 commit 之后调用，
  失败不影响作业创建 —— 异常兜底吞掉并记 warning）；
- ``join_smallest_group`` **不自行 commit**，挂入 submit 的同事务（与
  ``peer_review_service.invalidate_reviews_of_submission`` 同契约），提交与入组
  同生共死。

分数口径（设计 §7 共享知识 4，纯展示层，**绝不写库**）：
``score = 教师终评（SubmissionComment 最新一条非空 score）→ AI 分
（AiGradingResult.status='success' 且 score 非空）→ None（显示「未评分」）``；
未提交者（无 Submission）``score=0`` 且 ``is_unsubmitted=true``（前端标红），
不落任何分数字段。每行同时下发 ``score_source``（teacher/ai/none）供测试断言。
"""
import logging
import random
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit
from app.constants import (
    GROUP_DEFAULT_NAME_TEMPLATE,
    GROUP_MIN_COUNT,
    GROUP_NAME_MAX_CHARS,
    GROUP_TARGET_SIZE,
)
from app.models import (
    Assignment,
    AssignmentGroup,
    AssignmentGroupMember,
    Student,
    Submission,
)
from app.permissions import get_student_by_account

logger = logging.getLogger("teachhub.group")

# 分数来源标识（展示层合成口径，供前端/测试断言；none = 未评分或未提交）
SCORE_SOURCE_TEACHER = "teacher"
SCORE_SOURCE_AI = "ai"
SCORE_SOURCE_NONE = "none"


# ---------------- 种子与算法 ----------------
def make_group_seed(assignment_id: int) -> str:
    """分组种子唯一真源：``assignment-groups:{assignment_id}``（设计 §7 共享知识 1）。

    落 ``assignments.group_seed``；任何重算/测试断言必须经本函数取同格式。
    """
    return f"assignment-groups:{assignment_id}"


def _group_count(n: int) -> int:
    """组数公式：``max(2, round(n / 5))``（PRD D2 / 设计 §7 共享知识 2）。

    采用 Python ``round``（银行家舍入）：13 人 → 3 组(5+4+4)，12 人 → 2 组(6+6)；
    最少 2 组保证「分组」语义成立。架构 §5 待明确 5 已拍板采纳银行家舍入。
    """
    return max(GROUP_MIN_COUNT, round(n / GROUP_TARGET_SIZE))


def _split_evenly(order: list, g: int) -> list:
    """把洗牌后的学生序列均分为 g 组：前 ``n % g`` 组多 1 人 ⇒ 各组成员数差 ≤1。

    Args:
        order: 已洗牌的学生列表（进入前须按 ``Student.id`` 升序，保证确定性）。
        g: 组数（``_group_count`` 的产出）。

    Returns:
        长度为 g 的列表，每项是该组的学生子列表（保持洗牌后的顺序）。
    """
    n = len(order)
    base, extra = divmod(n, g)
    groups = []
    start = 0
    for i in range(g):
        size = base + (1 if i < extra else 0)
        groups.append(order[start : start + size])
        start += size
    return groups


def _participants(db: Session, assignment: Assignment) -> list[Student]:
    """分组参与者：作业下发班级、在籍（未退学）学生，按 ``Student.id`` 升序。

    升序进入洗牌是确定性的前提：同种子 + 同输入序 ⇒ 同输出（设计 §7 共享知识 2）。
    """
    return (
        db.query(Student)
        .filter(
            Student.class_id == assignment.class_id,
            Student.is_dropped_out.is_(False),
        )
        .order_by(Student.id)
        .all()
    )


def _get_student_or_404(db: Session, user) -> Student:
    """学生登录账号 → 学生档案；档案不存在（未建档/教师误入）404。

    🔴 退学生一并拦截（403）：与互评侧 ``peer_review_service._get_student_or_404``
    的 ``is_dropped_out`` 口径对齐 —— 退学生不应继续查看小组或改名。
    """
    stu = get_student_by_account(db, user)
    if not stu:
        raise HTTPException(status_code=404, detail="学生档案不存在")
    if stu.is_dropped_out:
        raise HTTPException(status_code=403, detail="该学生已退学，无法查看小组")
    return stu


def _member_rows(db: Session, assignment_id: int) -> list[AssignmentGroupMember]:
    """某作业下全部组员关系行（含 D5 补入的），按 id 升序。"""
    return (
        db.query(AssignmentGroupMember)
        .filter(AssignmentGroupMember.assignment_id == assignment_id)
        .order_by(AssignmentGroupMember.id)
        .all()
    )


def _display_score_map(
    db: Session, student_ids: list[int], assignment_id: int
) -> dict[int, dict]:
    """组内展示分数合成（纯展示层，绝不写库 —— 设计 §7 共享知识 4）。

    对每个学生返回 ``{submitted, score, score_source, is_unsubmitted}``：
    - 无 Submission ⇒ ``score=0, is_unsubmitted=True, score_source="none"``（前端标红）；
    - 已提交：教师终评（``_teacher_score_map``：SubmissionComment 最新一条非空 score）
      → AI 分（``_ai_score_map``：status=success 且 score 非空）→ ``None``（未评分）；
    - ``score_source`` ∈ teacher/ai/none 供测试断言。

    🔴 复用 ``homework_service._teacher_score_map / _ai_score_map``（延迟导入防循环
    import），禁止复制实现 —— 与分数段分布、教务看板共用同一口径。
    """
    from app.services.homework_service import _ai_score_map, _teacher_score_map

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

    result: dict[int, dict] = {}
    for stu_id in ids:
        sub_id = sub_by_student.get(stu_id)
        if sub_id is None:
            # 未提交：展示层计 0 分 + 标红（D7），不写任何分数字段
            result[stu_id] = {
                "submitted": False,
                "score": 0,
                "score_source": SCORE_SOURCE_NONE,
                "is_unsubmitted": True,
            }
            continue
        teacher_score = teacher_scores.get(sub_id)
        ai_score = ai_scores.get(sub_id)
        if teacher_score is not None:
            score, source = teacher_score, SCORE_SOURCE_TEACHER
        elif ai_score is not None:
            score, source = ai_score, SCORE_SOURCE_AI
        else:
            score, source = None, SCORE_SOURCE_NONE
        result[stu_id] = {
            "submitted": True,
            "score": score,
            "score_source": source,
            "is_unsubmitted": False,
        }
    return result


def _serialize_members_with_map(
    students: list[Student], score_map: dict[int, dict]
) -> list[dict]:
    """组员行序列化（给定已合成的分数 map）：姓名 + 展示层分数，输入序输出。"""
    items = []
    for s in students:
        info = score_map.get(s.id, {})
        items.append(
            {
                "student_id": s.id,
                "name": s.name,
                "submitted": info.get("submitted", False),
                "score": info.get("score"),
                "score_source": info.get("score_source", SCORE_SOURCE_NONE),
                "is_unsubmitted": info.get("is_unsubmitted", False),
            }
        )
    return items


def _serialize_members(
    db: Session, students: list[Student], assignment_id: int
) -> list[dict]:
    """组员行序列化（自取分数 map 的便捷入口）：姓名 + 展示层分数合成，id 升序。"""
    score_map = _display_score_map(db, [s.id for s in students], assignment_id)
    return _serialize_members_with_map(students, score_map)


def _visible_students(db: Session, student_ids: list[int]) -> list[Student]:
    """按 id 批量取在籍（未退学）学生档案，按 ``Student.id`` 升序（D4：退学不展示）。"""
    ids = [i for i in (student_ids or []) if i is not None]
    if not ids:
        return []
    return (
        db.query(Student)
        .filter(Student.id.in_(ids), Student.is_dropped_out.is_(False))
        .order_by(Student.id)
        .all()
    )


# ---------------- 分组生成（F1，发布时自动触发） ----------------
def _dedupe_preserved_names(names) -> list[str]:
    """转班沿用旧组名前的去重保序（历史数据可能重名：重名组只沿用首个，余者回落默认名）。"""
    seen: set[str] = set()
    result: list[str] = []
    for nm in names or []:
        if nm and nm not in seen:
            seen.add(nm)
            result.append(nm)
    return result


def auto_group(
    db: Session, assignment: Assignment, user, preserve_names: list[str] | None = None
) -> dict | None:
    """作业发布后自动分组：固定种子洗牌均分，落组表 + 组员表 + 种子列（设计 §4）。

    触发点：``homework_service.create_assignment`` 成功 commit 之后调用（仓库无草稿态，
    create 即发布 —— 设计 §1.1）。本函数**自含 commit**；任何失败（含并发撞唯一约束）
    都被吞掉并记 warning，**绝不影响作业创建**（调用方已 wrap try/except 兜底）。

    口径：
    - 参与者 = 下发班级在籍学生（排除 ``is_dropped_out``），按 ``Student.id`` 升序进洗牌；
    - 人数 < ``GROUP_MIN_COUNT``(2)：静默跳过（自动触发语境下报错无意义），group_seed
      不落库 ⇒ 两端 ``grouped=false``（设计 §5 待明确 4）；
    - 种子 = ``make_group_seed(assignment.id)``，``Random(seed).shuffle`` 保证同作业
      可重现（验收 5）；
    - ``school_id`` 显式取 ``assignment.school_id``（租户铁律，超管上下文不落 NULL）；
    - ``preserve_names``（2026-11-30 转班沿用旧组名）：按旧组 seq 顺序映射到新组 seq
      —— 新班人数变化导致组数不同时，多余旧名丢弃、不足的新组回落默认名；重名旧组
      只沿用首个（``_dedupe_preserved_names``）；教师改名后成员名单已重排，仅名字跟随；
    - audit("auto_group")（PRD 验收 5 / 设计 §7 共享知识 8）。

    Returns:
        ``{groups, members}``（组数/组员数）成功时；跳过（已分组 / 人数不足 / 撞键）
        返回 None。
    """
    # 预检：group_seed 非 NULL = 已分组（幂等，D6 存量作业天然带 NULL 不受影响）。
    # 🔴 预检必须 skip_tenant_filter：唯一约束 (assignment_id, seq) 是全局的，
    # 历史脏行租户过滤看不见，预检放行后 INSERT 照样撞键（与互评预检同口径）。
    fresh = (
        db.query(Assignment.id, Assignment.group_seed)
        .execution_options(skip_tenant_filter=True)
        .filter(Assignment.id == assignment.id)
        .first()
    )
    if fresh is None:
        logger.warning("作业 #%s 不存在，跳过自动分组", assignment.id)
        return None
    if fresh.group_seed is not None:
        logger.info("作业 #%s 已分组（seed=%s），跳过重复分组", assignment.id, fresh.group_seed)
        return None

    participants = _participants(db, assignment)
    n = len(participants)
    if n < GROUP_MIN_COUNT:
        # F6：人数不足静默跳过，group_seed 不落库 ⇒ 两端 grouped=false，前端整块隐藏
        logger.warning(
            "作业 #%s 分组跳过：在籍学生 %s 人不足（<%s）",
            assignment.id, n, GROUP_MIN_COUNT,
        )
        return None

    seed = make_group_seed(assignment.id)
    g = _group_count(n)
    order = list(participants)
    random.Random(seed).shuffle(order)
    buckets = _split_evenly(order, g)

    # 🔴 防御性清理：seed 为 NULL 时该作业名下不应有任何组/组员行 —— 若存在（测试库
    # SQLite 不强制 FK 级联，Query.delete 清理作业后会遗留孤儿行，而 SQLite rowid 会
    # 复用已删 id），直接按 assignment_id 清掉再插，保证 (assignment_id, seq) 不撞键。
    # ⚠️ Query.delete 不吃租户过滤（铁律 5）：按 assignment_id 全局删除正是所需语义
    # （该 id 全局唯一归属一个作业）。
    db.query(AssignmentGroupMember).filter(
        AssignmentGroupMember.assignment_id == assignment.id
    ).delete(synchronize_session=False)
    db.query(AssignmentGroup).filter(
        AssignmentGroup.assignment_id == assignment.id
    ).delete(synchronize_session=False)

    groups: list[AssignmentGroup] = []
    preserved = _dedupe_preserved_names(preserve_names)
    try:
        for i, bucket in enumerate(buckets, start=1):
            group = AssignmentGroup(
                assignment_id=assignment.id,
                # 🔴 租户铁律：school_id 显式取父资源作业归属，禁止落 NULL
                school_id=assignment.school_id,
                seq=i,
                # 转班沿用旧组名：按 seq 对位映射；无旧名/旧名用尽回落默认名
                name=(
                    preserved[i - 1]
                    if preserved and i <= len(preserved)
                    else GROUP_DEFAULT_NAME_TEMPLATE.format(seq=i)
                ),
            )
            db.add(group)
            groups.append(group)
        # 先 flush 取组主键：组员行的 group_id 是外键，不能用尚未落库的 None
        db.flush()
        member_count = 0
        for group, bucket in zip(groups, buckets):
            for stu in bucket:
                db.add(
                    AssignmentGroupMember(
                        group_id=group.id,
                        assignment_id=assignment.id,
                        student_id=stu.id,
                        # 🔴 同上：显式取作业归属
                        school_id=assignment.school_id,
                        rename_used=False,
                    )
                )
                member_count += 1
    except IntegrityError:
        # 并发兜底：两个请求同时通过 group_seed 预检，唯一约束拦下第二个；
        # 自动触发语境下不把 409 抛给用户，回滚静默跳过即可（先到者已分组成功）
        db.rollback()
        logger.warning("作业 #%s 自动分组与并发请求冲突，已跳过", assignment.id)
        return None

    assignment.group_seed = seed
    audit(
        db,
        user,
        "auto_group",
        target=f"作业#{assignment.id}",
        detail=f"{n} 人 → {g} 组",
        class_id=assignment.class_id,
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.warning("作业 #%s 自动分组与并发请求冲突，已跳过", assignment.id)
        return None
    except Exception:
        # 🔴 失败绝不影响作业创建（调用方契约）：回滚挂起写入并静默降级，不向上抛
        db.rollback()
        logger.warning("作业 #%s 自动分组失败（不影响创建）", assignment.id, exc_info=True)
        return None
    logger.info("作业 #%s 分组完成：%s 人 → %s 组", assignment.id, n, g)
    return {"groups": len(groups), "members": member_count}


# ---------------- D5 补入（首次提交，同事务） ----------------
def join_smallest_group(db: Session, assignment: Assignment, student: Student) -> None:
    """发布后转入学生首次提交时加入当前人数最少的小组（PRD D5）。

    🔴 事务契约：**不自行 commit**，由调用方 ``homework_service.submit`` 在同一事务
    内统一提交 —— 入组与提交同生共死（与 ``invalidate_reviews_of_submission`` 同契约）。

    口径：
    - ``group_seed`` 为 NULL（该作业未启用分组）⇒ 空操作；
    - 已有组员关系（唯一约束语义）⇒ 空操作（幂等，防重复入组）；
    - 无组可入（seed 存在但组行被清）⇒ 空操作并记 warning；
    - 入最小组：按当前组员数升序，平局取组 id 小者（确定性）。

    退学学生不参与（D4）：调用方 submit 前已由路由/档案校验拦截，这里不再重复。
    """
    if assignment.group_seed is None:
        return
    existing = (
        db.query(AssignmentGroupMember.id)
        .filter(
            AssignmentGroupMember.assignment_id == assignment.id,
            AssignmentGroupMember.student_id == student.id,
        )
        .first()
    )
    if existing is not None:
        return

    counts = (
        db.query(
            AssignmentGroupMember.group_id, func.count(AssignmentGroupMember.id)
        )
        .filter(AssignmentGroupMember.assignment_id == assignment.id)
        .group_by(AssignmentGroupMember.group_id)
        .all()
    )
    if not counts:
        logger.warning(
            "作业 #%s 种子存在但无任何小组，学生 #%s 暂不入组", assignment.id, student.id
        )
        return
    # 最小组：人数升序，平局取 id 小者；school_id 显式取作业归属（租户铁律）
    counts.sort(key=lambda row: (row[1], row[0]))
    target_group_id = counts[0][0]
    db.add(
        AssignmentGroupMember(
            group_id=target_group_id,
            assignment_id=assignment.id,
            student_id=student.id,
            school_id=assignment.school_id,
            rename_used=False,
        )
    )
    # D5 仅 logger.info（PRD 审计范围只有分组生成与改名 —— 设计 §7 共享知识 8）
    logger.info(
        "作业 #%s 学生 #%s 首次提交，补入小组 #%s（D5）", assignment.id, student.id, target_group_id
    )


# ---------------- 学生侧 ----------------
def my_group(db: Session, assignment_id: int, user) -> dict:
    """学生视角「我的小组」（F2/D8）：强制只返回本人所在组，绝不下发其他组信息。

    Returns:
        - 作业未启用分组（``group_seed`` 为 NULL）⇒ ``{grouped: false, enabled: false}``
          （前端整块隐藏，避免给未分组作业加视觉噪音）；
        - 已启用但本人无组（发布后转入且未提交 —— D5 边界）⇒
          ``{grouped: false, enabled: true}``（前端显示「暂未分组」卡片）；
        - 正常 ⇒ ``{grouped: true, enabled: true, group: {...}, can_rename}``，
          ``group.members`` 已排除退学学生（D4），未提交者 ``score=0`` 标红（D7）。

    Raises:
        HTTPException: 作业不存在 404（跨校同样 404，租户过滤）；学生跨班 403；
        学生档案不存在 404；退学 403。
    """
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    stu = _get_student_or_404(db, user)
    # 判班用档案 class_id（与互评侧同口径）：转班瞬间 User.class_id 与档案可能
    # 短暂不同步，user 字段预判会出现「同一请求两处结论不一致」
    if a.class_id != stu.class_id:
        raise HTTPException(status_code=403, detail="无权访问其他班级的任务")

    if a.group_seed is None:
        return {"grouped": False, "enabled": False}

    membership = (
        db.query(AssignmentGroupMember)
        .filter(
            AssignmentGroupMember.assignment_id == assignment_id,
            AssignmentGroupMember.student_id == stu.id,
        )
        .first()
    )
    if membership is None:
        return {"grouped": False, "enabled": True}

    group = db.get(AssignmentGroup, membership.group_id)
    if group is None:
        # 关系行在而组行不在属数据异常，按「暂未分组」降级，不让学生端 500
        logger.warning("作业 #%s 组员关系 #%s 指向的组不存在", assignment_id, membership.id)
        return {"grouped": False, "enabled": True}

    member_rows = (
        db.query(AssignmentGroupMember.student_id)
        .filter(AssignmentGroupMember.group_id == group.id)
        .order_by(AssignmentGroupMember.id)
        .all()
    )
    students = _visible_students(db, [sid for (sid,) in member_rows])
    renamed_by_name = None
    if group.renamed_by:
        info = (
            db.query(Student.name).filter(Student.id == group.renamed_by).first()
        )
        renamed_by_name = info[0] if info else None
    return {
        "grouped": True,
        "enabled": True,
        "can_rename": not membership.rename_used,
        "group": {
            "id": group.id,
            "seq": group.seq,
            "name": group.name,
            "renamed_at": group.renamed_at,
            "renamed_by_name": renamed_by_name,
            "members": _serialize_members(db, students, assignment_id),
        },
    }


def _duplicate_name_exists(
    db: Session, assignment_id: int, name: str, exclude_group_id: int
) -> bool:
    """同作业内组名查重（2026-11-30 用户拍板：组名不可重名）。

    排除 ``exclude_group_id``（本人所在组 / 教师改的目标组）：改回自己当前组名视为
    合法空操作。历史数据若已有重名组，仅约束今后的改名动作，不做存量清洗。
    """
    return (
        db.query(AssignmentGroup.id)
        .filter(
            AssignmentGroup.assignment_id == assignment_id,
            AssignmentGroup.name == name,
            AssignmentGroup.id != exclude_group_id,
        )
        .first()
        is not None
    )


def rename_group(db: Session, assignment_id: int, payload: dict, user) -> dict:
    """学生修改组名（F3）：一次机会按人计数（D3），最后者生效，audit 留痕。

    状态码口径（设计 §7 共享知识 3）：
    - 非组成员 / 作业未启用分组 ⇒ 400（参数语境下「无组可改」）；
    - 组名空 / 超 ``GROUP_NAME_MAX_CHARS``(20) 字 ⇒ 400；
    - 已用一次改名机会 ⇒ 409「组名修改机会已用完，每人仅一次」；
    - 组名与同作业其他小组重名 ⇒ 409（2026-11-30 新增，组名不可重名）；
    - 并发撞唯一约束（不会发生 —— 改名只 UPDATE，防御性兜底）⇒ 409。

    Returns:
        ``{ok, group_id, name}``（新组名，全组下一次拉取即生效）。
    """
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    stu = _get_student_or_404(db, user)
    if a.class_id != stu.class_id:
        raise HTTPException(status_code=403, detail="无权访问其他班级的任务")

    membership = (
        db.query(AssignmentGroupMember)
        .filter(
            AssignmentGroupMember.assignment_id == assignment_id,
            AssignmentGroupMember.student_id == stu.id,
        )
        .first()
    )
    if a.group_seed is None or membership is None:
        raise HTTPException(status_code=400, detail="当前作业未启用分组或你尚未加入小组")

    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="组名不能为空")
    if len(name) > GROUP_NAME_MAX_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"组名过长（最多 {GROUP_NAME_MAX_CHARS} 字）",
        )
    if membership.rename_used:
        raise HTTPException(status_code=409, detail="组名修改机会已用完，每人仅一次")
    if _duplicate_name_exists(db, assignment_id, name, membership.group_id):
        raise HTTPException(status_code=409, detail="组名与现有小组重名，请换一个")

    group = db.get(AssignmentGroup, membership.group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="小组不存在")

    group.name = name
    group.renamed_by = stu.id
    group.renamed_at = datetime.now()
    membership.rename_used = True  # D3：一次机会按人计数，用完即锁
    audit(
        db,
        user,
        "rename_group",
        target=f"作业#{a.id}-组#{group.seq}",
        detail=f"组名改为「{name}」",
        student_id=stu.id,
        class_id=a.class_id,
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="本次操作与并发请求冲突，请刷新后重试")
    return {"ok": True, "group_id": group.id, "name": name}


# ---------------- 教师侧 ----------------
def teacher_rename_group(
    db: Session, assignment_id: int, group_id: int, payload: dict, user
) -> dict:
    """教师修改组名（2026-11-30 用户需求：教师随时可改，不受学生一次机会限制）。

    口径：
    - 权限：班主任 ∪ 科任 ∪ 作业创建者（``check_teacher_assignment_access``），管理员不受限；
    - 作业未启用分组 ⇒ 400；组不存在 / 组不属于该作业 ⇒ 404；
    - 组名空 / 超 ``GROUP_NAME_MAX_CHARS``(20) 字 ⇒ 400（与学生改名同口径）；
    - 组名与同作业其他小组重名 ⇒ 409（2026-11-30 新增，组名不可重名）；
    - **无次数限制**：教师可反复修改（学生的 rename_used 一次机会不受影响）；
    - ``renamed_by`` 置 NULL：该列语义是「最后修改的学生」，教师改名后不再归属任何
      学生（避免 renamed_by_name 显示错误归属），``renamed_at`` 仍刷新；
    - audit("teacher_rename_group")。

    Returns:
        ``{ok, group_id, name}``（新组名，学生端/教师端下一次拉取即生效）。
    """
    from app.services.homework_service import check_teacher_assignment_access

    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    check_teacher_assignment_access(db, user, a)

    if a.group_seed is None:
        raise HTTPException(status_code=400, detail="当前作业未启用分组")

    group = db.get(AssignmentGroup, group_id)
    if group is None or group.assignment_id != assignment_id:
        raise HTTPException(status_code=404, detail="小组不存在")

    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="组名不能为空")
    if len(name) > GROUP_NAME_MAX_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"组名过长（最多 {GROUP_NAME_MAX_CHARS} 字）",
        )
    if _duplicate_name_exists(db, assignment_id, name, group_id):
        raise HTTPException(status_code=409, detail="组名与现有小组重名，请换一个")

    group.name = name
    group.renamed_by = None
    group.renamed_at = datetime.now()
    audit(
        db,
        user,
        "teacher_rename_group",
        target=f"作业#{a.id}-组#{group.seq}",
        detail=f"组名改为「{name}」",
        class_id=a.class_id,
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="本次操作与并发请求冲突，请刷新后重试")
    return {"ok": True, "group_id": group.id, "name": name}


def assignment_groups(db: Session, assignment_id: int, user) -> dict:
    """教师端小组总览（F5/F7）：统计头（班级总完成率）+ 各组明细，完成率低在前。

    - 权限：班主任 ∪ 科任 ∪ 作业创建者（``check_teacher_assignment_access``），管理员不受限；
    - 覆盖发布时点在籍学生（组员表全量），退学者不展示（D4）；
    - 未提交者 ``score=0`` + ``is_unsubmitted=true``（D7，纯展示层）；
    - 每组 ``completion_rate = submitted_count / member_count * 100``（1 位小数），
      排序完成率升序（低在前，便于催收 —— F7）。

    Returns:
        ``{grouped, summary: {member_count, submitted_count, completion_rate},
        groups: [{id, seq, name, member_count, submitted_count, completion_rate,
        renamed_by_name, members: [...]}]}``；未启用分组 ⇒ ``{grouped: false, groups: []}``。
    """
    from app.services.homework_service import check_teacher_assignment_access

    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    check_teacher_assignment_access(db, user, a)

    if a.group_seed is None:
        return {"grouped": False, "summary": None, "groups": []}

    member_rows = _member_rows(db, assignment_id)
    if not member_rows:
        return {"grouped": False, "summary": None, "groups": []}

    students = _visible_students(db, [r.student_id for r in member_rows])
    visible_ids = {s.id for s in students}
    # D4：退学者的关系行保留在库（不删），仅在展示层过滤
    visible_rows = [r for r in member_rows if r.student_id in visible_ids]
    score_map = _display_score_map(db, list(visible_ids), assignment_id)

    groups_rows = (
        db.query(AssignmentGroup)
        .filter(AssignmentGroup.assignment_id == assignment_id)
        .order_by(AssignmentGroup.seq)
        .all()
    )
    members_by_group: dict[int, list[Student]] = {g.id: [] for g in groups_rows}
    for r in visible_rows:
        stu = next(s for s in students if s.id == r.student_id)
        members_by_group.setdefault(r.group_id, []).append(stu)

    renamed_names: dict[int, str | None] = {}
    renamed_ids = {g.renamed_by for g in groups_rows if g.renamed_by}
    if renamed_ids:
        for sid, sname in (
            db.query(Student.id, Student.name).filter(Student.id.in_(renamed_ids)).all()
        ):
            renamed_names[sid] = sname

    groups_out = []
    total_members = 0
    total_submitted = 0
    for g in groups_rows:
        members = members_by_group.get(g.id, [])
        member_count = len(members)
        submitted_count = sum(
            1 for m in members if (score_map.get(m.id) or {}).get("submitted")
        )
        total_members += member_count
        total_submitted += submitted_count
        groups_out.append(
            {
                "id": g.id,
                "seq": g.seq,
                "name": g.name,
                "member_count": member_count,
                "submitted_count": submitted_count,
                "completion_rate": (
                    round(submitted_count / member_count * 100, 1) if member_count else 0.0
                ),
                "renamed_by_name": renamed_names.get(g.renamed_by),
                # F7：完成率低在前（升序），平局按 seq —— 先平铺再统一排序
                "_sort": (round(submitted_count / member_count * 100, 1) if member_count else 0.0, g.seq),
                "members": _serialize_members_with_map(members, score_map),
            }
        )
    groups_out.sort(key=lambda x: x["_sort"])
    for g in groups_out:
        g.pop("_sort", None)

    return {
        "grouped": True,
        "summary": {
            "member_count": total_members,
            "submitted_count": total_submitted,
            "completion_rate": (
                round(total_submitted / total_members * 100, 1) if total_members else 0.0
            ),
        },
        "groups": groups_out,
    }
