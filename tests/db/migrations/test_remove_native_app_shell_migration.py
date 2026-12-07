"""
验证删除原生 App 壳层的迁移：删除小组件授权表、原生通行密钥与原生专用配置，网页通行密钥与其他配置保持不变。
"""

import importlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine, explicit_indexes

_MIGRATION = "database.versions.f38d967a80a5_remove_native_app_shell"


def _bind(monkeypatch, migration, connection):
    """
    让迁移模块的 op 指向当前测试连接。
    """
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))


def _create_tables(connection):
    """
    按升级前的结构建立用户、系统配置、小组件授权与带原生列的通行密钥表。

    降级重建的小组件授权表带指向用户表的外键，因此需要最小用户表。
    """
    connection.execute(sa.text('CREATE TABLE "user" (id SERIAL PRIMARY KEY)'))
    connection.execute(sa.text("CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR UNIQUE, value JSON)"))
    connection.execute(sa.text(
        "CREATE TABLE widgetregistration (id SERIAL PRIMARY KEY, registration_id VARCHAR(36), user_id INTEGER)"
    ))
    connection.execute(sa.text(
        "CREATE TABLE passkey (id SERIAL PRIMARY KEY, user_id INTEGER, credential_id VARCHAR, "
        "rp_id VARCHAR, platform VARCHAR, user_handle VARCHAR)"
    ))
    connection.execute(sa.text("CREATE INDEX ix_passkey_rp_id ON passkey (rp_id)"))
    connection.execute(sa.text("CREATE INDEX ix_passkey_user_id ON passkey (user_id)"))


def _seed(connection):
    """
    写入网页与原生通行密钥、一条小组件授权和原生专用及无关的系统配置。
    """
    connection.execute(sa.text("INSERT INTO widgetregistration VALUES (1, 'r1', 7)"))
    connection.execute(sa.text(
        "INSERT INTO passkey VALUES (1, 7, 'web-key', NULL, NULL, NULL), "
        "(2, 7, 'native-key', 'movie-pilot.org', 'ios', 'handle')"
    ))
    for key in ("NativePasskeyInstanceUrls", "DanmakuConfig", "DanmakuBindings", "MediaServers"):
        connection.execute(sa.text("INSERT INTO systemconfig (key, value) VALUES (:key, '[]')"), {"key": key})


def test_upgrade_removes_native_shell_data_and_keeps_web_passkeys(monkeypatch):
    """
    升级删除小组件授权表、原生通行密钥记录及其列与索引、原生入口与弹幕配置；
    网页通行密钥、其余索引与无关配置不变，重复执行无副作用。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_tables(connection)
        _seed(connection)
        _bind(monkeypatch, migration, connection)

        migration.upgrade()
        migration.upgrade()

        inspector = sa.inspect(connection)
        assert "widgetregistration" not in inspector.get_table_names()
        assert [column["name"] for column in inspector.get_columns("passkey")] == ["id", "user_id", "credential_id"]
        assert {index["name"] for index in explicit_indexes(inspector, "passkey")} == {"ix_passkey_user_id"}
        assert connection.execute(sa.text("SELECT id, credential_id FROM passkey")).all() == [(1, "web-key")]
        assert connection.execute(sa.text("SELECT key FROM systemconfig")).scalars().all() == ["MediaServers"]
    engine.dispose()


def test_downgrade_restores_native_shell_structure(monkeypatch):
    """
    降级补回空的小组件授权表与原生通行密钥的可空列和索引，旧代码可以照常查询；
    已删除的数据不恢复，网页通行密钥保持不变，再次升级回到删除后的结构。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_tables(connection)
        _seed(connection)
        _bind(monkeypatch, migration, connection)

        migration.upgrade()
        migration.downgrade()
        migration.downgrade()

        inspector = sa.inspect(connection)
        assert {column["name"] for column in inspector.get_columns("widgetregistration")} == {
            "id", "registration_id", "installation_id", "user_id", "owner", "secret_digest", "expires_at",
        }
        assert {index["name"] for index in explicit_indexes(inspector, "widgetregistration")} == {
            "ix_widgetregistration_owner"
        }
        assert connection.execute(sa.text("SELECT COUNT(*) FROM widgetregistration")).scalar_one() == 0
        assert [column["name"] for column in inspector.get_columns("passkey")] == [
            "id", "user_id", "credential_id", "rp_id", "platform", "user_handle",
        ]
        assert {index["name"] for index in explicit_indexes(inspector, "passkey")} == {"ix_passkey_user_id", "ix_passkey_rp_id"}
        assert connection.execute(
            sa.text("SELECT id, credential_id, rp_id, platform, user_handle FROM passkey")
        ).all() == [(1, "web-key", None, None, None)]

        migration.upgrade()

        inspector = sa.inspect(connection)
        assert "widgetregistration" not in inspector.get_table_names()
        assert [column["name"] for column in inspector.get_columns("passkey")] == ["id", "user_id", "credential_id"]
    engine.dispose()


def test_upgrade_skips_missing_tables_and_columns(monkeypatch):
    """
    缺少小组件表、通行密钥原生列或系统配置表时跳过对应清理，不报错。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _bind(monkeypatch, migration, connection)
        migration.upgrade()
        assert sa.inspect(connection).get_table_names() == []

        connection.execute(sa.text("CREATE TABLE passkey (id SERIAL PRIMARY KEY, credential_id VARCHAR)"))
        connection.execute(sa.text("INSERT INTO passkey VALUES (1, 'web-key')"))
        migration.upgrade()
        assert connection.execute(sa.text("SELECT id, credential_id FROM passkey")).all() == [(1, "web-key")]
    engine.dispose()


def test_revision_chain():
    """
    迁移版本接在只保留 Emby 的迁移之后。
    """
    migration = importlib.import_module(_MIGRATION)
    assert migration.revision == "f38d967a80a5"
    assert migration.down_revision == "0e35dda5aabc"
