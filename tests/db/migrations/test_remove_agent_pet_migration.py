"""
验证删除 Agent 助手形象的迁移：只清除形象选择与形象私有数据，其余用户配置保持不变。
"""

import importlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine

_MIGRATION = "database.versions.863a5765c082_remove_agent_pet"


def _bind(monkeypatch, migration, connection):
    """
    让迁移模块的 op 指向当前测试连接。
    """
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))


def test_remove_agent_pet_migration_deletes_only_pet_keys(monkeypatch):
    """
    升级删除各用户的 AgentPet 与 AgentPetState.* 配置，保留仪表盘等其他键与相似前缀；重复执行与降级无副作用。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        connection.execute(sa.text(
            "CREATE TABLE userconfig (id SERIAL PRIMARY KEY, username VARCHAR NOT NULL, key VARCHAR NOT NULL, value JSON)"
        ))
        rows = [
            (1, "alice", "AgentPet", {"plugin_id": "PetDemo", "key": "chibi"}),
            (2, "alice", "AgentPetState.PetDemo.chibi", {"x": 1}),
            (3, "alice", "Dashboard", {"layout": []}),
            (4, "bob", "AgentPet", "builtin"),
            (5, "bob", "AgentPetStateX", {"kept": True}),
            (6, "bob", "AgentPets", None),
            (7, "carol", "AgentPetState_Demo", {"kept": True}),
        ]
        insert = sa.text("INSERT INTO userconfig (id, username, key, value) VALUES (:id, :username, :key, :value)")
        for row_id, username, key, value in rows:
            connection.execute(
                insert.bindparams(sa.bindparam("value", type_=sa.JSON())),
                {"id": row_id, "username": username, "key": key, "value": value},
            )
        _bind(monkeypatch, migration, connection)

        migration.upgrade()
        migration.upgrade()
        remaining = connection.execute(sa.text("SELECT id, key FROM userconfig ORDER BY id")).all()
        assert [tuple(row) for row in remaining] == [
            (3, "Dashboard"),
            (5, "AgentPetStateX"),
            (6, "AgentPets"),
            (7, "AgentPetState_Demo"),
        ]

        migration.downgrade()
        assert connection.execute(sa.text("SELECT count(*) FROM userconfig")).scalar_one() == 4


def test_remove_agent_pet_migration_skips_missing_table(monkeypatch):
    """
    缺少用户配置表的旧库升级和降级时直接跳过，不报错也不建表。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        _bind(monkeypatch, migration, connection)
        migration.upgrade()
        migration.downgrade()
        assert sa.inspect(connection).get_table_names() == []


def test_remove_agent_pet_migration_revision_chain():
    """
    迁移版本接在删除通知渠道迁移之后。
    """
    migration = importlib.import_module(_MIGRATION)
    assert migration.revision == "863a5765c082"
    assert migration.down_revision == "9eed91893943"
