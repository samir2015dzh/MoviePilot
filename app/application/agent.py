"""
MCP 工具面的数据上下文。

外部 Agent 经 MCP 调用宿主工具时，工具只需要实时复核个人密钥用户与读取中心知识；
这些能力由启动组合根构造并注入，工具层不得回退全局 locator。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.application.knowledge import KnowledgeService
from app.application.security.user import ChainUserRepository


@dataclass(frozen=True, slots=True)
class AgentDataContext:
    """
    由启动组合根构造并注入 MCP 工具面的类型化数据能力。

    :param users: 用户身份与权限查询仓储，用于实时复核个人 MCP 密钥用户
    :param knowledge: 由开关控制的中心知识用例，None 表示未启用
    """

    users: ChainUserRepository
    knowledge: KnowledgeService | None = None


__all__ = ["AgentDataContext"]
