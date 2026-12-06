"""
个人 MCP 密钥新增业务 API 操作白名单列：外部 Agent 可只被授予指定 operation_id（支持 ``前缀.*``），
为空表示不按操作裁剪，沿用原有分类与只读约束。

版本标识： 03eb4407ac03
前置版本： 2e058b430852
创建时间： 2026-12-06
"""

import sqlalchemy as sa
from alembic import op

revision = "03eb4407ac03"
down_revision = "2e058b430852"
branch_labels = None
depends_on = None

_TABLE = "mcpapikey"
_COLUMN = "operations"


def _columns() -> set[str] | None:
    """
    读取密钥表现有列名；表不存在时返回 None。

    :return: 列名集合或 None
    """
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        return None
    return {column["name"] for column in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    """
    为个人 MCP 密钥表补充可空的操作白名单列；已存在时跳过。
    """
    columns = _columns()
    if columns is None or _COLUMN in columns:
        return
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.Text(), nullable=True))


def downgrade() -> None:
    """
    删除操作白名单列；已配置的白名单随之丢失，密钥回到仅按分类与只读约束授权。
    """
    columns = _columns()
    if columns is None or _COLUMN not in columns:
        return
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_column(_COLUMN)
