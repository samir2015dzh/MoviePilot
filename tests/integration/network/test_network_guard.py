"""
验证测试网络隔离边界与外部请求拦截。
"""

import socket

import pytest

from app.testing.network import block_real_network


def test_network_guard_fails_when_blocked_attempt_is_swallowed(monkeypatch):
    """
    业务代码即使捕获网络异常，网络守卫仍应在用例收尾报告失败
    """
    fixture = block_real_network.__wrapped__(monkeypatch)
    next(fixture)

    try:
        try:
            socket.getaddrinfo("external.example", 443)
        except RuntimeError:
            pass

        with pytest.raises(pytest.fail.Exception, match="external.example"):
            next(fixture)
    finally:
        monkeypatch.undo()


def _install_guard(patcher):
    """
    以独立的 MonkeyPatch 安装一层网络守卫，返回尚未收尾的夹具生成器。
    """
    fixture = block_real_network.__wrapped__(patcher)
    next(fixture)
    return fixture


@pytest.mark.parametrize(
    "host",
    [b"127.0.0.1", b"::1", "127.0.0.2", "::ffff:127.0.0.1", "0.0.0.0", None],
)
def test_network_guard_resolves_local_hosts_in_text_bytes_and_literal_form(host):
    """
    字节主机名、回环与未指定地址的 IP 字面量都按本地地址放行，并交给真实解析函数。
    """
    with pytest.MonkeyPatch.context() as patcher:
        fixture = _install_guard(patcher)
        family = socket.AF_INET6 if host == b"::1" else socket.AF_UNSPEC
        infos = socket.getaddrinfo(
            host, 80, family, socket.SOCK_STREAM, 0, socket.AI_NUMERICHOST | socket.AI_PASSIVE
        )

        assert infos
        with pytest.raises(StopIteration):
            next(fixture)


@pytest.mark.parametrize("host", [b"203.0.113.10", "10.0.0.1", "2001:db8::1", "fe80::1%lo"])
def test_network_guard_blocks_non_loopback_literals_and_reports_on_teardown(host):
    """
    非回环 IP 字面量（含字节形式与带作用域的 IPv6）在 DNS 阶段被拦截，收尾时报告违规。
    """
    with pytest.MonkeyPatch.context() as patcher:
        fixture = _install_guard(patcher)
        with pytest.raises(RuntimeError, match="DNS"):
            socket.getaddrinfo(host, 443)

        with pytest.raises(pytest.fail.Exception, match="DNS:"):
            next(fixture)


def test_network_guard_allows_loopback_and_unix_socket_connections(tmp_path):
    """
    连接回环监听端口与本地 Unix 套接字时守卫放行，收尾不报告违规。
    """
    with pytest.MonkeyPatch.context() as patcher:
        fixture = _install_guard(patcher)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
                client.connect(server.getsockname())
                accepted, _ = server.accept()
                accepted.close()
        if hasattr(socket, "AF_UNIX"):
            path = str(tmp_path / "guard.sock")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(path)
                server.listen(1)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.connect(path)

        with pytest.raises(StopIteration):
            next(fixture)


def test_network_guard_blocks_swallowed_external_connect_on_teardown():
    """
    向外部地址发起的 connect 即使被业务代码吞掉，守卫也会在收尾时报告。
    """
    with pytest.MonkeyPatch.context() as patcher:
        fixture = _install_guard(patcher)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            try:
                client.connect(("203.0.113.5", 80))
            except RuntimeError:
                pass

        with pytest.raises(pytest.fail.Exception, match="socket:203.0.113.5"):
            next(fixture)
