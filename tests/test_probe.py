"""probe.py 测试：用 tests/fake_probe_cli.py 模拟不同 CLI 的探测输出。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
PROBE = REPO_ROOT / "scripts" / "probe.py"
FAKE = TESTS_DIR / "fake_probe_cli.py"

RESULT_CFG = {
    "type_field": "type",
    "type_value": "result",
    "subtype_field": "subtype",
    "success_subtype": "success",
    "is_error_field": "is_error",
}


def setUpModule() -> None:
    os.chmod(FAKE, 0o755)


class ProbeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.state_dir = self.tmp / "state"
        self.config = {
            "defaults": {
                "model_preference": ["deepseek-flash-4.1"],
                "model_fallback_keywords": ["deepseek", "flash"],
                "state_ttl_days": 7,
            },
            "routing": {
                "default": ["healthy", "codexlike", "missing"],
                "research": ["healthy"],
            },
            "never_delegate": ["claude"],
            "backends": {
                "healthy": {
                    "label": "Healthy CLI",
                    "bin": ["no-such-healthy"],
                    "bin_env": "FAKE_HEALTHY_BIN",
                    "base_args": [],
                    "output_mode": "event_stream",
                    "result": RESULT_CFG,
                    "role_models": {"research": "calm-1"},
                    "auth_pattern": "401|未登录",
                    "login_hint": "run fake login",
                    "probe": {
                        "version_args": ["--version"],
                        "models": {
                            "mode": "command_json",
                            "args": ["model", "list", "--json"],
                            "json_path": "result.models",
                            "id_field": "id",
                            "name_field": "name",
                        },
                        "auth": {
                            "mode": "command",
                            "args": ["auth", "status"],
                            "ok_pattern": "登录成功|已登录",
                            "fail_pattern": "401|未登录|登录已过期",
                        },
                    },
                },
                "codexlike": {
                    "label": "CodexLike CLI",
                    "bin": ["no-such-codex"],
                    "bin_env": "FAKE_CODEX_BIN",
                    "base_args": [],
                    "output_mode": "event_stream",
                    "result": RESULT_CFG,
                    "auth_pattern": "Not logged in",
                    "login_hint": "run codex login",
                    "probe": {
                        "version_args": ["--version"],
                        "models": {
                            "mode": "help_regex",
                            "args": ["--help"],
                            "regex": "Currently supported:\\s*\\(([^)]+)\\)",
                            "separator": ",",
                        },
                        "auth": {
                            "mode": "command",
                            "args": ["login", "status"],
                            "ok_pattern": "Logged in",
                            "fail_pattern": "Not logged in",
                        },
                    },
                },
                "missing": {
                    "label": "Missing CLI",
                    "bin": ["definitely-not-installed-agent-zzz"],
                    "base_args": [],
                    "output_mode": "event_stream",
                    "result": RESULT_CFG,
                    "probe": {"version_args": ["--version"]},
                },
                "claude": {
                    "label": "Claude Code",
                    "bin": ["no-such-claude"],
                    "bin_env": "FAKE_HEALTHY_BIN",
                    "base_args": [],
                    "output_mode": "event_stream",
                    "result": RESULT_CFG,
                    "probe": {"version_args": ["--version"]},
                },
            },
        }
        self.config_path = self.tmp / "backends.json"
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_probe(self, *extra_args: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["AGENT_DELEGATE_STATE_DIR"] = str(self.state_dir)
        env["FAKE_HEALTHY_BIN"] = str(FAKE)
        env["FAKE_CODEX_BIN"] = str(FAKE)
        env.pop("AGENT_DELEGATE_DEPTH", None)
        return subprocess.run(
            [sys.executable, str(PROBE), "--backends-file", str(self.config_path), *extra_args],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

    def test_probe_all_backends(self) -> None:
        proc = self.run_probe("--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        state = json.loads(proc.stdout)
        self.assertEqual(state["host"], __import__("socket").gethostname())
        backends = state["backends"]
        self.assertNotIn("claude", backends)
        self.assertIn("claude", state["excluded_backends"])

        healthy = backends["healthy"]
        self.assertTrue(healthy["installed"])
        self.assertEqual(healthy["health"], "ready")
        self.assertEqual(healthy["version"], "FakeCLI 9.9.9")
        self.assertEqual(len(healthy["models"]), 3)
        self.assertEqual(healthy["default_model"]["resolved"], "deepseek-v4.1-flash")
        self.assertEqual(healthy["role_models"]["research"], "calm-1")

        codexlike = backends["codexlike"]
        self.assertEqual(codexlike["health"], "needs_login")
        self.assertEqual(codexlike["models"], [
            {"id": "calm-1", "name": ""},
            {"id": "deepseek-v4.1-flash", "name": ""},
            {"id": "other-paid", "name": ""},
        ])
        self.assertIn("codex login", codexlike["auth"]["note"])

        missing = backends["missing"]
        self.assertFalse(missing["installed"])
        self.assertEqual(missing["health"], "not_installed")

        # state 文件已落盘
        state_files = list(self.state_dir.glob("host-*.json"))
        self.assertEqual(len(state_files), 1)
        saved = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertEqual(saved["host"], state["host"])

    def test_probe_human_output(self) -> None:
        proc = self.run_probe()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("healthy", proc.stdout)
        self.assertIn("[ready", proc.stdout)
        self.assertIn("[needs_login", proc.stdout)
        self.assertIn("excluded (never delegate): claude", proc.stdout)

    def test_probe_preserves_stats(self) -> None:
        self.state_dir.mkdir(parents=True)
        host = __import__("socket").gethostname()
        old = {
            "host": host,
            "backends": {"healthy": {"stats": {"success": 3, "total": 5}, "last_run": {"status": "success"}}},
        }
        (self.state_dir / f"host-{host}.json").write_text(json.dumps(old), encoding="utf-8")
        proc = self.run_probe("--json", "--no-save")
        state = json.loads(proc.stdout)
        self.assertEqual(state["backends"]["healthy"]["stats"], {"success": 3, "total": 5})
        self.assertEqual(state["backends"]["healthy"]["last_run"], {"status": "success"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
