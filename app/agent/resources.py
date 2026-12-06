"""
MCP 资源：把仓库内的领域 Skill 与公开文档以只读资源形式提供给外部 Agent。

资源 URI 固定为 ``moviepilot://skills/<相对路径>`` 与 ``moviepilot://docs/<文件名>.md``；
只列出白名单扩展名的普通文件，读取时重新校验路径仍位于对应根目录内，拒绝符号链接
逃逸、隐藏文件与超出大小上限的文件。
"""

from __future__ import annotations

import mimetypes
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from app.runtime.settings import get_runtime_setting

RESOURCE_SCHEME = "moviepilot://"
# 单个资源允许读取的最大字节数。
MAX_RESOURCE_BYTES = 512 * 1024
# Skill 目录中允许作为资源公开的文本扩展名。
_SKILL_EXTENSIONS = frozenset({".md", ".py", ".json", ".yaml", ".yml", ".txt", ".sh", ".toml"})
_MIME_OVERRIDES = {
    ".md": "text/markdown",
    ".py": "text/x-python",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".toml": "application/toml",
    ".sh": "text/x-shellscript",
}


class ResourceNotFoundError(LookupError):
    """
    请求的资源不存在、不在白名单内或超出读取上限。
    """


@dataclass(frozen=True, slots=True)
class McpResource:
    """
    一个可被 MCP 客户端发现的只读资源。

    :param uri: 资源 URI
    :param name: 资源显示名称
    :param description: 资源用途说明
    :param mime_type: 资源 MIME 类型
    :param size: 文件字节数
    """

    uri: str
    name: str
    description: str
    mime_type: str
    size: int

    def to_mcp(self) -> dict[str, object]:
        """
        转换为 MCP ``resources/list`` 条目。

        :return: 包含 uri、name、description、mimeType 与 size 的字典
        """
        return {
            "uri": self.uri,
            "name": self.name,
            "description": self.description,
            "mimeType": self.mime_type,
            "size": self.size,
        }


def _root_path() -> Path:
    """
    返回项目根目录。
    """
    return Path(str(get_runtime_setting("ROOT_PATH"))).resolve()


def _mime_type(path: Path) -> str:
    """
    推断文件 MIME 类型；未知类型按纯文本处理。
    """
    return _MIME_OVERRIDES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "text/plain"


def _is_public_file(path: Path, base: Path) -> bool:
    """
    判断文件是否为可公开的普通文件：位于根目录内、非隐藏、非缓存目录且未超出大小上限。
    """
    try:
        relative = path.relative_to(base)
    except ValueError:
        return False
    if any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
        return False
    if path.is_symlink() or not path.is_file():
        return False
    resolved = path.resolve()
    if not resolved.is_relative_to(base):
        return False
    return resolved.stat().st_size <= MAX_RESOURCE_BYTES


def _skill_description(relative: PurePosixPath) -> str:
    """
    生成 Skill 资源说明。
    """
    skill = relative.parts[0]
    if relative.name == "SKILL.md" and len(relative.parts) == 2:
        return f"领域 Skill「{skill}」的使用说明，调用相关工具前先读取"
    return f"领域 Skill「{skill}」的附属文件"


def list_resources() -> list[McpResource]:
    """
    列出全部可公开的 Skill 与文档资源。

    :return: 按 URI 排序的资源列表
    """
    root = _root_path()
    resources: list[McpResource] = []
    skills_root = root / "skills"
    if skills_root.is_dir():
        for path in sorted(skills_root.rglob("*")):
            if path.suffix.lower() not in _SKILL_EXTENSIONS or not _is_public_file(path, skills_root):
                continue
            relative = PurePosixPath(path.relative_to(skills_root).as_posix())
            resources.append(
                McpResource(
                    uri=f"{RESOURCE_SCHEME}skills/{relative}",
                    name=f"skills/{relative}",
                    description=_skill_description(relative),
                    mime_type=_mime_type(path),
                    size=path.stat().st_size,
                )
            )
    docs_root = root / "docs"
    if docs_root.is_dir():
        for path in sorted(docs_root.glob("*.md")):
            if not _is_public_file(path, docs_root):
                continue
            resources.append(
                McpResource(
                    uri=f"{RESOURCE_SCHEME}docs/{path.name}",
                    name=f"docs/{path.name}",
                    description=f"MoviePilot 文档：{path.stem}",
                    mime_type="text/markdown",
                    size=path.stat().st_size,
                )
            )
    return resources


def _resolve_resource_path(uri: str) -> Path:
    """
    把资源 URI 解析为白名单根目录内的文件路径。

    :param uri: 资源 URI
    :return: 校验通过的文件路径
    :raises ResourceNotFoundError: URI 非法或文件不在白名单内
    """
    if not isinstance(uri, str) or not uri.startswith(RESOURCE_SCHEME):
        raise ResourceNotFoundError("资源不存在")
    relative = PurePosixPath(uri[len(RESOURCE_SCHEME):])
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts) or len(relative.parts) < 2:
        raise ResourceNotFoundError("资源不存在")
    root = _root_path()
    category, rest = relative.parts[0], PurePosixPath(*relative.parts[1:])
    if category == "skills":
        base = root / "skills"
        if rest.suffix.lower() not in _SKILL_EXTENSIONS:
            raise ResourceNotFoundError("资源不存在")
    elif category == "docs":
        base = root / "docs"
        if len(rest.parts) != 1 or rest.suffix != ".md":
            raise ResourceNotFoundError("资源不存在")
    else:
        raise ResourceNotFoundError("资源不存在")
    path = base.joinpath(*rest.parts)
    if not _is_public_file(path, base.resolve()):
        raise ResourceNotFoundError("资源不存在")
    return path


def read_resource(uri: str) -> dict[str, str]:
    """
    读取单个资源的文本内容。

    :param uri: 资源 URI
    :return: MCP ``resources/read`` 的单条 contents 项
    :raises ResourceNotFoundError: 资源不存在或不可公开
    """
    path = _resolve_resource_path(uri)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ResourceNotFoundError("资源不存在") from error
    return {"uri": uri, "mimeType": _mime_type(path), "text": text}


__all__ = [
    "MAX_RESOURCE_BYTES",
    "McpResource",
    "RESOURCE_SCHEME",
    "ResourceNotFoundError",
    "list_resources",
    "read_resource",
]
