"""
本地安装、迁移和 shell 启动入口的隔离审查回归。
"""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import text

from tests.support.database import create_test_engine, temp_database_url

ROOT = Path(__file__).resolve().parents[3]


def _load_script(relative, monkeypatch):
    """
    加载待测脚本，并恢复临时模块登记。
    """
    spec = importlib.util.spec_from_file_location("setup_review_" + Path(relative).stem, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _run_python(source, tmp_path):
    """
    用全新进程和独立配置目录检验正式 CLI 装配。
    """
    environment = {**os.environ, "CONFIG_DIR": str(tmp_path / "config"), "DEBUG": "false",
                   "DB_BACKUP_ENABLE": "false", "SUPERUSER": "review_admin",
                   "SUPERUSER_PASSWORD": "ReviewPassword123!", "API_TOKEN": "review-only-token-123456"}
    return subprocess.run([sys.executable, "-c", source], cwd=ROOT, env=environment,
                          capture_output=True, text=True, timeout=45)


def test_migration_generator_loads_all_canonical_models(tmp_path):
    """
    生成器在全新进程加载完整模型；真实 Alembic 比较不把现有表识别为删除。
    """
    database_url = temp_database_url()
    result = _run_python('''
import runpy
from unittest.mock import patch
from sqlalchemy import create_engine
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from app.db.base import Base
from app.db.models.user import User
engine = create_engine(__DATABASE_URL__)
User.__table__.create(engine)
def check_revision(config, version, autogenerate):
    assert autogenerate is True
    assert "site" in {name.lower() for name in Base.metadata.tables}
    with engine.connect() as connection:
        changes = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    assert not any(change[0] == "remove_table" for change in changes)
with patch("builtins.input", return_value="review-only"), patch("alembic.command.revision", check_revision):
    runpy.run_path("database/gen.py", run_name="__main__")
engine.dispose()
'''.replace("__DATABASE_URL__", repr(database_url)), tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_duplicate_config_migration_never_logs_secret_values(tmp_path, monkeypatch):
    """
    真实迁移仍删除旧重复项，日志仅含键与行号。
    """
    module = _load_script("database/versions/41ef1dd7467c_2_2_2.py", monkeypatch)
    engine = create_test_engine(temp_database_url(str(tmp_path / "migration.db")))
    logger = Mock()
    monkeypatch.setattr(module, "logger", logger)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE SystemConfig (id SERIAL PRIMARY KEY, key TEXT, value TEXT)"))
            connection.execute(text("INSERT INTO SystemConfig VALUES (1, 'Password', 'fixture-secret'), (2, 'Password', 'new-secret')"))
            monkeypatch.setattr(module.op, "get_bind", lambda: connection)
            module.upgrade()
            assert connection.execute(text("SELECT id FROM SystemConfig")).scalars().all() == [2]
        assert "fixture-secret" not in str(logger.mock_calls)
        assert "Password" in str(logger.mock_calls)
    finally:
        engine.dispose()


@pytest.mark.parametrize("has_environment", [False, True])
def test_start_local_help_and_documented_dotvenv(tmp_path, has_environment):
    """
    无环境可查看帮助；uv sync 创建的 .venv 可执行实际启动分支。
    """
    (tmp_path / "scripts").mkdir()
    start = tmp_path / "scripts/start-local.sh"
    start.write_bytes((ROOT / "scripts/start-local.sh").read_bytes())
    cli = tmp_path / "moviepilot"
    cli.write_text("#!/bin/bash\nexit 99\n")
    cli.chmod(0o755)
    if has_environment:
        python = tmp_path / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/bash\nprintf "fixture python %s\\n" "$*"\n')
        python.chmod(0o755)
    result = subprocess.run(["bash", str(start), "backend" if has_environment else "help"],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert ("fixture python -m app.main" if has_environment else "用法") in result.stdout


def test_pending_resource_install_runs_before_workers(tmp_path):
    """
    持久化的站点资源安装清单在启动后台服务前由 root 入口兜底安装。
    """
    config = tmp_path / "config"
    manifest = config / "temp/site-resource-update/install.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("{}")
    control = tmp_path / "control"
    control.mkdir()
    (control / "update.sh").write_text(":\n")
    python = tmp_path / "venv/bin/python3"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/bash\nprintf "APPLIED %s\\n" "$*"\n')
    python.chmod(0o755)
    source = (ROOT / "docker/entrypoint.sh").read_text()
    function = source[source.index("function apply_pending_resource_update_at_startup()"):]
    function = function[:function.index("\n}\n") + 3]
    begin = source.index('RESOURCE_INSTALL_MANIFEST="${CONFIG_DIR}')
    end = source.index('source "${MP_CONTROL_DIR:-/usr/local/lib/moviepilot/control}/browser.sh"', begin)
    script = """
INFO() { :; }
WARN() { echo "$*" >&2; }
render_nginx_config() { :; }
cd() { :; }
""" + function + source[begin:end]
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=5,
                            env={**os.environ, "CONFIG_DIR": str(config), "MP_CONTROL_DIR": str(control),
                                 "VENV_PATH": str(tmp_path / "venv")})
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["APPLIED -m app.cli apply-resource-update"]
