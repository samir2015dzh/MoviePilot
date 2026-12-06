"""
认证凭据事件模型按授权类型校验必填字段。
"""

import pytest
from pydantic import ValidationError

from app.schemas.event import AuthCredentials


def test_missing_grant_type_defaults_to_password() -> None:
    """
    未声明授权类型时按密码认证处理，并要求用户名和密码。
    """
    credentials = AuthCredentials(username="alice", password="secret")
    assert credentials.grant_type == "password"
    with pytest.raises(ValidationError, match="username and password are required"):
        AuthCredentials(username="alice")


def test_authorization_code_requires_code() -> None:
    """
    授权码认证只要求授权码，缺少时拒绝构造。
    """
    credentials = AuthCredentials(grant_type="authorization_code", code="one-time-code")
    assert credentials.code == "one-time-code"
    with pytest.raises(ValidationError, match="code is required"):
        AuthCredentials(grant_type="authorization_code")
