#!/usr/bin/env python3
"""本机状态、历史记录与模型选择工具（stdlib only）。

设计目标：
- 每台机器一份 host-<hostname>.json，记录探测到的 agent CLI、版本、登录状态、模型列表、
  统计信息；不同环境无需改代码，自动适配。
- 唯一事实来源仍是仓库根 backends.json（后端定义、routing、defaults）；state 只存本机探测结果。
- 状态目录默认 <repo>/state，可用环境变量 AGENT_DELEGATE_STATE_DIR 覆盖。
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BACKENDS_FILE = REPO_ROOT / "backends.json"
SCHEMA_VERSION = 1
_SPLIT_RE = re.compile(r"[^a-zA-Z0-9]+")


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def host_name() -> str:
    return socket.gethostname() or "unknown"


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip())
    return cleaned or "unknown"


def state_dir() -> Path:
    raw = os.environ.get("AGENT_DELEGATE_STATE_DIR")
    if raw:
        return Path(raw).expanduser()
    return REPO_ROOT / "state"


def host_state_path(host: str | None = None) -> Path:
    return state_dir() / f"host-{_safe_name(host or host_name())}.json"


def history_path() -> Path:
    return state_dir() / "history.jsonl"


def backends_file_path(override: str | None = None) -> Path:
    raw = override or os.environ.get("AGENT_DELEGATE_BACKENDS") or str(DEFAULT_BACKENDS_FILE)
    return Path(raw).expanduser()


def load_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_host_state(host: str | None = None) -> dict[str, Any] | None:
    data = load_json(host_state_path(host))
    return data if isinstance(data, dict) else None


def save_host_state(state: dict[str, Any]) -> None:
    host = state.get("host") or host_name()
    state["updated_at"] = now_iso()
    atomic_write_json(host_state_path(host), state)


def append_history(entry: dict[str, Any]) -> None:
    path = history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def state_is_fresh(state: dict[str, Any] | None, ttl_days: float | int | None) -> bool:
    if not isinstance(state, dict):
        return False
    if not ttl_days or ttl_days <= 0:
        return True
    probed_at = state.get("probed_at")
    if not isinstance(probed_at, str):
        return False
    try:
        stamp = datetime.fromisoformat(probed_at)
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - stamp <= timedelta(days=float(ttl_days))


# --------------------------------------------------------------------------- #
# 模型匹配
# --------------------------------------------------------------------------- #

def model_tokens(text: str) -> list[str]:
    return [tok for tok in _SPLIT_RE.split((text or "").lower()) if tok]


def normalize_candidates(models: list[Any]) -> list[dict[str, str]]:
    """把 backend 探测到的模型列表统一成 [{id, name}]。"""
    out: list[dict[str, str]] = []
    if not isinstance(models, list):
        return out
    for item in models:
        if isinstance(item, str):
            if item.strip():
                out.append({"id": item.strip(), "name": ""})
        elif isinstance(item, dict):
            mid = str(item.get("id") or item.get("model") or item.get("value") or "").strip()
            name = str(item.get("name") or item.get("label") or "").strip()
            if mid:
                out.append({"id": mid, "name": name})
    return out


def _token_in(token: str, other: str) -> bool:
    if token == other:
        return True
    # 允许 "4" 匹配 "v4"/"k3-2" 之类的版本 token，也允许词缀包含。
    if len(token) >= 2 and (token in other or (len(other) >= 2 and other in token)):
        return True
    if len(token) == 1 and token.isdigit():
        return token in other
    return False


def _match_score(requested: str, candidate: dict[str, str]) -> tuple[int, int, int] | None:
    """返回排序分数（越小越好）；无法匹配返回 None。

    打分优先级：精确 id/name > 全部 token 命中 > 非 paid > 额外 token 少 > id 短。
    """
    req_raw = (requested or "").strip().lower()
    if not req_raw:
        return None
    mid = candidate["id"].strip()
    name = candidate.get("name", "").strip()
    if req_raw == mid.lower():
        return (0, 0, len(mid))
    if name and req_raw == name.lower():
        return (0, 1, len(mid))

    req_tokens = model_tokens(req_raw)
    if not req_tokens:
        return None
    id_tokens = model_tokens(mid)
    name_tokens = model_tokens(name)
    cand_tokens = id_tokens + [t for t in name_tokens if t not in id_tokens]
    if not cand_tokens:
        return None
    if not all(any(_token_in(rt, ct) for ct in cand_tokens) for rt in req_tokens):
        return None

    compact_req = "".join(req_tokens)
    compact_id = "".join(id_tokens)
    compact_name = "".join(name_tokens)
    if compact_req == compact_id:
        return (1, 0, len(mid))
    if compact_name and compact_req == compact_name:
        return (1, 1, len(mid))

    paid_penalty = 1 if ("paid" in id_tokens or "paid" in name.lower()) and "paid" not in req_tokens else 0
    extra = max(0, len(cand_tokens) - len(req_tokens))
    tier = 2 + paid_penalty
    return (tier, extra, len(mid))


def match_model(requested: str, models: list[Any]) -> dict[str, Any] | None:
    """在模型列表中按 id/名称模糊匹配；找不到返回 None。"""
    candidates = normalize_candidates(models)
    best: tuple[tuple[int, int, int], dict[str, str]] | None = None
    for cand in candidates:
        score = _match_score(requested, cand)
        if score is None:
            continue
        if best is None or score < best[0]:
            best = (score, cand)
    if best is None:
        return None
    score, cand = best
    match_kind = "exact" if score[0] == 0 else ("normalized" if score[0] == 1 else "fuzzy")
    return {
        "requested": requested,
        "resolved": cand["id"],
        "name": cand.get("name") or None,
        "match": match_kind,
        "score": list(score),
    }


def resolve_default_model(
    preferences: list[str] | None,
    fallback_keywords: list[str] | None,
    models: list[Any],
) -> dict[str, Any] | None:
    """按偏好列表依次匹配；都失败时按关键词兜底（如 deepseek + flash）。"""
    for requested in preferences or []:
        found = match_model(requested, models)
        if found:
            found["match"] = f"preference:{requested}"
            return found

    keywords = [k.lower() for k in (fallback_keywords or []) if k]
    if not keywords:
        return None
    candidates = normalize_candidates(models)
    scored: list[tuple[tuple[int, int, int], dict[str, str]]] = []
    for cand in candidates:
        tokens = model_tokens(cand["id"]) + model_tokens(cand.get("name", ""))
        if not all(any(k in tok or tok in k for tok in tokens) for k in keywords):
            continue
        paid = 1 if "paid" in tokens else 0
        scored.append(((paid, len(tokens), len(cand["id"])), cand))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0])
    cand = scored[0][1]
    return {
        "requested": " ".join(keywords),
        "resolved": cand["id"],
        "name": cand.get("name") or None,
        "match": f"fallback_keywords:{'+'.join(keywords)}",
        "score": list(scored[0][0]),
    }


def resolve_role_model(
    role: str,
    role_model_requests: dict[str, Any] | None,
    defaults: dict[str, Any] | None,
    models: list[Any],
) -> dict[str, Any] | None:
    """先看 role 指定的模型，再退回默认模型偏好。"""
    defaults = defaults or {}
    requested = (role_model_requests or {}).get(role)
    if isinstance(requested, dict):
        requested = requested.get("requested") or requested.get("resolved")
    if isinstance(requested, str) and requested.strip():
        found = match_model(requested.strip(), models)
        if found:
            found["match"] = f"role:{role}"
            return found
    found = resolve_default_model(
        defaults.get("model_preference"),
        defaults.get("model_fallback_keywords"),
        models,
    )
    if found:
        found["match"] = "state_default"
    return found


def resolve_backend_model(
    backend_name: str,
    role: str,
    backend_cfg: dict[str, Any] | None,
    backend_state: dict[str, Any] | None,
    defaults: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """结合配置与 state 决定该 backend 使用的默认模型。返回含 source 的 dict 或 None。"""
    if not backend_state:
        return None
    models = backend_state.get("models") or []
    if not models:
        return None
    cfg = backend_cfg or {}
    resolved = resolve_role_model(role, cfg.get("role_models"), defaults, models)
    if not resolved:
        return None
    source = "role" if role and role != "default" and str(resolved.get("match", "")).startswith("role:") else "state_default"
    out = dict(resolved)
    out["source"] = source
    out["backend"] = backend_name
    return out


if __name__ == "__main__":  # 人工排查用
    state = load_host_state()
    if state is None:
        print(f"no state at {host_state_path()}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(state, ensure_ascii=False, indent=2))
