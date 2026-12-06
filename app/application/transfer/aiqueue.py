"""
整理失败 AI 队列：失败整理入队、外部 Agent 租约认领与幂等回写。

队列只保存待处理的失败历史和租约状态，修正动作复用持久整理任务的
``request_replan``（与 ``transfer.history.replan`` 同一路径），不引入 LLM 依赖。
处理次数超过失败重试上限时转入人工复核，并通过 Outbox 推送 webhook 事件。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Protocol

from app.application.history import TransferHistoryRepository, TransferHistorySnapshot
from app.application.history.retry import max_failed_retries
from app.application.outbox import OutboxIntent
from app.application.transfer.execution import (
    TransferExecutionCommand,
    TransferExecutionConflictError,
    TransferExecutionRepository,
)
from app.application.transfer.recovery import ai_takeover_rejection

# 队列状态。
STATUS_PENDING = "pending"
STATUS_CLAIMED = "claimed"
STATUS_RESOLVED = "resolved"
STATUS_DECLINED = "declined"
STATUS_MANUAL_REVIEW = "manual_review"
TRANSFER_AI_QUEUE_STATUSES = (
    STATUS_PENDING,
    STATUS_CLAIMED,
    STATUS_RESOLVED,
    STATUS_DECLINED,
    STATUS_MANUAL_REVIEW,
)
ACTIVE_STATUSES = frozenset({STATUS_PENDING, STATUS_CLAIMED})
# 回写动作。
ACTION_REPLAN = "replan"
ACTION_SKIP = "skip"
ACTION_MANUAL = "manual"
RESOLVE_ACTIONS = (ACTION_REPLAN, ACTION_SKIP, ACTION_MANUAL)
# 认领租约秒数：默认 15 分钟，可由调用方在区间内调整。
DEFAULT_LEASE_SECONDS = 900
MIN_LEASE_SECONDS = 60
MAX_LEASE_SECONDS = 3600
# 出站 webhook 的 Outbox 主题与事件名。
WEBHOOK_DELIVERY_TOPIC = "webhook.delivery"
WEBHOOK_EVENT_TRANSFER_FAILED = "transfer.failed"
WEBHOOK_EVENT_AI_QUEUE_ENQUEUED = "transfer.ai_queue.enqueued"
WEBHOOK_EVENT_AI_QUEUE_MANUAL_REVIEW = "transfer.ai_queue.manual_review"
# 记录审计身份。
REPLAN_REQUESTED_BY = "transfer_ai_queue"


def utc_now_text(now: Optional[datetime] = None) -> str:
    """
    返回固定宽度 UTC ISO 时间文本，便于字符串比较。

    :param now: 指定时间；为空时取当前时间
    :return: 形如 2026-01-01T00:00:00.000000+00:00 的时间文本
    """
    value = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return value.isoformat(timespec="microseconds")


def build_webhook_intent(event: str, event_key: str, data: dict[str, Any]) -> OutboxIntent:
    """
    构造一条出站 webhook 投递意图；URL 与密钥在投递时读取，不写入载荷。

    :param event: webhook 事件名
    :param event_key: 业务事件稳定键，作为投递幂等标识
    :param data: 已脱敏的事件数据
    :return: 可暂存到 Outbox 的意图
    """
    return OutboxIntent(
        event_key=f"webhook:{event_key}",
        topic=WEBHOOK_DELIVERY_TOPIC,
        payload={"event": event, "delivery_id": event_key, "occurred_at": utc_now_text(), "data": data},
    )


class TransferAiQueueError(RuntimeError):
    """
    队列操作被拒绝的基类，消息可直接展示给调用方。
    """


class TransferAiQueueNotFoundError(TransferAiQueueError):
    """
    指定的队列条目不存在。
    """


class TransferAiQueueConflictError(TransferAiQueueError):
    """
    条目已被其他调用方认领、租约失效或状态不允许当前操作。
    """


@dataclass(frozen=True, slots=True)
class TransferAiQueueItem:
    """
    队列条目的只读投影；不包含租约令牌。

    :param id: 队列条目主键
    :param history_id: 失败整理历史主键
    :param task_id: 关联持久整理任务；旧历史为空
    :param settlement_revision: 入队时失败回执的结算版本
    :param status: 队列状态
    :param origin: 入队来源 auto/manual
    :param attempts: 已消耗处理次数
    :param claim_owner: 当前租约持有者自报名称
    :param claim_expires_at: 当前租约到期时间
    :param last_action: 最近一次处理动作
    :param last_message: 最近一次处理说明
    :param created_at: 入队时间
    :param updated_at: 最近更新时间
    """

    id: int
    history_id: int
    task_id: Optional[str]
    settlement_revision: Optional[int]
    status: str
    origin: str
    attempts: int
    claim_owner: Optional[str]
    claim_expires_at: Optional[str]
    last_action: Optional[str]
    last_message: Optional[str]
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        """
        转换为 API 响应字典。
        """
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TransferAiQueueClaim:
    """
    一次成功认领：条目投影与回写时必须携带的租约令牌。

    :param item: 已认领条目
    :param claim_token: 租约令牌
    """

    item: TransferAiQueueItem
    claim_token: str


@dataclass(frozen=True, slots=True)
class TransferAiQueueEnqueueResult:
    """
    入队结果。

    :param item: 入队后的条目；被拒绝时为空
    :param queued: 条目当前是否处于待处理或已认领状态
    :param created: 本次是否新建或重新激活了条目
    :param message: 结果说明
    """

    item: Optional[TransferAiQueueItem]
    queued: bool
    created: bool
    message: str


@dataclass(frozen=True, slots=True)
class TransferAiQueueSettlement:
    """
    回写时要原子写入的状态变化。

    :param status: 新状态
    :param action: 本次动作
    :param message: 处理说明
    :param attempts_increment: 处理次数增量
    :param webhook: 写入后按最新条目构造、需同事务暂存的 webhook 意图
    """

    status: str
    action: str
    message: str
    attempts_increment: int = 0
    webhook: Optional[Callable[[TransferAiQueueItem], OutboxIntent]] = None


@dataclass(frozen=True, slots=True)
class TransferAiQueueClaimOutcome:
    """
    仓储认领结果。

    :param claimed: 成功认领的条目
    :param escalated: 因处理次数超限转入人工复核的条目
    """

    claimed: tuple[TransferAiQueueClaim, ...] = ()
    escalated: tuple[TransferAiQueueItem, ...] = ()


class TransferAiQueueRepository(Protocol):
    """
    队列持久化端口；每个方法自带短事务，并在同一事务中暂存 webhook 意图。
    """

    def get(self, item_id: int) -> Optional[TransferAiQueueItem]:
        """
        按主键读取条目。
        """
        ...

    def get_by_history(self, history_id: int) -> Optional[TransferAiQueueItem]:
        """
        按失败历史读取条目。
        """
        ...

    def list_items(
        self, *, statuses: tuple[str, ...], since: Optional[int], limit: int,
    ) -> list[TransferAiQueueItem]:
        """
        按主键升序列出指定状态的条目，``since`` 为排他游标。
        """
        ...

    def enqueue(
        self, *, history_id: int, task_id: Optional[str], settlement_revision: Optional[int],
        origin: str, now: str, webhook: Optional[Callable[[TransferAiQueueItem], OutboxIntent]],
    ) -> tuple[TransferAiQueueItem, bool]:
        """
        新建或按规则重新激活条目，返回条目与是否激活。
        """
        ...

    def claim(
        self, *, item_id: Optional[int], limit: int, owner: Optional[str], lease_seconds: int,
        max_attempts: int, now: datetime,
        webhook: Optional[Callable[[TransferAiQueueItem], OutboxIntent]],
    ) -> TransferAiQueueClaimOutcome:
        """
        原子认领待处理或租约过期的条目，超限条目转人工复核。
        """
        ...

    def replay(self, item_id: int, idempotency_key: str) -> Optional[dict[str, Any]]:
        """
        返回同一幂等键已记录的回写结果；没有记录时返回 None。
        """
        ...

    def settle(
        self, *, item_id: int, claim_token: str, idempotency_key: str,
        settlement: TransferAiQueueSettlement, resolution: Callable[[TransferAiQueueItem], dict[str, Any]],
        now: str,
    ) -> dict[str, Any]:
        """
        校验租约后原子写入回写结果，并保存幂等结果快照。
        """
        ...


@dataclass(frozen=True, slots=True)
class TransferAiQueueReplan:
    """
    经外部 Agent 核实后的媒体身份修正，与 ``transfer.history.replan`` 参数一致。

    :param settlement_revision: 认领时条目的结算版本
    :param media_source: 媒体来源
    :param media_id: 来源原生标识
    :param media_type: 电影或电视剧
    :param season: 修正后的季号
    :param episode: 修正后的单集集号
    """

    settlement_revision: int
    media_source: str
    media_id: str
    media_type: str
    season: Optional[int] = None
    episode: Optional[int] = None


@dataclass(slots=True)
class TransferAiQueueService:
    """
    队列用例：入队资格判断、认领、回写与上下文组装。

    :param repository: 队列持久化端口
    :param history_repository: 整理历史查询端口
    :param execution_repository: 持久整理任务端口，用于资格校验与重新规划
    :param webhook_enabled: 当前是否配置了出站 webhook
    :param max_attempts: 处理次数上限；为空时沿用失败重试上限
    """

    repository: TransferAiQueueRepository
    history_repository: TransferHistoryRepository
    execution_repository: TransferExecutionRepository
    webhook_enabled: Callable[[], bool] = field(default=lambda: False)
    max_attempts: Optional[Callable[[], int]] = None

    def _max_attempts(self) -> int:
        """
        返回处理次数上限。
        """
        return max(1, (self.max_attempts or max_failed_retries)())

    def _webhook_factory(self, event: str) -> Optional[Callable[[TransferAiQueueItem], OutboxIntent]]:
        """
        在配置了 webhook 时返回条目到投递意图的构造函数。
        """
        if not self.webhook_enabled():
            return None

        def build(item: TransferAiQueueItem) -> OutboxIntent:
            """
            用条目当前状态构造事件；幂等键绑定条目、状态与更新时间。
            """
            return build_webhook_intent(
                event,
                f"{event}:{item.id}:{item.settlement_revision}:{item.updated_at}",
                self.describe(item),
            )

        return build

    def describe(self, item: TransferAiQueueItem) -> dict[str, Any]:
        """
        组装条目与失败历史上下文，供列表、认领响应与 webhook 使用。

        :param item: 队列条目
        :return: 条目字段加 ``history`` 上下文与剩余重试预算
        """
        history = self.history_repository.get(item.history_id)
        payload = item.to_dict()
        payload["max_attempts"] = self._max_attempts()
        payload["history"] = _history_context(history) if history else None
        if history is not None:
            payload["remaining_retry_budget"] = max(0, max_failed_retries() - int(history.retry_count or 0))
        return payload

    def enqueue(self, history_id: int, *, origin: str = "auto") -> TransferAiQueueEnqueueResult:
        """
        将失败整理历史加入队列；任务状态不允许外部接管时拒绝。

        :param history_id: 失败整理历史主键
        :param origin: auto（自动）或 manual（用户手动）
        :return: 入队结果
        """
        history = self.history_repository.get(history_id)
        if history is None:
            return TransferAiQueueEnqueueResult(None, False, False, f"整理记录 #{history_id} 不存在")
        if history.status:
            return TransferAiQueueEnqueueResult(None, False, False, f"整理记录 #{history_id} 已成功，无需处理")
        task_id = history.transfer_task_id
        rejection = ai_takeover_rejection(
            history_id=history_id, task_id=task_id, repository=self.execution_repository,
        )
        if rejection:
            return TransferAiQueueEnqueueResult(None, False, False, rejection)
        item, activated = self.repository.enqueue(
            history_id=history_id, task_id=task_id,
            settlement_revision=history.transfer_settlement_revision, origin=origin,
            now=utc_now_text(), webhook=self._webhook_factory(WEBHOOK_EVENT_AI_QUEUE_ENQUEUED),
        )
        queued = item.status in ACTIVE_STATUSES
        if queued:
            message = f"整理记录 #{history_id} 已进入 AI 队列"
        elif item.status == STATUS_MANUAL_REVIEW:
            message = f"整理记录 #{history_id} 已转人工复核"
        else:
            message = f"整理记录 #{history_id} 已由 AI 队列处理（{item.status}）"
        return TransferAiQueueEnqueueResult(item, queued, activated, message)

    def list_items(
        self, *, statuses: tuple[str, ...] = (STATUS_PENDING,), since: Optional[int] = None, limit: int = 20,
    ) -> list[dict[str, Any]]:
        """
        列出队列条目及上下文。

        :param statuses: 需要的状态集合
        :param since: 排他主键游标
        :param limit: 最多返回条数
        :return: 条目上下文列表
        """
        items = self.repository.list_items(statuses=statuses, since=since, limit=limit)
        return [self.describe(item) for item in items]

    def _require_item(self, history_id: int) -> TransferAiQueueItem:
        """
        按失败历史读取队列条目，不存在时抛出未找到。
        """
        item = self.repository.get_by_history(history_id)
        if item is None:
            raise TransferAiQueueNotFoundError(f"整理记录 #{history_id} 不在 AI 队列中")
        return item

    def claim(
        self, history_id: int, *, owner: Optional[str] = None, lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> dict[str, Any]:
        """
        以租约认领一条队列条目，并登记一次身份修正授权供后续 replan 消费。

        租约过期后被重新认领计一次处理次数，超过上限时转人工复核；任务已不可接管
        （已在重试、待人工确认或历史已变化）时条目结为 superseded。

        :param history_id: 失败整理历史主键
        :param owner: 调用方自报名称
        :param lease_seconds: 租约秒数，限制在 60–3600
        :return: 条目上下文与 ``claim_token``
        :raises TransferAiQueueNotFoundError: 历史不在队列中
        :raises TransferAiQueueConflictError: 已被他人认领、状态不可认领或已转人工复核
        """
        item = self._require_item(history_id)
        outcome = self.repository.claim(
            item_id=item.id, limit=1, owner=owner,
            lease_seconds=max(MIN_LEASE_SECONDS, min(MAX_LEASE_SECONDS, lease_seconds)),
            max_attempts=self._max_attempts(), now=datetime.now(timezone.utc),
            webhook=self._webhook_factory(WEBHOOK_EVENT_AI_QUEUE_MANUAL_REVIEW),
        )
        if not outcome.claimed:
            raise TransferAiQueueConflictError(f"整理记录 #{history_id} 处理次数已达上限，已转人工复核")
        claim = outcome.claimed[0]
        claimed = claim.item
        rejection = ai_takeover_rejection(
            history_id=claimed.history_id, task_id=claimed.task_id, repository=self.execution_repository,
        )
        if rejection:
            self.repository.settle(
                item_id=claimed.id, claim_token=claim.claim_token,
                idempotency_key=f"superseded:{claim.claim_token}",
                settlement=TransferAiQueueSettlement(STATUS_RESOLVED, "superseded", rejection),
                resolution=lambda settled: {"item": settled.to_dict(), "accepted": False, "message": rejection},
                now=utc_now_text(),
            )
            raise TransferAiQueueConflictError(f"整理任务已不可由 AI 队列处理：{rejection}")
        if claimed.task_id and claimed.settlement_revision:
            TransferExecutionCommand(self.execution_repository).grant_manual_identity_authorization(
                history_id=claimed.history_id, task_id=claimed.task_id,
                settlement_revision=claimed.settlement_revision,
            )
        return {**self.describe(claimed), "claim_token": claim.claim_token}

    def resolve(
        self, history_id: int, *, claim_token: str, idempotency_key: str, action: str,
        note: Optional[str] = None, replan: Optional[TransferAiQueueReplan] = None,
    ) -> dict[str, Any]:
        """
        回写处理结果：replan 复用持久任务重新规划，skip 标记放弃，manual 转人工复核。

        同一幂等键重复提交时原样返回首次结果；重新规划被拒绝计一次处理次数，超限转人工复核。

        :param history_id: 失败整理历史主键
        :param claim_token: 认领时返回的租约令牌
        :param idempotency_key: 调用方生成的幂等键
        :param action: replan / skip / manual
        :param note: 处理说明
        :param replan: action 为 replan 时的媒体身份修正
        :return: ``item``、``action``、``accepted``、``message`` 组成的结果
        :raises TransferAiQueueNotFoundError: 历史不在队列中
        :raises TransferAiQueueConflictError: 租约无效、版本变化或参数不完整
        """
        if action not in RESOLVE_ACTIONS:
            raise TransferAiQueueConflictError(f"不支持的处理动作：{action}")
        item = self._require_item(history_id)
        replayed = self.repository.replay(item.id, idempotency_key)
        if replayed is not None:
            return {**replayed, "replayed": True}
        if item.status != STATUS_CLAIMED:
            raise TransferAiQueueConflictError("条目未处于认领状态，请重新认领")
        settlement = self._settlement_for(item, action, note, replan)
        accepted = settlement.status == STATUS_RESOLVED if action == ACTION_REPLAN else True

        def resolution(settled: TransferAiQueueItem) -> dict[str, Any]:
            """
            回写成功后的稳定结果，同时作为幂等快照保存。
            """
            return {
                "item": settled.to_dict(),
                "action": action,
                "accepted": accepted,
                "message": settlement.message,
            }

        return self.repository.settle(
            item_id=item.id, claim_token=claim_token, idempotency_key=idempotency_key,
            settlement=settlement, resolution=resolution, now=utc_now_text(),
        )

    def _settlement_for(
        self, item: TransferAiQueueItem, action: str, note: Optional[str],
        replan: Optional[TransferAiQueueReplan],
    ) -> TransferAiQueueSettlement:
        """
        把回写动作转换为状态变化；replan 在此调用持久任务重新规划。
        """
        manual_webhook = self._webhook_factory(WEBHOOK_EVENT_AI_QUEUE_MANUAL_REVIEW)
        if action == ACTION_SKIP:
            return TransferAiQueueSettlement(STATUS_DECLINED, ACTION_SKIP, note or "外部 Agent 放弃处理")
        if action == ACTION_MANUAL:
            return TransferAiQueueSettlement(
                STATUS_MANUAL_REVIEW, ACTION_MANUAL, note or "外部 Agent 请求人工复核",
                webhook=manual_webhook,
            )
        if replan is None:
            raise TransferAiQueueConflictError("replan 动作需要提供 settlement_revision、media_source、media_id 与 media_type")
        if not item.task_id or item.settlement_revision is None:
            raise TransferAiQueueConflictError("旧整理历史没有持久任务，不能自动重新规划，请改用 manual")
        if replan.settlement_revision != item.settlement_revision:
            raise TransferAiQueueConflictError("整理历史结算版本已变化，请重新认领")
        try:
            result = TransferExecutionCommand(self.execution_repository).request_replan(
                history_id=item.history_id, task_id=item.task_id,
                settlement_revision=replan.settlement_revision, media_source=replan.media_source,
                media_id=replan.media_id, media_type=replan.media_type,
                season=replan.season, episode=replan.episode, requested_by=REPLAN_REQUESTED_BY,
            )
            accepted, message = result.accepted, result.message
        except (TransferExecutionConflictError, ValueError) as error:
            accepted, message = False, str(error)
        if accepted:
            return TransferAiQueueSettlement(STATUS_RESOLVED, ACTION_REPLAN, note or message or "已提交重新规划")
        if item.attempts + 1 >= self._max_attempts():
            return TransferAiQueueSettlement(
                STATUS_MANUAL_REVIEW, ACTION_REPLAN, f"重新规划被拒绝且处理次数已达上限：{message}",
                attempts_increment=1, webhook=manual_webhook,
            )
        return TransferAiQueueSettlement(
            STATUS_PENDING, ACTION_REPLAN, f"重新规划被拒绝：{message}", attempts_increment=1,
        )


def resolve_settlement_webhook(
    settlement: TransferAiQueueSettlement, item: TransferAiQueueItem,
) -> Optional[OutboxIntent]:
    """
    供仓储在写入新状态后取得最终 webhook 意图。

    :param settlement: 回写状态变化
    :param item: 写入后的条目
    :return: 需要暂存的意图；没有时为 None
    """
    return settlement.webhook(item) if settlement.webhook else None


def _history_context(history: TransferHistorySnapshot) -> dict[str, Any]:
    """
    提取外部 Agent 判断失败原因所需的历史字段，不含文件清单等大字段。
    """
    return {
        "id": history.id,
        "transfer_task_id": history.transfer_task_id,
        "transfer_settlement_revision": history.transfer_settlement_revision,
        "title": history.title,
        "year": history.year,
        "type": history.type,
        "category": history.category,
        "seasons": history.seasons,
        "episodes": history.episodes,
        "media_source": history.media_source.value if history.media_source else None,
        "media_id": history.media_id,
        "src": history.src,
        "src_storage": history.src_storage,
        "dest": history.dest,
        "dest_storage": history.dest_storage,
        "mode": history.mode,
        "downloader": history.downloader,
        "download_hash": history.download_hash,
        "errmsg": history.errmsg,
        "failure_stage": history.failure_stage,
        "retry_count": history.retry_count,
        "auto_paused": history.auto_paused,
        "date": history.date,
    }


def _snapshot_section(payload: dict[str, Any], key: str) -> dict[str, Any]:
    """
    读取快照中的对象分段；缺失或类型不符时返回空字典。
    """
    value = payload.get(key)
    return value if isinstance(value, dict) else {}


def transfer_failed_webhook_data(payload: dict[str, Any]) -> dict[str, Any]:
    """
    从 TransferFailed 的 Outbox 快照中提取 webhook 数据，只保留定位与原因字段。

    :param payload: TransferFailed 事件的持久化快照
    :return: 可公开投递的事件数据
    """
    fileitem = _snapshot_section(payload, "fileitem")
    meta = _snapshot_section(payload, "meta")
    mediainfo = _snapshot_section(payload, "mediainfo")
    transferinfo = _snapshot_section(payload, "transferinfo")
    media_type = mediainfo.get("type")
    return {
        "history_id": payload.get("transfer_history_id"),
        "download_hash": payload.get("download_hash"),
        "downloader": payload.get("downloader"),
        "file": {
            "storage": fileitem.get("storage"),
            "path": fileitem.get("path"),
            "name": fileitem.get("name"),
            "size": fileitem.get("size"),
        },
        "media": {
            "title": mediainfo.get("title") or meta.get("name"),
            "year": mediainfo.get("year") or meta.get("year"),
            "type": media_type if isinstance(media_type, str) else None,
            "tmdb_id": mediainfo.get("tmdb_id"),
            "douban_id": mediainfo.get("douban_id"),
            "season_episode": meta.get("season_episode"),
        },
        "error": transferinfo.get("message"),
        "failure_stage": transferinfo.get("failure_stage"),
    }


def dump_resolution(resolution: dict[str, Any]) -> str:
    """
    把回写结果序列化为幂等快照文本。
    """
    return json.dumps(resolution, ensure_ascii=False, sort_keys=True, default=str)


__all__ = [
    "ACTION_MANUAL",
    "ACTION_REPLAN",
    "ACTION_SKIP",
    "ACTIVE_STATUSES",
    "DEFAULT_LEASE_SECONDS",
    "MAX_LEASE_SECONDS",
    "MIN_LEASE_SECONDS",
    "RESOLVE_ACTIONS",
    "STATUS_CLAIMED",
    "STATUS_DECLINED",
    "STATUS_MANUAL_REVIEW",
    "STATUS_PENDING",
    "STATUS_RESOLVED",
    "TRANSFER_AI_QUEUE_STATUSES",
    "TransferAiQueueClaim",
    "TransferAiQueueClaimOutcome",
    "TransferAiQueueConflictError",
    "TransferAiQueueEnqueueResult",
    "TransferAiQueueError",
    "TransferAiQueueItem",
    "TransferAiQueueNotFoundError",
    "TransferAiQueueReplan",
    "TransferAiQueueRepository",
    "TransferAiQueueService",
    "TransferAiQueueSettlement",
    "WEBHOOK_DELIVERY_TOPIC",
    "WEBHOOK_EVENT_AI_QUEUE_ENQUEUED",
    "WEBHOOK_EVENT_AI_QUEUE_MANUAL_REVIEW",
    "WEBHOOK_EVENT_TRANSFER_FAILED",
    "build_webhook_intent",
    "dump_resolution",
    "resolve_settlement_webhook",
    "transfer_failed_webhook_data",
    "utc_now_text",
]
