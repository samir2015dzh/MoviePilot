"""
站点资源包后台检查、下载、待安装状态及重启前安装的状态机测试。
"""

from __future__ import annotations

import errno
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from app.adapters.system import update as update_module

NEEDED_FILES = ["user.sites.v3.bin", "sites.cpython-test.so"]
FILE_CONTENTS = {"user.sites.v3.bin": b"new-index", "sites.cpython-test.so": b"new-native"}


@dataclass
class _Environment:
    """
    隔离的运行时设置、已加载资源版本及伪造资源仓库。

    :param settings: get_runtime_setting 读取的设置
    :param versions: 当前进程已加载的认证与索引资源版本
    :param helper: 伪造的资源仓库访问器
    """

    settings: dict[str, Any]
    versions: list[str]
    helper: "_FakeResourceHelper"


@dataclass
class _FakeResourceHelper:
    """
    替换资源仓库网络访问，按测试设定返回清单并写入暂存文件。

    :param info: 下一次检查返回的更新信息；None 表示已是最新
    :param check_error: 检查时抛出的异常
    :param download_error: 下载时抛出的异常
    :param checks: 已发生的检查次数
    """

    info: dict[str, Any] | None = None
    check_error: Exception | None = None
    download_error: Exception | None = None
    checks: int = 0
    downloads: list[dict[str, Any]] = field(default_factory=list)

    def __call__(self) -> "_FakeResourceHelper":
        """
        模拟 ResourceHelper() 构造，返回同一个伪造实例。
        """
        return self

    @staticmethod
    def _get_needed_files() -> list[str]:
        """
        返回测试平台需要的完整资源文件集合。
        """
        return list(NEEDED_FILES)

    def get_update_info(self, *, auth_version: str, indexer_version: str) -> dict[str, Any] | None:
        """
        返回预设的更新信息或抛出预设异常。
        """
        self.checks += 1
        if self.check_error is not None:
            raise self.check_error
        return self.info

    def get_download_files(self, info: dict[str, Any]) -> list[dict[str, Any]]:
        """
        返回包含大小的待下载文件列表。
        """
        self.downloads.append(info)
        return [{"name": name, "size": len(content)} for name, content in FILE_CONTENTS.items()]

    def download_files(self, files, destination_dir: Path, on_progress) -> list[dict[str, Any]]:
        """
        把固定内容写入暂存目录并返回带摘要的安装清单。
        """
        if self.download_error is not None:
            raise self.download_error
        destination_dir.mkdir(parents=True, exist_ok=True)
        prepared = []
        for item in files:
            path = destination_dir / item["name"]
            path.write_bytes(FILE_CONTENTS[item["name"]])
            on_progress(item["size"], item["size"])
            prepared.append({"name": item["name"], "path": str(path), "sha256": _sha256(path)})
        return prepared


class _InlineThreadHelper:
    """
    在当前线程同步执行后台任务，便于断言下载结果。
    """

    def submit(self, function):
        """
        立即执行提交的任务。
        """
        function()


class _RejectingThreadHelper:
    """
    模拟线程池已关闭时拒绝提交任务。
    """

    def submit(self, _function):
        """
        拒绝提交任务。
        """
        raise RuntimeError("executor closed")


def _sha256(path: Path) -> str:
    """
    计算测试文件摘要。
    """
    return update_module.SiteResourceUpdateManager._sha256(path)


def _info(version: str = "10", indexer: str = "3.0.10") -> dict[str, Any]:
    """
    构造只更新索引资源的更新信息。
    """
    return {"package_version": version, "auth_version": None, "indexer_version": indexer}


@pytest.fixture
def environment(monkeypatch, tmp_path) -> _Environment:
    """
    把状态目录、程序目录、资源版本、资源仓库和后台线程隔离到测试范围内。
    """
    env = _Environment(
        settings={
            "TEMP_PATH": tmp_path / "config" / "temp",
            "ROOT_PATH": tmp_path / "app",
            "AUTO_UPDATE_RESOURCE": True,
        },
        versions=["3.0.1", "3.0.9"],
        helper=_FakeResourceHelper(),
    )
    monkeypatch.setattr(update_module, "get_runtime_setting", lambda key: env.settings[key])
    monkeypatch.setattr(update_module, "get_resource_versions", lambda: tuple(env.versions))
    monkeypatch.setattr(update_module, "ResourceHelper", env.helper)
    monkeypatch.setattr(update_module, "ThreadHelper", _InlineThreadHelper)
    return env


