# agent-delegate

Claude Code 作为**主 agent** 时的任务编排与派活 skill：主 agent 负责理解需求、拆任务、
写「自验门槛」和最终验收，把边界清晰、可自验的编码 / 调研 / 审查 / 媒体任务无交互地
委派给本机其他 agent CLI（本机优先 doubao），并可同时自己装环境 / 下数据实现并行；长耗时
但低 token 的等待型工作和训练跑实验留在主 agent 做。目标是在高效完成任务的前提下尽量
少消耗主 agent 的 token。默认只安装给 Claude（软链接到 `~/.claude/skills/agent-delegate`），
其他 agent 不安装、不共享，避免互相派活。

自动适配不同环境：首次运行或 state 过期时自动探测本机已安装的后端（版本、登录态、
可用模型），写入 `state/host-<hostname>.json`；运行任务时按角色路由、自动解析模型、
跳过未登录后端，认证/环境失败自动切换候选。`claude` 永远禁止被委派。

## 目录结构

```text
.
├── SKILL.md          # Claude 读取的 skill 正文：流程、提示词模板、验收清单等
├── README.md
├── backends.json     # 后端定义（命令模板/结果解析/探测方式）+ routing/defaults
├── scripts/
│   ├── delegate.py   # 主封装脚本（自动路由、模型解析、失败切换、防递归、自验门槛注入、历史）
│   ├── probe.py      # 本机环境探测（--probe / --status）
│   ├── setup.py      # 新机器/新工作区复建配套（软链 + CLAUDE.md + settings.local.json，幂等）
│   └── state_lib.py  # state/history/模型匹配工具（stdlib only）
├── setup/
│   └── CLAUDE.md     # 工作区级 CLAUDE.md 模板（主 agent 协作规则）
├── state/            # 本机运行状态与历史（已 gitignore）
└── tests/
    ├── fake_agent.py
    ├── fake_probe_cli.py
    ├── test_delegate.py
    ├── test_probe.py
    ├── test_setup.py
    └── test_state_lib.py
```

## 安装与配套复建（只给 Claude）

在另一台机器 / 新工作区复建同一套效果，一条命令即可（幂等，可反复运行）：

```bash
# 1) 把仓库放到 ~/my_workspace/agent-delegate（clone、拷贝或 rsync 均可）
# 2) 先预演检查，再执行
python3 ~/my_workspace/agent-delegate/scripts/setup.py --check
python3 ~/my_workspace/agent-delegate/scripts/setup.py
# 3) 探测本机已安装/已登录的外部 agent CLI
python3 ~/.claude/skills/agent-delegate/scripts/delegate.py --probe
```

`setup.py` 默认把 skill 仓库的上级目录作为工作区（仓库在 `~/my_workspace/agent-delegate`
时即 `~/my_workspace`），依次做三件事：

1. **skill 软链**：创建 `~/.claude/skills/agent-delegate -> <skill 仓库>`；已指向别处会更新；
   若该路径已存在非软链目录/文件则拒绝，需加 `--force`（会先备份为 `.bak-<时间戳>`）。
2. **工作区 `CLAUDE.md`**：写入与 `setup/CLAUDE.md` 相同的内容，让主 agent 开场就知道按
   `agent-delegate` 分工；已有不同内容的 `CLAUDE.md` 默认保留（提示 `[keep]`），加 `--force`
   会先备份再覆盖。
3. **工作区 `.claude/settings.local.json`**：文件不存在时创建 `{}`；已存在时解析 JSON，
   仅移除 `skillOverrides.agent-delegate` 为 `name-only` / `off` 的覆盖（空的 `skillOverrides`
   一并清理），其他配置原样保留；非法 JSON 报错不改动。

可用参数：`--workspace DIR`、`--home DIR`、`--skill-link PATH`、`--check`（只检查，
需要变更返回 1）、`--force`。脚本最后复用 `delegate.py` 的可见性检查，若仍有遗留
`WARNING`（例如 `~/.claude/settings.json` 里也有覆盖）返回 1 并提示处理。

