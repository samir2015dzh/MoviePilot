"""
MCP 工具公共执行边界、权限校验、参数校验及结果格式化。

工具基类只依赖 pydantic，不依赖任何 LLM 编排框架；插件通过
``get_agent_tools()`` 返回的工具类继续继承本模块的 ``MoviePilotTool``。
"""

import asyncio
import json
import threading
from concurrent.futures import Future as ConcurrentFuture
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, copy_context
from functools import partial
from typing import Any, Callable, ClassVar, Mapping, Optional, cast

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError

from app.agent.policy.sanitizer import summarize_error
from app.agent.tools.result import inspect_tool_result
from app.agent.tools.tags import ToolTag
from app.application.agent import AgentDataContext
from app.chain.base import ChainBase
from app.runtime.log import logger
from app.runtime.priority import is_interactive
from app.runtime.settings import get_runtime_setting
from app.schemas.message import Message
from app.schemas.types import MessageType


class ToolChain(ChainBase):
    """
    为工具提供宿主业务链入口。
    """

    pass


# 单个工具结果的兜底上限。各工具仍应优先在自身逻辑中分页或摘要化；
# 这里用于拦截遗漏路径，避免超大结果直接返回给外部客户端。
DEFAULT_TOOL_RESULT_MAX_CHARS = 64 * 1024
# 单次工具调用的默认等待上限（秒）；具体工具可覆写 _get_run_timeout_seconds。
DEFAULT_TOOL_TIMEOUT_SECONDS = 300.0


def serialize_tool_result_for_agent(result: Any) -> str:
    """
    将工具返回值稳定转换为外部客户端可消费的字符串。

    :param result: 工具原始返回值
    :return: 字符串原样返回，数字转为字符串，其余按 JSON 序列化
    """
    if isinstance(result, str):
        return result
    if isinstance(result, (int, float)):
        return str(result)
    try:
        return json.dumps(result, ensure_ascii=False, indent=2, default=str)
    except Exception as e:
        logger.warning(
            f"工具结果转换为JSON失败: {summarize_error(e)}, 使用字符串表示"
        )
        return str(result)


def normalize_tool_failure_for_agent(result: Any, *, tool_name: str) -> str | list[dict[str, Any]]:
    """
    将旧工具返回的裸错误文本统一成可恢复的结构化失败回执。

    :param result: 工具原始返回值
    :param tool_name: 工具名称
    :return: 识别为裸错误文本时返回结构化 JSON，否则原样返回
    """
    if not isinstance(result, str):
        return cast(str | list[dict[str, Any]], result)
    text = result.strip()
    if not text or text.startswith("{") or text.startswith("["):
        return result
    markers = ("错误", "操作失败", "浏览器操作失败", "工具执行异常")
    if not text.startswith(markers):
        return result
    return json.dumps({
        "success": False,
        "execution_outcome": "failed",
        "tool": tool_name,
        "error": text,
        "recovery": "根据错误信息修正输入或改用正确工具后重试；不要重复未确认的写入。",
    }, ensure_ascii=False)


