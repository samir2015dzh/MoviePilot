"""
System API 生产组合根中 MoviePilot Server 端口的投影测试。
"""

from unittest.mock import AsyncMock

import pytest

import app.startup.composition.system as system_composition


@pytest.mark.asyncio
@pytest.mark.parametrize("is_admin", [True, False])
async def test_server_info_user_global_projects_uuid_and_share_permission(monkeypatch, is_admin) -> None:
    """
    全局用户设置只合并实例 UUID 与订阅共享管理权限，不附带其他服务端功能字段。

    :param monkeypatch: pytest 提供的属性替换工具
    :param is_admin: 服务端权限是否允许管理共享订阅
    """
    helper = system_composition.MoviePilotServerHelper
    admin_lookup = AsyncMock(return_value=is_admin)
    monkeypatch.setattr(helper, "async_is_admin_user", admin_lookup)
    monkeypatch.setattr(helper, "get_user_uuid", lambda: "instance-uuid")

    result = await system_composition._ServerInfoAdapter().user_global()

    assert result == {"USER_UNIQUE_ID": "instance-uuid", "SUBSCRIBE_SHARE_MANAGE": is_admin}
    admin_lookup.assert_awaited_once_with()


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
