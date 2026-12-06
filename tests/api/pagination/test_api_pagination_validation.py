"""
验证消息、会话、下载、整理与订阅历史分页接口的正整数参数校验契约。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Response

from app.api.endpoints import history, message, subscribe
from app.application.messaging.message import MessageViewer
from app.schemas.token import TokenPayload


def test_direct_calls_with_none_pagination_fall_back_to_endpoint_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    验证直接以 Python 函数方式传入 None 分页值时仍回退为各端点默认正整数。

    :param monkeypatch: 用于隔离通知清理水位读取的测试夹具
    """
    monkeypatch.setattr(
        message,
        "_get_notification_clear_before",
        lambda: SimpleNamespace(all=0, system=0, media=0),
    )
    message_service = SimpleNamespace(list_notifications=AsyncMock(return_value=[]))
    history_service = SimpleNamespace(
        list_download=AsyncMock(return_value=[]),
        count_download=AsyncMock(return_value=0),
    )
    subscription_service = SimpleNamespace(
        list_history=AsyncMock(return_value=[]),
        count_history=AsyncMock(return_value=0),
    )
    principal = SimpleNamespace(
        id=1,
        name="admin",
        is_superuser=True,
        notification_identity="user:1",
    )

    assert asyncio.run(
        message.get_notification_message(
            token_data=TokenPayload(sub=1, username="admin", super_user=True),
            service=message_service,
            page=None,
            count=None,
        )
    ) == []
    assert asyncio.run(
        history.download_history(
            response=Response(),
            page=None,
            count=None,
            query=history_service,
            _=None,
        )
    ) == []
    assert asyncio.run(
        subscribe.subscribe_history(
            mtype="电影",
            response=Response(),
            page=None,
            count=None,
            query=subscription_service,
            current_user=principal,
        )
    ) == []

    message_service.list_notifications.assert_awaited_once_with(
        page=1,
        count=20,
        all_clear_before=None,
        system_clear_before=None,
        media_clear_before=None,
        viewer=MessageViewer(super_user=True, userid="1"),
    )
    history_service.list_download.assert_awaited_once_with(page=1, count=30)
    subscription_service.list_history.assert_awaited_once_with(
        "电影",
        page=1,
        count=30,
        username=None,
    )