@pytest.fixture
def manager(environment) -> update_module.SiteResourceUpdateManager:
    """
    创建不共享单例状态的资源更新管理器。
    """
    instance = object.__new__(update_module.SiteResourceUpdateManager)
    instance.__init__()
    return instance


def _prepare_ready(manager, version: str = "10") -> dict[str, Any]:
    """
    写入一个已下载、校验完整的资源包和对应的 ready 状态。
    """
    files = []
    manager._download_dir.mkdir(parents=True, exist_ok=True)
    for name, content in FILE_CONTENTS.items():
        path = manager._download_dir / name
        path.write_bytes(content)
        files.append({"name": name, "path": str(path), "sha256": _sha256(path)})
    prepared = {"package_version": version, "files": files, "prepared_at": "fixture"}
    manager._write_json(manager._prepared_file, prepared)
    manager._write_state(
        state="ready", version=version, indexer_version="3.0.10", can_update=False, can_install=True
    )
    return prepared


def _old_site(manager) -> Path:
    """
    在程序目录写入旧版站点资源和无关文件。
    """
    site = manager._site_dir
    site.mkdir(parents=True)
    (site / "user.sites.v3.bin").write_bytes(b"old-index")
    (site / "sites.cpython-old.so").write_bytes(b"old-native")
    (site / "__init__.py").write_text("keep\n", encoding="utf-8")
    return site


def test_status_defaults_and_reads_live_switch(environment, manager):
    """
    无状态文件时为空闲，提醒开关和当前资源版本实时读取。
    """
    status = manager.get_status()
    assert (status.type, status.state) == ("resources", "idle")
    assert (status.current_auth_version, status.current_indexer_version) == ("3.0.1", "3.0.9")
    wrapped = manager.to_status(status)
    assert wrapped.auto_update_resource is True
    assert wrapped.updates == [status]
    environment.settings["AUTO_UPDATE_RESOURCE"] = False
    assert manager.to_status(manager.get_status()).auto_update_resource is False


def test_corrupted_state_file_falls_back_to_idle(manager):
    """
    状态文件损坏或不是对象时回到空闲状态。
    """
    manager._root.mkdir(parents=True)
    for payload in ("{", "[]"):
        manager._state_file.write_text(payload, encoding="utf-8")
        assert manager.get_status().state == "idle"


@pytest.mark.parametrize(("downloaded", "total", "progress"), [(50, 200, 25), (300, 200, 100), ("x", 1, 0), (1, 0, 0)])
def test_progress_is_bounded(downloaded, total, progress):
    """
    进度始终是 0 到 100 的整数，异常输入按 0 处理。
    """
    assert update_module.SiteResourceUpdateManager._progress(downloaded, total) == progress


@pytest.mark.parametrize("enabled", [False, True])
def test_scheduled_check_respects_live_switch(environment, manager, enabled):
    """
    定时检查只在开关开启时访问资源仓库。
    """
    environment.settings["AUTO_UPDATE_RESOURCE"] = enabled
    environment.helper.info = _info()
    status = manager.check_scheduled()
    assert environment.helper.checks == int(enabled)
    assert status.state == ("available" if enabled else "idle")


def test_check_reports_available_and_latest(environment, manager):
    """
    有更新时可下载，无更新时回到空闲。
    """
    environment.helper.info = _info()
    status = manager.check()
    assert (status.state, status.version, status.indexer_version, status.can_update) == (
        "available", "10", "3.0.10", True,
    )
    environment.helper.info = None
    status = manager.check()
    assert (status.state, status.version, status.can_update) == ("idle", None, False)
    assert status.checked_at


def test_check_failure_is_reported_without_raising(environment, manager):
    """
    检查失败沉淀为错误摘要，不抛给定时任务。
    """
    environment.helper.check_error = RuntimeError("network down")
    status = manager.check()
    assert status.state == "idle"
    assert status.error == "检查站点资源更新失败：network down"


