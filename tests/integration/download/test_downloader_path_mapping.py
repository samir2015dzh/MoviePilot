"""
验证下载器路径映射与远程存储适配。
"""

import sys
import types
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.schemas.file import FileURI


def _load_downloader_base():
    """
    隔离宿主服务依赖，加载真实下载器路径映射实现。
    """
    repo_root = Path(__file__).resolve().parents[3]

    app_module = types.ModuleType("app")
    app_module.__path__ = []
    helper_module = types.ModuleType("app.helper")
    helper_module.__path__ = []
    runtime_module = types.ModuleType("app.runtime")
    runtime_module.__path__ = []
    runtime_extensions_module = types.ModuleType("app.runtime.extensions")
    runtime_extensions_module.__path__ = []
    service_module = types.ModuleType("app.runtime.extensions.service")
    log_module = types.ModuleType("app.runtime.log")
    schemas_module = types.ModuleType("app.schemas")
    schemas_module.__path__ = []
    schema_message_module = types.ModuleType("app.schemas.message")
    schema_file_module = types.ModuleType("app.schemas.file")
    schema_file_module.FileURI = FileURI
    schema_system_module = types.ModuleType("app.schemas.system")
    schema_types_module = types.ModuleType("app.schemas.types")
    utils_module = types.ModuleType("app.utils")
    utils_module.__path__ = []
    mixins_module = types.ModuleType("app.runtime.reload")

    class StorageSchema(Enum):
        """
        提供路径映射识别所需的存储类型。
        """

        # 本地文件存储
        Local = "local"
        # 通过 Rclone 挂载的存储
        Rclone = "rclone"
        # 通过 SMB 访问的共享存储
        SMB = "smb"

    class _ConfigReloadMixin:
        """
        隔离配置热重载的运行时依赖。
        """

        pass

    class _Logger:
        """
        隔离模块基类加载时使用的无副作用日志桩。
        """

        def error(self, *_args, **_kwargs):
            """
            忽略测试范围外的错误日志输出。
            """
            pass

    class _ServiceConfigHelper:
        """
        使用空配置隔离下载器之外的服务初始化。
        """

        @staticmethod
        def get_downloader_configs():
            """
            不从真实配置加载下载器。
            """
            return []

        @staticmethod
        def get_notification_configs():
            """
            不从真实配置加载通知渠道。
            """
            return []

        @staticmethod
        def get_mediaserver_configs():
            """
            不从真实配置加载媒体服务器。
            """
            return []

    schema_types_module.StorageSchema = StorageSchema
    schema_types_module.ModuleType = Enum("ModuleType", {"Downloader": "downloader"})
    schema_types_module.DownloaderType = Enum("DownloaderType", {"Qbittorrent": "Qbittorrent"})
    schema_types_module.MediaServerType = Enum("MediaServerType", {"Emby": "Emby"})
    schema_types_module.NotificationChannel = Enum("NotificationChannel", {"Telegram": "telegram"})
    schema_types_module.OtherModulesType = Enum("OtherModulesType", {"Subtitle": "subtitle"})
    schema_types_module.MediaRecognizeType = Enum(
        "MediaRecognizeType", {"TheMovieDb": "themoviedb"}
    )
    schema_types_module.SystemConfigKey = Enum(
        "SystemConfigKey",
        {
            "Downloaders": "Downloaders",
            "Notifications": "Notifications",
            "MediaServers": "MediaServers",
        },
    )

    service_module.ServiceConfigHelper = _ServiceConfigHelper
    log_module.logger = _Logger()
    mixins_module.ConfigReloadMixin = _ConfigReloadMixin
    schema_message_module.Message = object
    schema_message_module.MessageResponse = object
    schema_system_module.NotificationConf = object
    schema_system_module.MediaServerConf = object
    schema_system_module.DownloaderConf = object

    app_module.helper = helper_module
    app_module.runtime = runtime_module
    app_module.schemas = schemas_module
    app_module.utils = utils_module
    helper_module.service = service_module
    runtime_module.extensions = runtime_extensions_module
    runtime_module.log = log_module
    runtime_module.reload = mixins_module
    runtime_extensions_module.service_config = service_module
    schemas_module.message = schema_message_module
    schemas_module.file = schema_file_module
    schemas_module.system = schema_system_module
    schemas_module.types = schema_types_module
    utils_module.mixins = mixins_module

    stub_modules = {
        "app": app_module,
        "app.helper": helper_module,
        "app.runtime": runtime_module,
        "app.runtime.extensions": runtime_extensions_module,
        "app.runtime.extensions.service": service_module,
        "app.runtime.log": log_module,
        "app.schemas": schemas_module,
        "app.schemas.message": schema_message_module,
        "app.schemas.file": schema_file_module,
        "app.schemas.system": schema_system_module,
        "app.schemas.types": schema_types_module,
        "app.utils": utils_module,
        "app.runtime.reload": mixins_module,
    }

    module_path = repo_root / "app" / "modules" / "__init__.py"
    module_spec = __import__("importlib.util").util.spec_from_file_location(
        "_test_downloader_base_module",
        module_path,
    )
    module = __import__("importlib.util").util.module_from_spec(module_spec)
    assert module_spec and module_spec.loader
    with patch.dict(sys.modules, stub_modules):
        module_spec.loader.exec_module(module)
    return module._DownloaderBase


DownloaderBase = _load_downloader_base()


