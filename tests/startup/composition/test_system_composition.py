"""
System API 生产组合根中 MoviePilot Server 端口的投影测试。
"""

from unittest.mock import AsyncMock

import pytest

import app.startup.composition.system as system_composition


@pytest.mark.asyncio
async def test_server_info_user_global_projects_instance_uuid(monkeypatch) -> None:
    """
    全局用户设置只投影实例 UUID，不再查询服务端共享管理权限。

    :param monkeypatch: pytest 提供的属性替换工具
    """
    helper = system_composition.MoviePilotServerHelper
    monkeypatch.setattr(helper, "get_user_uuid", lambda: "instance-uuid")

    result = await system_composition._ServerInfoAdapter().user_global()

    assert result == {"USER_UNIQUE_ID": "instance-uuid"}


@pytest.mark.asyncio
async def test_server_info_usage_reads_server_statistic(monkeypatch) -> None:
    """
    安装统计直接转发 MoviePilot Server 的异步统计查询结果。

    :param monkeypatch: pytest 提供的属性替换工具
    """
    usage = AsyncMock(return_value={"count": 3})
    monkeypatch.setattr(system_composition.MoviePilotServerHelper, "async_get_usage_statistic", usage)

    assert await system_composition._ServerInfoAdapter().usage() == {"count": 3}
    usage.assert_awaited_once_with()
