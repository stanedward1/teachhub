"""作业提交平台业务服务层。

承载「作业任务 / 作业提交 / 点评 / 优秀作品 / 作品评论」的业务逻辑与数据访问。router
仅做路由声明、依赖注入、参数解析与结果返回。

性能约定（B2）：
- 列表分页统一走 ``app.pagination.paginate``（窗口函数单查询），消除原 ``q.count()``
  二次往返。
- 列表序列化中的班级名 / 创建者名 / 提交数 / 是否提交等取值改为一次批量查询，
  消除逐行 ``db.get`` 与逐行 ``count()`` 的 N+1；``attachments`` 关系用 ``selectinload``
  预加载，避免逐行懒加载。

约束：服务函数首参 ``db: Session``，可抛 ``HTTPException``；本模块不 import router。
"""
import logging
import os

from fastapi import HTTPException
from sqlalchemy import Select, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.audit import batch_student_avatar_map, batch_student_map, audit
from app.constants import SCORE_BANDS, segment_index
from app.pagination import paginate
from app.models import (
    AiGradingResult,
    Assignment,
    AssignmentAttachment,
    AssignmentGroup,
    Classroom,
    ExcellentWork,
    Student,
    Submission,
    SubmissionComment,
    User,
    WorkComment,
)
from app.models.ai import STATUS_PENDING, STATUS_SUCCESS
from app.permissions import (
    is_any_admin,
    ensure_class_operable,
    ensure_class_owner_or_admin,
    ensure_creator_or_admin,
    ensure_student_operable,
    get_student_avatar,
    get_student_by_account,
    get_teacher_class_ids,
)
from app.utils import normalize_page, to_dict
from app.uploads import ensure_upload_path, resolve_upload_path
from app.services.assignment_access import (
    check_teacher_assignment_access,
    display_score_rows,
)
from app.services import ai_grading
from app.services import group_service
from app.services import peer_review_service

logger = logging.getLogger("teachhub.homework")


# ---------------- 内部辅助 ----------------
# 优秀作品「互评」评论长度上限。`WorkComment.content` 是 Text（库层无上限），
# 若不在服务层挡，任意 id + 一兆字符串就能写进库（RBT-34）。
_WORK_COMMENT_MAX_CHARS = 1000


def _check_student_access(assignment: Assignment, user: User):
    if user.role == "student" and assignment.class_id != user.class_id:
        raise HTTPException(status_code=403, detail="无权访问该任务")


# check_teacher_assignment_access 已下沉至中立模块 app.services.assignment_access
# （见该模块 docstring：peer_review/group/ai_companion_teacher 顶层导入零循环风险）。
# 此处顶层导入即同名转发，既有调用点与测试不受影响 —— 唯一真源在 assignment_access。


def _ensure_submission_operable(db: Session, submission: Submission):
    """校验提交对应的学生是否可被教师操作（退学/毕业限制）。"""
    ensure_student_operable(db, submission.student_id)


def _attachments_out(a: Assignment) -> list:
    """把作业附件转成对外结构 [{id, filename, filepath}]。"""
    return [
        {"id": att.id, "filename": att.filename, "filepath": att.filepath}
        for att in a.attachments
    ]


# ---------------- 附件路径的归属校验（SEC-03） ----------------
# 背景：`submissions.filepath` / `attachments[].filepath` 都是**请求体直传**。
# `ensure_upload_path` 只保证「路径不逃出上传目录」，**不管这个文件是谁的**；而这些
# 路径落库后就是 `_remove_upload_files` 的删除目标 ⇒ 学生 B 把提交的 filepath 填成学生 A
# 的文件，再交一次新文件，就能让 A 的文件从磁盘消失（永久 404、不可恢复）。
# 学生能合法拿到他人文件名：`GET /api/homework/excellent`（本班优秀作品）与
# `GET /api/homework/assignments/{id}`（教师任务附件）都会下发 `to_dict()` 的整表列。
# 见 `docs/REVIEW-2026-11-17-OPT.md` SEC-03。


def _ensure_filepath_not_shared_for_submission(
    db: Session, filepath: str, student_id: int
) -> None:
    """学生提交附件：该路径不得已被**他人**引用（400）。

    两条禁令：
    1. 已被**其他学生**的提交引用 ⇒ 400（本缺陷的主体）；
    2. 已被任一**任务附件**引用 ⇒ 400（否则学生重交即可删掉教师下发的任务附件）。

    判据用 `skip_tenant_filter`：归属是**全局**性质（同一 `filepath` 指向磁盘上同一个
    文件），若只看本校，别校的同一路径仍可被顺手牵走 —— 而 `/uploads` 是静态直出的，
    文件名一旦外泄就跨校可用。同一学生自己在多份作业里复用同一路径**允许**
    （文件本就归他；删侧 `_remove_unreferenced_upload_files` 另有引用计数兜底）。
    """
    if not filepath:
        return
    if (
        db.query(Submission.id)
        .execution_options(skip_tenant_filter=True)
        .filter(Submission.filepath == filepath, Submission.student_id != student_id)
        .first()
    ):
        raise HTTPException(status_code=400, detail="该附件已被其他学生的作业提交使用，请重新上传")
    if (
        db.query(AssignmentAttachment.id)
        .execution_options(skip_tenant_filter=True)
        .filter(AssignmentAttachment.filepath == filepath)
        .first()
    ):
        raise HTTPException(status_code=400, detail="该附件属于教师的任务附件，不能作为作业提交")


def _ensure_filepath_not_shared_for_attachment(
    db: Session, filepath: str, assignment_id: int | None, allow_shared: bool = False
) -> None:
    """任务附件（`_sync_attachments`）：该路径不得已被**他人**引用（400）。

    与提交侧对称的两条禁令：
    1. 已被任一**学生提交**引用 ⇒ 400（否则教师侧成了同一删除链的另一个入口：
       把学生的提交附件挂到自己任务的附件里，删任务时连学生的作品一起删）；
    2. 已被**其他任务**的附件引用 ⇒ 400。

    ``allow_shared=True`` 豁免**仅第 2 条**（2026-12-02 任务复制专用）：复制本人任务
    到其他班时附件同路径复用——复制者即附件所有者，无借名删盘攻击面；共享后的删除
    安全由 ``_remove_unreferenced_upload_files`` 引用计数兜底。学生提交禁令**永不豁免**。

    `assignment_id is None` 表示新建任务（此时 `a.id` 尚未生成）⇒ 不豁免任何任务附件，
    即「已被任一任务引用就拒」。
    """
    if not filepath:
        return
    if (
        db.query(Submission.id)
        .execution_options(skip_tenant_filter=True)
        .filter(Submission.filepath == filepath)
        .first()
    ):
        raise HTTPException(status_code=400, detail="该附件已被学生的作业提交使用，不能作为任务附件")
    if allow_shared:
        return
    q = (
        db.query(AssignmentAttachment.id)
        .execution_options(skip_tenant_filter=True)
        .filter(AssignmentAttachment.filepath == filepath)
    )
    if assignment_id is not None:
        # 编辑任务时前端是「整行原样提交」（连带既有附件），必须豁免本任务自己的旧行
        q = q.filter(AssignmentAttachment.assignment_id != assignment_id)
    if q.first():
        raise HTTPException(status_code=400, detail="该附件已被其他任务使用，请重新上传")


def _filepath_referenced(db: Session, filepath: str) -> bool:
    """该上传路径是否**仍被任何业务行引用**（提交附件 / 任务附件）。

    🔴 必须 `skip_tenant_filter`：删盘不可逆，引用可能落在别校分区（跨校共用同一路径的
    历史数据，或本缺陷被利用后写下的脏行）。只看当前租户 ⇒ 删掉别校仍在用的文件，
    对方看到的是「库里有行、文件永久 404」，与 P0-A 同类不可逆。
    ⚠️ 只覆盖 `submissions` 与 `assignment_attachments`：班级日志图片走
    `classlog_service._encode_filepath`，教师写入，不参与「请求体自由填 filepath ⇒
    落库 ⇒ 删盘」这条链路，不构成引用源。
    """
    if not filepath:
        return False
    if (
        db.query(Submission.id)
        .execution_options(skip_tenant_filter=True)
        .filter(Submission.filepath == filepath)
        .first()
    ):
        return True
    return (
        db.query(AssignmentAttachment.id)
        .execution_options(skip_tenant_filter=True)
        .filter(AssignmentAttachment.filepath == filepath)
        .first()
    ) is not None


def _remove_upload_files(paths) -> None:
    """删除上传目录内的文件（失败静默，不阻断主流程）。

    🔴 路径一律经 `uploads.resolve_upload_path` 归一化并**约束在上传目录内**。
    历史实现直接 `os.path.join(settings.UPLOAD_DIR, p.lstrip("/").replace("/", os.sep))`：
    `lstrip("/")` 只挡前导斜杠、对 `..` 毫无防护，而这里的入参来自
    `submissions.filepath` / `attachments[].filepath`（**请求体可控**）⇒ 学生提交
    `../../x` 再重交换路径，就能删掉上传目录之外的任意文件
    （见 `docs/REVIEW-2026-09-25-code-audit.md` P0-A，已用探针实证）。

    另：用 `os.path.isfile` 而非 `os.path.exists` —— 目录永不进入 `os.remove`。
    """
    for p in paths or []:
        if not p:
            continue
        try:
            full = resolve_upload_path(p)
        except ValueError:
            logger.warning("跳过非法的附件路径，不删除：%r", p)
            continue
        try:
            if os.path.isfile(full):
                os.remove(full)
        except OSError:
            # 孤儿文件删不掉不影响业务正确性（库里的引用已经清空），
            # 但若不记录就永远不会有人发现磁盘在持续堆积 ⇒ 留一条 warning。
            logger.warning("清理孤儿附件失败，文件残留：%r", full, exc_info=True)


