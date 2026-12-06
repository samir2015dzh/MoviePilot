"""
验证存储项缺少路径或名称时不会访问存储、删除本地数据或构造错误目标。
"""

from unittest.mock import Mock

import pytest

from app.modules.filemanager.storages import StorageBase
from app.modules.filemanager.storages.local import LocalStorage
from app.schemas.file import FileItem


@pytest.mark.parametrize("missing_path", [None, ""])
def test_missing_path_operations_stop_before_io(missing_path, tmp_path, monkeypatch):
    """
    空路径项不能被当作当前目录执行查询、传输、重命名及删除。
    """
    storage = LocalStorage()
    item = FileItem(storage=storage.schema.value, type="file", path=missing_path)
    query = Mock(side_effect=AssertionError("空路径不应触发查询"))
    monkeypatch.setattr(storage, "get_item", query)
    assert storage.detail(item) is None
    assert storage.delete(item) is False
    assert storage.rename(item, "renamed.mkv") is False
    assert storage.upload(item, tmp_path / "source.mkv") is None
    with pytest.raises(ValueError, match="缺少路径"):
        storage.download(item, tmp_path)
    assert storage.copy(item, tmp_path, "copy.mkv") is False
    assert storage.move(item, tmp_path, "move.mkv") is False
    assert storage.link(item, tmp_path / "hardlink.mkv") is False
    assert storage.softlink(item, tmp_path / "symlink.mkv") is False
    query.assert_not_called()
    assert list(tmp_path.iterdir()) == []


def test_missing_snapshot_path_preserves_previous_files(monkeypatch):
    """
    缺少目录路径的快照输入保留旧文件索引，避免把未查询到的数据清成空目录。
    """
    storage = LocalStorage()
    item = FileItem(storage=storage.schema.value, type="dir", path=None)
    files = {"/keep.mkv": {"size": 123}}
    children = {}
    previous = {}
    query = Mock(side_effect=AssertionError("空路径不应遍历目录"))
    monkeypatch.setattr(storage, "_snapshot_list", query)
    assert StorageBase.get_parent(storage, item) is None
    StorageBase._snapshot_remove_deleted_children(storage, item, [], files, children, previous)
    StorageBase._snapshot_file(storage, item, files, children, previous, None, 5)
    assert files == {"/keep.mkv": {"size": 123}}
    query.assert_not_called()
