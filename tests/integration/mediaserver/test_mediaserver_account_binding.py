"""
验证 Emby 账号绑定接口、凭据加密持久化与辅助认证自动捕获用户令牌。
"""

from typing import Any, Callable, Generator
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters.web.security.access import verify_token as api_verify_token
from app.api.endpoints import mediaserver as mediaserver_endpoint
from app.application import playback as playback_app
from app.chain.mediaserver import MediaServerChain
from app.chain.user import UserChain
from app.schemas.event import AuthCredentials
from app.schemas.system import MediaServerConf
from app.schemas.token import TokenPayload


class _InMemorySystemConfig:
    """测试专用的内存系统配置存根，支持原子更新。"""

    def __init__(self) -> None:
        """初始化空配置映射。"""
        self._store: dict[Any, Any] = {}

    def get(self, key: Any) -> Any:
        """按配置键读取值。"""
        return self._store.get(key)

    def set(self, key: Any, value: Any) -> None:
        """写入指定配置键。"""
        self._store[key] = value

    def update_atomically(self, key: Any, updater: Callable[[Any], tuple[Any, Any]]) -> Any:
        """按回调函数原地原子更新配置值。"""
        result, next_value = updater(self._store.get(key))
        self._store[key] = next_value
        return result



@pytest.fixture()
def isolated_playback_env(monkeypatch: pytest.MonkeyPatch) -> Generator[_InMemorySystemConfig, None, None]:
    """隔离内存系统配置与默认密钥，避免污染其他测试。"""
    store = _InMemorySystemConfig()
    monkeypatch.setattr(playback_app, "get_configured_system_config", lambda: store)
    monkeypatch.setattr(playback_app, "get_runtime_setting", lambda _name: "test-secret-key")
    yield store