手动等价步骤：

```bash
mkdir -p ~/.claude/skills
ln -sfn ~/my_workspace/agent-delegate ~/.claude/skills/agent-delegate
cp ~/my_workspace/agent-delegate/setup/CLAUDE.md ~/my_workspace/CLAUDE.md
mkdir -p ~/my_workspace/.claude && printf '{}\n' > ~/my_workspace/.claude/settings.local.json
# 若 settings.local.json 已存在：保持合法 JSON，仅删掉 skillOverrides.agent-delegate
```

`--status` / `--probe` 也会检查软链是否存在、以及 `~/.claude/settings.json` 和工作目录各级
`.claude/settings.local.json` 是否把 `agent-delegate` 设成 `name-only` / `off`；命中时输出
`WARNING`，运行 `setup.py` 或按提示手动移除覆盖即可恢复自动触发。

### 这些配套设置是必需的吗？

| 配套 | 是否必需 | 作用与说明 |
| --- | --- | --- |
| `~/.claude/skills/agent-delegate -> 仓库` | **必需** | Claude Code 只从 skills 目录发现 skill；缺软链时技能列表里根本没有它，`delegate.py` 脚本本身可单独运行但主 agent 不会自动用。 |
| `skillOverrides.agent-delegate` **不存在**（或不为 `name-only` / `off`） | **必需（“移除该覆盖”必需）** | `name-only` 会把 description 隐藏，模型只看到名字、无法判断何时触发；`off` 直接禁用。`{}` 只是移除覆盖后的安全默认值，并非必须写入的特定配置；`settings.local.json` 里其他 permissions/settings 可原样保留。 |
| 工作区 `CLAUDE.md`（`setup/CLAUDE.md`） | **推荐，影响稳定性** | 脚本不读取它，缺了也能跑；但它保证主 agent 每个会话都明确「非平凡任务先读/用 agent-delegate、什么该委派、自验门槛与验收要求」。没有它只能依赖 skill description 偶然匹配，触发与分工一致性会下降。 |
| `~/.claude/settings.json` 的 `env`（API 地址/密钥/模型） | **与本 skill 无关** | 这是 Claude Code 自身的模型提供方配置，按目标机器的环境自行设置；包含密钥，**不要**复制进本仓库。 |
| 外部 agent CLI（doubao / codebuddy / codex）的安装与登录 | **执行任务必需** | 不属于本仓库产物；`setup.py` 不安装它们，`delegate.py --probe` 探测后写本机 `state/host-<hostname>.json`，运行时可自动跳过未登录后端并切换候选。 |

> 不要运行 `sync-skills.py`，也不要把本 skill 链接到 `~/.agents/skills`、
> `~/.codex/skills`、`~/.codebuddy/skills` 等其他 agent 的目录：其他 agent 拿到
> `agent-delegate` 后可能反向再委派，破坏主 agent 的全局控制。脚本侧还有
> `never_delegate: ["claude"]`、`AGENT_DELEGATE_DEPTH` 嵌套拦截和默认提示词边界兜底。
>
> **别把 skill 设成 `name-only`**：`.claude/settings.local.json` 的
> `{"skillOverrides": {"agent-delegate": "name-only"}}` 会把 description 藏掉，模型只看到
> 名字，自动触发会失效。若技能列表里 `agent-delegate` 后面没有说明文字，运行
> `scripts/setup.py` 或手动移除该覆盖。

## 快速开始

```bash
# 查看本机探测到的后端、健康状态、默认模型与路由
python3 scripts/delegate.py --status

# 重新探测（环境变化/更新登录态后）
python3 scripts/delegate.py --probe

# 委派任务（backend / model 自动选择），并附上子 agent 必须自验通过的门槛
python3 scripts/delegate.py \
  --role coding \
  --label "实现 X 模块" \
  --cwd /path/to/repo \
  --prompt-file /tmp/task.txt \
  --acceptance-file /tmp/acceptance.txt \
  --timeout 1200 \
  --out-dir /tmp/agent-runs/my-task
```

