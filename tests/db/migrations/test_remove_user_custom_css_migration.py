"""
验证删除主题系统的迁移：清除用户自定义 CSS 系统配置行与主题定制器用户配置行，保留其余配置。
"""

import importlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine

_MIGRATION_MODULE = "database.versions.5f35c3252b33_remove_user_custom_css"


def test_remove_user_custom_css_migration_deletes_only_css_row(monkeypatch):
    """
    升级只删除用户自定义 CSS 行，其余系统配置不变，重复执行与降级均无副作用。
    """
    migration = importlib.import_module(_MIGRATION_MODULE)
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR, value JSON)"))
        insert = sa.text("INSERT INTO systemconfig (key, value) VALUES (:key, :value)").bindparams(
            sa.bindparam("value", type_=sa.JSON())
        )
        for key, value in (
            ("UserCustomCSS", "body { color: red; }"),
            ("TransferExcludeWords", ["sample"]),
            ("UserInstalledPlugins", ["Demo"]),
        ):
            connection.execute(insert, {"key": key, "value": value})
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        migration.upgrade()

        keys = connection.execute(sa.text("SELECT key FROM systemconfig ORDER BY key")).scalars().all()
        assert keys == ["TransferExcludeWords", "UserInstalledPlugins"]

        migration.downgrade()
        keys = connection.execute(sa.text("SELECT key FROM systemconfig ORDER BY key")).scalars().all()
        assert keys == ["TransferExcludeWords", "UserInstalledPlugins"]


def test_remove_user_custom_css_migration_skips_missing_table(monkeypatch):
    """
    缺少系统配置表的旧库升级时直接跳过，不报错也不建表。
    """
    migration = importlib.import_module(_MIGRATION_MODULE)
    engine = create_test_engine()
    with engine.begin() as connection:
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        assert sa.inspect(connection).get_table_names() == []


def test_remove_user_custom_css_migration_deletes_theme_customizer_user_config(monkeypatch):
    """
    升级删除每个用户的主题定制器配置，其余用户配置不变，重复执行无副作用。
    """
    migration = importlib.import_module(_MIGRATION_MODULE)
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(
            sa.text("CREATE TABLE userconfig (id SERIAL PRIMARY KEY, username VARCHAR, key VARCHAR, value JSON)")
        )
        insert = sa.text("INSERT INTO userconfig (username, key, value) VALUES (:username, :key, :value)").bindparams(
            sa.bindparam("value", type_=sa.JSON())
        )
        for username, key, value in (
            ("admin", "ThemeCustomizerSettings", {"theme": "transparent", "glass": True, "layout": "horizontal"}),
            ("guest", "ThemeCustomizerSettings", {"theme": "dark"}),
            ("admin", "Dashboard", {"storage": True}),
        ):
            connection.execute(insert, {"username": username, "key": key, "value": value})
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        migration.upgrade()

        rows = connection.execute(sa.text("SELECT username, key FROM userconfig ORDER BY id")).all()
        assert [tuple(row) for row in rows] == [("admin", "Dashboard")]
