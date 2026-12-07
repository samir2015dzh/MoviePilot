#!/usr/bin/env python3
"""
数据库结构基线：比较「全新安装」与「老库升级」两条路径得到的 PostgreSQL 结构，导出规范化基线。

供 Rust 重写定 sqlx ``0001_baseline.sql`` 使用，也供所有者在生产库副本上自查。

子命令：

- ``compare``：在一个可建库的实例上建临时库，分别走
  1. 全新安装：应用真实启动路径 ``prepare_database()``（空库上先 ``create_all``，再从头执行整条
     Alembic 链），随后 ``verify_database_revision()``；
  2. 只跑迁移链：空库直接 ``alembic upgrade head``。应用没有这条路径，最早的迁移假定表已由
     ``create_all`` 建好，所以它通常会失败；结果只作记录，不计入退出码；
  3. 老库升级：用 ``--template`` 指定的模板库复制出临时库，再按应用真实路径升级到 head。
  每条路径 ``pg_dump --schema-only`` 后规范化，以全新安装为参照逐对比较；再对每个库做 ORM 元数据
  与库结构的 ``compare_metadata`` 检查；最后把全新安装的结构写成 ``baseline.sql``，回放到新临时库
  再导出一次，确认基线可执行且与参照一致。临时库用完即删（``--keep`` 保留）。
- ``dump``：只读导出一个现有库的结构（只运行 ``pg_dump`` 和只读查询），可用 ``--against`` 与基线
  文件比较，``--drift`` 追加只读的 ORM 元数据检查。

连接串里的密码只经环境变量传给 ``pg_dump``/``psql`` 和子进程，不出现在命令行参数里；更推荐用
``PGPASSWORD`` 或 ``~/.pgpass`` 提供密码，连接串里不写。
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# 子进程结果行的前缀，用来和应用日志区分开。
RESULT_MARKER = "SCHEMA_BASELINE_RESULT "
# 与测试库前缀同一规则：PostgreSQL 标识符上限 63 字节，前缀过长会被截断成另一个库名。
_MAX_PREFIX_LENGTH = 24
_PREFIX_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
_TEMPLATE_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TOC_HEADER = re.compile(
    r"^-- Name: (?P<name>.*); Type: (?P<type>[A-Z ]+); Schema: (?P<schema>[^;]*); Owner: (?P<owner>.*)$"
)
# pg_dump 输出里与结构无关、随版本或会话变化的行。
_NOISE_LINE = re.compile(
    r"^(?:\\restrict |\\unrestrict |SET |SELECT pg_catalog\.set_config\()"
)
_OWNER_STATEMENT = re.compile(r"^ALTER .* OWNER TO .*;$")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")

PATH_FRESH = "fresh"
PATH_ALEMBIC_ONLY = "alembic-only"


# ---------------------------------------------------------------------------
# pg_dump 文本解析与规范化
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SchemaObject:
    """
    pg_dump 目录里的一个对象：类型、所在 schema、名称和去掉噪声后的语句。
    """

    type: str
    schema: str
    name: str
    body: str

    @property
    def key(self) -> str:
        """
        对象的比较键，类型在前，便于按类型分组阅读。
        """
        return f"{self.type} {self.schema}.{self.name}"


def _clean_body(lines: Iterable[str]) -> str:
    """
    去掉注释、空行、会话设置和属主语句，保留结构语句原文。
    """
    kept = []
    for line in lines:
        stripped = line.rstrip()
        if not stripped or stripped.startswith("--"):
            continue
        if _NOISE_LINE.match(stripped) or _OWNER_STATEMENT.match(stripped):
            continue
        kept.append(stripped)
    return "\n".join(kept)


def _is_builtin_public_schema(object_type: str, name: str) -> bool:
    """
    判断是否是 ``--schema=public`` 时附带导出的 public schema 本身及其注释。

    每个库建好就有 public，回放基线时再建会报错，它的属主和注释也随服务端版本而变，不算应用结构。
    """
    return (object_type, name) in {("SCHEMA", "public"), ("COMMENT", "SCHEMA public")}


def parse_dump(text: str) -> list[SchemaObject]:
    """
    按 pg_dump 的目录注释把纯文本导出拆成对象，保持导出顺序（即可执行的依赖顺序）。

    第一个目录注释之前的版本注释和会话设置全部丢弃；public schema 本身及其注释不算应用结构，
    一并丢弃；同名对象按出现次序加序号区分。

    :param text: ``pg_dump --schema-only`` 的纯文本输出，或本脚本写出的 baseline.sql
    :return: 对象列表
    """
    objects: list[SchemaObject] = []
    header: Optional[re.Match[str]] = None
    body: list[str] = []
    seen: dict[tuple[str, str, str], int] = {}

    def flush() -> None:
        if header is None:
            return
        cleaned = _clean_body(body)
        if not cleaned or _is_builtin_public_schema(header["type"], header["name"]):
            return
        identity = (header["type"], header["schema"], header["name"])
        count = seen.get(identity, 0)
        seen[identity] = count + 1
        name = header["name"] if count == 0 else f"{header['name']}#{count + 1}"
        objects.append(SchemaObject(type=header["type"], schema=header["schema"], name=name, body=cleaned))

    for line in text.splitlines():
        match = _TOC_HEADER.match(line.rstrip())
        if match:
            flush()
            header = match
            body = []
        elif header is not None:
            body.append(line)
    flush()
    return objects


def _table_parts(body: str) -> Optional[tuple[str, list[str], str]]:
    """
    把 ``CREATE TABLE`` 语句拆成首行、列与内联约束行、尾部。

    :return: 不是单条建表语句时返回 None
    """
    lines = body.split("\n")
    if len(lines) < 3 or not lines[0].startswith("CREATE TABLE ") or not lines[0].endswith("("):
        return None
    try:
        end = lines.index(");")
    except ValueError:
        return None
    members = [line.strip().rstrip(",") for line in lines[1:end]]
    return lines[0], members, "\n".join(lines[end:])


def table_columns(body: str) -> list[str]:
    """
    返回建表语句里按物理顺序排列的列名（不含内联约束）。
    """
    parts = _table_parts(body)
    if parts is None:
        return []
    return [member.split(" ", 1)[0] for member in parts[1] if not member.startswith("CONSTRAINT ")]


def _sorted_table_body(body: str) -> str:
    """
    把建表语句里的列和内联约束按文本排序，用于忽略列顺序的比较。
    """
    parts = _table_parts(body)
    if parts is None:
        return body
    first, members, tail = parts
    ordered = sorted(members)
    rendered = [f"    {member}," for member in ordered[:-1]] + [f"    {ordered[-1]}"] if ordered else []
    return "\n".join([first, *rendered, tail])


def normalize(objects: Sequence[SchemaObject], *, ignore_column_order: bool = False) -> dict[str, str]:
    """
    把对象列表变成按键排序的「键 → 语句」映射，作为比较单位。

    :param objects: parse_dump 的结果
    :param ignore_column_order: 为真时建表语句的列按名称排序，物理列顺序不再算差异
    :return: 有序映射
    """
    result = {}
    for item in sorted(objects, key=lambda obj: (obj.type, obj.schema, obj.name)):
        body = item.body
        if ignore_column_order and item.type == "TABLE":
            body = _sorted_table_body(body)
        result[item.key] = body
    return result


def render_normalized(normalized: dict[str, str]) -> str:
    """
    把规范化映射写成便于 diff 的文本：每个对象一段，按键排序。
    """
    chunks = [f"-- {key}\n{body}\n" for key, body in normalized.items()]
    return "\n".join(chunks)


def render_baseline(objects: Sequence[SchemaObject], *, revision: Optional[str], source: str) -> str:
    """
    按 pg_dump 的依赖顺序写出可执行的基线 SQL，保留目录注释以便再次解析。

    :param objects: parse_dump 的结果（保持导出顺序）
    :param revision: 该结构对应的 Alembic revision
    :param source: 基线来源说明
    :return: SQL 文本
    """
    lines = [
        "-- MoviePilot PostgreSQL 结构基线（只含结构，不含数据）",
        f"-- Alembic revision: {revision or '未知'}",
        f"-- 来源: {source}",
        "-- 由 scripts/rewrite/schema_baseline.py 生成：已去掉版本注释、会话设置与属主语句，按 pg_dump 依赖顺序排列。",
        "",
    ]
    for item in objects:
        lines.extend([
            "--",
            f"-- Name: {item.name}; Type: {item.type}; Schema: {item.schema}; Owner: -",
            "--",
            "",
            item.body,
            "",
            "",
        ])
    return "\n".join(lines).rstrip("\n") + "\n"


@dataclass
class SchemaDiff:
    """
    两份规范化结构的差异：只在一侧的对象、定义不同的对象和只是列顺序不同的表。
    """

    left: str
    right: str
    only_left: list[str] = field(default_factory=list)
    only_right: list[str] = field(default_factory=list)
    changed: dict[str, str] = field(default_factory=dict)
    column_order: dict[str, tuple[list[str], list[str]]] = field(default_factory=dict)

    @property
    def count(self) -> int:
        """
        计入结论的差异项数；忽略列顺序时列顺序差异只作提示，不计入。
        """
        return len(self.only_left) + len(self.only_right) + len(self.changed)

    def to_json(self) -> dict[str, Any]:
        """
        转成可写入 JSON 报告的字典。
        """
        return {
            "left": self.left,
            "right": self.right,
            "only_left": self.only_left,
            "only_right": self.only_right,
            "changed": self.changed,
            "column_order": {key: {"left": pair[0], "right": pair[1]} for key, pair in self.column_order.items()},
            "count": self.count,
        }


def compare_schemas(
        left_label: str,
        left: Sequence[SchemaObject],
        right_label: str,
        right: Sequence[SchemaObject],
        *,
        ignore_column_order: bool = False,
) -> SchemaDiff:
    """
    逐对象比较两份结构。

    :param ignore_column_order: 为真时只差列顺序的表记为提示，不算差异
    :return: 差异结果，``changed`` 的值是统一 diff 文本
    """
    left_map = normalize(left, ignore_column_order=ignore_column_order)
    right_map = normalize(right, ignore_column_order=ignore_column_order)
    diff = SchemaDiff(left=left_label, right=right_label)
    diff.only_left = [key for key in left_map if key not in right_map]
    diff.only_right = [key for key in right_map if key not in left_map]
    for key in left_map.keys() & right_map.keys():
        if left_map[key] != right_map[key]:
            diff.changed[key] = "\n".join(difflib.unified_diff(
                left_map[key].split("\n"), right_map[key].split("\n"),
                fromfile=left_label, tofile=right_label, lineterm="",
            ))
    diff.changed = dict(sorted(diff.changed.items()))
    left_tables = {item.key: table_columns(item.body) for item in left if item.type == "TABLE"}
    for item in right:
        if item.type != "TABLE" or item.key not in left_tables:
            continue
        left_columns, right_columns = left_tables[item.key], table_columns(item.body)
        if left_columns != right_columns and sorted(left_columns) == sorted(right_columns):
            diff.column_order[item.key] = (left_columns, right_columns)
    diff.column_order = dict(sorted(diff.column_order.items()))
    return diff


# ---------------------------------------------------------------------------
# ORM 元数据偏差的描述
# ---------------------------------------------------------------------------


def _columns_of(element: Any) -> str:
    """
    取索引或约束涉及的列名。
    """
    columns = getattr(element, "columns", None)
    names = [getattr(column, "name", str(column)) for column in (columns or [])]
    return ", ".join(names)


def describe_drift(item: Any) -> str:
    """
    把 ``compare_metadata`` 的一项结果写成一行中文说明。

    ``add_*`` 表示 ORM 有、库里没有；``remove_*`` 表示库里有、ORM 没有；``modify_*`` 表示两边定义不同。

    :param item: 单个差异元组，或 modify 类差异组成的列表
    :return: 说明文字
    """
    if isinstance(item, list):
        return "；".join(describe_drift(part) for part in item)
    if not isinstance(item, tuple) or not item:
        return repr(item)
    operation = item[0]
    where = {"add": "ORM 有、库里没有", "remove": "库里有、ORM 没有"}.get(operation.split("_", 1)[0])
    if operation in {"add_index", "remove_index"}:
        index = item[1]
        table = getattr(getattr(index, "table", None), "name", "?")
        unique = "唯一" if getattr(index, "unique", False) else ""
        return f"{operation}: {unique}索引 {table}.{index.name} ({_columns_of(index)})，{where}"
    if operation in {"add_table", "remove_table"}:
        return f"{operation}: 表 {item[1].name}，{where}"
    if operation in {"add_column", "remove_column"}:
        return f"{operation}: 列 {item[2]}.{item[3].name} {item[3].type}，{where}"
    if operation in {"add_constraint", "remove_constraint", "add_fk", "remove_fk"}:
        constraint = item[1]
        table = getattr(getattr(constraint, "table", None), "name", "?")
        return f"{operation}: 约束 {table}.{constraint.name} ({_columns_of(constraint)})，{where}"
    if operation.startswith("modify_") and len(item) >= 7:
        _, _, table, column, _, database_value, model_value = item[:7]
        return f"{operation}: {table}.{column} 库里是 {database_value!r}，ORM 是 {model_value!r}"
    return repr(item)


# ---------------------------------------------------------------------------
# 连接与外部命令
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """
    一个 PostgreSQL 库的连接参数；密码只经环境变量传给外部命令。
    """

    host: str
    port: str
    user: str
    password: Optional[str]
    database: str

    @classmethod
    def from_url(cls, raw: str) -> Target:
        """
        从 SQLAlchemy/libpq 风格的连接串解析连接参数；Unix 套接字目录可放在 ``?host=`` 里。

        :raises ValueError: 不是 PostgreSQL 连接串或缺少库名
        """
        from sqlalchemy.engine import make_url

        url = make_url(raw)
        if url.get_backend_name() != "postgresql":
            raise ValueError(f"只支持 PostgreSQL 连接串，当前为 {url.get_backend_name()}")
        host = url.host or str(url.query.get("host") or "") or "localhost"
        return cls(
            host=host,
            port=str(url.port or url.query.get("port") or 5432),
            user=url.username or os.environ.get("PGUSER", "postgres"),
            password=url.password if url.password else None,
            database=url.database or "postgres",
        )

    def with_database(self, database: str) -> Target:
        """
        换成同一实例上的另一个库。
        """
        return Target(self.host, self.port, self.user, self.password, database)

    def libpq_args(self) -> list[str]:
        """
        ``pg_dump``/``psql`` 的连接参数，不含密码。
        """
        return ["-h", self.host, "-p", self.port, "-U", self.user, "-d", self.database]

    def libpq_env(self, *, read_only: bool = False) -> dict[str, str]:
        """
        外部命令的环境变量：密码与可选的只读会话设置。
        """
        env = dict(os.environ)
        if self.password is not None:
            env["PGPASSWORD"] = self.password
        if read_only:
            env["PGOPTIONS"] = (env.get("PGOPTIONS", "") + " -c default_transaction_read_only=on").strip()
        return env

    def sqlalchemy_url(self) -> Any:
        """
        同一个库的 SQLAlchemy URL 对象（不渲染成字符串，避免密码进日志）。
        """
        from sqlalchemy.engine import URL

        query = {"host": self.host} if self.host.startswith("/") else {}
        return URL.create(
            "postgresql",
            username=self.user,
            password=self.password,
            host=None if query else self.host,
            port=int(self.port),
            database=self.database,
            query=query,
        )

    def display(self) -> str:
        """
        可写进报告的连接描述，不含密码。
        """
        return f"{self.user}@{self.host}:{self.port}/{self.database}"

    def app_env(self, config_dir: str, *, read_only: bool = False) -> dict[str, str]:
        """
        让应用子进程连到本库的环境变量；配置目录指向一次性临时目录，不读真实配置。
        """
        env = self.libpq_env(read_only=read_only)
        env.pop("PGPASSWORD", None)
        env.update({
            "CONFIG_DIR": config_dir,
            "DB_TYPE": "postgresql",
            "DB_POSTGRESQL_HOST": self.host,
            "DB_POSTGRESQL_PORT": self.port,
            "DB_POSTGRESQL_USERNAME": self.user,
            "DB_POSTGRESQL_PASSWORD": self.password or "",
            "DB_POSTGRESQL_DATABASE": self.database,
            "DB_BACKUP_ENABLE": "false",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": os.pathsep.join(filter(None, [str(PROJECT_ROOT), env.get("PYTHONPATH", "")])),
        })
        return env


def validate_prefix(prefix: str) -> str:
    """
    校验临时库名前缀：小写字母开头，只含小写字母、数字和下划线，不超过 24 个字符。

    :raises ValueError: 前缀不合规
    """
    if len(prefix) > _MAX_PREFIX_LENGTH or not _PREFIX_PATTERN.match(prefix):
        raise ValueError(
            f"库名前缀只能包含小写字母、数字和下划线，以字母开头且不超过 {_MAX_PREFIX_LENGTH} 个字符：{prefix!r}"
        )
    return prefix


def validate_template(name: str) -> str:
    """
    校验模板库名，只接受普通标识符，避免拼进 DDL 时需要转义。

    :raises ValueError: 库名不合规
    """
    if not _TEMPLATE_PATTERN.match(name) or len(name) > 63:
        raise ValueError(f"模板库名只能包含字母、数字和下划线：{name!r}")
    return name


def temporary_database_name(prefix: str, label: str) -> str:
    """
    生成以前缀开头的临时库名，带进程号和随机后缀，避免并行运行冲突。
    """
    tag = re.sub(r"[^a-z0-9]", "", label.lower())[:12] or "tmp"
    return f"{prefix}_sb{os.getpid()}_{tag}_{secrets.token_hex(3)}"


def resolve_pg_tool(name: str, *, server_major: Optional[int], pg_bin: Optional[str]) -> str:
    """
    找 PostgreSQL 客户端程序：先用 ``--pg-bin``，再找与服务端同大版本的
    ``/usr/lib/postgresql/<版本>/bin``，最后找 PATH。

    :raises RuntimeError: 找不到程序
    """
    candidates = []
    if pg_bin:
        candidates.append(Path(pg_bin) / name)
    if server_major:
        candidates.append(Path(f"/usr/lib/postgresql/{server_major}/bin") / name)
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which(name)
    if found:
        return found
    raise RuntimeError(f"找不到 {name}，请用 --pg-bin 指定 PostgreSQL 客户端目录")


def tool_version(path: str) -> str:
    """
    读取客户端程序的版本串。
    """
    result = subprocess.run([path, "--version"], capture_output=True, text=True, check=False)
    return result.stdout.strip() or result.stderr.strip()


def pg_dump_schema(
        target: Target,
        pg_dump: str,
        *,
        schemas: Sequence[str],
) -> str:
    """
    只读导出库结构：``pg_dump --schema-only``，不带属主、权限和表空间。

    :raises RuntimeError: pg_dump 失败
    """
    command = [
        pg_dump, "--schema-only", "--no-owner", "--no-privileges", "--no-tablespaces",
        *[f"--schema={schema}" for schema in schemas],
        *target.libpq_args(),
    ]
    result = subprocess.run(
        command, capture_output=True, text=True, check=False, env=target.libpq_env(read_only=True),
    )
    if result.returncode:
        raise RuntimeError(f"pg_dump 导出 {target.display()} 失败：{result.stderr.strip()}")
    return result.stdout


def run_psql_file(target: Target, psql: str, path: Path) -> None:
    """
    用 psql 执行一个 SQL 文件，遇错即停。

    :raises RuntimeError: 执行失败
    """
    command = [psql, "-X", "-q", "-v", "ON_ERROR_STOP=1", *target.libpq_args(), "-f", str(path)]
    result = subprocess.run(command, capture_output=True, text=True, check=False, env=target.libpq_env())
    if result.returncode:
        raise RuntimeError(f"psql 执行 {path.name} 失败：{result.stderr.strip()}")


class Instance:
    """
    管理连接：查询服务端版本与 Alembic revision，创建和删除以前缀开头的临时库。
    """

    def __init__(self, admin: Target, prefix: str, *, keep: bool = False) -> None:
        """
        :param admin: 管理库连接参数，账号需要 CREATEDB 权限
        :param prefix: 临时库名前缀；只会删除本对象创建的库
        :param keep: 为真时结束后保留临时库，便于排查
        """
        from sqlalchemy import NullPool, create_engine

        self.admin = admin
        self.prefix = validate_prefix(prefix)
        self.keep = keep
        self.created: list[str] = []
        self._engine = create_engine(admin.sqlalchemy_url(), isolation_level="AUTOCOMMIT", poolclass=NullPool)

    def create(self, label: str, *, template: Optional[str] = None) -> Target:
        """
        新建临时库；给出模板时用 ``CREATE DATABASE ... TEMPLATE`` 复制，模板库本身不被修改。
        """
        from sqlalchemy import text

        name = temporary_database_name(self.prefix, label)
        statement = f'CREATE DATABASE "{name}"'
        if template:
            statement += f' TEMPLATE "{validate_template(template)}"'
        with self._engine.connect() as connection:
            connection.execute(text(statement))
        self.created.append(name)
        return self.admin.with_database(name)

    def drop_all(self) -> list[str]:
        """
        删除本对象创建的全部临时库，返回删除失败的说明。
        """
        from sqlalchemy import text

        errors = []
        while self.created:
            name = self.created.pop()
            if not name.startswith(f"{self.prefix}_"):
                errors.append(f"{name}: 不是本次前缀，拒绝删除")
                continue
            try:
                with self._engine.connect() as connection:
                    connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            except Exception as error:  # noqa: BLE001 - 收尾时汇总所有删库失败
                errors.append(f"{name}: {error}")
        return errors

    def dispose(self) -> None:
        """
        释放管理连接。
        """
        self._engine.dispose()


def _read_only_engine(target: Target) -> Any:
    """
    指向目标库、会话强制只读的引擎。
    """
    from sqlalchemy import NullPool, create_engine

    return create_engine(
        target.sqlalchemy_url(), poolclass=NullPool,
        connect_args={"options": "-c default_transaction_read_only=on"},
    )


def read_server_major(target: Target) -> int:
    """
    只读查询服务端大版本号，用来挑选同版本的客户端程序。
    """
    from sqlalchemy import text

    engine = _read_only_engine(target)
    try:
        with engine.connect() as connection:
            return int(connection.execute(text("SHOW server_version_num")).scalar_one()) // 10000
    finally:
        engine.dispose()


def read_revision(target: Target) -> Optional[str]:
    """
    只读查询库的 Alembic revision；没有 ``alembic_version`` 表或没有记录时返回 None。
    """
    from sqlalchemy import text

    engine = _read_only_engine(target)
    try:
        with engine.connect() as connection:
            exists = connection.execute(text("SELECT to_regclass('public.alembic_version')")).scalar()
            if exists is None:
                return None
            rows = connection.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all()
            return ",".join(sorted(rows)) or None
    finally:
        engine.dispose()


def run_worker(target: Target, mode: str, *, read_only: bool = False) -> tuple[bool, Any, str]:
    """
    在独立子进程里以应用代码操作目标库：配置目录是一次性临时目录，库连接只来自环境变量。

    :param mode: ``app``（应用启动路径建库或升级）、``alembic``（只跑迁移链）或 ``drift``（ORM 元数据检查）
    :param read_only: 为真时子进程的数据库会话强制只读
    :return: 是否成功、子进程回报的结果、失败时的输出末尾
    """
    with tempfile.TemporaryDirectory(prefix="mp-schema-baseline-") as config_dir:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "_worker", mode],
            cwd=PROJECT_ROOT,
            env=target.app_env(config_dir, read_only=read_only),
            capture_output=True,
            text=True,
            check=False,
        )
    output = _ANSI.sub("", (result.stdout or "") + (result.stderr or ""))
    payload = None
    for line in output.splitlines():
        if line.startswith(RESULT_MARKER):
            payload = json.loads(line[len(RESULT_MARKER):])
    if result.returncode or payload is None:
        tail = "\n".join(output.strip().splitlines()[-25:])
        return False, payload, tail
    return True, payload, ""


# ---------------------------------------------------------------------------
# 子进程：在隔离的应用环境里建库、升级或检查 ORM 偏差
# ---------------------------------------------------------------------------


def _worker(mode: str) -> int:
    """
    子进程入口。只能由 run_worker 调用：数据库与配置目录已由环境变量指定。
    """
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    payload: Any
    if mode == "app":
        from app.startup.initializers.database import (
            migration_runtime_scope,
            prepare_database,
            verify_database_revision,
        )

        with migration_runtime_scope():
            prepare_database()
            verify_database_revision()
        payload = {"mode": mode}
    elif mode == "alembic":
        from alembic.command import upgrade

        from app.startup.initializers.database import _build_alembic_config

        upgrade(_build_alembic_config(), "head")
        payload = {"mode": mode}
    elif mode == "drift":
        from alembic.autogenerate import compare_metadata
        from alembic.migration import MigrationContext

        from app.db.base import Base
        from app.db.engine import get_engine
        from app.db.models import load_all_models

        load_all_models()
        with get_engine().connect() as connection:
            context = MigrationContext.configure(
                connection, opts={"compare_type": True, "compare_server_default": True},
            )
            payload = [describe_drift(item) for item in compare_metadata(context, Base.metadata)]
    else:
        raise SystemExit(f"未知子进程模式：{mode}")
    print(RESULT_MARKER + json.dumps(payload, ensure_ascii=False), flush=True)
    return 0


# ---------------------------------------------------------------------------
# compare：建临时库、比较、出基线
# ---------------------------------------------------------------------------


@dataclass
class PathResult:
    """
    一条安装或升级路径的结果。
    """

    label: str
    description: str
    template: Optional[str] = None
    counted: bool = True
    ok: bool = False
    error: str = ""
    start_revision: Optional[str] = None
    revision: Optional[str] = None
    objects: list[SchemaObject] = field(default_factory=list)
    drift: list[str] = field(default_factory=list)
    drift_error: str = ""

    def to_json(self) -> dict[str, Any]:
        """
        转成可写入 JSON 报告的字典（不含结构正文）。
        """
        return {
            "label": self.label,
            "description": self.description,
            "template": self.template,
            "counted": self.counted,
            "ok": self.ok,
            "error": self.error,
            "start_revision": self.start_revision,
            "revision": self.revision,
            "objects": len(self.objects),
            "drift": self.drift,
            "drift_error": self.drift_error,
        }


def _file_label(label: str) -> str:
    """
    把路径标签变成可用作文件名的形式。
    """
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", label)


def _git_head() -> str:
    """
    当前代码的提交号；不在 Git 仓库里时返回空串。
    """
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=PROJECT_ROOT, capture_output=True, text=True, check=False,
    )
    return result.stdout.strip()


def _alembic_head() -> Optional[str]:
    """
    读取迁移目录的唯一 head（只解析脚本，不连库）。
    """
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config()
    config.set_main_option("script_location", str(PROJECT_ROOT / "database"))
    heads = ScriptDirectory.from_config(config).get_heads()
    return ",".join(sorted(heads)) or None


def build_path(
        instance: Instance,
        result: PathResult,
        *,
        mode: str,
        pg_dump: str,
        schemas: Sequence[str],
        output: Path,
) -> None:
    """
    建一个临时库，按 mode 走安装或升级，再导出结构并检查 ORM 偏差，结果写回 result。
    """
    target = instance.create(result.label, template=result.template)
    if result.template:
        result.start_revision = read_revision(target)
    ok, _, tail = run_worker(target, mode)
    if not ok:
        result.error = tail
        return
    result.revision = read_revision(target)
    raw = pg_dump_schema(target, pg_dump, schemas=schemas)
    (output / f"{_file_label(result.label)}.raw.sql").write_text(raw, encoding="utf-8")
    result.objects = parse_dump(raw)
    result.ok = True
    drift_ok, drift, drift_tail = run_worker(target, "drift", read_only=True)
    if drift_ok:
        result.drift = list(drift or [])
    else:
        result.drift_error = drift_tail


def verify_baseline(
        instance: Instance,
        baseline: Path,
        reference: Sequence[SchemaObject],
        *,
        psql: str,
        pg_dump: str,
        schemas: Sequence[str],
) -> SchemaDiff:
    """
    把 baseline.sql 回放到新临时库，再导出比较，确认基线可执行且与参照结构一致。
    """
    target = instance.create("replay")
    run_psql_file(target, psql, baseline)
    replayed = parse_dump(pg_dump_schema(target, pg_dump, schemas=schemas))
    return compare_schemas("参照", reference, "baseline.sql 回放", replayed)


def _fence(text: str, language: str = "") -> list[str]:
    """
    Markdown 代码块。
    """
    return [f"```{language}", text, "```"]


def render_diff_section(diff: SchemaDiff, *, ignore_column_order: bool) -> list[str]:
    """
    把一对结构的差异写成 Markdown 段落。
    """
    lines = [f"### {diff.left} 与 {diff.right}", ""]
    if diff.count == 0 and not diff.column_order:
        return lines + ["没有差异。", ""]
    for title, keys in ((f"只在 {diff.left}", diff.only_left), (f"只在 {diff.right}", diff.only_right)):
        if keys:
            lines.append(f"- {title}：")
            lines.extend(f"  - `{key}`" for key in keys)
    if diff.changed:
        lines.append("- 定义不同：")
        for key, text in diff.changed.items():
            lines.extend(["", f"`{key}`", "", *_fence(text, "diff")])
    if diff.column_order:
        note = "（已忽略列顺序，只作提示）" if ignore_column_order else ""
        lines.extend(["", f"- 列顺序不同{note}："])
        for key, (left, right) in diff.column_order.items():
            lines.append(f"  - `{key}`：{diff.left} `{', '.join(left)}`；{diff.right} `{', '.join(right)}`")
    lines.append("")
    return lines


def render_compare_report(
        *,
        meta: dict[str, Any],
        paths: Sequence[PathResult],
        diffs: Sequence[SchemaDiff],
        replay: Optional[SchemaDiff],
        replay_error: str,
        clean: bool,
        ignore_column_order: bool,
) -> str:
    """
    生成 compare 子命令的 Markdown 报告。
    """
    lines = [
        "# 数据库结构基线对比报告",
        "",
        f"- 生成时间：{meta['generated_at']}",
        f"- 代码提交：`{meta['git_head'] or '未知'}`",
        f"- 迁移目录 head：`{meta['alembic_head']}`",
        f"- 实例：`{meta['instance']}`，服务端 {meta['server_major']}；`{meta['pg_dump_version']}`",
        f"- 导出范围：schema {', '.join(meta['schemas'])}；比较时{'忽略' if ignore_column_order else '计入'}列顺序",
        f"- 结论：{'差异清零' if clean else '存在差异或失败，见下文'}",
        "",
        "规范化：去掉版本注释、`\\restrict`、`SET`/`set_config` 会话设置和属主语句；`pg_dump` 已带",
        "`--no-owner --no-privileges --no-tablespaces`；按「类型、schema、名称」逐对象比较。",
        "",
        "## 路径",
        "",
        "| 路径 | 做法 | 结果 | 起始 revision | 结束 revision | 对象数 | ORM 偏差 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for item in paths:
        status = "成功" if item.ok else ("失败（不计入结论）" if not item.counted else "失败")
        drift = "—" if not item.ok else ("检查失败" if item.drift_error else str(len(item.drift)))
        lines.append(
            f"| {item.label} | {item.description} | {status} | {item.start_revision or '—'} | "
            f"{item.revision or '—'} | {len(item.objects) if item.ok else '—'} | {drift} |"
        )
    lines.append("")
    failures = [item for item in paths if not item.ok]
    if failures:
        lines.extend(["## 失败的路径", ""])
        for item in failures:
            reason = "（应用没有这条路径，只作记录）" if not item.counted else ""
            lines.extend([f"### {item.label}{reason}", "", *_fence(item.error), ""])
    lines.extend(["## 结构差异（以全新安装为参照）", ""])
    if not diffs:
        lines.extend(["没有可比较的路径。", ""])
    for diff in diffs:
        lines.extend(render_diff_section(diff, ignore_column_order=ignore_column_order))
    lines.extend(["## ORM 元数据与库结构（compare_metadata，含类型与服务端默认值）", ""])
    for item in paths:
        if not item.ok:
            continue
        lines.append(f"### {item.label}")
        lines.append("")
        if item.drift_error:
            lines.extend(_fence(item.drift_error))
        elif item.drift:
            lines.extend(f"- {entry}" for entry in item.drift)
        else:
            lines.append("没有偏差。")
        lines.append("")
    lines.extend(["## 基线", ""])
    if replay_error:
        lines.extend(["baseline.sql 回放失败：", "", *_fence(replay_error), ""])
    elif replay is None:
        lines.extend(["没有生成基线（全新安装路径失败）。", ""])
    else:
        lines.append(
            f"`baseline.sql` 取自全新安装路径（revision `{meta['baseline_revision']}`），"
            f"回放到空库后再导出：{'与参照一致' if replay.count == 0 else '与参照不一致'}。"
        )
        lines.append("")
        if replay.count:
            lines.extend(render_diff_section(replay, ignore_column_order=False))
    return "\n".join(lines).rstrip("\n") + "\n"


def command_compare(args: argparse.Namespace) -> int:
    """
    compare 子命令：三类路径建库、导出、比较、写报告与基线。
    """
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    admin = Target.from_url(args.admin_url)
    instance = Instance(admin, args.prefix, keep=args.keep)
    schemas = args.schema or ["public"]
    paths = [PathResult(PATH_FRESH, "空库按应用启动路径：create_all 后从头执行迁移链")]
    if not args.skip_alembic_only:
        paths.append(PathResult(PATH_ALEMBIC_ONLY, "空库只执行 alembic upgrade head", counted=False))
    for template in args.template or []:
        paths.append(PathResult(
            f"upgrade-{validate_template(template)}", f"复制模板库 {template} 后按应用启动路径升级", template=template,
        ))
    diffs: list[SchemaDiff] = []
    replay: Optional[SchemaDiff] = None
    replay_error = ""
    meta: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_head": _git_head(),
        "alembic_head": _alembic_head(),
        "instance": admin.display(),
        "server_major": None,
        "pg_dump_version": None,
        "schemas": schemas,
        "baseline_revision": None,
    }
    try:
        server_major = read_server_major(admin)
        pg_dump = resolve_pg_tool("pg_dump", server_major=server_major, pg_bin=args.pg_bin)
        psql = resolve_pg_tool("psql", server_major=server_major, pg_bin=args.pg_bin)
        meta["server_major"] = server_major
        meta["pg_dump_version"] = tool_version(pg_dump)
        for item in paths:
            print(f"[{item.label}] {item.description}", file=sys.stderr)
            mode = "alembic" if item.label == PATH_ALEMBIC_ONLY else "app"
            build_path(instance, item, mode=mode, pg_dump=pg_dump, schemas=schemas, output=output)
        reference = paths[0]
        for item in paths[1:]:
            if reference.ok and item.ok:
                diffs.append(compare_schemas(
                    reference.label, reference.objects, item.label, item.objects,
                    ignore_column_order=args.ignore_column_order,
                ))
        for item in paths:
            if item.ok:
                normalized = normalize(item.objects, ignore_column_order=args.ignore_column_order)
                (output / f"{_file_label(item.label)}.normalized.sql").write_text(
                    render_normalized(normalized), encoding="utf-8",
                )
        if reference.ok:
            meta["baseline_revision"] = reference.revision
            baseline = output / "baseline.sql"
            baseline.write_text(
                render_baseline(reference.objects, revision=reference.revision, source="全新安装路径"),
                encoding="utf-8",
            )
            (output / "baseline.revision").write_text(f"{reference.revision}\n", encoding="utf-8")
            try:
                replay = verify_baseline(
                    instance, baseline, reference.objects, psql=psql, pg_dump=pg_dump, schemas=schemas,
                )
            except RuntimeError as error:
                replay_error = str(error)
    finally:
        cleanup_errors = [] if args.keep else instance.drop_all()
        kept = list(instance.created)
        instance.dispose()
    counted = [item for item in paths if item.counted]
    clean = (
        all(item.ok and not item.drift and not item.drift_error for item in counted)
        and all(diff.count == 0 for diff in diffs)
        and replay is not None and replay.count == 0 and not replay_error
    )
    report = render_compare_report(
        meta=meta, paths=paths, diffs=diffs, replay=replay, replay_error=replay_error,
        clean=clean, ignore_column_order=args.ignore_column_order,
    )
    (output / "report.md").write_text(report, encoding="utf-8")
    (output / "report.json").write_text(json.dumps({
        "meta": meta,
        "clean": clean,
        "paths": [item.to_json() for item in paths],
        "diffs": [diff.to_json() for diff in diffs],
        "baseline_replay": replay.to_json() if replay else None,
        "baseline_replay_error": replay_error,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"报告：{output / 'report.md'}", file=sys.stderr)
    if kept:
        print(f"按 --keep 保留临时库：{', '.join(kept)}", file=sys.stderr)
    if cleanup_errors:
        print("删除临时库失败：" + "; ".join(cleanup_errors), file=sys.stderr)
        return 2
    return 0 if clean else 1


# ---------------------------------------------------------------------------
# dump：只读导出现有库
# ---------------------------------------------------------------------------


def render_dump_report(
        *,
        target: Target,
        revision: Optional[str],
        objects: Sequence[SchemaObject],
        against: Optional[Path],
        diff: Optional[SchemaDiff],
        drift: Optional[list[str]],
        drift_error: str,
        ignore_column_order: bool,
) -> str:
    """
    生成 dump 子命令的 Markdown 报告。
    """
    lines = [
        "# 数据库结构导出报告",
        "",
        f"- 库：`{target.display()}`",
        f"- Alembic revision：`{revision or '无'}`",
        f"- 对象数：{len(objects)}",
        "",
    ]
    if diff is not None and against is not None:
        lines.extend([f"## 与 `{against.name}` 比较", ""])
        lines.extend(render_diff_section(diff, ignore_column_order=ignore_column_order))
    if drift is not None or drift_error:
        lines.extend(["## ORM 元数据与库结构", ""])
        if drift_error:
            lines.extend(_fence(drift_error))
        elif drift:
            lines.extend(f"- {entry}" for entry in drift)
        else:
            lines.append("没有偏差。")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def command_dump(args: argparse.Namespace) -> int:
    """
    dump 子命令：只运行 pg_dump 与只读查询，不建库、不写库。
    """
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    target = Target.from_url(args.url)
    schemas = args.schema or ["public"]
    server_major = args.server_major or read_server_major(target)
    pg_dump = resolve_pg_tool("pg_dump", server_major=server_major, pg_bin=args.pg_bin)
    raw = pg_dump_schema(target, pg_dump, schemas=schemas)
    objects = parse_dump(raw)
    revision = read_revision(target)
    (output / "schema.raw.sql").write_text(raw, encoding="utf-8")
    (output / "schema.normalized.sql").write_text(
        render_normalized(normalize(objects, ignore_column_order=args.ignore_column_order)), encoding="utf-8",
    )
    (output / "schema.sql").write_text(
        render_baseline(objects, revision=revision, source=f"导出自 {target.display()}"), encoding="utf-8",
    )
    diff = None
    against = Path(args.against).resolve() if args.against else None
    if against is not None:
        diff = compare_schemas(
            against.name, parse_dump(against.read_text(encoding="utf-8")), "导出库", objects,
            ignore_column_order=args.ignore_column_order,
        )
    drift: Optional[list[str]] = None
    drift_error = ""
    if args.drift:
        ok, payload, tail = run_worker(target, "drift", read_only=True)
        drift, drift_error = (list(payload or []), "") if ok else (None, tail)
    (output / "report.md").write_text(render_dump_report(
        target=target, revision=revision, objects=objects, against=against, diff=diff,
        drift=drift, drift_error=drift_error, ignore_column_order=args.ignore_column_order,
    ), encoding="utf-8")
    print(f"报告：{output / 'report.md'}", file=sys.stderr)
    differs = (diff is not None and diff.count > 0) or bool(drift) or bool(drift_error)
    return 1 if differs else 0


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """
    构造命令行解析器。
    """
    parser = argparse.ArgumentParser(description="比较全新安装与老库升级的 PostgreSQL 结构，导出规范化基线")
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--output", required=True, help="报告与结构文件的输出目录")
    common.add_argument("--schema", action="append", help="导出的 schema，可重复；默认 public")
    common.add_argument("--pg-bin", help="PostgreSQL 客户端目录；默认找与服务端同版本的客户端，再找 PATH")
    common.add_argument("--ignore-column-order", action="store_true", help="比较时不计列的物理顺序，只作提示")

    compare = sub.add_parser("compare", parents=[common], help="建临时库比较各安装与升级路径并输出基线")
    compare.add_argument("--admin-url", required=True, help="可建库的管理连接串，如 postgresql://postgres@127.0.0.1:5432/postgres")
    compare.add_argument("--prefix", required=True, help="临时库名前缀（小写字母开头，至多 24 个字符）")
    compare.add_argument("--template", action="append", help="作为老库来源的模板库名，可重复；只读复制，不修改模板库")
    compare.add_argument("--skip-alembic-only", action="store_true", help="不跑「空库只执行迁移链」路径")
    compare.add_argument("--keep", action="store_true", help="结束后保留临时库")
    compare.set_defaults(handler=command_compare)

    dump = sub.add_parser("dump", parents=[common], help="只读导出一个现有库的结构")
    dump.add_argument("--url", required=True, help="目标库连接串；密码建议用 PGPASSWORD 或 ~/.pgpass 提供")
    dump.add_argument("--against", help="与之比较的基线 SQL（本脚本写出的 baseline.sql 或 pg_dump 纯文本）")
    dump.add_argument("--drift", action="store_true", help="追加只读的 ORM 元数据检查（需要本仓库代码与依赖）")
    dump.add_argument("--server-major", type=int, help="服务端大版本，用于挑选同版本 pg_dump；默认只读查询")
    dump.set_defaults(handler=command_dump)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """
    命令行入口。
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["_worker"] and len(arguments) == 2:
        return _worker(arguments[1])
    args = build_parser().parse_args(arguments)
    try:
        return int(args.handler(args))
    except (ValueError, RuntimeError) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