`acceptance.txt` 写确切验证命令 + 通过标准（如 `pytest -q` 退出码 0、输出文件存在、
数值阈值）。wrapper 会把它注入到子 agent prompt 最前面，强制要求「交付前逐条自验、失败
先自己修、无法满足如实报告」。主 agent 验收时仍要亲自复跑。

参数说明：

- `--backend`：`auto`（默认，也可用 `AGENT_DELEGATE_BACKEND`）或具体后端名
  （`doubao` / `codebuddy` / `codex`）；显式指定时不自动切换。`claude` 会被拒绝。
- `--role`：`default` / `research` / `coding` / `media` / `large_context`，决定 routing
  与 role_models 偏好。
- `--model`：显式覆盖自动模型；否则按 `defaults.model_preference` 从 state 模型列表
  匹配（避开 `paid`），结果记录在 `model_source`（`state_default` / `role` / `user` /
  `backend_default`）。
- `--prompt` / `--prompt-file -`（stdin）；长 prompt 走文件/stdin。
- `--acceptance` / `--acceptance-file`：主 agent 的自验门槛（命令 + 通过标准），二选一；
  注入到子 agent prompt 顶部，summary 中记录 `acceptance_provided`。
- `--fallback-model`、`--effort`、`--add-dir`（可重复）、`--json-schema`、`--resume`、
  `--session-id`、`--extra-arg`（原样透传，值以 `-` 开头写成 `--extra-arg=--foo`）：
  按后端 `options` 映射，不支持时忽略并写入 `warnings`。
- `--label` 写进 history；`--json` 只输出 summary JSON；`--no-guard` 关闭防递归前置提示。
- `--probe` / `--status` 可配 `--json`。
- 配置文件默认 `backends.json`，可用 `--backends-file` 或 `AGENT_DELEGATE_BACKENDS`；
  state 目录默认 `<repo>/state`，可用 `AGENT_DELEGATE_STATE_DIR`；
  `AGENT_DELEGATE_NO_AUTOPROBE=1` 关闭首次/过期自动探测。

退出码：`0` 成功 / `2` 超时 / `3` 认证失败或过期 / `4` 任务失败 / `5` 输出无法解析 /
`6` 环境、参数、配置问题或嵌套委派被拒绝。每次运行在 `--out-dir`（默认系统临时目录
`agent_delegate_*`）留下 `prompt.txt`、`stdout.json`、`stderr.log`、`summary.json`。

## 推荐编排方式（省主 agent token）

| 工作 | 谁做 | 做法 |
| --- | --- | --- |
| 需求理解、拆解、验收标准 | 主 agent | 先拆成可独立验收的阶段 |
| 边界清晰的编码/改模块/补测试/调研/审查 | 外部 agent（doubao） | 写清路径、边界、约束 + `--acceptance-file` 自验门槛，子 agent 自验通过再交付 |
| 装环境、下载依赖/数据、构建、等待 | 主 agent | 耗时长但几乎不耗 token；可后台运行，且可与子 agent 写代码并行 |
| 训练、评测、长跑实验 | 主 agent | 直接掌控 GPU/环境，按阶段看指标 |
| 跨模块集成、最终 debug、验收、提交 | 主 agent | 看改动范围/关键 diff、亲自复跑门槛、检查副作用 |

并行示例：用 Bash `run_in_background: true` 启动 `delegate.py`（指定 `--out-dir` 和足够
的 `--timeout`），同时主 agent 安装环境/准备数据；二者不要改同一批文件。委派任务预计超过
约 15 分钟时先拆分，不要把默认 900s 的同步调用当成下载/训练的执行器。

## 自动适配与主 agent 控制

- **探测**：`scripts/delegate.py --probe` 对每个后端执行 `probe.version_args`、
  `probe.models`（`command_json` 或 `help_regex`）、`probe.auth`（命令 + 正则），
  结果写 `state/host-<hostname>.json`，保留历史统计与 `last_run`。默认 TTL 7 天；
  state 缺失/过期/缺少新配置的后端时，运行任务会自动刷新。
