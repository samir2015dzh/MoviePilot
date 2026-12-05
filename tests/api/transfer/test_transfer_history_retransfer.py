"""
验证从整理历史重新发起任务的参数恢复与校验。
"""

from types import SimpleNamespace

from app.api.endpoints.transfer import (
    manual_transfer,
    match_manual_transfer_target_path,
    recommend_episode_format,
)
from app.schemas.file import FileItem
from app.schemas.system import TransferDirectoryConf
from app.schemas.transfer import EpisodeFormatRecommendItem, ManualTransferItem
from app.schemas.types import MediaType


def test_manual_transfer_failure_returns_path_stage_and_recovery_action(monkeypatch):
    """
    文件管理器手动整理失败时，应直接返回源路径、失败阶段和恢复动作。
    """

    class FakeTransferChain:
        """
        模拟目标存储写入失败的整理链。
        """

        @staticmethod
        def manual_transfer(**_kwargs):
            """
            返回稳定的目标写入失败原因。
            """
            return False, "目标路径不可写"

    monkeypatch.setattr("app.api.endpoints.transfer.TransferChain", FakeTransferChain)
    source = "/downloads/manual-failed.mkv"

    response = manual_transfer(
        transer_item=ManualTransferItem(
            fileitem=FileItem(
                storage="local",
                path=source,
                name="manual-failed.mkv",
                type="file",
            ),
            target_path="/media/movies",
        ),
        background=False,
        history_query=SimpleNamespace(get=lambda _history_id: None),
        _="token",
    )

    assert response.success is False
    assert f"源文件：{source}" in response.message
    assert "目标路径：/media/movies" in response.message
    assert "失败阶段：目标存储访问" in response.message
    assert "下一步：检查目标存储连接" in response.message


def test_manual_transfer_from_history_preserves_download_context(monkeypatch):
    """
    复用历史识别信息时应传递原下载上下文。
    """
    history = SimpleNamespace(
        status=0,
        mode="copy",
        src_fileitem={"storage": "local", "path": "/downloads/test.mkv", "name": "test.mkv", "type": "file"},
        dest_fileitem=None,
        downloader="qbittorrent",
        download_hash="abc123",
        type="电视剧",
        tmdbid="100",
        doubanid="200",
        bangumiid=None,
        anilistid=None,
        media_source="themoviedb",
        media_id="100",
        seasons="S01",
        episodes="E01-E02",
        episode_group="WEB-DL",
    )

    captured = {}

    class FakeTransferChain:
        """
        替代整理入口，验证历史记录恢复后的参数而不操作文件。
        """
        def manual_transfer(self, **kwargs):
            """
            记录历史重新整理参数，检查下载上下文得到保留。
            """
            captured.update(kwargs)
            return True, ""

    monkeypatch.setattr("app.api.endpoints.transfer.TransferChain", FakeTransferChain)

    resp = manual_transfer(
        transer_item=ManualTransferItem(logid=1, from_history=True),
        background=True,
        history_query=SimpleNamespace(get=lambda history_id: history if history_id == 1 else None),
        _="token",
    )

    assert resp.success is True
    assert captured["downloader"] == "qbittorrent"
    assert captured["download_hash"] == "abc123"
    assert captured["episode_group"] == "WEB-DL"
    assert captured["season"] == 1


def test_manual_transfer_without_history_recognition_ignores_old_hash(monkeypatch):
    """
    从历史重新识别时应忽略旧下载上下文。
    """
    history = SimpleNamespace(
        status=0,
        mode="copy",
        src_fileitem={
            "storage": "local",
            "path": "/downloads/test.mkv",
            "name": "test.mkv",
            "type": "file",
        },
        dest_fileitem=None,
        downloader="qbittorrent",
        download_hash="polluted-hash",
        type="电视剧",
        tmdbid="100",
        doubanid="200",
        seasons="S01",
        episodes="E01",
        episode_group="WEB-DL",
    )
    captured = {}

    class FakeTransferChain:
        """
        记录 API 传入整理链的参数。
        """

        def manual_transfer(self, **kwargs):
            """
            记录手动整理参数。
            """
            captured.update(kwargs)
            return True, ""

    monkeypatch.setattr("app.api.endpoints.transfer.TransferChain", FakeTransferChain)

    resp = manual_transfer(
        transer_item=ManualTransferItem(logid=1, from_history=False),
        background=True,
        history_query=SimpleNamespace(get=lambda history_id: history if history_id == 1 else None),
        _="token",
    )

    assert resp.success is True
    assert captured["downloader"] is None
    assert captured["download_hash"] is None
    assert captured["media_source"] is None
    assert captured["media_id"] is None
    assert captured["episode_group"] is None


