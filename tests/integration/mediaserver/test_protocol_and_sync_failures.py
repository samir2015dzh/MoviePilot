"""
媒体服务器审查问题的离线回归，覆盖认证、缺集、协议字段与同步失败保护。
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import sessionmaker

from app.adapters.network.http import RequestUtils
from app.application.mediaserver import MediaServerSyncItem, format_emby_item
from app.chain.download.existence import DownloadExistenceOwner
from app.chain.mediaserver import MediaServerChain
from app.db.adapters.mediaserver import TransactionalMediaServerRepository
from app.db.models.mediaserver import MediaServerItem as CachedItem
from app.domain.context import MediaInfo
from app.domain.meta.metavideo import MetaVideo
from app.modules._base.mediaserver import emby_episode_numbers
from app.modules.emby.emby import Emby
from app.schemas.mediaserver import ExistMediaInfo, MediaServerLibrary
from app.schemas.types import MediaSource, MediaType
from tests.support.database import create_test_engine, temp_database_url


def _response(payload, status=200):
    """
    创建不会访问网络的 HTTP 响应替身。
    """
    return Mock(status_code=status, ok=status < 400, json=Mock(return_value=payload))


@pytest.mark.parametrize("played_at", [
    "2026-10-01T12:34:56Z", "2026-10-01T12:34:56+00:00",
    "2026-10-01T12:34:56.1234567Z", "2026-10-01T12:34:56.5+08:00",
    "2026-10-01T12:34:56",
])
def test_emby_accepts_iso_playback_dates(played_at):
    """
    ISO 日期的小数秒和时区变化不应导致整个媒体条目被丢弃。
    """
    item = format_emby_item({
        "Id": "film", "Name": "电影", "Type": "Movie",
        "UserData": {"Played": True, "LastPlayedDate": played_at},
    }, server="emby")
    assert item is not None
    assert item.user_state.last_played_date == "2026-10-01 12:34:56"


@pytest.mark.parametrize("end,expected", [
    (3, [1, 2, 3]), (None, [1]), (0, [1]),
    (1000, list(range(1, 1001))), (1001, [1]), (20231105, [1]),
])
def test_emby_combined_episode_includes_end(end, expected, monkeypatch):
    """
    合并剧集的每个集号都应存在，并映射到同一个物理条目标识；跨度超过上限的异常结束集号按单集处理。
    """
    client = Emby.__new__(Emby)
    client._host, client._apikey, client.user = "https://media.invalid/", "key", "user"
    monkeypatch.setattr(client, "get_iteminfo", lambda *_args, **_kwargs: Mock())
    monkeypatch.setattr("app.application.mediaserver.MediaServerIdentityHelper.is_compatible", lambda *_args: True)
    monkeypatch.setattr(RequestUtils, "get_res", lambda *_args, **_kwargs: _response({"Items": [{
        "Id": "episode", "ParentIndexNumber": 1, "IndexNumber": 1, "IndexNumberEnd": end,
    }]}))
    assert client.get_tv_episodes(item_id="series")[1] == {1: expected}
    assert client.get_season_episode_ids("series", 1) == {number: "episode" for number in expected}


def test_emby_episode_numbers_rejects_abnormal_span_without_expanding(monkeypatch):
    """
    异常结束集号不应被展开，只保留起始集号并给出可定位条目的警告。
    """
    warnings = []
    monkeypatch.setattr("app.modules._base.mediaserver.logger.warning", warnings.append)
    numbers = emby_episode_numbers({"Id": "clip", "Name": "录像", "IndexNumber": 3, "IndexNumberEnd": 2_000_000_000})
    assert numbers == range(3, 4)
    assert len(warnings) == 1 and "录像" in warnings[0] and "3-2000000000" in warnings[0]


@pytest.mark.parametrize("server_order", [("partial", "complete"), ("complete", "partial"), ("odd", "even")])
def test_tv_existence_merges_all_servers_independently_of_order(server_order, monkeypatch):
    """
    多个服务器上的完整或互补集数都应参与缺集计算。
    """
    owner = DownloadExistenceOwner.__new__(DownloadExistenceOwner)
    owner.media_server_repository = Mock(get_item_id=Mock(return_value=None))
    episodes = {"partial": [1], "complete": [1, 2], "odd": [1], "even": [2]}
    owner.media_exists = lambda **kwargs: ExistMediaInfo(type=MediaType.TV, seasons={1: episodes[kwargs["server"]]})
    monkeypatch.setattr("app.chain.download.existence.get_mediaserver_configs",
                        lambda: [SimpleNamespace(name=name) for name in server_order])
    media = MediaInfo()
    media.type = MediaType.TV
    media.media_source, media.media_id = MediaSource.TMDB, "123"
    media.seasons = {1: [1, 2]}
    result = owner._media_exists_with_server_cache(media, {})
    assert result.seasons == {1: [1, 2]}
    assert owner.get_no_exists_info(MetaVideo("示例 S01"), media) == (True, {})


@pytest.fixture
def sync_repository(tmp_path):
    """
    为每次同步场景创建独占临时测试库缓存，预存一条旧媒体。
    """
    engine = create_test_engine(temp_database_url(tmp_path / 'library.db'))
    factory = sessionmaker(bind=engine)
    CachedItem.__table__.create(bind=engine)
    repository = TransactionalMediaServerRepository(factory)
    repository.upsert(MediaServerSyncItem(
        server="test", library="library", item_id="old", item_type="电影", title="旧媒体",
        original_title=None, year=None, media_source=None, media_id=None, path=None,
        seasoninfo=(), note_json=None, lst_mod_date="2026-10-01 00:00:00",
    ))
    yield repository, factory
    engine.dispose()


def _sync_client(monkeypatch, payload):
    """
    使用真实 Emby 客户端，仅替换 HTTP 传输边界。
    """
    calls = []

    def respond(*args, **kwargs):
        """
        为分页场景按请求顺序返回响应，其余场景复用固定响应。
        """
        calls.append((args, kwargs))
        return payload if payload is None or hasattr(payload, "status_code") else payload(*args, **kwargs)

    monkeypatch.setattr(RequestUtils, "get_res", respond)
    client = Emby.__new__(Emby)
    client._host, client._apikey, client.user = "https://emby.invalid/", "key", "u"
    client._playhost, client._sync_libraries = None, []
    return client, calls


_EMPTY_PAYLOAD = {"Items": [], "TotalRecordCount": 0}


@pytest.mark.parametrize("state", ["network", "rejected", "empty"])
def test_remote_library_failure_preserves_cache(state, monkeypatch, sync_repository):
    """
    真实同步链只在确认成功的空库后删除旧缓存，网络失败必须保留旧记录。
    """
    repository, factory = sync_repository
    successful_empty = state == "empty"
    payload = None if state == "network" else _response(
        _EMPTY_PAYLOAD if successful_empty else {},
        status=403 if state == "rejected" else 200,
    )
    client, calls = _sync_client(monkeypatch, payload)
    chain = MediaServerChain.__new__(MediaServerChain)
    chain.items = lambda **kwargs: client.get_items(kwargs["library_id"])
    def operation():
        """
        对真实短事务缓存执行完整服务器枚举。
        """
        return chain._sync_server_libraries(
            "test", [MediaServerLibrary(id="library", name="媒体库")], {"library": None}, repository,
            "2026-10-23 00:00:00", None, 1, 1, None, 0,
        )
    if successful_empty:
        assert operation() == (0, 0)
    else:
        with pytest.raises(ConnectionError):
            operation()
    with factory() as session:
        assert session.query(CachedItem).count() == (0 if successful_empty else 1)
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["network", "rejected"])
def test_partial_library_failure_preserves_older_rows(failure, monkeypatch, sync_repository):
    """
    后续页或子目录失败时，即使已写入部分新媒体，也不能清理尚未枚举的旧媒体。
    """
    movie = {"Id": "new", "Type": "Movie", "Name": "电影", "ProductionYear": 2026,
             "Path": "/media/new", "ProviderIds": {"Tmdb": "123"}}
    responses = iter([_response({"Items": [movie], "TotalRecordCount": 2}),
                      _response({}, status=503) if failure == "rejected" else None])
    client, calls = _sync_client(monkeypatch, lambda *_args, **_kwargs: next(responses))
    chain = MediaServerChain.__new__(MediaServerChain)
    chain.items = lambda **kwargs: client.get_items(kwargs["library_id"])
    repository, factory = sync_repository
    with pytest.raises(ConnectionError):
        chain._sync_server_libraries(
            "test", [MediaServerLibrary(id="library", name="媒体库")], {"library": None}, repository,
            "2026-10-23 00:00:00", None, 1, 1, None, 0,
        )
    with factory() as session:
        assert session.query(CachedItem).filter(CachedItem.item_id == "old").count() == 1
        assert session.query(CachedItem).count() > 1
    assert len(calls) == 2
