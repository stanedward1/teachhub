from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database import Base


class Assignment(Base):
    """教师发布的上机作业任务。"""

    __tablename__ = "assignments"

    id = Column(Integer, primary_key=True)
    title = Column(String(200), nullable=False)
    description = Column(Text)
    content = Column(Text, nullable=False)  # Markdown 正文
    deadline = Column(String(50))
    created_by = Column(Integer, ForeignKey("users.id", name="fk_assignments_created_by"), nullable=False, index=True)
    class_id = Column(Integer, ForeignKey("classrooms.id", name="fk_assignments_class_id"), nullable=False, index=True)
    school_id = Column(Integer, ForeignKey("schools.id", name="fk_assignments_school_id"), nullable=True, index=True)
    short_name = Column(String(100))
    # 作品互评份数（docs/ARCH-2026-11-28-PEER-REVIEW.md §3.1）：NULL=该作业未开启互评；
    # 非 NULL=教师发起分配时配置的份数（2~5，常量见 app.constants.PEER_REVIEW_N_*）。
    # 注意存的是「配置值」而非「降级后的有效值」（N_eff=min(N, 参与人数-1) 动态计算）。
    peer_review_n = Column(Integer, nullable=True)
    # 作业自动分组种子（docs/ARCH-2026-11-29-GROUPS.md §3）：格式固定为
    # ``assignment-groups:{assignment_id}``（唯一真源见 group_service.make_group_seed）。
    # NULL = 该作业未启用分组（存量作业 / 人数 < 2 跳过）；非 NULL = 已按该种子分组，
    # 同种子重跑分组结果完全一致（可重现、可审计）。一列同时承担「分组开关」与
    # 「种子落库可审计」两个职责，不引入独立开关列（避免双字段不一致）。
    group_seed = Column(String(64), nullable=True)
    created_at = Column(DateTime, server_default=func.now(), index=True)
    updated_at = Column(DateTime, onupdate=func.now())

    attachments = relationship(
        "AssignmentAttachment",
        back_populates="assignment",
        cascade="all, delete-orphan",
        order_by="AssignmentAttachment.id",
    )
    # 自动分组（docs/ARCH-2026-11-29-GROUPS.md §3）：ORM 级联删除 —— delete_assignment
    # 走 db.delete(a) 时连带清理组与组员行（测试库 SQLite 不强制 FK 级联，必须靠
    # relationship cascade；生产 MySQL 有 ON DELETE CASCADE 双保险）。
    groups = relationship(
        "AssignmentGroup",
        cascade="all, delete-orphan",
        order_by="AssignmentGroup.seq",
    )


class AssignmentAttachment(Base):
    """教师布置任务时上传的附件（一对多）。"""

    __tablename__ = "assignment_attachments"

    id = Column(Integer, primary_key=True)
    assignment_id = Column(Integer, ForeignKey("assignments.id", ondelete="CASCADE", name="fk_assignment_attachments_assignment_id"), nullable=False, index=True)
    filename = Column(String(255), nullable=False)  # 原始文件名（展示用）
    filepath = Column(String(500), nullable=False)  # 存储路径（/uploads/<filepath> 下载）
    created_at = Column(DateTime, server_default=func.now())

    assignment = relationship("Assignment", back_populates="attachments")


class Submission(Base):
    """学生的作业提交。"""

    __tablename__ = "submissions"

    # 一名学生在一份作业下只允许有一条提交：既是业务不变量，也是**并发双击**的兜底
    # ——应用层 `submit` 是「先查后改」，首次提交并发时两个请求可能双双查不到而各插一行；
    # 由该唯一索引拦下第二次，`submit` 捕获 IntegrityError 后退化为更新（返回 200 而非 409）。
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", "student_id", name="uq_submission_assignment_student"
        ),
    )

    id = Column(Integer, primary_key=True)
    assignment_id = Column(Integer, ForeignKey("assignments.id", ondelete="CASCADE", name="fk_submissions_assignment_id"), nullable=False, index=True)
    # 指向 students.id（学生档案），与 scores/talks/performances 等业务表的 student_id 语义一致
    student_id = Column(Integer, ForeignKey("students.id", ondelete="CASCADE", name="fk_submissions_student_id"), nullable=False, index=True)
    school_id = Column(Integer, ForeignKey("schools.id", name="fk_submissions_school_id"), nullable=True, index=True)
    content = Column(Text)
    filename = Column(String(255))
    filepath = Column(String(500))
    created_at = Column(DateTime, server_default=func.now(), index=True)
    updated_at = Column(DateTime, onupdate=func.now())


