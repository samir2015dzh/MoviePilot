"""
验证本地启动器只把运行命令转交给项目虚拟环境中的 CLI。
"""

import os
import stat
import subprocess
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).resolve().parents[3] / "moviepilot"


def test_runtime_commands_prefer_project_runtime_launcher(tmp_path):
    """
    运行命令优先使用项目 venv 下保留专用身份的 Python 入口。
    """
    root = tmp_path / "moviepilot"
    root.mkdir()
    launcher = root / "moviepilot"
    launcher.write_text(LAUNCHER.read_text(encoding="utf-8"), encoding="utf-8")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)

    runtime_bin = root / "venv" / "bin"
    runtime_bin.mkdir(parents=True)
    record = tmp_path / "record"
    venv_python = runtime_bin / "python"
    project_runtime_python = runtime_bin / "moviepilot-python"
    for python_path in (venv_python, project_runtime_python):
        python_path.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$0 $*\" > \"$MOVIEPILOT_TEST_RECORD\"\n",
            encoding="utf-8",
        )
        python_path.chmod(python_path.stat().st_mode | stat.S_IXUSR)

    env = os.environ.copy()
    env["PATH"] = "/usr/bin:/bin"
    env["MOVIEPILOT_TEST_RECORD"] = str(record)
    subprocess.run(
        [str(launcher), "doctor"],
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    invocation = record.read_text(encoding="utf-8")
    assert invocation.startswith(f"{project_runtime_python} ")


def _copy_launcher(tmp_path: Path) -> Path:
    """
    把启动器复制到独立程序目录，避免读取真实仓库的虚拟环境。
    """
    root = tmp_path / "moviepilot"
    root.mkdir()
    launcher = root / "moviepilot"
    launcher.write_text(LAUNCHER.read_text(encoding="utf-8"), encoding="utf-8")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
    return launcher


@pytest.mark.parametrize("arguments", [("update",), ("install", "deps"), ("setup",)])
def test_removed_bootstrap_commands_are_not_handled_by_launcher(tmp_path, arguments):
    """
    已删除的安装与更新命令不再由启动器处理，只按普通运行命令转交 CLI。
    """
    launcher = _copy_launcher(tmp_path)
    python = launcher.parent / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    record = tmp_path / "record"
    python.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" > \"$MOVIEPILOT_TEST_RECORD\"\n", encoding="utf-8")
    python.chmod(python.stat().st_mode | stat.S_IXUSR)
    env = {**os.environ, "PATH": "/usr/bin:/bin", "MOVIEPILOT_TEST_RECORD": str(record),
           "CONFIG_DIR": str(tmp_path / "config")}
    subprocess.run([str(launcher), *arguments], env=env, check=True, capture_output=True, text=True)
    assert record.read_text(encoding="utf-8").strip() == " ".join(("-m", "app.cli", *arguments))


def test_launcher_requires_project_venv_and_shows_help_without_it(tmp_path):
    """
    缺少项目虚拟环境时帮助仍可用，运行命令明确失败。
    """
    launcher = _copy_launcher(tmp_path)
    env = {**os.environ, "PATH": "/usr/bin:/bin", "CONFIG_DIR": str(tmp_path / "config")}
    shown = subprocess.run([str(launcher), "help"], env=env, capture_output=True, text=True, check=True)
    assert "moviepilot start|stop|restart" in shown.stdout
    assert "update" not in shown.stdout
    missing = subprocess.run([str(launcher), "status"], env=env, capture_output=True, text=True, check=False)
    assert missing.returncode == 1
    assert f"未找到项目虚拟环境：{launcher.parent}/venv" in missing.stderr
