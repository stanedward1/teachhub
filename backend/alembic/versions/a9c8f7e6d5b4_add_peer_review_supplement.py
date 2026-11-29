"""add peer_reviews.is_supplement（增量补分配，docs/ARCH-2026-11-29-PEER-REVIEW-SUPPLEMENT.md）

互评「分配后学生才提交」的补救能力：

- 新列 ``is_supplement``（BOOLEAN NOT NULL DEFAULT 0）：标记「该行是否超出该评审者
  首轮契约之外的追加义务」。**唯一用途是解锁核算**——``_ensure_unlocked`` 只统计
  ``is_supplement=False`` 的行，因此给已完成者追加补评任务（True）不会把他们重新锁上；
  迟交学生「评别人」的任务（False）计入其解锁门槛，否则永远无法解锁看自己的收评。
- 既有行全部为首轮分配 ⇒ default 0 语义天然正确，无需数据迁移。

Revision ID: a9c8f7e6d5b4
Revises: x7p4r8e2v9w1
Create Date: 2026-11-29 13:20:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a9c8f7e6d5b4'
down_revision: Union[str, Sequence[str], None] = 'x7p4r8e2v9w1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'peer_reviews',
        sa.Column('is_supplement', sa.Boolean(), nullable=False, server_default=sa.text('0')),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('peer_reviews', 'is_supplement')
