"""
订阅新增、失败与完成通知
"""

from typing import Any, Optional

from app.application.configuration import (
    get_chain_runtime_config_snapshot,
)
from app.application.messaging.message import MessageTemplateHelper
from app.application.subscription.contract import (
    SubscriptionSnapshot,
    subscription_added_event_key,
)
from app.chain.subscribe.context import _SubscribeCreateContext, _SubscribePostCommitContext
from app.chain.subscribe.contract import _SubscribeOwnerBase
from app.domain.context import (
    MediaInfo,
)
from app.domain.meta.metabase import MetaBase
from app.runtime.log import logger
from app.schemas.message import Message as _SchemaMessage
from app.schemas.types import (
    ContentType,
    EventType,
    MediaType,
    MessageType,
)


class SubscribeNotificationOwner(_SubscribeOwnerBase):
    """
    订阅新增、失败与完成通知，作为 SubscribeChain 的单一职责组件。
    """

    @staticmethod
    def _SubscribeChain__subscribe_added_link(mtype: Optional[MediaType]) -> Optional[str]:
        """
        返回订阅类型对应的前端详情入口。

        未指定或其他类型沿用电影订阅入口。
        """
        if mtype == MediaType.TV:
            result: Optional[str] = get_chain_runtime_config_snapshot().television_subscribe_url
            return result
        result = get_chain_runtime_config_snapshot().movie_subscribe_url
        return result

    def _SubscribeChain__post_subscribe_added(
        self,
        subscribe_id: int,
        context: _SubscribePostCommitContext,
    ) -> None:
        """
        同步执行提交后消息、事件与新订阅自动搜索安排。
        """
        if context.notification:
            self.post_message(_SchemaMessage.model_validate(context.notification))
        self.eventmanager.send_event(
            EventType.SubscribeAdded,
            {
                "subscribe_id": subscribe_id,
                "idempotency_key": subscription_added_event_key(
                    subscribe_id,
                    {
                        "media_source": str(context.media_source) if context.media_source else None,
                        "media_id": context.media_id,
                    },
                    occurrence_id=context.occurrence_id,
                ),
                "username": context.username,
                "mediainfo": context.mediainfo.to_dict(),
            },
        )
        try:
            self._SubscribeChain__queue_new_subscription_search(subscribe_id)
        except Exception:
            logger.warning("订阅已保存，但自动搜索暂时没有安排成功，系统会在下一次检查时重试")
            logger.debug("安排订阅自动搜索失败", exc_info=True)

    async def _SubscribeChain__async_post_subscribe_added(
        self,
        subscribe_id: int,
        context: _SubscribePostCommitContext,
    ) -> None:
        """
        异步执行提交后消息、事件与新订阅自动搜索安排。
        """
        if context.notification:
            await self.async_post_message(_SchemaMessage.model_validate(context.notification))
        await self.eventmanager.async_send_event(
            EventType.SubscribeAdded,
            {
                "subscribe_id": subscribe_id,
                "idempotency_key": subscription_added_event_key(
                    subscribe_id,
                    {
                        "media_source": str(context.media_source) if context.media_source else None,
                        "media_id": context.media_id,
                    },
                    occurrence_id=context.occurrence_id,
                ),
                "username": context.username,
                "mediainfo": context.mediainfo.to_dict(),
            },
        )
        try:
            await self._SubscribeChain__async_queue_new_subscription_search(subscribe_id)
        except Exception:
            logger.warning("订阅已保存，但自动搜索暂时没有安排成功，系统会在下一次检查时重试")
            logger.debug("安排订阅自动搜索失败", exc_info=True)

    def _SubscribeChain__build_subscribe_notification(
        self,
        context: _SubscribeCreateContext,
    ) -> Optional[dict[str, Any]]:
        """
        在事务提交前冻结已渲染消息，供即时发送与 outbox 恢复共用。
        """
        if not context.message:
            return None
        assert context.mediainfo is not None
        message = _SchemaMessage(
            channel=context.channel,
            source=context.source,
            mtype=MessageType.Subscribe,
            ctype=ContentType.SubscribeAdded,
            image=context.mediainfo.get_message_image(),
            link=self._SubscribeChain__subscribe_added_link(context.mediainfo.type),
            userid=context.userid,
            username=context.username,
        )
        rendered = (
            MessageTemplateHelper.render(
                message,
                meta=context.metainfo,
                mediainfo=context.mediainfo,
                username=context.username,
            )
            or message
        )
        return rendered.model_dump(mode="json")

    def _SubscribeChain__notify_subscribe_create_failure(
        self,
        context: _SubscribeCreateContext,
        err_msg: str,
    ) -> None:
        """
        同步记录持久化失败，并按旧规则向原用户反馈。
        """
        assert context.mediainfo is not None
        logger.error(f"{context.mediainfo.title_year} {err_msg}")
        if context.exist_ok or not context.message:
            return
        self.post_message(self._SubscribeChain__subscribe_create_failure_message(context, err_msg))

    async def _SubscribeChain__async_notify_subscribe_create_failure(
        self,
        context: _SubscribeCreateContext,
        err_msg: str,
    ) -> None:
        """
        异步记录持久化失败，并按旧规则向原用户反馈。
        """
        assert context.mediainfo is not None
        logger.error(f"{context.mediainfo.title_year} {err_msg}")
        if context.exist_ok or not context.message:
            return
        await self.async_post_message(self._SubscribeChain__subscribe_create_failure_message(context, err_msg))

    @staticmethod
    def _SubscribeChain__subscribe_create_failure_message(
        context: _SubscribeCreateContext,
        err_msg: str,
    ) -> _SchemaMessage:
        """
        构造保持旧标题、图片和接收人字段的订阅失败消息。
        """
        assert context.mediainfo is not None
        return _SchemaMessage(
            channel=context.channel,
            source=context.source,
            mtype=MessageType.Subscribe,
            title=(f"{context.mediainfo.title_year} {context.metainfo.season} 添加订阅失败！"),
            text=err_msg,
            image=context.mediainfo.get_message_image(),
            poster=context.mediainfo.get_poster_image() or None,
            userid=context.userid,
        )

    def _SubscribeChain__build_completion_notification(
        self,
        subscribe: SubscriptionSnapshot,
        mediainfo: MediaInfo,
        meta: MetaBase,
    ) -> _SchemaMessage:
        """
        构造订阅完成通知，保持模板、链接与接收人字段语义。
        """
        msgstr = "订阅" if not subscribe.best_version else "洗版"
        if mediainfo.type == MediaType.TV:
            link = self.runtime_config.television_subscribe_url
        else:
            link = self.runtime_config.movie_subscribe_url

        _completion_message = _SchemaMessage(
            mtype=MessageType.Subscribe,
            ctype=ContentType.SubscribeComplete,
            image=mediainfo.get_message_image(),
            link=link,
            username=subscribe.username,
        )
        _completion_message = (
            MessageTemplateHelper.render(
                _completion_message,
                meta=meta,
                mediainfo=mediainfo,
                msgstr=msgstr,
                username=subscribe.username,
            )
            or _completion_message
        )
        return _completion_message
