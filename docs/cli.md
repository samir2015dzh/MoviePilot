# MoviePilot CLI

`moviepilot` 是 MoviePilot 本地源码模式的运行入口，负责前后端服务管理、离线诊断、配置查看、数据库备份、工具和定时服务调用。

MoviePilot 不提供程序内的安装、初始化、更新或卸载命令。源码模式请按 [development-setup.md](development-setup.md) 准备 `venv`、前端发布包和站点资源；升级程序请更新源码检出或改用新的 Docker 镜像。站点资源包仍可在 Web 设置中检查、下载并在重启时安装。

## 配置目录

本地 CLI 默认将配置目录放在程序目录外，避免直接删除程序目录时把配置一并删掉。

- macOS：`~/Library/Application Support/MoviePilot`
- Linux：`${XDG_CONFIG_HOME:-~/.config}/moviepilot`

程序目录内仍存在旧 `config/`（含 `app.env`、`user.db` 等）时继续使用该目录；也可通过 `CONFIG_DIR` 环境变量或程序目录中的 `.moviepilot.env` 显式指定。

查看当前实际配置目录：

```shell
moviepilot config path
```

## 目录说明

- 后端代码：仓库根目录
- 外置配置目录：`moviepilot config path` 输出的 `Config Dir`
- 前端静态文件：`public/`
- 前端本地 Node 运行时：`.runtime/node/`
- 后端日志：`<Config Dir>/logs/moviepilot.log`
- 后端启动日志：`<Config Dir>/logs/moviepilot.stdout.log`
  该文件同样受 `LOG_MAX_FILE_SIZE` 与 `LOG_BACKUP_COUNT` 控制
- 前端启动日志：`<Config Dir>/logs/moviepilot.frontend.stdout.log`

## 帮助与发现

根帮助：

```shell
moviepilot --help
moviepilot help
moviepilot commands
```

分级帮助：

```shell
moviepilot help config
moviepilot help config set
moviepilot help database
moviepilot help tool
moviepilot help scheduler
```

配置项清单与说明：

```shell
moviepilot config keys
moviepilot config keys API
moviepilot config describe API_TOKEN
```

动态工具清单与参数说明：

```shell
moviepilot tool list
moviepilot tool show <tool_name>
```

工具目录使用最终统一模式：MoviePilot 业务能力通过 `moviepilot_api` 的固定
`operation_id` 调用，不再列出或接受 `query_schedulers`、`run_scheduler` 等旧业务
工具名。对象、数组和布尔参数使用 JSON：

```shell
moviepilot tool show moviepilot_api
moviepilot tool run moviepilot_api operation_id=scheduler.list
moviepilot tool run moviepilot_api operation_id=scheduler.run 'query={"job_id":"site-sync"}'
```

下载器和媒体服务器的 provider 原生高级能力不注册成永久工具；内置 Agent 按需
加载 `downloader-operation` 或 `mediaserver-operation` Skill，并调用各自固定脚本。

## 完整命令清单

```text
moviepilot start
moviepilot stop
moviepilot restart
moviepilot status
moviepilot logs
moviepilot doctor
moviepilot version
moviepilot config path
moviepilot config list
moviepilot config get
moviepilot config set
moviepilot config keys
moviepilot config describe
moviepilot database backup
moviepilot database list
moviepilot database verify <filename>
moviepilot database restore <filename> --confirm
moviepilot tool list
moviepilot tool show
moviepilot tool run
moviepilot scheduler list
moviepilot scheduler run
moviepilot help
moviepilot commands
```

## 服务管理命令

`moviepilot start/stop/restart/status` 统一管理前后端。本地状态文件必须是 JSON 对象；无法解析或包含数组、字符串等非对象值时，按无有效状态记录处理，再按既有流程探测服务。

启动、停止、重启与状态：

```shell
moviepilot start
moviepilot start --timeout 60
moviepilot start --safe
moviepilot stop
moviepilot stop --timeout 30 --force
moviepilot restart
moviepilot restart --start-timeout 60 --stop-timeout 30
moviepilot status
moviepilot version
```

说明：

