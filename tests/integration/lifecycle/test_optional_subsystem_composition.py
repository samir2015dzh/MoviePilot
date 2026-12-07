"""
可选子系统按配置装配的合同测试。

缓存只有进程内内存与本地文件两种实现，智能体对话记忆模型归属智能体模块；
宿主启动不得常驻 redis 客户端库或 langchain_core。
"""

from __future__ import annotations

import json
import subprocess
import sys


def _run_isolated(script: str) -> dict:
    """
    在全新解释器中执行导入探针，先装测试站点垫片并隔离配置目录。
    """
    prelude = (
        "from app.testing.bootstrap import ensure_sites_stub, isolate_config_dir\n"
        "isolate_config_dir()\n"
        "ensure_sites_stub()\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", prelude + script],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_cache_startup_does_not_load_redis_or_langchain() -> None:
    """
    导入宿主应用并完成缓存装配后，不加载 redis 与 langchain_core。
    """
    result = _run_isolated(
        """
import json
import sys

import app.factory
from app.startup.composition.cache import configure_cache_composition

configure_cache_composition()
forbidden = ("redis", "langchain_core", "app.agent.memory")
loaded = sorted(
    name
    for name in sys.modules
    if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden)
)
print(json.dumps({"loaded": loaded}))
"""
    )

    assert result == {"loaded": []}
