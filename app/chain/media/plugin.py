"""
插件识别顺序选择、链式事件解析与辅助识别编排。
"""

from dataclasses import dataclass
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Awaitable,
    Callable,
    Generator,
    Mapping,
    Optional,
    Protocol,
    cast,
)

from app.application.configuration import get_chain_runtime_config_snapshot
from app.chain.media.contract import _MediaOwnerBase
from app.domain.context import (
    MediaInfo,
)
from app.domain.meta.metabase import MetaBase
from app.runtime.log import logger
from app.schemas.types import (
    ChainEventType,
    MediaSource,
    MediaType,
)

RecognitionCallback = Callable[[], Optional[MediaInfo]]
AsyncRecognitionCallback = Callable[[], Awaitable[Optional[MediaInfo]]]


class _RecognitionSource(Enum):
    """
    标识一次识别选择流程当前需要调用的真实 I/O 来源。
    """

    # 调用项目内置媒体识别来源。
    NATIVE = "native"
    # 调用插件链式辅助识别事件。
    PLUGIN = "plugin"


@dataclass(frozen=True, slots=True)
class _RecognitionSelection:
    """
    统一同步与异步识别入口的来源顺序、回退和结果采信决策。

    :param plugin_first: 是否先尝试插件辅助识别再回退内置来源
    :param plugin_available: 当前媒体辅助识别事件是否存在处理器
    """

    plugin_first: bool
    plugin_available: bool

    def flow(
        self,
    ) -> Generator[_RecognitionSource, Optional[MediaInfo], Optional[MediaInfo]]:
        """
        按统一顺序产出识别来源，并通过 send 接收对应入口的识别结果。

        :yields: 下一步应调用的内置来源或插件来源
        :return: 按结果有效性和回退顺序选出的结果，均未命中时为 None
        """
        if self.plugin_first and self.plugin_available:
            helped = yield _RecognitionSource.PLUGIN
            if helped:
                return helped
            native = yield _RecognitionSource.NATIVE
            return native or helped

        native = yield _RecognitionSource.NATIVE
        if native or not self.plugin_available:
            return native
        helped = yield _RecognitionSource.PLUGIN
        return helped or native


@dataclass(frozen=True, slots=True)
class _VideoHelpElements:
    """
    保存影视辅助识别事件解析出的规范化标题要素。

    :param title: 插件辅助识别后确认的媒体标题
    :param year: 插件提供的发行年份，未知时为 None
    :param season: 插件提供的季号，未指定时为 None
    :param episode: 插件提供的集号，未指定时为 None
    """

    title: str
    year: Optional[str]
    season: Optional[int]
    episode: Optional[int]


class _EventResult(Protocol):
    """
    声明插件链式事件返回值所需的最小读取合同。
    """

    @property
    def event_data(self) -> Mapping[str, object]:
        """
        返回插件写入的链式事件数据。

        :return: 插件处理后的链式事件数据，包含修正的媒体识别要素
        """
        ...


class _EventManagerPort(Protocol):
    """
    声明插件辅助识别需要的事件管理器能力。
    """

    def check(self, event_type: ChainEventType) -> bool:
        """
        返回指定链式事件是否存在可用处理器。

        :param event_type: 待检查的辅助识别事件类型
        :return: 至少存在一个已注册处理器时为 True
        """
        ...

    def send_event(
        self,
        event_type: ChainEventType,
        data: Mapping[str, object],
    ) -> Optional[_EventResult]:
        """
        同步发送链式事件并返回插件处理结果。

        :param event_type: 本次需要调用的辅助识别事件类型
        :param data: 交给插件读取和修正的媒体识别上下文
        :return: 携带插件处理数据的链式事件结果，无有效结果时为 None
        """
        ...

    async def async_send_event(
        self,
        event_type: ChainEventType,
        data: Mapping[str, object],
    ) -> Optional[_EventResult]:
        """
        异步发送链式事件并返回插件处理结果。

        :param event_type: 本次需要调用的辅助识别事件类型
        :param data: 交给插件读取和修正的媒体识别上下文
        :return: 携带插件处理数据的链式事件结果，无有效结果时为 None
        """
        ...


if TYPE_CHECKING:

    class _MediaPluginOwnerBase:
        """
        声明插件辅助识别依赖的其他媒体组件能力。
        """

        eventmanager: _EventManagerPort

        def recognize_media(
            self,
            *,
            meta: Optional[MetaBase] = None,
            media_source: Optional[MediaSource] = None,
            share_meta: Optional[MetaBase] = None,
            episode_group: Optional[str] = None,
        ) -> Optional[MediaInfo]:
            """
            按修正后的元数据同步重新识别媒体。
            """
            ...

        async def async_recognize_media(
            self,
            *,
            meta: Optional[MetaBase] = None,
            media_source: Optional[MediaSource] = None,
            share_meta: Optional[MetaBase] = None,
            episode_group: Optional[str] = None,
        ) -> Optional[MediaInfo]:
            """
            按修正后的元数据异步重新识别媒体。
            """
            ...

