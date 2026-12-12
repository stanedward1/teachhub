"""assignment_groups: 组名同作业内唯一约束（RBT-135）

背景：``assignment_groups`` 此前只有 ``uq_assignment_group_seq`` ``(assignment_id, seq)``，
``name`` 列**没有任何唯一键**。于是：

- ``group_service._duplicate_name_exists`` 的查重只是**应用层预检**，并发改名时是
  TOCTOU —— 两个请求同时通过预检即可产出「同一作业下两个同名小组」；
- 两处改名末尾的 ``except IntegrityError`` 注释声称「并发撞唯一约束 ⇒ 409」，而该
  约束**并不存在** —— 是**假兜底**：真并发时不会撞任何键，直接双写成功。

本迁移补上真正的兜底唯一键 ``uq_assignment_group_name`` ``(assignment_id, name)``
（作用域为「同作业内」，跨作业可同名 —— 与产品口径一致：每个作业的小组名各自独立）。

🔴 **若 upgrade 失败（Duplicate entry / UNIQUE constraint failed）**：说明库里已有
历史重名组（本约束上线前通过并发改名产生的脏数据）。处理顺序：

1. 先跑 ``python scripts/dedupe_group_names.py``（默认 dry-run，只打印不改库）；
2. 确认清单无误后 ``python scripts/dedupe_group_names.py --apply`` 落库
   （按 ``id`` 升序保留首个，其余改名为 ``原名-2`` / ``原名-3`` …）；
3. 重跑本迁移。

不要为了「让迁移先过」而去掉约束或改成非唯一索引 —— 那等于把假兜底又写了一遍。

Revision ID: b9c8d7e6f5a4
Revises: c3g7k1m5p9q2
Create Date: 2026-12-08 10:00:00

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b9c8d7e6f5a4'
down_revision: Union[str, Sequence[str], None] = 'c3g7k1m5p9q2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema: 组名同作业内唯一（并发重名的终局兜底）。"""
    op.create_unique_constraint(
        'uq_assignment_group_name',
        'assignment_groups',
        ['assignment_id', 'name'],
    )


def downgrade() -> None:
    """Downgrade schema: 撤销组名唯一约束（回退到只有应用层预检的状态）。"""
    op.drop_constraint(
        'uq_assignment_group_name',
        'assignment_groups',
        type_='unique',
    )
