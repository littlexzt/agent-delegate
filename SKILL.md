---
name: agent-delegate
description: >-
  Claude Code 作为主 agent 时的任务编排与外部 agent 派活工具：主 agent 负责理解需求、
  拆解任务、写清「自验门槛」与验收标准，把边界清晰、可自验的编码/调研/审查/批量修改
  任务无交互地委派给本机其他 agent CLI（自动探测本机已登录可用的后端，本机优先 doubao，
  也支持 codebuddy/cbc、codex），并可让主 agent 同时装环境/下数据实现并行；最后由主
  agent 亲自验收、跑训练/最终 debug。内置防递归、失败自动切换与审计记录，目标是高效
  完成任务的同时尽量少消耗主 agent 的 token。适用于：给其他 agent 派活、分工、多 agent
  协作、第二意见 review、后台执行子任务、并行开发、让我以外部 agent 实现/修复/测试/调研。
  中文关键词：子agent、派活、委派任务、多 agent、让其他 agent 做、doubao、codebuddy、
  cbc、codex、自动探测、主 agent、并行、自验门槛、验收、省 token。
---

# 以 Claude 为主 agent 的外部 Agent 委派与编排

**你是主 agent（Claude），负责拆解、分工、监控与验收，不是默认的体力执行者。**
外部 agent 是在指定工作目录里干活的无状态执行代理。不要相信它的口头结论，产出必须
由你自己检查。

本 skill **只安装给 Claude**（软链接在 `~/.claude/skills/agent-delegate`），不要链接到
其他 agent 的 skills 目录；脚本通过 `never_delegate`、提示词边界和 `AGENT_DELEGATE_DEPTH`
拒绝递归/互相派活。换机/换工作区时运行 `python3 scripts/setup.py` 可幂等复建软链、工作区
`CLAUDE.md`（模板在 `setup/CLAUDE.md`）并移除 `.claude/settings.local.json` 中
`skillOverrides.agent-delegate` 的 `name-only`/`off` 覆盖（保留其他设置），详见 README。

## 核心原则：把时间花在哪里

省主 agent token 的关键是**分工**，不是把所有事都丢出去：

- **主 agent 做**：理解需求、方案设计、拆任务、定验收标准；**长耗时但低 token 的等待型
  工作**（装环境、下载依赖/数据、构建）；**训练/评测等长跑任务**；跨模块集成、最终
  debug；最终验收。
- **委派给外部 agent（本机优先 doubao）**：边界清晰、能独立自验的编码/改代码/补测试、
  调研/审查、文档、机械批量修改。任务书必须带**自验门槛**，让它自己验证、自己先修一轮
  再交付。
- **可并行时并行**：例如 doubao 在仓库里写代码，主 agent 同时在 `.venv/` 或系统里装
  环境/下数据。前提是写入范围不冲突（子 agent 只动源码/测试，主 agent 只动环境与数据，
  或使用独立 worktree）。不要一边让子 agent 改文件一边主 agent 改同一批文件。

### 任务分工决策表

| 工作类型 | 谁来做 | 说明 |
| --- | --- | --- |
| 需求澄清、技术方案、任务拆解、验收标准 | 主 agent | 需要全局上下文和判断，不委派 |
| 装环境、装依赖、下载数据/模型、构建镜像 | 主 agent | 耗时长但几乎不耗 token；可后台/与子 agent 并行；卡住时主 agent 自己排查 |
| 训练、评测、长跑实验、看指标 | 主 agent | GPU/环境强相关、需要多轮观察，适合主 agent 直接掌控 |
| 边界清楚的编码/改模块/重构/补测试 | 委派（doubao） | 必须写清文件范围 + 自验门槛；子 agent 自验通过再交付 |
| 只读调研、代码审查、第二意见 | 委派 | 第一句写「只读任务，不要修改任何文件」 |
| 大批量机械修改/文档整理 | 委派 | 要求跑完项目测试或逐项核对 |
| 跨模块集成、最终 debug、验收、提交 | 主 agent | 子 agent 交付后由主 agent 复跑关键验证并收尾 |
| 需求未定、需要反复和用户确认 | 主 agent | headless 子 agent 不该卡在提问上 |

