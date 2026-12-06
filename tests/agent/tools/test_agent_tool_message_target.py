"""
Agent 工具回调消息回复目标（original_chat_id 回填）的测试。
"""

import asyncio
from unittest.mock import AsyncMock, patch

from app.agent.tools.impl.send_message import SendMessageTool


def test_background_tool_clears_original_chat_id():
    """
    无渠道上下文的后台任务应清空渠道定位信息交由消息链广播。
    """
    tool = SendMessageTool(session_id="session-1", user_id="ou_xxx")
    tool.set_agent_context(agent_context={"original_chat_id": "oc_group_123"})

    with patch(
        "app.agent.tools.base.ToolChain.async_post_message",
        new=AsyncMock(),
    ) as async_post_message:
        asyncio.run(tool.send_tool_message("后台任务执行完成"))

    notification = async_post_message.await_args.args[0]
    assert notification.original_chat_id is None
    assert notification.channel is None
    assert notification.userid is None
