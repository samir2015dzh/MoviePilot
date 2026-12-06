"""
插件能力投影的隔离契约测试。
"""

from types import SimpleNamespace

import pytest

from app.runtime.extensions.plugin.contracts import PluginDashboardError, PluginNotFoundError
from app.runtime.extensions.plugin.projection import PluginProjection
from app.schemas.category import ClassificationFieldDefinition
from app.schemas.event import MediaSourceInfo


class _Plugin(SimpleNamespace):
    """
    提供可配置插件 hook 的最小运行态插件替身。
    """

    def __init__(self, enabled=True, **hooks):
        """
        保存启用状态、插件名称和 hook 实现。
        """
        super().__init__(plugin_name=hooks.pop("plugin_name", "测试插件"), **hooks)
        self._enabled = enabled

    def get_state(self):
        """
        返回预设启用状态。
        """
        return self._enabled

    def get_name(self):
        """
        返回插件展示名称。
        """
        return self.plugin_name


def test_projection_preserves_commands_and_api_adaptation() -> None:
    """
    命令补 pid，API 只补宿主路径，未声明认证时保留旧路由参数结构。
    """
    command = {"cmd": "/demo"}
    api = {"path": "/items", "endpoint": object()}
    plugin = _Plugin(
        get_command=lambda: [command],
        get_api=lambda: [api],
    )
    projection = PluginProjection({"Demo": plugin})

    assert projection.commands() == [{"cmd": "/demo", "pid": "Demo"}]
    assert projection.apis() == [{
        "path": "/Demo/items",
        "endpoint": api["endpoint"],
    }]
    assert api == {"path": "/items", "endpoint": api["endpoint"]}


def test_projection_filters_disabled_stateful_hooks_but_keeps_api_contract() -> None:
    """
    禁用插件不暴露命令/服务/模块，API 保持历史上的独立注册语义。
    """
    plugin = _Plugin(
        enabled=False,
        get_command=lambda: [{"cmd": "/demo"}],
        get_api=lambda: [{"path": "/items"}],
        get_service=lambda: [{"id": "job"}],
        get_module=lambda: {"recognize": object()},
    )
    projection = PluginProjection({"Demo": plugin})

    assert projection.commands() == []
    assert projection.services() == []
    assert projection.modules() == {}
    assert projection.apis() == [{"path": "/Demo/items"}]


def test_projection_preserves_services_modules_and_pid_filter():
    """
    指定 pid 时只投影目标插件，并保持各 hook 的原始结构。
    """
    demo = _Plugin(
        get_service=lambda: [{"id": "job"}],
        get_module=lambda: {"recognize": "handler"},
    )
    other = _Plugin(get_service=lambda: [{"id": "other"}])
    projection = PluginProjection({"Demo": demo, "Other": other})

    assert projection.services("Demo") == [{"id": "job"}]
    assert projection.modules("Demo") == {
        ("Demo", "测试插件"): {"recognize": "handler"}
    }


def test_projection_never_calls_retired_workflow_action_hook():
    """
    旧插件仍声明已删除的工作流动作 hook 时照常投影其他能力，该 hook 永远不会被调用。
    """
    def retired_actions():
        """
        工作流功能删除后宿主不得再调用的旧动作 hook。
        """
        raise AssertionError("get_actions 不应被调用")

    plugin = _Plugin(
        get_command=lambda: [{"cmd": "/demo"}],
        get_service=lambda: [{"id": "job"}],
        get_module=lambda: {"recognize": "handler"},
        get_actions=retired_actions,
    )
    projection = PluginProjection({"Demo": plugin})

    assert projection.commands() == [{"cmd": "/demo", "pid": "Demo"}]
    assert projection.services("Demo") == [{"id": "job"}]
    assert projection.modules() == {("Demo", "测试插件"): {"recognize": "handler"}}
    assert not hasattr(projection, "actions")


def test_projection_modules_skips_none_and_non_mapping_declarations():
    """
    get_module 未返回映射的插件被跳过并记日志，不污染整体模块投影。
    """
    errors = []
    log = SimpleNamespace(error=lambda message: errors.append(message))
    projection = PluginProjection(
        {
            "NoDecl": _Plugin(get_module=lambda: None),
            "ListDecl": _Plugin(get_module=lambda: ["not-a-mapping"]),
            "Healthy": _Plugin(get_module=lambda: {"recognize": "handler"}),
        },
        log=log,
    )

    assert projection.modules() == {("Healthy", "测试插件"): {"recognize": "handler"}}
    assert any("ListDecl" in message for message in errors)


