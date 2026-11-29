"""作品互评业务服务层（docs/ARCH-2026-11-28-PEER-REVIEW.md §3.3）。

承载「互评分配 / 提交 / 解锁判定 / 失效补分 / 均分聚合」的全部业务逻辑与数据访问。
分层模式完全复刻 `services/ai_companion.py`：router 留在 `routers/homework.py`（薄路由），
本模块独立成文件 —— 互评有独立状态机（assigned→submitted→invalidated）与补分逻辑，
内聚性高，不应继续膨胀已 1500+ 行的 homework_service。

与 homework_service 的耦合只有一个方向的**运行期**调用：
- homework_service.submit（撤回重交）→ ``invalidate_reviews_of_submission``；
- homework_service.list_submissions / get_submission → ``peer_avg_score_map``。
- 反方向（本模块需要 ``check_teacher_assignment_access``）刻意做成**函数内延迟导入**：
  homework_service 在模块顶层 import 本模块，顶层互引会循环 import；两处调用点都在
  请求期执行，届时两个模块均已加载完毕，延迟导入零开销。

事务契约（约定 8，同 ``_discard_ai_grading`` 的 RBT-74）：``invalidate_reviews_of_submission``
与 ``_rebalance`` **不自行 commit**，由调用方（homework_service.submit / delete_peer_review）
在同一事务内统一提交 —— 补分与触发操作同生共死。

状态机与解锁/补分口径见设计 §1.4（跨文件唯一真源，含 QA 复审修订 2026-11-28）：
- ``assigned → submitted``；教师删除恶意互评 → ``invalidated``；学生撤回重交时指向
  该作品的已提交行**复活**回 assigned（评审者重新评审新版内容）。补分优先复活既有
  失效行（唯一约束下复用失效对的唯一方式），无配对可复活时才新插 assigned 行；
- 解锁判定：该学生名下**未被失效的**任务行（status ∈ {assigned, submitted}）数量 > 0
  且**全部** submitted，未解锁 → 409；
- 补分两边同时补（reviewer 缺口 + 作品收评缺口，两步独立执行），可用参与者不足时
  尽力而为并记 warning。

增量补分配（supplement round，docs/ARCH-2026-11-29-PEER-REVIEW-SUPPLEMENT.md）：
- ``assign_peer_reviews`` **幂等化**：已有分配时不再 409，而是把分配后才提交的学生
  纳入本轮（补分配）；无新学生时 200 幂等返回；
- ``is_supplement`` 标记追加义务：解锁核算**只统计 False** 的行 —— 给已完成者追加的
  补评任务（True）不回锁；迟交学生「评别人」的任务（False）计入其解锁门槛。
"""
import logging
import random
from collections import Counter
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit, batch_student_map
from app.constants import (
    PEER_REVIEW_COMMENT_MAX_CHARS,
    PEER_REVIEW_N_DEFAULT,
    PEER_REVIEW_N_MAX,
    PEER_REVIEW_N_MIN,
    PEER_REVIEW_SCORE_MAX,
    PEER_REVIEW_SCORE_MIN,
)
from app.models import Assignment, PeerReview, Student, Submission
from app.pagination import paginate
from app.permissions import get_student_by_account
from app.utils import normalize_page, to_dict

logger = logging.getLogger("teachhub.peer_review")

# 状态常量（模型列的自由字符串在此收口，避免散落字面量）
STATUS_ASSIGNED = "assigned"
STATUS_SUBMITTED = "submitted"
STATUS_INVALIDATED = "invalidated"
_EFFECTIVE_STATUSES = (STATUS_ASSIGNED, STATUS_SUBMITTED)


# ---------------- 私有辅助 ----------------
def _check_teacher_access(db: Session, user, assignment: Assignment) -> None:
    """教师侧访问校验（延迟导入避免循环 import，见模块 docstring）。

    口径与 homework 模块完全一致：班主任 ∪ 科任，或该作业创建者；管理员不受限。
    """
    from app.services.homework_service import check_teacher_assignment_access

    check_teacher_assignment_access(db, user, assignment)


def _clamp_peer_score(value) -> int:
    """互评分数钳位：非法类型 400、越界钳 0~100（仿 ``utils.clamp_points`` 风格）。

    与 ``clamp_points`` 的分工：本函数是 PeerReview 专用钳位（区间 0~100），刻意**不**
    修改 ``clamp_points`` 本体 —— 那是表现积分（±100）的唯一真源，两者语义不同。

    Raises:
        HTTPException: 400 —— `score` 缺失 / 非整数（防御性：schema 已做类型校验，
            走到这里说明有人绕过 schema 直接调 service 或前端传了畸形值）。
    """
    if value is None:
        raise HTTPException(status_code=400, detail="请填写互评评分")
    if isinstance(value, bool):  # bool 是 int 子类，True 会被当成 1 分写库
        raise HTTPException(status_code=400, detail="评分必须是整数")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="评分必须是整数")
    return max(PEER_REVIEW_SCORE_MIN, min(PEER_REVIEW_SCORE_MAX, n))


def _get_student_or_404(db: Session, user) -> Student:
    """学生登录账号 → 学生档案；档案不存在（未建档/教师误入）404。

    🔴 退学生一并拦截（403）：与测验侧 ``common._student_self`` 的
    ``is_dropped_out`` 口径对齐 —— 退学生不应继续提交互评、查看收评或浏览任务。
    本函数是学生侧 3 个端点（mine / submit / received）的**唯一**档案收口，拦这里即全拦。
    """
    stu = get_student_by_account(db, user)
    if not stu:
        raise HTTPException(status_code=404, detail="学生档案不存在")
    if stu.is_dropped_out:
        raise HTTPException(status_code=403, detail="该学生已退学，无法参与互评")
    return stu