def _remove_unreferenced_upload_files(db: Session, paths) -> None:
    """`db.commit()` 成功后的删盘收尾：**只删已无任何行引用**的路径（SEC-03）。

    为什么非有不可：写入侧已由 `_ensure_filepath_not_shared_*` 拦住新脏数据，但删盘是
    **不可逆**的，还有两种合法/存量情形会误伤：
    - 同一学生把同一 `filepath` 用在多份作业里（写入侧有意允许，文件归他）—— 其中一份
      重交时，这个路径仍被另一份引用，不能删；
    - 修复前已被写下的脏行（他人提交指着同一个文件），删旧就会把受害者的文件带走。

    因此这里的默认偏向是「宁可留个垃圾文件，也不删仍在用的文件」：漏删只是占盘，
    误删是不可恢复的丢数据（受害者的提交/优秀作品永久 404）。
    """
    if not paths:
        return
    keep = [p for p in paths if p and _filepath_referenced(db, p)]
    if keep:
        logger.info("附件仍被其他记录引用，保留不删：%r", keep)
    _remove_upload_files([p for p in paths if p and p not in keep])


def _sync_attachments(
    db: Session, a: Assignment, attachments, allow_shared: bool = False
) -> list[str]:
    """同步作业附件（传入 [{filename, filepath}, ...]，整体替换旧附件）。

    **只收集待删文件，不删文件**：返回被移除附件的 `filepath` 列表，由调用方在
    `db.commit()` **成功之后**交给 `_remove_unreferenced_upload_files`（RBT-71）。理由：事务能回滚，
    `os.remove()` 不能 —— 先删文件再校验/提交，一旦后续任何一步 raise，记录回滚复原、
    文件却已物理消失，附件永久 404 且无日志。正确顺序的样板见
    `admin_service.delete_user` / `students_service.delete_student`（commit 后再删）。

    🔴 每个 `filepath` 都要先过 `ensure_upload_path`（非法 ⇒ **400**）：附件路径同样来自
    请求体，落库后会成为 `delete_assignment` / `_sync_attachments` 的删除目标
    （与 P0-A 同一条攻击链的另一个入口）；再过
    `_ensure_filepath_not_shared_for_attachment`（已被学生提交/其他任务引用 ⇒ **400**，
    SEC-03：否则教师侧就是「借别人的文件名删盘」的第二个入口）。

    ⚠️ 两处校验都在 `a.attachments` 被改动**之前**完成：校验抛错时本函数没有任何副作用
    （旧附件行仍在库里），调用方只需正常回滚。
    """
    items = [
        att
        for att in (attachments or [])
        if isinstance(att, dict) and att.get("filename") and att.get("filepath")
    ]
    for att in items:
        ensure_upload_path(att["filepath"])
        _ensure_filepath_not_shared_for_attachment(
            db, att["filepath"], a.id, allow_shared=allow_shared
        )
    new_paths = {att["filepath"] for att in items}
    removed = [att.filepath for att in a.attachments if att.filepath and att.filepath not in new_paths]
    a.attachments.clear()
    for att in items:
        a.attachments.append(
            AssignmentAttachment(filename=att["filename"], filepath=att["filepath"])
        )
    return removed


def _ai_grading_out(result: AiGradingResult | None, *, for_student: bool = False) -> dict | None:
    """把 AI 批改结果转成对外结构（无结果返回 None）。

    学生端不返回 `error`：失败原因可能含服务商回执等内部信息，
    且 PRD §6 F5 要求「处理中 / 失败不暴露内部状态」。
    """
    if result is None:
        return None
    data = {
        "status": result.status,
        "provider": result.provider,
        "model": result.model,
        "score": result.score,
        "summary": result.summary,
        "strengths": result.strengths,
        "improvements": result.improvements,
        "attachment_used": result.attachment_used,
        "is_excellent_candidate": bool(result.is_excellent_candidate),
        "excellent_reason": result.excellent_reason,
        "updated_at": result.updated_at or result.created_at,
    }
    if not for_student:
        data["error"] = result.error
    return data


def _ai_status_map(db: Session, submission_ids: list[int]) -> dict[int, dict]:
    """批量取 AI 批改状态：``{submission_id: {status, score, is_excellent_candidate}}``。

    一次查询覆盖整页，避免逐行查询造成 N+1；尚无批改结果的提交不出现在 map 中。
    """
    if not submission_ids:
        return {}
    rows = (
        db.query(
            AiGradingResult.submission_id,
            AiGradingResult.status,
            AiGradingResult.score,
            AiGradingResult.is_excellent_candidate,
        )
        # 跳过租户过滤：这里的 submission_ids 已由调用方按租户范围查出，
        # 而结果行按全局唯一的 submission_id 1:1 对应；带过滤会让归属异常的行
        # 显示成「未批改」（列表与详情口径不一致）。
        .execution_options(skip_tenant_filter=True)
        .filter(AiGradingResult.submission_id.in_(submission_ids))
        .all()
    )
    return {
        sid: {
            "status": status,
            "score": score,
            "is_excellent_candidate": bool(is_excellent_candidate),
        }
        for sid, status, score, is_excellent_candidate in rows
    }


def _discard_ai_grading(db: Session, submission_id: int) -> int:
    """作废某次提交的 AI 批改结果（学生重交后调用），**不自行 commit**。

    批改结果是**对某一版提交内容**的评价，重交后不再成立；
    留着会让师生误以为当前内容已被批改过。删除后教师可再次手动触发。

    🔴 为什么不再自带事务（RBT-74）：原实现是「delete + 内部 commit + except 里 rollback
    并只记日志」，而调用点 `submit()` 在**自己的 commit 之后**才调它 —— 于是「重交成功、
    作废失败」会静默留下上一版的批改结论，师生看到的仍是旧内容的评价。降级的恰是数据
    正确性。现在删除动作挂在调用方 session 上：重交与作废同生共死，要么都生效，要么
    一起回滚（学生看到重交失败，库里的内容与批改结果仍互相一致）。

    调用方契约：必须在同一事务内修改提交内容后立即调用，随后 `db.commit()`。
    返回删除的结果行数（0 表示本就没有旧结果）。
    """
    # 注意：ORM 的批量 delete/update **不受**租户过滤（`tenant.py` 只对 SELECT 注入），
    # 因此这里是全局按 submission_id 删除 —— 这正是我们要的（含归属异常的历史行）。
    # `synchronize_session=False`：本路径不加载 AiGradingResult 实体，无需回写 session。
    return (
        db.query(AiGradingResult)
        .filter(AiGradingResult.submission_id == submission_id)
        .delete(synchronize_session=False)
    )


# ---------------- AI 批改（教师手动触发，§F3） ----------------
def ai_grade_submission(db: Session, submission_id: int, user: User) -> dict:
    """教师手动批改**单份**提交（允许对已有结果重跑覆盖）。

    - 已有 `pending` 结果行 ⇒ 正在批改中，本次幂等空操作返回（`queued=0`），
      避免教师双击 / 多标签页重复外呼并重复预扣配额（批量入口已修同一类问题）。
    - 已有 `success` 结果行 ⇒ **照常重跑**（设计内能力，由前端二次确认把关）。

    Raises:
        HTTPException: 提交不存在 404；非本班且非创建者教师 403。
    """
    s = db.get(Submission, submission_id)
    if not s:
        raise HTTPException(status_code=404, detail="提交不存在")
    a = db.get(Assignment, s.assignment_id)
    check_teacher_assignment_access(db, user, a)

    # 幂等守卫：该提交已有 `pending` 结果行 ⇒ 正在批改中，本次为教师双击 / 多标签页
    # 造成的重复投递，直接空操作返回（不重复外呼、不重复预扣配额）。返回 200 而非 400
    # —— 这不是错误，是「已经在做了」。`success` 一律放行：允许按设计对已有结果重跑覆盖，
    # 前端对重批做二次确认（此处绝不做静默跳过，否则会剥夺教师重批能力）。
    row = (
        db.query(AiGradingResult)
        # 🔴 必须跳过租户过滤：`submission_id` 是**全局唯一**键，结果行的身份与租户无关。
        # 结果行 `school_id` 可能为 NULL 或属他校（历史脏数据），当前教师租户读不到 ⇒
        # 守卫失效 → 继续 `request_grading` → 被 `_apply_prewrite` 跳过（claimed=[]）→
        # 最终抛 400「无法发起批改」，而正确文案应是「该提交正在批改中，请稍候」。
        # 与 `ai_grading._apply_prewrite` / `_upsert_result` 的 skip 口径一致。
        .execution_options(skip_tenant_filter=True)
        .filter(AiGradingResult.submission_id == submission_id)
        .first()
    )
    if row is not None and row.status == STATUS_PENDING:
        return {
            "queued": 0,
            "skipped": 1,
            "already_graded": 0,
            "reason": "该提交正在批改中，请稍候",
        }

    outcome = ai_grading.request_grading(
        db, [submission_id], a.school_id if a else user.school_id
    )
    if outcome["queued"] == 0:
        raise HTTPException(status_code=400, detail=outcome["reason"] or "无法发起批改")
    audit(db, user, "ai_grade_submission", target=f"提交#{submission_id}")
    db.commit()
    return outcome


def _assignment_submission_ids(db: Session, assignment_id: int) -> list[int]:
    """取某作业下全部提交 id（按 id 升序），批量批改与进度查询共用。"""
    return [
        sid
        for (sid,) in db.query(Submission.id)
        .filter(Submission.assignment_id == assignment_id)
        .order_by(Submission.id)
        .all()
    ]


