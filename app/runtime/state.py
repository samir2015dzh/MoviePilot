"""
系统、工作流和整理任务的停止状态兼容门面。
"""

import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Optional, Tuple

import psutil

from app.foundation.environment import is_docker, is_frozen, is_windows
from app.runtime.log import logger
from app.runtime.reload import ConfigReloadMixin
from app.runtime.settings import get_runtime_setting


class SystemHelper(ConfigReloadMixin):
    """
    系统工具类，提供系统相关的操作和判断。
    """
    CONFIG_WATCH = {
        "DEBUG",
        "LOG_LEVEL",
        "LOG_MAX_FILE_SIZE",
        "LOG_BACKUP_COUNT",
        "LOG_FILE_FORMAT",
        "LOG_CONSOLE_FORMAT",
    }

    __system_flag_file = "/var/log/nginx/__moviepilot__"
    __local_backend_runtime_file = (
        get_runtime_setting('TEMP_PATH') / "moviepilot.runtime.json"
    )
    __local_restart_log_file = (
        get_runtime_setting('LOG_PATH') / "moviepilot.restart.stdout.log"
    )
    # 站点资源安装意图，由资源更新状态机写入、重启流程消费
    __resource_install_manifest = (
        get_runtime_setting('TEMP_PATH') / "site-resource-update/install.json"
    )
    __supervisor_config = Path("/etc/supervisor/supervisord.conf")
    __supervisorctl = Path("/usr/bin/supervisorctl")
    __supervisor_socket = Path("/run/moviepilot/supervisor.sock")
    __supervisor_update_worker = "moviepilot-update-worker"

    def on_config_changed(self) -> None:
        """
        配置变化后重新应用日志设置。
        """
        logger.update_loggers()

    def get_reload_name(self) -> str:
        """
        返回配置重载日志使用的组件名称。
        """
        return "日志设置"

    @staticmethod
    def can_restart() -> bool:
        """
        判断当前部署是否具备宿主无关的进程重启能力。
        """
        return (
            (
                is_docker()
                and SystemHelper.__supervisor_config.exists()
                and SystemHelper.__supervisorctl.exists()
                and SystemHelper.__supervisor_socket.exists()
            )
            or SystemHelper._is_local_cli_managed()
            or (is_windows() and not is_frozen())
        )

    @staticmethod
    def _load_runtime_file(path: Path) -> Optional[dict[str, object]]:
        """
        安全读取本地进程运行状态文件。
        """
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _is_local_cli_managed() -> bool:
        """
        判断当前进程是否由本地 CLI 运行状态文件管理。
        """
        runtime = SystemHelper._load_runtime_file(SystemHelper.__local_backend_runtime_file)
        if not runtime:
            return False

        pid = runtime.get("pid")
        create_time = runtime.get("create_time")
        if not pid or not isinstance(pid, (str, int, float)):
            return False

        try:
            pid = int(pid)
        except (TypeError, ValueError, OverflowError):
            return False

        if pid != os.getpid():
            return False

        if create_time is None:
            return True
        if not isinstance(create_time, (str, int, float)):
            return False

        try:
            current_process = psutil.Process(os.getpid())
            started_at: float = current_process.create_time()
            return abs(started_at - float(create_time)) <= 2
        except (psutil.Error, TypeError, ValueError):
            return False

    @staticmethod
    def _spawn_local_restart_helper() -> None:
        """
        启动脱离当前进程的本地 CLI 重启助手。
        """
        apply_update = SystemHelper.__resource_install_manifest.is_file()
        helper_code = (
            "import os, subprocess, sys, time;"
            "time.sleep(1.0);"
            "cmd=[sys.executable, '-m', 'app.cli', 'restart', '--force', '--stop-timeout', '30', '--start-timeout', '60'];"
            f"cmd.extend({['--apply-update'] if apply_update else []!r});"
            "subprocess.run(cmd, cwd=os.environ.get('MOVIEPILOT_ROOT'), env=os.environ.copy(), check=False)"
        )
        env = os.environ.copy()
        root_path = get_runtime_setting('ROOT_PATH')
        env["MOVIEPILOT_ROOT"] = str(root_path)
        env["PYTHONUNBUFFERED"] = "1"

        SystemHelper.__local_restart_log_file.parent.mkdir(parents=True, exist_ok=True)
        with SystemHelper.__local_restart_log_file.open("a", encoding="utf-8") as log_handle:
            kwargs = {
                "cwd": str(root_path),
                "stdout": log_handle,
                "stderr": subprocess.STDOUT,
                "stdin": subprocess.DEVNULL,
                "close_fds": True,
                "env": env,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            else:
                kwargs["start_new_session"] = True
            process = subprocess.Popen([sys.executable, "-c", helper_code], **kwargs)
        logger.info(f"已创建本地 CLI 重启任务，辅助进程 PID: {process.pid}")

    @staticmethod
    def _schedule_supervisor_restart() -> None:
        """
        延迟只重启 Nginx 和后端，避免按需启动的资源更新 worker 被普通重启拉起。
        """
        SystemHelper._schedule_supervisor_command(
            "restart", ("moviepilot-nginx", "moviepilot-backend")
        )

    @staticmethod
    def _schedule_supervisor_command(
        action: str, target: Optional[str | tuple[str, ...]] = None
    ) -> None:
        """
        延迟调用本地 supervisor 控制命令，确保重启接口有机会完成响应。
        """
        def run_command() -> None:
            """
            执行已选定的 supervisor 操作并记录启动失败。
            """
            command = [
                str(SystemHelper.__supervisorctl),
                "-c",
                str(SystemHelper.__supervisor_config),
                action,
            ]
            if target is not None:
                if isinstance(target, str):
                    command.append(target)
                else:
                    command.extend(target)
            try:
                subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    start_new_session=True,
                )
            except OSError as err:
                logger.error(f"调用 supervisor {action} 失败: {err}")

        restart_timer = threading.Timer(0.5, run_command)
        restart_timer.daemon = True
        restart_timer.start()

    @staticmethod
    def _windows_restart() -> tuple[bool, str]:
        """
        执行Windows重启操作。
        """
        def cmd(command: list[str]) -> Tuple[bool, str]:
            """
            通过 Windows 命令解释器执行重启命令。
            """
            try:
                subprocess.run(command, shell=True)
                return True, ""
            except Exception as error:
                return False, f"cmd命令{command}执行失败.原因:{str(error)}"

        mp_exe = str(Path(__file__).parents[3].parent / "MoviePilot-V3.exe")
        if not Path(mp_exe).exists():
            return False, f"{mp_exe} 文件不存在, 无法执行重启"
        success, message = cmd(["start", "", mp_exe, "-c", "restart"])
        if not success:
            return False, message
        return True, ""

    @staticmethod
    def restart() -> Tuple[bool, str]:
        """
        执行当前部署支持的受管重启流程。
        """
        if not is_frozen() and is_windows():
            success, message = SystemHelper._windows_restart()
            return success, message
        if not is_docker():
            if not SystemHelper._is_local_cli_managed():
                return False, "当前实例不是由 moviepilot CLI 启动，无法执行内建重启！"
            try:
                SystemHelper._spawn_local_restart_helper()
                # 复用与 Docker 相同的优雅退出路径，确保当前后端进程真正结束。
                os.kill(os.getpid(), signal.SIGTERM)
                return True, ""
            except Exception as err:
                logger.error(f"本地 CLI 重启失败: {str(err)}")
                return False, f"本地 CLI 重启失败：{str(err)}"

        if not (
            SystemHelper.__supervisor_config.exists()
            and SystemHelper.__supervisorctl.exists()
            and SystemHelper.__supervisor_socket.exists()
        ):
            return False, "容器内 supervisor 未安装"
        if SystemHelper.__resource_install_manifest.is_file():
            logger.info("检测到已确认的站点资源包，请求 root 更新 worker 替换站点资源")
            SystemHelper._schedule_supervisor_command(
                "start", SystemHelper.__supervisor_update_worker
            )
        else:
            logger.info("请求容器内 supervisor 重启前后端服务")
            SystemHelper._schedule_supervisor_restart()
        return True, ""

    def set_system_modified(self) -> None:
        """
        设置系统已修改标志。
        """
        try:
            if is_docker():
                Path(self.__system_flag_file).touch(exist_ok=True)
        except Exception as e:
            print(f"设置系统修改标志失败: {str(e)}")

    def is_system_reset(self) -> bool:
        """
        检查系统是否已被重置。

        :return: 如果系统已重置，返回 True；否则返回 False
        """
        if is_docker():
            return not Path(self.__system_flag_file).exists()
        return False
