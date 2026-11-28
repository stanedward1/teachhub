"""教师侧：组卷与测验生命周期（列表 / 详情 / 建 / 改 / 发布 / 截止 / 删）。

拆分自 ``quiz_service.py``（S-1）。两条结构性约束沿用原文的论证，别简化：

1. **先校验、后落库**（:func:`create_quiz` / :func:`update_quiz`）：题目全部构造成
   对象之后才 ``db.add``。反过来会让「第 3 题非法」留下半成品草稿，被后续任意一次
   commit 顺带写进库（探针复现：两次非法建卷后测验列表从 1 份变 3 份）。
2. **发布后锁题**：已有学生作答后改题，历史 ``quiz_answers`` 会指向另一道题，
   判分与统计全部失真且无法自动修复 —— 宁可 409。
"""
from __future__ import annotations

import json
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit
from app.models import Classroom, Quiz, QuizAttempt, QuizQuestion
from app.pagination import paginate
from app.permissions import (
    get_student_by_account,
    get_teacher_class_ids,
    is_any_admin,
    is_teacher_class_owner,
)
from app.services.quiz.common import (
    _CHOICE_TYPES,
    _JUDGE_OPTIONS,
    _QTYPES,
    _attempt_out,
    _class_name,
    _clean,
    _ensure_teacher_access,
    _fill_alternatives,
    _get_class,
    _get_quiz,
    _norm_choice,
    _question_out,
    _questions_of,
    _quiz_out,
    _recalc_total,
)
from app.utils import normalize_page

# 单题分值上限（防止误填 10000 把总分打到离谱）
_MAX_QUESTION_SCORE = 100.0
# 一份测验的题量上限：前端一次渲染 + 一次提交的合理边界
_MAX_QUESTIONS = 200


# ---------------- 组卷：请求体 → Question 对象 ----------------

def _parse_options(raw) -> list[dict]:
    """把请求体里的 options 规范化成 ``[{"key","text"}, ...]``。

    接受两种形态（前端可能传对象数组，也可能从旧数据读回 JSON 字符串）：
    对象数组、JSON 字符串。缺 key 时按顺序补 A/B/C…，重复 key 报 400。
    """
    if raw in (None, "", []):
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="选项格式错误：无法解析 JSON")
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="选项格式错误：应为数组")
    out, seen = [], set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="选项格式错误：每项应为对象")
        key = _clean(item.get("key")) or chr(ord("A") + idx)
        key = key.upper()
        if len(key) != 1 or not key.isalpha():
            raise HTTPException(status_code=400, detail=f"选项标识「{key}」不合法（应为单个字母）")
        if key in seen:
            raise HTTPException(status_code=400, detail=f"选项标识「{key}」重复")
        seen.add(key)
        text = _clean(item.get("text"))
        if not text:
            raise HTTPException(status_code=400, detail=f"选项「{key}」的内容不能为空")
        out.append({"key": key, "text": text})
    return out


