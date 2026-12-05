"""
聚合媒体、种子和字幕的领域上下文、序列化契约及来源元数据投影入口。
"""

import typing
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Set, Union

from app.domain.meta.metabase import MetaBase
from app.domain.metainfo import MetaInfo
from app.foundation import temporal as time_tools
from app.schemas.category import ClassificationFactValue, ClassificationResult
from app.schemas.common import JsonData
from app.schemas.media import resolve_media_identity
from app.schemas.types import (
    MediaSource,
    MediaType,
)


def configure_tmdb_image_url_builder(
    builder: Callable[[str], Optional[str]],
) -> None:
    """
    兼容旧入口，将 TMDB 图片地址构造器交给来源投影 owner。
    """
    from app.domain.projection.tmdb import configure_image_url_builder

    configure_image_url_builder(builder)


def _project_tmdb(
    state: Mapping[str, Any],
    info: Mapping[str, Any],
) -> dict[str, Any]:
    """
    按需加载 TMDB 投影 owner，避免领域上下文冷导入全部来源实现。
    """
    from app.domain.projection.tmdb import project

    return project(state, info)


def _project_douban(
    state: Mapping[str, Any],
    info: Mapping[str, Any],
) -> dict[str, Any]:
    """
    按需加载豆瓣投影 owner，避免领域上下文冷导入全部来源实现。
    """
    from app.domain.projection.douban import project

    return project(state, info)


def _project_bangumi(
    state: Mapping[str, Any],
    info: Mapping[str, Any],
) -> dict[str, Any]:
    """
    按需加载 Bangumi 投影 owner，避免领域上下文冷导入全部来源实现。
    """
    from app.domain.projection.bangumi import project

    return project(state, info)


def _project_anilist(
    state: Mapping[str, Any],
    info: Mapping[str, Any],
) -> dict[str, Any]:
    """
    按需加载 AniList 投影 owner，避免领域上下文冷导入全部来源实现。
    """
    from app.domain.projection.anilist import project

    return project(state, info)


def _classification_result(value: object) -> ClassificationResult | None:
    """
    将分类结果字典恢复为独立模型，避免领域对象共享可变标签列表。
    """
    if value is None:
        return None
    if isinstance(value, ClassificationResult):
        return value.model_copy(deep=True)
    if isinstance(value, Mapping):
        return ClassificationResult.model_validate(dict(value))
    raise TypeError("分类结果必须是 ClassificationResult、字典或空值")


def _classification_payload(value: ClassificationResult | None) -> dict[str, Any] | None:
    """
    把分类结果转换为可持久化字典。
    """
    return value.model_dump(mode="json") if value else None