def _paginate_or_all(db: Session, stmt: Select, page: int | None, page_size: int | None):
    """列表分页双路径：传了 page/page_size 走分页，否则保持原全量行为。

    🔴 入参必须是 ``select()``，不能是 ``db.query(...)``（RBT-68 / RDB-63）：分页路径直接
    喂给 ``paginate``（它现在有类型断言），全量路径走 ``db.scalars``。
    """
    if page is not None or page_size is not None:
        # 分页路径：规范参数（page_size 上限 200，防 `?page_size=100000` 放大查询）
        page, page_size = normalize_page(page, page_size)
        rows, total = paginate(db, stmt, page, page_size)
    else:
        # 兼容路径：不传 page/page_size 时保持原全量行为与返回结构不变
        rows = list(db.scalars(stmt).all())
        total = len(rows)
    return rows, total


def ai_grade_assignment(db: Session, assignment_id: int, user: User) -> dict:
    """教师手动批改**整个作业**的全部提交（§F3 批量入口）。

    - 只批**尚无成功结果且未在批改中**的提交：已批改的、正在批改中的都跳过，
      避免重复点击白白消耗额度（后端非阻塞返回后前端按钮即复位，教师双击会二次
      投递 → 重复外呼 + 重复扣配额）；需要重批单份时走 `ai_grade_submission`。
    - 剩余额度不足时按额度截断，并在返回值里如实回报 `skipped`。

    Returns:
        ``{queued, skipped, already_graded, reason}``
    """
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    check_teacher_assignment_access(db, user, a)

    submission_ids = _assignment_submission_ids(db, assignment_id)
    if not submission_ids:
        return {"queued": 0, "skipped": 0, "already_graded": 0, "reason": "该作业暂无提交"}

    # 一次性取回 (submission_id, status)：既排除**已成功**的，也排除**正在批改中**
    # （pending）的。只剔除 success 时，教师双击会在首次请求非阻塞返回后二次投递，
    # 对同一份提交重复外呼并重复预扣配额（平台池默认 200 次/日，连点即可烧穿）。
    graded_ids: set[int] = set()
    inflight_ids: set[int] = set()
    for sid, status in (
        db.query(AiGradingResult.submission_id, AiGradingResult.status)
        # 🔴 必须跳过租户过滤（同单份守卫）：`submission_id` 全局唯一，结果行身份与租户
        # 无关。结果行 `school_id` 为 NULL 或属他校（历史脏数据）时，当前租户读不到 ⇒
        # 已 success 的脏归属行会被重新入队 → 重复外呼 + 重复占额度。
        .execution_options(skip_tenant_filter=True)
        .filter(
            AiGradingResult.submission_id.in_(submission_ids),
            AiGradingResult.status.in_((STATUS_SUCCESS, STATUS_PENDING)),
        )
        .all()
    ):
        (graded_ids if status == STATUS_SUCCESS else inflight_ids).add(sid)
    pending_ids = [
        sid
        for sid in submission_ids
        if sid not in graded_ids and sid not in inflight_ids
    ]
    if not pending_ids:
        reason = (
            "其余提交正在批改中，请稍候" if inflight_ids else "全部提交均已批改"
        )
        return {
            "queued": 0,
            "skipped": len(submission_ids),
            "already_graded": len(graded_ids),
            "reason": reason,
        }

    outcome = ai_grading.request_grading(db, pending_ids, a.school_id)
    if outcome["queued"] == 0:
        # 无法批改（开关关闭 / 无凭证 / 额度耗尽）时如实报错，不发审计
        raise HTTPException(status_code=400, detail=outcome["reason"] or "无法发起批改")

    audit(
        db,
        user,
        "ai_grade_assignment",
        target=f"作业#{assignment_id}",
        detail=f"AI 批改 {outcome['queued']} 份",
        class_id=a.class_id,
    )
    db.commit()
    return {
        "queued": outcome["queued"],
        "skipped": outcome["skipped"] + len(graded_ids) + len(inflight_ids),
        "already_graded": len(graded_ids),
        "reason": outcome["reason"],
    }


def ai_grade_progress(db: Session, assignment_id: int, user: User) -> dict:
    """查询**整份作业**的 AI 批改进度（前端轮询用）。

    与批量触发 `ai_grade_assignment` 复用**同一套权限判据**
    （`check_teacher_assignment_access`：本班教师或该作业创建者 / 管理员可读），不另写一套。
    纯聚合、无写操作、无外呼，可安全被前端每 2 秒轮询一次。

    `finished` 的语义是「**没有在跑的任务了**」（`pending == 0`），而**不是**
    「全部批改完」（`done == total`）：额度不足时只有部分提交被投递，其余会永远停在
    `ungraded`；若按 `done == total` 判断，进度条将永远到不了 100%，教师会误以为卡住。
    因此这里如实展示「还有 N 份未批改」，并在 `pending == 0` 时让前端停止轮询。

    Raises:
        HTTPException: 作业不存在 404；非本班且非创建者教师 403。
    """
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    check_teacher_assignment_access(db, user, a)

    submission_ids = _assignment_submission_ids(db, assignment_id)
    progress = ai_grading.progress_for_submissions(db, submission_ids)
    progress["finished"] = progress["pending"] == 0
    return progress


# ---------------- 作业任务 ----------------
def list_assignments(
    db: Session,
    class_id: int | None,
    user: User,
    page: int | None = None,
    page_size: int | None = None,
) -> dict:
    # 学生角色：预取学生档案，用于判断是否已提交
    stu = get_student_by_account(db, user) if user.role == "student" else None
    # 🔴 用 select() 而不是 db.query()（RBT-68）：分页路径要交给 paginate，它只收 select()
    stmt = select(Assignment)
    if user.role == "student":
        stmt = stmt.where(Assignment.class_id == user.class_id)
    elif user.role == "teacher":
        # 教师看自己负责班级的作业，外加**自己创建**的（「创建者保留管理权」）
        stmt = stmt.where(
            or_(
                Assignment.class_id.in_(get_teacher_class_ids(db, user.id)),
                Assignment.created_by == user.id,
            )
        )
    elif class_id:
        stmt = stmt.where(Assignment.class_id == class_id)

    # 预加载附件，避免逐行懒加载（N+1）
    stmt = stmt.options(selectinload(Assignment.attachments)).order_by(
        Assignment.created_at.desc(), Assignment.id.desc()
    )
    rows, total = _paginate_or_all(db, stmt, page, page_size)

    # 批量查询：班级名 / 创建者名 / 各作业提交数 / 当前学生已提交的作业，消除逐行 db.get 与 count
    assign_ids = [a.id for a in rows]
    class_ids = {a.class_id for a in rows if a.class_id}
    creator_ids = {a.created_by for a in rows if a.created_by}
    classes = (
        {c.id: c.name for c in db.query(Classroom.id, Classroom.name).filter(Classroom.id.in_(class_ids)).all()}
        if class_ids else {}
    )
    creators = (
        {u.id: u.name for u in db.query(User.id, User.name).filter(User.id.in_(creator_ids)).all()}
        if creator_ids else {}
    )
    sub_counts = (
        dict(
            db.query(Submission.assignment_id, func.count(Submission.id))
            .filter(Submission.assignment_id.in_(assign_ids))
            .group_by(Submission.assignment_id)
            .all()
        )
        if assign_ids else {}
    )
    my_submitted_ids = set()
    if stu and assign_ids:
        my_submitted_ids = {
            aid
            for (aid,) in db.query(Submission.assignment_id)
            .filter(
                Submission.assignment_id.in_(assign_ids),
                Submission.student_id == stu.id,
            )
            .all()
        }

    items = []
    for a in rows:
        d = to_dict(a)
        d["class_name"] = classes.get(a.class_id)
        d["creator_name"] = creators.get(a.created_by)
        d["attachment_count"] = len(a.attachments)
        d["submission_count"] = sub_counts.get(a.id, 0)
        if stu:
            d["my_submitted"] = a.id in my_submitted_ids
        items.append(d)
    return {"items": items, "total": total}


def get_assignment(db: Session, assignment_id: int, user: User) -> dict:
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    _check_student_access(a, user)
    check_teacher_assignment_access(db, user, a)
    d = to_dict(a)
    cls = db.get(Classroom, a.class_id)
    creator = db.get(User, a.created_by)
    d["class_name"] = cls.name if cls else None
    d["creator_name"] = creator.name if creator else None
    d["attachments"] = _attachments_out(a)
    # AI 学伴开关：搭车该端点返回（设计 §2.6.1 Q7，零新增端点、零额外往返 ——
    # HomeworkDetail.vue 本来就调它）。学生端据此控制学伴按钮显隐。
    # 🔴 下发值为「平台 AND 学校」合并值（docs/DESIGN-AI校级能力.md §3 D6）：
    # `is_school_ai_companion_enabled` 缺省开（无 school 级行 / `a.school_id` 为 None
    # 时恒 True），故无校级配置时合并值 ≡ 平台闸原值（行为不变）。只合平台值会导致
    # 「学生看得到按钮却提问 403」。
    # 🔴 `is_ai_companion_enabled` 内部必须走带 `skip_tenant_filter` 的 `get_global_setting`
    # （platform_settings 已实现）：学生请求带租户上下文，不加处理查全局配置
    # （`school_id IS NULL`）会**静默**落回 False 且不报错，表现为「超管开了但学生按钮
    # 死活不出现」。本字段对教师无害（同端点教师也可见，只是一个平台级布尔，不含任何
    # 学生数据/凭证），故无需按角色区分。
    from app.platform_settings import is_ai_companion_enabled
    from app.school_settings import is_school_ai_companion_enabled

    d["ai_companion_enabled"] = is_ai_companion_enabled(db) and is_school_ai_companion_enabled(db, a.school_id)
    return d


