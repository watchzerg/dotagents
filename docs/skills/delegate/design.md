# delegate 设计说明

Claude Code 主会话负责设计、规划和调度。执行类子任务交给本机的其他 CLI agent（下称 worker），最初按 codex → agy → grok 的顺序降级；2026-12-26 移除 codex 与 grok，目前只用 agy，见文末「移除 codex 与 grok」一节。下文早期决策中关于 codex、grok 的内容保留为历史记录。

状态：已实现（2026-12-02），尚未在真实会话中验收。各 CLI 的调研依据见 [research.md](research.md)。

## 关键决策（2026-12-02）

### 规则放在哪里

- **调度流程做成用户级 skill `skills/delegate/`，`global/AGENTS.md` 只加一条限定 Claude Code 的规则。**
  - 四个 harness 共享同一份 AGENTS.md。如果把"把活派给别的 CLI"写成通用规则，codex 读到也会去派活，形成层层转包。
  - 降级顺序、调用参数、配额识别这些细节放在 skill 里，不常驻每个会话的上下文。
- **不把 `~/.claude/CLAUDE.md` 拆成独立文件。** 那样会打破四个 harness 共享一份规则的结构，而且 setup-dotagents 会把它当作冲突报错。

### 触发方式：只允许显式触发

目标：用户输入 `/delegate`，或者全局规则要求时，可以触发；模型不能因为"任务看起来匹配描述"就自动触发。

- **四个 harness 都关掉按描述匹配的自动触发。**
  - SKILL.md 设 `disable-model-invocation: true`：Claude Code 和 grok 文档确认认这个字段；agy 程序里也有这个字段，但没实测。
  - codex 不认这个字段，另加 `agents/openai.yaml`，写 `policy: allow_implicit_invocation: false`。
  - 按约定，这类 skill 的 description 只写给人看的一行摘要。
- **流程正文放在 `references/workflow.md`，SKILL.md 只写一句"按 references/workflow.md 执行"。**
  - 设了 `disable-model-invocation: true` 后，Claude Code 的 Skill 工具会拒绝一切由模型发起的调用，包括 CLAUDE.md 规则要求的调用（research.md 用例 b、c）。
  - 拒绝信息还明确要求"Do not replicate this skill's workflow by other means"。实测中，模型因此不会再去照着 SKILL.md 自己执行（用例 c）。
  - 改为让全局规则直接指向一份普通参考文档，模型通过 Read 读取并照做，不经过 Skill 工具，也就不会碰到这条拒绝信息。用例 d 证明 Read 路径可以执行，但用例 d 读的是 SKILL.md，指向 references 的写法还要单独验收。
  - 用户输入 `/delegate` 时，会加载 SKILL.md，再跳转到同一份 workflow.md，两条入口走同一套流程。
- **全局规则写在 `global/AGENTS.md`「多 agent 协作」一节**：Claude Code 主会话中，执行类子任务读取 `~/.agents/skills/delegate/references/workflow.md` 并按其委派；其他 harness 与 worker 不执行该流程。

  路径写 `~/.agents/skills/...`：setup-dotagents 在所有机器上都建这个中转目录，与具体 harness 无关。

### 调度脚本 `scripts/delegate.py`

- **哪个 worker 能用、怎么调用、怎么识别配额耗尽，全部由脚本判断，模型不判断。** 各 CLI 报错方式不同，写在代码里结果才稳定，也能用假的 CLI 做测试。脚本只用 Python 标准库。
- **接口**：`delegate.py --cwd DIR --prompt-file FILE [--timeout SECONDS]`。
  - stdout 输出一个 JSON，包含：
    - 最终使用的 worker；
    - 结果分类（完成、任务失败、超时、全部不可用）；
    - worker 的最后一条回复；
    - 每次尝试的记录；
    - 完整原始输出的日志文件路径。
  - 原始输出只写文件，不进 stdout，避免撑大 Claude 的上下文。
- **顺序固定为 codex → agy → grok**，写成脚本常量。PATH 上找不到的 CLI 直接跳过。
- **只在 worker 不可用时降级**：不可用指配额耗尽、未登录、没有安装。
  - 超时、任务失败、其他错误都不降级，直接把结果返回给 Claude，由 Claude 决定下一步。
  - 原因一：任务做了一半时，工作区已被改过，换下一个 worker 重跑会叠加改动。
  - 原因二：Google 员工的论坛回复要求不高频轮询 agy。
