"""
MCP 工具调用的二次确认门禁。

需要确认的调用第一次到达时不执行，而是签发一个绑定调用主体、工具名与规范化参数
指纹的短时单次令牌；调用方核对影响后携带令牌以相同参数重试才会执行。令牌由进程内
随机密钥做 HMAC-SHA256 签名，只保存在内存中，进程重启后全部失效。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

# 调用参数中携带确认令牌的字段名；执行前由 MCP 入口移除。
CONFIRMATION_TOKEN_FIELD = "confirmation_token"
# 确认令牌默认有效期（秒）。
CONFIRMATION_TOKEN_TTL_SECONDS = 300
# 已消费令牌集合的容量上限，超过时先清理过期项再淘汰最早过期项。
_CONSUMED_TOKEN_LIMIT = 4096
_TOKEN_PREFIX = "mpc1"


def confirmation_token_schema() -> dict[str, Any]:
    """
    返回确认令牌字段的 JSON Schema，供各工具的 MCP 输入合同复用。

    :return: 字符串类型的字段 schema
    """
    return {
        "type": "string",
        "description": (
            "仅当上一次相同调用返回 confirmation_required 时，原样回传其中的 confirmation_token "
            "以确认执行；令牌单次有效、短时过期且绑定本次参数。"
        ),
    }


def _arguments_fingerprint(arguments: Mapping[str, Any]) -> str:
    """
    计算规范化参数的稳定 SHA-256 指纹。

    :param arguments: 已去掉确认令牌字段的调用参数
    :return: 十六进制指纹
    """
    canonical = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ConfirmationChallenge:
    """
    需要调用方确认时返回的挑战信息。

    :param token: 单次有效的确认令牌
    :param expires_in_seconds: 令牌剩余有效秒数
    :param reason: 需要确认的原因说明
    """

    token: str
    expires_in_seconds: int
    reason: str


class ConfirmationGate:
    """
    签发与核销 MCP 二次确认令牌的进程内门禁。

    :ivar _secret: 进程启动时生成的随机签名密钥
    :ivar _ttl: 令牌有效期秒数
    :ivar _clock: 可注入的时间源
    :ivar _consumed: 已核销令牌随机数到过期时间的映射
    """

    def __init__(
        self,
        *,
        ttl_seconds: int = CONFIRMATION_TOKEN_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
        secret: bytes | None = None,
    ) -> None:
        """
        初始化确认门禁。

        :param ttl_seconds: 令牌有效期秒数
        :param clock: 时间源，测试可注入
        :param secret: 签名密钥；为空时生成随机密钥
        """
        self._secret = secret or secrets.token_bytes(32)
        self._ttl = ttl_seconds
        self._clock = clock
        self._consumed: dict[str, float] = {}
        self._lock = threading.Lock()

    def _sign(self, principal: str, tool_name: str, fingerprint: str, expires_at: int, nonce: str) -> str:
        """
        计算令牌签名。
        """
        message = "\n".join((principal, tool_name, fingerprint, str(expires_at), nonce)).encode("utf-8")
        return hmac.new(self._secret, message, hashlib.sha256).hexdigest()

    def issue(self, *, principal: str, tool_name: str, arguments: Mapping[str, Any], reason: str) -> ConfirmationChallenge:
        """
        为一次待确认调用签发令牌。

        :param principal: 调用主体的稳定标识
        :param tool_name: 工具名称
        :param arguments: 已去掉确认令牌字段的调用参数
        :param reason: 需要确认的原因
        :return: 确认挑战
        """
        expires_at = int(self._clock()) + self._ttl
        nonce = secrets.token_urlsafe(12)
        signature = self._sign(principal, tool_name, _arguments_fingerprint(arguments), expires_at, nonce)
        return ConfirmationChallenge(
            token=f"{_TOKEN_PREFIX}.{expires_at}.{nonce}.{signature}",
            expires_in_seconds=self._ttl,
            reason=reason,
        )

    def _prune_locked(self, now: float) -> None:
        """
        在持有锁时清理已过期的核销记录，并限制集合容量。
        """
        expired = [nonce for nonce, expires_at in self._consumed.items() if expires_at < now]
        for nonce in expired:
            self._consumed.pop(nonce, None)
        while len(self._consumed) >= _CONSUMED_TOKEN_LIMIT:
            oldest = min(self._consumed, key=self._consumed.__getitem__)
            self._consumed.pop(oldest, None)

    def consume(self, token: str, *, principal: str, tool_name: str, arguments: Mapping[str, Any]) -> bool:
        """
        校验并核销令牌；令牌只能使用一次，且必须与签发时的主体、工具和参数一致。

        :param token: 调用方回传的确认令牌
        :param principal: 调用主体的稳定标识
        :param tool_name: 工具名称
        :param arguments: 已去掉确认令牌字段的调用参数
        :return: 令牌有效且首次使用时返回 True
        """
        parts = token.split(".") if isinstance(token, str) else []
        if len(parts) != 4 or parts[0] != _TOKEN_PREFIX or not parts[1].isdigit():
            return False
        _prefix, raw_expires_at, nonce, signature = parts
        expires_at = int(raw_expires_at)
        now = self._clock()
        if expires_at < now:
            return False
        expected = self._sign(principal, tool_name, _arguments_fingerprint(arguments), expires_at, nonce)
        if not hmac.compare_digest(expected, signature):
            return False
        with self._lock:
            self._prune_locked(now)
            if nonce in self._consumed:
                return False
            self._consumed[nonce] = float(expires_at)
        return True


DEFAULT_CONFIRMATION_GATE = ConfirmationGate()


__all__ = [
    "CONFIRMATION_TOKEN_FIELD",
    "CONFIRMATION_TOKEN_TTL_SECONDS",
    "ConfirmationChallenge",
    "ConfirmationGate",
    "DEFAULT_CONFIRMATION_GATE",
    "confirmation_token_schema",
]
