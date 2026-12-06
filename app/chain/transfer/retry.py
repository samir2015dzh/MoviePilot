"""
整理失败历史的人工重试、通知回调与 AI 队列入队编排。
"""

from pathlib import Path
from typing import List, Optional, Tuple, Union, cast

from app.application.history import (
    TransferHistoryRepository,
    TransferHistorySnapshot,
)
from app.application.history.retry import max_failed_retries
from app.application.transfer.aiqueue import (
    ACTIVE_STATUSES,
    TransferAiQueueRepository,
    TransferAiQueueService,
)
from app.application.transfer.execution import (
    TransferExecutionCommand,
    TransferExecutionRepository,
    TransferExecutionState,
)
from app.application.transfer.feedback import TransferFailureStage, classify_transfer_failure
from app.chain._contracts import TransferMixinHost
from app.chain.media import MediaChain
from app.chain.storage import StorageChain
from app.chain.transfer.contract import _TransferOwnerBase
from app.domain.context import MediaInfo
from app.runtime.log import logger
from app.schemas.file import FileItem
from app.schemas.message import Message
from app.schemas.types import (
    MediaSource,
    MediaType,
    NotificationChannel,
)


def _request_durable_transfer_retry(
        history: TransferHistorySnapshot,
        *,
        requested_by: str,
        repository: TransferExecutionRepository,
) -> Optional[Tuple[bool, str]]:
    """
    将 持久化 历史重试交还持久调度器，旧历史返回 ``None``。
    """
    task_id = getattr(history, "transfer_task_id", None)
    if not task_id:
        return None
    try:
        result = TransferExecutionCommand(repository).request_retry(
            task_id=task_id,
            reason=f"用户请求重试整理历史 #{history.id}",
            requested_by=requested_by,
        )
    except (RuntimeError, ValueError) as error:
        logger.warning(
            "登记 durable 整理重试失败：history_id=%s task_id=%s error=%s",
            history.id,
            task_id,
            error,
        )
        return False, "整理任务暂时无法重试，请稍后重试"
    return result.accepted, result.message


