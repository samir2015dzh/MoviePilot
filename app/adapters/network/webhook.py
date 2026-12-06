"""
出站 webhook 的 HTTP 传输适配器。

只负责把已签名的请求体 POST 到给定地址并返回状态码：不跟随重定向，显式禁用代理
（包括系统代理环境变量），网络异常原样抛出，由应用层转换为不含地址的重试错误。
"""

from __future__ import annotations

from app.adapters.network.http import RequestUtils

# 显式置空各协议代理，requests 合并环境变量时不会再补入系统代理。
_NO_PROXY = {"http": None, "https": None, "all": None}


def post_webhook(url: str, body: bytes, headers: dict[str, str], *, timeout: float) -> int:
    """
    发送一次 webhook POST 请求。

    :param url: 接收方地址
    :param body: 已签名的原始请求体
    :param headers: 签名与事件请求头
    :param timeout: 单次请求超时秒数
    :return: HTTP 状态码
    :raises requests.exceptions.RequestException: 网络错误或超时
    """
    response = RequestUtils(timeout=timeout).post_res(
        url,
        data=body,
        headers=headers,
        allow_redirects=False,
        proxies=dict(_NO_PROXY),
        raise_exception=True,
    )
    if response is None:
        raise ConnectionError("webhook 请求没有返回响应")
    try:
        return int(response.status_code)
    finally:
        response.close()


__all__ = ["post_webhook"]
