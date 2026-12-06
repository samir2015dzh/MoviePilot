"""
MoviePilot Server 生产组合根测试。
"""

from types import SimpleNamespace

import pytest

import app.startup.composition.server as server_composition
from app.schemas.types import SystemConfigKey


class _SystemConfig:
    """
    记录中心服务组合回调触发的配置读写。
    """

    def __init__(self) -> None:
        """
        初始化插件清单和读写调用记录。
        """
        self.values = {SystemConfigKey.UserInstalledPlugins: ["TestPlugin"]}
        self.calls: list[tuple[str, object, object]] = []

    def get(self, key):
        """
        读取测试配置并记录访问。
        """
        self.calls.append(("get", key, None))
        return self.values.get(key)

    def set(self, key, value):
        """
        同步写入测试配置并记录访问。
        """
        self.calls.append(("set", key, value))
        self.values[key] = value
        return True

    async def async_set(self, key, value):
        """
        异步写入测试配置并记录访问。
        """
        self.calls.append(("async_set", key, value))
        self.values[key] = value
        return True


@pytest.mark.asyncio
async def test_server_composition_wires_lazy_local_and_transport_ports(
    monkeypatch,
) -> None:
    """
    生产组合仅保存本地与传输回调，构造阶段不得读取配置或发起请求。
    """
    configured = {}
    system_config = _SystemConfig()
    configuration_resolutions = []
    transport_calls = []

    def get_system_config():
        """
        记录配置服务只在回调执行时解析。
        """
        configuration_resolutions.append(True)
        return system_config

    def capture_services(*, report_service):
        """
        捕获生产组合登记的插件上报应用服务。
        """
        configured["report"] = report_service

    def sync_transport(*args, **kwargs):
        """
        记录同步中心服务传输调用。
        """
        transport_calls.append(("sync", args, kwargs))
        return SimpleNamespace(status_code=200)

    async def async_transport(*args, **kwargs):
        """
        记录异步中心服务传输调用。
        """
        transport_calls.append(("async", args, kwargs))
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(
        server_composition,
        "get_configured_system_config",
        get_system_config,
    )
    monkeypatch.setattr(
        server_composition,
        "configure_server_application_services",
        capture_services,
    )
    helper = server_composition.MoviePilotServerHelper
    monkeypatch.setattr(helper, "plugin_install_report", sync_transport)
    monkeypatch.setattr(helper, "async_plugin_install_report", async_transport)
    monkeypatch.setattr(helper, "sanitize_plugin_repo_url", lambda value: value)

    server_composition.configure_server_services()

    assert configuration_resolutions == []
    assert system_config.calls == []
    assert transport_calls == []

    report = configured["report"]
    config_key = SystemConfigKey.UserInstalledPlugins
    assert report._config_reader(config_key) == ["TestPlugin"]
    assert report._config_writer(config_key, ["NextPlugin"]) is True
    assert await report._async_config_writer(config_key, ["AsyncPlugin"]) is True
    assert report._installed_plugins_provider() == ["AsyncPlugin"]
    assert len(configuration_resolutions) == 4
    assert transport_calls == []
