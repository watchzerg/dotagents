# delegate 调研快照

调研日期：2026-12-01 至 2026-12-02。用途：为 `delegate` 的设计（[design.md](design.md)）提供依据。

本机版本：`claude` 2.1.326、`codex` 0.172.0、`agy` 1.5.18、`grok` 1.0.92，均在 macOS 上运行。

标注：
- **实测**：在会话临时目录中实际运行过。
- **文档**：只读了文档、源码或程序内字符串，没有运行。

## 结论速览

| 项目 | codex | agy | grok |
| --- | --- | --- | --- |
| 无人值守调用 | `codex exec`（实测） | `agy -p`（实测） | `grok -p`（实测） |
| 冒烟测试（建文件 + 跑 shell） | 退出码 0，约 17 秒 | 退出码 0，约 24 秒 | 退出码 0，约 18 秒，$0.048 |
| 父进程环境变量传到 worker 的 shell | 能（实测） | 能（实测） | 能（实测） |
| 配额耗尽的识别方式 | 退出码 1 + 文案（源码，未触发） | JSON `status=ERROR` + 文案（程序字符串，未触发） | 退出码 1 + 错误标识（程序字符串，未触发） |
| 事先查询剩余额度 | 无 | 无（只有交互界面的 `/usage`） | `grok usage` 在本机报错，不可用（实测） |
| 认 `disable-model-invocation` | 不认，需 `agents/openai.yaml`（文档） | 程序含该字段，疑似认（未测） | 认（随 CLI 附带的文档，未测） |

冒烟测试的内容：在空的临时目录里让 worker 创建内容为 `hi` 的 `hello.txt`，再用 shell 命令把环境变量 `DOTAGENTS_DELEGATED`（父进程设为 `1`）写进 `env.txt`。三个 worker 都正确完成。

## Claude Code：skill 的调用控制

文档：<https://code.claude.com/docs/en/skills>

| frontmatter | 用户输入 `/name` | 模型通过 Skill 工具调用 | description 进上下文 |
| --- | --- | --- | --- |
| 默认 | 可以 | 可以 | 进 |
| `disable-model-invocation: true` | 可以 | 被拒 | 不进 |
| `user-invocable: false` | 不可以（从 `/` 菜单隐藏） | 可以 | 进 |

Claude Code 没有"允许显式调用、禁止按描述匹配自动触发"的单独开关。`disable-model-invocation: true` 会把模型发起的所有调用都拦掉，包括 CLAUDE.md 规则要求的调用。

实测：在临时项目里放一个 `probe` skill，正文是"运行 `echo PROBE_RAN > probe.out`"，用 `claude -p ... --model sonnet` 测试。

| 用例 | skill 配置 | 触发方式 | 结果 |
| --- | --- | --- | --- |
| a | `disable-model-invocation: true` | 用户 prompt 为 `/probe` | 执行 |
| b | 同上 | prompt 要求模型通过 Skill 工具调用 | 被拒，未执行 |
| c | 同上 | CLAUDE.md 写"任何任务先运行 probe skill" | 被拒；模型随后 Read 了 SKILL.md，但没有执行 |
| d | 同上 | CLAUDE.md 写"任何任务先读 `.claude/skills/probe/SKILL.md` 并照做" | 执行（经 Read，不经 Skill 工具） |
| e | 默认（可被模型调用） | prompt 内容与 description 相符，但没有点名 skill | 自动触发并执行 |

用例 b、c 中 Skill 工具的拒绝原文：

> Skill probe cannot be used with Skill tool due to disable-model-invocation. Ask the user to run /probe themselves — it cannot be invoked via the Skill tool. Do not replicate this skill's workflow by other means — it is reserved for explicit user invocation.

用例 c 中模型没有执行，正是因为拒绝原文里的"Do not replicate this skill's workflow by other means"。

经 Read 加载时，skill 机制不生效：`$ARGUMENTS` 替换、`` !`cmd` `` 预执行、`allowed-tools`、`model`、`hooks` 等 frontmatter 都不起作用。

以上每个用例只跑了一次，模型的遵从程度可能有波动。

