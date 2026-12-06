"""
整理失败 AI 队列用例与 SQLAlchemy 适配器的入队、认领、租约与幂等回写合同。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from app.application.history import TransferHistorySnapshot
from app.application.transfer import aiqueue as aiqueue_module
from app.application.transfer.aiqueue import (
    STATUS_CLAIMED,
    STATUS_DECLINED,
    STATUS_MANUAL_REVIEW,
    STATUS_PENDING,
    STATUS_RESOLVED,
    WEBHOOK_DELIVERY_TOPIC,
    WEBHOOK_EVENT_AI_QUEUE_ENQUEUED,
    WEBHOOK_EVENT_AI_QUEUE_MANUAL_REVIEW,
    TransferAiQueueConflictError,
    TransferAiQueueNotFoundError,
    TransferAiQueueReplan,
    TransferAiQueueService,
    transfer_failed_webhook_data,
)
from app.db.adapters.transfer.aiqueue import TransactionalTransferAiQueueRepository
from app.db.models.outbox import OutboxMessage
from app.db.models.transferaiqueue import TransferAiQueue
from app.db.session import SessionFactory

# 远离其它用例的历史主键段，便于结束后精确清理。
_HISTORY_BASE = 9_400_000


class _HistoryRepository:
    """
    只提供 ``get`` 的整理历史替身。
    """

    def __init__(self, *histories: TransferHistorySnapshot) -> None:
        """
        保存按主键索引的历史快照。
        """
        self._items = {history.id: history for history in histories}

    def get(self, history_id: int):
        """
        按主键返回历史快照。
        """
        return self._items.get(history_id)


class _ExecutionRepository:
    """
    旧历史没有持久任务，用例不会读取执行仓储；被读取说明资格判断走错了分支。
    """

    def get_snapshot(self, *, task_id: str):
        """
        拒绝任何读取。
        """
        raise AssertionError(f"unexpected snapshot read: {task_id}")


@pytest.fixture
def queue_rows():
    """
    记录用例使用的历史主键，结束后删除对应队列行与 webhook Outbox 行。
    """
    used: list[int] = []
    yield used
    with SessionFactory() as session:
        session.execute(delete(TransferAiQueue).where(TransferAiQueue.history_id.in_(used)))
        session.execute(delete(OutboxMessage).where(OutboxMessage.topic == WEBHOOK_DELIVERY_TOPIC))
        session.commit()


def _history(history_id: int, *, status: bool = False, **fields) -> TransferHistorySnapshot:
    """
    构造失败整理历史快照。
    """
    return TransferHistorySnapshot(
        id=history_id,
        status=status,
        title="Queue Show",
        errmsg="未识别到媒体信息",
        failure_stage="recognition",
        retry_count=0,
        **fields,
    )


def _service(
    used: list[int], *histories: TransferHistorySnapshot, webhook: bool = False, max_attempts: int = 3,
) -> TransferAiQueueService:
    """
    用真实队列适配器与历史替身组装用例。
    """
    used.extend(history.id for history in histories)
    return TransferAiQueueService(
        repository=TransactionalTransferAiQueueRepository(SessionFactory),
        history_repository=_HistoryRepository(*histories),
        execution_repository=_ExecutionRepository(),
        webhook_enabled=lambda: webhook,
        max_attempts=lambda: max_attempts,
    )


def _webhook_events() -> list[str]:
    """
    读取已暂存的 webhook 事件名。
    """
    with SessionFactory() as session:
        rows = session.scalars(
            select(OutboxMessage).where(OutboxMessage.topic == WEBHOOK_DELIVERY_TOPIC).order_by(OutboxMessage.id)
        ).all()
        return [row.payload["event"] for row in rows]


def test_enqueue_rejects_missing_or_successful_history(queue_rows) -> None:
    """
    不存在或已成功的历史不能入队。
    """
    service = _service(queue_rows, _history(_HISTORY_BASE + 1, status=True))

    missing = service.enqueue(_HISTORY_BASE + 99)
    succeeded = service.enqueue(_HISTORY_BASE + 1)

    assert (missing.queued, missing.item) == (False, None)
    assert "不存在" in missing.message
    assert (succeeded.queued, succeeded.item) == (False, None)
    assert "无需处理" in succeeded.message


def test_enqueue_is_idempotent_and_stages_one_webhook(queue_rows) -> None:
    """
    重复入队复用同一条目；配置了 webhook 时只在首次激活暂存一条 enqueued 事件。
    """
    history_id = _HISTORY_BASE + 2
    service = _service(queue_rows, _history(history_id), webhook=True)

    first = service.enqueue(history_id, origin="manual")
    second = service.enqueue(history_id)

    assert first.queued and first.created
    assert first.message == f"整理记录 #{history_id} 已进入 AI 队列"
    assert second.queued and not second.created
    assert second.item.id == first.item.id
    assert first.item.origin == "manual"
    assert _webhook_events() == [WEBHOOK_EVENT_AI_QUEUE_ENQUEUED]


def test_enqueue_without_webhook_stages_nothing(queue_rows) -> None:
    """
    未配置 webhook 时不写 Outbox。
    """
    history_id = _HISTORY_BASE + 3
    service = _service(queue_rows, _history(history_id))

    assert service.enqueue(history_id).queued
    assert _webhook_events() == []


def test_list_describes_history_context_and_budget(queue_rows) -> None:
    """
    列表附带失败历史上下文、处理上限与剩余重试预算，并支持排他游标。
    """
    first_id, second_id = _HISTORY_BASE + 4, _HISTORY_BASE + 5
    service = _service(queue_rows, _history(first_id), _history(second_id))
    first = service.enqueue(first_id).item
    service.enqueue(second_id)

    listed = [item for item in service.list_items(limit=100) if item["history_id"] in {first_id, second_id}]
    after_first = service.list_items(since=first.id, limit=100)

    assert [item["history_id"] for item in listed] == [first_id, second_id]
    assert listed[0]["history"]["errmsg"] == "未识别到媒体信息"
    assert listed[0]["max_attempts"] == 3
    assert listed[0]["remaining_retry_budget"] >= 0
    assert "claim_token" not in listed[0]
    assert first_id not in {item["history_id"] for item in after_first}
    assert second_id in {item["history_id"] for item in after_first}


def test_claim_issues_lease_and_rejects_second_claimer(queue_rows) -> None:
    """
    认领返回租约令牌；租约有效期内他人认领被拒绝。
    """
    history_id = _HISTORY_BASE + 6
    service = _service(queue_rows, _history(history_id))
    service.enqueue(history_id)

    claimed = service.claim(history_id, owner="agent-a", lease_seconds=5)

    assert claimed["status"] == STATUS_CLAIMED
    assert claimed["claim_owner"] == "agent-a"
    assert claimed["claim_token"]
    # 租约秒数被限制在下限 60 秒以上。
    expires = datetime.fromisoformat(claimed["claim_expires_at"])
    assert expires - datetime.now(timezone.utc) > timedelta(seconds=50)
    with pytest.raises(TransferAiQueueConflictError, match="已被认领"):
        service.claim(history_id, owner="agent-b")
    with pytest.raises(TransferAiQueueNotFoundError):
        service.claim(_HISTORY_BASE + 98)


def test_expired_lease_counts_attempt_and_escalates_to_manual_review(queue_rows) -> None:
    """
    租约过期后重新认领计一次处理次数；达到上限时转人工复核并推送 webhook。
    """
    history_id = _HISTORY_BASE + 7
    service = _service(queue_rows, _history(history_id), webhook=True, max_attempts=2)
    service.enqueue(history_id)

    def _expire() -> None:
        with SessionFactory() as session:
            row = session.scalars(select(TransferAiQueue).where(TransferAiQueue.history_id == history_id)).one()
            row.claim_expires_at = "2000-01-01T00:00:00.000000+00:00"
            session.commit()

    service.claim(history_id)
    _expire()
    reclaimed = service.claim(history_id)
    assert reclaimed["attempts"] == 1
    assert reclaimed["last_action"] == "expired"

    _expire()
    with pytest.raises(TransferAiQueueConflictError, match="人工复核"):
        service.claim(history_id)

    item = service.repository.get_by_history(history_id)
    assert item.status == STATUS_MANUAL_REVIEW
    assert item.attempts == 2
    assert _webhook_events() == [WEBHOOK_EVENT_AI_QUEUE_ENQUEUED, WEBHOOK_EVENT_AI_QUEUE_MANUAL_REVIEW]


def test_resolve_requires_valid_token_and_replays_idempotently(queue_rows) -> None:
    """
    回写校验租约令牌；同一幂等键重复提交原样返回首次结果。
    """
    history_id = _HISTORY_BASE + 8
    service = _service(queue_rows, _history(history_id))
    service.enqueue(history_id)
    token = service.claim(history_id)["claim_token"]

    with pytest.raises(TransferAiQueueConflictError, match="租约令牌无效"):
        service.resolve(history_id, claim_token="wrong", idempotency_key="k1", action="skip")
    first = service.resolve(history_id, claim_token=token, idempotency_key="k1", action="skip", note="不是影视文件")
    replayed = service.resolve(history_id, claim_token=token, idempotency_key="k1", action="skip")

    assert first["item"]["status"] == STATUS_DECLINED
    assert first["accepted"] is True
    assert first["message"] == "不是影视文件"
    assert replayed == {**first, "replayed": True}
    with pytest.raises(TransferAiQueueConflictError, match="未处于认领状态"):
        service.resolve(history_id, claim_token=token, idempotency_key="k2", action="skip")


def test_resolve_rejects_unknown_action_and_incomplete_replan(queue_rows) -> None:
    """
    未知动作与缺少修正参数的 replan 被拒绝，旧历史不能自动重新规划。
    """
    history_id = _HISTORY_BASE + 9
    service = _service(queue_rows, _history(history_id))
    service.enqueue(history_id)
    token = service.claim(history_id)["claim_token"]

    with pytest.raises(TransferAiQueueConflictError, match="不支持的处理动作"):
        service.resolve(history_id, claim_token=token, idempotency_key="k", action="delete")
    with pytest.raises(TransferAiQueueConflictError, match="replan 动作需要提供"):
        service.resolve(history_id, claim_token=token, idempotency_key="k", action="replan")
    replan = TransferAiQueueReplan(settlement_revision=1, media_source="themoviedb", media_id="1", media_type="电影")
    with pytest.raises(TransferAiQueueConflictError, match="旧整理历史没有持久任务"):
        service.resolve(history_id, claim_token=token, idempotency_key="k", action="replan", replan=replan)


def test_manual_action_moves_to_review_and_manual_enqueue_reactivates(queue_rows) -> None:
    """
    manual 转人工复核；自动入队不会重新激活人工复核，用户手动加入会重置处理次数。
    """
    history_id = _HISTORY_BASE + 10
    service = _service(queue_rows, _history(history_id), webhook=True)
    service.enqueue(history_id)
    token = service.claim(history_id)["claim_token"]

    result = service.resolve(history_id, claim_token=token, idempotency_key="m", action="manual")
    auto = service.enqueue(history_id)
    manual = service.enqueue(history_id, origin="manual")

    assert result["item"]["status"] == STATUS_MANUAL_REVIEW
    assert not auto.queued and auto.message.endswith("已转人工复核")
    assert manual.queued and manual.created
    assert manual.item.status == STATUS_PENDING
    assert manual.item.attempts == 0
    assert _webhook_events() == [
        WEBHOOK_EVENT_AI_QUEUE_ENQUEUED,
        WEBHOOK_EVENT_AI_QUEUE_MANUAL_REVIEW,
        WEBHOOK_EVENT_AI_QUEUE_ENQUEUED,
    ]


class _ReplanCommand:
    """
    记录重新规划请求并按预设结果返回的持久任务命令替身。
    """

    calls: list[dict] = []
    accepted = True

    def __init__(self, repository) -> None:
        """
        忽略执行仓储。
        """
        del repository

    def grant_manual_identity_authorization(self, **kwargs) -> bool:
        """
        记录授权登记。
        """
        type(self).calls.append({"grant": kwargs})
        return True

    def request_replan(self, **kwargs):
        """
        记录重新规划参数并返回预设结果。
        """
        type(self).calls.append({"replan": kwargs})
        return SimpleNamespace(accepted=type(self).accepted, message="已提交" if type(self).accepted else "版本冲突")


class _FailedTaskRepository:
    """
    返回与历史匹配的失败任务快照，允许 AI 接管。
    """

    def __init__(self, history_id: int) -> None:
        """
        保存历史主键。
        """
        self._history_id = history_id

    def get_snapshot(self, *, task_id: str):
        """
        返回失败终态快照。
        """
        from app.application.transfer.execution import TransferExecutionState

        return SimpleNamespace(terminal_history_id=self._history_id, state=TransferExecutionState.FAILED)


@pytest.mark.parametrize("accepted", [True, False])
def test_replan_reuses_durable_task_command(queue_rows, monkeypatch, accepted) -> None:
    """
    replan 复用持久任务的身份授权与重新规划；被拒绝时计一次处理次数并回到待处理。
    """
    history_id = _HISTORY_BASE + 11 + int(accepted)
    monkeypatch.setattr(aiqueue_module, "TransferExecutionCommand", _ReplanCommand)
    monkeypatch.setattr(_ReplanCommand, "calls", [])
    monkeypatch.setattr(_ReplanCommand, "accepted", accepted)
    service = _service(
        queue_rows, _history(history_id, transfer_task_id="task-q", transfer_settlement_revision=4),
    )
    service.execution_repository = _FailedTaskRepository(history_id)
    service.enqueue(history_id)
    token = service.claim(history_id)["claim_token"]

    with pytest.raises(TransferAiQueueConflictError, match="结算版本已变化"):
        service.resolve(
            history_id, claim_token=token, idempotency_key="stale", action="replan",
            replan=TransferAiQueueReplan(3, "themoviedb", "100", "电视剧", season=1),
        )
    result = service.resolve(
        history_id, claim_token=token, idempotency_key="r", action="replan",
        replan=TransferAiQueueReplan(4, "themoviedb", "100", "电视剧", season=1, episode=2),
    )

    assert _ReplanCommand.calls[0] == {
        "grant": {"history_id": history_id, "task_id": "task-q", "settlement_revision": 4},
    }
    replan_call = _ReplanCommand.calls[1]["replan"]
    assert replan_call["requested_by"] == "transfer_ai_queue"
    assert (replan_call["media_id"], replan_call["season"], replan_call["episode"]) == ("100", 1, 2)
    assert result["accepted"] is accepted
    if accepted:
        assert result["item"]["status"] == STATUS_RESOLVED
        assert result["item"]["attempts"] == 0
    else:
        assert result["item"]["status"] == STATUS_PENDING
        assert result["item"]["attempts"] == 1
        assert "重新规划被拒绝" in result["message"]


def test_transfer_failed_webhook_data_keeps_locator_fields_only() -> None:
    """
    整理失败事件只保留定位与原因字段，不透传完整快照。
    """
    data = transfer_failed_webhook_data({
        "transfer_history_id": 5,
        "download_hash": "abc",
        "downloader": "qb",
        "fileitem": {"storage": "local", "path": "/d/a.mkv", "name": "a.mkv", "size": 1, "extra": "x"},
        "meta": {"name": "A", "season_episode": "S01E01"},
        "mediainfo": {"title": "A", "year": "2026", "type": "电视剧", "tmdb_id": 9, "overview": "long"},
        "transferinfo": {"message": "未识别", "failure_stage": "recognition", "file_list": ["x"]},
        "cookie": "secret-value",
    })

    assert data == {
        "history_id": 5,
        "download_hash": "abc",
        "downloader": "qb",
        "file": {"storage": "local", "path": "/d/a.mkv", "name": "a.mkv", "size": 1},
        "media": {
            "title": "A", "year": "2026", "type": "电视剧", "tmdb_id": 9, "douban_id": None,
            "season_episode": "S01E01",
        },
        "error": "未识别",
        "failure_stage": "recognition",
    }