> 判断口诀：**子 agent 适合“想清楚后能写出来并自己测”的活；主 agent 适合“要想、要等、
> 要跑、要最终把关”的活。**

## 默认工作流

1. **理解与拆解（主 agent）**：把用户目标拆成可独立验收的阶段，写下每阶段的产物、
   文件范围、确切验证命令和通过阈值。
2. **决定分工**：按上表决定哪些委派、哪些自己做、哪些并行；简单到几分钟能做完的
   小修改可以自己做，不必为委派而委派。
3. **写任务书**：按「目标 + 路径 + 边界 + 约束 + 自验门槛 + 输出格式」写全（模板见下）。
   自验门槛建议同时通过 `--acceptance` 或 `--acceptance-file` 传给 wrapper，统一注入到
   子 agent prompt 顶部。
4. **执行**：
   - 单次委派（预计 < 15 分钟）：直接运行 `delegate.py`。
   - 并行/较长任务：用 Claude Code 的 Bash `run_in_background: true` 启动 `delegate.py`
     （必要时 `--timeout 1800` 或 `--timeout 0`），主 agent 同时装环境/准备数据；完成会
     收到通知，或按需读取 `summary.json` / 日志。
5. **验收（主 agent 必做）**：看 wrapper 状态 → 看改动范围与关键 diff → **亲自复跑
   自验门槛** → 检查副作用/临时文件 → 通过才收尾。未通过先把具体失败反馈给子 agent：
   优先 `--resume <session_id>` 带精确反馈让它修（保留上下文）；方向错了再重开。
6. **收尾**：主 agent 负责跑训练/最终集成验证、更新文档、清理生成物、按用户要求提交。

## 自验门槛（必须写进每个委派任务）

子 agent 写完自己验，发现问题当场改，比主 agent 验收后再返工便宜得多。每个委派任务的
门槛至少包含：

- **确切命令**（绝对路径/明确解释器，如 `.venv/bin/python -m pytest -q`）
- **通过标准**（退出码 0、测试数、阈值、必须存在的文件、输出格式/长度等）
- **禁止绕过**（不得删改测试/降低阈值/伪造输出；无法通过就如实报告）

wrapper 的 `--acceptance` / `--acceptance-file` 会把门槛放在任务前面，并强制要求子
agent 交付前逐条自验、失败先自己修、最终逐条给出实际命令与输出摘要。示例：

```bash
python3 ~/.claude/skills/agent-delegate/scripts/delegate.py \
  --role coding \
  --label "实现并自验 nano-pretrain 核心模块" \
  --cwd /home/littlexzt/my_workspace/nano-pretrain \
  --prompt-file /tmp/task.md \
  --acceptance-file /tmp/acceptance.md \
  --timeout 1200 \
  --out-dir /tmp/agent-runs/nano-pretrain-core
```

`acceptance.md` 示例：

```text
1. `.venv/bin/python -m pytest -q` 退出码为 0。
2. 运行 `.venv/bin/python -m nano_pretrain.train --config configs/smoke.toml --device cpu --max-steps 5`
   成功退出，且日志出现 `[train] done`。
3. 不修改 tests/ 下已有断言；不执行 git commit。
4. 最终回复逐条列出上述命令的退出码与关键输出（不超过 20 行），并列出改动文件。
```

> 主 agent 仍要复跑关键命令；自验门槛是减少返工，不是放弃验收。

## 任务书模板

`--prompt` / `--prompt-file` 写任务本身，`--acceptance` 写门槛；wrapper 会自动加防递归
边界和自验门槛说明。任务书推荐：

