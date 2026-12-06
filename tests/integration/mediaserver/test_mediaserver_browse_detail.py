"""
覆盖媒体服务器统一浏览、筛选、三层详情、播前音轨字幕与进度回传链路。
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.endpoints import mediaserver
from app.chain.mediaserver import MediaServerChain
from app.modules._base.embybrowse import (
    EmbyBrowseConfig,
    emby_browse_items,
    emby_filter_options,
    emby_item_detail,
    emby_report_progress,
    emby_search_library,
    emby_season_episodes,
    emby_seasons,
    emby_set_played,
    emby_stream_url,
    emby_subtitle_url,
)
from app.schemas.mediaserver import (
    MediaServerBrowseItem,
    MediaServerBrowsePage,
    MediaServerChapter,
    MediaServerFilterOptions,
    MediaServerItem,
    MediaServerItemDetail,
    MediaServerMediaSource,
    MediaServerMediaStream,
    MediaServerPerson,
)
from app.schemas.token import TokenPayload
from app.schemas.types import MediaSource, MediaType


def _mock_response(payload: object, status_code: int = 200) -> Mock:
    """构造简易 HTTP 响应桩对象。"""
    resp = Mock(status_code=status_code)
    resp.json.return_value = payload
    return resp


def _emby_config(http_mock: Mock) -> EmbyBrowseConfig:
    """构造用于单测的 Emby 协议配置。"""
    return EmbyBrowseConfig(
        host="http://emby.test/",
        api_key="test-key",
        user_id="user-1",
        server_type="emby",
        play_host="http://emby.test/",
        server_id="srv-1",
        request_factory=lambda: http_mock,
        play_url_builder=lambda item_id: f"http://emby.test/web/index.html#!/item?id={item_id}",
    )


@pytest.mark.parametrize(
    "item_type,user_data,expected",
    [
        ("Series", {"Played": False, "UnplayedItemCount": 8}, (False, 8)),
        ("Season", {"Played": True, "UnplayedItemCount": 3}, (True, 3)),
        ("Season", {"Played": True, "UnplayedItemCount": 0}, (True, 0)),
        ("Series", {}, (None, None)),
        ("Series", None, (None, None)),
        ("Series", {"Played": "false", "UnplayedItemCount": -1}, (None, None)),
        ("Series", {"UnplayedItemCount": True}, (None, None)),
        ("Series", {"UnplayedItemCount": "8"}, (None, None)),
        ("Series", {"UnplayedItemCount": 1.5}, (None, None)),
        ("Movie", {"Played": True, "UnplayedItemCount": 8}, (True, None)),
        ("Episode", {"Played": False, "UnplayedItemCount": 8}, (False, None)),
    ],
)
def test_emby_browse_watch_state(item_type, user_data, expected) -> None:
    """
    浏览响应保留当前条目的真实观看状态，非法值未知且不能用子条目总数补齐。

    :param item_type: 海报对应的条目范围
    :param user_data: 服务端原样提供的用户状态
    :param expected: 预期的看完标记与未看集数
    """
    http = Mock()
    cfg = EmbyBrowseConfig(
        host="http://media.test/", api_key="test-key", user_id="viewer-1",
        server_type="emby", request_factory=lambda: http,
    )
    http.get_res.return_value = _mock_response({"Items": [{
        "Id": "item-1", "Name": "测试条目", "Type": item_type, "ChildCount": 99, "UserData": user_data,
    }]})

    page = emby_browse_items(cfg, library_id="tv")

    assert page is not None
    item = page.items[0]
    assert (item.played, item.unplayed_count) == expected
    assert item.model_dump()["unplayed_count"] == expected[1]
    assert http.get_res.call_count == 1
    url, params = http.get_res.call_args.args
    assert url == "http://media.test/emby/Users/viewer-1/Items"
    assert params["EnableUserData"] == "true"


def test_emby_browse_refresh_keeps_user_and_season_scopes() -> None:
    """
    刷新重新读取同一用户的数字，季列表不借用整剧或其他用户的计数，查询失败不重放旧结果。
    """
    http = Mock()
    cfg = _emby_config(http)
    series = {"Id": "series-1", "Name": "测试剧集", "Type": "Series", "UserData": {"UnplayedItemCount": 8}}
    http.get_res.return_value = _mock_response({"Items": [series]})
    assert emby_browse_items(cfg).items[0].unplayed_count == 8
    http.get_res.return_value = _mock_response({"Items": [{**series, "UserData": {"UnplayedItemCount": 7}}]})
    assert emby_browse_items(cfg).items[0].unplayed_count == 7
    http.get_res.return_value = _mock_response({"Items": [{
        "Id": "season-1", "Name": "第 1 季", "Type": "Season", "UserData": {"UnplayedItemCount": 3},
    }]})
    assert emby_seasons(cfg, "series-1")[0].unplayed_count == 3
    assert http.get_res.call_args.args[1]["UserId"] == "user-1"
    assert http.get_res.call_args.args[1]["EnableUserData"] == "true"
    other_cfg = EmbyBrowseConfig(
        host=cfg.host, api_key=cfg.api_key, user_id="viewer-2", server_type="emby", request_factory=lambda: http,
    )
    http.get_res.return_value = _mock_response({"Items": [{**series, "UserData": {"UnplayedItemCount": 2}}]})
    assert emby_browse_items(other_cfg).items[0].unplayed_count == 2
    assert "/Users/viewer-2/Items" in http.get_res.call_args.args[0]
    http.get_res.return_value = _mock_response({}, status_code=403)
    assert emby_browse_items(cfg) is None


def test_emby_browse_filters_detail_seasons_episodes_and_subtitles() -> None:
    """验证 Emby 系浏览、筛选、三层详情、音轨字幕提取、流地址和进度回传。"""
    http = Mock()
    cfg = _emby_config(http)

    # 1. Browse
    http.get_res.return_value = _mock_response(
        {
            "TotalRecordCount": 2,
            "Items": [
                {
                    "Id": "m-1",
                    "Name": "星际穿越",
                    "OriginalTitle": "Interstellar",
                    "Type": "Movie",
                    "ProductionYear": 2014,
                    "PremiereDate": "2014-11-07T00:00:00Z",
                    "CommunityRating": 8.7,
                    "RunTimeTicks": 101_400_000_000,
                    "ImageTags": {"Primary": "p1"},
                    "BackdropImageTags": ["b1"],
                    "UserData": {"Played": False, "PlaybackPositionTicks": 50_700_000_000},
                }
            ],
        }
    )
    page = emby_browse_items(
        cfg,
        library_id="lib-1",
        genre="科幻",
        year=2014,
        played_filter="unplayed",
        sort_by="rating",
        sort_order="desc",
        keyword="星际",
        start_index=0,
        limit=20,
    )
    assert page is not None
    assert page.total_count == 2
    assert page.has_more is True
    assert len(page.items) == 1
    assert page.items[0].item_id == "m-1"
    assert page.items[0].played_percentage == 50.0
    assert page.items[0].resume_position_ms == 5_070_000

    # 2. Filter options
    http.get_res.return_value = _mock_response({"Genres": ["科幻", "动作"], "Years": [2024, 2014]})
    filters = emby_filter_options(cfg, library_id="lib-1")
    assert filters.genres == ["科幻", "动作"]
    assert filters.years == [2024, 2014]
    assert "date_created" in filters.sort_options

    # 3. Item detail with multi-source & audio/subtitle streams
    http.get_res.return_value = _mock_response(
        {
            "Id": "ep-1",
            "Name": "第一集",
            "Type": "Episode",
            "SeriesId": "series-1",
            "SeriesName": "测试剧集",
            "SeasonId": "season-1",
            "SeasonName": "第 1 季",
            "ParentIndexNumber": 1,
            "IndexNumber": 1,
            "Overview": "分集简介",
            "Taglines": ["精彩开篇"],
            "Chapters": [{"StartPositionTicks": 0, "Name": "Opening"}, {"StartPositionTicks": 900000000, "Name": "正片"}],
            "Genres": ["剧情"],
            "Studios": [{"Name": "HBO"}],
            "People": [{"Id": "actor-1", "Name": "张三", "Role": "主角", "Type": "Actor", "PrimaryImageTag": "a1"}],
            "ProviderIds": {"Tmdb": "1399", "Imdb": "tt0944947"},
            "RunTimeTicks": 36_000_000_000,
            "ImageTags": {"Primary": "still-1"},
            "ParentBackdropItemId": "series-1",
            "ParentBackdropImageTags": ["sb-1"],
            "MediaSources": [
                {
                    "Id": "src-4k",
                    "Name": "4K HDR",
                    "Container": "mkv",
                    "Size": 4_000_000_000,
                    "Bitrate": 15_000_000,
                    "RunTimeTicks": 36_000_000_000,
                    "MediaStreams": [
                        {"Index": 0, "Type": "Video", "Codec": "hevc", "Width": 3840, "Height": 2160, "VideoRange": "HDR"},
                        {"Index": 1, "Type": "Audio", "Codec": "eac3", "Language": "eng", "DisplayTitle": "英语 EAC3 5.1", "Channels": 6, "ChannelLayout": "5.1", "IsDefault": True},
                        {"Index": 2, "Type": "Subtitle", "Codec": "ass", "Language": "chi", "DisplayTitle": "简体中文 (内嵌)", "IsExternal": False},
                        {"Index": 3, "Type": "Subtitle", "Codec": "subrip", "Language": "chi", "DisplayTitle": "简体中文 (外挂)", "IsExternal": True},
                    ],
                }
            ],
            "CommunityRating": 8.4,
            "CriticRating": 92,
        }
    )
    detail = emby_item_detail(cfg, "ep-1")
    assert detail is not None
    assert [(c.start_ms, c.title) for c in detail.chapters] == [(0, "Opening"), (90000, "正片")]
    assert detail.item_type == "Episode"
    assert detail.series_id == "series-1"
    assert detail.season_id == "season-1"
    assert detail.tmdb_id == "1399"
    assert detail.media_source == MediaSource.TMDB
    assert detail.critic_rating == 92.0
    assert [(r.source, r.value, r.scale) for r in detail.ratings] == [
        ("imdb", 8.4, "ten"),
        ("rottentomatoes", 92.0, "percent"),
    ]
    assert detail.can_play is True
    assert len(detail.media_sources) == 1
    streams = detail.media_sources[0].streams
    assert [s.type for s in streams] == ["video", "audio", "subtitle", "subtitle"]
    assert streams[2].subtitle_id is None
    assert streams[3].subtitle_id == "ms:src-4k:3.srt"

    # 4. Subtitle URL & Stream URL with explicit media_source_id
    sub_url = emby_subtitle_url(cfg, "ep-1", "ms:src-4k:3.srt")
    assert sub_url == "http://emby.test/emby/Videos/ep-1/src-4k/Subtitles/3/Stream.srt?api_key=test-key"
    assert emby_subtitle_url(cfg, "ep-1", "invalid.srt") is None

    stream_url = emby_stream_url(cfg, "ep-1", media_source_id="src-4k")
    assert stream_url is not None
    assert "MediaSourceId=src-4k" in stream_url

    # 5. Seasons & Season Episodes
    http.get_res.return_value = _mock_response(
        {"Items": [{"Id": "season-2", "Name": "第 2 季", "Type": "Season", "IndexNumber": 2}, {"Id": "season-1", "Name": "第 1 季", "Type": "Season", "IndexNumber": 1}]}
    )
    seasons = emby_seasons(cfg, "series-1")
    assert seasons is not None
    assert [s.season_number for s in seasons] == [1, 2]

    http.get_res.return_value = _mock_response(
        {"Items": [{"Id": "ep-2", "Name": "第二集", "Type": "Episode", "ParentIndexNumber": 1, "IndexNumber": 2}]}
    )
    episodes = emby_season_episodes(cfg, "series-1", season_id="season-1")
    assert episodes is not None
    assert episodes[0].subtitle == "S01E02"

    # 6. Search including Movie
    http.get_res.return_value = _mock_response(
        {"Items": [{"Id": "m-1", "Name": "星际穿越", "Type": "Movie", "ProductionYear": 2014}]}
    )
    search_res = emby_search_library(cfg, "星际", [MediaType.MOVIE.value, MediaType.TV.value], 10)
    assert len(search_res) == 1
    assert search_res[0].type == MediaType.MOVIE.value

    # 7. Progress report (API Key 兜底 UserData 与用户令牌实时 Sessions 双模式)
    http.post_res.return_value = Mock(status_code=200)
    assert emby_report_progress(cfg, "ep-1", 120_000, media_source_id="src-4k", state="paused") is True
    assert http.post_res.call_args.kwargs["json"]["PlaybackPositionTicks"] == 1_200_000_000

    http.post_res.reset_mock()
    http.post_res.return_value = Mock(status_code=204)
    assert emby_report_progress(
        cfg, "ep-1", 120_000, media_source_id="src-4k", state="paused", user_token="user-access-token",
    ) is True
    assert http.post_res.call_args.kwargs["json"]["PositionTicks"] == 1_200_000_000

    # 8. Emby API Key 兜底：当 POST .../UserData 返回 404/405 时自动回退到 PlaystateService PlayingItems
    http.post_res.reset_mock()
    http.delete_res.reset_mock()
    http.post_res.side_effect = [Mock(status_code=405), Mock(status_code=204)]
    assert emby_report_progress(cfg, "ep-1", 180_000, media_source_id="src-4k", state="paused", is_paused=True) is True
    assert http.post_res.call_count == 2
    assert "/PlayingItems/ep-1/Progress" in http.post_res.call_args.kwargs["url"]
    assert http.post_res.call_args.kwargs["params"]["PositionTicks"] == 1_800_000_000
    assert http.post_res.call_args.kwargs["params"]["IsPaused"] == "true"

    http.post_res.side_effect = None
    http.post_res.return_value = Mock(status_code=404)
    http.delete_res.return_value = Mock(status_code=204)
    assert emby_report_progress(cfg, "ep-1", 240_000, media_source_id="src-4k", state="stopped") is True
    assert "/PlayingItems/ep-1" in http.delete_res.call_args.kwargs["url"]
    assert http.delete_res.call_args.kwargs["params"]["PositionTicks"] == 2_400_000_000


def test_chain_signs_browse_and_detail_images(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 MediaServerChain 对浏览、详情、演职员、季与分集图片统一签名。"""
    chain = object.__new__(MediaServerChain)
    monkeypatch.setattr(chain, "_sign_image_url", lambda url: f"signed:{url}" if url else url)
    detail = MediaServerItemDetail(
        item_id="1",
        title="演示",
        poster="http://img/p",
        backdrop="http://img/b",
        thumb="http://img/t",
        people=[MediaServerPerson(name="演员", image="http://img/a")],
    )
    page = MediaServerBrowsePage(
        items=[MediaServerBrowseItem(item_id="1", title="演示", poster="http://img/p")],
        total_count=1,
    )
    monkeypatch.setattr(chain, "run_module", Mock(side_effect=[page, detail]))

    signed_page = chain.browse_items(server="Emby")
    assert signed_page is not None
    assert signed_page.items[0].server == "Emby"
    assert signed_page.items[0].poster == "signed:http://img/p"

    signed_detail = chain.item_detail(server="Emby", item_id="1")
    assert signed_detail is not None
    assert signed_detail.backdrop == "signed:http://img/b"
    assert signed_detail.people[0].image == "signed:http://img/a"


