"""
整理失败 AI 队列端口的 SQLAlchemy 适配器。

每个方法使用独立短事务；状态变化需要推送 webhook 时，Outbox 意图与队列记录
在同一事务内提交，保证事件不丢失也不在回滚后外发。
"""

import json
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.application.outbox import OutboxIntent
from app.application.transfer.aiqueue import (
    STATUS_CLAIMED,
    STATUS_MANUAL_REVIEW,
    STATUS_PENDING,
    TransferAiQueueClaim,
    TransferAiQueueClaimOutcome,
    TransferAiQueueConflictError,
    TransferAiQueueItem,
    TransferAiQueueNotFoundError,
    TransferAiQueueSettlement,
    dump_resolution,
    resolve_settlement_webhook,
    utc_now_text,
)
from app.db.adapters.outbox import SqlAlchemyOutboxStager
from app.db.base import execute_dml
from app.db.models.transferaiqueue import TransferAiQueue

# 同一历史再次失败（结算版本变化）时可重新激活的终态；人工复核只能由用户手动重新加入。
_REACTIVATABLE_STATUSES = frozenset({"resolved", "declined"})


def _item(model: TransferAiQueue) -> TransferAiQueueItem:
    """
    把 ORM 记录转换为不含租约令牌的只读投影。
    """
    return TransferAiQueueItem(
        id=model.id,
        history_id=model.history_id,
        task_id=model.task_id,
        settlement_revision=model.settlement_revision,
        status=model.status,
        origin=model.origin,
        attempts=int(model.attempts or 0),
        claim_owner=model.claim_owner,
        claim_expires_at=model.claim_expires_at,
        last_action=model.last_action,
        last_message=model.last_message,
        created_at=model.created_at,
        updated_at=model.updated_at,
    )


def _stage(session: Session, intent: Optional[OutboxIntent]) -> None:
    """
    在当前事务中暂存 webhook 意图。
    """
    if intent is not None:
        SqlAlchemyOutboxStager(session).stage(intent, datetime.now(timezone.utc))


