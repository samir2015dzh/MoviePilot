"""
验证模块代次的串行重载、初始化及旧资源停止。
"""

import asyncio
import threading
import time
from unittest.mock import Mock, patch

import pytest

from app.modules import _MessageBase
from app.modules.filter import FilterModule
from app.modules.plex import PlexModule
from app.modules.telegram.botapi import TelegramBotApi
from app.modules.telegram.module import TelegramModule
from app.modules.telegram.telegram import Telegram
from app.modules.themoviedb import TheMovieDbModule
from app.modules.trimemedia.module import TrimeMediaModule
from app.modules.ugreen.module import UgreenModule
from app.modules.wechat import WechatModule
from app.modules.wechat.wechatbot import WeChatBot
from app.modules.wechatclawbot import WechatClawBotModule
from app.modules.wechatclawbot.wechatclawbot import WechatClawBot
from app.runtime.execution import run_in_threadpool_to_completion


def test_config_reload_stops_before_initializing_latest_generation():
    """
    同一模块的重载必须串行，并依次停止和初始化 generation。
    """
    module = TelegramModule()
    call_order = []
    reload_started = threading.Event()
    reload_finished = threading.Event()

    def reload_module():
        reload_started.set()
        module.on_config_changed()
        reload_finished.set()

    with patch.object(
        module, "stop", side_effect=lambda: call_order.append("stop")
    ), patch.object(
        _MessageBase,
        "init_service",
        side_effect=lambda **_kwargs: call_order.append("init"),
    ):
        module._reload_lock.acquire()
        try:
            reload_thread = threading.Thread(target=reload_module)
            reload_thread.start()
            assert reload_started.wait(1)
            assert not reload_finished.wait(0.1)
        finally:
            module._reload_lock.release()

        assert reload_finished.wait(1)
        reload_thread.join()

    assert call_order == ["stop", "init"]


def test_initialization_does_not_stop_a_fresh_module_generation():
    """
    首次初始化只创建资源，停止旧 generation 由重载入口负责。
    """
    module = TelegramModule()

    with patch.object(module, "stop") as stop, patch.object(
        _MessageBase, "init_service"
    ) as init_service:
        module.init_module()

    stop.assert_not_called()
    init_service.assert_called_once()


def test_config_reload_initializes_latest_generation_after_stop_failure():
    """
    旧资源停止异常只记录错误，不阻止最新配置完成初始化。
    """
    module = TelegramModule()
    call_order = []

    def stop_with_failure():
        call_order.append("stop")
        raise RuntimeError("stop failed")

    with patch.object(
        module,
        "stop",
        side_effect=stop_with_failure,
    ), patch.object(
        _MessageBase,
        "init_service",
        side_effect=lambda **_kwargs: call_order.append("init"),
    ):
        module.on_config_changed()

    assert call_order == ["stop", "init"]


def test_tmdb_reload_closes_old_client_when_cache_save_fails():
    """
    TMDB 缓存保存失败时仍须关闭旧客户端并初始化最新配置。
    """
    module = TheMovieDbModule()
    module.cache = Mock()
    module.cache.save.side_effect = OSError("cache write failed")
    module.tmdb = Mock()

    with patch.object(module, "init_module") as init_module:
        module.on_config_changed()

    module.tmdb.close.assert_called_once_with()
    init_module.assert_called_once_with()


def test_filter_reload_uses_shared_module_lifecycle_lock():
    """
    过滤规则重载必须经过模块基类的串行 stop 和 init。
    """
    module = FilterModule()
    reload_started = threading.Event()
    reload_finished = threading.Event()
    call_order = []

    def reload_module():
        reload_started.set()
        module.on_config_changed()
        reload_finished.set()

    with patch(
        "app.modules.filter.clear_rust_parse_options_cache",
        side_effect=lambda: call_order.append("stop"),
    ), patch.object(
        module, "init_module", side_effect=lambda: call_order.append("init")
    ):
        module._reload_lock.acquire()
        try:
            reload_thread = threading.Thread(target=reload_module)
            reload_thread.start()
            assert reload_started.wait(1)
            assert not reload_finished.wait(0.1)
        finally:
            module._reload_lock.release()

        assert reload_finished.wait(1)
        reload_thread.join()

    assert call_order == ["stop", "init"]


