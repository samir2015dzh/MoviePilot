"""
读取版本说明，并根据配置的 PostgreSQL 数据库与已注册模型自动生成迁移脚本。

本入口调用 Alembic 生成版本文件，不执行生成的升级或降级操作。
"""

from alembic.config import Config as AlembicConfig
from alembic.command import revision as alembic_revision

from app.runtime.config import settings
from app.db.models import load_all_models

# 导入模块，避免建表缺失
load_all_models()

db_version = input("请输入版本号：")
script_location = settings.ROOT_PATH / 'database'
alembic_cfg = AlembicConfig()
alembic_cfg.set_main_option('script_location', str(script_location))
# 关闭 ini 插值：密码中的 % 不应被当成插值语法
alembic_cfg.set_main_option('sqlalchemy.url', settings.DB_POSTGRESQL_URL().replace('%', '%%'))
alembic_revision(alembic_cfg, db_version, True)
