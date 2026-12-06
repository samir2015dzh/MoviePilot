"""
MCP 工具面的进程级生命周期。

外部 Agent 通过 MCP 调用的宿主工具使用受控阻塞线程池执行同步调用；本模块负责
在每个 lifespan 绑定工具数据上下文、重新开放线程池，并在关闭时有限等待收敛。
"""

from app.application.agent import AgentDataContext
from app.runtime.log import logger

# 关闭时等待工具阻塞调用收敛的最长秒数。
MCP_TOOL_BLOCKING_SHUTDOWN_TIMEOUT_SECONDS = 10.0


def start_mcp_tools(data: AgentDataContext) -> None:
    """
    绑定当前 lifespan 的工具数据上下文，并重新开放工具阻塞线程池。

    :param data: 组合根构造的工具数据上下文
    """
    from app.agent.tools.base import reopen_blocking_executors
    from app.agent.tools.manager import moviepilot_tool_manager

    if not reopen_blocking_executors():
        logger.warning("上一生命周期的 MCP 工具阻塞调用尚未收敛，暂不重新开放线程池")
    moviepilot_tool_manager.set_data_context(data)


def reset_mcp_tools() -> None:
    """
    撤销工具管理器持有的数据上下文与目录快照。
    """
    from app.agent.tools.manager import moviepilot_tool_manager

    moviepilot_tool_manager.reset_data_context()


async def stop_mcp_tools() -> bool:
    """
    封住新的工具阻塞调用并有限等待已提交调用收敛。

    :return: 全部收敛时为 True
    """
    from app.agent.tools.base import close_blocking_executors

    try:
        return await close_blocking_executors(
            timeout_seconds=MCP_TOOL_BLOCKING_SHUTDOWN_TIMEOUT_SECONDS,
            cancel_futures=True,
        )
    except Exception as error:  # noqa: BLE001
        logger.error(f"关闭 MCP 工具阻塞线程池时发生错误: {error}")
        return False


__all__ = [
    "MCP_TOOL_BLOCKING_SHUTDOWN_TIMEOUT_SECONDS",
    "reset_mcp_tools",
    "start_mcp_tools",
    "stop_mcp_tools",
]
