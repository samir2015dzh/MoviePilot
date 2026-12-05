"""
媒体原生来源路由与同步、异步识别回退编排。
"""

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Mapping, Optional, cast

from app.chain.base import ChainBase
from app.chain.media.contract import _MediaOwnerBase
from app.domain.context import (
    MediaInfo,
)
from app.domain.meta.metabase import MetaBase
from app.runtime.log import logger
from app.schemas.media import resolve_media_identity
from app.schemas.types import (
    MediaSource,
    MediaType,
)


@dataclass(frozen=True, slots=True)
class _MetaRecognitionRequest:
    """
    冻结一次按标题识别所需的元数据、副本和来源决策。

    :param title: 本次识别使用的原始标题文本
    :param metainfo: 经过入口规范化、用于实际识别的元数据
    :param share_meta: 供共享识别与插件使用的元数据副本
    :param mtype: 调用方指定的媒体类型，None 时由元数据和来源决定
    :param media_source: 显式指定的媒体来源，None 时选择默认来源
    :param media_id: 已核实的来源原生标识，None 时允许按标题和插件优先级识别
    :param episode_group: 电视剧识别使用的剧集组标识，None 表示未指定
    """

    title: str
    metainfo: MetaBase
    share_meta: MetaBase
    mtype: Optional[MediaType]
    media_source: Optional[MediaSource]
    media_id: Optional[str]
    episode_group: Optional[str]


