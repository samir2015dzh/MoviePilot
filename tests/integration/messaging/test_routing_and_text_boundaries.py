"""
消息渠道审查发现的真实路由、身份与文本边界回归，外部渠道均用替身隔离。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.api.endpoints import notification as notification_endpoint
from app.api.endpoints.notification import _normalize_configs
from app.chain.interaction import MediaInteractionChain
from app.chain.system import SystemChain
from app.schemas.system import NotificationConf
from app.schemas.types import NotificationChannel


def test_notification_config_ids_are_unique():
    """
    不同显示名不能共享同一稳定身份，以免复用另一配置的登录凭据。
    """
    with pytest.raises(ValueError, match="身份|ID|id"):
        _normalize_configs([NotificationConf(id="stable", name="A", type="wechatclawbot"),
                            NotificationConf(id="stable", name="B", type="wechatclawbot")])


@pytest.mark.asyncio
async def test_notification_config_can_repair_legacy_duplicate_ids(monkeypatch):
    """
    拒绝新重复身份的同时，允许管理员把旧重复数据修复为唯一身份。
    """
    service = SimpleNamespace(get=lambda _key: [
        {"id": "legacy-duplicate", "name": "A", "type": "wechatclawbot"},
        {"id": "legacy-duplicate", "name": "B", "type": "wechatclawbot"}], async_set=AsyncMock(return_value=True))
    monkeypatch.setattr(notification_endpoint, "get_configured_system_config", lambda: service)
    reconcile = Mock(return_value={"success": True})
    monkeypatch.setattr(notification_endpoint, "NotificationChain", lambda: SimpleNamespace(manage_channel=reconcile))
    response = await notification_endpoint.save_config([
        NotificationConf(id="unique-A", name="A", type="wechatclawbot"),
        NotificationConf(id="unique-B", name="B", type="wechatclawbot")], None)
    assert response.success
    service.async_set.assert_awaited_once()


def test_remote_restart_preserves_source_in_cache_and_receipt(monkeypatch):
    """
    普通重启的前后通知保持同一配置来源。
    """
    chain = object.__new__(SystemChain)
    messages = []
    saved = {}
    monkeypatch.setattr(chain, "post_message", messages.append)
    monkeypatch.setattr(chain, "save_cache", lambda data, key: saved.update({key: data}))
    monkeypatch.setattr(chain, "load_cache", lambda key: saved.get(key))
    monkeypatch.setattr(chain, "remove_cache", lambda key: saved.pop(key, None))
    monkeypatch.setattr(chain, "backup_plugins", lambda: None)
    monkeypatch.setattr(chain, "_SystemChain__get_version_message", lambda: "review")
    monkeypatch.setattr("app.chain.system.SystemHelper.restart", lambda: None)
    chain.restart(NotificationChannel.Telegram, "U1", source="specific-config")
    assert saved[chain._restart_file]["source"] == "specific-config"
    chain.restart_finish()
    assert [message.source for message in messages] == ["specific-config", "specific-config"]


@pytest.mark.parametrize("prefix", ["搜索", "下载", "订阅", "洗版"])
def test_media_command_removes_only_leading_command(prefix):
    """
    作品名中的同名命令词必须作为检索词保留。
    """
    _, query = MediaInteractionChain._resolve_action(f"{prefix}：搜索中的订阅与下载洗版")
    assert query == "搜索中的订阅与下载洗版"
