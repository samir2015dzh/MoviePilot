"""
验证网络测试目录按部署设置生成目标并按模块启用状态裁剪。
"""

from typing import Any

import pytest

from app.application.nettest.catalogue import build_network_rules


def _settings_reader(**values: Any):
    """
    构造读取固定设置快照的设置读取器。

    :param values: 覆盖默认值的设置项
    :return: 与宿主设置读取协议一致的函数
    """

    def read(key: str, default: Any = None) -> Any:
        """
        返回快照中的设置值，未配置时返回调用方默认值。
        """
        return values.get(key, default)

    return read


def _rules_by_id(**values: Any) -> dict[str, Any]:
    """
    生成完整网络测试目录并按目标标识索引。

    :param values: 覆盖默认值的设置项
    :return: 目标标识到规则的映射
    """
    return {rule.id: rule for rule in build_network_rules(_settings_reader(**values), None)}


def test_custom_tmdb_domain_adds_configured_target_after_official_api():
    """
    自定义 TMDB 域名在官方 API 后追加独立目标，并限制只跟随该域名的 API 跳转。
    """
    rules = build_network_rules(
        _settings_reader(TMDB_API_DOMAIN="tmdb.example", TMDB_API_KEY="tmdb-key"),
        None,
    )
    ids = [rule.id for rule in rules]
    configured = next(rule for rule in rules if rule.id == "tmdb_api_configured")

    assert ids.index("tmdb_api_configured") == ids.index("tmdb_api") + 2
    assert configured.url == "https://tmdb.example/3/movie/550?api_key=tmdb-key"
    assert configured.allowed_redirect_prefixes == ("https://tmdb.example/3/",)
    assert configured.module_ids == ("TheMovieDbModule",)


def test_official_tmdb_domain_does_not_add_configured_target():
    """
    使用官方 TMDB 域名时不重复生成自定义域名目标。
    """
    assert "tmdb_api_configured" not in _rules_by_id(TMDB_API_DOMAIN="api.tmdb.org")


def test_bangumi_image_proxy_target_hides_path_in_name():
    """
    配置 Bangumi 图片代理时按主机和端口命名，并只允许同一路径前缀内跳转。
    """
    rule = _rules_by_id(BANGUMI_IMAGE_DOMAIN=" https://img.example:8443/bgm ")["bangumi_image_proxy"]

    assert rule.name == "Bangumi 图片代理"
    assert rule.url == "https://img.example:8443/bgm/"
    assert rule.allowed_redirect_prefixes == ("https://img.example:8443/bgm/",)
    assert rule.module_ids == ("BangumiModule",)
    assert rule.proxy is True


@pytest.mark.parametrize(
    "configured_url",
    [
        "http://img.example/bgm",
        "https://user:secret@img.example/bgm",
        "https://img.example/bgm?token=1",
        "https://img.example:99999/bgm",
        "https://[invalid/bgm",
    ],
)
def test_bangumi_image_proxy_rejects_unsafe_or_invalid_urls(configured_url):
    """
    非 HTTPS、携带凭据或查询参数、端口非法及无法解析的图片代理地址不生成探测目标。
    """
    assert "bangumi_image_proxy" not in _rules_by_id(BANGUMI_IMAGE_DOMAIN=configured_url)


def test_network_proxy_rejects_unparseable_address():
    """
    代理地址无法提取主机时不生成网络代理目标，合法地址补全展示协议。
    """
    assert "network_proxy" not in _rules_by_id(PROXY_HOST="[invalid")
    assert _rules_by_id(PROXY_HOST="proxy.local:7890")["network_proxy"].display_address == (
        "http://proxy.local:7890"
    )


def test_enabled_module_filter_keeps_unscoped_and_enabled_targets():
    """
    指定启用模块后只保留无模块限制或所属模块已启用的目标。
    """
    rules = build_network_rules(_settings_reader(), lambda: {"FanartModule"})

    assert rules
    assert all(not rule.module_ids or "FanartModule" in rule.module_ids for rule in rules)
    assert "fanart_api" in {rule.id for rule in rules}
    assert "tmdb_api" not in {rule.id for rule in rules}
    assert any(not rule.module_ids for rule in rules)