def create_assignment(
    db: Session,
    payload: dict,
    user: User,
    preserve_group_names: list[str] | None = None,
    allow_shared_attachments: bool = False,
) -> dict:
    title = (payload.get("title") or "").strip()
    content = (payload.get("content") or "").strip()
    if not title or not content:
        raise HTTPException(status_code=400, detail="标题和内容不能为空")
    class_id = payload.get("class_id")
    cls_row = db.get(Classroom, class_id)
    if not class_id or not cls_row:
        raise HTTPException(status_code=400, detail="请选择下发班级")
    # 毕业限制：毕业班级不可再布置作业
    ensure_class_operable(db, class_id)
    # 教师只能给自己负责的班级布置作业
    ensure_class_owner_or_admin(db, user, class_id, detail="只能给自己负责的班级布置作业")

    a = Assignment(
        title=title,
        description=payload.get("description", ""),
        content=content,
        deadline=payload.get("deadline"),
        created_by=user.id,
        class_id=class_id,
        # 租户归属必须显式继承班级：超管（school_id=None）上下文 before_flush
        # 不回填，落 NULL 会导致该作业对所有租户都不可见。
        school_id=cls_row.school_id,
        short_name=payload.get("short_name") or title,
    )
    # 新建作业时 `a.attachments` 为空 ⇒ pending 恒为空列表；仍走同一收尾，
    # 是为了让「文件只在提交成功后才删」在两条路径上口径一致（RBT-71）。
    pending = _sync_attachments(db, a, payload.get("attachments"), allow_shared=allow_shared_attachments)
    db.add(a)
    audit(db, user, "create_assignment", target=f"布置作业", class_id=class_id)
    db.commit()
    _remove_unreferenced_upload_files(db, pending)
    db.refresh(a)
    # 作业自动分组（docs/ARCH-2026-11-29-GROUPS.md §4）：仓库无草稿态，create 即发布，
    # 故在成功 commit 之后自动触发。auto_group 自含 commit；🔴 失败（含算法/写库异常）
    # 必须不影响作业创建 —— 异常兜底吞掉只记 warning，作业照常返回。
    try:
        group_service.auto_group(db, a, user, preserve_names=preserve_group_names)
    except Exception:
        logger.warning("作业 #%s 自动分组失败（不影响创建）", a.id, exc_info=True)
    d = to_dict(a)
    d["attachments"] = _attachments_out(a)
    return d


def update_assignment(db: Session, assignment_id: int, payload: dict, user: User) -> dict:
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    ensure_creator_or_admin(user, a.created_by, detail="只能编辑自己创建的任务")
    # 待删文件先暂存，`db.commit()` 成功之后才动磁盘（RBT-71）：
    # 本函数在附件同步之后还有 3 个 400/403 分支（目标班级不存在 / 已毕业 / 非自己带的班），
    # 而前端编辑弹窗是「整行原样提交」（附带 attachments）。先前先删文件再校验 ⇒
    # 教师同时把班级填成一个非法 id，就会服务端删掉旧附件、再收到 400。
    pending: list[str] = []
    for field in ("title", "description", "content", "deadline", "short_name"):
        if field in payload and payload[field] is not None:
            setattr(a, field, payload[field])
    if "attachments" in payload:
        pending = _sync_attachments(db, a, payload["attachments"])
    if payload.get("class_id") and payload["class_id"] != a.class_id:
        new_cid = payload["class_id"]
        cls_row = db.get(Classroom, new_cid)
        if not cls_row:
            raise HTTPException(status_code=400, detail="目标班级不存在")
        # 毕业限制：不可将作业转移到已毕业班级
        ensure_class_operable(db, new_cid)
        # 教师只能将作业转移到自己负责的班级
        ensure_class_owner_or_admin(db, user, new_cid, detail="只能将任务转移到自己负责的班级")
        a.class_id = new_cid
        # 🔴 跨校转班必须**同步租户归属**（RBT-58）：`with_loader_criteria` 按 `school_id`
        # 过滤，只改 `class_id` 会把作业留在原校的租户分区里 —— 目标校教师看不到（被过滤），
        # 原校教师也看不到（已不在自己任何班），学生端按班查同样为空。接口却返回 200，
        # 制造出一份「谁都看不见、只能进数据库改」的幽灵作业。
        # 取法与 `create_assignment` 一致：归属永远跟着班级走。跨校转移只有平台超管能到达
        # 这里（学校管理员的 `db.get(Classroom, 外校id)` 会被租户过滤成 None ⇒ 上面 400）。
        a.school_id = cls_row.school_id
    audit(db, user, "update_assignment", target=f"作业#{assignment_id}", class_id=a.class_id)
    db.commit()
    # 提交成功后才删磁盘文件（RBT-71）：此时被移除的附件行已经不在库里，
    # 晚删几百毫秒没有副作用；而提前删会在回滚后留下「记录在、文件没了」。
    _remove_unreferenced_upload_files(db, pending)
    db.refresh(a)
    d = to_dict(a)
    d["attachments"] = _attachments_out(a)
    return d


def copy_assignment(db: Session, assignment_id: int, payload: dict, user: User) -> dict:
    """复制任务到该教师任教的其他班级（任务列表「复制」按钮，2026-12-02 口径更正）。

    与旧「转班」的本质区别：**原班任务原样保留**（提交/互评/点评/分组全部不动），
    目标班生成一份内容相同的新任务——独立 id、独立收提交、独立分组。

    口径：
    - 仅创建者（或管理员）可复制；目标班必须可操作（班主任∪科任）且未毕业；
    - 🔴 复用 ``create_assignment`` 完成落库：新任务 school_id 显式取目标班归属
      （RBT-58 在创建时即满足）、audit("create_assignment") 走同一条链；
    - 🔴 附件同路径复用需 ``allow_shared_attachments=True``：SEC 防线
      ``_ensure_filepath_not_shared_for_attachment`` 第 2 条禁令（不得已被其他任务
      引用）对「本人复制自己的任务」属于误伤——复制者即附件所有者，不存在借名删盘
      的攻击面；两个任务引用同一路径后，删除侧由 ``_remove_unreferenced_upload_files``
      引用计数兜底（删掉一个，另一个仍引用 ⇒ 文件保留）；
    - 提交不复制：新任务从零收提交（2026-11-30 口径延续）；
    - 分组按新班重跑 ``auto_group``，**源任务组名按 seq 对位沿用**（组数变化多退少补，
      2026-11-30：组名不丢失）。
    """
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    ensure_creator_or_admin(user, a.created_by, detail="只能复制自己创建的任务")

    target_cid = payload.get("target_class_id")
    if isinstance(target_cid, bool) or target_cid is None:
        raise HTTPException(status_code=400, detail="目标班级不合法")
    try:
        target_cid = int(target_cid)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="目标班级不合法")
    if target_cid == a.class_id:
        raise HTTPException(status_code=400, detail="目标班级与当前下发班级相同")

    cls_row = db.get(Classroom, target_cid)
    if not cls_row:
        raise HTTPException(status_code=400, detail="目标班级不存在")
    ensure_class_operable(db, target_cid)
    # 教师只能复制到自己负责的班级（班主任∪科任，与 create_assignment 同判据）
    ensure_class_owner_or_admin(db, user, target_cid, detail="只能将任务复制到自己负责的班级")

    # 🔴 目标班已有同标题+同正文的任务 ⇒ 409（RDB-71：唯一性/状态冲突）。
    # 同一份任务学生不必做两遍——前端下拉已把这类班过滤掉，这里兜并发与绕过前端的口子。
    # 判据 = class_id + title + content 三元组（租户注入限定本校）；不限创建者：
    # 同校同班的同题同文任务无论谁发的，都算「该班已有这个任务」。
    dup = (
        db.query(Assignment.id)
        .filter(
            Assignment.class_id == target_cid,
            Assignment.title == a.title,
            Assignment.content == a.content,
        )
        .first()
    )
    if dup:
        raise HTTPException(
            status_code=409, detail="目标班级已存在相同标题和内容的任务，无需重复复制"
        )

    # 源任务组名按 seq 收集（复制体沿用；源任务分组未启用时为空列表，新任务走默认名）
    source_group_names = [
        name
        for (name,) in db.query(AssignmentGroup.name)
        .filter(AssignmentGroup.assignment_id == assignment_id)
        .order_by(AssignmentGroup.seq)
        .all()
    ]

    # 🔴 截止时间不再无条件继承（2026-12-04）：payload 显式带 ``deadline`` 键时以调用方
    # 为准（前端复制弹窗可改可清空——源任务截止时间已过期时默认置空，避免新班一发布
    # 即过期）；未带该键时维持旧行为（继承源任务），兼容既有调用方与测试。
    if "deadline" in payload:
        raw_deadline = payload.get("deadline")
        if raw_deadline is not None:
            if isinstance(raw_deadline, bool) or not isinstance(raw_deadline, str):
                raise HTTPException(status_code=400, detail="截止时间格式不合法")
            raw_deadline = raw_deadline.strip()
            if not raw_deadline:
                raw_deadline = None
    else:
        raw_deadline = a.deadline

    new_payload = {
        "title": a.title,
        "description": a.description,
        "content": a.content,
        "deadline": raw_deadline,
        "short_name": a.short_name,
        "class_id": target_cid,
        "attachments": [
            {"filename": att.filename, "filepath": att.filepath}
            for att in (a.attachments or [])
        ],
    }
    d = create_assignment(
        db,
        new_payload,
        user,
        preserve_group_names=source_group_names,
        allow_shared_attachments=True,
    )
    audit(
        db,
        user,
        "copy_assignment",
        target=f"作业#{assignment_id} → #{d['id']}",
        detail=f"复制到班级 {target_cid}（源任务保留）",
        class_id=target_cid,
    )
    db.commit()
    return d


