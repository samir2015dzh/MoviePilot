"""
验证整理历史媒体来源字段的迁移与旧记录兼容。
"""

import importlib
from unittest.mock import Mock

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.application.history import (
    TransferHistorySnapshot,
    add_transfer_fail,
)
from app.domain.meta.metabase import MetaBase
from app.schemas.file import FileItem
from tests.support.database import create_test_engine


def _history_repository(src: str) -> Mock:
    """
    构造接收类型化写入并返回冻结快照的测试仓储。
    """
    repository = Mock()
    repository.replace.return_value = TransferHistorySnapshot(id=1, src=src)
    return repository


def test_transferhistory_migration_backfills_existing_source_ids(monkeypatch) -> None:
    """
    迁移应把存量TMDB和豆瓣字段回填到统一来源字段。
    """
    migration = importlib.import_module(
        "database.versions.e6a1c4b8d2f0_2_2_13"
    )
    engine = create_test_engine()
    metadata = sa.MetaData()
    transfer_history = sa.Table(
        "transferhistory",
        metadata,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tmdbid", sa.Integer()),
        sa.Column("doubanid", sa.String()),
    )

    with engine.begin() as connection:
        metadata.create_all(connection)
        connection.execute(
            transfer_history.insert(),
            [
                {"id": 1, "tmdbid": 123, "doubanid": "ignored"},
                {"id": 2, "tmdbid": None, "doubanid": "456"},
                {"id": 3, "tmdbid": None, "doubanid": None},
            ],
        )
        context = MigrationContext.configure(connection)
        monkeypatch.setattr(migration, "op", Operations(context))

        migration.upgrade()

        migrated = sa.Table(
            "transferhistory",
            sa.MetaData(),
            autoload_with=connection,
        )
        rows = connection.execute(
            sa.select(migrated).order_by(migrated.c.id)
        ).mappings().all()

    assert rows[0]["media_source"] == "themoviedb"
    assert rows[0]["media_id"] == "123"
    assert rows[1]["media_source"] == "douban"
    assert rows[1]["media_id"] == "456"
    assert rows[2]["media_source"] is None
    assert rows[2]["media_id"] is None


def test_failed_transfer_history_preserves_explicit_media_source() -> None:
    """
    识别失败记录也应保存文件名中显式指定的数据源ID。
    """
    repository = _history_repository("/downloads/Frieren.mkv")
    meta = MetaBase("Frieren")
    meta.cn_name = "Frieren"
    meta.media_source = "anilist"
    meta.media_id = "154587"

    add_transfer_fail(
        fileitem=FileItem(
            storage="local",
            path="/downloads/Frieren.mkv",
            type="file",
        ),
        mode="copy",
        meta=meta,
        transfer_history_oper=repository,
    )

    history = repository.replace.call_args.args[0]
    assert str(history.media_source) == "anilist"
    assert history.media_id == "154587"
