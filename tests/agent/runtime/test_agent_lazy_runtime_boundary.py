"""
MCP 工具面的导入边界与延迟加载合同。

外部 Agent 经 MCP 调用宿主工具，宿主不再内置 LLM 编排：``app/api/endpoints/mcp.py`` 及其可达的全部
宿主模块（含函数内的延迟导入）都不得导入 langchain*、langgraph*、openai 或 anthropic。
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parents[3]
# 被禁止的 LLM SDK 顶层包；按包名前缀匹配，覆盖 langchain_core、langgraph_sdk 等子发行包。
FORBIDDEN_LLM_PACKAGES = ("langchain", "langgraph", "openai", "anthropic")
MCP_ENTRYPOINT = "app.api.endpoints.mcp"


def _run_isolated(script: str) -> dict:
    """
    在全新解释器中执行导入探针，避免当前 pytest 模块缓存干扰。
    """
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
        cwd=PROJECT_ROOT,
    )
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _module_path(module: str) -> Path | None:
    """
    把宿主模块名解析为源码路径；非宿主模块返回 None。
    """
    if not (module == "app" or module.startswith("app.")):
        return None
    base = PROJECT_ROOT.joinpath(*module.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _resolve_relative(module: str, is_package: bool, level: int, target: str | None) -> str:
    """
    把相对导入还原为绝对模块名。
    """
    parts = module.split(".")
    if not is_package:
        parts = parts[:-1]
    if level > 1:
        parts = parts[: len(parts) - (level - 1)]
    return ".".join([*parts, target] if target else parts)


def _imports_of(module: str, path: Path) -> set[str]:
    """
    收集模块源码中全部导入目标（含函数体内的延迟导入与 ``from x import y`` 的子模块候选）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    is_package = path.name == "__init__.py"
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = _resolve_relative(module, is_package, node.level, node.module)
            if base:
                found.add(base)
                found.update(f"{base}.{alias.name}" for alias in node.names if alias.name != "*")
    return found


def _reachable_imports(entrypoint: str) -> tuple[set[str], set[str]]:
    """
    从入口模块出发静态遍历宿主导入图。

    :return: 可达的宿主模块集合，以及这些模块直接导入的全部外部模块
    """
    seen: set[str] = set()
    external: set[str] = set()
    pending = [entrypoint]
    while pending:
        module = pending.pop()
        if module in seen:
            continue
        path = _module_path(module)
        if path is None:
            if not module.startswith("app."):
                external.add(module)
            continue
        seen.add(module)
        # 包的 __init__ 也会随子模块导入执行。
        parent = module.rpartition(".")[0]
        if parent:
            pending.append(parent)
        pending.extend(_imports_of(module, path) - seen)
    return seen, external


def _is_forbidden(module: str) -> bool:
    """
    判断外部模块是否属于被禁止的 LLM SDK。
    """
    top = module.split(".", 1)[0]
    return any(top == name or top.startswith(name + "_") for name in FORBIDDEN_LLM_PACKAGES)


def test_mcp_endpoint_reachable_modules_never_import_llm_sdks() -> None:
    """
    MCP 入口静态可达的全部宿主模块（含延迟导入）都不导入 LLM SDK。
    """
    reachable, external = _reachable_imports(MCP_ENTRYPOINT)

    assert MCP_ENTRYPOINT in reachable
    # 工具层与策略层必须在可达集合内，否则说明遍历失效而非边界成立。
    assert {"app.agent.tools.base", "app.agent.tools.factory", "app.agent.tools.impl.api"} <= reachable
    assert sorted(module for module in external if _is_forbidden(module)) == []


def test_reachability_probe_detects_forbidden_imports(tmp_path, monkeypatch) -> None:
    """
    探针本身能识别函数体内的延迟导入与带下划线的子发行包名。
    """
    assert _is_forbidden("langchain_core.messages")
    assert _is_forbidden("langgraph.types")
    assert _is_forbidden("openai")
    assert not _is_forbidden("openapi_spec")
    source = tmp_path / "probe.py"
    source.write_text("def run():\n    from langchain_core.messages import AIMessage\n", encoding="utf-8")
    assert "langchain_core.messages" in _imports_of("app.probe", source)


def test_mcp_catalog_materialization_keeps_llm_sdks_unloaded() -> None:
    """
    导入 MCP 路由并实际物化工具目录后，进程中不出现任何 LLM SDK。
    """
    result = _run_isolated(
        """
import json
import sys

from app.testing.bootstrap import ensure_sites_stub

ensure_sites_stub()
import app.api.endpoints.mcp
from app.agent.tools.factory import MoviePilotToolFactory
from app.agent.tools.manager import MoviePilotToolsManager

catalog = MoviePilotToolFactory.create_catalog(session_id="boundary", user_id="api")
manager = MoviePilotToolsManager(session_id="boundary", user_id="api")
manager.tools = list(catalog.tools)
definitions = manager.list_tools()
forbidden = ("langchain", "langgraph", "openai", "anthropic")
loaded = sorted(
    name for name in sys.modules
    if any(name.split(".", 1)[0] == item or name.split(".", 1)[0].startswith(item + "_") for item in forbidden)
)
print(json.dumps({"loaded": loaded, "tools": sorted(item.name for item in definitions)}))
"""
    )

    assert result["loaded"] == []
    assert {"moviepilot_api_read", "moviepilot_api_write", "moviepilot_api_dangerous"} <= set(result["tools"])
    assert "moviepilot_api" not in result["tools"]


def test_mcp_router_import_keeps_tool_runtime_cold() -> None:
    """
    默认 API 路由加载不得提前物化工具目录。
    """
    result = _run_isolated(
        """
import json
import sys

import app.api.endpoints.mcp

forbidden = (
    "app.agent.tools.base",
    "app.agent.tools.catalog",
    "app.agent.tools.factory",
    "app.agent.tools.impl",
)
loaded = sorted(
    name
    for name in sys.modules
    if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden)
)
print(json.dumps({"loaded": loaded}))
"""
    )

    assert result == {"loaded": []}


def test_manager_first_catalog_use_is_single_flight(monkeypatch) -> None:
    """
    并发首次查询只能在 manager 锁内建立一次会话工具快照。
    """
    from app.agent.tools.catalog import ToolCatalogSnapshot
    from app.agent.tools.factory import MoviePilotToolFactory
    from app.agent.tools.manager import MoviePilotToolsManager

    calls: list[tuple[str, str]] = []
    fake_tool = SimpleNamespace(
        name="demo",
        description="demo tool",
        args_schema=None,
        _require_admin=False,
    )

    def _create_catalog(**kwargs):
        """
        记录目录创建调用并返回预设工具快照，不加载真实插件。
        """
        calls.append((kwargs["session_id"], kwargs["user_id"]))
        time.sleep(0.05)
        return ToolCatalogSnapshot.from_tools([fake_tool], plugin_revision=0, factory_revision="test-factory")

    monkeypatch.setattr(MoviePilotToolFactory, "create_catalog", staticmethod(_create_catalog))
    manager = MoviePilotToolsManager(session_id="session", user_id="user")
    results: list[list[str]] = []

    def _list_tools() -> None:
        results.append([tool.name for tool in manager.list_tools()])

    threads = [threading.Thread(target=_list_tools) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert calls == [("session", "user")]
    assert results == [["demo"], ["demo"]]
    assert manager.tools == [fake_tool]
    assert manager.catalog is not None
