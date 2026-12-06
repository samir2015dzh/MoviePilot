"""
共享媒体识别链路测试。

覆盖本地识别成功后上报共享识别、本地识别失败后回查共享识别并二次识别、
共享识别成功后回填本地缓存，以及命中缓存不重复上报等场景。
"""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.adapters.external import server as server_module
from app.adapters.external.server import MoviePilotServerHelper
from app.chain.base import ChainBase
from app.chain.media import MediaChain
from app.domain.context import MediaInfo
from app.domain.meta.metabase import MetaBase
from app.domain.metainfo import MetaInfo
from app.schemas.types import MediaSource, MediaType


@pytest.fixture(autouse=True)
def _reset_recognize_share_state():
    """
    隔离各用例之间的共享识别进程内去重缓存与限流退避状态。
    """
    MoviePilotServerHelper.clear_recognize_share_state()
    yield
    MoviePilotServerHelper.clear_recognize_share_state()


def _build_meta(name: str, media_type: MediaType = MediaType.UNKNOWN) -> MetaBase:
    """
    构造测试用元数据。
    """
    meta = MetaBase(name)
    meta.name = name
    meta.type = media_type
    return meta


def _tmdb_media(
        title: str,
        media_id: int,
        media_type: MediaType,
        **kwargs,
) -> MediaInfo:
    """
    构造同时带规范主身份和 TMDB 辅助元数据的测试媒体。
    """
    return MediaInfo(
        media_source=MediaSource.TMDB,
        media_id=str(media_id),
        tmdb_id=media_id,
        title=title,
        type=media_type,
        **kwargs,
    )


def _enable_media_recognize_share(chain: ChainBase) -> None:
    """
    为单个链实例启用共享识别配置快照。
    """
    chain.runtime_config = replace(
        chain.runtime_config,
        media_recognize_share=True,
    )


def test_report_shared_result_after_local_recognize_success():
    """
    本地识别成功后应上报共享识别结果。
    """
    chain = ChainBase()
    meta = _build_meta("测试电影", MediaType.MOVIE)
    mediainfo = _tmdb_media("测试电影", 100, MediaType.MOVIE, year="2024")

    with patch.object(chain, "run_module", return_value=mediainfo) as run_module, patch(
        "app.startup.composition.chain.MoviePilotServerHelper.report_recognize_share",
        return_value=True,
    ) as report_mock, patch(
        "app.startup.composition.chain.MoviePilotServerHelper.query_recognize_share"
    ) as query_mock:
        result = chain.recognize_media(meta=meta, cache=False)

    assert result is mediainfo
    run_module.assert_called_once()
    report_mock.assert_called_once_with(meta=meta, mediainfo=mediainfo, keyword_meta=meta)
    query_mock.assert_not_called()


def test_query_shared_result_when_local_recognize_failed():
    """
    本地识别失败后应回查共享识别结果，并按共享ID再次识别。
    """
    chain = ChainBase()
    _enable_media_recognize_share(chain)
    meta = _build_meta("测试剧集")
    shared_media = _tmdb_media("测试剧集", 200, MediaType.TV, year="2024")

    with patch.object(
        chain,
        "run_module",
        side_effect=[None, shared_media],
    ) as run_module, patch(
        "app.startup.composition.chain.MoviePilotServerHelper.query_recognize_share",
        return_value={
            "type": "tv",
            "media_source": "themoviedb",
            "media_id": "200",
            "season": 1,
        },
    ) as query_mock, patch(
        "app.startup.composition.chain.MoviePilotServerHelper.to_recognize_params",
        return_value={
            "mtype": MediaType.TV,
            "media_source": MediaSource.TMDB,
            "media_id": "200",
            "season": 1,
        },
    ), patch(
        "app.startup.composition.chain.MoviePilotServerHelper.report_recognize_share",
        return_value=False,
    ), patch.object(
        chain,
        "_update_local_recognize_cache",
    ):
        result = chain.recognize_media(meta=meta, cache=False)

    assert result is shared_media
    assert run_module.call_count == 2
    query_mock.assert_called_once_with(meta=meta, mtype=None, keyword_meta=meta)
    second_call = run_module.call_args_list[1]
    assert second_call.kwargs["media_source"] == MediaSource.TMDB
    assert second_call.kwargs["media_id"] == "200"
    assert second_call.kwargs["mtype"] == MediaType.TV
    assert meta.begin_season is None


