"""
测试用独立 PostgreSQL 库与引擎。

``create_test_engine`` / ``create_async_test_engine`` 为当前用例新建一个空库并返回指向它的
引擎；``temporary_database_url`` 只建库返回连接串，供需要同时建同步与异步引擎或交给
Alembic 的用例使用。用例结束时 ``tests/conftest.py`` 的自动夹具会释放这些引擎并删除临时库，
用例无需自行清理；已自行 dispose 的引擎重复释放无副作用。
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import NullPool, create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.testing.database import create_database, database_url, drop_database

# 当前用例创建、等待回收的引擎和库名。
_engines: list[Engine | AsyncEngine] = []
_databases: list[str] = []
# 当前用例按键复用的临时库：键到库名。
_keyed_databases: dict[str, str] = {}


def temporary_database_url(driver: Optional[str] = None, *, label: str = "case") -> str:
    """
    为当前用例创建一个空库并返回连接串，用例结束时自动删除。

    :param driver: 驱动名，如 asyncpg；留空使用管理连接串的同步驱动
    :param label: 便于排查残留库的短标签
    :return: 含密码的完整连接串
    """
    name = create_database(label)
    _databases.append(name)
    return database_url(name, driver).render_as_string(hide_password=False)


def temp_database_url(key: object = None, driver: Optional[str] = None) -> str:
    """
    按键取得当前用例的临时库连接串，同一用例内相同键指向同一个库。

    用于替代按文件路径区分的 SQLite 库：同一路径先后建立同步、异步引擎或在子进程中
    打开时，得到的是同一个 PostgreSQL 库。键为 None 时每次新建。

    :param key: 区分库的键，通常是原先的库文件路径
    :param driver: 驱动名，如 asyncpg；留空使用管理连接串的同步驱动
    :return: 含密码的完整连接串
    """
    if key is None:
        return temporary_database_url(driver)
    marker = str(key)
    name = _keyed_databases.get(marker)
    if name is None:
        name = create_database("case")
        _databases.append(name)
        _keyed_databases[marker] = name
    return database_url(name, driver).render_as_string(hide_password=False)


def temp_database_parameters() -> tuple[str, str, str, str, str]:
    """
    为当前用例创建空库，并按驱动直连所需的离散参数返回连接信息。

    :return: 主机、端口、库名、用户名、密码；端口缺省为 5432
    """
    from sqlalchemy.engine import make_url

    url = make_url(temporary_database_url())
    host = url.host or str(url.query.get("host") or "")
    return host, str(url.port or 5432), url.database or "", url.username or "", url.password or ""


def same_database_url(url: str, driver: Optional[str] = None) -> str:
    """
    把已有测试库连接串换成另一驱动，用于对同一个库同时建立同步与异步引擎。

    :param url: temporary_database_url 返回的连接串
    :param driver: 目标驱动名；留空换回管理连接串的同步驱动
    :return: 指向同一库的连接串
    """
    from sqlalchemy.engine import make_url

    name = make_url(url).database
    assert name, "连接串缺少库名"
    return database_url(name, driver).render_as_string(hide_password=False)


def track_engine(engine: Engine | AsyncEngine) -> Engine | AsyncEngine:
    """
    登记用例自行创建的引擎，用例结束时一并释放。

    :param engine: 指向临时库的同步或异步引擎
    :return: 原引擎
    """
    _engines.append(engine)
    return engine


def create_test_engine(url: Optional[str] = None, **kwargs: Any) -> Engine:
    """
    创建指向当前用例临时库的同步引擎。

    :param url: 已有临时库连接串；留空时新建一个空库
    :param kwargs: 透传给 create_engine 的参数
    :return: 同步引擎
    """
    engine = create_engine(url or temporary_database_url(), **kwargs)
    _engines.append(engine)
    return engine


def create_async_test_engine(url: Optional[str] = None, **kwargs: Any) -> AsyncEngine:
    """
    创建指向当前用例临时库的 asyncpg 异步引擎。

    默认不池化：同一用例常在多个 ``asyncio.run`` 间复用引擎，asyncpg 连接不能跨事件循环复用。

    :param url: 已有临时库连接串（任意驱动）；留空时新建一个空库
    :param kwargs: 透传给 create_async_engine 的参数
    :return: 异步引擎
    """
    target = same_database_url(url, "asyncpg") if url else temporary_database_url("asyncpg")
    kwargs.setdefault("poolclass", NullPool)
    engine = create_async_engine(target, **kwargs)
    _engines.append(engine)
    return engine


def sync_identity_sequences(bind: Engine | Connection) -> None:
    """
    把当前库所有自增序列推进到对应表现有最大主键之后。

    用例以显式主键写入种子数据后调用，避免后续不带主键的插入从 1 开始与种子冲突；
    SQLite 会按现有最大 rowid 自动续号，PostgreSQL 序列不会。

    :param bind: 指向测试库的同步引擎或连接
    """
    statement = text(
        """
        SELECT c.relname AS table_name, a.attname AS column_name,
               pg_get_serial_sequence(quote_ident(c.relname), a.attname) AS sequence_name
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = current_schema() AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped
          AND pg_get_serial_sequence(quote_ident(c.relname), a.attname) IS NOT NULL
        """
    )

    def apply(connection: Connection) -> None:
        for table_name, column_name, sequence_name in connection.execute(statement).all():
            connection.execute(
                text(
                    f'SELECT setval(:sequence, COALESCE((SELECT MAX("{column_name}") FROM "{table_name}"), 0) + 1, false)'
                ),
                {"sequence": sequence_name},
            )

    if isinstance(bind, Connection):
        apply(bind)
    else:
        with bind.begin() as connection:
            apply(connection)


def explicit_indexes(inspector: Any, table: str) -> list[dict[str, Any]]:
    """
    返回表上显式创建的索引，排除 PostgreSQL 为唯一约束自动生成的同名索引。

    :param inspector: SQLAlchemy Inspector
    :param table: 表名
    :return: 与 Inspector.get_indexes 同结构的索引列表
    """
    return [item for item in inspector.get_indexes(table) if "duplicates_constraint" not in item]


def release_test_databases() -> None:
    """
    释放本用例登记的引擎并删除临时库；由 conftest 的自动夹具在每个用例后调用。
    """
    while _engines:
        engine = _engines.pop()
        try:
            if isinstance(engine, AsyncEngine):
                # 异步连接绑定在已结束的事件循环上，只丢弃连接池，由删库断开服务端连接。
                engine.sync_engine.dispose(close=False)
            else:
                engine.dispose()
        except Exception:
            pass
    _keyed_databases.clear()
    errors = []
    while _databases:
        name = _databases.pop()
        try:
            drop_database(name)
        except Exception as error:
            errors.append(f"{name}: {error}")
    if errors:
        raise RuntimeError("删除测试临时库失败：" + "; ".join(errors))