def copy_targets(db: Session, assignment_id: int, user: User) -> dict:
    """复制弹窗候选班级（GET /assignments/{id}/copy-targets，2026-12-04）。

    前端不再复刻查重口径（双轴审查 P1：原前端只查本人任务列表，与「不限创建者」
    口径不一致且 page_size 200 有截断）——候选班与 ``has_duplicate`` 标记唯一真源：

    - 仅创建者（或管理员）可查询；
    - 候选 = 教师负责（班主任∪科任；管理员放宽为全校未毕业班）、未毕业、非源班；
    - ``has_duplicate`` 与 ``copy_assignment`` 的 409 查重闸**同一判据**（class_id +
      title + content 三元组、租户注入限本校、**不限创建者**）：一条 ``in_`` 批量查询
      命中全部重复班级（RBT-73 精神，不做循环单查）。
    """
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    ensure_creator_or_admin(user, a.created_by, detail="只能复制自己创建的任务")

    if is_any_admin(user):
        # 管理员与 copy_assignment 的 ensure_class_owner_or_admin 同宽：全校未毕业班皆可
        rows = db.query(Classroom).filter(Classroom.is_graduated.is_(False)).all()
        candidate_ids = [c.id for c in rows]
    else:
        candidate_ids = get_teacher_class_ids(db, user.id)
    candidate_ids = [cid for cid in candidate_ids if cid != a.class_id]

    dup_class_ids: set[int] = set()
    if candidate_ids:
        dup_class_ids = {
            cid
            for (cid,) in db.query(Assignment.class_id)
            .filter(
                Assignment.class_id.in_(candidate_ids),
                Assignment.title == a.title,
                Assignment.content == a.content,
            )
            .all()
        }

    items = []
    for cid in candidate_ids:
        cls = db.get(Classroom, cid)
        if cls is None or cls.is_graduated:
            continue  # 已毕业/悬空班静默跳过（与 ensure_class_operable 同口径，但列表语境不报错）
        items.append(
            {"id": cls.id, "name": cls.name, "has_duplicate": cid in dup_class_ids}
        )
    return {"items": items}


def delete_assignment(db: Session, assignment_id: int, user: User) -> dict:
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    ensure_creator_or_admin(user, a.created_by, detail="只能删除自己创建的任务")
    # 先记下附件路径，提交成功后再删文件（RBT-71）。已删的行不会再被读到，
    # 晚删几百毫秒没有副作用；反过来（先删文件）一旦 commit 失败就是不可逆丢文件。
    pending = [att.filepath for att in a.attachments]
    db.delete(a)
    audit(db, user, "delete_assignment", target=f"作业#{assignment_id}", class_id=a.class_id)
    db.commit()
    _remove_unreferenced_upload_files(db, pending)
    return {"ok": True}


# ---------------- 作业提交 ----------------
def list_submissions(
    db: Session,
    assignment_id: int,
    user: User,
    page: int | None = None,
    page_size: int | None = None,
) -> dict:
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    _check_student_access(a, user)
    check_teacher_assignment_access(db, user, a)
    # 🔴 select() 而非 db.query()：见 list_assignments 的同款说明（RBT-68）
    stmt = select(Submission).where(Submission.assignment_id == assignment_id)
    if user.role == "student":
        stu = get_student_by_account(db, user)
        if not stu:
            return {"items": [], "total": 0}
        stmt = stmt.where(Submission.student_id == stu.id)
    stmt = stmt.order_by(Submission.created_at.desc(), Submission.id.desc())
    rows, total = _paginate_or_all(db, stmt, page, page_size)
    # 批量查询，避免 N+1（姓名/学号 + 头像各一次）
    stu_map = batch_student_map(db, [s.student_id for s in rows])
    avatar_map = batch_student_avatar_map(db, [s.student_id for s in rows])
    sid_list = [s.id for s in rows]
    excellent_ids = {
        e.submission_id
        for e in db.query(ExcellentWork.submission_id)
        .filter(ExcellentWork.submission_id.in_(sid_list))
        .all()
    }
    items = []
    ai_map = _ai_status_map(db, sid_list)
    # 互评均分（搭车字段，零新增端点）：一次 GROUP BY 批量聚合，无 N+1；
    # 仅统计有效互评（status=submitted），无有效互评为 None（前端显示「暂无」）。
    peer_avg_map = peer_review_service.peer_avg_score_map(db, sid_list)
    for s in rows:
        d = to_dict(s)
        info = stu_map.get(s.student_id)
        d["student_name"] = info["name"] if info else None
        d["student_avatar"] = avatar_map.get(s.student_id)
        d["is_excellent"] = s.id in excellent_ids
        d["peer_avg_score"] = peer_avg_map.get(s.id)
        # AI 批改状态：教师端「AI 批改」按钮的结果反馈（批改中 / 已批改 / 未批改）
        ai = ai_map.get(s.id) or {}
        d["ai_grading_status"] = ai.get("status")
        d["ai_score"] = ai.get("score")
        d["ai_excellent_candidate"] = ai.get("is_excellent_candidate", False)
        items.append(d)
    return {"items": items, "total": total}


def unsubmitted_students(db: Session, assignment_id: int, user: User) -> dict:
    """未交名单：作业下发班级中「在籍但尚未提交」的学生。

    统计口径：
    - **应提交** = 作业下发班级下的全部学生，**排除已退学**（`is_dropped_out`）；
    - **已提交** = 该作业存在 Submission 记录的学生（跨班提交等异常数据只统计本班在籍部分）；
    - **未交** = 应提交 − 已提交。

    Args:
        db: 数据库会话。
        assignment_id: 作业任务 id。
        user: 当前用户（教师仅能查看自己负责班级的作业）。

    Returns:
        ``{ assignment_id, assignment_title, total, submitted_count,
             unsubmitted_count, items: [{id, name, student_no}] }``
    """
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    # 教师只能查看自己负责班级的作业，管理员/超管不受限
    check_teacher_assignment_access(db, user, a)

    students = (
        db.query(Student)
        .filter(Student.class_id == a.class_id, Student.is_dropped_out.is_(False))
        .order_by(Student.student_no)
        .all()
    )
    student_ids = {s.id for s in students}

    # 只取一列，避免加载完整 Submission 对象
    submitted_ids = {
        sid
        for (sid,) in db.query(Submission.student_id)
        .filter(Submission.assignment_id == assignment_id)
        .all()
    }

    missing = [s for s in students if s.id not in submitted_ids]

    return {
        "assignment_id": a.id,
        "assignment_title": a.title,
        "total": len(students),
        "submitted_count": len(student_ids & submitted_ids),
        "unsubmitted_count": len(missing),
        "items": [
            {"id": s.id, "name": s.name, "student_no": s.student_no}
            for s in missing
        ],
    }


# _teacher_score_map / _ai_score_map / display_score_rows 均下沉至
# app.services.assignment_access（中立模块，见其 docstring）；本模块经顶层导入
# display_score_rows 消费统一合成入口，分数段管线只保留归段计数层。


def _classify_scored_students(
    students: list,
    rows: dict[int, dict],
) -> tuple[list, list, list, list]:
    """把在籍学生按「未交 / 已交未评分 / 已评分」分桶，并归段计数（分数段管线层）。

    合成口径（终评→AI→未评分 / 未提交单列）唯一真源已收敛至
    ``assignment_access.display_score_rows``（与小组总览共用），本函数只做
    **归段计数层**：分段表与归段逻辑均取自 app.constants（全站唯一真源），
    本模块不保留副本——此前这里是 `segment_of()` if 链 + `SEGMENTS` 表两份
    同义表示（S-14），且阈值与教务看板、学情评语各不相同时会造成同一分数
    不同等级（S-01）。

    Args:
        students: 在籍学生（决定输出行序与分桶范围）。
        rows: ``display_score_rows`` 的统一行结构（按 student_id 索引）。

    返回 ``(seg_counts, scored_students, unscored_students, unsubmitted)``。
    """
    seg_counts = [0] * len(SCORE_BANDS)
    scored_students = []
    unscored_students = []
    unsubmitted = []

    for s in students:
        r = rows.get(s.id)
        if r is None or not r["submitted"]:
            unsubmitted.append(
                {
                    "id": s.id,
                    "name": s.name,
                    "student_no": s.student_no,
                    # 未交学生无提交记录，submission_id 恒为 None（前端据此禁用「查看完成情况」跳转）
                    "submission_id": None,
                    "teacher_score": None,
                    "ai_score": None,
                }
            )
            continue
        # 双评分来源各自独立取出（缺失为 None，前端据此决定该列是否展示）
        teacher_score = r["teacher_score"]
        ai_score = r["ai_score"]
        # 有效分口径：教师点评分优先，无则 AI 分（两者皆无 = 已提交未评分）
        score = r["score"]
        if score is None:
            unscored_students.append(
                {
                    "id": s.id,
                    "name": s.name,
                    "student_no": s.student_no,
                    # 已提交 ⇒ 有提交记录，供前端「点姓名跳转该生完成情况」
                    "submission_id": r["submission_id"],
                    "teacher_score": None,
                    "ai_score": None,
                }
            )
            continue
        idx = segment_index(score)
        seg_counts[idx] += 1
        scored_students.append(
            {
                "id": s.id,
                "name": s.name,
                "student_no": s.student_no,
                # 已提交 ⇒ 有提交记录，供前端「点姓名跳转该生完成情况」
                "submission_id": r["submission_id"],
                # score/segment/segment_label 为兼容旧消费方（柱状图/分段标记）保留
                "score": score,
                "segment": idx,
                "segment_label": SCORE_BANDS[idx]["label"],
                # 双评分并列展示：来源分别为教师点评分 / AI 批改分（success）
                "teacher_score": teacher_score,
                "ai_score": ai_score,
            }
        )
    return seg_counts, scored_students, unscored_students, unsubmitted