def test_async_query_shared_result_when_local_recognize_failed():
    """
    异步识别失败后也应回查共享识别结果。
    """
    chain = ChainBase()
    _enable_media_recognize_share(chain)
    meta = _build_meta("测试异步剧集")
    shared_media = _tmdb_media("测试异步剧集", 300, MediaType.TV, year="2025")
    async_run_module = AsyncMock(side_effect=[None, shared_media])

    async def runner():
        with patch.object(
            chain,
            "async_run_module",
            async_run_module,
        ), patch(
            "app.startup.composition.chain.MoviePilotServerHelper.async_query_recognize_share",
            AsyncMock(return_value={
                "type": "tv",
                "media_source": "themoviedb",
                "media_id": "300",
                "season": 2,
            }),
        ) as query_mock, patch(
            "app.startup.composition.chain.MoviePilotServerHelper.to_recognize_params",
            return_value={
                "mtype": MediaType.TV,
                "media_source": MediaSource.TMDB,
                "media_id": "300",
                "season": 2,
            },
        ), patch(
            "app.startup.composition.chain.MoviePilotServerHelper.async_report_recognize_share",
            AsyncMock(return_value=False),
        ), patch.object(
            chain,
            "_async_update_local_recognize_cache",
            AsyncMock(),
        ) as backfill_mock:
            result = await chain.async_recognize_media(meta=meta, cache=False)
        return result, query_mock, backfill_mock

    result, query_mock, backfill_mock = asyncio.run(runner())

    assert result is shared_media
    assert async_run_module.await_count == 2
    query_mock.assert_awaited_once_with(meta=meta, mtype=None, keyword_meta=meta)
    backfill_mock.assert_awaited_once()
    assert meta.begin_season is None


def test_backfill_local_cache_after_shared_recognize_success():
    """
    共享识别后二次本地识别成功时，应回填原始名称对应的本地识别缓存。
    """
    chain = ChainBase()
    _enable_media_recognize_share(chain)
    meta = _build_meta("测试缓存回填", MediaType.MOVIE)
    shared_media = MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="700",
        title="测试缓存回填",
        year="2024",
        tmdb_id=700,
        type=MediaType.MOVIE,
        tmdb_info={"id": 700, "media_type": MediaType.MOVIE, "title": "测试缓存回填"},
    )

    with patch.object(
        chain,
        "run_module",
        side_effect=[None, shared_media, None],
    ) as run_module_mock, patch(
        "app.startup.composition.chain.MoviePilotServerHelper.query_recognize_share",
        return_value={
            "type": "movie",
            "media_source": "themoviedb",
            "media_id": "700",
        },
    ), patch(
        "app.startup.composition.chain.MoviePilotServerHelper.to_recognize_params",
        return_value={
            "mtype": MediaType.MOVIE,
            "media_source": MediaSource.TMDB,
            "media_id": "700",
            "season": None,
        },
    ), patch(
        "app.startup.composition.chain.MoviePilotServerHelper.report_recognize_share",
        return_value=False,
    ):
        result = chain.recognize_media(meta=meta, cache=False)

    assert result is shared_media
    assert run_module_mock.call_count == 3
    update_call = run_module_mock.call_args_list[2]
    assert update_call.args[0] == "update_recognize_cache"
    assert update_call.kwargs["meta"] is not meta
    assert update_call.kwargs["meta"].name == meta.name
    assert update_call.kwargs["meta"].type == meta.type
    assert update_call.kwargs["mediainfo"] is shared_media


