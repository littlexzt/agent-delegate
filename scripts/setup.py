#!/usr/bin/env python3
"""在一台新机器上复建 agent-delegate skill 的安装与工作区配套设置（幂等）。

做三件事：
1. 把本仓库软链到 <home>/.claude/skills/agent-delegate（只给 Claude 用）；
2. 为工作区写入配套的 CLAUDE.md（主 agent 协作规则模板，内容相同则跳过）；
3. 确保工作区 .claude/settings.local.json 存在，且不含会隐藏/禁用本 skill 的
   skillOverrides.agent-delegate = "name-only" / "off"；文件不存在时写 `{}`，
   已存在时只移除该覆盖，保留其他配置。

最后复用 delegate.py 的可见性检查确认没有遗留警告。默认工作区是 skill 仓库的上级目录
（仓库在 ~/my_workspace/agent-delegate 时即 ~/my_workspace）。

用法：
  python3 scripts/setup.py                 # 执行安装/修复
  python3 scripts/setup.py --check         # 只检查，不修改；需要变更时退出 1
  python3 scripts/setup.py --workspace /path/to/proj [--home ~] [--skill-link PATH] [--force]

退出码：0 已就绪 / 1 有错误、检查模式下需要变更，或仍有 skill 可见性警告。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL_ROOT / "scripts"))
import delegate as delegate_mod  # noqa: E402

CLAUDE_TEMPLATE = SKILL_ROOT / "setup" / "CLAUDE.md"
HIDDEN_VALUES = ("name-only", "off")


def _backup(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d%H%M%S")
    candidate = path.with_name(f"{path.name}.bak-{stamp}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak-{stamp}-{counter}")
        counter += 1
    path.rename(candidate)
    return candidate


def _ensure_symlink(link: Path, target: Path, force: bool, check: bool) -> tuple[bool, list[str]]:
    """返回 (是否需要/已执行变更, 消息列表)。"""
    messages: list[str] = []
    if link.is_symlink():
        if link.resolve() == target:
            messages.append(f"[ok] 软链已就绪: {link} -> {target}")
            return False, messages
        if check:
            messages.append(f"[todo] 软链指向 {link.resolve()}，应改为 {target}")
            return True, messages
        link.unlink()
        link.symlink_to(target)
        messages.append(f"[update] 已更新软链: {link} -> {target}")
        return True, messages
    if link.exists():
        if not force:
            messages.append(
                f"[error] {link} 已存在且不是软链；确认无冲突后加 --force（会备份原目录/文件）"
            )
            print("\n".join(messages))
            raise SystemExit(1)
        if check:
            messages.append(f"[todo] {link} 不是软链，--force 时会备份并替换为软链")
            return True, messages
        backup = _backup(link)
        messages.append(f"[update] 已把非软链的 {link} 备份为 {backup}")
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
        messages.append(f"[update] 已创建软链: {link} -> {target}")
        return True, messages
    if check:
        messages.append(f"[todo] 缺少软链: {link} -> {target}")
        return True, messages
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    messages.append(f"[create] 已创建软链: {link} -> {target}")
    return True, messages


def _ensure_workspace_claude_md(
    workspace: Path, force: bool, check: bool
) -> tuple[bool, bool, list[str]]:
    """返回 (是否变更, 是否保留冲突文件, 消息列表)。"""
    messages: list[str] = []
    dest = workspace / "CLAUDE.md"
    template = CLAUDE_TEMPLATE.read_text(encoding="utf-8")
    if dest.is_file():
        current = dest.read_text(encoding="utf-8")
        if current == template:
            messages.append(f"[ok] 工作区 CLAUDE.md 已与模板一致: {dest}")
            return False, False, messages
        if force:
            if check:
                messages.append(f"[todo] 工作区 CLAUDE.md 与模板不同，--force 时会备份并覆盖: {dest}")
                return True, False, messages
            backup = _backup(dest)
            dest.write_text(template, encoding="utf-8")
            messages.append(f"[update] 已覆盖工作区 CLAUDE.md（原文件备份为 {backup}）: {dest}")
            return True, False, messages
        messages.append(
            f"[keep] 工作区已有不同的 CLAUDE.md，未覆盖: {dest}；"
            "如需使用模板内容请加 --force（会先备份）"
        )
        return False, True, messages
    if check:
        messages.append(f"[todo] 缺少工作区 CLAUDE.md: {dest}")
        return True, False, messages
    workspace.mkdir(parents=True, exist_ok=True)
    dest.write_text(template, encoding="utf-8")
    messages.append(f"[create] 已写入工作区 CLAUDE.md: {dest}")
    return True, False, messages


def _ensure_workspace_settings(workspace: Path, check: bool) -> tuple[bool, list[str]]:
    messages: list[str] = []
    path = workspace / ".claude" / "settings.local.json"
    if not path.is_file():
        if check:
            messages.append(f"[todo] 缺少 {path}（应写入 {{}} 或保留原有配置且不覆盖本 skill）")
            return True, messages
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
        messages.append(f"[create] 已创建工作区设置: {path}（内容为 {{}}）")
        return True, messages
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        messages.append(f"[error] 无法解析 {path}: {exc}；请手动修复为合法 JSON（至少 {{}}）")
        print("\n".join(messages))
        raise SystemExit(1)
    if not isinstance(data, dict):
        messages.append(f"[error] {path} 顶层必须是 JSON 对象；请手动修复为 {{}} 或保留合法配置")
        print("\n".join(messages))
        raise SystemExit(1)
    overrides = data.get("skillOverrides")
    value = overrides.get("agent-delegate") if isinstance(overrides, dict) else None
    if isinstance(value, str) and value.lower() in HIDDEN_VALUES:
        if check:
            messages.append(
                f"[todo] {path} 中 skillOverrides.agent-delegate={value!r} 会隐藏 skill 描述/禁用自动触发，需要移除"
            )
            return True, messages
        del overrides["agent-delegate"]
        if not overrides:
            del data["skillOverrides"]
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        messages.append(
            f"[update] 已从 {path} 移除 skillOverrides.agent-delegate={value!r}（保留其他配置）"
        )
        return True, messages
    messages.append(f"[ok] 工作区设置未覆盖本 skill: {path}")
    return False, messages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="复建 agent-delegate 的安装软链、工作区 CLAUDE.md 与 settings.local.json"
    )
    parser.add_argument(
        "--workspace",
        default=str(SKILL_ROOT.parent),
        help="工作区根目录（默认 skill 仓库的上级目录）",
    )
    parser.add_argument("--home", default=str(Path.home()), help="用户 home 目录（默认 ~）")
    parser.add_argument(
        "--skill-link",
        help="Claude skill 软链路径（默认 <home>/.claude/skills/agent-delegate）",
    )
    parser.add_argument("--force", action="store_true", help="覆盖差异文件/非软链路径前先备份")
    parser.add_argument("--check", action="store_true", help="只检查不修改")
    args = parser.parse_args(argv)

    home = Path(args.home).expanduser().resolve()
    workspace = Path(args.workspace).expanduser().resolve()
    # 不要对软链路径本身做 resolve()，否则会解引用到目标，导致后续 unlink 误删
    link = (
        Path(os.path.abspath(os.path.expanduser(args.skill_link)))
        if args.skill_link
        else home / ".claude" / "skills" / "agent-delegate"
    )
    target = SKILL_ROOT.resolve()

    changed = False
    kept_conflict = False
    all_messages: list[str] = []

    # 1) skill 软链
    changed_link, messages = _ensure_symlink(link, target, args.force, args.check)
    changed = changed or changed_link
    all_messages.extend(messages)

    # 2) 工作区 CLAUDE.md
    changed_md, kept_conflict, messages = _ensure_workspace_claude_md(
        workspace, args.force, args.check
    )
    changed = changed or changed_md
    all_messages.extend(messages)

    # 3) 工作区 .claude/settings.local.json
    changed_settings, messages = _ensure_workspace_settings(workspace, args.check)
    changed = changed or changed_settings
    all_messages.extend(messages)

    for line in all_messages:
        print(line)

    if args.check:
        if changed:
            print("检查结果：需要执行 setup（去掉 --check 运行本脚本）。")
            return 1
        print("检查结果：配套设置已就绪。")
        return 0

    warnings = delegate_mod._skill_visibility_warnings(home=home, start_dir=workspace)
    for warning in warnings:
        print(f"WARNING: {warning}")
    if warnings:
        print(
            "仍有可见性警告：请检查 ~/.claude/settings.json 或上级目录的 skillOverrides，"
            "移除 agent-delegate 的 name-only/off 覆盖。"
        )
        return 1
    if kept_conflict:
        print("提示：已保留现有 CLAUDE.md；本 skill 的脚本功能不受影响，但工作区可能不会主动调用 skill。")
    print("配套设置已就绪。")
    print(
        "下一步：python3 "
        f"{target / 'scripts' / 'delegate.py'} --probe  # 探测本机已登录的外部 agent CLI"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