def format_tool_result_for_agent(
    result: Any,
    *,
    tool_name: Optional[str] = None,
    max_chars: Optional[int] = DEFAULT_TOOL_RESULT_MAX_CHARS,
) -> str:
    """
    统一格式化工具结果，并在超长时返回结构化预览。

    具体工具可以通过 ``result_max_chars`` 覆盖上限；传入 None 或 <=0 表示不截断。

    :param result: 工具原始返回值
    :param tool_name: 工具名称，用于截断提示
    :param max_chars: 最终字符串的硬上限
    :return: 不超过上限的结果文本
    """
    formatted_result = serialize_tool_result_for_agent(result)
    if not max_chars or max_chars <= 0 or len(formatted_result) <= max_chars:
        return formatted_result

    outcome = inspect_tool_result(result).value

    def _dump_preview(preview: str) -> str:
        """
        序列化截断结果，并让 returned_chars 与实际预览保持一致。
        """
        payload = {
            "execution_outcome": outcome,
            "tool_result_truncated": True,
            "tool_name": tool_name,
            "total_chars": len(formatted_result),
            "returned_chars": len(preview),
            "content_preview": preview,
            "message": (
                f"工具返回内容超过 {max_chars} 字符，已截断为预览；"
                "请使用更精确的筛选条件、分页参数或专用查询参数继续获取。"
            ),
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    # JSON 会转义换行、引号和反斜杠，预览本身等于上限时，最终返回值仍可能
    # 明显超限。通过二分查找预留包装开销，确保最终字符串是硬上限。
    low = 0
    high = min(len(formatted_result), max_chars)
    best_result = _dump_preview("")
    while low <= high:
        middle = (low + high) // 2
        candidate = _dump_preview(formatted_result[:middle])
        if len(candidate) <= max_chars:
            best_result = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best_result


# 将常见的阻塞调用按能力域拆分到独立线程池，避免外部慢 IO 抢占同一批 worker。
_BLOCKING_BUCKET_LIMITS = {
    "default": 4,
    "config": 2,
    "db": 4,
    "downloader": 4,
    "mediaserver": 4,
    "plugin": 2,
    "rule": 2,
    "site": 4,
    "storage": 4,
    "subscribe": 2,
    "web": 2,
}
_blocking_semaphores = {
    bucket: asyncio.Semaphore(limit)
    for name, limit in _BLOCKING_BUCKET_LIMITS.items()
    for bucket in (name, f"interactive:{name}")
}
_blocking_executors: dict[str, ThreadPoolExecutor] = {}
_blocking_retiring_executors: set[ThreadPoolExecutor] = set()
_blocking_futures: dict[ConcurrentFuture[Any], ThreadPoolExecutor] = {}
_blocking_executor_lock = threading.RLock()
_blocking_executor_accepting = True


def _discard_blocking_future(future: ConcurrentFuture[Any]) -> None:
    """
    在同步调用结束后撤销 Future 登记，并释放不再持有任务的退役执行器记录。
    """
    with _blocking_executor_lock:
        executor = _blocking_futures.pop(future, None)
        if executor is None or executor not in _blocking_retiring_executors:
            return
        if executor not in _blocking_futures.values():
            _blocking_retiring_executors.discard(executor)


def _submit_blocking_call(
    bucket: str,
    bound_call: Callable[[], Any],
) -> ConcurrentFuture[Any]:
    """
    在提交门禁内原子取得 executor、提交调用并登记 Future owner。
    """
    context = copy_context()
    with _blocking_executor_lock:
        if not _blocking_executor_accepting:
            raise RuntimeError("工具阻塞执行器正在关闭，不能再提交新任务")
        executor = _blocking_executors.get(bucket)
        if executor is None:
            limit = _BLOCKING_BUCKET_LIMITS[bucket.removeprefix("interactive:")]
            executor = ThreadPoolExecutor(
                max_workers=limit,
                thread_name_prefix=f"agent-tool-{bucket}",
            )
            _blocking_executors[bucket] = executor
        # 长期 worker 保持空底层上下文，每个任务只在自己的调用快照内运行。
        future = Context().run(partial(executor.submit, context.run, bound_call))
        _blocking_futures[future] = executor
        future.add_done_callback(_discard_blocking_future)
        return future


def _retire_blocking_executors(*, cancel_futures: bool) -> tuple[ThreadPoolExecutor, ...]:
    """
    撤销活动 executor 的提交资格，并保留其运行 Future 对应的 owner。
    """
    with _blocking_executor_lock:
        executors = tuple(_blocking_executors.values())
        _blocking_executors.clear()
        _blocking_retiring_executors.update(executors)
    for executor in executors:
        executor.shutdown(wait=False, cancel_futures=cancel_futures)
    with _blocking_executor_lock:
        owned_executors = set(_blocking_futures.values())
        _blocking_retiring_executors.intersection_update(owned_executors)
    return executors


def begin_blocking_executor_shutdown(*, cancel_futures: bool = True) -> None:
    """
    原子封住新阻塞工具提交，并请求取消尚未开始的同步调用。

    :param cancel_futures: 是否取消尚未开始的同步调用
    """
    global _blocking_executor_accepting
    with _blocking_executor_lock:
        _blocking_executor_accepting = False
    _retire_blocking_executors(cancel_futures=cancel_futures)


def reopen_blocking_executors() -> bool:
    """
    仅在旧 Future 和 executor 全部收敛后重新开放测试生命周期。

    :return: 已重新开放时为 True；仍有未收敛任务时为 False
    """
    global _blocking_executor_accepting
    with _blocking_executor_lock:
        if _blocking_futures or _blocking_retiring_executors:
            return False
        _blocking_executor_accepting = True
        return True


async def close_blocking_executors(
    *,
    timeout_seconds: float,
    cancel_futures: bool = True,
) -> bool:
    """
    有限等待全部阻塞工具 Future，超时保留 Future 与 executor owner。

    :param timeout_seconds: 最长等待秒数
    :param cancel_futures: 是否取消尚未开始的同步调用
    :return: 全部收敛时为 True
    """
    begin_blocking_executor_shutdown(cancel_futures=cancel_futures)
    with _blocking_executor_lock:
        futures = tuple(_blocking_futures)
    wrapped_futures = tuple(asyncio.wrap_future(future) for future in futures)
    if wrapped_futures:
        done, pending = await asyncio.wait(
            wrapped_futures,
            timeout=max(0.0, timeout_seconds),
        )
        if done:
            await asyncio.gather(*done, return_exceptions=True)
        for pending_future in pending:
            pending_future.add_done_callback(
                lambda completed: completed.exception()
                if not completed.cancelled()
                else None
            )

    with _blocking_executor_lock:
        unfinished = tuple(
            future for future in _blocking_futures if not future.done()
        )
        retiring_count = len(_blocking_retiring_executors)
    if unfinished:
        logger.error(
            "工具阻塞调用未在 %.1f 秒内收敛：futures=%d，executors=%d",
            max(0.0, timeout_seconds),
            len(unfinished),
            retiring_count,
        )
        return False
    return True


def shutdown_blocking_executors(
    *,
    wait: bool = True,
    cancel_futures: bool = False,
) -> bool:
    """
    同步清理测试 owner；非等待模式下保留尚未收敛的 executor 句柄。

    :param wait: 是否同步等待 executor 关闭
    :param cancel_futures: 是否取消尚未开始的同步调用
    :return: 全部收敛时为 True
    """
    executors = _retire_blocking_executors(cancel_futures=cancel_futures)
    for executor in executors:
        if wait:
            executor.shutdown(wait=True, cancel_futures=cancel_futures)
    with _blocking_executor_lock:
        return not _blocking_futures and not _blocking_retiring_executors


class ToolExecutionTimeoutError(TimeoutError):
    """
    工具执行超时异常。
    """


class ToolExecutionError(RuntimeError):
    """
    携带宿主已脱敏说明的可恢复工具故障，避免伪装为成功字符串。
    """


class ToolInputError(ValueError):
    """
    工具参数不符合声明的输入模型。
    """


async def run_agent_blocking(
        bucket: str, func: Callable[..., Any], *args: Any, **kwargs: Any
) -> Any:
    """
    在受控线程池中运行阻塞型同步代码。

    调用方被取消时不会提前释放并发名额，避免底层阻塞调用仍在运行时继续接纳
    新任务，把同一类慢 IO 的线程池持续打满。

    :param bucket: 能力域线程池名称，未知名称归入 default
    :param func: 待执行的同步函数
    :return: 同步函数返回值
    """
    bucket_name = bucket if bucket in _BLOCKING_BUCKET_LIMITS else "default"
    if is_interactive():
        bucket_name = f"interactive:{bucket_name}"
    semaphore = _blocking_semaphores[bucket_name]
    bound_call = partial(func, *args, **kwargs)
    loop = asyncio.get_running_loop()

    await semaphore.acquire()
    try:
        future = _submit_blocking_call(bucket_name, bound_call)
    except Exception:
        semaphore.release()
        raise

    def _release_semaphore(_future: ConcurrentFuture[object]) -> None:
        """
        同步工具真实结束后才归还所属执行组的并发额度。
        """
        try:
            _future.exception()
        except Exception:
            pass
        try:
            loop.call_soon_threadsafe(semaphore.release)
        except RuntimeError:
            pass

    future.add_done_callback(_release_semaphore)
    return await asyncio.shield(asyncio.wrap_future(future, loop=loop))


class MoviePilotTool(BaseModel):
    """
    MoviePilot 工具基类（纯 pydantic，供 MCP、CLI 与插件工具共用）。

    子类声明 ``name``、``description``、可选 ``args_schema`` 与 ``require_admin``，
    并实现异步 ``run``。基类不依赖任何 LLM 编排框架。

    :cvar result_max_chars: 结果文本上限，单位为字符；None 或不大于 0 时不截断
    :ivar name: 工具稳定名称
    :ivar description: 工具用途与调用边界说明
    :ivar args_schema: 工具输入参数模型；None 表示无参数
    :ivar tags: 工具能力分类标签
    :ivar return_direct: 历史兼容字段，宿主不再使用
    :ivar _session_id: 当前调用会话标识
    :ivar _user_id: 当前调用用户标识
    :ivar _channel: 消息渠道名称；MCP 入口为 None
    :ivar _source: 渠道内消息来源；MCP 入口为调用来源标识
    :ivar _username: 展示和消息回传使用的用户名；可为 None
    :ivar _require_admin: 从具体工具字段读取的管理员权限要求，缺省为 False
    :ivar _agent_context: 调用入口注入的身份上下文，默认独立空字典
    :ivar _data: 组合根注入的数据能力；未装配时为 None，访问 data 会失败
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    result_max_chars: ClassVar[Optional[int]] = DEFAULT_TOOL_RESULT_MAX_CHARS

    name: str = Field(default="", description="工具稳定名称")
    description: str = Field(default="", description="工具用途与调用边界说明")
    args_schema: Optional[type[BaseModel]] = Field(default=None, description="工具输入参数模型")
    tags: Optional[list[str]] = Field(default=None, description="工具能力分类标签")
    return_direct: bool = Field(default=False, description="历史兼容字段，宿主不再使用")

    _session_id: str = PrivateAttr(default="")
    _user_id: str = PrivateAttr(default="")
    _channel: Optional[str] = PrivateAttr(default=None)
    _source: Optional[str] = PrivateAttr(default=None)
    _username: Optional[str] = PrivateAttr(default=None)
    _require_admin: bool = PrivateAttr(default=False)
    _agent_context: dict[str, object] = PrivateAttr(default_factory=dict)
    _data: Optional[AgentDataContext] = PrivateAttr(default=None)

    def __init__(
        self,
        session_id: str,
        user_id: str,
        data: Optional[AgentDataContext] = None,
        **kwargs: object,
    ) -> None:
        """
        保存会话身份及组合根注入的数据上下文。

        :param session_id: 调用会话标识
        :param user_id: 调用用户标识
        :param data: 组合根注入的数据能力；插件工具通常为 None
        """
        super().__init__(**kwargs)
        self._session_id = session_id
        self._user_id = user_id
        self._data = data
        # require_admin 在各工具子类以 pydantic 字段声明，必须经实例读取；
        # 未声明该字段的工具缺省按非管理员（False）处理。
        self._require_admin = bool(getattr(self, "require_admin", False))
        self.tags = self._build_tool_tags()

    @property
    def data(self) -> AgentDataContext:
        """
        返回工具数据上下文；未装配时稳定失败而非回退全局 locator。

        :return: 组合根注入的数据上下文
        :raises RuntimeError: 数据上下文尚未注入
        """
        if self._data is None:
            raise RuntimeError("工具数据上下文尚未注入")
        return self._data

    @staticmethod
    def _normalize_tag_values(tags: Optional[Any]) -> set[str]:
        """
        规范化工具标签。
        """
        if not tags:
            return set()
        if isinstance(tags, (str, ToolTag)):
            tags = [tags]
        normalized_tags = set()
        for tag in tags:
            if isinstance(tag, ToolTag):
                normalized_tags.add(tag.value)
            elif tag:
                normalized_tags.add(str(tag))
        return normalized_tags

    def _build_tool_tags(self) -> list[str]:
        """
        规范化工具实现中显式声明的标签。
        """
        explicit_tags = self._normalize_tag_values(getattr(self, "tags", None))
        return sorted(explicit_tags | {ToolTag.AgentTool.value})

    def parse_arguments(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """
        按 ``args_schema`` 校验调用参数，只返回调用方实际提供的字段。

        :param arguments: 原始调用参数
        :return: 校验后的参数；未声明输入模型时原样复制
        :raises ToolInputError: 参数不符合输入模型
        """
        schema = self.args_schema
        if not (isinstance(schema, type) and issubclass(schema, BaseModel)):
            return dict(arguments)
        try:
            validated = schema.model_validate(dict(arguments))
        except ValidationError as error:
            details = "; ".join(
                f"{'.'.join(str(part) for part in item.get('loc', ())) or '<root>'}: {item.get('msg')}"
                for item in error.errors(include_input=False)
            )
            raise ToolInputError(f"参数不符合 {self.name} 的输入合同：{details}") from error
        return {key: getattr(validated, key) for key in arguments if key in type(validated).model_fields}

    def get_tool_message(self, **kwargs: object) -> Optional[str]:
        """
        获取工具执行时的友好提示消息。

        子类可根据实际参数生成提示，基类不提供提示。

        :param kwargs: 本次工具调用的参数
        :return: 展示给用户的提示文本；无需提示时为 None
        """
        return None

    def confirmation_reason(self, arguments: Mapping[str, Any]) -> Optional[str]:
        """
        判断本次调用在 MCP 入口是否需要调用方二次确认。

        :param arguments: 已去掉确认令牌字段的调用参数
        :return: 需要确认时返回原因说明；无需确认时为 None
        """
        return None

    async def run(self, *args: Any, **kwargs: Any) -> Any:
        """
        子类实现具体的工具执行逻辑。

        :raises NotImplementedError: 子类未实现
        """
        raise NotImplementedError

    def _get_run_timeout_seconds(self, **kwargs: Any) -> Optional[float]:
        """
        获取本次工具调用的等待上限，默认 300 秒。
        """
        del kwargs
        return DEFAULT_TOOL_TIMEOUT_SECONDS

    async def run_with_timeout(self, **kwargs: object) -> Any:
        """
        限制单个工具调用的最长执行时间。

        :return: 工具返回值
        :raises ToolExecutionTimeoutError: 超过等待上限
        """
        timeout = self._get_run_timeout_seconds(**kwargs)
        if not timeout:
            return await self.run(**kwargs)
        try:
            return await asyncio.wait_for(self.run(**kwargs), timeout=timeout)
        except asyncio.TimeoutError as err:
            raise ToolExecutionTimeoutError(
                f"工具 {self.name} 执行超时（超过 {timeout:g} 秒），已停止等待结果。"
                "若工具包含外部写操作，操作可能仍在继续，请先确认实际状态再重试。"
            ) from err

    @staticmethod
    async def run_blocking(
            bucket: str, func: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        """
        在受控线程池中运行阻塞型同步代码，避免拖住 FastAPI 主事件循环。

        :param bucket: 能力域线程池名称
        :param func: 待执行的同步函数
        :return: 同步函数返回值
        """
        return await run_agent_blocking(bucket, func, *args, **kwargs)

    def set_message_attr(
        self,
        channel: Optional[str],
        source: Optional[str],
        username: Optional[str],
    ) -> None:
        """
        保存可选的消息渠道上下文；MCP 与 CLI 入口没有渠道信息。

        :param channel: 消息渠道名称
        :param source: 调用来源标识
        :param username: 用户显示名
        """
        self._channel = channel
        self._source = source
        self._username = username

    def set_stream_handler(self, stream_handler: Optional[object]) -> None:
        """
        历史兼容入口；宿主不再提供流式输出，调用不产生任何效果。

        :param stream_handler: 已忽略的流式处理器
        """
        del stream_handler

    def set_agent_context(self, agent_context: Optional[dict[str, object]]) -> None:
        """
        设置调用入口注入的身份上下文。

        :param agent_context: 身份上下文；None 时使用空字典
        """
        self._agent_context = {} if agent_context is None else agent_context

    async def is_admin_user(self) -> bool:
        """
        判断当前工具调用者是否拥有管理员级权限。

        :return: 调用入口显式确认管理员身份时返回 True
        """
        return self._agent_context.get("is_admin") is True

    async def _check_permission(self) -> Optional[str]:
        """
        检查管理员工具权限。

        :return: 拒绝原因；允许时为 None
        """
        if not self._require_admin or await self.is_admin_user():
            return None
        return "抱歉，您没有执行此工具的权限。只有系统管理员才能执行该工具。"

    async def send_message(
        self,
        message: Message,
        *,
        strict_delivery: bool = False,
    ) -> None:
        """
        经统一消息链发送通知；没有渠道上下文时广播到已配置的通知渠道。

        :param message: 待发送的通知消息
        :param strict_delivery: 交互渠道发送时是否透传模块投递未确认异常
        """
        if not self._channel or not self._source:
            message = message.model_copy(
                update={
                    "channel": None,
                    "source": None,
                    "userid": None,
                    "username": message.username
                    or self._username
                    or get_runtime_setting('SUPERUSER'),
                    "original_message_id": None,
                    "original_chat_id": None,
                }
            )

        if strict_delivery and self._channel and self._source:
            await ToolChain().async_post_message(message, _strict_delivery=True)
            return

        await ToolChain().async_post_message(message)

    async def send_tool_message(
        self, message: str, title: str = "", image: Optional[str] = None
    ) -> None:
        """
        发送工具消息。

        :param message: 消息正文
        :param title: 消息标题
        :param image: 可选图片地址
        """
        await self.send_message(
            Message.model_validate({
                "channel": self._channel,
                "source": self._source,
                "mtype": MessageType.Other,
                "userid": self._user_id,
                "username": self._username,
                "title": title,
                "text": message,
                "image": image,
                "save_history": False,
            })
        )


__all__ = [
    "DEFAULT_TOOL_RESULT_MAX_CHARS",
    "DEFAULT_TOOL_TIMEOUT_SECONDS",
    "MoviePilotTool",
    "ToolChain",
    "ToolExecutionError",
    "ToolExecutionTimeoutError",
    "ToolInputError",
    "begin_blocking_executor_shutdown",
    "close_blocking_executors",
    "format_tool_result_for_agent",
    "normalize_tool_failure_for_agent",
    "reopen_blocking_executors",
    "run_agent_blocking",
    "serialize_tool_result_for_agent",
    "shutdown_blocking_executors",
]
