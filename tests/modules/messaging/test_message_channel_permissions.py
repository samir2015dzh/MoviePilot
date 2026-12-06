"""
验证消息渠道身份、管理员权限及消息路由边界。
"""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.modules.telegram.module import TelegramModule
from app.modules.wechatclawbot import WechatClawBotModule


def test_telegram_command_callback_blocks_non_admin() -> None:
    """
    Telegram 命令型按钮回调应拦截非管理员。
    """
    module = TelegramModule()
    client = SimpleNamespace(answer_callback_query=Mock(), bot_username=None)

    with (
        patch.object(
            module,
            "get_config",
            return_value=SimpleNamespace(name="telegram-test", config={"TELEGRAM_ADMINS": "10001"}),
        ),
        patch.object(module, "get_instance", return_value=client),
    ):
        message = module.message_parser(
            source="telegram-test",
            body=json.dumps(
                {
                    "callback_query": {
                        "id": "callback-1",
                        "from": {"id": 10002, "username": "tester"},
                        "data": "/sites",
                        "message": {"message_id": 12, "chat": {"id": "-100"}},
                    }
                }
            ),
            form={},
            args={},
        )

    assert message is None
    client.answer_callback_query.assert_called_once_with(
        callback_query_id="callback-1",
        text="只有管理员才有权限执行此命令",
        show_alert=True,
    )


def test_non_command_callbacks_allow_non_admin() -> None:
    """
    非命令型按钮回调不应套用管理员限制。
    """
    telegram_module = TelegramModule()
    telegram_client = SimpleNamespace(answer_callback_query=Mock(), bot_username=None)
    with (
        patch.object(
            telegram_module,
            "get_config",
            return_value=SimpleNamespace(name="telegram-test", config={"TELEGRAM_ADMINS": "10001"}),
        ),
        patch.object(telegram_module, "get_instance", return_value=telegram_client),
    ):
        telegram_message = telegram_module.message_parser(
            source="telegram-test",
            body=json.dumps(
                {
                    "callback_query": {
                        "id": "callback-1",
                        "from": {"id": 10002, "username": "tester"},
                        "data": "sites:req:refresh",
                    }
                }
            ),
            form={},
            args={},
        )
    assert telegram_message is not None
    telegram_client.answer_callback_query.assert_not_called()

    clawbot_module = WechatClawBotModule()
    clawbot_client = SimpleNamespace(send_msg=Mock())
    with (
        patch.object(
            clawbot_module,
            "get_config",
            return_value=SimpleNamespace(
                name="wechatclawbot-test",
                config={"WECHATCLAWBOT_ADMINS": "admin-user"},
            ),
        ),
        patch.object(clawbot_module, "get_instance", return_value=clawbot_client),
    ):
        clawbot_message = clawbot_module.message_parser(
            source="wechatclawbot-test",
            body={
                "__channel__": "wechatclawbot",
                "userid": "normal-user",
                "text": "CALLBACK:sites:req:refresh",
            },
            form={},
            args={},
        )
    assert clawbot_message is not None
    clawbot_client.send_msg.assert_not_called()


def test_wechatclawbot_command_callback_blocks_non_admin() -> None:
    """
    微信 ClawBot 命令型回调消息应拦截非管理员。
    """
    module = WechatClawBotModule()
    client = SimpleNamespace(send_msg=Mock())

    with (
        patch.object(
            module,
            "get_config",
            return_value=SimpleNamespace(
                name="wechatclawbot-test",
                config={"WECHATCLAWBOT_ADMINS": "admin-user"},
            ),
        ),
        patch.object(module, "get_instance", return_value=client),
    ):
        message = module.message_parser(
            source="wechatclawbot-test",
            body={
                "__channel__": "wechatclawbot",
                "userid": "normal-user",
                "text": "CALLBACK:/sites",
            },
            form={},
            args={},
        )

    assert message is None
    client.send_msg.assert_called_once_with(title="只有管理员才有权限执行此命令", userid="normal-user")
