"""
订阅新增、批量新增及媒体字段到持久化字段的转换。

同步与异步入口共享媒体身份和字段映射，数据端口只接收明确的持久化值。
新增命令负责事务提交与回滚，并在同一事务内暂存事件和通知投递意图；
外部副作用在业务提交后执行，失败不会撤销已经提交的订阅。
"""

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Optional, Protocol, Tuple, cast
from uuid import uuid4

from app.application.classification.reference import (
    normalize_classification_reference_payload,
)
from app.application.outbox import SUBSCRIBE_ADDED_TOPIC, OutboxIntent
from app.application.subscription.contract import (
    AfterCommitEffect,
    AsyncAfterCommitEffect,
    SubscriptionIdentity,
    SubscriptionPatch,
    SubscriptionStagingPort,
    SubscriptionWritePort,
    subscription_added_event_key,
    subscription_added_notification_key,
)
from app.domain.context import MediaInfo
from app.domain.torrent import normalize_filter_payload
from app.schemas.common import JsonData
from app.schemas.media import resolve_media_identity
from app.schemas.types import MediaSource

# 身份不完整时的固定返回。身份不全的订阅写进去就是一条永远匹配不上资源的僵尸订阅，
# 而后续按身份去重也会失效，所以必须在查询与建模之前短路
INCOMPLETE_IDENTITY = (0, "未识别到媒体信息，请检查媒体来源和媒体 ID 后重试")


class SubscriptionOutboxStager(Protocol):
    """
    同步订阅事务暂存持久投递意图 的最小端口。
    """

    def stage(self, intent: OutboxIntent, now: datetime) -> None:
        """
        把意图加入当前业务事务。

        只暂存投递意图，不自行提交事务，也不在事务内执行外部副作用。

        :param intent: 与订阅业务变更一起持久化的副作用投递意图
        :param now: 暂存意图时使用的当前时间
        """


class AsyncSubscriptionOutboxStager(Protocol):
    """
    异步订阅事务暂存持久投递意图 的最小端口。
    """

    async def stage(self, intent: OutboxIntent, now: datetime) -> None:
        """
        把意图加入当前异步业务事务。

        只暂存投递意图，不自行提交事务，也不在事务内执行外部副作用。

        :param intent: 与订阅业务变更一起持久化的副作用投递意图
        :param now: 暂存意图时使用的当前时间
        """


class UnitOfWork(Protocol):
    """
    同步订阅新增命令使用的最小事务端口。
    """

    def commit(self) -> None:
        """
        提交当前逻辑操作。
        """
        ...

    def rollback(self) -> None:
        """
        回滚当前逻辑操作。
        """
        ...


class AsyncUnitOfWork(Protocol):
    """
    异步订阅新增命令使用的最小事务端口。
    """

    async def commit(self) -> None:
        """
        提交当前逻辑操作。
        """
        ...

    async def rollback(self) -> None:
        """
        回滚当前逻辑操作。
        """
        ...


class CreateSubscriptionCommand:
    """
    暂存并提交一条同步订阅，重复请求保持历史返回且不产生提交。
    """

    def __init__(
        self,
        repository: SubscriptionStagingPort,
        unit_of_work: UnitOfWork,
        outbox: SubscriptionOutboxStager | None = None,
    ) -> None:
        """
        注入无提交仓储和事务所有者。
        """
        self._repository = repository
        self._unit_of_work = unit_of_work
        self._outbox = outbox

    def execute(
        self,
        identity: SubscriptionIdentity,
        payload: SubscriptionPatch,
        username: Optional[str] = None,
        after_commit: Optional[AfterCommitEffect] = None,
        notification: Mapping[str, JsonData] | None = None,
        occurrence_id: Optional[str] = None,
    ) -> Tuple[int, str]:
        """
        执行同步新增；事务失败回滚，提交后副作用失败不反向回滚。
        """
        try:
            staged = self._repository.stage_add(identity, payload, username)
            if staged.created:
                if self._outbox:
                    now = datetime.now(timezone.utc)
                    for intent in _subscribe_added_intents(
                        staged.subscribe_id,
                        payload.to_payload(),
                        username,
                        notification,
                        occurrence_id=occurrence_id,
                    ):
                        self._outbox.stage(intent, now)
                self._unit_of_work.commit()
        except Exception:
            self._unit_of_work.rollback()
            raise
        if staged.subscribe_id and after_commit:
            after_commit(staged.subscribe_id)
        return staged.subscribe_id, staged.message