@dataclass
class TorrentInfo:
    """
    种子搜索结果信息。

    :param site: 站点配置标识
    :param site_name: 站点名称
    :param site_cookie: 访问站点所需的 Cookie
    :param site_ua: 访问站点使用的 User-Agent
    :param site_proxy: 站点是否使用代理
    :param site_order: 站点优先级
    :param site_downloader: 站点指定的下载器名称
    :param title: 种子名称
    :param description: 种子副标题
    :param media_source: 种子页面声明的媒体身份来源
    :param media_id: 种子页面声明的来源原生媒体标识
    :param enclosure: 种子链接
    :param page_url: 详情页面
    :param size: 种子内容大小，单位为字节
    :param seeders: 当前做种人数
    :param peers: 当前下载人数
    :param grabs: 累计完成下载次数
    :param pubdate: 发布时间
    :param date_elapsed: 来源提供的距发布时间的可读文本
    :param freedate: 免费截止时间
    :param uploadvolumefactor: 上传流量计费倍率；未知时为 None
    :param downloadvolumefactor: 下载流量计费倍率；0 表示免费，未知时为 None
    :param hit_and_run: 是否受到站点下载后保种规则约束
    :param labels: 种子标签
    :param pri_order: 种子优先级
    :param category: 种子分类 电影/电视剧
    :param search_resource_id: 自动订阅分页搜索的内部候选标识，只用于提交结果与候选对应，不进入对外字典
    """

    site: Optional[int] = None
    site_name: Optional[str] = None
    site_cookie: Optional[str] = None
    site_ua: Optional[str] = None
    site_proxy: bool = False
    site_order: int = 0
    site_downloader: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    media_source: Optional[MediaSource] = None
    media_id: Optional[str] = None
    enclosure: Optional[str] = None
    page_url: Optional[str] = None
    size: float = 0.0
    seeders: int = 0
    peers: int = 0
    grabs: int = 0
    pubdate: Optional[str] = None
    date_elapsed: Optional[str] = None
    freedate: Optional[str] = None
    uploadvolumefactor: Optional[float] = None
    downloadvolumefactor: Optional[float] = None
    hit_and_run: bool = False
    labels: list[str] = field(default_factory=list)
    pri_order: int = 0
    category: Optional[str] = None
    search_resource_id: Optional[str] = None

    def __post_init__(self) -> None:
        """
        将种子声明的媒体身份规范化为统一成对字段。
        """
        self.media_source, self.media_id = resolve_media_identity(media=self)

    def __setattr__(self, name: str, value: Any) -> None:
        """
        直接写入种子运行时字段，保留历史动态属性行为。
        """
        self.__dict__[name] = value

    def __get_properties(self) -> list[str]:
        """
        获取属性列表。
        """
        property_names = []
        for member_name in dir(self.__class__):
            member = getattr(self.__class__, member_name)
            if isinstance(member, property):
                property_names.append(member_name)
        return property_names

    def from_dict(self, data: dict[str, Any]) -> None:
        """
        将字典字段写入当前种子对象，跳过只读属性后规范化媒体身份。

        :param data: 待恢复的字段字典，未知字段保留为动态属性
        """
        properties = self.__get_properties()
        for key, value in data.items():
            if key in properties:
                continue
            setattr(self, key, value)
        self.media_source, self.media_id = resolve_media_identity(media=self)

    @staticmethod
    def get_free_string(
        upload_volume_factor: Optional[float],
        download_volume_factor: Optional[float],
    ) -> str:
        """
        将上传与下载计费倍率转换为站点促销标签。

        :param upload_volume_factor: 上传流量计费倍率
        :param download_volume_factor: 下载流量计费倍率，0 表示免费下载
        :return: 既有倍率组合对应的标签；空值或未收录组合返回“未知”
        """
        if upload_volume_factor is None or download_volume_factor is None:
            return "未知"
        free_strs = {
            "1.00 1.00": "普通",
            "1.00 0.00": "免费",
            "2.00 1.00": "2X",
            "4.00 1.00": "4X",
            "2.00 0.00": "2X免费",
            "4.00 0.00": "4X免费",
            "1.00 0.50": "50%",
            "2.00 0.50": "2X 50%",
            "1.00 0.70": "70%",
            "1.00 0.30": "30%",
            "1.00 0.75": "75%",
            "1.00 0.25": "25%"
        }
        return free_strs.get('%.2f %.2f' % (upload_volume_factor, download_volume_factor), "未知")

    @property
    def volume_factor(self) -> str:
        """
        返回促销信息。
        """
        return self.get_free_string(self.uploadvolumefactor, self.downloadvolumefactor)

    @property
    def freedate_diff(self) -> str:
        """
        返回免费剩余时间。
        """
        if not self.freedate:
            return ""
        return time_tools.format_remaining(self.freedate)

    def pub_minutes(self) -> float:
        """
        返回发布时间距离当前时间的分钟数。
        """
        if not self.pubdate:
            return 0
        try:
            pub_date = datetime.strptime(self.pubdate, "%Y-%m-%d %H:%M:%S")
            now_datetime = datetime.now()
            return (now_datetime - pub_date).total_seconds() // 60
        except Exception as e:
            print(f"种子发布时间获取失败: {e}")
            return 0

    def to_dict(self) -> dict[str, Any]:
        """
        返回字典。
        """
        dicts = vars(self).copy()
        dicts["media_source"] = (
            self.media_source.value
            if isinstance(self.media_source, MediaSource)
            else self.media_source
        )
        dicts["media_id"] = str(self.media_id) if self.media_id is not None else None
        dicts["volume_factor"] = self.volume_factor
        dicts["freedate_diff"] = self.freedate_diff
        dicts.pop("search_resource_id", None)
        return dicts