class ExcellentWork(Base):
    """教师评选的优秀作品。"""

    __tablename__ = "excellent_works"

    id = Column(Integer, primary_key=True)
    submission_id = Column(Integer, ForeignKey("submissions.id", ondelete="CASCADE", name="fk_excellent_works_submission_id"), nullable=False, unique=True)
    selected_by = Column(Integer, ForeignKey("users.id", name="fk_excellent_works_selected_by"), nullable=False, index=True)
    school_id = Column(Integer, ForeignKey("schools.id", name="fk_excellent_works_school_id"), nullable=True, index=True)
    note = Column(Text)
    # 入选来源：manual（教师手工评选）/ ai_recommended（AI 推荐后由教师确认或自动入库）。
    # 与 selected_by（NOT NULL，始终记「执行入库的人」）配合，既区分来源又保留责任可追溯。
    source = Column(String(20), nullable=False, default="manual", server_default="manual")
    created_at = Column(DateTime, server_default=func.now(), index=True)


class WorkComment(Base):
    """优秀作品下的评论互动。"""

    __tablename__ = "work_comments"

    id = Column(Integer, primary_key=True)
    excellent_id = Column(Integer, ForeignKey("excellent_works.id", ondelete="CASCADE", name="fk_work_comments_excellent_id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", name="fk_work_comments_user_id"), nullable=False, index=True)
    school_id = Column(Integer, ForeignKey("schools.id", name="fk_work_comments_school_id"), nullable=True, index=True)
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, server_default=func.now(), index=True)


class SubmissionComment(Base):
    """教师对作业提交的点评（评语），直接挂在提交下。"""

    __tablename__ = "submission_comments"

    id = Column(Integer, primary_key=True)
    submission_id = Column(Integer, ForeignKey("submissions.id", ondelete="CASCADE", name="fk_submission_comments_submission_id"), nullable=False, index=True)
    teacher_id = Column(Integer, ForeignKey("users.id", name="fk_submission_comments_teacher_id"), nullable=False, index=True)
    school_id = Column(Integer, ForeignKey("schools.id", name="fk_submission_comments_school_id"), nullable=True, index=True)
    content = Column(Text, nullable=False)
    score = Column(Integer, nullable=True)  # 可选评分 0-100
    created_at = Column(DateTime, server_default=func.now())


