---
name: agent-delegate
description: >-
  Delegate a self-contained coding or research task to an external agent CLI as
  a sub-agent, then verify its work. Ships a generic headless runner
  (scripts/delegate.py + backends.json) with a verified backend for CodeBuddy CLI
  (`codebuddy`/`cbc`), designed to add other agent CLIs later. Use when the user
  asks to assign work to codebuddy/cbc, use CodeBuddy (or another agent CLI) as
  a sub-agent or worker, get a second agent to implement/fix/test/review
  something, or when a task is better run in a separate agent process. Covers
  headless invocation, permissions, prompt templates, structured output,
  timeouts, parsing, acceptance checks and failure recovery. 中文关键词：
  codebuddy、cbc、子agent、委派任务、让 codebuddy 做、外部分工、任务分配、多 agent。
---

# 外部 Agent 子 Agent 委派

把外部 agent CLI 当成**无状态、可隔离的执行代理**：父 agent 负责拆任务、给约束、
验收和提交；被委派的 agent 只负责在指定工作目录里干活。不要把它的话当验收结论，
它的产出必须由父 agent 自己检查。

脚本本身不绑定某个工具：每个 agent CLI 的调用方式写在仓库根 `backends.json` 里，
命令行用 `--backend <name>` 选择（默认 `codebuddy`）。

| backend | 工具 | 状态 |
| --- | --- | --- |
| `codebuddy` | CodeBuddy CLI（`codebuddy` / `cbc`） | ✅ 已实测（见文末「已验证事实」） |

新增其他工具（Trae、Codex、WorkBuddy 等）的步骤见仓库 `README.md` 的「新增 backend」，
没实测通过的 backend 不要写进这里宣称可用。

## 快速开始

优先使用随 skill 提供的封装脚本（已处理 stdin 传 prompt、超时杀进程组、失败分类）：

```bash
python3 ~/.agents/skills/agent-delegate/scripts/delegate.py \
  --backend codebuddy \
  --cwd /path/to/repo \
  --prompt-file /tmp/task.txt \
  --timeout 900 \
  --max-turns 40 \
  --out-dir /tmp/agent-runs/my-task
```

- 也可以 `--prompt "..."`，或 `--prompt-file -` 从 stdin 读。
- `codebuddy` backend 固定传 `-p -y --output-format json`；`-y` 即 `bypassPermissions`，保证工具能跑。
- 需要额外可访问目录时加 `--add-dir DIR`（可重复）。
- 需要机器可读结果时加 `--json-schema FILE_OR_INLINE`，成功后结果在 `structured_output`。
- 想原样透传后端专属参数时用 `--extra-arg=--foo`（可重复）；后端不支持的选项会被忽略并在
  `warnings` 里提示。
- 成功时退出码 0，stdout 直接打印最终答复；完整事件流在 `<out-dir>/stdout.json`，
  错误在 `stderr.log`，摘要在 `summary.json`，提示词在 `prompt.txt`。

等价的手工调用（wrapper 不可用时，以 codebuddy 为例）：

```bash
cd /path/to/repo
codebuddy -p -y --output-format json --max-turns 40 \
  < /tmp/task.txt > /tmp/cb_out.json 2> /tmp/cb_err.log
# 注意 codebuddy 失败时也可能 exit 0！必须检查 result 事件：
jq -r '.[] | select(.type=="result") |
  "subtype=\(.subtype) is_error=\(.is_error) turns=\(.num_turns)\n\(.result)"' /tmp/cb_out.json
```

## 何时用 / 何时不用

适合委派：

- 边界清楚、可独立验证的实现/修复：改一个模块、补测试、跑一条验证命令。
- 只读调研：读若干文件并按要求输出摘要、对照表或结构化结论。
- 需要另一个模型/会话视角的 review、重构、脚本编写。

不要委派：

- 需求还没定、需要反复和用户确认的任务（headless 可能卡在提问工具上）。
- 高风险且不可逆的操作（删数据、git push、改生产配置）——父 agent 自己做或先征得用户同意。
- 和父 agent 同时改同一棵工作树的并行任务；要并行就用独立 worktree/副本。

## 跨 agent 项目约定与 skill 同步

项目规则只维护一份 `AGENTS.md`，各 agent 用入口文件或原生支持来读它：

- **原生读取 `AGENTS.md`**：Codex、CodeBuddy（实测启动日志把项目根的
  `AGENTS.md` 记为 `[project] [always]`）、Trae CLI、Antigravity。
- **`CLAUDE.md`**：仓库根放一个短指针文件，内容只写「先完整阅读 `AGENTS.md`」，
  不复制手册正文，避免多处规则漂移。不要额外创建 `CODEBUDDY.md` 覆盖
  CodeBuddy 对 `AGENTS.md` 的自动加载（除非确实需要 CodeBuddy 专属指令）。
- **提示词层面**：即使对方 agent 会原生加载，委派任务的 prompt 仍建议明确写
  「先阅读 `<cwd>/AGENTS.md` 并遵守」，兼容旧版本、子目录和外部工作区。

