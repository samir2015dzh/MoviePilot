"""
验证配置值类型转换、保存后重载及敏感值日志保护。
"""

from typing import Any
from unittest.mock import Mock

import pytest

from app.runtime.config import Settings, settings


def test_update_float_setting_accepts_json_integer(monkeypatch) -> None:
    """
    浮点配置应接受 JSON 整数并按浮点值持久化。
    """
    persisted: dict[str, Any] = {}

    def persist_setting(
        field_name: str,
        original_value: Any,
        converted_value: Any,
    ) -> tuple[bool, str]:
        """
        记录待持久化配置，避免测试写入真实配置文件。
        """
        persisted.update(
            field_name=field_name,
            original_value=original_value,
            converted_value=converted_value,
        )
        return True, ""

    monkeypatch.setattr(settings, "ENCODING_DETECTION_MIN_CONFIDENCE", 0.3)
    monkeypatch.setattr(
        type(settings),
        "update_env_config",
        staticmethod(persist_setting),
    )

    success, message = settings.update_setting("ENCODING_DETECTION_MIN_CONFIDENCE", 1)

    assert success is True
    assert message == ""
    assert settings.ENCODING_DETECTION_MIN_CONFIDENCE == 1.0
    assert isinstance(settings.ENCODING_DETECTION_MIN_CONFIDENCE, float)
    assert persisted == {
        "field_name": "ENCODING_DETECTION_MIN_CONFIDENCE",
        "original_value": 1,
        "converted_value": 1.0,
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, 0.0), (1, 1.0), ("0.3", 0.3)],
)
def test_float_setting_survives_save_and_reload(tmp_path, monkeypatch, value, expected) -> None:
    """
    浮点配置的显式零、整数和数字文本在保存及重启后保持浮点语义。
    """
    env_path = tmp_path / "app.env"
    env_path.write_text("ENCODING_DETECTION_MIN_CONFIDENCE='0.7'\n", encoding="utf-8")
    monkeypatch.delenv("ENCODING_DETECTION_MIN_CONFIDENCE", raising=False)
    monkeypatch.setattr("app.runtime.config.get_env_path", lambda: env_path)
    config = Settings(_env_file=env_path, CONFIG_DIR=str(tmp_path), API_TOKEN="0123456789abcdef")

    success, _message = config.update_setting("ENCODING_DETECTION_MIN_CONFIDENCE", value)

    assert success is True
    assert config.ENCODING_DETECTION_MIN_CONFIDENCE == expected
    reloaded = Settings(_env_file=env_path, CONFIG_DIR=str(tmp_path), API_TOKEN="0123456789abcdef")
    assert reloaded.ENCODING_DETECTION_MIN_CONFIDENCE == expected
    assert isinstance(config.ENCODING_DETECTION_MIN_CONFIDENCE, float)
    assert isinstance(reloaded.ENCODING_DETECTION_MIN_CONFIDENCE, float)


def test_short_api_token_update_does_not_log_token(monkeypatch) -> None:
    """
    短 API_TOKEN 自动替换时日志不得包含令牌原文。
    """
    config = Settings(API_TOKEN="0123456789abcdef")
    messages: list[str] = []
    monkeypatch.setattr(Settings, "update_env_config", lambda *_args: (True, ""))
    monkeypatch.setattr(
        "app.runtime.config.logger.warning",
        messages.append,
    )

    success, message = config.update_setting("API_TOKEN", "short-token")

    assert success is True
    assert message == ""
    assert config.API_TOKEN != "short-token"
    assert messages
    assert "short-token" not in messages[0]


def test_rust_accel_update_uses_field_policy(monkeypatch) -> None:
    """
    free-threaded 运行时的 Rust 加速约束由字段策略执行。
    """
    config = Settings(RUST_ACCEL=True)
    monkeypatch.setattr("app.runtime.config.is_free_threaded_runtime", lambda: True)

    success, message = config.update_setting("RUST_ACCEL", False)

    assert success is False
    assert message == "free-threaded 运行时必须启用 Rust 加速"
    assert config.RUST_ACCEL is True


def test_unchanged_setting_reports_no_update(monkeypatch) -> None:
    """
    新值与当前值一致时不写入 app.env，返回无需更新。
    """
    config = Settings(RUST_ACCEL=True)
    write = Mock()
    monkeypatch.setattr(Settings, "update_env_config", write)

    assert config.update_setting("RUST_ACCEL", True) == (None, "")
    write.assert_not_called()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("themoviedb,bangumi,douban", "themoviedb,douban"),
        ("imdb, TVDB ,anilist", "themoviedb"),
        ("douban", "douban"),
    ],
)
def test_media_source_settings_drop_removed_builtin_sources(value, expected) -> None:
    """
    加载旧配置时剔除已删除的内置媒体来源，全部被剔除时回到 TMDB。
    """
    config = Settings(SEARCH_SOURCE=value, RECOGNIZE_SOURCE=value, SCRAP_SOURCE=value)

    assert config.SEARCH_SOURCE == expected
    assert config.RECOGNIZE_SOURCE == expected
    assert config.SCRAP_SOURCE == expected


def test_media_source_update_persists_filtered_sources(monkeypatch) -> None:
    """
    保存媒体来源时写入剔除已删除来源后的值。
    """
    config = Settings(SEARCH_SOURCE="themoviedb")
    persisted: list[tuple[str, Any, Any]] = []
    monkeypatch.setattr(
        Settings,
        "update_env_config",
        lambda *args: persisted.append(args[-3:]) or (True, ""),
    )

    success, _message = config.update_setting("SEARCH_SOURCE", "douban,bangumi")

    assert success is True
    assert config.SEARCH_SOURCE == "douban"
    assert persisted == [("SEARCH_SOURCE", "douban,bangumi", "douban")]


def test_repo_github_headers_select_repository_token() -> None:
    """
    仓库专用 GitHub Token 优先，格式错误条目被跳过，未匹配时回到通用请求头。
    """
    config = Settings(
        GITHUB_TOKEN="global-token",
        REPO_GITHUB_TOKEN="owner/repo:repo-token,broken,owner/empty:,a:b:c",
    )

    assert config.REPO_GITHUB_HEADERS("owner/repo")["Authorization"] == "Bearer repo-token"
    assert config.REPO_GITHUB_HEADERS("owner/other")["Authorization"] == "Bearer global-token"
    assert config.REPO_GITHUB_HEADERS()["Authorization"] == "Bearer global-token"
    assert Settings(GITHUB_TOKEN=None).GITHUB_HEADERS == {}
