"""
构造 MCP 对外工具实例（内置与插件工具），统一注入调用上下文。
"""

import hashlib
from typing import (
    List,
    NotRequired,
    Optional,
    Type,
    TypedDict,
    Unpack,
    cast,
)

from app.agent.tools.impl.api import (
    MoviePilotApiDangerousTool,
    MoviePilotApiReadTool,
    MoviePilotApiWriteTool,
)
from app.agent.tools.impl.knowledge import KnowledgeReadTool, KnowledgeSearchTool
from app.agent.tools.impl.send_message import SendMessageTool
from app.agent.tools.impl.service import (
    DatabaseOperationTool,
    DownloaderOperationTool,
    MediaServerOperationTool,
)
from app.application.agent import AgentDataContext
from app.application.plugin.runtime import get_plugin_manager
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting

from .base import MoviePilotTool
from .catalog import ToolCatalogError, ToolCatalogSnapshot


class _PluginToolInfo(TypedDict):
    """
    插件运行时提供的一条工具登记记录。

    :ivar plugin_id: 插件的稳定标识
    :ivar plugin_name: 插件显示名称
    :ivar tools: 插件登记的工具类
    """

    plugin_id: str
    plugin_name: str
    tools: list[type[MoviePilotTool]]


class _ToolFactoryOptions(TypedDict):
    """
    构造目录时原样交给工具创建入口的可选参数。

    :ivar session_id: 当前会话标识
    :ivar user_id: 当前用户标识
    :ivar source: 可缺省的调用来源
    :ivar username: 可缺省的用户显示名
    :ivar agent_context: 可缺省的身份上下文
    :ivar data: 可缺省的数据上下文
    """

    session_id: str
    user_id: str
    source: NotRequired[Optional[str]]
    username: NotRequired[Optional[str]]
    agent_context: NotRequired[Optional[dict[str, object]]]
    data: NotRequired[Optional[AgentDataContext]]


def _get_plugin_agent_tools() -> list[_PluginToolInfo]:
    """
    读取当前插件工具投影，隔离工具工厂与 Runtime 管理器。
    """
    try:
        return cast(list[_PluginToolInfo], get_plugin_manager().get_plugin_agent_tools())
    except RuntimeError as error:
        # 纯工具目录探针可以在启动组合根之前运行；此时只跳过可选插件工具，
        # 不隐式创建 PluginManager，避免冷导入重新引入 Runtime 定位器。
        if "尚未由启动组合根装配" not in str(error):
            raise
        return []


def database_tool_exposed() -> bool:
    """
    判断是否向 MCP 暴露直接读写数据库的 ``database_operation`` 工具。

    :return: 管理员显式开启 ``MCP_DATABASE_TOOL_ENABLE`` 时为 True
    """
    return get_runtime_setting("MCP_DATABASE_TOOL_ENABLE", False) is True