else:
    _MediaPluginOwnerBase = _MediaOwnerBase


class MediaPluginOwner(_MediaPluginOwnerBase):
    """
    插件识别顺序选择、链式事件解析与辅助识别编排。
    """

    def _recognition_selection(
        self,
    ) -> _RecognitionSelection:
        """
        冻结本次识别的插件可用性与优先级。
        """
        return _RecognitionSelection(
            plugin_first=get_chain_runtime_config_snapshot().recognize_plugin_first,
            plugin_available=self.eventmanager.check(ChainEventType.NameRecognize),
        )

    @staticmethod
    def _log_recognition_action(
        action: _RecognitionSource,
        *,
        plugin_first: bool,
        log_name: str,
        log_context: str,
    ) -> None:
        """
        在状态机请求真实 I/O 前记录统一的来源切换原因。
        """
        if action is _RecognitionSource.PLUGIN:
            if plugin_first:
                logger.info(
                    f"插件识别优先模式已开启。请求辅助识别，标题：{log_name} ..."
                )
            else:
                logger.info(
                    f"原生识别未识别到 {log_context} 的媒体信息，尝试使用辅助识别 ..."
                )
            return
        if plugin_first:
            logger.info(
                f"辅助识别未识别到 {log_context} 的媒体信息，尝试使用原生识别 ..."
            )
        else:
            logger.info(f"开始识别标题：{log_name} ...")

    def _run_recognition_selection(
        self,
        selection: _RecognitionSelection,
        *,
        log_name: str,
        log_context: str,
        native_fn: RecognitionCallback,
        plugin_fn: RecognitionCallback,
    ) -> Optional[MediaInfo]:
        """
        同步驱动共享选择状态机，并只在动作边界调用同步实现。
        """
        flow = selection.flow()
        try:
            action = next(flow)
            while True:
                MediaPluginOwner._log_recognition_action(
                    action,
                    plugin_first=selection.plugin_first,
                    log_name=log_name,
                    log_context=log_context,
                )
                result = (
                    plugin_fn()
                    if action is _RecognitionSource.PLUGIN
                    else native_fn()
                )
                action = flow.send(result)
        except StopIteration as completed:
            return cast(Optional[MediaInfo], completed.value)

    async def _async_run_recognition_selection(
        self,
        selection: _RecognitionSelection,
        *,
        log_name: str,
        log_context: str,
        native_fn: AsyncRecognitionCallback,
        plugin_fn: AsyncRecognitionCallback,
    ) -> Optional[MediaInfo]:
        """
        异步驱动共享选择状态机，并只在动作边界等待异步实现。
        """
        flow = selection.flow()
        try:
            action = next(flow)
            while True:
                MediaPluginOwner._log_recognition_action(
                    action,
                    plugin_first=selection.plugin_first,
                    log_name=log_name,
                    log_context=log_context,
                )
                result = (
                    await plugin_fn()
                    if action is _RecognitionSource.PLUGIN
                    else await native_fn()
                )
                action = flow.send(result)
        except StopIteration as completed:
            return cast(Optional[MediaInfo], completed.value)

    def select_recognize_source(
        self,
        log_name: str,
        log_context: str,
        native_fn: RecognitionCallback,
        plugin_fn: RecognitionCallback,
    ) -> Optional[MediaInfo]:
        """
        选择识别模式，插件优先或原生优先

        :param log_name: 用于日志“标题：...”处的名称（如 file_path.name 或 title）
        :param log_context: 用于日志“未识别到...的媒体信息”处的上下文（如 path 或 title）
        :param native_fn: 原生识别函数
        :param plugin_fn: 插件识别函数
        """
        selection = MediaPluginOwner._recognition_selection(self)
        return MediaPluginOwner._run_recognition_selection(
            self,
            selection,
            log_name=log_name,
            log_context=log_context,
            native_fn=native_fn,
            plugin_fn=plugin_fn,
        )

    @staticmethod
    def _parse_recognize_event_number(value: object) -> Optional[int]:
        """
        解析辅助识别返回的季集号，兼容整数和数字字符串并保留数值 0。
        """
        if value is None:
            return None
        text = str(value).strip()
        return int(text) if text.isdigit() else None

    @staticmethod
    def _video_help_elements(
        event_data: Mapping[str, object],
    ) -> Optional[_VideoHelpElements]:
        """
        规范化影视辅助识别结果，标题为空或未知时拒绝该结果。
        """
        recognized_title: Optional[str] = None
        recognized_year: Optional[str] = None
        if event_data.get("name"):
            recognized_title = (
                str(event_data["name"]).split("/")[0].strip().replace(".", " ")
            )
        if not recognized_title or recognized_title == "Unknown":
            return None
        if event_data.get("year"):
            recognized_year = str(event_data["year"]).split("/")[0].strip()
        if not str(recognized_year).isdigit():
            recognized_year = None
        return _VideoHelpElements(
            title=recognized_title,
            year=recognized_year,
            season=MediaPluginOwner._parse_recognize_event_number(
                event_data.get("season")
            ),
            episode=MediaPluginOwner._parse_recognize_event_number(
                event_data.get("episode")
            ),
        )

    @staticmethod
    def _prepare_video_help_meta(
        org_meta: MetaBase,
        event_data: Mapping[str, object],
    ) -> Optional[MetaBase]:
        """
        统一校验影视辅助要素并把有效变化应用到本次元数据。
        """
        elements = MediaPluginOwner._video_help_elements(event_data)
        if elements is None:
            return None
        if elements.title == org_meta.name and elements.year == org_meta.year:
            logger.info("辅助识别与原始识别结果一致，无需重新识别媒体信息")
            return None
        logger.info("辅助识别结果与原始识别结果不一致，重新匹配媒体信息 ...")
        org_meta.name = elements.title
        org_meta.year = elements.year
        org_meta.begin_season = elements.season
        org_meta.begin_episode = elements.episode
        if org_meta.begin_season is not None or org_meta.begin_episode is not None:
            org_meta.type = MediaType.TV
        return org_meta

    def recognize_help(
        self,
        title: str,
        org_meta: MetaBase,
        share_meta: Optional[MetaBase] = None,
        media_source: Optional[MediaSource] = None,
        episode_group: Optional[str] = None,
    ) -> Optional[MediaInfo]:
        """
        请求辅助识别，返回媒体信息

        :param title: 标题
        :param org_meta: 原始元数据
        :param share_meta: 共享识别查询/上报使用的原始元数据
        :param media_source: 请求级识别数据源
        :param episode_group: 剧集组
        """
        result = self.eventmanager.send_event(
            ChainEventType.NameRecognize,
            {
                "title": title,
            },
        )
        if not result:
            return None
        event_data = result.event_data or {}
        logger.info(f"获取到辅助识别结果：{event_data}")
        rematch_meta = MediaPluginOwner._prepare_video_help_meta(org_meta, event_data)
        if rematch_meta is None:
            return None
        return self.recognize_media(
            meta=rematch_meta,
            media_source=media_source,
            share_meta=share_meta,
            episode_group=episode_group,
        )

    async def async_select_recognize_source(
        self,
        log_name: str,
        log_context: str,
        native_fn: AsyncRecognitionCallback,
        plugin_fn: AsyncRecognitionCallback,
    ) -> Optional[MediaInfo]:
        """
        选择识别模式，插件优先或原生优先（异步版本）

        :param log_name: 用于日志“标题：...”处的名称（如 file_path.name 或 title）
        :param log_context: 用于日志“未识别到...的媒体信息”处的上下文（如 path 或 title）
        :param native_fn: 原生识别函数
        :param plugin_fn: 插件识别函数
        """
        selection = MediaPluginOwner._recognition_selection(self)
        return await MediaPluginOwner._async_run_recognition_selection(
            self,
            selection,
            log_name=log_name,
            log_context=log_context,
            native_fn=native_fn,
            plugin_fn=plugin_fn,
        )

    async def async_recognize_help(
        self,
        title: str,
        org_meta: MetaBase,
        share_meta: Optional[MetaBase] = None,
        media_source: Optional[MediaSource] = None,
        episode_group: Optional[str] = None,
    ) -> Optional[MediaInfo]:
        """
        请求辅助识别，返回媒体信息（异步版本）

        :param title: 标题
        :param org_meta: 原始元数据
        :param share_meta: 共享识别查询/上报使用的原始元数据
        :param media_source: 请求级识别数据源
        :param episode_group: 剧集组
        """
        result = await self.eventmanager.async_send_event(
            ChainEventType.NameRecognize,
            {
                "title": title,
            },
        )
        if not result:
            return None
        event_data = result.event_data or {}
        logger.info(f"获取到辅助识别结果：{event_data}")
        rematch_meta = MediaPluginOwner._prepare_video_help_meta(org_meta, event_data)
        if rematch_meta is None:
            return None
        return await self.async_recognize_media(
            meta=rematch_meta,
            media_source=media_source,
            share_meta=share_meta,
            episode_group=episode_group,
        )
