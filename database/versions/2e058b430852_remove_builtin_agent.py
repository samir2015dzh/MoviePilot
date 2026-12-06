"""
删除内置智能体编排：删除会话、定时任务、任务执行记录与工具调用幂等表及其索引，并清除内置智能体
写入系统配置的模型与外部 MCP 服务器配置。

外部 Agent 改经 MCP 接入，宿主不再保存智能体会话与任务。

版本标识： 2e058b430852
前置版本： 7cebf08e7bbb
创建时间： 2026-12-06
"""

import sqlalchemy as sa
from alembic import op

revision = "2e058b430852"
down_revision = "7cebf08e7bbb"
branch_labels = None
depends_on = None

# 删除前模型声明的各表索引；降级时按此补回。唯一索引以第三项标记。
_AGENT_INDEXES: dict[str, tuple[tuple[str, tuple[str, ...], bool], ...]] = {
    "agentchat": (
        ("ix_agentchat_session_user", ("session_id", "user_id"), False),
        ("ix_agentchat_user_updated", ("user_id", "updated_at", "id"), False),
        ("ix_agentchat_channel_updated", ("channel", "updated_at", "id"), False),
        ("ix_agentchat_updated_id", ("updated_at", "id"), False),
    ),
    "agenttask": (
        ("ix_agenttask_enabled", ("enabled",), False),
        ("ix_agenttask_user_created", ("user_id", "created_at", "id"), False),
    ),
    "agenttaskrun": (
        ("ix_agenttaskrun_run_id", ("run_id",), True),
        ("ix_agenttaskrun_task_started", ("task_id", "started_at", "id"), False),
        ("ix_agenttaskrun_status_started_id", ("status", "started_at", "id"), False),
    ),
    "agentinvocation": (
        ("ix_agentinvocation_identity", ("principal_id", "session_id", "invocation_id"), True),
        ("ix_agentinvocation_status_updated_id", ("status", "updated_at", "id"), False),
    ),
}
_SYSTEMCONFIG_TABLE = "systemconfig"
# 内置智能体专用的系统配置键：模型参数与外部 MCP 服务器连接（可能含第三方令牌）。
_AGENT_SYSTEMCONFIG_KEYS = ("AIAgentConfig", "AIAgentMcpServers")


def _table_names() -> set[str]:
    """
    读取当前库已有的表名。

    :return: 表名集合
    """
    return set(sa.inspect(op.get_bind()).get_table_names())


def _drop_table(table: str) -> None:
    """
    先删除表上实际存在的索引再删表；表不存在时跳过，兼容重复执行与全新安装。

    :param table: 表名
    """
    if table not in _table_names():
        return
    declared = {name for name, _columns, _unique in _AGENT_INDEXES[table]}
    for index in sa.inspect(op.get_bind()).get_indexes(table):
        name = index.get("name")
        if name and (name in declared or name.startswith(f"ix_{table}_")):
            op.drop_index(name, table_name=table)
    op.drop_table(table)


def _delete_agent_systemconfig() -> None:
    """
    删除内置智能体专用的系统配置行。
    """
    if _SYSTEMCONFIG_TABLE not in _table_names():
        return
    statement = sa.text(f"DELETE FROM {_SYSTEMCONFIG_TABLE} WHERE key IN :keys").bindparams(
        sa.bindparam("keys", expanding=True)
    )
    op.get_bind().execute(statement, {"keys": list(_AGENT_SYSTEMCONFIG_KEYS)})


def upgrade() -> None:
    """
    删除四张智能体表与索引，以及内置智能体系统配置。
    """
    for table in _AGENT_INDEXES:
        _drop_table(table)
    _delete_agent_systemconfig()


def _id_column() -> sa.Column:
    """
    按方言构造与模型一致的自增主键列。
    """
    if op.get_bind().dialect.name == "postgresql":
        return sa.Column("id", sa.Integer(), sa.Identity(start=1, cycle=True), primary_key=True)
    return sa.Column("id", sa.Integer(), primary_key=True)


