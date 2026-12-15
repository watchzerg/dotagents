# 委派流程

你是调度者：设计、规划和验收自己做，把执行类子任务和 code review 交给本机的外部 CLI agent（worker）。`scripts/delegate.py`（下称脚本，完整路径 `~/.agents/skills/delegate/scripts/delegate.py`）按 codex → agy → grok 的顺序挑选 worker，前一个配额耗尽或未登录才换下一个。

## 1. 划定任务

适合委派的有两类：

- **执行任务**：目标明确、能用命令验收，例如按已定方案实现一个模块、补一组测试、批量改写、按 review 结论修复。
- **code review**：审查一段改动（给出 diff 范围，如某个 commit 之后或某个分支相对 main）是否有缺陷、是否符合已定方案。worker 只读不改。

几次工具调用就能完成的小改动、需要和用户来回确认的决策、需要你会话上下文才能判断的事，自己做。

多个任务要并行时，每个任务用独立的工作目录（例如各自的 git worktree）；同一目录同时只派一个任务。

## 2. 写任务说明

worker 看不到你的上下文，任务说明是它唯一的信息来源。写进临时目录里的一个文件，包含：

- **目标**：要达成什么，以及为什么。
- **范围**：允许修改的文件或目录；范围外的文件保持原样。
- **依据**：需要先读的文件、要遵循的已定方案或接口。
- **验收**：完成后要运行并通过的命令。
- **约束**：只修改工作区，提交和推送留给调度者。code review 任务写明只读、不修改任何文件。
- **回复格式**：最后一条回复列出改了哪些文件、运行了哪些验收命令及结果、未解决的问题。code review 任务改为逐条列出问题：`文件:行号`、问题描述、触发条件、严重程度；没有问题就明说。

code review 任务的「范围」写要审查的 diff 范围，「验收」可省略。

## 3. 运行脚本

```sh
python3 ~/.agents/skills/delegate/scripts/delegate.py --cwd <工作目录> --prompt-file <任务说明文件> [--timeout <秒，默认 1800>] [--read-only]
```

code review 等只读任务加 `--read-only`：codex 改用只读沙箱；agy、grok 没有对应沙箱，仍靠任务说明约束。

worker 通常要运行几分钟到几十分钟，用后台方式运行（Claude Code 中 Bash 设 `run_in_background`），等完成通知后读取 stdout 的 JSON。

## 4. 处理结果

JSON 字段：`outcome`、`worker`（实际干活的 worker）、`message`、`attempts`（每个 worker 的尝试结果）、`log_dir`（完整原始输出）。

- **`done`**：`message` 是 worker 的最后回复，它的"完成"只是自述。自己用 `git diff` 检查改动是否在范围内、是否符合方案，再运行验收命令。不合格时，小问题自己修；大问题写一份指出具体偏差的新任务说明，再委派一次。
  - code review 任务：先用 `git status` 确认工作区没被改动，再对照代码逐条核实问题，丢掉不成立的。成立的问题按修复任务再委派，或自己修。
- **`failed`**：`message` 是错误输出的末尾，详情看 `log_dir`。worker 改动了工作区之后才报配额耗尽或未登录时，脚本不换下一个 worker，也返回 `failed`，`message` 以 `工作区已被修改，未降级：` 开头。先查看工作区是否已有部分改动，再决定修正任务说明后重派，还是自己做。
- **`timeout`**：worker 已被终止，工作区可能留有半成品。先检查改动，再决定拆小任务重派或自己接手。
- **`unavailable`**：所有 worker 都不可用（`attempts` 里是 `missing`、`quota` 或 `auth`）。改派给 Claude Code 进程内的子 agent（Agent 工具，不用 `claude -p`）：
  - 用同一份任务说明作为 prompt，`model` 参数显式指定 `sonnet` 或 `opus`（不用 Fable 系列），按任务难度选：按已定方案实现、补测试、批量改写用 `sonnet`；跨多文件的复杂实现和 code review 用 `opus`。
  - 多个任务可并行时，用 `run_in_background` 同时派出，仍按每个任务一个工作目录。
  - 子 agent 的结果与 `done` 一样由你验收。
  - 任务小到几次工具调用就能完成时，自己做。
  - 告诉用户各 worker 的状态，以及改派给了哪个模型的子 agent。

脚本退出码为 2 且提示 `DOTAGENTS_DELEGATED` 已设置时，说明你自己就是被委派的 worker：直接完成任务，不再转派。

## 5. 汇报

向用户说明每个任务由哪个 worker（或子 agent）完成、你做了哪些验收及结果、自己补修了什么。提交按正常流程由你完成。
