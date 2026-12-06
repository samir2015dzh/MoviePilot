"""
通过本机回环 HTTP 服务验证 webhook 发送路径与 RequestUtils 的 JSON 辅助方法。
"""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.adapters.network.http import RequestUtils
from app.adapters.network.webhook import post_webhook

_NO_PROXY = {"http": None, "https": None, "all": None}


class _RecordingHandler(BaseHTTPRequestHandler):
    """
    按路径返回固定响应，并记录收到的请求。
    """

    received: list[dict[str, object]] = []

    def log_message(self, format, *args):  # noqa: A002  # pylint: disable=redefined-builtin
        """
        关闭标准错误输出的访问日志。
        """

    def _reply(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        """
        写出状态码、响应头和响应体。
        """
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _route(self, body: bytes) -> None:
        """
        记录请求后按路径分派响应。
        """
        self.received.append(
            {"method": self.command, "path": self.path, "headers": dict(self.headers), "body": body}
        )
        if self.path == "/hook":
            self._reply(202, b"")
        elif self.path == "/redirect":
            self._reply(302, b"", {"Location": "/hook"})
        elif self.path == "/json":
            self._reply(200, b'{"ok": true, "echo": %s}' % (body or b"null"))
        elif self.path == "/text":
            self._reply(200, b"not json")
        else:
            self._reply(500, b"")

    def do_GET(self) -> None:  # noqa: N802
        """
        处理 GET 请求。
        """
        self._route(b"")

    def do_POST(self) -> None:  # noqa: N802
        """
        处理 POST 请求，读取完整请求体。
        """
        length = int(self.headers.get("Content-Length") or 0)
        self._route(self.rfile.read(length))


@pytest.fixture
def loopback_server(monkeypatch) -> Iterator[str]:
    """
    启动仅监听 127.0.0.1 的 HTTP 服务，返回其基础地址。
    """
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    _RecordingHandler.received = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_post_webhook_sends_signed_body_and_returns_status(loopback_server):
    """
    webhook 发送原始请求体与签名头，返回接收方状态码。
    """
    body = b'{"event":"download.added"}'
    headers = {"X-Signature": "sha256=abc", "Content-Type": "application/json"}

    assert post_webhook(f"{loopback_server}/hook", body, headers, timeout=5.0) == 202

    (request,) = _RecordingHandler.received
    assert request["method"] == "POST"
    assert request["body"] == body
    assert request["headers"]["X-Signature"] == "sha256=abc"


def test_post_webhook_does_not_follow_redirects(loopback_server):
    """
    接收方返回重定向时直接把 3xx 交给调用方，不会再请求跳转目标。
    """
    assert post_webhook(f"{loopback_server}/redirect", b"{}", {}, timeout=5.0) == 302
    assert [request["path"] for request in _RecordingHandler.received] == ["/redirect"]


def test_post_webhook_raises_when_receiver_is_unreachable(loopback_server):
    """
    接收方不可达时网络异常原样抛出，交由应用层转换为重试错误。
    """
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]

    with pytest.raises(Exception) as caught:
        post_webhook(f"http://127.0.0.1:{closed_port}/hook", b"{}", {}, timeout=2.0)
    assert not isinstance(caught.value, AssertionError)


def test_request_utils_json_helpers_parse_valid_and_reject_invalid_bodies(loopback_server):
    """
    get_json 与 post_json 解析 JSON 响应，非 JSON 响应或失败状态返回 None。
    """
    utils = RequestUtils(proxies=dict(_NO_PROXY), timeout=5)

    assert utils.get_json(f"{loopback_server}/json") == {"ok": True, "echo": None}
    assert utils.get_json(f"{loopback_server}/text") is None
    assert utils.get_json(f"{loopback_server}/missing") is None

    assert utils.post_json(f"{loopback_server}/json", json={"a": 1}) == {"ok": True, "echo": {"a": 1}}
    assert utils.post_json(f"{loopback_server}/json") == {"ok": True, "echo": {}}
    assert utils.post_json(f"{loopback_server}/text", json={"a": 1}) is None
    assert utils.post_json(f"{loopback_server}/missing", json={"a": 1}) is None

    sent = [json.loads(r["body"]) for r in _RecordingHandler.received if r["method"] == "POST"]
    assert sent[:2] == [{"a": 1}, {}]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("", ("", None)),
        ("public, max-age=600", ("public", 600)),
        ("no-store", ("no-store", None)),
        ("max-age=oops, private", ("private", None)),
        ("immutable", ("", None)),
    ],
)
def test_parse_cache_control_extracts_directive_and_max_age(header, expected):
    """
    Cache-Control 解析只识别已知指令，max-age 非数字时忽略。
    """
    assert RequestUtils.parse_cache_control(header) == expected
