"""
验证个人 MCP 密钥操作白名单列迁移可重复执行，降级保留其他列与数据。
"""

import importlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine

_MIGRATION = "database.versions.03eb4407ac03_mcp_key_operations"


def _columns(connection) -> set[str]:
    """
    读取密钥表列名。
    """
    return {column["name"] for column in sa.inspect(connection).get_columns("mcpapikey")}


def test_operations_column_upgrade_and_downgrade_keep_existing_rows(monkeypatch):
    """
    升级补充可空列且重复执行无副作用；降级删除该列并保留原有密钥行。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text(
            "CREATE TABLE mcpapikey (id SERIAL PRIMARY KEY, key_id VARCHAR(36) NOT NULL, scopes VARCHAR(128))"
        ))
        connection.execute(sa.text("INSERT INTO mcpapikey (id, key_id, scopes) VALUES (1, 'k1', 'search')"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        migration.upgrade()
        assert "operations" in _columns(connection)
        assert connection.execute(sa.text("SELECT operations FROM mcpapikey")).scalar_one() is None

        migration.downgrade()
        migration.downgrade()
        assert _columns(connection) == {"id", "key_id", "scopes"}
        assert connection.execute(sa.text("SELECT scopes FROM mcpapikey WHERE id = 1")).scalar_one() == "search"


def test_operations_column_skips_missing_table(monkeypatch):
    """
    表不存在时升级和降级都跳过，不假设依赖链之外的结构。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        migration.downgrade()
        assert sa.inspect(connection).get_table_names() == []
