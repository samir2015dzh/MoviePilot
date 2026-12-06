"""
影视元数据与图片的刮削编排。
"""

import os
import re
import shutil
import threading
from collections.abc import Iterator
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import List, Optional, Protocol, Self, Tuple, Union, cast
from urllib.parse import urlsplit

from app.application.configuration import (
    get_configured_system_config,
)
from app.application.storage import StorageHelper, StorageModuleCallPolicy, storage_module_invocation
from app.chain.base import ChainBase
from app.chain.media import MediaChain
from app.chain.storage import StorageChain
from app.domain.artwork import normalize_artwork
from app.domain.context import (
    MediaInfo,
)
from app.domain.meta.metabase import MetaBase
from app.domain.metainfo import MetaInfo, MetaInfoPath
from app.foundation.singleton import Singleton
from app.runtime.events import Event, eventmanager
from app.runtime.log import logger
from app.runtime.reload import ConfigReloadMixin
from app.schemas.file import FileItem as _SchemaFileItem
from app.schemas.media import resolve_media_identity
from app.schemas.types import (
    EventType,
    MediaSource,
    MediaType,
    ScrapingMetadata,
    ScrapingPolicy,
    ScrapingTarget,
    SystemConfigKey,
)


class ScrapingStreamResponsePort(Protocol):
    """
    刮削链流式保存图片所需的最小响应契约。

    :ivar status_code: 流式图片下载的 HTTP 响应状态码
    """

    status_code: int

    def __enter__(self) -> Self:
        """
        进入响应所有权上下文。

        :return: 当前流式响应对象，由上下文管理器持有其资源
        """
        ...

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        """
        退出上下文并释放响应资源。

        :param exc_type: 上下文中抛出的异常类型，正常退出时为 None
        :param exc_value: 上下文中抛出的异常实例，正常退出时为 None
        :param traceback: 异常调用栈，正常退出时为 None
        """
        ...

    def iter_content(self, *, chunk_size: int) -> Iterator[bytes]:
        """
        按固定块大小迭代响应字节。

        :param chunk_size: 每次迭代期望读取的字节块大小
        :return: 逐块提供响应字节的迭代器，可能包含需要调用方忽略的空块
        """
        ...


class ScrapingHttpPort(Protocol):
    """
    刮削链流式下载图片所需的同步 HTTP 端口。
    """

    def stream(
        self,
        url: str,
        *,
        proxies: Optional[dict[str, str]],
        ua: str,
    ) -> ScrapingStreamResponsePort:
        """
        打开由上下文负责释放的流式图片响应。

        :param url: 需要流式保存的图片完整地址
        :param proxies: 协议到代理地址的映射，None 表示未指定代理
        :param ua: 图片下载请求使用的 User-Agent
        :return: 支持上下文管理的流式响应，调用方须在上下文内消费并在退出时释放
        """
        ...


_scraping_http_lock = threading.RLock()
_scraping_http_port: Optional[ScrapingHttpPort] = None


def configure_scraping_http_port(http: ScrapingHttpPort) -> Optional[ScrapingHttpPort]:
    """
    由启动组合根装配刮削 HTTP 端口，并返回旧实现。
    """
    global _scraping_http_port
    with _scraping_http_lock:
        previous = _scraping_http_port
        _scraping_http_port = http
        return previous


def reset_scraping_http_port(http: Optional[ScrapingHttpPort] = None) -> None:
    """
    恢复指定刮削 HTTP 端口；省略参数时回到未装配状态。
    """
    global _scraping_http_port
    with _scraping_http_lock:
        _scraping_http_port = http


def _scraping_http_snapshot() -> ScrapingHttpPort:
    """
    读取刮削 HTTP 端口快照，未装配时稳定失败。
    """
    with _scraping_http_lock:
        http = _scraping_http_port
    if http is None:
        raise RuntimeError("刮削 HTTP 端口尚未由启动组合根装配")
    return http


scraping_lock = Lock()

current_umask = os.umask(0)
os.umask(current_umask)


class ScrapingOption:
    """
    刮削选项
    """

    type: ScrapingTarget = ScrapingTarget.TV
    metadata: ScrapingMetadata = ScrapingMetadata.NFO
    policy: ScrapingPolicy = ScrapingPolicy.MISSINGONLY

    def __init__(
            self,
            type: Union[str, ScrapingTarget],
            metadata: Union[str, ScrapingMetadata],
            value: Union[ScrapingPolicy, bool, str],
    ):
        """
        将目标、元数据种类和策略规范为枚举，兼容旧布尔配置。

        :param type: 待刮削的媒体目标类型或其枚举值文本
        :param metadata: 需要生成的元数据种类或其枚举值文本
        :param value: 刮削策略；旧布尔值 True 表示仅补缺，False 表示跳过
        :raises ValueError: 字符串无法转换为对应枚举值
        """
        if isinstance(type, ScrapingTarget):
            self.type = type
        elif isinstance(type, str):
            self.type = ScrapingTarget(type)
        if isinstance(metadata, ScrapingMetadata):
            self.metadata = metadata
        elif isinstance(metadata, str):
            self.metadata = ScrapingMetadata(metadata)
        if isinstance(value, bool):
            # 兼容旧的布尔值格式
            self.policy = ScrapingPolicy.MISSINGONLY if value else ScrapingPolicy.SKIP
        elif isinstance(value, ScrapingPolicy):
            self.policy = value
        elif isinstance(value, str):
            self.policy = ScrapingPolicy(value)
        else:
            logger.error(
                f"无效的刮削选项：type={type}, metadata={metadata}, value={value}"
            )

    @property
    def is_skip(self) -> bool:
        """
        是否跳过
        """
        return self.policy == ScrapingPolicy.SKIP

    @property
    def is_overwrite(self) -> bool:
        """
        是否覆盖模式
        """
        return self.policy == ScrapingPolicy.OVERWRITE


