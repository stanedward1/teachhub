"""在线测验的共享底座：常量、归一化纯函数、权限判据、取数与响应序列化。

拆分自 ``quiz_service.py``（S-1，2026-11-26）。本模块**不做任何写操作**，只被
``crud`` / ``attempt`` / ``grading`` / ``stats`` 单向引用，不存在循环导入。

🔴 这里承载三条红线的「读侧」
1. :func:`_question_out` 的 ``with_answer=False`` 走**白名单构造** —— ``answer`` /
   ``analysis`` 根本不进 dict，不是「取回来再让前端隐藏」。
2. :func:`_student_self` 是学生侧唯一入口：角色、档案归属班级、是否退学三项一起判。
3. :func:`_ensure_teacher_access` = 管理员 ∪ 本班班主任/科任 ∪ **创建者**。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Classroom, Quiz, QuizAnswer, QuizAttempt, QuizQuestion, Student
from app.permissions import get_student_by_account, is_any_admin, is_teacher_class_owner

logger = logging.getLogger("teachhub.quiz")

# 题型白名单（与 models.quiz 的注释同源，导出给 schema / 前端校验用）
_QTYPES = ("single", "multiple", "judge", "fill", "short")
_CHOICE_TYPES = ("single", "multiple", "judge")
# 判断题选项由后端固定生成：走与选择题完全相同的判分路径，避免多一套 if 分支
_JUDGE_OPTIONS = [{"key": "A", "text": "正确"}, {"key": "B", "text": "错误"}]

# 判断题答案别名 → **规范字母**（单一来源，Excel 导入 bulk 与 AI 出题 ai_gen 共用）。
# 键口径：ascii 键一律小写（"a"/"x"），中文/符号键原样；值是 build_question 的
# 判断题内部口径 A=正确 / B=错误（``_norm_choice`` 只保留字母，中文必须先归一，
# 否则 400）。查找前先 ``strip``，ascii 再 ``lower``，中文原样。
JUDGE_ANSWER_ALIASES = {
    "正确": "A",
    "对": "A",
    "√": "A",
    "a": "A",
    "错误": "B",
    "错": "B",
    "×": "B",
    "x": "B",
    "b": "B",
}


# ---------------- 归一化（纯函数，无 db 依赖） ----------------

def _clean(value) -> str:
    return (value or "").strip()


def _norm_choice(answer) -> str:
    """选择题/判断题答案归一：只保留字母、转大写、去重后按字母升序。

    排序是关键：多选题 ``"CA"`` 与 ``"AC"`` 必须判为同一答案，
    否则「学生点选顺序不同」会被判错（这是最容易写错的一处）。
    """
    letters = {ch for ch in _clean(str(answer or "")).upper() if ch.isalpha()}
    return "".join(sorted(letters))


def _norm_fill(text) -> str:
    """填空题比对归一：去掉全部空白（含全角空格 U+3000，``str.split()`` 已覆盖）、
    转小写。中英文标点不做替换 —— 那会让「(1)」与「（1）」混为一谈，
    反而掩盖学生的真实作答差异。
    """
    return "".join(str(text or "").split()).casefold()


def _fill_alternatives(standard) -> set[str]:
    """填空题标准答案拆多解：``"TCP||传输控制协议"`` → 两个可接受答案。"""
    return {
        norm
        for norm in (_norm_fill(part) for part in _clean(standard).split("||"))
        if norm
    }


# ---------------- 权限与取数 ----------------

def _get_quiz(db: Session, quiz_id: int) -> Quiz:
    quiz = db.get(Quiz, quiz_id)
    if quiz is None:
        raise HTTPException(status_code=404, detail="测验不存在")
    return quiz


def _get_class(db: Session, class_id: int) -> Classroom:
    cls = db.get(Classroom, class_id)
    if cls is None:
        raise HTTPException(status_code=404, detail="班级不存在")
    return cls


def _ensure_teacher_access(db: Session, user, quiz: Quiz) -> None:
    """教师侧写权限：管理员 ∪ 本班班主任/科任 ∪ **创建者**。

    带上创建者，是因为「教师调岗后仍要能管理自己建的测验」——与作业可见性同一口径
    （``_check_teacher_assignment_access``）。少这一条会让改班后的老师连自己的卷子
    都删不掉。
    """
    if is_any_admin(user):
        return
    if quiz.created_by == user.id:
        return
    if is_teacher_class_owner(db, user.id, quiz.class_id):
        return
    raise HTTPException(status_code=403, detail="无权管理该测验")


def _student_self(db: Session, user, quiz: Quiz) -> Student:
    """学生侧：解析当前账号的档案，并校验其属于测验面向的班级。"""
    if user.role != "student":
        raise HTTPException(status_code=403, detail="仅学生可作答")
    stu = get_student_by_account(db, user)
    if stu is None:
        raise HTTPException(status_code=404, detail="未找到对应的学生档案")
    if stu.class_id != quiz.class_id:
        raise HTTPException(status_code=403, detail="该测验不属于你所在的班级")
    if stu.is_dropped_out:
        raise HTTPException(status_code=403, detail="该学生已退学，无法参加测验")
    return stu


def _now() -> datetime:
    return datetime.now()


def _ensure_open(quiz: Quiz, now: datetime) -> None:
    """开始作答前的窗口校验（只挡「开始」，不挡「交卷」，见包 docstring）。"""
    if quiz.status == "draft":
        raise HTTPException(status_code=409, detail="测验尚未发布")
    if quiz.status == "closed":
        raise HTTPException(status_code=409, detail="测验已截止")
    if quiz.start_at and now < quiz.start_at:
        raise HTTPException(status_code=403, detail="测验尚未开始")
    if quiz.end_at and now > quiz.end_at:
        raise HTTPException(status_code=403, detail="测验已结束")


def _questions_of(db: Session, quiz_id: int) -> list[QuizQuestion]:
    return list(
        db.execute(
            select(QuizQuestion)
            .where(QuizQuestion.quiz_id == quiz_id)
            .order_by(QuizQuestion.order_no, QuizQuestion.id)
        ).scalars()
    )


def answers_by_question(db: Session, attempt_id: int) -> dict[int, QuizAnswer]:
    """一次查询取整场答题记录，按 question_id 建索引（attempt 回显与判分共用）。"""
    return {
        a.question_id: a
        for a in db.execute(
            select(QuizAnswer).where(QuizAnswer.attempt_id == attempt_id)
        ).scalars()
    }


def _recalc_total(db: Session, quiz_id: int) -> float:
    """按当前题目重算满分（发布、增删题后调用）。"""
    total = db.scalar(
        select(func.coalesce(func.sum(QuizQuestion.score), 0)).where(
            QuizQuestion.quiz_id == quiz_id
        )
    )
    return float(total or 0)


def _class_name(db: Session, class_id: int | None) -> str:
    if not class_id:
        return ""
    cls = db.get(Classroom, class_id)
    return cls.name if cls else ""


# ---------------- 输出序列化 ----------------

def _question_out(q: QuizQuestion, *, with_answer: bool) -> dict:
    """题目输出。

    ``with_answer=False`` 时**只走白名单字段**：``answer`` / ``analysis`` 根本不进
    dict，前端拿不到（不是「拿回来再隐藏」）。这一条是学生侧的安全边界。
    """
    options = []
    if q.options:
        try:
            options = json.loads(q.options)
        except (ValueError, TypeError):
            options = []
    data = {
        "id": q.id,
        "order_no": q.order_no,
        "qtype": q.qtype,
        "content": q.content,
        "options": options,
        "score": q.score,
    }
    if with_answer:
        data["answer"] = q.answer
        data["analysis"] = q.analysis
    return data


def _quiz_out(quiz: Quiz, *, detail: bool = False) -> dict:
    data = {
        "id": quiz.id,
        "title": quiz.title,
        "subject": quiz.subject,
        "description": quiz.description,
        "class_id": quiz.class_id,
        "status": quiz.status,
        "duration_minutes": quiz.duration_minutes,
        "start_at": quiz.start_at,
        "end_at": quiz.end_at,
        "shuffle_questions": bool(quiz.shuffle_questions),
        "show_result": bool(quiz.show_result),
        "total_score": quiz.total_score,
        "pass_score": quiz.pass_score,
        "created_by": quiz.created_by,
        "created_at": quiz.created_at,
        "updated_at": quiz.updated_at,
    }
    if detail:
        data["school_id"] = quiz.school_id
    return data


def _attempt_out(attempt: QuizAttempt | None, quiz: Quiz | None = None) -> dict | None:
    if attempt is None:
        return None
    data = {
        "id": attempt.id,
        "status": attempt.status,
        "started_at": attempt.started_at,
        "submitted_at": attempt.submitted_at,
        "objective_score": attempt.objective_score,
        "subjective_score": attempt.subjective_score,
        "total_score": attempt.total_score,
        "duration_seconds": attempt.duration_seconds,
    }
    if quiz is not None and quiz.duration_minutes:
        limit = int(quiz.duration_minutes) * 60
        data["overtime"] = bool(
            attempt.duration_seconds is not None and attempt.duration_seconds > limit
        )
        data["deadline"] = (
            attempt.started_at + timedelta(minutes=int(quiz.duration_minutes))
            if attempt.started_at
            else None
        )
    else:
        data["overtime"] = False
        data["deadline"] = None
    return data
