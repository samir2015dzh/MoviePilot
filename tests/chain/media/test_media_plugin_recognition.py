"""
验证媒体识别来源选择与插件辅助识别的同步异步一致性。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.chain.media import MediaChain
from app.chain.media import plugin as plugin_module
from app.domain.context import MediaInfo
from app.domain.metainfo import MetaInfo
from app.runtime.events import Event
from app.schemas.types import ChainEventType, MediaSource, MediaType


def _chain(monkeypatch: pytest.MonkeyPatch, *, plugin_first: bool, plugin_available: bool = True) -> MediaChain:
    """
    构造只注入事件边界和识别优先级的媒体链。

    :param monkeypatch: 用于替换运行时配置快照的测试夹具
    :param plugin_first: 是否开启插件识别优先
    :param plugin_available: 名称识别事件是否存在处理器
    :return: 未连接真实模块的媒体链实例
    """
    chain = object.__new__(MediaChain)
    eventmanager = Mock()
    eventmanager.check.return_value = plugin_available
    chain.eventmanager = eventmanager
    monkeypatch.setattr(
        plugin_module,
        "get_chain_runtime_config_snapshot",
        lambda: SimpleNamespace(recognize_plugin_first=plugin_first),
    )
    return chain


def _media(title: str) -> MediaInfo:
    """
    构造带来源身份的识别结果。

    :param title: 结果标题
    :return: 测试用媒体信息
    """
    return MediaInfo(media_source=MediaSource.TMDB, media_id=title, title=title, type=MediaType.MOVIE)


@pytest.mark.parametrize(
    ("plugin_first", "native_kind", "plugin_kind", "expected_kind", "order"),
    [
        (False, "native", "plugin", "native", ["native"]),
        (False, None, "plugin", "plugin", ["native", "plugin"]),
        (False, None, None, None, ["native", "plugin"]),
        (True, "native", "plugin", "plugin", ["plugin"]),
        (True, "native", None, "native", ["plugin", "native"]),
        (True, None, None, None, ["plugin", "native"]),
    ],
)
def test_recognize_source_selection_keeps_sync_async_parity(
    monkeypatch: pytest.MonkeyPatch,
    plugin_first: bool,
    native_kind,
    plugin_kind,
    expected_kind,
    order: list[str],
) -> None:
    """
    同步与异步入口必须共享来源顺序与回退规则：优先来源命中即停止，未命中再尝试另一来源。

    :param monkeypatch: 替换配置快照的测试夹具
    :param plugin_first: 是否插件优先
    :param native_kind: 原生识别返回值标记
    :param plugin_kind: 插件识别返回值标记
    :param expected_kind: 期望采信的结果标记
    :param order: 期望的来源调用顺序
    """
    chain = _chain(monkeypatch, plugin_first=plugin_first)
    candidates = {None: None, "native": _media("native"), "plugin": _media("plugin")}
    sync_order: list[str] = []
    async_order: list[str] = []

    def native_sync():
        """
        记录同步原生识别动作。
        """
        sync_order.append("native")
        return candidates[native_kind]

    def plugin_sync():
        """
        记录同步插件识别动作。
        """
        sync_order.append("plugin")
        return candidates[plugin_kind]

    async def native_async():
        """
        记录异步原生识别动作。
        """
        async_order.append("native")
        return candidates[native_kind]

    async def plugin_async():
        """
        记录异步插件识别动作。
        """
        async_order.append("plugin")
        return candidates[plugin_kind]

    sync_result = chain.select_recognize_source(
        log_name="标题", log_context="标题", native_fn=native_sync, plugin_fn=plugin_sync,
    )
    async_result = asyncio.run(
        chain.async_select_recognize_source(
            log_name="标题", log_context="标题", native_fn=native_async, plugin_fn=plugin_async,
        )
    )

    assert sync_result is async_result is candidates[expected_kind]
    assert sync_order == async_order == order
    chain.eventmanager.check.assert_called_with(ChainEventType.NameRecognize)


def test_recognize_source_selection_skips_plugin_without_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    名称识别事件无处理器时，即使开启插件优先也只调用原生识别。
    """
    chain = _chain(monkeypatch, plugin_first=True, plugin_available=False)
    plugin_fn = Mock()

    result = chain.select_recognize_source(
        log_name="标题", log_context="标题", native_fn=lambda: None, plugin_fn=plugin_fn,
    )

    assert result is None
    plugin_fn.assert_not_called()


