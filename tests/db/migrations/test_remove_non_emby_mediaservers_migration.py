"""
验证只保留 Emby 的迁移：删除其他媒体服务器的配置、同步条目、用户凭据与会话缓存，其余数据保持不变。
"""

import importlib
import json

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine

_MIGRATION = "database.versions.0e35dda5aabc_remove_non_emby_mediaservers"

_MEDIASERVERS = [
    {"name": "家里 Emby", "type": "emby", "enabled": True, "config": {"host": "http://emby"}},
    {"name": "jf", "type": "Jellyfin", "enabled": True, "config": {}},
    {"name": "plex", "type": "plex", "enabled": False, "config": {}},
    {"name": "飞牛", "type": "trimemedia"},
    {"name": "绿联", "type": "ugreen"},
    {"name": "vyo", "type": "mediavault"},
    {"name": "极影视", "type": "zspace"},
]
_CREDENTIALS = {
    "alice": {
        "家里 Emby": {"server": "家里 Emby", "user_id": "1"},
        "jf": {"server": "jf", "user_id": "2"},
    },
    "bob": {"plex": {"server": "plex", "token": "secret"}},
    "carol": {"家里 Emby": {"server": "家里 Emby", "user_id": "3"}},
}


def _bind(monkeypatch, migration, connection):
    """
    让迁移模块的 op 指向当前测试连接。
    """
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))


def _create_tables(connection):
    """
    建立迁移涉及的系统配置与媒体服务器条目表。
    """
    connection.execute(sa.text("CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR UNIQUE, value JSON)"))
    connection.execute(sa.text(
        "CREATE TABLE mediaserveritem (id SERIAL PRIMARY KEY, server VARCHAR, item_id VARCHAR, title VARCHAR)"
    ))


def _insert_config(connection, key, value):
    """
    以 JSON 类型写入一条系统配置。
    """
    connection.execute(
        sa.text("INSERT INTO systemconfig (key, value) VALUES (:key, :value)").bindparams(
            sa.bindparam("value", type_=sa.JSON())
        ),
        {"key": key, "value": value},
    )


def _config(connection, key):
    """
    读取并解码一条系统配置。
    """
    value = connection.execute(sa.text("SELECT value FROM systemconfig WHERE key = :key"), {"key": key}).scalar()
    return json.loads(value) if isinstance(value, str) else value


def test_upgrade_removes_non_emby_servers_and_their_data(monkeypatch):
    """
    升级删除非 Emby 服务器的配置、按名称保存的条目与凭据、绿联会话缓存；空的用户凭据条目随之删除，
    Emby 与无关配置不变；重复执行与降级无副作用。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_tables(connection)
        _insert_config(connection, "MediaServers", _MEDIASERVERS)
        _insert_config(connection, "MediaServerUserCredentials", _CREDENTIALS)
        _insert_config(connection, "UgreenSessionCache", {"绿联": {"token": "secret"}})
        _insert_config(connection, "Downloaders", [{"name": "qb", "type": "qbittorrent"}])
        items = [("家里 Emby", "1"), ("jf", "2"), ("plex", "3"), ("绿联", "4"), ("极影视", "5"), ("家里 Emby", "6")]
        for server, item_id in items:
            connection.execute(
                sa.text("INSERT INTO mediaserveritem (server, item_id, title) VALUES (:server, :item_id, 'x')"),
                {"server": server, "item_id": item_id},
            )
        _bind(monkeypatch, migration, connection)

        migration.upgrade()
        migration.upgrade()

        assert _config(connection, "MediaServers") == [_MEDIASERVERS[0]]
        assert _config(connection, "MediaServerUserCredentials") == {
            "alice": {"家里 Emby": {"server": "家里 Emby", "user_id": "1"}},
            "carol": {"家里 Emby": {"server": "家里 Emby", "user_id": "3"}},
        }
        assert _config(connection, "UgreenSessionCache") is None
        assert _config(connection, "Downloaders") == [{"name": "qb", "type": "qbittorrent"}]
        remaining = connection.execute(sa.text("SELECT server, item_id FROM mediaserveritem ORDER BY id")).all()
        assert [tuple(row) for row in remaining] == [("家里 Emby", "1"), ("家里 Emby", "6")]

        migration.downgrade()
        assert connection.execute(sa.text("SELECT count(*) FROM mediaserveritem")).scalar_one() == 2


def test_upgrade_keeps_data_of_names_still_used_by_emby(monkeypatch):
    """
    已删除服务器与保留的 Emby 同名时，该名称下的条目与凭据属于 Emby，保留不删。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_tables(connection)
        _insert_config(connection, "MediaServers", [
            {"name": "media", "type": "emby"},
            {"name": "media", "type": "jellyfin"},
            {"name": "old", "type": "plex"},
        ])
        _insert_config(connection, "MediaServerUserCredentials", {"alice": {"media": {}, "old": {}}})
        for server in ("media", "old"):
            connection.execute(
                sa.text("INSERT INTO mediaserveritem (server, item_id, title) VALUES (:server, '1', 'x')"),
                {"server": server},
            )
        _bind(monkeypatch, migration, connection)

        migration.upgrade()

        assert _config(connection, "MediaServers") == [{"name": "media", "type": "emby"}]
        assert _config(connection, "MediaServerUserCredentials") == {"alice": {"media": {}}}
        assert connection.execute(sa.text("SELECT server FROM mediaserveritem")).scalars().all() == ["media"]


def test_upgrade_leaves_unconfigured_or_malformed_values_alone(monkeypatch):
    """
    没有媒体服务器配置、配置不是列表或凭据不是映射时，只删除会话缓存，不改写其他值。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR UNIQUE, value JSON)"))
        _insert_config(connection, "MediaServers", {"unexpected": True})
        _insert_config(connection, "MediaServerUserCredentials", ["unexpected"])
        _insert_config(connection, "UgreenSessionCache", {})
        _bind(monkeypatch, migration, connection)

        migration.upgrade()

        assert _config(connection, "MediaServers") == {"unexpected": True}
        assert _config(connection, "MediaServerUserCredentials") == ["unexpected"]
        assert _config(connection, "UgreenSessionCache") is None


def test_upgrade_skips_missing_tables(monkeypatch):
    """
    缺少系统配置表的旧库升级和降级时直接跳过，不报错也不建表。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _bind(monkeypatch, migration, connection)
        migration.upgrade()
        migration.downgrade()
        assert sa.inspect(connection).get_table_names() == []


def test_revision_chain():
    """
    迁移版本接在删除 Agent 助手形象迁移之后。
    """
    migration = importlib.import_module(_MIGRATION)
    assert migration.revision == "0e35dda5aabc"
    assert migration.down_revision == "863a5765c082"
