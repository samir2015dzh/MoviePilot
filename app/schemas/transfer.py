"""
文件整理输入、执行结果、人工复核及队列投影的数据结构。
"""

from pathlib import Path
from typing import List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.common import JsonData
from app.schemas.context import MediaInfo, MetaInfo
from app.schemas.file import FileItem
from app.schemas.media import OptionalMediaIdentityMixin
from app.schemas.types import MediaSource


class DownloaderTorrent(BaseModel):
    """
    下载器任务信息。
    """
    downloader: Optional[str] = Field(default=None, description="下载器")
    hash: Optional[str] = Field(default=None, description="下载任务 hash")
    title: Optional[str] = Field(default=None, description="标题")
    site_name: Optional[str] = Field(default=None, description="站点名称")
    name: Optional[str] = Field(default=None, description="显示名称")
    year: Optional[str] = Field(default=None, description="媒体发行年份")
    season_episode: Optional[str] = Field(default=None, description="季集信息的展示文本")
    path: Optional[Path] = Field(default=None, description="文件或目录路径")
    size: Optional[float] = Field(default=0.0, description="文件大小，单位为字节")
    selected_size: Optional[float] = Field(
        default=None,
        description="当前选中下载的文件总大小，单位为字节；同一任务追加文件后会变大，下载器无法提供时为空",
    )
    incomplete_files: Optional[list[str]] = Field(
        default=None,
        description=(
            "下载器整理轮询中只选中了部分文件的任务，下载器报告尚未下载完成的文件，路径相对任务内容路径 path（含取消选择"
            "后残留在磁盘上的部分数据、与选中文件共用分块而被写入部分数据的相邻文件），整理时跳过，包含这类文件的蓝光原盘"
            "目录整盘跳过；为空表示无需过滤"
        ),
    )
    progress: Optional[float] = Field(default=0.0, description="当前完成百分比")
    selected_completed: Optional[bool] = Field(
        default=None,
        description=(
            "选中下载的文件是否已全部下载完成；完成百分比按全部数据计算的下载器（rTorrent，只选了部分文件时选中部分下完"
            "也不到 100）提供，为空时按完成百分比是否达到 100 判断"
        ),
    )
    state: Optional[str] = Field(default="downloading", description="当前业务状态")
    upspeed: Optional[str] = Field(default=None, description="当前上传速度的格式化展示文本")
    dlspeed: Optional[str] = Field(default=None, description="当前下载速度的格式化展示文本")
    tags: Optional[str] = Field(default=None, description="下载器返回的任务标签文本")
    save_path: Optional[str] = Field(default=None, description="保存路径")
    content_path: Optional[str] = Field(default=None, description="下载任务当前的内容路径")
    category: Optional[str] = Field(default=None, description="下载器中的任务分类")
    download_limit: Optional[float] = Field(default=None, description="下载速度上限，单位为 KB/s，0 表示不限速")
    upload_limit: Optional[float] = Field(default=None, description="上传速度上限，单位为 KB/s，0 表示不限速")
    ratio_limit: Optional[float] = Field(default=None, description="做种分享率上限")
    seeding_time_limit: Optional[int] = Field(default=None, description="做种时间限制，单位为分钟；具体支持范围由下载器决定")
    trackers: Optional[List[str]] = Field(default_factory=list, description="种子的 Tracker 地址列表")
    media: Optional["DownloadTaskMedia"] = Field(default=None, description="关联媒体信息")
    userid: Optional[str] = Field(default=None, description="用户 ID")
    username: Optional[str] = Field(default=None, description="用户名")
    left_time: Optional[str] = Field(default=None, description="预计下载剩余时间的展示文本")


class DownloaderFile(BaseModel):
    """
    下载器文件项的宿主投影，隔离各 provider SDK 的对象差异。
    """

    model_config = ConfigDict(from_attributes=True)

    id: Optional[Union[int, str]] = Field(default=None, description="记录标识")
    name: str = Field(description="下载任务内的相对文件路径")
    size: Optional[int] = Field(default=None, description="文件大小，单位为字节")
    priority: Optional[int] = Field(default=None, description="优先级")
    progress: Optional[float] = Field(default=None, description="下载器报告的文件完成进度，数值口径随下载器接口保持不变")


