import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SETUP_SCRIPT = REPO_ROOT / "scripts" / "setup.py"
TEMPLATE = REPO_ROOT / "setup" / "CLAUDE.md"
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import setup as setup_mod  # noqa: E402


class SetupTestCase(unittest.TestCase):
    def _run(self, home: Path, workspace: Path, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                str(SETUP_SCRIPT),
                "--home",
                str(home),
                "--workspace",
                str(workspace),
                *extra,
            ],
            capture_output=True,
            text=True,
        )

    def test_fresh_machine_reproduction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            workspace = tmp_path / "ws"
            home.mkdir()
            workspace.mkdir()
            proc = self._run(home, workspace)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            link = home / ".claude" / "skills" / "agent-delegate"
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), REPO_ROOT)
            self.assertEqual(
                (workspace / "CLAUDE.md").read_text(encoding="utf-8"),
                TEMPLATE.read_text(encoding="utf-8"),
            )
            settings = workspace / ".claude" / "settings.local.json"
            self.assertEqual(json.loads(settings.read_text(encoding="utf-8")), {})
            self.assertIn("已就绪", proc.stdout)

            # 幂等：再跑一次不报错、check 也不要求变更
            again = self._run(home, workspace)
            self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
            check = self._run(home, workspace, "--check")
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            self.assertIn("已就绪", check.stdout)

    def test_removes_name_only_and_off_preserving_other_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            workspace = tmp_path / "ws"
            (home / ".claude" / "skills").mkdir(parents=True)
            (home / ".claude" / "skills" / "agent-delegate").symlink_to(REPO_ROOT)
            (workspace / ".claude").mkdir(parents=True)
            (workspace / "CLAUDE.md").write_text(
                TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8"
            )
            settings = workspace / ".claude" / "settings.local.json"
            settings.write_text(
                json.dumps(
                    {
                        "skillOverrides": {"agent-delegate": "name-only", "other": "off"},
                        "permissions": {"allow": ["Bash(ls)"]},
                    }
                ),
                encoding="utf-8",
            )
            proc = self._run(home, workspace)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            data = json.loads(settings.read_text(encoding="utf-8"))
            self.assertEqual(data["skillOverrides"], {"other": "off"})
            self.assertEqual(data["permissions"], {"allow": ["Bash(ls)"]})
            self.assertIn("name-only", proc.stdout)

            # 最后一个覆盖被移除后，空的 skillOverrides 也应清理
            settings.write_text(
                json.dumps({"skillOverrides": {"agent-delegate": "off"}}), encoding="utf-8"
            )
            proc2 = self._run(home, workspace)
            self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
            self.assertEqual(json.loads(settings.read_text(encoding="utf-8")), {})

    def test_check_reports_needed_changes_without_modifying(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            workspace = tmp_path / "ws"
            home.mkdir()
            workspace.mkdir()
            proc = self._run(home, workspace, "--check")
            self.assertEqual(proc.returncode, 1)
            self.assertIn("[todo]", proc.stdout)
            self.assertFalse((home / ".claude" / "skills" / "agent-delegate").exists())
            self.assertFalse((workspace / "CLAUDE.md").exists())
            self.assertFalse((workspace / ".claude" / "settings.local.json").exists())

    def test_existing_different_claude_md_kept_unless_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            workspace = tmp_path / "ws"
            (home / ".claude" / "skills").mkdir(parents=True)
            (home / ".claude" / "skills" / "agent-delegate").symlink_to(REPO_ROOT)
            workspace.mkdir()
            claude_md = workspace / "CLAUDE.md"
            claude_md.write_text("# custom\n", encoding="utf-8")
            (workspace / ".claude").mkdir()
            (workspace / ".claude" / "settings.local.json").write_text("{}\n", encoding="utf-8")

            proc = self._run(home, workspace)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(claude_md.read_text(encoding="utf-8"), "# custom\n")
            self.assertIn("[keep]", proc.stdout)

            proc_force = self._run(home, workspace, "--force")
            self.assertEqual(proc_force.returncode, 0, proc_force.stdout + proc_force.stderr)
            self.assertEqual(
                claude_md.read_text(encoding="utf-8"), TEMPLATE.read_text(encoding="utf-8")
            )
            backups = list(workspace.glob("CLAUDE.md.bak-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), "# custom\n")

    def test_non_symlink_skill_path_requires_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            workspace = tmp_path / "ws"
            skill_dir = home / ".claude" / "skills" / "agent-delegate"
            skill_dir.mkdir(parents=True)
            workspace.mkdir()
            proc = self._run(home, workspace)
            self.assertEqual(proc.returncode, 1)
            self.assertTrue(skill_dir.is_dir())
            self.assertIn("--force", proc.stdout)

            proc_force = self._run(home, workspace, "--force")
            self.assertEqual(proc_force.returncode, 0, proc_force.stdout + proc_force.stderr)
            self.assertTrue(skill_dir.is_symlink())
            self.assertEqual(skill_dir.resolve(), REPO_ROOT)
            self.assertEqual(
                len(list((home / ".claude" / "skills").glob("agent-delegate.bak-*"))), 1
            )

    def test_relinks_wrong_symlink_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            workspace = tmp_path / "ws"
            link = home / ".claude" / "skills" / "agent-delegate"
            link.parent.mkdir(parents=True)
            link.symlink_to(tmp_path / "old-skill")
            workspace.mkdir()
            proc = self._run(home, workspace)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), REPO_ROOT)

    def test_invalid_settings_json_errors_without_clobbering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            workspace = tmp_path / "ws"
            (home / ".claude" / "skills").mkdir(parents=True)
            (home / ".claude" / "skills" / "agent-delegate").symlink_to(REPO_ROOT)
            workspace.mkdir()
            (workspace / "CLAUDE.md").write_text(
                TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8"
            )
            (workspace / ".claude").mkdir()
            settings = workspace / ".claude" / "settings.local.json"
            settings.write_text("{not json", encoding="utf-8")
            proc = self._run(home, workspace)
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(settings.read_text(encoding="utf-8"), "{not json")

    def test_in_process_main_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            workspace = tmp_path / "ws"
            home.mkdir()
            workspace.mkdir()
            code = setup_mod.main(
                ["--home", str(home), "--workspace", str(workspace)]
            )
            self.assertEqual(code, 0)
            self.assertTrue((home / ".claude" / "skills" / "agent-delegate").is_symlink())


if __name__ == "__main__":
    unittest.main(verbosity=2)
