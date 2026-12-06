"""
验证MoviePilot 服务端通信与响应解析。
"""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.adapters.external import server as server_module
from app.adapters.external.server import (
    MoviePilotServerHelper,
    configure_server_application_services,
)
from app.application.server.report import ServerReportService


@contextmanager
def _runtime_settings(**values):
    """
    按键覆盖中心服务测试配置，其余读取继续委托真实只读端口。
    """
    original = server_module.get_runtime_setting
    with patch.object(
        server_module,
        "get_runtime_setting",
        side_effect=lambda key: values[key] if key in values else original(key),
    ):
        yield


@pytest.fixture(autouse=True)
def _configure_server_services() -> None:
    """
    清理安装用户 ID 缓存，避免不同用例之间互相影响。
    """
    MoviePilotServerHelper._user_uid = None
    configure_server_application_services(
        report_service=ServerReportService(
            config_reader=Mock(return_value=None),
            config_writer=Mock(),
            installed_plugins_provider=Mock(return_value=[]),
            plugin_report_sender=Mock(),
            async_plugin_report_sender=AsyncMock(),
            async_config_writer=AsyncMock(),
            repo_url_sanitizer=MoviePilotServerHelper.sanitize_plugin_repo_url,
        ),
    )


def test_server_request_adds_user_uid_header():
    """
    发往 MoviePilot 服务端的请求会自动携带安装用户 ID。
    """
    with (
        patch.object(MoviePilotServerHelper, "get_user_uid", return_value="uid-1"),
        _runtime_settings(MP_SERVER_HOST="https://movie-pilot.org"),
    ):
        headers = MoviePilotServerHelper.build_headers(
            "https://movie-pilot.org/plugin/install",
            headers={"Content-Type": "application/json"},
        )

    assert headers["X-MoviePilot-User-Uid"] == "uid-1"
    assert headers["Content-Type"] == "application/json"


def test_non_server_request_does_not_add_user_uid_header():
    """
    发往其他域名的请求不会携带安装用户 ID。
    """
    with (
        patch.object(MoviePilotServerHelper, "get_user_uid", return_value="uid-1"),
        _runtime_settings(MP_SERVER_HOST="https://movie-pilot.org"),
    ):
        headers = MoviePilotServerHelper.build_headers(
            "https://example.com/plugin/install",
            headers={"Content-Type": "application/json"},
        )

    assert "X-MoviePilot-User-Uid" not in headers


def test_existing_user_uid_header_is_preserved():
    """
    调用方显式传入的安装用户 ID 请求头不被覆盖。
    """
    with (
        patch.object(MoviePilotServerHelper, "get_user_uid", return_value="uid-1"),
        _runtime_settings(MP_SERVER_HOST="https://movie-pilot.org"),
    ):
        headers = MoviePilotServerHelper.build_headers(
            "https://movie-pilot.org/plugin/install",
            headers={
                "Content-Type": "application/json",
                "X-MoviePilot-User-Uid": "custom-uid",
            },
        )

    assert headers["X-MoviePilot-User-Uid"] == "custom-uid"


def test_existing_user_uid_header_is_detected_case_insensitively():
    """
    调用方使用不同大小写的安装用户 ID 请求头时不会重复注入。
    """
    with (
        patch.object(MoviePilotServerHelper, "get_user_uid", return_value="uid-1"),
        _runtime_settings(MP_SERVER_HOST="https://movie-pilot.org"),
    ):
        headers = MoviePilotServerHelper.build_headers(
            "https://movie-pilot.org/plugin/install",
            headers={
                "Content-Type": "application/json",
                "x-moviepilot-user-uid": "custom-uid",
            },
        )

    assert "X-MoviePilot-User-Uid" not in headers
    assert headers["x-moviepilot-user-uid"] == "custom-uid"


def test_content_type_can_be_added():
    """
    构建 JSON 请求头时会补充 Content-Type。
    """
    with (
        patch.object(MoviePilotServerHelper, "get_user_uid", return_value="uid-1"),
        _runtime_settings(MP_SERVER_HOST="https://movie-pilot.org"),
    ):
        headers = MoviePilotServerHelper.build_headers(
            "https://movie-pilot.org/plugin/install",
            content_type="application/json",
        )

    assert headers["Content-Type"] == "application/json"