def _effective_rows(db: Session, assignment_id: int) -> list[PeerReview]:
    """某作业下全部**有效**互评行（status ∈ {assigned, submitted}，invalidated 不计）。"""
    return (
        db.query(PeerReview)
        .filter(
            PeerReview.assignment_id == assignment_id,
            PeerReview.status.in_(_EFFECTIVE_STATUSES),
        )
        .all()
    )


def _peer_review_n_of(assignment: Assignment) -> int:
    """该作业配置的互评份数（未配置时回落默认值；仅 rebalance/展示兜底用）。"""
    if assignment.peer_review_n:
        return assignment.peer_review_n
    return PEER_REVIEW_N_DEFAULT


def _participants(db: Session, assignment: Assignment) -> tuple[list[Student], dict[int, Submission]]:
    """互评参与者：该作业下发班级、在籍（未退学）、已有 Submission 的学生，按 id 升序。

    返回 ``(participants, sub_by_student)``。跨班提交等异常数据的 Submission 不参与
    （提交者不在下发班级 ⇒ 无作品可被评，也不分配互评任务，公平性对称 —— PRD D6）。
    """
    subs = (
        db.query(Submission)
        .filter(Submission.assignment_id == assignment.id)
        .order_by(Submission.id)
        .all()
    )
    sub_by_student = {s.student_id: s for s in subs}
    if not sub_by_student:
        return [], {}
    participants = (
        db.query(Student)
        .filter(
            Student.id.in_(sub_by_student.keys()),
            Student.class_id == assignment.class_id,
            Student.is_dropped_out.is_(False),
        )
        .order_by(Student.id)
        .all()
    )
    return participants, sub_by_student


def _effective_n_for(n: int, participant_count: int) -> int:
    """有效份数：``min(N, 参与人数 - 1)``（降级策略，用户拍板 —— 设计 §1.3）。"""
    return min(n, max(participant_count - 1, 0))


def _revive_row(row: PeerReview) -> None:
    """把一条失效行复活为待完成（assigned）：清空评分痕迹，评审者需对新内容重新评审。"""
    row.status = STATUS_ASSIGNED
    row.score = None
    row.comment = None
    row.submitted_at = None