class ScrapingConfig:
    """
    媒体刮削配置
    """

    def __init__(
            self,
            config_dict: Optional[dict[str, Union[ScrapingPolicy, bool, str]]] = None,
    ) -> None:
        """
        初始化配置对象

        :param config_dict: 用户配置字典（扁平化格式），为 None 时使用默认配置
        """
        self._policies: dict[tuple[str, str], ScrapingOption] = {}
        if config_dict is None:
            config_dict = {}

        _config = self.get_default_config()
        for key, value in config_dict.items():
            _config[key] = value

        for key, value in _config.items():
            if "_" in key:
                item, metadata = key.split("_", 1)
                self._policies[(item, metadata)] = ScrapingOption(item, metadata, value)

    def option(
            self, item: Union[str, ScrapingTarget], metadata: Union[str, ScrapingMetadata]
    ) -> ScrapingOption:
        """
        返回指定目标和元数据种类的刮削策略，未配置时跳过。

        :param item: 媒体目标枚举或小写配置键
        :param metadata: 元数据种类枚举或小写配置键
        :return: 对应刮削选项，未配置项使用跳过策略
        """
        if isinstance(item, ScrapingTarget):
            item = item.name.lower()
        if isinstance(metadata, ScrapingMetadata):
            metadata = metadata.name.lower()

        return self._policies.get(
            (item, metadata), ScrapingOption(item, metadata, ScrapingPolicy.SKIP)
        )

    @classmethod
    def from_system_config(cls) -> "ScrapingConfig":
        """
        从系统配置加载

        :return: 合并系统配置与默认策略后的刮削配置实例
        """
        user_config = get_configured_system_config().get(SystemConfigKey.ScrapingSwitchs) or {}
        return cls(user_config)

    @staticmethod
    def get_default_config() -> dict[str, Union[ScrapingPolicy, bool, str]]:
        """
        获取默认配置字典
        """
        config_items = [
            f"{mt}_{md}"
            for mt, mds in [
                (
                    "movie",
                    ["nfo", "poster", "backdrop", "logo", "disc", "banner", "thumb", "clearart", "landscape"],
                ),
                ("tv", ["nfo", "poster", "backdrop", "logo", "banner", "thumb", "clearart", "landscape"]),
                ("season", ["nfo", "poster", "backdrop", "banner", "thumb", "landscape"]),
                ("episode", ["nfo", "thumb"]),
            ]
            for md in mds
        ]
        return {
            item: ScrapingPolicy.MISSINGONLY for item in config_items
        }


