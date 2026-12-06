"""
验证系统模块接口输出的简体中文界面文本。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from app.api.endpoints import module as system_endpoint


class _FakeModuleManager:
    """
    提供 system 模块接口测试所需的最小模块管理器。
    """

    def list_enabled_specs(self) -> tuple:
        """
        返回当前配置下的 manifest 元数据视图。
        """
        return (
            SimpleNamespace(id="DoubanModule", metadata={"name": "豆瓣"}),
        )

    def list_switchable_specs(self) -> tuple:
        """
        返回后端声明的可手动开关模块。
        """
        return (
            SimpleNamespace(id="DoubanModule", metadata={"name": "豆瓣"}),
        )

    def test(self, moduleid: str) -> tuple[bool, str]:
        """
        返回模块测试结果
        """
        return False, "模块不支持测试"


def test_system_modulelist_keeps_chinese_name_and_adds_display_name():
    """
    模块列表接口应保留旧中文字段，并按界面文本表补充显示名称。
    """
    with patch.object(system_endpoint, "get_module_manager", return_value=_FakeModuleManager()):
        response = system_endpoint.modulelist(_="token")

    module = response.data["modules"][0]
    assert module["id"] == "DoubanModule"
    assert module["name"] == "豆瓣"
    assert module["name_i18n"] == "豆瓣"
    assert module["name_key"] == "system.modules.DoubanModule.name"


def test_system_moduletest_returns_chinese_message():
    """
    模块测试接口应原样返回简体中文 message。
    """
    with patch.object(system_endpoint, "get_module_manager", return_value=_FakeModuleManager()):
        response = system_endpoint.moduletest("DoubanModule", _="token")

    assert response.success is False
    assert response.message == "模块不支持测试"
    assert not hasattr(response, "message_i18n")


def test_system_module_settings_uses_backend_catalog_and_persisted_switch():
    """
    模块设置接口应返回后端目录，并按持久化开关计算状态。
    """
    class _FakeRuntimeSettings:
        """
        提供模块设置接口所需的最小运行配置读取器。
        """

        @staticmethod
        def get(key: str, default=None):
            """
            返回测试用的模块开关映射。
            """
            if key == "MODULE_ENABLE":
                return {"DoubanModule": False}
            return default

    with (
        patch.object(system_endpoint, "get_module_manager", return_value=_FakeModuleManager()),
        patch.object(system_endpoint, "get_runtime_settings", return_value=_FakeRuntimeSettings()),
    ):
        response = asyncio.run(system_endpoint.module_settings(_="admin"))

    assert response.data["modules"] == [
        {
            "id": "DoubanModule",
            "name": "豆瓣",
            "name_i18n": "豆瓣",
            "name_key": "system.modules.DoubanModule.name",
            "description_i18n": "电影和电视剧识别、搜索及详情页使用的豆瓣数据源。",
            "description_key": "system.modules.DoubanModule.description",
            "enabled": False,
        }
    ]
