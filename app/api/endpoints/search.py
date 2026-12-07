"""
提供媒体资源搜索及搜索结果查询接口。
"""

import asyncio
import json
import time
from typing import Any, AsyncGenerator, AsyncIterator, Coroutine, Iterator, List, Optional, cast
from uuid import uuid4

from fastapi import Depends, Request
from fastapi.responses import StreamingResponse

from app.adapters.web.security.access import verify_resource_token, verify_token
from app.api.response import (
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRouter,
)
from app.application.search.state import SearchStateService
from app.chain.search.facade import SearchChain
from app.domain.context import Context
from app.runtime.log import logger
from app.schemas.context import Context as _SchemaContext
from app.schemas.media import resolve_media_identity
from app.schemas.response import Response as _SchemaResponse
from app.schemas.search import SearchLastContextData as _SchemaSearchLastContextData
from app.schemas.token import TokenPayload as _SchemaTokenPayload
from app.schemas.types import MediaSource, MediaType

router = ResponseAPIRouter()

_SSE_APPEND_FLUSH_INTERVAL = 1
_SSE_APPEND_MAX_ITEMS = 48
_SSE_HEARTBEAT_INTERVAL = 15
_SSE_REPLACE_MAX_ITEMS = 48
_SSE_RESPONSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}


def _search_user_id(payload: object) -> Optional[int]:
    """
    仅从已验证的令牌载荷读取身份，缺失身份时不保存或回退全局记录。
    """
    return payload.sub if isinstance(payload, _SchemaTokenPayload) else None


async def _save_user_search_context(
    user_id: Optional[int], *, params: dict[str, Any], results: list[dict[str, Any]],
) -> None:
    """
    普通搜索也发布无诊断的用户快照，防止继续显示旧的页搜索诊断。

    :param user_id: 认证依赖提供的用户主键；缺失时不保存
    :param params: 本次实际搜索参数
    :param results: 本次完整结果
    """
    if user_id is not None:
        await SearchChain().async_save_search_context(user_id, _SchemaSearchLastContextData.model_validate({
            "params": SearchStateService.build_params(**params) or {}, "results": results,
        }))


async def _iter_user_search_events(
    source: AsyncIterator[dict[str, Any]], user_id: Optional[int], *, params: dict[str, Any],
) -> AsyncIterator[dict[str, Any]]:
    """
    旧 SSE 仅在最终完成时发布无诊断快照，错误与取消不覆盖最近记录。

    :param source: 未经传输拆包的原始搜索事件
    :param user_id: 认证依赖提供的用户主键
    :param params: 本次实际搜索参数
    :yields: 保持原有顺序与字段的事件
    """
    try:
        async for event in source:
            if event.get("type") == "done" and event.get("stage") in (None, "done"):
                await _save_user_search_context(user_id, params=params, results=event.get("items") or [])
            yield event
    finally:
        close = getattr(source, "aclose", None)
        if close is not None:
            await close()


def _parse_site_list(sites: Optional[str]) -> Optional[List[int]]:
    """
    解析站点ID列表
    """
    return [int(site) for site in sites.split(",") if site] if sites else None


def _parse_media_type(mtype: Optional[str]) -> Optional[MediaType]:
    """
    解析媒体类型，兼容前端和 Agent 使用的 movie/tv 取值。
    """
    if not mtype:
        return None
    return MediaType.from_agent(mtype) or MediaType(mtype)


def _resolve_media_season(
        explicit_season: Optional[int],
        recognized_season: Optional[int],
) -> Optional[int]:
    """
    合并显式季号与识别结果，显式值优先且季 0 属于有效业务值。
    """
    return explicit_season if explicit_season is not None else recognized_season


async def _resolve_media_search_params(
        media_source: MediaSource,
        media_id: str,
) -> tuple[Optional[dict[str, Any]], str]:
    """
    校验统一媒体身份并构造 SearchChain 精确搜索参数。
    """
    normalized_source, normalized_media_id = resolve_media_identity(
        media_source=media_source,
        media_id=media_id,
    )
    if not normalized_source or not normalized_media_id:
        return None, "媒体ID格式无效"

    params = {
        "media_source": normalized_source,
        "media_id": normalized_media_id,
    }
    return params, ""


