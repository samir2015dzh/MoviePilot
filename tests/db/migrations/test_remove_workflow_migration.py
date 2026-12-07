"""
验证删除工作流功能的迁移：删除工作流表与索引，清除工作流功能权限与去重缓存，降级只补回空表。
"""

import importlib
import json

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine

_MIGRATION = "database.versions.7cebf08e7bbb_remove_workflow"
_WORKFLOW_INDEXES = {
    "ix_workflow_name",
    "ix_workflow_state",
    "ix_workflow_trigger_type_state",
}


def _create_schema(connection):
    """
    建出迁移涉及的最小旧结构：带全部历史索引的工作流表、用户表与系统配置表。
    """
    statements = (
        "CREATE TABLE workflow (id SERIAL PRIMARY KEY, name VARCHAR NOT NULL, description VARCHAR,"
        " timer VARCHAR, trigger_type VARCHAR, event_type VARCHAR, event_conditions JSON,"
        " state VARCHAR NOT NULL, current_action VARCHAR, result VARCHAR, run_count INTEGER,"
        " actions JSON, flows JSON, context JSON, execution_config JSON, execution_state JSON,"
        " add_time VARCHAR, last_time VARCHAR)",
        "CREATE INDEX ix_workflow_id ON workflow (id)",
        "CREATE INDEX ix_workflow_name ON workflow (name)",
        "CREATE INDEX ix_workflow_state ON workflow (state)",
        "CREATE INDEX ix_workflow_trigger_type_state ON workflow (trigger_type, state)",
        'CREATE TABLE "user" (id SERIAL PRIMARY KEY, name VARCHAR, permissions JSON)',
        "CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR, value JSON)",
    )
    for statement in statements:
        connection.execute(sa.text(statement))


def _seed(connection):
    """
    写入工作流定义、含工作流功能键的权限与工作流去重缓存等存量数据。
    """
    connection.execute(
        sa.text(
            "INSERT INTO workflow (id, name, state, actions, flows)"
            " VALUES (7, 'nightly', 'W', '[]', '[]')"
        )
    )
    users = {
        1: {"manage": True, "features": {"manage.workflow": False, "manage.history": True}},
        2: {"manage": True, "features": {"manage.workflow": True}},
        3: {"search": True, "features": {"subscribe.tv": False}},
        4: {"search": True},
        5: None,
    }
    insert_user = sa.text('INSERT INTO "user" (id, name, permissions) VALUES (:id, :name, :value)').bindparams(
        sa.bindparam("value", type_=sa.JSON())
    )
    for user_id, permissions in users.items():
        connection.execute(insert_user, {"id": user_id, "name": f"user{user_id}", "value": permissions})

    configs = (
        ("WorkflowCache-7", {"action-1": ["a", "b"]}),
        ("WorkflowCache-12", {"action-2": ["c"]}),
        ("Workflow", {"kept": True}),
        ("Downloaders", [{"name": "qb"}]),
    )
    insert_config = sa.text("INSERT INTO systemconfig (key, value) VALUES (:key, :value)").bindparams(
        sa.bindparam("value", type_=sa.JSON())
    )
    for key, value in configs:
        connection.execute(insert_config, {"key": key, "value": value})


def _decoded(value):
    """
    把以文本形式返回的 JSON 值解码为 Python 对象。
    """
    return json.loads(value) if isinstance(value, str) else value


def test_remove_workflow_migration_drops_table_and_scrubs_permissions_and_caches(monkeypatch):
    """
    升级删除工作流表与索引、只去掉工作流功能键并保留系统管理分类，删除去重缓存且重复执行无副作用。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_schema(connection)
        _seed(connection)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        migration.upgrade()

        assert set(sa.inspect(connection).get_table_names()) == {"user", "systemconfig"}
        index_names = set(
            connection.execute(
                sa.text("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")
            ).scalars()
        )
        assert index_names.isdisjoint(_WORKFLOW_INDEXES | {"ix_workflow_id"})

        permissions = {
            row.id: _decoded(row.permissions)
            for row in connection.execute(sa.text('SELECT id, permissions FROM "user"'))
        }
        assert permissions == {
            1: {"manage": True, "features": {"manage.history": True}},
            2: {"manage": True, "features": {}},
            3: {"search": True, "features": {"subscribe.tv": False}},
            4: {"search": True},
            5: None,
        }

        configs = {
            row.key: _decoded(row.value)
            for row in connection.execute(sa.text("SELECT key, value FROM systemconfig"))
        }
        assert configs == {"Workflow": {"kept": True}, "Downloaders": [{"name": "qb"}]}


def test_remove_workflow_migration_downgrade_recreates_empty_table(monkeypatch):
    """
    降级只补回空的工作流表与删除前模型声明的索引，已删除的工作流定义无法恢复；表已存在时不重复建表。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_schema(connection)
        _seed(connection)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        migration.downgrade()
        migration.downgrade()

        inspector = sa.inspect(connection)
        assert "workflow" in inspector.get_table_names()
        assert {index["name"] for index in inspector.get_indexes("workflow")} == _WORKFLOW_INDEXES
        assert connection.execute(sa.text("SELECT COUNT(*) FROM workflow")).scalar_one() == 0
        connection.execute(
            sa.text("INSERT INTO workflow (name, state) VALUES ('restored', 'W')")
        )
        assert connection.execute(sa.text("SELECT name FROM workflow")).scalar_one() == "restored"


def test_remove_workflow_migration_tolerates_partial_index_set(monkeypatch):
    """
    旧库缺少部分历史索引时仍只删除实际存在的索引后删表。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE workflow (id SERIAL PRIMARY KEY, name VARCHAR, state VARCHAR)"))
        connection.execute(sa.text("CREATE INDEX ix_workflow_name ON workflow (name)"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()

        assert sa.inspect(connection).get_table_names() == []


def test_remove_workflow_migration_skips_missing_tables(monkeypatch):
    """
    全新安装或缺少工作流、用户与系统配置表的库升级时直接跳过，不报错。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        assert sa.inspect(connection).get_table_names() == []


def test_historical_workflow_column_migrations_skip_missing_table(monkeypatch):
    """
    全新安装不再建工作流表，历史版本里为工作流补列的迁移必须跳过而不是中断迁移链。
    """
    engine = create_test_engine()
    with engine.begin() as connection:
        operations = Operations(MigrationContext.configure(connection))
        for name in (
            "database.versions.610bb05ddeef_2_1_2",
            "database.versions.4666ce24a443_2_1_8",
            "database.versions.7c1a2b3d4e5f_2_2_9",
        ):
            historical = importlib.import_module(name)
            monkeypatch.setattr(historical, "op", operations)
            historical.upgrade()

        assert sa.inspect(connection).get_table_names() == []


def test_historical_workflow_column_migrations_still_upgrade_existing_table(monkeypatch):
    """
    仍持有旧工作流表的库沿迁移链升级时照常补齐列，以便本迁移随后删除整表。
    """
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE workflow (id SERIAL PRIMARY KEY, name VARCHAR, state VARCHAR)"))
        operations = Operations(MigrationContext.configure(connection))
        for name in (
            "database.versions.610bb05ddeef_2_1_2",
            "database.versions.4666ce24a443_2_1_8",
            "database.versions.7c1a2b3d4e5f_2_2_9",
        ):
            historical = importlib.import_module(name)
            monkeypatch.setattr(historical, "op", operations)
            historical.upgrade()

        columns = {column["name"] for column in sa.inspect(connection).get_columns("workflow")}
        assert {"flows", "trigger_type", "event_type", "event_conditions", "execution_config", "execution_state"} <= columns
