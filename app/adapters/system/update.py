"""
站点资源包的后台检查、下载、待安装状态管理与重启前安装。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from app.adapters.system.resource import ResourceHelper, get_resource_versions
from app.foundation.singleton import SingletonClass
from app.foundation.version import compare_version
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting
from app.runtime.thread import ThreadHelper
from app.schemas.system import SiteResourceUpdateItem, SiteResourceUpdateStatus

# 下载中或等待用户确认安装的状态：检查不得覆盖，也无须重复发起检查
_PENDING_STATES = frozenset({"downloading", "ready", "installing"})
# 跨重启持久化的状态字段；当前版本和进度在读取时实时计算
_PERSISTED_FIELDS = (
    "state",
    "version",
    "auth_version",
    "indexer_version",
    "checked_at",
    "downloaded_bytes",
    "total_bytes",
    "error",
    "can_update",
    "can_install",
)
_NATIVE_SUFFIXES = frozenset({".so", ".pyd", ".dylib"})


class SiteResourceUpdateManager(metaclass=SingletonClass):
    """
    持久化站点资源包的更新状态，并保证同一时刻只有一个后台下载任务。
    """

    def __init__(self) -> None:
        """
        初始化状态写入锁、下载任务标记及当前进程已检查的资源清单快照。
        """
        self._lock = threading.RLock()
        self._download_active = False
        self._update_info: tuple[tuple[str, str], dict[str, Any]] | None = None

    @property
    def _root(self) -> Path:
        """
        返回跨重启保留资源包的暂存根目录。
        """
        return Path(get_runtime_setting("TEMP_PATH")) / "site-resource-update"

    @property
    def _state_file(self) -> Path:
        """
        返回更新状态文件路径。
        """
        return self._root / "state.json"

    @property
    def _prepared_file(self) -> Path:
        """
        返回已下载并校验的资源包清单路径。
        """
        return self._root / "prepared.json"

    @property
    def _install_file(self) -> Path:
        """
        返回 Docker 更新 worker 或本地 CLI 重启时消费的安装意图文件路径。
        """
        return self._root / "install.json"

    @property
    def _download_dir(self) -> Path:
        """
        返回资源文件的下载暂存目录。
        """
        return self._root / "resources"

    @property
    def _site_dir(self) -> Path:
        """
        返回当前程序目录中的站点资源目录。
        """
        return Path(get_runtime_setting("ROOT_PATH")) / "app" / "application" / "site"

    @staticmethod
    def _now() -> str:
        """
        返回 UTC ISO 时间戳。
        """
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _default_state() -> dict[str, Any]:
        """
        创建空闲的初始状态。
        """
        return {"state": "idle", "downloaded_bytes": 0, "total_bytes": 0}

    def _read_state(self) -> dict[str, Any]:
        """
        读取持久化状态，忽略缺失、损坏或未知字段。
        """
        state = self._default_state()
        try:
            loaded = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return state
        if isinstance(loaded, dict):
            state.update({key: loaded[key] for key in _PERSISTED_FIELDS if key in loaded})
        return state

    def _persist_state(self, state: dict[str, Any]) -> dict[str, Any]:
        """
        校验并原子替换状态 JSON。
        """
        validated = self._build_status(state).model_dump(include=set(_PERSISTED_FIELDS))
        self._root.mkdir(parents=True, exist_ok=True)
        temporary = self._state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(validated, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self._state_file)
        return validated

    def _write_state(self, **changes: Any) -> dict[str, Any]:
        """
        在锁内合并状态变更并持久化。
        """
        with self._lock:
            state = self._read_state()
            state.update(changes)
            return self._persist_state(state)

    @staticmethod
    def _progress(downloaded: Any, total: Any) -> int:
        """
        将下载字节数转换为 0 到 100 的整数进度。
        """
        try:
            downloaded_value = max(0, int(downloaded))
            total_value = max(0, int(total))
        except (TypeError, ValueError):
            return 0
        if total_value <= 0:
            return 0
        return min(100, int(downloaded_value * 100 / total_value))

    @classmethod
    def _build_status(cls, state: dict[str, Any]) -> SiteResourceUpdateItem:
        """
        补齐当前已加载资源版本和进度，生成站点资源更新条目。
        """
        current_auth, current_indexer = get_resource_versions()
        return SiteResourceUpdateItem.model_validate(
            {
                **state,
                "current_auth_version": current_auth,
                "current_indexer_version": current_indexer,
                "progress": cls._progress(state.get("downloaded_bytes"), state.get("total_bytes")),
            }
        )

    @staticmethod
    def to_status(item: SiteResourceUpdateItem) -> SiteResourceUpdateStatus:
        """
        把站点资源条目包装为对外状态快照，提醒开关实时读取。

        :param item: 站点资源更新条目
        :return: 含提醒开关和唯一站点资源条目的快照
        """
        return SiteResourceUpdateStatus(
            auto_update_resource=get_runtime_setting("AUTO_UPDATE_RESOURCE") is True,
            updates=[item],
        )

    def get_status(self) -> SiteResourceUpdateItem:
        """
        收敛中断的下载及已生效的安装后返回站点资源条目。
        """
        with self._lock:
            state = self._read_state()
            changed = False
            if state.get("state") == "downloading" and not self._download_active:
                state.update(
                    state="failed",
                    error="站点资源包下载因服务重启而中断，请重试",
                    can_update=True,
                    can_install=False,
                )
                changed = True
            elif state.get("state") in {"available", "ready", "installing", "failed"} and self._is_install_applied(state):
                if state.get("state") != "installing":
                    # 手工安装或镜像替换可能先让运行版本达到目标，残留的下载包已无意义。
                    self._discard_prepared()
                state = self._default_state()
                changed = True
            if state.get("state") == "available":
                changed = self._restore_prepared(state) or changed
            if changed:
                self._persist_state(state)
            return self._build_status(state)

    @staticmethod
    def _is_install_applied(state: dict[str, Any]) -> bool:
        """
        判断当前进程已加载的资源版本是否已经达到安装目标。
        """
        current_auth, current_indexer = get_resource_versions()
        checks = []
        if state.get("auth_version"):
            checks.append(compare_version(current_auth, ">=", state["auth_version"]) is True)
        if state.get("indexer_version"):
            checks.append(compare_version(current_indexer, ">=", state["indexer_version"]) is True)
        return bool(checks) and all(checks)

    def _restore_prepared(self, state: dict[str, Any]) -> bool:
        """
        检查结果与已下载且校验完整的资源包版本一致时，直接恢复为可安装。
        """
        prepared = self._read_json(self._prepared_file)
        if not state.get("version") or prepared.get("package_version") != state["version"]:
            return False
        try:
            self._validate_manifest(prepared)
            size = sum(Path(item["path"]).stat().st_size for item in prepared["files"])
        except (OSError, RuntimeError):
            return False
        state.update(
            state="ready",
            downloaded_bytes=size,
            total_bytes=size,
            error=None,
            can_update=False,
            can_install=True,
        )
        return True

    def check_scheduled(self) -> SiteResourceUpdateItem:
        """
        按实时开关检查，避免热重载前的排队任务越过关闭设置。
        """
        if get_runtime_setting("AUTO_UPDATE_RESOURCE") is True:
            self.check()
        return self.get_status()

    def check(self, *, refresh_ready: bool = False) -> SiteResourceUpdateItem:
        """
        检查最新资源包；下载中或待安装时跳过，手动检查可刷新已就绪的旧资源包。

        :param refresh_ready: 是否允许用更新的资源包替换已下载但尚未安装的旧包
        :return: 检查后的更新状态
        """
        current = self.get_status()
        if current.state in _PENDING_STATES and not (refresh_ready and current.state == "ready"):
            return current
        ready_version = current.version if current.state == "ready" else None
        try:
            self._check(ready_version=ready_version)
        # 定时检查不得打扰当前任务
        except Exception as error:  # noqa: BLE001
            logger.warning(f"检查站点资源更新失败：{error}")
            self._write_check_result(
                state="idle",
                checked_at=self._now(),
                error=f"检查站点资源更新失败：{error}",
                can_update=False,
                can_install=False,
            )
        return self.get_status()

    def _check(self, *, ready_version: str | None = None) -> None:
        """
        查询最新资源版本并保留清单快照，供随后下载复用同一个目标。
        """
        current_auth, current_indexer = get_resource_versions()
        info = ResourceHelper().get_update_info(
            auth_version=current_auth,
            indexer_version=current_indexer,
        )
        resource = info or {}
        # 状态与清单快照在同一锁内发布，拒绝过期检查时也不得覆盖在途下载的快照。
        with self._lock:
            accepted = self._write_check_result(
                ready_version=ready_version,
                state="available" if info is not None else "idle",
                version=resource.get("package_version") or None,
                auth_version=resource.get("auth_version"),
                indexer_version=resource.get("indexer_version"),
                checked_at=self._now(),
                downloaded_bytes=0,
                total_bytes=0,
                error=None,
                can_update=info is not None,
                can_install=False,
            )
            if accepted:
                self._update_info = ((current_auth, current_indexer), info) if info is not None else None

    def _write_check_result(self, *, ready_version: str | None = None, **changes: Any) -> bool:
        """
        仅允许更新的检查结果替换请求开始时的待安装资源包，保护交错的下载及安装。

        :return: 检查结果是否写入；调用方仅可为已接受的结果保留下载快照
        """
        with self._lock:
            current = self.get_status()
            if current.state in _PENDING_STATES:
                if (
                    current.state != "ready"
                    or not ready_version
                    or current.version != ready_version
                    or changes.get("state") != "available"
                    or compare_version(str(changes.get("version") or ""), ">", ready_version) is not True
                ):
                    return False
                self._discard_prepared()
            self._write_state(**changes)
            return True

    def start_download(self) -> SiteResourceUpdateItem:
        """
        下载前刷新一次清单并在后台下载可用的资源包，立即返回当前状态。
        """
        with self._lock:
            status = self.get_status()
            if self._download_active or status.state == "installing":
                return status
            status = self.check()
            if status.state != "available":
                return status
            self._prepare_download()
            self._download_active = True
            try:
                ThreadHelper().submit(self._download)
            except RuntimeError as error:
                self._download_active = False
                self._write_state(
                    state="failed",
                    error=f"无法启动站点资源包下载：{error}",
                    can_update=True,
                    can_install=False,
                )
            return self.get_status()

    def _prepare_download(self) -> None:
        """
        清理旧资源包并发布下载中状态。
        """
        self._discard_prepared()
        self._write_state(
            state="downloading",
            downloaded_bytes=0,
            total_bytes=0,
            error=None,
            can_update=False,
            can_install=False,
        )

    def _download(self) -> None:
        """
        在后台线程下载资源包，并把错误沉淀为可查询的失败状态。
        """
        try:
            self._download_files()
        # 后台线程必须沉淀为可查询失败
        except Exception as error:  # noqa: BLE001
            logger.error(f"下载站点资源更新包失败：{error}")
            self._write_state(
                state="failed",
                error=f"下载站点资源更新包失败：{error}",
                can_update=True,
                can_install=False,
            )
        finally:
            with self._lock:
                self._download_active = False

    def _download_files(self) -> None:
        """
        复用与当前状态匹配的检查快照下载资源；无匹配快照时才重读清单。
        """
        current_auth, current_indexer = get_resource_versions()
        helper = ResourceHelper()
        cached = self._update_info
        target = self._read_state()
        info: dict[str, Any] | None
        if cached and cached[0] == (current_auth, current_indexer) and all(
            cached[1].get(info_key) == target.get(state_key)
            for info_key, state_key in (
                ("package_version", "version"),
                ("auth_version", "auth_version"),
                ("indexer_version", "indexer_version"),
            )
        ):
            info = cached[1]
        else:
            info = helper.get_update_info(
                auth_version=current_auth,
                indexer_version=current_indexer,
            )
        if info is None:
            raise RuntimeError("站点资源已是最新版本")
        files = helper.get_download_files(info)
        total = sum(int(item.get("size") or 0) for item in files)
        self._write_state(total_bytes=total)
        downloaded = 0

        def on_progress(delta: int, _file_total: int) -> None:
            """
            把资源文件下载进度映射到持久化状态。
            """
            nonlocal downloaded
            downloaded += delta
            self._write_state(downloaded_bytes=downloaded, total_bytes=total)

        prepared_files = helper.download_files(files, self._download_dir, on_progress)
        self._write_json(
            self._prepared_file,
            {
                "package_version": info.get("package_version"),
                "files": prepared_files,
                "prepared_at": self._now(),
            },
        )
        self._write_state(
            state="ready",
            version=info.get("package_version") or None,
            auth_version=info.get("auth_version"),
            indexer_version=info.get("indexer_version"),
            downloaded_bytes=downloaded,
            total_bytes=max(total, downloaded),
            error=None,
            can_update=False,
            can_install=True,
        )
        logger.info("站点资源包已下载完成，等待用户确认重启")

    def request_install(self) -> tuple[bool, str]:
        """
        资源包校验成功后原子写入安装意图，由宿主发起一次重启。
        """
        with self._lock:
            if self._download_active:
                return False, "站点资源包仍在下载，请等待下载完成"
            status = self.get_status()
            if status.state != "ready":
                return False, "站点资源包尚未下载完成"
            temporary: Path | None = None
            try:
                prepared = self._read_json(self._prepared_file, required=True)
                self._validate_manifest(prepared)
                temporary = self._install_file.with_suffix(f".tmp.{os.getpid()}")
                temporary.write_text(json.dumps(prepared, ensure_ascii=False, indent=2), encoding="utf-8")
                self._write_state(state="installing", can_install=False, error=None)
                # 安装意图是事务提交点，必须在状态写入之后才对重启流程可见。
                temporary.replace(self._install_file)
                return True, "站点资源包已就绪，正在重启安装"
            except (OSError, RuntimeError, json.JSONDecodeError) as error:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
                self._write_state(state="failed", error=str(error), can_update=True, can_install=False)
                return False, str(error)

    def cancel_install(self, reason: str) -> None:
        """
        重启请求失败时撤销安装意图，避免下次普通启动意外安装。
        """
        with self._lock:
            self._install_file.unlink(missing_ok=True)
            if self._read_state().get("state") == "installing":
                self._write_state(state="ready", error=reason, can_update=False, can_install=True)

    def has_pending_install(self) -> bool:
        """
        判断是否存在等待重启流程消费的安装意图。
        """
        return self._install_file.is_file()

    def apply_prepared_update(self) -> tuple[bool, str]:
        """
        在服务进程停止后把已确认的资源包替换到站点资源目录。

        Docker 由 root 更新 worker 调用，本地部署由 CLI 重启流程调用。

        :return: 是否安装成功及结果说明
        """
        with self._lock:
            try:
                prepared = self._read_json(self._install_file, required=True)
                self._validate_manifest(prepared)
                self._replace_site_resources(prepared)
            except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as error:
                message = f"站点资源包安装失败：{error}"
                logger.error(message)
                self._mark_install_failed(message)
                return False, message
            try:
                self._discard_prepared()
                self._install_file.unlink(missing_ok=True)
            except OSError as error:
                # 资源已经替换成功，清单清理失败不能阻止重启加载新资源。
                logger.warning(f"站点资源已安装，但清理下载清单失败：{error}")
            return True, "站点资源包已安装"

    def _mark_install_failed(self, message: str) -> None:
        """
        记录安装失败并撤销本次安装意图，保留下载包供重试。
        """
        try:
            self._install_file.unlink(missing_ok=True)
        except OSError as error:
            logger.warning(f"清理站点资源安装清单失败：{error}")
        try:
            self._write_state(state="failed", error=message, can_update=True, can_install=False)
        # 失败路径不得遮蔽原始安装错误
        except Exception as error:  # noqa: BLE001
            logger.error(f"记录站点资源安装失败状态失败：{error}")

    @staticmethod
    def _remove_path(path: Path) -> None:
        """
        删除安装事务中的文件或目录。
        """
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.exists() or path.is_symlink():
            path.unlink()

    def _replace_site_resources(self, prepared: dict[str, Any]) -> None:
        """
        在暂存副本中替换资源文件后整体切换站点资源目录，失败时恢复旧目录。

        Docker 镜像层目录无法直接重命名，因此先复制完整备份再移除原目录。
        """
        site_dir = self._site_dir
        site_dir.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".moviepilot-resource-update-", dir=str(site_dir.parent)) as temp:
            stage_dir = Path(temp) / "site"
            if site_dir.is_dir():
                shutil.copytree(site_dir, stage_dir, symlinks=True)
            else:
                stage_dir.mkdir()
            for path in stage_dir.iterdir():
                # 只保留与资源包匹配的原生扩展，避免旧 Python ABI 的扩展残留。
                if path.is_file() and path.name.startswith("sites.") and path.suffix in _NATIVE_SUFFIXES:
                    path.unlink()
            for item in prepared["files"]:
                name = Path(str(item.get("name") or ""))
                if name.name != str(name):
                    raise RuntimeError("站点资源文件名不安全")
                shutil.copy2(str(item["path"]), stage_dir / name)
            backup_dir = site_dir.with_name(f"{site_dir.name}.__prepared_previous__")
            self._remove_path(backup_dir)
            if site_dir.exists() or site_dir.is_symlink():
                shutil.copytree(site_dir, backup_dir, symlinks=True)
            try:
                self._remove_path(site_dir)
                stage_dir.replace(site_dir)
            except OSError:
                if backup_dir.exists():
                    self._remove_path(site_dir)
                    backup_dir.replace(site_dir)
                raise
            self._remove_path(backup_dir)

    def _discard_prepared(self) -> None:
        """
        删除已下载的资源包清单及暂存文件。
        """
        self._prepared_file.unlink(missing_ok=True)
        if self._download_dir.is_dir():
            for path in self._download_dir.iterdir():
                if path.is_file():
                    path.unlink()

    def _validate_manifest(self, prepared: dict[str, Any]) -> None:
        """
        校验资源包是当前平台的完整文件集合，且文件只来自暂存目录并与摘要一致。
        """
        files = prepared.get("files")
        if not isinstance(files, list) or not files:
            raise RuntimeError("站点资源更新清单为空")
        if not all(isinstance(item, dict) for item in files):
            raise RuntimeError("站点资源更新清单格式无效")
        expected_names = set(ResourceHelper._get_needed_files())
        actual_names = {str(item.get("name") or "") for item in files}
        if len(files) != len(expected_names) or actual_names != expected_names:
            raise RuntimeError("站点资源更新清单不是当前平台的完整资源包")
        root = self._root.resolve()
        for item in files:
            path = Path(str(item.get("path") or ""))
            try:
                path.resolve().relative_to(root)
            except ValueError as error:
                raise RuntimeError("站点资源文件路径不安全") from error
            if not path.is_file() or self._sha256(path) != item.get("sha256"):
                raise RuntimeError(f"站点资源文件校验失败：{item.get('name')}")

    @staticmethod
    def _read_json(path: Path, *, required: bool = False) -> dict[str, Any]:
        """
        读取 JSON 对象文件。

        :param required: 文件必须存在且为对象；否则缺失或损坏时返回空对象
        :raises OSError: required 为真且文件不可读
        :raises RuntimeError: required 为真且内容不是对象
        """
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            if required:
                raise
            return {}
        if not isinstance(payload, dict):
            if required:
                raise RuntimeError("站点资源更新清单格式无效")
            return {}
        return payload

    def _write_json(self, path: Path, payload: dict[str, Any]) -> None:
        """
        原子写入 JSON 对象文件。
        """
        self._root.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".tmp.{os.getpid()}")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)

    @staticmethod
    def _sha256(path: Path) -> str:
        """
        计算文件 SHA256。
        """
        digest = hashlib.sha256()
        with path.open("rb") as file_handle:
            for chunk in iter(lambda: file_handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()


site_resource_update_manager = SiteResourceUpdateManager()
