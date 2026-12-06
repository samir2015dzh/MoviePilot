"""
验证通知渠道对缺失资源、附件类型及可选实例的兼容处理。
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.domain.context import Context, MediaInfo, TorrentInfo
from app.modules.wechat import WechatModule
from app.modules.wechat.wechat import WeChat
from app.modules.wechat.wechatbot import WeChatBot
from app.modules.wechatclawbot import WechatClawBotModule
from app.schemas.message import Message


def test_torrent_notifications_skip_missing_torrent_and_preserve_valid_items(monkeypatch):
    """
    列表中的缺失资源不阻断有效候选发送，也不会把空上下文渲染为一条种子。
    """
    client = object.__new__(WeChatBot)
    sent = Mock(return_value=True)
    monkeypatch.setattr(client, "_send_markdown", sent)
    valid = Context(torrent_info=TorrentInfo(title="Demo.2026.1080p", site_name="ExampleSite", size=1024, seeders=3))
    assert client.send_torrents_msg([Context(), valid], userid="1", title="候选") is True
    assert sent.call_count == 1
    assert "ExampleSite" in str(sent.call_args)
    assert str(sent.call_args).count("ExampleSite") == 1


@pytest.mark.parametrize(("link", "expected"), [
    (None, "下载完成"),
    ("https://mp.test/detail", "下载完成\n点击查看：https://mp.test/detail"),
])
def test_wechat_text_only_notification_does_not_render_none_title(link, expected, monkeypatch):
    """
    企业微信仅有正文的通知只发送正文，不把缺失的标题渲染为 None。
    """
    client = object.__new__(WeChat)
    client._appid = "1"
    client._send_msg_url = "https://wechat.test/send"
    sent = Mock(return_value=True)
    monkeypatch.setattr(client, "_WeChat__get_access_token", Mock(return_value=True))
    monkeypatch.setattr(client, "_WeChat__post_request", sent)
    assert client.send_msg(title=None, text="下载完成", link=link) is True
    sent.assert_called_once()
    assert sent.call_args.args[1]["text"]["content"] == expected


@pytest.mark.parametrize("reference", ["wxwork://media_id/image", "wxbot://image/image"])
@pytest.mark.parametrize("payload", ["data:image/png;base64,c2FmZQ==", b"invalid"])
def test_wechat_images_only_expose_data_url_text(reference, payload, monkeypatch):
    """
    应用与机器人图片下载结果必须是文本地址，字节结果不能作为 data URL 外泄。
    """
    module = object.__new__(WechatModule)
    client = SimpleNamespace(download_media_to_data_url=Mock(return_value=payload), download_image_to_data_url=Mock(return_value=payload))
    monkeypatch.setattr(module, "get_config", Mock(return_value=SimpleNamespace(name="source")))
    monkeypatch.setattr(module, "get_instance", Mock(return_value=client))
    assert module.download_wechat_image_to_data_url(reference, "source") == (payload if isinstance(payload, str) else None)
    assert module._commands_enabled(None) is False


@pytest.mark.parametrize("module_class", [WechatModule, WechatClawBotModule])
def test_notification_without_active_client_does_not_send(module_class, monkeypatch):
    """
    配置存在而客户端尚未激活时，列表通知停止发送，不访问可选实例属性。
    """
    module = object.__new__(module_class)
    monkeypatch.setattr(module, "get_configs", Mock(return_value={"source": SimpleNamespace(name="source")}))
    monkeypatch.setattr(module, "check_message", Mock(return_value=True))
    instance = Mock(return_value=None)
    monkeypatch.setattr(module, "get_instance", instance)
    module.post_medias_message(Message(title="媒体"), [MediaInfo(title="Demo")])
    assert instance.call_count == 1