def score_distribution(db: Session, assignment_id: int, user: User) -> dict:
    """作业任务的分数段分布（教师端「看分数段的人员」）。

    分数口径（用户拍板）：
    - **教师点评分**（``SubmissionComment.score``，取该提交最新一条非空 score）；
    - **AI 批改分**（``AiGradingResult.score``，**仅 status=success 且有分**）；
    - 有效分（用于归段）= 教师分优先，无则 AI 分；两者皆无 = 已提交但「未评分」。

    双评分并列（2026-10-11 契约扩展）：三类明细的每条记录都带
    ``teacher_score`` / ``ai_score``（``int|None``，**缺失用 None 而非 0**），
    前端据此决定「教师评分 / AI 评分」两列各自是否展示；``score``/``segment``
    为兼容旧消费方保留。

    分段（固定五段）：90-100 优秀 / 80-89 良好 / 70-79 中等 / 60-69 及格 / 0-59 不及格。
    口径唯一真源为 ``app.constants.SCORE_BANDS``，与教务看板、学情评语共用（S-01）。

    未交学生单列：作业下发班级中在籍（``is_dropped_out=False``）但无 Submission 记录者。

    口径自洽（可用于断言）：``total = submitted_count + unsubmitted_count``；
    ``submitted_count = scored_count + unscored_count``；``scored_count = Σ segments[i].count``。

    Returns:
        ``{ assignment_id, assignment_title, total, submitted_count,
           scored_count, unscored_count, unsubmitted_count, segments: [...],
           scored_students: [...], unscored_students: [...], unsubmitted: [...] }``
    """
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    check_teacher_assignment_access(db, user, a)

    # 在籍学生（作业下发班级，排除退学）
    students = (
        db.query(Student)
        .filter(Student.class_id == a.class_id, Student.is_dropped_out.is_(False))
        .order_by(Student.student_no)
        .all()
    )
    student_ids = {s.id for s in students}

    # 展示层分数合成唯一入口（终评→AI→未评分 / 未提交单列，与小组总览共用同一口径）
    rows = display_score_rows(db, student_ids, a.id)
    seg_counts, scored_students, unscored_students, unsubmitted = _classify_scored_students(
        students, rows
    )

    segments = [
        {
            **seg,
            "count": seg_counts[i],
        }
        for i, seg in enumerate(SCORE_BANDS)
    ]

    return {
        "assignment_id": a.id,
        "assignment_title": a.title,
        "total": len(students),
        "submitted_count": sum(1 for r in rows.values() if r["submitted"]),
        "scored_count": len(scored_students),
        "unscored_count": len(unscored_students),
        "unsubmitted_count": len(unsubmitted),
        "segments": segments,
        "scored_students": scored_students,
        "unscored_students": unscored_students,
        "unsubmitted": unsubmitted,
    }


def get_submission(db: Session, submission_id: int, user: User) -> dict:
    """获取提交详情（含完整内容 + 教师点评列表）。"""
    s = db.get(Submission, submission_id)
    if not s:
        raise HTTPException(status_code=404, detail="提交不存在")
    a = db.get(Assignment, s.assignment_id)
    _check_student_access(a, user)
    check_teacher_assignment_access(db, user, a)
    if user.role == "student":
        stu_me = get_student_by_account(db, user)
        if not stu_me or s.student_id != stu_me.id:
            raise HTTPException(status_code=403, detail="无权查看该提交")

    d = to_dict(s)
    stu = db.get(Student, s.student_id)
    d["student_name"] = stu.name if stu else None
    d["student_avatar"] = get_student_avatar(db, stu)
    # 作业标题：学生端详情页标题与教师端面包屑都要用，缺了会退化成「作业提交」占位文案
    d["assignment_title"] = a.title if a else None
    # 评优信息：是否优秀 + 评选评语（note），供学生端详情展示
    excellent = (
        db.query(ExcellentWork).filter(ExcellentWork.submission_id == submission_id).first()
    )
    d["is_excellent"] = excellent is not None
    d["excellent_id"] = excellent.id if excellent else None
    d["excellent_note"] = excellent.note if excellent else None
    comments = (
        db.query(SubmissionComment)
        .filter(SubmissionComment.submission_id == submission_id)
        .order_by(SubmissionComment.id.asc())
        .all()
    )
    # 点评教师一次批量取（RBT-73）：逐条 `db.get(User, ...)` 是「每条点评 1 条 SQL」。
    teacher_ids = {c.teacher_id for c in comments if c.teacher_id}
    teachers = (
        {u.id: u for u in db.query(User).filter(User.id.in_(teacher_ids)).all()}
        if teacher_ids
        else {}
    )
    comment_items = []
    for c in comments:
        cd = to_dict(c)
        t = teachers.get(c.teacher_id)
        cd["teacher_name"] = t.name if t else None
        comment_items.append(cd)
    d["comments"] = comment_items
    # AI 批改结果与教师评语并列展示、互不覆盖；学生侧仅本人可见
    # （本函数上方已校验：学生只能访问自己的提交）
    ai_result = (
        db.query(AiGradingResult)
        # 上面已校验访问权限；结果行按全局唯一的 submission_id 1:1 对应，
        # 带租户过滤只会把归属异常的历史行藏起来（教师看到「未批改」）。
        .execution_options(skip_tenant_filter=True)
        .filter(AiGradingResult.submission_id == submission_id)
        .first()
    )
    d["ai_grading"] = _ai_grading_out(ai_result, for_student=(user.role == "student"))
    # 互评均分（搭车字段）：教师/管理员恒可看；学生端**仅解锁后**返回，未解锁为 None
    # —— 明细一律走 received_peer_reviews 的 409 闸口（设计 §3.4 搭车字段口径）。
    if user.role == "student":
        stu_for_peer = get_student_by_account(db, user)
        d["peer_avg_score"] = (
            peer_review_service.peer_avg_for_student(db, submission_id, stu_for_peer.id)
            if stu_for_peer
            else None
        )
    else:
        d["peer_avg_score"] = peer_review_service.peer_avg_score_map(db, [submission_id]).get(
            submission_id
        )
    return d


def add_submission_comment(db: Session, submission_id: int, payload: dict, user: User) -> dict:
    """教师对提交添加点评（含可选评分）。"""
    s = db.get(Submission, submission_id)
    if not s:
        raise HTTPException(status_code=404, detail="提交不存在")
    # 教师只能点评自己班级的提交
    check_teacher_assignment_access(db, user, db.get(Assignment, s.assignment_id))
    # 退学/毕业限制
    _ensure_submission_operable(db, s)
    content = (payload.get("content") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="点评内容不能为空")
    score = payload.get("score")
    if score is not None:
        # 类型防线：路由层已由 `SubmissionCommentCreate.score: int | None` 收成 422，
        # 这里再挡一次是因为本函数可被内部直接调用 —— 历史上 `int("abc")` 抛 ValueError
        # 未捕获 ⇒ 500（见 docs/REVIEW-2026-09-25-code-audit.md P2-C）。
        # 注意 `bool` 是 `int` 的子类，必须显式排除，否则 True 会被当成 1 分写库。
        if isinstance(score, bool):
            raise HTTPException(status_code=400, detail="评分需为 0-100 的整数")
        try:
            score = int(score)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="评分需为 0-100 的整数")
        if not 0 <= score <= 100:
            raise HTTPException(status_code=400, detail="评分需在 0-100 之间")
    c = SubmissionComment(
        submission_id=submission_id,
        teacher_id=user.id,
        # 同 mark_excellent：归属由「提交所属学校」决定，避免平台超管操作落成 NULL
        school_id=s.school_id,
        content=content,
        score=score,
    )
    db.add(c)
    stu = db.get(Student, s.student_id)
    stu_name = stu.name if stu else ""
    audit(db, user, "add_submission_comment", target=f"点评-{stu_name}", student_id=s.student_id)
    db.commit()
    db.refresh(c)
    cd = to_dict(c)
    cd["teacher_name"] = user.name
    return cd


def delete_submission_comment(db: Session, submission_id: int, comment_id: int, user: User) -> dict:
    """删除点评（仅点评者本人或管理员）。"""
    c = db.get(SubmissionComment, comment_id)
    if not c or c.submission_id != submission_id:
        raise HTTPException(status_code=404, detail="点评不存在")
    if not is_any_admin(user) and c.teacher_id != user.id:
        raise HTTPException(status_code=403, detail="无权删除该点评")
    # 退学/毕业限制 + 教师只能操作自己班级的提交
    s = db.get(Submission, submission_id)
    if not s:
        raise HTTPException(status_code=404, detail="记录不存在")
    check_teacher_assignment_access(db, user, db.get(Assignment, s.assignment_id))
    _ensure_submission_operable(db, s)
    db.delete(c)
    stu = db.get(Student, s.student_id) if s else None
    stu_name = stu.name if stu else ""
    audit(db, user, "delete_submission_comment", target=f"删除点评-{stu_name}", student_id=s.student_id)
    db.commit()
    return {"ok": True}


