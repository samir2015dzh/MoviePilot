"""
验证媒体服务器 Webhook 事件的旧版 TMDB 身份兼容。
"""

import pytest

from app.schemas.mediaserver import WebhookEventInfo
from app.schemas.types import MediaSource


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