def test_projection_collects_enabled_media_source_declarations():
    """
    只投影启用插件的媒体来源声明，并附带插件 ID 便于诊断。
    """
    demo = _Plugin(
        get_media_source=lambda: [{
            "name": "Acme Video",
            "media_source": "acme.video",
            "media_types": ["电影", "电视剧"],
            "classification_fields": [{
                "id": "extensions.acme.video.release_channel",
                "label": "发行渠道",
                "value_type": "enum",
                "operators": ["equals"],
            }],
        }],
    )
    disabled = _Plugin(
        enabled=False,
        get_media_source=lambda: [{"name": "Disabled", "media_source": "disabled"}],
    )
    projection = PluginProjection({"Demo": demo, "Disabled": disabled})

    assert projection.media_sources() == [{
        "name": "Acme Video",
        "media_source": "acme.video",
        "media_types": ["电影", "电视剧"],
        "classification_fields": [{
            "id": "extensions.acme.video.release_channel",
            "label": "发行渠道",
            "value_type": "enum",
            "operators": ["equals"],
        }],
        "plugin_id": "Demo",
    }]


def test_projection_serializes_public_media_source_sdk_model():
    """
    新 SDK 声明模型应继续出现在既有媒体来源接口中。
    """
    source = MediaSourceInfo(
        name="SDK Video",
        media_source="sdk.video",
        media_types=["电影"],
        classification_fields=[
            ClassificationFieldDefinition(
                id="extensions.sdk.video.channel",
                label="渠道",
                value_type="string",
                operators=["equals"],
                media_types=["电影"],
            )
        ],
    )
    projection = PluginProjection(
        {"SdkDemo": _Plugin(get_media_source=lambda: [source])}
    )

    projected = projection.media_sources()

    assert len(projected) == 1
    assert projected[0]["media_source"] == "sdk.video"
    assert projected[0]["plugin_id"] == "SdkDemo"
    assert projected[0]["classification_fields"][0]["id"] == (
        "extensions.sdk.video.channel"
    )


def test_projection_isolates_one_plugin_hook_failure():
    """
    单个插件 hook 失败只记日志，不阻断其他插件投影。
    """
    errors = []
    log = SimpleNamespace(error=lambda message: errors.append(message))

    def fail():
        """
        模拟插件 hook 抛出异常。
        """
        raise RuntimeError("broken")

    projection = PluginProjection(
        {
            "Broken": _Plugin(get_service=fail),
            "Healthy": _Plugin(get_service=lambda: [{"id": "healthy"}]),
        },
        log=log,
    )

    assert projection.services() == [{"id": "healthy"}]
    assert errors and "Broken" in errors[0]


def test_projection_builds_federation_and_auth_provider_entries():
    """
    联邦远程入口和插件认证入口保持既有字段与默认值。
    """
    plugin = _Plugin(
        get_render_mode=lambda: ("vue", "dist/assets"),
        get_auth_providers=lambda: [{"id": "demo-login"}],
    )
    projection = PluginProjection(
        {"Demo": plugin},
        remote_entry_factory=lambda plugin_id, path: f"/{plugin_id}/{path}",
    )

    assert projection.remotes() == [{
        "id": "Demo",
        "url": "/Demo/dist/assets",
        "name": "测试插件",
    }]
    assert projection.auth_providers() == [{
        "id": "demo-login",
        "type": "plugin",
        "plugin_id": "Demo",
        "name": "测试插件",
        "enabled": True,
        "component": "AuthPage",
        "remote": {
            "id": "Demo",
            "url": "/Demo/dist/assets",
            "name": "测试插件",
        },
    }]


def test_projection_versions_federation_remote_entry_after_plugin_update():
    """
    插件版本变化时，联邦入口 URL 应生成新的缓存键；版本只体现在 URL 中，不再单独下发。
    """
    plugin = _Plugin(
        plugin_version="1.2.3+build 4",
        get_render_mode=lambda: ("vue", "dist/assets"),
    )
    projection = PluginProjection(
        {"Demo": plugin},
        remote_entry_factory=lambda plugin_id, path: f"/{plugin_id}/{path}",
    )

    remote = projection.remotes()[0]
    assert remote["url"] == "/Demo/dist/assets?v=1.2.3%2Bbuild+4"
    assert set(remote) == {"id", "url", "name"}


def test_projection_exposes_source_identity_for_virtual_frontend_instance():
    """
    虚拟实例的联邦入口保留实例 URL，并补充共享源码身份。
    """
    plugin = _Plugin(
        plugin_source_id="Demo",
        get_render_mode=lambda: ("vue", "dist/assets"),
        get_auth_providers=lambda: [{"id": "demo-login"}],
    )
    projection = PluginProjection(
        {"DemoWork": plugin},
        remote_entry_factory=lambda plugin_id, path: f"/{plugin_id}/{path}",
    )

    assert projection.remotes()[0] == {
        "id": "DemoWork",
        "url": "/DemoWork/dist/assets",
        "name": "测试插件",
        "source_plugin_id": "Demo",
    }
    assert projection.auth_providers()[0]["remote"]["source_plugin_id"] == "Demo"


def test_projection_normalizes_sidebar_and_dashboard_metadata():
    """
    侧栏和仪表板元数据在投影层完成校验、排序与管理员默认权限。
    """
    plugin = _Plugin(
        get_render_mode=lambda: ("vue", "dist"),
        get_sidebar_nav=lambda: [{
            "key": "settings",
            "section": "invalid",
            "permission": "invalid",
            "order": "3",
        }],
        get_dashboard=lambda: ({}, {}, []),
        get_dashboard_meta=lambda: [{"name": "状态", "key": "status"}],
    )
    projection = PluginProjection({"Demo": plugin})

    assert projection.sidebar() == [{
        "plugin_id": "Demo",
        "nav_key": "settings",
        "title": "测试插件",
        "icon": "mdi-puzzle",
        "section": "system",
        "permission": "admin",
        "order": 3,
    }]
    assert projection.dashboard_metadata() == [{
        "id": "Demo",
        "name": "状态",
        "key": "status",
    }]


