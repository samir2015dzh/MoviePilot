"""
为仪表盘装配下载器速率与本地下载目录剩余空间的采样口径。
"""

from pathlib import Path

from app.adapters.system.host import SystemUtils
from app.application.directory import DirectoryHelper
from app.chain.dashboard import DashboardChain
from app.schemas.dashboard import DownloaderInfo


def _download_free_space(*, btrfs_fsid_dedup: bool) -> float:
    """
    复用目录空间去重读取本地下载目录的剩余空间。

    :param btrfs_fsid_dedup: 原仪表盘使用的文件系统去重配置
    :return: 剩余字节数
    :raises OSError: 空间读取失败
    """
    directories = DirectoryHelper().get_local_download_dirs()
    paths = [Path(directory.download_path) for directory in directories if directory.download_path]
    _, available = SystemUtils.space_usage(paths, btrfs_fsid_dedup=btrfs_fsid_dedup)
    return available


def sample_downloader(name: str | None = None, *, btrfs_fsid_dedup: bool = False) -> DownloaderInfo:
    """
    汇总原下载器的字节速率和累计量，包含下载列表之外的做种上传。

    :param name: 原仪表盘可选择的下载器，None 表示全部
    :param btrfs_fsid_dedup: 本次请求的原目录空间去重配置
    :return: 下载器统计；没有下载器采样时为空统计
    """
    free_space = _download_free_space(btrfs_fsid_dedup=btrfs_fsid_dedup)
    transfer_infos = DashboardChain().downloader_info(name)
    if not transfer_infos:
        return DownloaderInfo()
    return DownloaderInfo(
        download_speed=sum(info.download_speed or 0 for info in transfer_infos),
        upload_speed=sum(info.upload_speed or 0 for info in transfer_infos),
        download_size=sum(info.download_size or 0 for info in transfer_infos),
        upload_size=sum(info.upload_size or 0 for info in transfer_infos),
        free_space=free_space,
    )
