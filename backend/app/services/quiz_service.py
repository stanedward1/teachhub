"""在线测验 service：组卷 → 发布 → 学生作答 → 自动判分 → 教师补判 → 统计。

与 ``exams_service`` 的区别
--------------------------
``exams`` 只是试卷**文件归档**（教师上传 doc/pdf 供下载），没有任何结构化数据。
本模块是完整的在线答题闭环，四张表见 ``app/models/quiz.py``。

🔴 三条「一旦写错就白送分」的红线
--------------------------------
1. **答案不下发**：学生取卷走 :func:`student_paper`，它按白名单字段输出题目，
   ``answer`` / ``analysis`` 一律不带。**不要**返回 ``QuizQuestion`` 对象再让前端隐藏。
2. **判分只看服务端**：:func:`submit_quiz` 用库里的标准答案重算，请求体里的任何
   ``score`` / ``is_correct`` 字段都不采纳（payload 只认 ``answers[].answer``）。
3. **得分不能超满分**：教师判主观题时按 ``min(提交分, 题目分值)`` 钳位，
   且负数归 0 —— 与 ``clamp_points`` 同思路（RBT-82）：
   钳位放在服务层而不是 schema，是为了让「留空 = 该题 0 分」保持 200。

限时口径（刻意「不惩罚超时」）
------------------------------
``quizzes.duration_minutes`` **不是**后端硬闸。原因：学生答到第 25 分钟时网络抖一下
就被判 0 分，是不可接受的产品行为；而真正的硬闸 ``end_at`` 已经能挡住「过了截止时间
还在答」。因此：

- 前端按 ``started_at + duration_minutes`` 显示倒计时并自动交卷；
- 后端**照收**超时提交，只把 ``duration_seconds`` 如实落库；
- 输出里给出 ``overtime`` 布尔（``duration_seconds > duration_minutes * 60``），
  让教师自己判断要不要按超时处理。

这不是「漏了校验」，是**刻意取舍**，改之前请先改掉这段说明。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit, batch_student_avatar_map, batch_student_map
from app.constants import SCORE_BANDS, segment_index
from app.models import Classroom, Quiz, QuizAnswer, QuizAttempt, QuizQuestion, Student
from app.models.quiz import QUIZ_SUBJECTIVE_TYPES
from app.pagination import paginate
from app.permissions import (
    get_student_by_account,
    get_teacher_class_ids,
    is_any_admin,
    is_teacher_class_owner,
)
from app.utils import normalize_page

logger = logging.getLogger("teachhub.quiz")

# 题型白名单（与 models.quiz 的注释同源，导出给 schema / 前端校验用）
_QTYPES = ("single", "multiple", "judge", "fill", "short")
_CHOICE_TYPES = ("single", "multiple", "judge")
# 判断题选项由后端固定生成：走与选择题完全相同的判分路径，避免多一套 if 分支
_JUDGE_OPTIONS = [{"key": "A", "text": "正确"}, {"key": "B", "text": "错误"}]
# 单题分值上限（防止误填 10000 把总分打到离谱）
_MAX_QUESTION_SCORE = 100.0
# 一份测验的题量上限：前端一次渲染 + 一次提交的合理边界
_MAX_QUESTIONS = 200


# ---------------- 归一化与校验（纯函数，无 db 依赖） ----------------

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


def build_question(payload: dict, order_no: int, school_id: int | None, quiz_id: int | None) -> QuizQuestion:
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
    """开始作答前的窗口校验（只挡「开始」，不挡「交卷」，见模块 docstring）。"""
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


def _recalc_total(db: Session, quiz_id: int) -> float:
    """按当前题目重算满分（发布、增删题后调用）。"""
    total = db.scalar(
        select(func.coalesce(func.sum(QuizQuestion.score), 0)).where(
            QuizQuestion.quiz_id == quiz_id
        )
    )
    return float(total or 0)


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


# ---------------- 教师侧：增删改查 ----------------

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
    """测验详情：教师视角带标准答案；学生视角走 :func:`student_paper`。"""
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


def _class_name(db: Session, class_id: int | None) -> str:
    if not class_id:
        return ""
    cls = db.get(Classroom, class_id)
    return cls.name if cls else ""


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
    # 若像初版那样「先 flush 出 quiz 行，再逐题 build_question」，任一道题抛 400 都会
    # 把半成品测验留在 session 里，被后续任意一次 commit 顺带写进库 —— 实测留下孤儿
    # 草稿卷（探针复现：两次非法建卷后，测验列表从 1 份变成 3 份）。校验前置后，
    # 到这里为止库里、session 里都没有任何待写对象，异常不会污染事务。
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
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="保存失败：题号冲突，请重试")
    db.refresh(quiz)
    audit(db, user, "create_quiz", target=f"测验-{quiz.title}", class_id=quiz.class_id)
    return get_quiz(db, quiz.id, user)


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
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="保存失败：题号冲突，请重试")
    db.refresh(quiz)
    audit(db, user, "update_quiz", target=f"测验-{quiz.title}", class_id=quiz.class_id)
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
    db.commit()
    audit(db, user, "publish_quiz", target=f"测验-{quiz.title}", class_id=quiz.class_id)
    return get_quiz(db, quiz.id, user)


def close_quiz(db: Session, quiz_id: int, user) -> dict:
    """截止测验：已发布 → 已截止。已在作答的学生仍可交卷（见模块 docstring）。"""
    quiz = _get_quiz(db, quiz_id)
    _ensure_teacher_access(db, user, quiz)
    if quiz.status == "draft":
        raise HTTPException(status_code=409, detail="草稿测验无需截止")
    quiz.status = "closed"
    db.commit()
    audit(db, user, "close_quiz", target=f"测验-{quiz.title}", class_id=quiz.class_id)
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
    db.commit()
    audit(db, user, "delete_quiz", target=f"测验-{title}", class_id=class_id)
    return {"ok": True}


# ---------------- 学生侧：作答 ----------------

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

    请求体只认 ``answers: [{question_id, answer}]`` 与 ``duration_seconds``；
    任何 ``score`` / ``is_correct`` 字段都被忽略 —— 判分权在服务端。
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
    elapsed = payload.get("duration_seconds")
    if isinstance(elapsed, int) and not isinstance(elapsed, bool) and elapsed >= 0:
        attempt.duration_seconds = elapsed
    elif attempt.started_at:
        attempt.duration_seconds = max(0, int((now - attempt.started_at).total_seconds()))

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="本次测验已交卷")
    db.refresh(attempt)
    audit(
        db,
        user,
        "submit_quiz",
        target=f"测验-{quiz.title}",
        class_id=quiz.class_id,
        student_id=student.id,
    )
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


# ---------------- 教师侧：判分与统计 ----------------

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

    answers = {
        a.question_id: a
        for a in db.execute(
            select(QuizAnswer).where(QuizAnswer.attempt_id == attempt.id)
        ).scalars()
    }

    # 先把所有主观题归零，再按 payload 覆盖 —— 这样「教师改低了某题分数」也能生效，
    # 而不是只会累加
    for qid in subjective:
        a = answers.get(qid)
        if a is not None:
            a.score = 0.0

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
        comment = _clean(item.get("comment"))
        if comment:
            answer_row.comment = comment

    db.flush()
    objective = float(
        db.scalar(
            select(func.coalesce(func.sum(QuizAnswer.score), 0))
            .join(QuizQuestion, QuizQuestion.id == QuizAnswer.question_id)
            .where(
                QuizAnswer.attempt_id == attempt.id,
                QuizQuestion.qtype.notin_(tuple(QUIZ_SUBJECTIVE_TYPES)),
            )
        )
        or 0
    )
    subjective_total = float(
        db.scalar(
            select(func.coalesce(func.sum(QuizAnswer.score), 0))
            .join(QuizQuestion, QuizQuestion.id == QuizAnswer.question_id)
            .where(
                QuizAnswer.attempt_id == attempt.id,
                QuizQuestion.qtype.in_(tuple(QUIZ_SUBJECTIVE_TYPES)),
            )
        )
        or 0
    )
    attempt.objective_score = objective
    attempt.subjective_score = subjective_total
    attempt.total_score = objective + subjective_total
    attempt.status = "graded"
    attempt.graded_by = user.id
    attempt.graded_at = _now()
    db.commit()
    db.refresh(attempt)

    stu = db.get(Student, attempt.student_id)
    audit(
        db,
        user,
        "grade_quiz",
        target=f"测验-{quiz.title}-{stu.name if stu else attempt.student_id}",
        class_id=quiz.class_id,
        student_id=attempt.student_id,
    )
    data = _attempt_out(attempt, quiz)
    data.update(
        {
            "student_id": attempt.student_id,
            "student_name": stu.name if stu else "",
            "student_no": stu.student_no if stu else "",
        }
    )
    return data


def attempt_detail(db: Session, quiz_id: int, attempt_id: int, user) -> dict:
    """单份答卷详情（教师判分用）：题干 + 标准答案 + 学生作答 + 当前得分。

    与学生侧 :func:`my_result` 的区别：教师视角**始终**带答案与解析（不受
    ``show_result`` 影响 —— 那个开关管的是学生能看到什么），并且允许作答尚未交卷
    （教师想中途查看也应当允许）。
    """
    quiz = _get_quiz(db, quiz_id)
    _ensure_teacher_access(db, user, quiz)
    attempt = db.get(QuizAttempt, attempt_id)
    if attempt is None or attempt.quiz_id != quiz.id:
        raise HTTPException(status_code=404, detail="作答记录不存在")

    stu = db.get(Student, attempt.student_id)
    answers = {
        a.question_id: a
        for a in db.execute(
            select(QuizAnswer).where(QuizAnswer.attempt_id == attempt.id)
        ).scalars()
    }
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
