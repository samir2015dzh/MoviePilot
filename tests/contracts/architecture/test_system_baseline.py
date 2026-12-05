"""
验证 Docker 镜像系统基线：发布声明与镜像构建契约。
"""

import re
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
_BASELINE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _release_declarations() -> dict[str, str]:
    """
    解析 version.py 中的全部单引号常量声明。
    """
    declarations: dict[str, str] = {}
    pattern = re.compile(r"^([A-Z_]+)[ \t]*=[ \t]*'([^']+)'[ \t]*$")
    for line in (ROOT / "version.py").read_text(encoding="utf-8").splitlines():
        match = pattern.match(line)
        if match:
            assert match.group(1) not in declarations
            declarations[match.group(1)] = match.group(2)
    return declarations


def test_release_declares_only_versions_and_valid_image_baseline() -> None:
    """
    发布只声明程序与前端版本；镜像系统基线仅用于构建刷新键，必须是有效日期。
    """
    image_baseline = (ROOT / "docker" / "system-baseline").read_text(encoding="utf-8").strip()

    assert set(_release_declarations()) == {"APP_VERSION", "FRONTEND_VERSION"}
    assert _BASELINE_PATTERN.fullmatch(image_baseline)
    date.fromisoformat(image_baseline)


def test_dockerfile_keeps_system_refresh_and_browser_deps_cache_boundaries() -> None:
    """
    系统刷新层位于虚拟环境之后、--link 载荷之前；浏览器依赖层不再依赖虚拟环境内容。
    """
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    final_stage = dockerfile[dockerfile.index("FROM prepare_browser_deps AS final") :]
    browser_stage = dockerfile[
        dockerfile.index("FROM prepare_package AS prepare_browser_deps") : dockerfile.index(
            "# 准备 Python 环境的公共输入"
        )
    ]

    assert "playwright install-deps chromium" in browser_stage
    assert "${VENV_PATH}" not in browser_stage
    assert "COPY --from=prepare_playwright_requirement" in browser_stage
    assert "--require-hashes" in browser_stage
    assert "playwright install-deps" not in final_stage

    venv_copy = final_stage.index("COPY --from=prepare_venv --chmod=777 ${VENV_PATH} ${VENV_PATH}")
    refresh_arg = final_stage.index('ARG MOVIEPILOT_SYSTEM_REFRESH_ID=""')
    stamp = final_stage.index("COPY docker/system-baseline /etc/moviepilot/system-baseline")
    upgrade = final_stage.index("upgrade; \\")
    first_payload = final_stage.index("COPY --link --from=prepare_frontend")
    assert venv_copy < refresh_arg < stamp < upgrade < first_payload
    # 刷新键之后只能是不继承父层的 --link 载荷，避免每周刷新连带重建其他层。
    tail = final_stage[upgrade:]
    assert "\nRUN " not in tail
    assert all(
        line.startswith("COPY --link")
        for line in tail.splitlines()
        if line.startswith("COPY ")
    )
