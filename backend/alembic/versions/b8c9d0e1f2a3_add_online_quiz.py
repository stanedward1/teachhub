"""add online quiz tables (quizzes / quiz_questions / quiz_attempts / quiz_answers)

在线测验：组卷 → 发布 → 学生作答 → 自动判分 → 统计。

与既有 ``exams`` 表无关：那张表只是试卷**文件归档**（title/filename/filepath），
没有题目/作答/判分，因此本迁移只新建四张表，不触碰 ``exams``。

Revision ID: b8c9d0e1f2a3
Revises: aa11bb22cc33
Create Date: 2026-11-23 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b8c9d0e1f2a3'
down_revision: Union[str, Sequence[str], None] = 'aa11bb22cc33'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'quizzes',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('school_id', sa.Integer(), nullable=True),
        sa.Column('class_id', sa.Integer(), nullable=False),
        sa.Column('created_by', sa.Integer(), nullable=False),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('subject', sa.String(length=50), nullable=True),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=False, server_default='draft'),
        sa.Column('duration_minutes', sa.Integer(), nullable=True),
        sa.Column('start_at', sa.DateTime(), nullable=True),
        sa.Column('end_at', sa.DateTime(), nullable=True),
        sa.Column('shuffle_questions', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('show_result', sa.Boolean(), nullable=False, server_default=sa.text('1')),
        sa.Column('total_score', sa.Float(), nullable=False, server_default=sa.text('0')),
        sa.Column('pass_score', sa.Float(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['school_id'], ['schools.id'], name='fk_quizzes_school_id'),
        sa.ForeignKeyConstraint(['class_id'], ['classrooms.id'], name='fk_quizzes_class_id'),
        sa.ForeignKeyConstraint(['created_by'], ['users.id'], name='fk_quizzes_created_by'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_quizzes_school_id'), 'quizzes', ['school_id'], unique=False)
    op.create_index(op.f('ix_quizzes_class_id'), 'quizzes', ['class_id'], unique=False)
    op.create_index(op.f('ix_quizzes_created_by'), 'quizzes', ['created_by'], unique=False)
    op.create_index(op.f('ix_quizzes_status'), 'quizzes', ['status'], unique=False)
    op.create_index(op.f('ix_quizzes_created_at'), 'quizzes', ['created_at'], unique=False)

    op.create_table(
        'quiz_questions',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('school_id', sa.Integer(), nullable=True),
        sa.Column('quiz_id', sa.Integer(), nullable=False),
        sa.Column('order_no', sa.Integer(), nullable=False),
        sa.Column('qtype', sa.String(length=20), nullable=False, server_default='single'),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('options', sa.Text(), nullable=True),
        sa.Column('answer', sa.Text(), nullable=True),
        sa.Column('analysis', sa.Text(), nullable=True),
        sa.Column('score', sa.Float(), nullable=False, server_default=sa.text('5')),
        sa.Column('created_at', sa.DateTime(), nullable=True, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.ForeignKeyConstraint(['school_id'], ['schools.id'], name='fk_quiz_questions_school_id'),
        sa.ForeignKeyConstraint(['quiz_id'], ['quizzes.id'], name='fk_quiz_questions_quiz_id', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('quiz_id', 'order_no', name='uq_quiz_question_order'),
    )
    op.create_index(op.f('ix_quiz_questions_school_id'), 'quiz_questions', ['school_id'], unique=False)
    op.create_index(op.f('ix_quiz_questions_quiz_id'), 'quiz_questions', ['quiz_id'], unique=False)

    op.create_table(
        'quiz_attempts',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('school_id', sa.Integer(), nullable=True),
        sa.Column('quiz_id', sa.Integer(), nullable=False),
        sa.Column('student_id', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False, server_default='in_progress'),
        sa.Column('started_at', sa.DateTime(), nullable=True, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('submitted_at', sa.DateTime(), nullable=True),
        sa.Column('objective_score', sa.Float(), nullable=False, server_default=sa.text('0')),
        sa.Column('subjective_score', sa.Float(), nullable=False, server_default=sa.text('0')),
        sa.Column('total_score', sa.Float(), nullable=False, server_default=sa.text('0')),
        sa.Column('graded_by', sa.Integer(), nullable=True),
        sa.Column('graded_at', sa.DateTime(), nullable=True),
        sa.Column('duration_seconds', sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(['school_id'], ['schools.id'], name='fk_quiz_attempts_school_id'),
        sa.ForeignKeyConstraint(['quiz_id'], ['quizzes.id'], name='fk_quiz_attempts_quiz_id', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['student_id'], ['students.id'], name='fk_quiz_attempts_student_id', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['graded_by'], ['users.id'], name='fk_quiz_attempts_graded_by'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('quiz_id', 'student_id', name='uq_quiz_attempt_student'),
    )
    op.create_index(op.f('ix_quiz_attempts_school_id'), 'quiz_attempts', ['school_id'], unique=False)
    op.create_index(op.f('ix_quiz_attempts_quiz_id'), 'quiz_attempts', ['quiz_id'], unique=False)
    op.create_index(op.f('ix_quiz_attempts_student_id'), 'quiz_attempts', ['student_id'], unique=False)
    op.create_index(op.f('ix_quiz_attempts_status'), 'quiz_attempts', ['status'], unique=False)

    op.create_table(
        'quiz_answers',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('school_id', sa.Integer(), nullable=True),
        sa.Column('attempt_id', sa.Integer(), nullable=False),
        sa.Column('question_id', sa.Integer(), nullable=False),
        sa.Column('answer', sa.Text(), nullable=True),
        sa.Column('is_correct', sa.Boolean(), nullable=True),
        sa.Column('score', sa.Float(), nullable=False, server_default=sa.text('0')),
        sa.Column('comment', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.ForeignKeyConstraint(['school_id'], ['schools.id'], name='fk_quiz_answers_school_id'),
        sa.ForeignKeyConstraint(['attempt_id'], ['quiz_attempts.id'], name='fk_quiz_answers_attempt_id', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['question_id'], ['quiz_questions.id'], name='fk_quiz_answers_question_id', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('attempt_id', 'question_id', name='uq_quiz_answer_question'),
    )
    op.create_index(op.f('ix_quiz_answers_school_id'), 'quiz_answers', ['school_id'], unique=False)
    op.create_index(op.f('ix_quiz_answers_attempt_id'), 'quiz_answers', ['attempt_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema.

    ⚠️ 刻意**不写** ``drop_index``：MySQL 拒绝删除「被外键占用的索引」
    （``Cannot drop index 'ix_..._school_id': needed in a foreign key constraint``），
    而 school_id / quiz_id / attempt_id 这几列上的索引正是 FK 自动依赖的那个。
    逐条 drop_index 会让 downgrade 在第一步就报错中止，留下只删了一半的表。
    ``DROP TABLE`` 本身会连带删掉该表全部索引与外键，顺序按「子表 → 父表」即可。
    """
    op.drop_table('quiz_answers')
    op.drop_table('quiz_attempts')
    op.drop_table('quiz_questions')
    op.drop_table('quizzes')