def test_manual_transfer_from_history_passes_old_dest_cleanup_to_chain(monkeypatch):
    """
    历史重新整理将旧目标清理请求交给整理链统一处理。
    """
    history = SimpleNamespace(
        status=0,
        mode="copy",
        src_fileitem={
            "storage": "local",
            "path": "/downloads/test.mkv",
            "name": "test.mkv",
            "type": "file",
        },
        dest_fileitem={
            "storage": "local",
            "path": "/library/test.mkv",
            "name": "test.mkv",
            "type": "file",
        },
        downloader="qbittorrent",
        download_hash="abc123",
        type=None,
        tmdbid=None,
        doubanid=None,
        seasons=None,
        episodes=None,
        episode_group=None,
    )
    captured = {}

    class FakeTransferChain:
        """
        替代整理入口，验证历史记录恢复后的参数而不操作文件。
        """
        def manual_transfer(self, **kwargs):
            """
            记录旧目标清理参数并模拟整理成功，不执行真实文件操作。
            """
            captured.update(kwargs)
            return True, ""

    monkeypatch.setattr("app.api.endpoints.transfer.TransferChain", FakeTransferChain)

    resp = manual_transfer(
        transer_item=ManualTransferItem(logid=1),
        background=False,
        history_query=SimpleNamespace(get=lambda history_id: history if history_id == 1 else None),
        _="token",
    )

    assert resp.success is True
    assert captured["fileitem"].path == "/downloads/test.mkv"
    assert captured["cleanup_dest_fileitem"].path == "/library/test.mkv"


def test_manual_transfer_from_history_preview_does_not_cleanup_old_dest(monkeypatch):
    """
    预览历史重新整理时不清理旧目标文件。
    """
    history = SimpleNamespace(
        status=0,
        mode="copy",
        src_fileitem={
            "storage": "local",
            "path": "/downloads/test.mkv",
            "name": "test.mkv",
            "type": "file",
        },
        dest_fileitem={
            "storage": "local",
            "path": "/library/test.mkv",
            "name": "test.mkv",
            "type": "file",
        },
        downloader="qbittorrent",
        download_hash="abc123",
        type=None,
        tmdbid=None,
        doubanid=None,
        seasons=None,
        episodes=None,
        episode_group=None,
    )
    captured = {}

    class FakeTransferChain:
        """
        替代整理入口，验证历史记录恢复后的参数而不操作文件。
        """
        def manual_transfer(self, **kwargs):
            """
            记录预览参数并返回空预览结果，检查旧目标保持不变。
            """
            captured.update(kwargs)
            return True, {
                "summary": {"total": 0, "success": 0, "failed": 0},
                "items": [],
                "message": "",
            }

    monkeypatch.setattr("app.api.endpoints.transfer.TransferChain", FakeTransferChain)

    resp = manual_transfer(
        transer_item=ManualTransferItem(logid=1, preview=True),
        background=False,
        history_query=SimpleNamespace(get=lambda history_id: history if history_id == 1 else None),
        _="token",
    )

    assert resp.success is True
    assert captured["cleanup_dest_fileitem"] is None