- **不缓存配额状态**：每次调用都从 codex 开始试。配额耗尽时 worker 会很快报错，代价很小。等实际用起来发现频繁白试时再加缓存。
- **各 worker 的调用方式：**

  | worker | 命令要点 | 判定结果 | 识别配额耗尽 |
  | --- | --- | --- | --- |
  | codex | `codex exec -C DIR -s workspace-write --skip-git-repo-check --json -o LAST -`，prompt 从 stdin 传入 | 退出码 + JSONL 中的 `error` / `turn.failed` 事件 | 把 `’` 归一化为 `'` 后，匹配 `hit your usage limit`、`out of credits`、`spend cap` |
  | agy | 以 DIR 为工作目录启动 `agy -p PROMPT --dangerously-skip-permissions --output-format json --print-timeout …` | JSON 的 `status` 字段，不只看退出码（权限被拒时退出码仍为 0） | `exhausted your quota`、`RESOURCE_EXHAUSTED`、`prepaid balance` |
  | grok | `grok --prompt-file F --cwd DIR --permission-mode bypassPermissions --output-format json` | 退出码 + JSON 中 `type=error` | `usage_limit_reached`、`usage_pool_exhausted` |

  - 三个 worker 都用各自 CLI 的默认模型，不做配置。
  - 超时统一由脚本控制子进程（默认 30 分钟）。agy 还额外设置 `--print-timeout`，因为它默认无限等待。
- **防止层层转包**：脚本启动 worker 时设置环境变量 `DOTAGENTS_DELEGATED=1`；脚本发现这个变量已经存在就拒绝运行，并报错退出。三个 CLI 都实测确认这个变量能传到 worker 执行的命令里。

### 分工与验收

- **worker 只改工作区，不提交、不推送**，这一条写进每次任务说明。提交仍走 Claude 主会话的正常流程，用户的 `/commit` 等规则照常生效。
- **Claude 必须自己验收，不能把 worker 的"完成"当作结论。**
  - codex 在任务没做完时也可能返回 0。
  - agy 被拒的操作只在 stderr 提示一句，退出码仍是 0。
  - 所以 Claude 拿到结果后，要自己看 `git diff`，并运行相关测试或门禁。
- **任务说明的写法放在 workflow.md**：目标、工作目录、允许修改的范围、验收命令、禁止事项（不提交、不推送、不改范围外的文件），以及最终回复的格式。worker 看不到 Claude 的上下文，任务说明是它唯一的信息来源。
- **一次调用只派给一个 worker。** Claude 想并行派多个任务时，要保证它们用不同的工作目录（例如不同的 git worktree）。脚本不做并发协调。
- Claude Code 的 Bash 工具前台运行最长 10 分钟，所以 workflow.md 要求用后台方式运行脚本，等完成通知。

### 用户已确认的风险（2026-12-02）

- **agy、grok 以全部放行、不进沙箱的权限运行**：这两个 CLI 无人值守时拿不到批准的操作会被拒绝，想改文件、跑命令只能全部放行。codex 用 `workspace-write` 沙箱，只能写工作目录。
- **使用政策**：用户在 Antigravity 官方负责人的公开发言中确认，允许其他 harness 调用 agy，不再另行核实。grok 订阅登录用于自动化调用同样由用户承担风险。

### 测试

- 脚本测试放 `tests/delegate/`。在临时目录里放三个假的 `codex`、`agy`、`grok` 可执行文件，按需输出成功结果、配额耗尽文案、未登录或普通错误，再通过 PATH 让脚本调用它们。
- 覆盖的核心规则：
  - 降级顺序；
  - 只在不可用时降级；
  - 遇到任务失败不降级；
  - 环境变量防转包；
  - agy 退出码为 0 但 `status=ERROR` 时判为失败。
- 真实 CLI 的调用不写成自动化测试，留到验收。
- 测试中的配额、认证文案取自 research.md；真实文案核对后若有出入，同时改脚本与测试。

## 扩展：code review 委派与子 agent 兜底（2026-12-15）

- **code review 也委派给 worker。** 任务说明写明只读、给出 diff 范围，回复逐条列出 `文件:行号`、问题、触发条件、严重程度。Claude 先用 `git status` 确认工作区未被改动，再逐条核实，成立的问题再按修复任务委派或自己修。脚本不区分任务类型，不需要改动；codex 的 `workspace-write` 沙箱不阻止只读任务。
- **所有 worker 都不可用时，改派 Claude Code 进程内子 agent（Agent 工具），不用 `claude -p`。**
  - Agent 工具能显式指定 `model`，能在后台运行并发完成通知，能用 SendMessage 追问。`claude -p` 要自己处理权限、输出与超时，而且和主会话用同一份 Claude 额度，不多出额度。
  - 模型按全局规则显式指定：常规执行任务用 sonnet，跨多文件的复杂实现与 code review 用 opus，不用 Fable 系列。
  - 小任务仍由主会话自己做。
