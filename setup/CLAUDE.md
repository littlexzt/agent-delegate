# 工作区主 Agent 协作规则

本工作区默认使用 `agent-delegate` skill 做任务编排（本机优先 doubao）。开始非平凡任务前，
先阅读/调用该 skill，按下面的分工执行：

- **主 agent 负责**：理解需求、写规格与验收标准、拆解任务；装环境、下载依赖/数据等
  长耗时但低 token 的等待型工作；跑训练/评测等长跑任务；跨模块集成、最终 debug 和验收。
- **委派给外部 agent（doubao）**：边界清晰、可独立自验的编码/改代码/补测试、调研、审查、
  文档和机械批量修改。任务书必须写清工作目录、文件边界、约束（是否允许装包/联网/commit）
  以及**自验门槛**（确切命令 + 通过阈值），并通过 `--acceptance-file`（或
  `--acceptance`）传给 `delegate.py`；要求子 agent 交付前自己跑通并修完，再简洁报告证据。
- **并行**：可以在 doubao 写代码的同时，由主 agent 装环境/准备数据；双方不要修改同一批
  文件。启动方式可用 Bash 的 `run_in_background: true`，并给足 `--timeout`。
- **验收**：子 agent 交付后，主 agent 必须亲自检查 `git status`/关键 diff、复跑自验门槛、
  核对结果；未通过时带具体失败信息用 `--resume <session_id>` 让其修复，或重新拆任务。
- **不要为了委派而委派**：小改动可直接做；装环境、下载、跑训练这类等待型工作不必外派，
  它们的 token 成本低，外派反而增加协调成本。

如果技能列表里 `agent-delegate` 只有名字、没有描述，说明被 `name-only` 覆盖了：检查并移除
`.claude/settings.local.json` 里的 `skillOverrides` 中对 `agent-delegate` 的设置。
