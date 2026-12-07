"""
验证存储基类供本地与插件存储共用的行为：实例配置读写、增量目录快照与传输进度回调。
"""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.filemanager import storages as storages_module
from app.modules.filemanager.storages import StorageBase, transfer_process
from app.modules.filemanager.storages.local import LocalStorage
from app.schemas.exception import StorageQueryError
from app.schemas.system import StorageConf


class _RecordingStorageHelper:
    """
    记录配置读写的存储配置替身。
    """

    def __init__(self, conf: StorageConf | None) -> None:
        """
        :param conf: get_storage 返回的配置
        """
        self.conf = conf
        self.calls: list[tuple] = []

    def get_storage(self, storage: str) -> StorageConf | None:
        """
        记录读取的实例引用并返回预置配置。
        """
        self.calls.append(("get", storage))
        return self.conf

    def set_storage(self, storage: str, conf: dict) -> None:
        """
        记录写入的实例引用与配置。
        """
        self.calls.append(("set", storage, conf))

    def reset_storage(self, storage: str) -> None:
        """
        记录被清除的实例引用。
        """
        self.calls.append(("reset", storage))


def _storage(conf: StorageConf | None = None, storage_id: str | None = None) -> tuple[LocalStorage, list]:
    """
    构造使用配置替身、记录初始化次数的本地存储实例。
    """
    storage = LocalStorage(storage_id)
    storage.storagehelper = _RecordingStorageHelper(conf)
    inits: list[str] = []
    storage.init_storage = lambda: inits.append("init")
    return storage, inits


def test_storage_reference_and_default_snapshot_hooks():
    """
    显式实例 ID 优先于类型别名；默认快照按目录时间剪枝且不启用严格查询。
    """
    assert LocalStorage("local-2").storage == "local-2"
    assert LocalStorage().storage == "local"
    storage = LocalStorage()
    assert storage.snapshot_check_folder_modtime is True
    assert storage.snapshot_strict_query is False


def test_config_round_trip_uses_bound_instance_and_reinitializes():
    """
    配置读写都指向绑定实例，写入和清除后立即重新初始化；未配置时读取为空字典。
    """
    storage, inits = _storage(StorageConf(id="local-2", type="local", config={"root": "/media"}), "local-2")

    assert storage.get_conf() == {"root": "/media"}
    storage.set_config({"root": "/data"})
    storage.reset_config()

    assert storage.storagehelper.calls == [
        ("get", "local-2"),
        ("set", "local-2", {"root": "/data"}),
        ("reset", "local-2"),
    ]
    assert inits == ["init", "init"]
    assert _storage(None)[0].get_conf() == {}


def _names(snapshot: dict) -> set[str]:
    """
    取快照中文件的相对名称集合，便于跨平台比较。
    """
    return {Path(path).name for path in snapshot}


def test_snapshot_reuses_unchanged_subtrees_and_drops_deleted_children(tmp_path):
    """
    增量快照保留目录时间未变的子树，删除已确认消失的子项，丢弃根路径外的旧记录，并遵守深度上限。
    """
    (tmp_path / "sub").mkdir()
    (tmp_path / "gone").mkdir()
    (tmp_path / "a.mkv").write_bytes(b"a")
    (tmp_path / "sub" / "b.mkv").write_bytes(b"bb")
    (tmp_path / "gone" / "c.mkv").write_bytes(b"ccc")
    storage = LocalStorage()

    first = storage.snapshot(tmp_path)
    assert _names(first) == {"a.mkv", "b.mkv", "c.mkv"}
    assert {info["size"] for info in first.values()} == {1, 2, 3}
    assert _names(storage.snapshot(tmp_path, max_depth=1)) == {"a.mkv"}

    (tmp_path / "gone" / "c.mkv").unlink()
    (tmp_path / "gone").rmdir()
    (tmp_path / "sub" / "new.mkv").write_bytes(b"n")
    os.utime(tmp_path / "sub", (1000, 1000))
    previous = dict(first)
    previous["/elsewhere/x.mkv"] = {"size": 1, "modify_time": 1, "fileid": None, "type": "file"}

    second = storage.snapshot(tmp_path, last_snapshot_time=2000, previous_snapshot=previous)

    # sub 的目录时间早于上次快照，沿用旧记录而不读取新文件；gone 已从根目录消失。
    assert _names(second) == {"a.mkv", "b.mkv"}


