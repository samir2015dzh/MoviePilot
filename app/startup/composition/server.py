"""
MoviePilot Server 应用服务的宿主组合根。
"""

from app.adapters.external.server import (
    MoviePilotServerHelper,
    configure_server_application_services,
    reset_server_application_services,
)
from app.application.configuration import get_configured_system_config
from app.application.server.report import ServerReportService
from app.schemas.types import SystemConfigKey


def configure_server_services() -> None:
    """
    构造并登记中心服务插件上报用例，构造阶段不执行外部请求。
    """
    configure_server_application_services(
        report_service=ServerReportService(
            config_reader=lambda key: get_configured_system_config().get(key),
            config_writer=lambda key, value: get_configured_system_config().set(key, value),
            async_config_writer=lambda key, value: get_configured_system_config().async_set(key, value),
            installed_plugins_provider=lambda: (
                get_configured_system_config().get(SystemConfigKey.UserInstalledPlugins) or []
            ),
            plugin_report_sender=MoviePilotServerHelper.plugin_install_report,
            async_plugin_report_sender=MoviePilotServerHelper.async_plugin_install_report,
            repo_url_sanitizer=MoviePilotServerHelper.sanitize_plugin_repo_url,
        ),
    )


def reset_server_services() -> None:
    """
    撤销当前 lifespan 发布的中心服务插件上报用例。
    """
    reset_server_application_services()