def _rebalance(db: Session, assignment: Assignment, banned_pairs=None) -> None:
    """失效后的补分（同事务，**不 commit** —— 由调用方统一提交）。

    口径（设计 §1.4「补分两边同时补」+ QA 复审修订 2026-11-28）：

    1. **复活优先**：唯一约束 ``uq_peer_review_round`` 使 (reviewer, submission) 组合
       全局唯一 —— 复用失效对的唯一方式是**复活该行**（重置 assigned 并清空评分），
       而不是新插一行（撞键）。因此补分先在「已失效且不在禁复活名单内」的行里找配对，
       找不到才新插 assigned 行。
    2. **banned_pairs（禁复活配对）**：触发方明确不得复活的组合 ——
       教师删除恶意互评时为「被删的 (reviewer, submission)」（评审者换人，QA 验收 b）；
       撤回重交时为「更早已被教师删除的行」（删除原因对旧版成立、对新版同样成立，
       不因重交复活）。
    3. 步骤 1 补 reviewer 缺口，步骤 2 补作品收评缺口（两者按设计 §1.4 独立执行；
       步骤 2 优先挑尚有 reviewer 缺口的参与者，否则挑有效任务最少的参与者，
       保证作品侧缺口在有候选时**总能回填** —— QA 验收 c）。
    4. 可用参与者不足时尽力而为并记 warning，不报错、不阻断原操作。
    """
    banned_pairs = set(banned_pairs or ())
    participants, sub_by_student = _participants(db, assignment)
    k = len(participants)
    if k <= 2:
        # 有效参与人数不足以构成互评环：不补分（原分配本就不该存在/已无法维系）
        logger.warning(
            "作业 #%s 补分跳过：有效参与人数 %s 不足（≤2）", assignment.id, k
        )
        return
    n_eff = _effective_n_for(_peer_review_n_of(assignment), k)

    all_rows = (
        db.query(PeerReview)
        .filter(PeerReview.assignment_id == assignment.id)
        .all()
    )
    effective = [r for r in all_rows if r.status in _EFFECTIVE_STATUSES]
    reviewer_count = Counter(r.reviewer_student_id for r in effective)
    sub_count = Counter(r.submission_id for r in effective)
    # 有效占用的组合：不能再指向（唯一约束）
    occupied = {(r.reviewer_student_id, r.submission_id) for r in effective}
    # 可复活的失效行（不在禁复活名单内）：{(reviewer, submission): row}
    revivable = {
        (r.reviewer_student_id, r.submission_id): r
        for r in all_rows
        if r.status == STATUS_INVALIDATED
        and (r.reviewer_student_id, r.submission_id) not in banned_pairs
    }

    submission_ids = [sub_by_student[s.id].id for s in participants if s.id in sub_by_student]
    owner_of_sub = {
        sub_by_student[s.id].id: s for s in participants if s.id in sub_by_student
    }

    def _take(pair, row) -> None:
        """复活一条失效行并同步计数。"""
        _revive_row(row)
        occupied.add(pair)
        reviewer_count[pair[0]] += 1
        sub_count[pair[1]] += 1

    def _create(reviewer: Student, sid) -> None:
        """新插一条 assigned 行（仅用于无任何历史行的组合）并同步计数。

        is_supplement 口径（ARCH-2026-11-29 §3.4）：该评审者有效任务数已达 n_eff
        （首轮契约已满）时，本行是补分追加义务 → True（不回锁已完成者）；
        否则是其核心缺口 → False（计入解锁门槛）。
        """
        db.add(
            PeerReview(
                assignment_id=assignment.id,
                submission_id=sid,
                reviewer_student_id=reviewer.id,
                # 🔴 租户铁律：school_id 显式取被评作品的归属，禁止落 NULL
                school_id=sub_by_student[owner_of_sub[sid].id].school_id,
                status=STATUS_ASSIGNED,
                is_supplement=reviewer_count.get(reviewer.id, 0) >= n_eff,
            )
        )
        pair = (reviewer.id, sid)
        occupied.add(pair)
        reviewer_count[reviewer.id] += 1
        sub_count[sid] += 1

    touched_total = 0

    # ---- 步骤 1：补 reviewer 缺口 ----
    for reviewer in participants:
        need = n_eff - reviewer_count.get(reviewer.id, 0)
        own_sub_id = sub_by_student[reviewer.id].id if reviewer.id in sub_by_student else None
        while need > 0:
            # 1a 复活自己此前的失效行（优先指向收评缺口大的作品，顺带回填作品侧）
            mine = [
                (pair, row)
                for pair, row in revivable.items()
                if pair[0] == reviewer.id and pair[1] != own_sub_id
            ]
            if mine:
                mine.sort(key=lambda pr: (sub_count.get(pr[0][1], 0), pr[0][1]))
                pair, row = mine[0]
                del revivable[pair]
                _take(pair, row)
                touched_total += 1
                need -= 1
                continue
            # 1b 新分配：未占用且未禁的候选作品，优先收评缺口大者
            candidates = [
                sid
                for sid in submission_ids
                if sid != own_sub_id
                and (reviewer.id, sid) not in occupied
                and (reviewer.id, sid) not in banned_pairs
            ]
            if not candidates:
                logger.warning(
                    "作业 #%s 补分不完整：学生 #%s 仍缺 %s 份（可用作品不足，尽力而为）",
                    assignment.id, reviewer.id, need,
                )
                break
            candidates.sort(key=lambda sid: (sub_count.get(sid, 0), sid))
            _create(reviewer, candidates[0])
            touched_total += 1
            need -= 1

    # ---- 步骤 2：补作品收评缺口（有候选时总能回填 —— QA 验收 c） ----
    for sid in submission_ids:
        while sub_count.get(sid, 0) < n_eff:
            owner_id = owner_of_sub[sid].id
            cands = [
                p
                for p in participants
                if p.id != owner_id
                and (p.id, sid) not in occupied
                and (p.id, sid) not in banned_pairs
            ]
            if not cands:
                logger.warning(
                    "作业 #%s 补分不完整：作品 #%s 仍缺 %s 份收评（可用评审者不足，尽力而为）",
                    assignment.id, sid, n_eff - sub_count.get(sid, 0),
                )
                break
            # 优先复活/指派尚有 reviewer 缺口的参与者（配对回填，不放大总量）；
            # 否则挑有效任务最少的参与者（设计 §1.4 步骤 2：补一位未评过它的参与者）
            cands.sort(
                key=lambda p: (
                    0 if reviewer_count.get(p.id, 0) < n_eff else 1,
                    reviewer_count.get(p.id, 0),
                    p.id,
                )
            )
            picked = None
            for p in cands:
                pair = (p.id, sid)
                if pair in revivable:
                    row = revivable.pop(pair)
                    _take(pair, row)
                    picked = p
                    break
            if picked is None:
                _create(cands[0], sid)
            touched_total += 1

    if touched_total:
        logger.info("作业 #%s 补分完成：复活/新增 %s 条 assigned 行", assignment.id, touched_total)


def _ensure_unlocked(db: Session, student_id: int, assignment_id: int) -> dict:
    """解锁判定（实时计算，无缓存 —— 设计 §1.4 防逃逸）：未解锁抛 409。

    判据：该学生在**该作业**下未被失效的任务行数量 > 0 且全部 submitted。
    返回进度 ``{done, total}`` 供调用方复用。
    """
    rows = (
        db.query(PeerReview)
        .filter(
            PeerReview.assignment_id == assignment_id,
            PeerReview.reviewer_student_id == student_id,
            PeerReview.status.in_(_EFFECTIVE_STATUSES),
            # 🔴 补评行（is_supplement）不计入解锁门槛（ARCH-2026-11-29 §3.3）：
            # 给已完成者追加的补评任务不得把他们重新锁上。
            PeerReview.is_supplement.is_(False),
        )
        .all()
    )
    total = len(rows)
    done = sum(1 for r in rows if r.status == STATUS_SUBMITTED)
    if total == 0 or done < total:
        if total == 0:
            opened = (
                db.query(PeerReview.id)
                .filter(PeerReview.assignment_id == assignment_id)
                .first()
            )
            if opened:
                # 方案 A 文案修正：分配后才提交的学生（未纳入本轮）不再误报「未开启互评」
                detail = (
                    "本轮互评分配已完成，你的提交未纳入本轮分配；"
                    "请提醒教师再次点击「发起分配」补充分配"
                )
            else:
                detail = "互评未解锁：暂无分配给你的互评任务（可能该作业未开启互评）"
        else:
            detail = f"互评未解锁：需先完成全部互评任务才能查看（已完成 {done}/{total}）"
        raise HTTPException(status_code=409, detail=detail)
    return {"done": done, "total": total}


