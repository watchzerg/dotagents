# bangou 仓库中的 shelf 项目调研

- 调查日期：2026-12-08
- 调查对象：`/Users/watchzerg/projects/bangou`，commit `95e999ac4f5ee7259ae7e36b3c58302136ddef40`，工作区干净（`git status` 无输出）。
- 方法：只读源码、文档与 `git log`；未运行应用与任务，未接触数据库或真实媒体文件。
- 下文路径均相对 bangou 仓库根。「已确认」指读过代码；「文档称」指只在文档里看到；「推断」是我的判断。

## 结论

bangou-shelf（目录 `consumers/shelf/`）是一个媒体文件整理服务：它在 Unraid（家用 NAS 系统）的媒体目录里，按规则把下载来的视频和杂项文件自动归位、改名或删除。
它有两种整理任务：JAV 整理按文件名里的番号（如 `SDAB-047` 这种「字母前缀-数字」的作品编号）把视频移进 `sorted/S/SD/SDAB/` 这类目录；Raw 整理对 `raw_workspace/inbox` 第一层做三阶段归集。
用户在自带的 Web 控制台里配置、启动、取消任务并查看日志，任何任务都可以先 `dry_run`（只预览、不写盘）。
它原是独立仓库 j-file-kit，后来带完整 git 历史并入 bangou 并改名，但目前与 bangou 的番号目录（catalog）没有任何运行时联系。
使用者只有仓库主人本人（推断：单用户工具，代码里没有登录功能），没有其它程序调用它。

## 1. 它是什么、解决什么问题、谁在用

- 问题：下载目录里文件杂乱，手工按番号和类型整理耗时。解决方式是把规则固化成两条可重复执行的管线（已确认：`src/bangou_shelf/app/file_task/application/` 下的 `jav_pipeline.py` 与 `raw_pipeline/pipeline.py`）。
- 定位：`GLOSSARY.md:123` 称其为「在 workspace 的 inbox 里扫描媒体文件，按 JAV 番号规则或 Raw 三阶段规则归集、分类、移动与清理文件，并以任务形式记录执行结果」。`docs/shelf/INDEX.md` 的描述与之一致。
- 使用者：人通过浏览器访问 `http://<unraid-ip>:8000`（文档称，`consumers/shelf/README.md`）；代码里没有认证逻辑（已确认：全文搜索前后端源码无认证相关代码，唯一的中间件是请求日志）。能访问该端口的人都能启动任务，访问控制应是靠家庭内网隔离（推断）。
- 没有其它 bangou 组件调用它（已确认：`consumers/shelf` 的源码与 `pyproject.toml` 中搜不到 `postgrest`、`catalog`、数据库驱动）。

## 2. 主要功能与典型流程

两类任务在 `task_registry.py` 的 `FILE_TASKS` 登记（已确认，`consumers/shelf/src/bangou_shelf/app/file_task/application/task_registry.py:42-62`）。

- JAV 整理 `jav_video_organizer`：递归扫描 `jav_workspace/inbox`，对每个文件做分析得到「决定」（移动、删除等），由共享执行器落地；扫描后收缩空目录（已确认：`application/jav_pipeline.py`）。
- Raw 整理 `raw_file_organizer`：只处理 inbox 第一层，三阶段为散文件收入 `files_misc`、第一层目录的关键字迁出/清洗/折叠/分类、再把 `files_misc` 分流到压缩包、图片、音频、各类视频目录（已确认：`application/raw_pipeline/pipeline.py:1-15, 59-78`）。
- `dry_run`：执行器是唯一的写盘守卫，`dry_run=True` 时不碰磁盘，只返回预览（已确认：`application/decision_executor.py:3-8, 48-59`）。
- 附属：对 `/media` 的子目录懒加载浏览，用于配置页选目录（已确认：`app/media_browser/api.py`，`GET /api/media/directories`）。

典型流程：

1. 在控制台「配置」页设置 `workspace_root`（默认 `/media/jav_workspace`、`/media/raw_workspace`），保存到 `task_config.yaml`。
2. 把文件放进对应的 `inbox`。
3. 在控制台启动任务，先选 `dry_run` 看日志，再正式执行（`POST /api/tasks/{task_type}/start`，已确认于 `app/file_task/api/runs.py:77`）。
4. 同一时刻最多一个 run；可取消（`POST /api/tasks/{run_id}/cancel`）；任务详情页轮询进度与分页日志（`GET /api/tasks/{run_id}`、`/logs`）。

