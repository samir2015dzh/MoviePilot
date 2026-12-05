"""
阶段 4 重点 Chain 的纵向切片数量守卫。

自用版删除音乐功能后，MediaChain 唯一的应用服务切片（音乐目录服务）随之删除，不再列入；
SubscribeChain 的音乐订阅查询切片删除后只剩两个，单独按两个守住，避免为凑数新增委托。
"""

import inspect

import pytest

from app.chain.download.facade import DownloadChain
from app.chain.message import MessageChain
from app.chain.search.facade import SearchChain
from app.chain.subscribe.facade import SubscribeChain
from app.chain.transfer.facade import TransferChain


@pytest.mark.parametrize(
    ("chain_type", "method_tokens"),
    [
        (
            SubscribeChain,
            {
                "exists": "_subscription_query",
                "get_subscribe_by_source": "_subscription_query",
            },
        ),
        (
            SearchChain,
            {
                "save_last_search_params": "_search_state",
                "last_search_params": "SearchCacheOwner",
                "last_search_results": "SearchCacheOwner",
            },
        ),
        (
            TransferChain,
            {
                "put_to_queue": "_transfer_queue_service",
                "remove_from_queue": "_transfer_queue_service",
                "get_queue_tasks": "_transfer_queue_service",
            },
        ),
        (
            DownloadChain,
            {
                "downloading": "_download_task_service",
                "set_downloading": "_download_task_service",
                "remove_downloading": "_download_task_service",
            },
        ),
        (
            MessageChain,
            {
                "remote_clear_session": "_message_session_service",
                "remote_stop_agent": "_message_session_service",
                "remote_session_status": "_message_session_service",
            },
        ),
    ],
)
def test_key_chain_keeps_three_application_service_slices(
    chain_type: type,
    method_tokens: dict[str, str],
) -> None:
    """
    每个重点 Chain 至少三个公开方法必须继续委托窄应用服务；SubscribeChain 见模块说明，至少两个。
    """
    # 音乐订阅查询切片删除后，SubscribeChain 只剩两个真实切片。
    assert len(method_tokens) >= (2 if chain_type is SubscribeChain else 3)
    missing = []
    for method_name, service_token in method_tokens.items():
        method = getattr(chain_type, method_name)
        if service_token not in inspect.getsource(method):
            missing.append(f"{chain_type.__name__}.{method_name}->{service_token}")
    assert missing == []
