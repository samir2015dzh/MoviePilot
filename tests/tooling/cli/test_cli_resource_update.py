"""
本地 CLI 重启流程与 Docker 内部入口安装站点资源包的回归测试。
"""

from __future__ import annotations

import subprocess
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from app import cli as cli_module
from app.adapters.system.update import site_resource_update_manager
from app.runtime.state import SystemHelper


@pytest.mark.parametrize("command", ["start", "restart"])
def test_service_start_never_applies_updates(command):
    """
    普通启动和重启都不读取或安装站点资源包。
    """
    result = {"runtime": {"port": 3001}, "process": SimpleNamespace(pid=123), "started": True, "health": {}}
    with patch.object(cli_module, "_ensure_frontend_not_running_alone"), patch.object(
        cli_module, "_start_backend_service", return_value=result
    ), patch.object(cli_module, "_start_frontend_service", return_value=result), patch.object(
        cli_module, "_stop_backend_service"
    ), patch.object(cli_module, "_stop_frontend_service"), patch.object(
        cli_module, "_apply_pending_resource_update"
    ) as update:
        response = CliRunner().invoke(cli_module.cli, [command])
    assert response.exit_code == 0, response.output
    update.assert_not_called()


def test_confirmed_update_runs_between_stop_and_start():
    """
    系统确认的资源安装在停止服务后、启动后端前执行。
    """
    calls = []
    with patch.object(
        cli_module, "_stop_frontend_service", side_effect=lambda **_: calls.append("stop_frontend")
    ), patch.object(
        cli_module, "_stop_backend_service", side_effect=lambda **_: calls.append("stop_backend")
    ), patch.object(
        cli_module, "_apply_pending_resource_update", side_effect=lambda: calls.append("update")
    ), patch.object(
        cli_module,
        "_start_backend_service",
        side_effect=lambda **_: calls.append("start_backend") or {"runtime": {"port": 3001}},
    ), patch.object(cli_module, "_start_frontend_service", return_value={"runtime": {"port": 3000}}):
        response = CliRunner().invoke(cli_module.cli, ["restart", "--apply-update"])
    assert response.exit_code == 0, response.output
    assert calls == ["stop_frontend", "stop_backend", "update", "start_backend"]


@pytest.mark.parametrize("pending", [False, True])
def test_restart_helper_only_applies_confirmed_updates(monkeypatch, tmp_path, pending):
    """
    内部重启助手只在存在站点资源安装清单时传递安装选项。
    """
    manifest = tmp_path / "install.json"
    if pending:
        manifest.touch()
    monkeypatch.setattr(SystemHelper, "_SystemHelper__resource_install_manifest", manifest)
    monkeypatch.setattr(SystemHelper, "_SystemHelper__local_restart_log_file", tmp_path / "restart.log")
    with patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=123)) as spawn:
        SystemHelper._spawn_local_restart_helper()
    helper_code = spawn.call_args.args[0][2]
    with patch.object(time, "sleep"), patch.object(subprocess, "run") as run:
        exec(helper_code, {})
    assert ("--apply-update" in run.call_args.args[0]) is pending


def test_pending_resource_update_skips_without_install_intent():
    """
    没有安装意图时不触碰站点资源目录。
    """
    with patch.object(site_resource_update_manager, "has_pending_install", return_value=False), patch.object(
        site_resource_update_manager, "apply_prepared_update"
    ) as apply:
        cli_module._apply_pending_resource_update()
    apply.assert_not_called()


@pytest.mark.parametrize(("success", "expected"), [(True, "站点资源包已安装"), (False, "继续使用当前资源启动")])
def test_pending_resource_update_reports_result(capsys, success, expected):
    """
    安装成功输出结果，失败只告警并继续启动。
    """
    message = "站点资源包已安装" if success else "站点资源包安装失败：校验失败"
    with patch.object(site_resource_update_manager, "has_pending_install", return_value=True), patch.object(
        site_resource_update_manager, "apply_prepared_update", return_value=(success, message)
    ) as apply:
        cli_module._apply_pending_resource_update()
    apply.assert_called_once_with()
    assert expected in capsys.readouterr().out


@pytest.mark.parametrize(
    ("docker", "result", "exit_code", "output"),
    [
        (False, None, 1, "仅 Docker 更新 worker 可以执行该操作"),
        (True, (True, "站点资源包已安装"), 0, "站点资源包已安装"),
        (True, (False, "站点资源包安装失败：清单缺失"), 1, "站点资源包安装失败：清单缺失"),
    ],
)
def test_docker_worker_command_applies_resource_update(docker, result, exit_code, output):
    """
    隐藏入口只允许 Docker worker 调用，并以退出码反映安装结果。
    """
    with patch("app.foundation.environment.is_docker", return_value=docker), patch.object(
        site_resource_update_manager, "apply_prepared_update", return_value=result
    ) as apply:
        response = CliRunner().invoke(cli_module.cli, ["apply-resource-update"])
    assert response.exit_code == exit_code
    assert output in response.output
    assert apply.called is docker
