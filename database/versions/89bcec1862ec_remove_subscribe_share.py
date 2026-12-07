"""
自用版删除订阅分享与热门订阅：清除关注的分享人列表与订阅统计首次上报标记两项系统配置，
用户权限中的订阅分享功能键，以及待重放或已结算的订阅统计上报 outbox 记录。

订阅新增、删除、完成的事件与通知 outbox 主题保留，只删除三个统计上报主题。

版本标识： 89bcec1862ec
前置版本： 7cebf08e7bbb
创建时间： 2026-12-06
"""

import json
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "89bcec1862ec"
down_revision = "7cebf08e7bbb"
branch_labels = None
depends_on = None

_SYSTEMCONFIG_TABLE = "systemconfig"
# 已删除的关注分享人列表与订阅统计首次上报完成标记。
_SHARE_CONFIG_KEYS = ("FollowSubscribers", "SubscribeReport")
_USER_TABLE = "user"
# 已删除的订阅分享功能级权限键（同时控制热门订阅与分享列表）。
_SHARE_FEATURE = "subscribe.share"
_OUTBOX_TABLE = "outboxmessage"
# 已删除的订阅统计上报 outbox 主题；没有 handler 的残留消息会被调度器反复判为未登记主题。
_REPORT_TOPICS = (
    "subscribe.added.report",
    "subscribe.deleted.report",
    "subscribe.complete.report",
)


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
    去掉权限字典 features 中的订阅分享功能键；订阅分类本身保留。

    :param permissions: 解码后的 user.permissions 值
    :return: 清理后的权限值；非字典原样返回
    """
    if not isinstance(permissions, dict):
        return permissions
    features = permissions.get("features")
    if not isinstance(features, dict) or _SHARE_FEATURE not in features:
        return permissions
    scrubbed = dict(permissions)
    scrubbed["features"] = {key: value for key, value in features.items() if key != _SHARE_FEATURE}
    return scrubbed


def _scrub_user_permissions() -> None:
    """
    逐个清理用户权限 JSON；值未变化的行不写回。
    """
    bind = op.get_bind()
    rows = bind.execute(sa.text(f'SELECT id, CAST(permissions AS TEXT) AS permissions FROM "{_USER_TABLE}"')).mappings().all()
    # 按 JSON 类型绑定，PostgreSQL 的 JSON 列不接受隐式文本转换。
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
    删除分享相关系统配置、用户权限中的订阅分享功能键与订阅统计上报 outbox 记录；对应表不存在时跳过。
    """
    bind = op.get_bind()
    tables = _table_names()
    if _SYSTEMCONFIG_TABLE in tables:
        bind.execute(
            sa.text(f"DELETE FROM {_SYSTEMCONFIG_TABLE} WHERE key IN :keys").bindparams(
                sa.bindparam("keys", expanding=True)
            ),
            {"keys": list(_SHARE_CONFIG_KEYS)},
        )
    if _USER_TABLE in tables:
        _scrub_user_permissions()
    if _OUTBOX_TABLE in tables:
        bind.execute(
            sa.text(f"DELETE FROM {_OUTBOX_TABLE} WHERE topic IN :topics").bindparams(
                sa.bindparam("topics", expanding=True)
            ),
            {"topics": list(_REPORT_TOPICS)},
        )


def downgrade() -> None:
    """
    本迁移只删除数据、不改结构，降级无需操作；已删除的关注列表、分享权限与统计上报记录无法恢复。
    """