@pytest.mark.parametrize(
    ("refresh_ready", "new_version", "replaced"),
    [(False, "11", False), (True, "10", False), (True, "11", True)],
)
def test_ready_package_is_only_replaced_by_higher_manual_check(
    environment, manager, refresh_ready, new_version, replaced
):
    """
    定时检查保留已下载包；手动检查仅在发现更高版本时替换。
    """
    _prepare_ready(manager)
    environment.helper.info = _info(new_version, "3.0.11")
    status = manager.check(refresh_ready=refresh_ready)
    if replaced:
        assert (status.state, status.version) == ("available", "11")
        assert not manager._prepared_file.exists()
    else:
        assert (status.state, status.version) == ("ready", "10")
        assert manager._prepared_file.exists()


def test_failed_manual_check_keeps_ready_package(environment, manager):
    """
    手动检查失败不得丢弃已下载的资源包。
    """
    _prepare_ready(manager)
    environment.helper.check_error = RuntimeError("timeout")
    status = manager.check(refresh_ready=True)
    assert (status.state, status.can_install) == ("ready", True)


def test_download_prepares_verified_package_and_reuses_check(environment, manager):
    """
    下载复用本次检查快照，完成后写入清单并等待确认安装。
    """
    environment.helper.info = _info()
    status = manager.start_download()
    assert environment.helper.checks == 1
    assert environment.helper.downloads == [_info()]
    assert (status.state, status.can_install, status.progress) == ("ready", True, 100)
    prepared = json.loads(manager._prepared_file.read_text(encoding="utf-8"))
    assert prepared["package_version"] == "10"
    assert sorted(item["name"] for item in prepared["files"]) == sorted(NEEDED_FILES)


def test_download_rechecks_when_snapshot_does_not_match(environment, manager):
    """
    检查快照与待下载目标不一致时重新读取清单。
    """
    environment.helper.info = _info()
    manager.check()
    manager._update_info = (("other", "other"), _info())
    manager._prepare_download()
    manager._write_state(version="10", indexer_version="3.0.10")
    manager._download()
    assert environment.helper.checks == 2
    assert manager.get_status().state == "ready"


def test_download_skips_when_already_latest(environment, manager):
    """
    下载前检查发现已是最新时不发起下载。
    """
    status = manager.start_download()
    assert status.state == "idle"
    assert environment.helper.downloads == []


def test_download_without_update_after_snapshot_fails(environment, manager):
    """
    后台下载时仓库已无更新则记录可重试失败。
    """
    manager._prepare_download()
    manager._download()
    status = manager.get_status()
    assert (status.state, status.can_update) == ("failed", True)
    assert status.error == "下载站点资源更新包失败：站点资源已是最新版本"


def test_download_failure_is_retryable(environment, manager):
    """
    下载异常沉淀为可重试失败并释放下载标记。
    """
    environment.helper.info = _info()
    environment.helper.download_error = OSError("disk full")
    status = manager.start_download()
    assert (status.state, status.can_update, status.can_install) == ("failed", True, False)
    assert status.error == "下载站点资源更新包失败：disk full"
    assert manager._download_active is False


def test_rejected_download_thread_is_reported(monkeypatch, environment, manager):
    """
    线程池拒绝任务时立即记录失败。
    """
    monkeypatch.setattr(update_module, "ThreadHelper", _RejectingThreadHelper)
    environment.helper.info = _info()
    status = manager.start_download()
    assert status.state == "failed"
    assert status.error == "无法启动站点资源包下载：executor closed"
    assert manager._download_active is False


@pytest.mark.parametrize("state", ["installing", "downloading"])
def test_download_request_is_ignored_while_busy(environment, manager, state):
    """
    安装中或下载中不得重复发起下载。
    """
    manager._write_state(state=state, version="10")
    manager._download_active = state == "downloading"
    environment.helper.info = _info("11")
    assert manager.start_download().state == state
    assert environment.helper.checks == 0


def test_interrupted_download_becomes_retryable_failure(manager):
    """
    进程重启后残留的下载中状态收敛为可重试失败。
    """
    manager._write_state(state="downloading", version="10")
    status = manager.get_status()
    assert (status.state, status.can_update) == ("failed", True)
    assert "中断" in status.error


