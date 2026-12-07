"""
自用版只保留企业微信、微信 ClawBot 与 Telegram 三个通知渠道：删除其余渠道的通知配置、
AppPush 中转凭据、渠道授权成员、用户账号中的渠道绑定键，以及绑定已删除渠道的 Agent 定时任务与执行记录；
同时移除仅飞书与 QQ 使用的渠道授权别名列。

消息历史、下载历史与 Agent 会话中的渠道名称只作为历史文本保留；由旧名单迁移建立的渠道账号仍持有订阅等业务数据，
不随授权记录删除。

版本标识： 9eed91893943
前置版本： 89bcec1862ec
创建时间： 2026-12-06
"""

import json
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "9eed91893943"
down_revision = "89bcec1862ec"
branch_labels = None
depends_on = None

_SYSTEMCONFIG_TABLE = "systemconfig"
_NOTIFICATIONS_KEY = "Notifications"
# 已删除的 MoviePilot-Server 中转推送凭据。
_REMOVED_CONFIG_KEYS = ("AppPushCredentials",)
# 已删除渠道在通知配置中的 type 值（按小写比较）。
_REMOVED_TYPES = frozenset({
    "apppush", "dingtalk", "discord", "feishu", "qqbot", "slack", "synologychat", "vocechat", "webpush",
})
# 已删除渠道在授权记录与定时任务中保存的渠道显示名称。
_REMOVED_CHANNELS = ("AppPush", "Discord", "QQ", "Slack", "SynologyChat", "VoceChat", "WebPush", "钉钉", "飞书")
_AUTHORIZATION_TABLE = "channelauthorization"
_ALIASES_COLUMN = "aliases"
_USER_TABLE = "user"
# 用户设置中只服务已删除渠道的身份绑定键。
_REMOVED_BINDING_KEYS = (
    "apppush",
    "discord_userid",
    "feishu_openid",
    "feishu_userid",
    "qq_openid",
    "qq_userid",
    "slack_userid",
    "synologychat_userid",
    "vocechat_userid",
)
_TASK_TABLE = "agenttask"
_TASK_RUN_TABLE = "agenttaskrun"


def _table_names() -> set[str]:
    """
    读取当前库已有的表名。

    :return: 表名集合
    """
    return set(sa.inspect(op.get_bind()).get_table_names())


def _column_names(table: str) -> set[str]:
    """
    读取指定表的列名。

    :param table: 表名
    :return: 列名集合
    """
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _json_value(value: Any) -> Any:
    """
    把数据库驱动返回的 JSON 列值统一解码为 Python 对象。

    :param value: 原始列值
    :return: 解码后的对象；无法解码时为 None
    """
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _json_update(table: str, column: str, key_column: str) -> sa.TextClause:
    """
    构造按 JSON 类型绑定的单行更新语句；PostgreSQL 的 JSON 列不接受隐式文本转换。

    :param table: 表名
    :param column: 写入的 JSON 列
    :param key_column: 定位行的列
    :return: 绑定好参数类型的更新语句
    """
    return sa.text(f'UPDATE "{table}" SET {column} = :value WHERE {key_column} = :key').bindparams(
        sa.bindparam("value", type_=sa.JSON())
    )


def _scrub_notifications() -> set[str]:
    """
    从通知配置列表中删除已移除渠道的实例。

    :return: 被删除实例的稳定 id，用于清理按实例隔离的授权成员
    """
    bind = op.get_bind()
    removed: set[str] = set()
    rows = bind.execute(
        sa.text(f"SELECT key, CAST(value AS TEXT) AS value FROM {_SYSTEMCONFIG_TABLE} WHERE key = :key"), {"key": _NOTIFICATIONS_KEY}
    ).mappings().all()
    for row in rows:
        configs = _json_value(row["value"])
        if not isinstance(configs, list):
            continue
        kept = []
        for config in configs:
            if isinstance(config, dict) and str(config.get("type") or "").lower() in _REMOVED_TYPES:
                if config.get("id"):
                    removed.add(str(config["id"]))
                continue
            kept.append(config)
        if len(kept) != len(configs):
            bind.execute(_json_update(_SYSTEMCONFIG_TABLE, "value", "key"), {"value": kept, "key": row["key"]})
    bind.execute(
        sa.text(f"DELETE FROM {_SYSTEMCONFIG_TABLE} WHERE key IN :keys").bindparams(
            sa.bindparam("keys", expanding=True)
        ),
        {"keys": list(_REMOVED_CONFIG_KEYS)},
    )
    return removed


