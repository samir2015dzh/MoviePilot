"""
界面文本资源读取；界面只提供简体中文。
"""

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional


class LocaleHelper:
    """
    后端界面文本辅助器。

    界面固定为简体中文，不再按请求参数、请求头或 Accept-Language 切换语言；
    该类只从 ``app/locales/zh-CN.json`` 按点分隔键读取展示文本。
    """

    DEFAULT_LOCALE = "zh-CN"
    _CATALOG_PATH = Path(__file__).resolve().parents[1] / "locales" / f"{DEFAULT_LOCALE}.json"

    @classmethod
    def get_current_locale(cls) -> str:
        """
        获取界面语言标识。

        :return: 固定返回简体中文 ``zh-CN``
        """
        return cls.DEFAULT_LOCALE

    @classmethod
    def translate(
            cls,
            key: str,
            default: Optional[str] = None,
            **kwargs: Any,
    ) -> str:
        """
        按翻译键读取简体中文界面文本。

        :param key: 点分隔翻译键
        :param default: 文本缺失时返回的默认文本；未传入时返回翻译键
        :param kwargs: 字符串格式化参数
        :return: 格式化后的界面文本
        """
        template = cls._lookup(cls._load_catalog(), key)
        if template is None:
            template = default or key
        return cls._format(template, kwargs)

    @staticmethod
    @lru_cache(maxsize=1)
    def _load_catalog() -> dict[str, object]:
        """
        加载并缓存简体中文文本表，文件缺失或损坏时返回空表。
        """
        try:
            with LocaleHelper._CATALOG_PATH.open("r", encoding="utf-8") as file:
                catalog: dict[str, object] = json.load(file)
                return catalog
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _lookup(catalog: dict[str, object], key: str) -> Optional[str]:
        """
        按点分隔键从结构化文本表中查找文本。
        """
        current: Any = catalog
        for part in key.split("."):
            if not isinstance(current, dict) or part not in current:
                return None
            current = current[part]
        return current if isinstance(current, str) else None

    @staticmethod
    def _format(template: str, kwargs: dict[str, Any]) -> str:
        """
        格式化文本模板，参数缺失时保留模板原文。
        """
        if not kwargs:
            return template
        try:
            return template.format(**kwargs)
        except (KeyError, AttributeError, IndexError):
            return template