@dataclass
class SubtitleInfo:
    """
    字幕搜索结果信息。

    :param site: 站点配置标识
    :param site_name: 站点名称
    :param site_cookie: 访问站点所需的 Cookie
    :param site_ua: 访问站点使用的 User-Agent
    :param site_proxy: 站点是否使用代理
    :param site_order: 站点优先级
    :param title: 字幕标题
    :param description: 字幕描述
    :param enclosure: 字幕下载链接
    :param page_url: 详情页面
    :param language: 语言
    :param language_icon: 语言图标
    :param size: 字幕文件大小，单位为字节
    :param pubdate: 发布时间
    :param date_elapsed: 来源提供的距发布时间的可读文本
    :param grabs: 点击/下载次数
    :param uploader: 上传者
    :param report_url: 举报页面
    :param torrent_id: 关联种子的站点内标识
    :param subtitle_id: 字幕的站点内标识
    :param file_name: 下载文件名
    """

    site: Optional[int] = None
    site_name: Optional[str] = None
    site_cookie: Optional[str] = None
    site_ua: Optional[str] = None
    site_proxy: bool = False
    site_order: int = 0
    title: Optional[str] = None
    description: Optional[str] = None
    enclosure: Optional[str] = None
    page_url: Optional[str] = None
    language: Optional[str] = None
    language_icon: Optional[str] = None
    size: float = 0.0
    pubdate: Optional[str] = None
    date_elapsed: Optional[str] = None
    grabs: int = 0
    uploader: Optional[str] = None
    report_url: Optional[str] = None
    torrent_id: Optional[str] = None
    subtitle_id: Optional[str] = None
    file_name: Optional[str] = None

    def __build_meta_info(self) -> Optional[dict[str, Any]]:
        """
        从字幕标题、文件名和描述中识别可展示的季集信息。
        """
        for title in (self.title, self.file_name, self.description):
            if not title:
                continue
            try:
                meta_dict: dict[str, Any] = MetaInfo(title=title, subtitle=self.description).to_dict()
            except Exception:
                continue
            if meta_dict.get("season_episode") or meta_dict.get("episode_list"):
                return meta_dict
        return None

    def __setattr__(self, name: str, value: Any) -> None:
        """
        直接写入字幕运行时字段，保留历史动态属性行为。
        """
        self.__dict__[name] = value

    def from_dict(self, data: dict[str, Any]) -> None:
        """
        将字典字段写入当前种子对象，跳过只读属性后规范化媒体身份。

        :param data: 待恢复的字段字典，未知字段保留为动态属性
        """
        for key, value in data.items():
            setattr(self, key, value)

    def to_dict(self) -> dict[str, Any]:
        """
        返回字典。
        """
        dicts = vars(self).copy()
        meta_info = self.__build_meta_info()
        if meta_info:
            dicts["meta_info"] = meta_info
            dicts["season_episode"] = meta_info.get("season_episode")
            dicts["episode_list"] = meta_info.get("episode_list")
        return dicts


