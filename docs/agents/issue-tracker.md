# 票据操作（Beads）

本仓库的票据都存在 Beads 里，在仓库内用 `bd` CLI 操作，票号形如 `dotagents-xxx`。GitHub 只托管代码，不建 issue。

`bd prime` 输出的是 Beads 的通用流程，与本页或用户指令不一致时以后者为准。命令参数查 `bd <命令> --help`。

## 什么时候建票

- 建票：本次不做、留待以后的工作；用户要求建票；skill 流程要求建票。
- 直接做：用户当场交代、本次会话能完成的改动，不必先补一张票。
- 某个 skill 的设计决策与待验收项仍写在 `docs/skills/<name>/design.md`，票据里放链接，不复制正文。

## 常用操作

| 操作 | 命令 |
| --- | --- |
| 找可开工的票（未被阻塞） | `bd ready` |
| 建票前查重（含已关闭） | `bd search "<关键词>"` |
| 列出全部票（默认不含已关闭） | `bd list --all` |
| 读详情、依赖与评论 | `bd show <id>` |
| 建票 | `bd create "<标题>" -t task -p 2 --body-file <文件> --acceptance "<验收条件>"` |
| 建子票 | `bd create` 加 `--parent <父票 id>` |
| 设阻塞：A 要等 B 完成 | `bd dep add <A> <B>` |
| 开工前认领 | `bd update <id> --claim` |
| 记录进展、结论与证据 | `bd comment <id> --file <文件>` |
| 暂缓 | `bd defer <id>` |
| 关闭 | `bd close <id> --reason "<结果与验证证据>"` |

- 标题和正文用简体中文。正文写清目标、范围和相关文件路径，让没看过当前会话的 agent 也能开工。
- 正文较长或含反引号、`$` 时用 `--body-file`、`--file` 传入，避免被 shell 展开。
- 改字段用 `bd update` 的参数；`bd edit` 会打开交互式编辑器，卡住 agent。
- `bd show <id> --json` 不含评论正文，读评论用不带 `--json` 的 `bd show` 或 `bd comments <id>`。
- 两张票之间只能有一种依赖。已用 `discovered-from`（记录“做某票时发现”）关联的，要改成阻塞须先 `bd dep remove`。
- 满足验收条件后才关闭；未验证的部分写进关闭原因，仍需要做的另建票。

## 标签

skill 提到的分诊标签在本仓库使用同名标签，用 `bd create -l <标签>` 或 `bd label add <id> <标签>` 设置：

| 标签 | 含义 |
| --- | --- |
| `needs-triage` | 需要用户判断做不做、怎么做 |
| `needs-info` | 等待补充信息 |
| `ready-for-agent` | 范围与验收条件明确，agent 可直接实施 |
| `ready-for-human` | 需要人来做 |
| `wontfix` | 决定不做 |

## 同步与恢复

- 票据数据库在 `.beads/embeddeddolt/`，不进 git；`git commit` 不包含票据内容。
- 跨机器同步用 `bd dolt push` 和 `bd dolt pull`。与 `git push` 一样，用户要求时才推送；`/roam` 会一并处理。
- 新 clone 没有本地数据库时运行 `bd bootstrap` 从远端恢复。`bd init` 会另建一个与远端分叉的空库，不用于恢复。
