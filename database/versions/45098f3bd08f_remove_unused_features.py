"""
自用版删除一批不再使用的功能（#20），清理它们留在数据库里的残留数据：

- 插件安装统计上报：删除记录已上报插件的系统配置 PluginInstallReport；
- 插件文件夹分组：删除文件夹分组系统配置 PluginFolders；
- 插件分身：删除插件实例表中 instance_id 与 source_plugin_id 不同的分身行（其业务参数随行
  一并删除）及这些分身在插件数据表中的数据行；同时删除旧版分身清单系统配置 PluginInstances
  与其导入指纹 PluginInstancesImported，避免启动时把旧清单里的分身重新导回实例表。
  源插件本体那一行（instance_id 等于 source_plugin_id）保持不变。分身的自有数据库文件与
  数据目录位于磁盘，迁移不触碰，需要时由用户手动清理；
- 站点字幕下载：删除没有处理器的 download.added.subtitle outbox 消息。

媒体搜索、识别与刮削来源（SEARCH_SOURCE / RECOGNIZE_SOURCE / SCRAP_SOURCE）保存在部署配置
文件 app.env 而不在数据库中，已删除来源的取值由配置加载时的规范化处理，迁移不涉及。

版本标识： 45098f3bd08f
前置版本： b2a52885da85
创建时间： 2026-12-07
"""

import sqlalchemy as sa
from alembic import op

revision = "45098f3bd08f"
down_revision = "b2a52885da85"
branch_labels = None
depends_on = None

_SYSTEMCONFIG_TABLE = "systemconfig"
# 已删除功能留下的系统配置键：插件安装上报标记、插件文件夹分组、旧版分身清单及其导入指纹。
_REMOVED_CONFIG_KEYS = (
    "PluginInstallReport",
    "PluginFolders",
    "PluginInstances",
    "PluginInstancesImported",
)
_PLUGIN_INSTANCE_TABLE = "plugininstance"
_PLUGIN_DATA_TABLE = "plugindata"
_OUTBOX_TABLE = "outboxmessage"
# 已删除的站点字幕下载 outbox 主题；没有处理器的残留消息会被调度器反复重试直至死信。
_REMOVED_OUTBOX_TOPICS = ("download.added.subtitle",)


def _table_names() -> set[str]:
    """
    读取当前库已有的表名。

    :return: 表名集合
    """
    return set(sa.inspect(op.get_bind()).get_table_names())


def _delete_clone_instances(bind: sa.engine.Connection, tables: set[str]) -> None:
    """
    删除插件分身实例行及其插件数据行，源插件本体行不受影响。

    :param bind: 当前迁移连接
    :param tables: 当前库已有的表名集合
    """
    if _PLUGIN_INSTANCE_TABLE not in tables:
        return
    clone_ids = [
        str(row[0])
        for row in bind.execute(
            sa.text(
                f"SELECT instance_id FROM {_PLUGIN_INSTANCE_TABLE} "
                "WHERE instance_id <> source_plugin_id"
            )
        )
    ]
    if not clone_ids:
        return
    if _PLUGIN_DATA_TABLE in tables:
        bind.execute(
            sa.text(f"DELETE FROM {_PLUGIN_DATA_TABLE} WHERE plugin_id IN :ids").bindparams(
                sa.bindparam("ids", expanding=True)
            ),
            {"ids": clone_ids},
        )
    bind.execute(
        sa.text(f"DELETE FROM {_PLUGIN_INSTANCE_TABLE} WHERE instance_id IN :ids").bindparams(
            sa.bindparam("ids", expanding=True)
        ),
        {"ids": clone_ids},
    )


def upgrade() -> None:
    """
    删除已移除功能的系统配置、插件分身记录与残留 outbox 消息；相关表不存在时跳过。
    """
    bind = op.get_bind()
    tables = _table_names()
    if _SYSTEMCONFIG_TABLE in tables:
        bind.execute(
            sa.text(f"DELETE FROM {_SYSTEMCONFIG_TABLE} WHERE key IN :keys").bindparams(
                sa.bindparam("keys", expanding=True)
            ),
            {"keys": list(_REMOVED_CONFIG_KEYS)},
        )
    _delete_clone_instances(bind, tables)
    if _OUTBOX_TABLE in tables:
        bind.execute(
            sa.text(f"DELETE FROM {_OUTBOX_TABLE} WHERE topic IN :topics").bindparams(
                sa.bindparam("topics", expanding=True)
            ),
            {"topics": list(_REMOVED_OUTBOX_TOPICS)},
        )


def downgrade() -> None:
    """
    不恢复已删除的数据：插件安装上报标记缺失时旧版本会重新上报，文件夹分组缺失时插件
    显示为未分组，分身记录与字幕 outbox 消息无法重建，用户可在旧版本中重新创建分身；
    降级不做处理。
    """
