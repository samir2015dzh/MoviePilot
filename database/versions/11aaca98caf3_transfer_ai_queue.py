"""
新增整理失败 AI 队列表：外部 Agent 经 MCP 拉取失败整理记录，以租约认领并带幂等键回写处理结果。

每条失败整理历史至多一条队列记录，不对历史表建外键，历史被删除时由业务层按不存在处理。

版本标识： 11aaca98caf3
前置版本： 03eb4407ac03
创建时间： 2026-12-06
"""

import sqlalchemy as sa
from alembic import op

revision = "11aaca98caf3"
down_revision = "03eb4407ac03"
branch_labels = None
depends_on = None

_TABLE = "transferaiqueue"
_STATUS_INDEX = "ix_transferaiqueue_status"


def _table_names() -> set[str]:
    """
    读取当前库已有的表名。

    :return: 表名集合
    """
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    """
    创建 AI 队列表、历史唯一约束与状态索引；表已存在时跳过。
    """
    if _TABLE in _table_names():
        return
    if op.get_bind().dialect.name == "postgresql":
        id_column = sa.Column("id", sa.Integer(), sa.Identity(start=1, cycle=True), primary_key=True)
    else:
        id_column = sa.Column("id", sa.Integer(), primary_key=True)
    op.create_table(
        _TABLE,
        id_column,
        sa.Column("history_id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.String(64), nullable=True),
        sa.Column("settlement_revision", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("claim_owner", sa.String(64), nullable=True),
        sa.Column("claim_token", sa.String(64), nullable=True),
        sa.Column("claim_expires_at", sa.String(32), nullable=True),
        sa.Column("last_action", sa.String(16), nullable=True),
        sa.Column("last_message", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("resolution", sa.Text(), nullable=True),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.String(32), nullable=False),
        sa.UniqueConstraint("history_id", name="uq_transferaiqueue_history_id"),
    )
    op.create_index(_STATUS_INDEX, _TABLE, ["status"])


def downgrade() -> None:
    """
    删除 AI 队列表；未处理的队列记录随之丢失，失败整理历史本身不受影响。
    """
    if _TABLE not in _table_names():
        return
    existing = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(_TABLE)}
    if _STATUS_INDEX in existing:
        op.drop_index(_STATUS_INDEX, table_name=_TABLE)
    op.drop_table(_TABLE)