class TransactionalTransferAiQueueRepository:
    """
    以短生命周期 Session 实现 AI 队列持久化端口。
    """

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """
        保存由组合根提供的同步会话工厂。
        """
        self._session_factory = session_factory

    def get(self, item_id: int) -> Optional[TransferAiQueueItem]:
        """
        按主键读取条目。
        """
        with self._session_factory() as session:
            model = session.get(TransferAiQueue, item_id)
            return _item(model) if model else None

    def get_by_history(self, history_id: int) -> Optional[TransferAiQueueItem]:
        """
        按失败历史读取条目。
        """
        with self._session_factory() as session:
            model = session.scalars(
                select(TransferAiQueue).where(TransferAiQueue.history_id == history_id)
            ).first()
            return _item(model) if model else None

    def list_items(
        self, *, statuses: tuple[str, ...], since: Optional[int], limit: int,
    ) -> list[TransferAiQueueItem]:
        """
        按主键升序列出指定状态的条目。
        """
        with self._session_factory() as session:
            query = select(TransferAiQueue)
            if statuses:
                query = query.where(TransferAiQueue.status.in_(statuses))
            if since is not None:
                query = query.where(TransferAiQueue.id > since)
            models = session.scalars(query.order_by(TransferAiQueue.id.asc()).limit(limit)).all()
            return [_item(model) for model in models]

    def enqueue(
        self, *, history_id: int, task_id: Optional[str], settlement_revision: Optional[int],
        origin: str, now: str, webhook: Optional[Callable[[TransferAiQueueItem], OutboxIntent]],
    ) -> tuple[TransferAiQueueItem, bool]:
        """
        新建条目，或在历史再次失败、用户手动重新加入时重新激活已有条目。

        :return: 条目与本次是否新建或重新激活
        """
        for _ in range(2):
            with self._session_factory() as session:
                model = session.scalars(
                    select(TransferAiQueue).where(TransferAiQueue.history_id == history_id)
                ).first()
                activated = False
                if model is None:
                    model = TransferAiQueue(
                        history_id=history_id, task_id=task_id, settlement_revision=settlement_revision,
                        status=STATUS_PENDING, origin=origin, attempts=0, created_at=now, updated_at=now,
                    )
                    session.add(model)
                    activated = True
                elif model.status not in {STATUS_PENDING, STATUS_CLAIMED}:
                    revision_changed = model.settlement_revision != settlement_revision
                    if origin == "manual" or (revision_changed and model.status in _REACTIVATABLE_STATUSES):
                        if origin == "manual":
                            model.attempts = 0
                        model.status = STATUS_PENDING
                        model.origin = origin
                        model.task_id = task_id
                        model.settlement_revision = settlement_revision
                        model.claim_owner = model.claim_token = model.claim_expires_at = None
                        model.idempotency_key = model.resolution = None
                        model.updated_at = now
                        activated = True
                try:
                    session.flush()
                    item = _item(model)
                    if activated and webhook is not None:
                        _stage(session, webhook(item))
                    session.commit()
                    return item, activated
                except IntegrityError:
                    # 并发入队同一历史时唯一约束冲突，重读已提交记录。
                    session.rollback()
        raise TransferAiQueueConflictError("AI 队列入队冲突，请稍后重试")

    def claim(
        self, *, item_id: Optional[int], limit: int, owner: Optional[str], lease_seconds: int,
        max_attempts: int, now: datetime,
        webhook: Optional[Callable[[TransferAiQueueItem], OutboxIntent]],
    ) -> TransferAiQueueClaimOutcome:
        """
        认领待处理或租约已过期的条目；过期租约计一次处理次数，超限转人工复核。

        :raises TransferAiQueueNotFoundError: 指定条目不存在
        :raises TransferAiQueueConflictError: 指定条目已被认领或状态不可认领
        """
        now_text = utc_now_text(now)
        expires_text = utc_now_text(now + timedelta(seconds=lease_seconds))
        claimed: list[TransferAiQueueClaim] = []
        escalated: list[TransferAiQueueItem] = []
        with self._session_factory() as session:
            available = or_(
                TransferAiQueue.status == STATUS_PENDING,
                (TransferAiQueue.status == STATUS_CLAIMED) & (TransferAiQueue.claim_expires_at < now_text),
            )
            if item_id is not None:
                model = session.get(TransferAiQueue, item_id)
                if model is None:
                    raise TransferAiQueueNotFoundError(f"AI 队列条目 #{item_id} 不存在")
                if model.status == STATUS_CLAIMED and (model.claim_expires_at or "") >= now_text:
                    raise TransferAiQueueConflictError(f"AI 队列条目 #{item_id} 已被认领")
                if model.status not in {STATUS_PENDING, STATUS_CLAIMED}:
                    raise TransferAiQueueConflictError(f"AI 队列条目 #{item_id} 当前状态为 {model.status}，不可认领")
                candidates = [model]
            else:
                candidates = list(session.scalars(
                    select(TransferAiQueue).where(available).order_by(TransferAiQueue.id.asc()).limit(limit)
                ).all())
            for model in candidates:
                expired = model.status == STATUS_CLAIMED
                attempts = int(model.attempts or 0) + (1 if expired else 0)
                values: dict[str, Any] = {"attempts": attempts, "updated_at": now_text}
                if expired:
                    values.update(last_action="expired", last_message="租约到期未回写结果")
                if attempts >= max_attempts:
                    values.update(
                        status=STATUS_MANUAL_REVIEW, claim_owner=None, claim_token=None, claim_expires_at=None,
                        last_message="处理次数已达上限，转人工复核",
                    )
                    token = None
                else:
                    token = secrets.token_urlsafe(24)
                    values.update(
                        status=STATUS_CLAIMED, claim_owner=(owner or "")[:64] or None,
                        claim_token=token, claim_expires_at=expires_text,
                    )
                # 以读取时的状态与租约做条件更新，拒绝并发认领者覆盖。
                changed = execute_dml(
                    session,
                    update(TransferAiQueue).where(
                        TransferAiQueue.id == model.id,
                        TransferAiQueue.status == model.status,
                        TransferAiQueue.updated_at == model.updated_at,
                    ).values(**values),
                )
                if not changed:
                    if item_id is not None:
                        raise TransferAiQueueConflictError(f"AI 队列条目 #{item_id} 已被认领")
                    continue
                session.flush()
                session.refresh(model)
                item = _item(model)
                if token is None:
                    escalated.append(item)
                    if webhook is not None:
                        _stage(session, webhook(item))
                else:
                    claimed.append(TransferAiQueueClaim(item=item, claim_token=token))
            session.commit()
        return TransferAiQueueClaimOutcome(claimed=tuple(claimed), escalated=tuple(escalated))

    def replay(self, item_id: int, idempotency_key: str) -> Optional[dict[str, Any]]:
        """
        返回同一幂等键已保存的回写结果。
        """
        with self._session_factory() as session:
            model = session.get(TransferAiQueue, item_id)
            if model is None or not model.resolution or model.idempotency_key != idempotency_key:
                return None
            try:
                stored = json.loads(model.resolution)
            except ValueError:
                return None
            return stored if isinstance(stored, dict) else None

    def settle(
        self, *, item_id: int, claim_token: str, idempotency_key: str,
        settlement: TransferAiQueueSettlement, resolution: Callable[[TransferAiQueueItem], dict[str, Any]],
        now: str,
    ) -> dict[str, Any]:
        """
        校验租约令牌后写入新状态、幂等快照与 webhook 意图。

        :raises TransferAiQueueConflictError: 租约令牌不匹配或条目已不在认领状态
        """
        with self._session_factory() as session:
            model = session.get(TransferAiQueue, item_id)
            if model is None:
                raise TransferAiQueueNotFoundError(f"AI 队列条目 #{item_id} 不存在")
            if model.status != STATUS_CLAIMED or not secrets.compare_digest(
                str(model.claim_token or ""), str(claim_token or "")
            ):
                raise TransferAiQueueConflictError("租约令牌无效或租约已被他人接管，请重新认领")
            model.status = settlement.status
            model.attempts = int(model.attempts or 0) + settlement.attempts_increment
            model.last_action = settlement.action
            model.last_message = settlement.message
            model.claim_owner = model.claim_token = model.claim_expires_at = None
            model.updated_at = now
            session.flush()
            item = _item(model)
            result = resolution(item)
            model.idempotency_key = idempotency_key
            model.resolution = dump_resolution(result)
            _stage(session, resolve_settlement_webhook(settlement, item))
            session.commit()
            return result


__all__ = ["TransactionalTransferAiQueueRepository"]