class PeerReview(Base):
    """作品互评任务（学生互评，docs/ARCH-2026-11-28-PEER-REVIEW.md §3.1）。

    status 生命周期（§1.4 唯一真源）：``assigned → submitted``；
    ``→ invalidated``（教师删除恶意互评）。学生撤回重交时，指向该作品的已提交行
    **复活**回 assigned（评审者对新版内容重新评审，QA 复审修订 2026-11-28）；
    失效补分（_rebalance）优先复活既有失效行、无配对可复活时才产生**新的 assigned 行**
    （唯一约束使复活成为复用失效对的唯一方式），教师删除的行保留作审计追溯。

    🔴 多租户：``school_id`` 必须由 service 层**显式取 ``submission.school_id``**（与
    ``mark_excellent`` 的 ``ExcellentWork.school_id`` 同口径），禁止依赖 before_flush
    推导 —— 平台超管上下文（school_id=None）下回填会跳过，落 NULL 的行对所有租户都不可见。

    🔴 唯一约束 ``uq_peer_review_round`` 是**全局**的（含跨校），语义为「同一分配轮次内
    一人不重复评同一作品」；应用层预检与它同口径（``skip_tenant_filter``），并发双击由
    约束兜底转 409。均分**不落列**：由 ``peer_avg_score_map`` 动态聚合（仅统计
    status=submitted），绝不写 ``Submission.score``（教师终评零侵入）。
    """

    __tablename__ = "peer_reviews"
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", "submission_id", "reviewer_student_id",
            name="uq_peer_review_round",
        ),
    )

    id = Column(Integer, primary_key=True)
    assignment_id = Column(Integer, ForeignKey("assignments.id", ondelete="CASCADE", name="fk_peer_reviews_assignment_id"), nullable=False, index=True)
    # 被评的作品
    submission_id = Column(Integer, ForeignKey("submissions.id", ondelete="CASCADE", name="fk_peer_reviews_submission_id"), nullable=False, index=True)
    # 互评人（学生档案 id，与 submissions.student_id 语义一致）
    reviewer_student_id = Column(Integer, ForeignKey("students.id", ondelete="CASCADE", name="fk_peer_reviews_reviewer_student_id"), nullable=False, index=True)
    # 🔴 显式取 submission.school_id，禁止落 NULL（见类 docstring）
    school_id = Column(Integer, ForeignKey("schools.id", name="fk_peer_reviews_school_id"), nullable=True, index=True)
    status = Column(String(20), nullable=False, default="assigned", server_default="assigned")  # assigned / submitted / invalidated
    # 🔴 是否「首轮契约之外的追加义务」（增量补分配，ARCH-2026-11-29 §2）：
    # 唯一用途是解锁核算——_ensure_unlocked 只统计 False 的行。迟交学生「评别人」的
    # 行为 False（计入其解锁门槛）；已完成者「评迟交者作品」的补评行为 True
    # （做完即可、不做不回锁——否则先交的人会被后交的人重新锁上）。
    is_supplement = Column(Boolean, nullable=False, default=False, server_default="0")
    score = Column(Integer)  # 0~100 整数，service 层 _clamp_peer_score 写入前钳位
    comment = Column(Text)  # 评语，可选，≤1000 字（PEER_REVIEW_COMMENT_MAX_CHARS）
    submitted_at = Column(DateTime)  # 提交时间（assigned 行为 NULL）
    created_at = Column(DateTime, server_default=func.now(), index=True)


