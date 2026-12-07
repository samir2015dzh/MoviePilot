"""
验证删除内置智能体的迁移：删除四张智能体表与索引及智能体系统配置，降级只补回空表。
"""

import importlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine

_MIGRATION = "database.versions.2e058b430852_remove_builtin_agent"
_AGENT_TABLES = {"agentchat", "agenttask", "agenttaskrun", "agentinvocation"}


def _create_schema(connection):
    """
    建出迁移涉及的最小旧结构：带历史索引的智能体表与系统配置表。
    """
    statements = (
        "CREATE TABLE agentchat (id SERIAL PRIMARY KEY, session_id VARCHAR NOT NULL, user_id VARCHAR,"
        " channel VARCHAR, updated_at VARCHAR)",
        "CREATE INDEX ix_agentchat_id ON agentchat (id)",
        "CREATE INDEX ix_agentchat_session_user ON agentchat (session_id, user_id)",
        "CREATE TABLE agenttask (id SERIAL PRIMARY KEY, name VARCHAR NOT NULL, enabled BOOLEAN)",
        "CREATE INDEX ix_agenttask_enabled ON agenttask (enabled)",
        "CREATE TABLE agenttaskrun (id SERIAL PRIMARY KEY, run_id VARCHAR NOT NULL)",
        "CREATE UNIQUE INDEX ix_agenttaskrun_run_id ON agenttaskrun (run_id)",
        "CREATE TABLE agentinvocation (id SERIAL PRIMARY KEY, principal_id VARCHAR NOT NULL)",
        "CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR, value JSON)",
        "INSERT INTO agentchat (id, session_id) VALUES (1, 's1')",
        "INSERT INTO systemconfig (key, value) VALUES ('AIAgentConfig', '{}'),"
        " ('AIAgentMcpServers', '[]'), ('Downloaders', '[]')",
    )
    for statement in statements:
        connection.execute(sa.text(statement))


def _index_names(connection) -> set[str]:
    """
    读取当前库全部显式索引名，不含主键与唯一约束自带的索引。
    """
    return set(
        connection.execute(
            sa.text(
                "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
                "AND indexname NOT IN (SELECT conname FROM pg_constraint)"
            )
        ).scalars()
    )


def test_upgrade_drops_agent_tables_and_systemconfig_idempotently(monkeypatch):
    """
    升级删除四张表、全部索引与两项智能体配置，保留其他配置，重复执行无副作用。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_schema(connection)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        migration.upgrade()

        assert set(sa.inspect(connection).get_table_names()) == {"systemconfig"}
        assert _index_names(connection) == set()
        keys = {row.key for row in connection.execute(sa.text("SELECT key FROM systemconfig"))}
        assert keys == {"Downloaders"}


def test_upgrade_tolerates_fresh_database_and_downgrade_restores_empty_tables(monkeypatch):
    """
    全新库升级不报错；降级补回空表与声明索引，重复降级无副作用。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        migration.downgrade()
        migration.downgrade()

        assert _AGENT_TABLES <= set(sa.inspect(connection).get_table_names())
        expected = {name for indexes in migration._AGENT_INDEXES.values() for name, _columns, _unique in indexes}
        assert expected <= _index_names(connection)
        unique = {
            index["name"]
            for index in sa.inspect(connection).get_indexes("agenttaskrun")
            if index["unique"]
        }
        assert unique == {"ix_agenttaskrun_run_id"}

        migration.upgrade()
        assert _AGENT_TABLES.isdisjoint(sa.inspect(connection).get_table_names())