def test_manual_transfer_preview_uses_explicit_fileitems_instead_of_directory(monkeypatch):
    """
    多选预览按显式文件列表处理，不扩展为整个目录的整理。
    """
    dir_item = {
        "storage": "local",
        "path": "/downloads/Test Show/",
        "name": "Test Show",
        "type": "dir",
    }
    file_paths = [
        "/downloads/Test Show/Test.Show.S01E01.mkv",
        "/downloads/Test Show/Test.Show.S01E02.mkv",
        "/downloads/Test Show/Test.Show.S01E03.mkv",
    ]
    selected_fileitems = [
        {
            "storage": "local",
            "path": file_path,
            "name": file_path.rsplit("/", 1)[-1],
            "type": "file",
        }
        for file_path in file_paths
    ]
    captured = []

    class FakeTransferChain:
        """
        替代整理入口，验证历史记录恢复后的参数而不操作文件。
        """
        def manual_transfer(self, **kwargs):
            """
            记录每个选中文件的预览调用，并返回对应目标路径。
            """
            captured.append(kwargs)
            fileitem = kwargs["fileitem"]
            return True, {
                "summary": {"total": 1, "success": 1, "failed": 0},
                "items": [
                    {
                        "source": fileitem.path,
                        "target": f"/library/{fileitem.name}",
                        "target_dir": "/library",
                        "success": True,
                        "message": "",
                        "type": "电视剧",
                        "title": "Test Show (2026)",
                        "season": 1,
                        "episode": 1,
                        "episode_end": None,
                        "part": None,
                    }
                ],
                "message": "",
            }

    monkeypatch.setattr("app.api.endpoints.transfer.TransferChain", FakeTransferChain)

    resp = manual_transfer(
        transer_item=ManualTransferItem(
            fileitem=dir_item,
            fileitems=selected_fileitems,
            preview=True,
        ),
        background=False,
        history_query=SimpleNamespace(get=lambda _history_id: None),
        _="token",
    )

    assert resp.success is True
    assert len(captured) == 3
    assert [item["fileitem"].path for item in captured] == file_paths
    assert all(item["sync_extra_files"] is False for item in captured)
    assert resp.data["summary"] == {"total": 3, "success": 3, "failed": 0}
    assert [item["source"] for item in resp.data["items"]] == file_paths


def test_manual_transfer_preview_multi_select_collects_failures(monkeypatch):
    """
    多选预览汇总单项失败，同时保留其他文件的成功结果。
    """
    file_paths = [
        "/downloads/Test Show/Test.Show.S01E01.mkv",
        "/downloads/Test Show/Test.Show.S01E02.mkv",
    ]
    selected_fileitems = [
        {
            "storage": "local",
            "path": file_path,
            "name": file_path.rsplit("/", 1)[-1],
            "type": "file",
        }
        for file_path in file_paths
    ]

    class FakeTransferChain:
        """
        替代整理入口，验证历史记录恢复后的参数而不操作文件。
        """
        def manual_transfer(self, **kwargs):
            """
            模拟第二集预览失败、其余文件成功，供汇总结果检查。
            """
            fileitem = kwargs["fileitem"]
            if fileitem.path.endswith("E02.mkv"):
                return False, f"{fileitem.name} 没有找到可整理的媒体文件"
            return True, {
                "summary": {"total": 1, "success": 1, "failed": 0},
                "items": [
                    {
                        "source": fileitem.path,
                        "target": f"/library/{fileitem.name}",
                        "target_dir": "/library",
                        "success": True,
                        "message": "",
                        "type": "电视剧",
                        "title": "Test Show (2026)",
                        "season": 1,
                        "episode": 1,
                        "episode_end": None,
                        "part": None,
                    }
                ],
                "message": "",
            }

    monkeypatch.setattr("app.api.endpoints.transfer.TransferChain", FakeTransferChain)

    resp = manual_transfer(
        transer_item=ManualTransferItem(
            fileitems=selected_fileitems,
            preview=True,
        ),
        background=False,
        history_query=SimpleNamespace(get=lambda _history_id: None),
        _="token",
    )

    assert resp.success is True
    assert resp.data["summary"] == {"total": 2, "success": 1, "failed": 1}
    assert [item["source"] for item in resp.data["items"]] == file_paths
    assert resp.data["items"][1]["success"] is False


