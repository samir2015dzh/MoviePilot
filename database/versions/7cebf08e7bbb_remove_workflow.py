"""
自用版删除工作流功能：删除工作流表及其索引，清除用户权限中的工作流功能键，以及工作流动作写入系统配置的去重缓存。

个人 MCP 密钥的分类子集只有搜索、订阅与系统管理三类，没有工作流分类，无需清理。

版本标识： 7cebf08e7bbb
前置版本： 5f35c3252b33
创建时间： 2026-12-05
"""

import json
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "7cebf08e7bbb"
down_revision = "5f35c3252b33"
branch_labels = None
depends_on = None

_WORKFLOW_TABLE = "workflow"
# 删除前模型声明的工作流表索引；降级时按此补回。
_WORKFLOW_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_workflow_name", ("name",)),
    ("ix_workflow_state", ("state",)),
    ("ix_workflow_trigger_type_state", ("trigger_type", "state")),
)
# 2.2.4 之前的旧库可能仍保留的重复主键索引，删表前一并按实际存在删除。
_LEGACY_WORKFLOW_INDEXES = ("ix_workflow_id",)
_USER_TABLE = "user"
# 已删除的工作流功能级权限键。
_WORKFLOW_FEATURE = "manage.workflow"
_SYSTEMCONFIG_TABLE = "systemconfig"
# 工作流动作按工作流 ID 写入的去重缓存键前缀（WorkflowCache-<id>）。
_WORKFLOW_CACHE_KEY_PREFIX = "WorkflowCache-"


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


def _drop_workflow_table() -> None:
    """
    先删除工作流表上实际存在的索引再删表；表不存在时跳过，兼容重复执行与全新安装。
    """
    if _WORKFLOW_TABLE not in _table_names():
        return
    existing = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(_WORKFLOW_TABLE)}
    for name in (*(name for name, _columns in _WORKFLOW_INDEXES), *_LEGACY_WORKFLOW_INDEXES):
        if name in existing:
            op.drop_index(name, table_name=_WORKFLOW_TABLE)
    op.drop_table(_WORKFLOW_TABLE)


def _scrub_permissions(permissions: Any) -> Any:
    """
    去掉权限字典 features 中的工作流功能键；系统管理分类本身保留。

    :param permissions: 解码后的 user.permissions 值
    :return: 清理后的权限值；非字典原样返回
    """
    if not isinstance(permissions, dict):
        return permissions
    features = permissions.get("features")
    if not isinstance(features, dict) or _WORKFLOW_FEATURE not in features:
        return permissions
    scrubbed = dict(permissions)
    scrubbed["features"] = {key: value for key, value in features.items() if key != _WORKFLOW_FEATURE}
    return scrubbed


def _scrub_user_permissions() -> None:
    """
    逐个清理用户权限 JSON；值未变化的行不写回。
    """
    if _USER_TABLE not in _table_names():
        return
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


def _delete_workflow_caches() -> None:
    """
    删除工作流动作写入的去重缓存系统配置行。
    """
    if _SYSTEMCONFIG_TABLE not in _table_names():
        return
    op.get_bind().execute(
        sa.text(f"DELETE FROM {_SYSTEMCONFIG_TABLE} WHERE key LIKE :prefix"),
        {"prefix": f"{_WORKFLOW_CACHE_KEY_PREFIX}%"},
    )


def upgrade() -> None:
    """
    删除工作流表与索引、用户权限中的工作流功能键，以及工作流去重缓存。
    """
    _drop_workflow_table()
    _scrub_user_permissions()
    _delete_workflow_caches()


def downgrade() -> None:
    """
    补回空的工作流表与索引，使旧版本代码可以启动；已删除的工作流定义、执行状态、
    工作流功能权限与去重缓存无法恢复。
    """
    if _WORKFLOW_TABLE in _table_names():
        return
    if op.get_bind().dialect.name == "postgresql":
        id_column = sa.Column("id", sa.Integer(), sa.Identity(start=1, cycle=True), primary_key=True)
    else:
        id_column = sa.Column("id", sa.Integer(), primary_key=True)
    op.create_table(
        _WORKFLOW_TABLE,
        id_column,
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.String(), nullable=True),
        sa.Column("timer", sa.String(), nullable=True),
        sa.Column("trigger_type", sa.String(), nullable=True),
        sa.Column("event_type", sa.String(), nullable=True),
        sa.Column("event_conditions", sa.JSON(), nullable=True),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("current_action", sa.String(), nullable=True),
        sa.Column("result", sa.String(), nullable=True),
        sa.Column("run_count", sa.Integer(), nullable=True),
        sa.Column("actions", sa.JSON(), nullable=True),
        sa.Column("flows", sa.JSON(), nullable=True),
        sa.Column("context", sa.JSON(), nullable=True),
        sa.Column("execution_config", sa.JSON(), nullable=True),
        sa.Column("execution_state", sa.JSON(), nullable=True),
        sa.Column("add_time", sa.String(), nullable=True),
        sa.Column("last_time", sa.String(), nullable=True),
    )
    for name, columns in _WORKFLOW_INDEXES:
        op.create_index(name, _WORKFLOW_TABLE, list(columns))
