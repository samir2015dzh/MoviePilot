"""
验证导出脚本的确定性输出、元数据、离线守卫与后端切换。
"""

import json
import socket

import pytest

from scripts.rewrite import environment


def test_dump_json_is_sorted_and_byte_stable(tmp_path):
    """
    同一对象无论键插入顺序如何都应得到相同字节，且保留中文、以换行结尾。
    """
    first = environment.dump_json({"b": 1, "a": {"中": [3, 1]}})
    second = environment.dump_json({"a": {"中": [3, 1]}, "b": 1})

    assert first == second
    assert first.endswith("\n")
    assert first.index('"a"') < first.index('"b"')
    assert "中" in first

    target = tmp_path / "nested" / "out.json"
    size = environment.write_json(target, {"b": 1, "a": 2})
    assert size == len(target.read_bytes())
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 2, "b": 1}


def test_export_metadata_records_revision_and_interpreter_without_time(monkeypatch):
    """
    元数据只记录提交、工作区状态、解释器和依赖版本，不包含时间信息。
    """
    outputs = {("rev-parse", "HEAD"): "abc123", ("status", "--porcelain"): ""}
    monkeypatch.setattr(environment, "_git_output", lambda *args: outputs[args])

    metadata = environment.export_metadata("scripts/rewrite/x.py", corpus="demo")

    assert metadata["git"] == {"sha": "abc123", "dirty": False}
    assert metadata["generator"] == "scripts/rewrite/x.py"
    assert metadata["corpus"] == "demo"
    assert metadata["schema_version"] == environment.SCHEMA_VERSION
    assert set(metadata["python"]) == {"version", "implementation", "gil_disabled"}
    assert set(metadata["packages"]) == set(environment.TRACKED_PACKAGES)
    assert not any("time" in key or "date" in key for key in metadata)


def test_git_revision_reports_dirty_and_missing_git(monkeypatch):
    """
    工作区有改动时标记 dirty；git 不可用时 sha 为空。
    """
    monkeypatch.setattr(environment, "_git_output", lambda *args: " M file" if args[0] == "status" else None)

    assert environment.git_revision() == {"sha": None, "dirty": True}


def test_offline_guard_blocks_external_hosts_and_restores_socket():
    """
    非本机 DNS 与连接被拦截并记录，退出后恢复原接口。
    """
    original_getaddrinfo = socket.getaddrinfo
    original_connect = socket.socket.connect

    with environment.offline_guard() as attempts:
        with pytest.raises(RuntimeError, match="禁止访问外网"):
            socket.getaddrinfo("example.com", 443)
        sock = socket.socket()
        try:
            with pytest.raises(RuntimeError, match="禁止访问外网"):
                sock.connect(("203.0.113.1", 80))
        finally:
            sock.close()
        assert environment._is_local_host("127.0.0.1")  # pylint: disable=protected-access
        assert environment._is_local_host(b"localhost")  # pylint: disable=protected-access

    assert attempts == ["dns:'example.com'", "connect:'203.0.113.1'"]
    assert socket.getaddrinfo is original_getaddrinfo
    assert socket.socket.connect is original_connect


def test_selected_backend_switches_rust_and_restores():
    """
    python 后端关闭 Rust 总开关，退出后恢复；未知后端直接报错。
    """
    from app.adapters.system import rust as rust_accel

    original = rust_accel.is_enabled
    with environment.selected_backend(environment.BACKEND_PYTHON) as enabled:
        assert enabled is False
        assert rust_accel.is_enabled() is False
    assert rust_accel.is_enabled is original
    with environment.selected_backend(environment.BACKEND_PRODUCTION) as enabled:
        assert enabled is bool(original())
    with pytest.raises(ValueError, match="未知后端"):
        with environment.selected_backend("other"):
            pass


def test_prepare_isolated_runtime_keeps_loaded_configuration(monkeypatch):
    """
    配置已加载的进程（如测试进程）不应再切换 CONFIG_DIR。
    """
    monkeypatch.setenv("CONFIG_DIR", "/should/stay")

    assert environment.prepare_isolated_runtime() is None
    assert environment.default_media_extensions()
