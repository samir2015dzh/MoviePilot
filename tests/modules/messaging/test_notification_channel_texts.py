"""
渠道专用正文应独立渲染，同时保留普通渠道和历史的纯文本。
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.modules.telegram.module import TelegramModule
from app.modules.wechat import WechatModule
from app.modules.wechat.wechatbot import WeChatBot
from app.modules.wechatclawbot import WechatClawBotModule
from app.schemas.message import Message, NotificationBlock, NotificationContent
from app.schemas.types import NotificationChannel


def _message() -> Message:
    """
    构造一份统一的语义内容，三个渠道由宿主分别渲染。
    """
    return Message(title="站点自动签到", text="原有完整正文", userid="target",
                   rich_content=NotificationContent(title="签到", blocks=[NotificationBlock(title="完成")]))


@pytest.mark.parametrize("method", ["post_message", "send_direct_message"])
def test_module_passes_only_own_rich_text(method):
    """
    渲染依然经过既有配置、目标和开关，原 Message 不被修改。
    """
    module = TelegramModule()
    client = SimpleNamespace(send_msg=Mock(return_value={"success": True, "message_id": 1}))
    message = _message()
    with (patch.object(module, "get_configs", return_value={"test": SimpleNamespace(name="test")}),
          patch.object(module, "check_message", return_value=True),
          patch.object(module, "get_instance", return_value=client)):
        getattr(module, method)(message)
    kwargs = client.send_msg.call_args.kwargs
    assert kwargs["rich_message"] == message.channel_text(NotificationChannel.Telegram)
    assert kwargs["text"] == "原有完整正文"
    assert kwargs["userid"] == "target"
    assert message.text == "原有完整正文"
    assert Message.model_validate_json(message.model_dump_json()).rich_content == message.rich_content


@pytest.mark.parametrize("module_class", [TelegramModule, WechatModule])
def test_rich_text_does_not_bypass_notification_switch(module_class):
    """
    关闭渠道时，专用正文不能绕过 check_message 执行真实发送。
    """
    module = module_class()
    with (patch.object(module, "get_configs", return_value={"test": SimpleNamespace(name="test")}),
          patch.object(module, "check_message", return_value=False),
          patch.object(module, "get_instance") as get_client):
        module.post_message(_message())
    get_client.assert_not_called()


def test_plain_message_default_is_unchanged():
    """
    无专用正文时，所有普通消费者仍获取原 text。
    """
    message = Message(text="纯文本", channel=NotificationChannel.Wechat)
    assert message.rich_content is None
    assert message.text == "纯文本"


@pytest.mark.parametrize("module_class", [WechatModule, WechatClawBotModule])
def test_missing_notification_instance_does_not_send(module_class):
    """
    配置存在但客户端未就绪时，不运行分段循环或使用上一配置的正文。
    """
    module = module_class()
    with (patch.object(module, "get_configs", return_value={
        "test": SimpleNamespace(name="test", type="test", enabled=True)}),
          patch.object(module, "check_message", return_value=True),
          patch.object(module, "get_instance", return_value=None)):
        assert module.post_message(_message()) is None


def test_wechat_bot_and_application_mode_remain_independent():
    """
    同轮包含机器人和应用配置时，富文本不能流入应用纯文本或原 Message。
    """
    module = WechatModule()
    bot = object.__new__(WeChatBot)
    bot.send_msg = Mock()
    application = SimpleNamespace(send_msg=Mock())
    message = _message()
    message.rich_content = NotificationContent(blocks=[NotificationBlock(title="富文本结果")])
    with (patch.object(module, "get_configs", return_value={
        "bot": SimpleNamespace(name="bot", config={"WECHAT_MODE": "bot"}),
        "app": SimpleNamespace(name="app", config={"WECHAT_MODE": "app"})}),
          patch.object(module, "check_message", return_value=True),
          patch.object(module, "get_instance", side_effect=[bot, application])):
        module.post_message(message)
    assert bot.send_msg.call_args.kwargs["text"] == "**富文本结果**"
    assert application.send_msg.call_args.kwargs["text"] == "原有完整正文"
    assert message.text == "原有完整正文"


def test_channel_notification_format_obeys_capabilities_and_instance_mode(monkeypatch):
    """
    能力配置决定正文选择，禁用能力以及企业微信应用模式均使用旧正文。
    """
    from dataclasses import replace

    from app.schemas.notification import ChannelCapabilityManager, NotificationTextFormat

    manager = ChannelCapabilityManager
    message = _message()
    message.rich_content = NotificationContent(blocks=[NotificationBlock(title="机器人正文")])
    assert manager.get_notification_text_format(NotificationChannel.Wechat, {}) is None
    assert message.channel_text(NotificationChannel.Wechat, {"WECHAT_MODE": "bot"}) == "**机器人正文**"
    assert manager.get_notification_text_format(NotificationChannel.Wechat, {"WECHAT_MODE": "bot"}) == (
        NotificationTextFormat.MARKDOWN)
    capabilities = manager.get_capabilities(NotificationChannel.Telegram)
    monkeypatch.setitem(manager._capabilities, NotificationChannel.Telegram,
                        replace(capabilities, notification_text_format=None))
    assert message.channel_text(NotificationChannel.Telegram) is None
    assert manager.get_notification_text_format(NotificationChannel.Web) is None
    assert manager.get_notification_text_format(NotificationChannel.WechatClawBot) is None


def test_telegram_channel_summary_includes_detail_link_without_changing_legacy_rich_message():
    """
    详情链接经过真实 Markdown 转换仍是链接，原有 Rich Message 不被添加内容。
    """
    from app.modules.telegram.telegram import Telegram

    message = _message()
    message.link = 'https://example.com/?a=1&b="value"'
    rich = TelegramModule._notification_rich_message(message)
    converted = "".join(chunk["html"] for chunk in Telegram._build_rich_message_chunks(rich))
    assert '<a href="https://example.com/?a=1&amp;b=%22value%22">查看详情</a>' in converted
    assert "&lt;a href" not in converted
    message.rich_content = None
    message.rich_message = "原有完整 Rich Message"
    assert TelegramModule._notification_rich_message(message) == message.rich_message


def test_telegram_notification_sections_have_native_list_indentation():
    """
    真实转换产物应包含分节标题和缩进列表，而非全是同级普通段落。
    """
    from app.modules.telegram.telegram import Telegram

    message = Message(rich_content=NotificationContent(title="签到结果", blocks=[
        NotificationBlock(title="统计", text="本次 47"),
        NotificationBlock(title="失败 · 9"),
        NotificationBlock(title="Cookie已失效", text="站点一、站点二"),
        NotificationBlock(title="网络失败", text="站点三"),
        NotificationBlock(title="成功 · 28"),
        NotificationBlock(title="签到成功", text="站点四、站点五"),
    ]))
    body = "".join(chunk["html"] for chunk in Telegram._build_rich_message_chunks(
        TelegramModule._notification_rich_message(message)))
    assert "<h3>失败 · 9</h3>" in body
    assert "<h3>成功 · 28</h3>" in body
    assert body.count("<li>") == 3
    assert "<b>Cookie已失效</b><br/>站点一、站点二" in body
    assert "<b>签到成功</b><br/>站点四、站点五" in body


def test_telegram_long_section_list_splits_without_losing_items():
    """
    原因很多时由真实转换器拆分长列表，各组和对应名单仍完整保留。
    """
    from app.modules.telegram.telegram import Telegram

    blocks = [NotificationBlock(title="访问失败 · 150")]
    blocks.extend(NotificationBlock(title=f"失败原因{index}：" + "网络连接失败" * 20,
                                    text=f"完整站点{index:03d}") for index in range(150))
    message = Message(rich_content=NotificationContent(title="签到结果", blocks=blocks))
    chunks = Telegram._build_rich_message_chunks(TelegramModule._notification_rich_message(message))
    assert len(chunks) > 1
    body = "".join(chunk["html"] for chunk in chunks)
    assert all(body.count(f"完整站点{index:03d}") == 1 for index in range(150))


def test_host_renders_raw_data_safely_for_every_declared_format():
    """
    同一份结构化数据按能力生成语法，站点文本不能注入格式、链接或提醒。
    """
    from app.schemas.notification import NotificationTextFormat

    content = NotificationContent(title="站点自动签到", blocks=[NotificationBlock(
        title="站*点_", text="<!channel> [链接](https://bad.example) **成功**")])
    for text_format in NotificationTextFormat:
        text = content.render(text_format)
        assert "<!channel>" not in text
        assert "\n# " not in text


def test_host_telegram_native_conversion_preserves_literal_content():
    """
    宿主的 Rich Markdown 转换保留特殊字符原意，不产生注入链接。
    """
    from telegramify_markdown import richify

    from app.schemas.notification import NotificationTextFormat

    content = NotificationContent(title="站点自动签到", blocks=[NotificationBlock(
        title="站*点_", text="<!channel> [链接](https://bad.example)")])
    converted = richify(content.render(NotificationTextFormat.RICH_MARKDOWN), mode="html").html
    assert "<b>站*点_</b>" in converted
    assert "&lt;!channel&gt;" in converted
    assert '<a href="https://bad.example"' not in converted
    assert "<h2>站点自动签到</h2>" in converted
