"""
自用版只保留 qBittorrent 下载器与本地存储，并删除订阅日历：清除已保存的 Transmission、rTorrent 下载器配置，
115、阿里云盘、OpenList/AList、SMB、Rclone 存储配置，以及用户权限中的订阅日历功能键。

网盘登录令牌保存在 Storages 条目的 config 内，随条目一起删除，没有独立的配置键。
目录设置中仍指向已删除存储的条目不改写：存储操作找不到对应存储时按“不支持的存储”安全失败，
由用户在目录设置中改选本地或插件存储。

版本标识： 69818da9d89b
前置版本： ea0697a12475
创建时间： 2026-12-06
"""

import json
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "69818da9d89b"
down_revision = "ea0697a12475"
branch_labels = None
depends_on = None

_SYSTEMCONFIG_TABLE = "systemconfig"
_USER_TABLE = "user"
# 下载器配置键及已删除的下载器类型（小写比较）。
_DOWNLOADERS_KEY = "Downloaders"
_REMOVED_DOWNLOADER_TYPES = frozenset({"transmission", "rtorrent"})
# 存储配置键及已删除的存储类型（小写比较）。
_STORAGES_KEY = "Storages"
_REMOVED_STORAGE_TYPES = frozenset({"alipan", "u115", "rclone", "alist", "alistgo", "smb"})
# 已删除的订阅日历功能级权限键。
_CALENDAR_FEATURE = "subscribe.calendar"


def _table_names() -> set[str]:
    """
    读取当前库已有的表名。

    :return: 表名集合
    """
    return set(sa.inspect(op.get_bind()).get_table_names())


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


def _without_types(entries: Any, removed_types: frozenset[str]) -> Any:
    """
    从配置条目列表中去掉类型属于已删除集合的条目。

    :param entries: 解码后的配置列表
    :param removed_types: 需要删除的小写类型集合
    :return: 清理后的列表；非列表原样返回
    """
    if not isinstance(entries, list):
        return entries
    return [
        entry
        for entry in entries
        if not (
            isinstance(entry, dict)
            and isinstance(entry.get("type"), str)
            and entry["type"].strip().lower() in removed_types
        )
    ]


def _scrub_systemconfig() -> None:
    """
    从下载器与存储配置中删除已移除类型的条目；值未变化的行不写回。
    """
    if _SYSTEMCONFIG_TABLE not in _table_names():
        return
    bind = op.get_bind()
    removed_by_key = {
        _DOWNLOADERS_KEY: _REMOVED_DOWNLOADER_TYPES,
        _STORAGES_KEY: _REMOVED_STORAGE_TYPES,
    }
    rows = bind.execute(
        sa.text(f"SELECT id, key, CAST(value AS TEXT) AS value FROM {_SYSTEMCONFIG_TABLE} WHERE key IN :keys").bindparams(
            sa.bindparam("keys", expanding=True)
        ),
        {"keys": list(removed_by_key)},
    ).mappings().all()
    update = sa.text(f"UPDATE {_SYSTEMCONFIG_TABLE} SET value = :value WHERE id = :id").bindparams(
        sa.bindparam("value", type_=sa.JSON())
    )
    for row in rows:
        value = _json_value(row["value"])
        scrubbed = _without_types(value, removed_by_key[str(row["key"])])
        if scrubbed != value:
            bind.execute(update, {"value": scrubbed, "id": row["id"]})


def _scrub_permissions(permissions: Any) -> Any:
    """
    去掉权限字典中的订阅日历功能键，其他分类与功能键保持不变。

    :param permissions: 解码后的 user.permissions 值
    :return: 清理后的权限值；非字典原样返回
    """
    if not isinstance(permissions, dict):
        return permissions
    features = permissions.get("features")
    if not isinstance(features, dict) or _CALENDAR_FEATURE not in features:
        return permissions
    scrubbed = dict(permissions)
    scrubbed["features"] = {key: value for key, value in features.items() if key != _CALENDAR_FEATURE}
    return scrubbed


def _scrub_user_permissions() -> None:
    """
    逐个清理用户权限 JSON；值未变化的行不写回。
    """
    if _USER_TABLE not in _table_names():
        return
    bind = op.get_bind()
    rows = bind.execute(sa.text(f'SELECT id, CAST(permissions AS TEXT) AS permissions FROM "{_USER_TABLE}"')).mappings().all()
    update = sa.text(f'UPDATE "{_USER_TABLE}" SET permissions = :value WHERE id = :id').bindparams(
        sa.bindparam("value", type_=sa.JSON())
    )
    for row in rows:
        permissions = _json_value(row["permissions"])
        scrubbed = _scrub_permissions(permissions)
        if scrubbed != permissions:
            bind.execute(update, {"value": scrubbed, "id": row["id"]})


def upgrade() -> None:
    """
    清除已删除下载器、存储类型的配置条目与订阅日历权限键；相关表不存在时跳过。
    """
    _scrub_systemconfig()
    _scrub_user_permissions()


def downgrade() -> None:
    """
    已删除的下载器、存储配置（含网盘登录令牌）与订阅日历权限无法恢复，降级不做处理；
    旧版本按未配置这些下载器、存储和未授予订阅日历权限处理，用户可重新配置或授权。
    """
