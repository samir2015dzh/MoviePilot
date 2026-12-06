"""
MCP 工具面数据上下文的宿主组合根。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.application.agent import AgentDataContext
from app.application.knowledge import KnowledgeService
from app.runtime.settings import get_runtime_setting
from app.schemas.knowledge import AgentKnowledgeConfig
from app.startup.composition.database import build_transactional_user_repository


@dataclass(frozen=True, slots=True)
class AgentComposition:
    """
    保存一个 lifespan 内共享的 MCP 工具数据上下文。

    :param data: 工具数据上下文
    """

    data: AgentDataContext


def _knowledge_config() -> AgentKnowledgeConfig:
    """
    从宿主开关与既有 Server 地址生成每次检索使用的配置快照。

    :return: 未配置独立用户凭据的中心知识读取设置
    """
    return AgentKnowledgeConfig(
        enabled=get_runtime_setting("MCP_KNOWLEDGE_ENABLE", True) is True,
        origin=get_runtime_setting("MP_SERVER_HOST", "") or "",
    )


def compose_agent(*, knowledge: KnowledgeService | None = None) -> AgentComposition:
    """
    构造 MCP 工具使用的用户仓储与中心知识用例。

    :param knowledge: 可选的替代只读知识用例；None 时由组合根装配默认实现
    :return: 工具数据上下文
    """
    if knowledge is None:
        from app.adapters.external.knowledge import KnowledgeClient
        from app.runtime.version import get_app_version

        knowledge = KnowledgeService(_knowledge_config, KnowledgeClient(), get_app_version)
    return AgentComposition(
        data=AgentDataContext(users=build_transactional_user_repository(), knowledge=knowledge),
    )
