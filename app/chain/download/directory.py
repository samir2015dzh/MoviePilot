"""
下载目录解析 owner。
"""

from __future__ import annotations

import re
from pathlib import Path, PureWindowsPath
from typing import Optional, Tuple

from app.application.directory import (
    DirectoryHelper,
    build_media_download_path,
    specified_download_save_path,
    validate_download_save_path,
)
from app.chain.download.contract import _DownloadOwnerBase
from app.domain.context import MediaInfo
from app.runtime.log import logger
from app.schemas.file import FileURI
from app.schemas.system import TransferDirectoryConf as _SchemaTransferDirectoryConf


class DownloadDirectoryOwner(_DownloadOwnerBase):
    """
    按媒体与下载目录配置解析下载保存目录的 owner。
    """

    @classmethod
    def _resolve_media_download_dir(
            cls,
            media_info: MediaInfo,
            save_path: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[Path], str]:
        """
        显式路径沿用原有校验与分类规则，默认路径按配置优先级选择可用下载目录。

        :param media_info: 待下载媒体信息
        :param save_path: 显式保存路径；空白值视为未指定
        :return: 存储类型、保存目录及错误信息
        """
        storage = 'local'
        save_path = specified_download_save_path(save_path)
        if save_path is not None:
            try:
                validated_save_path = validate_download_save_path(save_path)
            except ValueError as err:
                logger.warn(str(err))
                return None, None, str(err)
            if re.match(r"^[A-Za-z]:/", validated_save_path):
                target_dir = Path(validated_save_path)
            else:
                file_uri = FileURI.from_uri(validated_save_path)
                storage = file_uri.storage or storage
                if not file_uri.path:
                    return None, None, "下载目录路径为空"
                target_dir = Path(file_uri.path)

            dir_info = DirectoryHelper().get_download_dir_by_save_path(
                media=media_info,
                save_path=validated_save_path,
            )
            if dir_info:
                target_dir = cls._append_download_classification(
                    root_path=target_dir,
                    dir_info=dir_info,
                    media_info=media_info,
                )
            return storage, target_dir, ""

        dir_info = DirectoryHelper().get_download_dir(media_info)
        storage = (dir_info.storage or storage) if dir_info else storage
        if not dir_info:
            logger.error(f"未找到下载目录：{media_info.type.value if media_info.type else ""} {media_info.title_year}")
            return None, None, "未找到下载目录"

        if not dir_info.download_path:
            return None, None, "下载目录路径为空"
        # 远程下载器可以运行在 Windows，默认目录也不能按 NAS 的 POSIX 分隔符解释。
        root_path = dir_info.download_path
        if storage == 'local' and re.match(r"^[A-Za-z]:[\\/]", root_path):
            root_path = PureWindowsPath(root_path).as_posix()
        download_dir = cls._append_download_classification(
            root_path=Path(root_path),
            dir_info=dir_info,
            media_info=media_info,
        )
        return storage, download_dir, ""

    @staticmethod
    def _append_download_classification(
            root_path: Path,
            dir_info: _SchemaTransferDirectoryConf,
            media_info: MediaInfo,
    ) -> Path:
        """
        按下载目录配置拼装媒体类型和类别子目录。

        :param root_path: 下载根目录
        :param dir_info: 下载目录配置
        :param media_info: 媒体信息
        :return: 应传给存储或下载器的媒体下载目录
        """
        return build_media_download_path(root_path, dir_info, media_info)
