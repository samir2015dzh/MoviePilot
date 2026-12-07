"""
测试用 PostgreSQL 临时库的创建、配置与回收。

测试统一连接一个可建库的 PostgreSQL 实例，管理连接串由环境变量
``MOVIEPILOT_TEST_PG_URL`` 提供（例如 ``postgresql://postgres@127.0.0.1:5432/postgres``，
账号需要 CREATEDB 权限）。未设置时立即报错，不会静默跳过或退回其他数据库。

每个测试进程创建一个主库供宿主引擎使用；需要独立空库的用例再按需创建临时库。库名由
前缀、进程号和随机后缀组成，多个分片进程并行时互不干扰；前缀可用
``MOVIEPILOT_TEST_PG_PREFIX`` 覆盖，便于在共享实例上识别和清理。本模块导入时只依赖
标准库，SQLAlchemy 在首次建库时才导入，调用方仍可在导入应用配置前完成装配。
"""
from __future__ import annotations

import atexit
import os
import re
import secrets
import threading
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from sqlalchemy.engine import URL, Engine

TEST_DATABASE_URL_ENV = "MOVIEPILOT_TEST_PG_URL"
TEST_DATABASE_PREFIX_ENV = "MOVIEPILOT_TEST_PG_PREFIX"
DEFAULT_DATABASE_PREFIX = "mptest"
# PostgreSQL 标识符上限 63 字节；前缀过长会被截断成另一个库名，这里提前拒绝。
_MAX_PREFIX_LENGTH = 24
_PREFIX_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")

_admin_engine: Optional[Engine] = None
_admin_lock = threading.Lock()
# 本进程创建、尚未删除的库名；进程退出时兜底删除。
_created_databases: set[str] = set()
_process_database: Optional[str] = None


class TestDatabaseUnavailable(RuntimeError):
    """
    测试 PostgreSQL 未配置或无法建库。
    """

    __test__ = False


def admin_url() -> URL:
    """
    读取并解析测试 PostgreSQL 管理连接串。

    :raises TestDatabaseUnavailable: 环境变量未设置或不是 PostgreSQL 连接串
    :return: 管理连接的 SQLAlchemy URL
    """
    from sqlalchemy.engine import make_url

    raw = os.environ.get(TEST_DATABASE_URL_ENV, "").strip()
    if not raw:
        raise TestDatabaseUnavailable(
            f"测试需要 PostgreSQL：请设置环境变量 {TEST_DATABASE_URL_ENV}，"
            "例如 postgresql://postgres@127.0.0.1:5432/postgres（账号需有 CREATEDB 权限）"
        )
    url = make_url(raw)
    if url.get_backend_name() != "postgresql":
        raise TestDatabaseUnavailable(f"{TEST_DATABASE_URL_ENV} 必须指向 PostgreSQL，当前为 {url.get_backend_name()}")
    return url


def _database_prefix() -> str:
    """
    读取并校验测试库名前缀。
    """
    prefix = os.environ.get(TEST_DATABASE_PREFIX_ENV, "").strip() or DEFAULT_DATABASE_PREFIX
    if len(prefix) > _MAX_PREFIX_LENGTH or not _PREFIX_PATTERN.match(prefix):
        raise TestDatabaseUnavailable(
            f"{TEST_DATABASE_PREFIX_ENV} 只能包含小写字母、数字和下划线，以字母开头且不超过 {_MAX_PREFIX_LENGTH} 个字符"
        )
    return prefix


def _get_admin_engine() -> Engine:
    """
    获取进程内唯一的自动提交管理引擎，用于建库与删库。
    """
    global _admin_engine
    if _admin_engine is None:
        with _admin_lock:
            if _admin_engine is None:
                from sqlalchemy import NullPool, create_engine

                _admin_engine = create_engine(admin_url(), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    return _admin_engine


def database_url(name: str, driver: Optional[str] = None) -> URL:
    """
    生成指向指定测试库的连接串。

    :param name: 库名
    :param driver: 驱动名，如 asyncpg、psycopg；留空沿用管理连接串的驱动
    :return: 指向该库的 SQLAlchemy URL
    """
    url = admin_url().set(database=name)
    if driver:
        url = url.set(drivername=f"postgresql+{driver}")
    return url


def create_database(label: str = "tmp") -> str:
    """
    创建一个空的测试库。

    :param label: 便于排查的短标签，只保留小写字母与数字
    :raises TestDatabaseUnavailable: 管理连接不可用或建库失败
    :return: 新库名
    """
    from sqlalchemy import text

    tag = re.sub(r"[^a-z0-9]", "", label.lower())[:10] or "tmp"
    name = f"{_database_prefix()}_{os.getpid()}_{tag}_{secrets.token_hex(4)}"
    try:
        with _get_admin_engine().connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
    except TestDatabaseUnavailable:
        raise
    except Exception as error:
        raise TestDatabaseUnavailable(f"无法在测试 PostgreSQL 上创建数据库 {name}：{error}") from error
    _created_databases.add(name)
    return name


def drop_database(name: str) -> None:
    """
    强制断开残留连接后删除测试库，库不存在时忽略。

    :param name: 由 create_database 创建的库名
    """
    from sqlalchemy import text

    with _get_admin_engine().connect() as connection:
        connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    _created_databases.discard(name)


def configure_process_database() -> str:
    """
    为当前测试进程创建主库，并把宿主数据库配置指向它。

    必须早于 app.runtime.config 的首次导入：配置对象在导入时读取环境变量。重复调用返回
    首次创建的库名。进程退出时删除本进程创建的全部测试库。

    :raises TestDatabaseUnavailable: 未配置测试 PostgreSQL 或建库失败
    :return: 主库名
    """
    global _process_database
    if _process_database is not None:
        return _process_database
    url = admin_url()
    name = create_database("main")
    host = url.host or str(url.query.get("host") or "")
    port = url.port or url.query.get("port") or ""
    os.environ["DB_POSTGRESQL_HOST"] = host
    os.environ["DB_POSTGRESQL_PORT"] = str(port)
    os.environ["DB_POSTGRESQL_DATABASE"] = name
    os.environ["DB_POSTGRESQL_USERNAME"] = url.username or ""
    os.environ["DB_POSTGRESQL_PASSWORD"] = url.password or ""
    os.environ["DB_TYPE"] = "postgresql"
    _process_database = name
    atexit.register(_drop_created_databases)
    return name


def _drop_created_databases() -> None:
    """
    进程退出时先释放宿主连接池，再尽力删除本进程创建的测试库。
    """
    import sys

    engine_module = sys.modules.get("app.db.engine")
    for getter in ("peek_sync_engine", "peek_async_engine"):
        peek = getattr(engine_module, getter, None)
        engine = peek() if peek is not None else None
        if engine is None:
            continue
        try:
            sync_engine = getattr(engine, "sync_engine", engine)
            sync_engine.dispose(close=getter == "peek_sync_engine")
        except Exception:
            pass
    for name in sorted(_created_databases):
        try:
            drop_database(name)
        except Exception:
            pass
    if _admin_engine is not None:
        _admin_engine.dispose()
