"""
导出脚本共用的隔离运行环境、加速后端切换、离线守卫与确定性 JSON 输出。

所有导出都在临时 CONFIG_DIR、站点资源占位和离线守卫下运行，不读取真实配置、数据库或网络。
输出按键排序、固定缩进，元数据只记录 git 提交、工作区状态、解释器与关键依赖版本，不写时间戳。
"""

from __future__ import annotations

import atexit
import importlib.metadata
import ipaddress
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
# 语料结构版本；字段含义变化时递增，Rust 侧据此拒绝不兼容的旧语料。
SCHEMA_VERSION = 1
# 后端名称：python 为关闭 Rust 扩展的纯 Python 参考实现，production 为默认配置下的生产路径。
BACKEND_PYTHON = "python"
BACKEND_PRODUCTION = "production"
BACKENDS = (BACKEND_PYTHON, BACKEND_PRODUCTION)
# 影响识别、过滤和 OpenAPI 结果的依赖，版本写入元数据便于复现。
TRACKED_PACKAGES = (
    "anitopy",
    "fastapi",
    "moviepilot-rust",
    "pydantic",
    "pyparsing",
    "regex",
    "starlette",
)
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "0.0.0.0", "::", ""}


def ensure_project_path() -> None:
    """
    把仓库根目录放到模块搜索路径最前，使脚本可直接以文件路径运行。
    """
    root = str(PROJECT_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)


def prepare_isolated_runtime() -> str | None:
    """
    在导入应用配置前切换到新建的临时配置目录，并安装确定性的站点资源占位。

    进程已导入 ``app.runtime.config`` 时（例如在测试进程中调用）不再改动配置目录，
    由调用方保证已隔离；否则无论外部是否设置了 CONFIG_DIR 都改用新临时目录，退出时删除。

    :return: 本次新建的临时配置目录；沿用已加载配置时返回 None
    """
    ensure_project_path()
    created: str | None = None
    if "app.runtime.config" not in sys.modules:
        created = tempfile.mkdtemp(prefix="mp-rewrite-export-")
        os.environ["CONFIG_DIR"] = created
        atexit.register(shutil.rmtree, created, True)
    from app.testing.bootstrap import ensure_sites_stub

    ensure_sites_stub()
    return created


def configure_recognition_defaults() -> None:
    """
    按生产组合根装配识别与过滤运行时，用户可配置的规则全部取全新安装时的空值。

    与 ``compose_domain_dependencies`` 的识别部分一致：媒体、字幕、音频扩展名来自默认设置，
    加速器使用 Rust 适配器；自定义识别词、制作组、占位符和内容变体规则来源固定返回 None。
    """
    from app.adapters.system import rust as rust_accel
    from app.application.rules import configure_filter_rule_parser
    from app.domain.meta.customization import configure_customization_provider
    from app.domain.meta.releasegroup import configure_release_groups_provider
    from app.domain.meta.runtime import configure_recognition_runtime
    from app.domain.meta.variant import configure_content_variant_provider
    from app.domain.meta.words import configure_custom_words_provider
    from app.domain.metainfo import clear_rust_parse_options_cache

    configure_customization_provider(lambda: None)
    configure_content_variant_provider(lambda: None)
    configure_release_groups_provider(lambda: None)
    configure_custom_words_provider(lambda: None)
    configure_filter_rule_parser(rust_accel)
    configure_recognition_runtime(
        media_extensions_provider=default_media_extensions,
        accelerator=rust_accel,
    )
    clear_rust_parse_options_cache()


def default_media_extensions() -> tuple[str, ...]:
    """
    返回生产组合根使用的媒体、字幕与音频扩展名并集。

    :return: 按设置顺序拼接的扩展名元组
    """
    from app.runtime.settings import get_runtime_setting

    return (
        *get_runtime_setting("RMT_MEDIAEXT"),
        *get_runtime_setting("RMT_SUBEXT"),
        *get_runtime_setting("RMT_AUDIOEXT"),
    )


def rust_status() -> dict[str, Any]:
    """
    返回 Rust 扩展的可用与开关状态，写入元数据说明 production 后端实际含义。

    :return: available、enabled、required 三个布尔值
    """
    from app.adapters.system import rust as rust_accel

    return {
        "available": rust_accel.is_available(),
        "enabled": rust_accel.is_enabled(),
        "required": rust_accel.is_required(),
    }


def _clear_backend_caches() -> None:
    """
    清理依赖 Rust 开关的缓存，避免切换后端后沿用另一后端的探测结果。
    """
    from app.adapters.system import rust as rust_accel
    from app.domain.metainfo import clear_rust_parse_options_cache

    rust_accel.supports_extended_media_ids.cache_clear()
    clear_rust_parse_options_cache()


