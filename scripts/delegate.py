#!/usr/bin/env python3
"""把一段子任务无交互地委派给外部 agent CLI（headless 模式），并给出可信的成功/失败判定。

支持的 agent 工具写在仓库根的 backends.json 里（每个 backend 一份配置），
当前唯一实测过的 backend 是 codebuddy。脚本本身不绑定某个工具，新增工具只需加配置。

为什么需要这层封装：
- 不少 agent CLI 在鉴权失败、输出截断等情况下仍可能返回退出码 0，只看 `$?` 会误判成功；
- macOS 没有自带 `timeout(1)`，直接跑长任务容易挂住，且要保证只杀掉自己启动的进程组，
  不能误伤用户正在使用的交互式中会话；
- headless 模式会把完整事件流（包含超长的系统提示）写到 stdout，直接打印会污染上下文，
  这里只把最后的 result 摘要输出到终端，完整记录落在运行目录里。

退出码：
  0 成功
  2 超时（已杀掉本次启动的进程组）
  3 认证失败/过期（401，需要用户在交互终端重新登录）
  4 任务执行失败（is_error、非 success 子类型、或进程非零退出）
  5 输出无法解析（空输出/JSON 损坏/缺少 result 事件）
  6 环境问题（找不到可执行文件、backend 配置错误、参数错误）
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_TIMEOUT = 2
EXIT_AUTH = 3
EXIT_TASK = 4
EXIT_MALFORMED = 5
EXIT_ENV = 6

DEFAULT_MAX_TURNS = 40
DEFAULT_TIMEOUT_SECONDS = 900
STDERR_TAIL_CHARS = 1200
DEFAULT_BACKEND = "codebuddy"

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BACKENDS_FILE = REPO_ROOT / "backends.json"


def _die(message: str, code: int = EXIT_ENV) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(code)


# --------------------------------------------------------------------------- #
# backend 配置
# --------------------------------------------------------------------------- #

def _load_backends(path: Path) -> dict[str, dict[str, Any]]:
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
    return backends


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
    if cfg.get("output_mode", "event_stream") != "event_stream":
        _die(f"backend `{name}` 的 output_mode 暂只支持 event_stream")
    if "auth_pattern" in cfg:
        try:
            re.compile(cfg["auth_pattern"])
        except re.error as exc:
            _die(f"backend `{name}` 的 auth_pattern 不是合法正则: {exc}")


def _select_backend(backends: dict[str, dict[str, Any]], requested: str | None) -> tuple[str, dict[str, Any]]:
    if requested:
        if requested not in backends:
            known = ", ".join(sorted(backends))
            _die(f"未知 backend `{requested}`；可用: {known}")
        return requested, backends[requested]
    if len(backends) == 1:
        name = next(iter(backends))
        return name, backends[name]
    known = ", ".join(sorted(backends))
    _die(f"有多个 backend，请用 --backend 指定（或设置 AGENT_DELEGATE_BACKEND）；可用: {known}")
    raise AssertionError("unreachable")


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


def _load_json_schema(raw: str | None) -> str | None:
    if raw is None:
        return None
    candidate = Path(raw)
    if not raw.lstrip().startswith("{") and candidate.is_file():
        return candidate.read_text(encoding="utf-8")
    return raw


def _resolve_bin(backend_name: str, cfg: dict[str, Any], override: str | None) -> str:
    env_name = cfg.get("bin_env") or ""
    raw = override or (os.environ.get(env_name) if env_name else None)
    if raw:
        if os.sep in raw:
            path = Path(raw).expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
            _die(f"{backend_name} 可执行文件不存在或不可执行: {path}")
        found = shutil.which(raw)
        if not found:
            _die(f"找不到 {backend_name} 命令（{raw}）；请确认已安装并在 PATH 中，或用 --bin 指定")
        return found
    candidates = [str(c) for c in cfg["bin"]]
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found
    hint = f"，或用环境变量 {env_name} / --bin 指定" if env_name else "，或用 --bin 指定"
    _die(f"找不到 {' / '.join(candidates)} 命令；请确认已安装并在 PATH 中{hint}")
    raise AssertionError("unreachable")


def _build_command(
    cfg: dict[str, Any], bin_path: str, args: argparse.Namespace, schema: str | None
) -> tuple[list[str], list[str]]:
    """按 backend 的 options 映射拼命令；返回 (命令, 被忽略的选项警告)。"""
    cmd = [bin_path, *[str(a) for a in cfg["base_args"]]]
    option_flags: dict[str, str] = cfg.get("options") or {}
    ignored: list[str] = []

    def add(option: str, value: Any) -> None:
        if value in (None, "", []):
            return
        flag = option_flags.get(option)
        if not flag:
            ignored.append(option)
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                cmd.extend([flag, str(item)])
        else:
            cmd.extend([flag, str(value)])

    max_turns = args.max_turns if (args.max_turns and args.max_turns > 0) else None
    add("max_turns", max_turns)
    add("model", args.model)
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
    except ProcessLookupError:
        pass
    except PermissionError:
        pass


def _run_process(
    prompt: str, cmd: list[str], cwd: Path, timeout: int, out_path: Path, err_path: Path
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


def _extract_result(events: list[dict[str, Any]], result_cfg: dict[str, Any]) -> dict[str, Any] | None:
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


def _tail(text: str, limit: int = STDERR_TAIL_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= limit else "…" + text[-limit:]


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
    parser = _ArgumentParser(description="Robust non-interactive wrapper for external agent CLIs")
    prompt_group = parser.add_mutually_exclusive_group()
    prompt_group.add_argument("--prompt", help="任务提示词；较长或含特殊字符时建议用 --prompt-file")
    prompt_group.add_argument("--prompt-file", help="提示词文件路径；'-' 表示从 stdin 读取")
    parser.add_argument("--backend", help="backend 名称（默认取 AGENT_DELEGATE_BACKEND，否则 codebuddy）")
    parser.add_argument("--backends-file", help="backend 配置文件路径（默认仓库根 backends.json）")
    parser.add_argument("--cwd", default=".", help="被调用 agent 的工作目录（默认当前目录）")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS, help="超时秒数，0 表示不限时")
    parser.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS, help="最大 agent turn 数，0 表示不传")
    parser.add_argument("--model", help="模型 ID（默认使用后端自身默认模型）")
    parser.add_argument("--fallback-model", help="默认模型过载时的回退模型（若后端支持）")
    parser.add_argument("--effort", help="推理强度等模型参数（若后端支持）")
    parser.add_argument("--json-schema", help="结构化输出 JSON Schema（内联 JSON 或文件路径，若后端支持）")
    parser.add_argument("--add-dir", action="append", help="允许工具访问的额外目录，可重复（若后端支持）")
    parser.add_argument("--resume", help="继续已有会话的 session id（若后端支持）")
    parser.add_argument("--session-id", help="指定新会话的 session id（若后端支持）")
    parser.add_argument("--extra-arg", action="append", help="原样透传给后端的额外参数，可重复")
    parser.add_argument("--out-dir", help="运行目录（默认在系统临时目录下新建）")
    parser.add_argument("--bin", help="可执行文件（默认按 backends.json 的 bin/bin_env 解析）")
    parser.add_argument("--json", action="store_true", help="只输出 summary JSON 到 stdout")
    args = parser.parse_args(argv)

    backends_file = Path(
        args.backends_file or os.environ.get("AGENT_DELEGATE_BACKENDS") or DEFAULT_BACKENDS_FILE
    ).expanduser()
    backends = _load_backends(backends_file)
    backend_name, cfg = _select_backend(
        backends, args.backend or os.environ.get("AGENT_DELEGATE_BACKEND") or DEFAULT_BACKEND
    )

    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        _die(f"工作目录不存在: {cwd}")
    bin_path = _resolve_bin(backend_name, cfg, args.bin)
    prompt = _read_prompt(args)
    schema = _load_json_schema(args.json_schema)

    if args.out_dir:
        run_dir = Path(args.out_dir).expanduser().resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
    else:
        run_dir = Path(tempfile.mkdtemp(prefix="agent_delegate_"))
    out_path = run_dir / "stdout.json"
    err_path = run_dir / "stderr.log"
    (run_dir / "prompt.txt").write_text(prompt, encoding="utf-8")

    cmd, ignored_options = _build_command(cfg, bin_path, args, schema)
    returncode, timed_out, elapsed = _run_process(prompt, cmd, cwd, args.timeout, out_path, err_path)

    stdout_text = out_path.read_text(encoding="utf-8", errors="replace")
    stderr_text = err_path.read_text(encoding="utf-8", errors="replace")

    auth_re = re.compile(cfg["auth_pattern"], re.IGNORECASE) if cfg.get("auth_pattern") else None
    result_cfg: dict[str, Any] = cfg["result"]

    summary: dict[str, Any] = {
        "backend": backend_name,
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
        "warnings": [f"后端 `{backend_name}` 不支持选项 `{opt}`，已忽略" for opt in ignored_options],
        "stderr_tail": _tail(stderr_text),
        "usage": None,
    }

    def finish(code: int, status: str, reason: str) -> int:
        summary["exit_code"] = code
        summary["status"] = status
        summary["exit_reason"] = reason
        (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            _print_human(backend_name, summary, code)
        return code

    if timed_out:
        return finish(EXIT_TIMEOUT, "timeout", f"超过 {args.timeout} 秒，已终止进程组")

    result: dict[str, Any] | None = None
    parse_error = ""
    if stdout_text.strip():
        try:
            events = _parse_events(stdout_text)
            result = _extract_result(events, result_cfg)
        except (json.JSONDecodeError, ValueError) as exc:
            parse_error = str(exc)

    auth_failed = bool(auth_re and (auth_re.search(stderr_text) or auth_re.search(stdout_text)))
    result_failed = bool(result is not None and _result_failed(result, result_cfg))

    if auth_failed and (result is None or result_failed):
        login_hint = cfg.get("login_hint") or "请用户在交互终端重新登录该工具后重试；不要自动循环重试。"
        return finish(EXIT_AUTH, "auth_error", f"认证失败或已过期（401）。{login_hint}")

    if result is None:
        if returncode not in (0, None):
            return finish(EXIT_TASK, "process_error", f"{backend_name} 以退出码 {returncode} 结束且没有 result 事件")
        if not stdout_text.strip():
            return finish(EXIT_MALFORMED, "malformed_output", "stdout 为空且没有认证错误信息")
        return finish(EXIT_MALFORMED, "malformed_output", parse_error or "输出中没有 result 事件")

    summary["session_id"] = result.get("session_id")
    summary["num_turns"] = result.get("num_turns")
    summary["duration_ms"] = result.get("duration_ms")
    summary["result"] = result.get("result")
    summary["structured_output"] = result.get("structured_output")
    summary["permission_denials"] = result.get("permission_denials") or []
    summary["usage"] = result.get("usage")

    if auth_failed and result_failed:
        return finish(EXIT_AUTH, "auth_error", "认证在任务执行中失效（401），需要重新登录")
    if result_failed:
        subtype = result.get(result_cfg.get("subtype_field", "subtype"), "error")
        return finish(EXIT_TASK, "task_error", f"{backend_name} 返回失败：subtype={subtype}")
    if summary["permission_denials"]:
        summary["warnings"].append("存在权限拒绝记录，请检查 permission_denials 与工作区改动")
    if returncode not in (0, None):
        summary["warnings"].append(f"result 成功但进程退出码为 {returncode}")

    return finish(EXIT_OK, "success", "ok")


def _print_human(backend: str, summary: dict[str, Any], code: int) -> None:
    metrics = (
        f"status={summary['status']} exit={summary['exit_code']} "
        f"turns={summary['num_turns']} dur={summary['elapsed_seconds']}s"
    )
    print(f"[{backend}] {metrics}")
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