def _apply_resubmission_ripples(
    db: Session,
    submission_id: int,
    *,
    assignment: Assignment | None = None,
    student: Student | None = None,
) -> None:
    """重交涟漪编排（提交失效联动唯一出口）：作废旧 AI 批改 →（可选）D5 补入 → 互评失效补分。

    「学生重交 ⇒ 旧版作品的一切派生结论失效」是领域规则，此前在 ``submit`` 主路径
    与 IntegrityError 并发兜底路径各内联一份 —— 新增一类联动必须记得**两条路径各插
    一行**，漏掉兜底路径＝并发双击时联动静默失效（且不会被任何单路径测试暴露）。
    现收敛为本函数，两条路径各调一行；新增联动只改这里。

    涟漪顺序（固定，勿重排）：
    1. ``_discard_ai_grading``：旧批改结果不再对应新内容（见下「AI 批改是教师手动
       触发」注释）；
    2. ``join_smallest_group``（D5 补入，**仅并发兜底路径**）：兜底路径的 existing
       是并发对手方建的，本人可能尚未入组；主路径的真·重交在首次提交时已入组，
       不传 ``assignment``/``student`` 即跳过；
    3. ``invalidate_reviews_of_submission``：互评是对旧版作品的评价，软失效 + 自动
       补分（docs/ARCH-2026-11-28-PEER-REVIEW.md §4）。

    🔴 事务契约（RBT-74 / 铁律 6）：三个联动**均不自行 commit**，与调用方的重交写库
    共用同一个 commit —— 作废失败不能只剩日志，师生不能继续看到旧内容的批改结论；
    提交与联动同生共死。
    """
    _discard_ai_grading(db, submission_id)
    if assignment is not None and student is not None:
        group_service.join_smallest_group(db, assignment, student)
    peer_review_service.invalidate_reviews_of_submission(db, submission_id)


def submit(db: Session, assignment_id: int, payload: dict, user: User) -> dict:
    a = db.get(Assignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="任务不存在")
    _check_student_access(a, user)
    # 学生档案定位（submissions.student_id 指向 students.id）
    stu = get_student_by_account(db, user)
    if not stu:
        raise HTTPException(status_code=404, detail="学生档案不存在")
    content = (payload.get("content") or "").strip()
    filepath = payload.get("filepath")
    filename = payload.get("filename")
    if filepath:
        # 第二道防线：路由层已由 `SubmissionCreate` 校验（422），这里兜住内部直调，
        # 保证非法路径**永不落库**（落库即成为重交时的删除目标，见 P0-A）。
        ensure_upload_path(filepath)
        # 归属校验（SEC-03）：路径合法 ≠ 文件是我的。不拦这一步，学生 B 只要把 filepath
        # 填成学生 A 的文件再交一次新文件，A 的文件就会在本函数末尾的删盘里消失。
        _ensure_filepath_not_shared_for_submission(db, filepath, stu.id)
    if not content and not filepath:
        raise HTTPException(status_code=400, detail="请填写作业内容或上传文件")

    existing = (
        db.query(Submission)
        .filter(Submission.assignment_id == assignment_id, Submission.student_id == stu.id)
        .first()
    )
    if existing:
        existing.content = content
        new_filepath = filepath or existing.filepath
        # 替换附件：旧文件**先记下**，commit 成功后再删（RBT-71）。
        # 提交失败（含下面的 IntegrityError 兜底）时旧文件仍然可用，不会出现
        # 「库里指向的文件已被删掉」。
        replaced = existing.filepath if new_filepath != existing.filepath else None
        existing.filepath = new_filepath
        existing.filename = filename or existing.filename
        # AI 批改是教师手动触发的（§F3），提交接口不再外呼；但学生重交后旧结果已
        # 不再对应当前内容 —— 留着会让师生看到「已批改」，实际批的是旧版本。
        # 重交涟漪（作废 AI → 互评失效）收敛至 _apply_resubmission_ripples，
        # 与本次重交**同一事务**（RBT-74），见该函数 docstring。
        _apply_resubmission_ripples(db, existing.id)
        db.commit()
        _remove_unreferenced_upload_files(db, [replaced])
        db.refresh(existing)
        return to_dict(existing)

    s = Submission(
        assignment_id=assignment_id,
        student_id=stu.id,
        content=content,
        filename=filename,
        filepath=filepath,
    )
    db.add(s)
    # D5 补入（docs/ARCH-2026-11-29-GROUPS.md）：首次提交且该作业已启用分组但本人
    # 尚无组（发布后转入学生）⇒ 入当前人数最少组。🔴 不自行 commit —— 与下方同一个
    # commit 同事务，提交与入组同生共死（与 invalidate_reviews_of_submission 同契约）。
    group_service.join_smallest_group(db, a, stu)
    try:
        db.commit()
    except IntegrityError:
        # 并发兜底：上面的「先查后改」在**首次**提交并发时可能双双查不到、各插一行。
        # 数据库唯一索引 `uq_submission_assignment_student` 会拦下第二次插入；
        # 此时说明另一个请求已经建好该提交，因此退化为「更新」而不是把 409 抛给用户
        # （双击提交按钮不应报错）。
        db.rollback()
        existing = (
            db.query(Submission)
            .filter(
                Submission.assignment_id == assignment_id,
                Submission.student_id == stu.id,
            )
            .first()
        )
        if existing is None:
            raise
        existing.content = content
        if filepath:
            existing.filepath = filepath
            existing.filename = filename or existing.filename
        # 同上（RBT-74）：重交涟漪与本次写库同事务。并发路径下本人仍是首次提交
        # （旧提交属并发对手方），D5 补入同口径 —— 传 assignment/student 触发补入。
        _apply_resubmission_ripples(db, existing.id, assignment=a, student=stu)
        db.commit()
        db.refresh(existing)
        return to_dict(existing)
    db.refresh(s)
    # 提交接口不做任何 AI 外呼：批改由教师在「上机作业管理」手动触发（§F3）
    return to_dict(s)


def my_submissions(db: Session, user: User) -> dict:
    stu = get_student_by_account(db, user)
    if not stu:
        return {"items": [], "total": 0}
    rows = (
        db.query(Submission)
        .filter(Submission.student_id == stu.id)
        .order_by(Submission.created_at.desc())
        .all()
    )
    # 批量查询作业标题与评优结果，消除逐行 db.get / count 的 N+1
    assign_ids = {s.assignment_id for s in rows if s.assignment_id}
    assigns = (
        {a.id: a.title for a in db.query(Assignment.id, Assignment.title).filter(Assignment.id.in_(assign_ids)).all()}
        if assign_ids else {}
    )
    sub_ids = [s.id for s in rows]
    excellent_ids = (
        {
            sid
            for (sid,) in db.query(ExcellentWork.submission_id)
            .filter(ExcellentWork.submission_id.in_(sub_ids))
            .all()
        }
        if sub_ids else set()
    )
    # AI 批改状态（学生端列表展示「批改中 / 已批改」）
    ai_map = _ai_status_map(db, sub_ids)
    items = []
    for s in rows:
        d = to_dict(s)
        d["assignment_title"] = assigns.get(s.assignment_id)
        d["is_excellent"] = s.id in excellent_ids
        d["ai_grading_status"] = (ai_map.get(s.id) or {}).get("status")
        items.append(d)
    return {"items": items, "total": len(items)}


# ---------------- 优秀作品 ----------------
def _find_excellent_of_submission(db: Session, submission_id: int) -> ExcellentWork | None:
    """按 `submission_id` 查优秀作品行，**忽略租户过滤**。

    为什么必须忽略租户过滤：`excellent_works.submission_id` 上的唯一索引是**全局**的，
    不随 `school_id` 变化。若「是否已入选」的预检走租户过滤，则
    `school_id` 为 NULL 或属于其他学校的行查不出来，插入时却照样撞唯一键 ——
    用户拿到的是 409「数据冲突：已存在重复记录」这种无法自救的提示，
    而不是「该作品已入选优秀」这种可理解的提示。
    预检与唯一索引必须同口径，故这里统一用 `skip_tenant_filter`。

    调用方务必要先完成**租户可见性 + 归属**校验（`db.get(Submission, ...)` 是带租户过滤的），
    本函数只解决「看不见却撞键」的口径问题，不承担鉴权。
    """
    return (
        db.query(ExcellentWork)
        .execution_options(skip_tenant_filter=True)
        .filter(ExcellentWork.submission_id == submission_id)
        .first()
    )


def mark_excellent(db: Session, submission_id: int, payload: dict, user: User) -> dict:
    s = db.get(Submission, submission_id)
    if not s:
        raise HTTPException(status_code=404, detail="提交不存在")
    # 教师只能评自己班级的提交为优秀
    check_teacher_assignment_access(db, user, db.get(Assignment, s.assignment_id))
    # 退学/毕业限制
    _ensure_submission_operable(db, s)
    if _find_excellent_of_submission(db, submission_id):
        raise HTTPException(status_code=400, detail="该作品已入选优秀")
    e = ExcellentWork(
        submission_id=submission_id,
        selected_by=user.id,
        # 归属取「提交所属学校」而非操作者：平台超管的 school_id 为 NULL，
        # 交给 ORM 自动填充会落成 NULL —— 该行随后对**所有**学校都不可见
        # （列表/详情/学生端全部查不到），而唯一索引仍会拦住重复插入，
        # 形成「看不见却撞键」的死局。写入方的 school_id 必须由业务归属决定。
        school_id=s.school_id,
        note=payload.get("note", ""),
        # 教师确认 AI 推荐时标记来源，便于区分人工评选与 AI 推荐（PRD §6 F4）
        source="ai_recommended" if payload.get("from_ai") else "manual",
    )
    db.add(e)
    audit(db, user, "mark_excellent", target=f"优秀-提交#{submission_id}", student_id=s.student_id)
    db.commit()
    db.refresh(e)
    return to_dict(e)


