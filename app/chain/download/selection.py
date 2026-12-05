"""
下载候选规范化、排序和媒体选择 owner。
"""

import inspect
from typing import Callable, Dict, List, Optional, Set, Tuple, cast

from app.application.download.admission import SubscriptionDownloadGovernance
from app.application.download.failures import (
    DownloadFailureSnapshot,
)
from app.application.download.pending import (
    ConfirmedPendingDownload,
    DownloadPendingSnapshot,
    pending_blocks_movie,
)
from app.application.torrent.download import TorrentHelper
from app.chain.download.contract import _DownloadOwnerBase
from app.domain.context import (
    Context,
    MediaInfo,
)
from app.runtime.log import logger
from app.runtime.stop import runtime_stop_state
from app.schemas.download import is_unconfirmed_download_message
from app.schemas.event import ResourceSelectionEventData
from app.schemas.media import build_media_key, resolve_media_identity
from app.schemas.types import (
    ChainEventType,
    MediaType,
    NotificationChannel,
)


def _new_torrent_helper() -> TorrentHelper:
    """
    构造保留动态初始化行为但具有静态返回类型的种子助手。
    """
    factory = cast(Callable[[], TorrentHelper], TorrentHelper)
    return factory()


def _accepts_return_detail(func: Callable[..., object]) -> bool:
    """
    判断单任务下载入口能否接受 ``return_detail`` 参数，兼容插件替换的旧签名。
    """
    try:
        parameters = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        or (
            parameter.name == "return_detail"
            and parameter.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        )
        for parameter in parameters
    )


def _confirmed_batch_contexts(contexts: List[Context]) -> List[Context]:
    """
    排除待人工确认的资源，覆盖原始候选及插件替换候选两个入口。
    """
    confirmed = [context for context in contexts if getattr(context, "match_status", None) in (None, "exact")]
    if len(confirmed) != len(contexts):
        logger.warning(f"跳过 {len(contexts) - len(confirmed)} 个待人工确认的资源，不参与自动批量下载")
    return confirmed