class DownloadTaskMedia(OptionalMediaIdentityMixin, BaseModel):
    """
    下载任务关联的影视媒体摘要。
    """

    type: Optional[str] = Field(default=None, description="类型标识")
    title: Optional[str] = Field(default=None, description="标题")
    season: Optional[list[int] | int | str] = Field(default=None, description="季号")
    episode: Optional[list[int] | int | str] = Field(default=None, description="集号")
    image: Optional[str] = Field(default=None, description="图片")
    poster: Optional[str] = Field(default=None, description="海报")
    backdrop: Optional[str] = Field(default=None, description="背景图")
    media_source: Optional[MediaSource] = Field(default=None, description="媒体数据源")
    media_id: Optional[str] = Field(default=None, description="数据源原生 ID")


class TransferTorrent(DownloaderTorrent):
    """
    待转移任务信息。
    """


class DownloadingTorrent(DownloaderTorrent):
    """
    下载中任务信息。
    """


# 进程内整理工作项由 app.application.transfer.workflow 持有，避免模式层依赖领域对象形成导入环。
# 本模块只保留面向前端的 TransferJob 与 TransferJobTask 数据投影。


class TransferJobTask(BaseModel):
    """
    文件整理作业任务。
    """
    fileitem: Optional[FileItem] = Field(default=None, description="待整理的源文件或目录条目")
    meta: Optional[MetaInfo] = Field(default=None, description="文件名解析对象")
    state: Optional[str] = Field(default=None, description="当前业务状态")
    downloader: Optional[str] = Field(default=None, description="下载器")
    download_hash: Optional[str] = Field(default=None, description="下载任务 hash")


class TransferJob(BaseModel):
    """
    文件整理作业。
    """
    media: Optional[MediaInfo] = Field(default=None, description="关联媒体信息")
    season: Optional[int] = Field(default=None, description="季号")
    tasks: Optional[List[TransferJobTask]] = Field(default_factory=list, description="任务列表")


class TransferQueueFileItemData(BaseModel):
    """
    整理队列快照只需要的源文件字段，不携带云盘目录树和 provider 扩展字段。
    """

    path: Optional[str] = Field(default=None, description="文件或目录路径")
    storage: Optional[str] = Field(default="local", description="存储")
    type: Optional[str] = Field(default=None, description="类型标识")
    name: Optional[str] = Field(default=None, description="显示名称")
    size: Optional[int] = Field(default=None, description="文件大小，单位为字节")


class TransferQueueMediaData(BaseModel):
    """
    整理队列 UI 所需的媒体身份与海报摘要。
    """

    media_source: Optional[str] = Field(default=None, description="媒体数据源")
    media_id: Optional[str] = Field(default=None, description="数据源原生 ID")
    title: Optional[str] = Field(default=None, description="标题")
    title_year: Optional[str] = Field(default=None, description="标题（年份）")
    year: Optional[str] = Field(default=None, description="媒体发行年份")
    poster_path: Optional[str] = Field(default=None, description="海报地址")
    episode_run_time: Optional[List[int]] = Field(default_factory=list, description="来源提供的单集时长列表，单位为分钟；省略时为空列表，也允许显式传入 None")
    origin_country: Optional[List[str]] = Field(default_factory=list, description="原产国")


class TransferQueueTaskData(BaseModel):
    """
    整理队列 UI 所需的任务状态与源文件摘要。
    """

    fileitem: TransferQueueFileItemData = Field(description="队列中待整理的源文件摘要")
    state: Optional[str] = Field(default=None, description="当前业务状态")


class TransferQueueItemData(BaseModel):
    """
    单个媒体分组的轻量整理队列投影。
    """

    media: Optional[TransferQueueMediaData] = Field(default=None, description="关联媒体信息")
    season: Optional[int] = Field(default=None, description="季号")
    tasks: List[TransferQueueTaskData] = Field(default_factory=list, description="任务列表")


class TransferQueuePageData(BaseModel):
    """
    前端整理队列的受限快照。
    """

    items: List[TransferQueueItemData] = Field(default_factory=list, description="当前页条目列表")
    total: int = Field(default=0, description="总条目数量")
    page: int = Field(default=1, description="页码，从 1 开始")
    count: int = Field(default=100, description="每页最多返回的媒体分组数量，默认 100")