@pytest.mark.parametrize(
    ("module_type", "stop_method", "requires_authentication"),
    [
        (TelegramModule, "stop", False),
        (WechatModule, "stop", False),
        (WechatClawBotModule, "stop", False),
        (PlexModule, "close", False),
        (TrimeMediaModule, "disconnect", True),
        (UgreenModule, "disconnect", True),
    ],
)
def test_module_stop_isolates_each_service_instance(
    module_type, stop_method, requires_authentication
):
    """
    单个服务停止失败时必须继续关闭同模块的其余实例。
    """
    module = module_type()
    failed_client = Mock()
    healthy_client = Mock()
    getattr(failed_client, stop_method).side_effect = RuntimeError("stop failed")
    if requires_authentication:
        failed_client.is_authenticated.return_value = True
        healthy_client.is_authenticated.return_value = True
    module._instances = {"failed": failed_client, "healthy": healthy_client}

    module.stop()

    getattr(failed_client, stop_method).assert_called_once_with()
    getattr(healthy_client, stop_method).assert_called_once_with()


def _polling_telegram_client(bot, handler=None):
    """
    构造只含停止路径所需状态的 Telegram 客户端，并启动真实轮询线程。
    """
    client = Telegram.__new__(Telegram)
    client._bot = bot
    client._typing_tasks = {}
    client._typing_stop_flags = {}
    client._typing_lock = threading.RLock()
    client._typing_lifecycle_lock = threading.RLock()
    client._typing_accepting = True
    client._long_polling_timeout_seconds = 1
    if handler is not None:
        client._handle_update = handler
    client._polling_thread = threading.Thread(target=client._run_polling, daemon=True)
    client._polling_thread.start()
    return client


@pytest.mark.asyncio
async def test_telegram_stop_does_not_wait_for_in_flight_long_poll():
    """
    长轮询请求进行中时 stop 应立即收敛，请求返回的更新不得再分发。
    """
    bot = TelegramBotApi("123:test")
    entered = threading.Event()
    release = threading.Event()
    handled = []

    def blocking_get_updates(offset, timeout):
        entered.set()
        release.wait(timeout=2.0)
        return [{"update_id": 1, "message": {"text": "late"}}]

    with patch.object(bot, "get_updates", side_effect=blocking_get_updates), \
            patch.object(bot, "close", wraps=bot.close) as close:
        client = _polling_telegram_client(bot, handler=handled.append)
        polling_thread = client._polling_thread
        assert await asyncio.to_thread(entered.wait, 0.5)

        started_at = time.monotonic()
        assert await run_in_threadpool_to_completion(client.stop) is True
        assert time.monotonic() - started_at < 0.5
        assert client._bot is None
        assert client._polling_thread is None
        close.assert_called_once_with()

        release.set()
        await asyncio.to_thread(polling_thread.join, 1.0)
    assert not polling_thread.is_alive()
    assert handled == []