def peer_avg_for_student(db: Session, submission_id: int, student_id: int) -> float | None:
    """学生视角的互评均分：**未解锁返回 None**（不抛 409）。

    供 ``homework_service.get_submission`` 搭车返回 ``peer_avg_score`` 用 —— 明细一律走
    ``received_peer_reviews`` 的 409 闸口，本函数只负责「均分要不要给」：
    学生在所属作业下完成全部互评任务 ⇒ 返回均分；否则 None（前端显示「暂无」）。
    教师侧不受解锁限制（直接用 ``peer_avg_score_map``）。
    """
    sub = db.get(Submission, submission_id)
    if not sub:
        return None
    rows = (
        db.query(PeerReview)
        .filter(
            PeerReview.assignment_id == sub.assignment_id,
            PeerReview.reviewer_student_id == student_id,
            PeerReview.status.in_(_EFFECTIVE_STATUSES),
            # 与 _ensure_unlocked 同口径：补评行不计入解锁核算（ARCH-2026-11-29 §3.3）
            PeerReview.is_supplement.is_(False),
        )
        .all()
    )
    if not rows or any(r.status != STATUS_SUBMITTED for r in rows):
        return None
    return peer_avg_score_map(db, [submission_id]).get(submission_id)


def peer_avg_score_map(db: Session, submission_ids: list[int]) -> dict[int, float]:
    """互评均分聚合（仅 status=submitted），``{submission_id: round(avg, 1)}``。

    列表页一次 ``GROUP BY`` 批量查询，无 N+1；无有效互评的提交不出现在 map 中
    （调用方取 ``map.get(sid)`` 得 None，前端显示「暂无」）。均分是**动态推导值**，
    不落列、绝不写 ``Submission.score``（教师终评零侵入 —— 铁律 4）。
    """
    ids = [i for i in (submission_ids or []) if i is not None]
    if not ids:
        return {}
    rows = (
        db.query(PeerReview.submission_id, func.avg(PeerReview.score))
        .filter(
            PeerReview.submission_id.in_(ids),
            PeerReview.status == STATUS_SUBMITTED,
            PeerReview.score.isnot(None),
        )
        .group_by(PeerReview.submission_id)
        .all()
    )
    return {sid: round(float(avg), 1) for sid, avg in rows if avg is not None}


# ---------------- 教师侧 ----------------
def assign_peer_reviews(db: Session, assignment_id: int, payload: dict, user) -> dict:
    """教师发起互评分配（随机环形错位，固定种子可重现 —— 设计 §1.3）。

    **幂等化（ARCH-2026-11-29 §3.1）**：该作业已有分配时不再 409，而是进入
    ``_supplement_assign`` 增量补分配——把分配后才提交的学生纳入本轮；
    没有新学生时 200 幂等返回。首轮分配逻辑原样保留。

    - 409：参与人数不足（≤2 人已提交）/ 并发双击撞唯一约束；
    - N 降级：N_eff = min(N, 参与人数 - 1)；
    - 性质：每 reviewer 恰好 N_eff 份（不含本人）、每作品恰好收 N_eff 份、环形覆盖
      整班无小圈子；``random.Random(f"peer-review:{assignment_id}")`` 固定种子保证
      同一作业的分配结果可重现（审计留痕）；
    - ``uq_peer_review_round`` 唯一约束兜底并发双击（撞键转 409）。

    Returns:
        ``{assigned, reviewers, per_submission, effective_n, downgraded}``；
        补分配路径另含 ``{supplemented, new_students, message}``。
    """
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    _check_teacher_access(db, user, a)

    n = payload.get("n")
    if n is None:
        n = PEER_REVIEW_N_DEFAULT
    if isinstance(n, bool):
        raise HTTPException(status_code=400, detail="互评份数必须是整数")
    try:
        n = int(n)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="互评份数必须是整数")
    if not PEER_REVIEW_N_MIN <= n <= PEER_REVIEW_N_MAX:
        raise HTTPException(
            status_code=400,
            detail=f"互评份数须在 {PEER_REVIEW_N_MIN}~{PEER_REVIEW_N_MAX} 之间",
        )

    # 分配轮次判定（约定 2）：以「该 assignment 下存在 peer_reviews 行」为准。
    # 🔴 预检必须 skip_tenant_filter（与 _find_excellent_of_submission 同口径）：
    # 唯一约束是全局的，NULL/他校归属的历史行租户过滤看不见，预检放行后 INSERT
    # 照样撞键，用户会拿到无法自救的 409「数据冲突」。
    existing_rows = (
        db.query(PeerReview)
        .execution_options(skip_tenant_filter=True)
        .filter(PeerReview.assignment_id == assignment_id)
        .all()
    )
    if existing_rows:
        # 幂等化：已有分配 → 增量补分配（ARCH-2026-11-29 §3.2）
        return _supplement_assign(db, a, n, user, existing_rows)

    participants, sub_by_student = _participants(db, a)
    k = len(participants)
    if k <= 2:
        raise HTTPException(
            status_code=409, detail="参与互评的学生不足，至少需要 3 人已提交"
        )

    n_eff = _effective_n_for(n, k)
    # 固定种子洗牌：对同一 assignment 可重现（一期只有一轮，重算一致即可审计）
    order = list(participants)
    random.Random(f"peer-review:{assignment_id}").shuffle(order)

    rows = []
    for i, reviewer in enumerate(order):
        for j in range(1, n_eff + 1):
            target = order[(i + j) % k]
            tsub = sub_by_student[target.id]
            rows.append(
                PeerReview(
                    assignment_id=assignment_id,
                    submission_id=tsub.id,
                    reviewer_student_id=reviewer.id,
                    # 🔴 租户铁律：显式取被评作品的 school_id（超管上下文不落 NULL）
                    school_id=tsub.school_id,
                    status=STATUS_ASSIGNED,
                    # 首轮分配全部是核心义务（is_supplement 默认 False）
                )
            )
    db.add_all(rows)
    a.peer_review_n = n  # 存配置值（非降级后的 N_eff），降级由 N_eff 动态推导
    audit(
        db,
        user,
        "assign_peer_reviews",
        target=f"作业#{assignment_id}",
        detail=f"发起互评：N={n}，{k} 人参与，每人 {n_eff} 份",
        class_id=a.class_id,
    )
    try:
        db.commit()
    except IntegrityError:
        # 并发兜底：教师双击时两个请求都可能通过预检，唯一约束拦下第二个；
        # 幂等化后第二次点击本应无害，撞键说明两请求同时在写 —— 刷新重试即可
        db.rollback()
        raise HTTPException(status_code=409, detail="本次操作与并发请求冲突，请刷新后重试")
    return {
        "assigned": n_eff * k,
        "reviewers": k,
        "per_submission": n_eff,
        "effective_n": n_eff,
        "downgraded": n_eff < n,
    }