全局 skill 的同步规则：

- 唯一事实来源：`~/.agents/skills/<name>/SKILL.md`。
- Codex 原生扫描 `~/.agents/skills`（`codex debug prompt-input` 的 Skill roots 可见）。
- 其他 agent 的全局 skill 目录用符号链接指向源目录，统一由
  `python3 ~/.agents/sync-skills.py` 维护：
  - Claude Code：`~/.claude/skills`
  - CodeBuddy：`~/.codebuddy/skills`
  - Cursor：`~/.cursor/skills`
  - Trae：`~/.trae/skills`
  - Trae CN：`~/.trae-cn/skills`
  - Antigravity：`~/.gemini/config/skills`
- 新增或修改 skill 后运行一次 `python3 ~/.agents/sync-skills.py`；脚本幂等，
  不覆盖同名真实目录/文件，遇到指向别处的旧链接会报告冲突（`--force` 才改链，
  `--dry-run` 可预览）。不要把 skill 复制成多份拷贝。

## 任务规划与提示词模板

写 prompt 时按「目标 + 约束 + 验证 + 输出格式」四件事写全，让它一次做完：

```text
你是执行子任务的工程代理。工作目录：<绝对路径>。

目标：
<一句话说明要改什么/回答什么>

背景与相关文件：
- <文件路径与要点>
- 先阅读 AGENTS.md（若存在）和上述文件，遵守仓库约定。

约束：
- 只修改 <允许的文件/目录>；不要改动无关文件，不要执行 git commit/push。
- 不要安装依赖、不要联网、不要修改测试文件（按任务需要增删）。
- 不要向用户提问；遇到歧义按保守方案处理，并在报告中说明假设。
- 完成后必须运行 <验证命令>，失败就修到通过。

最终回复格式：
1) 改动文件列表 2) 关键改动说明 3) 验证命令与输出摘要 4) 未解决风险
```

要点与经验：

- **只读任务**第一句写「只读任务，不要修改任何文件」，验收时用 `git status` 确认无改动。
- 显式提到 `AGENTS.md` / 项目规范文件；被委派的 agent 会读它，但不会自动猜到你的全部约束。
- 写明测试命令（例如 `.venv/bin/pytest -q`），不要假设它在 PATH 里能找到项目环境。
- 要求「运行验证并回报结果」；它可能只自己声称通过，父 agent 仍要亲自复跑。
- 长 prompt 一律走文件或 stdin，不要塞进命令行参数。
- 提示词里不要放密钥/凭据。

## 输出解析与退出码

headless JSON 输出通常是大量 `message` / `function_call` / `reasoning` 事件，
只有下面这种 `result` 事件是需要给调用方看的最终结果（codebuddy 实测格式）：

```json
{"type":"result","subtype":"success","is_error":false,"result":"...","session_id":"...",
  "num_turns":...,"duration_ms":...,"permission_denials":[],"usage":{...}}
```

`--json-schema` 模式下正文可能在 `structured_output`，`result` 为空。
解析逻辑由 `backends.json` 的 `result` 字段描述（事件类型字段、成功子类型、is_error 字段），
换 backend 不需要改脚本。

封装脚本退出码（所有 backend 统一）：

| 退出码 | 含义 | 处置 |
| --- | --- | --- |
| 0 | 成功且拿到了 `result`，`is_error=false` | 进入父 agent 验收 |
| 2 | 超时，脚本只杀自己启动的进程组 | 检查工作区是否已有半成品；拆小任务或加大 timeout 后继续 |
| 3 | 认证失败/过期（401） | 停止自动重试，请用户按 `login_hint` 交互登录 |
| 4 | 任务失败：`is_error=true`、`subtype!=success`、非零退出 | 看 `result` / `stderr_tail`，改 prompt 或拆任务重跑 |
| 5 | 输出为空/损坏/缺少 `result` | 看 `stdout.json`、`stderr.log`；不要当成功 |
| 6 | 环境/参数/配置问题：找不到可执行文件、目录不存在、backend 配置错误、参数冲突 | 修环境、参数或 `backends.json` |

**关键坑：codebuddy 在 401、空输出等失败场景也可能返回进程退出码 0。**
必须看 `result` 事件（或 wrapper 退出码），不能只看进程 `$?`。

`--output-format stream-json --verbose` 会逐行输出进度事件（JSONL，最后一行仍是
`type=result`），适合需要边跑边监控的长任务；wrapper 也能解析这种逐行输出。

## 验收清单（父 agent 必做）

1. **读结果**：先看 wrapper 打印的 `status`、`exit_code`、`session_id` 和最终文本；
   失败就按上表分类，不要盲目重跑。
2. **看改动范围**：`git status --short` / `git diff --stat`，确认只改了允许的文件；
   只读任务应立即检查仓库是否被意外修改。
