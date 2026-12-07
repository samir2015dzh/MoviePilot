"""
验证删除音乐功能的迁移：清除音乐存量数据、删除音乐专用列与映射表、重算订阅身份键，并可降级补回结构。
"""

import hashlib
import importlib
import json

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.support.database import create_test_engine


def _legacy_key(username, media_type, source, media_id, season, group):
    """
    按删除前规则计算非音乐订阅的身份键（末尾音乐实体类型为 None）。
    """
    identity = [username, media_type, source, media_id, season, group, None]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _new_key(username, media_type, source, media_id, season, group):
    """
    按删除后规则计算订阅身份键。
    """
    identity = [username, media_type, source, media_id, season, group]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _create_schema(connection):
    """
    建出迁移涉及的最小旧结构：带音乐列的业务表、音乐映射表与待整理任务表。
    """
    statements = (
        "CREATE TABLE subscribe (id SERIAL PRIMARY KEY, name VARCHAR, type VARCHAR, username VARCHAR,"
        " media_source VARCHAR, media_id VARCHAR, season INTEGER, episode_group VARCHAR, activity_key VARCHAR(32),"
        " identity_key VARCHAR, music_type VARCHAR, total_tracks INTEGER, downloaded_tracks JSON,"
        " audio_quality VARCHAR, audio_format VARCHAR, min_bitrate INTEGER, min_bit_depth INTEGER,"
        " min_sample_rate INTEGER, current_audio_format VARCHAR, current_bitrate INTEGER,"
        " current_bit_depth INTEGER, current_sample_rate INTEGER)",
        "CREATE UNIQUE INDEX uq_subscribe_identity_key ON subscribe (identity_key)",
        "CREATE TABLE subscribehistory (id SERIAL PRIMARY KEY, type VARCHAR, activity_key VARCHAR(32),"
        " music_type VARCHAR, total_tracks INTEGER, audio_quality VARCHAR, audio_format VARCHAR,"
        " min_bitrate INTEGER, min_bit_depth INTEGER, min_sample_rate INTEGER, current_audio_format VARCHAR,"
        " current_bitrate INTEGER, current_bit_depth INTEGER, current_sample_rate INTEGER)",
        "CREATE TABLE downloadhistory (id SERIAL PRIMARY KEY, type VARCHAR NOT NULL, music_type VARCHAR)",
        "CREATE TABLE downloadfailure (id SERIAL PRIMARY KEY, type VARCHAR)",
        "CREATE TABLE downloadpending (id SERIAL PRIMARY KEY, type VARCHAR)",
        "CREATE TABLE transferhistory (id SERIAL PRIMARY KEY, type VARCHAR, music_type VARCHAR,"
        " total_tracks INTEGER, audio_format VARCHAR, audio_lossless BOOLEAN, bit_depth INTEGER,"
        " sample_rate INTEGER, bitrate INTEGER)",
        "CREATE TABLE mediaserveritem (id SERIAL PRIMARY KEY, item_type VARCHAR)",
        "CREATE TABLE subscribeactivity (id SERIAL PRIMARY KEY, activity_key VARCHAR(32))",
        "CREATE TABLE transferpending (task_id VARCHAR PRIMARY KEY, planning_input JSON)",
        "CREATE TABLE transferexecutionstep (id SERIAL PRIMARY KEY, task_id VARCHAR)",
        "CREATE TABLE musicartistalias (id SERIAL PRIMARY KEY, musicbrainz_artist_id VARCHAR(36))",
        "CREATE TABLE systemconfig (id SERIAL PRIMARY KEY, key VARCHAR NOT NULL, value JSON)",
    )
    for statement in statements:
        connection.execute(sa.text(statement))


def _seed(connection):
    """
    写入音乐与影视各一组存量数据。
    """
    video_key = _legacy_key("alice", "电视剧", "themoviedb", "1", 1, None)
    rows = (
        "INSERT INTO subscribe (id, name, type, username, media_source, media_id, season, activity_key, identity_key,"
        f" music_type) VALUES (1, 'show', '电视剧', 'alice', 'themoviedb', '1', 1, 'tv-act', '{video_key}', NULL)",
        "INSERT INTO subscribe (id, name, type, username, media_source, media_id, activity_key, identity_key,"
        " music_type) VALUES (2, 'album', '音乐', 'alice', 'musicbrainz', 'mb', 'music-act', 'music-key', 'album')",
        "INSERT INTO subscribehistory (id, type, activity_key) VALUES (1, '电影', 'movie-act'), (2, '音乐', 'old-music-act')",
        "INSERT INTO downloadhistory (id, type) VALUES (1, '电影'), (2, '音乐')",
        "INSERT INTO downloadfailure (id, type) VALUES (1, '电视剧'), (2, '音乐')",
        "INSERT INTO downloadpending (id, type) VALUES (1, '电影'), (2, '音乐')",
        "INSERT INTO transferhistory (id, type) VALUES (1, '电影'), (2, '音乐')",
        "INSERT INTO mediaserveritem (id, item_type) VALUES (1, '电视剧'), (2, '音乐')",
        "INSERT INTO subscribeactivity (id, activity_key) VALUES (1, 'tv-act'), (2, 'music-act'),"
        " (3, 'old-music-act'), (4, 'movie-act')",
        "INSERT INTO transferpending (task_id, planning_input) VALUES"
        " ('video', '{\"media_type\": \"电影\"}'),"
        " ('music', '{\"media_type\": \"音乐\"}'),"
        " ('music-info', '{\"mediainfo\": {\"type\": \"音乐\"}}'),"
        " ('unknown', '{}')",
        "INSERT INTO transferexecutionstep (id, task_id) VALUES (1, 'video'), (2, 'music'), (3, 'music-info')",
        "INSERT INTO musicartistalias (id, musicbrainz_artist_id) VALUES (1, 'artist')",
    )
    for statement in rows:
        connection.execute(sa.text(statement))