@dataclass
class MediaInfo:
    """
    统一媒体信息，负责聚合各元数据源的标准字段。

    :param media_source: 媒体主身份来源
    :param media_id: 当前数据源原生 ID
    :param scrape_source: 请求级刮削来源；为空时使用系统设置
    :param type: 类型 电影、电视剧
    :param title: 媒体标题
    :param en_title: 英文标题
    :param hk_title: 香港标题
    :param tw_title: 台湾标题
    :param sg_title: 新加坡标题
    :param year: 年份
    :param season: 季
    :param tmdb_id: 来源返回的 TMDB 辅助标识，不参与通用身份传递或持久化
    :param imdb_id: 来源返回的 IMDb 辅助标识
    :param tvdb_id: 来源返回的 TVDB 辅助标识
    :param tvdb_slug: TVDB 详情页的可读路径标识
    :param douban_id: 来源返回的豆瓣辅助标识
    :param bangumi_id: 来源返回的 Bangumi 辅助标识
    :param anilist_id: 来源返回的 AniList 辅助标识
    :param anidb_id: 来源返回的 AniDB 辅助标识
    :param collection_id: 合集ID
    :param original_language: 媒体原语种
    :param original_title: 媒体原发行标题
    :param release_date: 媒体发行日期
    :param backdrop_path: 背景图片
    :param poster_path: 海报图片
    :param logo_path: 媒体标志图片地址
    :param logo_language: 媒体标志语言代码（如 zh-CN、zh、en）
    :param vote_average: 评分
    :param overview: 描述
    :param genre_ids: 风格ID
    :param names: 所有别名和译名
    :param seasons: 各季的剧集清单信息
    :param season_info: 各季详情；IMDb 的 episodes 保存单集 id 与 episode_number，用于独立 NFO 身份
    :param season_years: 各季的年份
    :param category: 兼容字段，过渡期始终与 library_category 同步
    :param library_category: 自动分类或人工覆盖后的媒体库相对目录分类
    :param metadata_category: 数据源提供的描述性分类
    :param classification: 分类规则计算及人工覆盖的结果；未执行分类时为 None
    :param classification_facts: 插件来源提交的受控扩展分类事实，统一收口时由宿主注册表校验
    :param tmdb_info: TMDB 原始详情，用于来源字段投影
    :param douban_info: 豆瓣原始详情，用于来源字段投影
    :param bangumi_info: Bangumi 原始详情，用于来源字段投影
    :param anilist_info: AniList 原始详情，用于来源字段投影
    :param directors: 导演
    :param actors: 演员
    :param adult: 是否成人内容
    :param created_by: 创建人
    :param episode_run_time: 来源提供的单集时长列表，单位为分钟
    :param genres: 风格
    :param first_air_date: 首播日期
    :param homepage: 首页
    :param languages: 语种
    :param last_air_date: 最后上映日期
    :param networks: 流媒体平台
    :param number_of_episodes: 集数
    :param number_of_seasons: 季数
    :param origin_country: 原产国
    :param original_name: 原名
    :param production_companies: 出品公司
    :param production_countries: 出品国
    :param spoken_languages: 语种
    :param release_dates: 所有发行日期
    :param status: 状态
    :param tagline: 标签
    :param vote_count: 评价数量
    :param popularity: 流行度
    :param runtime: 影片时长，单位为分钟
    :param next_episode_to_air: 下一集
    :param content_rating: 内容分级
    :param episode_groups: 全部剧集组
    :param episode_group: 剧集组
    :cvar recognize_cache_hit: 本地识别缓存命中标记，不参与序列化，默认 False
    """

    # 内部标记：是否命中本地识别缓存，不参与序列化
    recognize_cache_hit = False
    media_source: Optional[MediaSource] = None
    media_id: Optional[str] = None
    scrape_source: Optional[str] = None
    type: Optional[MediaType] = None
    title: Optional[str] = None
    en_title: Optional[str] = None
    hk_title: Optional[str] = None
    tw_title: Optional[str] = None
    sg_title: Optional[str] = None
    year: Optional[str] = None
    season: Optional[int] = None
    tmdb_id: Optional[int] = None
    imdb_id: Optional[str] = None
    tvdb_id: Optional[int] = None
    tvdb_slug: Optional[str] = None
    douban_id: Optional[str] = None
    bangumi_id: Optional[int] = None
    anilist_id: Optional[int] = None
    anidb_id: Optional[int] = None
    collection_id: Optional[int] = None
    original_language: Optional[str] = None
    original_title: Optional[str] = None
    release_date: Optional[str] = None
    backdrop_path: Optional[str] = None
    poster_path: Optional[str] = None
    logo_path: Optional[str] = None
    logo_language: Optional[str] = None
    vote_average: Optional[float] = None
    overview: Optional[str] = None
    genre_ids: list[int] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    seasons: dict[int, list[int]] = field(default_factory=dict)
    season_info: list[dict[str, Any]] = field(default_factory=list)
    season_years: dict[int, str] = field(default_factory=dict)
    category: str = ""
    library_category: str = ""
    metadata_category: str = ""
    classification: ClassificationResult | None = None
    classification_facts: dict[str, ClassificationFactValue] = field(default_factory=dict)
    tmdb_info: dict[str, Any] = field(default_factory=dict)
    douban_info: dict[str, Any] = field(default_factory=dict)
    bangumi_info: dict[str, Any] = field(default_factory=dict)
    anilist_info: dict[str, Any] = field(default_factory=dict)
    directors: List[dict[str, Any]] = field(default_factory=list)
    actors: List[dict[str, Any]] = field(default_factory=list)
    adult: Optional[bool] = None
    created_by: list[dict[str, Any]] = field(default_factory=list)
    episode_run_time: list[int] = field(default_factory=list)
    genres: List[dict[str, Any]] = field(default_factory=list)
    first_air_date: Optional[str] = None
    homepage: Optional[str] = None
    languages: list[str] = field(default_factory=list)
    last_air_date: Optional[str] = None
    networks: list[dict[str, Any]] = field(default_factory=list)
    number_of_episodes: Optional[int] = None
    number_of_seasons: Optional[int] = None
    origin_country: list[str] = field(default_factory=list)
    original_name: Optional[str] = None
    production_companies: list[dict[str, Any]] = field(default_factory=list)
    production_countries: list[dict[str, Any]] = field(default_factory=list)
    spoken_languages: list[dict[str, Any]] = field(default_factory=list)
    release_dates: list[dict[str, Any]] = field(default_factory=list)
    status: Optional[str] = None
    tagline: Optional[str] = None
    vote_count: Optional[int] = None
    popularity: Optional[float] = None
    runtime: Optional[int] = None
    next_episode_to_air: dict[str, Any] = field(default_factory=dict)
    content_rating: Optional[str] = None
    episode_groups: List[dict[str, Any]] = field(default_factory=list)
    episode_group: Optional[str] = None

    def __post_init__(self) -> None:
        """
        规范化媒体来源、来源投影和新旧分类字段。
        """
        self.media_source, self.media_id = resolve_media_identity(media=self)
        if self.tmdb_info:
            self.set_tmdb_info(self.tmdb_info)
        if self.douban_info:
            self.set_douban_info(self.douban_info)
        if self.bangumi_info:
            self.set_bangumi_info(self.bangumi_info)
        if self.anilist_info:
            self.set_anilist_info(self.anilist_info)
        self.media_source, self.media_id = resolve_media_identity(media=self)
        library_category = str(self.library_category or self.category or "").strip()
        self.__dict__["library_category"] = library_category
        self.__dict__["category"] = library_category
        self.__dict__["metadata_category"] = str(
            self.metadata_category or ""
        ).strip()
        self.__dict__["classification"] = _classification_result(
            self.classification
        )
        self.__dict__["_category_semantics_ready"] = True

    def __setattr__(self, name: str, value: Any) -> None:
        """
        写入动态字段，并兼容旧调用方直接覆盖 category。
        """
        if (
            name in {"category", "library_category"}
            and self.__dict__.get("_category_semantics_ready")
        ):
            normalized = str(value or "").strip()
            self.__dict__["category"] = normalized
            self.__dict__["library_category"] = normalized
            return
        self.__dict__[name] = value

    def __get_properties(self) -> list[str]:
        """
        获取属性列表。
        """
        property_names = []
        for member_name in dir(self.__class__):
            member = getattr(self.__class__, member_name)
            if isinstance(member, property):
                property_names.append(member_name)
        return property_names

    def from_dict(self, data: dict[str, Any]) -> None:
        """
        将字典字段写入当前种子对象，跳过只读属性后规范化媒体身份。

        :param data: 待恢复的字段字典，未知字段保留为动态属性
        """
        properties = self.__get_properties()
        for key, value in data.items():
            if key in properties or key in {
                "category",
                "library_category",
                "metadata_category",
                "classification",
                "_category_semantics_ready",
            }:
                continue
            setattr(self, key, value)
        if "metadata_category" in data:
            self.metadata_category = str(data.get("metadata_category") or "").strip()
        if "classification" in data:
            self.classification = _classification_result(data.get("classification"))
        if "library_category" in data:
            self.set_library_category(data.get("library_category"))
        elif "category" in data:
            self.set_library_category(data.get("category"))
        self.media_source, self.media_id = resolve_media_identity(media=self)
        if isinstance(self.type, str):
            self.type = MediaType(self.type)

    def set_category(self, cat: str) -> None:
        """
        兼容旧入口，委托统一媒体库分类写入方法。
        """
        self.set_library_category(cat)

    def set_library_category(self, category: str | None) -> None:
        """
        设置媒体库分类，并同步过渡期兼容 category 字段。
        """
        self.library_category = category or ""

    def _apply_source_projection(self, values: dict[str, Any]) -> None:
        """
        把来源 owner 返回的字段映射应用到当前领域对象。
        """
        for name, value in values.items():
            setattr(self, name, value)

    def set_tmdb_info(self, info: dict[str, Any]) -> None:
        """
        通过 TMDB 来源 owner 初始化统一媒体字段。
        """
        self._apply_source_projection(_project_tmdb(vars(self), info))

    def set_douban_info(self, info: dict[str, Any]) -> None:
        """
        通过豆瓣来源 owner 初始化统一媒体字段。
        """
        self._apply_source_projection(_project_douban(vars(self), info))

    @staticmethod
    def get_bangumi_media_type(info: dict[str, Any]) -> MediaType:
        """
        兼容旧方法，委托 Bangumi 来源 owner 解析媒体类型。
        """
        from app.domain.projection.bangumi import resolve_media_type

        return resolve_media_type(info)

    def set_bangumi_info(self, info: dict[str, Any]) -> None:
        """
        通过 Bangumi 来源 owner 初始化统一媒体字段。
        """
        self._apply_source_projection(_project_bangumi(vars(self), info))

    @staticmethod
    def get_anilist_media_type(info: dict[str, Any]) -> MediaType:
        """
        兼容旧方法，委托 AniList 来源 owner 解析媒体类型。
        """
        from app.domain.projection.anilist import resolve_media_type

        return resolve_media_type(info)

    @staticmethod
    def _anilist_date(date_info: dict[str, Any]) -> Optional[str]:
        """
        兼容旧私有补丁点，委托 AniList owner 格式化模糊日期。
        """
        from app.domain.projection.anilist import format_date

        return format_date(date_info)

    @staticmethod
    def _anilist_chinese_title(info: dict[str, Any]) -> Optional[str]:
        """
        兼容旧私有补丁点，委托 AniList owner 选择中文标题。
        """
        from app.domain.projection.anilist import select_chinese_title

        return select_chinese_title(info)

    def set_anilist_info(self, info: dict[str, Any]) -> None:
        """
        通过 AniList 来源 owner 初始化统一媒体字段。
        """
        self._apply_source_projection(_project_anilist(vars(self), info))

    @property
    def title_year(self) -> str:
        """
        返回带年份的媒体标题。
        """
        if self.title:
            return "%s (%s)" % (self.title, self.year) if self.year else self.title
        return ""

    @property
    def detail_link(self) -> str:
        """
        返回当前媒体主身份对应的来源详情页地址。

        :return: 来源详情页地址；来源或标识不受支持时返回空字符串
        """
        if self.media_source == MediaSource.TMDB and self.media_id:
            if self.type == MediaType.MOVIE:
                return f"https://www.themoviedb.org/movie/{self.media_id}"
            else:
                return f"https://www.themoviedb.org/tv/{self.media_id}"
        if self.media_source == MediaSource.Douban and self.media_id:
            return f"https://movie.douban.com/subject/{self.media_id}"
        if self.media_source == MediaSource.Bangumi and self.media_id:
            return f"https://bgm.tv/subject/{self.media_id}"
        if self.media_source == MediaSource.AniList and self.media_id:
            return f"https://anilist.co/anime/{self.media_id}"
        if self.media_source == MediaSource.IMDb and self.media_id:
            return f"https://www.imdb.com/title/{self.media_id}"
        if self.media_source == MediaSource.TVDB and self.media_id:
            return f"https://thetvdb.com/search?query={self.media_id}"
        return ""

    @property
    def stars(self) -> str:
        """
        返回评分星星个数。
        """
        if not self.vote_average:
            return ""
        return "".rjust(int(self.vote_average), "★")

    @property
    def vote_star(self) -> str:
        """
        返回适合消息展示的评分星级文本。
        """
        if self.vote_average:
            return "评分：%s" % self.stars
        return ""

    @typing.overload
    def get_backdrop_image(self) -> str:
        """
        按调用方指定的默认图策略获取背景图地址。
        """
        ...

    @typing.overload
    def get_backdrop_image(self, default: bool) -> Union[str, bool]:
        """
        按调用方指定的默认图策略获取背景图地址。
        """
        ...

    def get_backdrop_image(self, default: bool = False) -> Union[str, bool]:
        """
        返回背景图片地址。

        :param default: 图片缺失时的回退标记，默认返回空字符串
        :return: 缩放后的背景地址；缺失时返回回退标记或空字符串
        """
        if self.backdrop_path:
            return self.backdrop_path.replace("original", "w500")
        return default or ""

    @typing.overload
    def get_message_image(self) -> str:
        """
        按调用方指定的默认图策略获取通知消息图片。
        """
        ...

    @typing.overload
    def get_message_image(self, default: Optional[bool]) -> Union[str, bool]:
        """
        按调用方指定的默认图策略获取通知消息图片。
        """
        ...

    def get_message_image(self, default: Optional[bool] = None) -> Union[str, bool]:
        """
        返回消息图片地址，优先使用背景图，再回退到海报。

        :param default: 两种图片均缺失时的回退标记，默认返回空字符串
        :return: 缩放后的图片地址；缺失时返回回退标记或空字符串
        """
        if self.backdrop_path:
            return self.backdrop_path.replace("original", "w500")
        return self.get_poster_image(default=default)

    @typing.overload
    def get_poster_image(self) -> str:
        """
        按调用方指定的默认图策略获取海报图片。
        """
        ...

    @typing.overload
    def get_poster_image(self, default: Optional[bool]) -> Union[str, bool]:
        """
        按调用方指定的默认图策略获取海报图片。
        """
        ...

    def get_poster_image(self, default: Optional[bool] = None) -> Union[str, bool]:
        """
        返回海报图片地址。

        :param default: 图片缺失时的回退标记，默认返回空字符串
        :return: 缩放后的海报地址；缺失时返回回退标记或空字符串
        """
        if self.poster_path:
            return self.poster_path.replace("original", "w500")
        return default or ""

    def get_overview_string(self, max_len: int = 140) -> str:
        """
        按指定长度截取媒体简介。

        :param max_len: 简介显示长度预算，默认 140，截断时为省略标记预留位置
        :return: 去除首尾空白后的简介，超长时截取并附加省略标记；None 按字符串转换
        """
        overview = str(self.overview).strip()
        placeholder = ' ...'
        max_len = max(len(placeholder), max_len - len(placeholder))
        overview = (overview[:max_len] + placeholder) if len(overview) > max_len else overview
        return overview

    def to_dict(self) -> dict[str, Any]:
        """
        返回字典。
        """
        dicts = vars(self).copy()
        dicts.pop("_category_semantics_ready", None)
        dicts["category"] = self.library_category
        dicts["library_category"] = self.library_category
        dicts["metadata_category"] = self.metadata_category
        dicts["classification"] = _classification_payload(self.classification)
        dicts["type"] = self.type.value if self.type else None
        dicts["detail_link"] = self.detail_link
        dicts["title_year"] = self.title_year
        dicts["tmdb_info"] = None
        dicts["douban_info"] = None
        dicts["bangumi_info"] = None
        dicts["anilist_info"] = None
        dicts["media_source"] = (
            self.media_source.value
            if isinstance(self.media_source, MediaSource)
            else self.media_source
        )
        dicts["media_id"] = str(self.media_id) if self.media_id is not None else None
        return dicts

    def clear(self) -> None:
        """
        去除多余数据，减小体积。
        """
        self.tmdb_info = {}
        self.douban_info = {}
        self.bangumi_info = {}
        self.anilist_info = {}
        self.seasons = {}
        self.genres = []
        self.season_info = []
        self.names = []
        self.actors = []
        self.directors = []
        self.production_companies = []
        self.production_countries = []
        self.spoken_languages = []
        self.networks = []
        self.next_episode_to_air = {}
        self.episode_groups = []