def test_query_and_report_prefer_original_name_keyword():
    """
    查询和上报共享识别时应优先使用未应用识别词的识别名称。
    """
    meta = _build_meta("应用识别词后的名称", MediaType.TV)
    meta.original_name = "未应用识别词的名称"
    meta.year = "2024"
    meta.begin_season = 1
    mediainfo = _tmdb_media(
        "测试剧集", 400, MediaType.TV, year="2024", season=1
    )

    query_params = MoviePilotServerHelper._build_recognize_query_params(meta=meta)
    report_payload = MoviePilotServerHelper._build_recognize_report_payload(meta=meta, mediainfo=mediainfo)

    assert query_params["keyword"] == "未应用识别词的名称"
    assert report_payload["keyword"] == "未应用识别词的名称"


def test_query_and_report_can_use_distinct_keyword_meta():
    """
    共享识别应允许用原始关键字上报，同时保留辅助识别后的年份/季信息。
    """
    meta = _build_meta("辅助识别后的名称", MediaType.TV)
    meta.year = "2024"
    meta.begin_season = 2

    keyword_meta = _build_meta("辅助识别前的名称", MediaType.UNKNOWN)
    keyword_meta.original_name = "辅助识别前的名称"

    mediainfo = _tmdb_media(
        "测试剧集", 401, MediaType.TV, year="2024", season=2
    )

    query_params = MoviePilotServerHelper._build_recognize_query_params(
        meta=meta,
        mtype=None,
        keyword_meta=keyword_meta,
    )
    report_payload = MoviePilotServerHelper._build_recognize_report_payload(
        meta=meta,
        mediainfo=mediainfo,
        keyword_meta=keyword_meta,
    )

    assert query_params["keyword"] == "辅助识别前的名称"
    assert query_params["year"] == "2024"
    assert query_params["season"] == 2
    assert report_payload["keyword"] == "辅助识别前的名称"
    assert report_payload["year"] == "2024"
    assert report_payload["season"] == 2


def test_query_and_report_preserve_special_season_zero():
    """
    共享识别查询和上报都必须保留显式特别季。
    """
    meta = _build_meta("测试剧特别篇", MediaType.TV)
    meta.begin_season = 0
    mediainfo = _tmdb_media("测试剧", 402, MediaType.TV, season=0)

    query_params = MoviePilotServerHelper._build_recognize_query_params(meta=meta)
    report_payload = MoviePilotServerHelper._build_recognize_report_payload(
        meta=meta,
        mediainfo=mediainfo,
    )

    assert query_params["season"] == 0
    assert report_payload["season"] == 0


def test_plugin_recognize_number_parser_preserves_zero():
    """
    插件辅助识别应同时接受整数和字符串形式的季 0。
    """
    media_chain = MediaChain()
    assert media_chain._parse_recognize_event_number(0) == 0
    assert media_chain._parse_recognize_event_number("0") == 0
    assert media_chain._parse_recognize_event_number(None) is None
    assert media_chain._parse_recognize_event_number("invalid") is None


def test_report_shared_result_with_distinct_keyword_meta():
    """
    辅助识别成功后应按辅助前名称上报共享结果。
    """
    chain = ChainBase()
    meta = _build_meta("辅助识别后的名称", MediaType.TV)
    meta.year = "2024"
    meta.begin_season = 1
    share_meta = _build_meta("辅助识别前的名称", MediaType.UNKNOWN)
    share_meta.original_name = "辅助识别前的名称"
    mediainfo = _tmdb_media("测试剧集", 402, MediaType.TV, year="2024")

    with patch.object(chain, "run_module", return_value=mediainfo), patch(
        "app.startup.composition.chain.MoviePilotServerHelper.report_recognize_share",
        return_value=True,
    ) as report_mock:
        result = chain.recognize_media(meta=meta, share_meta=share_meta, cache=False)

    assert result is mediainfo
    report_mock.assert_called_once_with(
        meta=meta,
        mediainfo=mediainfo,
        keyword_meta=share_meta,
    )


