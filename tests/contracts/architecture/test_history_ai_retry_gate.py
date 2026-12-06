"""
验证整理历史入口不会绕过 durable 整理任务的唯一重试权。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.api.endpoints import history as history_endpoint
from app.application.transfer.execution import (
    TransferFailureDiscardResult,
)
from app.schemas.history import TransferHistory


class _HistoryQuery:
    """
    按测试输入返回脱离数据库的整理历史 DTO。
    """

    def __init__(self, histories: list[TransferHistory]) -> None:
        """
        保存按 ID 可查的测试历史。
        """
        self._histories = {history.id: history for history in histories}

    async def get_transfer(self, history_id: int) -> TransferHistory | None:
        """
        返回单条测试历史。
        """
        return self._histories.get(history_id)

    async def get_transfers(
        self,
        history_ids: list[int],
    ) -> tuple[list[TransferHistory], list[int]]:
        """
        按输入顺序返回存在和缺失的测试历史。
        """
        records = [self._histories[item] for item in history_ids if item in self._histories]
        missing = [item for item in history_ids if item not in self._histories]
        return records, missing


def test_transfer_history_task_id_is_internal_projection_only() -> None:
    """
    durable 任务标识可供宿主读取，但不得扩展公开历史响应。
    """
    history = TransferHistory(id=7, transfer_task_id="task-7", transfer_settlement_revision=1)

    assert history.transfer_task_id == "task-7"
    assert "transfer_task_id" not in history.model_dump()
    assert "transfer_settlement_revision" not in history.model_dump()


def _execution_port(*states):
    """
    提供只读任务快照，并监视任何意外的重试或删除写入。

    :param states: 按历史标识、任务状态组成的测试序列
    :return: 返回隔离快照的仓储替身
    """
    snapshots = {
        f"task-{history_id}": SimpleNamespace(state=state, terminal_history_id=history_id)
        for history_id, state in states
    }
    repository = Mock()
    repository.get_snapshot.side_effect = lambda *, task_id: snapshots.get(task_id)
    return repository


@pytest.mark.parametrize("discarded", [True, False])
def test_discard_corrupt_history_returns_typed_result(discarded):
    """
    清理端点保留历史 ID，并透传持久层的清理成功或拒绝结果。
    """
    repository = Mock()
    repository.discard_corrupt_by_history.return_value = TransferFailureDiscardResult(
        discarded=discarded, state=None, message="清理结果",
    )
    response = history_endpoint.discard_corrupt_transfer_history(
        history_id=7,
        history=TransferHistory(id=7, transfer_task_id="task-7"),
        execution_repository=repository,
        _=None,
    )
    assert response.success is discarded
    assert response.message == "清理结果"
    assert response.data.model_dump() == {"history_id": 7}
    repository.discard_corrupt_by_history.assert_called_once_with(task_id="task-7", history_id=7)


@pytest.mark.parametrize("exists", [True, False])
def test_discard_corrupt_history_without_task_is_idempotent(exists):
    """
    已清理历史返回同一结构，缺失历史返回失败且均不调用持久层清理。
    """
    repository = Mock()
    response = history_endpoint.discard_corrupt_transfer_history(
        history_id=7,
        history=TransferHistory(id=7) if exists else None,
        execution_repository=repository,
        _=None,
    )
    assert response.success is exists
    if exists:
        assert response.data.model_dump() == {"history_id": 7}
        assert response.message == "整理任务已清理"
    else:
        assert response.data is None
        assert response.message == "整理记录不存在"
    repository.discard_corrupt_by_history.assert_not_called()


def test_discard_corrupt_history_dependency_loads_dto():
    """
    同步清理前通过异步依赖读取历史，避免在事件循环运行同步写事务。
    """
    result = asyncio.run(history_endpoint._get_discard_transfer_history(
        history_id=7, query=_HistoryQuery([TransferHistory(id=7)]),
    ))
    assert result.id == 7


@pytest.mark.parametrize("success", [True, False])
def test_resolve_transfer_cleanup_returns_command_result(success):
    """
    下载器人工清理确认端点应透传命令结果且只操作指定历史。
    """
    command = Mock()
    command.resolve_cleanup.return_value = SimpleNamespace(
        success=success,
        message="清理确认结果",
    )

    response = history_endpoint.resolve_transfer_cleanup(
        history_id=9,
        command=command,
        _=None,
    )

    assert response.success is success
    assert response.message == "清理确认结果"
    command.resolve_cleanup.assert_called_once_with(9)