@pytest.mark.asyncio
async def test_telegram_stop_keeps_owner_until_running_handler_finishes():
    """
    handler 超过关闭预算时返回未收敛并保留 owner，handler 结束后重试可收敛。
    """
    bot = TelegramBotApi("123:test")
    entered = threading.Event()
    release = threading.Event()
    batches = [[{"update_id": 1}]]

    def get_updates(offset, timeout):
        if batches:
            return batches.pop(0)
        release.wait(timeout=2.0)
        return []

    def blocking_handler(update):
        entered.set()
        release.wait(timeout=2.0)

    with patch.object(bot, "get_updates", side_effect=get_updates):
        client = _polling_telegram_client(bot, handler=blocking_handler)
        client._shutdown_timeout_seconds = 0.02
        polling_thread = client._polling_thread
        assert await asyncio.to_thread(entered.wait, 0.5)

        heartbeat = asyncio.create_task(asyncio.sleep(0.005))
        try:
            assert await run_in_threadpool_to_completion(client.stop) is False
            assert heartbeat.done()
            assert client._bot is bot
            assert client._polling_thread is polling_thread

            release.set()
            await asyncio.to_thread(polling_thread.join, 1.0)
            assert await run_in_threadpool_to_completion(client.stop) is True
            assert client._bot is None
        finally:
            release.set()
            bot.stop_polling(0)
            await asyncio.to_thread(polling_thread.join, 1.0)


def test_telegram_stop_from_handler_does_not_wait_for_itself():
    """
    handler 内触发的 stop（例如配置重载）不能等待自身持有的分发锁。
    """
    bot = TelegramBotApi("123:test")
    results = []
    holder = {}
    ready = threading.Event()
    done = threading.Event()

    def handler(update):
        ready.wait(1.0)
        results.append(holder["client"].stop())
        done.set()

    with patch.object(bot, "get_updates", side_effect=[[{"update_id": 1}], []]):
        holder["client"] = _polling_telegram_client(bot, handler=handler)
        holder["client"]._shutdown_timeout_seconds = 5
        ready.set()
        assert done.wait(1.0)
    assert results == [True]
    assert holder["client"]._bot is None


@pytest.mark.parametrize(
    "module_type",
    [
        TelegramModule,
        WechatModule,
        WechatClawBotModule,
    ],
)
def test_message_channel_module_reports_nonconverging_instance_after_peers(
    module_type,
):
    """
    渠道单实例未收敛时必须继续停止其余实例并返回 False。
    """
    module = module_type()
    blocked_client = Mock()
    blocked_client.stop.return_value = False
    healthy_client = Mock()
    healthy_client.stop.return_value = True
    module._instances = {
        "blocked": blocked_client,
        "healthy": healthy_client,
    }

    assert module.stop() is False
    blocked_client.stop.assert_called_once_with()
    healthy_client.stop.assert_called_once_with()


def test_wechat_bot_stop_reports_each_live_thread_until_retry() -> None:
    """
    企业微信网关或心跳任一存活时都必须返回未收敛。
    """
    client = WeChatBot.__new__(WeChatBot)
    client._stop_event = threading.Event()
    client._authenticated = threading.Event()
    client._ws_app = None
    ws_thread = Mock()
    heartbeat_thread = Mock()
    ws_thread.is_alive.return_value = True
    heartbeat_thread.is_alive.return_value = True
    client._ws_thread = ws_thread
    client._heartbeat_thread = heartbeat_thread
    client._gateway_join_timeout_seconds = 0.01
    client._heartbeat_join_timeout_seconds = 0.01

    assert client.stop() is False
    assert client._ws_thread is ws_thread
    assert client._heartbeat_thread is heartbeat_thread

    ws_thread.is_alive.return_value = False
    heartbeat_thread.is_alive.return_value = False
    assert client.stop() is True


def test_wechat_clawbot_stop_keeps_poll_owner_until_retry() -> None:
    """
    ClawBot 轮询超时后必须保留线程句柄供后续关闭重试。
    """
    client = WechatClawBot.__new__(WechatClawBot)
    client._stop_event = threading.Event()
    poll_thread = Mock()
    poll_thread.is_alive.return_value = True
    client._poll_thread = poll_thread
    client._poll_join_timeout_seconds = 0.01

    assert client.stop() is False
    assert client._poll_thread is poll_thread

    poll_thread.is_alive.return_value = False
    assert client.stop() is True
    assert client._poll_thread is None