def _supplement_assign(
    db: Session, a: Assignment, n: int, user, existing_rows: list[PeerReview]
) -> dict:
    """增量补分配（ARCH-2026-11-29 §3.2）：把分配后才提交的学生纳入本轮。

    对每个新学生 X（已提交、在籍、本班，但无任何首轮任务行）：

    1. X **评别人**（``is_supplement=False``，X 的核心义务）：从现时点参与者作品池
       挑 ``n_x_eff = min(n, |P|-1)`` 份，优先收评数最少的作品（顺带平衡全班收评数）；
    2. **X 的作品找补评人**（``is_supplement=True``）：候选 =
       「首轮任务行非空且全部 submitted」的参与者 —— 绝不选未完成者（不推迟任何人的
       解锁）；按现有补评行数升序挑选；候选不足尽力而为，0 人时该作品本轮不补评。

    固定种子可重现；banned（失效行）组合不复活不复用；school_id 显式取作品归属。
    """
    participants, sub_by_student = _participants(db, a)
    k = len(participants)
    base = {
        "reviewers": k,
        "per_submission": n,
        "effective_n": min(n, max(k - 1, 0)),
        "downgraded": min(n, max(k - 1, 0)) < n,
        "supplemented": 0,
        "new_students": 0,
    }
    if k <= 2:
        return {**base, "assigned": 0, "message": "已提交人数不足（≤2），无法补充分配"}

    first_round_reviewers = {
        r.reviewer_student_id for r in existing_rows if not r.is_supplement
    }
    new_students = [p for p in participants if p.id not in first_round_reviewers]
    if not new_students:
        return {
            **base,
            "assigned": 0,
            "message": "没有新提交的学生需要补充分配",
        }

    effective = [r for r in existing_rows if r.status in _EFFECTIVE_STATUSES]
    reviewer_count = Counter(r.reviewer_student_id for r in effective)
    sub_count = Counter(r.submission_id for r in effective)
    # 全量行的 (reviewer, submission) 都视为占用：失效行物理存在，同组合 INSERT 必撞键
    occupied = {(r.reviewer_student_id, r.submission_id) for r in existing_rows}
    # 失效组合不复活不复用（与 _rebalance 的 banned_pairs 口径一致）
    banned_pairs = {
        (r.reviewer_student_id, r.submission_id)
        for r in existing_rows
        if r.status == STATUS_INVALIDATED
    }

    # 可为迟交者作品补评的候选：首轮任务非空且全部 submitted（不推迟任何人的解锁）
    first_rows_by_reviewer: dict[int, list[PeerReview]] = {}
    for r in effective:
        if not r.is_supplement:
            first_rows_by_reviewer.setdefault(r.reviewer_student_id, []).append(r)
    supplement_load = Counter(r.reviewer_student_id for r in effective if r.is_supplement)
    eligible_supplementers = [
        p
        for p in participants
        if p.id in first_rows_by_reviewer
        and all(r.status == STATUS_SUBMITTED for r in first_rows_by_reviewer[p.id])
    ]
    eligible_supplementers.sort(key=lambda p: (supplement_load.get(p.id, 0), p.id))

    n_x_eff = _effective_n_for(n, k)
    rng = random.Random(f"peer-review-supp:{a.id}:{len(existing_rows)}")

    added_tasks = 0
    added_supplements = 0
    shortfall = 0
    for x in new_students:
        # ① X 评别人（核心义务）：优先收评数最少的作品，banned/占用组合排除
        others = [p for p in participants if p.id != x.id]
        rng.shuffle(others)
        others.sort(key=lambda p: (sub_count.get(sub_by_student[p.id].id, 0), p.id))
        for target in others[:n_x_eff]:
            tsub = sub_by_student[target.id]
            db.add(
                PeerReview(
                    assignment_id=a.id,
                    submission_id=tsub.id,
                    reviewer_student_id=x.id,
                    school_id=tsub.school_id,
                    status=STATUS_ASSIGNED,
                    is_supplement=False,
                )
            )
            occupied.add((x.id, tsub.id))
            reviewer_count[x.id] += 1
            sub_count[tsub.id] += 1
            added_tasks += 1

        # ② X 的作品找补评人（追加义务，不回锁）
        x_sub = sub_by_student[x.id]
        need = n_x_eff
        for z in eligible_supplementers:
            if need <= 0:
                break
            if z.id == x.id or (z.id, x_sub.id) in occupied or (z.id, x_sub.id) in banned_pairs:
                continue
            db.add(
                PeerReview(
                    assignment_id=a.id,
                    submission_id=x_sub.id,
                    reviewer_student_id=z.id,
                    school_id=x_sub.school_id,
                    status=STATUS_ASSIGNED,
                    is_supplement=True,
                )
            )
            occupied.add((z.id, x_sub.id))
            reviewer_count[z.id] += 1
            sub_count[x_sub.id] += 1
            supplement_load[z.id] += 1
            added_supplements += 1
            need -= 1
        shortfall += need

    audit(
        db,
        user,
        "assign_peer_reviews",
        target=f"作业#{a.id}",
        detail=(
            f"补充分配：{len(new_students)} 名新提交学生各 {n_x_eff} 份任务，"
            f"作品补评 {added_supplements} 份"
        ),
        class_id=a.class_id,
    )
    try:
        db.commit()
    except IntegrityError:
        # 并发兜底：两个补分配请求同时通过预检，唯一约束拦下第二个
        db.rollback()
        raise HTTPException(status_code=409, detail="本次补分配与并发操作冲突，请刷新后重试")
    message = None
    if shortfall:
        message = (
            f"部分作品补评不足（缺 {shortfall} 份）：已完成首轮互评的学生不足，"
            "可稍后再次点击发起分配"
        )
    return {
        **base,
        "assigned": added_tasks,
        "supplemented": added_supplements,
        "new_students": len(new_students),
        "message": message,
    }


