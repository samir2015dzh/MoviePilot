"""
过滤器模块健康检查不应把“无需探测”报成“未启用”。

复现 #7354：运行中的 FilterModule 因 test() 返回 None，被
ModuleManager.test() 按 falsy 结果处理成 (False, "")，健康检查接口
据此返回 success=false，前端显示“未启用”。
"""

import pytest

from app.api.endpoints import module as system_endpoint
from app.modules.filter import FilterModule
from app.runtime.extensions.module.manager import ModuleManager


def test_filter_module_reports_available_without_probing() -> None:
    """
    运行中的过滤器不依赖外部服务、无需探测，健康检查应返回成功。
    """
    manager = ModuleManager()
    assert manager.get_running_module("FilterModule") is not None
    assert manager.test("FilterModule") == (True, "模块无需探测")


def test_filter_module_test_returns_success_directly() -> None:
    """
    过滤器自检应直接返回成功结果，而不是表示“无结论”的 None。
    """
    assert FilterModule().test() == (True, "模块无需探测")


@pytest.mark.parametrize(
    ("error", "expected"),
    [("", (True, "")), ("timeout", (False, "PostgreSQL连接失败：timeout"))],
)
def test_postgresql_module_reports_database_probe(monkeypatch, error, expected) -> None:
    """
    数据库模块总是探测唯一的 PostgreSQL 后端，并把治理服务的结论转成健康检查结果。
    """
    from app.modules import postgresql as postgresql_module

    governance = type("Governance", (), {"test": staticmethod(lambda: error)})()
    monkeypatch.setattr(postgresql_module, "get_database_governance", lambda: governance)
    manager = ModuleManager()
    assert manager.get_running_module("PostgreSQLModule") is not None
    assert manager.test("PostgreSQLModule") == expected


def test_moduletest_endpoint_reports_filter_module_available() -> None:
    """
    健康检查接口对 FilterModule 应返回 success=true。
    """
    response = system_endpoint.moduletest("FilterModule", _="token")
    assert response.success is True
    assert response.message == "模块无需探测"


def test_not_running_module_keeps_old_contract() -> None:
    """
    未运行的模块仍保持旧合同，返回 (False, "")。
    """
    manager = ModuleManager()
    assert manager.get_running_module("UnknownModule") is None
    assert manager.test("UnknownModule") == (False, "")


def test_real_failure_result_still_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    模块 test() 真实返回失败时，管理器应原样透传失败结果。
    """
    manager = ModuleManager()
    monkeypatch.setattr(FilterModule, "test", lambda self: (False, "连接失败"))
    assert manager.test("FilterModule") == (False, "连接失败")


def test_real_success_result_still_passes_through(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    模块 test() 真实返回成功时，管理器应原样透传成功结果。
    """
    manager = ModuleManager()
    monkeypatch.setattr(FilterModule, "test", lambda self: (True, ""))
    assert manager.test("FilterModule") == (True, "")