@dataclass
class Context:
    """
    聚合候选资源的识别信息、匹配依据和下载选择结果。

    :param meta_info: 识别信息
    :param media_info: 媒体信息
    :param torrent_info: 种子信息
    :param media_recognize_fail_count: 媒体识别失败次数
    :param resource_source: 候选资源来源：rss、spider、search、unknown
    :param match_source: 候选匹配来源：MediaSource 枚举值、title、unknown
    :param candidate_recognized: 候选自身是否已经识别出有效媒体 ID
    :param media_info_is_target: 当前 media_info 是否为目标媒体回填，而不是候选自身识别结果
    :param match_status: 资源匹配等级；待人工确认的候选不得绑定目标媒体身份
    :param match_reason: 资源匹配结论的依据；尚未匹配时为 None
    :param allowed_episodes: 调用方对本候选允许下载的剧集集合，None 表示不限制，空集合表示拒绝交付任何集
    :param selected_episodes: 下载链实际提交的剧集集合；None 表示尚未执行下载选择
    :param confirmed_full_coverage: 下载层确认候选资源覆盖完整目标范围，供订阅事实写入判断整包资源
    :param subscription_download: 本次订阅提交的类型、全集洗版模式及新增和升级集数；非订阅下载为 None
    :param origin_media: 主身份转换为 TMDB 前保留的原媒体来源与原生标识，用于下载历史追溯；未转换时为 None
    """

    meta_info: Optional[MetaBase] = None
    media_info: Optional[MediaInfo] = None
    torrent_info: Optional[TorrentInfo] = None
    media_recognize_fail_count: int = 0
    resource_source: str = "unknown"
    match_source: str = "unknown"
    candidate_recognized: bool = False
    media_info_is_target: bool = False
    match_status: Optional[str] = None
    match_reason: Optional[str] = None
    allowed_episodes: Optional[Set[int]] = None
    selected_episodes: Optional[List[int]] = None
    confirmed_full_coverage: bool = False
    subscription_download: Optional[Dict[str, JsonData]] = None
    origin_media: Optional[Dict[str, JsonData]] = None

    def to_dict(self) -> dict[str, Any]:
        """
        转换为字典。
        """
        return {
            "meta_info": self.meta_info.to_dict() if self.meta_info else None,
            "torrent_info": self.torrent_info.to_dict() if self.torrent_info else None,
            "media_info": self.media_info.to_dict() if self.media_info else None,
            "media_recognize_fail_count": self.media_recognize_fail_count,
            "resource_source": self.resource_source,
            "match_source": self.match_source,
            "candidate_recognized": self.candidate_recognized,
            "media_info_is_target": self.media_info_is_target,
            "match_status": getattr(self, "match_status", None),
            "match_reason": getattr(self, "match_reason", None),
            # 保留 None / 空集 / 非空集 三态语义，避免下游误把"显式拒绝"当成"不限制"。
            "allowed_episodes": sorted(self.allowed_episodes) if self.allowed_episodes is not None else None,
            "selected_episodes": self.selected_episodes,
            "confirmed_full_coverage": self.confirmed_full_coverage,
            "subscription_download": self.subscription_download,
            "origin_media": self.origin_media,
        }
