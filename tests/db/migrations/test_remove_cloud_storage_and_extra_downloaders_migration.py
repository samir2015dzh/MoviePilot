"""
验证只保留 qBittorrent 与本地存储的迁移：清除已删除下载器、存储类型的配置条目和订阅日历权限键，
其他配置与权限保持不变。
"""

import importlib
import json

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine

_MIGRATION = "database.versions.69818da9d89b_remove_cloud_storage_and_extra_downloaders"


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
    return _decoded(value)


def _decoded(value):
    """
    把以文本形式返回的 JSON 值解码为 Python 对象。
    """
    return json.loads(value) if isinstance(value, str) else value


def test_upgrade_removes_deleted_downloader_and_storage_entries(monkeypatch):
    """
    升级按类型（忽略大小写）删除 Transmission/rTorrent 下载器与网盘存储条目，保留 qBittorrent、本地与插件存储；
    无关配置键不变，重复执行与降级无副作用。
    """
    migration = importlib.import_module(_MIGRATION)
    downloaders = [
        {"name": "qb", "type": "qbittorrent", "default": True, "config": {"host": "qb"}},
        {"name": "tr", "type": "Transmission", "config": {"host": "tr"}},
        {"name": "rt", "type": "rtorrent", "config": {"host": "rt"}},
    ]
    storages = [
        {"type": "local", "name": "本地", "config": {}},
        {"type": "u115", "name": "115", "config": {"access_token": "token"}},
        {"type": "alipan", "name": "阿里云盘", "config": {"refreshToken": "token"}},
        {"type": "alist", "name": "OpenList", "config": {}},
        {"type": "alistgo", "name": "AListGo", "config": {}},
        {"type": "SMB", "name": "共享", "config": {}},
        {"type": "rclone", "name": "Rclone", "config": {}},
        {"type": "nas", "name": "插件存储", "config": {}},
    ]
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR UNIQUE, value JSON)"))
        connection.execute(
            sa.text("INSERT INTO systemconfig (key, value) VALUES (:key, :value)"),
            [
                {"key": "Downloaders", "value": json.dumps(downloaders)},
                {"key": "Storages", "value": json.dumps(storages)},
                {"key": "MediaServers", "value": json.dumps([{"type": "rclone"}])},
            ],
        )
        _bind(monkeypatch, migration, connection)

        migration.upgrade()
        migration.upgrade()
        migration.downgrade()

        assert _config(connection, "Downloaders") == [downloaders[0]]
        assert _config(connection, "Storages") == [storages[0], storages[-1]]
        assert _config(connection, "MediaServers") == [{"type": "rclone"}]
    engine.dispose()


def test_upgrade_removes_calendar_feature_and_keeps_other_permissions(monkeypatch):
    """
    升级只去掉用户权限中的订阅日历功能键，其他分类与功能键、非字典权限保持不变。
    """
    migration = importlib.import_module(_MIGRATION)
    permissions = {
        "subscribe": True,
        "features": {"subscribe.calendar": False, "subscribe.movie": True},
    }
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text('CREATE TABLE "user" (id SERIAL PRIMARY KEY, permissions JSON)'))
        connection.execute(
            sa.text('INSERT INTO "user" (id, permissions) VALUES (:id, :permissions)'),
            [
                {"id": 1, "permissions": json.dumps(permissions)},
                {"id": 2, "permissions": json.dumps({"subscribe": False})},
                {"id": 3, "permissions": None},
            ],
        )
        _bind(monkeypatch, migration, connection)

        migration.upgrade()
        migration.upgrade()

        rows = dict(connection.execute(sa.text('SELECT id, permissions FROM "user"')).all())
        assert _decoded(rows[1]) == {"subscribe": True, "features": {"subscribe.movie": True}}
        assert _decoded(rows[2]) == {"subscribe": False}
        assert rows[3] is None
    engine.dispose()


def test_upgrade_skips_missing_tables(monkeypatch):
    """
    缺少系统配置表与用户表时跳过清理，不报错也不建表。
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
    迁移版本接在删除媒体服务器账号绑定的迁移之后。
    """
    migration = importlib.import_module(_MIGRATION)
    assert migration.revision == "69818da9d89b"
    assert migration.down_revision == "ea0697a12475"
