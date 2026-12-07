"""
自用版删除推荐与探索功能：清除用户权限中的发现分类与推荐/探索功能键、个人 MCP 密钥的发现分类，
以及只服务推荐、探索页面和仪表板推荐组件的用户配置。

版本标识： 5a9946f133e1
前置版本： f4b8d2c6a913
创建时间： 2026-12-05
"""

import json
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "5a9946f133e1"
down_revision = "f4b8d2c6a913"
branch_labels = None
depends_on = None

_USER_TABLE = "user"
_MCP_KEY_TABLE = "mcpapikey"
_USERCONFIG_TABLE = "userconfig"
# 已删除的网页权限分类。
_DISCOVERY_CATEGORY = "discovery"
# 已删除的推荐、探索功能级权限键。
_DISCOVERY_FEATURES = ("discovery.recommend", "discovery.explore")
# 只服务推荐页启用项与探索页标签排序、整行删除的用户配置键。
_RETIRED_USERCONFIG_KEYS = ("Recommend", "MP_DISCOVER_TAB_ORDER")
# 仪表板显示开关（组件 ID 到布尔值）与组件顺序（{id, key} 列表）的用户配置键。
_DASHBOARD_ENABLE_KEY = "Dashboard"
_DASHBOARD_ORDER_KEY = "DashboardOrder"
# 各设备档位的仪表板布局键前缀（DashboardGridLayout、DashboardGridLayoutTablet、DashboardGridLayoutMobile）。
_DASHBOARD_LAYOUT_KEY_PREFIX = "DashboardGridLayout"
# 已删除的仪表板推荐组件 ID。
_RECOMMEND_WIDGET_ID = "mediaRecommend"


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


def _scrub_permissions(permissions: Any) -> Any:
    """
    去掉权限字典中的发现分类与推荐/探索功能键，不为原发现用户补授搜索权限。

    :param permissions: 解码后的 user.permissions 值
    :return: 清理后的权限值；非字典原样返回
    """
    if not isinstance(permissions, dict):
        return permissions
    scrubbed = {key: value for key, value in permissions.items() if key != _DISCOVERY_CATEGORY}
    features = scrubbed.get("features")
    if isinstance(features, dict):
        scrubbed["features"] = {
            key: value for key, value in features.items() if key not in _DISCOVERY_FEATURES
        }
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


def _scrub_mcp_key_scopes() -> None:
    """
    从个人 MCP 密钥的分类子集中去掉发现分类。

    空分类子集在运行期表示「继承账号实时权限」，因此只声明了发现分类的密钥若清空会被放宽为
    账号全部权限；这类密钥直接删除（吊销），由用户按新的权限分类重新创建。
    """
    if _MCP_KEY_TABLE not in _table_names():
        return
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(f"SELECT id, scopes FROM {_MCP_KEY_TABLE} WHERE scopes IS NOT NULL")
    ).mappings().all()
    for row in rows:
        scopes = [part.strip() for part in str(row["scopes"]).split(",") if part.strip()]
        if _DISCOVERY_CATEGORY not in scopes:
            continue
        remaining = [scope for scope in scopes if scope != _DISCOVERY_CATEGORY]
        if remaining:
            bind.execute(
                sa.text(f"UPDATE {_MCP_KEY_TABLE} SET scopes = :scopes WHERE id = :id"),
                {"scopes": ",".join(remaining), "id": row["id"]},
            )
        else:
            bind.execute(sa.text(f"DELETE FROM {_MCP_KEY_TABLE} WHERE id = :id"), {"id": row["id"]})


def _without_widget(layout: Any) -> Any:
    """
    从「组件 ID → 值」映射中去掉推荐组件。

    :param layout: 显示开关或布局映射
    :return: 去掉推荐组件后的映射；非字典原样返回
    """
    if not isinstance(layout, dict):
        return layout
    return {key: value for key, value in layout.items() if key != _RECOMMEND_WIDGET_ID}


def _scrub_dashboard_value(key: str, value: Any) -> Any:
    """
    从仪表板显示开关、组件顺序与各档位布局中去掉推荐组件。

    布局值兼容旧版裸布局（组件 ID → 坐标）与新版档位包装（enabled、items、updatedAt）两种形状。

    :param key: 用户配置键
    :param value: 解码后的配置值
    :return: 清理后的配置值
    """
    if key == _DASHBOARD_ENABLE_KEY:
        return _without_widget(value)
    if key == _DASHBOARD_ORDER_KEY:
        if not isinstance(value, list):
            return value
        return [
            item for item in value
            if not (isinstance(item, dict) and item.get("id") == _RECOMMEND_WIDGET_ID)
        ]
    if not isinstance(value, dict):
        return value
    if "items" in value or "enabled" in value:
        scrubbed = dict(value)
        for field in ("items", "enabled"):
            if field in scrubbed:
                scrubbed[field] = _without_widget(scrubbed[field])
        return scrubbed
    return _without_widget(value)


def _scrub_user_configs() -> None:
    """
    删除推荐、探索页面专用的用户配置，并从仪表板配置中去掉推荐组件。

    与用户配置写入语义一致，清理后为空的值整行删除。
    """
    if _USERCONFIG_TABLE not in _table_names():
        return
    bind = op.get_bind()
    bind.execute(
        sa.text(f"DELETE FROM {_USERCONFIG_TABLE} WHERE key IN :keys").bindparams(
            sa.bindparam("keys", expanding=True)
        ),
        {"keys": list(_RETIRED_USERCONFIG_KEYS)},
    )
    rows = bind.execute(
        sa.text(
            f"SELECT id, key, CAST(value AS TEXT) AS value FROM {_USERCONFIG_TABLE}"
            " WHERE key IN (:enable_key, :order_key) OR key LIKE :layout_prefix"
        ),
        {
            "enable_key": _DASHBOARD_ENABLE_KEY,
            "order_key": _DASHBOARD_ORDER_KEY,
            "layout_prefix": f"{_DASHBOARD_LAYOUT_KEY_PREFIX}%",
        },
    ).mappings().all()
    update = sa.text(f"UPDATE {_USERCONFIG_TABLE} SET value = :value WHERE id = :id").bindparams(
        sa.bindparam("value", type_=sa.JSON())
    )
    for row in rows:
        value = _json_value(row["value"])
        scrubbed = _scrub_dashboard_value(str(row["key"]), value)
        if scrubbed == value:
            continue
        if scrubbed:
            bind.execute(update, {"value": scrubbed, "id": row["id"]})
        else:
            bind.execute(sa.text(f"DELETE FROM {_USERCONFIG_TABLE} WHERE id = :id"), {"id": row["id"]})


def upgrade() -> None:
    """
    清除用户权限与个人 MCP 密钥中的发现分类，以及推荐、探索功能的用户配置。
    """
    _scrub_user_permissions()
    _scrub_mcp_key_scopes()
    _scrub_user_configs()


def downgrade() -> None:
    """
    本迁移只删除数据、不改结构，降级无需操作；已删除的发现权限、个人 MCP 密钥与用户配置无法恢复。
    """
