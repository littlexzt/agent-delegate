#!/usr/bin/env python3
"""测试用假 agent CLI：支持 probe 所需的 --version / --help / model list / auth / login 命令。"""

from __future__ import annotations

import json
import sys


def main() -> int:
    args = sys.argv[1:]
    if args == ["--version"]:
        print("FakeCLI 9.9.9")
        return 0
    if args == ["--help"]:
        print("Options:\n  --model <model> Currently supported: (calm-1, deepseek-v4.1-flash, other-paid)")
        return 0
    if args[:2] == ["model", "list"]:
        if "--json" not in args:
            print("usage: model list --json", file=sys.stderr)
            return 2
        # probe 时 stdout 可能混有日志行，验证解析器能跳过去
        print("[log] warming up")
        print(json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": {
                "type": "model_list",
                "models": [
                    {"id": "deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash"},
                    {"id": "deepseek-v4.1-flash-paid", "name": "DeepSeek V4.1 Flash Paid"},
                    {"id": "calm-1", "name": "Calm One"},
                ],
            },
        }, ensure_ascii=False))
        return 0
    if args[:2] == ["auth", "status"]:
        if "--fail" in args:
            print("401 Authentication required. Please use /login")
            print("登录已过期")
            return 0
        print("登录成功，账号已通过验证")
        return 0
    if args[:2] == ["login", "status"]:
        print("Not logged in")
        return 1
    print(f"unknown args: {args}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
