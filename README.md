# agent-delegate

把自包含的编码 / 调研任务无交互地委派给外部 agent CLI，再回到父 agent 验收的
通用 skill 仓库。当前唯一实测的 backend 是 CodeBuddy CLI（`codebuddy` / `cbc`），
其余工具后续通过 `backends.json` 扩展。

## 目录结构

```text
.
├── SKILL.md          # skill 正文：流程、提示词模板、退出码、验收清单
├── README.md
├── backends.json     # 各 agent CLI 的后端配置（命令模板 + 结果解析规则）
├── scripts/
│   └── delegate.py   # 通用封装脚本（stdlib only）
└── tests/
    ├── fake_agent.py # 测试用的假 agent CLI
    └── test_delegate.py
```

## 快速开始

```bash
python3 scripts/delegate.py \
  --backend codebuddy \
  --cwd /path/to/repo \
  --prompt-file /tmp/task.txt \
  --timeout 900 \
  --max-turns 40 \
  --out-dir /tmp/agent-runs/my-task
```

常用参数：`--prompt` / `--prompt-file -`（stdin）、`--model`、`--fallback-model`、
`--effort`、`--add-dir`（可重复）、`--json-schema`、`--resume`、`--session-id`、
`--extra-arg`（原样透传，可重复；值以 `-` 开头时写成 `--extra-arg=--foo`）、`--bin`、
`--json`（只输出 summary JSON）、`--backends-file`。

- 配置文件默认是仓库根 `backends.json`，也可用环境变量 `AGENT_DELEGATE_BACKENDS` 指定。
- backend 默认取 `--backend`，其次环境变量 `AGENT_DELEGATE_BACKEND`，否则 `codebuddy`。
- 可执行文件解析顺序：`--bin` → backend 的 `bin_env` 环境变量 → `bin` 候选列表依次 `which`。

退出码：`0` 成功 / `2` 超时 / `3` 认证失败或过期 / `4` 任务失败 / `5` 输出无法解析 /
`6` 环境、参数或配置问题。每次运行都会在 `--out-dir`（或系统临时目录
`agent_delegate_*`）留下 `prompt.txt`、`stdout.json`、`stderr.log`、`summary.json`。

## 新增 backend

1. 在 `backends.json` 的 `backends` 里加一个条目，参考现有 `codebuddy` 配置：

   | 字段 | 说明 |
   | --- | --- |
   | `label` | 展示名 |
   | `bin` | 可执行文件候选名列表，按顺序 `which` |
   | `bin_env` | 可选，指定可执行文件的环境变量名 |
   | `base_args` | 无交互调用固定参数（prompt 一律走 stdin） |
   | `options` | 通用选项名 → 该工具的命令行 flag；没声明的选项会被忽略并写入 `warnings` |
   | `output_mode` | 目前仅支持 `event_stream`（JSON 数组或逐行 JSONL，取最后一个类型匹配事件） |
   | `result` | 结果事件解析：`type_field`/`type_value`、`subtype_field`/`success_subtype`、`is_error_field` |
   | `auth_pattern` | 可选，认证失效的正则，命中且任务失败时退出码 3 |
   | `login_hint` | 可选，认证失效时给用户的处置提示 |

2. 先手工验证该工具的 headless 调用：能不能用 stdin 传 prompt、有没有可靠的最终结果
   事件、失败时进程退出码是否可信、长什么样。把实测结论写进 `SKILL.md` 的
   「已验证事实」和 backend 表格，**没实测通过不要标 ✅**。
3. 如果该工具输出格式不是 `event_stream`（或需要 prompt 走参数/文件），在
   `scripts/delegate.py` 里补对应的 `output_mode` 分支，并在 `tests/` 加用例。
4. 跑测试：`python3 -m unittest discover -s tests -v`。

## 接入现有 skill 体系

仓库根目录本身就是 skill 目录（`SKILL.md` 的 `name` 为 `agent-delegate`）。如果要让
本机各 agent 扫描到它，把它软链接进 `~/.agents/skills/`，再运行既有的同步脚本：

```bash
ln -sfn ~/workspace/agent-delegate ~/.agents/skills/agent-delegate
python3 ~/.agents/sync-skills.py
```

`sync-skills.py` 会为 Claude Code、CodeBuddy、Cursor、Trae、Trae CN、Antigravity
各自建链；Codex 原生扫描 `~/.agents/skills`。旧的 `codebuddy-delegate` skill
仍保留在 `~/.agents/skills/codebuddy-delegate`，确认新 skill 可用后再自行决定是否下线。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试用 `tests/fake_agent.py` 模拟成功、认证失效、超时、空输出、任务失败、JSONL 输出、
参数透传等场景，不依赖真实 agent CLI 和登录态。