class TransferInfo(BaseModel):
    """
    文件整理结果。
    """
    success: bool = Field(default=True, description="是否成功标志")
    fileitem: Optional[FileItem] = Field(default=None, description="整理前的源文件或目录条目")
    target_diritem: Optional[FileItem] = Field(default=None, description="转移后的目录项，媒体的根目录")
    target_item: Optional[FileItem] = Field(default=None, description="转移后路径")
    transfer_type: Optional[str] = Field(default=None, description="整理方式")
    file_count: Optional[int] = Field(default=0, description="处理文件数")
    file_list: Optional[list[str]] = Field(default_factory=list, description="处理文件清单")
    file_list_new: Optional[list[str]] = Field(default_factory=list, description="目标文件清单")
    total_size: Optional[int] = Field(default=0, description="本次处理文件的总大小，单位为字节")
    fail_list: Optional[list[str]] = Field(default_factory=list, description="失败清单")
    message: Optional[str] = Field(default=None, description="错误信息")
    need_scrape: Optional[bool] = Field(default=False, description="是否需要刮削")
    need_notify: Optional[bool] = Field(default=False, description="是否需要通知")
    # 是否因覆盖模式判定「不覆盖」而放弃整理。
    overwrite_skipped: Optional[bool] = Field(default=False, description="这是一次正常的策略裁决而非整理故障，调用方据此决定是否写失败历史与推送失败通知")
    failure_stage: Optional[str] = Field(default=None, description="失败所在阶段和建议动作，供通知、历史和前端统一展示")
    recovery_action: Optional[str] = Field(default=None, description="当前失败状态下可执行的恢复操作")
    cleanup_status: Optional[str] = Field(default=None, description="清理下载器任务的结果；整理成功但清理失败时保留独立状态")
    cleanup_error: Optional[str] = Field(default=None, description="下载器清理失败的原因")

    def to_dict(self) -> dict[str, object]:
        """
        返回字典。

        :return: 整理结果字段字典，源文件和目标文件项转换为可序列化字典
        """
        dicts = vars(self).copy()
        dicts["fileitem"] = self.fileitem.model_dump() if self.fileitem else None
        dicts["target_item"] = self.target_item.model_dump() if self.target_item else None
        return dicts


class TransferManualReviewRequest(BaseModel):
    """
    人工判定外部结果不确定整理步骤的请求。
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    operation_id: str = Field(min_length=1, description="待判定的稳定操作标识")
    decision: Literal["not_applied", "applied"] = Field(
        description="人工判定；不公开 failed，失败终态只能由 durable 结算写入",
    )
    reason: str = Field(default="", max_length=2000, description="人工判定理由，可选")
    result_payload: Optional[dict[str, JsonData]] = Field(
        default=None,
        description="判定为 applied 时必填的外部结果证据",
    )

    @model_validator(mode="after")
    def validate_result_payload(self) -> "TransferManualReviewRequest":
        """
        要求已发生判定携带可持久化的结果证据。
        """
        if self.decision == "applied" and self.result_payload is None:
            raise ValueError("判定为 applied 时必须提供 result_payload")
        return self


class TransferManualReviewDiscardRequest(BaseModel):
    """显式放弃人工复核任务；不会操作源文件或目标文件。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    operation_id: str = Field(min_length=1, description="当前人工复核步骤的稳定操作标识")
    reason: str = Field(default="", max_length=2000, description="放弃理由，可选")


class TransferManualReviewDiscardData(BaseModel):
    """人工复核任务放弃后的公开结果。"""

    task_id: str = Field(description="任务标识")
    operation_id: str = Field(description="当前人工复核步骤标识")
    discarded: bool = Field(description="是否已解除任务占用")
    message: str = Field(description="处理结果说明")


class TransferManualReviewData(BaseModel):
    """
    人工复核提交后的公开状态投影。
    """

    task_id: str = Field(description="任务标识")
    operation_id: str = Field(description="待判定的稳定操作标识")
    decision: Literal["not_applied", "applied"] = Field(description="人工判定；不公开 failed，失败终态只能由 durable 结算写入")
    state: str = Field(description="当前业务状态")
    review_revision: int = Field(description="人工复核状态的版本号")