class FailedRetryMixin(_TransferOwnerBase):
    """
    提供失败整理的按钮、回调和兼容重试流程。
    """

    __mixin_host_protocol__ = TransferMixinHost

    transfer_history_repository: TransferHistoryRepository
    transfer_execution_repository: TransferExecutionRepository
    transfer_ai_queue_repository: Optional[TransferAiQueueRepository]

    def _transfer_ai_queue_service(self) -> Optional[TransferAiQueueService]:
        """
        组装 AI 队列用例；仓储未装配（如精简测试上下文）时返回 None。
        """
        repository = getattr(self, "transfer_ai_queue_repository", None)
        if repository is None:
            return None
        from app.application.webhook import webhook_configured

        return TransferAiQueueService(
            repository=repository,
            history_repository=self.transfer_history_repository,
            execution_repository=self.transfer_execution_repository,
            webhook_enabled=webhook_configured,
        )

    def build_failed_transfer_buttons(
            self,
            history_id: Optional[int],
    ) -> Optional[List[List[dict[str, str]]]]:
        """
        构建整理失败通知的操作按钮；已入 AI 队列时第三个按钮提示「已进入 AI 队列」。
        """
        if not history_id:
            return None
        buttons = [
            {"text": "重试", "callback_data": f"transfer_retry_{history_id}"},
            {
                "text": "重新生成计划",
                "callback_data": f"transfer_regenerate_{history_id}",
            },
        ]
        queued = False
        repository = getattr(self, "transfer_ai_queue_repository", None)
        if repository is not None:
            try:
                item = repository.get_by_history(history_id)
                queued = item is not None and item.status in ACTIVE_STATUSES
            except Exception as error:
                logger.debug("读取 AI 队列状态失败：%s", error)
        if queued:
            buttons.append({"text": "已进入 AI 队列", "callback_data": f"transfer_ai_queue_{history_id}"})
        elif self.runtime_config.transfer_ai_queue_enable:
            buttons.append({"text": "加入 AI 队列", "callback_data": f"transfer_ai_queue_{history_id}"})
        return [buttons]

    def redo_transfer_history(self, history_id: int) -> Tuple[bool, str]:
        """
        按历史记录直接重新整理，自动重新识别媒体信息。
        """
        return self._re_transfer(logid=history_id)

    @staticmethod
    def parse_failed_transfer_callback(
            callback_data: str,
    ) -> Optional[tuple[str, int]]:
        """
        解析整理失败通知按钮回调。
        """
        for prefix, action in (
                ("transfer_retry_", "retry"),
                ("transfer_regenerate_", "regenerate"),
                ("transfer_ai_queue_", "ai_queue"),
                # 旧通知中的「智能助手接管」按钮按加入 AI 队列处理。
                ("transfer_ai_retry_", "ai_queue"),
        ):
            if callback_data.startswith(prefix):
                history_id = callback_data.replace(prefix, "", 1)
                if history_id.isdigit():
                    return action, int(history_id)
        return None

    def handle_failed_transfer_callback(
            self,
            *,
            callback_data: str,
            channel: NotificationChannel,
            source: Optional[str],
            userid: Union[str, int],
            username: Optional[str],
    ) -> bool:
        """
        处理整理失败通知中的重试类按钮。
        """
        callback = self.parse_failed_transfer_callback(callback_data)
        if not callback:
            return False

        action, history_id = callback
        if action in {"retry", "regenerate"}:
            self._retry_transfer_history(
                history_id=history_id,
                channel=channel,
                source=source,
                userid=userid,
                username=username,
            )
        else:
            self._enqueue_transfer_history_for_ai(
                history_id=history_id,
                channel=channel,
                source=source,
                userid=userid,
                username=username,
            )
        return True

    def _retry_transfer_history(
            self,
            history_id: int,
            channel: NotificationChannel,
            source: Optional[str],
            userid: Union[str, int],
            username: Optional[str],
    ) -> None:
        """
        立即重新整理一条失败的整理记录。
        """
        from app.runtime.errors import public_error_message

        self.post_message(
            Message(
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                title=f"开始重新整理记录 #{history_id} ...",
                save_history=False,
            )
        )

        state, errmsg = self.redo_transfer_history(history_id)
        if state:
            public_message = public_error_message(errmsg, context="transfer") if errmsg else ""
            self.post_message(
                Message(
                    channel=channel,
                    source=source,
                    userid=userid,
                    username=username,
                    title=public_message or f"整理记录 #{history_id} 已重新整理",
                    link=self.runtime_config.history_url,
                    save_history=False,
                )
            )
            return

        self.post_message(
            Message(
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                title="重新整理失败",
                text=public_error_message(errmsg, context="transfer"),
                link=self.runtime_config.history_url,
                save_history=False,
            )
        )

    def _enqueue_transfer_history_for_ai(
            self,
            history_id: int,
            channel: Optional[NotificationChannel],
            source: Optional[str],
            userid: Optional[Union[str, int]],
            username: Optional[str],
    ) -> None:
        """
        用户在失败通知中手动把历史加入 AI 队列，由外部 Agent 通过 MCP 认领处理。

        :param history_id: 失败整理历史标识
        :param channel: 操作来源渠道
        :param source: 渠道实例标识
        :param userid: 操作用户
        :param username: 接收结果通知的本地用户名
        """
        service = self._transfer_ai_queue_service()
        if service is None:
            title, text = "AI 队列不可用", "整理失败 AI 队列尚未装配，请稍后重试"
        else:
            result = service.enqueue(history_id, origin="manual")
            title = "已进入 AI 队列" if result.queued else "未能加入 AI 队列"
            text = result.message
        self.post_message(
            Message(
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                title=title,
                text=text,
                link=self.runtime_config.history_url,
                save_history=False,
            )
        )

    def _maybe_take_over_failed_transfer(
            self, *, history_id: int, task_id: Optional[str], error: str,
            failure_stage: Optional[str], retry_count: int, username: Optional[str],
    ) -> None:
        """
        在新失败结算后把可修正的识别拒绝加入 AI 队列，不处理文件副作用或耗尽预算的任务。

        :param history_id: 刚提交的失败历史标识
        :param task_id: 对应持久任务标识
        :param error: 本次失败的原因
        :param failure_stage: 已知失败阶段；未提供时按原因分类
        :param retry_count: 当前失败周期已消耗的次数
        :param username: 保留的调用参数，队列由外部 Agent 处理不再回发分析结果
        """
        if (not self.runtime_config.transfer_ai_queue_enable
                or retry_count >= max_failed_retries() or not task_id):
            return
        stage = failure_stage or classify_transfer_failure(error).stage
        if stage not in {TransferFailureStage.RECOGNITION, TransferFailureStage.PLANNING}:
            return
        snapshot = self.transfer_execution_repository.get_snapshot(task_id=task_id)
        if (snapshot is None or snapshot.state is not TransferExecutionState.FAILED
                or snapshot.terminal_history_id != history_id or len(snapshot.steps) != 1
                or snapshot.retry_count >= max_failed_retries()):
            return
        step = snapshot.steps[0]
        if step.phase != "planning" or step.kind != "reject" or step.state.value != "succeeded":
            return
        service = self._transfer_ai_queue_service()
        if service is None:
            return
        result = service.enqueue(history_id, origin="auto")
        logger.info("整理失败自动入 AI 队列：history_id=%s %s", history_id, result.message)

    def _re_transfer(
            self,
            logid: int,
            mtype: Optional[MediaType] = None,
            media_source: Optional[MediaSource] = None,
            media_id: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """
        根据历史记录，重新识别整理，只支持简单条件

        :param logid: 历史记录ID
        :param mtype: 媒体类型
        :param media_source: 媒体数据源
        :param media_id: 数据源原生 ID，必须与 media_source 成对提供
        """
        history = self.transfer_history_repository.get(logid)
        if not history:
            logger.error(f"整理记录不存在，ID：{logid}")
            return False, "整理记录不存在"
        # 显式媒体身份代表用户要求重新规划；普通 /redo 才复用原 持久计划。
        explicit_identity = media_source is not None or media_id is not None
        if explicit_identity and (not media_source or not media_id):
            return False, "媒体重新识别需要同时提供 media_source 和 media_id"
        if not explicit_identity:
            durable_retry = _request_durable_transfer_retry(
                history,
                requested_by="history_redo",
                repository=self.transfer_execution_repository,
            )
            if durable_retry is not None:
                return durable_retry
        # 按源目录路径重新整理
        src_path = Path(cast(str, history.src))
        if not src_path.exists():
            return False, f"源目录不存在：{src_path}"
        mediainfo: MediaInfo | None
        if explicit_identity:
            mediainfo = MediaChain().recognize_media(
                mtype=mtype,
                media_source=media_source,
                media_id=media_id,
                episode_group=history.episode_group,
            )
            if mediainfo:
                self.obtain_images(mediainfo=mediainfo)
        elif history.media_source and history.media_id:
            history_type: Optional[MediaType]
            try:
                history_type = mtype or MediaType(history.type)
            except ValueError:
                history_type = mtype
            mediainfo = MediaChain().recognize_media(
                mtype=history_type,
                media_source=history.media_source,
                media_id=history.media_id,
                episode_group=history.episode_group,
            )
            mtype = history_type
            if mediainfo:
                self.obtain_images(mediainfo=mediainfo)
        else:
            recognize_context = MediaChain().recognize_by_path(
                str(src_path),
                episode_group=history.episode_group,
                obtain_images=True,
            )
            mediainfo = recognize_context.media_info if recognize_context else None
        if not mediainfo:
            return False, "未识别到媒体信息，请检查媒体来源和媒体 ID 后重试"
        logger.info(f"{src_path.name} 识别为：{mediainfo.title_year}")

        # 删除旧的已整理文件
        if getattr(history, "transfer_task_id", None):
            state, errmsg = self._delete_manual_transfer_history(
                history=history,
                transfer_history_oper=self.transfer_history_repository,
            )
            if not state:
                return False, errmsg
        elif history.dest_fileitem:
            if not isinstance(history.dest_fileitem, dict):
                return False, "目标文件历史数据无效"
            dest_fileitem = FileItem.model_validate(history.dest_fileitem)
            StorageChain().delete_file(dest_fileitem)

        if history.src_fileitem:
            if not isinstance(history.src_fileitem, dict):
                return False, "源文件历史数据无效"
            state, errmsg = self.do_transfer(
                fileitem=FileItem.model_validate(history.src_fileitem),
                mediainfo=mediainfo,
                mtype=mtype,
                media_source=media_source,
                media_id=media_id,
                download_hash=history.download_hash,
                force=True,
                background=False,
                manual=True,
            )
            if not state:
                return False, errmsg

        return True, ""
