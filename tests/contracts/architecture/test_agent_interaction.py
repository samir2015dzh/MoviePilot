"""
验证消息发送工具的终止回复合同。
"""

from app.agent.tools.impl.send_message import SendMessageTool


def test_send_message_tool_returns_direct_after_sending_message() -> None:
    """
    发送消息工具发出用户可见消息后应结束当前 Agent 轮次。
    """
    tool = SendMessageTool(session_id="session-1", user_id="10001")

    assert tool.return_direct
    assert "本工具直接完成用户回复" in tool.description
