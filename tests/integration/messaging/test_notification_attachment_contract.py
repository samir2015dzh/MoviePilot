"""
统一附件协议的插件入口、渠道适配、来源读取和实例隔离回归。
"""

import base64
import dataclasses
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.adapters.system import attachment
from app.application.messaging.attachment import notification_parts
from app.modules.telegram.module import TelegramModule
from app.modules.telegram.telegram import Telegram
from app.modules.wechat import WechatModule
from app.modules.wechat.wechat import WeChat
from app.modules.wechat.wechatbot import WeChatBot
from app.modules.wechatclawbot import WechatClawBotModule
from app.modules.wechatclawbot.wechatclawbot import WechatClawBot
from app.schemas.message import Message, MessageResponse
from app.schemas.notification import ChannelCapability, ChannelCapabilityManager
from app.schemas.types import NotificationChannel
from app.sdk.plugin import base as plugin_base
from app.sdk.plugin.base import _PluginBase

_PNG = b"\x89PNG\r\n\x1a\nimage-bytes"
_DATA_URL = f"data:image/png;base64,{base64.b64encode(_PNG).decode()}"
_IMAGE_URL = "https://images.example/qr.png?token=temporary"
_UPLOAD_CHANNELS = [
    (NotificationChannel.Telegram, TelegramModule, Telegram),
    (NotificationChannel.Wechat, WechatModule, WeChat),
    (NotificationChannel.Wechat, WechatModule, WeChatBot),
    (NotificationChannel.WechatClawBot, WechatClawBotModule, WechatClawBot),
]


def _module(monkeypatch: pytest.MonkeyPatch, channel, module_class, client):
    """
    保留真实通知过滤和接收人规则，替换实例目录及渠道发送边界。
    """
    module = module_class()
    module._channel = channel
    conf = SimpleNamespace(name="source", config={}, type=channel.name.lower(), enabled=True)
    monkeypatch.setattr(module, "get_configs", lambda: {"source": conf})
    monkeypatch.setattr(module, "get_instance", lambda _: client)
    monkeypatch.setattr(module, "get_instances", lambda: {"source": client})
    return module


@pytest.mark.parametrize("channel,module_class,client_class", _UPLOAD_CHANNELS)
def test_same_plugin_image_payload_is_adapted_by_host(
    monkeypatch: pytest.MonkeyPatch, channel, module_class, client_class,
) -> None:
    """
    插件使用同一组参数，不判断渠道或企微模式，原图、说明及目标均由宿主转交。
    """
    client = client_class.__new__(client_class)
    send_image = Mock(return_value={"success": True})
    send_msg = Mock(return_value=True)
    monkeypatch.setattr(client, "send_image", send_image, raising=False)
    monkeypatch.setattr(client, "send_msg", send_msg, raising=False)
    module = _module(monkeypatch, channel, module_class, client)
    monkeypatch.setattr(plugin_base, "settings", SimpleNamespace(MP_DOMAIN=lambda path: f"https://mp.example/{path}"))
    plugin = SimpleNamespace(chain=Mock())
    _PluginBase.post_message(
        plugin, channel=channel, userid="member", title="扫码", text="二维码说明",
        image=_DATA_URL, native_image=True,
    )
    message = plugin.chain.post_message.call_args.args[0]

    module.post_message(message)

    sent = send_msg if client_class in {WeChat, WeChatBot, WechatClawBot} else send_image
    assert sent.call_count == 1
    payload = sent.call_args.kwargs
    assert payload["image"] == _DATA_URL
    assert payload["title"] == "扫码"
    assert payload["text"] == "二维码说明"
    assert payload["userid"] == "member"
    if sent is send_msg:
        assert payload["native_image"] is True
    else:
        assert "link" not in payload
    assert message.image == _DATA_URL
    assert message.native_image is True


@pytest.mark.parametrize("channel,module_class,client_class", _UPLOAD_CHANNELS)
def test_same_plugin_file_payload_preserves_attachment_and_caption(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, channel, module_class, client_class,
) -> None:
    """
    所有已声明文件能力的模块都转交相同附件字段，不再丢弃说明或要求插件识别模式。
    """
    path = tmp_path / "source.txt"
    path.write_text("attachment-content")
    client = client_class.__new__(client_class)
    send_file = Mock(return_value={"success": True})
    monkeypatch.setattr(client, "send_file", send_file)
    module = _module(monkeypatch, channel, module_class, client)

    module.post_message(Message(channel=channel, userid="member", title="附件", text="请下载",
                                file_path=str(path), file_name="report.txt"))

    assert send_file.call_count == 1
    payload = send_file.call_args.kwargs
    assert {key: payload[key] for key in ("file_path", "file_name", "title", "text", "userid")} == {
        "file_path": str(path), "file_name": "report.txt", "title": "附件", "text": "请下载", "userid": "member",
    }
    assert path.read_text() == "attachment-content"


