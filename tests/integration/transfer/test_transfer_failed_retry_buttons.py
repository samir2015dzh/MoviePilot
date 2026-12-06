"""
验证整理失败通知中的重试按钮与动作参数。
"""

from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.application.messaging.interaction import InteractionContext
from app.chain.message import MessageChain
from app.chain.transfer.facade import TransferChain
from app.runtime.loop import main_loop_registry
from app.schemas.types import NotificationChannel


@pytest.fixture
def replace_main_loop() -> Callable[[object], None]:
    """
    临时替换主循环登记，并在用例结束后恢复原值。
    """
    original = main_loop_registry.current
    try:
        yield main_loop_registry.replace_compat
    finally:
        main_loop_registry.replace_compat(original)


def test_remote_transfer_supports_history_only_retry():
    """
    远程整理入口应支持只按历史 ID 重试。
    """
    chain = TransferChain()

    with patch.object(chain, "redo_transfer_history", return_value=(True, "")) as redo:
        with patch.object(chain, "post_message") as post_message:
            chain.remote_transfer(
                "12",
                channel=NotificationChannel.Telegram,
                userid="10001",
                source="telegram-test",
            )

    redo.assert_called_once_with(12)
    post_message.assert_not_called()


def test_message_chain_routes_transfer_callback_to_transfer_chain():
    """
    MessageChain 收到整理失败按钮回调时委托 TransferChain 处理。
    """
    chain = MessageChain()

    with patch("app.chain.message.TransferChain") as transfer_cls:
        transfer_cls.return_value.handle_failed_transfer_callback.return_value = True
        chain._handle_callback(
            callback_data="transfer_retry_12",
            context=InteractionContext(
                channel=NotificationChannel.Telegram,
                source="telegram-test",
                user_id="10001",
                username="tester",
            ),
        )

    transfer_cls.return_value.handle_failed_transfer_callback.assert_called_once_with(
        callback_data="transfer_retry_12",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        userid="10001",
        username="tester",
    )


def test_transfer_retry_callback_retries_history():
    """
    重试回调应执行历史重整并发送开始、完成消息。
    """
    chain = TransferChain()

    with patch.object(chain, "redo_transfer_history", return_value=(True, "")) as redo:
        with patch.object(chain, "post_message") as post_message:
            handled = chain.handle_failed_transfer_callback(
                callback_data="transfer_retry_12",
                channel=NotificationChannel.Telegram,
                source="telegram-test",
                userid="10001",
                username="tester",
            )

    assert handled
    redo.assert_called_once_with(12)
    assert post_message.call_count == 2
    assert post_message.call_args_list[0].args[0].title == "开始重新整理记录 #12 ..."
    assert post_message.call_args_list[1].args[0].title == "整理记录 #12 已重新整理"


def _queue_chain(monkeypatch, *, enabled: bool = True, queued_status: str | None = None) -> TransferChain:
    """
    构造带 AI 队列开关与队列仓储替身的整理链。
    """
    chain = TransferChain()
    monkeypatch.setattr(chain, "runtime_config", replace(chain.runtime_config, transfer_ai_queue_enable=enabled))
    repository = Mock()
    repository.get_by_history.return_value = (
        SimpleNamespace(status=queued_status) if queued_status else None
    )
    chain.transfer_ai_queue_repository = repository
    return chain


def test_build_failed_transfer_buttons_offers_ai_queue_when_enabled(monkeypatch):
    """
    开启 AI 队列时第三个按钮为「加入 AI 队列」，关闭且未入队时只保留两个按钮。
    """
    enabled = _queue_chain(monkeypatch).build_failed_transfer_buttons(12)
    disabled = _queue_chain(monkeypatch, enabled=False).build_failed_transfer_buttons(12)

    assert enabled[0][2] == {"text": "加入 AI 队列", "callback_data": "transfer_ai_queue_12"}
    assert [button["callback_data"] for button in disabled[0]] == ["transfer_retry_12", "transfer_regenerate_12"]


@pytest.mark.parametrize("status", ["pending", "claimed"])
def test_build_failed_transfer_buttons_marks_already_queued_history(monkeypatch, status):
    """
    已在 AI 队列中的失败历史，按钮提示「已进入 AI 队列」，即便开关已关闭。
    """
    chain = _queue_chain(monkeypatch, enabled=False, queued_status=status)

    assert chain.build_failed_transfer_buttons(12)[0][2]["text"] == "已进入 AI 队列"


@pytest.mark.parametrize("callback", ["transfer_ai_queue_12", "transfer_ai_retry_12"])
def test_ai_queue_callback_enqueues_history_manually(monkeypatch, callback):
    """
    「加入 AI 队列」与旧「智能助手接管」按钮都以手动来源入队，并把结果回复给操作者。
    """
    chain = _queue_chain(monkeypatch)
    service = Mock()
    service.enqueue.return_value = SimpleNamespace(queued=True, message="整理记录 #12 已进入 AI 队列")
    monkeypatch.setattr(chain, "_transfer_ai_queue_service", lambda: service)

    with patch.object(chain, "post_message") as post_message, patch.object(chain, "redo_transfer_history") as redo:
        handled = chain.handle_failed_transfer_callback(
            callback_data=callback,
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
        )

    assert handled
    redo.assert_not_called()
    service.enqueue.assert_called_once_with(12, origin="manual")
    message = post_message.call_args.args[0]
    assert message.title == "已进入 AI 队列"
    assert message.text == "整理记录 #12 已进入 AI 队列"
    assert message.userid == "10001"


def test_ai_queue_callback_reports_rejection(monkeypatch):
    """
    入队被拒绝时回复「未能加入 AI 队列」与原因。
    """
    chain = _queue_chain(monkeypatch)
    service = Mock()
    service.enqueue.return_value = SimpleNamespace(queued=False, message="整理记录 #12 已成功，无需处理")
    monkeypatch.setattr(chain, "_transfer_ai_queue_service", lambda: service)

    with patch.object(chain, "post_message") as post_message:
        chain.handle_failed_transfer_callback(
            callback_data="transfer_ai_queue_12",
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
        )

    assert post_message.call_args.args[0].title == "未能加入 AI 队列"
    assert "无需处理" in post_message.call_args.args[0].text
