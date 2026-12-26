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
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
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


if __name__ == "__main__":
    unittest.main(verbosity=2)