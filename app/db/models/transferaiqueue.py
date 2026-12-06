"""
整理失败 AI 队列：外部 Agent 通过 MCP 拉取、租约认领并回写处理结果的失败整理历史。
"""

from sqlalchemy import Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, get_id_column


class TransferAiQueue(Base):
    """
    每条失败整理历史至多一条队列记录；同一历史再次失败时复用记录并刷新结算版本。
    """

    id = get_id_column()
    # 失败整理历史主键，队列按历史去重。
    history_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # 入队时历史关联的持久整理任务标识；旧历史为空。
    task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 入队时失败回执的结算版本，重新规划用它拒绝陈旧修正。
    settlement_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 队列状态：pending / claimed / resolved / declined / manual_review。
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    # 入队来源：auto（整理失败自动入队）或 manual（用户在通知中手动加入）。
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="auto")
    # 已消耗的处理次数：租约过期未回写或重新规划被拒绝各计一次。
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 当前租约持有者的自报名称，仅用于展示。
    claim_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 当前租约令牌，回写结果时必须原样携带。
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 当前租约到期时间（固定宽度 UTC ISO 字符串）。
    claim_expires_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 最近一次处理动作：replan / skip / manual / expired / superseded。
    last_action: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 最近一次处理说明。
    last_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 最近一次成功回写使用的幂等键。
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 最近一次成功回写的结果快照（JSON 文本），同一幂等键重放时原样返回。
    resolution: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 创建与最近更新时间（固定宽度 UTC ISO 字符串）。
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        UniqueConstraint("history_id", name="uq_transferaiqueue_history_id"),
        Index("ix_transferaiqueue_status", "status"),
    )