def test_manual_transfer_video_companions_share_one_batch(monkeypatch):
    """
    影视主文件、字幕和标准封面显式选择时应共享同一整理批次。
    """
    selected_fileitems = [
        {
            "storage": "local",
            "path": f"/downloads/Test Show/{name}",
            "name": name,
            "extension": name.rsplit(".", 1)[-1],
            "type": "file",
        }
        for name in ("Test.Show.S01E01.mkv", "Test.Show.S01E01.srt", "folder.jpg")
    ]
    captured = []

    class FakeTransferChain:
        """
        记录带影视旁挂文件的批量整理调用。
        """

        def manual_transfer(self, **kwargs):
            """
            返回当前批次中每个文件的成功预览项。
            """
            captured.append(kwargs)
            selected = kwargs["selected_fileitems"]
            return True, {
                "summary": {"total": len(selected), "success": len(selected), "failed": 0},
                "items": [
                    {
                        "source": item.path,
                        "source_storage": item.storage,
                        "target": f"/library/Test Show/{item.name}",
                        "target_dir": "/library/Test Show",
                        "success": True,
                        "message": "",
                    }
                    for item in selected
                ],
                "message": "",
            }

    monkeypatch.setattr("app.api.endpoints.transfer.TransferChain", FakeTransferChain)
    monkeypatch.setattr(
        "app.api.endpoints.transfer.get_api_runtime_config_snapshot",
        lambda: SimpleNamespace(
            video_extensions=(".mkv",),
            subtitle_extensions=(".srt",),
            audio_extensions=(".flac",),
        ),
    )

    response = manual_transfer(
        transer_item=ManualTransferItem(
            fileitems=selected_fileitems,
            preview=True,
            type_name="电视剧",
        ),
        background=False,
        history_query=SimpleNamespace(get=lambda _history_id: None),
        _="token",
    )

    assert response.success is True
    assert response.data["summary"] == {"total": 3, "success": 3, "failed": 0}
    assert len(captured) == 1
    assert captured[0]["mtype"] is MediaType.TV
    assert captured[0]["sync_extra_files"] is True
    assert [item.path for item in captured[0]["selected_fileitems"]] == [
        item["path"] for item in selected_fileitems
    ]


def test_match_manual_transfer_target_path_returns_directory_match(monkeypatch):
    """
    目标目录匹配返回目录配置及其整理选项。
    """
    captured = {}

    class FakeDirectoryHelper:
        """
        提供测试目标目录，验证重新整理时的目录选择。
        """
        def get_dir(self, **kwargs):
            """
            记录目录匹配条件并返回预设网盘媒体库配置。
            """
            captured.update(kwargs)
            return TransferDirectoryConf(
                library_storage="rclone",
                library_path="/library/tv",
                transfer_type="copy",
                scraping=True,
                library_type_folder=True,
                library_category_folder=False,
            )

    monkeypatch.setattr("app.api.endpoints.transfer.DirectoryHelper", FakeDirectoryHelper)

    resp = match_manual_transfer_target_path(
        transer_item=ManualTransferItem(
            fileitem={
                "storage": "local",
                "path": "/downloads/Test Show/Test.Show.S01E01.mkv",
                "name": "Test.Show.S01E01.mkv",
                "type": "file",
            },
        ),
        history_query=SimpleNamespace(get=lambda _history_id: None),
        _="token",
    )

    assert resp.success is True
    assert captured["storage"] == "local"
    assert captured["src_path"].as_posix() == "/downloads/Test Show/Test.Show.S01E01.mkv"
    assert captured["target_storage"] is None
    assert resp.data == {
        "target_storage": "rclone",
        "target_path": "/library/tv",
        "transfer_type": "copy",
        "scrape": True,
        "library_type_folder": True,
        "library_category_folder": False,
    }


def test_match_manual_transfer_target_path_returns_null_for_ambiguous_matches(monkeypatch):
    """
    多文件匹配到不同目标目录时不返回误导性的唯一目录。
    """
    class FakeDirectoryHelper:
        """
        提供测试目标目录，验证重新整理时的目录选择。
        """
        def get_dir(self, **kwargs):
            """
            按源文件返回不同媒体库目录，模拟目标目录匹配歧义。
            """
            src_path = kwargs["src_path"].as_posix()
            return TransferDirectoryConf(
                library_storage="local",
                library_path="/library/tv" if "E01" in src_path else "/library/movie",
                transfer_type="copy",
            )

    monkeypatch.setattr("app.api.endpoints.transfer.DirectoryHelper", FakeDirectoryHelper)

    resp = match_manual_transfer_target_path(
        transer_item=ManualTransferItem(
            fileitems=[
                {
                    "storage": "local",
                    "path": "/downloads/Test Show/Test.Show.S01E01.mkv",
                    "name": "Test.Show.S01E01.mkv",
                    "type": "file",
                },
                {
                    "storage": "local",
                    "path": "/downloads/Test Show/Test.Show.S01E02.mkv",
                    "name": "Test.Show.S01E02.mkv",
                    "type": "file",
                },
            ],
        ),
        history_query=SimpleNamespace(get=lambda _history_id: None),
        _="token",
    )

    assert resp.success is True
    assert resp.data["target_path"] is None
    assert resp.data["target_storage"] is None


