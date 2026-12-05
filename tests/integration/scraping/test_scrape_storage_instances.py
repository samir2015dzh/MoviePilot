"""
刮削请求与事件批次在存储排序变化时的身份隔离。
"""

from pathlib import Path
from unittest.mock import Mock

import pytest

from app.application.storage import StorageHelper
from app.chain.scraping import ScrapingChain
from app.chain.storage import StorageChain
from app.domain.context import MediaInfo
from app.domain.metainfo import MetaInfo
from app.runtime.events import Event
from app.schemas.file import FileItem
from app.schemas.system import StorageConf
from app.schemas.types import EventType, MediaType


@pytest.fixture
def accounts(monkeypatch):
    """
    提供可改序的 SMB 账号，所有外部文件操作由用例独立替换。
    """
    values = [StorageConf(id="nas-primary", type="smb"), StorageConf(id="nas-backup", type="smb")]
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: list(values)))
    return values


def _item(storage, path="/movies/Movie.mkv", kind="file"):
    """
    构造可复用的同路径不同账号文件项。
    """
    return FileItem(storage=storage, path=path, type=kind, name=Path(path).name)


def test_scrape_binds_parent_and_keeps_all_storage_calls_on_entry_account(accounts, monkeypatch):
    """
    识别期间改序后，父目录、后续文件查询和旧插件内部配置仍固定原账号。
    """
    chain = object.__new__(ScrapingChain)
    chain.storagechain = StorageChain()
    original = _item("smb")
    parent = _item("smb", "/movies", "dir")
    seen = []

    def run_module(_self, method, **kwargs):
        """
        记录真实存储链入口归一后的 ID，避开远端连接。
        """
        assert method == "get_file_item"
        seen.append(kwargs["storage"])
        return _item(kwargs["storage"], str(kwargs["path"]))

    def handle(**kwargs):
        """
        在多个文件查询中插入配置改序，检查父目录副本和作用域。
        """
        assert kwargs["fileitem"].storage == kwargs["parent"].storage == "nas-primary"
        accounts.reverse()
        assert StorageHelper().get_storage("smb").id == "nas-primary"
        chain.storagechain.get_file_item("smb", Path("/movies/one.nfo"))
        chain.storagechain.get_file_item(kwargs["parent"].storage, Path("/movies/two.nfo"))

    monkeypatch.setattr(StorageChain, "run_module", run_module)
    chain._handle_movie_scraping = handle
    assert chain.scrape_metadata(original, meta=MetaInfo("Movie"),
                                 mediainfo=MediaInfo(title="Movie", type=MediaType.MOVIE), parent=parent)[0]
    assert seen == ["nas-primary", "nas-primary"]
    assert original.storage == parent.storage == "smb"
    assert StorageHelper().get_storage("smb").id == "nas-backup"


def test_event_batch_freezes_before_expanding_paths_and_preserves_event_payload(accounts):
    """
    事件中的多次路径展开共享入口身份，原事件对象保持兼容，不被回调原地改写。
    """
    chain = object.__new__(ScrapingChain)
    chain.storagechain = Mock()
    chain.storagechain.get_item.return_value = True
    chain.storagechain.is_bluray_folder.return_value = False
    chain.scrape_metadata = Mock(return_value=(True, "done"))
    root = _item("smb", "/library", "dir")
    paths = [f"/library/{name}.mkv" for name in ("one", "two")]
    seen = []

    def get_file_item(*, storage, path):
        """
        第一次展开后改序，检查所有后续查询继续接收精确原账号。
        """
        seen.append(storage)
        if len(seen) == 1:
            accounts.reverse()
        assert storage == StorageHelper().get_storage("smb").id == "nas-primary"
        return _item(storage, str(path), "file" if Path(path).suffix else "dir")

    chain.storagechain.get_file_item.side_effect = get_file_item
    payload = {"fileitem": root, "file_list": paths, "mediainfo": MediaInfo(type=MediaType.MOVIE)}
    chain.scrape_metadata_event(Event(event_type=EventType.MetadataScrape, event_data=payload))
    assert len(seen) == 3
    assert set(seen) == {"nas-primary"}
    assert all(call.kwargs["fileitem"].storage == "nas-primary" for call in chain.scrape_metadata.call_args_list)
    assert payload["fileitem"] is root and root.storage == "smb"
    assert payload["file_list"] is paths
    assert StorageHelper().get_storage("smb").id == "nas-backup"
