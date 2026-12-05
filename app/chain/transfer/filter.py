"""
整理文件筛选与源目录清理判定。
"""
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Protocol, cast

from app.application.directory import DirectoryHelper
from app.application.history import (
    TransferHistoryRepository,
)
from app.application.history.retry import resolve_history
from app.application.transfer.workflow import TransferTask
from app.chain._contracts import TransferMixinHost
from app.chain.storage import StorageChain
from app.chain.transfer.contract import _TransferOwnerBase
from app.runtime.log import logger
from app.schemas.file import FileItem
from app.schemas.transfer import TransferInfo


class NetworkFilesystemPort(Protocol):
    """
    整理链判断本地路径文件系统类型所需的最小端口。
    """

    def is_network_filesystem(
            self,
            path: Path,
            *,
            include_local_fuse: bool = False,
    ) -> bool:
        """
        判断路径是否位于网络或指定的本地 FUSE 文件系统。

        :param path: 需要判断挂载类型的本地文件或目录路径
        :param include_local_fuse: 是否也把本地 FUSE 挂载视为需保护的挂载文件系统，默认不包含
        :return: 路径属于网络文件系统或启用的本地 FUSE 类型时为 True，否则为 False
        """
        ...


_network_filesystem_lock = threading.RLock()
_network_filesystem_port: Optional[NetworkFilesystemPort] = None

# 影视目录中可直接随主媒体迁移的标准封面文件名。
_MEDIA_COVER_STEMS = frozenset({
    "art",
    "back",
    "backdrop",
    "background",
    "banner",
    "clearart",
    "cover",
    "fanart",
    "folder",
    "front",
    "landscape",
    "logo",
    "poster",
    "season",
    "thumb",
    "thumbnail",
})
_MEDIA_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})


def configure_network_filesystem_port(
        port: NetworkFilesystemPort,
) -> Optional[NetworkFilesystemPort]:
    """
    装配文件系统判定端口，并返回旧实现供隔离环境恢复。
    """
    global _network_filesystem_port
    with _network_filesystem_lock:
        previous = _network_filesystem_port
        _network_filesystem_port = port
    return previous


def reset_network_filesystem_port(
        port: Optional[NetworkFilesystemPort] = None,
) -> None:
    """
    恢复指定文件系统判定端口；省略参数时回到未装配状态。
    """
    global _network_filesystem_port
    with _network_filesystem_lock:
        _network_filesystem_port = port


def _network_filesystem_snapshot() -> NetworkFilesystemPort:
    """
    获取当前文件系统判定端口，未装配时稳定失败。
    """
    with _network_filesystem_lock:
        port = _network_filesystem_port
    if port is None:
        raise RuntimeError("整理文件系统端口尚未由启动组合根装配")
    return port


class _FileFilterBase(_TransferOwnerBase):
    """
    提供通用文件识别能力。
    """

    __mixin_host_protocol__ = TransferMixinHost

    @classmethod
    def _transfer_validation_error(cls, task: TransferTask) -> Optional[str]:
        """
        在产生文件副作用前拒绝未满足的分类要求。
        """
        if not (cls._requires_automatic_category(task) and task.mediainfo and not task.mediainfo.category):
            return None
        return (
            "TMDB 信息未匹配到媒体分类，无法按媒体类别整理" if task.mediainfo.tmdb_id
            else "媒体识别结果未匹配到媒体分类，无法按媒体类别整理"
        )

    @staticmethod
    def _requires_automatic_category(task: TransferTask) -> bool:
        """
        判断当前整理任务是否需要根据媒体识别结果自动创建类别目录。

        :param task: 整理任务
        :return: 是否必须具备自动分类结果
        """
        target_directory = task.target_directory
        if target_directory and DirectoryHelper.has_fixed_category(target_directory):
            return False
        if task.library_category_folder is not None:
            return bool(task.library_category_folder)
        return bool(
            target_directory and target_directory.library_category_folder
        )

    def _is_subtitle_file(self, fileitem: FileItem) -> bool:
        """
        判断是否为字幕文件。

        :param fileitem: 待判断的文件项
        :return: 文件后缀属于字幕配置时返回 True
        """
        if not fileitem.extension:
            return False
        return f".{fileitem.extension.lower()}" in self._subtitle_exts

    def _is_audio_file(self, fileitem: FileItem) -> bool:
        """
        判断是否为影视外挂音轨文件
        """
        if not fileitem.extension:
            return False
        return True if f".{fileitem.extension.lower()}" in self._audio_exts else False

    @staticmethod
    def _is_media_cover_file(fileitem: FileItem) -> bool:
        """
        判断是否为影视目录中的标准封面图片。

        :param fileitem: 待判断的文件项
        :return: 文件是标准封面名且使用受支持图片格式时返回 True
        """
        if fileitem.type != "file" or not fileitem.path:
            return False
        path = Path(fileitem.path)
        return path.suffix.casefold() in _MEDIA_IMAGE_SUFFIXES and path.stem.casefold() in _MEDIA_COVER_STEMS

    def _is_media_file(self, fileitem: FileItem) -> bool:
        """
        判断是否为主要媒体文件
        """
        if fileitem.type == "dir":
            return StorageChain().is_bluray_folder(fileitem)
        if not fileitem.extension:
            return False
        extension = f".{fileitem.extension.lower()}"
        return extension in self._media_exts