def test_query_shared_result_with_distinct_keyword_meta():
    """
    本地识别失败后应按辅助前名称回查共享结果。
    """
    chain = ChainBase()
    _enable_media_recognize_share(chain)
    meta = _build_meta("辅助识别后的名称", MediaType.TV)
    meta.year = "2024"
    share_meta = _build_meta("辅助识别前的名称", MediaType.UNKNOWN)
    share_meta.original_name = "辅助识别前的名称"
    shared_media = _tmdb_media("测试剧集", 403, MediaType.TV, year="2024")

    with patch.object(
        chain,
        "run_module",
        side_effect=[None, shared_media],
    ), patch(
        "app.startup.composition.chain.MoviePilotServerHelper.query_recognize_share",
        return_value={
            "type": "tv",
            "media_source": "themoviedb",
            "media_id": "403",
            "season": 1,
        },
    ) as query_mock, patch(
        "app.startup.composition.chain.MoviePilotServerHelper.to_recognize_params",
        return_value={
            "mtype": MediaType.TV,
            "media_source": MediaSource.TMDB,
            "media_id": "403",
            "season": 1,
        },
    ), patch(
        "app.startup.composition.chain.MoviePilotServerHelper.report_recognize_share",
        return_value=False,
    ), patch.object(
        chain,
        "_update_local_recognize_cache",
    ):
        result = chain.recognize_media(
            meta=meta,
            share_meta=share_meta,
            cache=False,
        )

    assert result is shared_media
    query_mock.assert_called_once_with(
        meta=meta,
        mtype=MediaType.TV,
        keyword_meta=share_meta,
    )


def test_skip_report_when_local_recognize_hits_cache():
    """
    本地识别命中缓存时不应上报共享识别。
    """
    chain = ChainBase()
    meta = _build_meta("缓存电影", MediaType.MOVIE)
    mediainfo = _tmdb_media("缓存电影", 500, MediaType.MOVIE, year="2024")
    mediainfo.recognize_cache_hit = True

    with patch.object(chain, "run_module", return_value=mediainfo) as run_module, patch(
        "app.startup.composition.chain.MoviePilotServerHelper.report_recognize_share",
        return_value=True,
    ) as report_mock, patch(
        "app.startup.composition.chain.MoviePilotServerHelper.query_recognize_share"
    ) as query_mock:
        result = chain.recognize_media(meta=meta)

    assert result is mediainfo
    run_module.assert_called_once()
    report_mock.assert_not_called()
    query_mock.assert_not_called()


def test_async_skip_report_when_local_recognize_hits_cache():
    """
    异步本地识别命中缓存时不应上报共享识别。
    """
    chain = ChainBase()
    meta = _build_meta("缓存剧集", MediaType.TV)
    mediainfo = _tmdb_media("缓存剧集", 600, MediaType.TV, year="2025")
    mediainfo.recognize_cache_hit = True

    async def runner():
        with patch.object(
            chain,
            "async_run_module",
            AsyncMock(return_value=mediainfo),
        ) as async_run_module, patch(
            "app.startup.composition.chain.MoviePilotServerHelper.async_report_recognize_share",
            AsyncMock(return_value=True),
        ) as report_mock, patch(
            "app.startup.composition.chain.MoviePilotServerHelper.async_query_recognize_share",
            AsyncMock(),
        ) as query_mock:
            result = await chain.async_recognize_media(meta=meta)
        return result, async_run_module, report_mock, query_mock

    result, async_run_module, report_mock, query_mock = asyncio.run(runner())

    assert result is mediainfo
    async_run_module.assert_awaited_once()
    report_mock.assert_not_awaited()
    query_mock.assert_not_awaited()


def test_recognize_by_meta_can_skip_obtain_images():
    """
    标题识别可显式关闭图片拉取。
    """
    media_chain = MediaChain()
    meta = MetaInfo("测试电影")
    mediainfo = _tmdb_media("测试电影", 404, MediaType.MOVIE, year="2024")

    with patch.object(
        media_chain,
        "recognize_media",
        return_value=mediainfo,
    ) as recognize_mock, patch.object(
        media_chain,
        "obtain_images",
    ) as obtain_images_mock:
        result = media_chain.recognize_by_meta(meta, obtain_images=False)

    assert result is mediainfo
    recognize_mock.assert_called_once()
    obtain_images_mock.assert_not_called()


