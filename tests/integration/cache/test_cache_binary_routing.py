"""
缓存工厂的本地后端路由测试。

图片、种子、远程目录快照等二进制载荷落在本地文件系统，通用缓存使用进程内有界内存。
"""

from types import SimpleNamespace

import app.application.image as image_module
import app.monitor.snapshot as snapshot_module
from app.adapters.cache.backends import AsyncFileBackend, FileBackend
from app.foundation.singleton import Singleton
from app.monitor.snapshot import SnapshotStore
from app.runtime.cache import (
    AsyncCache,
    AsyncFileCache,
    AsyncMemoryBackend,
    Cache,
    FileCache,
    MemoryBackend,
)


def test_cache_factories_return_local_backends(tmp_path):
    """
    文件缓存工厂返回本地文件后端，通用缓存工厂返回进程内内存后端。
    """
    assert isinstance(FileCache(base=tmp_path), FileBackend)
    assert isinstance(AsyncFileCache(base=tmp_path), AsyncFileBackend)
    assert isinstance(Cache(maxsize=2, ttl=60), MemoryBackend)
    assert isinstance(AsyncCache(maxsize=2, ttl=60), AsyncMemoryBackend)


def test_image_helper_uses_filesystem(monkeypatch, tmp_path):
    """
    图片缓存落在 CACHE_PATH/images。
    """
    monkeypatch.delitem(
        Singleton._instances, (image_module.ImageHelper, (), frozenset()), raising=False
    )
    monkeypatch.setattr(
        image_module,
        "get_chain_runtime_config_snapshot",
        lambda: SimpleNamespace(cache_path=tmp_path, global_image_cache_days=7),
    )

    helper = image_module.ImageHelper()
    helper.file_cache.set("poster.jpg", b"\xff\xd8image", region="images")

    assert isinstance(helper.file_cache, FileBackend)
    assert isinstance(helper.async_file_cache, AsyncFileBackend)
    assert (tmp_path / "images" / "poster.jpg").exists()


def test_snapshot_store_reads_and_writes_local_files(monkeypatch, tmp_path):
    """
    快照只读写本地文件。
    """
    monkeypatch.setattr(snapshot_module, "get_runtime_setting", lambda _key: tmp_path)
    store = SnapshotStore()

    assert store.save("alist", {"/mon/a.mkv": {"size": 1, "modify_time": 5}}, file_count=1)
    assert store.load_checked("alist")[0]["timestamp"] == 5
    assert (tmp_path / "snapshots" / "snapshots" / "alist_snapshot").exists()
    assert store.reset("alist")
    assert store.load_checked("alist") == (None, True)
