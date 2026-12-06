"""
整理失败 AI 队列 HTTP 端点：状态筛选、租约冲突映射、回写幂等与请求校验。
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.api.dependencies.auth import get_current_active_manage_user
from app.api.dependencies.history import get_transfer_ai_queue_service
from app.api.endpoints import transfer as transfer_endpoint
from app.application.history import TransferHistorySnapshot
from app.application.transfer.aiqueue import TransferAiQueueService
from app.db.adapters.transfer.aiqueue import TransactionalTransferAiQueueRepository
from app.db.models.transferaiqueue import TransferAiQueue
from app.db.session import SessionFactory

_HISTORY_ID = 9_480_001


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
    旧历史没有持久任务，端点用例不应读取执行仓储。
    """

    def get_snapshot(self, *, task_id: str):
        """
        拒绝任何读取。
        """
        raise AssertionError(f"unexpected snapshot read: {task_id}")


@pytest.fixture
def client():
    """
    组装只挂载整理路由的应用，注入真实队列适配器与管理员身份。
    """
    history = TransferHistorySnapshot(
        id=_HISTORY_ID, status=False, title="Endpoint Show", errmsg="未识别到媒体信息",
        failure_stage="recognition", retry_count=0,
    )
    service = TransferAiQueueService(
        repository=TransactionalTransferAiQueueRepository(SessionFactory),
        history_repository=_HistoryRepository(history),
        execution_repository=_ExecutionRepository(),
        webhook_enabled=lambda: False,
        max_attempts=lambda: 3,
    )
    assert service.enqueue(_HISTORY_ID, origin="manual").queued is True
    app = FastAPI()
    app.include_router(transfer_endpoint.router, prefix="/api/v1/transfer")
    app.dependency_overrides[get_current_active_manage_user] = lambda: object()
    app.dependency_overrides[get_transfer_ai_queue_service] = lambda: service
    with TestClient(app) as test_client:
        yield test_client
    with SessionFactory() as session:
        session.execute(delete(TransferAiQueue).where(TransferAiQueue.history_id == _HISTORY_ID))
        session.commit()


def _own_items(response) -> list[dict]:
    """
    只保留本用例的条目，避免共享测试库中其它条目干扰断言。
    """
    return [item for item in response.json()["data"] if item["history_id"] == _HISTORY_ID]


def test_list_filters_by_status_and_rejects_unknown_status(client) -> None:
    """
    默认列出 pending；未知状态返回失败信封；all 表示全部状态。
    """
    pending = client.get("/api/v1/transfer/ai-queue", params={"limit": 100})
    assert pending.status_code == 200
    (item,) = _own_items(pending)
    assert item["status"] == "pending" and item["origin"] == "manual"
    assert item["history"]["title"] == "Endpoint Show"
    assert item["claim_token"] is None

    unknown = client.get("/api/v1/transfer/ai-queue", params={"status": "pending,bogus"})
    assert unknown.json()["success"] is False
    assert "bogus" in unknown.json()["message"]

    assert len(_own_items(client.get("/api/v1/transfer/ai-queue", params={"status": "all", "limit": 100}))) == 1
    assert _own_items(client.get("/api/v1/transfer/ai-queue", params={"status": "resolved", "limit": 100})) == []
    assert client.get("/api/v1/transfer/ai-queue", params={"limit": 101}).status_code == 422


def test_claim_conflicts_map_to_http_status_and_resolve_is_idempotent(client) -> None:
    """
    认领返回租约令牌；重复认领 409、未知历史 404；错误令牌 409；同一幂等键重放首次结果。
    """
    claimed = client.post(f"/api/v1/transfer/ai-queue/{_HISTORY_ID}/claim", json={"owner": "agent-a", "lease_seconds": 120})
    assert claimed.status_code == 200
    token = claimed.json()["data"]["claim_token"]
    assert token and claimed.json()["data"]["status"] == "claimed"
    assert claimed.json()["data"]["claim_owner"] == "agent-a"

    assert client.post(f"/api/v1/transfer/ai-queue/{_HISTORY_ID}/claim").status_code == 409
    assert client.post(f"/api/v1/transfer/ai-queue/{_HISTORY_ID + 999}/claim").status_code == 404
    assert client.post(f"/api/v1/transfer/ai-queue/{_HISTORY_ID}/claim", json={"lease_seconds": 30}).status_code == 422

    body = {"claim_token": "wrong-token", "idempotency_key": "endpoint-skip-1", "action": "skip", "note": "不是媒体"}
    assert client.post(f"/api/v1/transfer/ai-queue/{_HISTORY_ID}/resolve", json=body).status_code == 409

    body["claim_token"] = token
    first = client.post(f"/api/v1/transfer/ai-queue/{_HISTORY_ID}/resolve", json=body)
    assert first.status_code == 200
    assert first.json()["success"] is True
    assert first.json()["data"]["replayed"] is False
    assert first.json()["data"]["item"]["status"] == "declined"

    replay = client.post(f"/api/v1/transfer/ai-queue/{_HISTORY_ID}/resolve", json=body)
    assert replay.status_code == 200
    assert replay.json()["data"]["replayed"] is True
    assert replay.json()["data"]["item"] == first.json()["data"]["item"]


def test_resolve_replan_requires_full_identity(client) -> None:
    """
    replan 缺少结算版本或媒体身份时在请求校验阶段拒绝；未知字段同样拒绝。
    """
    path = f"/api/v1/transfer/ai-queue/{_HISTORY_ID}/resolve"
    base = {"claim_token": "t", "idempotency_key": "endpoint-replan-1", "action": "replan"}
    assert client.post(path, json={**base, "media_source": "themoviedb", "media_id": "1", "media_type": "tv"}).status_code == 422
    assert client.post(path, json={"claim_token": "t", "idempotency_key": "short", "action": "skip"}).status_code == 422
    assert client.post(path, json={**base, "action": "skip", "unexpected": 1}).status_code == 422
