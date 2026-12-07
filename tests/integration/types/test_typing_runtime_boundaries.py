"""
覆盖类型收敛过程中明确化的外部响应、可选资源及动态模块边界。
"""

from unittest.mock import Mock

import pytest

from app.adapters.system.fsproxy import FileSystemProxy


@pytest.mark.parametrize("operation", ["request", "stream", "read"])
def test_fsproxy_without_worker_fails_before_pipe_access(operation, monkeypatch):
    """
    代理没有进程或标准管道时报告通信错误，不能把缺失资源当作成功结果。
    """
    proxy = FileSystemProxy()
    monkeypatch.setattr(proxy, "_ensure_worker", Mock())
    with pytest.raises(BrokenPipeError, match="进程未启动"):
        if operation == "request":
            proxy._request("stat", {"path": "/unused"})
        elif operation == "stream":
            proxy._request_stream({}, None, None)
        else:
            proxy._read_line()
    proxy.close()


def test_fsproxy_worker_without_pipe_is_closed(monkeypatch):
    """
    子进程创建成功但管道缺失时立即收尾，不留下不可用的代理进程。
    """
    process = Mock(stdin=None, stdout=None)
    proxy = FileSystemProxy()
    shutdown = Mock()
    monkeypatch.setattr(proxy, "_shutdown", shutdown)
    monkeypatch.setattr("app.adapters.system.fsproxy.subprocess.Popen", Mock(return_value=process))
    with pytest.raises(BrokenPipeError, match="管道创建失败"):
        proxy._ensure_worker()
    assert shutdown.call_count == 2
