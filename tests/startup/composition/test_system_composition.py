"""
System API 生产组合根中 MoviePilot Server 端口的投影测试。
"""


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
