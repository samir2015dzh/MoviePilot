"""
验证消息渠道基类的命令注册事件过滤、取消清理、管理员判断与实例停止聚合。
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.modules.telegram.module import TelegramModule
from app.schemas.event import CommandRegisterEventData

_COMMANDS = {
    "/sites": {"description": "管理站点"},
    "/version": {"description": "当前版本"},
}


def _client():
    """
    构造只记录命令注册与清理调用的渠道客户端。
    """
    return SimpleNamespace(register_commands=Mock(), delete_commands=Mock())


def _register(module, client, event, configs=None):
    """
    以单个 Telegram 实例运行命令注册，并让 CommandRegister 事件返回指定结果。
    """
    configs = configs or {"tg-main": SimpleNamespace(name="tg-main", config={})}
    with (
        patch.object(module, "get_configs", return_value=configs),
        patch.object(module, "get_instance", side_effect=lambda name: client if name == "tg-main" else None),
        patch("app.modules._base.notification.eventmanager.send_event", return_value=event) as send_event,
    ):
        module.register_commands(_COMMANDS)
    return send_event


def _event(commands=None, cancel=False):
    """
    构造插件处理 CommandRegister 事件后的返回值。
    """
    return SimpleNamespace(
        event_data=CommandRegisterEventData(
            commands=commands or {}, origin="Plugin", service="tg-main", cancel=cancel
        )
    )


def test_register_commands_applies_event_subset_of_host_commands():
    """
    事件调整后的命令只保留宿主原有命令，并按实例名称和模块名发出事件。
    """
    module = TelegramModule()
    client = _client()

    send_event = _register(
        module,
        client,
        _event({"/sites": {"description": "管理站点"}, "/unknown": {"description": "无效"}}),
    )

    client.register_commands.assert_called_once_with({"/sites": {"description": "管理站点"}})
    client.delete_commands.assert_not_called()
    event_data = send_event.call_args.args[1]
    assert (event_data.origin, event_data.service) == ("Telegram", "tg-main")
    assert event_data.commands == _COMMANDS
    assert event_data.commands is not _COMMANDS


def test_register_commands_applies_host_commands_when_event_does_not_change_them():
    """
    没有插件响应事件或事件未改动命令时，按宿主原有命令完整注册且不清理菜单。
    """
    module = TelegramModule()
    client = _client()

    _register(module, client, None)
    _register(module, client, _event(dict(_COMMANDS)))

    assert [call.args for call in client.register_commands.call_args_list] == [(_COMMANDS,), (_COMMANDS,)]
    client.delete_commands.assert_not_called()


def test_register_commands_accepts_plain_dict_event_data():
    """
    插件以普通字典返回事件数据时按事件模型校验后再筛选。
    """
    module = TelegramModule()
    client = _client()
    event = SimpleNamespace(
        event_data={"commands": {"/version": {"description": "当前版本"}}, "origin": "Plugin", "service": "tg-main"}
    )

    _register(module, client, event)

    client.register_commands.assert_called_once_with({"/version": {"description": "当前版本"}})


@pytest.mark.parametrize(
    "event",
    [
        _event({"/sites": {"description": "管理站点"}}, cancel=True),
        _event({"/unknown": {"description": "无效"}}),
    ],
    ids=["canceled", "no-host-command-left"],
)
def test_register_commands_clears_menu_when_canceled_or_nothing_remains(event):
    """
    事件取消或筛选后没有宿主命令时清理该实例的旧菜单，不再注册。
    """
    module = TelegramModule()
    client = _client()

    _register(module, client, event)

    client.delete_commands.assert_called_once_with()
    client.register_commands.assert_not_called()


def test_register_commands_clears_menu_when_event_empties_commands():
    """
    事件把命令清空时清理旧菜单，且不会注册空命令集合。
    """
    module = TelegramModule()
    client = _client()

    _register(module, client, _event({}))

    assert client.delete_commands.call_count == 2
    client.register_commands.assert_not_called()


def test_register_commands_skips_configs_without_running_instance():
    """
    配置存在但实例未启动时跳过该配置，不发出注册事件。
    """
    module = TelegramModule()
    client = _client()

    send_event = _register(
        module, client, _event({"/sites": {}}), configs={"tg-off": SimpleNamespace(name="tg-off", config={})}
    )

    send_event.assert_not_called()
    client.register_commands.assert_not_called()


def test_admin_command_check_defers_to_channel_authorization():
    """
    启用渠道授权后由统一消息入口检查管理员，渠道模块不按管理员配置拒绝。
    """
    module = TelegramModule()
    config = {"TELEGRAM_ADMINS": "1"}

    with patch("app.application.security.authorization.get_channel_authorization", return_value=object()):
        assert module._should_reject_admin_command(config, "2") is False
    with patch("app.application.security.authorization.get_channel_authorization", return_value=None):
        assert module._should_reject_admin_command(config, "2") is True
        assert module._should_reject_admin_command(config, "1") is False
        assert module._should_reject_admin_command({}, "2") is False


def test_stop_service_instances_aggregates_client_results():
    """
    停止实例时跳过没有 stop 的客户端，任一实例返回 False 或抛错都视为未收敛。
    """
    module = TelegramModule()
    clients = {
        "plain": SimpleNamespace(),
        "ok": SimpleNamespace(stop=Mock(return_value=None)),
    }
    with patch.object(module, "get_instances", return_value=clients):
        assert module._stop_service_instances() is True

    clients["refused"] = SimpleNamespace(stop=Mock(return_value=False))
    with patch.object(module, "get_instances", return_value=clients):
        assert module._stop_service_instances() is False

    failing = {"broken": SimpleNamespace(stop=Mock(side_effect=RuntimeError("boom")))}
    with patch.object(module, "get_instances", return_value=failing):
        assert module._stop_service_instances() is False
