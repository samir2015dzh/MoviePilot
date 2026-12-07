"""
删除“智能体”通知类型：内置智能体已移除，该类型不再有发送方。从通知场景开关（NotificationSwitchs）
中删除类型为“智能体”的条目，并从各通知渠道配置（Notifications 条目的 switchs 白名单）中去掉“智能体”。

消息历史表中类型为“智能体”的记录是历史事实，不改写；读取历史时消息类型按字符串返回，不依赖枚举。

版本标识： b2a52885da85
前置版本： 69818da9d89b
创建时间： 2026-12-07
"""

import json
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "b2a52885da85"
down_revision = "69818da9d89b"
branch_labels = None
depends_on = None

_SYSTEMCONFIG_TABLE = "systemconfig"
# 通知渠道配置键：条目的 switchs 字段是该渠道允许发送的通知场景名称列表。
_NOTIFICATIONS_KEY = "Notifications"
# 通知场景开关配置键：条目为 {"type": 场景名称, "action": 通知范围}。
_NOTIFICATION_SWITCHES_KEY = "NotificationSwitchs"
# 已删除的通知场景名称。
_REMOVED_TYPE = "智能体"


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


def _scrub_switches(entries: Any) -> Any:
    """
    从通知场景开关列表中删除类型为“智能体”的条目。

    :param entries: 解码后的 NotificationSwitchs 值
    :return: 清理后的列表；非列表原样返回
    """
    if not isinstance(entries, list):
        return entries
    return [
        entry
        for entry in entries
        if not (isinstance(entry, dict) and entry.get("type") == _REMOVED_TYPE)
    ]


def _scrub_channels(entries: Any) -> Any:
    """
    从各通知渠道条目的 switchs 白名单中去掉“智能体”，渠道其他字段保持不变。

    :param entries: 解码后的 Notifications 值
    :return: 清理后的列表；非列表原样返回
    """
    if not isinstance(entries, list):
        return entries
    scrubbed: list[Any] = []
    for entry in entries:
        switchs = entry.get("switchs") if isinstance(entry, dict) else None
        if isinstance(switchs, list) and _REMOVED_TYPE in switchs:
            entry = dict(entry)
            entry["switchs"] = [item for item in switchs if item != _REMOVED_TYPE]
        scrubbed.append(entry)
    return scrubbed


def upgrade() -> None:
    """
    清除通知场景开关与通知渠道白名单中的“智能体”；系统配置表不存在或值未变化时跳过。
    """
    bind = op.get_bind()
    if _SYSTEMCONFIG_TABLE not in set(sa.inspect(bind).get_table_names()):
        return
    scrubbers = {
        _NOTIFICATION_SWITCHES_KEY: _scrub_switches,
        _NOTIFICATIONS_KEY: _scrub_channels,
    }
    rows = bind.execute(
        sa.text(f"SELECT id, key, CAST(value AS TEXT) AS value FROM {_SYSTEMCONFIG_TABLE} WHERE key IN :keys").bindparams(
            sa.bindparam("keys", expanding=True)
        ),
        {"keys": list(scrubbers)},
    ).mappings().all()
    update = sa.text(f"UPDATE {_SYSTEMCONFIG_TABLE} SET value = :value WHERE id = :id").bindparams(
        sa.bindparam("value", type_=sa.JSON())
    )
    for row in rows:
        value = _json_value(row["value"])
        scrubbed = scrubbers[str(row["key"])](value)
        if scrubbed != value:
            bind.execute(update, {"value": scrubbed, "id": row["id"]})


def downgrade() -> None:
    """
    不恢复已删除的“智能体”开关与渠道白名单项：旧版本缺少该场景开关时按仅管理员处理，
    渠道白名单缺少该项时不发送这类通知，用户可在通知设置中重新勾选；降级不做处理。
    """
