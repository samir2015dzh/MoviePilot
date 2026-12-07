"""
验证种子文件清单、任务身份与下载文件名的离线解析。
"""

from pathlib import Path
from types import SimpleNamespace

from torrentool.api import Torrent

from app.application.torrent.download import TorrentHelper


def _write_torrent(root: Path, files: dict[str, bytes]) -> Path:
    """
    在临时目录生成包含指定文件的种子，并返回种子文件路径。
    """
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    source = root / next(iter(files)).split("/")[0]
    torrent = Torrent.create_from(source)
    torrent_path = root.parent / f"{root.name}.torrent"
    torrent.to_file(torrent_path)
    return torrent_path


def test_get_torrent_info_reads_folder_and_relative_files(tmp_path: Path):
    """
    多文件种子返回目录名和去掉一级目录的文件清单，缺失或损坏文件返回空结果。
    """
    torrent_path = _write_torrent(
        tmp_path / "pack",
        {"Show/S01E01.mkv": b"a" * 32, "Show/S01E02.mkv": b"b" * 32},
    )
    broken = tmp_path / "broken.torrent"
    broken.write_bytes(b"not a torrent")
    helper = TorrentHelper()

    folder, files = helper.get_torrent_info(torrent_path)

    assert folder == "Show"
    assert sorted(files) == ["S01E01.mkv", "S01E02.mkv"]
    assert helper.get_torrent_info(tmp_path / "missing.torrent") == ("", [])
    assert helper.get_torrent_info(broken) == ("", [])


def test_fileinfo_keeps_paths_outside_torrent_root_and_rejects_empty_content():
    """
    文件一级目录与种子名不同时保留原路径，空内容与磁力链接不解析文件清单。
    """
    torrent = SimpleNamespace(
        name="Pack",
        files=[SimpleNamespace(name="Other/movie.mkv")],
    )

    assert TorrentHelper.get_fileinfo_from_torrent(torrent) == ("Pack", ["Other/movie.mkv"])
    assert TorrentHelper.get_fileinfo_from_torrent(SimpleNamespace(name="x", files=[])) == ("", [])
    helper = TorrentHelper()
    assert helper.get_fileinfo_from_torrent_content(b"") == ("", [])
    assert helper.get_fileinfo_from_torrent_content(b"not a torrent") == ("", [])


def test_get_torrent_hash_reads_magnet_and_torrent_content(tmp_path: Path):
    """
    任务身份从磁力链接 btih 或种子内容读取，无效输入返回空。
    """
    torrent_path = _write_torrent(tmp_path / "single", {"movie.mkv": b"m" * 64})
    content = torrent_path.read_bytes()
    expected = str(Torrent.from_string(content).info_hash).lower()
    info_hash = "A" * 40

    assert TorrentHelper.get_torrent_hash(content) == expected
    assert TorrentHelper.get_torrent_hash(f"magnet:?xt=urn:btih:{info_hash}&dn=x") == info_hash.lower()
    assert TorrentHelper.get_torrent_hash(b"magnet:?xt=urn:btih:short") is None
    assert TorrentHelper.get_torrent_hash(b"not a torrent") is None


def test_get_url_filename_prefers_header_then_url():
    """
    下载文件名优先取响应头，其次取种子地址，空响应返回空字符串。
    """
    with_header = SimpleNamespace(headers={"content-disposition": 'attachment; filename="a%20b.torrent"'})
    without_header = SimpleNamespace(headers={})

    assert TorrentHelper.get_url_filename(None, "https://example.com/x.torrent") == ""
    assert TorrentHelper.get_url_filename(with_header, "") == "a b.torrent"
    assert TorrentHelper.get_url_filename(without_header, "https://example.com/c%20d.torrent") == "c d.torrent"
    assert TorrentHelper.get_url_filename(without_header, "https://example.com/download")