class FileFilterMixin(_TransferOwnerBase):
    """
    提供整理文件筛选和源目录清理判定。
    """

    __mixin_host_protocol__ = TransferMixinHost
    _transfer_validation_error = cast(Any, classmethod(cast(Any, _FileFilterBase._transfer_validation_error).__func__))
    _requires_automatic_category = cast(Any, staticmethod(
        _FileFilterBase._requires_automatic_category
    ))
    _is_subtitle_file = cast(Any, _FileFilterBase._is_subtitle_file)
    _is_audio_file = cast(Any, _FileFilterBase._is_audio_file)
    _is_media_cover_file = cast(Any, staticmethod(_FileFilterBase._is_media_cover_file))
    _is_media_file = cast(Any, _FileFilterBase._is_media_file)

    def _is_allowed_file(self, fileitem: FileItem) -> bool:
        """
        判断文件是否使用允许的扩展名。

        :param fileitem: 待判断的文件项
        :return: 文件扩展名受支持时返回 True
        """
        if not fileitem.extension:
            return False
        return f".{fileitem.extension.lower()}" in self._allowed_exts

    @staticmethod
    def _is_allow_filesize(fileitem: FileItem, min_filesize: int) -> bool:
        """
        判断是否满足最小文件大小
        """
        return (
            True
            if not min_filesize or (fileitem.size or 0) > min_filesize * 1024 * 1024
            else False
        )

    @staticmethod
    def _is_hidden_or_recycle_path(file_path: Optional[str]) -> bool:
        """
        判断是否隐藏或回收站路径
        """
        if not file_path:
            return False
        normalized_path = file_path.replace("\\", "/")
        return (
            "/@Recycle/" in normalized_path
            or "/#recycle/" in normalized_path
            or "/." in normalized_path
            or "/@eaDir" in normalized_path
        )

    @staticmethod
    def _should_delete_empty_source_directories(
            task: TransferTask,
            delete_mounted_local_disk_empty_dirs: bool,
            mounted_filesystem_cache: Dict[Path, bool],
    ) -> bool:
        """
        判断移动整理后是否应删除源空目录。

        仅在关闭挂载盘空目录清理且源存储为本地时检测文件系统，
        避免默认流程产生额外系统调用。
        """
        if delete_mounted_local_disk_empty_dirs:
            return True
        if task.fileitem.storage != "local":
            return True
        file_path = task.fileitem.path
        if not file_path:
            return True

        source_directory = (
            Path(task.target_directory.download_path)
            if task.target_directory and task.target_directory.download_path
            else Path(file_path).parent
        )
        if source_directory not in mounted_filesystem_cache:
            mounted_filesystem_cache[source_directory] = (
                _network_filesystem_snapshot().is_network_filesystem(
                    source_directory, include_local_fuse=True
                )
            )
        return not mounted_filesystem_cache[source_directory]

    @staticmethod
    def _is_overwrite_declined(task: TransferTask, transferinfo: TransferInfo,
                               transferhis: TransferHistoryRepository) -> bool:
        """
        判断本次未入库是否为「同路径已有成功记录 + 覆盖模式裁定不覆盖」。

        只有同路径此前已成功整理过才需要保护：这类文件是查重闸放行的同路径新版本，
        媒体库中的原有版本仍然在位，不应因一次不覆盖裁决把成功记录改写成失败记录。
        没有成功记录时（如目标同名文件来自其他源路径）保持原有失败语义，
        用户仍能在历史与通知中看到裁决结果。

        :param task: 整理任务
        :param transferinfo: 整理结果
        :param transferhis: 历史操作对象
        :return: True 表示应保留原成功记录
        """
        if (
                not transferinfo.overwrite_skipped
                or not task.fileitem
                or not task.fileitem.path
        ):
            return False
        try:
            history = resolve_history(
                task.fileitem.path,
                storage=task.fileitem.storage,
                transfer_history_oper=transferhis,
                **({"storage_aliases": task.storage_aliases} if len(task.storage_aliases) > 1 else {}),
            )
        except Exception as err:
            logger.error(f"查询整理历史失败: {task.fileitem.path} - {err}")
            return False
        return bool(history and history.status)
