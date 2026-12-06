"""
统一数据维护对追加型历史表的安全清理测试。
"""

from datetime import datetime

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.application.maintenance import CleanupPolicy, DataCleanupService
from app.db.base import Base
from app.db.maintenance import DatabaseCleanupRepository
from app.db.models.subscriptionsearch import SubscriptionSearchBatch, SubscriptionSearchTask
from app.db.models.transferaiqueue import TransferAiQueue
from app.db.models.transferhistory import TransferHistory


def _cleanup_policy() -> CleanupPolicy:
    """
    只启用本组新增历史表的 30 天保留期。
    """
    return CleanupPolicy(
        enabled=True,
        message_days=0,
        download_history_days=0,
        site_userdata_days=0,
        transfer_history_days=0,
        download_failure_days=0,
        subscribe_history_days=30,
        outbox_completed_days=0,
        outbox_dead_days=0,
    )


def test_growth_table_cleanup_prunes_terminal_subscription_search_records() -> None:
    """
    清理过期且已终态的订阅搜索任务与批次，同时保留活跃任务、未完成批次及保留期内的历史。
    """
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    old_utc = "2026-06-01T12:00:00+00:00"
    recent_utc = "2026-08-20T12:00:00+00:00"

    with factory() as session:
        session.add_all([
            SubscriptionSearchBatch(
                batch_id="batch-expired-done",
                source="new",
                state="completed",
                created_at=old_utc,
                updated_at=old_utc,
            ),
            SubscriptionSearchBatch(
                batch_id="batch-active-child",
                source="manual",
                state="completed",
                created_at=old_utc,
                updated_at=old_utc,
            ),
            SubscriptionSearchBatch(
                batch_id="batch-running",
                source="new",
                state="running",
                created_at=old_utc,
                updated_at=old_utc,
            ),
            SubscriptionSearchBatch(
                batch_id="batch-recent",
                source="new",
                state="completed",
                created_at=recent_utc,
                updated_at=recent_utc,
            ),
            SubscriptionSearchTask(
                task_id="task-expired-done",
                batch_id="batch-expired-done",
                subscription_id=1,
                source="new",
                position=1,
                state="completed",
                phase="completed",
                created_at=old_utc,
                updated_at=old_utc,
            ),
            SubscriptionSearchTask(
                task_id="task-still-queued",
                batch_id="batch-active-child",
                subscription_id=2,
                source="manual",
                position=1,
                state="queued",
                phase="queued",
                created_at=old_utc,
                updated_at=old_utc,
            ),
            SubscriptionSearchTask(
                task_id="task-recent",
                batch_id="batch-recent",
                subscription_id=3,
                source="new",
                position=1,
                state="failed",
                phase="failed",
                created_at=recent_utc,
                updated_at=recent_utc,
            ),
        ])
        session.commit()

    policy = CleanupPolicy(
        enabled=True,
        message_days=0,
        download_history_days=0,
        site_userdata_days=0,
        transfer_history_days=0,
        download_failure_days=0,
        subscribe_history_days=0,
        outbox_completed_days=30,
        outbox_dead_days=0,
    )
    report = DataCleanupService(
        repository=DatabaseCleanupRepository(session_factory=factory),
        policy_reader=lambda: policy,
        clock=lambda: datetime(2026, 8, 26, 12, 0, 0),
    ).execute(batch_size=2)

    assert report["tables"]["subscriptionsearchtask"]["deleted"] == 1
    assert report["tables"]["subscriptionsearchbatch"]["deleted"] == 1
    with factory() as session:
        assert set(session.execute(select(SubscriptionSearchTask.task_id)).scalars()) == {
            "task-still-queued",
            "task-recent",
        }
        assert set(session.execute(select(SubscriptionSearchBatch.batch_id)).scalars()) == {
            "batch-active-child",
            "batch-running",
            "batch-recent",
        }


def test_transfer_ai_queue_cleanup_follows_parent_history() -> None:
    """
    父整理历史被删除后，AI 队列条目随整理历史保留期回收；仍有父历史的条目保留。
    """
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    stamp = "2026-08-20T12:00:00.000000+00:00"

    with factory() as session:
        session.add(TransferHistory(id=1, src="/in/a.mkv", status=False, date="2026-08-20 12:00:00"))
        session.add_all([
            TransferAiQueue(history_id=1, status="pending", created_at=stamp, updated_at=stamp),
            TransferAiQueue(history_id=2, status="claimed", created_at=stamp, updated_at=stamp),
            TransferAiQueue(history_id=3, status="resolved", created_at=stamp, updated_at=stamp),
        ])
        session.commit()

    policy = CleanupPolicy(
        enabled=True, message_days=0, download_history_days=0, site_userdata_days=0,
        transfer_history_days=30, download_failure_days=0, subscribe_history_days=0,
        outbox_completed_days=0, outbox_dead_days=0,
    )
    service = DataCleanupService(
        repository=DatabaseCleanupRepository(session_factory=factory),
        policy_reader=lambda: policy,
        clock=lambda: datetime(2026, 8, 21, 12, 0, 0),
    )

    report = service.execute(batch_size=1)

    assert report["tables"]["transferaiqueue"]["deleted"] == 2
    with factory() as session:
        assert session.execute(select(TransferAiQueue.history_id)).scalars().all() == [1]


def test_transfer_ai_queue_cleanup_is_disabled_with_transfer_history_retention() -> None:
    """
    整理历史保留期为 0 时不清理 AI 队列孤立条目。
    """
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    stamp = "2026-08-20T12:00:00.000000+00:00"
    with factory() as session:
        session.add(TransferAiQueue(history_id=9, status="pending", created_at=stamp, updated_at=stamp))
        session.commit()

    service = DataCleanupService(
        repository=DatabaseCleanupRepository(session_factory=factory),
        policy_reader=_cleanup_policy,
        clock=lambda: datetime(2026, 8, 21, 12, 0, 0),
    )

    service.execute(batch_size=10)

    with factory() as session:
        assert session.execute(select(TransferAiQueue.history_id)).scalars().all() == [9]
