"""在线测验（四张表）。

与既有 ``exams`` 表的分工
------------------------
``exams`` 是**试卷文件归档**（``title/filename/filepath/content``，仅存上传的 doc/pdf），
没有题目、没有作答、没有判分。在线测验要「组卷 → 发布 → 学生作答 → 自动判分 → 统计」，
结构完全不同，因此新建表，**不复用也不修改** ``exams``。

四张表
------
- ``quizzes``         测验主表：面向哪个班、开放窗口、是否限时/乱序、满分
- ``quiz_questions``  题目：题型 + 选项 JSON + 标准答案 + 分值
- ``quiz_attempts``   一次作答：一学生一测验一行（唯一约束兜住并发双击）
- ``quiz_answers``    逐题作答：学生答案 + 自动判分结果 + 教师评语

🔴 ``quiz_questions.answer`` / ``analysis`` 是**教师侧数据**
-----------------------------------------------------------
学生取题接口（``GET /api/quizzes/{id}/paper``）必须先剥离这两个字段再返回，
否则「标准答案随题目下发」= 直接送分。剥离在 service 层做（``quiz_paper()``），
本层只负责存；不要在前端「取回来再隐藏」，网络面板一眼可见。

租户口径
--------
四张表都带 ``school_id``（含从属表 ``quiz_questions`` / ``quiz_answers``）。
派生的 ``assignment_attachments`` 无此列，成为 `tenant.py` 自动隔离的盲区，
读/删前必须手工 ``db.get(父资源)``；这里刻意不再开第二个盲区 —— 多一列的成本
远低于一次「跨校读到别人的题」。
"""
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.sql import func

from app.database import Base


# 题型：single 单选 / multiple 多选 / judge 判断 / fill 填空 / short 简答
# 前三类可全自动判分；fill 按标准答案精确比对（支持多解）；short 必须教师手工判。
QUIZ_QUESTION_TYPES = ("single", "multiple", "judge", "fill", "short")
# 需要教师手工判分的题型（决定交卷后是 graded 还是 submitted）
QUIZ_SUBJECTIVE_TYPES = ("short",)

# 测验状态：draft 未发布 / published 已发布 / closed 已截止（教师手动收卷）
QUIZ_STATUSES = ("draft", "published", "closed")
# 作答状态：in_progress 作答中 / submitted 已交卷待判 / graded 已判分
QUIZ_ATTEMPT_STATUSES = ("in_progress", "submitted", "graded")


class Quiz(Base):
    """一次在线测验（组卷与发布配置）。"""

    __tablename__ = "quizzes"

    id = Column(Integer, primary_key=True)
    school_id = Column(
        Integer,
        ForeignKey("schools.id", name="fk_quizzes_school_id"),
        nullable=True,
        index=True,
    )
    class_id = Column(
        Integer,
        ForeignKey("classrooms.id", name="fk_quizzes_class_id"),
        nullable=False,
        index=True,
    )
    created_by = Column(
        Integer,
        ForeignKey("users.id", name="fk_quizzes_created_by"),
        nullable=False,
        index=True,
    )
    title = Column(String(200), nullable=False)
    subject = Column(String(50))
    description = Column(Text)
    status = Column(
        String(20), nullable=False, default="draft", server_default="draft", index=True
    )
    # 限时（分钟）。空表示不限时；仅在「开始作答」时按 started_at + 该值算截止，
    # 与 start_at/end_at 的全局窗口取**更早**的那个。
    duration_minutes = Column(Integer)
    # 全局开放窗口（可空）：未到 start_at 不能开始，超过 end_at 自动拒收。
    start_at = Column(DateTime)
    end_at = Column(DateTime)
    # 题目顺序是否随机（每个学生独立 shuffle，作答记录里另存题库顺序快照见 attempt）
    shuffle_questions = Column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    # 交卷后是否立刻把分数与答案回给学生（False 时学生只看到「已交卷」）
    show_result = Column(Boolean, nullable=False, default=True, server_default="1")
    # 满分由题目分值累加，写入时由 service 计算后落库（列表页避免每次 SUM）
    total_score = Column(Float, nullable=False, default=0, server_default="0")
    # 及格线（可空 ⇒ 不做及格统计）
    pass_score = Column(Float)
    created_at = Column(DateTime, server_default=func.now(), index=True)
    updated_at = Column(DateTime, onupdate=func.now())


