"""add assignment auto groups（docs/ARCH-2026-11-29-GROUPS.md）

作业自动分组与小组完成情况展示：

- 新列 ``assignments.group_seed``（VARCHAR(64), nullable）：分组种子，格式固定为
  ``assignment-groups:{assignment_id}``。NULL = 该作业未启用分组（存量作业不补分组
  —— PRD D6；人数 < 2 静默跳过 —— PRD F6）；非 NULL = 已按该种子分组，同种子重跑
  结果完全一致（可重现、可审计）。一列同时承担「分组开关」与「种子落库可审计」。
- 新表 ``assignment_groups``（组）：``(assignment_id, seq)`` 唯一约束
  ``uq_assignment_group_seq`` —— 防重复分组的并发兜底（预检靠 group_seed）。
- 新表 ``assignment_group_members``（组员关系）：``(assignment_id, student_id)``
  唯一约束 ``uq_assignment_group_member`` —— 一生一组，防重复入组（含 D5 并发
  首次提交）；``rename_used`` 记「该生在该作业分组下的一次改名机会已用」（PRD D3
  按人计数）。
- 两张新表 ``school_id`` 显式取父资源 ``assignments.school_id``（service 层写入，
  多租户铁律；本迁移只建列，不回填历史数据）。

Revision ID: c3g7k1m5p9q2
Revises: a9c8f7e6d5b4
Create Date: 2026-11-29 15:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c3g7k1m5p9q2'
down_revision: Union[str, Sequence[str], None] = 'a9c8f7e6d5b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'assignments',
        sa.Column('group_seed', sa.String(length=64), nullable=True),
    )
    op.create_table(
        'assignment_groups',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column(
            'assignment_id',
            sa.Integer(),
            sa.ForeignKey('assignments.id', ondelete='CASCADE', name='fk_assignment_groups_assignment_id'),
            nullable=False,
        ),
        sa.Column(
            'school_id',
            sa.Integer(),
            sa.ForeignKey('schools.id', name='fk_assignment_groups_school_id'),
            nullable=True,
        ),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=64), nullable=False),
        sa.Column(
            'renamed_by',
            sa.Integer(),
            # SET NULL：删除学生档案时组名保留、仅清引用（与模型定义一致）
            sa.ForeignKey('students.id', ondelete='SET NULL', name='fk_assignment_groups_renamed_by'),
            nullable=True,
        ),
        sa.Column('renamed_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), server_default=sa.func.now(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('assignment_id', 'seq', name='uq_assignment_group_seq'),
    )
    op.create_index(
        'ix_assignment_groups_assignment_id', 'assignment_groups', ['assignment_id']
    )
    op.create_index('ix_assignment_groups_school_id', 'assignment_groups', ['school_id'])
    op.create_index('ix_assignment_groups_created_at', 'assignment_groups', ['created_at'])
    op.create_table(
        'assignment_group_members',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column(
            'group_id',
            sa.Integer(),
            sa.ForeignKey('assignment_groups.id', ondelete='CASCADE', name='fk_assignment_group_members_group_id'),
            nullable=False,
        ),
        sa.Column(
            'assignment_id',
            sa.Integer(),
            sa.ForeignKey('assignments.id', ondelete='CASCADE', name='fk_assignment_group_members_assignment_id'),
            nullable=False,
        ),
        sa.Column(
            'student_id',
            sa.Integer(),
            sa.ForeignKey('students.id', ondelete='CASCADE', name='fk_assignment_group_members_student_id'),
            nullable=False,
        ),
        sa.Column(
            'school_id',
            sa.Integer(),
            sa.ForeignKey('schools.id', name='fk_assignment_group_members_school_id'),
            nullable=True,
        ),
        sa.Column(
            'rename_used',
            sa.Boolean(),
            nullable=False,
            server_default=sa.text('0'),
        ),
        sa.Column('created_at', sa.DateTime(), server_default=sa.func.now(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('assignment_id', 'student_id', name='uq_assignment_group_member'),
    )
    op.create_index(
        'ix_assignment_group_members_group_id', 'assignment_group_members', ['group_id']
    )
    op.create_index(
        'ix_assignment_group_members_assignment_id',
        'assignment_group_members',
        ['assignment_id'],
    )
    op.create_index(
        'ix_assignment_group_members_student_id', 'assignment_group_members', ['student_id']
    )
    op.create_index(
        'ix_assignment_group_members_school_id', 'assignment_group_members', ['school_id']
    )
    op.create_index(
        'ix_assignment_group_members_created_at', 'assignment_group_members', ['created_at']
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        'ix_assignment_group_members_created_at', table_name='assignment_group_members'
    )
    op.drop_index(
        'ix_assignment_group_members_school_id', table_name='assignment_group_members'
    )
    op.drop_index(
        'ix_assignment_group_members_student_id', table_name='assignment_group_members'
    )
    op.drop_index(
        'ix_assignment_group_members_assignment_id', table_name='assignment_group_members'
    )
    op.drop_index(
        'ix_assignment_group_members_group_id', table_name='assignment_group_members'
    )
    op.drop_table('assignment_group_members')
    op.drop_index('ix_assignment_groups_created_at', table_name='assignment_groups')
    op.drop_index('ix_assignment_groups_school_id', table_name='assignment_groups')
    op.drop_index('ix_assignment_groups_assignment_id', table_name='assignment_groups')
    op.drop_table('assignment_groups')
    op.drop_column('assignments', 'group_seed')
