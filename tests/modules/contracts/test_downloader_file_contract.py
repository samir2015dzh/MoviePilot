"""
下载器文件项宿主投影的跨 provider 契约测试。
"""

from types import SimpleNamespace

import pytest

from app.modules._base.downloader import _DownloaderModuleBase
from app.schemas.transfer import DownloaderFile
from app.schemas.types import TorrentQueryStatus, TorrentStatus


def test_normalize_torrent_files_accepts_mapping_object_and_sdk_wrapper() -> None:
    """
    共同适配器应归一字典、属性对象和带 data 的 SDK 集合。
    """
    files = SimpleNamespace(
        data=[
            {"id": 1, "name": "Movie.mkv", "size": 1024},
            SimpleNamespace(id="2", name="Subtitle.srt", progress=100),
        ]
    )

    result = _DownloaderModuleBase._normalize_torrent_files(
        files, DownloaderFile.model_validate
    )

    assert result == [
        DownloaderFile(id=1, name="Movie.mkv", size=1024),
        DownloaderFile(id="2", name="Subtitle.srt", progress=100),
    ]


def test_normalize_torrent_files_preserves_none_and_empty_collections() -> None:
    """
    未命中 provider 与已命中空集合必须继续保持不同结果。
    """
    assert _DownloaderModuleBase._normalize_torrent_files(
        None, DownloaderFile.model_validate
    ) is None
    assert _DownloaderModuleBase._normalize_torrent_files(
        [], DownloaderFile.model_validate
    ) == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (None, TorrentQueryStatus.ALL),
        ("全部", TorrentQueryStatus.ALL),
        (TorrentStatus.TRANSFER, TorrentQueryStatus.TRANSFER),
        ("transfer", TorrentQueryStatus.TRANSFER),
        (TorrentStatus.DOWNLOADING, TorrentQueryStatus.DOWNLOADING),
        (TorrentQueryStatus.COMPLETED, TorrentQueryStatus.COMPLETED),
        ("Seeding", TorrentQueryStatus.COMPLETED),
        ("已完成", TorrentQueryStatus.COMPLETED),
        ("暂停", TorrentQueryStatus.PAUSED),
        ("unknown", TorrentQueryStatus.ALL),
    ],
)
def test_normalize_query_status_accepts_legacy_enums_and_aliases(status, expected) -> None:
    """
    查询状态归一兼容旧状态枚举、中英文别名与大小写，空值和未知值回退为全部。
    """
    assert _DownloaderModuleBase._normalize_query_status(status) is expected


def test_get_torrent_info_reads_files_keeps_magnets_and_tolerates_bad_content(tmp_path) -> None:
    """
    种子路径存在时读取文件内容；磁力链接原样返回；无法解析的内容返回空结果而不抛出。
    """
    module = SimpleNamespace()
    magnet = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
    broken = tmp_path / "broken.torrent"
    broken.write_bytes(b"not a torrent")

    assert _DownloaderModuleBase._get_torrent_info(module, magnet) == (None, magnet)
    assert _DownloaderModuleBase._get_torrent_info(module, broken) == (None, None)
