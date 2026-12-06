"""
自用版删除 Agent 助手形象：清除用户配置中的形象选择（AgentPet）与插件形象私有数据（AgentPetState.*）。

管理员默认形象 AI_AGENT_PET 保存在环境配置文件而不是数据库中，随设置模型删除后不再读取。

版本标识： 863a5765c082
前置版本： 9eed91893943
创建时间： 2026-12-06
"""

import sqlalchemy as sa
from alembic import op

revision = "863a5765c082"
down_revision = "9eed91893943"
branch_labels = None
depends_on = None

_USERCONFIG_TABLE = "userconfig"
# 已删除的助手形象选择键。
_PET_KEY = "AgentPet"
# 已删除的插件助手形象私有数据键前缀，完整键为 AgentPetState.<plugin_id>.<pet_key>。
_PET_STATE_PREFIX = "AgentPetState."


def upgrade() -> None:
    """
    删除用户配置中的助手形象选择与私有数据；用户配置表不存在时跳过。
    """
    bind = op.get_bind()
    if _USERCONFIG_TABLE not in sa.inspect(bind).get_table_names():
        return
    # 前缀按字符串截取比较，避免 LIKE 把键中的 "_" 当作通配符。
    bind.execute(
        sa.text(
            f"DELETE FROM {_USERCONFIG_TABLE} WHERE key = :key OR substr(key, 1, :length) = :prefix"
        ),
        {"key": _PET_KEY, "length": len(_PET_STATE_PREFIX), "prefix": _PET_STATE_PREFIX},
    )


def downgrade() -> None:
    """
    已删除的助手形象选择与私有数据无法恢复，降级不做处理。
    """