```text
工作目录：<绝对路径>。

目标：
<一句话说明要改什么/实现什么/回答什么>

背景与相关文件：
- <文件路径与要点>
- 先阅读 AGENTS.md / CLAUDE.md（若存在）和上述文件，遵守仓库约定。

约束：
- 只修改 <允许的文件/目录>；不要改动无关文件；不要执行 git commit/push。
- 是否需要安装依赖/联网：<明确写“不要安装/不要联网”或给出允许的命令>。
- 不要向用户提问；遇到歧义按保守方案处理，并在报告中说明假设。

自验门槛（交付前必须自己跑并修到通过）：
- <确切命令> → <通过标准>
- <确切命令> → <通过标准>

最终回复格式（简洁，不要贴大段 diff/完整日志）：
1) 改动文件列表 2) 关键改动说明 3) 逐条验证命令与输出摘要 4) 未解决风险/假设
```

要点：

- **只读任务**第一句写「只读任务，不要修改任何文件」，验收时用 `git status` 确认无改动。
- 写明项目自己的测试命令（如 `.venv/bin/python -m pytest -q`），不要假设它在 PATH 里。
- 明确是否允许联网/安装依赖；把环境安装留给主 agent 时直接写「不要安装依赖」。
- 提示词里不要放密钥/凭据；不要把整个大文件贴进 prompt，给路径让对方读。
- 要求对方自验并在报告里给出证据；仍由主 agent 复跑。
- 子 agent 不应该也不允许再委派；若发现它尝试调用其他 agent CLI，视为偏题。

## 并行模式（主 agent 与子 agent 同时干活）

适合：子 agent 写代码/测试，主 agent 同时装环境、下数据、准备基座或读文档。

1. 先用普通命令写好任务书、自验门槛，确定写入边界（如子 agent 只写 `nano_pretrain/`、
   `tests/`；主 agent 只写 `.venv/`、`data/`）。
2. 用 Bash `run_in_background: true` 启动 `delegate.py`，指定稳定的 `--out-dir`
   （如 `/tmp/agent-runs/<label>`），大任务给足 `--timeout`（如 1800 或 0）。
3. 主 agent 立刻并行做自己的部分（装环境/下数据），不要干等。
4. 收到完成通知后，读 wrapper 摘要（不要整份读 `stdout.json`），按验收清单检查。
5. 冲突处理：如果两边需要改同一批文件，停止并行，改为主 agent 先让对方停/等其结果，
   或一开始就用独立 worktree/副本。

## 省主 agent token 的规则

- **给路径，不贴长文**：让子 agent 自己读文件；任务书只写目标、边界、门槛。
- **只读摘要**：wrapper 退出码 + stdout 的 `--- result ---` 即可；不要整份读
  `stdout.json`（含完整系统提示/工具流）；需要细节时看 `summary.json` 或指定行。
- **要求简洁报告**：固定用「文件列表 / 关键说明 / 验证证据 / 风险」，禁止贴大段 diff。
- **阶段化验收**：大任务拆成 2–4 个可验收阶段，每阶段过了再继续；不要一口气派超大任务
  （超时风险高、返工成本大）。
- **续跑而非重开**：验收发现局部问题时，用 `--resume <session_id>` 带精确反馈继续同一
  会话；只有方向性错误才重新开任务。
- **等待型工作自己做**：装环境、下载、跑训练在后台或直接做，token 消耗低，没必要为了
  “委派”而委派；委派的价值在于把**大量读代码/写代码/跑测试的上下文**隔离出去。
- **控制输出大小**：不要让子 agent 把测试全量日志或 `git diff` 贴回来；给命令和摘要。

## 快速开始