class MediaRecognitionOwner(_MediaOwnerBase):
    """
    媒体原生来源路由与同步、异步识别回退编排。
    """

    def _native_recognition_kwargs(
        self,
        module_kwargs: Mapping[str, Any],
    ) -> dict[str, Any]:
        """
        未显式指定来源的标题识别补入影视主来源。
        """
        video_kwargs = dict(module_kwargs)
        if not module_kwargs.get("media_source") and isinstance(module_kwargs.get("meta"), MetaBase):
            video_kwargs["media_source"] = self._video_primary_source
        return video_kwargs

    def _run_native_media_recognize(
        self,
        module_kwargs: dict[str, Any],
        cache: bool,
    ) -> Optional[MediaInfo]:
        """
        影视识别未指定来源时使用主来源。
        """
        return ChainBase._run_native_media_recognize(
            cast(ChainBase, self),
            MediaRecognitionOwner._native_recognition_kwargs(self, module_kwargs),
            cache,
        )

    async def _async_run_native_media_recognize(
        self,
        module_kwargs: dict[str, Any],
        cache: bool,
    ) -> Optional[MediaInfo]:
        """
        异步识别使用与同步入口相同的来源选择。
        """
        return await ChainBase._async_run_native_media_recognize(
            cast(ChainBase, self),
            MediaRecognitionOwner._native_recognition_kwargs(self, module_kwargs),
            cache,
        )

    @staticmethod
    def _meta_recognition_request(
        metainfo: MetaBase,
        *,
        mtype: Optional[MediaType],
        media_source: Optional[MediaSource],
        media_id: Optional[str],
        episode_group: Optional[str],
    ) -> _MetaRecognitionRequest:
        """
        为同步与异步标题识别冻结相同的元数据副本和来源语义。

        :param metainfo: 保留原始季集信息的标题解析结果
        :param mtype: 上游已核实的媒体类型
        :param media_source: 请求级身份来源，须与显式 media_id 配对
        :param media_id: 已核实的来源原生标识，None 时执行标题识别
        :param episode_group: 需要保留的剧集组
        :return: 本次识别共享的冻结请求及原始元数据副本
        """
        return _MetaRecognitionRequest(
            title=metainfo.title or "",
            metainfo=metainfo,
            share_meta=deepcopy(metainfo),
            mtype=mtype,
            media_source=media_source,
            media_id=media_id,
            episode_group=episode_group,
        )

    @staticmethod
    def _accepted_recognition(
        request: _MetaRecognitionRequest,
        mediainfo: Optional[MediaInfo],
    ) -> Optional[MediaInfo]:
        """
        统一识别结果的空值判定与成功日志，图片补充留给各 I/O 外壳。

        显式指定身份时，插件补充结果也必须与已核实的来源、标识及媒体类型一致。

        :param request: 包含已核实身份与类型约束的识别请求
        :param mediainfo: 原生识别或辅助识别返回的候选
        :return: 符合请求约束的媒体信息，无结果或身份冲突时返回 None
        """
        if not mediainfo:
            return None
        if request.media_id is not None:
            expected_identity = resolve_media_identity(
                media_source=request.media_source, media_id=request.media_id,
            )
            identity_matches = all(expected_identity) and resolve_media_identity(media=mediainfo) == expected_identity
            type_matches = request.mtype is None or mediainfo.type == request.mtype
            if not (identity_matches and type_matches):
                logger.warning(f"{request.title} 识别结果与已核实的媒体身份或类型不一致")
                return None
        logger.info(
            f"{request.title} 识别到媒体信息："
            f"{(mediainfo.type or MediaType.UNKNOWN).value} {mediainfo.title_year}"
        )
        return mediainfo

    def recognize_by_meta(
        self,
        metainfo: MetaBase,
        media_source: Optional[MediaSource] = None,
        episode_group: Optional[str] = None,
        obtain_images: bool = False,
        mtype: Optional[MediaType] = None,
        *,
        media_id: Optional[str] = None,
    ) -> Optional[MediaInfo]:
        """
        根据主副标题识别媒体信息

        :param metainfo: 标题解析元数据
        :param media_source: 请求级识别数据源
        :param episode_group: 剧集组
        :param obtain_images: 是否补充图片
        :param mtype: 上游已确定的媒体类型
        :param media_id: 已核实的来源原生标识，须与 media_source 配对，提供时直接按身份识别
        :return: 符合身份与类型约束的媒体信息，未命中时返回 None
        """
        mediainfo = self._recognize_with_fallback_by_meta(
            metainfo=metainfo,
            mtype=mtype,
            media_source=media_source,
            media_id=media_id,
            episode_group=episode_group,
            obtain_images=obtain_images,
        )
        if not mediainfo:
            logger.warn(f"{metainfo.title} 未识别到媒体信息")
        return mediainfo

    def _recognize_with_fallback_by_meta(
        self,
        metainfo: MetaBase,
        mtype: Optional[MediaType] = None,
        media_source: Optional[MediaSource] = None,
        episode_group: Optional[str] = None,
        obtain_images: bool = False,
        *,
        media_id: Optional[str] = None,
    ) -> Optional[MediaInfo]:
        """
        根据标题识别媒体信息，必要时回退到辅助识别。

        :param metainfo: 标题解析元数据
        :param mtype: 上游已确定的媒体类型
        :param media_source: 请求级识别数据源
        :param episode_group: 剧集组
        :param obtain_images: 是否补充图片
        :param media_id: 已核实的来源原生标识，提供时由原生识别校验身份并跳过标题辅助识别
        :return: 统一媒体信息
        """
        if not metainfo:
            return None
        request = MediaRecognitionOwner._meta_recognition_request(
            metainfo,
            mtype=mtype,
            media_source=media_source,
            media_id=media_id,
            episode_group=episode_group,
        )

        def native_recognize() -> Optional[MediaInfo]:
            """
            使用请求级数据源执行原生识别。
            """
            return self.recognize_media(
                meta=request.metainfo,
                mtype=request.mtype,
                media_source=request.media_source,
                media_id=request.media_id,
                share_meta=request.share_meta,
                episode_group=request.episode_group,
            )

        def plugin_recognize() -> Optional[MediaInfo]:
            """
            执行辅助识别并保持请求级数据源约束。
            """
            return self.recognize_help(
                title=request.title,
                org_meta=request.metainfo,
                share_meta=request.share_meta,
                media_source=request.media_source,
                episode_group=request.episode_group,
            )

        # 已核实身份直接查询，防止标题辅助识别覆盖来源、标识或季集。
        if request.media_id is not None:
            mediainfo = native_recognize()
        else:
            mediainfo = self.select_recognize_source(
                log_name=request.title,
                log_context=request.title,
                native_fn=native_recognize,
                plugin_fn=plugin_recognize,
            )
        mediainfo = MediaRecognitionOwner._accepted_recognition(request, mediainfo)
        if mediainfo is None:
            return None
        if obtain_images:
            self.obtain_images(mediainfo=mediainfo)
        return self._finalize_recognition_result(mediainfo)

    async def async_recognize_by_meta(
        self,
        metainfo: MetaBase,
        media_source: Optional[MediaSource] = None,
        episode_group: Optional[str] = None,
        obtain_images: bool = False,
        mtype: Optional[MediaType] = None,
        *,
        media_id: Optional[str] = None,
    ) -> Optional[MediaInfo]:
        """
        根据主副标题识别媒体信息（异步版本）

        :param metainfo: 标题解析元数据
        :param media_source: 请求级识别数据源
        :param episode_group: 剧集组
        :param obtain_images: 是否补充图片
        :param mtype: 上游已确定的媒体类型
        :param media_id: 已核实的来源原生标识，须与 media_source 配对，提供时直接按身份识别
        :return: 统一媒体信息
        """
        mediainfo = await self._async_recognize_with_fallback_by_meta(
            metainfo=metainfo,
            mtype=mtype,
            media_source=media_source,
            media_id=media_id,
            episode_group=episode_group,
            obtain_images=obtain_images,
        )
        if not mediainfo:
            logger.warn(f"{metainfo.title} 未识别到媒体信息")
        return mediainfo

    async def _async_recognize_with_fallback_by_meta(
        self,
        metainfo: MetaBase,
        mtype: Optional[MediaType] = None,
        media_source: Optional[MediaSource] = None,
        episode_group: Optional[str] = None,
        obtain_images: bool = False,
        *,
        media_id: Optional[str] = None,
    ) -> Optional[MediaInfo]:
        """
        异步根据标题识别媒体信息，必要时回退到辅助识别。

        :param metainfo: 标题解析元数据
        :param mtype: 上游已确定的媒体类型
        :param media_source: 请求级识别数据源
        :param episode_group: 剧集组
        :param obtain_images: 是否补充图片
        :param media_id: 已核实的来源原生标识，提供时由原生识别校验身份并跳过标题辅助识别
        :return: 统一媒体信息
        """
        if not metainfo:
            return None
        request = MediaRecognitionOwner._meta_recognition_request(
            metainfo,
            mtype=mtype,
            media_source=media_source,
            media_id=media_id,
            episode_group=episode_group,
        )

        async def native_recognize() -> Optional[MediaInfo]:
            """
            异步使用请求级数据源执行原生识别。
            """
            return await self.async_recognize_media(
                meta=request.metainfo,
                mtype=request.mtype,
                media_source=request.media_source,
                media_id=request.media_id,
                share_meta=request.share_meta,
                episode_group=request.episode_group,
            )

        async def plugin_recognize() -> Optional[MediaInfo]:
            """
            异步执行辅助识别并保持请求级数据源约束。
            """
            return await self.async_recognize_help(
                title=request.title,
                org_meta=request.metainfo,
                share_meta=request.share_meta,
                media_source=request.media_source,
                episode_group=request.episode_group,
            )

        # 显式身份与同步入口保持相同的直查和失败语义。
        if request.media_id is not None:
            mediainfo = await native_recognize()
        else:
            mediainfo = await self.async_select_recognize_source(
                log_name=request.title,
                log_context=request.title,
                native_fn=native_recognize,
                plugin_fn=plugin_recognize,
            )
        mediainfo = MediaRecognitionOwner._accepted_recognition(request, mediainfo)
        if mediainfo is None:
            return None
        if obtain_images:
            await self.async_obtain_images(mediainfo=mediainfo)
        return await self._async_finalize_recognition_result(mediainfo)