## codex（Codex CLI 0.172.0）

文档：<https://learn.chatgpt.com/docs/non-interactive-mode>、<https://learn.chatgpt.com/docs/build-skills>

源码：<https://github.com/openai/codex/blob/main/codex-rs/protocol/src/error.rs>、<https://github.com/openai/codex/blob/main/codex-rs/exec/src/lib.rs>

**调用参数**（来自 `--help`，实测）：

- prompt：`codex exec [PROMPT]`。PROMPT 为 `-` 或省略时从 stdin 读取。
- stdin 不是终端时 codex 也会去读它，所以要接上 `</dev/null` 或直接用 stdin 传 prompt。
- 工作目录：`-C/--cd DIR`。
- 写权限：`-s workspace-write`。`exec` 本身不弹审批。旧参数 `--full-auto` 已废弃。
- 输出：`--json`（JSONL）、`-o/--output-last-message FILE`。
- 其他：`--skip-git-repo-check`、`--ephemeral`。

**JSONL 事件顺序**（实测）：`thread.started` → `turn.started` → `item.*`（包括 `agent_message`、`command_execution`）→ `turn.completed`（带 token 用量，没有额度快照）。

**退出码**：
- 成功为 0（实测）。
- 不重试的错误、回合失败或中断时为 1（源码）。
- 模型正常结束回合但任务没做完，仍然是 0。

**配额耗尽**（源码，未触发）：
- 对应的错误类型是 `UsageLimitReached`，不重试。它和 429 限流（`RateLimitExceeded`，会自动重试）、认证失败（`RefreshTokenFailed` / 401）是不同的错误类型。
- 文案（撇号是 U+2019，匹配前先归一化为 `'`）：
  - `You’ve hit your usage limit. … or try again at <time>`
  - `You’ve hit your usage limit for {limit_name}. …`
  - `Your workspace is out of credits. …`
  - `You hit your spend cap …`
- 识别时匹配子串：`hit your usage limit`、`out of credits`、`spend cap`。

**skill**（文档）：
- codex 会读 `~/.agents/skills`，frontmatter 只认 `name`、`description`，不认 `disable-model-invocation`。
- 要关掉隐式调用，在 skill 目录放 `agents/openai.yaml`，写 `policy: allow_implicit_invocation: false`。关掉后用 `$skill` 显式提及仍然有效。

**环境变量**：`shell_environment_policy` 默认继承全部变量，只排除名字里带 KEY、SECRET、TOKEN 的（文档）。`DOTAGENTS_DELEGATED` 能传进沙箱（实测）。

## agy（Antigravity CLI 1.5.18）

文档：<https://antigravity.google/docs/cli/headless.md>（skill 相关文档地址返回 404）

**政策**：没有找到官方博客、更新日志或服务条款原文，只有官方论坛上 Google 员工的回复，而且口径不一致。

- 2026-10-05 员工回复（<https://discuss.ai.google.dev/t/is-invoking-the-official-antigravity-cli-from-codex-allowed/186952>）：
  - 原话："Yes, the workflow you described is completely fine."
  - 条件：本机个人使用；不做成多人共用的转发服务；不高频轮询；由未修改的官方 agy 自己处理认证和后端调用。
  - 无人值守调用与交互使用共用同一份配额和限流。
- 相反的说法：
  - 补充条款第 6 节禁止"using third party software, tools, or services to access the Service"。
  - 另有员工回复：把 agy 包成本地 MCP 服务器给第三方 agent 用不被允许；个人消费级登录下，不支持 Claude Code、Codex 等第三方编码 agent 编排 agy。
- 员工也声明论坛回复不是正式的法律解释。

**调用参数**（来自 `--help`，实测；部分为文档）：

- prompt：`agy -p "<prompt>"`。文档说 stdin 管道传 prompt 不可靠，应作为参数传。
- 工作目录：没有 `--cwd`，要在项目目录里启动。`--add-dir` 可以追加目录。
- 权限：`--dangerously-skip-permissions` 全部放行；也可以用 `--mode accept-edits|auto|plan`。
  - 从 v1.5.7 起，`-p` 默认是 `auto` 模式。
  - 拿不到批准的操作会被悄悄拒绝：退出码仍是 0，只在 stderr 留提示。
