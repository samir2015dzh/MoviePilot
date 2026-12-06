"""
验证媒体服务器查询沿用用户绑定身份，以及 Webhook 事件的旧版 TMDB 身份兼容。
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app.api.endpoints import mediaserver
from app.schemas.mediaserver import WebhookEventInfo
from app.schemas.types import MediaSource


@pytest.mark.parametrize("invalid", [True, False])
def test_browse_options_preserve_bound_identity_or_refuse_invalid_binding(monkeypatch, invalid):
    """
    媒体库与正在播放沿用服务端绑定记录，失效绑定不得退回本地同名用户。

    :param monkeypatch: 受控替身管理器
    :param invalid: 绑定是否已失效
    """
    binding = SimpleNamespace(invalid=invalid, token="personal-token", remote_username="remote-user")
    lookup = Mock(return_value=binding)
    monkeypatch.setattr(mediaserver, "get_user_mediaserver_credential", lookup)
    if invalid:
        with pytest.raises(HTTPException) as caught:
            mediaserver._browse_user_options("local-user", "home")
        assert caught.value.status_code == 403
    else:
        assert mediaserver._browse_user_options("local-user", "home") == {
            "username": "remote-user", "user_token": "personal-token",
        }
    lookup.assert_called_once_with("local-user", "home", include_invalid=True)


def test_browse_options_fall_back_to_local_username_without_binding(monkeypatch):
    """
    未绑定账号时按当前 MoviePilot 用户名查询，绑定记录带远端用户标识时一并透传。

    :param monkeypatch: 受控替身管理器
    """
    monkeypatch.setattr(mediaserver, "get_user_mediaserver_credential", Mock(return_value=None))
    assert mediaserver._browse_user_options("local-user", "home") == {"username": "local-user"}

    binding = SimpleNamespace(invalid=False, token="t", remote_username="remote", remote_user_id="uid-1")
    monkeypatch.setattr(mediaserver, "get_user_mediaserver_credential", Mock(return_value=binding))
    assert mediaserver._browse_user_options("local-user", "home") == {
        "username": "remote", "user_token": "t", "remote_user_id": "uid-1",
    }


def test_webhook_event_info_keeps_legacy_tmdb_identity():
    """
    Webhook 事件的旧版 tmdb_id 写入与读取映射到规范媒体身份，不完整身份被拒绝。
    """
    legacy_evt = WebhookEventInfo.model_validate({"tmdb_id": 12345})
    assert legacy_evt.media_source == MediaSource.TMDB and legacy_evt.tmdb_id == "12345"
    legacy_evt.tmdb_id = 67890
    assert legacy_evt.media_id == "67890"
    legacy_evt.tmdb_id = None
    assert legacy_evt.media_source is None and legacy_evt.tmdb_id is None
    with pytest.raises(ValueError):
        WebhookEventInfo.model_validate({"media_source": MediaSource.TMDB})
    with pytest.raises(ValueError):
        WebhookEventInfo.model_validate({"media_source": MediaSource.TMDB, "media_id": "0"})