3. **看关键 diff**：不只是统计，确认没有偷改测试、没有绕过需求、没有留下调试代码。
4. **亲自跑验证**：在父 agent 里跑测试/lint/构建，输出以自己跑的为准。
5. **检查副作用**：临时文件、生成物、依赖文件、配置改动是否应清理或提交。
6. 失败/偏题时：先说明具体差在哪，再决定「带着精确反馈续跑同一会话」或「重置后重开」；
   涉及改文件时，重跑前先确认上一轮改动是否需要保留或回滚，避免重复修改。

## 鲁棒性与意外情况

- **不要乱杀进程**：本机可能同时有用户自己的交互式 agent 会话。
  超时/中断只杀本次启动的 PID/进程组（wrapper 用 `start_new_session=True` +
  `killpg`，先 TERM 后 KILL）。不要用 `pkill codebuddy` 这类全局命令。
- **macOS 没有 `timeout` 命令**：不要依赖它，用 wrapper 的 `--timeout`。
- **任务跑飞**：用 `--max-turns` 设上限（简单任务 10–20，普通改动 30–40，大任务 60）；
  达到上限会返回 `subtype=error_max_turns` / `is_error=true`。
- **权限拒绝**：`-y` 下 HIGH/CRITICAL 级别仍可能被拦；`result.permission_denials`
  非空时 wrapper 会警告但仍可能退出 0——务必人工看工作区是否真的完成了任务。
  不要为了绕过限制去开 `CODEBUDDY_IS_SANDBOX=1`（高风险，需明确授权）。
- **并发**：多个调用同时改同一仓库会互相覆盖；并行任务请用独立 worktree/副本，
  并分别指定不同 `--out-dir`。
- **输出卫生**：`stdout.json` 可能很大（含完整系统提示词和工具记录），不要整份贴进
  上下文；用 wrapper 摘要或 `jq` 只取 `type=="result"` 和 `function_call` 事件。
- **不要提交运行目录**：`--out-dir` 默认建在系统临时目录（前缀 `agent_delegate_`），
  保持留在仓库外。

### CodeBuddy backend 专属备注

- **认证过期（实测真实发生过）**：访问令牌会过期；表现为 wrapper 退出码 3 / 手工调用
  stdout 为空、stderr 含 `401 Authentication required ... /login`。
  处置：告诉用户在交互终端运行 `codebuddy` 后输入 `/login`；**不要循环重试**。
  交互式会话和 headless 调用共用本机登录态。
- **模型/过载**：默认模型实测为 `hy4.1-flash`；可用 `--model` 指定
  （见 `codebuddy --help` 的模型列表），用 `--fallback-model` 做 `-p` 模式回退。
- **目录信任**：`~/.codebuddy/settings.json` 的 `trustedDirectories` 当前包含本仓库；
  在仓库外目录实测也可运行，但涉及外部目录时优先用 `--add-dir` 显式授权。
- **会话续跑**：wrapper 透传 `--resume <session_id>` / `--session-id <uuid>`；
  重跑前先确认目标会话存在。该参数在本次实测中因令牌过期未完成验证，
  首次使用先用一个只读小任务确认行为。
- **CodeBuddy 有自己的长期记忆**：事件流里会出现 memory system-reminder，
  它可能读写 `~/.codebuddy/projects/<project>/memory`。不要把关键约束只写在请求里
  却不检查是否被遵守；验收以仓库实际状态为准。
- **超时后的清理**：wrapper 已杀进程组；仍可检查 `pgrep -fl codebuddy` 是否有残留，
  但只按 PID 处理自己启动的进程。

## 已验证事实（CodeBuddy 2.191.6，macOS）

- `codebuddy -p -y --output-format json` 可无交互完成读写文件、执行 Bash、编辑代码。
- prompt 通过 stdin 传入可用（`printf ... | codebuddy -p --output-format json`），
  避免长参数和转义问题。
- `--json-schema` 可用，结果在 `result` 事件的 `structured_output`。
- `-p` 模式下 `permissionMode=bypassPermissions`；JSON 输出含 `system/init` 信息
  （默认模型 `hy4.1-flash`、可用工具列表等）。
- 实测通过：仓库只读分析（正确引用文件行号）、临时 git 仓库 bug 修复 + pytest 通过且
  未改测试文件、Write/Bash 工具调用、超时杀进程组后无子进程残留。
- 认证过期时进程退出码为 0、stdout 为空、stderr 为 401 文本——wrapper 已覆盖此分支。

## 文件

- `scripts/delegate.py`：通用委派封装脚本（stdlib only，无第三方依赖），按 `backends.json`
  构造命令、解析结果、分类失败。
- `backends.json`：各 agent CLI 的后端配置（`bin` / `base_args` / `options` 映射 /
  `result` 解析规则 / `auth_pattern` / `login_hint`）。
- `tests/`：用假 CLI 覆盖成功、认证失败、超时、空输出、任务失败、选项映射等路径，
  修改脚本或新增 backend 后运行 `python3 -m unittest discover -s tests -v`。
- 部署方式（软链接到 `~/.agents/skills/agent-delegate` 等）见 `README.md`。