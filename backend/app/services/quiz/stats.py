"""统计：交卷情况、分数分布、逐题正确率。

拆分自 ``quiz_service.py``（S-1）。

🔴 分布口径：一律**先折算成百分制**再套 ``SCORE_BANDS``。测验满分可能是 20 分
（10 题 × 2 分），直接拿原始分进五段会让整班都「不及格」。换算只写在这里，
前端不再算第二遍。
"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.constants import SCORE_BANDS, segment_index
from app.models import QuizAnswer, QuizAttempt, Student
from app.models.quiz import QUIZ_SUBJECTIVE_TYPES
from app.services.quiz.common import (
    _class_name,
    _ensure_teacher_access,
    _get_quiz,
    _questions_of,
    _quiz_out,
)


def quiz_stats(db: Session, quiz_id: int, user) -> dict:
    """测验统计：交卷情况、分数分布（换算百分制后套用全站五段口径）、逐题正确率。"""
    quiz = _get_quiz(db, quiz_id)
    _ensure_teacher_access(db, user, quiz)

    questions = _questions_of(db, quiz.id)
    attempts = list(
        db.execute(select(QuizAttempt).where(QuizAttempt.quiz_id == quiz.id)).scalars()
    )
    graded = [a for a in attempts if a.status == "graded"]
    submitted = [a for a in attempts if a.status in ("submitted", "graded")]

    class_size = int(
        db.scalar(
            select(func.count())
            .select_from(Student)
            .where(Student.class_id == quiz.class_id, Student.is_dropped_out.is_(False))
        )
        or 0
    )
    full = float(quiz.total_score or 0)

    # 分布一律折算成百分制再套 SCORE_BANDS：测验满分可能是 20 分（10 题×2 分），
    # 直接拿原始分进五段会让整班都「不及格」。换算口径写在一处，前端不再算。
    buckets = [
        {"key": b["key"], "label": b["label"], "name": b["name"], "count": 0}
        for b in SCORE_BANDS
    ]
    percentages = []
    for a in graded:
        pct = (float(a.total_score) / full * 100) if full > 0 else 0.0
        percentages.append(round(pct, 1))
        buckets[segment_index(pct)]["count"] += 1

    scores = [float(a.total_score) for a in graded]
    pass_line = quiz.pass_score
    passed = (
        len([s for s in scores if s >= float(pass_line)]) if pass_line is not None else None
    )
    pass_rate = round(passed / len(scores) * 100, 1) if pass_line is not None and scores else None

    # 逐题正确率：一次 join 取回全部明细后在 Python 聚合（一个班一二十题，行数很小）
    per_question = []
    if questions:
        rows = db.execute(
            select(
                QuizAnswer.question_id, QuizAnswer.is_correct, QuizAnswer.score
            )
            .join(QuizAttempt, QuizAttempt.id == QuizAnswer.attempt_id)
            .where(QuizAttempt.quiz_id == quiz.id, QuizAttempt.status.in_(("submitted", "graded")))
        ).all()
        agg: dict[int, dict] = {
            q.id: {"answered": 0, "correct": 0, "score_sum": 0.0} for q in questions
        }
        for qid, is_correct, score in rows:
            slot = agg.get(qid)
            if slot is None:
                continue
            slot["answered"] += 1
            slot["score_sum"] += float(score or 0)
            if is_correct:
                slot["correct"] += 1
        for q in questions:
            slot = agg[q.id]
            judged = slot["answered"]
            per_question.append(
                {
                    "id": q.id,
                    "order_no": q.order_no,
                    "qtype": q.qtype,
                    "content": q.content,
                    "score": q.score,
                    "answered": judged,
                    "correct": slot["correct"],
                    # 主观题的 correct 恒为 0（is_correct 为 NULL），正确率置 None
                    "correct_rate": (
                        round(slot["correct"] / judged * 100, 1)
                        if judged and q.qtype not in QUIZ_SUBJECTIVE_TYPES
                        else None
                    ),
                    "avg_score": round(slot["score_sum"] / judged, 2) if judged else 0.0,
                }
            )

    return {
        "quiz": _quiz_out(quiz, detail=True),
        "class_name": _class_name(db, quiz.class_id),
        "class_size": class_size,
        "started": len(attempts),
        "submitted": len(submitted),
        "graded": len(graded),
        "pending_grading": len(submitted) - len(graded),
        "unstarted": max(0, class_size - len(attempts)),
        "avg_score": round(sum(scores) / len(scores), 2) if scores else 0.0,
        "max_score": max(scores) if scores else 0.0,
        "min_score": min(scores) if scores else 0.0,
        "avg_percent": round(sum(percentages) / len(percentages), 1) if percentages else 0.0,
        "pass_score": pass_line,
        "passed": passed,
        "pass_rate": pass_rate,
        "distribution": buckets,
        "questions": per_question,
    }
