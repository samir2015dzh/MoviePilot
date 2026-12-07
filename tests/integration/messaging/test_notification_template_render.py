#!/usr/bin/env python
# -*- coding:utf-8 -*-
"""
通知模板渲染回归测试。

V3 起通知模板不再硬编码在程序中，默认模板由数据库升级迁移写入
``SystemConfigKey.NotificationTemplates``。本测试验证：

1. V3 迁移会把默认模板一次性写入数据库配置，并覆盖用户旧设置；
2. 带双引号条件的 Jinja 模板（如 ``{% if type == "电视剧" %}``）可正常渲染，
   避免 JSON 序列化转义引号导致下载/入库通知内容为空的历史问题；
3. 模板完全由数据库配置驱动，配置缺失时不渲染、消息保持原样。
"""
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.application.messaging.message import MessageTemplateHelper, TemplateHelper
from app.db.oper.systemconfig import SystemConfigOper
from app.schemas.message import Message
from app.schemas.types import ContentType, SystemConfigKey
from tests.support.database import create_test_engine

ORGANIZE_TEMPLATE = """
{
    'title': '{{ title_year }}{% if season_episode %} {{ season_episode }}{% endif %} 已入库',
    'text': '类型：{{ type }}{% if category %}，类别：{{ category }}{% endif %}'
            '{% if type == "电视剧" and season_episode %}\\n集数：{{ season_episode }}{% endif %}'
            '{% if resource_term %}，质量：{{ resource_term }}{% endif %}'
            '，共{{ file_count }}个文件，大小：{{ total_size }}'
}"""

TV_CONTEXT = {
    "type": "电视剧",
    "title_year": "测试剧集 (2025)",
    "season_episode": "S01E05",
    "category": "国产剧",
    "resource_term": "1080p",
    "file_count": 12,
    "total_size": "1.2 GB",
}


@pytest.fixture()
def notification_templates() -> SystemConfigOper:
    """
    备份并还原通知模板配置，避免测试污染其它用例。
    """
    config_oper = SystemConfigOper()
    original = config_oper.get(SystemConfigKey.NotificationTemplates)
    yield config_oper
    config_oper.set(SystemConfigKey.NotificationTemplates, original)


def test_literal_template_with_quoted_condition_renders_fields() -> None:
    """
    带 ``{% if type == "电视剧" %}`` 双引号条件的模板应能正常渲染，
    条件字段必须出现在渲染结果中。
    """
    rendered = TemplateHelper().render(
        template_content=ORGANIZE_TEMPLATE, **TV_CONTEXT
    )

    assert isinstance(rendered, dict)
    assert rendered["title"] == "测试剧集 (2025) S01E05 已入库"
    assert "集数：S01E05" in rendered["text"]
    assert "类别：国产剧" in rendered["text"]


def test_literal_template_skips_conditional_fields_for_other_type() -> None:
    """
    电影场景下模板中的剧集专属字段不应出现，其它字段正常渲染。
    """
    rendered = TemplateHelper().render(
        template_content=ORGANIZE_TEMPLATE,
        type="电影",
        title_year="测试电影 (2025)",
        category="华语电影",
        resource_term="1080p",
        file_count=1,
        total_size="5 GB",
    )

    assert isinstance(rendered, dict)
    assert rendered["title"] == "测试电影 (2025) 已入库"
    assert "集数" not in rendered["text"]
    assert "类别：华语电影" in rendered["text"]


def test_template_helper_supports_string_cache_keys_and_rejects_invalid_literal() -> None:
    """
    字符串模板缓存应可读回；显式 literal 模板解析失败时应给出明确错误。
    """
    helper = TemplateHelper()
    helper.set_cache_context("template-key", {"title": "Demo"})

    assert helper.get_cache_context("template-key") == {"title": "Demo"}
    assert helper.parse_template_content("{'title':", "literal") is None


def test_message_renders_from_db_config(notification_templates: SystemConfigOper) -> None:
    """
    MessageTemplateHelper 应使用数据库配置的模板渲染消息，
    而不再依赖程序内硬编码模板。
    """
    notification_templates.set(
        SystemConfigKey.NotificationTemplates,
        {"organizeSuccess": ORGANIZE_TEMPLATE},
    )
    message = Message(ctype=ContentType.OrganizeSuccess)

    MessageTemplateHelper.render(message, **TV_CONTEXT)

    assert message.title == "测试剧集 (2025) S01E05 已入库"
    assert "集数：S01E05" in message.text


def test_message_without_template_config_stays_unchanged(
        notification_templates: SystemConfigOper,
) -> None:
    """
    数据库中没有模板配置时消息应保持原样，不应渲染也不应报错。
    """
    notification_templates.set(SystemConfigKey.NotificationTemplates, None)
    message = Message(ctype=ContentType.OrganizeSuccess)

    MessageTemplateHelper.render(message, **TV_CONTEXT)

    assert message.title is None
    assert message.text is None


def test_v3_migration_overwrites_templates_once(monkeypatch) -> None:
    """
    V3 大版本迁移应无条件覆盖用户旧通知模板配置，并写入全部 4 类模板。
    """
    migration_path = (
        Path(__file__).resolve().parents[3]
        / "database" / "versions" / "4dadad1d161a_3_0_0.py"
    )
    spec = importlib.util.spec_from_file_location("v3_migration", migration_path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = create_test_engine()
    metadata = sa.MetaData()
    systemconfig = sa.Table(
        "systemconfig",
        metadata,
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("value", sa.JSON()),
    )
    with engine.begin() as connection:
        metadata.create_all(connection)
        connection.execute(
            systemconfig.insert().values(
                key=SystemConfigKey.NotificationTemplates.value,
                value={"organizeSuccess": "用户自定义模板"},
            )
        )
        context = MigrationContext.configure(connection)
        monkeypatch.setattr(migration, "op", Operations(context))

        migration.upgrade()
        templates = connection.execute(
            sa.select(systemconfig.c.value).where(
                systemconfig.c.key == SystemConfigKey.NotificationTemplates.value
            )
        ).scalar_one()

    assert set(templates.keys()) == {
        "organizeSuccess", "downloadAdded", "subscribeAdded", "subscribeComplete",
    }
    assert templates["organizeSuccess"] != "用户自定义模板"
    assert "{{ title_year }}" in templates["organizeSuccess"]
    assert "{{ title_year }}" in templates["downloadAdded"]