def _policy(revision):
    """
    构造同时含影视与音乐分类、规则、兜底和字段别名的旧分类策略。
    """
    music_condition = {"field": "music.album_type", "operator": "equals", "value": "Album"}
    return {
        "revision": revision,
        "categories": [
            {"id": "movie.uncategorized", "media_type": "电影", "name": "未分类"},
            {"id": "music.uncategorized", "media_type": "音乐", "name": "未分类"},
            {"id": "music.album", "media_type": "音乐", "name": "Album"},
        ],
        "rules": [
            {"id": "movie.anime", "media_types": ["电影"], "when": {"field": "media.genres"},
             "target": {"category_id": "movie.uncategorized"}},
            {"id": "shared", "media_types": ["电影", "音乐"], "when": {"field": "media.year"},
             "target": {"labels": ["x"]}},
            {"id": "music.album.default", "media_types": ["音乐"], "when": music_condition,
             "target": {"category_id": "music.album"}},
            {"id": "any-type-music-field", "media_types": [], "when": {"any": [music_condition]},
             "target": {"labels": ["y"]}},
            {"id": "to-music-category", "media_types": [], "when": {"field": "media.year"},
             "target": {"category_id": "music.album"}},
        ],
        "fallbacks": {"电影": "movie.uncategorized", "音乐": "music.uncategorized"},
        "source_fallbacks": {"douban": {"电影": "movie.uncategorized", "音乐": "music.uncategorized"}},
        "field_aliases": {"music.genres": {"rock": "Rock"}, "media.genres": {"a": "A"}},
    }


def _seed_config(connection):
    """
    写入含音乐项的系统配置。
    """
    configs = {
        "DefaultMusicSubscribeConfig": {"quality": "flac"},
        "DefaultTvSubscribeConfig": {"quality": "1080p"},
        "MediaClassificationPolicy": {"active": _policy(2), "history": [_policy(1)]},
        "Directories": [{"name": "电影", "media_type": "电影"}, {"name": "音乐", "media_type": "音乐"},
                        {"name": "全部"}],
        "MediaServers": [{"name": "emby", "type": "Emby"}, {"name": "nd", "type": "Navidrome"}],
        "ScrapingSwitchs": {"movie_nfo": "missingOnly", "music_nfo": "always", "music_lyrics": "upgrade"},
        "SubscribeDefaultParams": {"quality": "1080p", "audio_format": "flac", "min_bitrate": 320000},
    }
    statement = sa.text("INSERT INTO systemconfig (key, value) VALUES (:key, :value)").bindparams(
        sa.bindparam("value", type_=sa.JSON())
    )
    for key, value in configs.items():
        connection.execute(statement, {"key": key, "value": value})


def _config(connection, key):
    """
    读取一条系统配置的解码值；不存在时为 None。
    """
    value = connection.execute(sa.text("SELECT value FROM systemconfig WHERE key = :key"), {"key": key}).scalar()
    return json.loads(value) if isinstance(value, str) else value


def _values(connection, sql):
    """
    读取单列查询结果并排序。
    """
    return sorted(row[0] for row in connection.execute(sa.text(sql)))


