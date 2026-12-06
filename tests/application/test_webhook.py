"""
出站 webhook 的签名、请求构造、投递与 Outbox 装配合同。
"""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest

from app.application import webhook as webhook_module
from app.application.transfer.aiqueue import WEBHOOK_DELIVERY_TOPIC, build_webhook_intent
from app.application.webhook import (
    HEADER_DELIVERY,
    HEADER_EVENT,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    WebhookConfig,
    WebhookDeliveryError,
    build_webhook_request,
    current_webhook_config,
    deliver_webhook,
    sign_webhook_body,
    webhook_configured,
)

_URL = "https://receiver.example.invalid/hook/path-token"
_SECRET = "unit-test-secret"
_PAYLOAD = {
    "event": "transfer.failed",
    "delivery_id": "transfer.failed:evt-1",
    "occurred_at": "2026-12-06T00:00:00.000000+00:00",
    "data": {"history_id": 7, "title": "片名"},
}


def test_signature_is_hmac_sha256_over_timestamp_dot_body() -> None:
    """
    签名为 HMAC-SHA256(secret, "<ts>.<body>") 的十六进制摘要，带 sha256= 前缀。
    """
    body = b'{"a":1}'
    expected = hmac.new(_SECRET.encode(), b"1700000000." + body, hashlib.sha256).hexdigest()

    assert sign_webhook_body(_SECRET, "1700000000", body) == f"sha256={expected}"