def test_recognize_help_rematches_with_plugin_elements(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    辅助识别返回不同要素时，双入口都应按规范化标题、年份和季集重新识别为剧集。
    """
    chain = _chain(monkeypatch, plugin_first=False)
    expected = _media("rematched")
    event = Event(
        ChainEventType.NameRecognize,
        {"name": "Fixed.Title / 别名", "year": "2023/2024", "season": "2", "episode": 0},
    )
    chain.eventmanager.send_event.return_value = event
    chain.eventmanager.async_send_event = AsyncMock(return_value=event)
    chain.recognize_media = Mock(return_value=expected)
    chain.async_recognize_media = AsyncMock(return_value=expected)
    share_meta = MetaInfo("Original Title 2020")

    sync_result = chain.recognize_help(
        "Original Title 2020", MetaInfo("Original Title 2020"), share_meta=share_meta,
        media_source=MediaSource.TMDB, episode_group="group-1",
    )
    async_result = asyncio.run(
        chain.async_recognize_help(
            "Original Title 2020", MetaInfo("Original Title 2020"), share_meta=share_meta,
            media_source=MediaSource.TMDB, episode_group="group-1",
        )
    )

    assert sync_result is async_result is expected
    for call in (chain.recognize_media.call_args, chain.async_recognize_media.await_args):
        meta = call.kwargs["meta"]
        assert meta.name == "Fixed Title"
        assert meta.year == "2023"
        assert meta.begin_season == 2
        assert meta.begin_episode == 0
        assert meta.type == MediaType.TV
        assert call.kwargs["share_meta"] is share_meta
        assert call.kwargs["media_source"] == MediaSource.TMDB
        assert call.kwargs["episode_group"] == "group-1"
    assert chain.eventmanager.send_event.call_args.args == (
        ChainEventType.NameRecognize, {"title": "Original Title 2020"},
    )


@pytest.mark.parametrize(
    "event_data",
    [
        None,
        {"name": "Unknown"},
        {"name": ""},
        {"name": "Same Title", "year": "2020"},
    ],
)
def test_recognize_help_rejects_empty_unknown_or_unchanged_elements(
    monkeypatch: pytest.MonkeyPatch,
    event_data,
) -> None:
    """
    无事件结果、标题为空或未知、要素与原始识别一致时均不重新识别。

    :param monkeypatch: 替换配置快照的测试夹具
    :param event_data: 插件返回的事件数据，None 表示没有处理结果
    """
    chain = _chain(monkeypatch, plugin_first=False)
    event = None if event_data is None else Event(ChainEventType.NameRecognize, event_data)
    chain.eventmanager.send_event.return_value = event
    chain.eventmanager.async_send_event = AsyncMock(return_value=event)
    chain.recognize_media = Mock()
    chain.async_recognize_media = AsyncMock()

    assert chain.recognize_help("Same Title 2020", MetaInfo("Same Title 2020")) is None
    assert asyncio.run(chain.async_recognize_help("Same Title 2020", MetaInfo("Same Title 2020"))) is None
    chain.recognize_media.assert_not_called()
    chain.async_recognize_media.assert_not_called()


def test_recognize_help_drops_non_numeric_year_and_keeps_movie_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    辅助识别年份非数字时应丢弃年份，未给出季集时保持原类型。
    """
    chain = _chain(monkeypatch, plugin_first=False)
    chain.eventmanager.send_event.return_value = Event(
        ChainEventType.NameRecognize, {"name": "Another Title", "year": "unknown"},
    )
    chain.recognize_media = Mock(return_value=None)
    org_meta = MetaInfo("Original Title 2020")
    org_meta.type = MediaType.MOVIE

    assert chain.recognize_help("Original Title 2020", org_meta) is None

    meta = chain.recognize_media.call_args.kwargs["meta"]
    assert meta.name == "Another Title"
    assert meta.year is None
    assert meta.begin_season is None
    assert meta.type == MediaType.MOVIE
