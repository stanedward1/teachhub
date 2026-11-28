"""作答：学生侧三连（取卷 / 交卷 / 看结果）+ 教师侧交卷列表。

拆分自 ``quiz_service.py``（S-1）。

两条容易改错的点：
1. **取卷不下发答案**：:func:`student_paper` 的题目走 ``_question_out(with_answer=False)``，
   学生会话里从头到尾拿不到 ``answer`` / ``analysis``。
2. **交卷时长由服务端算**（R-1）：``duration_seconds`` 决定输出里的 ``overtime``，
   采信客户端等于把「有没有超时」的判定权交给学生。
"""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit, batch_student_avatar_map, batch_student_map
from app.models import QuizAnswer, QuizAttempt, Student
from app.models.quiz import QUIZ_SUBJECTIVE_TYPES
from app.pagination import paginate
from app.services.quiz.common import (
    _attempt_out,
    _class_name,
    _ensure_open,
    _ensure_teacher_access,
    _get_quiz,
    _now,
    _question_out,
    _questions_of,
    _quiz_out,
    _student_self,
)
from app.services.quiz.grading import judge
from app.utils import normalize_page


def student_paper(db: Session, quiz_id: int, user) -> dict:
    """学生开始/继续作答，返回**已剥离答案**的试卷。

    行为：
    - 首次调用 → 创建 ``in_progress`` 作答记录并把 ``started_at`` 落库；
    - 已有未交卷记录 → 直接返回（刷新页面不会重置计时）；
    - 已交卷 → 409，前端应跳「我的成绩」。

    🔴 返回的题目走 ``with_answer=False`` 白名单，标准答案与解析不出网。
    """
    quiz = _get_quiz(db, quiz_id)
    student = _student_self(db, user, quiz)
    now = _now()
    _ensure_open(quiz, now)

    attempt = _find_attempt(db, quiz.id, student.id)
    if attempt is not None and attempt.status != "in_progress":
        raise HTTPException(status_code=409, detail="你已经交卷，不能重复作答")

    if attempt is None:
        attempt = QuizAttempt(
            school_id=quiz.school_id,
            quiz_id=quiz.id,
            student_id=student.id,
            status="in_progress",
            started_at=now,
            objective_score=0,
            subjective_score=0,
            total_score=0,
        )
        db.add(attempt)
        try:
            db.commit()
        except IntegrityError:
            # 双击「开始作答」：唯一索引拦下第二个请求，退化为「用已有记录」
            # （与 submissions.submit 同款兜底，返回 200 而不是让用户看到 500）
            db.rollback()
            attempt = _find_attempt(db, quiz.id, student.id)
            if attempt is None:
                raise HTTPException(status_code=409, detail="作答记录创建失败，请重试")
        else:
            db.refresh(attempt)

    questions = _questions_of(db, quiz.id)
    saved = {
        a.question_id: a.answer
        for a in db.execute(
            select(QuizAnswer).where(QuizAnswer.attempt_id == attempt.id)
        ).scalars()
    }
    return {
        "quiz": _quiz_out(quiz, detail=True),
        "class_name": _class_name(db, quiz.class_id),
        "attempt": _attempt_out(attempt, quiz),
        "questions": [_question_out(q, with_answer=False) for q in questions],
        # 断线重连时把「已经答过什么」一并带回去，避免学生重答一遍
        "saved_answers": saved,
    }


def _find_attempt(db: Session, quiz_id: int, student_id: int) -> QuizAttempt | None:
    return db.execute(
        select(QuizAttempt).where(
            QuizAttempt.quiz_id == quiz_id, QuizAttempt.student_id == student_id
        )
    ).scalars().first()


