"""
插件数据库句柄：持有引擎与会话工厂。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, scoped_session, sessionmaker

__all__ = ["PluginDatabaseHandle"]


@dataclass(frozen=True, slots=True)
class PluginDatabaseHandle:
    """
    一个插件专属数据库的连接要素。

    引擎是宿主引擎按 ``schema_translate_map`` 派生的外观，句柄不拥有连接池：释放句柄
    只归还会话，dispose 会连累宿主与其它插件仍在使用的同一个连接池。本句柄的会话与连接
    在每个事务开始时把 ``search_path`` 限定到插件 schema 本身，未限定的原生 SQL 因此
    同样解析到插件自己的表，找不到的表名直接报错而不会落到宿主同名表。

    :param plugin_id: 所属插件的物理标识
    :param engine: 绑定插件专属 schema 的同步引擎
    :param session_factory: 为该插件创建独立 Session 的工厂
    :param scoped_session_factory: 为该插件按当前线程复用 Session 的工厂
    :param schema: 插件专属 PostgreSQL schema
    """

    plugin_id: str
    engine: Engine
    session_factory: sessionmaker
    scoped_session_factory: scoped_session
    schema: str

    def session(self) -> Session:
        """
        新建一个绑定本库的会话，提交、回滚与关闭由调用方负责。
        """
        return self.session_factory()

    def scoped_session(self) -> Session:
        """
        取当前线程绑定的会话，同一线程内重复调用复用同一个实例。
        """
        return self.scoped_session_factory()