```bash
# 1) 看本机环境、登录态与路由
python3 ~/.claude/skills/agent-delegate/scripts/delegate.py --status

# 2) 环境变化/登录态更新后重新探测
python3 ~/.claude/skills/agent-delegate/scripts/delegate.py --probe

# 3) 委派并附带自验门槛（backend/model 自动选择）
python3 ~/.claude/skills/agent-delegate/scripts/delegate.py \
  --role coding \
  --label "实现 X 模块" \
  --cwd /path/to/repo \
  --prompt-file /tmp/task.txt \
  --acceptance-file /tmp/acceptance.txt \
  --timeout 1200 \
  --out-dir /tmp/agent-runs/x-module

# 4) 子 agent 交付不合格时，带反馈续跑同一会话
python3 ~/.claude/skills/agent-delegate/scripts/delegate.py \
  --role coding --resume <session_id> \
  --cwd /path/to/repo \
  --prompt "验收未通过：<确切失败信息>。请只修复 <范围>，重新跑 <命令> 并把输出摘要贴回。" \
  --timeout 900
```

常用参数：

- `--backend auto`（默认）自动选择；固定工具用 `--backend doubao|codebuddy|codex`。
- `--role` 影响路由和模型偏好；`--label` 写入 history.jsonl。
- `--acceptance` / `--acceptance-file` 注入主 agent 的自验门槛（长文本走文件）。
- `--timeout` 默认 900 秒；长任务可加大或设 0 不限时；超时会杀掉本次启动的进程组。
- `--max-turns` 仅对声明了该选项的后端生效（doubao 当前不支持，会被忽略并 warning）。
- `--prompt-file -` 从 stdin 读；长 prompt 一律走文件。
- `--resume <session_id>` 继续已有会话；`--json` 输出机器可读 summary；`--no-guard`
  关闭防递归前置提示（通常不要用）。
- `--status` 会顺带检查 `~/.claude/skills/agent-delegate` 软链和各级 `.claude/settings*.json`
  的 `skillOverrides`；若出现 `WARNING` 提示 `name-only` / `off`，先移除覆盖，否则主 agent
  只能看到 skill 名字、自动触发会失效。
- 成功退出码 0；stdout 打印结果；`<out-dir>` 下有 `prompt.txt`、`stdout.json`、
  `stderr.log`、`summary.json`。

## 角色、模型与路由

`backends.json` 顶层配置：

- `routing`：当前默认
  - `default` / `coding`：`doubao → codebuddy → codex`（本机 doubao 已验证可用且优先）
  - `research`：`codebuddy → doubao → codex`（codebuddy 可用时 research 偏好免费档）
  - `media`：`doubao`
  - `large_context`：`doubao → codebuddy → codex`
- 自动模式下会先过滤 `never_delegate` / 未安装 / `needs_login`，优先 `ready`/`unknown`；
  运行中若认证失败（退出码 3）或环境错误（6），会记录原因并尝试下一个候选；超时/任务
  失败/输出损坏不自动切换（避免重复副作用）。
- `defaults.model_preference` / `model_fallback_keywords`：未显式给模型时的匹配偏好与兜底
  （默认匹配 `deepseek-flash-4.1-*` → `deepseek-v4.1-flash`，避开 `paid`）。
- `defaults.state_ttl_days` / `timeout_seconds` / `max_turns`：state 过期时间与默认预算。
- 各 backend 的 `role_models`：角色专属模型偏好（如 codebuddy `research` → `hy4.1-flash`）。
- `never_delegate`：默认 `["claude"]`，永远不允许被委派。

## 输出解析与退出码

封装脚本退出码（所有 backend 统一）：

| 退出码 | 含义 | 处置 |
| --- | --- | --- |
| 0 | 成功且拿到了 result，`is_error=false` | 进入主 agent 验收 |
| 2 | 超时，脚本只杀自己启动的进程组 | 检查工作区半成品；拆小任务或加大 timeout |
| 3 | 认证失败/过期（401） | 自动模式已尝试下一个；若全失败，请用户按 `login_hint` 登录，不要循环重试 |
| 4 | 任务失败：`is_error=true`、非 success 子类型、非零退出 | 看 `result` / `stderr_tail`，带反馈 `--resume` 或拆任务 |
| 5 | 输出为空/损坏/缺少 result | 看 `stdout.json`、`stderr.log`，不要当成功 |
| 6 | 环境/参数/配置问题，或嵌套委派被拒绝 | 修环境、参数或 `backends.json`；不要绕过嵌套保护 |

