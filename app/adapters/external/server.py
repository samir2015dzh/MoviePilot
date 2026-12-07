"""
封装 MoviePilot 中心服务请求、响应解析，以及插件安装统计与评分读取、识别结果共享入口。
"""

import json
import math
import re
import threading
import time
from collections import OrderedDict
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Optional,
    ParamSpec,
    Tuple,
    TypeVar,
)
from urllib.parse import quote, urlparse

from httpx2 import Response as AsyncResponse
from requests import Response

from app.adapters.network.http import AsyncRequestUtils, RequestUtils
from app.adapters.system.host import SystemUtils
from app.domain.context import MediaInfo
from app.domain.meta.metabase import MetaBase
from app.runtime.cache import cached
from app.runtime.log import logger
from app.runtime.observability import observe_compat_facade
from app.runtime.settings import get_runtime_setting
from app.schemas.media import resolve_media_identity
from app.schemas.types import (
    MediaType,
    media_type_to_agent,
)

# 中心服务适配器只通过 runtime 读取端口消费组合根的最新配置。


_LookupParams = ParamSpec("_LookupParams")
_LookupResult = TypeVar("_LookupResult")


def _cached_server_result(
        *, region: Optional[str] = None, maxsize: int = 1024,
        ttl: Optional[int] = None, skip_empty: bool = False,
) -> Callable[[Callable[_LookupParams, _LookupResult]], Callable[_LookupParams, _LookupResult]]:
    """
    保留插件统计查询的参数、结果类型，沿用底层缓存策略。

    :param region: 原有缓存区域名称；未指定时按被包装函数生成
    :param maxsize: 缓存条目上限
    :param ttl: 条目有效秒数；未指定时沿用底层默认值
    :param skip_empty: 是否跳过空结果
    :return: 不改变调用签名的缓存装饰器
    """
    def decorator(function: Callable[_LookupParams, _LookupResult]) -> Callable[_LookupParams, _LookupResult]:
        """
        恢复底层包装器保持不变的原始调用签名。
        """
        return cached(region=region, maxsize=maxsize, ttl=ttl, skip_empty=skip_empty)(function)
    return decorator


def _response_mapping(response: Response | AsyncResponse) -> dict[str, Any]:
    """
    在外部 JSON 边界确认对象形状，保留协议允许的任意字段内容。

    :param response: 已取得的同步或异步 HTTP 响应
    :return: 原始 JSON 对象，不复制或丢弃字段
    :raises ValueError: JSON 解析失败或顶层不是对象
    """
    payload: object = response.json()
    if not isinstance(payload, dict):
        raise ValueError("中心服务响应不是 JSON 对象")
    return payload


