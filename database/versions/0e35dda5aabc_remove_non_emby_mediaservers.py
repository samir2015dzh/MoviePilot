"""
自用版只保留 Emby 媒体服务器：删除 Jellyfin、Plex、飞牛影视、绿联影视、Vyo 与极影视的服务器配置，
这些服务器同步的媒体库条目、用户绑定的媒体服务器凭据，以及绿联影视的登录会话缓存。

订阅、下载与整理历史中的服务器名称只作为历史文本保留。

版本标识： 0e35dda5aabc
前置版本： 863a5765c082
创建时间： 2026-12-06
"""

import json
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "0e35dda5aabc"
down_revision = "863a5765c082"
branch_labels = None
depends_on = None

_SYSTEMCONFIG_TABLE = "systemconfig"
_MEDIASERVERS_KEY = "MediaServers"
_CREDENTIALS_KEY = "MediaServerUserCredentials"
# 已删除的绿联影视登录会话缓存。
_REMOVED_CONFIG_KEYS = ("UgreenSessionCache",)
# 已删除媒体服务器在配置中的 type 值（按小写比较）；Vyo 的配置类型为 mediavault。
_REMOVED_TYPES = frozenset({"jellyfin", "plex", "trimemedia", "ugreen", "mediavault", "vyo", "zspace"})
_ITEM_TABLE = "mediaserveritem"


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


def _read_config(key: str) -> Any:
    """
    读取单个系统配置值。

    :param key: 系统配置键
    :return: 解码后的配置值；不存在时为 None
    """
    value = op.get_bind().execute(
        sa.text(f"SELECT CAST(value AS TEXT) AS value FROM {_SYSTEMCONFIG_TABLE} WHERE key = :key"), {"key": key}
    ).scalar()
    return _json_value(value)


def _write_config(key: str, value: Any) -> None:
    """
    按 JSON 类型写回单个系统配置值；PostgreSQL 的 JSON 列不接受隐式文本转换。

    :param key: 系统配置键
    :param value: 新的配置值
    """
    op.get_bind().execute(
        sa.text(f"UPDATE {_SYSTEMCONFIG_TABLE} SET value = :value WHERE key = :key").bindparams(
            sa.bindparam("value", type_=sa.JSON())
        ),
        {"value": value, "key": key},
    )


def _scrub_mediaservers() -> set[str]:
    """
    从媒体服务器配置列表中删除已移除类型的服务器。

    :return: 被删除服务器的配置名称，用于清理按名称保存的条目与凭据
    """
    configs = _read_config(_MEDIASERVERS_KEY)
    if not isinstance(configs, list):
        return set()
    removed: set[str] = set()
    kept = []
    for config in configs:
        if isinstance(config, dict) and str(config.get("type") or "").lower() in _REMOVED_TYPES:
            if config.get("name"):
                removed.add(str(config["name"]))
            continue
        kept.append(config)
    if len(kept) != len(configs):
        _write_config(_MEDIASERVERS_KEY, kept)
    # 名称仍被保留的服务器使用时，其条目与凭据属于保留的服务器，不删除。
    return removed - {str(config.get("name")) for config in kept if isinstance(config, dict)}


def _scrub_credentials(server_names: set[str]) -> None:
    """
    删除用户绑定到已移除服务器的凭据；用户名下不再有凭据时一并删除该用户的条目。

    :param server_names: 已删除服务器的配置名称
    """
    credentials = _read_config(_CREDENTIALS_KEY)
    if not server_names or not isinstance(credentials, dict):
        return
    scrubbed: dict[str, Any] = {}
    for username, records in credentials.items():
        if not isinstance(records, dict):
            scrubbed[username] = records
            continue
        kept = {server: record for server, record in records.items() if server not in server_names}
        if kept:
            scrubbed[username] = kept
    if scrubbed != credentials:
        _write_config(_CREDENTIALS_KEY, scrubbed)


def upgrade() -> None:
    """
    删除已移除媒体服务器的配置、同步条目、用户凭据与会话缓存；对应表不存在时跳过。
    """
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if _SYSTEMCONFIG_TABLE not in tables:
        return
    server_names = _scrub_mediaservers()
    _scrub_credentials(server_names)
    bind.execute(
        sa.text(f"DELETE FROM {_SYSTEMCONFIG_TABLE} WHERE key IN :keys").bindparams(
            sa.bindparam("keys", expanding=True)
        ),
        {"keys": list(_REMOVED_CONFIG_KEYS)},
    )
    if server_names and _ITEM_TABLE in tables:
        bind.execute(
            sa.text(f"DELETE FROM {_ITEM_TABLE} WHERE server IN :names").bindparams(
                sa.bindparam("names", expanding=True)
            ),
            {"names": sorted(server_names)},
        )


def downgrade() -> None:
    """
    已删除的媒体服务器配置、同步条目、凭据与会话缓存无法恢复，降级不做处理。
    """