class QuizQuestion(Base):
    """测验题目（含标准答案，**不得原样下发学生**）。"""

    __tablename__ = "quiz_questions"
    __table_args__ = (
        # 同一测验内题号唯一：防止并发保存题目时插进两条 order_no 相同的行，
        # 导致答题页题号重复、教师按题号对答案时错位。
        UniqueConstraint("quiz_id", "order_no", name="uq_quiz_question_order"),
    )

    id = Column(Integer, primary_key=True)
    school_id = Column(
        Integer,
        ForeignKey("schools.id", name="fk_quiz_questions_school_id"),
        nullable=True,
        index=True,
    )
    quiz_id = Column(
        Integer,
        ForeignKey("quizzes.id", ondelete="CASCADE", name="fk_quiz_questions_quiz_id"),
        nullable=False,
        index=True,
    )
    # 题号，从 1 开始。仅在测验处于 draft 时允许改动顺序。
    order_no = Column(Integer, nullable=False)
    qtype = Column(String(20), nullable=False, default="single", server_default="single")
    content = Column(Text, nullable=False)
    # 选项 JSON：``[{"key": "A", "text": "..."}, ...]``。
    # single/multiple 由教师填写；judge 由后端按 ``[{"key":"A","text":"正确"},{"key":"B","text":"错误"}]``
    # 固定生成（判分因此可以复用选择题路径）；fill/short 恒为空。
    options = Column(Text)
    # 标准答案（教师侧数据）：
    #   single   -> "A"
    #   multiple -> 按字母升序拼接，如 "ACD"（判分前也会排序，学生顺序不影响）
    #   judge    -> "A"（正确）/ "B"（错误）
    #   fill     -> 多个可接受答案用 ``||`` 分隔，如 "TCP||传输控制协议"
    #   short    -> 参考答案文本（供教师判分时参考，不做自动比对）
    answer = Column(Text)
    analysis = Column(Text)  # 解析（同样只在交卷后、且 show_result 时下发）
    score = Column(Float, nullable=False, default=5, server_default="5")
    created_at = Column(DateTime, server_default=func.now())


class QuizAttempt(Base):
    """一次作答记录：一学生一测验只有一行。"""

    __tablename__ = "quiz_attempts"
    __table_args__ = (
        # 与 submissions 同源的理由：service 层是「先查后插」，双击并发时两个请求
        # 可能双双查不到而各插一行；由唯一索引拦下第二次，捕获 IntegrityError 后
        # 退化为「继续使用已有记录」，返回 200 而非 409。
        UniqueConstraint("quiz_id", "student_id", name="uq_quiz_attempt_student"),
    )

    id = Column(Integer, primary_key=True)
    school_id = Column(
        Integer,
        ForeignKey("schools.id", name="fk_quiz_attempts_school_id"),
        nullable=True,
        index=True,
    )
    quiz_id = Column(
        Integer,
        ForeignKey("quizzes.id", ondelete="CASCADE", name="fk_quiz_attempts_quiz_id"),
        nullable=False,
        index=True,
    )
    # 指向 students.id（学生档案），与 scores/submissions/attendance 的 student_id 同义
    student_id = Column(
        Integer,
        ForeignKey("students.id", ondelete="CASCADE", name="fk_quiz_attempts_student_id"),
        nullable=False,
        index=True,
    )
    status = Column(
        String(20),
        nullable=False,
        default="in_progress",
        server_default="in_progress",
        index=True,
    )
    started_at = Column(DateTime, server_default=func.now())
    submitted_at = Column(DateTime)
    # 客观题得分（自动判）+ 主观题得分（教师判），分开存是为了「教师判完主观题后
    # 不重算客观题」——重算需要回读全部题目，且 refactor 后口径容易漂。
    objective_score = Column(Float, nullable=False, default=0, server_default="0")
    subjective_score = Column(Float, nullable=False, default=0, server_default="0")
    total_score = Column(Float, nullable=False, default=0, server_default="0")
    # 教师判分人与时间。graded_by 为空而 status='graded' ⇒ 全自动判分（无主观题）。
    graded_by = Column(
        Integer, ForeignKey("users.id", name="fk_quiz_attempts_graded_by"), nullable=True
    )
    graded_at = Column(DateTime)
    # 本次作答用时（秒），前端计时器上报；用于「限时测验是否超时」的审计
    duration_seconds = Column(Integer)


class QuizAnswer(Base):
    """逐题作答明细。"""

    __tablename__ = "quiz_answers"
    __table_args__ = (
        UniqueConstraint("attempt_id", "question_id", name="uq_quiz_answer_question"),
    )

    id = Column(Integer, primary_key=True)
    school_id = Column(
        Integer,
        ForeignKey("schools.id", name="fk_quiz_answers_school_id"),
        nullable=True,
        index=True,
    )
    attempt_id = Column(
        Integer,
        ForeignKey(
            "quiz_attempts.id", ondelete="CASCADE", name="fk_quiz_answers_attempt_id"
        ),
        nullable=False,
        index=True,
    )
    question_id = Column(
        Integer,
        ForeignKey(
            "quiz_questions.id", ondelete="CASCADE", name="fk_quiz_answers_question_id"
        ),
        nullable=False,
    )
    answer = Column(Text)  # 学生原始作答（选择题存 key，如 "AC"；填空/简答存文本）
    # 自动判分结论：True/False 为客观题判定结果；NULL 表示「主观题待教师判」
    is_correct = Column(Boolean)
    score = Column(Float, nullable=False, default=0, server_default="0")
    comment = Column(Text)  # 教师逐题评语
    created_at = Column(DateTime, server_default=func.now())