解析规则由 `backends.json` 的 `output_mode` + `result` 描述：

- `event_stream`：普通 JSON 数组或逐行 JSONL，取最后一个 `type=result` 事件；
  `text_path` 指定正文路径（doubao 为 `result.content`），`session_id_field` 等可配。
- `codex_json`：解析 `codex exec --json` 事件流，合成统一 result。

**关键坑**：codebuddy 在 401、空输出等失败场景也可能返回进程退出码 0；doubao/codex
的 stderr 日志属正常。必须看 wrapper 退出码和 `result` 事件，不能只看 `$?`。

## 验收清单（主 agent 必做）

1. **读结果**：看 wrapper 的 `status`、`exit_code`、`backend`、`model`、`session_id`
   和最终文本；失败按上表分类，不要盲目重跑。
2. **看改动范围**：`git status --short` / `git diff --stat`，确认只改了允许的文件；
   只读任务应立即检查仓库是否被意外修改。
3. **看关键 diff**：确认没有偷改测试、绕过需求、留下调试代码或越权改配置。
4. **亲自复跑自验门槛**：在主线里复跑测试/关键命令，以自己跑的输出为准。
5. **检查副作用**：临时文件、生成物、依赖文件、配置改动是否应清理或提交。
6. **失败处理**：先指出具体差在哪，再决定带精确反馈 `--resume` 同一会话，或重置后重开；
   重跑前确认上一轮改动是否保留/回滚。
7. **连续认证失败**：停下来把 `--status` 结果告诉用户，而不是反复重试。

## 鲁棒性与意外情况

- **不要乱杀进程**：本机可能同时有用户自己的交互式 agent 会话。超时/中断只杀本次
  启动的 PID/进程组（`start_new_session=True` + `killpg`，先 TERM 后 KILL），
  不要 `pkill codebuddy` / `pkill doubao`。
- **长任务**：装环境（如 CUDA 依赖可达 3GB、几十分钟）、训练等由主 agent 自己做或使用
  Bash 后台；不要用默认 900s 同步委派去等下载。委派任务预计超过 15 分钟时先拆分。
- **macOS 没有 `timeout` 命令**：用 wrapper 的 `--timeout`。
- **任务跑飞**：用 `--max-turns`（仅支持的 backend）和 `--timeout` 设上限；子 agent
  自验门槛里要求它失败就停并报告，不要无限重试。
- **权限拒绝**：`permission_denials` 非空时 wrapper 会警告但仍可能退出 0——务必检查
  工作区是否真的完成任务。不要为了绕过限制开危险环境变量。
- **并发**：多个调用同时改同一仓库会互相覆盖；并行任务用独立 worktree/副本，分别指定
  不同 `--out-dir`，并把文件写入边界写进任务书。
- **输出卫生**：`stdout.json` 可能很大（完整系统提示与工具记录），不要整份贴进上下文；
  用 wrapper 摘要或只看 `summary.json` / `type=="result"`。
- **不要提交运行目录和 state**：`--out-dir` 默认在系统临时目录（前缀
  `agent_delegate_`）；`state/` 已加入 `.gitignore`，保留在本机即可。

### 各 backend 备注

- **doubao**：`-p - --output-format json` 从 stdin 读 prompt，单行 JSON，正文在
  `result.content`，`session_id` 在顶层，stderr 的 `[cli-chat]` 日志正常；默认模型
  账号为 DeepSeek V4.1 Flash；媒体/大上下文任务优先。`options` 仅映射
  `model / effort / resume`，不支持 `max_turns`。认证失效时按退出码 3 处理并提示用户登录。
