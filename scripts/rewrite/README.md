# Rust 重写准备工具

## 数据库结构基线 `schema_baseline.py`

Rust 版用 sqlx 接管现有 PostgreSQL 库，以 Alembic head 的结构作为 `0001_baseline.sql`。
这个脚本用来确认「全新安装」和「老库升级」得到的结构一致，并导出规范化的基线。

### 应用的两条建库路径

`prepare_database()`（`app/startup/initializers/database.py`）在启动时：

- **空库（全新安装）**：没有业务表、也没有 revision，先 `Base.metadata.create_all()`，再从头执行整条
  Alembic 链到 head。每个迁移都要能在 head 结构上幂等运行。
- **已有库（升级）**：已标记 revision 且落后于 head 时，先沿 Alembic 链升级，再 `create_all()` 补建新表。

迁移链本身不建基础表（最早的 `294b007932ef` 假定 `systemconfig` 已存在），所以「空库只跑
`alembic upgrade head`」不是应用会走的路径，脚本只记录它的结果，不计入结论。

### 比较各路径并输出基线

只在一次性实例上运行，账号需要 CREATEDB 权限：

```bash
python scripts/rewrite/schema_baseline.py compare \
  --admin-url postgresql://postgres@127.0.0.1:5432/postgres \
  --prefix sbtmp \
  --template <上游基线老库> \
  --output /tmp/schema-baseline
```

- 临时库名都以 `--prefix` 开头，结束后删除；`--keep` 保留以便排查。
- `--template` 可重复：用 `CREATE DATABASE ... TEMPLATE` 复制老库再按应用路径升级，模板库本身不被修改。
  不给时只比较全新安装与只跑迁移链两条路径。
- 输出目录：
  - `report.md`、`report.json`：各路径结果、以全新安装为参照的结构差异、每个库的 ORM 元数据偏差
    （`compare_metadata`，含类型和服务端默认值）、基线回放结果；
  - `<路径>.raw.sql`：原始 `pg_dump --schema-only`；`<路径>.normalized.sql`：按对象排序、可直接 diff 的文本；
  - `baseline.sql`、`baseline.revision`：取自全新安装路径，按 `pg_dump` 的依赖顺序排列、可直接执行；
    脚本会把它回放到空库再导出一次，确认与参照一致。
- 退出码：0 表示差异清零；1 表示有结构差异、ORM 偏差或路径失败；2 表示参数错误或临时库没删掉。

规范化只去掉与结构无关的内容：版本注释、`\restrict`、`SET`/`set_config` 会话设置、属主语句，以及每个库
都自带的 public schema 本身。列的物理顺序默认计入差异；`--ignore-column-order` 改为只作提示。

### 在生产库副本上自查（所有者）

`dump` 只运行 `pg_dump` 和只读查询，不建库也不写库：

```bash
PGPASSWORD=... python scripts/rewrite/schema_baseline.py dump \
  --url postgresql://moviepilot@<主机>:5432/<库名> \
  --against /path/to/baseline.sql \
  --ignore-column-order \
  --output /tmp/prod-schema
```

- 密码用 `PGPASSWORD` 或 `~/.pgpass` 提供，不要写进连接串；脚本也只经环境变量把密码传给子进程。
- 老库是多年来逐步加列得到的，物理列顺序往往和新库不同；sqlx 按列名读写，不受影响，所以建议加
  `--ignore-column-order`，列顺序只作提示。
- `--drift` 追加只读的 ORM 元数据检查，需要本仓库代码和依赖。
- 插件自己建的表或 schema 会显示为「只在导出库」，属正常情况。
