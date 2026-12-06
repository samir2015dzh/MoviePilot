"""
整理任务领域对象的共享类型收窄与字典投影。
"""

from typing import Any, Protocol, cast


class _DictionarySerializable(Protocol):
    """
    描述领域对象沿用的字典投影能力。
    """

    def to_dict(self) -> dict[str, Any]:
        """
        返回领域对象的字典投影。

        :return: 领域对象按其既有序列化契约生成的字段字典
        """


def domain_to_dict(value: object) -> dict[str, Any]:
    """
    按领域对象既有 ``to_dict`` 合同生成字典投影。
    """
    return cast(_DictionarySerializable, value).to_dict()