def _sse_event(data: dict[str, Any]) -> str:
    """
    转换为SSE事件
    """
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def _serialize_context_results(contexts: list[Context]) -> list[dict[str, Any]]:
    """
    序列化 canonical 搜索上下文，集中保持传输层投影合同。
    """
    return [context.to_dict() for context in contexts]


def _merge_append_event(pending_event: Optional[dict[str, Any]], event: dict[str, Any]) -> dict[str, Any]:
    """
    合并短时间内连续到达的 append 事件，降低前端刷新频率。
    """
    items = list(event.get("items") or [])
    if not pending_event:
        merged_event = dict(event)
        merged_event["items"] = items
        return merged_event

    merged_event = dict(pending_event)
    merged_event.update({key: value for key, value in event.items() if key != "items"})
    merged_event["type"] = "append"
    merged_event["items"] = [*(pending_event.get("items") or []), *items]
    return merged_event


def _iter_replace_event_batches(event: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """
    将超大的最终替换事件拆成有序批次，避免单个 SSE 消息承载全部完整对象。
    """
    items = event.get("items")
    if (
        event.get("type") != "replace"
        or not isinstance(items, list)
        or len(items) <= _SSE_REPLACE_MAX_ITEMS
    ):
        yield event
        return

    batch_count = (len(items) + _SSE_REPLACE_MAX_ITEMS - 1) // _SSE_REPLACE_MAX_ITEMS
    for batch_index in range(batch_count):
        start = batch_index * _SSE_REPLACE_MAX_ITEMS
        batch_event = dict(event)
        batch_event.update(
            {
                "type": "replace" if batch_index == 0 else "append",
                "items": items[start:start + _SSE_REPLACE_MAX_ITEMS],
                "replace_batch": True,
                "batch_index": batch_index,
                "batch_count": batch_count,
            }
        )
        yield batch_event


async def _iter_batched_search_events(
    event_source: AsyncIterator[dict[str, Any]],
) -> AsyncGenerator[dict[str, Any], None]:
    """
    对搜索流事件做轻量批处理，并在上游长时间静默时发送心跳。
    """
    iterator = event_source.__aiter__()
    pending_append_event: Optional[dict[str, Any]] = None
    next_event_task: Optional[asyncio.Future[dict[str, Any]]] = None

    try:
        while True:
            if next_event_task is None:
                next_event_task = asyncio.create_task(
                    cast(Coroutine[Any, Any, dict[str, Any]], anext(iterator))
                )

            timeout = (
                _SSE_APPEND_FLUSH_INTERVAL
                if pending_append_event
                else _SSE_HEARTBEAT_INTERVAL
            )
            done, _ = await asyncio.wait({next_event_task}, timeout=timeout)

            if not done:
                if pending_append_event:
                    yield pending_append_event
                    pending_append_event = None
                else:
                    yield {"type": "heartbeat"}
                continue

            try:
                event = next_event_task.result()
            except StopAsyncIteration:
                next_event_task = None
                break
            finally:
                if next_event_task and next_event_task.done():
                    next_event_task = None

            if event.get("type") == "append":
                pending_append_event = _merge_append_event(pending_append_event, event)
                if (
                    len(pending_append_event.get("items") or [])
                    >= _SSE_APPEND_MAX_ITEMS
                ):
                    yield pending_append_event
                    pending_append_event = None
                continue

            if pending_append_event:
                yield pending_append_event
                pending_append_event = None

            for batched_event in _iter_replace_event_batches(event):
                yield batched_event
    finally:
        if next_event_task and not next_event_task.done():
            next_event_task.cancel()
            await asyncio.gather(next_event_task, return_exceptions=True)
        close_iterator = getattr(iterator, "aclose", None)
        if close_iterator is not None:
            await close_iterator()

    if pending_append_event:
        yield pending_append_event


async def _stream_search_events(
        request: Request, event_source: AsyncIterator[dict[str, Any]],
) -> AsyncGenerator[str, None]:
    """
    输出搜索 SSE 事件，并记录连接生命周期与传输规模。
    """
    search_id = uuid4().hex[:12]
    request_path = getattr(getattr(request, "url", None), "path", "unknown")
    started_at = time.monotonic()
    event_count = 0
    transmitted_bytes = 0
    last_event_type = "none"
    last_stage = "none"
    termination_reason = "source_exhausted"
    batched_events = _iter_batched_search_events(event_source)
    logger.info(f"渐进式搜索流已建立，搜索ID：{search_id}，路径：{request_path}")
    try:
        has_sent_final_replace = False
        async for event in batched_events:
            last_event_type = event.get("type") or "unknown"
            last_stage = event.get("stage") or last_stage
            if await request.is_disconnected():
                termination_reason = "client_disconnected"
                logger.warning(
                    f"渐进式搜索客户端已断开，搜索ID：{search_id}，路径：{request_path}，"
                    f"事件：{last_event_type}，阶段：{last_stage}"
                )
                break
            # 精确搜索会先发送 replace，再发送 done。done 再带整包 items 只会重复占用带宽和前端内存。
            if event.get("type") == "replace" and event.get("items"):
                has_sent_final_replace = True
            elif (
                event.get("type") == "done"
                and has_sent_final_replace
                and event.get("stage") == "done"
                and event.get("items")
            ):
                event = {key: value for key, value in event.items() if key != "items"}
            payload = _sse_event(event)
            event_count += 1
            transmitted_bytes += len(payload.encode("utf-8"))
            if event.get("type") == "done":
                termination_reason = "completed"
            yield payload
    except asyncio.CancelledError:
        termination_reason = "cancelled"
        logger.warning(
            f"渐进式搜索流已取消，搜索ID：{search_id}，路径：{request_path}，"
            f"事件：{last_event_type}，阶段：{last_stage}"
        )
        raise
    except Exception as err:
        termination_reason = "error"
        logger.error(f"渐进式搜索出错：{err}", exc_info=True)
        payload = _sse_event(
            {
                "type": "error",
                "success": False,
                "message": "搜索失败，请稍后重试",
            },
        )
        event_count += 1
        transmitted_bytes += len(payload.encode("utf-8"))
        yield payload
    finally:
        await batched_events.aclose()
        elapsed = time.monotonic() - started_at
        logger.info(
            f"渐进式搜索流结束，搜索ID：{search_id}，路径：{request_path}，"
            f"状态：{termination_reason}，事件数：{event_count}，"
            f"发送字节：{transmitted_bytes}，耗时：{elapsed:.2f}秒"
        )


@router.get("/last", summary="查询搜索结果", response_model=List[_SchemaContext])
async def search_latest(_: _SchemaTokenPayload = Depends(verify_token), page: CompatiblePageParam = None, count: CompatibleCountParam = None) -> Any:
    """
    查询搜索结果
    """
    torrents = await SearchChain().async_last_search_results() or []
    return _serialize_context_results(torrents)


@router.get(
    "/last/context",
    summary="查询上次搜索上下文",
    response_model=_SchemaResponse[_SchemaSearchLastContextData],
)
async def search_latest_context(_: _SchemaTokenPayload = Depends(verify_token)) -> Any:
    """
    查询当前用户最近完成的搜索上下文，首次搜索前返回空快照。
    """
    user_id = _search_user_id(_)
    context = await SearchChain().async_last_search_context(user_id) if user_id is not None else _SchemaSearchLastContextData()
    return _SchemaResponse(success=True, data=context)


@router.get(
    "/media/{media_id}/stream",
    summary="渐进式精确搜索资源",
    response_model=None,
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "资源搜索 SSE 事件流",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        }
    },
)
async def search_by_id_stream(
    request: Request,
    media_id: str,
    media_source: MediaSource,
    mtype: Optional[str] = None,
    area: Optional[str] = "title",
    season: Optional[str] = None,
    sites: Optional[str] = None,
    manual_paging: bool = False,
    page: int = 0,
    source: Optional[str] = None,
    _: _SchemaTokenPayload = Depends(verify_resource_token),
) -> Any:
    """
    根据媒体来源和原生 ID 渐进式搜索站点资源，返回格式为 SSE。
    """

    media_type = _parse_media_type(mtype)
    media_season = int(season) if season else None
    site_list = _parse_site_list(sites)

    async def event_source() -> AsyncGenerator[dict[str, Any], None]:
        """
        解析媒体身份并输出精确搜索流事件。
        """
        search_params, message = await _resolve_media_search_params(
            media_source=media_source,
            media_id=media_id,
        )
        if not search_params:
            yield {"type": "error", "success": False, "message": message}
            return
        if manual_paging:
            async for event in SearchChain().search_page_events(params={
                "media_source": media_source, "media_id": media_id, "mtype": media_type,
                "area": area, "season": media_season, "sites": site_list,
                "page": page, "source": source,
                "user_id": _search_user_id(_),
            }):
                yield event
            return
        torrents = SearchChain().async_search_by_id_stream(
            **search_params,
            mtype=media_type,
            area=area,
            season=media_season,
            sites=site_list,
            cache_local=True,
        )
        async for event in _iter_user_search_events(torrents, _search_user_id(_), params={
            **search_params, "mtype": media_type, "area": area, "season": media_season, "sites": site_list,
        }):
            yield event

    return StreamingResponse(
        _stream_search_events(request, event_source()),
        media_type="text/event-stream",
        headers=_SSE_RESPONSE_HEADERS,
    )