class AssignmentGroup(Base):
    """作业自动分组的小组（docs/ARCH-2026-11-29-GROUPS.md §3）。

    一份启用分组的作业下每组一行：``seq`` 序号 + 默认名「第 N 组」（模板见
    ``app.constants.GROUP_DEFAULT_NAME_TEMPLATE``）；学生改名直接覆盖 ``name``，
    ``renamed_by`` 记最后改名的学生档案 id（最后者生效，PRD D3）、``renamed_at`` 记时间。

    🔴 多租户：``school_id`` 必须由 service 层**显式取 ``assignment.school_id``**
    （超管上下文 ``before_flush`` 不回填，落 NULL 的行对所有租户都不可见 —— 与
    ``PeerReview.school_id`` 同口径）。

    🔴 唯一约束 ``uq_assignment_group_seq`` ``(assignment_id, seq)``：防重复分组的
    **并发兜底**——应用层预检靠 ``assignments.group_seed``（NULL=未分组），两个并发
    请求同时通过预检时由该约束拦下第二个（撞键转 409 / 静默跳过）。

    🔴 唯一约束 ``uq_assignment_group_name`` ``(assignment_id, name)``：组名同作业内
    唯一（RBT-135）。应用层 ``_duplicate_name_exists`` 预检存在 TOCTOU 窗口，此约束
    是并发改名的终局兜底（撞键由 service 转 409）。
    """

    __tablename__ = "assignment_groups"
    __table_args__ = (
        UniqueConstraint("assignment_id", "seq", name="uq_assignment_group_seq"),
        # RBT-135：组名在同作业内唯一。应用层预检（``_duplicate_name_exists``）是
        # TOCTOU —— 两个并发改名可同时通过预检产出重名组；此前 ``group_service`` 的
        # ``except IntegrityError`` 声称「撞唯一约束 ⇒ 409」，但该约束**并不存在**，
        # 是假兜底。这条约束才是并发重名的终局防线。
        UniqueConstraint("assignment_id", "name", name="uq_assignment_group_name"),
    )

    id = Column(Integer, primary_key=True)
    assignment_id = Column(Integer, ForeignKey("assignments.id", ondelete="CASCADE", name="fk_assignment_groups_assignment_id"), nullable=False, index=True)
    # 🔴 显式取 assignment.school_id，禁止落 NULL（见类 docstring）
    school_id = Column(Integer, ForeignKey("schools.id", name="fk_assignment_groups_school_id"), nullable=True, index=True)
    seq = Column(Integer, nullable=False)  # 组序号（1 起），默认名「第 N 组」
    # 组名：非空、1~20 字（GROUP_NAME_MAX_CHARS），列宽留余量，长度由 service 层拦截
    name = Column(String(64), nullable=False)
    # 最后改名的学生档案 id（NULL=从未改名）；改名一次机会按人计数在组员行 rename_used。
    # 🔴 ondelete=SET NULL：delete_student 物理删除学生档案时组名保留、仅清引用 ——
    # 不指定动作会让「删掉曾改名的学生」撞外键 500（MySQL 强制约束，SQLite 测试不触发）。
    renamed_by = Column(Integer, ForeignKey("students.id", ondelete="SET NULL", name="fk_assignment_groups_renamed_by"), nullable=True)
    renamed_at = Column(DateTime)
    created_at = Column(DateTime, server_default=func.now(), index=True)

    members = relationship(
        "AssignmentGroupMember",
        cascade="all, delete-orphan",
        order_by="AssignmentGroupMember.id",
    )


class AssignmentGroupMember(Base):
    """作业自动分组的组员关系（docs/ARCH-2026-11-29-GROUPS.md §3）。

    每份作业每名学生至多一行（``uq_assignment_group_member``），既是一生一组业务
    不变量，也是 D5「发布后转入学生首次提交入最小组」的**并发兜底**：两个并发首次
    提交同时通过「已有组?」预检时由该约束拦下第二个。

    ``rename_used``：D3 一次改名机会**按人计数**（非按组）——每名组员在自己的关系行上
    记一个布尔位，用完置 True；组名以最后修改者为准（最后者生效）。

    🔴 多租户：``school_id`` 显式取父资源 ``assignment.school_id``（同
    ``AssignmentGroup.school_id`` 口径）。``assignment_id`` 冗余落列：供唯一约束
    ``(assignment_id, student_id)`` 与按作业直查（不经 group join）。
    """

    __tablename__ = "assignment_group_members"
    __table_args__ = (
        UniqueConstraint("assignment_id", "student_id", name="uq_assignment_group_member"),
    )

    id = Column(Integer, primary_key=True)
    group_id = Column(Integer, ForeignKey("assignment_groups.id", ondelete="CASCADE", name="fk_assignment_group_members_group_id"), nullable=False, index=True)
    # 冗余作业 id：唯一约束与按作业直查用（与 group_id 同源，service 层保证一致）
    assignment_id = Column(Integer, ForeignKey("assignments.id", ondelete="CASCADE", name="fk_assignment_group_members_assignment_id"), nullable=False, index=True)
    student_id = Column(Integer, ForeignKey("students.id", ondelete="CASCADE", name="fk_assignment_group_members_student_id"), nullable=False, index=True)
    # 🔴 显式取 assignment.school_id，禁止落 NULL（见类 docstring）
    school_id = Column(Integer, ForeignKey("schools.id", name="fk_assignment_group_members_school_id"), nullable=True, index=True)
    # D3：该生在该作业分组下的一次改名机会已用（按人计数）
    rename_used = Column(Boolean, nullable=False, default=False, server_default="0")
    created_at = Column(DateTime, server_default=func.now(), index=True)
