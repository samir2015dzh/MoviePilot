"""
用户短事务写入的测试作用域；不注册测试用例。
"""

from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import sessionmaker

from app.db.models.passkey import PassKey
from app.db.models.user import User
from app.db.models.userconfig import UserConfig
from tests.support.database import create_async_test_engine, create_test_engine, temp_database_url


@asynccontextmanager
async def _user_write_context(database_path):
    """
    创建包含用户聚合表的异步请求会话。
    """
    engine = create_async_test_engine(temp_database_url(database_path))
    sync_engine = create_test_engine(temp_database_url(database_path))
    sync_factory = sessionmaker(bind=sync_engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(User.__table__.create)
        await connection.run_sync(UserConfig.__table__.create)
        await connection.run_sync(PassKey.__table__.create)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session, sync_factory
    finally:
        await engine.dispose()
        sync_engine.dispose()
