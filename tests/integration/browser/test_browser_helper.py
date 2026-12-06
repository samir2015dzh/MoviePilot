"""
验证浏览器仿真、兼容构造参数和显示环境启动顺序。
"""

from __future__ import annotations

import asyncio
import sys
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, call, patch

from app.adapters.network.browser import (
    PlaywrightHelper,
    launch_browser_context,
    launch_browser_context_async,
)
from tests.support.browser.contexts import (
    _FakeContext,
    _FakePage,
)


def test_default_emulation_uses_cloakbrowser_context():
    """
    默认浏览器仿真应使用 CloakBrowser 上下文。
    """
    page = _FakePage()
    context = _FakeContext([page])

    with patch(
        "app.adapters.network.browser.get_runtime_setting",
        return_value="cloakbrowser",
    ), patch.object(
        PlaywrightHelper,
        "_PlaywrightHelper__launch_cloakbrowser_context",
        return_value=context,
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://example.com",
            cookies="uid=1",
            ua="UA",
            timeout=3,
        )

    assert source == "<html>ok</html>"
    launch_context.assert_called_once_with(
        headless=False,
        user_agent="UA",
        proxies=None,
    )
    assert page.headers == {"cookie": "uid=1"}
    assert page.loaded_url == "https://example.com"
    assert page.closed
    assert context.closed


def test_legacy_playwright_emulation_uses_cloakbrowser_context():
    """
    兼容旧 Playwright 仿真配置。
    """
    page = _FakePage()
    context = _FakeContext([page])

    with patch(
        "app.adapters.network.browser.get_runtime_setting",
        return_value="Playwright",
    ), patch.object(
        PlaywrightHelper,
        "_PlaywrightHelper__launch_cloakbrowser_context",
        return_value=context,
    ):
        source = PlaywrightHelper().get_page_source(url="https://example.com")

    assert source == "<html>ok</html>"


def test_legacy_browser_type_constructor_is_accepted():
    """
    旧版 browser_type 构造参数应保持兼容。
    """
    page = _FakePage()
    context = _FakeContext([page])

    with patch.object(
        PlaywrightHelper,
        "_PlaywrightHelper__launch_cloakbrowser_context",
        return_value=context,
    ):
        source = PlaywrightHelper(browser_type="firefox").get_page_source(
            url="https://example.com"
        )

    assert source == "<html>ok</html>"


def test_browser_action_runs_callback_when_network_never_becomes_idle():
    """
    页面 DOM 已就绪时，持续后台请求不得阻断登录等页面回调。
    """
    page = _FakePage()
    page.wait_for_load_state = MagicMock(side_effect=TimeoutError("still busy"))
    context = _FakeContext([page])

    with patch(
        "app.adapters.network.browser.get_runtime_setting",
        return_value="cloakbrowser",
    ), patch.object(
        PlaywrightHelper,
        "_PlaywrightHelper__launch_cloakbrowser_context",
        return_value=context,
    ):
        result = PlaywrightHelper().action(
            url="https://example.com",
            callback=lambda current_page: current_page.loaded_url,
            timeout=30,
        )

    assert result == "https://example.com"
    assert page.loaded_url == "https://example.com"
    assert page.wait_for_load_state.call_args == call("networkidle", timeout=15000)
    assert page.closed
    assert context.closed


def test_sync_browser_facade_activates_display_only_for_headed_mode(monkeypatch):
    """
    同步启动仅在明确有界面模式获取 host.display，参数原样交给浏览器。
    """
    provider = ModuleType("cloakbrowser")
    contexts = [MagicMock(), MagicMock()]
    launch_context = MagicMock(side_effect=contexts)
    provider.launch_context = launch_context
    monkeypatch.setitem(sys.modules, "cloakbrowser", provider)
    monkeypatch.setattr("app.adapters.network.browser._require_browser_license", lambda *_args: None)
    activate = MagicMock()
    monkeypatch.setattr(
        "app.adapters.network.browser.acquire_managed_resource",
        activate,
    )

    headless_context = launch_browser_context(headless=True, locale="zh-CN")
    headless_context.close()
    headed_context = launch_browser_context(headless=False, locale="zh-CN")
    headed_context.close()

    assert headless_context is contexts[0]
    assert headed_context is contexts[1]
    activate.assert_called_once_with(
        "host.display",
        reason="headed_browser_launch",
        retry=True,
    )
    assert launch_context.call_args_list == [
        call(headless=True, locale="zh-CN"),
        call(headless=False, locale="zh-CN"),
    ]


def test_async_browser_facade_waits_for_display_before_provider(monkeypatch):
    """
    异步有界面启动必须等待显示资源完成激活后再创建浏览器上下文。
    """
    events: list[str] = []
    provider = ModuleType("cloakbrowser")

    async def provider_launch(**_kwargs):
        """
        返回可以关闭的异步上下文，不启动实际浏览器。
        """
        events.append("provider")
        context = MagicMock()
        context.close = AsyncMock()
        return context

    provider.launch_context_async = provider_launch
    monkeypatch.setitem(sys.modules, "cloakbrowser", provider)
    monkeypatch.setattr("app.adapters.network.browser._require_browser_license", lambda *_args: None)

    async def activate(*_args, **_kwargs):
        """
        记录显示资源已经就绪的时序。
        """
        events.append("display")

    monkeypatch.setattr(
        "app.adapters.network.browser.acquire_managed_resource_async",
        AsyncMock(side_effect=activate),
    )

    async def run():
        """
        启动后释放上下文，不让测试持有进程级浏览器名额。
        """
        context = await launch_browser_context_async(headless=False, timezone="Asia/Shanghai")
        await context.close()

    asyncio.run(run())

    assert events == ["display", "provider"]