@pytest.mark.parametrize("state", ["ready", "installing", "failed", "available"])
def test_pending_state_clears_after_loaded_version_reaches_target(environment, manager, state):
    """
    已加载资源达到目标版本后清除残留状态；非安装中状态同时删除下载包。
    """
    _prepare_ready(manager)
    manager._write_state(state=state)
    # 与已下载包版本一致的 available 会先恢复为 ready
    assert manager.get_status().state == ("ready" if state == "available" else state)
    environment.versions[1] = "3.0.10"
    status = manager.get_status()
    assert (status.state, status.version, status.indexer_version) == ("idle", None, None)
    assert manager._prepared_file.exists() is (state == "installing")


def test_available_state_restores_matching_prepared_package(manager):
    """
    检查结果与已下载且完整的资源包一致时直接恢复为可安装。
    """
    _prepare_ready(manager)
    manager._write_state(state="available", can_install=False, can_update=True)
    status = manager.get_status()
    assert (status.state, status.can_install, status.can_update) == ("ready", True, False)
    manager._write_state(state="available", version="11")
    assert manager.get_status().state == "available"


def test_available_state_ignores_tampered_prepared_package(manager):
    """
    已下载文件被修改时不能恢复为可安装。
    """
    prepared = _prepare_ready(manager)
    Path(prepared["files"][0]["path"]).write_bytes(b"tampered")
    manager._write_state(state="available")
    assert manager.get_status().state == "available"


def test_request_install_writes_intent(manager):
    """
    已就绪的资源包写入安装意图并进入安装中。
    """
    _prepare_ready(manager)
    success, message = manager.request_install()
    assert (success, message) == (True, "站点资源包已就绪，正在重启安装")
    assert manager.has_pending_install() is True
    assert manager.get_status().state == "installing"


@pytest.mark.parametrize(
    ("active", "expected"),
    [(True, "站点资源包仍在下载，请等待下载完成"), (False, "站点资源包尚未下载完成")],
)
def test_request_install_requires_ready_package(manager, active, expected):
    """
    下载中或未就绪时拒绝安装。
    """
    manager._download_active = active
    assert manager.request_install() == (False, expected)
    assert manager.has_pending_install() is False


def test_request_install_rejects_modified_prepared_package(manager):
    """
    下载包被修改后安装请求失败，且不写入安装意图。
    """
    prepared = _prepare_ready(manager)
    Path(prepared["files"][1]["path"]).write_bytes(b"tampered")
    success, message = manager.request_install()
    assert success is False
    assert "站点资源文件校验失败" in message
    assert manager.has_pending_install() is False
    assert manager.get_status().state == "failed"


def test_cancel_install_returns_prepared_update_to_ready(manager):
    """
    重启请求失败时撤销安装意图，资源包恢复为可安装。
    """
    _prepare_ready(manager)
    manager.request_install()
    manager.cancel_install("restart failed")
    status = manager.get_status()
    assert (status.state, status.can_install, status.error) == ("ready", True, "restart failed")
    assert manager.has_pending_install() is False


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda prepared, _root: prepared.update(files=[]), "清单为空"),
        (lambda prepared, _root: prepared.update(files=["x", "y"]), "格式无效"),
        (lambda prepared, _root: prepared["files"].pop(), "完整资源包"),
        (lambda prepared, root: prepared["files"][0].update(path=str(root.parent / "outside")), "路径不安全"),
    ],
)
def test_manifest_validation_rejects_unsafe_packages(manager, mutate, message):
    """
    只接受当前平台完整、位于暂存目录且摘要一致的资源包。
    """
    prepared = _prepare_ready(manager)
    mutate(prepared, manager._root)
    with pytest.raises(RuntimeError, match=message):
        manager._validate_manifest(prepared)


@pytest.mark.parametrize("payload", ["[]", "{"])
def test_required_manifest_must_be_json_object(manager, payload):
    """
    必需的清单缺失结构时抛出异常，非必需时按空对象处理。
    """
    manager._root.mkdir(parents=True)
    manager._install_file.write_text(payload, encoding="utf-8")
    assert manager._read_json(manager._install_file) == {}
    with pytest.raises((RuntimeError, json.JSONDecodeError)):
        manager._read_json(manager._install_file, required=True)


