"""
自用版删除原生 App 壳层的专用数据：小组件授权表、原生通行密钥（固定 RP 凭据及其 RP、平台、
用户标识列）、原生通行密钥实例入口与弹幕代理的配置和手动绑定。

网页通行密钥（rp_id 为 NULL 的记录）原样保留；弹幕代理在 CACHE_PATH/danmaku 下的磁盘缓存
不属于数据库，迁移不处理。

版本标识： f38d967a80a5
前置版本： 0e35dda5aabc
创建时间： 2026-12-06
"""

import sqlalchemy as sa
from alembic import op

revision = "f38d967a80a5"
down_revision = "0e35dda5aabc"
branch_labels = None
depends_on = None

_SYSTEMCONFIG_TABLE = "systemconfig"
# 已删除的原生通行密钥实例入口、弹幕服务配置与弹幕手动绑定。
_REMOVED_CONFIG_KEYS = ("NativePasskeyInstanceUrls", "DanmakuConfig", "DanmakuBindings")
_WIDGET_TABLE = "widgetregistration"
_PASSKEY_TABLE = "passkey"
_PASSKEY_RP_INDEX = "ix_passkey_rp_id"
# 只为原生通行密钥存在的列；rp_id 非空的记录都是原生 App 以固定 RP 注册的凭据。
_NATIVE_PASSKEY_COLUMNS = ("rp_id", "platform", "user_handle")


def _drop_native_passkeys(bind: sa.engine.Connection) -> None:
    """
    删除原生 App 注册的通行密钥，再删除原生专用索引与列。

    :param bind: 当前迁移连接
    """
    columns = {column["name"] for column in sa.inspect(bind).get_columns(_PASSKEY_TABLE)}
    if "rp_id" in columns:
        bind.execute(sa.text(f"DELETE FROM {_PASSKEY_TABLE} WHERE rp_id IS NOT NULL"))
    indexes = {index["name"] for index in sa.inspect(bind).get_indexes(_PASSKEY_TABLE)}
    if _PASSKEY_RP_INDEX in indexes:
        op.drop_index(_PASSKEY_RP_INDEX, table_name=_PASSKEY_TABLE)
    for column in _NATIVE_PASSKEY_COLUMNS:
        if column in columns:
            op.drop_column(_PASSKEY_TABLE, column)


def upgrade() -> None:
    """
    删除小组件授权表、原生通行密钥与原生专用配置；对应表或列不存在时跳过。
    """
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if _WIDGET_TABLE in tables:
        op.drop_table(_WIDGET_TABLE)
    if _PASSKEY_TABLE in tables:
        _drop_native_passkeys(bind)
    if _SYSTEMCONFIG_TABLE in tables:
        bind.execute(
            sa.text(f"DELETE FROM {_SYSTEMCONFIG_TABLE} WHERE key IN :keys").bindparams(
                sa.bindparam("keys", expanding=True)
            ),
            {"keys": list(_REMOVED_CONFIG_KEYS)},
        )


def _id_column() -> sa.Column:
    """
    按方言构造与模型一致的自增主键列。
    """
    if op.get_bind().dialect.name == "postgresql":
        return sa.Column("id", sa.Integer(), sa.Identity(start=1, cycle=True), primary_key=True)
    return sa.Column("id", sa.Integer(), primary_key=True)


def downgrade() -> None:
    """
    补回空的小组件授权表与原生通行密钥的可空列和索引，使旧版本代码可以启动；
    已删除的小组件授权、原生通行密钥与原生配置无法恢复。
    """
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if _WIDGET_TABLE not in tables:
        op.create_table(
            _WIDGET_TABLE,
            _id_column(),
            sa.Column("registration_id", sa.String(36), nullable=False),
            sa.Column("installation_id", sa.String(36), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
            sa.Column("owner", sa.String(32), nullable=False),
            sa.Column("secret_digest", sa.String(64), nullable=False),
            sa.Column("expires_at", sa.Float(), nullable=False),
            sa.UniqueConstraint("registration_id", name="uq_widgetregistration_registration"),
            sa.UniqueConstraint("user_id", "installation_id", name="uq_widgetregistration_installation"),
        )
        op.create_index("ix_widgetregistration_owner", _WIDGET_TABLE, ["owner"])
    if _PASSKEY_TABLE not in tables:
        return
    columns = {column["name"] for column in sa.inspect(bind).get_columns(_PASSKEY_TABLE)}
    for column in _NATIVE_PASSKEY_COLUMNS:
        if column not in columns:
            op.add_column(_PASSKEY_TABLE, sa.Column(column, sa.String(), nullable=True))
    indexes = {index["name"] for index in sa.inspect(bind).get_indexes(_PASSKEY_TABLE)}
    if _PASSKEY_RP_INDEX not in indexes:
        op.create_index(_PASSKEY_RP_INDEX, _PASSKEY_TABLE, ["rp_id"], unique=False)
