"""
验证删除“智能体”通知类型的迁移：清除通知场景开关条目与通知渠道白名单中的“智能体”，
其他配置与消息历史保持不变。
"""

import importlib
import json

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine

_MIGRATION = "database.versions.b2a52885da85_remove_agent_notification_type"


def _bind(monkeypatch, migration, connection):
    """
    让迁移模块的 op 指向当前测试连接。
    """
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))


def _config(connection, key):
    """
    读取并解码指定系统配置值。
    """
    value = connection.execute(
        sa.text("SELECT value FROM systemconfig WHERE key = :key"), {"key": key}
    ).scalar_one()
    return json.loads(value) if isinstance(value, str) else value


def test_upgrade_removes_agent_from_switches_and_channel_whitelists(monkeypatch):
    """
    升级删除“智能体”场景开关条目和渠道白名单项，保留其他场景、渠道字段与无关配置；
    消息历史不改写，重复执行与降级无副作用。
    """
    migration = importlib.import_module(_MIGRATION)
    switches = [
        {"type": "资源下载", "action": "all"},
        {"type": "智能体", "action": "admin"},
        {"type": "插件", "action": "admin"},
    ]
    channels = [
        {"id": "a", "name": "tg", "type": "telegram", "config": {"token": "x"},
         "switchs": ["资源下载", "智能体", "插件"], "enabled": True},
        {"id": "b", "name": "wx", "type": "wechat", "config": {}, "switchs": ["订阅"], "enabled": False},
        {"id": "c", "name": "legacy", "type": "wechat"},
        "broken-entry",
    ]
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR UNIQUE, value JSON)"))
        connection.execute(sa.text("CREATE TABLE message (id SERIAL PRIMARY KEY, mtype VARCHAR, title VARCHAR)"))
        connection.execute(
            sa.text("INSERT INTO systemconfig (key, value) VALUES (:key, :value)"),
            [
                {"key": "NotificationSwitchs", "value": json.dumps(switches)},
                {"key": "Notifications", "value": json.dumps(channels)},
                {"key": "ScrapingSwitchs", "value": json.dumps({"智能体": True})},
            ],
        )
        connection.execute(sa.text("INSERT INTO message (mtype, title) VALUES ('智能体', '历史回复')"))
        _bind(monkeypatch, migration, connection)

        migration.upgrade()
        migration.upgrade()
        migration.downgrade()

        assert _config(connection, "NotificationSwitchs") == [switches[0], switches[2]]
        assert _config(connection, "Notifications") == [
            {**channels[0], "switchs": ["资源下载", "插件"]},
            channels[1],
            channels[2],
            "broken-entry",
        ]
        assert _config(connection, "ScrapingSwitchs") == {"智能体": True}
        assert connection.execute(sa.text("SELECT mtype FROM message")).scalar_one() == "智能体"
    engine.dispose()


def test_upgrade_keeps_non_list_values(monkeypatch):
    """
    配置值不是列表（JSON null 或对象等旧数据）时原样保留，不报错。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR UNIQUE, value JSON)"))
        connection.execute(
            sa.text("INSERT INTO systemconfig (key, value) VALUES (:key, :value)"),
            [
                {"key": "NotificationSwitchs", "value": "null"},
                {"key": "Notifications", "value": '{"telegram": true}'},
            ],
        )
        _bind(monkeypatch, migration, connection)

        migration.upgrade()

        rows = dict(connection.execute(sa.text("SELECT key, value FROM systemconfig")).all())
        assert rows == {"NotificationSwitchs": None, "Notifications": {"telegram": True}}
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
    迁移版本接在只保留 qBittorrent 与本地存储的迁移之后。
    """
    migration = importlib.import_module(_MIGRATION)
    assert migration.revision == "b2a52885da85"
    assert migration.down_revision == "69818da9d89b"
