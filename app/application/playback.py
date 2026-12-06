"""
媒体服务器用户播放凭据加密存储与账号绑定状态。

本模块遵循应用层边界，不直接导入数据库会话、ORM 模型或具体媒体服务器模块。
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from app.application.configuration import get_configured_system_config
from app.application.security.token import (
    decrypt_with_keys,
    derive_domain_fernet_keys,
    encrypt_message,
)
from app.runtime.settings import get_runtime_setting
from app.schemas.mediaserver import (
    MediaServerAccountBinding,
    MediaServerBindingStatus,
    MediaServerSyncMode,
)
from app.schemas.system import MediaServerConf
from app.schemas.types import SystemConfigKey

# 支持用户单独绑定个人令牌的媒体服务器类型
BINDABLE_MEDIA_SERVER_TYPES = frozenset({"emby"})


def sanitize_client_header_value(value: Optional[str], fallback: str, max_len: int = 80) -> str:
    """
    清理客户端传入的设备名与版本号，移除换行、双引号和控制字符以防止请求头注入。

    :param value: 客户端原始文本
    :param fallback: 清洗后为空时的默认回退值
    :param max_len: 允许保留的最大字符数
    :return: 可安全拼入 HTTP 请求头的纯文本
    """
    if not value:
        return fallback
    cleaned = "".join(
        ch for ch in str(value).strip()
        if ord(ch) >= 0x20 and ord(ch) != 0x7F and ch not in {'"', "\\", "\r", "\n"}
    ).strip()
    if not cleaned:
        return fallback
    return cleaned[:max_len]


def _credential_fernet_keys() -> list[bytes]:
    """
    派生媒体服务器用户凭据专属持久化 Fernet 密钥及运行期兼容回退密钥。

    :return: URL 安全的 Base64 编码 Fernet 密钥列表（首项为主写入密钥）
    """
    return derive_domain_fernet_keys("mp-ms-cred", get_runtime_setting)


def _credential_fernet_key() -> bytes:
    """
    返回媒体服务器用户凭据的首选持久化 32 字节 Fernet 加密密钥。

    :return: URL 安全的 Base64 编码 Fernet 密钥
    """
    return _credential_fernet_keys()[0]


def _encrypt_token(token: str) -> str:
    """
    将媒体服务器用户令牌加密为跨后端重启持久化的密文字符串。

    :param token: 原始媒体服务器访问令牌
    :return: Fernet 密文文本
    """
    return encrypt_message(token, _credential_fernet_key())


def _decrypt_token(cipher_text: str) -> Optional[str]:
    """
    解密持久化存储的媒体服务器用户令牌；优先使用持久化主密钥，兼容旧进程内密钥。

    :param cipher_text: 已持久化的密文文本
    :return: 明文令牌；解密失败时返回 None
    """
    if not cipher_text:
        return None
    raw = decrypt_with_keys(cipher_text.encode("utf-8"), _credential_fernet_keys())
    if not raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


@dataclass(frozen=True, slots=True)
class MediaServerUserCredential:
    """
    当前用户在单个媒体服务器实例上绑定的用户级访问凭据快照。

    :param server: 媒体服务器配置名称
    :param username: 所属 MoviePilot 本地用户名
    :param token: 解密后的媒体服务器用户访问令牌，禁止出现在 repr 与日志中
    :param remote_username: 媒体服务器侧对应的用户名，未提供时为 None
    :param remote_user_id: 媒体服务器侧对应的用户标识，未提供时为 None
    :param source: 凭据来源：manual 手动绑定或 auxiliary_auth 辅助登录自动捕获
    :param invalid: 上游返回 401 时标记为 True，提示用户重新绑定
    :param updated_at: 最近写入的 Unix 秒级时间戳
    """

    server: str
    username: str
    token: str = field(repr=False)
    remote_username: Optional[str] = None
    remote_user_id: Optional[str] = None
    source: Literal["manual", "auxiliary_auth"] = "manual"
    invalid: bool = False
    updated_at: int = 0


def _read_all_credentials_map() -> dict[str, Any]:
    """
    读取系统内部存储的媒体服务器用户凭据映射表。

    :return: 按用户名组织的凭据字典；配置尚未初始化或为空时返回空字典
    """
    try:
        raw = get_configured_system_config().get(SystemConfigKey.MediaServerUserCredentials)
    except RuntimeError:
        return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def get_user_mediaserver_credential(
    username: Optional[str],
    server: Optional[str],
    *,
    include_invalid: bool = False,
) -> Optional[MediaServerUserCredential]:
    """
    读取指定用户对目标媒体服务器绑定的加密用户令牌。

    :param username: MoviePilot 本地用户名
    :param server: 媒体服务器配置名称
    :param include_invalid: 是否同时返回已被标记为失效的记录，用于界面展示提示
    :return: 解密后的凭据对象；未绑定、失效（默认过滤）或解密失败时返回 None
    """
    if not username or not server:
        return None
    all_creds = _read_all_credentials_map()
    user_bucket = all_creds.get(username)
    if not isinstance(user_bucket, Mapping):
        return None
    entry = user_bucket.get(server)
    if not isinstance(entry, Mapping):
        return None
    is_invalid = bool(entry.get("invalid"))
    if is_invalid and not include_invalid:
        return None
    token_enc = str(entry.get("token_enc") or "")
    token = _decrypt_token(token_enc)
    if not token:
        if include_invalid:
            return MediaServerUserCredential(
                server=server,
                username=username,
                token="",
                remote_username=str(entry.get("remote_username") or "") or None,
                remote_user_id=str(entry.get("remote_user_id") or "") or None,
                source="auxiliary_auth" if entry.get("source") == "auxiliary_auth" else "manual",
                invalid=True,
                updated_at=int(entry.get("updated_at") or 0),
            )
        return None
    return MediaServerUserCredential(
        server=server,
        username=username,
        token=token,
        remote_username=str(entry.get("remote_username") or "") or None,
        remote_user_id=str(entry.get("remote_user_id") or "") or None,
        source="auxiliary_auth" if entry.get("source") == "auxiliary_auth" else "manual",
        invalid=is_invalid,
        updated_at=int(entry.get("updated_at") or 0),
    )


def save_user_mediaserver_credential(
    username: str,
    server: str,
    *,
    token: str,
    remote_username: Optional[str] = None,
    remote_user_id: Optional[str] = None,
    source: Literal["manual", "auxiliary_auth"] = "manual",
) -> MediaServerUserCredential:
    """
    原子加密持久化用户在单个媒体服务器上的用户级访问令牌。

    :param username: MoviePilot 本地用户名
    :param server: 媒体服务器配置名称
    :param token: 媒体服务器签发的用户访问令牌
    :param remote_username: 媒体服务器侧展示用户名
    :param remote_user_id: 媒体服务器侧用户标识
    :param source: 凭据来源：manual 或 auxiliary_auth
    :return: 已提交的凭据快照
    :raises ValueError: 用户名、服务器名或令牌为空时
    """
    clean_user = username.strip()
    clean_server = server.strip()
    clean_token = token.strip()
    if not clean_user or not clean_server or not clean_token:
        raise ValueError("用户名、媒体服务器名称与访问令牌不能为空")
    now = int(time.time())
    encrypted = _encrypt_token(clean_token)
    record: dict[str, Any] = {
        "token_enc": encrypted,
        "remote_username": (remote_username or "").strip() or None,
        "remote_user_id": (remote_user_id or "").strip() or None,
        "source": source,
        "invalid": False,
        "updated_at": now,
    }

    def _update(current: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """
        在短事务内仅更新当前用户目标服务器条目，不影响其他用户或服务器。
        """
        root = dict(current) if isinstance(current, Mapping) else {}
        existing_user = root.get(clean_user)
        user_map = dict(existing_user) if isinstance(existing_user, Mapping) else {}
        user_map[clean_server] = record
        root[clean_user] = user_map
        return record, root

    get_configured_system_config().update_atomically(SystemConfigKey.MediaServerUserCredentials, _update)
    return MediaServerUserCredential(
        server=clean_server,
        username=clean_user,
        token=clean_token,
        remote_username=record["remote_username"],
        remote_user_id=record["remote_user_id"],
        source=source,
        invalid=False,
        updated_at=now,
    )


def delete_user_mediaserver_credential(username: str, server: str) -> bool:
    """
    解绑并移除指定用户在目标媒体服务器上的持久化令牌。

    :param username: MoviePilot 本地用户名
    :param server: 媒体服务器配置名称
    :return: 原先存在并已删除返回 True，未绑定返回 False
    """
    clean_user = username.strip()
    clean_server = server.strip()
    if not clean_user or not clean_server:
        return False

    def _update(current: Any) -> tuple[bool, dict[str, Any]]:
        """
        从指定用户命名空间移除目标服务器条目并清理空字典。
        """
        root = dict(current) if isinstance(current, Mapping) else {}
        existing_user = root.get(clean_user)
        if not isinstance(existing_user, Mapping) or clean_server not in existing_user:
            return False, root
        user_map = dict(existing_user)
        user_map.pop(clean_server, None)
        if user_map:
            root[clean_user] = user_map
        else:
            root.pop(clean_user, None)
        return True, root

    return bool(
        get_configured_system_config().update_atomically(SystemConfigKey.MediaServerUserCredentials, _update)
    )


def resolve_server_sync_mode(
    server_type: Optional[str],
    credential: Optional[MediaServerUserCredential],
) -> MediaServerSyncMode:
    """
    结合服务器类型与当前用户凭据计算生效的进度同步模式。

    :param server_type: 媒体服务器类型标识
    :param credential: 当前用户的有效媒体服务器凭据，未绑定或已失效时为 None
    :return: Emby 绑定有效个人令牌时为 session 实时会话，否则为 userdata 仅进度同步；其他类型为 none
    """
    normalized = str(server_type or "").strip().casefold()
    if normalized == "emby":
        return "session" if (credential and not credential.invalid and credential.token) else "userdata"
    return "none"


def list_user_mediaserver_bindings(
    username: str,
    configs: list[MediaServerConf],
) -> list[MediaServerAccountBinding]:
    """
    汇总当前用户对全部已启用媒体服务器的账号绑定状态与有效同步模式。

    :param username: 当前登录 MoviePilot 用户名
    :param configs: 已启用的媒体服务器配置列表
    :return: 按配置顺序排列的脱敏绑定状态列表
    """
    bindings: list[MediaServerAccountBinding] = []
    for conf in configs:
        if not conf.enabled or not conf.name or not conf.type:
            continue
        server_name = conf.name
        server_type = conf.type.strip().casefold()
        raw_cred = get_user_mediaserver_credential(username, server_name, include_invalid=True)
        valid_cred = raw_cred if (raw_cred and not raw_cred.invalid and raw_cred.token) else None
        sync_mode = resolve_server_sync_mode(server_type, valid_cred)
        supports_binding = server_type in BINDABLE_MEDIA_SERVER_TYPES

        status: MediaServerBindingStatus
        if not supports_binding:
            status = "unsupported"
        elif valid_cred is not None:
            status = "bound"
        elif raw_cred is not None and raw_cred.invalid:
            status = "invalid"
        else:
            status = "unbound"

        bindings.append(
            MediaServerAccountBinding(
                server=server_name,
                server_type=server_type,
                sync_mode=sync_mode,
                supports_binding=supports_binding,
                bound=valid_cred is not None,
                status=status,
                remote_username=raw_cred.remote_username if raw_cred else None,
                source=raw_cred.source if raw_cred else None,
                updated_at=raw_cred.updated_at if raw_cred else None,
            )
        )
    return bindings
