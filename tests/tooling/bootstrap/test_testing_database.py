"""
测试 PostgreSQL 临时库装配：连接串校验、库名前缀、建库删库与进程主库配置。
"""
from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.testing import database as testing_database
from tests.support import database as support_database


def test_admin_url_requires_postgresql_connection(monkeypatch):
    """
    未配置或配置成其他数据库时必须明确报错，不能静默跳过或退回 SQLite。
    """
    monkeypatch.delenv(testing_database.TEST_DATABASE_URL_ENV, raising=False)
    with pytest.raises(testing_database.TestDatabaseUnavailable, match=testing_database.TEST_DATABASE_URL_ENV):
        testing_database.admin_url()

    monkeypatch.setenv(testing_database.TEST_DATABASE_URL_ENV, "sqlite:///user.db")
    with pytest.raises(testing_database.TestDatabaseUnavailable, match="必须指向 PostgreSQL"):
        testing_database.admin_url()


@pytest.mark.parametrize("prefix", ["Upper", "1abc", "has-dash", "x" * 25])
def test_database_prefix_rejects_unsafe_names(monkeypatch, prefix):
    """
    库名前缀只接受小写标识符且长度受限，避免拼出被截断或需转义的库名。
    """
    monkeypatch.setenv(testing_database.TEST_DATABASE_PREFIX_ENV, prefix)
    with pytest.raises(testing_database.TestDatabaseUnavailable, match=testing_database.TEST_DATABASE_PREFIX_ENV):
        testing_database._database_prefix()


def test_database_prefix_defaults_when_unset(monkeypatch):
    """
    未设置前缀时使用固定默认值。
    """
    monkeypatch.delenv(testing_database.TEST_DATABASE_PREFIX_ENV, raising=False)
    assert testing_database._database_prefix() == testing_database.DEFAULT_DATABASE_PREFIX


def test_database_url_switches_database_and_driver():
    """
    派生连接串只替换库名与驱动，主机和账号沿用管理连接串。
    """
    admin = testing_database.admin_url()
    derived = testing_database.database_url("sample_db", "asyncpg")
    assert derived.database == "sample_db"
    assert derived.drivername == "postgresql+asyncpg"
    assert (derived.host, derived.port, derived.username) == (admin.host, admin.port, admin.username)
    assert testing_database.database_url("sample_db").drivername == admin.drivername


def test_create_and_drop_database_round_trip():
    """
    新建的库带当前进程号与标签，可连接；删除后不再存在，重复删除不报错。
    """
    name = testing_database.create_database("Round-Trip!")
    try:
        assert f"_{os.getpid()}_roundtrip_" in name
        engine = create_engine(testing_database.database_url(name))
        with engine.connect() as connection:
            assert connection.execute(text("SELECT current_database()")).scalar_one() == name
        engine.dispose()
    finally:
        testing_database.drop_database(name)
    testing_database.drop_database(name)
    with testing_database._get_admin_engine().connect() as connection:
        exists = connection.execute(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}).first()
    assert exists is None
    assert name not in testing_database._created_databases


def test_create_database_reports_failure_clearly(monkeypatch):
    """
    建库失败时转成统一的测试数据库错误，并带上库名。
    """
    class _Broken:
        def connect(self):
            raise OSError("connection refused")

    monkeypatch.setattr(testing_database, "_get_admin_engine", lambda: _Broken())
    with pytest.raises(testing_database.TestDatabaseUnavailable, match="无法在测试 PostgreSQL 上创建数据库"):
        testing_database.create_database("broken")


def test_process_database_points_host_settings_at_dedicated_database():
    """
    进程主库已在测试引导时创建，宿主数据库配置指向它而不是管理库。
    """
    name = testing_database.configure_process_database()
    assert testing_database.configure_process_database() == name
    assert os.environ["DB_POSTGRESQL_DATABASE"] == name
    assert name != testing_database.admin_url().database
    assert name in testing_database._created_databases


def test_keyed_temporary_databases_are_shared_within_one_case():
    """
    同一用例内相同键指向同一个库，不同键或无键各自新建；换驱动仍指向同一个库。
    """
    first = support_database.temp_database_url("a")
    assert support_database.temp_database_url("a") == first
    assert make_url(support_database.temp_database_url("b")).database != make_url(first).database
    assert make_url(support_database.temp_database_url()).database != make_url(first).database
    asyncpg_url = make_url(support_database.temp_database_url("a", "asyncpg"))
    assert asyncpg_url.database == make_url(first).database
    assert asyncpg_url.drivername == "postgresql+asyncpg"
    host, port, database, username, _password = support_database.temp_database_parameters()
    assert (host, port, username) == (
        make_url(first).host,
        str(make_url(first).port or 5432),
        make_url(first).username,
    )
    assert database not in {make_url(first).database}


def test_release_drops_databases_and_reports_failures(monkeypatch):
    """
    用例结束释放引擎并删除临时库；删除失败时汇总报错而不是静默残留。
    """
    engine = support_database.create_test_engine()
    name = engine.url.database
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    support_database.release_test_databases()
    with testing_database._get_admin_engine().connect() as connection:
        assert connection.execute(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}).first() is None

    support_database.temp_database_url()

    def failing_drop(_name):
        raise RuntimeError("busy")

    monkeypatch.setattr(support_database, "drop_database", failing_drop)
    with pytest.raises(RuntimeError, match="删除测试临时库失败"):
        support_database.release_test_databases()
