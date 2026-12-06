"""
官方插件依赖的 MCP 工具基类与管理器入口治理门禁。
"""

from __future__ import annotations


def test_agent_tool_plugin_contracts_keep_canonical_identity() -> None:
    """
    官方插件使用的工具基类、管理器实例和显式刷新入口保持原 owner。
    """
    from app.agent.tools.base import MoviePilotTool
    from app.agent.tools.manager import MoviePilotToolsManager, moviepilot_tool_manager

    assert MoviePilotTool.__module__ == "app.agent.tools.base"
    assert isinstance(moviepilot_tool_manager, MoviePilotToolsManager)
    assert callable(moviepilot_tool_manager._load_tools)