def test_recognize_by_meta_reports_with_original_keyword_after_plugin_help():
    """
    辅助识别后应继续使用辅助前关键字进行共享上报。
    """
    media_chain = MediaChain()
    meta = MetaInfo("辅助前名称")
    plugin_media = _tmdb_media("辅助后名称", 405, MediaType.TV, year="2024")

    with patch.object(
        media_chain,
        "select_recognize_source",
        side_effect=lambda **kwargs: kwargs["plugin_fn"](),
    ), patch.object(
        media_chain,
        "recognize_help",
        return_value=plugin_media,
    ) as recognize_help_mock, patch.object(
        media_chain,
        "obtain_images",
    ):
        result = media_chain.recognize_by_meta(meta, obtain_images=False)

    assert result is plugin_media
    assert recognize_help_mock.call_args.kwargs["share_meta"].name == "辅助前名称"


def test_async_recognize_by_meta_can_skip_obtain_images():
    """
    异步标题识别可显式关闭图片拉取。
    """
    media_chain = MediaChain()
    meta = MetaInfo("测试异步电影")
    mediainfo = _tmdb_media("测试异步电影", 406, MediaType.MOVIE, year="2025")

    async def runner():
        with patch.object(
            media_chain,
            "async_recognize_media",
            AsyncMock(return_value=mediainfo),
        ) as recognize_mock, patch.object(
            media_chain,
            "async_obtain_images",
            AsyncMock(),
        ) as obtain_images_mock:
            result = await media_chain.async_recognize_by_meta(
                meta,
                obtain_images=False,
            )
        return result, recognize_mock, obtain_images_mock

    result, recognize_mock, obtain_images_mock = asyncio.run(runner())

    assert result is mediainfo
    recognize_mock.assert_awaited_once()
    obtain_images_mock.assert_not_called()


def test_skip_report_for_explicit_identity_recognition_sync_and_async():
    """
    订阅刷新与逐集刮削等携带显式媒体身份的调用，即使 cache=False 也不得上报共享识别。
    """
    chain = ChainBase()
    _enable_media_recognize_share(chain)
    meta = _build_meta("连载剧集", MediaType.TV)
    mediainfo = _tmdb_media("连载剧集", 1434, MediaType.TV, year="2024")

    with patch.object(chain, "run_module", return_value=mediainfo), patch(
        "app.startup.composition.chain.MoviePilotServerHelper.report_recognize_share",
        return_value=True,
    ) as sync_report:
        sync_result = chain.recognize_media(
            meta=meta,
            mtype=MediaType.TV,
            media_source=MediaSource.TMDB,
            media_id="1434",
            cache=False,
        )

    assert sync_result is mediainfo
    sync_report.assert_not_called()

    async def run_async():
        with patch.object(
            chain,
            "async_run_module",
            AsyncMock(return_value=mediainfo),
        ), patch(
            "app.startup.composition.chain.MoviePilotServerHelper.async_report_recognize_share",
            AsyncMock(return_value=True),
        ) as async_report:
            result = await chain.async_recognize_media(
                meta=meta,
                mtype=MediaType.TV,
                media_source=MediaSource.TMDB,
                media_id="1434",
                cache=False,
            )
        return result, async_report

    async_result, async_report = asyncio.run(run_async())
    assert async_result is mediainfo
    async_report.assert_not_awaited()


def test_source_only_name_recognition_still_reports_shared_result():
    """
    仅限定数据源但未提供媒体标识的名称识别（如手动指定来源）仍应上报共享结果。
    """
    chain = ChainBase()
    _enable_media_recognize_share(chain)
    meta = _build_meta("指定来源测试电影", MediaType.MOVIE)
    mediainfo = _tmdb_media("指定来源测试电影", 2434, MediaType.MOVIE, year="2025")

    with patch.object(chain, "run_module", return_value=mediainfo), patch(
        "app.startup.composition.chain.MoviePilotServerHelper.report_recognize_share",
        return_value=True,
    ) as report_mock:
        result = chain.recognize_media(
            meta=meta,
            mtype=MediaType.MOVIE,
            media_source=MediaSource.TMDB,
            cache=False,
        )

    assert result is mediainfo
    report_mock.assert_called_once_with(
        meta=meta,
        mediainfo=mediainfo,
        keyword_meta=meta,
    )