class AsyncCreateSubscriptionCommand:
    """
    暂存并提交一条异步订阅，事务成功后才把结果交给副作用调用方。
    """

    def __init__(
        self,
        repository: SubscriptionStagingPort,
        unit_of_work: AsyncUnitOfWork,
        outbox: AsyncSubscriptionOutboxStager | None = None,
    ) -> None:
        """
        注入无提交异步仓储和事务所有者。
        """
        self._repository = repository
        self._unit_of_work = unit_of_work
        self._outbox = outbox

    async def execute(
        self,
        identity: SubscriptionIdentity,
        payload: SubscriptionPatch,
        username: Optional[str] = None,
        after_commit: Optional[AsyncAfterCommitEffect] = None,
        notification: Mapping[str, JsonData] | None = None,
        occurrence_id: Optional[str] = None,
    ) -> Tuple[int, str]:
        """
        执行异步新增；事务失败回滚，提交后副作用失败不反向回滚。
        """
        try:
            staged = await self._repository.async_stage_add(
                identity,
                payload,
                username,
            )
            if staged.created:
                if self._outbox:
                    now = datetime.now(timezone.utc)
                    for intent in _subscribe_added_intents(
                        staged.subscribe_id,
                        payload.to_payload(),
                        username,
                        notification,
                        occurrence_id=occurrence_id,
                    ):
                        await self._outbox.stage(intent, now)
                await self._unit_of_work.commit()
        except Exception:
            await self._unit_of_work.rollback()
            raise
        if staged.subscribe_id and after_commit:
            await after_commit(staged.subscribe_id)
        return staged.subscribe_id, staged.message


def _subscribe_added_intents(
    subscribe_id: int,
    payload: Mapping[str, JsonData],
    username: str | None,
    notification: Mapping[str, JsonData] | None = None,
    *,
    occurrence_id: Optional[str] = None,
) -> tuple[OutboxIntent, ...]:
    """
    构造订阅新增事件与通知的同事务持久投递意图。
    """
    resolved_occurrence_id = occurrence_id or uuid4().hex
    event_key = subscription_added_event_key(
        subscribe_id,
        payload,
        occurrence_id=resolved_occurrence_id,
    )
    event_payload = {
        "subscribe_id": subscribe_id,
        "idempotency_key": event_key,
        "username": username,
        "mediainfo": dict(payload),
    }
    intents: list[OutboxIntent] = [
        OutboxIntent(
            event_key=event_key,
            topic=SUBSCRIBE_ADDED_TOPIC,
            payload=event_payload,
        ),
    ]
    if notification:
        intents.append(
            OutboxIntent(
                event_key=subscription_added_notification_key(
                    subscribe_id,
                    payload,
                    occurrence_id=resolved_occurrence_id,
                ),
                topic="subscribe.added.notification",
                payload={
                    "idempotency_key": subscription_added_notification_key(
                        subscribe_id,
                        payload,
                        occurrence_id=resolved_occurrence_id,
                    ),
                    "message": dict(notification),
                },
            )
        )
    return tuple(intents)


