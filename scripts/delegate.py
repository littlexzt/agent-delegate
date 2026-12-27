#!/usr/bin/env python3
"""把一段子任务无交互地委派给外部 agent CLI（headless 模式），并给出可信的成功/失败判定。

主 agent（Claude）通过本脚本掌控全局：
- 自动探测本机已安装的外部 agent CLI（doubao / codebuddy / codex 等），按 backends.json
  的 routing + 本机 state 自动选择可用后端、解析默认模型；认证/环境失败可自动切换候选。
- 禁止委派给 claude 本身；子进程带 AGENT_DELEGATE_DEPTH，嵌套调用直接拒绝；
  默认为 prompt 注入防递归/防再委派边界。
- 每次运行记录 state（健康状态、统计）与 history.jsonl，便于主 agent 审计。

为什么需要这层封装：
- 不少 agent CLI 在鉴权失败、输出截断等情况下仍可能返回退出码 0，只看 `$?` 会误判成功；
- macOS 没有自带 `timeout(1)`，直接跑长任务容易挂住，且要保证只杀掉自己启动的进程组，
  不能误伤用户正在使用的交互式会话；
- headless 模式会把完整事件流（包含超长的系统提示）写到 stdout，直接打印会污染上下文，
  这里只把最后的 result 摘要输出到终端，完整记录落在运行目录里。

退出码：
  0 成功
  2 超时（已杀掉本次启动的进程组）
  3 认证失败/过期（401，需要用户在交互终端重新登录）
  4 任务执行失败（is_error、非 success 子类型、或进程非零退出）
  5 输出无法解析（空输出/JSON 损坏/缺少 result 事件）
  6 环境问题（找不到可执行文件、backend 配置错误、参数错误、嵌套委派）
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import probe as probe_lib  # noqa: E402
import state_lib as sl  # noqa: E402

EXIT_OK = 0
EXIT_TIMEOUT = 2
EXIT_AUTH = 3
EXIT_TASK = 4
EXIT_MALFORMED = 5
EXIT_ENV = 6

DEFAULT_MAX_TURNS = 40
DEFAULT_TIMEOUT_SECONDS = 900
STDERR_TAIL_CHARS = 1200
DEFAULT_BACKEND = "auto"
DEPTH_ENV = "AGENT_DELEGATE_DEPTH"


def _die(message: str, code: int = EXIT_ENV) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(code)


def _skill_visibility_warnings(home: Path | None = None, start_dir: Path | None = None) -> list[str]:
    """检查本 skill 是否被 name-only/off 覆盖或软链丢失（会导致自动触发失效）。"""
    home_dir = Path.home() if home is None else Path(home)
    start = Path.cwd() if start_dir is None else Path(start_dir)
    warnings: list[str] = []
    link = home_dir / ".claude" / "skills" / "agent-delegate"
    setup_hint = Path(__file__).resolve().parent / "setup.py"
    if not link.exists():
        warnings.append(
            f"未发现 {link}；Claude Code 可能无法发现 agent-delegate skill"
            f"（可运行 python3 {setup_hint} 复建，见 README）"
        )
    candidates = [home_dir / ".claude" / "settings.json"]
    seen: set[Path] = set()
    for directory in [start.resolve(), *start.resolve().parents]:
        candidate = directory / ".claude" / "settings.local.json"
        if candidate not in seen:
            seen.add(candidate)
            candidates.append(candidate)
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        overrides = data.get("skillOverrides") if isinstance(data, dict) else None
        if isinstance(overrides, dict):
            value = overrides.get("agent-delegate")
            if isinstance(value, str) and value.lower() in ("name-only", "off"):
                warnings.append(
                    f"{path} 中 skillOverrides.agent-delegate={value!r} 会隐藏 skill 描述/禁用自动触发；"
                    f"请移除该覆盖（或对工作区根目录运行 python3 {setup_hint} --workspace <工作区>），"
                    "否则主 agent 很可能不会使用本 skill"
                )
    return warnings


# --------------------------------------------------------------------------- #
# backend 配置
# --------------------------------------------------------------------------- #

def _load_config(path: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    if not path.is_file():
        _die(f"backend 配置文件不存在: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        _die(f"backend 配置不是合法 JSON: {path}: {exc}")
    backends = data.get("backends")
    if not isinstance(backends, dict) or not backends:
        _die(f"backend 配置缺少非空的 backends 对象: {path}")
    for name, cfg in backends.items():
        _validate_backend(name, cfg)
    return backends, data


def _validate_backend(name: str, cfg: Any) -> None:
    if not isinstance(cfg, dict):
        _die(f"backend `{name}` 配置必须是对象")
    for key in ("bin", "base_args", "result"):
        if key not in cfg:
            _die(f"backend `{name}` 缺少必填字段 `{key}`")
    if not isinstance(cfg["bin"], list) or not cfg["bin"]:
        _die(f"backend `{name}` 的 `bin` 必须是非空列表")
    if not isinstance(cfg["base_args"], list):
        _die(f"backend `{name}` 的 `base_args` 必须是列表")
    if not isinstance(cfg["result"], dict):
        _die(f"backend `{name}` 的 `result` 必须是对象")
    if cfg.get("output_mode", "event_stream") not in ("event_stream", "codex_json"):
        _die(f"backend `{name}` 的 output_mode 只支持 event_stream / codex_json")
    if "auth_pattern" in cfg:
        try:
            re.compile(cfg["auth_pattern"])
        except re.error as exc:
            _die(f"backend `{name}` 的 auth_pattern 不是合法正则: {exc}")


def _forbidden_reason(name: str, cfg: dict[str, Any], never: list[str]) -> str | None:
    denied = {str(x).lower() for x in never} | {"claude"}
    if name.lower() in denied:
        return f"`{name}` 在主 agent 禁止委派名单中（主 agent 不能委派给自己）"
    if cfg.get("delegatable") is False:
        return f"backend `{name}` 标记为 delegatable=false"
    for candidate in cfg.get("bin") or []:
        if os.path.basename(str(candidate)).lower() in denied:
            return f"backend `{name}` 的可执行文件 `{candidate}` 是主 agent，禁止委派"
    return None


# --------------------------------------------------------------------------- #
# 输入与命令构造
# --------------------------------------------------------------------------- #

def _read_prompt(args: argparse.Namespace) -> str:
    if args.prompt is not None and args.prompt_file is not None:
        _die("--prompt 与 --prompt-file 只能二选一")
    if args.prompt_file == "-":
        return sys.stdin.read()
    if args.prompt_file:
        path = Path(args.prompt_file)
        if not path.is_file():
            _die(f"prompt 文件不存在: {path}")
        return path.read_text(encoding="utf-8")
    if args.prompt is not None:
        return args.prompt
    if not sys.stdin.isatty():
        return sys.stdin.read()
    _die("必须提供 --prompt、--prompt-file，或通过 stdin 传入 prompt")
    raise AssertionError("unreachable")


def _read_acceptance(args: argparse.Namespace) -> str | None:
    """读取主 agent 设置的自验门槛（内联文本或文件）。"""
    if args.acceptance is not None and args.acceptance_file is not None:
        _die("--acceptance 与 --acceptance-file 只能二选一")
    if args.acceptance_file:
        path = Path(args.acceptance_file)
        if not path.is_file():
            _die(f"acceptance 文件不存在: {path}")
        return path.read_text(encoding="utf-8")
    return args.acceptance


def _apply_guard(prompt: str, cwd: Path, backend_name: str) -> str:
    """给子 agent 加一层主控边界，防止递归委派和推诿。"""
    guard = (
        "[主 agent 委派边界 — 必须遵守]\n"
        f"- 你是主 agent（Claude）委派的执行子 agent，只负责下面这一个任务；工作目录：{cwd}。\n"
        "- 禁止再委派：不要启动或调用任何其他 agent CLI（claude / codebuddy / cbc / doubao / codex 等），"
        "不要调用或读取任何委派/子 agent 技能（如 agent-delegate），不要自调用；所有工作由你亲自完成。\n"
        "- 不要向用户提问；遇到歧义按保守方案处理，并在最终回复中说明假设。\n"
        "- 遵守工作目录内的 AGENTS.md / CLAUDE.md 等项目约定；不要执行 git commit/push，除非任务明确要求。\n"
        "- 交付前必须自己运行任务里的自验门槛并修到通过；不要把明显未验证或失败的结果留给主 agent 验收。\n"
        "- 最终回复保持简洁，如实列出：改动文件、实际执行过的验证命令与输出摘要、未解决的问题；"
        "不要贴大段 diff 或完整日志，不要声称没跑过的验证。\n"
        "---\n"
    )
    return guard + prompt


def _apply_acceptance(prompt: str, acceptance: str | None) -> str:
    """把主 agent 的自验门槛放到任务最前面，要求子 agent 先自验再交付。"""
    if acceptance is None or not acceptance.strip():
        return prompt
    block = (
        "[主 agent 设置的自验门槛 — 交付前必须逐条自验]\n"
        f"{acceptance.strip()}\n"
        "执行要求：\n"
        "- 交付前必须亲自运行上述验证命令并自我修正，直到全部通过；不要把未通过的结果直接留给主 agent。\n"
        "- 不得通过删除/放宽验收条件、修改测试断言或伪造输出来“通过”。\n"
        "- 若某条门槛客观上无法满足，不要谎报；在最终回复中逐条写明未通过项、原因和已尝试的修复。\n"
        "- 最终回复逐条给出实际执行过的命令与输出摘要（保持简短），再列改动文件、未解决风险。\n"
        "---\n"
    )
    return block + prompt


def _load_json_schema(raw: str | None) -> str | None:
    if raw is None:
        return None
    candidate = Path(raw)
    if not raw.lstrip().startswith("{") and candidate.is_file():
        return candidate.read_text(encoding="utf-8")
    return raw


def _build_command(
    cfg: dict[str, Any],
    bin_path: str,
    args: argparse.Namespace,
    schema: str | None,
    defaults: dict[str, Any],
    model_value: str | None,
) -> tuple[list[str], list[str]]:
    """按 backend 的 options 映射拼命令；返回 (命令, 被忽略的选项警告)。"""
    cmd = [bin_path, *[str(a) for a in cfg["base_args"]]]
    option_flags: dict[str, str] = cfg.get("options") or {}
    ignored: list[str] = []

    def add(option: str, value: Any, explicit: bool = True) -> None:
        if value in (None, "", []):
            return
        flag = option_flags.get(option)
        if not flag:
            if explicit:
                ignored.append(option)
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                cmd.extend([flag, str(item)])
        else:
            cmd.extend([flag, str(value)])

    explicit_turns = args.max_turns is not None
    max_turns = args.max_turns if explicit_turns else defaults.get("max_turns", DEFAULT_MAX_TURNS)
    add("max_turns", max_turns if (max_turns and max_turns > 0) else None, explicit=explicit_turns)
    add("model", model_value)
    add("fallback_model", args.fallback_model)
    add("effort", args.effort)
    add("resume", args.resume)
    add("session_id", args.session_id)
    add("add_dir", args.add_dir)
    add("json_schema", schema)
    for extra in args.extra_arg or []:
        cmd.append(extra)
    return cmd, ignored


# --------------------------------------------------------------------------- #
# 进程执行与输出解析
# --------------------------------------------------------------------------- #

def _kill_group(pid: int, sig: int) -> None:
    """只向本次启动的进程组发信号，绝不按名字 pkill。"""
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _run_process(
    prompt: str,
    cmd: list[str],
    cwd: Path,
    timeout: int,
    out_path: Path,
    err_path: Path,
    env: dict[str, str] | None = None,
) -> tuple[int | None, bool, float]:
    start = time.monotonic()
    prompt_bytes = prompt.encode("utf-8")
    timed_out = False
    with out_path.open("wb") as stdout_f, err_path.open("wb") as stderr_f:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=stdout_f,
            stderr=stderr_f,
            start_new_session=True,
            env=env,
        )
        try:
            proc.communicate(input=prompt_bytes, timeout=timeout if timeout > 0 else None)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_group(proc.pid, signal.SIGTERM)
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                _kill_group(proc.pid, signal.SIGKILL)
                proc.communicate()
        except BaseException:
            _kill_group(proc.pid, signal.SIGTERM)
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                _kill_group(proc.pid, signal.SIGKILL)
                proc.communicate()
            raise
    return proc.returncode, timed_out, time.monotonic() - start


def _parse_events(text: str) -> list[dict[str, Any]]:
    """兼容普通 JSON 数组输出与 stream-json 的逐行 JSON 输出。"""
    stripped = text.strip()
    if not stripped:
        return []
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        events: list[dict[str, Any]] = []
        for line in stripped.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                events.append(obj)
        if events:
            return events
        first_bracket = stripped.find("[")
        if first_bracket != -1:
            try:
                data = json.loads(stripped[first_bracket:])
            except json.JSONDecodeError:
                data = None
        else:
            data = None
        if data is None:
            raise
    if isinstance(data, list):
        return [event for event in data if isinstance(event, dict)]
    if isinstance(data, dict):
        return [data]
    raise ValueError("agent 输出不是 JSON 对象或数组")


def _dig(data: Any, dotted: str | None) -> Any:
    if not dotted:
        return None
    cur = data
    for part in [p for p in dotted.split(".") if p]:
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        else:
            return None
        if cur is None:
            return None
    return cur


def _extract_codex_result(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """从 codex exec --json 事件流合成统一 result 事件。"""
    thread_id: str | None = None
    last_message: str | None = None
    error_message: str | None = None
    usage: Any = None
    saw_turn_completed = False
    for event in events:
        etype = str(event.get("type") or "")
        if etype == "thread.started":
            thread_id = event.get("thread_id") or event.get("session_id") or thread_id
        elif etype == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    last_message = text
        elif etype == "turn.completed":
            saw_turn_completed = True
            usage = event.get("usage")
        elif etype in ("turn.failed", "error"):
            error = event.get("error")
            if isinstance(error, dict):
                error_message = str(error.get("message") or error)
            else:
                error_message = str(error or event.get("message") or "codex turn failed")
    if not saw_turn_completed and error_message is None and last_message is None:
        return None
    failed = error_message is not None
    return {
        "type": "result",
        "subtype": "error" if failed else "success",
        "is_error": failed,
        "result": last_message or error_message or "",
        "session_id": thread_id,
        "num_turns": None,
        "duration_ms": None,
        "permission_denials": [],
        "usage": usage,
        "_error_message": error_message,
    }


def _extract_result(
    events: list[dict[str, Any]], result_cfg: dict[str, Any], output_mode: str = "event_stream"
) -> dict[str, Any] | None:
    if output_mode == "codex_json":
        return _extract_codex_result(events)
    type_field = result_cfg.get("type_field", "type")
    type_value = result_cfg.get("type_value", "result")
    results = [event for event in events if event.get(type_field) == type_value]
    return results[-1] if results else None


def _result_failed(result: dict[str, Any], result_cfg: dict[str, Any]) -> bool:
    error_field = result_cfg.get("is_error_field", "is_error")
    subtype_field = result_cfg.get("subtype_field", "subtype")
    success_subtype = result_cfg.get("success_subtype", "success")
    if result.get(error_field):
        return True
    return result.get(subtype_field) != success_subtype


def _result_text(result: dict[str, Any], result_cfg: dict[str, Any]) -> str | None:
    text_path = result_cfg.get("text_path")
    if text_path:
        value = _dig(result, text_path)
        if isinstance(value, str):
            return value
        if value is not None:
            return json.dumps(value, ensure_ascii=False)
        return ""
    value = result.get(result_cfg.get("text_field", "result"))
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        content = value.get("content")
        if isinstance(content, str):
            return content
        return json.dumps(value, ensure_ascii=False)
    if value is None and result.get("_error_message"):
        return str(result["_error_message"])
    return None


def _tail(text: str, limit: int = STDERR_TAIL_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= limit else "…" + text[-limit:]


# --------------------------------------------------------------------------- #
# 状态选择
# --------------------------------------------------------------------------- #

def _ordered_candidates(
    requested: str,
    role: str,
    backends: dict[str, dict[str, Any]],
    top_cfg: dict[str, Any],
    state: dict[str, Any] | None,
) -> tuple[list[str], bool]:
    """返回 (候选后端列表, 是否自动选择模式)。"""
    never = list(top_cfg.get("never_delegate") or [])
    if requested != "auto":
        denied = {str(x).lower() for x in never} | {"claude"}
        if requested.lower() in denied:
            _die(f"禁止委派：`{requested}` 在主 agent 禁止委派名单中（主 agent 不能委派给自己）", EXIT_ENV)
        if requested not in backends:
            known = ", ".join(sorted(backends))
            _die(f"未知 backend `{requested}`；可用: {known}（或 --backend auto）")
        reason = _forbidden_reason(requested, backends[requested], never)
        if reason:
            _die(f"禁止委派：{reason}", EXIT_ENV)
        return [requested], False

    routing = top_cfg.get("routing") if isinstance(top_cfg.get("routing"), dict) else {}
    order = routing.get(role) or routing.get("default") or []
    if not order:
        if len(backends) == 1:
            order = list(backends)
        else:
            known = ", ".join(sorted(backends))
            _die(f"有多个 backend，请用 --backend 指定（或配置 routing）；可用: {known}")
    ordered: list[str] = []
    for name in order:
        if name in backends and name not in ordered:
            reason = _forbidden_reason(name, backends[name], never)
            if reason is None:
                ordered.append(name)
    for name in sorted(backends):
        if name not in ordered:
            if _forbidden_reason(name, backends[name], never) is None:
                ordered.append(name)
    if not ordered:
        _die("没有可委派的后端（检查 backends.json 与 never_delegate）")

    state_backends = (state or {}).get("backends") if isinstance(state, dict) else None
    if isinstance(state_backends, dict) and state_backends:
        installed = [n for n in ordered if (state_backends.get(n) or {}).get("installed")]
        healthy = [
            n for n in installed
            if (state_backends.get(n) or {}).get("health") in ("ready", "unknown")
        ]
        if healthy:
            return healthy + [n for n in installed if n not in healthy], True
        if installed:
            return installed, True
    return ordered, True


def _backend_state_entry(state: dict[str, Any], name: str, cfg: dict[str, Any]) -> dict[str, Any]:
    backends = state.setdefault("backends", {})
    entry = backends.get(name)
    if not isinstance(entry, dict):
        entry = {
            "label": cfg.get("label") or name,
            "roles": list(cfg.get("roles") or []),
            "bin": None,
            "installed": None,
            "version": None,
            "models": [],
            "model_names": {},
            "role_models": {},
            "auth": {"ok": None, "checked_at": None, "source": None, "note": None},
            "health": "unknown",
            "stats": {"success": 0, "total": 0},
            "last_run": None,
        }
        backends[name] = entry
    entry.setdefault("stats", {"success": 0, "total": 0})
    return entry


def _merge_probe_state(state: dict[str, Any], top_cfg: dict[str, Any]) -> None:
    if isinstance(top_cfg.get("routing"), dict):
        state["routing"] = top_cfg["routing"]
    if isinstance(top_cfg.get("defaults"), dict):
        state["defaults"] = {**(state.get("defaults") or {}), **top_cfg["defaults"]}
    if top_cfg.get("never_delegate"):
        state["never_delegate"] = top_cfg["never_delegate"]


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

class _ArgumentParser(argparse.ArgumentParser):
    """让参数错误统一落到 EXIT_ENV，避免与超时的 EXIT_TIMEOUT=2 混淆。"""

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        print(f"error: {message}", file=sys.stderr)
        raise SystemExit(EXIT_ENV)


def main(argv: list[str] | None = None) -> int:
    depth_raw = os.environ.get(DEPTH_ENV)
    if depth_raw and os.environ.get("AGENT_DELEGATE_ALLOW_NESTED") != "1":
        _die(
            f"检测到嵌套委派（{DEPTH_ENV}={depth_raw}）：子 agent 不允许再次调用 agent-delegate，"
            "请让子 agent 自己完成任务。",
            EXIT_ENV,
        )

    parser = _ArgumentParser(description="Robust non-interactive wrapper for external agent CLIs")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--probe", action="store_true", help="重新探测本机所有外部 agent CLI 并更新 state")
    mode_group.add_argument("--status", action="store_true", help="查看当前主机探测状态与路由")
    prompt_group = parser.add_mutually_exclusive_group()
    prompt_group.add_argument("--prompt", help="任务提示词；较长或含特殊字符时建议用 --prompt-file")
    prompt_group.add_argument("--prompt-file", help="提示词文件路径；'-' 表示从 stdin 读取")
    parser.add_argument("--acceptance", help="主 agent 设置的自验门槛（命令+通过标准）；会注入到子 agent prompt 顶部")
    parser.add_argument("--acceptance-file", help="自验门槛文件路径（较长或含特殊字符时推荐）")
    parser.add_argument("--backend", help="backend 名称或 auto（默认取 AGENT_DELEGATE_BACKEND，否则 auto）")
    parser.add_argument("--backends-file", help="backend 配置文件路径（默认仓库根 backends.json）")
    parser.add_argument("--role", default="default", help="任务角色（default/research/coding/media/large_context），影响路由与模型")
    parser.add_argument("--label", help="本次任务标签，写入 history.jsonl 便于审计")
    parser.add_argument("--no-guard", action="store_true", help="不注入防递归/防再委派前置提示（不推荐）")
    parser.add_argument("--cwd", default=".", help="被调用 agent 的工作目录（默认当前目录）")
    parser.add_argument("--timeout", type=int, default=None, help="超时秒数，0 表示不限时（默认取 defaults.timeout_seconds）")
    parser.add_argument("--max-turns", type=int, default=None, help="最大 agent turn 数，0 表示不传（仅支持的 backend）")
    parser.add_argument("--model", help="模型 ID（默认按 state 模型列表自动解析）")
    parser.add_argument("--fallback-model", help="默认模型过载时的回退模型（若后端支持）")
    parser.add_argument("--effort", help="推理强度等模型参数（若后端支持）")
    parser.add_argument("--json-schema", help="结构化输出 JSON Schema（内联 JSON 或文件路径，若后端支持）")
    parser.add_argument("--add-dir", action="append", help="允许工具访问的额外目录，可重复（若后端支持）")
    parser.add_argument("--resume", help="继续已有会话的 session id（若后端支持）")
    parser.add_argument("--session-id", help="指定新会话的 session id（若后端支持）")
    parser.add_argument("--extra-arg", action="append", help="原样透传给后端的额外参数，可重复")
    parser.add_argument("--out-dir", help="运行目录（默认在系统临时目录下新建）")
    parser.add_argument("--bin", help="可执行文件（仅单后端/显式 --backend 时使用）")
    parser.add_argument("--json", action="store_true", help="只输出 summary JSON 到 stdout")
    args = parser.parse_args(argv)

    backends_file = sl.backends_file_path(args.backends_file)
    backends, top_cfg = _load_config(backends_file)
    defaults = dict(top_cfg.get("defaults") or {})
    never = list(top_cfg.get("never_delegate") or [])

    has_probe_cfg = any(
        isinstance(cfg, dict) and isinstance(cfg.get("probe"), dict) and cfg.get("probe")
        for cfg in backends.values()
    )

    # ---- 探测 / 状态 -------------------------------------------------------
    if args.probe:
        state = probe_lib.probe_all(backends, top_cfg, sl.load_host_state())
        try:
            sl.save_host_state(state)
        except OSError as exc:
            print(f"warning: 写入 state 失败: {exc}", file=sys.stderr)
        vis_warnings = _skill_visibility_warnings()
        for warning in vis_warnings:
            print(f"warning: {warning}", file=sys.stderr)
        if args.json:
            print(json.dumps(state, ensure_ascii=False, indent=2))
        else:
            print(probe_lib.format_status(state))
            for warning in vis_warnings:
                print(f"WARNING: {warning}")
        return 0

    state = sl.load_host_state()
    ttl_days = defaults.get("state_ttl_days", 7)
    auto_probe = (
        has_probe_cfg
        and os.environ.get("AGENT_DELEGATE_NO_AUTOPROBE") != "1"
        and args.backends_file is None
        and os.environ.get("AGENT_DELEGATE_BACKENDS") is None
    )
    needs_probe = state is None or not sl.state_is_fresh(state, ttl_days) or any(
        name not in (state.get("backends") or {})
        for name, cfg in backends.items()
        if _forbidden_reason(name, cfg, never) is None
    )
    if auto_probe and (args.status or needs_probe):
        state = probe_lib.probe_all(backends, top_cfg, state)
        try:
            sl.save_host_state(state)
        except OSError as exc:
            print(f"warning: 写入 state 失败: {exc}", file=sys.stderr)

    if args.status:
        if state is None:
            _die("尚无本机 state；请先运行 --probe")
        vis_warnings = _skill_visibility_warnings()
        for warning in vis_warnings:
            print(f"warning: {warning}", file=sys.stderr)
        if args.json:
            print(json.dumps(state, ensure_ascii=False, indent=2))
        else:
            print(probe_lib.format_status(state))
            for warning in vis_warnings:
                print(f"WARNING: {warning}")
        return 0

    if state is None:
        state = {
            "schema_version": sl.SCHEMA_VERSION,
            "host": sl.host_name(),
            "probed_at": None,
            "state_dir": str(sl.state_dir()),
            "defaults": defaults,
            "routing": dict(top_cfg.get("routing") or {}),
            "never_delegate": never,
            "backends": {},
        }
    _merge_probe_state(state, top_cfg)

    # ---- 任务执行 ---------------------------------------------------------
    requested_backend = args.backend or os.environ.get("AGENT_DELEGATE_BACKEND") or DEFAULT_BACKEND
    role = args.role or "default"
    candidates, auto_mode = _ordered_candidates(requested_backend, role, backends, top_cfg, state)

    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        _die(f"工作目录不存在: {cwd}")
    prompt = _read_prompt(args)
    acceptance = _read_acceptance(args)
    prompt_with_acceptance = _apply_acceptance(prompt, acceptance)
    guarded_prompt = (
        prompt_with_acceptance if args.no_guard else _apply_guard(prompt_with_acceptance, cwd, candidates[0])
    )
    schema = _load_json_schema(args.json_schema)

    if args.out_dir:
        run_dir = Path(args.out_dir).expanduser().resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
    else:
        run_dir = Path(tempfile.mkdtemp(prefix="agent_delegate_"))
    out_path = run_dir / "stdout.json"
    err_path = run_dir / "stderr.log"
    (run_dir / "prompt.txt").write_text(guarded_prompt, encoding="utf-8")

    timeout = args.timeout if args.timeout is not None else int(defaults.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS))
    child_env = dict(os.environ)
    try:
        child_env[DEPTH_ENV] = str(int(depth_raw or 0) + 1)
    except ValueError:
        child_env[DEPTH_ENV] = "1"

    attempts: list[dict[str, Any]] = []
    pending_warnings: list[str] = []
    final_summary: dict[str, Any] | None = None
    final_code = EXIT_ENV

    for index, backend_name in enumerate(candidates):
        cfg = backends[backend_name]
        entry = _backend_state_entry(state, backend_name, cfg)

        # 解析可执行文件
        bin_override = args.bin if (not auto_mode or len(candidates) == 1) else None
        bin_path, bin_err = probe_lib.resolve_bin(backend_name, cfg, bin_override)
        if not bin_path:
            attempts.append({"backend": backend_name, "exit_code": EXIT_ENV, "status": "env_error", "reason": bin_err})
            if auto_mode and index < len(candidates) - 1:
                continue
            _die(bin_err or f"找不到 {backend_name} 可执行文件", EXIT_ENV)

        # 选择模型
        if args.model:
            model_value = args.model
            model_source = "user"
            model_resolved = None
        else:
            resolved = sl.resolve_backend_model(backend_name, role, cfg, entry, defaults)
            if resolved:
                model_value = resolved["resolved"]
                model_source = resolved.get("source") or "state_default"
                model_resolved = resolved
            else:
                model_value = None
                model_source = "backend_default"
                model_resolved = None

        cmd, ignored_options = _build_command(cfg, bin_path, args, schema, defaults, model_value)
        returncode, timed_out, elapsed = _run_process(
            guarded_prompt, cmd, cwd, timeout, out_path, err_path, env=child_env
        )

        stdout_text = out_path.read_text(encoding="utf-8", errors="replace")
        stderr_text = err_path.read_text(encoding="utf-8", errors="replace")

        auth_re = re.compile(cfg["auth_pattern"], re.IGNORECASE) if cfg.get("auth_pattern") else None
        result_cfg: dict[str, Any] = cfg["result"]
        output_mode = cfg.get("output_mode", "event_stream")

        summary: dict[str, Any] = {
            "backend": backend_name,
            "requested_backend": requested_backend,
            "role": role,
            "model": model_value,
            "model_source": model_source,
            "model_resolved": model_resolved,
            "label": args.label,
            "acceptance_provided": bool(acceptance and acceptance.strip()),
            "host": state.get("host"),
            "status": "unknown",
            "exit_code": None,
            "exit_reason": "",
            "returncode": returncode,
            "timed_out": timed_out,
            "elapsed_seconds": round(elapsed, 3),
            "cwd": str(cwd),
            "run_dir": str(run_dir),
            "stdout_path": str(out_path),
            "stderr_path": str(err_path),
            "session_id": None,
            "num_turns": None,
            "duration_ms": None,
            "result": None,
            "structured_output": None,
            "permission_denials": [],
            "warnings": list(pending_warnings) + [
                f"后端 `{backend_name}` 不支持选项 `{opt}`，已忽略" for opt in ignored_options
            ],
            "stderr_tail": _tail(stderr_text),
            "usage": None,
        }

        def classify() -> tuple[int, str, str, dict[str, Any] | None]:
            if timed_out:
                return EXIT_TIMEOUT, "timeout", f"超过 {timeout} 秒，已终止进程组", None
            result: dict[str, Any] | None = None
            parse_error = ""
            if stdout_text.strip():
                try:
                    events = _parse_events(stdout_text)
                    result = _extract_result(events, result_cfg, output_mode)
                except (json.JSONDecodeError, ValueError) as exc:
                    parse_error = str(exc)
            auth_failed = bool(auth_re and (auth_re.search(stderr_text) or auth_re.search(stdout_text)))
            result_failed = bool(result is not None and _result_failed(result, result_cfg))
            if auth_failed and (result is None or result_failed):
                login_hint = cfg.get("login_hint") or "请用户在交互终端重新登录该工具后重试；不要自动循环重试。"
                return EXIT_AUTH, "auth_error", f"认证失败或已过期（401）。{login_hint}", result
            if result is None:
                if returncode not in (0, None):
                    return EXIT_TASK, "process_error", f"{backend_name} 以退出码 {returncode} 结束且没有 result 事件", None
                if not stdout_text.strip():
                    return EXIT_MALFORMED, "malformed_output", "stdout 为空且没有认证错误信息", None
                return EXIT_MALFORMED, "malformed_output", parse_error or "输出中没有 result 事件", None
            if auth_failed and result_failed:
                return EXIT_AUTH, "auth_error", "认证在任务执行中失效（401），需要重新登录", result
            if result_failed:
                subtype = result.get(result_cfg.get("subtype_field", "subtype"), "error")
                return EXIT_TASK, "task_error", f"{backend_name} 返回失败：subtype={subtype}", result
            return EXIT_OK, "success", "ok", result

        code, status, reason, result = classify()
        summary["status"] = status
        summary["exit_reason"] = reason
        if result is not None:
            summary["session_id"] = result.get(result_cfg.get("session_id_field", "session_id"))
            summary["num_turns"] = result.get(result_cfg.get("num_turns_field", "num_turns"))
            summary["duration_ms"] = result.get(result_cfg.get("duration_ms_field", "duration_ms"))
            summary["result"] = _result_text(result, result_cfg)
            summary["structured_output"] = result.get(result_cfg.get("structured_output_field", "structured_output"))
            summary["permission_denials"] = result.get(result_cfg.get("permission_denials_field", "permission_denials")) or []
            summary["usage"] = result.get(result_cfg.get("usage_field", "usage"))
        if code == EXIT_OK:
            if summary["permission_denials"]:
                summary["warnings"].append("存在权限拒绝记录，请检查 permission_denials 与工作区改动")
            if returncode not in (0, None):
                summary["warnings"].append(f"result 成功但进程退出码为 {returncode}")

        # 更新本机状态
        entry["installed"] = True
        entry["bin"] = entry.get("bin") or bin_path
        if model_value and model_resolved:
            entry["last_model"] = model_value
        stats = entry.setdefault("stats", {"success": 0, "total": 0})
        stats["total"] = int(stats.get("total") or 0) + 1
        if code == EXIT_OK:
            stats["success"] = int(stats.get("success") or 0) + 1
            entry["auth"] = {"ok": True, "checked_at": sl.now_iso(), "source": "run", "note": None}
            entry["health"] = "ready"
        elif code == EXIT_AUTH:
            entry["auth"] = {"ok": False, "checked_at": sl.now_iso(), "source": "run", "note": reason}
            entry["health"] = "needs_login"
        entry["last_run"] = {
            "at": sl.now_iso(),
            "status": status,
            "exit_code": code,
            "elapsed_seconds": summary["elapsed_seconds"],
            "label": args.label,
            "role": role,
            "model": model_value,
            "model_source": model_source,
        }

        attempt_record = {
            "backend": backend_name,
            "status": status,
            "exit_code": code,
            "reason": reason,
            "model": model_value,
            "model_source": model_source,
            "session_id": summary["session_id"],
            "elapsed_seconds": summary["elapsed_seconds"],
        }
        attempts.append(attempt_record)
        summary["attempts"] = list(attempts)

        # 历史记录（每次尝试一条，便于审计）
        try:
            sl.append_history({
                "at": sl.now_iso(),
                "host": state.get("host"),
                "backend": backend_name,
                "requested_backend": requested_backend,
                "attempt": index + 1,
                "role": role,
                "model": model_value,
                "model_source": model_source,
                "label": args.label,
                "status": status,
                "exit_code": code,
                "exit_reason": reason,
                "elapsed_seconds": summary["elapsed_seconds"],
                "session_id": summary["session_id"],
                "cwd": str(cwd),
                "run_dir": str(run_dir),
                "prompt_head": guarded_prompt[:200],
            })
        except OSError as exc:
            summary["warnings"].append(f"写入 history 失败: {exc}")

        # 自动模式下，认证/环境类失败切换到下一个候选
        if code in (EXIT_AUTH, EXIT_ENV) and auto_mode and index < len(candidates) - 1:
            summary["warnings"].append(f"backend `{backend_name}` 不可用（{reason}），自动尝试下一个候选")
            pending_warnings = list(summary["warnings"])
            continue

        final_summary = summary
        final_code = code
        break

    if final_summary is None:
        _die(f"所有候选后端均不可用: {', '.join(candidates)}")

    final_summary["attempts"] = attempts
    final_summary["state_dir"] = str(sl.state_dir())

    def finish() -> int:
        final_summary["exit_code"] = final_code
        (run_dir / "summary.json").write_text(
            json.dumps(final_summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        try:
            sl.save_host_state(state)
        except OSError:
            pass
        if args.json:
            print(json.dumps(final_summary, ensure_ascii=False, indent=2))
        else:
            _print_human(final_summary["backend"], final_summary, final_code)
        return final_code

    return finish()


def _print_human(backend: str, summary: dict[str, Any], code: int) -> None:
    metrics = (
        f"status={summary['status']} exit={summary['exit_code']} "
        f"turns={summary['num_turns']} dur={summary['elapsed_seconds']}s"
    )
    print(f"[{backend}] {metrics}")
    print(f"[{backend}] role={summary.get('role')} model={summary.get('model')} source={summary.get('model_source')}")
    print(f"[{backend}] session_id={summary['session_id']}")
    print(f"[{backend}] run_dir={summary['run_dir']}")
    if summary["exit_reason"] != "ok":
        print(f"[{backend}] reason: {summary['exit_reason']}")
    for warning in summary["warnings"]:
        print(f"[{backend}] WARNING: {warning}")
    if summary["permission_denials"]:
        print(f"[{backend}] permission_denials={json.dumps(summary['permission_denials'], ensure_ascii=False)}")

    if code == EXIT_OK:
        print("--- result ---")
        if summary["structured_output"] is not None:
            print(json.dumps(summary["structured_output"], ensure_ascii=False, indent=2))
        elif summary["result"]:
            print(summary["result"])
        else:
            print("(empty result)")
    else:
        if summary["result"]:
            print("--- partial result ---")
            print(_tail(str(summary["result"])))
        if summary["stderr_tail"]:
            print("--- stderr tail ---")
            print(summary["stderr_tail"])


if __name__ == "__main__":
    sys.exit(main())
