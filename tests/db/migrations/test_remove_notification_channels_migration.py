"""
验证只保留三个通知渠道的迁移：清除其余渠道配置、授权成员、用户绑定与定时任务，并移除授权别名列。
"""

import importlib
import json

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.db.models.authorization import ChannelAuthorization
from tests.support.database import create_test_engine

_MIGRATION = "database.versions.9eed91893943_remove_notification_channels"


def _create_schema(connection, *, aliases=True, task_authorization=True):
    """
    建出迁移涉及的最小旧结构：系统配置、渠道授权（含别名列）、用户与 Agent 定时任务表。
    """
    statements = [
        "CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR, value JSON)",
        "CREATE TABLE channelauthorization (id VARCHAR(32) PRIMARY KEY, notification_id VARCHAR(128) NOT NULL,"
        " channel VARCHAR(64) NOT NULL, sender_id VARCHAR(256) NOT NULL"
        + (", aliases JSON NOT NULL" if aliases else "") + ")",
        'CREATE TABLE "user" (id SERIAL PRIMARY KEY, name VARCHAR, settings JSON)',
        "CREATE TABLE agenttask (id SERIAL PRIMARY KEY, name VARCHAR, channel VARCHAR"
        + (", execution_authorization_id VARCHAR(32)" if task_authorization else "") + ")",
        "CREATE TABLE agenttaskrun (id SERIAL PRIMARY KEY, task_id INTEGER NOT NULL)",
    ]
    for statement in statements:
        connection.execute(sa.text(statement))


def _insert_json(connection, statement, rows, column="value"):
    """
    以 JSON 类型绑定写入测试数据。
    """
    query = sa.text(statement).bindparams(sa.bindparam(column, type_=sa.JSON()))
    for row in rows:
        connection.execute(query, row)


def _seed(connection, *, aliases=True, task_authorization=True):
    """
    写入保留渠道与已删除渠道混合的通知配置、授权、用户绑定和定时任务。
    """
    notifications = [
        {"id": "tg", "name": "TG", "type": "telegram", "config": {}},
        {"id": "fs", "name": "飞书", "type": "feishu", "config": {"FEISHU_APP_ID": "x"}},
        {"id": "wx", "name": "企微", "type": "wechat", "config": {}},
        {"id": "push", "name": "推送", "type": "AppPush", "config": {}},
        {"name": "无身份", "type": "slack", "config": {}},
        "legacy-text",
    ]
    _insert_json(connection, "INSERT INTO systemconfig (key, value) VALUES (:key, :value)", [
        {"key": "Notifications", "value": notifications},
        {"key": "AppPushCredentials", "value": {"token": "t"}},
        {"key": "Downloaders", "value": [{"name": "qb"}]},
    ])
    columns = "id, notification_id, channel, sender_id" + (", aliases" if aliases else "")
    values = ":id, :notification_id, :channel, :sender_id" + (", '[]'" if aliases else "")
    for member in (
        ("m-tg", "tg", "Telegram", "100"),
        ("m-fs", "fs", "飞书", "ou_1"),
        ("m-qq", "qq-gone", "QQ", "qq-1"),
        ("m-orphan", "fs", "Telegram", "200"),
        ("m-wx", "wx", "微信", "wx-1"),
    ):
        connection.execute(
            sa.text(f"INSERT INTO channelauthorization ({columns}) VALUES ({values})"),
            dict(zip(("id", "notification_id", "channel", "sender_id"), member)),
        )
    _insert_json(connection, 'INSERT INTO "user" (id, name, settings) VALUES (:id, :name, :value)', [
        {"id": 1, "name": "admin", "value": {"telegram_userid": "100", "feishu_userid": "u1", "feishu_openid": "o1"}},
        {"id": 2, "name": "member", "value": {"wechat_userid": "wx-1", "qq_openid": "q", "apppush": "id"}},
        {"id": 3, "name": "plain", "value": {"wechatclawbot_userid": "c1"}},
        {"id": 4, "name": "empty", "value": None},
        {"id": 5, "name": "channel_x", "value": {"slack_userid": "U1"}},
    ])
    tasks = [(1, "tg", "Telegram", "m-tg"), (2, "fs", "飞书", None), (3, "pinned", None, "m-qq"),
             (4, "web", None, None), (5, "ding", "钉钉", None)]
    task_columns = "id, name, channel" + (", execution_authorization_id" if task_authorization else "")
    task_values = ":id, :name, :channel" + (", :authorization" if task_authorization else "")
    for task_id, name, channel, authorization in tasks:
        connection.execute(
            sa.text(f"INSERT INTO agenttask ({task_columns}) VALUES ({task_values})"),
            {"id": task_id, "name": name, "channel": channel, "authorization": authorization},
        )
    for run_id, task_id in ((1, 1), (2, 2), (3, 2), (4, 3), (5, 4), (6, 5)):
        connection.execute(sa.text("INSERT INTO agenttaskrun (id, task_id) VALUES (:id, :task)"),
                           {"id": run_id, "task": task_id})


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