def test_mediaserver_browse_detail_and_server_subtitle_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    验证浏览计数的 REST 序列化及 stream-info / stream-subtitle 对服务端外挂字幕的代理支持。

    :param monkeypatch: 隔离媒体业务链与远程流代理
    """
    chain = Mock()
    detail = MediaServerItemDetail(
        item_id="ep-1",
        server="Emby",
        item_type="Episode",
        title="第一集",
        resume_position_ms=30000,
        duration_ms=2400000,
        media_sources=[
            MediaServerMediaSource(
                id="src-1",
                name="1080P",
                streams=[
                    MediaServerMediaStream(
                        index=3,
                        type="subtitle",
                        language="chi",
                        display_title="简体中文",
                        is_external=True,
                        subtitle_id="ms:src-1:3.srt",
                    )
                ],
            )
        ],
    )
    chain.browse_items.return_value = MediaServerBrowsePage(
        items=[MediaServerBrowseItem(item_id="series-1", server="Emby", item_type="Series", title="测试剧集", unplayed_count=8)],
        total_count=1,
    )
    chain.filter_options.return_value = MediaServerFilterOptions(genres=["科幻"], years=[2025], sort_options=["date_created"])
    chain.item_detail.return_value = detail
    chain.seasons.return_value = [MediaServerBrowseItem(item_id="season-1", server="Emby", item_type="Season", title="第 1 季", season_number=1)]
    chain.season_episodes.return_value = [MediaServerBrowseItem(item_id="ep-1", server="Emby", item_type="Episode", title="第一集", season_number=1, episode_number=1)]
    chain.report_progress.return_value = True
    chain.find_item.return_value = ("Emby", MediaServerItem(item_id="ep-1", title="第一集", item_type="Episode"))
    chain.get_stream_url.return_value = "http://emby.local/emby/Videos/ep-1/stream?static=true"
    chain.get_subtitle_url.return_value = "http://emby.local/emby/Videos/ep-1/src-1/Subtitles/3/Stream.srt?api_key=k"

    monkeypatch.setattr(mediaserver, "MediaServerChain", lambda: chain)
    monkeypatch.setattr(mediaserver, "_configured_stream_hosts", lambda *_args, **_kwargs: {"emby.local"})
    monkeypatch.setattr(mediaserver, "_remote_stream_response", lambda url, _r, _h: SimpleNamespace(status_code=200, headers={}, body=url))

    app = FastAPI()
    app.include_router(mediaserver.router, prefix="/api/v1/mediaserver")
    app.dependency_overrides[mediaserver.verify_token] = lambda: TokenPayload(sub=1, username="admin")

    with TestClient(app) as client:
        browse = client.get("/api/v1/mediaserver/browse", params={"server": "Emby"}).json()["data"]
        assert browse["total_count"] == 1
        assert browse["items"][0]["unplayed_count"] == 8
        assert client.get("/api/v1/mediaserver/filters", params={"server": "Emby"}).json()["data"]["genres"] == ["科幻"]
        assert client.get("/api/v1/mediaserver/detail", params={"server": "Emby", "itemid": "ep-1"}).json()["data"]["item_id"] == "ep-1"
        assert len(client.get("/api/v1/mediaserver/seasons", params={"server": "Emby", "itemid": "series-1"}).json()["data"]) == 1
        assert len(client.get("/api/v1/mediaserver/season-episodes", params={"server": "Emby", "itemid": "series-1", "season": 1}).json()["data"]) == 1
        assert client.post(
            "/api/v1/mediaserver/progress",
            json={"item_id": "ep-1", "server": "Emby", "position_ms": 45000, "state": "paused"},
        ).json()["success"] is True

        manifest = client.get(
            "/api/v1/mediaserver/stream-info",
            params={"itemid": "ep-1", "server": "Emby", "media_source_id": "src-1"},
        ).json()["data"]
        assert manifest["media_source_id"] == "src-1"
        assert manifest["resume_position_ms"] == 30000
        assert len(manifest["subtitles"]) == 1
        assert manifest["subtitles"][0]["subtitle_id"] == "ms:src-1:3.srt"


def test_emby_boxset_collections() -> None:
    """验证 Emby 合集（BoxSet）列表浏览及按 parent_id 下钻合集子作品。"""
    captured_params: list[dict[str, Any]] = []

    def fake_get_res(_url: str, params: dict[str, Any]) -> Any:
        captured_params.append(dict(params))
        if params.get("ParentId") == "box-1":
            return _mock_response(
                {
                    "Items": [
                        {"Id": "m-1", "Name": "哈利·波特与魔法石", "Type": "Movie", "ProductionYear": 2001}
                    ],
                    "TotalRecordCount": 1,
                }
            )
        return _mock_response(
            {
                "Items": [
                    {"Id": "box-1", "Name": "哈利·波特合集", "Type": "BoxSet", "ChildCount": 8}
                ],
                "TotalRecordCount": 1,
            }
        )

    http = Mock()
    http.get_res.side_effect = fake_get_res
    cfg = _emby_config(http)

    boxset_page = emby_browse_items(
        cfg,
        library_id="lib-box",
        item_type="BoxSet",
    )
    assert boxset_page is not None and len(boxset_page.items) == 1
    assert boxset_page.items[0].item_type == "BoxSet"
    assert boxset_page.items[0].media_type == "合集"
    assert boxset_page.items[0].subtitle == "共 8 部"
    assert captured_params[0]["IncludeItemTypes"] == "BoxSet"

    children_page = emby_browse_items(
        cfg,
        parent_id="box-1",
    )
    assert children_page is not None and len(children_page.items) == 1
    assert children_page.items[0].item_id == "m-1"
    assert captured_params[1]["Recursive"] == "false"


def test_module_wrappers_chain_and_webhook_schema_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    验证 Emby 模块封装、MediaServerChain 调度及 WebhookEventInfo 身份迁移。
    """
    from app.modules.emby import EmbyModule
    from app.schemas.mediaserver import MediaServerPlayItem, WebhookEventInfo
    from app.schemas.types import MediaSource, MediaType

    # EmbyModule 按库定向搜索与流媒体源透传
    play_item = MediaServerPlayItem(id="10", item_id="10", title="电影A", type=MediaType.MOVIE.value)
    service = SimpleNamespace(
        search_library=Mock(return_value=[play_item]),
        get_stream_url=Mock(return_value="http://emby.test/Videos/10/stream"),
    )
    emby_mod = EmbyModule()
    monkeypatch.setattr(emby_mod, "get_instance", lambda name=None: service if name == "emby" else None)
    monkeypatch.setattr(emby_mod, "get_instances", lambda: {"emby": service})
    assert emby_mod.mediaserver_search("电", [MediaType.MOVIE.value], 5, server="emby", library_id="2")[0].server == "emby"
    service.search_library.assert_called_once_with("电", [MediaType.MOVIE.value], 5, library_id="2")
    assert emby_mod.mediaserver_search("电", [MediaType.MOVIE.value], 5, server="missing") == []
    assert emby_mod.mediaserver_stream_url("emby", "10", "movie", media_source_id="s1") == (
        "http://emby.test/Videos/10/stream"
    )
    service.get_stream_url.assert_called_once_with("10", media_source_id="s1", play_session_id=None, user_token=None)

    # MediaServerChain 新增调度与 WebhookEventInfo 兼容身份验证
    chain = MediaServerChain()
    called: list[str] = []

    def fake_run_module(method: str, **_kwargs: Any) -> Any:
        """
        记录被调度的模块方法名并返回对应最小结果。
        """
        called.append(method)
        if method == "mediaserver_report_progress":
            return True
        if method == "mediaserver_subtitle_url":
            return "http://emby.test/sub.vtt"
        return []

    monkeypatch.setattr(chain, "run_module", fake_run_module)
    assert chain.browse_items(server="emby") == []
    assert chain.filter_options(server="emby") == []
    assert chain.item_detail(server="emby", item_id="1") == []
    assert chain.seasons(server="emby", item_id="1") == []
    assert chain.season_episodes(server="emby", item_id="1") == []
    assert chain.report_progress(server="emby", item_id="1", position_ms=1000) is True
    assert chain.get_subtitle_url(server="emby", item_id="1", subtitle_id="ms:1") == "http://emby.test/sub.vtt"
    assert "mediaserver_browse_items" in called and "mediaserver_subtitle_url" in called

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