class DownloadSelectionOwner(_DownloadOwnerBase):
    """
    下载候选规范化、排序和媒体选择 owner。
    """

    @staticmethod
    def _media_identity_keys(media: Optional[MediaInfo]) -> Set[str]:
        """
        返回媒体的统一身份键，用于临时缺失集映射匹配。
        """
        if not media:
            return set()
        source, media_id = resolve_media_identity(media=media)
        media_key = build_media_key(source, media_id)
        return {media_key} if media_key else set()

    @classmethod
    def _matches_media_identity(cls, media: Optional[MediaInfo], media_key: object) -> bool:
        """
        判断媒体是否命中来源与原生 ID 组成的统一身份键。
        """
        return media_key is not None and str(media_key) in cls._media_identity_keys(media)

    def _prepare_batch_download_contexts(
        self,
        contexts: List[Context],
        downloader: Optional[str],
        source: Optional[str],
    ) -> Tuple[List[Context], Dict[str, Optional[DownloadFailureSnapshot]]]:
        """
        执行批量下载前的资源选择、排序和失败冷却准备。

        :return: 排序后的上下文和本轮失败冷却记录；资源选择事件仍可替换上下文列表
        """
        contexts = _confirmed_batch_contexts(contexts)
        if not contexts:
            return [], {}
        logger.debug(f"Initial contexts: {len(contexts)} items, Downloader: {downloader}")
        event_data = ResourceSelectionEventData(
            contexts=contexts,
            downloader=downloader,
            origin=source,
        )
        event = self.eventmanager.send_event(ChainEventType.ResourceSelection, event_data)
        if event and event.event_data:
            event_data = event.event_data
            if event_data.updated and event_data.updated_contexts is not None:
                logger.debug(
                    f"Contexts updated by event: {len(event_data.updated_contexts)} "
                    f"items (source: {event_data.source})"
                )
                contexts = event_data.updated_contexts
        contexts = _new_torrent_helper().sort_torrents(_confirmed_batch_contexts(contexts))
        active_failures: Dict[str, Optional[DownloadFailureSnapshot]] = {
            fingerprint: failure
            for fingerprint, failure in self._active_download_failure_fingerprints(
                contexts=contexts,
                source=source,
                downloader=downloader,
            ).items()
        }
        return contexts, active_failures

    def _download_movie_candidates(
        self,
        contexts: List[Context],
        downloaded_list: List[Context],
        active_failure_records: Dict[str, Optional[DownloadFailureSnapshot]],
        save_path: Optional[str],
        channel: Optional[NotificationChannel],
        source: Optional[str],
        userid: Optional[str],
        username: Optional[str],
        downloader: Optional[str],
        custom_words: Optional[str],
        governance: Optional[SubscriptionDownloadGovernance],
        pending_records: tuple[DownloadPendingSnapshot, ...] = (),
        confirmed_pending: tuple[ConfirmedPendingDownload, ...] = (),
    ) -> None:
        """
        处理电影的直接候选下载。

        电影遵循成功后按身份去重、明确失败后继续尝试后续候选的规则；一旦某候选被下载器
        受理但任务信息尚未确认（或已有同目标的活跃待确认记录），立即暂停同目标后续候选提交，
        避免连续下出多个不同哈希的版本。
        """
        downloaded_keys: Set[str] = set()
        blocked_keys: Set[str] = set()
        confirmed_target_keys = {item.record.target_key for item in confirmed_pending if item.record.target_key}
        for context in contexts:
            if runtime_stop_state.is_system_stopped:
                break
            media = context.media_info
            if media is None or context.torrent_info is None:
                continue
            if media.type != MediaType.MOVIE:
                continue
            download_key = media.title_year
            if download_key in downloaded_keys or download_key in blocked_keys:
                continue
            target_key = self._build_pending_target_key(media)
            if self._is_movie_blocked_by_pending(
                context=context,
                target_key=target_key,
                pending_records=pending_records,
                confirmed_target_keys=confirmed_target_keys,
                governance=governance,
            ):
                blocked_keys.add(download_key)
                continue
            fingerprint = self._build_download_failure_fingerprint(context)
            if fingerprint and fingerprint in active_failure_records:
                self._log_download_failure_cooldown(
                    context,
                    active_failure_records[fingerprint],
                )
                continue
            logger.info(f"开始下载电影 {context.torrent_info.title} ...")
            download_id, message = self._submit_movie_candidate(
                context=context,
                save_path=save_path,
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                downloader=downloader,
                custom_words=custom_words,
                governance=governance,
            )
            if download_id:
                logger.info(f"{context.torrent_info.title} 添加下载成功")
                downloaded_list.append(context)
                downloaded_keys.add(download_key)
            elif is_unconfirmed_download_message(message):
                logger.warning(
                    f"{context.torrent_info.title} 已被下载器受理但暂未确认任务信息，"
                    "本轮停止为该电影提交其他版本"
                )
                blocked_keys.add(download_key)
            elif fingerprint:
                active_failure_records[fingerprint] = None

    @staticmethod
    def _is_movie_blocked_by_pending(
        *,
        context: Context,
        target_key: str,
        pending_records: tuple[DownloadPendingSnapshot, ...],
        confirmed_target_keys: set[str],
        governance: Optional[SubscriptionDownloadGovernance],
    ) -> bool:
        """
        检查该电影是否因已确认转正或仍在待确认保护期而应跳过替代版本。
        """
        torrent_title = context.torrent_info.title if context.torrent_info else "未知资源"
        if target_key and target_key in confirmed_target_keys:
            logger.info(f"{torrent_title} 跳过：该电影此前的待确认任务刚已在下载器中确认，本轮不提交其他版本")
            if governance:
                governance.report(context, "rejected", "同一目标此前的待确认任务已在下载器确认，暂不提交其他版本")
            return True
        pending_record = pending_blocks_movie(pending_records, target_key)
        if pending_record is None:
            return False
        logger.info(
            f"{torrent_title} 跳过：该电影已有已受理但尚未确认的任务（{pending_record.torrent_name}），"
            "本轮暂不提交其他版本"
        )
        if governance:
            governance.report(context, "rejected", "同一目标已有待确认下载任务，暂不提交其他版本")
        return True

    def _submit_movie_candidate(
        self,
        *,
        context: Context,
        save_path: Optional[str],
        channel: Optional[NotificationChannel],
        source: Optional[str],
        userid: Optional[str],
        username: Optional[str],
        downloader: Optional[str],
        custom_words: Optional[str],
        governance: Optional[SubscriptionDownloadGovernance],
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        提交单个电影候选并兼容返回任务 ID 或 ``(任务 ID, 结果说明)`` 的下载入口。
        """
        detail = {"return_detail": True} if _accepts_return_detail(self.download_single) else {}
        result = self.download_single(
            context,
            save_path=save_path,
            channel=channel,
            source=source,
            userid=userid,
            username=username,
            downloader=downloader,
            custom_words=custom_words,
            governance=governance,
            **detail,
        )
        if isinstance(result, tuple):
            return result[0], result[1]
        return result, None