def test_link_image_channel_keeps_inline_url_and_reports_unsent_file() -> None:
    """
    仅支持图片链接的渠道沿用行内图片；不支持文件时明确提示，不能泄露本地绝对路径。
    """
    message = Message(channel=NotificationChannel.Web, userid="123", title="说明", image=_IMAGE_URL,
                      native_image=True, link="https://mp.example/detail",
                      file_path="/private/secret/report.txt", file_name="附件.txt")

    image_part, file_part = notification_parts(message, NotificationChannel.Web)

    assert image_part.image == _IMAGE_URL
    assert image_part.native_image is False
    assert image_part.link is None
    assert image_part.title == "说明"
    assert file_part.file_path is None and file_part.file_name is None
    assert "附件未发送：附件.txt" in file_part.text
    assert "/private/secret" not in file_part.model_dump_json()
    assert message.file_path == "/private/secret/report.txt"


@pytest.mark.parametrize("text,title", [(None, "图片"), ("正文", None)])
def test_link_image_channel_titles_untitled_inline_image(text, title) -> None:
    """
    无标题的行内图片仅在没有正文时补默认标题，避免空消息。
    """
    part, = notification_parts(Message(image=_IMAGE_URL, native_image=True, text=text), NotificationChannel.Web)

    assert part.title == title
    assert part.image == _IMAGE_URL


@pytest.mark.parametrize("image", [_DATA_URL, "/private/secret/image.png"])
def test_link_image_channel_does_not_leak_local_or_encoded_image_source(image) -> None:
    """
    仅支持图片链接的渠道不能把本地路径或 Base64 当作通知正文、封面 URL 泄露给用户。
    """
    part, = notification_parts(Message(userid="123", text="正文", image=image, native_image=True),
                               NotificationChannel.Web)

    assert part.image is None
    assert part.native_image is False
    assert part.text == "正文\n[图片未发送：当前渠道不支持上传原图]"
    assert image not in part.model_dump_json()


def test_channel_without_image_capability_shows_remote_url_as_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    渠道没有图片能力时，远程原图退化为文字链接，不保留图片字段。
    """
    capabilities = ChannelCapabilityManager.get_capabilities(NotificationChannel.Web)
    monkeypatch.setitem(ChannelCapabilityManager._capabilities, NotificationChannel.Web, dataclasses.replace(
        capabilities, capabilities=capabilities.capabilities - {ChannelCapability.IMAGES},
    ))

    part, = notification_parts(Message(text="正文", image=_IMAGE_URL, native_image=True), NotificationChannel.Web)

    assert part.image is None
    assert part.text == f"正文\n图片：{_IMAGE_URL}"


@pytest.mark.parametrize("channel", list(NotificationChannel))
def test_combined_message_is_split_without_mutation_or_lost_routing(channel) -> None:
    """
    每个渠道均从原消息独立适配组合内容，保留用户、来源和隔离路由，只发送一次说明。
    """
    original = Message(channel=channel, source="source", userid="member", title="说明", text="正文",
                       image=_IMAGE_URL, native_image=True, file_path="/private/report.txt", file_name="report.txt")
    original.set_notification_route_scope("user")
    before = original.model_dump()

    parts = notification_parts(original, channel)

    assert len(parts) == 2
    assert all(part.userid == "member" and part.source == "source" for part in parts)
    assert all(part.notification_route_scope == "user" for part in parts)
    assert parts[0].title == "说明"
    assert parts[1].title is None
    assert "正文" not in (parts[1].text or "")
    assert original.model_dump() == before
    assert original.notification_route_scope == "user"


def test_filtered_instance_never_processes_local_attachment(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    先按消息来源过滤，再适配附件，不对其他实例执行发送或图片读取。
    """
    client = SimpleNamespace(send_msg=Mock(), send_file=Mock())
    module = _module(monkeypatch, NotificationChannel.Wechat, WechatModule, client)
    message = Message(channel=NotificationChannel.Wechat, source="other", userid="member",
                      image="/private/not-for-this-instance.png", native_image=True)

    module.post_message(message)

    client.send_msg.assert_not_called()
    client.send_file.assert_not_called()


@pytest.mark.parametrize("source_kind", ["http", "data", "local"])
def test_common_image_source_reads_original_bytes_and_releases_temp_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source_kind: str,
) -> None:
    """
    URL、Base64 和本地原图使用同一内容，短期文件位于运行配置目录并在发送后清理。
    """
    original = tmp_path / "original.png"
    original.write_bytes(_PNG)
    response = Mock(status_code=200)
    response.iter_content.return_value = [_PNG[:8], _PNG[8:]]
    requests = Mock()
    requests.return_value.get_res.return_value = response
    monkeypatch.setattr(attachment, "RequestUtils", requests)
    monkeypatch.setattr(attachment, "get_runtime_setting", lambda _: tmp_path / "upload")
    source = {"http": _IMAGE_URL, "data": _DATA_URL, "local": str(original)}[source_kind]

    with attachment.image_upload_file(source) as path:
        assert path is not None and path.read_bytes() == _PNG
        assert path.parent.parent == tmp_path / "upload"
    assert not path.exists()
    assert original.read_bytes() == _PNG
    if source_kind == "http":
        response.close.assert_called_once_with()
    else:
        requests.assert_not_called()


