#!/usr/bin/env python3
"""Tests for opt-in Antigravity (agy) settings defaults and launch admission."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/lib/agy-settings.py"


class AgySettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        os.chmod(self.root, 0o700)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.repo = self.root / "repo"
        self.repo.mkdir(mode=0o700)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.settings = self.home / ".gemini" / "antigravity-cli" / "settings.json"

    def run_helper(self, *flags: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ, HOME=str(self.home))
        return subprocess.run(
            [sys.executable, str(SCRIPT), *flags],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def probe_managed_launch(self) -> dict[str, object]:
        """Run real `agent-session start --agent agy` up through config admission.

        Config and settings admission runs before the executable probe. An
        admitted settings file therefore advances to
        `agy-autonomous-executable-unavailable`, while an invalid or unknown
        key fails earlier with `agy-autonomous-config-unverified`.
        """
        agent_session = shutil.which("agent-session")
        self.assertIsNotNone(agent_session, "agent-session must be on PATH")
        env = {k: v for k, v in os.environ.items() if k != "AGENT_SESSION_ID"}
        env["HOME"] = str(self.home)
        env["XDG_STATE_HOME"] = str(self.state)
        result = subprocess.run(
            [
                agent_session,
                "start",
                "--agent",
                "agy",
                "--cwd",
                str(self.repo),
                "--state-dir",
                str(self.state),
                "--agent-bin",
                str(self.root / "no-such-agy"),
                "--format",
                "json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        return payload

    def assert_launch_admits_settings(self) -> None:
        payload = self.probe_managed_launch()
        code = payload.get("error", {}).get("code")
        self.assertEqual(
            code,
            "agy-autonomous-executable-unavailable",
            f"expected settings admission to pass and reach executable probe, got {payload}",
        )

    def assert_launch_refuses_settings(self) -> None:
        payload = self.probe_managed_launch()
        code = payload.get("error", {}).get("code")
        self.assertEqual(
            code,
            "agy-autonomous-config-unverified",
            f"expected managed agy launch to refuse settings, got {payload}",
        )

    def test_dry_run_shows_diff_without_writing(self) -> None:
        for flags in ((), ("--dry-run",)):
            with self.subTest(flags=flags):
                res = self.run_helper(*flags)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("+++ ", res.stdout)
                self.assertIn('"toolPermission": "request-review"', res.stdout)
                self.assertIn('"allow": []', res.stdout)
                self.assertIn('"useG1Credits": false', res.stdout)
                self.assertIn("Dry run: no files written.", res.stdout)
                self.assertFalse(self.settings.exists())

    def test_apply_writes_safe_defaults_and_managed_launch_admits_it(self) -> None:
        res = self.run_helper("--apply")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("+++ ", res.stdout)
        self.assertIn(f"Updated {self.settings}", res.stdout)
        self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o600)

        data = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(
            data,
            {
                "toolPermission": "request-review",
                "permissions": {"allow": []},
                "useG1Credits": False,
            },
        )

        # Second apply is a no-op and check passes.
        again = self.run_helper("--apply")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("No changes needed", again.stdout)

        check = self.run_helper("--check")
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assert_launch_admits_settings()

    def test_apply_preserves_user_keys_and_managed_launch_admits_result(self) -> None:
        self.settings.parent.mkdir(parents=True, mode=0o700)
        os.chmod(self.home / ".gemini", 0o700)
        user_settings = {
            "colorScheme": "dark",
            "model": "gemini-3-pro",
            "agentMode": "plan",
            "toolPermission": "strict",
            "permissions": {
                "ask": ["command(git push)"],
                "deny": ["command(rm -rf /)"],
            },
            "statusLine": {
                "type": "command",
                "command": "",
                "enabled": False,
            },
            "trustedWorkspaces": ["/workspace/example"],
        }
        self.settings.write_text(json.dumps(user_settings, indent=2) + "\n", encoding="utf-8")
        os.chmod(self.settings, 0o600)

        res = self.run_helper("--apply")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('+"allow":[]', res.stdout.replace(" ", ""))
        self.assertIn('+"useG1Credits":false', res.stdout.replace(" ", ""))

        merged = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(merged["colorScheme"], "dark")
        self.assertEqual(merged["model"], "gemini-3-pro")
        self.assertEqual(merged["agentMode"], "plan")
        self.assertEqual(merged["toolPermission"], "strict")
        self.assertEqual(merged["permissions"]["allow"], [])
        self.assertEqual(merged["permissions"]["ask"], ["command(git push)"])
        self.assertEqual(merged["permissions"]["deny"], ["command(rm -rf /)"])
        self.assertEqual(merged["statusLine"], {"type": "command", "command": "", "enabled": False})
        self.assertEqual(merged["trustedWorkspaces"], ["/workspace/example"])
        self.assertIs(merged["useG1Credits"], False)

        check = self.run_helper("--check")
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assert_launch_admits_settings()

    def test_incompatible_settings_are_preserved_warned_and_refused_by_check_and_launch(self) -> None:
        cases = [
            ("unknown-key", {"unknownKey": True}, "unreviewed top-level keys"),
            ("allow-rule", {"permissions": {"allow": ["command(pwd)"]}}, "permissions.allow must be empty"),
            ("paid-credits", {"useG1Credits": True}, "useG1Credits must be false"),
            (
                "status-line-command",
                {"statusLine": {"type": "command", "command": "echo hi", "enabled": True}},
                "statusLine.command must be empty",
            ),
        ]
        self.settings.parent.mkdir(parents=True, mode=0o700)
        os.chmod(self.home / ".gemini", 0o700)

        for name, payload, expected_warning in cases:
            with self.subTest(case=name):
                self.settings.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
                os.chmod(self.settings, 0o600)

                res = self.run_helper("--apply")
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn(expected_warning, res.stderr)

                # User keys were preserved, never silently deleted.
                merged = json.loads(self.settings.read_text(encoding="utf-8"))
                for key, value in payload.items():
                    if isinstance(value, dict):
                        for sub_k, sub_v in value.items():
                            self.assertEqual(merged[key][sub_k], sub_v)
                    else:
                        self.assertEqual(merged[key], value)

                check = self.run_helper("--check")
                self.assertEqual(check.returncode, 1)
                self.assertIn(expected_warning, check.stderr)
                self.assert_launch_refuses_settings()

    def test_refuses_symlinks_and_malformed_json(self) -> None:
        self.settings.parent.mkdir(parents=True, mode=0o700)
        os.chmod(self.home / ".gemini", 0o700)

        # Malformed JSON
        self.settings.write_text("{not-json", encoding="utf-8")
        res = self.run_helper("--apply")
        self.assertEqual(res.returncode, 1)
        self.assertEqual(self.settings.read_text(encoding="utf-8"), "{not-json")

        # Duplicate key
        self.settings.write_text('{"model": "a", "model": "b"}', encoding="utf-8")
        res = self.run_helper("--apply")
        self.assertEqual(res.returncode, 1)
        self.assertIn("duplicate JSON key", res.stderr)

        # Symlinked settings file
        target = self.root / "outside.json"
        target.write_text("{}\n", encoding="utf-8")
        self.settings.unlink()
        self.settings.symlink_to(target)
        res = self.run_helper("--apply")
        self.assertEqual(res.returncode, 1)
        self.assertIn("symlink", res.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "{}\n")


if __name__ == "__main__":
    unittest.main()
