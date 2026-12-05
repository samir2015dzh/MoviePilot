"""
订阅组合根提交后事件发布适配测试。
"""

import pytest

import app.startup.composition.subscription as subscription_composition
from app.schemas.types import EventType


class _EventRecorder:
    """
    记录组合根转交给事件管理器的同步与异步事件。
    """

    def __init__(self) -> None:
        """
        初始化事件记录。
        """
        self.events: list[tuple[str, EventType, dict]] = []

    def send_event(self, etype: EventType, data: dict) -> None:
        """
        记录同步事件。
        """
        self.events.append(("sync", etype, data))

    async def async_send_event(self, etype: EventType, data: dict) -> None:
        """
        记录异步事件。
        """
        self.events.append(("async", etype, data))


@pytest.mark.asyncio
async def test_committed_subscription_events_map_to_public_event_types(monkeypatch):
    """
    修改、删除与完成发布端口按同步/异步入口转为对应公开事件，并原样携带载荷。

    :param monkeypatch: 替换全局事件管理器并在用例后恢复的测试夹具
    """
    recorder = _EventRecorder()
    monkeypatch.setattr(subscription_composition, "eventmanager", recorder)
    payload = {"subscribe_id": 7, "idempotency_key": "subscribe.modified:7"}

    await subscription_composition._publish_modified(payload)
    subscription_composition._publish_modified_sync(payload)
    await subscription_composition._publish_deleted(payload)
    subscription_composition._publish_deleted_sync(payload)
    subscription_composition._publish_completed(payload)

    assert recorder.events == [
        ("async", EventType.SubscribeModified, payload),
        ("sync", EventType.SubscribeModified, payload),
        ("async", EventType.SubscribeDeleted, payload),
        ("sync", EventType.SubscribeDeleted, payload),
        ("sync", EventType.SubscribeComplete, payload),
    ]
