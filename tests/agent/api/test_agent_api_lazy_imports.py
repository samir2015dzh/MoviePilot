"""
MCP 路由注册的延迟加载合同：注册完整路由不得物化工具运行时或加载 LLM 依赖。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def _run_isolated(script: str, config_dir: Path) -> dict:
    """
    在隔离解释器中执行路由探针，并返回末行 JSON 结果。
    """
    env = os.environ.copy()
    env.update(
        {
            "API_TOKEN": "test-agent-api-token-1234",
            "CONFIG_DIR": str(config_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def test_full_api_openapi_keeps_agent_runtime_cold(tmp_path: Path) -> None:
    """
    完整路由与 OpenAPI 注册不得物化工具运行时，也不得加载任何 LLM SDK；已删除的编排端点不再注册。
    """
    result = _run_isolated(
        r"""
import json
import socket
import sys
import types

network_attempts = []

def block_network(*args, **kwargs):
    network_attempts.append(repr(args[:2]))
    raise AssertionError("router import attempted network access")

socket.create_connection = block_network
socket.getaddrinfo = block_network
socket.socket.connect = block_network

sites = types.ModuleType("app.application.site.sites")
sites.SitesHelper = type("SitesHelper", (), {})
sites.__file__ = "<test-stub>"
sys.modules["app.application.site.sites"] = sites

from fastapi import FastAPI
from app.startup.initializers.routers import init_routers

app = FastAPI()
init_routers(app)
paths = set(app.openapi()["paths"])
required_paths = {
    "/api/v1/mcp",
    "/api/v1/mcp/tools",
    "/api/v1/system/doctor",
    "/api/v1/system/logs/read",
    "/api/v1/transfer/ai-queue",
}
removed_paths = {
    "/api/v1/message/agent/stream",
    "/api/v1/message/agent/sessions",
    "/api/v1/openai/v1/chat/completions",
    "/api/v1/openai/v1/responses",
    "/api/v1/anthropic/v1/messages",
    "/api/v1/llm/manage",
    "/api/v1/search/recommend",
}
forbidden = (
    "app.agent.tools.base",
    "app.agent.tools.catalog",
    "app.agent.tools.factory",
    "app.agent.tools.impl",
    "anthropic",
    "langchain",
    "langchain_core",
    "langgraph",
    "openai",
)
loaded = sorted(
    name
    for name in sys.modules
    if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden)
)
print(json.dumps({
    "loaded": loaded,
    "missing_paths": sorted(required_paths - paths),
    "removed_paths_present": sorted(removed_paths & paths),
    "network_attempts": network_attempts,
}))
""",
        tmp_path / "router-import",
    )

    assert result == {
        "loaded": [],
        "missing_paths": [],
        "removed_paths_present": [],
        "network_attempts": [],
    }
