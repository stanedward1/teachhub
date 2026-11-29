"""判分：客观题纯函数 + 主观题人工判分 + 答卷详情。

拆分自 ``quiz_service.py``（S-1）。:func:`judge` 是**唯一**值得写单测的部分 ——
它不碰数据库、不碰 Session，输入 ``(题目, 学生作答)`` 输出 ``(是否正确, 得分)``。
调它之前请先读三条判分口径：多选按字母升序归一、填空 ``||`` 多解 + 去空白 + casefold、
主观题恒 ``(None, 0)``（``is_correct IS NULL`` 就是「待教师判」的标记）。
"""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import audit
from app.models import QuizAnswer, QuizAttempt, QuizQuestion, Student
from app.models.quiz import QUIZ_SUBJECTIVE_TYPES
from app.services.quiz.common import (
    answers_by_question,
    _attempt_out,
    _clean,
    _ensure_teacher_access,
    _fill_alternatives,
    _get_quiz,
    _norm_choice,
    _norm_fill,
    _now,
    _question_out,
    _questions_of,
)


def judge(question: QuizQuestion, raw_answer) -> tuple[bool | None, float]:
    """自动判分单题，返回 ``(是否正确, 得分)``。

    主观题（简答）恒返回 ``(None, 0)``：``is_correct IS NULL`` 就是「待教师判」的标记，
    教师判分时把得分写进来即可，不需要额外的状态列。
    """
    if question.qtype in QUIZ_SUBJECTIVE_TYPES:
        return None, 0.0
    full = float(question.score or 0)
    if question.qtype in ("single", "judge", "multiple"):
        ok = _norm_choice(raw_answer) == _norm_choice(question.answer)
    elif question.qtype == "fill":
        alts = _fill_alternatives(question.answer)
        ok = bool(alts) and _norm_fill(raw_answer) in alts
    else:  # 未知题型：不倒扣、不判对，交教师处理
        return None, 0.0
    return ok, (full if ok else 0.0)


def _validated_grades(grades: list, questions: dict, subjective: set) -> list[tuple]:
    """校验判分 payload：逐项类型 / 主观题归属 / 分数钳位，返回 ``[(qid, score, comment)]``。

    两段式（先整体校验、后统一落库）：任何一项非法直接 400，此时**尚未发生任何写
    操作** —— 与原「边校验边写、失败靠不 commit 丢弃」的最终状态一致，但更干净。
    得分按 ``[0, 题目分值]`` 钳位（服务层钳位，schema 不加 ge/le —— 与 RBT-82 同口径）。
    """
    items = []
    for item in grades:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="判分格式错误：每项应为对象")
        qid = item.get("question_id")
        if isinstance(qid, bool) or not isinstance(qid, int):
            raise HTTPException(status_code=400, detail="判分格式错误：缺少 question_id")
        if qid not in subjective:
            raise HTTPException(status_code=400, detail=f"题目 {qid} 不是主观题，不能人工判分")
        question = questions[qid]
        full = float(question.score or 0)
        raw = item.get("score", 0)
        if isinstance(raw, bool):
            raise HTTPException(status_code=400, detail="判分必须是数字")
        try:
            score = float(raw if raw not in (None, "") else 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="判分必须是数字")
        score = max(0.0, min(score, full))  # 钳位：不超满分、不为负
        items.append((qid, score, _clean(item.get("comment"))))
    return items


def _apply_subjective_grades(db: Session, attempt: QuizAttempt, answers: dict, subjective: set, items: list) -> None:
    """先把所有主观题归零，再按 payload 覆盖 —— 这样「教师改低了某题分数」也能生效，
    而不是只会累加。"""
    for qid in subjective:
        a = answers.get(qid)
        if a is not None:
            a.score = 0.0

    for qid, score, comment in items:
        answer_row = answers.get(qid)
        if answer_row is None:
            # 学生没答这道题、交卷时也没生成明细（理论上不会发生），补一行以免丢分
            answer_row = QuizAnswer(
                school_id=attempt.school_id,
                attempt_id=attempt.id,
                question_id=qid,
                answer="",
                is_correct=None,
                score=0,
            )
            db.add(answer_row)
            answers[qid] = answer_row
        answer_row.score = score
        # 主观题的 is_correct 交由「是否拿到满分」表达，不在这里判对错：
        # 简答题「对/错」本身没有客观依据，硬判会给统计带来噪音
        if comment:
            answer_row.comment = comment


def _attempt_section_scores(db: Session, attempt_id: int) -> tuple[float, float]:
    """客观题 / 主观题分别求和（两个聚合只差 qtype 过滤方向），返回 ``(客观, 主观)``。"""
    agg = select(func.coalesce(func.sum(QuizAnswer.score), 0)).join(
        QuizQuestion, QuizQuestion.id == QuizAnswer.question_id
    )
    objective = db.scalar(
        agg.where(
            QuizAnswer.attempt_id == attempt_id,
            QuizQuestion.qtype.notin_(tuple(QUIZ_SUBJECTIVE_TYPES)),
        )
    )
    subjective_total = db.scalar(
        agg.where(
            QuizAnswer.attempt_id == attempt_id,
            QuizQuestion.qtype.in_(tuple(QUIZ_SUBJECTIVE_TYPES)),
        )
    )
    return float(objective or 0), float(subjective_total or 0)


