"""
GitHub OAuth 网络适配器的请求构造、响应规范化与错误收敛测试。
"""

from types import SimpleNamespace
from typing import Any

import pytest

import app.adapters.external.github as github_adapter
from app.adapters.external.github import GithubAuthClient
from app.domain.github import GithubAuthTransportError, GithubDeviceCode, GithubTokenExchange, GithubUser


def _response(payload: Any, status_code: int = 200) -> SimpleNamespace:
    """
    构造返回固定 JSON 载荷的响应替身。

    :param payload: json() 返回的值；传入异常实例时 json() 抛出该异常
    :param status_code: HTTP 状态码
    :return: 带 status_code 与 json 方法的响应替身
    """

    def json() -> Any:
        """
        返回或抛出预设的 JSON 解析结果。
        """
        if isinstance(payload, Exception):
            raise payload
        return payload

    return SimpleNamespace(status_code=status_code, json=json)


class _RecordingRequest:
    """
    替换 AsyncRequestUtils，记录构造参数与请求，并按顺序回放预设结果。

    :cvar built: 每次构造客户端时传入的关键字参数
    :cvar calls: 每次请求的方法、地址与关键字参数
    :cvar results: 待回放的响应或异常，按请求顺序弹出
    """

    built: list[dict[str, Any]] = []
    calls: list[tuple[str, str, dict[str, Any]]] = []
    results: list[Any] = []

    def __init__(self, **kwargs: Any) -> None:
        """
        记录适配器构造请求客户端时使用的参数。

        :param kwargs: 请求头、代理、超时等构造参数
        """
        type(self).built.append(kwargs)

    @classmethod
    def _next(cls, method: str, url: str, kwargs: dict[str, Any]) -> Any:
        """
        记录请求并返回下一个预设结果，异常实例直接抛出。

        :param method: 请求方法名称
        :param url: 请求地址
        :param kwargs: 请求关键字参数
        :return: 预设响应
        """
        cls.calls.append((method, url, kwargs))
        result = cls.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def post_res(self, url: str, **kwargs: Any) -> Any:
        """
        回放 POST 请求结果。

        :param url: 请求地址
        :param kwargs: JSON 载荷等请求参数
        :return: 预设响应
        """
        return self._next("post", url, kwargs)

    async def get_res(self, url: str, **kwargs: Any) -> Any:
        """
        回放 GET 请求结果。

        :param url: 请求地址
        :param kwargs: 请求参数
        :return: 预设响应
        """
        return self._next("get", url, kwargs)


@pytest.fixture
def requests(monkeypatch) -> type[_RecordingRequest]:
    """
    为每个用例提供独立记录的请求替身，不发起真实网络访问。

    :param monkeypatch: pytest 提供的属性替换工具
    :return: 已替换进适配器模块的请求替身类型
    """
    monkeypatch.setattr(_RecordingRequest, "built", [])
    monkeypatch.setattr(_RecordingRequest, "calls", [])
    monkeypatch.setattr(_RecordingRequest, "results", [])
    monkeypatch.setattr(github_adapter, "AsyncRequestUtils", _RecordingRequest)
    return _RecordingRequest


def _client() -> GithubAuthClient:
    """
    构造使用固定部署设置的适配器。

    :return: 代理与 User-Agent 均来自测试设置的 GitHub 客户端
    """
    settings = {"PROXY": {"https": "http://proxy.invalid:7890"}, "USER_AGENT": "MoviePilot/test"}
    return GithubAuthClient(SimpleNamespace(get=lambda key, default=None: settings.get(key, default)))


@pytest.mark.asyncio
async def test_get_user_sends_bearer_token_through_configured_proxy(requests) -> None:
    """
    用户核验携带调用方 Token，使用部署代理与 User-Agent，且不读取环境代理。
    """
    requests.results.append(_response({"login": " artist ", "id": 42}))

    user = await _client().get_user("token-value")

    assert user == GithubUser(login="artist", user_id=42)
    assert requests.calls == [("get", "https://api.github.com/user", {"raise_exception": True})]
    assert requests.built == [{
        "headers": {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "MoviePilot/test",
            "Authorization": "Bearer token-value",
        },
        "proxies": {"https": "http://proxy.invalid:7890"},
        "timeout": 20,
        "verify": True,
        "trust_env": False,
    }]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "message", "unauthorized"),
    [
        (RuntimeError("offline"), "无法连接 GitHub，请稍后重试。", False),
        (None, "GitHub 未返回用户校验结果", False),
        (_response({}, status_code=401), "GitHub Token 已失效", True),
        (_response({}, status_code=403), "GitHub Token 校验失败", False),
        (_response(ValueError("bad json")), "GitHub 返回了无效响应", False),
        (_response(["not", "object"]), "GitHub 返回了无效响应", False),
        (_response({"login": " ", "id": 42}), "GitHub 未返回用户信息", False),
        (_response({"login": "artist", "id": "42"}), "GitHub 未返回有效的用户身份", False),
        (_response({"login": "artist", "id": 0}), "GitHub 未返回有效的用户身份", False),
    ],
)
async def test_get_user_maps_failures_to_safe_transport_errors(requests, result, message, unauthorized) -> None:
    """
    传输失败、失效 Token 与无效身份都收敛为不含响应原文的领域错误，仅 401 标记失效。

    :param result: 请求替身回放的响应或异常
    :param message: 期望的安全错误说明
    :param unauthorized: 是否应标记 Token 失效
    """
    requests.results.append(result)

    with pytest.raises(GithubAuthTransportError) as captured:
        await _client().get_user("token-value")

    assert str(captured.value) == message
    assert captured.value.unauthorized is unauthorized