def _build_base(path_mapping):
    """
    构造只依赖显式路径映射的下载器基类。
    """
    downloader = DownloaderBase.__new__(DownloaderBase)
    downloader.get_config = MagicMock(
        return_value=SimpleNamespace(path_mapping=path_mapping)
    )
    return downloader


def test_normalize_path_maps_moviepilot_path_to_downloader_path():
    """
    MoviePilot 访问路径应转换为下载器容器内路径。
    """
    downloader = _build_base([("/media", "/mnt/raid5/home_lt999lt")])

    result = downloader.normalize_path(Path("/media/video/downloads/movie"), "tr")

    assert result == "/mnt/raid5/home_lt999lt/video/downloads/movie"


def test_normalize_return_path_maps_downloader_path_back_to_moviepilot_path():
    """
    下载器容器内路径应转换回 MoviePilot 可访问路径。
    """
    downloader = _build_base([("/media", "/mnt/raid5/home_lt999lt")])

    result = downloader.normalize_return_path(
        Path("/mnt/raid5/home_lt999lt/video/downloads/TV/Show.mkv"), "tr"
    )

    assert result == "/media/video/downloads/TV/Show.mkv"


def test_path_mapping_matches_complete_path_segment_only():
    """
    路径映射只应命中完整路径段，避免误伤相似前缀。
    """
    downloader = _build_base([("/media", "/mnt/media")])

    result = downloader.normalize_return_path(Path("/mnt/media2/Show.mkv"), "tr")

    assert result == "/mnt/media2/Show.mkv"


def test_blank_path_mapping_entry_is_ignored():
    """
    空路径映射项应被忽略，继续使用后续有效配置。
    """
    downloader = _build_base(
        [("", "/downloads"), ("/media2", ""), ("/media", "/mnt/media")]
    )

    result = downloader.normalize_return_path(Path("/mnt/media/Show.mkv"), "tr")

    assert result == "/media/Show.mkv"


def test_normalize_path_strips_storage_prefix_after_mapping():
    """
    带存储类型前缀的路径映射后应返回下载器原生路径。
    """
    downloader = _build_base([("local:/media", "/downloads")])

    result = downloader.normalize_path(Path("local:/media/movie"), "qb")

    assert result == "/downloads/movie"


@pytest.mark.parametrize("reference", ["smb", "storage-account-a", "custom-drive"])
def test_storage_mapping_round_trip_preserves_storage_identity(reference):
    """
    类型、实例和插件 URI 下发为下载器原生路径，返回时必须恢复原始存储身份。
    """
    downloader = _build_base([(f"{reference}:/incoming", "/downloads")])

    outbound = downloader.normalize_path(Path(f"{reference}:/incoming/Movie/movie.mkv"), "qb")
    inbound = downloader.normalize_return_path(Path(outbound), "qb")

    assert outbound == "/downloads/Movie/movie.mkv"
    assert inbound == f"{reference}:/incoming/Movie/movie.mkv"
    assert downloader.normalize_return_path(Path("/downloads2/movie.mkv"), "qb") == "/downloads2/movie.mkv"


@pytest.mark.parametrize("reference", ["smb", "storage-account-a", "custom-drive"])
def test_unmapped_storage_uri_strips_only_reference(reference):
    """
    无需路径映射时同样去掉实例前缀，不能把协议部分发送给下载器。
    """
    downloader = _build_base([])
    assert downloader.normalize_path(Path(f"{reference}:/incoming/Movie.mkv"), "qb") == "/incoming/Movie.mkv"


@pytest.mark.parametrize("value", ["C:/Downloads/Movie.mkv", "Z:/Movies"])
def test_downloader_keeps_windows_drive_prefix(value):
    """
    下载器原生 Windows 盘符不能被通用存储 URI 拆分剥除。
    """
    assert _build_base([]).normalize_path(Path(value), "qb") == value


@pytest.mark.parametrize("reference", ["local", "storage-account-a"])
@pytest.mark.parametrize("download_root", ["F:/downloads/qb", "F:\\downloads\\qb\\"])
def test_windows_downloader_mapping_round_trip(reference, download_root):
    """
    NAS 上向 Windows 下载器下发路径并反向还原时，兼容两种分隔符、大小写和完整路径段。
    """
    storage_root = "/incoming" if reference == "local" else f"{reference}:/incoming"
    downloader = _build_base([(storage_root, download_root)])
    assert downloader.normalize_path(Path(f"{storage_root}/Show/episode.mkv"), "qb") == (
        "F:/downloads/qb/Show/episode.mkv"
    )
    for path in ("f:/Downloads/QB/Show/episode.mkv", r"F:\downloads\qb\Show\episode.mkv"):
        assert downloader.normalize_return_path(Path(path), "qb") == f"{storage_root}/Show/episode.mkv"
    assert downloader.normalize_return_path(Path("F:/downloads/qb2/movie.mkv"), "qb") == (
        "F:/downloads/qb2/movie.mkv"
    )
    assert downloader.normalize_path(Path(f"{storage_root}/G:/movie.mkv"), "qb") == (
        "F:/downloads/qb/G:/movie.mkv"
    )


def test_return_path_keeps_local_mapping_compatible():
    """
    旧 local 前缀映射仍返回普通本地路径。
    """
    downloader = _build_base([("local:/media", "/downloads")])

    assert downloader.normalize_return_path(Path("/downloads/movie.mkv"), "qb") == "/media/movie.mkv"
