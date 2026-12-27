#!/usr/bin/env python3
"""测试用假 agent CLI：按 stdin prompt 里的 MODE:<name> 模拟不同输出/退出行为。

它不关心 prompt 的内容，只用来验证 delegate.py 的命令构造、退出码分类、
事件解析和进程组清理，不依赖真实 agent CLI 与登录态。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time


def mode_of(prompt: str) -> str:
    for token in prompt.split():
        if token.startswith("MODE:"):
            return token.split(":", 1)[1]
    return "success"


def result_event(
    subtype: str = "success",
    is_error: bool = False,
    result: str = "",
    **extra: object,
) -> dict:
    event = {
        "type": "result",
        "subtype": subtype,
        "is_error": is_error,
        "result": result,
        "session_id": "s-1",
        "num_turns": 2,
        "duration_ms": 12,
        "permission_denials": [],
        "usage": {"tokens": 1},
    }
    event.update(extra)
    return event


def main() -> int:
    prompt = sys.stdin.read()
    mode = mode_of(prompt)

    if mode == "success":
        events = [
            {"type": "system", "subtype": "init"},
            {"type": "message", "role": "assistant"},
            result_event(result=f"DONE len={len(prompt)}"),
        ]
        print(json.dumps(events, ensure_ascii=False))
        return 0
    if mode == "jsonl":
        print(json.dumps({"type": "message", "role": "assistant"}, ensure_ascii=False))
        print(json.dumps(result_event(result="", structured_output={"ok": True}), ensure_ascii=False))
        return 0
    if mode == "denied":
        print(json.dumps([result_event(result="partial", permission_denials=[{"tool": "Bash"}])], ensure_ascii=False))
        return 0
    if mode == "auth":
        # 模拟 codebuddy 的真实坑：401 时进程仍退出 0、stdout 为空
        print("401 Authentication required. Please use /login", file=sys.stderr)
        return 0
    if mode == "auth_error":
        print("401 Authentication required", file=sys.stderr)
        print(json.dumps([result_event(subtype="error_during_execution", is_error=True, result="expired")], ensure_ascii=False))
        return 0
    if mode == "task_error":
        print(json.dumps([result_event(subtype="error_max_turns", is_error=True, result="hit max turns")], ensure_ascii=False))
        return 0
    if mode == "empty":
        return 0
    if mode == "garbage":
        print("not json at all")
        return 0
    if mode == "crash":
        print("boom", file=sys.stderr)
        return 1
    if mode == "sleep":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        pid_file = os.environ.get("FAKE_PID_FILE")
        if pid_file:
            with open(pid_file, "w", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()}\n{child.pid}\n")
        time.sleep(30)
        return 0
    if mode == "echo_args":
        print(json.dumps([result_event(result=" ".join(sys.argv[1:]))], ensure_ascii=False))
        return 0
    if mode == "doubao":
        event = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": "s-doubao",
            "result": {"type": "text", "content": "DOUBAO OK"},
            "tool_calls": [],
        }
        print(json.dumps(event, ensure_ascii=False))
        return 0
    if mode == "codex":
        events = [
            {"type": "thread.started", "thread_id": "t-codex"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "CODEX OK"}},
            {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 4}},
        ]
        for event in events:
            print(json.dumps(event, ensure_ascii=False))
        return 0
    if mode == "codex_fail":
        events = [
            {"type": "thread.started", "thread_id": "t-codex-fail"},
            {"type": "turn.failed", "error": {"message": "quota exceeded"}},
        ]
        for event in events:
            print(json.dumps(event, ensure_ascii=False))
        return 0
    if mode == "echo_env":
        print(json.dumps([result_event(result=f"DEPTH={os.environ.get('AGENT_DELEGATE_DEPTH')}")], ensure_ascii=False))
        return 0
    if mode == "auth_401":
        # 模拟认证失败但进程退出 0、无 result 事件
        print("401 Authentication required. Please use /login", file=sys.stderr)
        return 0

    print(f"unknown mode: {mode}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())