def unmark_excellent(db: Session, submission_id: int, user: User) -> dict:
    # 先做租户可见性 + 归属校验（`db.get(Submission)` 带租户过滤，跨校直接 404），
    # 再以全局口径取优秀作品行 —— 顺序不能反，否则「查不到提交」会绕过权限校验。
    s = db.get(Submission, submission_id)
    if not s:
        raise HTTPException(status_code=404, detail="提交不存在")
    check_teacher_assignment_access(db, user, db.get(Assignment, s.assignment_id))
    _ensure_submission_operable(db, s)
    e = _find_excellent_of_submission(db, submission_id)
    if e:
        db.delete(e)
        audit(db, user, "unmark_excellent", target=f"取消优秀-提交#{submission_id}", student_id=s.student_id)
        db.commit()
    return {"ok": True}


def list_excellent(db: Session, page: int, page_size: int, user: User) -> dict:
    # 变量名用 stmt：这里一直是 select()，历史上叫 q 让人误以为又是 db.query()（RBT-68 的
    # 误报就来自这个名字），交给 paginate 的语句必须是 select()。
    stmt = select(ExcellentWork)
    if user.role == "student":
        # 学生仅查看本班作业的优秀作品
        stmt = (
            stmt.join(Submission, ExcellentWork.submission_id == Submission.id)
            .join(Assignment, Submission.assignment_id == Assignment.id)
            .where(Assignment.class_id == user.class_id)
        )
    elif user.role == "teacher":
        # 教师仅查看自己班级的优秀作品
        stmt = (
            stmt.join(Submission, ExcellentWork.submission_id == Submission.id)
            .join(Assignment, Submission.assignment_id == Assignment.id)
            .where(Assignment.class_id.in_(get_teacher_class_ids(db, user.id)))
        )
    # ⚠️ 分页参数规范化：本函数曾漏掉这一行，`?page_size=100000` 会原样落到 LIMIT，
    # 成为放大查询的入口（当时全项目只此一处漏，靠人读代码才发现）。
    # 现在**两道**都做：这里显式调用 + `paginate` 内部也调用（见 app/pagination.py）。
    # 保留显式调用的理由：若将来改成「先按 page_size 取一批 id、再查明细」，
    # 少这一行就绕过了 `paginate` 的钳位。复核：
    #   grep -n "normalize_page" app/pagination.py app/services/homework_service.py
    page, page_size = normalize_page(page, page_size)
    stmt = stmt.order_by(ExcellentWork.created_at.desc())
    rows, total = paginate(db, stmt, page, page_size)
    if not rows:
        return {"items": [], "total": total}

    # 批量查询所有关联对象，避免 N+1
    sub_ids = [e.submission_id for e in rows]
    subs = {s.id: s for s in db.query(Submission).filter(Submission.id.in_(sub_ids)).all()}
    assign_ids = {s.assignment_id for s in subs.values() if s.assignment_id}
    assigns = {a.id: a for a in db.query(Assignment).filter(Assignment.id.in_(assign_ids)).all()} if assign_ids else {}
    stu_ids = {s.student_id for s in subs.values() if s.student_id}
    students = {st.id: st for st in db.query(Student).filter(Student.id.in_(stu_ids)).all()} if stu_ids else {}
    avatar_map = batch_student_avatar_map(db, stu_ids)
    cls_ids = {a.class_id for a in assigns.values() if a.class_id}
    classes = {c.id: c for c in db.query(Classroom).filter(Classroom.id.in_(cls_ids)).all()} if cls_ids else {}
    comment_counts = dict(
        db.query(WorkComment.excellent_id, func.count(WorkComment.id))
        .filter(WorkComment.excellent_id.in_([e.id for e in rows]))
        .group_by(WorkComment.excellent_id)
        .all()
    )

    items = []
    for e in rows:
        s = subs.get(e.submission_id)
        if not s:
            continue
        a = assigns.get(s.assignment_id)
        stu = students.get(s.student_id)
        cls = classes.get(a.class_id) if a else None
        items.append(
            {
                "id": e.id,
                "note": e.note,
                "created_at": e.created_at,
                "submission": to_dict(s),
                "assignment_title": a.title if a else None,
                "assignment_id": a.id if a else None,
                "student_name": stu.name if stu else None,
                "student_avatar": avatar_map.get(s.student_id),
                "class_name": cls.name if cls else None,
                "comment_count": comment_counts.get(e.id, 0),
            }
        )
    return {"items": items, "total": total}


def _ensure_excellent_visible(db: Session, e: ExcellentWork, user: User) -> Assignment:
    """校验该优秀作品对当前用户可见，并返回其所属作业；不可见一律 **404**。

    🔴 为什么必须单独抽出来（2026-10-25 修 RBT-34）：`db.get(ExcellentWork, id)` 只带
    **租户**维度（同校可见），而 `ExcellentWork.id` 是连续自增主键 —— 少了班级判定，
    同校学生只要改 URL 里的数字就能遍历全校优秀作品（正文、学生姓名、头像、教师评语、
    AI 评语全在返回体里）；`add_comment` 更可直接向任意 id 写库。

    口径与 `list_excellent` **逐条对齐**（那里本来就写对了，此处只是把同一判据复用到
    详情与写路径）：学生＝本班、教师＝自己带的班（班主任 ∪ 科任）、管理员不受限；
    跨校仍由 ORM 的 `school_id` 注入挡住。

    统一返回 404 而非 403：403 等于确认「这个 id 存在、只是不给你看」，
    而 `ExcellentWork.id` 可枚举 —— 对越权访问不应泄露存在性。
    """
    s = db.get(Submission, e.submission_id)
    a = db.get(Assignment, s.assignment_id) if s else None
    if a is None:
        # 提交/作业已不存在 ⇒ 作品行本身是孤儿，与「不可见」同样处理
        raise HTTPException(status_code=404, detail="作品不存在")
    if user.role == "student":
        if a.class_id != user.class_id:
            raise HTTPException(status_code=404, detail="作品不存在")
    elif user.role == "teacher":
        if a.class_id not in get_teacher_class_ids(db, user.id):
            raise HTTPException(status_code=404, detail="作品不存在")
    return a


def get_excellent(db: Session, excellent_id: int, user: User) -> dict:
    e = db.get(ExcellentWork, excellent_id)
    if not e:
        raise HTTPException(status_code=404, detail="作品不存在")
    # 班级可见性（RBT-34）：下面的返回体含学生姓名/头像、教师评语与 AI 评语全文
    a = _ensure_excellent_visible(db, e, user)
    s = db.get(Submission, e.submission_id)
    stu = db.get(Student, s.student_id)
    cls = db.get(Classroom, a.class_id)
    comments = (
        db.query(WorkComment)
        .filter(WorkComment.excellent_id == excellent_id)
        .order_by(WorkComment.created_at.asc())
        .all()
    )
    # 聚合该提交的「批改评语」（submission_comments），与评优时的 note 打通展示
    tcs = (
        db.query(SubmissionComment)
        .filter(SubmissionComment.submission_id == s.id)
        .order_by(SubmissionComment.id.asc())
        .all()
        if s
        else []
    )
    # 两张评论表的作者/教师一次批量取（RBT-73），替代逐条 `db.get(User, ...)`
    author_ids = {c.user_id for c in comments if c.user_id} | {
        tc.teacher_id for tc in tcs if tc.teacher_id
    }
    authors = (
        {u.id: u for u in db.query(User).filter(User.id.in_(author_ids)).all()}
        if author_ids
        else {}
    )
    comment_items = []
    for c in comments:
        cd = to_dict(c)
        cu = authors.get(c.user_id)
        cd["user_name"] = cu.name if cu else None
        cd["user_avatar"] = cu.avatar if cu else None
        comment_items.append(cd)
    teacher_comments = []
    for tc in tcs:
        tcd = to_dict(tc)
        t = authors.get(tc.teacher_id)
        tcd["teacher_name"] = t.name if t else None
        teacher_comments.append(tcd)
    # AI 批改意见：优秀作品详情页同样展示（与提交详情同口径；学生侧不返回 error）
    ai_result = None
    if s:
        ai_result = (
            # 同上：结果行按全局唯一的 submission_id 定位，不参与租户过滤
            db.query(AiGradingResult)
            .execution_options(skip_tenant_filter=True)
            .filter(AiGradingResult.submission_id == s.id)
            .first()
        )
    return {
        "id": e.id,
        "note": e.note,
        "created_at": e.created_at,
        "submission": to_dict(s),
        "assignment_title": a.title if a else None,
        "assignment_id": a.id if a else None,
        "student_name": stu.name if stu else None,
        "student_avatar": get_student_avatar(db, stu),
        "class_name": cls.name if cls else None,
        "comments": comment_items,
        "teacher_comments": teacher_comments,
        "ai_grading": _ai_grading_out(ai_result, for_student=(user.role == "student")),
    }


def add_comment(db: Session, excellent_id: int, payload: dict, user: User) -> dict:
    ew = db.get(ExcellentWork, excellent_id)
    if not ew:
        raise HTTPException(status_code=404, detail="作品不存在")
    # 班级可见性（RBT-34）：写路径同样要判，否则 POST 任意 id 就能跨班写评论
    _ensure_excellent_visible(db, ew, user)
    content = (payload.get("content") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="评论内容不能为空")
    if len(content) > _WORK_COMMENT_MAX_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"评论内容过长（最多 {_WORK_COMMENT_MAX_CHARS} 字）",
        )
    c = WorkComment(
        excellent_id=excellent_id,
        user_id=user.id,
        # 同上：归属继承作品行，平台超管互评时不会落成 NULL
        school_id=ew.school_id,
        content=content,
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    d = to_dict(c)
    d["user_name"] = user.name
    d["user_avatar"] = user.avatar
    return d
