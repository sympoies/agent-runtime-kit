"""Ownership boundaries of the sync wrapper, using disposable provider homes."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[4]


class SyncOwnership(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.codex = self.home / ".codex"
        self.codex.mkdir()

    def sync(self, script, apply=True, expected=0):
        result = subprocess.run(
            ["bash", "-c", """
                SYNC_RUNTIME_SURFACES_LIB=1 . scripts/sync-runtime-surfaces.sh
                SOURCE_ROOT=$PWD
                APPLY=$1
            """ + script, "sync", str(int(apply))],
            cwd=ROOT, capture_output=True, text=True,
            env=dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.codex),
                     CLAUDE_CONFIG_DIR=str(self.home / ".claude"),
                     XDG_STATE_HOME=str(self.home / "state")),
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        return result.stdout + result.stderr

    def test_prune_only_delegates(self):
        links = {
            "skills/meta/removed-skill": "build/codex/plugins/meta/skills/removed-skill",
            "plugins/browser/skills/canary-check/SKILL.md":
                "build/codex/plugins/browser/skills/canary-check/SKILL.md",
            "plugins/browser/.codex-plugin/plugin.json":
                "targets/codex/plugins/browser/.codex-plugin/plugin.json",
        }
        for name, target in links.items():
            link = self.codex / name
            link.parent.mkdir(parents=True)
            link.symlink_to(ROOT / target)
        for apply in (False, True):
            with self.subTest(apply=apply):
                output = self.sync("""
                    # Execute the preview against the stub instead of only printing it.
                    run_cmd() { "$@"; }
                    agent-runtime() {
                        printf '%s\\n' "$*" >> "$HOME/calls"
                        echo '{"changes":0,"skipped":0}'
                    }
                    prune_product codex
                """, apply)
                calls = self.home / "calls"
                mode = "--apply --format json" if apply else "--dry-run"
                self.assertEqual(calls.read_text().splitlines(), [
                    f"prune-stale --source-root {ROOT} --product codex --live-home {self.codex} {mode}"
                ])
                calls.unlink()
                self.assertNotIn("would remove", output)
                for name, target in links.items():
                    link = self.codex / name
                    self.assertTrue(link.is_symlink(), name)
                    self.assertEqual(link.readlink(), ROOT / target)

    def test_real_agents_directory_is_untouched(self):
        agents = self.codex / "agents"
        agents.mkdir()
        profile = agents / "example.toml"
        target = ROOT / "build/codex/agents" / profile.name
        profile.symlink_to(target)
        for mixed in (True, False):
            if mixed:
                (agents / "note").write_text("keep")
            else:
                (agents / "note").unlink()
            for apply in (False, True):
                with self.subTest(mixed=mixed, apply=apply):
                    self.sync('reset_codex_managed_agents_root "$CODEX_HOME"', apply, 3)
                    self.assertEqual(profile.readlink(), target)
                    if mixed:
                        self.assertEqual((agents / "note").read_text(), "keep")

    def test_agents_link_ownership(self):
        agents = self.codex / "agents"
        for owner in ("foreign", "current", "prior"):
            target = (ROOT if owner == "current" else self.home / owner) / "build/codex/agents"
            if owner != "current":
                target.mkdir(parents=True)
            agents.symlink_to(target)
            for apply in (False, True):
                self.sync("""
                    OWNED_SOURCE_ROOTS=("$HOME/prior")
                    reset_codex_managed_agents_root "$CODEX_HOME"
                """, apply, 3 if owner == "foreign" else 0)
                if apply and owner == "prior":
                    self.assertFalse(agents.is_symlink())
                else:
                    self.assertEqual(agents.readlink(), target)
            if agents.is_symlink():
                agents.unlink()

    def test_codex_install_leaves_config_to_setup(self):
        plan = self.sync('run_cmd() { "$@"; }; install_product codex', False)
        self.assertIn("agents-tree", plan)
        self.assertFalse(any("managed-block" in line for line in plan.splitlines()),
                         "Codex install still manages a config block")

    def test_activation_does_not_reinstall(self):
        output = self.sync("""
            sync_codex_plugin_registry() { echo registry; }
            install_product() { echo install; }
            sync_agent_hook_setup() { echo setup; }
            sync_product_activation codex
        """)
        self.assertEqual(output.splitlines(), ["registry", "setup"])

    def test_claude_preserves_hook_settings(self):
        settings = self.home / ".claude/settings.json"
        settings.parent.mkdir()
        custom = {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "echo custom", "statusMessage": "agent-runtime-kit: custom"},
            {"type": "command", "command": 'AGENT_RUNTIME_PRODUCT=claude "$HOME/.claude/hooks/local.py"'},
        ]}]}
        for hooks in ({}, {"hooks": custom}):
            with self.subTest(custom=bool(hooks)):
                settings.write_text(json.dumps({"theme": "dark", **hooks}))
                settings.chmod(0o640)
                for _ in range(2):
                    self.sync("""
                        sync_claude_plugin_registry() { :; }
                        sync_product_activation claude
                    """)
                    data = json.loads(settings.read_text())
                    self.assertEqual(data.get("hooks"), hooks.get("hooks"))
                    self.assertEqual(data["theme"], "dark")
                    self.assertEqual(settings.stat().st_mode & 0o777, 0o640)


if __name__ == "__main__":
    unittest.main()
