"""
测试 SystemUtils.unpack_archive 的标准格式解压与 RAR 外部工具回退。
"""

import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.adapters.system import host
from app.adapters.system.host import SystemUtils


def test_unpack_archive_extracts_zip_with_standard_library(tmp_path: Path):
    """
    非 RAR 压缩包应交给标准库解压。
    """
    archive_file = tmp_path / "sample.zip"
    with zipfile.ZipFile(archive_file, "w") as archive:
        archive.writestr("inner/readme.txt", "hello")
    extract_dir = tmp_path / "out"

    SystemUtils.unpack_archive(archive_file, extract_dir)

    assert (extract_dir / "inner" / "readme.txt").read_text() == "hello"


def test_unpack_archive_rar_falls_back_to_next_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """
    RAR 解压在前一个工具失败或抛错时应依次尝试后续工具，成功即返回。
    """
    archive_file = tmp_path / "sample.rar"
    archive_file.write_bytes(b"rar")
    extract_dir = tmp_path / "out"
    monkeypatch.setattr(host.shutil, "which", lambda name: f"/usr/bin/{name}")
    calls: list[str] = []

    def fake_run(command, **kwargs):
        calls.append(command[0])
        if command[0] == "unar":
            raise OSError("broken")
        if command[0] == "unrar":
            return SimpleNamespace(returncode=1, stderr="", stdout="bad archive")
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr(host.subprocess, "run", fake_run)

    SystemUtils.unpack_archive(archive_file, extract_dir)

    assert calls == ["unar", "unrar", "7z"]
    assert extract_dir.is_dir()


def test_unpack_archive_rar_without_tools_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """
    系统中没有任何 RAR 解压工具时应给出明确错误。
    """
    archive_file = tmp_path / "sample.bin"
    archive_file.write_bytes(b"rar")
    monkeypatch.setattr(host.shutil, "which", lambda name: None)

    with pytest.raises(RuntimeError, match="未找到可用的 RAR 解压工具"):
        SystemUtils.unpack_archive(archive_file, tmp_path / "out", archive_format="rar")


def test_unpack_archive_rar_reports_all_tool_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """
    所有 RAR 解压工具都失败时应汇总每个工具的错误信息。
    """
    archive_file = tmp_path / "sample.rar"
    archive_file.write_bytes(b"rar")
    monkeypatch.setattr(host.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "bsdtar" else None)

    def fake_run(command, **kwargs):
        return SimpleNamespace(returncode=2, stderr="", stdout="")

    monkeypatch.setattr(host.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="bsdtar：返回码 2"):
        SystemUtils.unpack_archive(archive_file, tmp_path / "out")
