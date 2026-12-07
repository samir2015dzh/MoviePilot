"""
数据库错误诊断。

把驱动层的错误分类字段（psycopg2 / psycopg / asyncpg 各不相同）提取成统一结构，
并挂到引擎的异常事件上。
"""
from typing import Any, Optional

from sqlalchemy import event
from sqlalchemy.engine import Engine as SQLAlchemyEngine
from sqlalchemy.engine import ExceptionContext

from app.runtime.log import logger


def _database_error_metadata(error: BaseException) -> Optional[dict[str, Any]]:
    """
    提取 PostgreSQL 驱动提供的稳定错误分类字段（SQLSTATE）。
    """
    metadata: dict[str, Any] = {"error_type": type(error).__name__}

    # DBAPI 驱动字段并不共享统一类型，动态读取可同时兼容 psycopg2、psycopg 与 asyncpg。
    sqlstate = getattr(error, "sqlstate", None) or getattr(error, "pgcode", None)
    if not sqlstate:
        sqlstate = getattr(getattr(error, "diag", None), "sqlstate", None)
    if sqlstate:
        metadata["sqlstate"] = sqlstate
        return metadata

    return None


def _log_database_error(exception_context: ExceptionContext) -> None:
    """
    记录非敏感驱动错误码。

    原事务仍向调用方抛错，不在驱动层重放写操作；断连判定保持方言原有逻辑。
    """
    metadata = _database_error_metadata(exception_context.original_exception)
    if not metadata:
        return

    dialect = exception_context.dialect
    fields = {
        "database": dialect.name,
        "driver": dialect.driver,
        **metadata,
    }
    logger.error(
        "数据库驱动异常：" + ", ".join(f"{key}={value}" for key, value in fields.items())
    )


def _register_database_error_logging(engine: SQLAlchemyEngine) -> None:
    """
    为宿主与插件 Engine 注册统一的驱动错误诊断。
    """
    event.listen(engine, "handle_error", _log_database_error)