class ScrapingChain(ChainBase, ConfigReloadMixin, metaclass=Singleton):
    """
    统一处理影视元数据刮削，不承担媒体识别职责。
    """

    CONFIG_WATCH = {SystemConfigKey.ScrapingSwitchs.value}

    IMAGE_METADATA_MAP = {
        "poster": ScrapingMetadata.POSTER,
        "backdrop": ScrapingMetadata.BACKDROP,
        "fanart": ScrapingMetadata.BACKDROP,
        "background": ScrapingMetadata.BACKDROP,
        "show4kbackground": ScrapingMetadata.BACKDROP,
        "movie4kbackground": ScrapingMetadata.BACKDROP,
        "logo": ScrapingMetadata.LOGO,
        "clearlogo": ScrapingMetadata.LOGO,
        "disc": ScrapingMetadata.DISC,
        "cdart": ScrapingMetadata.DISC,
        "banner": ScrapingMetadata.BANNER,
        "thumb": ScrapingMetadata.THUMB,
        "episode-thumb": ScrapingMetadata.THUMB,
        "landscape": ScrapingMetadata.LANDSCAPE,
        "clearart": ScrapingMetadata.CLEARART,
    }

    IMAGE_ALIASES = {
        "backdrop": ["fanart"],
        "fanart": ["backdrop"],
        "thumb": ["landscape"],
        "landscape": ["thumb"],
    }

    # SVG 作为矢量原图保存，并由实际内容校验后交给媒体服务器读取。
    IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".svg"})
    def __init__(self) -> None:
        """
        初始化存储访问和当前刮削策略。
        """
        super().__init__()
        self.storagechain = StorageChain()
        self.scraping_policies = ScrapingConfig.from_system_config()

    def on_config_changed(self) -> None:
        """
        重新读取刮削策略，供后续任务采用最新配置。
        """
        self.scraping_policies = ScrapingConfig.from_system_config()

    @staticmethod
    def _cleanup_temp_file(path: Optional[Path]) -> None:
        """
        清理临时刮削文件

        :param path: 临时文件路径
        """
        if not path or not path.exists():
            return
        try:
            path.unlink()
        except OSError as err:
            logger.warn(f"临时文件清理失败：{path} - {err}")

    @staticmethod
    def _should_scrape(
            scraping_option: ScrapingOption,
            file_exists: bool,
            global_overwrite: bool = False,
    ) -> bool:
        """
        判断是否应该执行刮削操作

        :param scraping_option: 刮削选项对象
        :param file_exists: 文件是否已存在
        :param global_overwrite: 全局覆盖标志
        :return: 是否应该刮削
        """
        if scraping_option.is_skip:
            logger.info(
                f"{scraping_option.type.value} {scraping_option.metadata.value} 刮削策略 {scraping_option.policy.value}"
            )
            return False

        if not file_exists:
            return True

        if scraping_option.is_overwrite or global_overwrite:
            logger.info(
                f"{scraping_option.type.value} {scraping_option.metadata.value} 文件存在，"
                f"{'配置为覆盖' if scraping_option.is_overwrite else '配置为全局覆盖'}"
            )
            return True
        else:
            logger.info(
                f"{scraping_option.type.value} {scraping_option.metadata.value} 文件已存在，跳过"
            )
            return False

    def _save_file(
            self, fileitem: _SchemaFileItem, path: Path, content: Union[bytes, str]
    ) -> None:
        """
        保存或上传文件

        :param fileitem: 关联的媒体文件项
        :param path: 元数据文件路径
        :param content: 文件内容
        :raises OSError: 存储拒绝上传或本地临时文件写入失败
        """
        if not fileitem or not content or not path:
            return
        tmp_file_path = None
        try:
            # delete_on_close 是 Python 3.12 才支持的参数，使用 delete=False 后手动清理以兼容低版本。
            with NamedTemporaryFile(delete=False, suffix=path.suffix) as tmp_file:
                tmp_file_path = Path(tmp_file.name)
                if isinstance(content, bytes):
                    tmp_file.write(content)
                else:
                    tmp_file.write(content.encode("utf-8"))
                tmp_file.flush()

            # 刮削文件只需要读写权限
            tmp_file_path.chmod(0o666 & ~current_umask)

            item = self.storagechain.upload_file(
                fileitem=fileitem, path=tmp_file_path, new_name=path.name
            )
            if item:
                logger.info(f"已保存文件：{item.path}")
            else:
                logger.warn(f"文件保存失败：{path}")
                raise OSError(f"文件保存失败：{path}")
        finally:
            self._cleanup_temp_file(tmp_file_path)

    def _download_and_save_image(
            self,
            fileitem: _SchemaFileItem,
            path: Path,
            url: str,
            reuse_targets: Optional[List[Tuple[_SchemaFileItem, Path]]] = None,
    ) -> None:
        """
        下载一次图片并写入一个或多个目标文件。

        首个目标上传成功后，后续目标优先尝试同存储硬链接；不支持或链接失败时，
        从同一份下载临时文件复制后上传，避免重复请求远端地址。
        图片格式按内容确认，受支持的 SVG 会保留矢量原图和 ``.svg`` 后缀。

        :param fileitem: 首个图片目标所在的目录项
        :param path: 首个图片目标路径
        :param url: 图片下载 URL
        :param reuse_targets: 复用本次下载的其它目录项和路径
        """
        if not fileitem or not url or not path:
            return

        targets = [(fileitem, path)] + list(reuse_targets or [])
        downloaded_path: Optional[Path] = None
        try:
            logger.info(f"正在下载图片：{url} ...")
            downloaded = self._download_image_to_temp(url=url, suffix=path.suffix)
            if not downloaded:
                return
            downloaded_path, image_suffix = downloaded

            source_item: Optional[_SchemaFileItem] = None
            saved_targets: set[tuple[Optional[str], str]] = set()
            for target_item, target_path in targets:
                if not target_item or not target_path:
                    continue
                target_path = target_path.with_suffix(image_suffix)
                target_key = (target_item.storage, str(target_path))
                if target_key in saved_targets:
                    continue
                saved_targets.add(target_key)

                if self._reuse_image_file(source_item, target_item, target_path):
                    continue

                item = self._upload_downloaded_image(
                    fileitem=target_item,
                    path=target_path,
                    downloaded_path=downloaded_path,
                )
                if item and source_item is None:
                    source_item = item
                if item:
                    logger.info(f"已保存图片：{item.path}")
                else:
                    logger.warn(f"图片保存失败：{target_path}")
        except Exception as err:
            if isinstance(err, ValueError) and self._normalize_image_suffix(url) == ".svg":
                logger.warn(f"跳过不支持的 SVG 图片：{url} - {err}")
            else:
                logger.error(f"{url} 图片下载失败：{str(err)}！")
        finally:
            self._cleanup_temp_file(downloaded_path)

    def _reuse_image_file(
            self,
            source_item: Optional[_SchemaFileItem],
            target_item: _SchemaFileItem,
            target_path: Path,
    ) -> bool:
        """
        在同一存储中尝试复用已保存图片；失败交由调用方从本地副本上传。

        :param source_item: 本次下载已写入的图片文件项；尚未保存时为 None
        :param target_item: 后续图片目标所在的目录项
        :param target_path: 后续图片完整保存路径
        :return: 已通过硬链接保存目标图片时返回 True
        """
        if not source_item or source_item.storage != target_item.storage:
            return False
        try:
            if self.storagechain.link_file(source_item, target_path):
                logger.info(f"已通过硬链接保存图片：{target_path}")
                return True
        except Exception as err:
            logger.debug(f"图片硬链接不可用，改用下载副本上传：{target_path} - {err}")
        return False

    def _download_image_to_temp(self, url: str, suffix: str) -> Optional[Tuple[Path, str]]:
        """
        将远程图片流式下载到本地临时文件。

        :param url: 图片下载 URL
        :param suffix: 临时文件后缀，用于保留图片格式提示
        :return: 下载完成的临时文件及按实际图片内容确定的后缀；请求失败时返回 None
        """
        http = _scraping_http_snapshot()
        response = http.stream(
            url,
            proxies=self.runtime_config.proxy,
            ua=self.runtime_config.normal_user_agent,
        )
        with response as result:
            if not result or result.status_code != 200:
                logger.info(f"{url} 图片下载失败")
                return None

            tmp_file_path: Optional[Path] = None
            try:
                # delete_on_close 是 Python 3.12 才支持的参数，使用 delete=False 后手动清理以兼容低版本。
                with NamedTemporaryFile(delete=False, suffix=suffix) as tmp_file:
                    tmp_file_path = Path(tmp_file.name)
                    for chunk in result.iter_content(chunk_size=8192):
                        if chunk:
                            tmp_file.write(chunk)
                    tmp_file.flush()

                original_content = tmp_file_path.read_bytes()
                image_content, image_suffix = normalize_artwork(original_content)
                if image_content != original_content:
                    tmp_file_path.write_bytes(image_content)
                # 刮削的图片只需要读写权限
                tmp_file_path.chmod(0o666 & ~current_umask)
                return tmp_file_path, image_suffix
            except Exception:
                self._cleanup_temp_file(tmp_file_path)
                raise

    def _upload_downloaded_image(
            self,
            fileitem: _SchemaFileItem,
            path: Path,
            downloaded_path: Path,
    ) -> Optional[_SchemaFileItem]:
        """
        从已下载的主临时文件复制一份并上传到目标路径。

        :param fileitem: 目标目录项
        :param path: 目标图片路径
        :param downloaded_path: 本次请求产生的主临时文件
        :return: 上传后的文件项；上传失败时返回 None
        """
        upload_path: Optional[Path] = None
        try:
            # 每次上传使用独立副本，因为存储适配器成功后会删除本地源文件。
            with NamedTemporaryFile(delete=False, suffix=path.suffix) as upload_file:
                upload_path = Path(upload_file.name)
            shutil.copyfile(downloaded_path, upload_path)
            upload_path.chmod(0o666 & ~current_umask)
            return self.storagechain.upload_file(
                fileitem=fileitem,
                path=upload_path,
                new_name=path.name,
            )
        except Exception as err:
            logger.warn(f"图片上传失败：{path} - {err}")
            return None
        finally:
            self._cleanup_temp_file(upload_path)

    @classmethod
    def _normalize_image_suffix(cls, value: Optional[str]) -> str:
        """
        将图片地址或文件名的扩展名归一为受支持的小写后缀。

        :param value: 图片 URL 或来源文件名
        :return: ``.jpg``、``.png``、``.webp`` 或 ``.svg`` 等归一后的后缀
        """
        suffix = Path(urlsplit(value or "").path).suffix.lower()
        if suffix == ".jpeg":
            return ".jpg"
        if suffix in cls.IMAGE_EXTENSIONS:
            return suffix
        return ".jpg"

    @classmethod
    def _normalize_image_filename(cls, filename: Optional[str]) -> Optional[str]:
        """
        归一图片文件名大小写与扩展名，避免同类型文件因 URL 写法不同重复落盘。

        :param filename: 刮削源提供的图片文件名
        :return: 归一后的文件名；输入为空时返回 None
        """
        if not filename:
            return None
        path = Path(urlsplit(filename).path)
        stem = path.stem.lower()
        canonical_names = {
            "show4kbackground": "background",
            "movie4kbackground": "background",
            "clearlogo": "logo",
        }
        stem = canonical_names.get(stem, stem)
        return f"{stem}{cls._normalize_image_suffix(filename)}"

    @classmethod
    def _get_image_metadata_type(
            cls,
            image_name: str,
            item_type: ScrapingTarget,
            current_fileitem: Optional[_SchemaFileItem] = None,
    ) -> Tuple[Optional[ScrapingMetadata], bool]:
        """
        按去扩展名后的图片名精确解析元数据类型。

        季图片保留 ``seasonNN-`` 和 ``season-specials-`` 前缀；单集媒体文件同名
        图片及 ``*-thumb`` 是既有来源约定，仍按缩略图处理。返回值第二项标记
        Fanart 的 4K 背景来源，供独立开关过滤。

        :param image_name: 刮削源图片文件名
        :param item_type: 当前刮削目标层级
        :param current_fileitem: 当前媒体文件，用于识别单集同名图片
        :return: 元数据类型与是否为 4K 背景的标记
        """
        stem = Path(image_name).stem.lower()
        lookup_stem = stem

        season_match = re.match(r"^season(?:\d+|-specials)-(.+)$", stem)
        if season_match:
            lookup_stem = season_match.group(1)

        is_4k_background = lookup_stem in {"show4kbackground", "movie4kbackground"}

        if lookup_stem == "episode-thumb" and item_type != ScrapingTarget.EPISODE:
            return None, is_4k_background
        metadata_type = cls.IMAGE_METADATA_MAP.get(lookup_stem)
        if metadata_type:
            return metadata_type, is_4k_background

        if item_type == ScrapingTarget.EPISODE:
            media_stem = Path(current_fileitem.path).stem.lower() if current_fileitem and current_fileitem.path else ""
            if media_stem and stem in {media_stem, f"{media_stem}-thumb"}:
                return ScrapingMetadata.THUMB, is_4k_background

        return None, is_4k_background

    @staticmethod
    def _matches_image_season(
            image_name: str,
            item_type: ScrapingTarget,
            season_number: Optional[int],
    ) -> bool:
        """
        限定季前缀图片只用于对应季目录，整剧根目录刮削不消费季图片。

        :param image_name: 来源图片文件名
        :param item_type: 当前刮削层级
        :param season_number: 当前季号；None 表示不按季号过滤
        :return: 图片符合当前刮削上下文时返回 True
        """
        stem = Path(image_name).stem.lower()
        match = re.match(r"^season(\d+|-specials)-", stem)
        if not match:
            return True
        if item_type == ScrapingTarget.TV:
            logger.info(f"当前为电视剧根目录刮削，跳过季图片：{image_name}")
            return False
        if item_type != ScrapingTarget.SEASON or season_number is None:
            return True
        image_season = 0 if match.group(1) == "-specials" else int(match.group(1))
        if image_season != season_number:
            logger.info(f"当前刮削季为：{season_number}，跳过非本季图片：{image_name}")
            return False
        return True

    @classmethod
    def _image_type_stems(
            cls,
            image_path: Path,
            metadata_type: ScrapingMetadata,
    ) -> set[str]:
        """
        返回同一图片类型可接受的文件名主体。

        :param image_path: 当前目标图片路径
        :param metadata_type: 当前图片元数据类型
        :return: 用于大小写不敏感存在性判断的文件名主体集合
        """
        stem = image_path.stem.lower()
        aliases = {
            key
            for key, value in cls.IMAGE_METADATA_MAP.items()
            if value == metadata_type and not key.startswith("season")
        }
        if metadata_type in {ScrapingMetadata.THUMB, ScrapingMetadata.LANDSCAPE}:
            aliases.update({"thumb", "landscape"})
        if stem in aliases:
            return aliases
        return {stem}

    def _image_exists_for_type(
            self,
            fileitem: _SchemaFileItem,
            image_path: Path,
            metadata_type: ScrapingMetadata,
            directory_cache: dict[tuple[str, str], set[str]],
    ) -> bool:
        """
        按图片类型和受支持扩展名判断目标目录是否已有图片。

        精确查询优先，未命中时只列举一次目标目录，并忽略文件名及扩展名大小写。

        :param fileitem: 目标目录项
        :param image_path: 期望图片路径
        :param metadata_type: 当前图片元数据类型
        :param directory_cache: 本次刮削的目录文件名缓存
        :return: 已存在同类型图片时返回 True
        """
        if not fileitem.storage or not fileitem.path:
            return False
        existing_item = self.storagechain.get_file_item(storage=fileitem.storage, path=image_path)
        if existing_item and existing_item.type == "file":
            return True

        cache_key = (fileitem.storage, str(fileitem.path))
        names = directory_cache.get(cache_key)
        if names is None:
            names = set()
            children = self.storagechain.list_files(fileitem, recursion=False)
            if isinstance(children, list):
                names = {
                    child.name.lower()
                    for child in children
                    if child.type == "file" and child.name
                }
            directory_cache[cache_key] = names

        stems = self._image_type_stems(image_path=image_path, metadata_type=metadata_type)
        return any(
            Path(name).stem in stems
            and (
                ".jpg" if Path(name).suffix.lower() == ".jpeg" else Path(name).suffix.lower()
            ) in self.IMAGE_EXTENSIONS
            for name in names
        )

    def _get_target_fileitem_and_path(
            self,
            current_fileitem: _SchemaFileItem,
            item_type: ScrapingTarget,
            metadata_type: ScrapingMetadata,
            filename_hint: Optional[str] = None,
            parent_fileitem: Optional[_SchemaFileItem] = None,
    ) -> Tuple[_SchemaFileItem, Optional[Path]]:
        """
        根据当前上下文、刮削项类型和元数据类型生成目标 FileItem 和 Path
        处理 NFO 和图片文件的命名约定及存储位置
        """
        target_dir_item = current_fileitem
        target_dir_path = Path(cast(str, current_fileitem.path))
        normalized_hint = self._normalize_image_filename(filename_hint)
        final_filename = filename_hint if metadata_type == ScrapingMetadata.NFO else normalized_hint

        # 针对 NFO 文件的特殊命名和存储逻辑
        if metadata_type == ScrapingMetadata.NFO:
            if item_type == ScrapingTarget.MOVIE:
                if current_fileitem.type == "file":
                    # 电影文件NFO: 放在电影文件同级目录，名称与电影文件主体一致，后缀.nfo
                    final_filename = f"{target_dir_path.stem}.nfo"
                    parent_item = (
                        parent_fileitem
                        or self.storagechain.get_parent_item(current_fileitem)
                    )
                    if not parent_item or not parent_item.path:
                        logger.error(
                            f"无法获取文件 {current_fileitem.path} 的父目录项。"
                        )
                        return (
                            current_fileitem,
                            None,
                        )
                    target_dir_item = parent_item
                    target_dir_path = Path(parent_item.path)
                else:
                    # 电影目录NFO (例如蓝光原盘): 放在电影目录内，名称与目录名主体一致，后缀.nfo
                    final_filename = f"{target_dir_path.name}.nfo"
            elif item_type == ScrapingTarget.TV:
                # 电视剧根目录NFO: 放在剧集根目录内，命名为 tvshow.nfo
                final_filename = "tvshow.nfo"
            elif item_type == ScrapingTarget.SEASON:
                # 电视剧季目录NFO: 放在季目录内，命名为 season.nfo
                final_filename = "season.nfo"
            elif item_type == ScrapingTarget.EPISODE:
                # 电视剧集文件NFO: 放在集文件同级目录，名称与集文件主体一致，后缀.nfo
                final_filename = f"{target_dir_path.stem}.nfo"
                parent_item = parent_fileitem or self.storagechain.get_parent_item(
                    current_fileitem
                )
                if not parent_item or not parent_item.path:
                    logger.error(f"无法获取文件 {current_fileitem.path} 的父目录项。")
                    return current_fileitem, None
                target_dir_item = parent_item
                target_dir_path = Path(parent_item.path)
        # 图片通常是放在当前目录 (current_fileitem) 下
        # Jellyfin/Kodi 等在季目录内使用通用图片名，而不是 season01-poster.jpg
        elif item_type == ScrapingTarget.SEASON:
            season_image_name_map = {
                ScrapingMetadata.POSTER: "poster",
                ScrapingMetadata.BANNER: "banner",
                ScrapingMetadata.THUMB: "thumb",
                ScrapingMetadata.BACKDROP: "backdrop",
                ScrapingMetadata.LANDSCAPE: "landscape",
            }
            if season_image_name := season_image_name_map.get(metadata_type):
                hint_ext = self._normalize_image_suffix(filename_hint)
                final_filename = f"{season_image_name}{hint_ext}"
        elif item_type == ScrapingTarget.MOVIE and current_fileitem.type == "file":
            # 电影文件的图片应与视频文件同级保存，避免把图片路径拼到文件名下面。
            parent_item = parent_fileitem or self.storagechain.get_parent_item(
                current_fileitem
            )
            if not parent_item or not parent_item.path:
                logger.error(f"无法获取文件 {current_fileitem.path} 的父目录项。")
                return current_fileitem, None
            target_dir_item = parent_item
            target_dir_path = Path(parent_item.path)
        # 如果是 EPISODE 类型的图片（如thumb），通常也是放在文件同级目录，文件名与视频文件一致
        elif (
                metadata_type in [ScrapingMetadata.THUMB]
                and item_type == ScrapingTarget.EPISODE
        ):
            hint_ext = self._normalize_image_suffix(filename_hint)
            final_filename = f"{target_dir_path.stem}{hint_ext}"
            parent_item = parent_fileitem or self.storagechain.get_parent_item(
                current_fileitem
            )
            if not parent_item or not parent_item.path:
                logger.error(f"无法获取文件 {current_fileitem.path} 的父目录项。")
                return current_fileitem, None
            target_dir_item = parent_item
            target_dir_path = Path(parent_item.path)
        # TODO: 考虑其他图片类型是否也需要保存到父目录

        if not final_filename:
            logger.error(
                f"无法为 {item_type.value} - {metadata_type.value} 确定文件名。filename_hint: {filename_hint}"
            )
            return current_fileitem, None

        target_full_path = target_dir_path / final_filename
        return target_dir_item, target_full_path

    def _get_target_fileitems_and_paths(
            self,
            current_fileitem: _SchemaFileItem,
            item_type: ScrapingTarget,
            metadata_type: ScrapingMetadata,
            filename_hint: Optional[str] = None,
            parent_fileitem: Optional[_SchemaFileItem] = None,
    ) -> List[Tuple[_SchemaFileItem, Path]]:
        """
        根据刮削上下文生成一个或多个保存目标。

        季目录始终使用通用图片名；开启根目录写入时额外保存 season 前缀图片。
        是否补缺或覆盖仍由调用方对每个目标独立判断。

        :param current_fileitem: 当前刮削的目录或文件
        :param item_type: 刮削目标类型
        :param metadata_type: 元数据类型
        :param filename_hint: 刮削源返回的文件名，季图片可带 season 前缀
        :param parent_fileitem: 已知父目录，未提供时按需查询存储
        :return: 按保存顺序排列的目录项和目标路径
        """
        target_item, target_path = self._get_target_fileitem_and_path(
            current_fileitem=current_fileitem,
            item_type=item_type,
            metadata_type=metadata_type,
            filename_hint=filename_hint,
            parent_fileitem=parent_fileitem,
        )
        targets = [(target_item, target_path)] if target_path else []

        if (
                not self.runtime_config.scrap_season_image_to_root
                or item_type != ScrapingTarget.SEASON
                or not current_fileitem.path
                or not filename_hint
                or not filename_hint.lower().startswith("season")
                or metadata_type not in {
                    ScrapingMetadata.POSTER,
                    ScrapingMetadata.BANNER,
                    ScrapingMetadata.THUMB,
                    ScrapingMetadata.BACKDROP,
                    ScrapingMetadata.LANDSCAPE,
                }
        ):
            return targets

        season_parent_item = parent_fileitem or self.storagechain.get_parent_item(
            current_fileitem
        )
        if not season_parent_item:
            logger.warn(f"无法获取季目录 {current_fileitem.path} 的父目录项，跳过根目录季图片")
            return targets

        season_root_path = Path(current_fileitem.path).with_name(
            self._normalize_image_filename(filename_hint) or filename_hint
        )
        root_target = (season_parent_item, season_root_path)
        if root_target not in targets:
            targets.insert(0, root_target)
        return targets

    def _expand_with_aliases(
            self,
            targets: List[Tuple[_SchemaFileItem, Path]],
            item_type: ScrapingTarget,
    ) -> List[Tuple[_SchemaFileItem, Path]]:
        """
        为兼容多媒体服务器，扩展图片保存目标列表，添加别名文件。
        例如 backdrop.jpg 同时保存为 fanart.jpg，thumb.jpg 同时保存为 landscape.jpg。
        """
        expanded = list(targets)
        if not self.runtime_config.scrap_image_alias:
            return expanded
        for base_item, image_path in list(targets):
            if not image_path:
                continue
            stem = image_path.stem.lower()
            ext = image_path.suffix
            # 跳过 season 前缀文件（如 season01-poster.jpg）
            if stem.startswith("season"):
                continue
            aliases = self.IMAGE_ALIASES.get(stem)
            if not aliases:
                continue
            for alias in aliases:
                alias_meta_type = self.IMAGE_METADATA_MAP.get(alias)
                if alias_meta_type:
                    alias_option = self.scraping_policies.option(item_type, alias_meta_type)
                    if alias_option.is_skip:
                        continue
                alias_path = image_path.with_name(f"{alias}{ext}")
                alias_target = (base_item, alias_path)
                if alias_target not in expanded:
                    expanded.append(alias_target)
        return expanded

    def metadata_nfo(
            self,
            meta: MetaBase,
            mediainfo: MediaInfo,
            season: Optional[int] = None,
            episode: Optional[int] = None,
    ) -> Optional[str]:
        """
        获取NFO文件内容文本

        :param meta: 元数据
        :param mediainfo: 媒体信息
        :param season: 季号
        :param episode: 集号
        """
        return cast(Optional[str], self.run_module(
            "metadata_nfo",
            meta=meta,
            mediainfo=mediainfo,
            season=season,
            episode=episode,
        ))

    def metadata_img(
            self,
            mediainfo: MediaInfo,
            season: Optional[int] = None,
            episode: Optional[int] = None,
    ) -> Optional[dict[str, str]]:
        """
        获取图片名称和url，合并所有模块的结果。
        优先使用高优先级模块的图片，低优先级模块补充缺失的图片类型。
        """
        # 插件扩展来源没有宿主内置刮削器，优先让插件按自身来源返回图片地址；
        # 内置来源仍保留原有多模块合并逻辑，避免改变既有图片补全顺序。
        if mediainfo and mediainfo.media_source not in tuple(MediaSource):
            plugin_images = self.run_module(
                "metadata_img",
                mediainfo=mediainfo,
                season=season,
                episode=episode,
            )
            if isinstance(plugin_images, dict):
                return plugin_images or None
        merged: dict[str, str] = {}
        for module in sorted(
            self.modulemanager.get_running_modules("metadata_img"),
            key=lambda x: x.get_priority(),
        ):
            try:
                result = module.metadata_img(
                    mediainfo=mediainfo, season=season, episode=episode
                )
                if result and isinstance(result, dict):
                    for name, url in result.items():
                        merged.setdefault(name, url)
            except Exception as err:
                logger.error(f"获取 {module.get_name()} 图片失败：{str(err)}")
        return merged or None

    @eventmanager.register(EventType.MetadataScrape)
    def scrape_metadata_event(self, event: Event) -> None:
        """
        监控手动刮削事件
        """
        if not event:
            return
        event_data = event.event_data if isinstance(event.event_data, dict) else {}
        fileitem = event_data.get("fileitem")
        file_list: List[str] = list(dict.fromkeys(event_data.get("file_list") or []))
        meta: Optional[MetaBase] = event_data.get("meta")
        mediainfo: Optional[MediaInfo] = event_data.get("mediainfo")
        overwrite = event_data.get("overwrite", False)
        if not isinstance(fileitem, _SchemaFileItem) or not fileitem.path or not fileitem.storage:
            return

        # 事件内先展开路径再逐项刮削，整个批次沿用同一入口账号。
        storage_policy = StorageModuleCallPolicy(fileitem.storage, methods=())
        storage, file_path = storage_policy.storage_id, fileitem.path
        fileitem = fileitem.model_copy(update={"storage": storage_policy.storage_id})
        with scraping_lock, storage_policy.reference_scope():
            if not self.storagechain.get_item(fileitem):
                logger.warn(f"文件项不存在：{fileitem.path}")
                return
            if fileitem.type == "file":
                self.scrape_metadata(
                    fileitem=fileitem,
                    mediainfo=mediainfo,
                    init_folder=True,
                    parent=self.storagechain.get_parent_item(fileitem),
                    overwrite=overwrite,
                )
            else:
                if file_list:
                    # 如果是BDMV原盘目录，只对根目录进行刮削，不处理子目录
                    if self.storagechain.is_bluray_folder(fileitem):
                        logger.info(
                            f"检测到BDMV原盘目录，只对根目录进行刮削：{fileitem.path}"
                        )
                        self.scrape_metadata(
                            fileitem=fileitem,
                            mediainfo=mediainfo,
                            init_folder=True,
                            recursive=False,
                            overwrite=overwrite,
                        )
                    else:
                        all_dirs: set[Path] = set()
                        root_path = Path(file_path)

                        logger.debug(f"开始收集目录，根目录：{root_path}")
                        all_dirs.add(root_path)

                        for sub_file in file_list:
                            sub_path = Path(sub_file)
                            current_path = sub_path.parent
                            while (
                                    current_path != root_path
                                    and current_path.is_relative_to(root_path)
                            ):
                                all_dirs.add(current_path)
                                current_path = current_path.parent

                        if (
                                getattr(mediainfo, "type", None) == MediaType.TV
                                and root_path.parent != root_path
                                and (
                                    root_path.name in self.runtime_config.season_zero_names
                                    or MetaInfo(root_path.name).begin_season is not None
                                )
                        ):
                            # 整理事件可能以季目录为根，补回剧集根目录才能触发电视剧分支。
                            all_dirs.add(root_path.parent)

                        logger.debug(f"共收集到 {len(all_dirs)} 个目录")

                        # 2. 初始化一遍子目录，但不处理文件
                        for sub_dir in sorted(
                                all_dirs,
                                key=lambda item: (len(item.parts), item.as_posix()),
                        ):
                            sub_dir_item = self.storagechain.get_file_item(
                                storage=storage, path=sub_dir
                            )
                            if sub_dir_item:
                                logger.info(f"为目录生成海报和nfo：{sub_dir}")
                                # 初始化目录元数据，但不处理文件
                                self.scrape_metadata(
                                    fileitem=sub_dir_item,
                                    mediainfo=mediainfo,
                                    init_folder=True,
                                    recursive=False,
                                    overwrite=overwrite,
                                )
                            else:
                                logger.warn(f"无法获取目录项：{sub_dir}")

                        logger.info(f"开始刮削 {len(file_list)} 个文件")
                        for sub_file_path in sorted(file_list):
                            sub_file_item = self.storagechain.get_file_item(
                                storage=storage, path=Path(sub_file_path)
                            )
                            if sub_file_item:
                                self.scrape_metadata(
                                    fileitem=sub_file_item,
                                    mediainfo=mediainfo,
                                    init_folder=False,
                                    overwrite=overwrite,
                                )
                            else:
                                logger.warn(f"无法获取文件项：{sub_file_path}")
                else:
                    logger.info(f"开始刮削目录 {fileitem.path} ...")
                    self.scrape_metadata(
                        fileitem=fileitem,
                        meta=meta,
                        init_folder=True,
                        mediainfo=mediainfo,
                        overwrite=overwrite,
                    )

    def _scrape_nfo_generic(
            self,
            current_fileitem: _SchemaFileItem,
            meta: MetaBase,
            mediainfo: MediaInfo,
            item_type: ScrapingTarget,
            parent_fileitem: Optional[_SchemaFileItem] = None,
            overwrite: bool = False,
            season_number: Optional[int] = None,
            episode_number: Optional[int] = None,
    ) -> None:
        """
        NFO 刮削
        """
        nfo_option = self.scraping_policies.option(item_type, ScrapingMetadata.NFO)

        if nfo_option.is_skip:
            logger.info(
                f"{item_type.value} {ScrapingMetadata.NFO.value} 刮削策略 {nfo_option.policy.value}"
            )
            return

        base_item, nfo_path = self._get_target_fileitem_and_path(
            current_fileitem=current_fileitem,
            item_type=item_type,
            metadata_type=ScrapingMetadata.NFO,
            parent_fileitem=parent_fileitem,
        )

        if not nfo_path or not base_item.storage:
            return

        file_exists = self.storagechain.get_file_item(
            storage=base_item.storage, path=nfo_path
        )

        if self._should_scrape(nfo_option, bool(file_exists), overwrite):
            nfo_content = self.metadata_nfo(
                meta=meta,
                mediainfo=mediainfo,
                season=season_number,
                episode=episode_number,
            )
            if nfo_content:
                self._save_file(fileitem=base_item, path=nfo_path, content=nfo_content)
            else:
                logger.warn(f"{nfo_path.name} NFO 文件生成失败！")

    def _scrape_images_generic(
            self,
            current_fileitem: _SchemaFileItem,
            mediainfo: MediaInfo,
            item_type: ScrapingTarget,
            parent_fileitem: Optional[_SchemaFileItem] = None,
            overwrite: bool = False,
            season_number: Optional[int] = None,
            episode_number: Optional[int] = None,
    ) -> None:
        """
        图片刮削
        """
        if item_type == ScrapingTarget.EPISODE:
            image_dict = self.metadata_img(
                mediainfo=mediainfo, season=season_number, episode=episode_number
            )
        elif item_type == ScrapingTarget.SEASON:
            image_dict = self.metadata_img(mediainfo=mediainfo, season=season_number)
        else:
            image_dict = self.metadata_img(mediainfo=mediainfo)

        if not image_dict:
            logger.info(f"未获取到 {item_type.value} 的图片信息，跳过图片刮削。")
            return

        pending_targets: dict[str, list[Tuple[_SchemaFileItem, Path]]] = {}
        directory_cache: dict[tuple[str, str], set[str]] = {}
        seen_targets: set[tuple[str, str, str]] = set()

        for image_name, image_url in image_dict.items():
            metadata_type, is_4k_background = self._get_image_metadata_type(
                image_name=image_name,
                item_type=item_type,
                current_fileitem=current_fileitem,
            )
            if not metadata_type:
                logger.debug(
                    f"未找到图片类型 {image_name} 对应的 ScrapingMetadata，跳过。"
                )
                continue
            if is_4k_background and not self.runtime_config.scrap_4k_background:
                logger.info(f"已关闭 4K 背景图刮削，跳过：{image_name}")
                continue

            option = self.scraping_policies.option(item_type, metadata_type)
            if option.is_skip:
                logger.info(
                    f"{item_type.value} {option.metadata.value} 刮削策略 {option.policy.value}"
                )
                continue

            if not self._matches_image_season(image_name, item_type, season_number):
                continue

            # 按配置生成季图片的根目录和季目录目标，再逐个应用刮削策略。
            image_targets = self._get_target_fileitems_and_paths(
                current_fileitem=current_fileitem,
                item_type=item_type,
                metadata_type=metadata_type,
                filename_hint=image_name,
                parent_fileitem=parent_fileitem,
            )

            # 扩展别名目标（如 backdrop→fanart, thumb→landscape）。
            image_targets = self._expand_with_aliases(image_targets, item_type)

            for base_item, image_path in image_targets:
                if not image_path or not base_item.storage:
                    continue
                target_key = (base_item.storage, str(image_path.parent), image_path.stem.lower())
                if target_key in seen_targets:
                    continue
                seen_targets.add(target_key)

                file_exists = self._image_exists_for_type(
                    fileitem=base_item,
                    image_path=image_path,
                    metadata_type=metadata_type,
                    directory_cache=directory_cache,
                )
                if self._should_scrape(option, file_exists, overwrite):
                    pending_targets.setdefault(str(image_url), []).append(
                        (base_item, image_path)
                    )

        for image_url, targets in pending_targets.items():
            first_item, first_path = targets[0]
            if len(targets) == 1:
                self._download_and_save_image(
                    fileitem=first_item,
                    path=first_path,
                    url=image_url,
                )
            else:
                self._download_and_save_image(
                    fileitem=first_item,
                    path=first_path,
                    url=image_url,
                    reuse_targets=targets[1:],
                )

    @storage_module_invocation()
    def scrape_metadata(
            self,
            fileitem: _SchemaFileItem,
            meta: Optional[MetaBase] = None,
            mediainfo: Optional[MediaInfo] = None,
            init_folder: bool = True,
            parent: Optional[_SchemaFileItem] = None,
            overwrite: bool = False,
            recursive: bool = True,
    ) -> tuple[bool, str]:
        """
        手动刮削媒体信息

        :param fileitem: 刮削目录或文件
        :param meta: 元数据
        :param mediainfo: 媒体信息
        :param init_folder: 是否刮削根目录
        :param parent: 上级目录；未提供时由刮削目标自行确定
        :param overwrite: 是否覆盖已有文件
        :param recursive: 是否递归处理目录内文件
        """
        if not fileitem or not fileitem.path or not fileitem.storage:
            return False, "未提供有效的刮削文件路径和存储类型"

        if parent is not None:
            parent = self._bind_storage_fileitem(parent)
        filepath = Path(fileitem.path)
        if fileitem.type == "file" and (
                not filepath.suffix
                or filepath.suffix.lower() not in self.runtime_config.video_extensions
        ):
            return False, "刮削路径不是支持的媒体文件"

        if not meta:
            meta = MetaInfoPath(filepath)
        if not mediainfo:
            mediainfo = MediaChain().recognize_by_meta(meta)
        if not isinstance(mediainfo, MediaInfo):
            logger.warn(f"{filepath} 无法识别文件媒体信息！")
            return False, "未识别到媒体信息"

        logger.info(f"开始刮削：{filepath} ...")

        handlers = {MediaType.MOVIE: self._handle_movie_scraping, MediaType.TV: self._handle_tv_scraping}
        handler = handlers.get(mediainfo.type) if mediainfo.type is not None else None
        if handler is None:
            logger.warn(f"{filepath} 媒体类型不支持刮削：{mediainfo.type}")
            return False, "媒体类型不支持刮削"
        try:
            handler(fileitem=fileitem, meta=meta, mediainfo=mediainfo, init_folder=init_folder,
                    parent=parent, overwrite=overwrite, recursive=recursive)
        except OSError as error:
            logger.warning(f"{filepath} 刮削失败：{error}")
            return False, str(error)

        logger.info(f"{filepath.name} 刮削完成")
        return True, f"{filepath.name} 刮削完成"

    @staticmethod
    def _bind_storage_fileitem(item: _SchemaFileItem) -> _SchemaFileItem:
        """
        固定附加文件的账号，复用外层请求别名且不修改调用方缓存的原对象。

        :param item: 需要绑定存储账号的父目录
        :return: 仅在旧类型需要绑定时返回副本
        """
        storage = StorageHelper().get_storage_id(item.storage or "local")
        return item.model_copy(update={"storage": storage}) if storage != item.storage else item

    def _handle_movie_scraping(
            self,
            fileitem: _SchemaFileItem,
            meta: MetaBase,
            mediainfo: MediaInfo,
            init_folder: bool,
            parent: Optional[_SchemaFileItem],
            overwrite: bool,
            recursive: bool,
    ) -> None:
        """
        处理电影刮削
        """
        if fileitem.type == "file":
            # 电影文件始终处理 NFO，直接初始化文件时再补同级目录图片。
            self._scrape_nfo_generic(
                current_fileitem=fileitem,
                meta=meta,
                mediainfo=mediainfo,
                item_type=ScrapingTarget.MOVIE,
                parent_fileitem=parent,
                overwrite=overwrite,
            )
            if init_folder:
                self._scrape_images_generic(
                    current_fileitem=fileitem,
                    mediainfo=mediainfo,
                    item_type=ScrapingTarget.MOVIE,
                    parent_fileitem=parent,
                    overwrite=overwrite,
                )
        else:
            # 电影目录：递归处理文件并初始化目录
            self._handle_movie_directory(
                fileitem=fileitem,
                meta=meta,
                mediainfo=mediainfo,
                init_folder=init_folder,
                overwrite=overwrite,
                recursive=recursive,
            )

    def _handle_movie_directory(
            self,
            fileitem: _SchemaFileItem,
            meta: MetaBase,
            mediainfo: MediaInfo,
            init_folder: bool,
            overwrite: bool,
            recursive: bool,
    ) -> None:
        """
        处理电影目录刮削
        """
        files = self.storagechain.list_files(fileitem=fileitem) or []
        is_bluray_folder = self.storagechain.contains_bluray_subdirectories(files)

        if recursive and not is_bluray_folder:
            for file in files:
                if file.type == "dir" or not file.path or Path(file.path).suffix.lower() not in self.runtime_config.video_extensions:
                    continue
                success, message = self.scrape_metadata(
                    fileitem=file,
                    mediainfo=mediainfo,
                    init_folder=False,
                    parent=fileitem,
                    overwrite=overwrite,
                )
                if not success:
                    raise OSError(message)

        if init_folder:
            if is_bluray_folder:
                # 蓝光原盘目录：仅处理 NFO
                self._scrape_nfo_generic(
                    current_fileitem=fileitem,
                    meta=meta,
                    mediainfo=mediainfo,
                    item_type=ScrapingTarget.MOVIE,
                    overwrite=overwrite,
                )
            # 电影目录：处理图片
            self._scrape_images_generic(
                current_fileitem=fileitem,
                mediainfo=mediainfo,
                item_type=ScrapingTarget.MOVIE,
                overwrite=overwrite,
            )

    def _handle_tv_scraping(
            self,
            fileitem: _SchemaFileItem,
            meta: MetaBase,
            mediainfo: MediaInfo,
            init_folder: bool,
            parent: Optional[_SchemaFileItem],
            overwrite: bool,
            recursive: bool,
    ) -> None:
        """
        处理电视剧刮削
        """
        if not fileitem.path:
            return
        filepath = Path(fileitem.path)

        if fileitem.type == "file":
            # 电视剧集文件：重新识别季集信息并刮削
            self._handle_tv_episode_file(
                fileitem=fileitem,
                filepath=filepath,
                mediainfo=mediainfo,
                parent=parent,
                overwrite=overwrite,
            )
        else:
            # 电视剧目录：递归处理并初始化目录
            self._handle_tv_directory(
                fileitem=fileitem,
                filepath=filepath,
                meta=meta,
                mediainfo=mediainfo,
                init_folder=init_folder,
                parent=parent,
                overwrite=overwrite,
                recursive=recursive,
            )

    def _handle_tv_episode_file(
            self,
            fileitem: _SchemaFileItem,
            filepath: Path,
            mediainfo: MediaInfo,
            parent: Optional[_SchemaFileItem],
            overwrite: bool,
    ) -> None:
        """
        重新识别电视剧集文件并生成 NFO 和图片，保留有效的第零集。
        """
        file_meta = MetaInfoPath(filepath)
        if file_meta.begin_episode is None:
            logger.warn(f"{filepath.name} 无法识别文件集数！")
            return

        media_source, media_id = resolve_media_identity(media=mediainfo)
        if not media_source or not media_id:
            logger.warn(f"{filepath.name} 缺少完整媒体身份，无法识别剧集信息！")
            return
        file_mediainfo = MediaChain().recognize_media(
            meta=file_meta,
            media_source=media_source,
            media_id=media_id,
            episode_group=mediainfo.episode_group,
        )
        if not file_mediainfo:
            logger.warn(f"{filepath.name} 无法识别文件媒体信息！")
            return

        file_mediainfo.scrape_source = mediainfo.scrape_source

        self._scrape_nfo_generic(
            current_fileitem=fileitem,
            meta=file_meta,
            mediainfo=file_mediainfo,
            item_type=ScrapingTarget.EPISODE,
            parent_fileitem=parent,
            overwrite=overwrite,
            season_number=file_meta.begin_season,
            episode_number=file_meta.begin_episode,
        )

        self._scrape_images_generic(
            current_fileitem=fileitem,
            mediainfo=file_mediainfo,
            item_type=ScrapingTarget.EPISODE,
            parent_fileitem=parent,
            overwrite=overwrite,
            season_number=file_meta.begin_season,
            episode_number=file_meta.begin_episode,
        )

    def _handle_tv_directory(
            self,
            fileitem: _SchemaFileItem,
            filepath: Path,
            meta: MetaBase,
            mediainfo: MediaInfo,
            init_folder: bool,
            parent: Optional[_SchemaFileItem],
            overwrite: bool,
            recursive: bool,
    ) -> None:
        """
        处理电视剧目录刮削
        """
        if recursive:
            files = self.storagechain.list_files(fileitem=fileitem) or []
            for file in files:
                if file.type == "file" and (not file.path or Path(file.path).suffix.lower() not in self.runtime_config.video_extensions):
                    continue
                if (
                        file.type == "dir"
                        and file.name not in self.runtime_config.season_zero_names
                        and MetaInfo(file.name or "").begin_season is None
                ):
                    # 电视剧不处理非季子目录
                    continue
                success, message = self.scrape_metadata(
                    fileitem=file,
                    mediainfo=mediainfo,
                    parent=fileitem if file.type == "file" else None,
                    init_folder=True if file.type == "dir" else False,
                    overwrite=overwrite,
                )
                if not success:
                    raise OSError(message)

        if init_folder:
            self._initialize_tv_directory_metadata(
                fileitem=fileitem,
                filepath=filepath,
                meta=meta,
                mediainfo=mediainfo,
                parent=parent,
                overwrite=overwrite,
            )

    def _initialize_tv_directory_metadata(
            self,
            fileitem: _SchemaFileItem,
            filepath: Path,
            meta: MetaBase,
            mediainfo: MediaInfo,
            parent: Optional[_SchemaFileItem],
            overwrite: bool,
    ) -> None:
        """
        初始化电视剧目录元数据（识别季号并刮削）
        """
        season_meta = MetaInfo(filepath.name)

        # 特殊季目录处理（Specials/SPs）
        if filepath.name in self.runtime_config.season_zero_names:
            season_meta.begin_season = 0
        elif season_meta.name and season_meta.begin_season is not None:
            # 排除辅助词重新识别，避免误判根目录 (issue https://github.com/jxxghp/MoviePilot/issues/5501)
            season_meta_no_custom = MetaInfo(filepath.name, custom_words=["#"])
            if season_meta_no_custom.begin_season is None:
                # 季号由辅助词指定，按剧集根目录处理 (issue https://github.com/jxxghp/MoviePilot/issues/5373)
                season_meta.begin_season = None

        if season_meta.begin_season is not None:
            # 季目录：处理季 NFO 和图片
            self._scrape_nfo_generic(
                current_fileitem=fileitem,
                meta=meta,
                mediainfo=mediainfo,
                item_type=ScrapingTarget.SEASON,
                overwrite=overwrite,
                season_number=season_meta.begin_season,
            )
            self._scrape_images_generic(
                current_fileitem=fileitem,
                mediainfo=mediainfo,
                item_type=ScrapingTarget.SEASON,
                parent_fileitem=parent,
                overwrite=overwrite,
                season_number=season_meta.begin_season,
            )
        elif season_meta.name:
            # 剧集根目录：处理电视剧 NFO 和图片
            self._scrape_nfo_generic(
                current_fileitem=fileitem,
                meta=meta,
                mediainfo=mediainfo,
                item_type=ScrapingTarget.TV,
                overwrite=overwrite,
            )
            self._scrape_images_generic(
                current_fileitem=fileitem,
                mediainfo=mediainfo,
                item_type=ScrapingTarget.TV,
                overwrite=overwrite,
            )
        else:
            logger.warn("无法识别元数据，跳过")
