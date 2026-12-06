"""
媒体识别、搜索与来源投影的稳定 Facade。
"""

from typing import Any, Awaitable, Callable, Optional, cast

from app.chain.base import ChainBase
from app.chain.media.auxiliary import MediaAuxiliaryOwner
from app.chain.media.path import MediaPathOwner
from app.chain.media.plugin import MediaPluginOwner
from app.chain.media.projection import MediaProjectionOwner
from app.chain.media.recognition import MediaRecognitionOwner
from app.chain.media.search import MediaSearchOwner
from app.domain.context import Context, MediaInfo
from app.domain.meta.metabase import MetaBase
from app.foundation.singleton import Singleton
from app.schemas.mapping import MediaMapping
from app.schemas.types import MediaSource

_PUBLIC_MODULE = "app.chain.media"
_MediaCall = Callable[..., Optional[MediaInfo]]
_AsyncMediaCall = Callable[..., Awaitable[Optional[MediaInfo]]]
_ContextCall = Callable[..., Optional[Context]]
_AsyncContextCall = Callable[..., Awaitable[Optional[Context]]]
_ProjectionCall = Callable[..., Optional[dict[str, Any]]]
_AsyncProjectionCall = Callable[..., Awaitable[Optional[dict[str, Any]]]]
_AsyncMappingCall = Callable[..., Awaitable[Optional[MediaMapping]]]
_SearchCall = Callable[..., tuple[Optional[MetaBase], list[MediaInfo]]]
_AsyncSearchCall = Callable[
    ..., Awaitable[tuple[Optional[MetaBase], list[MediaInfo]]]
]


class MediaChain(ChainBase, metaclass=Singleton):
    """
    组合识别、搜索和来源投影的稳定媒体处理门面。
    """

    __module__ = _PUBLIC_MODULE

    _video_primary_source = MediaSource.TMDB

    _merge_tmdb_auxiliary = staticmethod(MediaAuxiliaryOwner._merge_tmdb_auxiliary)
    _build_tmdb_supplement_meta = staticmethod(MediaAuxiliaryOwner._build_tmdb_supplement_meta)
    _media_alias_candidates = staticmethod(MediaAuxiliaryOwner._media_alias_candidates)
    # 重新绑定原类方法，保留组合后的方法解析与调用签名。
    _merge_media_auxiliary = classmethod(  # type: ignore[var-annotated]
        # 从类方法描述符取回原函数，静态类型检查无法推导该属性。
        MediaAuxiliaryOwner._merge_media_auxiliary.__func__  # type: ignore[attr-defined]
    )
    _resolve_auxiliary_sources = staticmethod(MediaAuxiliaryOwner._resolve_auxiliary_sources)
    supplement_media_info = cast(
        _MediaCall, MediaAuxiliaryOwner.supplement_media_info
    )
    async_supplement_media_info = cast(
        _AsyncMediaCall, MediaAuxiliaryOwner.async_supplement_media_info
    )
    supplement_tmdb_info = cast(
        _MediaCall, MediaAuxiliaryOwner.supplement_tmdb_info
    )
    recognize_by_path = cast(_ContextCall, MediaPathOwner.recognize_by_path)
    async_recognize_by_path = cast(
        _AsyncContextCall, MediaPathOwner.async_recognize_by_path
    )
    select_recognize_source = cast(
        _MediaCall, MediaPluginOwner.select_recognize_source
    )
    _parse_recognize_event_number = staticmethod(MediaPluginOwner._parse_recognize_event_number)
    recognize_help = cast(_MediaCall, MediaPluginOwner.recognize_help)
    async_select_recognize_source = cast(
        _AsyncMediaCall, MediaPluginOwner.async_select_recognize_source
    )
    async_recognize_help = cast(
        _AsyncMediaCall, MediaPluginOwner.async_recognize_help
    )
    convert_media_identity = cast(
        _ProjectionCall, MediaProjectionOwner.convert_media_identity
    )
    _dispatch_projection_event = MediaProjectionOwner._dispatch_projection_event
    _extract_year_from_bangumi = staticmethod(MediaProjectionOwner._extract_year_from_bangumi)
    _extract_year_from_tmdb = staticmethod(MediaProjectionOwner._extract_year_from_tmdb)
    _match_tmdb_with_names = MediaProjectionOwner._match_tmdb_with_names
    _async_match_tmdb_with_names = MediaProjectionOwner._async_match_tmdb_with_names
    async_convert_media_identity = cast(
        _AsyncProjectionCall, MediaProjectionOwner.async_convert_media_identity
    )
    _async_dispatch_projection_event = (
        MediaProjectionOwner._async_dispatch_projection_event
    )
    async_match_media_mapping = cast(
        _AsyncMappingCall, MediaProjectionOwner.async_match_media_mapping
    )
    _run_native_media_recognize = MediaRecognitionOwner._run_native_media_recognize
    _async_run_native_media_recognize = MediaRecognitionOwner._async_run_native_media_recognize
    recognize_by_meta = cast(_MediaCall, MediaRecognitionOwner.recognize_by_meta)
    _recognize_with_fallback_by_meta = MediaRecognitionOwner._recognize_with_fallback_by_meta
    async_recognize_by_meta = cast(
        _AsyncMediaCall, MediaRecognitionOwner.async_recognize_by_meta
    )
    _async_recognize_with_fallback_by_meta = MediaRecognitionOwner._async_recognize_with_fallback_by_meta
    search = cast(_SearchCall, MediaSearchOwner.search)
    async_search = cast(_AsyncSearchCall, MediaSearchOwner.async_search)