def test_request_has_stable_body_and_signed_headers() -> None:
    """
    请求体为紧凑排序 JSON，头部携带事件、投递标识、时间戳与签名，接收方可复算校验。
    """
    body, headers = build_webhook_request(_PAYLOAD, secret=_SECRET, now=1700000000.9)

    assert json.loads(body) == _PAYLOAD
    assert body == json.dumps(_PAYLOAD, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    assert headers[HEADER_EVENT] == "transfer.failed"
    assert headers[HEADER_DELIVERY] == "transfer.failed:evt-1"
    assert headers[HEADER_TIMESTAMP] == "1700000000"
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert headers[HEADER_SIGNATURE] == sign_webhook_body(_SECRET, "1700000000", body)


def test_request_without_secret_is_unsigned() -> None:
    """
    未配置密钥时不发送签名头。
    """
    _body, headers = build_webhook_request(_PAYLOAD, secret=None, now=1)

    assert HEADER_SIGNATURE not in headers


def test_config_reads_settings_and_hides_values_in_repr(monkeypatch) -> None:
    """
    配置只从运行设置读取；repr 不暴露地址与密钥。
    """
    values = {"TRANSFER_WEBHOOK_URL": f"  {_URL} ", "TRANSFER_WEBHOOK_SECRET": _SECRET}
    monkeypatch.setattr(webhook_module, "get_runtime_setting", lambda key, default=None: values.get(key, default))

    config = current_webhook_config()

    assert config == WebhookConfig(url=_URL, secret=_SECRET)
    assert webhook_configured() is True
    assert _URL not in repr(config) and _SECRET not in repr(config)
    values["TRANSFER_WEBHOOK_URL"] = ""
    assert current_webhook_config() is None
    assert webhook_configured() is False


def test_deliver_posts_signed_request_and_skips_when_unconfigured() -> None:
    """
    已配置时发送签名请求并在 2xx 时返回 True；未配置时直接丢弃。
    """
    sent: list[tuple[str, bytes, dict[str, str]]] = []

    def _post(url: str, body: bytes, headers: dict[str, str]) -> int:
        sent.append((url, body, headers))
        return 204

    assert deliver_webhook(_PAYLOAD, config_provider=lambda: WebhookConfig(_URL, _SECRET), post=_post) is True
    assert deliver_webhook(_PAYLOAD, config_provider=lambda: None, post=_post) is False

    url, body, headers = sent[0]
    assert len(sent) == 1
    assert url == _URL
    assert headers[HEADER_SIGNATURE] == sign_webhook_body(_SECRET, headers[HEADER_TIMESTAMP], body)


@pytest.mark.parametrize("outcome", [500, 302, ConnectionError(f"cannot reach {_URL}")])
def test_deliver_failures_raise_without_leaking_url_or_secret(outcome) -> None:
    """
    非 2xx（含重定向）与网络异常都抛出可重试错误，错误文本不含地址或密钥。
    """

    def _post(_url: str, _body: bytes, _headers: dict[str, str]) -> int:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with pytest.raises(WebhookDeliveryError) as raised:
        deliver_webhook(_PAYLOAD, config_provider=lambda: WebhookConfig(_URL, _SECRET), post=_post)

    message = str(raised.value)
    assert _URL not in message and "receiver.example" not in message and _SECRET not in message
    assert raised.value.__cause__ is None


def test_webhook_intent_carries_event_without_destination() -> None:
    """
    Outbox 意图只保存事件内容，不保存地址与密钥；事件键带 webhook 前缀以便幂等。
    """
    intent = build_webhook_intent("transfer.failed", "evt-1", {"history_id": 7})

    assert intent.topic == WEBHOOK_DELIVERY_TOPIC
    assert intent.event_key == "webhook:evt-1"
    assert intent.payload["event"] == "transfer.failed"
    assert intent.payload["delivery_id"] == "evt-1"
    assert intent.payload["data"] == {"history_id": 7}
    assert set(intent.payload) == {"event", "delivery_id", "occurred_at", "data"}


def test_outbox_handlers_route_webhook_topic_to_delivery(monkeypatch) -> None:
    """
    Outbox 装配为 webhook 主题注册投递处理器，失败异常交由派发器有限重试。
    """
    from app.startup.composition import outbox as outbox_composition

    delivered: list[dict] = []
    posts: list = []
    monkeypatch.setattr(
        outbox_composition, "deliver_webhook", lambda payload, *, post: (delivered.append(payload), posts.append(post)),
    )

    handler = outbox_composition.build_outbox_handlers()[WEBHOOK_DELIVERY_TOPIC]
    handler(type("Claimed", (), {"payload": _PAYLOAD})())

    assert delivered == [_PAYLOAD]
    assert posts[0].func is outbox_composition.post_webhook
    assert posts[0].keywords == {"timeout": webhook_module.WEBHOOK_TIMEOUT_SECONDS}


@pytest.mark.parametrize(
    ("attempt", "delay", "dead"),
    [(1, 1, False), (2, 2, False), (4, 8, False), (5, 16, True)],
)
def test_failed_delivery_retries_with_capped_backoff_then_dead_letters(attempt, delay, dead) -> None:
    """
    投递失败由 Outbox 按 2^(attempt-1) 秒退避重试，第 5 次失败进入死信；错误不含地址。
    """
    from datetime import datetime, timedelta, timezone

    from app.application.outbox import ClaimedOutboxMessage, OutboxDispatcher

    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    retries: list[dict] = []

    class _Store:
        def retry(self, message_id, attempt, *, next_retry_at, last_error, dead):
            retries.append({"next_retry_at": next_retry_at, "last_error": last_error, "dead": dead})
            return True

    def _handler(message: ClaimedOutboxMessage) -> None:
        deliver_webhook(
            message.payload,
            config_provider=lambda: WebhookConfig(_URL, _SECRET),
            post=lambda _url, _body, _headers: 503,
        )

    dispatcher = OutboxDispatcher(_Store(), {WEBHOOK_DELIVERY_TOPIC: _handler}, clock=lambda: now)
    dispatcher.dispatch_claimed(ClaimedOutboxMessage(
        message_id=1, event_key="webhook:evt-1", topic=WEBHOOK_DELIVERY_TOPIC,
        payload=_PAYLOAD, payload_version=1, attempt=attempt,
    ))

    assert retries == [{
        "next_retry_at": now + timedelta(seconds=delay),
        "last_error": "webhook 接收方返回 HTTP 503",
        "dead": dead,
    }]


def test_outbox_backoff_is_capped_at_one_hour() -> None:
    """
    长时间失败的退避上限为 3600 秒。
    """
    from datetime import datetime, timedelta, timezone

    from app.application.outbox import ClaimedOutboxMessage, OutboxDispatcher

    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    retries: list = []

    class _Store:
        def retry(self, message_id, attempt, *, next_retry_at, last_error, dead):
            retries.append(next_retry_at)
            return True

    def _fail(_message) -> None:
        raise WebhookDeliveryError("webhook 接收方返回 HTTP 500")

    dispatcher = OutboxDispatcher(_Store(), {WEBHOOK_DELIVERY_TOPIC: _fail}, max_attempts=50, clock=lambda: now)
    dispatcher.dispatch_claimed(ClaimedOutboxMessage(
        message_id=1, event_key="webhook:evt-2", topic=WEBHOOK_DELIVERY_TOPIC,
        payload=_PAYLOAD, payload_version=1, attempt=20,
    ))

    assert retries == [now + timedelta(seconds=3600)]


def test_network_adapter_posts_without_redirects_or_proxies(monkeypatch) -> None:
    """
    传输适配器不跟随重定向、显式禁用代理并返回状态码；网络异常原样抛出交由应用层脱敏。
    """
    from app.adapters.network import webhook as adapter

    calls: list[dict] = []

    class _Response:
        status_code = 202
        closed = False

        def close(self) -> None:
            self.closed = True

    response = _Response()

    def _post_res(self, url, **kwargs):
        calls.append({"url": url, "timeout": self._timeout, **kwargs})
        return response

    monkeypatch.setattr(adapter.RequestUtils, "post_res", _post_res)

    assert adapter.post_webhook(_URL, b"{}", {"X-Test": "1"}, timeout=10.0) == 202
    assert response.closed is True
    (call,) = calls
    assert call["url"] == _URL and call["data"] == b"{}" and call["timeout"] == 10.0
    assert call["allow_redirects"] is False
    assert call["proxies"] == {"http": None, "https": None, "all": None}
    assert call["raise_exception"] is True

    monkeypatch.setattr(adapter.RequestUtils, "post_res", lambda self, url, **kwargs: None)
    with pytest.raises(ConnectionError):
        adapter.post_webhook(_URL, b"{}", {}, timeout=1.0)
