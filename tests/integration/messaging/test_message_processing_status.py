"""
验证消息处理中状态的记录与完成清理。
"""

from unittest.mock import patch

from app.agent.session import _finish_processing_status
from app.schemas.notification import ChannelCapability, ChannelCapabilityManager
from app.schemas.types import NotificationChannel


def test_processing_status_capability_only_enabled_for_supported_channels() -> None:
    """
    只有支持处理状态反馈的消息渠道才声明对应能力。
    """
    supported = {NotificationChannel.Telegram}

    for channel in NotificationChannel:
        assert ChannelCapabilityManager.supports_capability(
            channel, ChannelCapability.PROCESSING_STATUS
        ) is (channel in supported)


def test_agent_finish_processing_status_uses_module_interface() -> None:
    """
    Agent 结束处理时通过统一模块接口清理渠道状态，并传递备用用户标识。
    """
    status = {
        "channel": NotificationChannel.Telegram.value,
        "source": "telegram-main",
        "userid": "10001",
        "message_id": None,
        "chat_id": "-100",
        "metadata": {"kind": "typing"},
    }

    with patch("app.agent.session.AgentChain") as chain_cls:
        _finish_processing_status(status, user_id="fallback")

    chain_cls.return_value.finish_message_processing_status.assert_called_once_with(
        status=status,
        userid="fallback",
    )
