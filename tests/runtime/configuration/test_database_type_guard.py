"""
验证已删除的 DB_TYPE 配置：PostgreSQL 或留空照常启动，其它取值在启动时明确报错。
"""

import pytest

from app.runtime import config as config_module
from app.runtime.config import Settings, UnsupportedDatabaseTypeError


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    """
    把 app.env 指到临时配置目录，并清掉进程环境里的 DB_TYPE。
    """
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("DB_TYPE", raising=False)
    return tmp_path / "app.env"


@pytest.mark.parametrize("value", ["postgresql", "PostgreSQL", " postgresql ", ""])
def test_postgresql_or_blank_database_type_from_environment_is_accepted(env_file, monkeypatch, value):
    """
    旧部署保留 DB_TYPE=postgresql 或留空时不报错。
    """
    monkeypatch.setenv("DB_TYPE", value)

    config_module._reject_unsupported_database_type()


def test_missing_database_type_and_env_file_is_accepted(env_file):
    """
    既没有环境变量也没有 app.env 时照常启动。
    """
    assert not env_file.exists()

    config_module._reject_unsupported_database_type()


def test_sqlite_database_type_from_environment_is_rejected(env_file, monkeypatch):
    """
    环境变量仍选 SQLite 时拒绝启动，并指向 PostgreSQL 迁移文档。
    """
    monkeypatch.setenv("DB_TYPE", "sqlite")

    with pytest.raises(UnsupportedDatabaseTypeError) as error:
        config_module._reject_unsupported_database_type()

    message = str(error.value)
    assert "DB_TYPE=sqlite" in message
    assert "只支持 PostgreSQL" in message
    assert "docs/postgresql-setup.md" in message


def test_sqlite_database_type_from_env_file_is_rejected(env_file):
    """
    app.env 里仍写着 DB_TYPE=sqlite 时同样拒绝启动。
    """
    env_file.write_text("DB_TYPE='sqlite'\n", encoding="utf-8")

    with pytest.raises(UnsupportedDatabaseTypeError, match="DB_TYPE=sqlite"):
        config_module._reject_unsupported_database_type()


def test_postgresql_database_type_from_env_file_is_accepted(env_file):
    """
    app.env 里保留 DB_TYPE=postgresql 的旧部署照常启动。
    """
    env_file.write_text("DB_TYPE=postgresql\n", encoding="utf-8")

    config_module._reject_unsupported_database_type()


def test_environment_takes_precedence_over_env_file(env_file, monkeypatch):
    """
    环境变量优先于 app.env，与配置加载顺序一致。
    """
    env_file.write_text("DB_TYPE=sqlite\n", encoding="utf-8")
    monkeypatch.setenv("DB_TYPE", "postgresql")

    config_module._reject_unsupported_database_type()


def test_settings_refuse_to_start_with_sqlite(env_file, monkeypatch):
    """
    构造配置对象时即执行检查，不会悄悄连到默认 PostgreSQL 上的空库。
    """
    monkeypatch.setenv("DB_TYPE", "sqlite")

    with pytest.raises(UnsupportedDatabaseTypeError):
        Settings()
