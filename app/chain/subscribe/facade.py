"""
订阅 Chain 稳定 Facade。
"""

import threading

from app.application.messaging.subscribe import SubscribeInteractionHandler
from app.application.subscription.execution import SubscriptionExecutionAdmission
from app.chain._interaction import InteractionChainMixin
from app.chain.base import ChainBase
from app.chain.subscribe.completion import SubscribeCompletionOwner
from app.chain.subscribe.create import SubscribeCreateOwner
from app.chain.subscribe.interaction import SubscribeInteractionOwner
from app.chain.subscribe.library import SubscribeLibraryOwner
from app.chain.subscribe.match import SubscribeMatchOwner
from app.chain.subscribe.notify import SubscribeNotificationOwner
from app.chain.subscribe.policy import SubscribePolicyOwner
from app.chain.subscribe.query import SubscribeQueryOwner
from app.chain.subscribe.reconcile import SubscribeReconciliationOwner
from app.chain.subscribe.refresh import SubscribeRefreshOwner
from app.chain.subscribe.search import SubscribeSearchOwner
from app.runtime.events import Event, eventmanager
from app.schemas.types import EventType


class SubscribeChain(
    SubscribeCreateOwner,
    SubscribeSearchOwner,
    SubscribeMatchOwner,
    SubscribeRefreshOwner,
    SubscribeCompletionOwner,
    SubscribeQueryOwner,
    SubscribeInteractionOwner,
    SubscribeNotificationOwner,
    SubscribePolicyOwner,
    SubscribeReconciliationOwner,
    SubscribeLibraryOwner,
    InteractionChainMixin,
    ChainBase,
):
    """
    订阅管理稳定 Facade。

    公开入口和类身份保持不变，具体搜索、匹配、刷新、完成、引用协调与通知
    分别由同名包内的单一职责组件 实现。
    """

    _interaction_handler_type = SubscribeInteractionHandler
    _match_lock = threading.Lock()
    _search_queue_lock = threading.Lock()
    _subscription_execution_admission = SubscriptionExecutionAdmission()
    _SUBSCRIPTION_EXECUTION_TTL = 3600 * 2

    @eventmanager.register(EventType.SiteDeleted)
    def remove_site(self, event: Event) -> None:
        """
        清理被删除站点在订阅侧的引用。
        """
        return self._remove_site(event)

    @eventmanager.register(EventType.ConfigChanged)
    def reconcile_rule_group_references(self, event: Event) -> None:
        """
        配置变更后协调订阅规则组引用。
        """
        return self._reconcile_rule_group_references(event)

    @eventmanager.register(EventType.TransferComplete)
    def sync_library_progress_after_transfer(self, event: Event) -> None:
        """
        整理入库后同步订阅的入库事实。
        """
        return self._sync_library_progress_after_transfer(event)


# 保持旧插件对类模块身份、repr 与序列化路径的观察结果不变。
SubscribeChain.__module__ = "app.chain.subscribe"
