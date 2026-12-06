"""
仪表盘所需媒体库统计和下载器运行状态的汇总。
"""

from typing import List, Optional, cast

from app.application.directory import DirectoryHelper
from app.chain.base import ChainBase
from app.chain.storage import StorageChain
from app.schemas.dashboard import DownloaderInfo as _SchemaDownloaderInfo
from app.schemas.dashboard import Statistic as _SchemaStatistic
from app.schemas.dashboard import Storage as _SchemaStorage
from app.schemas.types import StorageAction


class DashboardChain(ChainBase):
    """
    各类仪表板统计处理链
    """

    def media_statistic(self, server: Optional[str] = None) -> Optional[List[_SchemaStatistic]]:
        """
        媒体数量统计
        """
        return cast(
            Optional[List[_SchemaStatistic]],
            self.run_module("media_statistic", server=server),
        )

    def downloader_info(self, downloader: Optional[str] = None) -> Optional[List[_SchemaDownloaderInfo]]:
        """
        下载器信息
        """
        return cast(
            Optional[List[_SchemaDownloaderInfo]],
            self.run_module("downloader_info", downloader=downloader),
        )

    def storage(self) -> _SchemaStorage:
        """
        按存储去重汇总下载与媒体库目录的容量；读取失败的存储不计入。

        :return: 存储总量与已用容量，单位为字节
        """
        directories = DirectoryHelper().get_dirs()
        storages = set(
            [item.storage for item in directories if item.download_path and item.storage]
            + [item.library_storage for item in directories if item.library_path and item.library_storage]
        )
        total, available = 0, 0
        for storage in storages:
            result = StorageChain().manage_storage(storage=storage, action=StorageAction.USAGE.value)
            usage = result.get("data") if result.get("success") else None
            if usage:
                total += usage.get("total") or 0
                available += usage.get("available") or 0
        return _SchemaStorage(total_storage=total, used_storage=total - available)
