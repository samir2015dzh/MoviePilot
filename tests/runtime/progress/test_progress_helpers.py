"""
同步与异步进度帮助类的快照与更新契约。
"""

import asyncio
from unittest.mock import AsyncMock, Mock

from app.runtime.progress import AsyncProgressHelper, ProgressHelper


def test_progress_helper_lifecycle_returns_isolated_snapshot() -> None:
    """
    同步进度应支持更新、结束和附加数据，返回副本不影响缓存，并安全处理空快照。
    """
    missing = ProgressHelper("test-progress-missing")
    missing._progress.get = Mock(return_value=None)
    missing.start()
    missing.end()
    missing.update()
    assert missing.get() is None

    helper = ProgressHelper("test-progress-sync")
    helper.start()
    helper.update(
        value=150,
        text="处理中",
        data={"error": "错误", "message": "消息"},
    )
    detail = helper.get()
    assert detail is not None
    assert detail["enable"] is True
    assert detail["value"] == 100
    assert detail["text"] == "处理中"
    assert detail["data"] == {"error": "错误", "message": "消息"}
    assert "text_i18n" not in detail

    detail["text"] = "被修改"
    detail["data"]["error"] = "被修改"
    assert helper.get()["text"] == "处理中"
    assert helper.get()["data"]["error"] == "错误"

    empty_data = ProgressHelper("test-progress-sync-end")
    empty_data.start()
    empty_data.end(data={"finished": True}, value=None)
    assert empty_data.get()["data"]["finished"] is True


def test_async_progress_helper_lifecycle_returns_isolated_snapshot() -> None:
    """
    异步进度应覆盖空快照终态、边界值更新和附加数据，返回副本不影响缓存。
    """

    async def scenario() -> None:
        """
        在独立键空间中执行异步进度的完整生命周期。
        """
        missing = AsyncProgressHelper("test-progress-async-missing")
        missing._progress.get = AsyncMock(return_value=None)
        await missing.start()
        await missing.end(data={"error": "错误"}, value=None)
        await missing.update()
        assert await missing.get() is None

        helper = AsyncProgressHelper("test-progress-async")
        await helper.start()
        await helper.update(
            value=-10,
            text="异步处理中",
            data={"error": "错误", "message": "消息"},
        )
        detail = await helper.get()
        assert detail is not None
        assert detail["enable"] is True
        assert detail["value"] == 0
        assert detail["text"] == "异步处理中"
        assert detail["data"] == {"error": "错误", "message": "消息"}
        assert "text_i18n" not in detail

        detail["data"]["message"] = "被修改"
        assert (await helper.get())["data"]["message"] == "消息"

    asyncio.run(scenario())
