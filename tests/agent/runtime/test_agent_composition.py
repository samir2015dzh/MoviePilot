"""
MCP 工具数据上下文组合根的装配合同。
"""

from __future__ import annotations

import json
import subprocess
import sys
from unittest.mock import MagicMock

from app.startup.composition import agent as agent_composition


def test_compose_agent_binds_user_repository_and_injected_knowledge(monkeypatch) -> None:
    """
    组合根只装配用户仓储与中心知识用例，显式传入的知识用例原样使用。
    """
    users = object()
    knowledge = MagicMock()
    monkeypatch.setattr(agent_composition, "build_transactional_user_repository", lambda: users)

    composition = agent_composition.compose_agent(knowledge=knowledge)

    assert composition.data.users is users
    assert composition.data.knowledge is knowledge


def test_knowledge_config_follows_mcp_switch(monkeypatch) -> None:
    """
    中心知识开关读取 MCP_KNOWLEDGE_ENABLE，地址沿用 MP_SERVER_HOST。
    """
    values = {"MCP_KNOWLEDGE_ENABLE": False, "MP_SERVER_HOST": "https://server.example.invalid"}
    monkeypatch.setattr(agent_composition, "get_runtime_setting", lambda key, default=None: values.get(key, default))

    disabled = agent_composition._knowledge_config()
    values["MCP_KNOWLEDGE_ENABLE"] = True
    enabled = agent_composition._knowledge_config()

    assert disabled.enabled is False
    assert enabled.enabled is True
    assert enabled.origin == "https://server.example.invalid"


def test_agent_composition_import_is_cold() -> None:
    """
    导入组合根不得加载工具实现层或任何 LLM SDK。
    """
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            r"""
import json
import sys

import app.startup.composition.agent

loaded = sorted(
    name for name in sys.modules
    if name.startswith("app.agent.tools") or name.split(".", 1)[0] in {"langchain", "langgraph", "openai", "anthropic"}
)
print(json.dumps({
    "initializer_loaded": "app.startup.initializers.agent" in sys.modules,
    "loaded": loaded,
}))
""",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(completed.stdout.strip().splitlines()[-1]) == {
        "initializer_loaded": False,
        "loaded": [],
    }