def submit_quiz(db: Session, quiz_id: int, payload: dict, user) -> dict:
    """交卷并**在服务端重算**全部客观题得分。

    请求体只认 ``answers: [{question_id, answer}]``；任何 ``score`` / ``is_correct``
    字段都被忽略 —— 判分权在服务端。
    """
    quiz = _get_quiz(db, quiz_id)
    student = _student_self(db, user, quiz)
    attempt = _find_attempt(db, quiz.id, student.id)
    if attempt is None:
        raise HTTPException(status_code=400, detail="尚未开始作答")
    if attempt.status != "in_progress":
        raise HTTPException(status_code=409, detail="本次测验已交卷")

    raw_answers = payload.get("answers") or []
    if not isinstance(raw_answers, list):
        raise HTTPException(status_code=400, detail="答案格式错误：应为数组")

    questions = {q.id: q for q in _questions_of(db, quiz.id)}
    if not questions:
        raise HTTPException(status_code=409, detail="测验没有题目，无法交卷")

    submitted: dict[int, str] = {}
    for item in raw_answers:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="答案格式错误：每项应为对象")
        qid = item.get("question_id")
        if isinstance(qid, bool) or not isinstance(qid, int):
            raise HTTPException(status_code=400, detail="答案格式错误：缺少 question_id")
        if qid not in questions:
            # 明确 400 而不是静默丢弃：静默丢会让学生「答了却没分」且无人知晓
            raise HTTPException(status_code=400, detail=f"题目 {qid} 不属于本次测验")
        submitted[qid] = "" if item.get("answer") is None else str(item.get("answer"))

    now = _now()
    db.query(QuizAnswer).filter(QuizAnswer.attempt_id == attempt.id).delete(
        synchronize_session=False
    )
    db.flush()

    objective = 0.0
    has_subjective = False
    for qid, question in questions.items():
        if question.qtype in QUIZ_SUBJECTIVE_TYPES:
            has_subjective = True
        ok, got = judge(question, submitted.get(qid, ""))
        if ok is not None:
            objective += got
        db.add(
            QuizAnswer(
                school_id=attempt.school_id,
                attempt_id=attempt.id,
                question_id=qid,
                answer=submitted.get(qid, ""),
                is_correct=ok,
                score=got,
            )
        )

    attempt.status = "submitted" if has_subjective else "graded"
    attempt.submitted_at = now
    attempt.objective_score = objective
    attempt.subjective_score = 0.0
    attempt.total_score = objective
    if attempt.status == "graded":
        attempt.graded_at = now  # graded_by 为空 ⇒ 全自动判分
    # 🔴 时长一律服务端算（R-1）：`duration_seconds` 决定输出里的 `overtime`，是教师判断
    # 「有没有超时」的唯一依据，采信客户端等于把判定权交给学生 —— 报个 0 就永远不超时。
    # `started_at` 同样是服务端写的，两端同源同时钟，`now - started_at` 就是真实墙钟时长；
    # 客户端值只在 `started_at` 缺失（历史脏数据）时兜底，且仍要过一遍类型检查。
    server_elapsed = (
        max(0, int((now - attempt.started_at).total_seconds()))
        if attempt.started_at
        else None
    )
    if server_elapsed is not None:
        attempt.duration_seconds = server_elapsed
    else:
        elapsed = payload.get("duration_seconds")
        attempt.duration_seconds = (
            elapsed
            if isinstance(elapsed, int) and not isinstance(elapsed, bool) and elapsed >= 0
            else None
        )

    try:
        audit(
            db,
            user,
            "submit_quiz",
            target=f"测验-{quiz.title}",
            class_id=quiz.class_id,
            student_id=student.id,
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="本次测验已交卷")
    db.refresh(attempt)
    return {
        "attempt": _attempt_out(attempt, quiz),
        "show_result": bool(quiz.show_result),
        # 未开启「交卷即出分」时不给分数，但**给出客观题是否已自动判完**，
        # 否则学生不知道要不要等老师
        "total_score": attempt.total_score if quiz.show_result else None,
        "need_manual_grading": attempt.status == "submitted",
    }


def my_result(db: Session, quiz_id: int, user) -> dict:
    """学生查看自己的成绩与逐题明细

    可见性口径：
    - 未交卷 → 409
    - ``show_result=False`` 且教师尚未判完 → 只回「已交卷」，不给分、不给答案
    - 否则给出总分与逐题明细（含正确答案与解析）
    """
    quiz = _get_quiz(db, quiz_id)
    student = _student_self(db, user, quiz)
    attempt = _find_attempt(db, quiz.id, student.id)
    if attempt is None:
        raise HTTPException(status_code=404, detail="你还没有作答本次测验")
    if attempt.status == "in_progress":
        raise HTTPException(status_code=409, detail="你还没有交卷")

    reveal = bool(quiz.show_result) or attempt.status == "graded"
    data = {
        "quiz": _quiz_out(quiz, detail=True),
        "attempt": _attempt_out(attempt, quiz),
        "reveal": reveal,
        "details": [],
    }
    if not reveal:
        return data

    questions = _questions_of(db, quiz.id)
    answers = {
        a.question_id: a
        for a in db.execute(
            select(QuizAnswer).where(QuizAnswer.attempt_id == attempt.id)
        ).scalars()
    }
    for q in questions:
        a = answers.get(q.id)
        item = _question_out(q, with_answer=True)
        item.update(
            {
                "my_answer": a.answer if a else "",
                "is_correct": a.is_correct if a else None,
                "got_score": a.score if a else 0,
                "comment": a.comment if a else None,
            }
        )
        data["details"].append(item)
    return data


def list_attempts(
    db: Session, quiz_id: int, user, *, page: int | None = None, page_size: int | None = None
) -> dict:
    """交卷列表（教师）。附「未交卷名单」——教师最常问的是「谁没交」。"""
    quiz = _get_quiz(db, quiz_id)
    _ensure_teacher_access(db, user, quiz)

    stmt = (
        select(QuizAttempt)
        .where(QuizAttempt.quiz_id == quiz.id)
        .order_by(QuizAttempt.id.desc())
    )
    page, page_size = normalize_page(page, page_size)
    rows, total = paginate(db, stmt, page, page_size)
    stu_map = batch_student_map(db, [a.student_id for a in rows])
    avatar_map = batch_student_avatar_map(db, [a.student_id for a in rows])
    items = []
    for a in rows:
        info = stu_map.get(a.student_id) or {}
        data = _attempt_out(a, quiz)
        data.update(
            {
                "student_id": a.student_id,
                "student_name": info.get("name") or "（已删除）",
                "student_no": info.get("no") or "",
                "student_avatar": avatar_map.get(a.student_id),
            }
        )
        items.append(data)

    # 未交卷 / 未开始名单（一次查询：本班已作答的 student_id 集合）
    done_ids = {
        sid
        for (sid,) in db.execute(
            select(QuizAttempt.student_id).where(QuizAttempt.quiz_id == quiz.id)
        )
    }
    pending = [
        {"id": s.id, "name": s.name, "student_no": s.student_no}
        for s in db.execute(
            select(Student)
            .where(Student.class_id == quiz.class_id, Student.is_dropped_out.is_(False))
            .order_by(Student.student_no, Student.id)
        ).scalars()
        if s.id not in done_ids
    ]

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pending": pending,
        "question_count": len(_questions_of(db, quiz.id)),
    }