@observe_compat_facade("MoviePilotServerHelper")
class MoviePilotServerHelper:
    """
    MoviePilot 服务端请求辅助工具。

    中心服务请求统一使用 HTTP/1.1，用于对照验证间歇性请求失败是否与 HTTP/2 链路有关。
    """

    USER_UID_HEADER = "X-MoviePilot-User-Uid"
    _PLUGIN_RATING_PATH = "/plugin/rating"
    _PLUGIN_STATISTIC_PATH = "/plugin/statistic"
    _RECOGNIZE_SHARE_PATH = "/recognize/share"
    # 共享识别上报进程内 LRU 去重缓存上限与 24 小时有效期（秒）。
    _RECOGNIZE_REPORT_CACHE_MAXSIZE = 4096
    _RECOGNIZE_REPORT_CACHE_TTL = 86400.0
    # 中心端返回 429/503 时的退避冷却默认值与上下限（秒）。
    _RECOGNIZE_REPORT_DEFAULT_BACKOFF = 300.0
    _RECOGNIZE_REPORT_MIN_BACKOFF = 60.0
    _RECOGNIZE_REPORT_MAX_BACKOFF = 600.0
    _RECOGNIZE_BACKOFF_STATUSES = frozenset({429, 503})
    # 整个进程共享的去重缓存（键为不含标题的媒体身份指纹，值为 monotonic 过期时间戳）与退避截止时刻；
    # 同步/异步入口均受同一互斥锁保护，测试需调用 clear_recognize_share_state() 隔离。
    _recognize_report_lock = threading.Lock()
    _recognize_report_cache: OrderedDict[tuple[Any, ...], float] = OrderedDict()
    _recognize_report_backoff_until: float = 0.0
    _user_uid: Optional[str] = None

    @classmethod
    def get_user_uid(cls) -> Optional[str]:
        """
        获取当前安装实例用于服务端统计识别的稳定用户 ID。
        """
        if cls._user_uid is None:
            # 底层兼容工具尚未标注签名；实现始终返回哈希字符串或 None。
            uid_provider: Callable[[], Optional[str]] = SystemUtils.generate_user_unique_id
            cls._user_uid = uid_provider()
        return cls._user_uid

    @staticmethod
    def is_server_url(url: str) -> bool:
        """
        判断请求地址是否指向配置中的 MoviePilot 服务端。
        """
        server_host = (get_runtime_setting('MP_SERVER_HOST') or "").strip().rstrip("/")
        if not server_host or not url:
            return False

        try:
            target = urlparse(str(url).strip())
            server = urlparse(server_host)
        except Exception:
            return False

        return bool(
            target.scheme
            and target.netloc
            and server.scheme
            and server.netloc
            and target.scheme == server.scheme
            and target.netloc == server.netloc
        )

    @classmethod
    def build_headers(
            cls,
            url: str,
            headers: Optional[dict[str, Any]] = None,
            content_type: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        构建访问 MoviePilot 服务端需要的请求头。
        """
        request_headers = {
            key: value
            for key, value in (headers or {}).items()
            if value is not None
        }
        if content_type and not cls._has_header(request_headers, "Content-Type"):
            request_headers["Content-Type"] = content_type
        if not cls.is_server_url(url) or cls._has_header(request_headers, cls.USER_UID_HEADER):
            return request_headers

        user_uid = cls.get_user_uid()
        if user_uid:
            request_headers[cls.USER_UID_HEADER] = user_uid
        request_headers["User-Agent"] = get_runtime_setting('USER_AGENT')
        return request_headers

    @classmethod
    def get_user_uuid(cls) -> str:
        """
        获取当前用户 UUID。
        """
        user_uid = cls.get_user_uid()
        if user_uid:
            logger.info(f"当前用户UUID: {user_uid}")
        return user_uid or ""

    @staticmethod
    def _handle_mapping_response(res: Response | AsyncResponse | None) -> Dict[str, Any]:
        """
        处理服务端返回的对象响应，非成功状态统一映射为空对象。
        """
        if res is not None and res.status_code == 200:
            return _response_mapping(res)
        return {}

    @staticmethod
    def _response_succeeded(res: Response | AsyncResponse | None) -> bool:
        """
        把同步与异步传输响应统一映射为服务端成功状态。
        """
        return bool(res is not None and res.status_code == 200)

    @classmethod
    def plugin_statistic(cls) -> Optional[Response]:
        """
        获取插件安装统计。
        """
        return cls._get(cls._server_url(cls._PLUGIN_STATISTIC_PATH), timeout=10)

    @classmethod
    async def async_plugin_statistic(cls) -> Optional[AsyncResponse]:
        """
        异步获取插件安装统计。
        """
        return await cls._async_get(cls._server_url(cls._PLUGIN_STATISTIC_PATH), timeout=10)

    @classmethod
    async def async_plugin_ratings(cls, plugin_ids: Optional[List[str]] = None) -> Optional[AsyncResponse]:
        """
        异步批量查询中心端插件评分。
        """
        params = {"plugin_ids": ",".join(plugin_ids)} if plugin_ids is not None else None
        return await cls._async_get(
            cls._server_url(cls._PLUGIN_RATING_PATH),
            params=params,
            timeout=10,
        )

    @classmethod
    async def async_plugin_rating(cls, plugin_id: str) -> Optional[AsyncResponse]:
        """
        异步查询中心端单个插件评分。
        """
        return await cls._async_get(
            f"{cls._server_url(cls._PLUGIN_RATING_PATH)}/{quote(plugin_id, safe='')}",
            timeout=10,
        )

    @classmethod
    async def async_rate_plugin(cls, plugin_id: str, rating: float) -> Optional[AsyncResponse]:
        """
        异步提交当前安装实例的插件评分。
        """
        return await cls._async_post_json(
            f"{cls._server_url(cls._PLUGIN_RATING_PATH)}/{quote(plugin_id, safe='')}",
            {"rating": rating},
            timeout=10,
        )

    @classmethod
    @_cached_server_result(maxsize=1, ttl=1800)
    def get_plugin_statistic(cls) -> Dict[str, Any]:
        """
        获取插件安装统计。
        """
        return cls._handle_mapping_response(cls.plugin_statistic())

    @classmethod
    async def async_get_plugin_statistic(cls) -> Dict[str, Any]:
        """
        异步获取插件安装统计。
        """
        return cls._handle_mapping_response(await cls.async_plugin_statistic())

    @classmethod
    async def async_get_plugin_ratings(
            cls,
            plugin_ids: Optional[List[str]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """
        批量获取插件评分，中心端不可用时返回空结果。
        """
        try:
            res = await cls.async_plugin_ratings(plugin_ids)
            if res is not None and res.status_code == 200:
                payload = _response_mapping(res)
                if not all(isinstance(value, dict) for value in payload.values()):
                    raise ValueError("中心服务评分响应包含非对象记录")
                return payload
        except Exception as err:
            logger.debug(f"批量获取插件评分失败：{str(err)}")
        return {}

    @classmethod
    async def async_get_plugin_rating(cls, plugin_id: str) -> Dict[str, Any]:
        """
        获取单个插件评分，中心端不可用时返回零评分。
        """
        empty_rating = {
            "plugin_id": plugin_id,
            "average_rating": 0.0,
            "rating_count": 0,
            "user_rating": None,
        }
        try:
            res = await cls.async_plugin_rating(plugin_id)
            if res is not None and res.status_code == 200:
                return _response_mapping(res)
        except Exception as err:
            logger.debug(f"获取插件 {plugin_id} 评分失败：{str(err)}")
        return empty_rating

    @classmethod
    async def async_submit_plugin_rating(
            cls,
            plugin_id: str,
            rating: float,
    ) -> Optional[Dict[str, Any]]:
        """
        提交插件评分，成功时返回最新评分结果。
        """
        try:
            res = await cls.async_rate_plugin(plugin_id, rating)
            if res is not None and res.status_code == 200:
                return _response_mapping(res)
        except Exception as err:
            logger.debug(f"提交插件 {plugin_id} 评分失败：{str(err)}")
        return None

    @classmethod
    def recognize_share_url(cls) -> Optional[str]:
        """
        获取共享识别服务端地址。
        """
        custom_api = (get_runtime_setting('MEDIA_RECOGNIZE_SHARE_API') or "").strip()
        if custom_api:
            return custom_api.rstrip("/")
        server_host = (get_runtime_setting('MP_SERVER_HOST') or "").strip().rstrip("/")
        if not server_host:
            return None
        return f"{server_host}{cls._RECOGNIZE_SHARE_PATH}"

    @classmethod
    def _build_recognize_transport_plan(
            cls,
            data: Dict[str, Any],
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        """
        把共享识别地址与已验证请求数据组合成纯传输计划。
        """
        api_url = cls.recognize_share_url()
        if not api_url:
            return None
        return api_url, data

    @classmethod
    def _build_recognize_query_plan(
            cls,
            meta: Optional[MetaBase],
            mtype: Optional[MediaType] = None,
            keyword_meta: Optional[MetaBase] = None,
    ) -> Optional[Tuple[Dict[str, Any], Optional[str]]]:
        """
        在共享识别已启用且关键字有效时生成查询计划。
        """
        if not get_runtime_setting('MEDIA_RECOGNIZE_SHARE'):
            return None
        params = cls._build_recognize_query_params(
            meta=meta,
            mtype=mtype,
            keyword_meta=keyword_meta,
        )
        if not params:
            return None
        return params, params.get("keyword")

    @classmethod
    def _build_recognize_report_plan(
            cls,
            meta: Optional[MetaBase],
            mediainfo: Optional[MediaInfo],
            keyword_meta: Optional[MetaBase] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        在共享识别已启用且统一媒体身份完整时生成上报载荷。
        """
        if not get_runtime_setting('MEDIA_RECOGNIZE_SHARE'):
            return None
        return cls._build_recognize_report_payload(
            meta=meta,
            mediainfo=mediainfo,
            keyword_meta=keyword_meta,
        )

    @classmethod
    def recognize_query(cls, params: Dict[str, Any]) -> Optional[Response]:
        """
        查询共享识别结果。
        """
        plan = cls._build_recognize_transport_plan(params)
        if not plan:
            return None
        api_url, request_data = plan
        return cls._get(api_url, params=request_data, timeout=5)

    @classmethod
    async def async_recognize_query(cls, params: Dict[str, Any]) -> Optional[AsyncResponse]:
        """
        异步查询共享识别结果。
        """
        plan = cls._build_recognize_transport_plan(params)
        if not plan:
            return None
        api_url, request_data = plan
        return await cls._async_get(api_url, params=request_data, timeout=5)

    @classmethod
    def clear_recognize_share_state(cls) -> None:
        """
        清空共享识别上报的进程内去重缓存与限流退避状态。
        """
        with cls._recognize_report_lock:
            cls._recognize_report_cache.clear()
            cls._recognize_report_backoff_until = 0.0

    @staticmethod
    def _normalize_recognize_keyword(keyword: object) -> str:
        """
        规范化共享识别关键字，折叠连续空白并忽略大小写。

        :param keyword: 原始关键字
        :return: 规范化后的小写关键字
        """
        if not keyword:
            return ""
        return re.sub(r"\s+", " ", str(keyword)).strip().lower()

    @classmethod
    def _recognize_report_fingerprint(
            cls,
            payload: Dict[str, Any],
    ) -> Optional[tuple[Any, ...]]:
        """
        为共享识别上报载荷生成稳定的去重指纹，不纳入易随语言变化的标题字段。

        :param payload: 共享识别上报载荷
        :return: 可哈希的指纹元组；缺少关键字或媒体身份时返回 None
        """
        keyword = cls._normalize_recognize_keyword(payload.get("keyword"))
        media_source = str(payload.get("media_source") or "").strip().lower()
        media_id = str(payload.get("media_id") or "").strip()
        if not keyword or not media_source or not media_id:
            return None
        return (
            keyword,
            str(payload.get("type") or "").strip().lower(),
            str(payload.get("year") or "").strip(),
            payload.get("season"),
            media_source,
            media_id,
        )

    @classmethod
    def _should_skip_recognize_report(
            cls,
            fingerprint: Optional[tuple[Any, ...]],
    ) -> Optional[bool]:
        """
        按进程内去重缓存与退避窗口判断是否跳过本次上报请求。

        :param fingerprint: 本次上报指纹
        :return: 命中去重返回 True，处于退避冷却返回 False，需实际发送返回 None
        """
        now = time.monotonic()
        with cls._recognize_report_lock:
            if fingerprint is not None:
                expires_at = cls._recognize_report_cache.get(fingerprint)
                if expires_at is not None:
                    if expires_at > now:
                        cls._recognize_report_cache.move_to_end(fingerprint)
                        return True
                    cls._recognize_report_cache.pop(fingerprint, None)
            if now < cls._recognize_report_backoff_until:
                return False
        return None

    @classmethod
    def _remember_recognize_report_fingerprint(
            cls,
            fingerprint: Optional[tuple[Any, ...]],
    ) -> None:
        """
        将已确认存在于中心端的共享识别指纹写入有界 LRU 缓存。

        :param fingerprint: 共享识别指纹元组
        """
        if fingerprint is None:
            return
        expires_at = time.monotonic() + cls._RECOGNIZE_REPORT_CACHE_TTL
        with cls._recognize_report_lock:
            cls._recognize_report_cache[fingerprint] = expires_at
            cls._recognize_report_cache.move_to_end(fingerprint)
            while len(cls._recognize_report_cache) > cls._RECOGNIZE_REPORT_CACHE_MAXSIZE:
                cls._recognize_report_cache.popitem(last=False)

    @classmethod
    def _record_recognize_query_hit(
            cls,
            params: Dict[str, Any],
            item: Optional[dict[str, Any]],
    ) -> None:
        """
        记录共享识别查询命中的指纹，避免后续本地缓存失效后把中心端已有记录反向重报。

        :param params: 本次查询参数
        :param item: 服务端返回的命中条目
        """
        if not item:
            return
        media_source, media_id = resolve_media_identity(media=item)
        if not media_source or not media_id:
            return
        fingerprint = cls._recognize_report_fingerprint({
            "keyword": params.get("keyword") or item.get("keyword"),
            "type": params.get("type") or item.get("type"),
            "year": params.get("year") or item.get("year"),
            "season": params.get("season") if params.get("season") is not None else item.get("season"),
            "media_source": str(media_source),
            "media_id": media_id,
        })
        cls._remember_recognize_report_fingerprint(fingerprint)

    @classmethod
    def _apply_recognize_report_backoff(
            cls,
            response: Response | AsyncResponse,
    ) -> float:
        """
        在中心端返回限流或过载状态时开启进程内退避冷却窗口。

        :param response: 429 或 503 HTTP 响应
        :return: 实际生效的退避秒数
        """
        delay = cls._RECOGNIZE_REPORT_DEFAULT_BACKOFF
        retry_after = response.headers.get("Retry-After")
        if retry_after is not None:
            try:
                parsed = float(str(retry_after).strip())
                if math.isfinite(parsed):
                    delay = min(
                        max(parsed, cls._RECOGNIZE_REPORT_MIN_BACKOFF),
                        cls._RECOGNIZE_REPORT_MAX_BACKOFF,
                    )
            except ValueError:
                pass
        until = time.monotonic() + delay
        with cls._recognize_report_lock:
            if until > cls._recognize_report_backoff_until:
                cls._recognize_report_backoff_until = until
        return delay

    @classmethod
    def _finish_recognize_report(
            cls,
            response: Response | AsyncResponse | None,
            fingerprint: Optional[tuple[Any, ...]],
    ) -> bool:
        """
        统一处理共享识别上报响应：成功写入去重缓存，遇到 429/503 进入退避窗口。

        :param response: 服务端 HTTP 响应
        :param fingerprint: 本次上报指纹
        :return: 上报成功返回 True，否则返回 False
        """
        if response is not None and response.status_code in cls._RECOGNIZE_BACKOFF_STATUSES:
            delay = cls._apply_recognize_report_backoff(response)
            logger.warn(
                f"中心共享识别上报触发限流或过载（status={response.status_code}），"
                f"暂停上报 {int(delay)} 秒"
            )
            return False
        succeeded = cls._parse_recognize_report_response(response)
        if succeeded:
            cls._remember_recognize_report_fingerprint(fingerprint)
        return succeeded

    @classmethod
    def recognize_report(cls, payload: Dict[str, Any]) -> Optional[Response]:
        """
        上报共享识别结果。
        """
        plan = cls._build_recognize_transport_plan(payload)
        if not plan:
            return None
        api_url, request_data = plan
        return cls._post_json(api_url, request_data, timeout=2)

    @classmethod
    async def async_recognize_report(cls, payload: Dict[str, Any]) -> Optional[AsyncResponse]:
        """
        异步上报共享识别结果。
        """
        plan = cls._build_recognize_transport_plan(payload)
        if not plan:
            return None
        api_url, request_data = plan
        return await cls._async_post_json(api_url, request_data, timeout=2)

    @classmethod
    def query_recognize_share(
            cls,
            meta: Optional[MetaBase],
            mtype: Optional[MediaType] = None,
            keyword_meta: Optional[MetaBase] = None,
    ) -> Optional[dict[str, Any]]:
        """
        查询共享识别结果。
        """
        plan = cls._build_recognize_query_plan(
            meta=meta,
            mtype=mtype,
            keyword_meta=keyword_meta,
        )
        if not plan:
            return None
        params, keyword = plan
        response = cls.recognize_query(params)
        item = cls._parse_recognize_response(response, keyword)
        cls._record_recognize_query_hit(params, item)
        return item

    @classmethod
    async def async_query_recognize_share(
            cls,
            meta: Optional[MetaBase],
            mtype: Optional[MediaType] = None,
            keyword_meta: Optional[MetaBase] = None,
    ) -> Optional[dict[str, Any]]:
        """
        异步查询共享识别结果。
        """
        plan = cls._build_recognize_query_plan(
            meta=meta,
            mtype=mtype,
            keyword_meta=keyword_meta,
        )
        if not plan:
            return None
        params, keyword = plan
        response = await cls.async_recognize_query(params)
        item = cls._parse_recognize_response(response, keyword)
        cls._record_recognize_query_hit(params, item)
        return item

    @classmethod
    def report_recognize_share(
            cls,
            meta: Optional[MetaBase],
            mediainfo: Optional[MediaInfo],
            keyword_meta: Optional[MetaBase] = None,
    ) -> bool:
        """
        上报共享识别结果，电影、电视剧共用。
        """
        payload = cls._build_recognize_report_plan(
            meta=meta,
            mediainfo=mediainfo,
            keyword_meta=keyword_meta,
        )
        if payload is None:
            return False
        fingerprint = cls._recognize_report_fingerprint(payload)
        skipped = cls._should_skip_recognize_report(fingerprint)
        if skipped is not None:
            return skipped
        response = cls.recognize_report(payload)
        return cls._finish_recognize_report(response, fingerprint)

    @classmethod
    async def async_report_recognize_share(
            cls,
            meta: Optional[MetaBase],
            mediainfo: Optional[MediaInfo],
            keyword_meta: Optional[MetaBase] = None,
    ) -> bool:
        """
        异步上报共享识别结果，电影、电视剧共用。
        """
        payload = cls._build_recognize_report_plan(
            meta=meta,
            mediainfo=mediainfo,
            keyword_meta=keyword_meta,
        )
        if payload is None:
            return False
        fingerprint = cls._recognize_report_fingerprint(payload)
        skipped = cls._should_skip_recognize_report(fingerprint)
        if skipped is not None:
            return skipped
        response = await cls.async_recognize_report(payload)
        return cls._finish_recognize_report(response, fingerprint)

    @classmethod
    def to_recognize_params(cls, item: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """
        将服务端返回的共享识别结果转成本地统一识别参数。
        """
        if not isinstance(item, dict):
            return None

        media_type = cls._normalize_media_type(item.get("type"))
        mtype = MediaType.from_agent(media_type) if media_type else None
        media_source, media_id = resolve_media_identity(media=item)
        if not media_source or not media_id:
            return None

        return {
            "mtype": mtype,
            "media_source": media_source,
            "media_id": media_id,
            "season": item.get("season"),
        }

    @classmethod
    def _normalize_media_type(cls, media_type: Optional[object]) -> Optional[str]:
        """
        统一媒体类型，兼容枚举、中文值和 agent 风格字符串。
        """
        normalized = media_type_to_agent(media_type)
        if normalized in {"movie", "tv"}:
            return normalized
        if isinstance(media_type, str):
            if media_type == MediaType.MOVIE.value:
                return "movie"
            if media_type == MediaType.TV.value:
                return "tv"
        return None

    @staticmethod
    def _extract_keyword(meta: Optional[MetaBase]) -> Optional[str]:
        """
        提取识别关键字。
        """
        if not meta:
            return None
        keyword = meta.original_name or meta.name
        if keyword:
            keyword = str(keyword).strip()
        return keyword or None

    @classmethod
    def _extract_media_type(
            cls,
            meta: Optional[MetaBase] = None,
            mtype: Optional[MediaType] = None,
            mediainfo: Optional[MediaInfo] = None,
    ) -> Optional[str]:
        """
        提取媒体类型。
        """
        media_type = cls._normalize_media_type(mtype)
        if media_type:
            return media_type
        shareable_types = {MediaType.MOVIE, MediaType.TV}
        if mediainfo and mediainfo.type in shareable_types:
            return mediainfo.type.to_agent()
        if meta and meta.type in shareable_types:
            return meta.type.to_agent()
        if meta and (meta.begin_season is not None or meta.begin_episode is not None):
            return "tv"
        return None

    @classmethod
    def _extract_season(
            cls,
            media_type: Optional[str],
            meta: Optional[MetaBase] = None,
            mediainfo: Optional[MediaInfo] = None,
    ) -> Optional[int]:
        """
        提取季信息，仅电视剧使用。
        """
        if media_type != "tv":
            return None
        season = meta.begin_season if meta else None
        if season is None and mediainfo:
            season = mediainfo.season
        try:
            return int(season) if season is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _extract_year(
            meta: Optional[MetaBase] = None,
            mediainfo: Optional[MediaInfo] = None,
    ) -> Optional[str]:
        """
        提取年份。
        """
        year = (meta.year if meta else None) or (mediainfo.year if mediainfo else None)
        if year is None:
            return None
        year_text = str(year).strip()
        return year_text or None

    @classmethod
    def _build_recognize_query_params(
            cls,
            meta: Optional[MetaBase],
            mtype: Optional[MediaType] = None,
            keyword_meta: Optional[MetaBase] = None,
    ) -> Optional[dict[str, Any]]:
        """
        组装共享识别查询参数。
        """
        keyword = cls._extract_keyword(keyword_meta or meta)
        if not keyword:
            return None

        media_type = cls._extract_media_type(meta=meta, mtype=mtype)
        if not media_type:
            return None
        params: dict[str, str | int] = {
            "keyword": keyword,
            "type": media_type,
        }
        if year := cls._extract_year(meta=meta):
            params["year"] = year
        season = cls._extract_season(media_type=media_type, meta=meta)
        if season is not None:
            params["season"] = season
        return params

    @classmethod
    def _build_recognize_report_payload(
            cls,
            meta: Optional[MetaBase],
            mediainfo: Optional[MediaInfo],
            keyword_meta: Optional[MetaBase] = None,
    ) -> Optional[dict[str, Any]]:
        """
        组装共享识别上报载荷，电影、电视剧共用同一结构。
        """
        if not meta or not mediainfo:
            return None

        keyword = cls._extract_keyword(keyword_meta or meta)
        media_type = cls._extract_media_type(meta=meta, mediainfo=mediainfo)
        if not keyword or not media_type:
            return None
        media_source, media_id = resolve_media_identity(media=mediainfo)
        if not media_id:
            return None

        return {
            "keyword": keyword,
            "type": media_type,
            "title": mediainfo.title or keyword,
            "year": cls._extract_year(meta=meta, mediainfo=mediainfo),
            "season": cls._extract_season(
                media_type=media_type,
                meta=meta,
                mediainfo=mediainfo,
            ),
            "media_source": str(media_source),
            "media_id": media_id,
        }

    @classmethod
    def _parse_recognize_response(cls, response: Response | AsyncResponse | None, keyword: Optional[str]) -> Optional[dict[str, Any]]:
        """
        解析共享识别查询响应。
        """
        if not response or response.status_code != 200:
            if response is not None:
                logger.warn(
                    f"查询共享媒体识别失败：status={response.status_code} "
                    f"message={cls._response_message(response)}"
                )
            return None
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as err:
            logger.warn(f"解析共享媒体识别响应失败：{err}")
            return None
        if payload.get("code") != 0:
            return None
        item = cls._parse_response_item(payload)
        if item:
            logger.info(f"共享媒体识别命中：{keyword} - {item}")
        return item

    @classmethod
    def _parse_recognize_report_response(cls, response: Response | AsyncResponse | None) -> bool:
        """
        解析共享识别上报响应。
        """
        if not response or response.status_code != 200:
            if response is not None:
                logger.warn(
                    f"上报共享媒体识别失败：status={response.status_code} "
                    f"message={cls._response_message(response)}"
                )
            return False
        try:
            result = _response_mapping(response)
        except (json.JSONDecodeError, ValueError) as err:
            logger.warn(f"解析共享媒体识别上报响应失败：{err}")
            return False
        return bool(result.get("code") == 0)

    @staticmethod
    def _parse_response_item(data: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """
        解析服务端返回的共享识别数据。
        """
        if not isinstance(data, dict):
            return None
        item = (data.get("data") or {}).get("item")
        if not isinstance(item, dict):
            return None
        return item

    @staticmethod
    def _response_message(response: Response | AsyncResponse) -> str:
        """
        获取响应消息，兼容非 JSON 响应。
        """
        try:
            payload = response.json()
            return str(payload.get("message") or "")
        except (json.JSONDecodeError, ValueError, AttributeError):
            return ""

    @classmethod
    def _has_header(cls, headers: dict[str, Any], name: str) -> bool:
        """
        按 HTTP 头大小写不敏感规则判断请求头是否存在。
        """
        header_name = name.lower()
        return any(str(key).lower() == header_name for key in headers)

    @staticmethod
    def _server_url(path: str) -> str:
        """
        根据服务端基础地址和路径生成完整 URL。
        """
        return f"{get_runtime_setting('MP_SERVER_HOST').rstrip('/')}{path}"

    @classmethod
    def _get(
            cls,
            url: str,
            params: Optional[dict[str, Any]] = None,
            timeout: int = 10,
            include_user_uid: bool = True,
    ) -> Optional[Response]:
        """
        发送服务端 GET 请求，默认携带安装用户 ID。
        """
        return RequestUtils(
            proxies=get_runtime_setting('PROXY'),
            timeout=timeout,
            headers=cls.build_headers(url) if include_user_uid else {},
        ).get_res(url, params=params)

    @classmethod
    async def _async_get(
            cls,
            url: str,
            params: Optional[dict[str, Any]] = None,
            timeout: int = 10,
            include_user_uid: bool = True,
    ) -> Optional[AsyncResponse]:
        """
        异步发送服务端 GET 请求，默认携带安装用户 ID。
        """
        return await AsyncRequestUtils(
            http2=False,
            proxies=get_runtime_setting('PROXY'),
            timeout=timeout,
            headers=cls.build_headers(url) if include_user_uid else {},
        ).get_res(url, params=params)

    @classmethod
    def _post_json(cls, url: str, payload: Dict[str, Any], timeout: int = 10) -> Optional[Response]:
        """
        发送携带安装用户 ID 的服务端 JSON POST 请求。
        """
        return RequestUtils(
            proxies=get_runtime_setting('PROXY'),
            timeout=timeout,
            headers=cls.build_headers(url, content_type="application/json"),
        ).post(url, json=payload)

    @classmethod
    async def _async_post_json(cls, url: str, payload: Dict[str, Any], timeout: int = 10) -> Optional[AsyncResponse]:
        """
        异步发送携带安装用户 ID 的服务端 JSON POST 请求。
        """
        return await AsyncRequestUtils(
            http2=False,
            proxies=get_runtime_setting('PROXY'),
            timeout=timeout,
            headers=cls.build_headers(url, content_type="application/json"),
        ).post(url, json=payload)