- **review 任务用 `--read-only`**：codex 改用 `-s read-only` 沙箱，只读由沙箱强制；agy、grok 没有对应沙箱，靠任务说明约束和 Claude 事后 `git status` 检查。
- **中途额度耗尽不降级**：脚本在每个 worker 运行前后，用临时 index 计算整个工作树（含未跟踪文件）的 tree hash。判为 quota/auth 但工作区已变化时，返回 `failed`，不换下一个 worker，避免在半成品上叠加改动。`--cwd` 不在 git 仓库内时无法判断，照旧降级。
- **配额、登录文案只在错误信息里匹配**：原先在整个 stdout 里匹配，codex `--json` 的 stdout 含命令输出（如读到的源码），任务失败且代码里有 `unauthorized` 等字样时会误判为不可用并降级。现在 codex 只看 stderr 与 JSONL 的 `error`、`turn.failed` 事件，agy 看 stderr 与 JSON `error` 字段，grok 看 stderr 与 `type=error` 的 `message`。
- **其他 harness 内部的子 agent 不限制。** 用户确认（2026-12-15）：worker 不能再转给外部 CLI（规则 + `DOTAGENTS_DELEGATED`），但可以用自己 harness 内的子 agent。

## 移除 codex 与 grok（2026-12-26）

- 用户的 codex 订阅到期、grok 暂停订阅，worker 只剩 agy。脚本删去 `Codex`、`Grok` 类，测试替身同步去掉。
- 保留 `WORKERS` 列表与逐个尝试的循环：恢复某个 worker 只需加回它的类和列表项。
- 工作区快照检查仍保留：agy 改了工作区后才报配额耗尽时返回 `failed`，避免 Claude 按 `unavailable` 改派子 agent，在半成品上叠加改动。
- `--read-only` 参数一并删除：它只对 codex 的沙箱生效，agy 没有对应沙箱。code review 任务的只读约束只剩任务说明和 Claude 事后的 `git status` 检查。
- 仍保留 `agents/openai.yaml`：它约束的是 Codex 作为 harness 时的 skill 触发方式，与 worker 无关。
- 以后恢复 codex 或 grok 时，从 git 历史找回对应的类、`--read-only`（codex）与测试。

## 待验收

已验证（2026-12-02）：用收窄的 PATH 让脚本分别只能找到 codex、agy、grok，各自真实完成一个建文件的小任务（耗时 11 到 24 秒），降级记录、最后回复的提取均正确。

- 三个 worker 配额耗尽时的真实输出与退出码都没有触发过，识别规则只依据源码、程序字符串与论坛报告。第一次真实遇到时，要把原始输出记进 research.md 并核对规则。
- Claude Code 中，全局规则指向 `references/workflow.md` 时，模型是否稳定地 Read 并执行。research.md 用例 d 测的是读 SKILL.md，而且只用 sonnet 跑过一次。
- agy 是否真的认 `disable-model-invocation`；codex 的 `allow_implicit_invocation: false` 是否只关掉隐式调用。
- grok、agy 设了 `disable-model-invocation` 后，在 worker 会话中是否确实不会自动触发 delegate。
- ~~Claude 主会话完整跑通一次：派活 → worker 修改 → Claude 验收 → 提交。~~ 2026-12-15 已跑通：本节的三项修复由 codex 实现，Claude 审查 diff 并重跑门禁，一次通过、无需补修。这次是用户明确要求委派，不能证明全局规则会让 Claude 在普通任务中主动委派（见下一条）。
- 快照用 `git add -A` 把未跟踪文件写成 git 对象，工作目录里有大量未跟踪的大文件时会变慢并占用 `.git` 空间；实际遇到再改。
- Ubuntu 上未验证。
- code review 委派：回复格式是否便于逐条核实；agy、grok 做 review 时是否遵守只读约束。codex 的 `--read-only` 已实测（2026-12-15）：让它建文件，它报告目录只读，文件未建出。
- `unavailable` 时 Claude 是否改派进程内子 agent 并显式指定 `model`。
