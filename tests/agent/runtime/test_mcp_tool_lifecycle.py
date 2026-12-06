"""
MCP 工具阻塞线程池的 lifespan 合同：关闭有限等待，未收敛时保留 owner，收敛后才能重新开放。
"""

import asyncio
import threading

import pytest

from app.startup.initializers import agent as mcp_tools


@pytest.mark.anyio
async def test_stop_retains_running_blocking_tool_until_retry(monkeypatch) -> None:
    """
    阻塞工具超过预算时 stop 返回 False 并拒绝新调用，真实结束后重试才收敛并可重新开放。
    """
    from app.agent.tools.base import (
        MoviePilotTool,
        _blocking_futures,
        _blocking_retiring_executors,
        close_blocking_executors,
        reopen_blocking_executors,
    )

    started = threading.Event()
    release = threading.Event()
    assert reopen_blocking_executors() is True

    def _blocking_call() -> str:
        started.set()
        release.wait(timeout=5)
        return "done"

    async def _wait_until_started() -> None:
        """
        等待阻塞工具线程启动，避免把永久等待任务留在默认线程池。
        """
        while not started.is_set():
            await asyncio.sleep(0)

    worker = asyncio.create_task(MoviePilotTool.run_blocking("web", _blocking_call))
    await asyncio.wait_for(_wait_until_started(), timeout=1)
    monkeypatch.setattr(mcp_tools, "MCP_TOOL_BLOCKING_SHUTDOWN_TIMEOUT_SECONDS", 0.01)
    try:
        assert await asyncio.wait_for(mcp_tools.stop_mcp_tools(), timeout=0.5) is False
        assert worker.done() is False
        assert _blocking_futures
        assert reopen_blocking_executors() is False

        with pytest.raises(RuntimeError, match="正在关闭"):
            await MoviePilotTool.run_blocking("web", lambda: "late")

        release.set()
        assert await asyncio.wait_for(worker, timeout=1) == "done"
        assert await asyncio.wait_for(mcp_tools.stop_mcp_tools(), timeout=0.5) is True
        assert not _blocking_futures
        assert not _blocking_retiring_executors
    finally:
        release.set()
        if not worker.done():
            await asyncio.wait_for(worker, timeout=1)
        await close_blocking_executors(timeout_seconds=1, cancel_futures=True)
        assert reopen_blocking_executors() is True