- `start` 会先启动后端，再启动前端；普通 `start` / `restart` 不检查、不下载站点资源更新
- 本地 CLI 会优先使用项目根目录 `venv/bin/moviepilot-python`；该入口不存在时回退到同一目录的 `venv/bin/python`
- `start --safe` 会以安全模式启动后端，本次启动跳过插件、调度器、监控、命令和工作流等后台扩展能力，不修改用户配置
- MoviePilot 没有程序内在线更新，也不检查主程序 Release。`AUTO_UPDATE_RESOURCE` 控制站点资源包的后台检查和提醒（默认开启，每 6 小时一次），关闭后移除检测服务。旧配置中的 `MOVIEPILOT_AUTO_UPDATE`、`MOVIEPILOT_UPDATE_DEV` 已不再读取，保留在 `app.env` 中也不会生效
- 站点资源包更新：管理员确认后先在后台下载并显示进度，逐个文件做 SHA-256 校验；下载完成后再次确认重启，重启时先替换 `app/application/site/` 下的资源文件再启动服务。安装失败时保留原资源
- 手动检查会在发现更高版本时替换已下载但尚未安装的旧资源包；定时检查、检查失败及无更高版本时保留已下载包，下载和安装中不会更换目标。站点原生扩展随重启加载
- `GITHUB_PROXY` 镜像前缀可省略尾斜杠，允许带路径；修改配置仍遵循设置项的重启提示。站点资源清单、目录和文件遇到连接失败、超时或暂时性 HTTP 错误时最多尝试三次，间隔一秒、两秒；文件重试从头下载，失败内容不会进入安装清单。下载动作刷新一次清单并在后台复用，避免重复请求或沿用旧检查结果。错误摘要包含检查或下载阶段及具体网络原因；`state=failed` 表示操作失败，`can_update=true` 表示允许重试，只有 `can_install=true` 才能安装。
- 页面中的“稍后”会在当前浏览器暂停提醒 24 小时，“忽略此版本”只屏蔽当前版本；出现更高版本时会重新提示
- 通过系统内置的重启入口触发重启时，本地 CLI 安装模式也会复用同一套前后端进程管理完成重启
- 前端默认监听 `NGINX_PORT`，默认值 `3000`
- 后端默认监听 `PORT`，默认值 `3001`
- `TRANSFER_TASK_TIMEOUT` 控制外部异步接管的运行中整理任务失活超时，单位为分钟，默认 `120`，设为 `0` 可禁用；主程序整理线程仍在直接执行的任务不受此项清理
- 前端通过 `service.js` 代理 `/api` 与 `/cookiecloud` 到后端
- 本地前端代理在启动时会先确认后端可用；如果后端长时间不可用，前端也会自动退出，避免只剩半套服务

离线诊断：

```shell
moviepilot doctor
moviepilot doctor --json
moviepilot doctor --fix
moviepilot doctor --deep
```

说明：

- `doctor` 不依赖后端服务已经启动，会直接读取配置目录、运行时文件、日志、进程、端口、依赖、数据库和前端资源
- `--json` 输出稳定 JSON，可供 Agent、脚本或 Issue 流程收集
- `--fix` 只执行白名单安全修复，例如清理过期 runtime 文件或补齐不合法的 `API_TOKEN`
- `--deep` 执行可能较慢的深度探测，例如 PostgreSQL TCP 连通性检查
- Doctor 只分析最近 24 小时日志，并跨主日志、控制台镜像和插件独立日志聚合相同错误
- 插件日志异常会保留为诊断告警并标记 `affects_report_status=false`，但不会单独降低系统整体状态；`summary.advisory` 单独统计这类建议项，核心错误仍正常参与状态聚合
- Docker 环境可使用 `docker exec <container> moviepilot doctor`；如果容器已退出，也可用镜像挂载同一配置目录运行 `python -m app.cli doctor`

日志：

```shell
moviepilot logs
moviepilot logs --lines 100
moviepilot logs --stdio
moviepilot logs --frontend
moviepilot logs --follow
moviepilot logs --frontend --follow
moviepilot logs --stdio --follow
```

说明：

- 默认 `logs` 查看后端应用日志
- `--stdio` 查看后端启动标准输出
- `--frontend` 查看前端启动标准输出

## 配置命令

查看配置路径：

```shell
moviepilot config path
```

查看当前配置：

```shell
moviepilot config list
moviepilot config list --show-secrets
```

读取和写入单个配置：

```shell
moviepilot config get PORT
moviepilot config set PORT 3001
moviepilot config set NGINX_PORT 3000
moviepilot config set API_TOKEN your-token-here
```

查看所有可配置项：

```shell
moviepilot config keys
moviepilot config keys DB_
moviepilot config keys --show-current
moviepilot config keys --show-current --show-secrets
moviepilot config describe PORT
moviepilot config describe API_TOKEN --show-secrets
```

说明：

