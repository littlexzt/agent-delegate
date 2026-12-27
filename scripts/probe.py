#!/usr/bin/env python3
"""探测本机可用的外部 agent CLI，生成/刷新 host-<name>.json。

只依赖标准库。被 delegate.py 调用，也可以直接运行：
    python3 scripts/probe.py [--backends-file PATH] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import state_lib as sl  # noqa: E402

PROBE_TIMEOUT_SECONDS = 25
MAX_MODELS = 200


def _is_forbidden_backend(name: str, cfg: dict[str, Any], never: list[str]) -> bool:
    denied = {x.lower() for x in never} | {"claude"}
    if name.lower() in denied:
        return True
    if cfg.get("delegatable") is False:
        return True
    for candidate in cfg.get("bin") or []:
        base = os.path.basename(str(candidate)).lower()
        if base in denied:
            return True
    return False


def resolve_bin(name: str, cfg: dict[str, Any], override: str | None = None) -> tuple[str | None, str | None]:
    """解析可执行文件；返回 (路径, 错误信息)。不抛异常。"""
    env_name = str(cfg.get("bin_env") or "")
    raw = override or (os.environ.get(env_name) if env_name else None)
    if raw:
        if os.sep in raw:
            path = Path(raw).expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                return str(path), None
            return None, f"{name} 可执行文件不存在或不可执行: {path}"
        found = shutil.which(raw)
        if not found:
            return None, f"找不到 {name} 命令（{raw}）；请确认已安装并在 PATH 中，或用 --bin 指定"
        return found, None
    candidates = [str(c) for c in (cfg.get("bin") or [])]
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found, None
    hint = f"，或用环境变量 {env_name} / --bin 指定" if env_name else "，或用 --bin 指定"
    return None, f"找不到 {' / '.join(candidates)} 命令；请确认已安装并在 PATH 中{hint}"


def _run_text(cmd: list[str], timeout: int = PROBE_TIMEOUT_SECONDS) -> tuple[int | None, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            start_new_session=True,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return None, out, err + f"\ntimeout after {timeout}s"
    except OSError as exc:
        return None, "", str(exc)


def _first_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _parse_json_loose(text: str) -> Any:
    """从命令输出中提取 JSON：整体 JSON、逐行 JSONL，或最后一行 JSON 对象。"""
    stripped = (text or "").strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    parsed: list[Any] = []
    for line in stripped.splitlines():
        line = line.strip()
        if not line.startswith("{") and not line.startswith("["):
            continue
        try:
            parsed.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if parsed:
        # 优先取最后一个对象（通常是 result 事件）
        return parsed[-1]
    return None


def _dig(data: Any, dotted: str) -> Any:
    cur = data
    for part in [p for p in (dotted or "").split(".") if p]:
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


def _probe_models(cfg: dict[str, Any], bin_path: str, probe_cfg: dict[str, Any]) -> tuple[list[dict[str, str]], str | None]:
    spec = probe_cfg.get("models")
    if not isinstance(spec, dict):
        return [], None
    mode = spec.get("mode") or "command_json"
    args = [str(a) for a in (spec.get("args") or [])]
    code, out, err = _run_text([bin_path, *args])
    if code is None:
        return [], _first_line(err) or "探测模型列表失败"
    combined = out + "\n" + err

    if mode == "help_regex":
        regex = spec.get("regex") or ""
        try:
            match = re.search(regex, combined, re.MULTILINE)
        except re.error as exc:
            return [], f"models.regex 非法: {exc}"
        if not match:
            return [], "未在命令输出中找到模型列表"
        raw = match.group(1)
        sep = spec.get("separator") or ","
        ids = [part.strip() for part in raw.split(sep) if part.strip()]
        models = [{"id": mid, "name": ""} for mid in ids[:MAX_MODELS]]
        return models, None if models else "模型列表为空"

    if mode == "command_json":
        data = _parse_json_loose(out)
        if data is None:
            return [], "模型列表输出不是合法 JSON" + (f": {_first_line(err)}" if err.strip() else "")
        path = spec.get("json_path") or ""
        items = _dig(data, path) if path else data
        if items is None and isinstance(data, dict):
            # 兼容 {"type":"result","result":{...}} 的整体结构
            items = _dig(data, "result." + path if path else "result")
        if not isinstance(items, list):
            return [], f"模型列表 JSON 中找不到列表路径 `{path}`"
        id_field = spec.get("id_field") or "id"
        name_field = spec.get("name_field") or "name"
        models: list[dict[str, str]] = []
        for item in items[:MAX_MODELS]:
            if isinstance(item, str):
                models.append({"id": item, "name": ""})
            elif isinstance(item, dict):
                mid = str(item.get(id_field) or item.get("id") or "").strip()
                if not mid:
                    continue
                name = str(item.get(name_field) or item.get("name") or "").strip()
                models.append({"id": mid, "name": name})
        return models, None if models else "模型列表为空"

    return [], f"未知 models.mode: {mode}"


def _probe_auth(cfg: dict[str, Any], bin_path: str, probe_cfg: dict[str, Any], login_hint: str) -> dict[str, Any]:
    spec = probe_cfg.get("auth")
    checked_at = sl.now_iso()
    if not isinstance(spec, dict):
        return {"ok": None, "checked_at": checked_at, "source": "probe", "note": "该后端未配置登录态探测命令"}
    args = [str(a) for a in (spec.get("args") or [])]
    code, out, err = _run_text([bin_path, *args])
    combined = out + "\n" + err
    ok_re = re.compile(spec["ok_pattern"], re.IGNORECASE) if spec.get("ok_pattern") else None
    fail_re = re.compile(spec["fail_pattern"], re.IGNORECASE) if spec.get("fail_pattern") else None
    fail_match = fail_re.search(combined) if fail_re else None
    ok_match = ok_re.search(combined) if ok_re else None

    if code is None:
        return {"ok": False, "checked_at": checked_at, "source": "probe", "note": _first_line(err) or "探测超时"}
    if fail_match:
        return {
            "ok": False,
            "checked_at": checked_at,
            "source": "probe",
            "note": login_hint or _first_line(combined) or "认证失败",
        }
    if ok_match:
        return {"ok": True, "checked_at": checked_at, "source": "probe", "note": None}
    if code == 0:
        return {"ok": True, "checked_at": checked_at, "source": "probe", "note": None}
    return {
        "ok": False,
        "checked_at": checked_at,
        "source": "probe",
        "note": login_hint or _first_line(combined) or f"探测命令退出码 {code}",
    }


def probe_backend(name: str, cfg: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """探测单个 backend，保留旧 state 的 stats/last_run。"""
    previous = previous or {}
    entry: dict[str, Any] = {
        "label": cfg.get("label") or name,
        "roles": list(cfg.get("roles") or []),
        "notes": list(cfg.get("notes") or []),
        "verified": bool(cfg.get("verified", True)),
        "bin": None,
        "installed": False,
        "version": None,
        "models": [],
        "model_names": {},
        "models_error": None,
        "role_models": {},
        "auth": {"ok": None, "checked_at": None, "source": None, "note": None},
        "health": "not_installed",
        "stats": previous.get("stats") or {"success": 0, "total": 0},
        "last_run": previous.get("last_run"),
        "probed_at": sl.now_iso(),
    }
    bin_path, err = resolve_bin(name, cfg)
    if not bin_path:
        entry["error"] = err
        return entry
    entry["installed"] = True
    entry["bin"] = bin_path

    probe_cfg = cfg.get("probe") if isinstance(cfg.get("probe"), dict) else {}
    version_args = probe_cfg.get("version_args") or ["--version"]
    code, out, err_out = _run_text([bin_path, *[str(a) for a in version_args]], timeout=15)
    if code is not None:
        entry["version"] = _first_line(out or err_out) or None
    else:
        entry["version_error"] = _first_line(err_out) or "version probe failed"

    models, models_error = _probe_models(cfg, bin_path, probe_cfg)
    entry["models"] = models
    entry["model_names"] = {m["id"]: m["name"] for m in models if m.get("name")}
    entry["models_error"] = models_error

    login_hint = str(cfg.get("login_hint") or "")
    auth = _probe_auth(cfg, bin_path, probe_cfg, login_hint)
    entry["auth"] = auth
    if auth.get("ok") is True:
        entry["health"] = "ready"
    elif auth.get("ok") is False:
        entry["health"] = "needs_login"
    else:
        entry["health"] = "unknown"

    defaults = probe_cfg.get("_defaults") or {}
    # role_models 的展示值：能匹配就写解析后的 ID，否则保留原配置
    resolved_roles: dict[str, Any] = {}
    for role, requested in (cfg.get("role_models") or {}).items():
        if models and isinstance(requested, str):
            found = sl.match_model(requested, models)
            resolved_roles[role] = found["resolved"] if found else requested
        else:
            resolved_roles[role] = requested
    entry["role_models"] = resolved_roles
    entry["default_model"] = sl.resolve_default_model(
        defaults.get("model_preference"), defaults.get("model_fallback_keywords"), models
    ) if models else None
    return entry


def probe_all(
    backends: dict[str, dict[str, Any]],
    top_cfg: dict[str, Any],
    previous_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    previous_backends = (previous_state or {}).get("backends") or {}
    never = list(top_cfg.get("never_delegate") or [])
    defaults = dict(top_cfg.get("defaults") or {})
    prev_defaults = dict((previous_state or {}).get("defaults") or {})
    merged_defaults = {**prev_defaults, **defaults}
    routing = dict(top_cfg.get("routing") or {})

    state: dict[str, Any] = {
        "schema_version": sl.SCHEMA_VERSION,
        "host": sl.host_name(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "probed_at": sl.now_iso(),
        "state_dir": str(sl.state_dir()),
        "defaults": merged_defaults,
        "routing": routing,
        "never_delegate": never,
        "backends": {},
        "updated_at": sl.now_iso(),
    }
    for name, cfg in backends.items():
        if not isinstance(cfg, dict):
            continue
        if _is_forbidden_backend(name, cfg, never):
            continue
        cfg_with_defaults = dict(cfg)
        cfg_with_defaults.setdefault("probe", {})
        if isinstance(cfg_with_defaults["probe"], dict):
            cfg_with_defaults["probe"] = {**cfg_with_defaults["probe"], "_defaults": merged_defaults}
        state["backends"][name] = probe_backend(name, cfg_with_defaults, previous_backends.get(name))

    # 记录显式禁止的后端，便于主 agent 查看（不参与路由）
    state["excluded_backends"] = sorted(
        {n for n, c in backends.items() if isinstance(c, dict) and _is_forbidden_backend(n, c, never)}
    )
    return state


# --------------------------------------------------------------------------- #
# 状态展示
# --------------------------------------------------------------------------- #

def format_status(state: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"host: {state.get('host')}  platform: {state.get('platform')}")
    lines.append(f"probed_at: {state.get('probed_at')}  state_dir: {state.get('state_dir')}")
    lines.append(f"routing: {json.dumps(state.get('routing') or {}, ensure_ascii=False)}")
    lines.append("backends:")
    for name, entry in (state.get("backends") or {}).items():
        health = entry.get("health") or "unknown"
        version = entry.get("version") or "-"
        default_model = (entry.get("default_model") or {}).get("resolved") or "-"
        models = len(entry.get("models") or [])
        lines.append(
            f"  {name:<10} [{health:<12}] {str(version):<20} models={models:<3} default={default_model}"
        )
        if entry.get("bin"):
            lines.append(f"             bin={entry['bin']}")
        if not entry.get("installed"):
            lines.append(f"             note={entry.get('error') or 'not installed'}")
        elif entry.get("auth") and entry["auth"].get("note"):
            lines.append(f"             auth={entry['auth']['note']}")
        if entry.get("models_error"):
            lines.append(f"             models_error={entry['models_error']}")
        stats = entry.get("stats") or {}
        if stats.get("total"):
            lines.append(
                f"             stats: success={stats.get('success', 0)}/{stats.get('total', 0)}"
            )
    excluded = state.get("excluded_backends") or []
    if excluded:
        lines.append(f"excluded (never delegate): {', '.join(excluded)}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe local external agent CLIs")
    parser.add_argument("--backends-file", help="backends.json 路径")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--no-save", action="store_true", help="不写入 state")
    args = parser.parse_args(argv)

    path = sl.backends_file_path(args.backends_file)
    raw = sl.load_json(path)
    if not isinstance(raw, dict) or not isinstance(raw.get("backends"), dict):
        print(f"error: backend 配置无效: {path}", file=sys.stderr)
        return 6
    state = probe_all(raw["backends"], raw, sl.load_host_state())
    if not args.no_save:
        try:
            sl.save_host_state(state)
        except OSError as exc:
            print(f"warning: 写入 state 失败: {exc}", file=sys.stderr)
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print(format_status(state))
    return 0


if __name__ == "__main__":
    sys.exit(main())