def test_snapshot_of_missing_root_is_empty(tmp_path):
    """
    根路径不存在时返回有效的空快照。
    """
    assert LocalStorage().snapshot(tmp_path / "missing") == {}


def test_lenient_snapshot_tolerates_listing_failure(tmp_path, monkeypatch):
    """
    未启用严格查询时目录读取失败只记录日志，返回已收集的结果。
    """
    (tmp_path / "a.mkv").write_bytes(b"a")
    storage = LocalStorage()

    def broken_list(_fileitem):
        """
        模拟目录读取故障。
        """
        raise RuntimeError("listing failed")

    monkeypatch.setattr(storage, "list", broken_list)

    assert storage.snapshot(tmp_path) == {}


class _StrictLocalStorage(LocalStorage):
    """
    启用严格快照查询的本地存储。
    """

    @property
    def snapshot_strict_query(self) -> bool:
        """
        声明支持严格查询。
        """
        return True


@pytest.mark.parametrize("failure", ["incomplete", "error"])
def test_strict_snapshot_keeps_previous_baseline_on_query_failure(tmp_path, monkeypatch, failure):
    """
    严格快照在目录结果不完整或读取故障时返回 None，由调用方保留旧基线。
    """
    (tmp_path / "a.mkv").write_bytes(b"a")
    storage = _StrictLocalStorage()

    def list_strict(_fileitem):
        """
        按参数返回不完整结果或抛出读取故障。
        """
        if failure == "error":
            raise RuntimeError("listing failed")
        return None

    monkeypatch.setattr(storage, "list_strict", list_strict)

    assert storage.snapshot(tmp_path) is None


def test_strict_snapshot_uses_complete_strict_listing(tmp_path, monkeypatch):
    """
    严格快照只使用严格目录查询；查询返回完整结果时与普通快照一致。
    """
    (tmp_path / "a.mkv").write_bytes(b"a")
    storage = _StrictLocalStorage()
    monkeypatch.setattr(storage, "list", lambda _fileitem: pytest.fail("严格快照不能回退宽松查询"))
    monkeypatch.setattr(storage, "list_strict", lambda fileitem: LocalStorage.list(storage, fileitem))

    assert _names(storage.snapshot(tmp_path)) == {"a.mkv"}


def test_transfer_process_reports_progress_and_closes_at_completion(monkeypatch):
    """
    进度回调保留两位小数，达到 100 时结束进度任务并关闭终端进度条。
    """
    events: list[tuple] = []

    class _Bar:
        """
        记录刷新与关闭的进度条替身。
        """

        def __init__(self, **_kwargs) -> None:
            self.n = 0

        def refresh(self) -> None:
            events.append(("refresh", self.n))

        def close(self) -> None:
            events.append(("close",))

    class _Progress:
        """
        记录开始、更新与结束的进度任务替身。
        """

        def __init__(self, key) -> None:
            events.append(("key", key))

        def start(self) -> None:
            events.append(("start",))

        def update(self, value, text) -> None:
            events.append(("update", value, text))

        def end(self) -> None:
            events.append(("end",))

    monkeypatch.setattr(storages_module, "tqdm", _Bar)
    monkeypatch.setattr(storages_module, "ProgressHelper", _Progress)

    update = transfer_process("/media/a.mkv")
    update(12.345)
    update(100)

    assert events[1:] == [
        ("start",),
        ("refresh", 12.35),
        ("update", 12.35, "/media/a.mkv 进度：12.35%"),
        ("refresh", 100),
        ("update", 100, "/media/a.mkv 进度：100%"),
        ("end",),
        ("close",),
    ]


def test_strict_read_error_wraps_unexpected_failures():
    """
    严格快照把非查询异常包装为 StorageQueryError，查询异常原样传播。
    """
    stub = SimpleNamespace(snapshot_strict_query=True)
    with pytest.raises(StorageQueryError, match="读取快照路径失败"):
        StorageBase._snapshot_read_error(stub, SimpleNamespace(path="/x"), RuntimeError("boom"))
    original = StorageQueryError("原始")
    with pytest.raises(StorageQueryError) as raised:
        StorageBase._snapshot_read_error(stub, SimpleNamespace(path="/x"), original)
    assert raised.value is original