def test_account_binding_endpoints_and_auxiliary_auth_capture(
    isolated_playback_env: _InMemorySystemConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证账号绑定 REST 接口、密文落库不泄密、以及辅助登录自动留存用户令牌。"""
    configs = [
        MediaServerConf(name="客厅 Emby", type="emby", enabled=True, config={"host": "http://emby.local"}),
        MediaServerConf(name="旧 Jellyfin", type="jellyfin", enabled=True, config={"host": "http://jf.local"}),
    ]
    chain = Mock()
    chain.authenticate_user.side_effect = lambda server, **kwargs: (
        AuthCredentials(
            grant_type="password",
            username=kwargs.get("username"),
            password=kwargs.get("password"),
            mfa_code=None,
            code=None,
            token="emby-secret-user-token",
            service=server,
            channel="Emby",
        )
    )

    monkeypatch.setattr(mediaserver_endpoint, "get_mediaserver_configs", lambda: configs)
    monkeypatch.setattr(mediaserver_endpoint, "MediaServerChain", lambda: chain)

    app = FastAPI()
    app.include_router(mediaserver_endpoint.router, prefix="/api/v1/mediaserver")
    app.dependency_overrides[api_verify_token] = lambda: TokenPayload(sub=7, username="alice")

    with TestClient(app) as client:
        # 1. 初始状态：Emby 为 userdata/unbound，非 Emby 服务器不支持绑定与进度同步
        initial = client.get("/api/v1/mediaserver/account-bindings").json()["data"]
        by_name = {entry["server"]: entry for entry in initial}
        assert by_name["客厅 Emby"]["sync_mode"] == "userdata"
        assert by_name["客厅 Emby"]["status"] == "unbound"
        assert by_name["旧 Jellyfin"]["sync_mode"] == "none"
        assert by_name["旧 Jellyfin"]["status"] == "unsupported"

        # 2. 绑定 Emby 账号：密码不落库，令牌加密落库且响应中绝不回显令牌
        bind_resp = client.post(
            "/api/v1/mediaserver/account-bindings",
            json={"server": "客厅 Emby", "username": "alice_emby", "password": "super-secret-password"},
        )
        assert bind_resp.status_code == 200
        assert "super-secret-password" not in bind_resp.text
        assert "emby-secret-user-token" not in bind_resp.text
        bind_data = bind_resp.json()["data"]
        assert bind_data["bound"] is True
        assert bind_data["sync_mode"] == "session"
        assert bind_data["remote_username"] == "alice_emby"

        # 验证持久化存储中为密文而非明文令牌/密码
        raw_stored = str(isolated_playback_env._store)
        assert "emby-secret-user-token" not in raw_stored
        assert "super-secret-password" not in raw_stored

        # 2.5 错误凭据应返回 400 而非 401，避免触发客户端退出登录
        orig_side_effect = chain.authenticate_user.side_effect
        chain.authenticate_user.side_effect = None
        chain.authenticate_user.return_value = None
        bad_bind = client.post(
            "/api/v1/mediaserver/account-bindings",
            json={"server": "客厅 Emby", "username": "alice_emby", "password": "wrong-password"},
        )
        assert bad_bind.status_code == 400
        assert "wrong-password" not in bad_bind.text
        chain.authenticate_user.side_effect = orig_side_effect

        # 3. 非 Emby 服务器拒绝绑定
        other_bind = client.post(
            "/api/v1/mediaserver/account-bindings",
            json={"server": "旧 Jellyfin", "username": "alice", "password": "secret"},
        )
        assert other_bind.status_code == 400

        # 4. 解绑后恢复 userdata/unbound
        del_resp = client.delete("/api/v1/mediaserver/account-bindings/客厅 Emby")
        assert del_resp.status_code == 200
        after_del = {entry["server"]: entry for entry in client.get("/api/v1/mediaserver/account-bindings").json()["data"]}
        assert after_del["客厅 Emby"]["bound"] is False
        assert after_del["客厅 Emby"]["sync_mode"] == "userdata"

    # 5. 辅助认证成功时自动捕获令牌
    import app.chain.user as user_chain_mod

    monkeypatch.setattr(user_chain_mod, "get_mediaserver_configs", lambda: configs)
    UserChain._capture_auxiliary_mediaserver_token(
        "bob",
        AuthCredentials(
            grant_type="password",
            username="bob_emby",
            password="aux-secret-password",
            mfa_code=None,
            code=None,
            token="aux-emby-tok-999",
            service="客厅 Emby",
            channel="Emby",
        ),
    )
    captured_cred = playback_app.get_user_mediaserver_credential("bob", "客厅 Emby")
    assert captured_cred is not None
    assert captured_cred.token == "aux-emby-tok-999"
    assert captured_cred.source == "auxiliary_auth"



def test_mediaserver_chain_authenticate_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 MediaServerChain 只以密码授权调用一次模块认证，失败时返回 None。"""
    chain = MediaServerChain.__new__(MediaServerChain)
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_run_module(method: str, **kwargs: Any) -> Any:
        calls.append((method, kwargs))
        creds = kwargs["credentials"]
        if creds.grant_type == "password" and creds.password == "secret":
            return AuthCredentials(grant_type="token", username="alice", token="emby-tok")
        return None

    monkeypatch.setattr(chain, "run_module", _fake_run_module)

    pwd_res = chain.authenticate_user("Emby", username="alice", password="secret")
    assert pwd_res is not None and pwd_res.token == "emby-tok"
    assert chain.authenticate_user("Emby", username="alice", password="wrong") is None
    assert [method for method, _ in calls] == ["user_authenticate", "user_authenticate"]
    assert all(kwargs["credentials"].grant_type == "password" for _, kwargs in calls)


def test_user_mediaserver_credential_persists_across_backend_restarts(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    验证后端重启导致 SECRET_KEY 与 RESOURCE_SECRET_KEY 重新随机生成后，已绑定的媒体服务器令牌依然永久有效。
    """
    from app.application.security import token as token_security

    store = _InMemorySystemConfig()
    monkeypatch.setattr(playback_app, "get_configured_system_config", lambda: store)
    config_dir = tmp_path / "config"

    runtime_values = {
        "CONFIG_PATH": config_dir,
        "SECRET_KEY": "boot-1-ephemeral-secret",
        "RESOURCE_SECRET_KEY": "boot-1-ephemeral-resource-secret",
    }
    monkeypatch.setattr(playback_app, "get_runtime_setting", lambda key: runtime_values.get(key))

    saved = playback_app.save_user_mediaserver_credential(
        "alice",
        "MainEmby",
        token="emby-permanent-user-token",
        remote_username="AliceEmby",
        remote_user_id="uid-42",
    )
    assert saved.token == "emby-permanent-user-token"
    assert (config_dir / ".credential_key").is_file()

    # 模拟后端进程重启：清空进程内密钥缓存并轮换所有临时密钥
    token_security._credential_secret_cache.clear()
    runtime_values["SECRET_KEY"] = "boot-2-ephemeral-secret"
    runtime_values["RESOURCE_SECRET_KEY"] = "boot-2-ephemeral-resource-secret"

    restored = playback_app.get_user_mediaserver_credential("alice", "MainEmby")
    assert restored is not None
    assert restored.token == "emby-permanent-user-token"
    assert restored.remote_username == "AliceEmby"
    assert restored.remote_user_id == "uid-42"
    assert restored.invalid is False
