"""add peer reviews table and assignments.peer_review_n

作品互评（docs/ARCH-2026-11-28-PEER-REVIEW.md §3.1）：

- 新建 ``peer_reviews`` 表：互评任务行（assigned / submitted / invalidated 软失效），
  唯一约束 ``uq_peer_review_round`` 为**全局**（含跨校）约束 —— 与
  ``excellent_works.submission_id`` 唯一索引同风格，应用层预检同口径
  （``assignment_id + submission_id + reviewer_student_id``），并发双击由约束兜底转 409。
- ``assignments`` 加 ``peer_review_n`` 列：NULL = 该作业未开启互评；非 NULL = 已配置份数
  （2~5）。Alembic ``add_column`` 在本项目有成熟先例（``a4b6c8d0e2f4_add_user_last_login`` 等）。

均分**不落列**：由 service 层动态聚合（仅统计 status=submitted），不给 ``submissions``
加任何字段 —— 与「绝不写 Submission.score（教师终评）」铁律一致。

Revision ID: x7p4r8e2v9w1
Revises: b8c9d0e1f2a3
Create Date: 2026-11-28 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'x7p4r8e2v9w1'
down_revision: Union[str, Sequence[str], None] = 'b8c9d0e1f2a3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'peer_reviews',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('assignment_id', sa.Integer(), nullable=False),
        sa.Column('submission_id', sa.Integer(), nullable=False),
        sa.Column('reviewer_student_id', sa.Integer(), nullable=False),
        sa.Column('school_id', sa.Integer(), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=False, server_default='assigned'),
        sa.Column('score', sa.Integer(), nullable=True),
        sa.Column('comment', sa.Text(), nullable=True),
        sa.Column('submitted_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.ForeignKeyConstraint(['assignment_id'], ['assignments.id'], name='fk_peer_reviews_assignment_id', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['submission_id'], ['submissions.id'], name='fk_peer_reviews_submission_id', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['reviewer_student_id'], ['students.id'], name='fk_peer_reviews_reviewer_student_id', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['school_id'], ['schools.id'], name='fk_peer_reviews_school_id'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('assignment_id', 'submission_id', 'reviewer_student_id', name='uq_peer_review_round'),
    )
    op.create_index(op.f('ix_peer_reviews_assignment_id'), 'peer_reviews', ['assignment_id'], unique=False)
    op.create_index(op.f('ix_peer_reviews_submission_id'), 'peer_reviews', ['submission_id'], unique=False)
    op.create_index(op.f('ix_peer_reviews_reviewer_student_id'), 'peer_reviews', ['reviewer_student_id'], unique=False)
    op.create_index(op.f('ix_peer_reviews_school_id'), 'peer_reviews', ['school_id'], unique=False)
    op.create_index(op.f('ix_peer_reviews_created_at'), 'peer_reviews', ['created_at'], unique=False)

    op.add_column('assignments', sa.Column('peer_review_n', sa.Integer(), nullable=True))


def downgrade() -> None:
    """Downgrade schema.

    ⚠️ 刻意**不写** ``drop_index``：MySQL 拒绝删除「被外键占用的索引」，
    而 assignment_id / submission_id / reviewer_student_id / school_id 上的索引正是
    FK 自动依赖的那个。``DROP TABLE`` 本身会连带删掉该表全部索引与外键。
    """
    op.drop_column('assignments', 'peer_review_n')
    op.drop_table('peer_reviews')