class TransferManualReviewSourceData(BaseModel):
    """
    人工复核任务的源文件身份。
    """

    storage: str = Field(description="存储")
    path: str = Field(description="文件或目录路径")


class TransferManualReviewStepData(BaseModel):
    """
    人工复核步骤的公开意图与事实证据。
    """

    operation_id: str = Field(description="待判定的稳定操作标识")
    kind: str = Field(description="数据项类型")
    intent: dict[str, JsonData] = Field(description="人工复核步骤的操作意图")
    evidence: Optional[dict[str, JsonData]] = Field(default=None, description="人工复核所依据的证据")
    error: Optional[str] = Field(default=None, description="错误摘要")


class TransferManualReviewTaskData(BaseModel):
    """
    可由管理员发现和判定的 durable 整理任务。
    """

    task_id: str = Field(description="任务标识")
    source: TransferManualReviewSourceData = Field(description="待复核任务的源存储和文件路径")
    state: Literal["manual_review", "retry_wait"] = Field(description="当前业务状态")
    step: TransferManualReviewStepData = Field(description="人工复核当前步骤")
    review_revision: int = Field(description="人工复核状态的版本号")


class TransferManualReviewPageData(BaseModel):
    """
    人工复核任务分页结果。
    """

    items: list[TransferManualReviewTaskData] = Field(default_factory=list, description="当前页条目列表")
    total: int = Field(default=0, description="总条目数量")
    page: int = Field(default=1, description="页码，从 1 开始")
    page_size: int = Field(default=30, description="每页返回的记录数量")


class EpisodeFormat(BaseModel):
    """
    剧集自定义识别格式。
    """
    format: Optional[str] = Field(default=None, description="格式定义")
    detail: Optional[str] = Field(default=None, description="剧集格式的详细解析信息")
    part: Optional[str] = Field(default=None, description="分段媒体的分段标识")
    offset: Optional[str] = Field(default=None, description="集号偏移量")


class EpisodeFormatRule(BaseModel):
    """
    集数定位规则。
    """
    name: str = Field(description="显示名称")
    enabled: bool = Field(default=True, description="是否启用")
    order: int = Field(default=0, description="展示顺序")
    pattern: str = Field(description="剧集名称匹配表达式")
    min_file_size_mb: int = Field(default=0, description="最小文件大小，单位为 MiB")


class EpisodeFormatRecommendItem(BaseModel):
    """
    集数定位推荐请求。
    """
    fileitem: Optional[FileItem] = Field(default=None, description="用于推荐集数格式的单个文件或目录")
    fileitems: Optional[List[FileItem]] = Field(default=None, description="文件项列表（前端多选时传入）")


class ManualTransferItem(OptionalMediaIdentityMixin, BaseModel):
    """
    手动整理请求，媒体身份接受内置或插件来源与原生 ID。
    """

    fileitem: Optional[FileItem] = Field(default=None, description="文件项")
    fileitems: Optional[List[FileItem]] = Field(default=None, description="文件项列表（前端多选时传入）")
    logid: Optional[int] = Field(default=None, description="日志ID")
    logids: Optional[List[int]] = Field(default=None, description="日志ID列表（前端多选历史记录时传入）")
    target_storage: Optional[str] = Field(default=None, description="目标存储")
    target_path: Optional[str] = Field(default=None, description="目标路径")
    media_source: Optional[MediaSource] = Field(default=None, description="媒体数据源")
    media_id: Optional[str] = Field(default=None, description="数据源原生ID")
    type_name: Optional[str] = Field(default=None, description="类型")
    season: Optional[int] = Field(default=None, description="季号")
    transfer_type: Optional[str] = Field(default=None, description="整理方式")
    episode_format: Optional[str] = Field(default=None, description="自定义格式")
    episode_detail: Optional[str] = Field(default=None, description="指定集数")
    episode_part: Optional[str] = Field(default=None, description="指定PART")
    episode_offset: Optional[str] = Field(default=None, description="集数偏移")
    min_filesize: Optional[int] = Field(default=0, description="最低文件大小阈值，单位为 MiB；0 不限制，启用时仅保留严格大于阈值的文件")
    scrape: Optional[bool] = Field(
        default=None,
        description="刮削；为空时跟随目标目录的刮削设置",
    )
    library_type_folder: Optional[bool] = Field(default=None, description="媒体库类型子目录")
    library_category_folder: Optional[bool] = Field(default=None, description="媒体库类别子目录")
    from_history: Optional[bool] = Field(default=False, description="复用历史识别信息")
    episode_group: Optional[str] = Field(default=None, description="剧集组")
    preview: Optional[bool] = Field(default=False, description="仅预览，不执行整理")
    reorganize: Optional[bool] = Field(default=False, description="重新整理，清理命中的成功历史及其旧目标")
    skip_success: bool = Field(default=False, description="跳过成功历史，优先于重新整理；预览与执行使用相同过滤范围")


