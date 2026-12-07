"""
验证字幕搜索结果中下载链接的签名。
"""

import asyncio
import json

import app.api.endpoints.search as search_endpoint
from app import schemas
from app.application.security.url import SecurityUtils
from app.domain.context import SubtitleInfo

SUBTITLE_SITE_ID = 1001
SUBTITLE_PURPOSE = f"subtitle-download:{SUBTITLE_SITE_ID}"
SUBTITLE_URL = "https://example.test/downloadsubs.php?torrentid=1&subid=2"


class _NeverDisconnectedRequest:
    """
    为 SSE 测试提供始终在线的请求对象。
    """

    async def is_disconnected(self):
        """
        模拟客户端仍保持连接，避免字幕流因断开检测提前退出。
        """
        return False


def _run(coro):
    """
    在同步测试中运行异步 endpoint。
    """
    return asyncio.run(coro)


async def _collect_sse_events(response):
    """
    读取 StreamingResponse 的 SSE 数据并解析为事件字典。
    """
    body = ""
    async for chunk in response.body_iterator:
        if isinstance(chunk, bytes):
            body += chunk.decode("utf-8")
        else:
            body += chunk

    events = []
    for block in body.strip().split("\n\n"):
        if not block:
            continue
        line = block.removeprefix("data: ")
        events.append(json.loads(line))
    return events


def _subtitle_payload(enclosure=SUBTITLE_URL, **overrides):
    """
    构造下载字幕接口入参。
    """
    payload = {
        "site": SUBTITLE_SITE_ID,
        "site_name": "ExampleSite",
        "site_cookie": "client-cookie=1",
        "site_ua": "ClientUA",
        "site_proxy": False,
        "title": "Demo.Movie.2026.zh-cn.srt",
        "enclosure": enclosure,
        "language": "简体中文",
        "size": 1024,
    }
    payload.update(overrides)
    return schemas.SubtitleInfo(**payload)


def test_subtitle_title_search_response_signs_enclosure(monkeypatch):
    """
    普通字幕搜索返回给客户端的下载链接必须带字幕下载专用签名。
    """

    class FakeSearchChain:
        """
        提供固定字幕候选，验证响应链接签名而不查询真实来源。
        """
        async def async_search_subtitles_by_title(self, **_kwargs):
            """
            返回固定站点的字幕候选，供服务端签名投影测试使用。
            """
            return [
                SubtitleInfo(
                    site=SUBTITLE_SITE_ID,
                    site_name="ExampleSite",
                    title="Demo.Movie.2026.zh-cn.srt",
                    enclosure=SUBTITLE_URL,
                    language="简体中文",
                    size=1024,
                )
            ]

    monkeypatch.setattr(search_endpoint, "SearchChain", FakeSearchChain)

    response = _run(search_endpoint.search_subtitle_by_title(keyword="Demo", _=None))

    assert response.success
    signed_url = response.data[0]["enclosure"]
    assert signed_url != SUBTITLE_URL
    assert SecurityUtils.verify_signed_url(signed_url, purpose=SUBTITLE_PURPOSE) == SUBTITLE_URL
    assert SecurityUtils.verify_signed_url(signed_url) is None


def test_subtitle_media_search_response_signs_enclosure(monkeypatch):
    """
    精确媒体字幕搜索返回给客户端的下载链接必须带字幕下载专用签名。
    """

    async def fake_build_subtitle_search_source(**_kwargs):
        async def search_result():
            return [
                SubtitleInfo(
                    site=SUBTITLE_SITE_ID,
                    site_name="ExampleSite",
                    title="Demo.Movie.2026.zh-cn.srt",
                    enclosure=SUBTITLE_URL,
                    language="简体中文",
                    size=1024,
                )
            ]

        return search_result(), ""

    monkeypatch.setattr(
        search_endpoint,
        "_build_subtitle_search_source",
        fake_build_subtitle_search_source,
    )

    response = _run(search_endpoint.search_subtitle_by_id(
        media_source="themoviedb",
        media_id="1",
        _=None,
    ))

    assert response.success
    signed_url = response.data[0]["enclosure"]
    assert signed_url != SUBTITLE_URL
    assert SecurityUtils.verify_signed_url(signed_url, purpose=SUBTITLE_PURPOSE) == SUBTITLE_URL


def test_subtitle_search_sse_events_sign_enclosures(monkeypatch):
    """
    字幕 SSE 的 append/replace/done 事件都应只暴露签名后的下载链接。
    """

    class FakeSearchChain:
        """
        提供固定字幕候选，验证响应链接签名而不查询真实来源。
        """
        def async_search_subtitles_by_title_stream(self, **_kwargs):
            """
            依次返回追加、替换和完成事件，验证字幕流各阶段都进行签名投影。
            """
            async def source():
                for event_type in ("append", "replace", "done"):
                    yield {
                        "type": event_type,
                        "stage": "complete" if event_type == "done" else "searching",
                        "items": [
                            {
                                "site": SUBTITLE_SITE_ID,
                                "site_name": "ExampleSite",
                                "title": f"{event_type}.srt",
                                "enclosure": SUBTITLE_URL,
                                "language": "简体中文",
                                "size": 1024,
                            }
                        ],
                    }

            return source()

    monkeypatch.setattr(search_endpoint, "SearchChain", FakeSearchChain)

    response = _run(
        search_endpoint.search_subtitle_by_title_stream(
            request=_NeverDisconnectedRequest(),
            keyword="Demo",
            _=None,
        )
    )
    events = _run(_collect_sse_events(response))

    assert [event["type"] for event in events] == ["append", "replace", "done"]
    for event in events:
        signed_url = event["items"][0]["enclosure"]
        assert signed_url != SUBTITLE_URL
        assert SecurityUtils.verify_signed_url(signed_url, purpose=SUBTITLE_PURPOSE) == SUBTITLE_URL
