"""
验证整理候选规划对显式元数据、路径缺失、中断与回收站附件的处理。
"""

from types import SimpleNamespace

import pytest

from app.chain.transfer.request import _TransferCandidatePlanner
from app.domain.metainfo import MetaInfo
from app.schemas.exception import OperationInterrupted
from app.schemas.file import FileItem


def _planner(*, meta=None, season=None, continue_callback=None, blocked=False) -> _TransferCandidatePlanner:
    """
    构造只依赖屏蔽词判断的候选规划器。

    :param meta: 调用方显式提供的媒体元数据
    :param season: 手动指定的季号
    :param continue_callback: 请求是否继续的回调
    :param blocked: 屏蔽词判断结果
    :return: 候选规划器
    """
    chain = SimpleNamespace(
        _is_blocked_by_exclude_words=lambda _path, _words: blocked,
        _get_subscribe_custom_words=lambda _history: pytest.fail("显式元数据不应反查订阅识别词"),
    )
    return _TransferCandidatePlanner(
        chain,
        meta=meta,
        season=season,
        formater=None,
        continue_callback=continue_callback,
        has_episode_format_template=False,
        transfer_exclude_words=None,
        download_hash=None,
        sync_extra_files=False,
        fileitem=FileItem(storage="local", type="dir", path="/downloads/"),
    )


def _file(path):
    """
    构造本地文件项。

    :param path: 文件路径；None 表示缺失路径
    :return: 文件项
    """
    return FileItem(storage="local", type="file", path=path, name=path.rsplit("/", 1)[-1] if path else None)


def test_explicit_meta_is_copied_with_manual_season_override():
    """
    显式元数据按文件复制后再应用手动季号，不能改写调用方共享的原始元数据。
    """
    meta = MetaInfo("Test.Show.S01E02.2026.1080p.mkv")
    planner = _planner(meta=meta, season=3)

    built = planner._build_file_context(_file("/downloads/Test.Show.S01E02.2026.1080p.mkv"), None, None)

    assert built is not meta
    assert built.begin_season == 3
    assert built.begin_episode == 2
    assert meta.begin_season == 1


def test_missing_source_path_builds_no_meta():
    """
    文件项缺少路径时不构建元数据，避免把空路径解释为当前目录。
    """
    planner = _planner(meta=MetaInfo("Test.Show.S01E02.mkv"))
    item = _file(None)

    assert planner._build_file_context(item, None, None) is None
    assert planner._build_file_meta(item) is None


def test_interrupted_request_stops_extra_file_filtering():
    """
    请求被取消后筛选附加文件立即中断，不再继续读取候选。
    """
    planner = _planner(continue_callback=lambda: False)

    with pytest.raises(OperationInterrupted):
        planner._is_allowed_transfer_item(_file("/downloads/Show/Show.S01E01.zh-cn.srt"), False)


@pytest.mark.parametrize(
    "path,blocked,expected",
    [
        ("/downloads/@Recycle/Show.S01E01.srt", False, False),
        ("/downloads/Show/.hidden/Show.S01E01.srt", False, False),
        ("/downloads/@eaDir/Show.S01E01.srt", False, False),
        ("/downloads/Show/Show.S01E01.srt", True, False),
        ("/downloads/Show/Show.S01E01.srt", False, True),
    ],
)
def test_extra_file_filter_skips_recycle_hidden_and_blocked_paths(path, blocked, expected):
    """
    单文件模式的同目录附件排除回收站、隐藏目录与命中屏蔽词的路径，其余保留。

    :param path: 附加文件路径
    :param blocked: 屏蔽词判断结果
    :param expected: 是否保留该附件
    """
    planner = _planner(continue_callback=lambda: True, blocked=blocked)

    assert planner._is_allowed_transfer_item(_file(path), False) is expected
