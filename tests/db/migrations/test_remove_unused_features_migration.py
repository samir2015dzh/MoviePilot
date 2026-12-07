"""
验证 #20 删除功能后的数据清理迁移：删除已移除功能的系统配置、插件分身行及其插件数据、
字幕下载 outbox 消息，源插件本体行与其他数据保持不变。
"""

import importlib
import json

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine

_MIGRATION = "database.versions.45098f3bd08f_remove_unused_features"


def _bind(monkeypatch, migration, connection):
    """
    让迁移模块的 op 指向当前测试连接。
    """
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))


def _create_tables(connection):
    """
    建立迁移涉及的最小表结构。
    """
    connection.execute(sa.text("CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR UNIQUE, value JSON)"))
    connection.execute(sa.text(
        "CREATE TABLE plugininstance (id SERIAL PRIMARY KEY, instance_id VARCHAR, "
        "source_plugin_id VARCHAR, config_data JSON)"
    ))
    connection.execute(sa.text("CREATE TABLE plugindata (id SERIAL PRIMARY KEY, plugin_id VARCHAR, key VARCHAR, value JSON)"))
    connection.execute(sa.text("CREATE TABLE outboxmessage (id SERIAL PRIMARY KEY, topic VARCHAR, status VARCHAR)"))


def test_upgrade_removes_residual_feature_data(monkeypatch):
    """
    升级删除四个系统配置键、分身行与分身插件数据、字幕 outbox 消息；本体行、本体数据、
    其他配置与其他 outbox 主题保留，重复执行与降级无副作用。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_tables(connection)
        connection.execute(
            sa.text("INSERT INTO systemconfig (key, value) VALUES (:key, :value)"),
            [
                {"key": "PluginInstallReport", "value": json.dumps(["Demo"])},
                {"key": "PluginFolders", "value": json.dumps({"常用": ["Demo"]})},
                {"key": "PluginInstances", "value": json.dumps({"DemoWork": {"source_plugin_id": "Demo"}})},
                {"key": "PluginInstancesImported", "value": json.dumps({"DemoWork": "abc"})},
                {"key": "UserInstalledPlugins", "value": json.dumps(["Demo"])},
            ],
        )
        connection.execute(
            sa.text(
                "INSERT INTO plugininstance (instance_id, source_plugin_id, config_data) "
                "VALUES (:instance_id, :source, :config)"
            ),
            [
                {"instance_id": "Demo", "source": "Demo", "config": json.dumps({"enabled": True})},
                {"instance_id": "DemoWork", "source": "Demo", "config": json.dumps({"enabled": False})},
            ],
        )
        connection.execute(
            sa.text("INSERT INTO plugindata (plugin_id, key, value) VALUES (:plugin_id, :key, :value)"),
            [
                {"plugin_id": "Demo", "key": "history", "value": json.dumps([1])},
                {"plugin_id": "DemoWork", "key": "history", "value": json.dumps([2])},
            ],
        )
        connection.execute(
            sa.text("INSERT INTO outboxmessage (topic, status) VALUES (:topic, :status)"),
            [
                {"topic": "download.added.subtitle", "status": "pending"},
                {"topic": "download.added.module", "status": "pending"},
            ],
        )
        _bind(monkeypatch, migration, connection)

        migration.upgrade()
        migration.upgrade()
        migration.downgrade()

        assert connection.execute(sa.text("SELECT key FROM systemconfig")).scalars().all() == [
            "UserInstalledPlugins"
        ]
        assert connection.execute(sa.text("SELECT instance_id FROM plugininstance")).scalars().all() == ["Demo"]
        assert connection.execute(sa.text("SELECT plugin_id FROM plugindata")).scalars().all() == ["Demo"]
        assert connection.execute(sa.text("SELECT topic FROM outboxmessage")).scalars().all() == [
            "download.added.module"
        ]
    engine.dispose()


def test_upgrade_skips_missing_tables(monkeypatch):
    """
    空库升级不创建任何表也不报错。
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
    迁移版本接在删除“智能体”通知类型的迁移之后。
    """
    migration = importlib.import_module(_MIGRATION)
    assert migration.revision == "45098f3bd08f"
    assert migration.down_revision == "b2a52885da85"