def list_assignment_peer_reviews(
    db: Session, assignment_id: int, user, page: int, page_size: int
) -> dict:
    """教师查看该作业的互评明细（reviewer 实名 + 被评学生名），paginate 分页。"""
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    _check_teacher_access(db, user, a)

    page, page_size = normalize_page(page, page_size)
    # 🔴 select() 而非 db.query()：paginate 只收 select()（RBT-68）
    stmt = (
        select(PeerReview)
        .where(PeerReview.assignment_id == assignment_id)
        .order_by(PeerReview.id.desc())
    )
    rows, total = paginate(db, stmt, page, page_size)

    reviewer_map = batch_student_map(db, [r.reviewer_student_id for r in rows])
    sub_rows = (
        db.query(Submission.id, Submission.student_id)
        .filter(Submission.id.in_([r.submission_id for r in rows]))
        .all()
        if rows
        else []
    )
    sub_owner = {sid: stu_id for sid, stu_id in sub_rows}
    student_map = batch_student_map(db, list(sub_owner.values()))
    items = []
    for r in rows:
        d = to_dict(r)
        info = reviewer_map.get(r.reviewer_student_id)
        d["reviewer_name"] = info["name"] if info else None
        owner_info = student_map.get(sub_owner.get(r.submission_id))
        d["student_name"] = owner_info["name"] if owner_info else None
        items.append(d)
    return {"items": items, "total": total}


def peer_review_progress(db: Session, assignment_id: int, user) -> dict:
    """教师互评进度看板（F8）：完成率、未完成名单、每份作品的收评数。"""
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    _check_teacher_access(db, user, a)

    rows = _effective_rows(db, assignment_id)
    by_reviewer: dict[int, list[PeerReview]] = {}
    for r in rows:
        by_reviewer.setdefault(r.reviewer_student_id, []).append(r)
    total_reviewers = len(by_reviewer)
    done_reviewers = sum(
        1
        for rs in by_reviewer.values()
        if rs and all(r.status == STATUS_SUBMITTED for r in rs)
    )
    completion_rate = round(done_reviewers / total_reviewers * 100, 1) if total_reviewers else 0.0

    reviewer_map = batch_student_map(db, list(by_reviewer.keys()))
    pending = [
        {
            "id": rid,
            "name": (reviewer_map.get(rid) or {}).get("name"),
            "done": sum(1 for r in rs if r.status == STATUS_SUBMITTED),
            "total": len(rs),
        }
        for rid, rs in by_reviewer.items()
        if not all(r.status == STATUS_SUBMITTED for r in rs)
    ]
    pending.sort(key=lambda p: (p["id"] or 0))

    # 每份作品的收评数（submitted 口径）：覆盖全部提交，未被评到的 received=0
    subs = (
        db.query(Submission.id)
        .filter(Submission.assignment_id == assignment_id)
        .order_by(Submission.id)
        .all()
    )
    received = Counter(
        r.submission_id for r in rows if r.status == STATUS_SUBMITTED
    )
    per_submission = [
        {"submission_id": sid, "received": received.get(sid, 0)}
        for (sid,) in subs
    ]

    # 晚于分配提交的学生（方案 A，ARCH-2026-11-29 §3.5）：当前已提交但在首轮分配
    # 池之外 —— 用**全量行**统计首轮评审者（仅剩失效行的首轮评审者不算晚交）。
    all_rows = (
        db.query(PeerReview)
        .filter(PeerReview.assignment_id == assignment_id)
        .all()
    )
    first_round_reviewers = {
        r.reviewer_student_id for r in all_rows if not r.is_supplement
    }
    participants, _ = _participants(db, a)
    late = [p for p in participants if p.id not in first_round_reviewers]
    late_map = batch_student_map(db, [p.id for p in late]) if late else {}
    late_submitted = [
        {"id": p.id, "name": (late_map.get(p.id) or {}).get("name")} for p in late
    ]
    return {
        "total_reviewers": total_reviewers,
        "done_reviewers": done_reviewers,
        "completion_rate": completion_rate,
        "pending": pending,
        "per_submission": per_submission,
        "late_submitted": late_submitted,
    }


