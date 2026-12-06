"""
MoviePilot 中心服务适配器同步异步一致性测试。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.adapters.external import server as server_module
from app.adapters.external.server import MoviePilotServerHelper


@pytest.fixture(autouse=True)
def _reset_server_identity_cache():
    """
    隔离共享识别短时缓存，避免同步入口短路异步入口或用例间串值。
    """
    MoviePilotServerHelper.clear_recognize_share_state()
    yield
    MoviePilotServerHelper.clear_recognize_share_state()


def _response(status_code: int, payload: object) -> SimpleNamespace:
    """
    构造不会触发真实网络的最小 HTTP 响应。
    """
    return SimpleNamespace(status_code=status_code, json=Mock(return_value=payload))


def _settings(monkeypatch, **values) -> None:
    """
    只为当前用例注入中心服务配置。
    """
    monkeypatch.setattr(
        server_module,
        "get_runtime_setting",
        lambda key: values.get(key),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "user_uid", "status_code", "expected"),
    [
        (False, "uid-1", 200, False),
        (True, "", 200, False),
        (True, "uid-1", 500, False),
        (True, "uid-1", 200, True),
    ],
)
async def test_usage_report_sync_async_share_preflight_and_result_mapping(
    monkeypatch,
    enabled: bool,
    user_uid: str,
    status_code: int,
    expected: bool,
) -> None:
    """
    版本统计开关、实例身份和成功状态必须由同一计划解释。
    """
    payload = {"user_uid": user_uid, "backend_version": "3.0.0"}
    response = _response(status_code, {})
    _settings(monkeypatch, USAGE_STATISTIC_SHARE=enabled)
    monkeypatch.setattr(
        MoviePilotServerHelper,
        "build_usage_payload",
        Mock(return_value=payload),
    )
    sync_request = Mock(return_value=response)
    async_request = AsyncMock(return_value=response)
    monkeypatch.setattr(MoviePilotServerHelper, "usage_report", sync_request)
    monkeypatch.setattr(MoviePilotServerHelper, "async_usage_report", async_request)

    sync_result = MoviePilotServerHelper.report_usage()
    async_result = await MoviePilotServerHelper.async_report_usage()

    assert sync_result == async_result == expected
    if enabled and user_uid:
        sync_request.assert_called_once_with(payload)
        async_request.assert_awaited_once_with(payload)
    else:
        sync_request.assert_not_called()
        async_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_usage_report_sync_async_map_transport_failure_identically(
    monkeypatch,
) -> None:
    """
    版本统计同步异步传输异常都必须映射为上报失败。
    """
    _settings(monkeypatch, USAGE_STATISTIC_SHARE=True)
    monkeypatch.setattr(
        MoviePilotServerHelper,
        "build_usage_payload",
        Mock(return_value={"user_uid": "uid-1"}),
    )
    monkeypatch.setattr(
        MoviePilotServerHelper,
        "usage_report",
        Mock(side_effect=RuntimeError("offline")),
    )
    monkeypatch.setattr(
        MoviePilotServerHelper,
        "async_usage_report",
        AsyncMock(side_effect=RuntimeError("offline")),
    )

    assert MoviePilotServerHelper.report_usage() is False
    assert await MoviePilotServerHelper.async_report_usage() is False


@pytest.mark.asyncio
async def test_plugin_install_sync_async_share_payload_and_result(monkeypatch) -> None:
    """
    插件安装统计同步异步入口必须使用同一脱敏载荷和成功分类。
    """
    response = _response(200, {})
    _settings(monkeypatch, PLUGIN_STATISTIC_SHARE=True)
    sync_request = Mock(return_value=response)
    async_request = AsyncMock(return_value=response)
    monkeypatch.setattr(MoviePilotServerHelper, "plugin_install", sync_request)
    monkeypatch.setattr(
        MoviePilotServerHelper,
        "async_plugin_install",
        async_request,
    )

    sync_result = MoviePilotServerHelper.install_plugin_reg(
        "DemoPlugin",
        "local://DemoPlugin?version=v3",
    )
    async_result = await MoviePilotServerHelper.async_install_plugin_reg(
        "DemoPlugin",
        "local://DemoPlugin?version=v3",
    )

    expected_payload = {
        "plugin_id": "DemoPlugin",
        "repo_url": "local://DemoPlugin?version=v3",
    }
    assert sync_result == async_result is True
    sync_request.assert_called_once_with("DemoPlugin", expected_payload)
    async_request.assert_awaited_once_with("DemoPlugin", expected_payload)


@pytest.mark.asyncio
async def test_plugin_statistic_sync_async_share_response_classification(
    monkeypatch,
) -> None:
    """
    插件统计同步异步入口必须共享功能开关和对象响应分类。
    """
    response = _response(200, {"DemoPlugin": 3})
    _settings(monkeypatch, PLUGIN_STATISTIC_SHARE=True)
    sync_request = Mock(return_value=response)
    async_request = AsyncMock(return_value=response)
    monkeypatch.setattr(MoviePilotServerHelper, "plugin_statistic", sync_request)
    monkeypatch.setattr(
        MoviePilotServerHelper,
        "async_plugin_statistic",
        async_request,
    )
    MoviePilotServerHelper.get_plugin_statistic.cache_clear()

    sync_result = MoviePilotServerHelper.get_plugin_statistic()
    async_result = await MoviePilotServerHelper.async_get_plugin_statistic()

    assert sync_result == async_result == {"DemoPlugin": 3}
    sync_request.assert_called_once_with()
    async_request.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_recognize_query_sync_async_share_plan_and_result(monkeypatch) -> None:
    """
    共享识别查询必须共用启用判断、查询计划和业务响应解析。
    """
    response = _response(200, {"code": 0, "data": {"item": {"media_id": "1"}}})
    params = {"keyword": "Demo", "type": "movie"}
    _settings(monkeypatch, MEDIA_RECOGNIZE_SHARE=True)
    builder = Mock(return_value=params)
    sync_request = Mock(return_value=response)
    async_request = AsyncMock(return_value=response)
    monkeypatch.setattr(
        MoviePilotServerHelper,
        "_build_recognize_query_params",
        builder,
    )
    monkeypatch.setattr(MoviePilotServerHelper, "recognize_query", sync_request)
    monkeypatch.setattr(
        MoviePilotServerHelper,
        "async_recognize_query",
        async_request,
    )

    sync_result = MoviePilotServerHelper.query_recognize_share(None)
    async_result = await MoviePilotServerHelper.async_query_recognize_share(None)

    assert sync_result == async_result == {"media_id": "1"}
    assert builder.call_count == 2
    sync_request.assert_called_once_with(params)
    async_request.assert_awaited_once_with(params)


@pytest.mark.asyncio
async def test_recognize_report_sync_async_share_plan_and_result(monkeypatch) -> None:
    """
    共享识别上报必须共用启用判断、载荷计划和业务成功分类。
    """
    response = _response(200, {"code": 0})
    payload = {"keyword": "Demo", "media_source": "tmdb", "media_id": "1"}
    _settings(monkeypatch, MEDIA_RECOGNIZE_SHARE=True)
    builder = Mock(return_value=payload)
    sync_request = Mock(return_value=response)
    async_request = AsyncMock(return_value=response)
    monkeypatch.setattr(
        MoviePilotServerHelper,
        "_build_recognize_report_payload",
        builder,
    )
    monkeypatch.setattr(MoviePilotServerHelper, "recognize_report", sync_request)
    monkeypatch.setattr(
        MoviePilotServerHelper,
        "async_recognize_report",
        async_request,
    )

    sync_result = MoviePilotServerHelper.report_recognize_share(None, None)
    MoviePilotServerHelper.clear_recognize_share_state()
    async_result = await MoviePilotServerHelper.async_report_recognize_share(None, None)

    assert sync_result == async_result is True
    assert builder.call_count == 2
    sync_request.assert_called_once_with(payload)
    async_request.assert_awaited_once_with(payload)
