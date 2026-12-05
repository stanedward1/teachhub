"""优秀作品业务服务层：ExcellentWork 写路径的唯一真源（自 homework_service / ai_grading 收敛）。

ExcellentWork 有两个写入方：教师评选（``homework_service.mark_excellent``）与
AI 自动入库（``ai_grading._publish_excellent``）。三条领域规则以前在两处各写
一份、注释措辞高度相似 —— 演进漏一处＝教师评选与 AI 入库行为分叉（同型问题
曾以「展示分数合成两套」实锤过）。现收敛为本模块唯一真源：

1. 🔴 ``excellent_works.submission_id`` 唯一索引是**全局**的，「是否已入选」预检
   必须 ``skip_tenant_filter``：``school_id`` 为 NULL 或属他校的行查不出来，插入时
   却照样撞唯一键 —— 用户拿到 409「数据冲突」这种无法自救的提示，而不是
   「该作品已入选优秀」这种可理解的提示。预检与唯一索引必须同口径。
2. 🔴 ``school_id`` 必须显式取**提交所属学校**（``submission.school_id``）：
   交给 ORM 自动填充，在平台超管（school_id 为 NULL）或后台线程（租户上下文为
   None）上下文里是空操作 ⇒ 行落成 NULL 对**所有**学校不可见（列表/详情/学生端
   全查不到），而唯一索引仍会拦住重复插入，形成「看不见却撞键」的死局。
3. 已存在 ⇒ 不重复写入；**语义由调用方决定** —— 教师评选侧转 400
   「该作品已入选优秀」（全站唯一刻意保留 400 的唯一性口径），AI 自动入库侧静默跳过。

依赖方向：本模块只依赖 models / permissions / pagination / audit / utils，
**不 import 任何业务 service**，因此 ``ai_grading`` / ``homework_service``
均可顶层导入本模块而零循环风险。鉴权不在这里：调用方务必先完成租户可见性
+ 归属校验（``db.get(Submission, ...)`` 带租户过滤）——``mark_excellent`` /
``unmark_excellent`` 留在 ``homework_service`` 的原因（需 ``_ensure_submission_operable``）。
"""
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import batch_student_avatar_map
from app.models import (
    Assignment,
    Classroom,
    ExcellentWork,
    Student,
    Submission,
    User,
    WorkComment,
)
from app.pagination import paginate
from app.permissions import get_teacher_class_ids
from app.utils import get_or_404, normalize_page, to_dict

# 优秀作品「互评」评论长度上限。`WorkComment.content` 是 Text（库层无上限），
# 若不在服务层挡，任意 id + 一兆字符串就能写进库（RBT-34）。
_WORK_COMMENT_MAX_CHARS = 1000


def find_of_submission(db: Session, submission_id: int) -> ExcellentWork | None:
    """按 `submission_id` 查优秀作品行，**忽略租户过滤**（规则 1 的唯一实现）。

    调用方务必要先完成**租户可见性 + 归属**校验（`db.get(Submission, ...)` 是带租户
    过滤的），本函数只解决「看不见却撞键」的口径问题，不承担鉴权。
    """
    return (
        db.query(ExcellentWork)
        .execution_options(skip_tenant_filter=True)
        .filter(ExcellentWork.submission_id == submission_id)
        .first()
    )


def create_excellent(
    db: Session,
    submission: Submission,
    *,
    selected_by: int,
    note: str,
    source: str,
) -> ExcellentWork | None:
    """优秀作品写入**唯一原语**（规则 1/2/3 的收敛点）。

    Args:
        db: 数据库会话（调用方已做过鉴权与提交归属校验）。
        submission: 提交行（``school_id`` 从这里显式取，规则 2）。
        selected_by: 评选人（教师评选＝操作者；AI 自动入库＝开关开启者）。
        note: 评选附言。
        source: ``"manual"`` / ``"ai_recommended"`` / ``"ai_auto_publish"``。

    Returns:
        新建的 ``ExcellentWork``（已 ``db.add``，**未 commit**）；已存在返回
        ``None``（不重复写入，规则 3 —— 语义由调用方决定）。commit 由调用方
        在自己的 audit 之后统一执行（写入与审计同生共死，RBT-74 同哲学）。
    """
    if find_of_submission(db, submission.id) is not None:
        return None
    e = ExcellentWork(
        submission_id=submission.id,
        selected_by=selected_by,
        # 规则 2：归属显式取「提交所属学校」，绝不依赖 ORM 自动填充
        school_id=submission.school_id,
        note=note,
        source=source,
    )
    db.add(e)
    return e


def ensure_visible(db: Session, e: ExcellentWork, user: User) -> Assignment:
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
    # ⚠️ 此处不用 get_or_404 收敛：两个 get（Submission/Assignment）经条件表达式合并为
    # 一个 404 判据（任一缺失 ⇒ 作品行是孤儿，与「不可见」同口径 404），非「单行 get +
    # 紧跟 raise」的两步形态，强收会拆散孤儿语义（REVIEW-2026-12-05-APIFLASK 跳过项）。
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
    #   grep -n "normalize_page" app/pagination.py app/services/excellent_service.py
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


def add_comment(db: Session, excellent_id: int, payload: dict, user: User) -> dict:
    ew = get_or_404(db, ExcellentWork, excellent_id, detail="作品不存在")
    # 班级可见性（RBT-34）：写路径同样要判，否则 POST 任意 id 就能跨班写评论
    ensure_visible(db, ew, user)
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