def build_question(
    payload: dict, order_no: int, school_id: int | None, quiz_id: int | None
) -> QuizQuestion:
    """把一条请求体校验并转换为 ``QuizQuestion``（不落库、不 commit）。

    Raises:
        HTTPException 400: 题型非法 / 题干为空 / 选项或答案与题型不匹配 / 分值越界。
    """
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail=f"第 {order_no} 题格式错误：应为对象")

    qtype = _clean(payload.get("qtype")) or "single"
    if qtype not in _QTYPES:
        raise HTTPException(status_code=400, detail=f"第 {order_no} 题题型「{qtype}」不支持")

    content = _clean(payload.get("content"))
    if not content:
        raise HTTPException(status_code=400, detail=f"第 {order_no} 题题干不能为空")

    # 分值：缺省 5 分；显式 0 也允许（「不计分的附加题」是真实场景）
    raw_score = payload.get("score", 5)
    if isinstance(raw_score, bool) or raw_score in (None, ""):
        raw_score = 5
    try:
        score = float(raw_score)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"第 {order_no} 题分值必须是数字")
    if score < 0 or score > _MAX_QUESTION_SCORE:
        raise HTTPException(
            status_code=400,
            detail=f"第 {order_no} 题分值应在 0~{_MAX_QUESTION_SCORE:g} 之间",
        )

    options = _parse_options(payload.get("options"))
    answer = _clean(payload.get("answer"))
    analysis = _clean(payload.get("analysis")) or None

    if qtype in _CHOICE_TYPES:
        if qtype == "judge":
            options = [dict(o) for o in _JUDGE_OPTIONS]
            answer = _norm_choice(answer)
            if answer not in ("A", "B"):
                raise HTTPException(
                    status_code=400, detail=f"第 {order_no} 题（判断题）答案必须是「正确」或「错误」"
                )
        else:
            if len(options) < 2:
                raise HTTPException(
                    status_code=400, detail=f"第 {order_no} 题至少需要 2 个选项"
                )
            keys = {o["key"] for o in options}
            normalized = _norm_choice(answer)
            if not normalized:
                raise HTTPException(status_code=400, detail=f"第 {order_no} 题未设置标准答案")
            unknown = [ch for ch in normalized if ch not in keys]
            if unknown:
                raise HTTPException(
                    status_code=400,
                    detail=f"第 {order_no} 题标准答案「{answer}」含不存在的选项 {'、'.join(unknown)}",
                )
            if qtype == "single" and len(normalized) != 1:
                raise HTTPException(status_code=400, detail=f"第 {order_no} 题是单选题，答案只能有一个")
            answer = normalized
    elif qtype == "fill":
        if not _fill_alternatives(answer):
            raise HTTPException(status_code=400, detail=f"第 {order_no} 题（填空题）未设置标准答案")
        options = []
    else:  # short
        # 简答题的 answer 是「参考答案」，允许为空（教师只想看学生自由发挥）
        options = []

    return QuizQuestion(
        school_id=school_id,
        quiz_id=quiz_id,
        order_no=order_no,
        qtype=qtype,
        content=content,
        options=json.dumps(options, ensure_ascii=False) if options else None,
        answer=answer or None,
        analysis=analysis,
        score=score,
    )


# ---------------- 参数解析（请求体宽松形态 → 业务值） ----------------

def _positive_int(value, label: str) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise HTTPException(status_code=400, detail=f"{label}必须是数字")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{label}必须是数字")
    if number <= 0:
        raise HTTPException(status_code=400, detail=f"{label}必须大于 0")
    return number


def _optional_float(value, label: str) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise HTTPException(status_code=400, detail=f"{label}必须是数字")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{label}必须是数字")
    if number < 0:
        raise HTTPException(status_code=400, detail=f"{label}不能为负数")
    return number