def test_match_manual_transfer_target_path_accepts_multiple_history_records(monkeypatch):
    """
    目标目录匹配接受多条整理历史，并按其源文件共同推断。
    """
    histories = {
        1: SimpleNamespace(
            status=0,
            mode="copy",
            src_fileitem={
                "storage": "local",
                "path": "/downloads/Show/Show.S01E01.mkv",
                "name": "Show.S01E01.mkv",
                "type": "file",
            },
        ),
        2: SimpleNamespace(
            status=0,
            mode="copy",
            src_fileitem={
                "storage": "local",
                "path": "/downloads/Show/Show.S01E02.mkv",
                "name": "Show.S01E02.mkv",
                "type": "file",
            },
        ),
    }

    class FakeDirectoryHelper:
        """
        提供测试目标目录，验证重新整理时的目录选择。
        """
        def get_dir(self, **_kwargs):
            """
            为多条历史记录返回相同媒体库目录，模拟无歧义匹配。
            """
            return TransferDirectoryConf(
                library_storage="local",
                library_path="/library/tv",
                transfer_type="copy",
            )

    monkeypatch.setattr("app.api.endpoints.transfer.DirectoryHelper", FakeDirectoryHelper)

    resp = match_manual_transfer_target_path(
        transer_item=ManualTransferItem(logids=[1, 2]),
        history_query=SimpleNamespace(get=histories.get),
        _="token",
    )

    assert resp.success is True
    assert resp.data["target_path"] == "/library/tv"


def test_recommend_episode_format_passes_selected_fileitems(monkeypatch):
    """
    集数格式推荐将用户选中的文件列表完整传入整理链。
    """
    selected_fileitems = [
        {
            "storage": "local",
            "path": "/downloads/Test Show/Test.Show.S01E01.mkv",
            "name": "Test.Show.S01E01.mkv",
            "type": "file",
        },
        {
            "storage": "local",
            "path": "/downloads/Test Show/Test.Show.S01E02.mkv",
            "name": "Test.Show.S01E02.mkv",
            "type": "file",
        },
    ]
    captured = {}

    class FakeTransferChain:
        """
        替代整理入口，验证历史记录恢复后的参数而不操作文件。
        """
        def recommend_episode_format(self, **kwargs):
            """
            记录推荐请求并返回固定集数模板，隔离实际识别。
            """
            captured.update(kwargs)
            return True, "", {"episode_format": "Show.S01E{ep}.mkv"}

    monkeypatch.setattr("app.api.endpoints.transfer.TransferChain", FakeTransferChain)

    resp = recommend_episode_format(
        recommend_item=EpisodeFormatRecommendItem(
            fileitem=selected_fileitems[0],
            fileitems=selected_fileitems,
        ),
        _="token",
    )

    assert resp.success is True
    assert captured["fileitem"].path == selected_fileitems[0]["path"]
    assert [item.path for item in captured["fileitems"]] == [
        item["path"] for item in selected_fileitems
    ]


def test_recommend_episode_format_accepts_fileitems_without_fileitem(monkeypatch):
    """
    只提供多选文件列表时，也能请求集数格式推荐。
    """
    selected_fileitems = [
        {
            "storage": "local",
            "path": "/downloads/Test Show/Test.Show.S01E01.mkv",
            "name": "Test.Show.S01E01.mkv",
            "type": "file",
        },
        {
            "storage": "local",
            "path": "/downloads/Test Show/Test.Show.S01E02.mkv",
            "name": "Test.Show.S01E02.mkv",
            "type": "file",
        },
    ]
    captured = {}

    class FakeTransferChain:
        """
        替代整理入口，验证历史记录恢复后的参数而不操作文件。
        """
        def recommend_episode_format(self, **kwargs):
            """
            记录不含单文件入口的推荐请求，并返回固定集数模板。
            """
            captured.update(kwargs)
            return True, "", {"episode_format": "Show.S01E{ep}.mkv"}

    monkeypatch.setattr("app.api.endpoints.transfer.TransferChain", FakeTransferChain)

    resp = recommend_episode_format(
        recommend_item=EpisodeFormatRecommendItem(
            fileitems=selected_fileitems,
        ),
        _="token",
    )

    assert resp.success is True
    assert captured["fileitem"] is None
    assert [item.path for item in captured["fileitems"]] == [
        item["path"] for item in selected_fileitems
    ]