def test_query_params_skip_unknown_media_type_without_season_clue():
    """
    媒体类型未知且无季集线索时应跳过构建共享识别查询，避免发送必败的无 type 请求。
    """
    unknown_meta = _build_meta("未知资源名", MediaType.UNKNOWN)
    assert MoviePilotServerHelper._build_recognize_query_params(meta=unknown_meta) is None

    episode_meta = _build_meta("未知剧集名", MediaType.UNKNOWN)
    episode_meta.begin_season = 1
    params = MoviePilotServerHelper._build_recognize_query_params(meta=episode_meta)
    assert params == {"keyword": "未知剧集名", "type": "tv", "season": 1}


def test_report_deduplicates_identical_identity_and_allows_corrections(monkeypatch):
    """
    同实例 24 小时内相同媒体身份只上报一次，忽略大小写空白与标题差异；身份修正时重新上报。
    """
    monkeypatch.setattr(
        server_module,
        "get_runtime_setting",
        lambda key: True if key == "MEDIA_RECOGNIZE_SHARE" else None,
    )
    ok_response = SimpleNamespace(
        status_code=200,
        headers={},
        json=Mock(return_value={"code": 0, "message": "success"}),
    )
    report_mock = Mock(return_value=ok_response)
    monkeypatch.setattr(MoviePilotServerHelper, "recognize_report", report_mock)

    meta1 = _build_meta("Family Guy", MediaType.TV)
    meta1.begin_season = 1
    media1 = _tmdb_media("恶搞之家", 1434, MediaType.TV, season=1)
    assert MoviePilotServerHelper.report_recognize_share(meta1, media1) is True
    assert report_mock.call_count == 1

    # 大小写/连续空白与标题变化，但核心身份不变：命中本地去重，不发网络请求。
    meta2 = _build_meta("family  guy", MediaType.TV)
    meta2.begin_season = 1
    media2 = _tmdb_media("Family Guy", 1434, MediaType.TV, season=1)
    assert MoviePilotServerHelper.report_recognize_share(meta2, media2) is True
    assert report_mock.call_count == 1

    # 媒体 ID 变更（合法纠错）：穿透本地去重并发送新上报。
    media3 = _tmdb_media("Family Guy", 9999, MediaType.TV, season=1)
    assert MoviePilotServerHelper.report_recognize_share(meta2, media3) is True
    assert report_mock.call_count == 2


def test_query_hit_prevents_subsequent_redundant_report(monkeypatch):
    """
    共享识别查询命中后应记住该指纹，后续不再向中心端重复回传同一映射。
    """
    monkeypatch.setattr(
        server_module,
        "get_runtime_setting",
        lambda key: True if key == "MEDIA_RECOGNIZE_SHARE" else None,
    )
    query_response = SimpleNamespace(
        status_code=200,
        headers={},
        json=Mock(return_value={
            "code": 0,
            "data": {
                "item": {
                    "keyword": "Demo Show",
                    "type": "tv",
                    "season": 1,
                    "media_source": "themoviedb",
                    "media_id": "2026",
                }
            },
        }),
    )
    monkeypatch.setattr(
        MoviePilotServerHelper,
        "recognize_query",
        Mock(return_value=query_response),
    )
    report_mock = Mock()
    monkeypatch.setattr(MoviePilotServerHelper, "recognize_report", report_mock)

    meta = _build_meta("Demo Show", MediaType.TV)
    meta.begin_season = 1
    hit = MoviePilotServerHelper.query_recognize_share(meta=meta)
    assert hit is not None

    media = _tmdb_media("示例剧集", 2026, MediaType.TV, season=1)
    assert MoviePilotServerHelper.report_recognize_share(meta=meta, mediainfo=media) is True
    report_mock.assert_not_called()