class ManualTransferHistoryInfo(BaseModel):
    """
    手动整理命中的成功历史摘要。
    """

    reorganize: bool = Field(default=False, description="是否应显示重新整理操作")
    history_count: int = Field(default=0, description="命中的成功历史数量")


class ManualTransferTargetPath(BaseModel):
    """
    手动整理目的路径匹配结果。
    """

    target_storage: Optional[str] = Field(default=None, description="目标存储")
    target_path: Optional[str] = Field(default=None, description="目标路径")
    transfer_type: Optional[str] = Field(default=None, description="整理方式")
    scrape: Optional[bool] = Field(default=False, description="刮削")
    library_type_folder: Optional[bool] = Field(default=False, description="媒体库类型子目录")
    library_category_folder: Optional[bool] = Field(default=False, description="媒体库类别子目录")


class ManualTransferPreviewSummary(BaseModel):
    """
    手动整理预览数量统计。
    """

    total: int = Field(default=0, description="总条目数量")
    success: int = Field(default=0, description="预览成功的文件数量")
    failed: int = Field(default=0, description="失败条目数量")


class ManualTransferPreviewItem(BaseModel):
    """
    单个文件的手动整理预览。
    """

    source: Optional[str] = Field(default=None, description="待整理的源文件路径")
    source_storage: Optional[str] = Field(default=None, description="源文件所在存储实例 ID 或兼容旧类型别名")
    source_item: Optional[FileItem] = Field(default=None, description="源文件信息，即待整理的文件信息")
    target: Optional[str] = Field(default=None, description="预览生成的目标文件路径")
    target_dir: Optional[str] = Field(default=None, description="整理目标目录")
    success: bool = Field(default=False, description="操作是否成功")
    message: Optional[str] = Field(default=None, description="面向调用方的结果说明")
    failure_stage: Optional[str] = Field(default=None, description="失败阶段、建议动作和覆盖策略裁决，供前端直接给出下一步处理方式")
    recovery_action: Optional[str] = Field(default=None, description="当前失败状态下可执行的恢复操作")
    overwrite_skipped: bool = Field(default=False, description="这是一次正常的策略裁决而非整理故障，调用方据此决定是否写失败历史与推送失败通知")
    type: Optional[str] = Field(default=None, description="类型标识")
    title: Optional[str] = Field(default=None, description="标题")
    season: Optional[int] = Field(default=None, description="季号")
    episode: Optional[int] = Field(default=None, description="集号")
    episode_end: Optional[int] = Field(default=None, description="连续剧集范围的结束集数")
    part: Optional[int | str] = Field(default=None, description="分段媒体的分段标识")
    org_string: Optional[str] = Field(default=None, description="原字符串")
    apply_words: list[str] = Field(default_factory=list, description="资源解析时实际应用的自定义识别词")
    resource_team: Optional[str] = Field(default=None, description="识别的制作组/字幕组")
    customization: Optional[str] = Field(default=None, description="本次整理采用的自定义参数")


class ManualTransferResultData(BaseModel):
    """
    手动整理预览数据，不表示执行或入库已完成。
    """

    summary: Optional[ManualTransferPreviewSummary] = Field(default=None, description="本次整理结果的数量汇总")
    items: list[ManualTransferPreviewItem] = Field(default_factory=list, description="逐文件整理预览结果")
    message: Optional[str] = Field(default=None, description="面向调用方的结果说明")


