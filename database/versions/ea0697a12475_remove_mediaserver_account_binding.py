"""
自用版删除媒体服务器账号绑定：清除系统配置中按用户名与服务器名保存的用户级媒体服务器加密令牌。

凭据只存放在 systemconfig 的 MediaServerUserCredentials 键下，没有独立的表或列；
配置目录下用于派生加密密钥的 .credential_key 文件不属于数据库，迁移不处理。

版本标识： ea0697a12475
前置版本： f38d967a80a5
创建时间： 2026-12-06
"""

import sqlalchemy as sa
from alembic import op

revision = "ea0697a12475"
down_revision = "f38d967a80a5"
branch_labels = None
depends_on = None

_SYSTEMCONFIG_TABLE = "systemconfig"
# 已删除的用户级媒体服务器账号绑定凭据。
_REMOVED_CONFIG_KEY = "MediaServerUserCredentials"


def upgrade() -> None:
    """
    删除用户级媒体服务器凭据配置；系统配置表或该键不存在时跳过。
    """
    bind = op.get_bind()
    if _SYSTEMCONFIG_TABLE not in set(sa.inspect(bind).get_table_names()):
        return
    bind.execute(
        sa.text(f"DELETE FROM {_SYSTEMCONFIG_TABLE} WHERE key = :key"),
        {"key": _REMOVED_CONFIG_KEY},
    )


def downgrade() -> None:
    """
    已删除的媒体服务器用户令牌无法恢复，降级不做处理；旧版本在用户重新绑定前按未绑定处理。
    """
