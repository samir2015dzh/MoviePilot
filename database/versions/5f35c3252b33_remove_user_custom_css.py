"""
自用版删除主题系统：清除只服务前端自定义 CSS 的系统配置行。

版本标识： 5f35c3252b33
前置版本： 5a9946f133e1
创建时间： 2026-12-05
"""

import sqlalchemy as sa
from alembic import op

revision = "5f35c3252b33"
down_revision = "5a9946f133e1"
branch_labels = None
depends_on = None

_SYSTEMCONFIG_TABLE = "systemconfig"
# 已删除的用户自定义 CSS 系统配置键。
_USER_CUSTOM_CSS_KEY = "UserCustomCSS"


def upgrade() -> None:
    """
    删除用户自定义 CSS 系统配置行；系统配置表不存在时跳过。
    """
    bind = op.get_bind()
    if _SYSTEMCONFIG_TABLE not in sa.inspect(bind).get_table_names():
        return
    bind.execute(
        sa.text(f"DELETE FROM {_SYSTEMCONFIG_TABLE} WHERE key = :key"),
        {"key": _USER_CUSTOM_CSS_KEY},
    )


def downgrade() -> None:
    """
    本迁移只删除数据、不改结构，降级无需操作；已删除的用户自定义 CSS 无法恢复。
    """