@router.get(
    "/media/{media_id}",
    summary="精确搜索资源",
    response_model=List[_SchemaContext],
)
async def search_by_id(
    media_id: str,
    media_source: MediaSource,
    mtype: Optional[str] = None,
    area: Optional[str] = "title",
    season: Optional[str] = None,
    sites: Optional[str] = None,
    _: _SchemaTokenPayload = Depends(verify_token),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    根据媒体来源和原生 ID 精确搜索站点资源。
    """
    media_type = _parse_media_type(mtype)
    media_season = int(season) if season else None
    search_params, message = await _resolve_media_search_params(
        media_source=media_source,
        media_id=media_id,
    )
    if not search_params:
        return _SchemaResponse(success=False, message=message)
    torrents = await SearchChain().async_search_by_id(
        **search_params,
        mtype=media_type,
        area=area,
        season=media_season,
        sites=_parse_site_list(sites),
        cache_local=True,
    )
    serialized_results = _serialize_context_results(torrents or [])
    await _save_user_search_context(_search_user_id(_), params={
        **search_params, "mtype": media_type, "area": area, "season": media_season,
        "sites": _parse_site_list(sites),
    }, results=serialized_results)
    if not torrents:
        return _SchemaResponse(success=False, message="未搜索到任何资源")
    return _SchemaResponse(
        success=True, data=serialized_results
    )


@router.get(
    "/title/stream",
    summary="渐进式模糊搜索资源",
    response_model=None,
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "资源搜索 SSE 事件流",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        }
    },
)
async def search_by_title_stream(
    request: Request,
    keyword: Optional[str] = None,
    mtype: Optional[str] = None,
    page: Optional[int] = 0,
    sites: Optional[str] = None,
    manual_paging: bool = False,
    source: Optional[str] = None,
    _: _SchemaTokenPayload = Depends(verify_resource_token),
) -> Any:
    """
    根据名称渐进式模糊搜索站点资源，返回格式为SSE
    """

    if manual_paging and keyword:
        event_source = SearchChain().search_page_events(params={
            "keyword": keyword, "mtype": _parse_media_type(mtype), "sites": _parse_site_list(sites),
            "page": page, "source": source,
            "user_id": _search_user_id(_),
        })
    else:
        event_source = _iter_user_search_events(SearchChain().async_search_by_title_stream(
            title=keyword or "",
            page=page,
            sites=_parse_site_list(sites),
            cache_local=True,
            mtype=_parse_media_type(mtype),
        ), _search_user_id(_), params={
            "keyword": keyword or "", "mtype": _parse_media_type(mtype), "sites": _parse_site_list(sites),
        })
    return StreamingResponse(
        _stream_search_events(request, event_source),
        media_type="text/event-stream",
        headers=_SSE_RESPONSE_HEADERS,
    )


@router.get(
    "/title",
    summary="模糊搜索资源",
    response_model=List[_SchemaContext],
)
async def search_by_title(
    keyword: Optional[str] = None,
    mtype: Optional[str] = None,
    page: Optional[int] = 0,
    sites: Optional[str] = None,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    根据名称模糊搜索站点资源，支持分页，关键词为空是返回首页资源
    """
    torrents = await SearchChain().async_search_by_title(
        title=keyword or "",
        page=page,
        sites=_parse_site_list(sites),
        cache_local=True,
        mtype=_parse_media_type(mtype),
    )
    serialized_results = _serialize_context_results(torrents or [])
    await _save_user_search_context(_search_user_id(_), params={
        "keyword": keyword or "", "mtype": _parse_media_type(mtype), "sites": _parse_site_list(sites),
    }, results=serialized_results)
    if not torrents:
        return _SchemaResponse(success=False, message="未搜索到任何资源")
    return _SchemaResponse(
        success=True, data=serialized_results
    )