@pytest.mark.asyncio
async def test_request_device_code_normalizes_payload_defaults(requests) -> None:
    """
    设备码请求按调用方 scope 提交，兼容 verification_url，并为缺失的有效期与间隔补默认值。
    """
    requests.results.append(_response({
        "device_code": "device", "user_code": "ABCD-1234", "verification_url": "https://github.com/login/device",
        "expires_in": 0, "interval": None,
    }))

    code = await _client().request_device_code("client", scope="repo")

    assert code == GithubDeviceCode(
        device_code="device", user_code="ABCD-1234", verification_uri="https://github.com/login/device",
        expires_in=900, interval_seconds=5,
    )
    assert requests.calls == [(
        "post", "https://github.com/login/device/code",
        {"json": {"client_id": "client", "scope": "repo"}, "raise_exception": True},
    )]
    assert "Authorization" not in requests.built[0]["headers"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "message"),
    [
        (RuntimeError("offline"), "无法连接 GitHub，请稍后重试。"),
        (_response({"error": "unauthorized_client"}), "申请 GitHub 设备码失败"),
        (_response({"user_code": "ABCD-1234"}), "GitHub 返回的设备授权信息无效"),
        (_response({"device_code": "d", "user_code": "u", "interval": "fast"}), "GitHub 返回的设备授权信息无效"),
    ],
)
async def test_request_device_code_rejects_failed_or_malformed_response(requests, result, message) -> None:
    """
    设备码请求的网络失败、OAuth 错误和缺字段响应均转换为安全的传输错误。

    :param result: 请求替身回放的响应或异常
    :param message: 期望的安全错误说明
    """
    requests.results.append(result)

    with pytest.raises(GithubAuthTransportError, match=message):
        await _client().request_device_code("client")


@pytest.mark.asyncio
async def test_exchange_device_code_keeps_oauth_state_and_normalizes_fields(requests) -> None:
    """
    设备码轮询保留 OAuth 错误状态，空白文本与无法转换的时间字段规范化为 None。
    """
    requests.results.append(_response({"error": "authorization_pending", "access_token": " ", "expires_in": "soon"}))

    exchange = await _client().exchange_device_code("client", "device")

    assert exchange == GithubTokenExchange(error="authorization_pending")
    assert requests.calls[0][2]["json"] == {
        "client_id": "client",
        "device_code": "device",
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
    }


@pytest.mark.asyncio
async def test_refresh_access_token_returns_rotated_tokens(requests) -> None:
    """
    刷新请求提交 refresh_token 授权类型，并返回新的令牌、有效期与授权范围。
    """
    requests.results.append(_response({
        "access_token": "new-access", "refresh_token": "new-refresh", "expires_in": "28800",
        "refresh_token_expires_in": 15897600, "scope": "repo workflow",
    }))

    exchange = await _client().refresh_access_token("client", "old-refresh")

    assert exchange == GithubTokenExchange(
        access_token="new-access", refresh_token="new-refresh", expires_in=28800,
        refresh_token_expires_in=15897600, scope="repo workflow",
    )
    assert requests.calls[0][2]["json"] == {
        "client_id": "client", "grant_type": "refresh_token", "refresh_token": "old-refresh",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["exchange_device_code", "refresh_access_token"])
async def test_token_requests_map_transport_failure(requests, operation) -> None:
    """
    令牌交换与刷新的网络异常不泄露原始错误，统一提示稍后重试。

    :param operation: 待验证的令牌请求方法名
    """
    requests.results.append(RuntimeError("connection reset with secret detail"))

    with pytest.raises(GithubAuthTransportError, match="无法连接 GitHub，请稍后重试。"):
        await getattr(_client(), operation)("client", "value")


def test_default_settings_reader_uses_runtime_settings(monkeypatch) -> None:
    """
    未注入部署设置时，适配器经 runtime 设置读取并保留默认值语义。

    :param monkeypatch: pytest 提供的属性替换工具
    """
    monkeypatch.setattr(github_adapter, "get_runtime_setting", lambda key, default=None: {"PROXY": "p"}.get(key, default))

    settings = github_adapter._RuntimeGithubSettings()

    assert settings.get("PROXY") == "p"
    assert settings.get("MISSING", "fallback") == "fallback"
    assert isinstance(GithubAuthClient()._settings, github_adapter._RuntimeGithubSettings)