def _scrub_authorizations(notification_ids: set[str]) -> set[str]:
    """
    删除已移除渠道或已删除通知实例下的授权成员，并移除别名列。

    :param notification_ids: 已删除的通知实例 id
    :return: 被删除授权记录的 id，用于清理固定该授权运行的定时任务
    """
    bind = op.get_bind()
    rows = bind.execute(sa.text(f"SELECT id, notification_id, channel FROM {_AUTHORIZATION_TABLE}")).mappings().all()
    removed = {
        str(row["id"])
        for row in rows
        if row["channel"] in _REMOVED_CHANNELS or str(row["notification_id"]) in notification_ids
    }
    if removed:
        bind.execute(
            sa.text(f"DELETE FROM {_AUTHORIZATION_TABLE} WHERE id IN :ids").bindparams(
                sa.bindparam("ids", expanding=True)
            ),
            {"ids": sorted(removed)},
        )
    if _ALIASES_COLUMN in _column_names(_AUTHORIZATION_TABLE):
        with op.batch_alter_table(_AUTHORIZATION_TABLE) as batch:
            batch.drop_column(_ALIASES_COLUMN)
    return removed


def _scrub_user_bindings() -> None:
    """
    删除用户设置中只服务已移除渠道的身份绑定键；值未变化的行不写回。
    """
    bind = op.get_bind()
    rows = bind.execute(sa.text(f'SELECT id, CAST(settings AS TEXT) AS settings FROM "{_USER_TABLE}"')).mappings().all()
    update = _json_update(_USER_TABLE, "settings", "id")
    for row in rows:
        settings = _json_value(row["settings"])
        if not isinstance(settings, dict) or not any(key in settings for key in _REMOVED_BINDING_KEYS):
            continue
        scrubbed = {key: value for key, value in settings.items() if key not in _REMOVED_BINDING_KEYS}
        bind.execute(update, {"value": scrubbed, "key": row["id"]})


def _scrub_agent_tasks(authorization_ids: set[str], tables: set[str]) -> None:
    """
    删除从已移除渠道创建或固定其授权运行的定时任务，以及这些任务的执行记录。

    :param authorization_ids: 已删除的授权记录 id
    :param tables: 当前库已有的表名
    """
    bind = op.get_bind()
    columns = _column_names(_TASK_TABLE)
    if "channel" not in columns:
        return
    selected = "id, channel, execution_authorization_id" if "execution_authorization_id" in columns else "id, channel"
    rows = bind.execute(sa.text(f"SELECT {selected} FROM {_TASK_TABLE}")).mappings().all()
    task_ids = sorted(
        row["id"]
        for row in rows
        if row["channel"] in _REMOVED_CHANNELS or row.get("execution_authorization_id") in authorization_ids
    )
    if not task_ids:
        return
    if _TASK_RUN_TABLE in tables:
        bind.execute(
            sa.text(f"DELETE FROM {_TASK_RUN_TABLE} WHERE task_id IN :ids").bindparams(
                sa.bindparam("ids", expanding=True)
            ),
            {"ids": task_ids},
        )
    bind.execute(
        sa.text(f"DELETE FROM {_TASK_TABLE} WHERE id IN :ids").bindparams(sa.bindparam("ids", expanding=True)),
        {"ids": task_ids},
    )


def upgrade() -> None:
    """
    删除已移除通知渠道的配置、授权、用户绑定与定时任务，并移除授权别名列；对应表不存在时跳过。
    """
    tables = _table_names()
    notification_ids = _scrub_notifications() if _SYSTEMCONFIG_TABLE in tables else set()
    authorization_ids = _scrub_authorizations(notification_ids) if _AUTHORIZATION_TABLE in tables else set()
    if _USER_TABLE in tables:
        _scrub_user_bindings()
    if _TASK_TABLE in tables:
        _scrub_agent_tasks(authorization_ids, tables)


def downgrade() -> None:
    """
    恢复授权别名列结构（存量行补空列表）；已删除的渠道配置、授权、绑定与定时任务无法恢复。
    """
    if _AUTHORIZATION_TABLE not in _table_names() or _ALIASES_COLUMN in _column_names(_AUTHORIZATION_TABLE):
        return
    with op.batch_alter_table(_AUTHORIZATION_TABLE) as batch:
        batch.add_column(sa.Column(_ALIASES_COLUMN, sa.JSON(), nullable=False, server_default="[]"))
