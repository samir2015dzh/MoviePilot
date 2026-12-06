"""
出站 webhook：把整理失败与 AI 队列事件签名后 POST 到用户配置的地址。

地址与签名密钥只从运行配置读取，不写入 Outbox 载荷、日志或错误信息。签名为
``HMAC-SHA256(secret, f"{timestamp}.{body}")`` 的十六进制摘要，放在
``X-MoviePilot-Signature: sha256=<hex>`` 头中；接收方应校验时间戳新鲜度防重放。
投递失败抛出不含地址的异常，由 Outbox 派发器按指数退避有限重试。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Optional

from app.runtime.settings import get_runtime_setting

WEBHOOK_TIMEOUT_SECONDS = 10.0
WEBHOOK_USER_AGENT = "MoviePilot-Webhook/1"
HEADER_EVENT = "X-MoviePilot-Event"
HEADER_DELIVERY = "X-MoviePilot-Delivery"
HEADER_TIMESTAMP = "X-MoviePilot-Timestamp"
HEADER_SIGNATURE = "X-MoviePilot-Signature"
SIGNATURE_PREFIX = "sha256="


class WebhookDeliveryError(RuntimeError):
    """
    投递失败；消息只含状态码或异常类型，不含地址与密钥。
    """


@dataclass(frozen=True, slots=True)
class WebhookConfig:
    """
    当前生效的 webhook 配置。

    :param url: 接收地址
    :param secret: 签名密钥；为空时不发送签名头
    """

    url: str
    secret: Optional[str]

    def __repr__(self) -> str:
        """
        避免在调试输出中泄露地址与密钥。
        """
        return "WebhookConfig(url=***, secret=***)"


def current_webhook_config() -> Optional[WebhookConfig]:
    """
    读取当前 webhook 配置；未配置地址时返回 None。
    """
    url = str(get_runtime_setting("TRANSFER_WEBHOOK_URL") or "").strip()
    if not url:
        return None
    secret = str(get_runtime_setting("TRANSFER_WEBHOOK_SECRET") or "").strip() or None
    return WebhookConfig(url=url, secret=secret)


def webhook_configured() -> bool:
    """
    返回是否配置了 webhook 地址，用于决定是否暂存投递意图。
    """
    return current_webhook_config() is not None


def sign_webhook_body(secret: str, timestamp: str, body: bytes) -> str:
    """
    计算 webhook 签名头的值。

    :param secret: 签名密钥
    :param timestamp: ``X-MoviePilot-Timestamp`` 头的 Unix 秒字符串
    :param body: 请求体原始字节
    :return: ``sha256=<hex>`` 形式的签名
    """
    digest = hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256)
    return SIGNATURE_PREFIX + digest.hexdigest()


def build_webhook_request(
    payload: Mapping[str, Any], *, secret: Optional[str], now: Optional[float] = None,
) -> tuple[bytes, dict[str, str]]:
    """
    构造请求体与请求头。

    :param payload: Outbox 中的投递载荷（event、delivery_id、occurred_at、data）
    :param secret: 签名密钥；为空时不签名
    :param now: 时间戳来源，测试可注入
    :return: 请求体字节与请求头
    """
    event = str(payload.get("event") or "")
    delivery_id = str(payload.get("delivery_id") or "")
    body = json.dumps(
        {
            "event": event,
            "delivery_id": delivery_id,
            "occurred_at": payload.get("occurred_at"),
            "data": payload.get("data") or {},
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    ).encode("utf-8")
    timestamp = str(int(now if now is not None else time.time()))
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": WEBHOOK_USER_AGENT,
        HEADER_EVENT: event,
        HEADER_DELIVERY: delivery_id,
        HEADER_TIMESTAMP: timestamp,
    }
    if secret:
        headers[HEADER_SIGNATURE] = sign_webhook_body(secret, timestamp, body)
    return body, headers


def deliver_webhook(
    payload: Mapping[str, Any],
    *,
    post: Callable[[str, bytes, dict[str, str]], int],
    config_provider: Callable[[], Optional[WebhookConfig]] = current_webhook_config,
) -> bool:
    """
    投递一条 webhook；未配置地址时视为已完成并丢弃。

    :param payload: Outbox 投递载荷
    :param post: 由组合根注入的发送函数，返回 HTTP 状态码
    :param config_provider: 配置读取函数
    :return: 实际发送并收到 2xx 时为 True；未配置时为 False
    :raises WebhookDeliveryError: 网络错误或非 2xx 响应，交由 Outbox 重试
    """
    config = config_provider()
    if config is None:
        return False
    body, headers = build_webhook_request(payload, secret=config.secret)
    try:
        status = post(config.url, body, headers)
    except Exception as error:  # 网络异常文本可能包含地址，只保留类型名
        raise WebhookDeliveryError(f"webhook 投递失败：{type(error).__name__}") from None
    if not 200 <= status < 300:
        raise WebhookDeliveryError(f"webhook 接收方返回 HTTP {status}")
    return True


__all__ = [
    "HEADER_DELIVERY",
    "HEADER_EVENT",
    "HEADER_SIGNATURE",
    "HEADER_TIMESTAMP",
    "SIGNATURE_PREFIX",
    "WebhookConfig",
    "WebhookDeliveryError",
    "build_webhook_request",
    "current_webhook_config",
    "deliver_webhook",
    "sign_webhook_body",
    "webhook_configured",
]
