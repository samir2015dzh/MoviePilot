"""
验证消息处理中状态的记录与完成清理。
"""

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
