"""
本地开发、审查工具和技能脚本的隔离回归。
"""

import ast
import json
import sys
from argparse import Namespace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.architecture import baseline, coverage_ratchet
from scripts.perf import moviepilot_docker_ab as perf
from tests.support.database import create_test_engine, temp_database_url
from tests.support.tooling.scripts import (
    _load_script,
)


def test_coverage_write_snapshot_is_internally_consistent(tmp_path, monkeypatch) -> None:
    """
    相同比例但语句数变化的合法更新，逐文件与汇总必须使用同一份当前计数。
    """
    path = tmp_path / "baseline.json"
    report = tmp_path / "coverage.json"
    path.write_text(json.dumps(coverage_ratchet._snapshot_from_files({"app/demo.py": coverage_ratchet._metric(10, 8)})))
    report.write_text(json.dumps({"files": {"app/demo.py": {"summary": {"num_statements": 20, "covered_lines": 16}}}}))
    monkeypatch.setattr(sys, "argv", ["coverage", "--write", "--report", str(report), "--baseline", str(path)])
    assert coverage_ratchet.main() == 0
    written = json.loads(path.read_text())
    assert coverage_ratchet.validate_coverage(written) == []
    assert written["files"]["app/demo.py"]["statements"] == 20


@pytest.mark.parametrize("guard", ["TYPE_CHECKING", "typing.TYPE_CHECKING"])
def test_type_checking_else_imports_are_runtime_dependencies(tmp_path, guard) -> None:
    """
    仅类型分支排除，else 内实际运行的依赖仍纳入架构检查。
    """
    file = tmp_path / "branch.py"
    file.write_text(f"if {guard}:\n    from app.adapters.system.host import SystemUtils\nelse:\n    from app.adapters.network.http import RequestUtils\n")
    imports = list(baseline.iter_runtime_import_nodes(ast.parse(file.read_text())))
    assert [node.module for node in imports] == ["app.adapters.network.http"]


def test_perf_container_reads_config_labels() -> None:
    """
    同 campaign 容器的 Docker inspect 标签位于 Config 下，可受控复用。
    """
    container = SimpleNamespace(name="isolated-review", attrs={"Config": {"Labels": {perf.CAMPAIGN_LABEL: "review"}}})
    perf.assert_owned(container, Namespace(campaign="review"), "container")


def test_perf_samples_reach_postgresql_through_the_sidecar_namespace(monkeypatch) -> None:
    """
    A/B 样本的数据库是同网络命名空间的一次性 PostgreSQL 边车，主程序经回环地址连库。
    """
    sidecar = Mock(id="sidecar-id")
    sidecar.exec_run.return_value = SimpleNamespace(exit_code=0)
    sidecar.reload.return_value = None
    sidecar.status = "running"
    containers = Mock()
    containers.get.side_effect = perf.docker.errors.NotFound("absent")
    containers.run.return_value = sidecar
    client = SimpleNamespace(containers=containers)
    args = Namespace(
        campaign="review",
        postgres_image="postgres:16",
        ready_timeout=5,
        cpus=1.0,
        memory="1g",
    )

    database = perf.start_database_container(
        client,
        args,
        name="review-postgres",
        role="sample-database",
        data_volume="review-database",
        network_name="review-internal",
    )
    perf.create_app_container(
        client,
        args,
        image="moviepilot:after",
        name="review-app",
        role="sample",
        config_volume="review-config",
        browser_volume="review-browser",
        database_container=database,
        output_dir=None,
    )

    run_kwargs = containers.run.call_args.kwargs
    assert containers.run.call_args.args == ("postgres:16",)
    assert run_kwargs["network"] == "review-internal"
    assert run_kwargs["volumes"] == {"review-database": {"bind": perf.POSTGRES_DATA_DIR, "mode": "rw"}}
    assert sidecar.exec_run.call_args.args[0][0] == "pg_isready"
    assert run_kwargs["environment"]["POSTGRES_HOST_AUTH_METHOD"] == "trust"
    assert "POSTGRES_PASSWORD" not in run_kwargs["environment"]
    app_kwargs = containers.create.call_args.kwargs
    assert app_kwargs["network_mode"] == "container:sidecar-id"
    assert "network" not in app_kwargs
    assert app_kwargs["environment"]["DB_POSTGRESQL_HOST"] == "127.0.0.1"
    assert "DB_TYPE" not in app_kwargs["environment"]


