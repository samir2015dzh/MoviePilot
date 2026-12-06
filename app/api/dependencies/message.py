"""
消息历史查询依赖。
"""

from typing import cast

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.context import get_async_session, get_host_runtime
from app.application.messaging.message import (
    AsyncMessageQueryRepository,
    MessageQueryService,
)
from app.startup.composition.context import HostRuntime


def get_message_query_service(
    db: AsyncSession = Depends(get_async_session),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> MessageQueryService:
    """
    组装消息历史异步查询服务。

    :param db: 当前请求的异步数据库会话
    :param runtime: 当前 lifespan 的宿主运行时
    :return: 绑定当前会话的消息查询服务
    """
    return MessageQueryService(
        repository=cast(AsyncMessageQueryRepository, runtime.messaging.repository(db)),
    )
