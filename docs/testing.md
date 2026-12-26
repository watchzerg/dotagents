# 测试保留范围

本仓库 `tests/` 精简后的保留范围，删改测试或再次执行 `/prune-tests` 前对照。测试规则见根目录 `AGENTS.md` 的“测试与验证”。

## 保留范围（2026-11-22 `/prune-tests` 后）

- setup-dotagents：安装（含 Codex 全局规则入口）、幂等与冲突时零改动。
- setup-harness：按 PATH 检测 harness、JSON 与 TOML 配置项合并且保留其他设置、幂等；冲突时零改动，`--force` 后覆盖。Codex 用例覆盖 `CODEX_HOME`、原生数组合并及多行数组覆盖。
- dedupe-images：clean、plan/apply、目录去重、案例与 `apply-decisions`（含 `--check`）主流程，以及命名、页序列、交叉命名的代表用例。
- organize-comics：语言后缀用例表、作者前缀各规则一例；plan/apply 主流程（嵌套处理、作者合并、只改大小写、重名、`[collection]`）与重跑无改动；undo（含中途失败）；目标被占用时零改动；平铺布局的主流程与 scan 作者提示；gather 跨库汇聚主流程（合计门槛、已有作者、重名、排除、重跑无改动与撤销），以及作者合集归入新建作者库（含 `[wbest]` 跟随）；末尾杂质用例表；不可用名称使整份计划被拒绝；别名范围、别名表首字母大写、分解形式作者名的回归。`test_organize_comics_e2e.py` 用子进程运行完整命令行流程，在虚拟 2D 库（已有作者库）和 3D 库（新建作者库、作者合集）中执行整理和汇聚，再按逆序撤销全部日志（含汇聚后再 `unwrap`）。
- organize-downloads：番号（含站点域名、非番号前缀）、文件名重建、目录番号和关键字匹配用例表；JAV 与 Raw 固定目录树的命令行计划、执行与撤销；中途失败后撤销（含进度未写入）；来源变化时执行零改动，拒绝非法目录关系。
- setup-project：各脚本的新建、已有文件只补缺不覆盖、AGENTS.md 合并、重跑无改动；各 stack 的新项目渲染与 existing 模式；模板 recipe 的 full 判定与 docs-affected、渲染文档通过 docs-check、门禁锁串行；check_docs 的各项规则各一例。
- roam：push 推送领先分支、只对有 `.beads/` 的项目执行 Dolt；pull 快进、无冲突 rebase、冲突回滚、脏工作区跳过、非当前 main 快进、缺本地库时 bootstrap。
- delegate：agy 配额耗尽、未登录、未安装时返回 `unavailable`，任务失败与超时直接返回、agy 退出码 0 但 `status=ERROR` 判为失败、worker 环境带 `DOTAGENTS_DELEGATED` 且已设置时拒绝运行、git 工作区已被改动时额度耗尽或未登录返回 `failed` 而非 `unavailable`（非 git 目录照旧返回 `unavailable`）、配额与登录文案只在错误信息中识别（agy 的 `response` 文本不误判）。
- scan-media-integrity：ffmpeg 现场生成的 MP4、MKV、TS 各判定（ok、随机坏块与零填充判 corrupt 且区间覆盖坏块、moov 表损坏、截断、扩展名与内容不符），白名单外与隐藏文件不记录，续扫跳过未变文件、残缺末行不吞掉新记录。

不再维护：错误输入与前置条件缺失、参数化变体矩阵、平台与挂载边界、系统杂项文件过滤、私有函数与回归细节。

完整门禁通过只证明上述保留范围；行为合同不因测试删减而改变。