def test_database_skill_script_only_connects_to_postgresql(monkeypatch) -> None:
    """
    数据库技能脚本只按 PostgreSQL 配置建引擎，动作合同只声明 postgresql。
    """
    module = _load_script("skills/database-operation/scripts/mp-db.py", monkeypatch)
    settings = SimpleNamespace(
        DB_POSTGRESQL_URL=lambda: "postgresql://moviepilot:secret@db:5432/moviepilot",
        DB_POOL_PRE_PING=True,
        DB_POOL_RECYCLE=300,
    )
    monkeypatch.setattr(module, "_load_settings", lambda: settings)

    engine = module._build_engine()
    try:
        assert engine.dialect.name == "postgresql"
        assert engine.url.host == "db"
    finally:
        engine.dispose()
    assert module.ACTIONS["tables"].to_dict("tables")["providers"] == ["postgresql"]


@pytest.mark.parametrize("sql", ["SELECT 'update' AS action", "SELECT 'chapter; title' AS title",
                                 "SELECT 1 /* update; ignored */", "SELECT 'it''s delete' AS text"])
def test_readonly_sql_ignores_literals_and_comments(monkeypatch, sql) -> None:
    """
    字符串和注释内的写关键词或分号不能提高普通查询所需权限。
    """
    module = _load_script("skills/database-operation/scripts/mp-db.py", monkeypatch)
    assert module._is_supported_statement(sql, False)


@pytest.mark.parametrize("sql", ["DELETE FROM sample", "WITH removed AS (DELETE FROM sample RETURNING *) SELECT * FROM removed",
                                 "SELECT 1; DELETE FROM sample", "SELECT 'unclosed", "SELECT 1 /* unclosed",
                                 "SELECT 1; SELECT 2", "SELECT 1;;", "/* read */ UPDATE sample SET value=1"])
def test_readonly_sql_still_rejects_writes_or_invalid_statements(monkeypatch, sql):
    """
    忽略字面值后仍拒绝真实写入、多语句及未闭合词法结构。
    """
    module = _load_script("skills/database-operation/scripts/mp-db.py", monkeypatch)
    assert not module._is_supported_statement(sql, False)


def test_readonly_sql_executes_one_real_query_and_rejects_mutation(tmp_path, monkeypatch, capsys):
    """
    实际数据库查询保留字面值并正确终止注释，拒绝写入后数据仍完整。
    """
    module = _load_script("skills/database-operation/scripts/mp-db.py", monkeypatch)
    engine = create_test_engine(temp_database_url(str(tmp_path / "review.db")))
    monkeypatch.setattr(module, "_build_engine", lambda: engine)
    try:
        assert module.run_query("SELECT 'chapter; update' AS title; -- fixture comment") == 0
        assert json.loads(capsys.readouterr().out)["rows"] == [{"title": "chapter; update"}]
        assert module.run_query("CREATE TABLE sample (id INTEGER)") == 1
        assert "require --write" in capsys.readouterr().err
        assert module.run_query("SELECT 1; CREATE TABLE sample (id INTEGER)", allow_write=True) == 1
    finally:
        engine.dispose()


def test_readonly_query_literal_limit_does_not_bypass_row_bound(tmp_path, monkeypatch, capsys):
    """
    字面值与注释内的LIMIT不影响实际查询默认行数限制。
    """
    module = _load_script("skills/database-operation/scripts/mp-db.py", monkeypatch)
    engine = create_test_engine(temp_database_url(str(tmp_path / "bounded.db")))
    monkeypatch.setattr(module, "_build_engine", lambda: engine)
    try:
        assert module.run_query("/* review */ SELECT 'limit 999' AS value UNION ALL SELECT 'second'", limit=1) == 0
        assert json.loads(capsys.readouterr().out)["row_count"] == 1
    finally:
        engine.dispose()
