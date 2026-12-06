"""
验证外部媒体模块同步与异步客户端共享请求和投影规则。
"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from app.modules.anilist.anilist import AniListApi
from app.modules.bangumi.bangumi import BangumiApi


def test_bangumi_sync_async_share_request_and_projection(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Bangumi 同步异步搜索与人物投影应使用同一请求和结果规则。
    """
    api = BangumiApi()
    sync_invoke = Mock(
        side_effect=[
            {"list": [{"id": 1}]},
            [{"id": 2, "name": "角色", "actors": [{"id": 3}]}],
        ]
    )
    async_invoke = AsyncMock(
        side_effect=[
            {"list": [{"id": 1}]},
            [{"id": 2, "name": "角色", "actors": [{"id": 3}]}],
        ]
    )
    monkeypatch.setattr(api, "_BangumiApi__invoke", sync_invoke)
    monkeypatch.setattr(api, "_BangumiApi__async_invoke", async_invoke)

    sync_search = api.search("葬送的芙莉莲")
    async_search = asyncio.run(api.async_search("葬送的芙莉莲"))
    sync_credits = api.credits(154587)
    async_credits = asyncio.run(api.async_credits(154587))

    assert sync_search == async_search == [{"id": 1}]
    assert sync_credits == async_credits == [
        {"id": 3, "career": ["角色"]}
    ]
    assert sync_invoke.call_args_list[0].args == async_invoke.await_args_list[0].args
    assert sync_invoke.call_args_list[1].args == async_invoke.await_args_list[1].args
    assert sync_invoke.call_args_list[1].kwargs.keys() == async_invoke.await_args_list[1].kwargs.keys()


def test_anilist_sync_async_share_queries_and_projection(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    AniList 同步异步搜索与人物入口应共享查询文本、变量和投影。
    """
    api = AniListApi()
    search_payload = {"Page": {"media": [{"id": 154587}]}}
    person_payload = {"Staff": {"id": 95075, "name": {"native": "种崎敦美"}}}
    sync_invoke = Mock(side_effect=[search_payload, person_payload])
    async_invoke = AsyncMock(side_effect=[search_payload, person_payload])
    monkeypatch.setattr(api, "_invoke", sync_invoke)
    monkeypatch.setattr(api, "_async_invoke", async_invoke)

    sync_search = AniListApi.search.__wrapped__(api, "Frieren", 12)
    async_search = asyncio.run(
        AniListApi.async_search.__wrapped__(api, "Frieren", 12)
    )
    sync_person = AniListApi.person_detail.__wrapped__(api, 95075)
    async_person = asyncio.run(
        AniListApi.async_person_detail.__wrapped__(api, 95075)
    )

    assert sync_search == async_search == [{"id": 154587}]
    assert sync_person == async_person == person_payload["Staff"]
    assert sync_invoke.call_args_list[0] == async_invoke.await_args_list[0]
    assert sync_invoke.call_args_list[1] == async_invoke.await_args_list[1]