def test_projection_preserves_plugin_sidebar_permissions():
    """
    侧栏入口保留插件声明的权限，未声明权限时仅超级管理员可见，旧发现取值映射到现有分组与权限。
    """
    plugin = _Plugin(
        get_render_mode=lambda: ("vue", "dist"),
        get_sidebar_nav=lambda: [
            {"nav_key": "admin", "permission": "admin"},
            {"nav_key": "manage", "permission": "manage"},
            {"nav_key": "open"},
            {"nav_key": "legacy", "section": "Discovery", "permission": "discovery"},
        ],
    )
    projection = PluginProjection({"Demo": plugin})
    sidebar = {item["nav_key"]: item for item in projection.sidebar()}

    assert {key: item["permission"] for key, item in sidebar.items()} == {
        "admin": "admin",
        "manage": "manage",
        "open": "admin",
        "legacy": "search",
    }
    # 已删除的发现分组与权限分类映射到「开始」分组与搜索权限，旧插件入口不降为管理员专属
    assert sidebar["legacy"]["section"] == "start"


def test_projection_dashboard_metadata_falls_back_and_isolates_failures():
    """
    仪表板元数据跳过未实现仪表板或已禁用的插件，未声明多面板时以插件名作为单面板，
    单个插件元数据钩子失败只记日志。
    """
    errors = []

    def broken_meta():
        """
        模拟插件元数据钩子抛出异常。
        """
        raise RuntimeError("meta broken")

    projection = PluginProjection(
        {
            "NoDashboard": _Plugin(get_command=lambda: []),
            "Disabled": _Plugin(enabled=False, get_dashboard=lambda: ({}, {}, [])),
            "Single": _Plugin(plugin_name="单面板", get_dashboard=lambda: ({}, {}, [])),
            "Broken": _Plugin(get_dashboard=lambda: ({}, {}, []), get_dashboard_meta=broken_meta),
        },
        log=SimpleNamespace(error=errors.append),
    )

    assert projection.dashboard_metadata() == [{"id": "Single", "name": "单面板", "key": ""}]
    assert len(errors) == 1 and "Broken" in errors[0] and "meta broken" in errors[0]


def test_projection_dashboard_dispatches_by_hook_signature():
    """
    仪表板钩子按声明的参数个数接收 key 与 user_agent；零参数旧钩子不传参。
    """
    calls = []

    def keyed(key, user_agent):
        """
        记录多面板钩子收到的面板键与浏览器标识。
        """
        calls.append((key, user_agent))
        return {"cols": 12}, {"refresh": 10}, [{"component": "VCard"}]

    def legacy():
        """
        模拟不接收参数的旧仪表板钩子。
        """
        calls.append("legacy")
        return None, None, []

    projection = PluginProjection({
        "Keyed": _Plugin(get_render_mode=lambda: ("vue", "dist"), get_dashboard=keyed),
        "Legacy": _Plugin(get_render_mode=lambda: ("vuetify", None), get_dashboard=legacy),
    })

    keyed_dashboard = projection.dashboard("Keyed", "status", user_agent="Mozilla")
    legacy_dashboard = projection.dashboard("Legacy", "")

    assert calls == [("status", "Mozilla"), "legacy"]
    assert (keyed_dashboard.key, keyed_dashboard.render_mode) == ("status", "vue")
    assert (keyed_dashboard.cols, keyed_dashboard.attrs) == ({"cols": 12}, {"refresh": 10})
    assert keyed_dashboard.elements == [{"component": "VCard"}]
    assert (legacy_dashboard.cols, legacy_dashboard.attrs, legacy_dashboard.elements) == ({}, {}, [])
    assert legacy_dashboard.is_instance is False and legacy_dashboard.instance_mode is None


def test_projection_dashboard_reports_missing_plugin_and_hook_failure():
    """
    未加载的插件抛出未找到错误；钩子异常记录日志并转换为仪表板错误。
    """
    errors = []

    def broken(user_agent):
        """
        模拟只接收浏览器标识且执行失败的仪表板钩子。
        """
        raise RuntimeError(f"dashboard broken for {user_agent}")

    projection = PluginProjection(
        {"Broken": _Plugin(get_render_mode=lambda: ("vue", "dist"), get_dashboard=broken)},
        log=SimpleNamespace(error=errors.append),
    )

    with pytest.raises(PluginNotFoundError):
        projection.dashboard("Missing", "")
    with pytest.raises(PluginDashboardError, match="dashboard broken for Safari"):
        projection.dashboard("Broken", "", user_agent="Safari")
    assert len(errors) == 1 and "Broken" in errors[0]