@pytest.mark.parametrize("source", ["data:image/png;base64,!!!", "data:image/png,plain", "file:///private/a.png",
                                   "data:image/gif;base64,R0lGODlhZ2lm", "missing.png"])
def test_bad_image_source_is_rejected_without_temp_artifact(monkeypatch, tmp_path, source) -> None:
    """
    无效来源不会被当成可上传图片，也不产生缓存或临时副本。
    """
    monkeypatch.setattr(attachment, "get_runtime_setting", lambda _: tmp_path)

    with attachment.image_upload_file(source) as path:
        assert path is None
    assert not list(tmp_path.iterdir())


def test_oversized_http_stream_stops_and_closes_response(monkeypatch) -> None:
    """
    下载超限时不继续消费流，并释放连接。
    """
    monkeypatch.setattr(attachment, "IMAGE_MAX_BYTES", 8)
    response = Mock(status_code=200)
    chunks = iter([b"123456789", b"must-not-read"])
    response.iter_content.return_value = chunks
    requests = Mock()
    requests.return_value.get_res.return_value = response
    monkeypatch.setattr(attachment, "RequestUtils", requests)

    assert attachment.load_image(_IMAGE_URL) is None
    assert next(chunks) == b"must-not-read"
    response.close.assert_called_once_with()


@pytest.mark.parametrize("failure", ["http", "empty", "stream"])
def test_failed_remote_image_is_not_uploaded_and_response_is_released(monkeypatch, failure) -> None:
    """
    HTTP 拒绝、无响应和中途读取失败均返回不可用结果，并释放已取得的响应。
    """
    response = None if failure == "empty" else Mock(status_code=404 if failure == "http" else 200)
    if failure == "stream":
        response.iter_content.side_effect = OSError("stream failed")
    requests = Mock()
    requests.return_value.get_res.return_value = response
    monkeypatch.setattr(attachment, "RequestUtils", requests)

    assert attachment.load_image(_IMAGE_URL) is None
    if response is not None:
        response.close.assert_called_once_with()


def test_image_temporary_copy_is_cleaned_when_sender_raises(monkeypatch, tmp_path) -> None:
    """
    上传边界抛异常时仍清理短期图片，不能把二维码副本留在临时目录。
    """
    monkeypatch.setattr(attachment, "get_runtime_setting", lambda _: tmp_path)
    with pytest.raises(RuntimeError):
        with attachment.image_upload_file(_DATA_URL) as path:
            assert path.exists()
            raise RuntimeError("sender failed")
    assert not list(tmp_path.iterdir())


def test_telegram_native_image_preserves_long_caption_and_raw_bytes(monkeypatch) -> None:
    """
    Telegram 原图沿用长正文发送通路，不能因附件标题上限截断说明。
    """
    client = Telegram.__new__(Telegram)
    client._telegram_token = "token"
    client._telegram_chat_id = "chat"
    monkeypatch.setattr(client, "_determine_target_chat_id", lambda *_args, **_kwargs: "chat")
    monkeypatch.setattr(client, "_is_chat_rate_limited", lambda *_args, **_kwargs: False)
    sent = Mock(return_value={"message_id": 1})
    monkeypatch.setattr(client, "_Telegram__send_request", sent)
    monkeypatch.setattr(client, "_remember_sent_message", Mock())
    text = "说明" * 2000

    assert client.send_image(_DATA_URL, title="图片", text=text, parse_mode="plain")["success"] is True
    assert sent.call_args.kwargs["image"] == _PNG
    assert text in sent.call_args.kwargs["caption"]
    assert Telegram._Telegram__process_image(_PNG) == _PNG


@pytest.mark.parametrize("channel,module_class,client_class", _UPLOAD_CHANNELS)
def test_uploaded_media_capabilities_match_existing_clients(channel, module_class, client_class) -> None:
    """
    已声明可上传原图的渠道也具备文件发送接口，不向插件暴露模式特判。
    """
    assert ChannelCapabilityManager.supports_capability(channel, ChannelCapability.NATIVE_IMAGES)
    assert ChannelCapabilityManager.supports_capability(channel, ChannelCapability.FILE_SENDING)
    assert callable(client_class.send_file)


@pytest.mark.parametrize("second_succeeds", [False, True])
def test_direct_message_delivers_all_parts_on_same_instance(monkeypatch, second_succeeds) -> None:
    """
    直接发送接口也保留组合图片和文件，后续投递锁定首个实例，第二部分失败不得返回完整成功。
    """
    module = TelegramModule()
    receipt = MessageResponse(success=True, source="chosen", message_id="image")
    sender = Mock(side_effect=[receipt, MessageResponse(success=True, source="chosen") if second_succeeds else None])
    monkeypatch.setattr(module, "_send_direct_message_part", sender)
    original = Message(userid="member", image=_IMAGE_URL, native_image=True, file_path="/private/report.txt")

    result = module.send_direct_message(original)

    assert (result is receipt) is second_succeeds
    assert sender.call_count == 2
    assert sender.call_args_list[1].args[0].source == "chosen"
    assert original.source is None
