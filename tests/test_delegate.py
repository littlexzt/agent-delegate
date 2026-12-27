"""delegate.py 的端到端测试：用 tests/fake_agent.py 当假后端，不依赖真实 agent CLI。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
SCRIPT = REPO_ROOT / "scripts" / "delegate.py"
FAKE = TESTS_DIR / "fake_agent.py"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import delegate as delegate_mod  # noqa: E402

FAKE_BACKEND = {
    "label": "Fake",
    "bin": ["definitely-not-a-real-agent-cli-xyz"],
    "base_args": ["--headless"],
    "options": {
        "max_turns": "--max-turns",
        "model": "--model",
        "fallback_model": "--fallback-model",
        "add_dir": "--add-dir",
        "json_schema": "--schema",
    },
    "output_mode": "event_stream",
    "result": {
        "type_field": "type",
        "type_value": "result",
        "subtype_field": "subtype",
        "success_subtype": "success",
        "is_error_field": "is_error",
    },
    "auth_pattern": "401\\s+Authentication\\s+required|Please use /login",
    "login_hint": "run fake/login first",
}


def setUpModule() -> None:
    os.chmod(FAKE, 0o755)


class DelegateTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.backends_file = self.tmp / "backends.json"
        self.backends_file.write_text(json.dumps({"backends": {"fake": FAKE_BACKEND}}), encoding="utf-8")
        self.work_dir = self.tmp / "work"
        self.work_dir.mkdir()
        self.run_dir = self.tmp / "run"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_delegate(
        self,
        prompt: str,
        *extra_args: str,
        env: dict[str, str] | None = None,
        pass_bin: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            sys.executable,
            str(SCRIPT),
            "--backend",
            "fake",
            "--backends-file",
            str(self.backends_file),
            "--cwd",
            str(self.work_dir),
            "--prompt",
            prompt,
            "--out-dir",
            str(self.run_dir),
        ]
        if pass_bin:
            cmd += ["--bin", str(FAKE)]
        cmd += list(extra_args)
        full_env = dict(os.environ)
        full_env.pop("AGENT_DELEGATE_BACKEND", None)
        full_env.pop("AGENT_DELEGATE_DEPTH", None)
        full_env.pop("AGENT_DELEGATE_ALLOW_NESTED", None)
        full_env["AGENT_DELEGATE_STATE_DIR"] = str(self.tmp / "state")
        if env:
            full_env.update(env)
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=full_env)

    def summary(self) -> dict:
        return json.loads((self.run_dir / "summary.json").read_text(encoding="utf-8"))

    # ------------------------------------------------------------------ #

    def test_success_json_array(self) -> None:
        proc = self.run_delegate("MODE:success")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--- result ---", proc.stdout)
        self.assertIn("DONE len=", proc.stdout)
        self.assertIn("[fake] status=success", proc.stdout)
        summary = self.summary()
        self.assertEqual(summary["backend"], "fake")
        self.assertEqual(summary["session_id"], "s-1")
        self.assertEqual(summary["num_turns"], 2)
        self.assertEqual(summary["warnings"], [])
        self.assertTrue((self.run_dir / "prompt.txt").is_file())
        self.assertTrue((self.run_dir / "stdout.json").is_file())

    def test_jsonl_and_structured_output(self) -> None:
        proc = self.run_delegate("MODE:jsonl")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.summary()["structured_output"], {"ok": True})
        self.assertIn('"ok": true', proc.stdout)

    def test_auth_expired_with_zero_exit_code(self) -> None:
        proc = self.run_delegate("MODE:auth")
        self.assertEqual(proc.returncode, 3)
        summary = self.summary()
        self.assertEqual(summary["status"], "auth_error")
        self.assertIn("run fake/login first", summary["exit_reason"])
        self.assertIsNone(summary["result"])

    def test_auth_error_event(self) -> None:
        proc = self.run_delegate("MODE:auth_error")
        self.assertEqual(proc.returncode, 3)

    def test_task_error(self) -> None:
        proc = self.run_delegate("MODE:task_error")
        self.assertEqual(proc.returncode, 4)
        summary = self.summary()
        self.assertEqual(summary["status"], "task_error")
        self.assertIn("error_max_turns", summary["exit_reason"])
        self.assertIn("hit max turns", proc.stdout)

    def test_empty_output_is_malformed(self) -> None:
        proc = self.run_delegate("MODE:empty")
        self.assertEqual(proc.returncode, 5)
        self.assertEqual(self.summary()["status"], "malformed_output")

    def test_garbage_output_is_malformed(self) -> None:
        proc = self.run_delegate("MODE:garbage")
        self.assertEqual(proc.returncode, 5)

    def test_nonzero_exit_without_result_is_task_error(self) -> None:
        proc = self.run_delegate("MODE:crash")
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(self.summary()["status"], "process_error")

    def test_permission_denials_warn_but_succeed(self) -> None:
        proc = self.run_delegate("MODE:denied")
        self.assertEqual(proc.returncode, 0)
        summary = self.summary()
        self.assertEqual(len(summary["permission_denials"]), 1)
        self.assertTrue(any("权限拒绝" in w for w in summary["warnings"]))

    def test_timeout_kills_process_group(self) -> None:
        pid_file = self.tmp / "pids.txt"
        start = time.monotonic()
        proc = self.run_delegate(
            "MODE:sleep", "--timeout", "1", env={"FAKE_PID_FILE": str(pid_file)}
        )
        elapsed = time.monotonic() - start
        self.assertEqual(proc.returncode, 2)
        self.assertLess(elapsed, 15)
        self.assertEqual(self.summary()["status"], "timeout")
        pids = [int(x) for x in pid_file.read_text(encoding="utf-8").split()]
        deadline = time.monotonic() + 5
        for pid in pids:
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                self.fail(f"进程 {pid} 在超时后仍存活")

    def test_option_mapping_and_extra_args(self) -> None:
        proc = self.run_delegate(
            "MODE:echo_args",
            "--max-turns",
            "7",
            "--model",
            "test-model",
            "--add-dir",
            "/tmp",
            "--add-dir",
            "/var",
            "--json-schema",
            '{"type":"object"}',
            "--extra-arg=--raw",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result_line = self.summary()["result"]
        self.assertEqual(
            result_line,
            '--headless --max-turns 7 --model test-model --add-dir /tmp --add-dir /var --schema {"type":"object"} --raw',
        )

    def test_unsupported_option_is_ignored_with_warning(self) -> None:
        proc = self.run_delegate("MODE:echo_args", "--effort", "high")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        summary = self.summary()
        self.assertNotIn("--effort", summary["result"])
        self.assertTrue(any("effort" in w for w in summary["warnings"]))

    def test_unknown_backend_is_env_error(self) -> None:
        cmd = [
            sys.executable,
            str(SCRIPT),
            "--backend",
            "nope",
            "--backends-file",
            str(self.backends_file),
            "--prompt",
            "MODE:success",
        ]
        env = dict(os.environ)
        env["AGENT_DELEGATE_STATE_DIR"] = str(self.tmp / "state")
        env.pop("AGENT_DELEGATE_DEPTH", None)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(proc.returncode, 6)
        self.assertIn("未知 backend", proc.stderr)

    def test_missing_binary_is_env_error(self) -> None:
        proc = self.run_delegate("MODE:success", pass_bin=False)
        self.assertEqual(proc.returncode, 6)
        self.assertIn("找不到", proc.stderr)

    def test_missing_cwd_is_env_error(self) -> None:
        proc = self.run_delegate("MODE:success", "--cwd", str(self.tmp / "does-not-exist"))
        self.assertEqual(proc.returncode, 6)

    def test_json_schema_from_file(self) -> None:
        schema_file = self.tmp / "schema.json"
        schema_file.write_text('{"type":"object","required":["x"]}', encoding="utf-8")
        proc = self.run_delegate("MODE:echo_args", "--json-schema", str(schema_file))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('--schema {"type":"object","required":["x"]}', self.summary()["result"])

    # ------------------------------------------------------------------ #
    # 新增：环境自适应 / 自动路由 / 防递归 / 多输出格式
    # ------------------------------------------------------------------ #

    def _backend_cfg(self, **overrides: object) -> dict:
        cfg = {
            "label": "Fake",
            "bin": ["definitely-not-a-real-agent-cli-xyz"],
            "base_args": ["--headless"],
            "options": {
                "max_turns": "--max-turns",
                "model": "--model",
                "add_dir": "--add-dir",
                "json_schema": "--schema",
            },
            "output_mode": "event_stream",
            "result": FAKE_BACKEND["result"],
            "auth_pattern": "401\\s+Authentication\\s+required|Please use /login",
            "login_hint": "run fake/login first",
        }
        cfg.update(overrides)
        return cfg

    def _write_config(self, name: str, backends: dict, **top: object) -> Path:
        path = self.tmp / name
        data = {
            "backends": backends,
            "defaults": {"model_preference": ["deepseek-flash-4.1"], "model_fallback_keywords": ["deepseek", "flash"]},
            "routing": top.pop("routing", {"default": list(backends)}),
            "never_delegate": ["claude"],
        }
        data.update(top)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def _write_state(self, backends: dict, probed_at: str | None = None) -> None:
        import socket
        state_dir = self.tmp / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        host = socket.gethostname()
        from datetime import datetime, timezone
        stamp = probed_at or datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        state = {
            "schema_version": 1,
            "host": host,
            "probed_at": stamp,
            "state_dir": str(state_dir),
            "backends": backends,
        }
        (state_dir / f"host-{host}.json").write_text(json.dumps(state), encoding="utf-8")

    def _run_custom(
        self,
        prompt: str,
        config: Path,
        *extra_args: str,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            sys.executable,
            str(SCRIPT),
            "--backends-file",
            str(config),
            "--cwd",
            str(self.work_dir),
            "--out-dir",
            str(self.run_dir),
        ]
        if prompt is not None:
            cmd += ["--prompt", prompt]
        cmd += list(extra_args)
        full_env = dict(os.environ)
        full_env["AGENT_DELEGATE_STATE_DIR"] = str(self.tmp / "state")
        for key in ("AGENT_DELEGATE_BACKEND", "AGENT_DELEGATE_DEPTH", "AGENT_DELEGATE_ALLOW_NESTED"):
            full_env.pop(key, None)
        if env:
            full_env.update(env)
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=full_env)

    def test_auto_selects_ready_backend_and_resolves_model(self) -> None:
        config = self._write_config("multi.json", {
            "first": self._backend_cfg(bin=["fake-agent-cli-xyz"]),
            "second": self._backend_cfg(bin=["fake-agent-cli-xyz"]),
        }, routing={"default": ["first", "second"]})
        bindir = self.tmp / "bin-select"
        bindir.mkdir()
        wrapper = bindir / "fake-agent-cli-xyz"
        wrapper.write_text(
            f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n", encoding="utf-8"
        )
        os.chmod(wrapper, 0o755)
        self._write_state({
            "first": {"installed": True, "health": "needs_login", "models": [], "auth": {"ok": False}},
            "second": {
                "installed": True,
                "health": "ready",
                "models": [{"id": "deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash"}],
                "model_names": {"deepseek-v4.1-flash": "DeepSeek V4.1 Flash"},
                "role_models": {},
                "auth": {"ok": True},
                "stats": {"success": 0, "total": 0},
            },
        })
        env = {"PATH": f"{bindir}:{os.environ.get('PATH', '')}"}
        proc = self._run_custom("MODE:success", config, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        summary = self.summary()
        self.assertEqual(summary["backend"], "second")
        self.assertEqual(summary["model"], "deepseek-v4.1-flash")
        self.assertEqual(summary["model_source"], "state_default")
        self.assertEqual(len(summary["attempts"]), 1)
        self.assertEqual(summary["attempts"][0]["backend"], "second")
        state_after = json.loads(next((self.tmp / "state").glob("host-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(state_after["backends"]["second"]["stats"], {"success": 1, "total": 1})
        history = [json.loads(line) for line in (self.tmp / "state" / "history.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(history[-1]["backend"], "second")
        self.assertEqual(history[-1]["model"], "deepseek-v4.1-flash")

    def test_auto_failover_on_auth_error(self) -> None:
        bad = self.tmp / "bad_agent.py"
        bad.write_text(
            "#!/usr/bin/env python3\nimport sys\nsys.stdin.read()\n"
            "print('401 Authentication required. Please use /login', file=sys.stderr)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        os.chmod(bad, 0o755)
        config = self._write_config("failover.json", {
            "bad": self._backend_cfg(bin=["no-such-bad"]),
            "good": self._backend_cfg(bin=["no-such-good"]),
        }, routing={"default": ["bad", "good"]})
        self._write_state({
            "bad": {"installed": True, "health": "ready", "models": [], "auth": {"ok": True}, "stats": {"success": 0, "total": 0}},
            "good": {"installed": True, "health": "ready", "models": [], "auth": {"ok": True}, "stats": {"success": 0, "total": 0}},
        })
        env: dict[str, str] = {}
        # 第一个 backend 用 bad 脚本；第二个用 fake_agent。--bin 在 auto 多候选时不生效，
        # 因此把路径写进 PATH 让 bin 候选名命中。
        bindir = self.tmp / "bin"
        bindir.mkdir()
        (bindir / "no-such-bad").write_text(f"#!/bin/sh\nexec {sys.executable} {bad}\n", encoding="utf-8")
        (bindir / "no-such-good").write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE}\n", encoding="utf-8")
        os.chmod(bindir / "no-such-bad", 0o755)
        os.chmod(bindir / "no-such-good", 0o755)
        env["PATH"] = f"{bindir}:{os.environ.get('PATH', '')}"
        proc = self._run_custom("MODE:success", config, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        summary = self.summary()
        self.assertEqual(summary["backend"], "good")
        self.assertEqual([a["backend"] for a in summary["attempts"]], ["bad", "good"])
        self.assertEqual(summary["attempts"][0]["exit_code"], 3)
        self.assertEqual(summary["attempts"][1]["exit_code"], 0)
        self.assertTrue(any("自动尝试下一个候选" in w for w in summary["warnings"]))
        state_after = json.loads(next((self.tmp / "state").glob("host-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(state_after["backends"]["bad"]["health"], "needs_login")
        self.assertEqual(state_after["backends"]["good"]["stats"], {"success": 1, "total": 1})

    def test_explicit_backend_does_not_failover(self) -> None:
        self._write_config("explicit.json", {"fake": FAKE_BACKEND})
        proc = self.run_delegate("MODE:auth")
        self.assertEqual(proc.returncode, 3)
        # 显式指定 backend 时只跑一次
        self.assertEqual([a["backend"] for a in self.summary()["attempts"]], ["fake"])

    def test_claude_is_forbidden(self) -> None:
        proc = self.run_delegate("MODE:success", "--backend", "claude")
        self.assertEqual(proc.returncode, 6)
        self.assertIn("禁止委派", proc.stderr)

        config = self._write_config("with_claude.json", {
            "claude": self._backend_cfg(),
            "fake": self._backend_cfg(),
        }, routing={"default": ["claude", "fake"]})
        proc = self._run_custom("MODE:success", config, "--bin", str(FAKE))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.summary()["backend"], "fake")

    def test_nested_delegation_is_blocked(self) -> None:
        proc = self.run_delegate("MODE:success", env={"AGENT_DELEGATE_DEPTH": "1"})
        self.assertEqual(proc.returncode, 6)
        self.assertIn("嵌套委派", proc.stderr)

    def test_depth_env_propagates_and_guard_prompt_injected(self) -> None:
        proc = self.run_delegate("MODE:echo_env")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.summary()["result"], "DEPTH=1")
        prompt_text = (self.run_dir / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("禁止再委派", prompt_text)
        self.assertIn("agent-delegate", prompt_text)

    def test_no_guard_keeps_raw_prompt(self) -> None:
        proc = self.run_delegate("MODE:success", "--no-guard")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.run_dir / "prompt.txt").read_text(encoding="utf-8"), "MODE:success")

    def test_acceptance_inline_injected_before_task(self) -> None:
        gate = "运行 `.venv/bin/python -m pytest -q` 且退出码为 0。\n不执行 git commit。"
        proc = self.run_delegate("MODE:success", "--acceptance", gate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        prompt_text = (self.run_dir / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("禁止再委派", prompt_text)
        self.assertIn("自验门槛", prompt_text)
        self.assertIn(gate, prompt_text)
        self.assertEqual(prompt_text.count("MODE:success"), 1)
        # 顺序：防递归边界 -> 自验门槛 -> 原始任务
        self.assertLess(prompt_text.index("禁止再委派"), prompt_text.index("自验门槛"))
        self.assertLess(prompt_text.index("自验门槛"), prompt_text.index("MODE:success"))
        self.assertTrue(self.summary()["acceptance_provided"])

    def test_acceptance_file_and_no_guard(self) -> None:
        gate_file = self.tmp / "acceptance.md"
        gate_file.write_text("门槛：输出 HELLO 且包含 ACCEPTANCE_OK", encoding="utf-8")
        proc = self.run_delegate(
            "MODE:success", "--acceptance-file", str(gate_file), "--no-guard"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        prompt_text = (self.run_dir / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("ACCEPTANCE_OK", prompt_text)
        self.assertIn("MODE:success", prompt_text)
        self.assertNotIn("禁止再委派", prompt_text)
        self.assertLess(prompt_text.index("ACCEPTANCE_OK"), prompt_text.index("MODE:success"))

    def test_acceptance_and_file_conflict(self) -> None:
        gate_file = self.tmp / "acceptance.md"
        gate_file.write_text("门槛 A", encoding="utf-8")
        proc = self.run_delegate(
            "MODE:success", "--acceptance", "门槛 B", "--acceptance-file", str(gate_file)
        )
        self.assertEqual(proc.returncode, 6)
        self.assertIn("只能二选一", proc.stderr)

    def test_missing_acceptance_file(self) -> None:
        proc = self.run_delegate("MODE:success", "--acceptance-file", str(self.tmp / "nope.md"))
        self.assertEqual(proc.returncode, 6)
        self.assertIn("acceptance 文件不存在", proc.stderr)

    def test_doubao_result_content_extraction(self) -> None:
        cfg = self._backend_cfg(
            output_mode="event_stream",
            result={
                "type_field": "type",
                "type_value": "result",
                "subtype_field": "subtype",
                "success_subtype": "success",
                "is_error_field": "is_error",
                "text_path": "result.content",
                "session_id_field": "session_id",
            },
        )
        config = self._write_config("doubao.json", {"db": cfg})
        proc = self._run_custom("MODE:doubao", config, "--backend", "db", "--bin", str(FAKE))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        summary = self.summary()
        self.assertEqual(summary["result"], "DOUBAO OK")
        self.assertEqual(summary["session_id"], "s-doubao")
        self.assertEqual(summary["backend"], "db")

    def test_codex_json_output_mode(self) -> None:
        cfg = self._backend_cfg(output_mode="codex_json")
        config = self._write_config("codex.json", {"cx": cfg})
        proc = self._run_custom("MODE:codex", config, "--backend", "cx", "--bin", str(FAKE))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        summary = self.summary()
        self.assertEqual(summary["result"], "CODEX OK")
        self.assertEqual(summary["session_id"], "t-codex")
        self.assertEqual(summary["usage"], {"input_tokens": 3, "output_tokens": 4})

        proc_fail = self._run_custom("MODE:codex_fail", config, "--backend", "cx", "--bin", str(FAKE))
        self.assertEqual(proc_fail.returncode, 4)
        self.assertEqual(self.summary()["status"], "task_error")
        self.assertIn("quota exceeded", self.summary()["result"] or "")

    def test_status_shows_host_state(self) -> None:
        config = self._write_config("status.json", {"fake": FAKE_BACKEND})
        self._write_state({
            "fake": {"installed": True, "health": "ready", "version": "1.0", "models": [], "auth": {"ok": True}},
        })
        proc = self._run_custom(None, config, "--status", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        state = json.loads(proc.stdout)
        self.assertEqual(state["backends"]["fake"]["health"], "ready")

        proc_human = self._run_custom(None, config, "--status")
        self.assertEqual(proc_human.returncode, 0, proc_human.stderr)
        self.assertIn("fake", proc_human.stdout)
        self.assertIn("[ready", proc_human.stdout)


class SkillVisibilityTestCase(unittest.TestCase):
    def test_missing_link_warns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            proj = tmp_path / "proj"
            home.mkdir()
            proj.mkdir()
            warnings = delegate_mod._skill_visibility_warnings(home=home, start_dir=proj)
            self.assertTrue(any("未发现" in w for w in warnings))

    def test_name_only_and_off_overrides_warn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            proj = tmp_path / "proj"
            (home / ".claude" / "skills").mkdir(parents=True)
            (home / ".claude" / "skills" / "agent-delegate").symlink_to(REPO_ROOT)
            (proj / ".claude").mkdir(parents=True)
            settings = proj / ".claude" / "settings.local.json"
            settings.write_text(
                json.dumps({"skillOverrides": {"agent-delegate": "name-only"}}), encoding="utf-8"
            )
            warnings = delegate_mod._skill_visibility_warnings(home=home, start_dir=proj)
            self.assertEqual(len(warnings), 1)
            self.assertIn("name-only", warnings[0])
            self.assertIn(str(settings), warnings[0])

            # 嵌套子目录也应向上查到项目级 .claude/settings.local.json
            sub = proj / "sub" / "dir"
            sub.mkdir(parents=True)
            warnings_sub = delegate_mod._skill_visibility_warnings(home=home, start_dir=sub)
            self.assertTrue(any("name-only" in w for w in warnings_sub))

            settings.write_text(json.dumps({"skillOverrides": {"agent-delegate": "off"}}), encoding="utf-8")
            warnings_off = delegate_mod._skill_visibility_warnings(home=home, start_dir=proj)
            self.assertTrue(any("'off'" in w for w in warnings_off))

            settings.write_text("{}", encoding="utf-8")
            self.assertEqual(delegate_mod._skill_visibility_warnings(home=home, start_dir=proj), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

