"""
验证站点资源更新接口与前端约定的请求体和响应结构。
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.context import get_host_runtime
from app.api.dependencies.auth import get_current_active_superuser
from app.api.endpoints import system
from app.application.system import SystemOperationResult
from app.schemas.system import SiteResourceUpdateItem, SiteResourceUpdateStatus


@pytest.fixture
def client_and_service():
    """
    挂载系统路由并注入只返回站点资源状态的系统用例桩。
    """
    status = SiteResourceUpdateStatus(
        auto_update_resource=False,
        updates=[SiteResourceUpdateItem(state="available", version="10", can_update=True)],
    )
    service = Mock()
    service.resource_update_status.return_value = status
    service.check_resource_update.return_value = status
    service.download_resource_update.return_value = SystemOperationResult(True, None, status)
    service.install_resource_update.return_value = SystemOperationResult(True, "restarting")
    app = FastAPI()
    app.include_router(system.router, prefix="/system")
    app.dependency_overrides[get_current_active_superuser] = lambda: SimpleNamespace(id=1)
    app.dependency_overrides[get_host_runtime] = lambda: SimpleNamespace(system=service)
    return TestClient(app), service


@pytest.mark.parametrize("method, path", [("get", "/system/update/status"), ("post", "/system/update/check")])
def test_status_and_check_return_resource_only_shape(client_and_service, method, path):
    """
    状态与检查只返回站点资源条目，不含主程序条目或旧开关字段。
    """
    client, _ = client_and_service
    data = getattr(client, method)(path).json()["data"]
    assert set(data) == {"auto_update_resource", "updates"}
    assert data["auto_update_resource"] is False
    assert [item["type"] for item in data["updates"]] == ["resources"]
    assert "auto_update" not in data["updates"][0]


@pytest.mark.parametrize("body", [None, {}, {"target": "resources"}])
@pytest.mark.parametrize("action", ["download", "install"])
def test_download_and_install_accept_optional_resources_target(client_and_service, action, body):
    """
    下载与安装接受省略请求体或 target=resources。
    """
    client, service = client_and_service
    response = client.post(f"/system/update/{action}", json=body)
    assert response.status_code == 200
    assert response.json()["success"] is True
    getattr(service, f"{action}_resource_update").assert_called_once_with()


@pytest.mark.parametrize("action", ["download", "install"])
def test_download_and_install_reject_program_target(client_and_service, action):
    """
    主程序目标已删除，其他 target 必须在进入用例前被拒绝。
    """
    client, service = client_and_service
    response = client.post(f"/system/update/{action}", json={"target": "app"})
    assert response.status_code == 422
    getattr(service, f"{action}_resource_update").assert_not_called()
