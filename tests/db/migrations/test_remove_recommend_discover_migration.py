"""
验证删除推荐与探索功能的迁移：清除发现权限、收敛或吊销个人 MCP 密钥，并清理推荐、探索与仪表板推荐组件配置。
"""

import importlib
import json

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine


def _create_schema(connection):
    """
    建出迁移涉及的最小旧结构：用户、个人 MCP 密钥与用户配置表。
    """
    statements = (
        'CREATE TABLE "user" (id SERIAL PRIMARY KEY, name VARCHAR, permissions JSON)',
        "CREATE TABLE mcpapikey (id SERIAL PRIMARY KEY, name VARCHAR, scopes VARCHAR)",
        "CREATE TABLE userconfig (id SERIAL PRIMARY KEY, username VARCHAR, key VARCHAR, value JSON)",
    )
    for statement in statements:
        connection.execute(sa.text(statement))


def _seed(connection):
    """
    写入含发现分类、推荐/探索功能键与仪表板推荐组件的存量数据。
    """
    users = {
        1: {
            "discovery": True,
            "search": False,
            "subscribe": True,
            "features": {"discovery.recommend": False, "discovery.explore": True, "subscribe.tv": False},
        },
        2: {"search": True, "subscribe": False},
        3: {"discovery": True},
        4: None,
    }
    insert_user = sa.text('INSERT INTO "user" (id, name, permissions) VALUES (:id, :name, :value)').bindparams(
        sa.bindparam("value", type_=sa.JSON())
    )
    for user_id, permissions in users.items():
        connection.execute(insert_user, {"id": user_id, "name": f"user{user_id}", "value": permissions})

    connection.execute(
        sa.text(
            "INSERT INTO mcpapikey (id, name, scopes) VALUES"
            " (1, 'mixed', 'discovery,search'), (2, 'discovery-only', 'discovery'),"
            " (3, 'inherit', NULL), (4, 'subscribe', 'subscribe')"
        )
    )

    configs = (
        ("alice", "Recommend", {"tmdb_movies": True}),
        ("alice", "MP_DISCOVER_TAB_ORDER", ["themoviedb", "douban"]),
        ("alice", "Dashboard", {"mediaRecommend": True, "storage": True}),
        ("alice", "DashboardOrder", [{"id": "mediaRecommend", "key": 1}, {"id": "storage", "key": 2}]),
        (
            "alice",
            "DashboardGridLayout",
            {
                "enabled": {"mediaRecommend": True, "storage": True},
                "items": {"mediaRecommend": {"x": 0}, "storage": {"x": 1}},
                "updatedAt": 1,
            },
        ),
        ("alice", "DashboardGridLayoutMobile", {"mediaRecommend": {"x": 0}, "storage": {"x": 1}}),
        ("alice", "DashboardGridLayoutTablet", {"storage": {"x": 1}}),
        ("bob", "Dashboard", {"mediaRecommend": True}),
        ("bob", "DashboardOrder", [{"id": "mediaRecommend", "key": 1}]),
        ("bob", "Theme", {"mediaRecommend": True}),
    )
    insert_config = sa.text(
        "INSERT INTO userconfig (username, key, value) VALUES (:username, :key, :value)"
    ).bindparams(sa.bindparam("value", type_=sa.JSON()))
    for username, key, value in configs:
        connection.execute(insert_config, {"username": username, "key": key, "value": value})


def _decoded(value):
    """
    把以文本形式返回的 JSON 值解码为 Python 对象。
    """
    return json.loads(value) if isinstance(value, str) else value


def test_remove_recommend_discover_migration_scrubs_permissions_keys_and_configs(monkeypatch):
    """
    升级只去掉发现权限与推荐组件、不补授搜索权限，仅含发现分类的密钥被吊销，重复执行无副作用。
    """
    migration = importlib.import_module("database.versions.5a9946f133e1_remove_recommend_discover")
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_schema(connection)
        _seed(connection)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        migration.upgrade()

        permissions = {
            row.id: _decoded(row.permissions)
            for row in connection.execute(sa.text('SELECT id, permissions FROM "user"'))
        }
        assert permissions == {
            1: {"search": False, "subscribe": True, "features": {"subscribe.tv": False}},
            2: {"search": True, "subscribe": False},
            3: {},
            4: None,
        }

        keys = dict(connection.execute(sa.text("SELECT name, scopes FROM mcpapikey")).all())
        assert keys == {"mixed": "search", "inherit": None, "subscribe": "subscribe"}

        configs = {
            (row.username, row.key): _decoded(row.value)
            for row in connection.execute(sa.text("SELECT username, key, value FROM userconfig"))
        }
        assert configs == {
            ("alice", "Dashboard"): {"storage": True},
            ("alice", "DashboardOrder"): [{"id": "storage", "key": 2}],
            ("alice", "DashboardGridLayout"): {
                "enabled": {"storage": True},
                "items": {"storage": {"x": 1}},
                "updatedAt": 1,
            },
            ("alice", "DashboardGridLayoutMobile"): {"storage": {"x": 1}},
            ("alice", "DashboardGridLayoutTablet"): {"storage": {"x": 1}},
            ("bob", "Theme"): {"mediaRecommend": True},
        }

        migration.downgrade()


def test_remove_recommend_discover_migration_skips_missing_tables(monkeypatch):
    """
    缺少用户、密钥或用户配置表的旧库升级时直接跳过，不报错。
    """
    migration = importlib.import_module("database.versions.5a9946f133e1_remove_recommend_discover")
    engine = create_test_engine()
    with engine.begin() as connection:
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        assert sa.inspect(connection).get_table_names() == []
