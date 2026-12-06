"""
验证界面固定简体中文时的文本资源读取与接口错误消息。
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException

from app.factory import create_app, localized_http_exception_handler
from app.runtime.localization import LocaleHelper
from app.schemas.response import Response
from version import APP_VERSION


def test_locale_catalog_only_ships_simplified_chinese() -> None:
    """
    后端界面文本只随包提供简体中文资源。
    """
    locales_dir = Path(LocaleHelper._CATALOG_PATH).parent

    assert sorted(path.name for path in locales_dir.glob("*.json")) == ["zh-CN.json"]
    assert LocaleHelper.get_current_locale() == "zh-CN"


def test_locale_helper_translates_catalog_key_and_falls_back() -> None:
    """
    翻译键存在时返回简体中文文本，缺失时依次回退默认文本和翻译键。
    """
    assert LocaleHelper.translate("system.modules.DoubanModule.name", default="Douban") == "豆瓣"
    assert LocaleHelper.translate("system.modules.UnknownModule.name", default="新模块") == "新模块"
    assert LocaleHelper.translate("system.modules.UnknownModule.name") == "system.modules.UnknownModule.name"


def test_locale_helper_formats_template_and_keeps_template_on_missing_args() -> None:
    """
    默认文本作为模板时按参数格式化，参数缺失则保留模板原文。
    """
    assert LocaleHelper.translate("missing.key", default="{name} 模块。", name="测试") == "测试 模块。"
    assert LocaleHelper.translate("missing.key", default="{name} 模块。", other="测试") == "{name} 模块。"


def test_response_keeps_chinese_message_without_translation() -> None:
    """
    通用 Response 只清理内部术语，不再按请求语言改写消息。
    """
    response = Response(success=False, message="模块不支持测试")

    assert response.message == "模块不支持测试"
    assert Response(success=True, message=None).message == ""
    assert Response(success=True, message="   ").message == ""
    assert not hasattr(response, "message_i18n")


def test_http_exception_handler_ignores_requested_language() -> None:
    """
    HTTPException 响应统一封装，即使请求声明英文也返回简体中文消息。
    """
    response = asyncio.run(
        localized_http_exception_handler(
            SimpleNamespace(
                query_params={"locale": "en-US"},
                headers={"accept-language": "en-US", "x-moviepilot-locale": "zh-TW"},
                url=SimpleNamespace(path="/api/v1/login/access-token"),
            ),
            HTTPException(status_code=401, detail="用户名或密码错误"),
        )
    )

    assert response.status_code == 401
    assert json.loads(response.body) == {
        "success": False,
        "message": "用户名或密码错误",
        "data": None,
    }


def test_application_docs_use_v1_openapi_and_backend_version() -> None:
    """
    接口文档应展示 v1 地址并使用真实后端版本号；是否开放由 API_DOCS_ENABLE 决定。
    """
    app = create_app()

    assert app.version == APP_VERSION
    assert app.openapi()["info"]["version"] == APP_VERSION
    assert "/api/v1/openapi.json" in {route.path for route in app.routes}
    assert "/api/v2/openapi.json" not in {route.path for route in app.routes}