class ManualTransferSubmissionItem(BaseModel):
    """
    实际提交的逐文件回执，接收和等待重试均不表示已入库。
    """

    state: Literal["accepted", "completed", "failed", "retry_wait", "skipped", "manual_review"] = Field(
        description="当前业务状态",
    )
    source: Optional[str] = Field(default=None, description="本次提交的源文件路径")
    target: Optional[str] = Field(default=None, description="本次提交对应的目标文件路径")
    target_dir: Optional[str] = Field(default=None, description="整理目标目录")
    success: bool = Field(default=False, description="表示本次操作被接收或完成；实际入库只以 completed 为准")
    message: Optional[str] = Field(default=None, description="面向调用方的结果说明")
    failure_stage: Optional[str] = Field(default=None, description="失败所在阶段和建议动作，供通知、历史和前端统一展示")
    recovery_action: Optional[str] = Field(default=None, description="当前失败状态下可执行的恢复操作")
    overwrite_skipped: bool = Field(default=False, description="这是一次正常的策略裁决而非整理故障，调用方据此决定是否写失败历史与推送失败通知")


class ManualTransferSubmissionData(BaseModel):
    """
    实际提交结果，即使批次失败也保留已接收、完成和跳过的文件。
    """

    items: list[ManualTransferSubmissionItem] = Field(default_factory=list, description="逐文件整理提交回执")
    message: Optional[str] = Field(default=None, description="面向调用方的结果说明")


class EpisodeFormatRecommendData(BaseModel):
    """
    集数定位模板推荐结果。
    """

    rule_name: str = Field(description="命中的剧集格式规则名称")
    episode_format: str = Field(description="自定义格式")
    sample_file: str = Field(description="用于推荐剧集格式的示例文件")
    pattern: Optional[str] = Field(default=None, description="剧集名称匹配表达式")
    rule_index: Optional[int] = Field(default=None, description="命中规则在规则列表中的位置")
    min_file_size_mb: Optional[int] = Field(default=None, description="最小文件大小，单位为 MiB")
    sample_count: Optional[int] = Field(default=None, description="实际参与比较的唯一有效样本数量")
    majority_count: Optional[int] = Field(default=None, description="支持所选剧集格式的样本数量")
    confidence: Optional[str] = Field(default=None, description="剧集格式推荐的置信程度")
    size_filter_relaxed: Optional[bool] = Field(default=None, description="是否放宽了最小文件大小筛选")
    native_verified_count: Optional[int] = Field(default=None, description="通过原始集号验证的样本数量")
    native_fallback_count: Optional[int] = Field(default=None, description="使用原始集号回退的样本数量")
    native_conflict_count: Optional[int] = Field(default=None, description="原始集号与推荐结果冲突的样本数量")
    reason: Optional[str] = Field(default=None, description="推荐或无法推荐剧集格式的主要原因")
    reasons: list[str] = Field(default_factory=list, description="剧集格式推荐的依据")
    message: Optional[str] = Field(default=None, description="面向调用方的结果说明")


class TransferNamePreviewData(BaseModel):
    """
    识别测试场景下的整理名称与目标目录预览结果。
    """

    category: Optional[str] = Field(
        default=None,
        description="命中的二级分类路径；未命中分类策略或未启用分类时为空",
    )
    target_dir: Optional[str] = Field(
        default=None,
        description="按当前重命名模板生成的媒体目标根目录名称；无目录层级时为空",
    )
    file_name: Optional[str] = Field(
        default=None,
        description="按当前重命名模板生成的最终文件名",
    )
    rename_path: Optional[str] = Field(
        default=None,
        description="按当前重命名模板生成的完整相对路径（包含季目录等中间层级）",
    )
    library_path: Optional[str] = Field(
        default=None,
        description="命中的媒体库目标父目录（含类型目录与分类目录）；未匹配到已配置整理目录时为空",
    )
    full_path: Optional[str] = Field(
        default=None,
        description="结合匹配媒体库目录与重命名模板后的完整目标路径；未匹配到已配置整理目录时为空",
    )


