"""
验证渠道能力声明对外提供的按钮与消息长度上限。
"""

from app.schemas.notification import ChannelCapabilityManager
from app.schemas.types import NotificationChannel


def test_registered_channel_limits_come_from_capability_declaration() -> None:
    """
    已登记渠道按声明返回按钮行数与单条消息上限。
    """
    assert ChannelCapabilityManager.get_max_button_rows(NotificationChannel.Telegram) == 10
    assert ChannelCapabilityManager.get_max_message_length(NotificationChannel.Telegram) == 3500
    assert ChannelCapabilityManager.get_max_message_length(NotificationChannel.WechatClawBot) == 2800
    assert ChannelCapabilityManager.get_max_message_length(NotificationChannel.Web) == 0


def test_unregistered_channel_limits_fall_back_to_conservative_defaults(monkeypatch) -> None:
    """
    未登记渠道回退为 5 行按钮且不限制消息长度。
    """
    monkeypatch.delitem(ChannelCapabilityManager._capabilities, NotificationChannel.Web)

    assert ChannelCapabilityManager.get_max_button_rows(NotificationChannel.Web) == 5
    assert ChannelCapabilityManager.get_max_message_length(NotificationChannel.Web) == 0
