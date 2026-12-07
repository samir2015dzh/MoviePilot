"""
验证删除媒体服务器账号绑定的迁移：清除用户级媒体服务器凭据配置，其他配置保持不变。
"""

import importlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine

_MIGRATION = "database.versions.ea0697a12475_remove_mediaserver_account_binding"


def _bind(monkeypatch, migration, connection):
    """
    让迁移模块的 op 指向当前测试连接。
    """
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))


def test_upgrade_removes_user_credentials_and_keeps_other_config(monkeypatch):
    """
    升级删除用户级媒体服务器凭据，媒体服务器配置等无关键不变；重复执行与降级无副作用。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR UNIQUE, value JSON)"))
        connection.execute(sa.text(
            "INSERT INTO systemconfig (key, value) VALUES "
            "('MediaServerUserCredentials', '{\"alice\": {\"Emby\": {\"token_enc\": \"cipher\"}}}'), "
            "('MediaServers', '[]')"
        ))
        _bind(monkeypatch, migration, connection)

        migration.upgrade()
        migration.upgrade()
        migration.downgrade()

        assert connection.execute(sa.text("SELECT key FROM systemconfig")).scalars().all() == ["MediaServers"]
    engine.dispose()


def test_upgrade_skips_missing_systemconfig_table(monkeypatch):
    """
    缺少系统配置表时跳过清理，不报错也不建表。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _bind(monkeypatch, migration, connection)
        migration.upgrade()
        assert sa.inspect(connection).get_table_names() == []
    engine.dispose()


def test_revision_chain():
    """
    迁移版本接在删除原生 App 壳层的迁移之后。
    """
    migration = importlib.import_module(_MIGRATION)
    assert migration.revision == "ea0697a12475"
    assert migration.down_revision == "11aaca98caf3"
