"""
仪表盘下载器摘要的原始单位、目录空间与空字段聚合回归。
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.api.dependencies import dashboard as sampling
from app.api.endpoints import dashboard as endpoint
from app.schemas.dashboard import DownloaderInfo


@pytest.fixture
def downloader_sources(tmp_path, monkeypatch):
    """
    将所有目录和下载器 I/O 替换为可核验边界，不访问用户磁盘或网络。
    """
    paths = [tmp_path / "first", tmp_path / "second"]
    for path in paths:
        path.mkdir()
    directories = Mock(return_value=[SimpleNamespace(download_path=str(path)) for path in paths])
    usage = Mock(return_value=(8192, 4096))
    transfers = Mock(return_value=[DownloaderInfo(download_speed=0, upload_speed=0)])
    monkeypatch.setattr(sampling.DirectoryHelper, "get_local_download_dirs", directories)
    monkeypatch.setattr(sampling.SystemUtils, "space_usage", usage)
    monkeypatch.setattr(sampling.DashboardChain, "downloader_info", transfers)
    return SimpleNamespace(paths=paths, directories=directories, usage=usage, transfers=transfers)


def test_downloader_aggregates_original_bytes_and_forwards_disk_policy(downloader_sources):
    """
    多下载器的全局速率包含做种上传，原累计量及目录去重参数不丢失。
    """
    case = downloader_sources
    case.transfers.return_value = [
        DownloaderInfo(download_speed=2048, upload_speed=512, download_size=100, upload_size=200),
        DownloaderInfo(download_speed=0, upload_speed=1536, download_size=300, upload_size=400),
    ]
    result = sampling.sample_downloader("chosen", btrfs_fsid_dedup=True)
    assert result.model_dump() == dict(
        download_speed=2048, upload_speed=2048, download_size=400, upload_size=600, free_space=4096
    )
    case.transfers.assert_called_once_with("chosen")
    case.usage.assert_called_once_with(case.paths, btrfs_fsid_dedup=True)


@pytest.mark.parametrize("transfers", [None, []])
def test_downloader_without_source_returns_empty_summary(downloader_sources, transfers):
    """
    没有下载器采样时返回全部为空的统计，不读取目录空间之外的来源。
    """
    downloader_sources.transfers.return_value = transfers
    assert endpoint._build_downloader() == DownloaderInfo()


def test_downloader_regular_page_retains_nullable_fields_and_disk_error(downloader_sources):
    """
    空字段按零聚合，磁盘读取异常照常向上传播。
    """
    case = downloader_sources
    case.transfers.return_value = [DownloaderInfo(download_speed=None, upload_size=None)]
    assert endpoint._build_downloader().model_dump() == dict(
        download_speed=0, upload_speed=0, download_size=0, upload_size=0, free_space=4096
    )
    case.usage.side_effect = OSError("unreadable")
    with pytest.raises(OSError, match="unreadable"):
        endpoint._build_downloader()