def _translate(
    mediainfo: MediaInfo,
    kwargs: dict[str, JsonData],
) -> Optional[Tuple[SubscriptionIdentity, SubscriptionPatch, Optional[str]]]:
    """
    把识别结果翻译成查重身份与写入字段。

    :param mediainfo: 识别结果
    :param kwargs: 调用方传入的订阅设置，媒体相关的同名字段会被识别结果覆盖
    :return: (查重身份, 写入字段, 限定用户)；媒体身份不完整时返回 None
    """
    owner_scope = bool(kwargs.pop("owner_scope", False))
    username = kwargs.get("username") if owner_scope else None
    raw_media_source = kwargs.get("media_source")
    requested_media_source = (
        raw_media_source
        if isinstance(raw_media_source, (MediaSource, str))
        else None
    )
    media_source, media_id = resolve_media_identity(
        media=mediainfo,
        media_source=requested_media_source,
        media_id=kwargs.get("media_id"),
    )
    if not media_source or not media_id:
        return None
    raw_season = kwargs.get("season")
    identity = SubscriptionIdentity(
        media_source=MediaSource(media_source),
        media_id=media_id,
        type=mediainfo.type.value if mediainfo.type else None,
        season=raw_season if isinstance(raw_season, int) else None,
        episode_group=mediainfo.episode_group,
    )
    payload = normalize_filter_payload(
        cast(
            dict[str, JsonData],
            normalize_classification_reference_payload(
                kwargs,
                media_type=mediainfo.type,
            ),
        )
    )
    payload.update(
        {
            "name": mediainfo.title,
            "year": mediainfo.year,
            "type": (mediainfo.type.value if mediainfo.type else ""),
            "media_source": str(media_source),
            "media_id": media_id,
            "episode_group": mediainfo.episode_group,
            "poster": mediainfo.get_poster_image(),
            "backdrop": mediainfo.get_backdrop_image(),
            "vote": mediainfo.vote_average,
            "description": mediainfo.overview,
        }
    )
    return identity, SubscriptionPatch(payload), username if isinstance(username, str) else None


def add_subscribe(
    mediainfo: MediaInfo,
    subscribe_oper: SubscriptionWritePort,
    after_commit: Optional[AfterCommitEffect] = None,
    notification: Mapping[str, JsonData] | None = None,
    occurrence_id: Optional[str] = None,
    **kwargs: JsonData,
) -> Tuple[int, str]:
    """
    新增订阅。

    :param mediainfo: 识别结果
    :param subscribe_oper: 调用方显式注入的订阅写入端口
    :param after_commit: 提交后副作用编排
    :param occurrence_id: 本次订阅创建事实的唯一标识，用于避免数据库主键复用造成键冲突
    :param kwargs: 订阅设置；owner_scope 为真时按用户名限定查重范围
    :return: (订阅 ID, 结果说明)；ID 为 0 表示未新增
    """
    translated = _translate(mediainfo, kwargs)
    if translated is None:
        return INCOMPLETE_IDENTITY
    identity, payload, username = translated
    if occurrence_id is None:
        return subscribe_oper.add(
            identity=identity,
            payload=payload,
            username=username,
            after_commit=after_commit,
            notification=notification,
        )
    return subscribe_oper.add(
        identity=identity,
        payload=payload,
        username=username,
        after_commit=after_commit,
        notification=notification,
        occurrence_id=occurrence_id,
    )


async def async_add_subscribe(
    mediainfo: MediaInfo,
    subscribe_oper: SubscriptionWritePort,
    after_commit: Optional[AsyncAfterCommitEffect] = None,
    notification: Mapping[str, JsonData] | None = None,
    occurrence_id: Optional[str] = None,
    **kwargs: JsonData,
) -> Tuple[int, str]:
    """
    异步新增订阅。

    :param mediainfo: 识别结果
    :param subscribe_oper: 调用方显式注入的订阅写入端口
    :param after_commit: 异步提交后副作用编排
    :param occurrence_id: 本次订阅创建事实的唯一标识，用于避免数据库主键复用造成键冲突
    :param kwargs: 订阅设置；owner_scope 为真时按用户名限定查重范围
    :return: (订阅 ID, 结果说明)；ID 为 0 表示未新增
    """
    translated = _translate(mediainfo, kwargs)
    if translated is None:
        return INCOMPLETE_IDENTITY
    identity, payload, username = translated
    if occurrence_id is None:
        return await subscribe_oper.async_add(
            identity=identity,
            payload=payload,
            username=username,
            after_commit=after_commit,
            notification=notification,
        )
    return await subscribe_oper.async_add(
        identity=identity,
        payload=payload,
        username=username,
        after_commit=after_commit,
        notification=notification,
        occurrence_id=occurrence_id,
    )


__all__ = [
    "AfterCommitEffect",
    "AsyncCreateSubscriptionCommand",
    "AsyncAfterCommitEffect",
    "AsyncUnitOfWork",
    "CreateSubscriptionCommand",
    "INCOMPLETE_IDENTITY",
    "UnitOfWork",
    "add_subscribe",
    "async_add_subscribe",
]