- `config list` 显示当前配置值
- `config keys` 显示配置项名称、类型和默认值
- `config describe` 显示单个配置项的类型、默认值和当前值

## 数据库备份命令

创建一次在线一致备份：

```shell
moviepilot database backup
```

列出本地备份，并按文件名重新校验：

```shell
moviepilot database list
moviepilot database verify <filename>
```

MoviePilot 停止运行后，可通过明确确认执行离线还原：

```shell
moviepilot database restore <filename> --confirm
```

Docker Compose 部署应复用原服务的环境变量和 `/config` 挂载，在服务停止后运行一次性 CLI：

```shell
docker compose stop <service>
docker compose run --rm --no-deps --entrypoint moviepilot <service> database restore <filename> --confirm
docker compose start <service>
```

`<service>` 是 Compose 文件中的 MoviePilot 服务名，不是容器名。

说明：

- SQLite 使用在线备份 API，PostgreSQL 使用镜像内置的 `pg_dump` custom format
- SQLite 插件自有数据库会在创建宿主备份时同步备份到 `database_backup/plugins/<插件ID>/`，文件名格式为 `<插件ID>_<插件版本>_sqlite_<时间>.db`
- PostgreSQL 插件自有数据库使用独立 schema；插件建库会校验当前账号的 schema 使用和建表权限，权限不足时插件不会进入运行态
- 源码部署使用 PostgreSQL 时，宿主机需安装 `pg_dump` 和 `pg_restore` 并加入 `PATH`；Docker 镜像已内置
- 默认目录为配置目录下的 `database_backup/`，可通过 `DB_BACKUP_PATH` 调整
- 备份、列举和校验可独立通过 CLI 执行
- 还原会覆盖当前数据库，执行前必须停止 MoviePilot；运行中的 Web API 和插件 SDK 不提供还原入口

## Tool 命令

列出所有 MCP 工具：

```shell
moviepilot tool list
```

查看单个工具的参数说明：

```shell
moviepilot tool show moviepilot_api
moviepilot tool show agent_task
```

运行工具：

```shell
moviepilot tool run moviepilot_api operation_id=scheduler.list
moviepilot tool run moviepilot_api operation_id=media.search 'query={"title":"流浪地球","type":"media"}'
```

说明：

- `tool list` 用于动态发现当前服务可调用的工具
- `tool show` 会输出参数名、类型和描述
- `tool run` 参数格式固定为 `key=value`；对象、数组、布尔值和 `null` 使用合法 JSON
- 工具命令自动解析本地 REST API 的 `success/message/data` 响应信封；`tool run` 输出
  `data.result` 中的 JSON 或普通文本，返回内容为空时显示成功提示。
- REST 请求失败时显示服务端错误原因并返回非零退出码，不输出整个工具目录响应。
- MoviePilot 业务能力统一通过 `moviepilot_api` 的固定 `operation_id` 调用；不接受任意 URL、method、认证头或 Token，也不兼容旧业务工具名
- 涉及精确媒体身份的 operation 统一使用 `media_source` + `media_id`，两个字段必须成对传递并复用搜索结果
- `read_skill`、`read_file`、`read_log`、`write_file`、`edit_file` 和 `execute_command`
  属于内置 Agent 的本地敏感能力，不通过 MCP/`moviepilot tool` 暴露；插件开发时
  由 Agent 按当前用户权限直接调用这些工具。
- `read_log` 只能读取日志目录内的 `.log` 文件，单次扫描最近 1MB 并按级别、关键字
  筛选后返回有限条数的记录；该工具不修改任何文件。
- `read_skill` 会一次性返回最多 512 KiB 的 `SKILL.md` 和技能目录内其它文件的完整相对路径列表，
  不应用普通工具结果的 64 KiB 全局大小裁剪；超出时会明确标记截断，Agent 不应再用
  `read_file` 读取或绕过 `SKILL.md` 限制。
- `read_file` 单次最多返回 50KB 文件内容；超出时会截断并提示 Agent 使用
  `start_line`、`end_line` 指定更小的行号范围继续读取。

## Scheduler 命令

列出调度任务：

```shell
moviepilot scheduler list
```

立即执行调度任务：

```shell
moviepilot scheduler run subscribe_refresh
```

`scheduler list/run` 通过工具网关解析 REST 信封和内部业务响应。列表显示任务 ID、状态、
下次运行时间和名称；执行命令显示业务返回值，无返回内容时显示调用成功提示，业务失败时
显示原因并返回非零退出码。
