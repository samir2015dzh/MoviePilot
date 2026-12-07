"""
验证删除订阅分享与热门订阅的迁移：清除分享相关系统配置、订阅分享功能权限与订阅统计上报 outbox 记录。
"""

import importlib
import json

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine

_MIGRATION = "database.versions.89bcec1862ec_remove_subscribe_share"


def _create_schema(connection):
    """
    建出迁移涉及的最小旧结构：系统配置表、用户表与 outbox 表。
    """
    statements = (
        "CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR, value JSON)",
        'CREATE TABLE "user" (id SERIAL PRIMARY KEY, name VARCHAR, permissions JSON)',
        "CREATE TABLE outboxmessage (id SERIAL PRIMARY KEY, event_key VARCHAR(255) NOT NULL,"
        " topic VARCHAR(100) NOT NULL, payload JSON NOT NULL, status VARCHAR(20) NOT NULL)",
    )
    for statement in statements:
        connection.execute(sa.text(statement))


def _seed(connection):
    """
    写入分享配置、含订阅分享功能键的权限与各主题的 outbox 存量数据。
    """
    insert_config = sa.text("INSERT INTO systemconfig (key, value) VALUES (:key, :value)").bindparams(
        sa.bindparam("value", type_=sa.JSON())
    )
    for key, value in (
        ("FollowSubscribers", ["share-uid-1"]),
        ("SubscribeReport", "1"),
        ("PluginReport", "1"),
        ("Downloaders", [{"name": "qb"}]),
    ):
        connection.execute(insert_config, {"key": key, "value": value})

    users = {
        1: {"subscribe": True, "features": {"subscribe.share": True, "subscribe.tv": True}},
        2: {"subscribe": True, "features": {"subscribe.share": False}},
        3: {"search": True, "features": {"subscribe.movie": False}},
        4: {"search": True},
        5: None,
    }
    insert_user = sa.text('INSERT INTO "user" (id, name, permissions) VALUES (:id, :name, :value)').bindparams(
        sa.bindparam("value", type_=sa.JSON())
    )
    for user_id, permissions in users.items():
        connection.execute(insert_user, {"id": user_id, "name": f"user{user_id}", "value": permissions})

    insert_outbox = sa.text(
        "INSERT INTO outboxmessage (event_key, topic, payload, status) VALUES (:key, :topic, '{}', :status)"
    )
    for key, topic, status in (
        ("subscribe.added:1:v1", "subscribe.added", "completed"),
        ("subscribe.added:1:v1:report", "subscribe.added.report", "pending"),
        ("subscribe.added:1:v1:notification", "subscribe.added.notification", "completed"),
        ("subscribe.deleted:1:v1:report", "subscribe.deleted.report", "dead"),
        ("subscribe.complete:1:v1:report", "subscribe.complete.report", "completed"),
        ("subscribe.complete:1:v1", "subscribe.complete", "pending"),
    ):
        connection.execute(insert_outbox, {"key": key, "topic": topic, "status": status})


def _decoded(value):
    """
    把以文本形式返回的 JSON 值解码为 Python 对象。
    """
    return json.loads(value) if isinstance(value, str) else value


def _bind(monkeypatch, migration, connection):
    """
    让迁移模块的 op 指向当前测试连接。
    """
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))


def test_remove_subscribe_share_migration_scrubs_share_data(monkeypatch):
    """
    升级删除分享配置、订阅分享功能键与统计上报 outbox，其余数据不变；重复执行与降级无副作用。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_schema(connection)
        _seed(connection)
        _bind(monkeypatch, migration, connection)

        migration.upgrade()
        migration.upgrade()

        keys = connection.execute(sa.text("SELECT key FROM systemconfig ORDER BY key")).scalars().all()
        assert keys == ["Downloaders", "PluginReport"]

        rows = connection.execute(sa.text('SELECT id, permissions FROM "user" ORDER BY id')).all()
        assert {row[0]: _decoded(row[1]) for row in rows} == {
            1: {"subscribe": True, "features": {"subscribe.tv": True}},
            2: {"subscribe": True, "features": {}},
            3: {"search": True, "features": {"subscribe.movie": False}},
            4: {"search": True},
            5: None,
        }

        topics = connection.execute(sa.text("SELECT topic FROM outboxmessage ORDER BY id")).scalars().all()
        assert topics == ["subscribe.added", "subscribe.added.notification", "subscribe.complete"]

        migration.downgrade()
        keys = connection.execute(sa.text("SELECT key FROM systemconfig ORDER BY key")).scalars().all()
        assert keys == ["Downloaders", "PluginReport"]


def test_remove_subscribe_share_migration_skips_missing_tables(monkeypatch):
    """
    缺少系统配置、用户与 outbox 表的旧库升级时直接跳过，不报错也不建表。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _bind(monkeypatch, migration, connection)
        migration.upgrade()
        assert sa.inspect(connection).get_table_names() == []


def test_remove_subscribe_share_migration_revision_chain():
    """
    迁移版本接在删除工作流迁移之后。
    """
    migration = importlib.import_module(_MIGRATION)
    assert migration.revision == "89bcec1862ec"
    assert migration.down_revision == "7cebf08e7bbb"