def _parse_dt(value, label: str) -> datetime | None:
    """接受 ``None`` / ``datetime`` / ISO 字符串（含结尾 Z）。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    text = _clean(str(value)).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{label}格式错误（应为 YYYY-MM-DDTHH:MM）")
    # 前端可能带时区；库列是 naive DATETIME，统一去掉 tzinfo 以免比较时抛
    # 「can't compare offset-naive and offset-aware datetimes」
    return parsed.replace(tzinfo=None)


def _ensure_window(quiz: Quiz) -> None:
    if quiz.start_at and quiz.end_at and quiz.start_at >= quiz.end_at:
        raise HTTPException(status_code=400, detail="结束时间必须晚于开始时间")


def _ensure_pass_score(quiz: Quiz) -> None:
    if quiz.pass_score is None:
        return
    if quiz.total_score and quiz.pass_score > quiz.total_score:
        raise HTTPException(status_code=400, detail="及格分不能高于满分")


# ---------------- 列表 / 详情 ----------------

def list_quizzes(
    db: Session,
    user,
    *,
    class_id: int | None = None,
    status: str | None = None,
    keyword: str = "",
    page: int | None = None,
    page_size: int | None = None,
) -> dict:
    """测验列表（按角色自动收窄可见范围）。

    - 学生：**只看到已发布/已截止**且属于本班的，附带自己的作答状态；
    - 教师：本班（班主任∪科任）∪ 自己创建的；
    - 管理员：全校。

    无权限或筛选到别人的班时返回**空列表**而不是 403：列表接口的「越权」表现应是
    「什么都看不到」，抛 403 反而告诉对方「这个班存在」，且前端下拉会弹一片红。
    """
    page, page_size = normalize_page(page, page_size)
    empty = {"items": [], "total": 0, "page": page, "page_size": page_size}
    stmt = select(Quiz).order_by(Quiz.id.desc())

    if user.role == "student":
        stu = get_student_by_account(db, user)
        if stu is None or not stu.class_id:
            return empty
        if class_id and class_id != stu.class_id:
            # 学生传了别的班：直接空结果，而不是忽略参数假装成功（那样前端会看到
            # 「切到 B 班却还是 A 班的卷子」这种错乱）
            return empty
        stmt = stmt.where(
            Quiz.class_id == stu.class_id, Quiz.status.in_(("published", "closed"))
        )
    elif not is_any_admin(user):
        if class_id:
            if not is_teacher_class_owner(db, user.id, class_id) and not _owns_any(
                db, user.id, class_id
            ):
                return empty
            stmt = stmt.where(Quiz.class_id == class_id)
        else:
            class_ids = get_teacher_class_ids(db, user.id)
            stmt = stmt.where(
                (Quiz.class_id.in_(class_ids)) | (Quiz.created_by == user.id)
            )
    elif class_id:
        stmt = stmt.where(Quiz.class_id == class_id)

    if status:
        stmt = stmt.where(Quiz.status == status)
    text = _clean(keyword)
    if text:
        stmt = stmt.where(Quiz.title.contains(text))

    rows, total = paginate(db, stmt, page, page_size)
    quiz_ids = [q.id for q in rows]
    # 两个计数都用 GROUP BY 一次取回（RBT-73：循环里发查询 ⇒ 一页 20 条 = 40 次往返）
    question_counts = _count_by(
        db, select(QuizQuestion.quiz_id, func.count()).where(QuizQuestion.quiz_id.in_(quiz_ids)).group_by(QuizQuestion.quiz_id)
    ) if quiz_ids else {}
    attempt_counts = _count_by(
        db, select(QuizAttempt.quiz_id, func.count()).where(QuizAttempt.quiz_id.in_(quiz_ids)).group_by(QuizAttempt.quiz_id)
    ) if quiz_ids else {}
    student_attempts = _attempts_of_student(db, user, quiz_ids)
    class_names = _class_names(db, [q.class_id for q in rows])

    items = []
    for quiz in rows:
        data = _quiz_out(quiz)
        data["class_name"] = class_names.get(quiz.class_id, "")
        data["question_count"] = question_counts.get(quiz.id, 0)
        data["attempt_count"] = attempt_counts.get(quiz.id, 0)
        data["my_attempt"] = _attempt_out(student_attempts.get(quiz.id), quiz)
        items.append(data)

    return {"items": items, "total": total, "page": page, "page_size": page_size}


def _count_by(db: Session, stmt) -> dict[int, int]:
    """把 ``select(父id, count())`` 的结果收成 ``{父id: 数量}``。"""
    return {row[0]: int(row[1] or 0) for row in db.execute(stmt)}


def _class_names(db: Session, class_ids: list[int]) -> dict[int, str]:
    """批量取班级名：``{class_id: name}``。列表页要显示班级，逐行 ``db.get`` 是 N+1。"""
    ids = [cid for cid in (class_ids or []) if cid is not None]
    if not ids:
        return {}
    rows = db.execute(
        select(Classroom.id, Classroom.name).where(Classroom.id.in_(set(ids)))
    ).all()
    return {cid: name for cid, name in rows}


def _owns_any(db: Session, user_id: int, class_id: int) -> bool:
    """该教师在这个班有没有自己创建的测验（有则允许按班筛选，避免「自己建的看不到」）。"""
    return (
        db.scalar(
            select(func.count())
            .select_from(Quiz)
            .where(Quiz.class_id == class_id, Quiz.created_by == user_id)
        )
        or 0
    ) > 0


def _attempts_of_student(db: Session, user, quiz_ids: list[int]) -> dict[int, QuizAttempt]:
    """一次查询取回「当前学生在这批测验上的作答」，避免列表页 N+1。"""
    if user.role != "student" or not quiz_ids:
        return {}
    stu = get_student_by_account(db, user)
    if stu is None:
        return {}
    rows = db.execute(
        select(QuizAttempt).where(
            QuizAttempt.student_id == stu.id, QuizAttempt.quiz_id.in_(quiz_ids)
        )
    ).scalars()
    return {a.quiz_id: a for a in rows}


def get_quiz(db: Session, quiz_id: int, user) -> dict:
    """测验详情：教师视角带标准答案；学生视角走 ``attempt.student_paper``。"""
    quiz = _get_quiz(db, quiz_id)
    if user.role == "student":
        raise HTTPException(status_code=403, detail="学生请通过「开始作答」获取试卷")
    _ensure_teacher_access(db, user, quiz)
    data = _quiz_out(quiz, detail=True)
    data["questions"] = [_question_out(q, with_answer=True) for q in _questions_of(db, quiz.id)]
    data["attempt_count"] = db.scalar(
        select(func.count()).select_from(QuizAttempt).where(QuizAttempt.quiz_id == quiz.id)
    )
    data["class_name"] = _class_name(db, quiz.class_id)
    return data


# ---------------- 写操作：建 / 改 / 发布 / 截止 / 删 ----------------

def create_quiz(db: Session, payload: dict, user) -> dict:
    """创建测验（草稿）。``school_id`` 必须取自**父资源班级**，不能用租户上下文。"""
    class_id = payload.get("class_id")
    if isinstance(class_id, bool) or not isinstance(class_id, int):
        raise HTTPException(status_code=400, detail="请选择班级")
    cls = _get_class(db, class_id)

    if not is_any_admin(user) and not is_teacher_class_owner(db, user.id, class_id):
        raise HTTPException(status_code=403, detail="无权在该班级发布测验")

    # 🔴 归属跟着父资源走（RBT-58）：超管上下文 school_id 为 NULL，靠 before_flush
    # 自动填充会落 NULL ⇒ 测验对全部租户不可见。这里显式取班级的 school_id。
    school_id = cls.school_id
    if school_id is None:
        raise HTTPException(
            status_code=400, detail="该班级未归属学校，请先在班级管理中补全所属学校"
        )

    title = _clean(payload.get("title"))
    if not title:
        raise HTTPException(status_code=400, detail="测验标题不能为空")

    # 🔴 顺序不能反：**先把题目全部校验并构造成对象，再落库**。
    # 若「先 flush 出 quiz 行，再逐题 build_question」，任一道题抛 400 都会把半成品
    # 测验留在 session 里，被后续任意一次 commit 顺带写进库 —— 实测留下孤儿草稿卷
    # （两次非法建卷后，测验列表从 1 份变成 3 份）。校验前置后，到这里为止库里、
    # session 里都没有任何待写对象，异常不会污染事务。
    raw_questions = payload.get("questions") or []
    if not isinstance(raw_questions, list):
        raise HTTPException(status_code=400, detail="题目格式错误：应为数组")
    if len(raw_questions) > _MAX_QUESTIONS:
        raise HTTPException(status_code=400, detail=f"题量不能超过 {_MAX_QUESTIONS} 道")
    # quiz_id 先留空，等 flush 拿到 id 后再回填
    built = [
        build_question(item, idx, school_id, None)
        for idx, item in enumerate(raw_questions, start=1)
    ]

    quiz = Quiz(
        school_id=school_id,
        class_id=class_id,
        created_by=user.id,
        title=title[:200],
        subject=_clean(payload.get("subject")) or None,
        description=_clean(payload.get("description")) or None,
        status="draft",
        duration_minutes=_positive_int(payload.get("duration_minutes"), "限时"),
        start_at=_parse_dt(payload.get("start_at"), "开始时间"),
        end_at=_parse_dt(payload.get("end_at"), "结束时间"),
        shuffle_questions=bool(payload.get("shuffle_questions")),
        show_result=payload.get("show_result", True) is not False,
        pass_score=_optional_float(payload.get("pass_score"), "及格分"),
        # 满分直接由内存里的题目累加，不再回查数据库（此时题目还没 insert）
        total_score=sum(float(q.score or 0) for q in built),
    )
    _ensure_window(quiz)
    _ensure_pass_score(quiz)

    db.add(quiz)
    try:
        db.flush()  # 拿到 quiz.id
        for q in built:
            q.quiz_id = quiz.id
        db.add_all(built)
        # 🔴 audit 必须和业务数据在同一事务里（B-1）：`audit()` 不 commit，
        # 而 `get_db()` 收尾只有 `close()` —— commit 之后再 add 的审计行会随事务丢掉，
        # 接口却照常返回 200。本包 7 处 audit 都是这个位置，改一处就要改七处。
        audit(db, user, "create_quiz", target=f"测验-{quiz.title}", class_id=quiz.class_id)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="保存失败：题号冲突，请重试")
    db.refresh(quiz)
    return get_quiz(db, quiz.id, user)


def update_quiz(db: Session, quiz_id: int, payload: dict, user) -> dict:
    """更新测验。**仅草稿可改题目/分值**，发布后只能改时间窗口与说明。

    为什么发布后锁题目：已有学生作答后改题，历史 ``quiz_answers`` 会指向
    「另一道题」，判分与统计全部失真，且无法自动修复。宁可直接 409。
    """
    quiz = _get_quiz(db, quiz_id)
    _ensure_teacher_access(db, user, quiz)

    # 发布后锁题（其余字段仍可改：说明、时间窗口常需临时调整）
    if quiz.status != "draft" and "questions" in payload:
        raise HTTPException(status_code=409, detail="测验已发布，不能再修改题目")

    # 🔴 题目先全部校验构造好，再动数据库（同 create_quiz 的理由，且这里更严重：
    # 若先删旧题再校验新题，新题一旦非法，旧题已经被 DELETE 掉 —— 草稿直接变空卷）。
    built, new_total = None, None
    if "questions" in payload:
        raw_questions = payload.get("questions") or []
        if not isinstance(raw_questions, list):
            raise HTTPException(status_code=400, detail="题目格式错误：应为数组")
        if len(raw_questions) > _MAX_QUESTIONS:
            raise HTTPException(status_code=400, detail=f"题量不能超过 {_MAX_QUESTIONS} 道")
        built = [
            build_question(item, idx, quiz.school_id, quiz.id)
            for idx, item in enumerate(raw_questions, start=1)
        ]
        new_total = sum(float(q.score or 0) for q in built)

    if "title" in payload:
        title = _clean(payload.get("title"))
        if not title:
            raise HTTPException(status_code=400, detail="测验标题不能为空")
        quiz.title = title[:200]
    if "subject" in payload:
        quiz.subject = _clean(payload.get("subject")) or None
    if "description" in payload:
        quiz.description = _clean(payload.get("description")) or None
    if "duration_minutes" in payload:
        quiz.duration_minutes = _positive_int(payload.get("duration_minutes"), "限时")
    if "start_at" in payload:
        quiz.start_at = _parse_dt(payload.get("start_at"), "开始时间")
    if "end_at" in payload:
        quiz.end_at = _parse_dt(payload.get("end_at"), "结束时间")
    if "shuffle_questions" in payload:
        quiz.shuffle_questions = bool(payload.get("shuffle_questions"))
    if "show_result" in payload:
        quiz.show_result = payload.get("show_result") is not False
    if "pass_score" in payload:
        quiz.pass_score = _optional_float(payload.get("pass_score"), "及格分")
    _ensure_window(quiz)
    # 及格线要按「本次改完之后」的满分校验，所以先落 total_score 再查
    if new_total is not None:
        quiz.total_score = new_total
    _ensure_pass_score(quiz)

    try:
        if built is not None:
            # 整卷替换：物理删旧题（quiz_answers 有 CASCADE，但草稿阶段本就不该有作答）。
            # 用 Query.delete() 而不是逐条 db.delete() —— 后者会先 SELECT 一遍再逐行删。
            # 注：Query.delete() 不经过 do_orm_execute，租户条件不注入；此处按 quiz_id
            # 过滤且父资源已通过 _get_quiz 校验归属，作用域是安全的。
            db.query(QuizQuestion).filter(QuizQuestion.quiz_id == quiz.id).delete(
                synchronize_session=False
            )
            db.add_all(built)
        audit(db, user, "update_quiz", target=f"测验-{quiz.title}", class_id=quiz.class_id)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="保存失败：题号冲突，请重试")
    db.refresh(quiz)
    return get_quiz(db, quiz.id, user)


def publish_quiz(db: Session, quiz_id: int, user) -> dict:
    """发布测验：草稿 → 已发布。题量为 0 时拒绝（否则学生打开是一张白卷）。"""
    quiz = _get_quiz(db, quiz_id)
    _ensure_teacher_access(db, user, quiz)
    if quiz.status == "published":
        return get_quiz(db, quiz.id, user)
    if quiz.status == "closed":
        raise HTTPException(status_code=409, detail="测验已截止，不能重新发布")
    if not _questions_of(db, quiz.id):
        raise HTTPException(status_code=400, detail="测验还没有题目，不能发布")

    quiz.status = "published"
    quiz.total_score = _recalc_total(db, quiz.id)
    _ensure_pass_score(quiz)
    audit(db, user, "publish_quiz", target=f"测验-{quiz.title}", class_id=quiz.class_id)
    db.commit()
    return get_quiz(db, quiz.id, user)


def close_quiz(db: Session, quiz_id: int, user) -> dict:
    """截止测验：已发布 → 已截止。已在作答的学生仍可交卷（见包 docstring）。"""
    quiz = _get_quiz(db, quiz_id)
    _ensure_teacher_access(db, user, quiz)
    if quiz.status == "draft":
        raise HTTPException(status_code=409, detail="草稿测验无需截止")
    quiz.status = "closed"
    audit(db, user, "close_quiz", target=f"测验-{quiz.title}", class_id=quiz.class_id)
    db.commit()
    return get_quiz(db, quiz.id, user)


def delete_quiz(db: Session, quiz_id: int, user) -> dict:
    """删除测验。已有学生作答时 409（作答记录是教学证据，不能连带抹掉）。"""
    quiz = _get_quiz(db, quiz_id)
    _ensure_teacher_access(db, user, quiz)
    attempt_count = (
        db.scalar(
            select(func.count()).select_from(QuizAttempt).where(QuizAttempt.quiz_id == quiz.id)
        )
        or 0
    )
    if attempt_count:
        raise HTTPException(
            status_code=409, detail=f"已有 {attempt_count} 名学生作答，不能删除（可改为截止）"
        )
    title = quiz.title
    class_id = quiz.class_id
    db.delete(quiz)  # 题目/答案随 FK CASCADE 一起删
    audit(db, user, "delete_quiz", target=f"测验-{title}", class_id=class_id)
    db.commit()
    return {"ok": True}