- **路由与切换**：`routing[role]` 给出优先级（默认 `default`/`coding` 为
  `doubao → codebuddy → codex`，`research` 为 `codebuddy → doubao → codex`）；自动模式
  先过滤 `never_delegate` / 未安装 / `needs_login`，优先 `ready`/`unknown`；若运行中认证
  失败或环境错误，更新 state 并尝试下一个候选；超时/任务失败/输出损坏不会自动切换。
  summary 的 `attempts` 记录每次尝试。
- **防递归与自验**：`claude` 的后端配置或 `--backend claude` 直接拒绝；子进程环境带
  `AGENT_DELEGATE_DEPTH=1`，子 agent 若调用 delegate.py 直接退出 6；默认 prompt 前置
  「主 agent 委派边界」，禁止再调用其他 agent CLI / 委派 skill，并要求交付前自验、
  简洁报告；`--acceptance` / `--acceptance-file` 在此之后、原始任务之前注入自验门槛。
- **审计**：每次尝试追加 `state/history.jsonl`（时间、后端、模型、角色、状态、耗时、
  session_id、cwd、run_dir、prompt 摘要）并更新后端 `stats` / `last_run` / `auth`。

## 新增 backend

1. 在 `backends.json` 的 `backends` 里加条目，参考现有 `codebuddy` / `doubao` / `codex`：

   | 字段 | 说明 |
   | --- | --- |
   | `label` | 展示名 |
   | `verified` | 是否在登录态实测过（未实测写 `false`，SKILL 不要标 ✅） |
   | `roles` / `notes` / `role_models` | 角色、备注、角色模型偏好 |
   | `bin` | 可执行文件候选名列表，按顺序 `which` |
   | `bin_env` | 可选，指定可执行文件路径的环境变量 |
   | `base_args` | 无交互调用固定参数（prompt 一律走 stdin） |
   | `options` | 通用选项名 → 该工具 flag；未声明选项会被忽略并写 `warnings` |
   | `output_mode` | `event_stream`（JSON 数组/JSONL，取最后一个 result 事件）或 `codex_json` |
   | `result` | `type_field`/`type_value`、`subtype_field`/`success_subtype`、`is_error_field`，可选 `text_path`、`text_field`、`session_id_field`、`num_turns_field`、`duration_ms_field`、`permission_denials_field`、`usage_field`、`structured_output_field` |
   | `auth_pattern` / `login_hint` | 运行期认证失效正则与用户处置提示 |
   | `probe` | 探测配置：`version_args`、`models`（`command_json` + `json_path`/`id_field`/`name_field` 或 `help_regex` + `regex`/`separator`）、`auth`（`args` + `ok_pattern`/`fail_pattern`） |

2. 先手工验证该工具的 headless 调用：stdin 传 prompt、最终结果事件、失败时退出码是否
   可信、登录态探测命令；实测后更新 `SKILL.md` 的已验证事实与 backend 表格。
3. 如果输出格式不是 `event_stream` / `codex_json`，在 `scripts/delegate.py` 补解析分支
   并在 `tests/` 加用例。
4. 禁止把 `claude` 配成可委派后端；需要排除某工具时加入 `never_delegate` 或设
   `delegatable: false`。
5. 跑测试：`python3 -m unittest discover -s tests -v`。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试用 `tests/fake_agent.py`、`tests/fake_probe_cli.py` 模拟正常输出、doubao/codex 事件流、
认证失效、超时、空输出、任务失败、参数透传、探测解析、模型匹配、自动选择/失败切换、
禁止 claude、嵌套委派拦截、提示词边界、自验门槛注入（内联/文件/冲突/缺失）等，不依赖
真实 agent CLI 与登录态；`test_setup.py` 覆盖新机器复建、`--check`、幂等、移除
`name-only`/`off` 覆盖并保留其他配置、冲突/非法 JSON 等场景。