前端路由只有四个页面：`/`、`/tasks`、`/tasks/:runId`、`/config`（已确认：`consumers/shelf/frontend/src/routes.ts:15-20`）。

## 3. 与 bangou 其余部分的关系，以及并入原因

- bangou 的核心是番号数据库 `catalog/`（PostgreSQL + PostgREST），`consumers/` 下有浏览器插件 bangou-clip 与 shelf（`README.md:3, 11`；`docs/architecture/INDEX.md:9-20`）。
- shelf 目前与 catalog 零耦合：不读写目录、不调用 PostgREST、没有 `contract/` 样例；但仍受「边界检查」约束，以后接入只能走 HTTP（`docs/architecture/INDEX.md:61`，`docs/adr/0019-merge-into-bangou-shelf.md` 的「决定」）。
- 并入原因（文档称，ADR 0019「背景」）：ADR 0011（`docs/adr/0011-monorepo-with-http-boundary.md`） 之后，本仓库要收敛所有会用到目录数据结构的功能；j-file-kit 将来在扫描时要读写目录（与番号联动）。越晚搬，两边术语表、ADR、编码规范和门禁脚本漂移越多，跨仓同步成本越高。所以先并入，联动以后再做。
- 并入方式：`git filter-repo --to-subdirectory-filter` 加 `--allow-unrelated-histories`，保留历史；改名为 `bangou_shelf`、环境变量前缀 `BANGOU_SHELF_`，不兼容旧名；任务类型名、挂载点、端口、日志格式不变，所以旧数据目录可沿用。原 5 条 ADR 改号为 0014 至 0018。
- 刻意没统一的两件事：「番号」定义（`GLOSSARY.md:12` 说目录的番号是整串原样保存，shelf 的是从文件名识别的更窄形状，要求 2 至 6 个字母前缀，见 `domain/serial_id.py:72-83`，已确认）；部署机制（catalog 用 docker context，shelf 用 SSH 让 Unraid 自己构建，`docs/adr/0018-no-versions-build-on-unraid.md`）。
- 并入的代价（ADR「后果」）：根门禁多一次前端构建与镜像构建；shelf 暂缺「经真实目录接口跑的 full 测试」，接入目录时补（`docs/architecture/INDEX.md:70`）。

## 4. 技术栈、入口、模块、存储、依赖、运行方式

技术栈（已确认：`consumers/shelf/pyproject.toml`、`frontend/package.json`）

- 后端：Python 3.14、FastAPI、uvicorn、pydantic、pyyaml、structlog、zhconv；开发用 uv、ruff、ty、pytest。
- 前端：React 19、react-router、TanStack Query、Tailwind 4、Vite、Vitest、msw、Biome。
- 工具链：mise 管 Node、pnpm、uv 与任务；Docker 部署。

入口

- CLI：`bangou-shelf = bangou_shelf.main:main`（`pyproject.toml`），读 `BANGOU_SHELF_HOST`/`PORT`，默认 `0.0.0.0:8000`，用 uvicorn 启动 `api/app.py` 的 `app`（已确认：`src/bangou_shelf/main.py`）。
- 启动时（`api/app.py` 的 lifespan，已确认）：校验默认扩展名集合互斥；生产环境下 `/media` 不是挂载点就拒绝启动；创建 `logs/`、`config/`；写入默认配置并校验已有配置。
- 前端构建产物 `frontend/dist` 由同一个 FastAPI 进程同源托管；缺失时只记 warning（`api/app.py:185-188`）。

主要模块（路径相对 `consumers/shelf/src/bangou_shelf/`，共约 6700 行 Python）

| 模块 | 作用 |
| --- | --- |
| `api/` | 组合根、错误信封、请求日志、静态托管 |
| `app/file_task/domain` | 决定、run、番号 `SerialId`、进度计数等模型 |
| `app/file_task/application` | 两条管线、配置模型、共享执行器 `decision_executor.py`、文件移动 `file_ops.py` |
| `app/file_task/runtime` | `run_manager.py`（线程、互斥、取消）、`run_registry.py`（内存注册表）、日志读写与历史重建 |
| `app/file_task/api` | `/api/tasks/*`、`/api/file-task/config/*` 路由 |
| `app/system`、`app/media_browser` | 系统信息、默认扩展名、目录浏览 |
| `infrastructure/persistence/yaml` | 唯一的持久化适配器 |