def list_submission_peer_reviews(db: Session, submission_id: int, user) -> dict:
    """教师查看单份提交的全部互评（含均分；含 invalidated 行便于审计追溯）。"""
    s = db.get(Submission, submission_id)
    if not s:
        raise HTTPException(status_code=404, detail="提交不存在")
    a = db.get(Assignment, s.assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    _check_teacher_access(db, user, a)

    rows = (
        db.query(PeerReview)
        .filter(PeerReview.submission_id == submission_id)
        .order_by(PeerReview.id.desc())
        .all()
    )
    reviewer_map = batch_student_map(db, [r.reviewer_student_id for r in rows])
    items = []
    for r in rows:
        d = to_dict(r)
        info = reviewer_map.get(r.reviewer_student_id)
        d["reviewer_name"] = info["name"] if info else None
        items.append(d)
    avg_map = peer_avg_score_map(db, [submission_id])
    return {"items": items, "peer_avg_score": avg_map.get(submission_id)}


def delete_peer_review(db: Session, peer_review_id: int, user) -> dict:
    """教师删除恶意/敷衍互评：软失效（status→invalidated）+ 同事务补分。

    已失效的行重复删除幂等 200（不重复补分）；物理不删除，保留审计追溯。
    """
    row = db.get(PeerReview, peer_review_id)
    if not row:
        raise HTTPException(status_code=404, detail="互评记录不存在")
    a = db.get(Assignment, row.assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    _check_teacher_access(db, user, a)

    if row.status != STATUS_INVALIDATED:
        row.status = STATUS_INVALIDATED
        # 补分与删除**同一事务**（不额外 commit，铁律 6）。
        # 🔴 禁复活配对 = 被删的 (reviewer, submission)（QA 验收 b）：不得把同一位
        # 评审者复活回该作品，作品侧缺口由 _rebalance 换人补足。
        _rebalance(
            db,
            a,
            banned_pairs={(row.reviewer_student_id, row.submission_id)},
        )
        audit(
            db,
            user,
            "delete_peer_review",
            target=f"互评#{peer_review_id}",
            detail=f"删除作业#{a.id}的互评并自动补分",
            class_id=a.class_id,
        )
        db.commit()
    return {"ok": True}


def invalidate_reviews_of_submission(db: Session, submission_id: int) -> int:
    """学生撤回重交该作品时的互评处理（QA 复审修订方案 a：**复活**而非失效补新）。

    口径：
    - 该作品收到的**已提交**互评行 → 复活（status→assigned，清空 score/comment/
      submitted_at）：互评是对某一版作品内容的评价，重交后不再成立，但评审者对该
      作品的**任务本身仍然成立**（唯一约束下复活是复用该配对的唯一方式）——
      评审者需对新版内容重新评审，作品侧收评缺口由此**必然可回填**
      （评审者重交互评后 received 明细与均分恢复，QA 验收 a/c）。
    - 更早已被失效的行（多为教师删除恶意互评）**不复活**：删除原因对旧版成立、
      对新版同样成立 —— 作为 ``banned_pairs`` 传入 ``_rebalance``，由换人补缺口。
    - 🔴 事务契约（约定 8，同 ``_discard_ai_grading`` 的 RBT-74）：本函数**不自行
      commit**，由调用方 ``homework_service.submit`` 在同一事务内统一提交。

    Returns:
        复活（重置为 assigned）的行数；0 表示该作品没有已提交的互评。
    """
    rows = (
        db.query(PeerReview)
        .filter(
            PeerReview.submission_id == submission_id,
            PeerReview.status == STATUS_SUBMITTED,
        )
        .all()
    )
    already_invalid = (
        db.query(PeerReview)
        .filter(
            PeerReview.submission_id == submission_id,
            PeerReview.status == STATUS_INVALIDATED,
        )
        .all()
    )
    banned = {(r.reviewer_student_id, r.submission_id) for r in already_invalid}
    revived = 0
    for r in rows:
        _revive_row(r)
        revived += 1
    sub = db.get(Submission, submission_id)
    if sub and (rows or already_invalid):
        # 🔴 该提交完全没有互评历史时**绝不进入 rebalance**：rebalance 以「有效任务
        # 数 < N_eff」判定缺口，0 行的提交会让全体参与者都被判缺 → 给一个从未开启
        # 互评的普通作业凭空造出一整轮分配（QA 回归实测踩坑）。撤回重交的提交必然
        # 早于分配轮存在，无互评历史 ⇒ 该作业本就未开启互评。
        a = db.get(Assignment, sub.assignment_id)
        if a:
            _rebalance(db, a, banned_pairs=banned)
    return revived


# ---------------- 学生侧 ----------------
def my_peer_reviews(db: Session, user) -> dict:
    """学生的互评任务列表（作者匿名：不含被评者姓名 —— 约定 7）。

    只返回**有效**行（invalidated 不展示），补评任务（is_supplement）一并展示并
    带 ``is_supplement`` 标记供前端渲染徽标；进度与解锁态**只统计首轮行**
    （补评不计入解锁门槛 —— ARCH-2026-11-29 §3.3）。
    """
    stu = _get_student_or_404(db, user)
    rows = (
        db.query(PeerReview)
        .filter(
            PeerReview.reviewer_student_id == stu.id,
            PeerReview.status.in_(_EFFECTIVE_STATUSES),
        )
        .order_by(PeerReview.id.desc())
        .all()
    )
    core_rows = [r for r in rows if not r.is_supplement]
    done = sum(1 for r in core_rows if r.status == STATUS_SUBMITTED)
    total = len(core_rows)
    progress = {
        "done": done,
        "total": total,
        "unlocked": total > 0 and done == total,
    }

    # 批量取作业与被评作品信息（无 N+1）；作品内容/附件用于匿名展示
    assign_ids = {r.assignment_id for r in rows}
    assigns = (
        {a.id: a for a in db.query(Assignment).filter(Assignment.id.in_(assign_ids)).all()}
        if assign_ids
        else {}
    )
    sub_ids = {r.submission_id for r in rows}
    subs = (
        {s.id: s for s in db.query(Submission).filter(Submission.id.in_(sub_ids)).all()}
        if sub_ids
        else {}
    )
    items = []
    for r in rows:
        a = assigns.get(r.assignment_id)
        s = subs.get(r.submission_id)
        items.append(
            {
                "id": r.id,
                "status": r.status,
                "score": r.score,
                "comment": r.comment,
                "assignment_id": r.assignment_id,
                "assignment_title": a.title if a else None,
                "deadline": a.deadline if a else None,
                "content": s.content if s else None,
                "filename": s.filename if s else None,
                "filepath": s.filepath if s else None,
                # 补评任务标记（前端渲染「补评任务」徽标；False 时前端不特殊展示）
                "is_supplement": bool(r.is_supplement),
                # 🔴 匿名口径：绝不返回被评者姓名/学号等任何身份线索
            }
        )
    return {"progress": progress, "items": items}


def submit_peer_review(db: Session, peer_review_id: int, payload: dict, user) -> dict:
    """学生提交互评：score 钳位 0~100、comment ≤1000 字；重复提交 409。

    权限：非本人任务 / 非本班 403；路径 id 不存在（含跨校不可见）404。
    """
    stu = _get_student_or_404(db, user)
    row = db.get(PeerReview, peer_review_id)
    if not row:
        raise HTTPException(status_code=404, detail="互评任务不存在")
    if row.reviewer_student_id != stu.id:
        raise HTTPException(status_code=403, detail="无权提交他人的互评任务")
    a = db.get(Assignment, row.assignment_id)
    if not a or a.class_id != stu.class_id:
        raise HTTPException(status_code=403, detail="无权访问其他班级的任务")
    if row.status == STATUS_SUBMITTED:
        raise HTTPException(status_code=409, detail="该互评任务已提交，请勿重复提交")
    if row.status == STATUS_INVALIDATED:
        raise HTTPException(status_code=409, detail="该互评任务已失效，请完成新分配的任务")

    score = _clamp_peer_score(payload.get("score"))
    comment = (payload.get("comment") or "").strip()
    if len(comment) > PEER_REVIEW_COMMENT_MAX_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"评语过长（最多 {PEER_REVIEW_COMMENT_MAX_CHARS} 字）",
        )

    row.status = STATUS_SUBMITTED
    row.score = score
    row.comment = comment or None
    row.submitted_at = datetime.now()
    audit(
        db,
        user,
        "submit_peer_review",
        target=f"互评#{peer_review_id}",
        detail=f"提交互评：{score} 分",
        class_id=a.class_id,
        student_id=row.reviewer_student_id,
    )
    db.commit()
    db.refresh(row)
    return to_dict(row)


def received_peer_reviews(db: Session, assignment_id: int, user) -> dict:
    """学生查看自己作品收到的互评（对被评者匿名：不含 reviewer 身份 —— 约定 7）。

    解锁判定**实时**进行（§1.4 防逃逸）：先完成全部分配份数才解锁；
    未解锁 / 该作业未开启互评 → 409（进度写进 detail 供前端展示）。
    """
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    stu = _get_student_or_404(db, user)
    # 判班用档案 class_id（与 submit_peer_review 同口径）：转班瞬间 User.class_id
    # 与档案可能短暂不同步，user 字段预判会出现「同一请求两处结论不一致」
    if a.class_id != stu.class_id:
        raise HTTPException(status_code=403, detail="无权访问其他班级的任务")

    _ensure_unlocked(db, stu.id, assignment_id)

    my_sub = (
        db.query(Submission)
        .filter(
            Submission.assignment_id == assignment_id,
            Submission.student_id == stu.id,
        )
        .first()
    )
    items = []
    peer_avg_score = None
    if my_sub:
        rows = (
            db.query(PeerReview)
            .filter(
                PeerReview.submission_id == my_sub.id,
                PeerReview.status == STATUS_SUBMITTED,
            )
            .order_by(PeerReview.submitted_at.asc(), PeerReview.id.asc())
            .all()
        )
        items = [
            {"score": r.score, "comment": r.comment, "submitted_at": r.submitted_at}
            for r in rows
        ]
        peer_avg_score = peer_avg_score_map(db, [my_sub.id]).get(my_sub.id)
    return {
        "peer_avg_score": peer_avg_score,
        "unlocked": True,
        "items": items,
    }