- **codebuddy**：认证过期表现为 401 / wrapper 退出码 3；只能由用户在交互终端运行
  `codebuddy` 输入 `/login`，不要循环重试。`-y` 下 HIGH/CRITICAL 权限仍可能被拦，
  看 `permission_denials`。`--fallback-model` 可用于 `-p` 过载回退；`--resume` /
  `--session-id` 支持续跑（用前确认会话存在）。
- **codex**：`codex exec --json` 从 stdin 读 prompt；本机当前未登录（`codex login status`
  返回 Not logged in），登录后先用只读小任务确认事件流解析正常再正式使用。sandbox 固定
  `workspace-write`，需要额外目录加 `--add-dir`；`resume` / `--json-schema` 未映射。
- **探测口径**：codebuddy 用 `codebuddy auth status` + `--help` 模型列表；doubao 用
  `doubao auth status --verify` + `doubao model list --json`；codex 用 `codex login status`。
  新增 CLI 时在 `backends.json` 加 `probe` 配置，先 `--probe` 确认再实测任务。

## 跨 agent 项目约定

项目规则只维护一份 `AGENTS.md`，各 agent 用入口文件或原生支持来读它：

- **原生读取 `AGENTS.md`**：Codex、CodeBuddy、Trae CLI、Antigravity 等。
- **`CLAUDE.md`**：仓库根放短指针文件，内容只写「先完整阅读 `AGENTS.md`」，不复制正文。
- **提示词层面**：即使对方 agent 会原生加载，委派 prompt 仍建议写「先阅读
  `<cwd>/AGENTS.md` 并遵守」，兼容旧版本、子目录和外部工作区。

注意：skill 本身**只给 Claude**，不要为提高"复用"把 `agent-delegate` 链到其他 agent
的 skill 目录，否则子 agent 可能反向再派活，破坏主 agent 的全局控制。

## 已验证事实

- **Doubao 2.42.1（Linux/WSL，2026-12-27）**：
  - `doubao -p - --output-format json` 从 stdin 读取 prompt，stdout 为单行 result JSON，
    正文 `result.content`，`session_id` 顶层；stderr 有 `[cli-chat]` 日志。
  - 实测可无交互创建/写入工作目录文件；`auth status --verify` 输出「登录成功」；
    `model list --json` 返回 21 个模型（默认 `person-deepseek-v4-1-flash-261017`）。
- **CodeBuddy 2.192.0（Linux/WSL，2026-12-27）**：已安装但 `auth status` 返回 401，
  需要用户在交互终端 `/login`；`--help` 中列有 20 个模型。
- **Codex CLI 0.180.0（Linux/WSL，2026-12-27）**：已安装，`codex login status` 返回
  Not logged in；输出解析按 `codex exec --json` 事件流实现，待登录后实测确认。
- **wrapper 测试**：`python3 -m unittest discover -s tests -v` 覆盖自动探测、模型匹配、
  自动选择/失败切换、禁止 claude、嵌套委派拦截、提示词边界、自验门槛注入、
  doubao/codex 解析等；不依赖真实 agent CLI 与登录态。

## 文件

- `scripts/delegate.py`：主封装脚本（自动路由/模型解析/失败切换/防递归/自验门槛注入/历史记录）。
- `scripts/probe.py`：环境探测与 `--status` 展示。
- `scripts/state_lib.py`：host state / history / 模型匹配（stdlib only）。
- `backends.json`：后端配置（`base_args`、`options`、`result`、`output_mode`、`probe`、
  `role_models`、`login_hint`）以及 `routing` / `defaults` / `never_delegate`。
- `state/`：本机探测结果 `host-<hostname>.json` 与 `history.jsonl`（gitignore，不提交）。
- `tests/`：用假 agent/假探测 CLI 覆盖各路径，修改后运行 `python3 -m unittest discover -s tests -v`。