def _table_columns(table: str) -> list[sa.Column]:
    """
    返回删除前模型声明的列定义。

    :param table: 表名
    :return: 不含主键的列定义
    """
    if table == "agentchat":
        return [
            sa.Column("session_id", sa.String(), nullable=False),
            sa.Column("client_session_id", sa.String(), nullable=True),
            sa.Column("user_id", sa.String(), nullable=True),
            sa.Column("username", sa.String(), nullable=True),
            sa.Column("channel", sa.String(), nullable=True),
            sa.Column("source", sa.String(), nullable=True),
            sa.Column("original_chat_id", sa.String(), nullable=True),
            sa.Column("title", sa.String(), nullable=True),
            sa.Column("preview", sa.String(), nullable=True),
            sa.Column("agent_messages", sa.JSON(), nullable=True),
            sa.Column("display_messages", sa.JSON(), nullable=True),
            sa.Column("message_count", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.String(), nullable=True),
            sa.Column("updated_at", sa.String(), nullable=True),
        ]
    shared_task = [
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("trigger_type", sa.String(), nullable=False),
        sa.Column("cron_expression", sa.String(), nullable=True),
        sa.Column("run_at", sa.String(), nullable=True),
    ]
    identity = [
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("username", sa.String(), nullable=True),
        sa.Column("execution_user_id", sa.Integer(), nullable=True),
        sa.Column("execution_user_identity", sa.String(32), nullable=True),
        sa.Column("execution_authorization_id", sa.String(32), nullable=True),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("channel", sa.String(), nullable=True),
    ]
    if table == "agenttask":
        return [
            *shared_task,
            sa.Column("enabled", sa.Boolean(), nullable=False),
            *identity,
            sa.Column("source", sa.String(), nullable=True),
            sa.Column("original_chat_id", sa.String(), nullable=True),
            sa.Column("last_status", sa.String(), nullable=False),
            sa.Column("last_run_at", sa.String(), nullable=True),
            sa.Column("last_result", sa.Text(), nullable=True),
            sa.Column("last_run_id", sa.String(), nullable=True),
            sa.Column("run_count", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.String(), nullable=False),
            sa.Column("updated_at", sa.String(), nullable=False),
        ]
    if table == "agenttaskrun":
        return [
            sa.Column("run_id", sa.String(), nullable=False),
            sa.Column("task_id", sa.Integer(), nullable=False),
            sa.Column("trigger_source", sa.String(), nullable=False),
            *shared_task,
            *identity,
            sa.Column("message_source", sa.String(), nullable=True),
            sa.Column("original_chat_id", sa.String(), nullable=True),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("started_at", sa.String(), nullable=False),
            sa.Column("finished_at", sa.String(), nullable=True),
            sa.Column("result", sa.Text(), nullable=True),
        ]
    return [
        sa.Column("principal_id", sa.String(255), nullable=False),
        sa.Column("session_id", sa.String(255), nullable=False),
        sa.Column("invocation_id", sa.String(255), nullable=False),
        sa.Column("tool_name", sa.String(128), nullable=False),
        sa.Column("arguments_digest", sa.String(64), nullable=False),
        sa.Column("claim_token", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("summary", sa.String(128), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'pending', 'unknown')",
            name="ck_agentinvocation_status",
        ),
    ]


def downgrade() -> None:
    """
    补回空的四张智能体表与索引，使旧版本代码可以启动；已删除的会话、任务、执行记录与
    智能体系统配置无法恢复。
    """
    existing = _table_names()
    for table, indexes in _AGENT_INDEXES.items():
        if table in existing:
            continue
        op.create_table(table, _id_column(), *_table_columns(table))
        for name, columns, unique in indexes:
            op.create_index(name, table, list(columns), unique=unique)
