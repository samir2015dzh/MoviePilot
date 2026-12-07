"""
放宽整理执行步骤 kind 列到 64 个字符。

旧 provider 整理序列的步骤类型 legacy_transfer_provider_sequence 有 33 个字符，超过原
String(32) 上限：SQLite 不校验长度所以一直能写入，PostgreSQL 会拒绝写入，导致经插件
provider 整理的任务在准备执行步骤时失败。只放宽列长度，不改写已有数据。

版本标识： d47c17a2b5da
前置版本： 45098f3bd08f
创建时间： 2026-12-07
"""

import sqlalchemy as sa
from alembic import op

revision = "d47c17a2b5da"
down_revision = "45098f3bd08f"
branch_labels = None
depends_on = None

_TABLE = "transferexecutionstep"
_COLUMN = "kind"


def _kind_length() -> int | None:
    """
    读取当前 kind 列的声明长度；表或列不存在时返回 None。

    :return: 列长度，不限长时为 0
    """
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        return None
    for column in inspector.get_columns(_TABLE):
        if column["name"] == _COLUMN:
            return getattr(column["type"], "length", None) or 0
    return None


def upgrade() -> None:
    """
    把 kind 列放宽到 String(64)；已放宽、不限长或表不存在时跳过。
    """
    length = _kind_length()
    if length is None or length == 0 or length >= 64:
        return
    op.alter_column(
        _TABLE,
        _COLUMN,
        existing_type=sa.String(length),
        type_=sa.String(64),
        existing_nullable=False,
    )


def downgrade() -> None:
    """
    把 kind 列收回 String(32)；已有超过 32 个字符的步骤类型时数据库会拒绝收窄，
    需先人工处理这些步骤记录。
    """
    length = _kind_length()
    if length is None or length == 0 or length <= 32:
        return
    op.alter_column(
        _TABLE,
        _COLUMN,
        existing_type=sa.String(length),
        type_=sa.String(32),
        existing_nullable=False,
    )