@contextmanager
def selected_backend(backend: str) -> Iterator[bool]:
    """
    在纯 Python 参考实现与默认生产路径之间切换，退出时恢复。

    python 后端等价于 ``RUST_ACCEL=false``：替换 Rust 适配器的总开关，识别、规则解析和
    种子过滤全部走 Python；production 后端保持当前进程的默认开关。

    :param backend: ``python`` 或 ``production``
    :yields: 该后端下 Rust 扩展是否实际启用
    :raises ValueError: 未知后端名称
    """
    if backend not in BACKENDS:
        raise ValueError(f"未知后端：{backend}")
    from app.adapters.system import rust as rust_accel

    original: Callable[[], bool] = rust_accel.is_enabled
    if backend == BACKEND_PYTHON:
        setattr(rust_accel, "is_enabled", lambda: False)
    _clear_backend_caches()
    try:
        yield bool(rust_accel.is_enabled())
    finally:
        setattr(rust_accel, "is_enabled", original)
        _clear_backend_caches()


def _is_local_host(host: object) -> bool:
    """
    判断 DNS 或套接字目标是否为本机地址。

    :param host: 主机参数，可为文本、字节或 None
    :return: 回环、未指定地址或本地名称为 True
    """
    normalized = host.decode() if isinstance(host, (bytes, bytearray)) else host
    if normalized is None or normalized in _LOCAL_HOSTS:
        return True
    try:
        address = ipaddress.ip_address(str(normalized).split("%", 1)[0])
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


@contextmanager
def offline_guard() -> Iterator[list[str]]:
    """
    拦截非本机 DNS 查询与套接字连接，保证导出过程不访问外网。

    被拦截的尝试会记录并抛出 RuntimeError；即使业务代码吞掉异常，调用方仍可从列表中发现。

    :yields: 被拦截的访问描述列表，正常导出应为空
    """
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    attempts: list[str] = []

    def guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        """
        仅放行本机主机名解析。
        """
        if not _is_local_host(host):
            attempts.append(f"dns:{host!r}")
            raise RuntimeError(f"导出过程禁止访问外网：DNS {host!r}")
        return real_getaddrinfo(host, *args, **kwargs)

    def guarded_connect(sock: socket.socket, address: Any) -> None:
        """
        仅放行本机地址和本地套接字连接。
        """
        host = address[0] if isinstance(address, tuple) and address else None
        if isinstance(address, tuple) and not _is_local_host(host):
            attempts.append(f"connect:{host!r}")
            raise RuntimeError(f"导出过程禁止访问外网：连接 {host!r}")
        real_connect(sock, address)

    setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    setattr(socket.socket, "connect", guarded_connect)
    try:
        yield attempts
    finally:
        setattr(socket, "getaddrinfo", real_getaddrinfo)
        setattr(socket.socket, "connect", real_connect)


def _git_output(*args: str) -> str | None:
    """
    在仓库根目录执行只读 git 命令。

    :param args: git 子命令及参数
    :return: 去除首尾空白的标准输出；git 不可用或失败时返回 None
    """
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()


def git_revision() -> dict[str, Any]:
    """
    返回导出所基于的提交与工作区是否有未提交改动。

    :return: sha 为完整提交号（不可用时为 None），dirty 表示存在已跟踪或未跟踪的改动
    """
    sha = _git_output("rev-parse", "HEAD")
    status = _git_output("status", "--porcelain")
    return {"sha": sha or None, "dirty": bool(status)}


def package_versions() -> dict[str, str | None]:
    """
    返回影响导出结果的关键依赖版本。

    :return: 包名到版本号的映射，未安装为 None
    """
    versions: dict[str, str | None] = {}
    for name in TRACKED_PACKAGES:
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = None
    return versions


def export_metadata(generator: str, **extra: Any) -> dict[str, Any]:
    """
    构造不含时间戳的导出元数据。

    :param generator: 生成脚本的仓库相对路径
    :param extra: 各语料补充的说明字段，原样合并
    :return: 可直接写入 JSON 的元数据
    """
    metadata: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generator": generator,
        "git": git_revision(),
        "python": {
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "gil_disabled": bool(sysconfig.get_config_var("Py_GIL_DISABLED")),
        },
        "packages": package_versions(),
    }
    metadata.update(extra)
    return metadata


def dump_json(payload: Any) -> str:
    """
    按稳定格式序列化，保证同一输入两次导出逐字节相同。

    :param payload: 只含 JSON 基本类型的对象
    :return: 以换行结尾、键排序、两空格缩进的 UTF-8 文本
    """
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def write_json(path: Path, payload: Any) -> int:
    """
    写入稳定格式的 JSON 文件，必要时创建父目录。

    :param path: 目标文件路径
    :param payload: 只含 JSON 基本类型的对象
    :return: 写入的字节数
    """
    text = dump_json(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    path.write_bytes(data)
    return len(data)
