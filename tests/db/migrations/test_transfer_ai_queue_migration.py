"""
验证整理失败 AI 队列表迁移与模型声明一致，且升级降级可重复执行。
"""

import importlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.db.models.transferaiqueue import TransferAiQueue
from tests.support.database import create_test_engine, explicit_indexes

_MIGRATION = "database.versions.11aaca98caf3_transfer_ai_queue"


def test_transfer_ai_queue_table_matches_model_and_is_reversible(monkeypatch):
    """
    升级建出与 ORM 模型同名同列的表、历史唯一约束与状态索引；降级删除表，重复执行无副作用。
    """
    migration = importlib.import_module(_MIGRATION)
    engine = create_test_engine()
    with engine.begin() as connection:
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        migration.upgrade()

        inspector = sa.inspect(connection)
        columns = {column["name"]: column for column in inspector.get_columns("transferaiqueue")}
        model_columns = {column.name: column for column in TransferAiQueue.__table__.columns}
        assert set(columns) == set(model_columns)
        for name, column in model_columns.items():
            if name != "id":
                assert columns[name]["nullable"] == column.nullable, name
        uniques = {item["name"]: item["column_names"] for item in inspector.get_unique_constraints("transferaiqueue")}
        assert uniques == {"uq_transferaiqueue_history_id": ["history_id"]}
        assert {index["name"] for index in explicit_indexes(inspector, "transferaiqueue")} == {"ix_transferaiqueue_status"}

        connection.execute(sa.text(
            "INSERT INTO transferaiqueue (history_id, status, origin, attempts, created_at, updated_at)"
            " VALUES (7, 'pending', 'auto', 0, 't', 't')"
        ))

        migration.downgrade()
        migration.downgrade()
        assert "transferaiqueue" not in sa.inspect(connection).get_table_names()