def _scalars(connection, statement):
    """
    读取单列查询结果。
    """
    return connection.execute(sa.text(statement)).scalars().all()


def test_remove_notification_channels_migration_scrubs_removed_channels(monkeypatch):
    """
    升级只删除已移除渠道的数据并去掉别名列，保留渠道与其余配置不变；重复执行无副作用，降级恢复别名列结构。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_schema(connection)
        _seed(connection)
        _bind(monkeypatch, migration, connection)

        migration.upgrade()
        migration.upgrade()

        configs = dict(connection.execute(sa.text("SELECT key, value FROM systemconfig")).all())
        assert set(configs) == {"Notifications", "Downloaders"}
        assert _decoded(configs["Notifications"]) == [
            {"id": "tg", "name": "TG", "type": "telegram", "config": {}},
            {"id": "wx", "name": "企微", "type": "wechat", "config": {}},
            "legacy-text",
        ]
        assert _scalars(connection, "SELECT id FROM channelauthorization ORDER BY id") == ["m-tg", "m-wx"]
        assert "aliases" not in {column["name"] for column in sa.inspect(connection).get_columns("channelauthorization")}

        rows = connection.execute(sa.text('SELECT id, settings FROM "user" ORDER BY id')).all()
        assert {row[0]: _decoded(row[1]) for row in rows} == {
            1: {"telegram_userid": "100"},
            2: {"wechat_userid": "wx-1"},
            3: {"wechatclawbot_userid": "c1"},
            4: None,
            5: {},
        }
        assert _scalars(connection, "SELECT id FROM agenttask ORDER BY id") == [1, 4]
        assert _scalars(connection, "SELECT id FROM agenttaskrun ORDER BY id") == [1, 5]

        migration.downgrade()
        migration.downgrade()
        authorization_columns = {column["name"] for column in sa.inspect(connection).get_columns("channelauthorization")}
        assert "aliases" in authorization_columns
        assert [_decoded(value) for value in _scalars(connection, "SELECT aliases FROM channelauthorization")] == [[], []]
        assert _scalars(connection, "SELECT id FROM agenttask ORDER BY id") == [1, 4]


def test_remove_notification_channels_migration_handles_current_schema_without_optional_columns(monkeypatch):
    """
    按当前模型建出的库没有别名列，旧库定时任务可能缺少授权列；升级仍只按渠道名称清理。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_schema(connection, aliases=False, task_authorization=False)
        _seed(connection, aliases=False, task_authorization=False)
        _bind(monkeypatch, migration, connection)

        migration.upgrade()

        assert _scalars(connection, "SELECT id FROM channelauthorization ORDER BY id") == ["m-tg", "m-wx"]
        assert _scalars(connection, "SELECT id FROM agenttask ORDER BY id") == [1, 3, 4]
        assert _scalars(connection, "SELECT id FROM agenttaskrun ORDER BY id") == [1, 4, 5]


def test_remove_notification_channels_migration_skips_missing_tables(monkeypatch):
    """
    缺少系统配置、授权、用户与定时任务表的旧库升级和降级时直接跳过，不报错也不建表。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _bind(monkeypatch, migration, connection)
        migration.upgrade()
        migration.downgrade()
        assert sa.inspect(connection).get_table_names() == []


def test_remove_notification_channels_migration_tolerates_task_table_without_channel(monkeypatch):
    """
    定时任务表尚无渠道列时不清理任务，也不访问执行记录表。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE agenttask (id SERIAL PRIMARY KEY, name VARCHAR)"))
        connection.execute(sa.text("INSERT INTO agenttask (id, name) VALUES (1, 'kept')"))
        _bind(monkeypatch, migration, connection)
        migration.upgrade()
        assert _scalars(connection, "SELECT id FROM agenttask") == [1]


def test_remove_notification_channels_migration_matches_current_model(monkeypatch):
    """
    升级后的授权表列与当前 ORM 模型一致。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        metadata = sa.MetaData()
        table = ChannelAuthorization.__table__.to_metadata(metadata)
        table.append_column(sa.Column("aliases", sa.JSON(), nullable=False, server_default="[]"))
        metadata.create_all(connection)
        _bind(monkeypatch, migration, connection)
        migration.upgrade()
        assert set(ChannelAuthorization.__table__.columns.keys()) == {
            column["name"] for column in sa.inspect(connection).get_columns("channelauthorization")
        }


def test_remove_notification_channels_migration_revision_chain():
    """
    迁移版本接在删除订阅分享迁移之后。
    """
    migration = importlib.import_module(_MIGRATION)
    assert migration.revision == "9eed91893943"
    assert migration.down_revision == "89bcec1862ec"
