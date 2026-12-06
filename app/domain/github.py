"""
GitHub 授权边界使用的领域协议与不可变数据结构。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

# PR Skill 需要读写仓库并推送工作流文件，反馈 Skill 需要创建 Issue。
GITHUB_DEVICE_AUTH_SCOPES = ("read:user", "repo", "workflow")


class GithubAuthTransportError(RuntimeError):
    """
    表示 GitHub 授权外部传输或响应协议失败。
    """

    def __init__(self, message: str, *, unauthorized: bool = False) -> None:
        """
        保存不含外部响应原文的错误信息及 Token 失效标记。
        """
        super().__init__(message)
        self.unauthorized = unauthorized


@dataclass(frozen=True, slots=True)
class GithubDeviceCode:
    """
    GitHub Device Flow 返回的设备码信息。

    :param device_code: 用于轮询授权结果的设备码，不向用户展示
    :param user_code: 供用户在 GitHub 授权页面输入的验证码
    :param verification_uri: 用户完成设备授权的页面地址
    :param expires_in: 设备码有效时长，单位为秒
    :param interval_seconds: GitHub 要求的最短授权轮询间隔，单位为秒
    """

    device_code: str
    user_code: str
    verification_uri: str
    expires_in: int
    interval_seconds: int


@dataclass(frozen=True, slots=True)
class GithubTokenExchange:
    """
    GitHub 设备码或刷新请求的规范化结果。

    :param access_token: 授权成功后的访问令牌；尚未授权或失败时为 None
    :param refresh_token: 用于更新访问令牌的刷新令牌；未返回时为 None
    :param expires_in: 访问令牌有效时长，单位为秒；未返回时为 None
    :param refresh_token_expires_in: 刷新令牌有效时长，单位为秒；未返回时为 None
    :param scope: GitHub 返回的授权范围文本；未返回时为 None
    :param error: GitHub OAuth 错误代码；成功时为 None
    """

    access_token: str | None = None
    refresh_token: str | None = None
    expires_in: int | None = None
    refresh_token_expires_in: int | None = None
    scope: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class GithubUser:
    """
    GitHub 当前用户的最小身份摘要。

    :param login: GitHub 核验后的登录名
    :param user_id: GitHub 分配的数字用户标识；兼容未提供标识时默认为 0
    """

    login: str
    user_id: int = 0


class GithubAuthPort(Protocol):
    """
    GitHub OAuth 外部协议所需的最小传输端口。
    """

    async def request_device_code(
        self,
        client_id: str,
        scope: str = "read:user",
    ) -> GithubDeviceCode:
        """
        按调用方 scope 申请设备码，默认保留 Copilot 登录的只读用户权限。

        :param client_id: GitHub OAuth 应用的客户端标识
        :param scope: 空格分隔的权限范围，默认仅申请 read:user
        :return: 设备码、用户验证码、授权地址、有效期及轮询间隔
        :raises GithubAuthTransportError: 外部传输失败或响应不符合约定协议
        """
        ...

    async def exchange_device_code(
        self,
        client_id: str,
        device_code: str,
    ) -> GithubTokenExchange:
        """
        交换设备码并返回授权状态或 Token。

        :param client_id: 申请设备码时使用的 OAuth 客户端标识
        :param device_code: GitHub 签发的设备码
        :return: 令牌交换结果，未完成或被拒绝的授权状态通过 error 字段表达
        :raises GithubAuthTransportError: 外部传输失败或响应不符合约定协议
        """
        ...

    async def refresh_access_token(
        self,
        client_id: str,
        refresh_token: str,
    ) -> GithubTokenExchange:
        """
        使用 GitHub OAuth 刷新 Token。

        :param client_id: GitHub OAuth 应用的客户端标识
        :param refresh_token: 已保存的 OAuth 刷新令牌
        :return: 刷新后的令牌信息，OAuth 错误通过 error 字段表达
        :raises GithubAuthTransportError: 外部传输失败或响应不符合约定协议
        """
        ...

    async def get_user(self, access_token: str) -> GithubUser:
        """
        校验 Token 并读取 GitHub 登录名。

        :param access_token: 待校验的 GitHub 访问令牌
        :return: 令牌所属的 GitHub 登录名和数字用户标识
        :raises GithubAuthTransportError: 外部传输失败或响应不符合约定协议
        """
        ...


class GithubSettingsReader(Protocol):
    """
    为 GitHub 网络适配器提供最小只读部署设置接口。
    """

    def get(self, key: str, default: Any = None) -> Any:
        """
        读取一个部署设置值。

        :param key: 部署设置名称
        :param default: 设置缺失时返回的默认值
        :return: 对应设置的值，缺失时返回 default
        """
        ...