def test_mediaserver_browse_endpoints_error_and_subtitle_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    验证媒体服务器浏览、详情、季集与服务端字幕代理接口的异常状态码处理。
    """
    app = FastAPI()
    app.include_router(mediaserver.router, prefix="/mediaserver")
    app.dependency_overrides[mediaserver.verify_token] = lambda: SimpleNamespace(sub="1", username="alice")
    client = TestClient(app)

    monkeypatch.setattr(MediaServerChain, "browse_items", lambda self, **kwargs: None)
    monkeypatch.setattr(MediaServerChain, "item_detail", lambda self, **kwargs: None)
    monkeypatch.setattr(MediaServerChain, "seasons", lambda self, **kwargs: None)
    monkeypatch.setattr(MediaServerChain, "season_episodes", lambda self, **kwargs: None)
    monkeypatch.setattr(MediaServerChain, "get_subtitle_url", lambda self, **kwargs: None)
    monkeypatch.setattr(
        mediaserver,
        "_resolve_stream_item",
        lambda itemid, user_id, server=None: ("emby", SimpleNamespace(item_id=itemid), None),
    )

    assert client.get("/mediaserver/browse", params={"server": "emby"}).status_code == 502
    assert client.get("/mediaserver/detail", params={"itemid": "missing", "server": "emby"}).status_code == 404
    assert client.get("/mediaserver/seasons", params={"itemid": "s1", "server": "emby"}).status_code == 502
    assert client.get("/mediaserver/season-episodes", params={"itemid": "s1", "server": "emby"}).status_code == 502
    assert client.get(
        "/mediaserver/stream-subtitle",
        params={"itemid": "m1", "subtitle_id": "ms:1", "server": "emby"},
    ).status_code == 404
    assert client.get(
        "/mediaserver/stream-subtitle",
        params={"itemid": "m1", "subtitle_id": "local.srt", "server": "emby"},
    ).status_code == 404

    # 覆盖服务端托管字幕代理成功路径、省略 server 的详情遍历与无配置播放返回
    from fastapi.responses import StreamingResponse

    monkeypatch.setattr(
        MediaServerChain,
        "get_subtitle_url",
        lambda self, **kwargs: "http://emby.test/sub.vtt",
    )
    monkeypatch.setattr(mediaserver, "_configured_stream_hosts", lambda *_a, **_kw: {"emby.test"})
    monkeypatch.setattr(mediaserver, "_validate_stream_url", lambda url, **_kw: url)
    monkeypatch.setattr(
        mediaserver,
        "_remote_stream_response",
        lambda *_a, **_kw: StreamingResponse(iter([b"WEBVTT"]), media_type="text/vtt"),
    )
    sub_resp = client.get(
        "/mediaserver/stream-subtitle",
        params={"itemid": "m1", "subtitle_id": "ms:1", "server": "emby"},
    )
    assert sub_resp.status_code == 200 and sub_resp.text == "WEBVTT"

    monkeypatch.setattr(mediaserver, "get_mediaserver_configs", lambda: [])
    play_empty = client.get("/mediaserver/play/m1")
    assert play_empty.status_code == 200 and play_empty.json()["success"] is False

    monkeypatch.setattr(
        mediaserver,
        "get_mediaserver_configs",
        lambda: [SimpleNamespace(name=""), SimpleNamespace(name="emby")],
    )
    monkeypatch.setattr(
        MediaServerChain,
        "iteminfo",
        lambda self, **kwargs: SimpleNamespace(item_id="m1", server_id="s1", server="emby"),
    )
    monkeypatch.setattr(MediaServerChain, "get_play_url", lambda self, **kwargs: "http://emby.test/web/m1")
    play_ok = client.get("/mediaserver/play/m1")
    assert play_ok.status_code == 200 and play_ok.json()["data"]["url"] == "http://emby.test/web/m1"

    monkeypatch.setattr(MediaServerChain, "get_play_url", lambda self, **kwargs: None)
    play_miss = client.get("/mediaserver/play/m1")
    assert play_miss.status_code == 200 and play_miss.json()["success"] is False

    monkeypatch.setattr(
        MediaServerChain,
        "item_detail",
        lambda self, **kwargs: MediaServerItemDetail(item_id="m1", title="详情", item_type="Movie"),
    )
    detail_auto = client.get("/mediaserver/detail", params={"itemid": "m1"})
    assert detail_auto.status_code == 200 and detail_auto.json()["data"]["item_id"] == "m1"


def test_chapters_normalize_untrusted_times_without_fabricating_sections() -> None:
    """
    章节时间按毫秒去重排序，拒绝布尔值、非有限数、负数与超出当前版本的时间。
    """
    entries = [(900000000, "正片"), (0, ""), (0, "Opening"), (True, "错误"),
               (-10000, "错误"), (float("inf"), "错误"), (float("nan"), "错误"),
               (36000000000, "片尾外"), ("50000", "错误")]
    chapters = MediaServerChapter.from_entries(entries, units_per_ms=10000, duration_ms=3600000)
    assert [(c.start_ms, c.title) for c in chapters] == [(0, "Opening"), (90000, "正片")]
    assert MediaServerChapter.from_entries([]) == []


@pytest.mark.parametrize("played", [True, False])
def test_explicit_played_uses_bound_identity_and_correct_http_verb(monkeypatch, played):
    """
    标记和取消必须使用同一绑定身份及对应 HTTP 动词，不能伪造会话进度。

    :param monkeypatch: 受控替身管理器
    :param played: 目标已播放状态
    """
    from app.modules._base import embybrowse

    http = Mock()
    identity = _mock_response({"Id": "bound-user"})
    receipt = _mock_response(None, 204)
    http.get_res.return_value = identity
    http.post_res.return_value = receipt
    http.delete_res.return_value = receipt
    factory = Mock(return_value=http)
    monkeypatch.setattr(embybrowse, "RequestUtils", factory)

    assert emby_set_played(
        "http://media.test/", "episode-1", played=played,
        user_token="bound-token", username="remote-user",
    ) is True
    assert "bound-token" in factory.call_args.kwargs["headers"]["Authorization"]
    http.get_res.assert_called_once_with("http://media.test/Users/Me", params={"api_key": "bound-token"})
    writer = http.post_res if played else http.delete_res
    other = http.delete_res if played else http.post_res
    writer.assert_called_once_with(
        "http://media.test/emby/Users/bound-user/PlayedItems/episode-1",
        params={"api_key": "bound-token"}, allow_redirects=False,
    )
    other.assert_not_called()
    identity.close.assert_called_once()
    receipt.close.assert_called_once()


@pytest.mark.parametrize("status", [401, 403, 500])
def test_explicit_played_identity_failure_never_writes(monkeypatch, status):
    """
    无法确认绑定用户时停止写入，不能使用配置账号补全身份。

    :param monkeypatch: 受控替身管理器
    :param status: 身份接口失败码
    """
    from app.modules._base import embybrowse

    http = Mock()
    http.get_res.return_value = _mock_response({}, status)
    monkeypatch.setattr(embybrowse, "RequestUtils", Mock(return_value=http))
    assert emby_set_played("http://media.test/", "ep", played=True, user_token="bound") is False
    http.post_res.assert_not_called()
    http.delete_res.assert_not_called()


@pytest.mark.parametrize("played", [True, False])
@pytest.mark.parametrize("bound,confirmed,expected_status", [(True, True, 200), (True, False, 502), (False, True, 403)])
def test_played_endpoint_requires_current_binding_and_confirmed_write(monkeypatch, played, bound, confirmed, expected_status):
    """
    端点只接受当前用户绑定凭据，取消已播放的 False 数据仍是成功回执。

    :param monkeypatch: 受控替身管理器
    :param played: 目标已播放状态
    :param bound: 当前用户是否有有效绑定
    :param confirmed: 媒体服务器是否确认写入
    :param expected_status: HTTP 预期状态码
    """
    app = FastAPI()
    app.include_router(mediaserver.router, prefix="/mediaserver")
    app.dependency_overrides[mediaserver.verify_token] = lambda: SimpleNamespace(username="local-user")
    binding = SimpleNamespace(token="bound-token", remote_username="remote-user") if bound else None
    lookup = Mock(return_value=binding)
    setter = Mock(return_value=confirmed)
    monkeypatch.setattr(mediaserver, "get_user_mediaserver_credential", lookup)
    monkeypatch.setattr(MediaServerChain, "set_played", setter)

    response = TestClient(app).post("/mediaserver/played", json={"server": "home", "item_id": "ep", "played": played})

    assert response.status_code == expected_status
    lookup.assert_called_once_with("local-user", "home")
    if bound:
        setter.assert_called_once_with("home", "ep", played=played, user_token="bound-token", username="remote-user")
    else:
        setter.assert_not_called()
    if expected_status == 200:
        assert response.json()["success"] is True
        assert response.json()["data"] is played


@pytest.mark.parametrize("patch", [{"played": "false"}, {"played": 1}, {"server": " "}, {"item_id": ""}, {"item_id": ".."}, {"item_id": "../../Users"}, {"user_token": "injected"}])
def test_played_request_rejects_ambiguous_or_injected_identity(patch):
    """
    写请求拒绝含糊布尔值、空标识及客户端注入的凭据。

    :param patch: 非法请求字段
    """
    from pydantic import ValidationError

    from app.schemas.mediaserver import MediaServerPlayedRequest

    with pytest.raises(ValidationError):
        MediaServerPlayedRequest.model_validate({"server": "home", "item_id": "ep", "played": False, **patch})


@pytest.mark.parametrize("identity_status", [200, 401])
def test_bound_browse_configuration_never_uses_admin_identity(monkeypatch, identity_status):
    """
    浏览使用绑定令牌确认用户，认证失败不能改用配置账号或管理员。

    :param monkeypatch: 受控替身管理器
    :param identity_status: 绑定身份查询结果
    """
    from app.modules.emby import emby as module

    client = module.Emby.__new__(module.Emby)
    client._host = "http://media.test/"
    client._apikey = "admin-token"
    client._playhost = None
    client.user = "admin"
    client.get_user = Mock(side_effect=AssertionError("不能借用管理员"))
    http = Mock()
    http.get_res.return_value = _mock_response({"Id": "bound-user"}, identity_status)
    monkeypatch.setattr(module, "RequestUtils", Mock(return_value=http))

    cfg = client._browse_config("remote-user", user_token="bound-token")

    if identity_status == 200:
        assert cfg.user_id == "bound-user"
        assert cfg.api_key == "bound-token"
        assert cfg.request_factory() is http
    else:
        assert cfg is None
    client.get_user.assert_not_called()


@pytest.mark.parametrize("invalid", [True, False])
def test_browse_options_preserve_bound_identity_or_refuse_invalid_binding(monkeypatch, invalid):
    """
    浏览身份沿用服务端绑定记录，失效绑定不得退回本地同名用户。

    :param monkeypatch: 受控替身管理器
    :param invalid: 绑定是否已失效
    """
    from fastapi import HTTPException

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


@pytest.mark.parametrize("confirmed", [True, False, None])
def test_chain_played_requires_explicit_module_confirmation(monkeypatch, confirmed):
    """
    写入链只把模块的明确 True 视作确认，保持目标状态与成功回执相互独立。

    :param monkeypatch: 受控替身管理器
    :param confirmed: 模块回执
    """
    chain = object.__new__(MediaServerChain)
    dispatch = Mock(return_value=confirmed)
    monkeypatch.setattr(chain, "run_module", dispatch)
    assert chain.set_played("Home", "ep-1", played=False, user_token="bound", username="remote") is (confirmed is True)
    dispatch.assert_called_once_with(
        "mediaserver_set_played", server="Home", item_id="ep-1", played=False,
        user_token="bound", username="remote",
    )


@pytest.mark.parametrize("user_token", [None, "bound-token"])
@pytest.mark.parametrize("method,operation,item_args", [
    ("browse_items", "mediaserver_browse_items", {}),
    ("filter_options", "mediaserver_filter_options", {}),
    ("item_detail", "mediaserver_item_detail", {"item_id": "ep-1"}),
    ("seasons", "mediaserver_seasons", {"item_id": "series-1"}),
    ("season_episodes", "mediaserver_season_episodes", {"item_id": "series-1"}),
])
def test_chain_queries_forward_bound_identity_without_changing_legacy_calls(monkeypatch, user_token, method, operation, item_args):
    """
    五类查询把绑定身份完整交给模块；未绑定时保留旧调用协议且不添加空令牌。

    :param monkeypatch: 受控替身管理器
    :param user_token: 可选个人绑定令牌
    :param method: 查询链方法
    :param operation: 对应模块操作
    :param item_args: 查询条目标识
    """
    chain = object.__new__(MediaServerChain)
    dispatch = Mock(return_value=None)
    monkeypatch.setattr(chain, "run_module", dispatch)
    assert getattr(chain, method)(server="Home", username="remote", user_token=user_token, **item_args) is None
    assert dispatch.call_count == 1
    assert dispatch.call_args.args == (operation,)
    assert dispatch.call_args.kwargs["username"] == "remote"
    assert dispatch.call_args.kwargs["server"] == "Home"
    if user_token:
        assert dispatch.call_args.kwargs["user_token"] == user_token
    else:
        assert "user_token" not in dispatch.call_args.kwargs


def test_chapters_keep_image_index_internal_only():
    """
    上游带章节图的章节保留图片索引，但索引不进入对外序列化结果。
    """
    from app.modules._base.embybrowse import _parse_chapters

    chapters = _parse_chapters(
        [
            {"StartPositionTicks": 0, "Name": "片头", "ImageTag": "synthetic-tag"},
            {"StartPositionTicks": 60_000_000, "Name": "正片"},
        ],
        duration_ms=3_600_000,
    )

    assert [chapter.image_index for chapter in chapters] == [0, None]
    assert chapters[0].model_dump() == {"start_ms": 0, "title": "片头", "image_url": None}


def test_chapter_image_url_requires_host_and_item(monkeypatch):
    """
    章节缩略图地址按条目与索引拼装，缺少配置或标识时返回 None。
    """
    from app.modules._base.embybrowse import EmbyBrowseConfig, emby_chapter_image_url

    def cfg(host: str, api_key: str = "k") -> EmbyBrowseConfig:
        return EmbyBrowseConfig(host=host, api_key=api_key, user_id="synthetic-user", server_type="emby")

    assert emby_chapter_image_url(cfg(""), "42", 1) is None
    assert emby_chapter_image_url(cfg("http://emby.test/"), "", 1) is None
    url = emby_chapter_image_url(cfg("http://emby.test/"), "42", 1)
    assert url is not None
    assert "/Items/42/Images/Chapter/1" in url
    assert "maxWidth=320" in url
    assert "api_key=k" in url