class TransferAiQueueClaimRequest(BaseModel):
    """
    以租约认领一条 AI 队列条目。
    """

    owner: Optional[str] = Field(default=None, max_length=64, description="调用方自报名称，仅用于展示租约持有者")
    lease_seconds: int = Field(default=900, ge=60, le=3600, description="租约秒数，默认 900（15 分钟）")

    model_config = ConfigDict(extra="forbid")


class TransferAiQueueResolveRequest(BaseModel):
    """
    回写 AI 队列条目的处理结果；replan 参数与 transfer.history.replan 一致。
    """

    claim_token: str = Field(min_length=1, max_length=64, description="认领时返回的 claim_token")
    idempotency_key: str = Field(
        min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$",
        description="调用方生成的幂等键；同一键重复提交返回首次结果",
    )
    action: Literal["replan", "skip", "manual"] = Field(
        description="replan 提交核实后的媒体身份重新规划；skip 放弃且不再自动入队；manual 转人工复核",
    )
    note: Optional[str] = Field(default=None, max_length=1000, description="处理说明")
    settlement_revision: Optional[int] = Field(
        default=None, ge=1, description="replan 时必填：认领响应中的 settlement_revision",
    )
    media_source: Optional[MediaSource] = Field(default=None, description="replan 时必填：核实的媒体来源")
    media_id: Optional[str] = Field(default=None, min_length=1, max_length=128, description="replan 时必填：来源原生 ID")
    media_type: Optional[Literal["movie", "tv"]] = Field(default=None, description="replan 时必填：电影或电视剧")
    season: Optional[int] = Field(default=None, ge=0, description="修正后的季号，0 为特别篇；为空时保留原值")
    episode: Optional[int] = Field(default=None, ge=1, description="修正后的单集集号；为空时保留原集数范围")

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _require_replan_fields(self) -> "TransferAiQueueResolveRequest":
        """
        replan 动作必须携带完整的媒体身份与结算版本。
        """
        if self.action == "replan" and (
            self.settlement_revision is None or self.media_source is None
            or not self.media_id or self.media_type is None
        ):
            raise ValueError("replan 需要 settlement_revision、media_source、media_id 与 media_type")
        return self


class TransferAiQueueItemData(BaseModel):
    """
    AI 队列条目及其失败整理上下文。
    """

    id: int = Field(description="队列条目主键")
    history_id: int = Field(description="失败整理历史主键，认领与回写都以它定位")
    task_id: Optional[str] = Field(default=None, description="关联持久整理任务")
    settlement_revision: Optional[int] = Field(default=None, description="入队时的结算版本，replan 时原样回传")
    status: str = Field(description="pending / claimed / resolved / declined / manual_review")
    origin: str = Field(description="auto（自动入队）或 manual（用户手动加入）")
    attempts: int = Field(description="已消耗处理次数")
    max_attempts: Optional[int] = Field(default=None, description="处理次数上限，达到后转人工复核")
    remaining_retry_budget: Optional[int] = Field(default=None, description="整理任务剩余自动重试预算")
    claim_owner: Optional[str] = Field(default=None, description="当前租约持有者")
    claim_expires_at: Optional[str] = Field(default=None, description="当前租约到期时间（UTC）")
    claim_token: Optional[str] = Field(default=None, description="仅认领响应返回：回写时携带的租约令牌")
    last_action: Optional[str] = Field(default=None, description="最近一次处理动作")
    last_message: Optional[str] = Field(default=None, description="最近一次处理说明")
    created_at: str = Field(description="入队时间（UTC）")
    updated_at: str = Field(description="最近更新时间（UTC）")
    history: Optional[JsonData] = Field(default=None, description="失败整理历史上下文：标题、类型、源路径、错误原因等")


class TransferAiQueueResolveData(BaseModel):
    """
    AI 队列回写结果。
    """

    item: JsonData = Field(description="回写后的队列条目")
    action: Optional[str] = Field(default=None, description="本次动作")
    accepted: bool = Field(description="动作是否生效；replan 被拒绝时为 false 并重新排队或转人工")
    message: Optional[str] = Field(default=None, description="结果说明")
    replayed: bool = Field(default=False, description="是否为同一幂等键的重放结果")