def test_report_backs_off_after_429_and_resumes_after_window(monkeypatch):
    """
    中心端返回 429/503 时应按 Retry-After 进入退避冷却窗口，窗口期满后恢复上报。
    """
    monkeypatch.setattr(
        server_module,
        "get_runtime_setting",
        lambda key: True if key == "MEDIA_RECOGNIZE_SHARE" else None,
    )
    clock = {"now": 1000.0}
    monkeypatch.setattr(server_module.time, "monotonic", lambda: clock["now"])

    limited_response = SimpleNamespace(
        status_code=429,
        headers={"Retry-After": "120"},
        json=Mock(return_value={"message": "too many requests"}),
    )
    ok_response = SimpleNamespace(
        status_code=200,
        headers={},
        json=Mock(return_value={"code": 0}),
    )
    report_mock = Mock(side_effect=[limited_response, ok_response])
    monkeypatch.setattr(MoviePilotServerHelper, "recognize_report", report_mock)

    meta = _build_meta("退避测试电影", MediaType.MOVIE)
    media = _tmdb_media("退避测试电影", 701, MediaType.MOVIE)

    assert MoviePilotServerHelper.report_recognize_share(meta, media) is False
    assert report_mock.call_count == 1

    # 冷却期内直接跳过网络请求。
    clock["now"] = 1050.0
    assert MoviePilotServerHelper.report_recognize_share(meta, media) is False
    assert report_mock.call_count == 1

    # 超过 120 秒后恢复正常上报。
    clock["now"] = 1121.0
    assert MoviePilotServerHelper.report_recognize_share(meta, media) is True
    assert report_mock.call_count == 2


def test_report_ignores_non_finite_retry_after_and_uses_default_backoff(monkeypatch):
    """
    Retry-After 为 nan/inf 等非有限数值时不得抛出异常，应回退默认 300 秒退避。
    """
    monkeypatch.setattr(
        server_module,
        "get_runtime_setting",
        lambda key: True if key == "MEDIA_RECOGNIZE_SHARE" else None,
    )
    clock = {"now": 2000.0}
    monkeypatch.setattr(server_module.time, "monotonic", lambda: clock["now"])

    bad_retry_response = SimpleNamespace(
        status_code=503,
        headers={"Retry-After": "nan"},
        json=Mock(return_value={"detail": "Service temporarily unavailable"}),
    )
    ok_response = SimpleNamespace(
        status_code=200,
        headers={},
        json=Mock(return_value={"code": 0}),
    )
    report_mock = Mock(side_effect=[bad_retry_response, ok_response])
    monkeypatch.setattr(MoviePilotServerHelper, "recognize_report", report_mock)

    meta = _build_meta("异常重试头测试", MediaType.MOVIE)
    media = _tmdb_media("异常重试头测试", 702, MediaType.MOVIE)

    assert MoviePilotServerHelper.report_recognize_share(meta, media) is False
    assert report_mock.call_count == 1

    # 默认 300 秒内跳过网络请求。
    clock["now"] = 2299.0
    assert MoviePilotServerHelper.report_recognize_share(meta, media) is False
    assert report_mock.call_count == 1

    # 超过 300 秒后恢复上报。
    clock["now"] = 2301.0
    assert MoviePilotServerHelper.report_recognize_share(meta, media) is True
    assert report_mock.call_count == 2


@pytest.mark.parametrize(
    ("raw_type", "expected"),
    [
        ("movie", MediaType.MOVIE),
        ("电视剧", MediaType.TV),
        ("短剧", None),
        (3, None),
    ],
)
def test_shared_result_type_accepts_agent_keys_and_stored_values(raw_type, expected):
    """
    共享识别结果的类型兼容 Agent 键与中文枚举值，未知字符串或非字符串类型不推断媒体类型。
    """
    params = MoviePilotServerHelper.to_recognize_params(
        {"type": raw_type, "media_source": "themoviedb", "media_id": "200", "season": 1}
    )

    assert params is not None
    assert params["mtype"] is expected
    assert params["media_id"] == "200"
    assert params["season"] == 1