def test_remove_music_migration_upgrade_and_downgrade(monkeypatch):
    """
    升级只删除音乐数据、音乐配置项与音乐结构并重算身份键，重复执行无副作用；降级补回列、映射表与旧身份键。
    """
    migration = importlib.import_module("database.versions.f4b8d2c6a913_remove_music")
    alias_migration = importlib.import_module("database.versions.a6d9e4c2b731_music_artist_alias")
    engine = create_test_engine()
    with engine.begin() as connection:
        _create_schema(connection)
        _seed(connection)
        _seed_config(connection)
        operations = Operations(MigrationContext.configure(connection))
        monkeypatch.setattr(migration, "op", operations)
        monkeypatch.setattr(alias_migration, "op", operations)

        migration.upgrade()
        migration.upgrade()

        for table in ("subscribehistory", "downloadhistory", "downloadfailure", "downloadpending", "transferhistory"):
            types = _values(connection, f"SELECT type FROM {table}")
            assert types and "音乐" not in types
        assert _values(connection, "SELECT id FROM subscribe") == [1]
        assert _values(connection, "SELECT item_type FROM mediaserveritem") == ["电视剧"]
        assert _values(connection, "SELECT activity_key FROM subscribeactivity") == ["movie-act", "tv-act"]
        assert _values(connection, "SELECT task_id FROM transferpending") == ["unknown", "video"]
        assert _values(connection, "SELECT task_id FROM transferexecutionstep") == ["video"]
        assert _values(connection, "SELECT identity_key FROM subscribe") == [
            _new_key("alice", "电视剧", "themoviedb", "1", 1, None)
        ]
        inspector = sa.inspect(connection)
        assert "musicartistalias" not in inspector.get_table_names()
        for table, columns in migration._MUSIC_COLUMNS.items():
            existing = {column["name"] for column in inspector.get_columns(table)}
            assert not existing & {name for name, _type in columns}
        assert _config(connection, "DefaultMusicSubscribeConfig") is None
        assert _config(connection, "DefaultTvSubscribeConfig") == {"quality": "1080p"}
        state = _config(connection, "MediaClassificationPolicy")
        for policy in (state["active"], *state["history"]):
            assert [item["id"] for item in policy["categories"]] == ["movie.uncategorized"]
            assert [item["id"] for item in policy["rules"]] == ["movie.anime", "shared"]
            assert policy["rules"][1]["media_types"] == ["电影"]
            assert policy["fallbacks"] == {"电影": "movie.uncategorized"}
            assert policy["source_fallbacks"] == {"douban": {"电影": "movie.uncategorized"}}
            assert policy["field_aliases"] == {"media.genres": {"a": "A"}}
        assert [item["name"] for item in _config(connection, "Directories")] == ["电影", "全部"]
        assert _config(connection, "MediaServers") == [{"name": "emby", "type": "Emby"}]
        assert _config(connection, "ScrapingSwitchs") == {"movie_nfo": "missingOnly"}
        assert _config(connection, "SubscribeDefaultParams") == {"quality": "1080p"}
        assert "uq_subscribe_identity_key" in {item["name"] for item in inspector.get_indexes("subscribe")}

        migration.downgrade()

        inspector = sa.inspect(connection)
        assert "musicartistalias" in inspector.get_table_names()
        for table, columns in migration._MUSIC_COLUMNS.items():
            existing = {column["name"] for column in inspector.get_columns(table)}
            assert {name for name, _type in columns} <= existing
        assert _values(connection, "SELECT identity_key FROM subscribe") == [
            _legacy_key("alice", "电视剧", "themoviedb", "1", 1, None)
        ]


def test_remove_music_migration_keeps_upstream_duplicate_subscriptions_unkeyed(monkeypatch):
    """
    上游身份迁移保留的重复订阅（同一身份只有一行持有键、其余为 NULL）在升级和降级时都不撞唯一索引，
    且仍由原先持有键的那一行持有新键。
    """
    migration = importlib.import_module("database.versions.f4b8d2c6a913_remove_music")
    alias_migration = importlib.import_module("database.versions.a6d9e4c2b731_music_artist_alias")
    engine = create_test_engine()
    legacy = _legacy_key("alice", "电视剧", "themoviedb", "1", 1, None)
    with engine.begin() as connection:
        _create_schema(connection)
        # id 2 是上游选定的持有者；id 1 和 3 是保留下来的重复行，身份键为 NULL。
        connection.execute(
            sa.text(
                "INSERT INTO subscribe (id, name, type, username, media_source, media_id, season, identity_key)"
                " VALUES (1, 'dup-a', '电视剧', 'alice', 'themoviedb', '1', 1, NULL),"
                f" (2, 'kept', '电视剧', 'alice', 'themoviedb', '1', 1, '{legacy}'),"
                " (3, 'dup-b', '电视剧', 'alice', 'themoviedb', '1', 1, NULL)"
            )
        )
        operations = Operations(MigrationContext.configure(connection))
        monkeypatch.setattr(migration, "op", operations)
        monkeypatch.setattr(alias_migration, "op", operations)

        migration.upgrade()

        keys = dict(connection.execute(sa.text("SELECT id, identity_key FROM subscribe")).all())
        assert keys == {1: None, 2: _new_key("alice", "电视剧", "themoviedb", "1", 1, None), 3: None}

        migration.downgrade()

        keys = dict(connection.execute(sa.text("SELECT id, identity_key FROM subscribe")).all())
        assert keys == {1: None, 2: legacy, 3: None}
