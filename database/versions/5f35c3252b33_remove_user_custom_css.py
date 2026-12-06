"""
自用版删除主题系统：清除只服务前端自定义 CSS 的系统配置行，以及前端主题定制器保存的用户配置。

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
_USERCONFIG_TABLE = "userconfig"
# 前端已删除的主题定制器（主题、毛玻璃、主色、圆角、导航布局）保存的用户配置键。
_THEME_CUSTOMIZER_KEY = "ThemeCustomizerSettings"


def upgrade() -> None:
    """
    删除用户自定义 CSS 系统配置行与主题定制器用户配置行；对应表不存在时跳过。
    """
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if _SYSTEMCONFIG_TABLE in tables:
        bind.execute(
            sa.text(f"DELETE FROM {_SYSTEMCONFIG_TABLE} WHERE key = :key"),
            {"key": _USER_CUSTOM_CSS_KEY},
        )
    if _USERCONFIG_TABLE in tables:
        bind.execute(
            sa.text(f"DELETE FROM {_USERCONFIG_TABLE} WHERE key = :key"),
            {"key": _THEME_CUSTOMIZER_KEY},
        )


def downgrade() -> None:
    """
    本迁移只删除数据、不改结构，降级无需操作；已删除的用户自定义 CSS 与主题定制设置无法恢复。
    """
