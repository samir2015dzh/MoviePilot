"""
GitHub OAuth Device Flow 的网络适配器。
"""

from __future__ import annotations

from typing import Any

from app.adapters.network.http import AsyncRequestUtils
from app.domain.github import (
    GithubAuthPort,
    GithubAuthTransportError,
    GithubDeviceCode,
    GithubSettingsReader,
    GithubTokenExchange,
    GithubUser,
)
from app.runtime.settings import get_runtime_setting

# Device Flow 的 client_id 本身不是秘密；沿用当前内置 Copilot 登录使用的公开应用标识，
# 后续如果注册专用 OAuth App，只需在组合根替换这一常量，不会影响授权协议和存储合同。
GITHUB_DEVICE_CLIENT_ID = "Ov23li8tweQw6odWQebz"


class _RuntimeGithubSettings:
    """
    把 runtime 设置读取端口适配为 GitHub 客户端所需的 get 接口。
    """

    def get(self, key: str, default: Any = None) -> Any:
        """
        读取一个运行时设置，并在启动早期保留默认值语义。
        """
        return get_runtime_setting(key, default)


class GithubAuthClient(GithubAuthPort):
    """
    通过 MoviePilot 统一异步 HTTP 适配器访问 GitHub OAuth API。
    """

    _DEVICE_CODE_URL = "https://github.com/login/device/code"
    _ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"
    _USER_URL = "https://api.github.com/user"

    def __init__(self, settings: GithubSettingsReader | None = None) -> None:
        """
        保存代理、User-Agent 等部署设置提供器。

        :param settings: 代理和请求头配置读取器；省略时读取运行时设置
        """
        self._settings = settings or _RuntimeGithubSettings()

    async def request_device_code(
        self,
        client_id: str,
        scope: str = "read:user",
    ) -> GithubDeviceCode:
        """
        按调用方 scope 请求设备码，默认保留 Copilot 登录的只读用户权限。

        :param client_id: GitHub OAuth 应用的公开客户端标识
        :param scope: 请求的 OAuth 权限范围，默认为只读用户信息
        :return: 设备码、用户授权地址与有效期、轮询间隔
        :raises GithubAuthTransportError: 请求失败、服务端拒绝或设备授权响应无效
        """
        try:
            response = await self._request().post_res(
                self._DEVICE_CODE_URL,
                json={"client_id": client_id, "scope": scope},
                raise_exception=True,
            )
        # 网络异常统一转换为领域传输错误
        except Exception as error:  # noqa: BLE001
            raise GithubAuthTransportError("无法连接 GitHub，请稍后重试。") from error
        payload = self._json_payload(response)
        self._raise_payload_error(payload, "申请 GitHub 设备码失败")
        try:
            return GithubDeviceCode(
                device_code=str(payload["device_code"]),
                user_code=str(payload["user_code"]),
                verification_uri=str(payload.get("verification_uri") or payload.get("verification_url") or ""),
                expires_in=max(int(payload.get("expires_in") or 900), 1),
                interval_seconds=max(int(payload.get("interval") or 5), 1),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise GithubAuthTransportError("GitHub 返回的设备授权信息无效") from error

    async def exchange_device_code(
        self,
        client_id: str,
        device_code: str,
    ) -> GithubTokenExchange:
        """
        轮询 GitHub 设备码，并保留协议层授权状态。

        :param client_id: 申请设备码的 OAuth 应用标识
        :param device_code: GitHub 返回的设备授权码
        :return: 本次轮询的令牌或 OAuth 错误状态；等待授权等状态不作为传输异常
        :raises GithubAuthTransportError: 网络失败或响应不是有效 JSON 对象
        """
        try:
            response = await self._request().post_res(
                self._ACCESS_TOKEN_URL,
                json={
                    "client_id": client_id,
                    "device_code": device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
                raise_exception=True,
            )
        # 网络异常统一转换为领域传输错误
        except Exception as error:  # noqa: BLE001
            raise GithubAuthTransportError("无法连接 GitHub，请稍后重试。") from error
        return self._exchange_payload(self._json_payload(response))

    async def refresh_access_token(
        self,
        client_id: str,
        refresh_token: str,
    ) -> GithubTokenExchange:
        """
        使用 GitHub 返回的 refresh_token 申请新的访问 Token。

        :param client_id: 原授权所属的 OAuth 应用标识
        :param refresh_token: GitHub 颁发的刷新令牌
        :return: 更新后的令牌或服务端返回的 OAuth 错误状态
        :raises GithubAuthTransportError: 网络失败或响应不是有效 JSON 对象
        """
        try:
            response = await self._request().post_res(
                self._ACCESS_TOKEN_URL,
                json={
                    "client_id": client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                },
                raise_exception=True,
            )
        # 网络异常统一转换为领域传输错误
        except Exception as error:  # noqa: BLE001
            raise GithubAuthTransportError("无法连接 GitHub，请稍后重试。") from error
        return self._exchange_payload(self._json_payload(response))

    async def get_user(self, access_token: str) -> GithubUser:
        """
        调用 GitHub 用户接口验证 Token 并读取登录名。

        :param access_token: 用于查询当前用户的 GitHub 访问令牌
        :return: 经响应校验的数字用户 ID 与登录名
        :raises GithubAuthTransportError: 请求失败、令牌失效或用户信息无效；401 响应会标记 unauthorized
        """
        try:
            response = await self._request(headers={"Authorization": f"Bearer {access_token}"}).get_res(
                self._USER_URL,
                raise_exception=True,
            )
        # 网络异常统一转换为领域传输错误
        except Exception as error:  # noqa: BLE001
            raise GithubAuthTransportError("无法连接 GitHub，请稍后重试。") from error
        if response is None:
            raise GithubAuthTransportError("GitHub 未返回用户校验结果")
        if response.status_code == 401:
            raise GithubAuthTransportError("GitHub Token 已失效", unauthorized=True)
        if response.status_code >= 400:
            raise GithubAuthTransportError("GitHub Token 校验失败")
        payload = self._json_payload(response)
        login = str(payload.get("login") or "").strip()
        if not login:
            raise GithubAuthTransportError("GitHub 未返回用户信息")
        user_id = payload.get("id")
        if not isinstance(user_id, int) or user_id <= 0:
            raise GithubAuthTransportError("GitHub 未返回有效的用户身份")
        return GithubUser(login=login, user_id=user_id)

    def _request(self, *, headers: dict[str, str] | None = None) -> AsyncRequestUtils:
        """
        构造 GitHub 请求客户端，不复用当前业务 Token 请求头。

        :param headers: 合并到默认 JSON 请求头的附加字段，可显式提供授权信息
        :return: 超时 20 秒、验证证书且不读取环境代理的异步请求适配器
        """
        request_headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": str(self._settings.get("USER_AGENT") or "MoviePilot"),
        }
        request_headers.update(headers or {})
        return AsyncRequestUtils(
            headers=request_headers,
            proxies=self._settings.get("PROXY"),
            timeout=20,
            verify=True,
            trust_env=False,
        )

    @staticmethod
    def _json_payload(response: Any) -> dict[str, Any]:
        """
        读取 GitHub JSON 响应，避免把原始响应文本写入业务错误。

        :param response: 提供 json 方法的 HTTP 响应
        :return: 解析后的 JSON 对象
        :raises GithubAuthTransportError: 解析失败或响应顶层不是对象
        """
        try:
            payload = response.json()
        # 外部 JSON 异常统一收敛
        except Exception as error:  # noqa: BLE001
            raise GithubAuthTransportError("GitHub 返回了无效响应") from error
        if not isinstance(payload, dict):
            raise GithubAuthTransportError("GitHub 返回了无效响应")
        return payload

    @staticmethod
    def _raise_payload_error(payload: dict[str, Any], message: str) -> None:
        """
        将 GitHub OAuth 错误字段转换为不泄露响应原文的业务异常。

        :param payload: 已解析的 OAuth 响应对象
        :param message: 发现错误时使用的安全错误说明
        :raises GithubAuthTransportError: 响应带有非空 error 字段
        """
        if payload.get("error"):
            raise GithubAuthTransportError(message)

    @classmethod
    def _exchange_payload(cls, payload: dict[str, Any]) -> GithubTokenExchange:
        """
        把设备码或刷新响应转换为统一 Token 交换结果。

        :param payload: 设备授权或刷新令牌的响应对象
        :return: 规范化后的令牌和错误状态；缺失或无法转换的可选值为 None
        """
        return GithubTokenExchange(
            access_token=cls._optional_text(payload.get("access_token")),
            refresh_token=cls._optional_text(payload.get("refresh_token")),
            expires_in=cls._optional_int(payload.get("expires_in")),
            refresh_token_expires_in=cls._optional_int(payload.get("refresh_token_expires_in")),
            scope=cls._optional_text(payload.get("scope")),
            error=cls._optional_text(payload.get("error")),
        )

    @staticmethod
    def _optional_text(value: Any) -> str | None:
        """
        规范化 GitHub 响应中的可选文本字段。

        :param value: 服务端返回的可选文本值
        :return: 转为文本并去除首尾空白后的值；空值或假值返回 None
        """
        text = str(value or "").strip()
        return text or None

    @staticmethod
    def _optional_int(value: Any) -> int | None:
        """
        规范化 GitHub 响应中的可选整数时间字段。

        :param value: 服务端返回的秒数或其他可转整数值
        :return: 转换后的整数；缺失或不可转换时返回 None
        """
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None