def grade_attempt(db: Session, quiz_id: int, attempt_id: int, payload: dict, user) -> dict:
    """教师给主观题判分（一次提交即最终判定，可重复调用覆盖）。

    请求体：``{"grades": [{"question_id": 1, "score": 6, "comment": "..."}]}``

    - 只接受**主观题**（简答）；客观题分数由 :func:`judge` 决定，不允许人工改动，
      否则「同一份卷子两次判分不同」将无法解释。
    - 得分按 ``[0, 题目分值]`` 钳位（服务层钳位，schema 不加 ge/le —— 与 RBT-82 同口径）。
    - 未在 payload 中出现的主观题按 **0 分**计，即「本次判分就是最终结果」。
    """
    quiz = _get_quiz(db, quiz_id)
    _ensure_teacher_access(db, user, quiz)
    attempt = db.get(QuizAttempt, attempt_id)
    if attempt is None or attempt.quiz_id != quiz.id:
        raise HTTPException(status_code=404, detail="作答记录不存在")
    if attempt.status == "in_progress":
        raise HTTPException(status_code=409, detail="该学生尚未交卷")

    questions = {q.id: q for q in _questions_of(db, quiz.id)}
    subjective = {qid for qid, q in questions.items() if q.qtype in QUIZ_SUBJECTIVE_TYPES}
    if not subjective:
        raise HTTPException(status_code=400, detail="本次测验没有需要人工判分的题目")

    grades = payload.get("grades") or []
    if not isinstance(grades, list):
        raise HTTPException(status_code=400, detail="判分格式错误：应为数组")

    answers = answers_by_question(db, attempt.id)
    items = _validated_grades(grades, questions, subjective)
    _apply_subjective_grades(db, attempt, answers, subjective, items)

    db.flush()
    objective, subjective_total = _attempt_section_scores(db, attempt.id)
    attempt.objective_score = objective
    attempt.subjective_score = subjective_total
    attempt.total_score = objective + subjective_total
    attempt.status = "graded"
    attempt.graded_by = user.id
    attempt.graded_at = _now()
    # 学生信息在 commit 之前取好：commit 会让 ORM 对象过期，之后再读 `stu.name` 又要
    # 发一次 SELECT；而 audit 的 target 正需要它。
    stu = db.get(Student, attempt.student_id)
    stu_name = stu.name if stu else ""
    stu_no = stu.student_no if stu else ""
    audit(
        db,
        user,
        "grade_quiz",
        target=f"测验-{quiz.title}-{stu_name or attempt.student_id}",
        class_id=quiz.class_id,
        student_id=attempt.student_id,
    )
    db.commit()
    db.refresh(attempt)

    data = _attempt_out(attempt, quiz)
    data.update(
        {
            "student_id": attempt.student_id,
            "student_name": stu_name,
            "student_no": stu_no,
        }
    )
    return data


def attempt_detail(db: Session, quiz_id: int, attempt_id: int, user) -> dict:
    """单份答卷详情（教师判分用）：题干 + 标准答案 + 学生作答 + 当前得分。

    与学生侧 ``attempt.my_result`` 的区别：教师视角**始终**带答案与解析（不受
    ``show_result`` 影响 —— 那个开关管的是学生能看到什么），并且允许作答尚未交卷
    （教师想中途查看也应当允许）。
    """
    quiz = _get_quiz(db, quiz_id)
    _ensure_teacher_access(db, user, quiz)
    attempt = db.get(QuizAttempt, attempt_id)
    if attempt is None or attempt.quiz_id != quiz.id:
        raise HTTPException(status_code=404, detail="作答记录不存在")

    stu = db.get(Student, attempt.student_id)
    answers = answers_by_question(db, attempt.id)
    items = []
    for q in _questions_of(db, quiz.id):
        a = answers.get(q.id)
        item = _question_out(q, with_answer=True)
        item.update(
            {
                "my_answer": a.answer if a else "",
                "is_correct": a.is_correct if a else None,
                "got_score": a.score if a else 0,
                "comment": a.comment if a else None,
                # 主观题标记给前端：只有这些行可以改分
                "manual": q.qtype in QUIZ_SUBJECTIVE_TYPES,
            }
        )
        items.append(item)

    data = _attempt_out(attempt, quiz)
    data.update(
        {
            "student_id": attempt.student_id,
            "student_name": stu.name if stu else "（已删除）",
            "student_no": stu.student_no if stu else "",
            "quiz_title": quiz.title,
            "total_score": attempt.total_score,
            "max_score": quiz.total_score,
            "details": items,
        }
    )
    return data