数据存储（已确认代码与文档一致）

- 没有数据库。`{BANGOU_SHELF_BASE_DIR}/config/task_config.yaml` 存任务配置；`logs/{run_name}_{run_id}.jsonl` 每个 run 一个，首条 `run_started`、末条 `run_finished`（`docs/shelf/deploy.md`；代码见 `runtime/run_log_history.py`）。
- 进程重启时扫描 `logs/` 重建 run 历史；没有 `run_finished` 的 run 标为 `failed`，信息为 `Task interrupted due to system restart`，不续跑（已确认：`run_log_history.py:36, 89-95`）。
- 并发：`run_manager.py` 用 `threading.Lock` 与工作线程，同一时刻一个 run，不区分任务类型（已确认：`start_run` 只检查唯一的活跃槽位 `_slot`，被占用就抛 `FileTaskAlreadyRunningError`）。

外部依赖：无外部服务。运行时只依赖本地文件系统（容器内 `/media` 与 `/data`）。

运行方式

- 开发：在 `consumers/shelf/` 运行 `mise run install`、`mise run dev backend`（`:8000`，数据目录 `var/`）、`mise run dev frontend`（Vite `:5173`，代理 `/api`）（`consumers/shelf/README.md`；`mise-tasks/dev` 存在）。
- 生产：`mise run unraid-deploy` 经 `UNRAID_HOST` 的 SSH 让 Unraid 自己构建镜像 `bangou-shelf:dev` 并用 `compose.yaml` 启动；没有版本号、CI 与镜像仓库（`compose.yaml`、`Dockerfile`；`docs/adr/0018`）。镜像内设 `BANGOU_SHELF_ENV=production`，`entrypoint.sh` 按 `PUID/PGID`（默认 99/100）降权。部署会替换运行中的容器，`AGENTS.md:11` 要求只在用户明确要求时执行。

## 5. 当前状态与限制

已实现（已确认有代码与测试目录）：两条管线、`dry_run`、取消、日志与历史重建、YAML 配置、四页控制台、Docker 部署；后端有 `tests/core`（27 个 `test_*.py`）与 `tests/integration`，前端有 Vitest 测试。我没有运行测试，所以不能确认它们通过。

仅计划或暂缺（文档称）：

- 访问 catalog、与目录联动：未做，没有 `contract/` 样例（`docs/adr/0019`）。
- 「番号」两处定义是否统一、扫描结果写入目录是否违反 ADR 0006（`docs/adr/0006-magnets-and-trailer.md`）「不保存文件路径与观看状态」、部署是否统一：接入目录时再决定。
- 按 monorepo 约定要求的真实接口 full 测试：暂缺（`docs/architecture/INDEX.md:70`）。

值得注意的限制：

- Raw `dry_run` 分阶段独立预览，后一阶段看不到前一阶段的拟议变更，同一路径可能出现相互矛盾的记录，预览与真实执行的计数可能不同（已确认：`raw_pipeline/pipeline.py:25-30` 的警告文案，运行时会写进日志）。
- run 历史只存在日志文件里；被重启打断的 run 不续跑。
- 一次只能跑一个任务。
- 部署依赖不入库的 `mise.deploy.local.toml` 与手工建好的宿主目录。
- 从 j-file-kit 切换要人工迁移 `.env` 与旧容器（ADR 0019「后果」）。

## 文档与代码的不一致及未确定项

- 未发现实质性矛盾。抽查的这些文档论断与代码一致：入口与默认端口、四个页面路由、`FILE_TASKS` 两种任务、`dry_run` 单一守卫、生产挂载检查、重启标 `failed`、无数据库依赖、`mise` 任务名（`serve`、`unraid-down`、`unraid-logs` 在 `consumers/shelf/mise.toml`，`dev`、`unraid-deploy` 在 `mise-tasks/`）。
- 小瑕疵 1：`consumers/shelf/pyproject.toml` 的 `description` 仍是泛化的「基于 Python 的文件管理工具」，未体现媒体整理定位；无功能影响。
- 小瑕疵 2：ADR 0019 的「从 j-file-kit 切换」链接指向一个固定旧 commit 的 GitHub 地址，当前仓库的 `docs/operations/` 已不存在，该页只能经 GitHub 历史查看（未能核实该远端链接是否可访问）。
- 未确定：测试是否通过；Unraid 上的实际部署状态与真实数据规模；文档称的「旧 Beads 票据」内容（未导入，不影响理解）。