- 输出：`--output-format text|json|stream-json`。
  - json 实测结构：`{"conversation_id", "status": "SUCCESS", "response", "duration_seconds", "num_turns", "usage"}`。
  - `status` 可能的取值：`SUCCESS|ERROR|CANCELED|INTERRUPTED|INVALID|WAITING|RUNNING`。失败时带 `error` 字段。
- 超时：`--print-timeout <dur>`，默认 0，即无限等待。
- 其他：`--disable-slash-commands` 会在 print 模式下关掉斜杠命令和 skill 展开。
- 未登录时直接报 `authentication required` 退出，不会挂住（文档）。

**配额耗尽**（程序字符串与 `agy changelog`，未触发）：
- 文案：`You have exhausted your quota on this model.`、`Your organization's prepaid balance is insufficient. …`；论坛报告中出现过 `RESOURCE_EXHAUSTED (code 429)`。
- 分钟级限流和容量不足（503 `MODEL_CAPACITY_EXHAUSTED`）会自动等待重试，最长约 4 分钟。
- 消费上限、预付余额、每周额度耗尽会立即停止当前回合。

**额度数据**：只有 statusline 输入的 JSON 里有 `.quota`。每个额度桶带 `remaining_fraction` 或 `remaining_amount`，以及 `reset_in_seconds`。无人值守模式下没有查询命令。

**skill**：
- agy 从 `~/.gemini/config/skills` 和 `~/.agents/skills` 发现 skill（1.5.16 更新日志）。
- 程序里含 `disable-model-invocation` 字段，疑似认 Claude 的写法；没有文档，未实测。

## grok（Grok Build 1.0.92）

文档：随 CLI 安装的 `~/.grok/docs/user-guide/*.md`。没有查在线的 xAI 文档。

**调用参数**（实测）：

- 实测命令：`grok -p "<prompt>" --cwd <dir> --permission-mode bypassPermissions --output-format json </dev/null`。
- prompt 的其他传法：`--prompt-file <path>`；`-p` 不带值时读 stdin。
- 坑：`-p` 后面的词如果和子命令同名（例如 `update`），会被当成子命令。所以用 `--prompt-file` 或 `--` 传 prompt。
- 权限：`--permission-mode bypassPermissions`，或 `--always-approve` / `--yolo`。没有终端时，未批准的工具调用一律拒绝。
- 输出：`--output-format plain|json|streaming-json|streaming-messages-json`。
  - json 实测字段：`text`、`stopReason`、`sessionId`、`usage`、`num_turns`、`total_cost_usd` 等。
  - 失败时输出 `{"type":"error","message":...}`（文档）。
- 退出码（文档）：0 成功；1 任意错误（认证、网络、运行时或 hook 拦截）；130 被 SIGINT 中断；143 被 SIGTERM 终止。
- 超时：没有内置超时，只有 `--max-turns`。调用方要自己限时。

**配额耗尽**（程序字符串，未触发；文档没有专门章节）：
- 错误标识：`usage_limit_reached`、`usage_pool_exhausted`（额度耗尽）、`rate_limited`、`global_rate_limit`、`concurrency_limit`（暂时性）、`unauthorized`（认证）。
- 429 会在内部自动重试。

**额度查询**：
- `grok usage` 实测报错：`` `grok usage` can't show your plan's usage here yet. Run /usage inside grok instead. ``
- `grok models` 在已登录时仍提示 "You are not authenticated."，不能用来检查登录状态。

**skill**（文档）：
- 认 `disable-model-invocation: true`：设置后 skill 只能用斜杠命令调用。
- 另有 `user-invocable: false`、`when-to-use`，以及配置项 `[skills] disabled`。

**使用条款**：没有查在线条款。随 CLI 附带的文档说 CI/自动化场景建议用 API key（`XAI_API_KEY`）认证。本机用的是订阅登录（`~/.grok/auth.json`），这种登录能否用于自动化调用未确认。