class MoviePilotToolFactory:
    """
    MoviePilot 工具工厂。
    """

    # 业务 API 网关按读 / 写 / 危险分级为三个工具，客户端可以分别授权。
    BUILTIN_TOOL_CLASSES: tuple[Type[MoviePilotTool], ...] = (
        MoviePilotApiReadTool,
        MoviePilotApiWriteTool,
        MoviePilotApiDangerousTool,
        SendMessageTool,
        DownloaderOperationTool,
        MediaServerOperationTool,
    )
    # 直接读写数据库，默认不暴露；由 MCP_DATABASE_TOOL_ENABLE 显式开启。
    OPTIONAL_TOOL_CLASSES: tuple[Type[MoviePilotTool], ...] = (DatabaseOperationTool,)

    CATALOG_BUILD_MAX_ATTEMPTS = 3

    @classmethod
    def catalog_factory_revision(cls) -> str:
        """
        返回当前内置工具工厂定义的稳定摘要。
        """
        identities = (
            f"{tool_class.__module__}.{tool_class.__qualname__}"
            for tool_class in (*cls.BUILTIN_TOOL_CLASSES, *cls.OPTIONAL_TOOL_CLASSES)
        )
        return hashlib.sha256("\n".join(identities).encode("utf-8")).hexdigest()

    @classmethod
    def _get_builtin_tool_classes(cls, data: Optional[AgentDataContext]) -> list[Type[MoviePilotTool]]:
        """
        返回当前配置下可用的内置工具类清单。
        """
        tool_definitions = list(cls.BUILTIN_TOOL_CLASSES)
        if database_tool_exposed():
            tool_definitions.extend(cls.OPTIONAL_TOOL_CLASSES)
        knowledge_service = getattr(data, "knowledge", None) if data is not None else None
        if knowledge_service is not None and knowledge_service.current_config() is not None:
            tool_definitions.extend((KnowledgeSearchTool, KnowledgeReadTool))
        return tool_definitions

    @classmethod
    def create_tools(
        cls,
        session_id: str,
        user_id: str,
        source: Optional[str] = None,
        username: Optional[str] = None,
        agent_context: Optional[dict[str, object]] = None,
        data: Optional[AgentDataContext] = None,
    ) -> List[MoviePilotTool]:
        """
        创建统一 MoviePilot 工具列表：内置工具在前，插件工具在后。

        :param session_id: 当前会话标识
        :param user_id: 当前用户标识
        :param source: 调用来源
        :param username: 用户显示名
        :param agent_context: 身份上下文
        :param data: 组合根注入的数据上下文
        :return: 已注入上下文的工具实例
        """
        tools: list[MoviePilotTool] = []
        tool_definitions = cls._get_builtin_tool_classes(data)
        for tool_class in tool_definitions:
            tool = tool_class(session_id=session_id, user_id=user_id, data=data)
            tool.set_message_attr(channel=None, source=source, username=username)
            tool.set_agent_context(agent_context=agent_context)
            object.__setattr__(tool, "_agent_tool_source", "builtin")
            tools.append(tool)

        plugin_tools_count = 0
        for plugin_info in _get_plugin_agent_tools():
            plugin_id = plugin_info.get("plugin_id")
            plugin_name = plugin_info.get("plugin_name")
            for tool_class in plugin_info.get("tools", []):
                try:
                    if not isinstance(tool_class, type) or not issubclass(tool_class, MoviePilotTool):
                        logger.warning(
                            f"插件 {plugin_name}({plugin_id}) 提供的工具类 "
                            f"{getattr(tool_class, '__name__', tool_class)} 未继承自 MoviePilotTool，已跳过"
                        )
                        continue
                    tool = tool_class(session_id=session_id, user_id=user_id)
                    tool.set_message_attr(channel=None, source=source, username=username)
                    tool.set_agent_context(agent_context=agent_context)
                    object.__setattr__(tool, "_agent_tool_source", f"plugin:{plugin_id or 'unknown'}")
                    tools.append(tool)
                    plugin_tools_count += 1
                except Exception as e:
                    logger.error(
                        f"加载插件 {plugin_name}({plugin_id}) 的工具 "
                        f"{getattr(tool_class, '__name__', tool_class)} 失败: {str(e)}"
                    )

        logger.debug(
            f"成功创建 {len(tools)} 个 MoviePilot 工具（内置 {len(tool_definitions)} 个，插件 {plugin_tools_count} 个）"
        )
        return tools

    @classmethod
    def create_catalog(cls, **tool_kwargs: Unpack[_ToolFactoryOptions]) -> ToolCatalogSnapshot:
        """
        在插件目录稳定窗口内构造一份完整本地工具快照。

        :return: 名称唯一的工具目录快照
        :raises ToolCatalogError: 插件工具目录持续变化
        """
        try:
            plugin_manager = get_plugin_manager()
        except RuntimeError as error:
            # 没有启动上下文时仍允许构造内置工具目录；插件工具会在正式启动
            # 后由组合根提供的 Runtime 中重新物化。
            if "尚未由启动组合根装配" not in str(error):
                raise
            return ToolCatalogSnapshot.from_tools(
                list(cls.create_tools(**tool_kwargs)),
                plugin_revision=0,
                factory_revision=cls.catalog_factory_revision(),
            ).require_unique()
        for _attempt in range(cls.CATALOG_BUILD_MAX_ATTEMPTS):
            before_revision = plugin_manager.get_plugin_agent_tools_revision()
            tools = cls.create_tools(**tool_kwargs)
            after_revision = plugin_manager.get_plugin_agent_tools_revision()
            if before_revision == after_revision:
                return ToolCatalogSnapshot.from_tools(
                    list(tools),
                    plugin_revision=after_revision,
                    factory_revision=cls.catalog_factory_revision(),
                ).require_unique()
        raise ToolCatalogError("插件工具目录持续变化，无法建立当前快照")
