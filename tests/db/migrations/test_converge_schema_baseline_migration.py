"""
验证结构基线收敛迁移：删除 ORM 未声明的三个媒体身份索引并可补回，整理步骤表 SERIAL 主键改成 IDENTITY
且编号不回退，重复执行与缺表时无副作用。
"""

import importlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine

_MIGRATION = "database.versions.29ece6065139_converge_schema_baseline"
_REDUNDANT = {
    "downloadfailure": {"ix_downloadfailure_media_id", "ix_downloadfailure_media_source"},
    "mediaserveritem": {"ix_mediaserveritem_media_identity"},
}
_KEPT = {
    "downloadfailure": {"ix_downloadfailure_media_identity_site"},
    "mediaserveritem": {
        "ix_mediaserveritem_media_identity_type",
        "ix_mediaserveritem_media_source",
        "ix_mediaserveritem_media_id",
    },
}


def _bind(monkeypatch, connection):
    """
    让迁移模块的 op 指向当前测试连接。
    """
    migration = importlib.import_module(_MIGRATION)
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
    return migration


def _create_media_tables(connection):
    """
    按 3.0.2 之后的结构建下载失败表和媒体服务器条目表及其全部媒体身份索引。
    """
    connection.execute(sa.text(
        "CREATE TABLE downloadfailure (id SERIAL PRIMARY KEY, type VARCHAR, media_source VARCHAR, "
        "media_id VARCHAR, site INTEGER)"
    ))
    connection.execute(sa.text(
        "CREATE TABLE mediaserveritem (id SERIAL PRIMARY KEY, item_type VARCHAR, media_source VARCHAR, "
        "media_id VARCHAR)"
    ))
    for statement in (
        "CREATE INDEX ix_downloadfailure_media_id ON downloadfailure (media_id)",
        "CREATE INDEX ix_downloadfailure_media_source ON downloadfailure (media_source)",
        "CREATE INDEX ix_downloadfailure_media_identity_site ON downloadfailure (type, media_source, media_id, site)",
        "CREATE INDEX ix_mediaserveritem_media_id ON mediaserveritem (media_id)",
        "CREATE INDEX ix_mediaserveritem_media_source ON mediaserveritem (media_source)",
        "CREATE INDEX ix_mediaserveritem_media_identity ON mediaserveritem (media_source, media_id)",
        "CREATE INDEX ix_mediaserveritem_media_identity_type ON mediaserveritem (media_source, media_id, item_type)",
    ):
        connection.execute(sa.text(statement))


def _indexes(connection, table):
    """
    读取表上的索引名到列名的映射。
    """
    return {
        index["name"]: tuple(index["column_names"])
        for index in sa.inspect(connection).get_indexes(table)
    }


def _create_serial_step_table(connection):
    """
    建全新安装路径上被 3.0.16 重建成 SERIAL 主键的步骤表。
    """
    connection.execute(sa.text(
        "CREATE TABLE transferexecutionstep (id SERIAL PRIMARY KEY, kind VARCHAR(64) NOT NULL)"
    ))


def _id_column(connection):
    """
    读取步骤表 id 列的 IDENTITY 属性、默认值和 IDENTITY 序列参数。
    """
    return connection.execute(sa.text(
        """
        SELECT c.is_identity, c.identity_generation, c.column_default, c.identity_start, c.identity_cycle
        FROM information_schema.columns c
        WHERE c.table_schema = current_schema() AND c.table_name = 'transferexecutionstep' AND c.column_name = 'id'
        """
    )).one()


def _insert_step(connection, kind="step"):
    """
    不带 id 写入一条步骤记录，返回分配到的 id。
    """
    return connection.execute(
        sa.text("INSERT INTO transferexecutionstep (kind) VALUES (:kind) RETURNING id"), {"kind": kind},
    ).scalar_one()


def test_upgrade_drops_undeclared_media_indexes_and_downgrade_restores_them(monkeypatch):
    """
    升级只删 ORM 未声明的三个索引，ORM 声明的索引保留；重复升级无副作用；降级按原列补回，重复降级无副作用，
    再升级又删掉。
    """
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_media_tables(connection)
        before = {table: _indexes(connection, table) for table in _REDUNDANT}
        migration = _bind(monkeypatch, connection)

        migration.upgrade()
        migration.upgrade()

        for table, names in _REDUNDANT.items():
            remaining = set(_indexes(connection, table))
            assert not names & remaining
            assert _KEPT[table] <= remaining

        migration.downgrade()
        migration.downgrade()

        for table in _REDUNDANT:
            assert _indexes(connection, table) == before[table]

        migration.upgrade()
        for table, names in _REDUNDANT.items():
            assert not names & set(_indexes(connection, table))


def test_upgrade_converts_serial_step_id_to_identity_without_reusing_ids(monkeypatch):
    """
    SERIAL 主键改成 ORM 声明的 IDENTITY（BY DEFAULT、START WITH 1、CYCLE），已有数据不动；下一个编号从序列
    已用过的位置之后继续，即使最大的记录已删除；重复升级与降级都不改动 IDENTITY。
    """
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_serial_step_table(connection)
        for kind in ("a", "b", "c", "d"):
            _insert_step(connection, kind)
        connection.execute(sa.text("DELETE FROM transferexecutionstep WHERE id = 4"))
        migration = _bind(monkeypatch, connection)

        migration.upgrade()
        migration.upgrade()

        is_identity, generation, default, start, cycle = _id_column(connection)
        assert (is_identity, generation, default, start, cycle) == ("YES", "BY DEFAULT", None, "1", "YES")
        rows = connection.execute(sa.text("SELECT id, kind FROM transferexecutionstep ORDER BY id")).all()
        assert [tuple(row) for row in rows] == [(1, "a"), (2, "b"), (3, "c")]
        assert _insert_step(connection) == 5
        sequence = connection.execute(
            sa.text("SELECT pg_get_serial_sequence('transferexecutionstep', 'id')")
        ).scalar_one()
        assert sequence == "public.transferexecutionstep_id_seq"

        migration.downgrade()

        assert _id_column(connection)[0] == "YES"
        assert _insert_step(connection) == 6


def test_upgrade_converts_unused_serial_step_id_starting_from_one(monkeypatch):
    """
    从未分配过编号的 SERIAL 主键改成 IDENTITY 后，第一条记录仍从 1 开始。
    """
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_serial_step_table(connection)
        migration = _bind(monkeypatch, connection)

        migration.upgrade()

        assert _id_column(connection)[0] == "YES"
        assert _insert_step(connection) == 1


def test_upgrade_keeps_existing_identity_step_id(monkeypatch):
    """
    已是 IDENTITY 的步骤表不改动，序列位置保持不变。
    """
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text(
            "CREATE TABLE transferexecutionstep (id INTEGER GENERATED BY DEFAULT AS IDENTITY "
            "(START WITH 1 CYCLE) PRIMARY KEY, kind VARCHAR(64) NOT NULL)"
        ))
        _insert_step(connection)
        _insert_step(connection)
        migration = _bind(monkeypatch, connection)

        migration.upgrade()

        assert _insert_step(connection) == 3


def test_upgrade_and_downgrade_skip_missing_tables(monkeypatch):
    """
    缺少相关表的库升级与降级都直接跳过，不建表。
    """
    engine = create_test_engine()
    with engine.begin() as connection:
        migration = _bind(monkeypatch, connection)

        migration.upgrade()
        migration.downgrade()

        assert sa.inspect(connection).get_table_names() == []
