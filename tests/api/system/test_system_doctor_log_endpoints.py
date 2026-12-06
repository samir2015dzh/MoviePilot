"""
``system.doctor`` 与 ``system.log.read`` 端点：只读诊断的详情裁剪与日志尾部读取的错误信封。
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.endpoints import system as system_endpoint

_REPORT = {
    "schema_version": 1,
    "status": "warning",
    "generated_at": "2026-12-06T00:00:00+00:00",
    "version": "v3-test",
    "environment": {"platform": "linux"},
    "summary": {"warning": 1},
    "findings": [{
        "id": "config.example",
        "severity": "warning",
        "status": "warning",
        "title": "示例问题",
        "detail": "详细说明",
        "recommendation": "建议操作",
        "context": {"path": "/config"},
        "fixable": False,
        "fixed": False,
        "affects_report_status": True,
    }],
}


@pytest.fixture
def client(monkeypatch, tmp_path):
    """
    只挂载系统路由，管理员依赖直接放行，日志目录指向临时目录。
    """
    (tmp_path / "moviepilot.log").write_text(
        "\n".join([
            "【INFO】2026-12-06 10:00:00 [a] - 启动完成",
            "【ERROR】2026-12-06 10:00:01 [b] - 整理失败：示例",
            "【WARNING】2026-12-06 10:00:02 [c] - 磁盘空间不足",
        ]) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(system_endpoint, "get_runtime_settings", lambda: {"LOG_PATH": str(tmp_path)})
    deep_calls: list[bool] = []

    def _fake_doctor(deep: bool) -> dict:
        deep_calls.append(deep)
        return _REPORT

    monkeypatch.setattr(system_endpoint, "_run_doctor_report", _fake_doctor)
    app = FastAPI()
    app.include_router(system_endpoint.router, prefix="/api/v1/system")
    app.dependency_overrides[system_endpoint.get_current_active_superuser_async] = lambda: object()
    with TestClient(app) as test_client:
        test_client.deep_calls = deep_calls
        yield test_client


def test_doctor_report_returns_details_or_compact_findings(client) -> None:
    """
    默认返回完整发现项；include_details=false 时省略 detail、recommendation 与 context。
    """
    full = client.get("/api/v1/system/doctor")
    assert full.status_code == 200
    assert full.json()["data"]["findings"][0]["detail"] == "详细说明"

    compact = client.get("/api/v1/system/doctor", params={"deep": "true", "include_details": "false"})
    finding = compact.json()["data"]["findings"][0]
    assert set(finding) == {"id", "severity", "status", "title", "fixable", "fixed", "affects_report_status"}
    assert compact.json()["data"]["summary"] == {"warning": 1}
    assert client.deep_calls == [False, True]


def test_log_read_filters_by_level_and_keyword(client) -> None:
    """
    按级别与关键字筛选日志尾部记录。
    """
    response = client.get("/api/v1/system/logs/read", params={"level": "ERROR,WARNING", "keyword": "整理"})
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    data = body["data"]
    assert data["levels"] == ["ERROR", "WARNING"]
    assert data["returned_records"] == 1
    assert "整理失败" in data["content"]
    assert "启动完成" not in data["content"] and "磁盘空间不足" not in data["content"]


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"logfile": "missing.log"}, "日志文件不存在"),
        ({"logfile": "../secret.log"}, ""),
        ({"logfile": "moviepilot.txt"}, ""),
    ],
)
def test_log_read_rejects_missing_or_unsafe_files(client, params, message) -> None:
    """
    不存在、越界或非 .log 文件返回失败信封，不读取日志目录之外的内容。
    """
    response = client.get("/api/v1/system/logs/read", params=params)
    assert response.status_code == 200
    assert response.json()["success"] is False
    assert message in response.json()["message"]


def test_log_read_validates_tail_bounds(client) -> None:
    """
    tail 超出上限在请求校验阶段拒绝。
    """
    assert client.get("/api/v1/system/logs/read", params={"tail": 0}).status_code == 422
    assert client.get("/api/v1/system/logs/read", params={"tail": system_endpoint.MAX_LOG_TAIL + 1}).status_code == 422