def test_apply_replaces_site_resources(manager):
    """
    安装替换资源文件、删除旧 ABI 原生扩展并保留目录中的其他文件。
    """
    site = _old_site(manager)
    _prepare_ready(manager)
    manager.request_install()
    assert manager.apply_prepared_update() == (True, "站点资源包已安装")
    assert (site / "user.sites.v3.bin").read_bytes() == b"new-index"
    assert (site / "sites.cpython-test.so").read_bytes() == b"new-native"
    assert not (site / "sites.cpython-old.so").exists()
    assert (site / "__init__.py").read_text(encoding="utf-8") == "keep\n"
    assert not manager._install_file.exists()
    assert not manager._prepared_file.exists()
    assert not list(site.parent.glob("*.__prepared_previous__"))


def test_apply_creates_missing_site_directory(manager):
    """
    程序目录尚无站点资源目录时直接安装完整资源包。
    """
    _prepare_ready(manager)
    manager.request_install()
    assert manager.apply_prepared_update()[0] is True
    assert sorted(path.name for path in manager._site_dir.iterdir()) == sorted(NEEDED_FILES)


@pytest.mark.parametrize("failure", ["backup", "install"])
def test_apply_failure_keeps_old_resources(monkeypatch, manager, failure):
    """
    备份或切换失败时保留旧资源和下载包，并记录可重试失败。
    """
    site = _old_site(manager)
    _prepare_ready(manager)
    manager.request_install()
    original_replace = Path.replace
    original_copytree = update_module.shutil.copytree

    def replace(source, target):
        """
        模拟暂存目录切换失败。
        """
        if failure == "install" and source.parent.name.startswith(".moviepilot-resource-update-"):
            raise OSError(errno.EIO, "install failed")
        return original_replace(source, target)

    def copytree(source, target, *args, **kwargs):
        """
        模拟备份复制失败。
        """
        if failure == "backup" and Path(target).name.endswith(".__prepared_previous__"):
            raise OSError(errno.ENOSPC, "backup failed")
        return original_copytree(source, target, *args, **kwargs)

    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(update_module.shutil, "copytree", copytree)
    success, message = manager.apply_prepared_update()
    assert success is False
    assert message.startswith("站点资源包安装失败：")
    assert (site / "user.sites.v3.bin").read_bytes() == b"old-index"
    assert (site / "sites.cpython-old.so").read_bytes() == b"old-native"
    assert manager._prepared_file.exists()
    assert manager.has_pending_install() is False
    monkeypatch.setattr(Path, "replace", original_replace)
    status = manager.get_status()
    assert (status.state, status.can_update) == ("failed", True)


def test_apply_rejects_unsafe_file_name(manager):
    """
    清单中的文件名不能逃出站点资源目录。
    """
    prepared = _prepare_ready(manager)
    prepared["files"][0]["name"] = "../user.sites.v3.bin"
    with pytest.raises(RuntimeError, match="文件名不安全"):
        manager._replace_site_resources(prepared)


def test_apply_without_intent_fails(manager):
    """
    没有安装意图时安装失败并记录状态。
    """
    success, message = manager.apply_prepared_update()
    assert success is False
    assert manager.get_status().error == message


def test_apply_succeeds_when_cleanup_fails(monkeypatch, manager):
    """
    资源已替换后清理下载包失败只告警，不影响安装结果。
    """
    _prepare_ready(manager)
    manager.request_install()

    def fail_discard():
        """
        模拟清理下载包失败。
        """
        raise OSError("busy")

    monkeypatch.setattr(manager, "_discard_prepared", fail_discard)
    assert manager.apply_prepared_update() == (True, "站点资源包已安装")


def test_install_failure_state_write_error_is_swallowed(monkeypatch, manager):
    """
    记录失败状态本身出错时不得遮蔽原安装错误。
    """

    def fail_write(**_changes):
        """
        模拟状态目录不可写。
        """
        raise OSError("read-only")

    monkeypatch.setattr(manager, "_write_state", fail_write)
    success, message = manager.apply_prepared_update()
    assert success is False
    assert message.startswith("站点资源包安装失败：")
