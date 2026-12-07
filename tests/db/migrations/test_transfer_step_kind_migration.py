"""
验证整理执行步骤 kind 列放宽迁移：旧长度升级到 64，可写入 provider 序列步骤类型，并可回滚。
"""

import importlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import DataError

from tests.support.database import create_test_engine

_MIGRATION = "database.versions.d47c17a2b5da_widen_transfer_step_kind"
_PROVIDER_KIND = "legacy_transfer_provider_sequence"


def _bind(monkeypatch, connection):
    """
    让迁移模块的 op 指向当前测试连接。
    """
    migration = importlib.import_module(_MIGRATION)
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
    return migration


def _kind_length(connection) -> int:
    """
    读取当前 kind 列声明长度。
    """
    columns = {column["name"]: column for column in sa.inspect(connection).get_columns("transferexecutionstep")}
    return columns["kind"]["type"].length


def _insert_step(connection, kind: str) -> None:
    """
    写入一条只含 kind 的最小步骤记录。
    """
    connection.execute(sa.text("INSERT INTO transferexecutionstep (kind) VALUES (:kind)"), {"kind": kind})


def test_upgrade_widens_kind_and_downgrade_restores_old_length(monkeypatch):
    """
    升级后可写入 33 个字符的 provider 步骤类型且重复升级无副作用；没有超长记录时可回滚到 32。
    """
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text(
            "CREATE TABLE transferexecutionstep (id SERIAL PRIMARY KEY, kind VARCHAR(32) NOT NULL)"
        ))
        with pytest.raises(DataError), connection.begin_nested():
            _insert_step(connection, _PROVIDER_KIND)
        migration = _bind(monkeypatch, connection)

        migration.upgrade()
        migration.upgrade()

        assert _kind_length(connection) == 64
        _insert_step(connection, _PROVIDER_KIND)
        connection.execute(sa.text("DELETE FROM transferexecutionstep"))

        migration.downgrade()
        migration.downgrade()

        assert _kind_length(connection) == 32
        columns = {column["name"]: column for column in sa.inspect(connection).get_columns("transferexecutionstep")}
        assert columns["kind"]["nullable"] is False


def test_upgrade_and_downgrade_skip_missing_table(monkeypatch):
    """
    缺少执行步骤表的库升级与降级都直接跳过，不建表。
    """
    engine = create_test_engine()
    with engine.begin() as connection:
        migration = _bind(monkeypatch, connection)
        migration.upgrade()
        migration.downgrade()
        assert sa.inspect(connection).get_table_names() == []
