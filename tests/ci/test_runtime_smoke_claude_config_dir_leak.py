#!/usr/bin/env python3
"""The deterministic registry-preflight smoke case must isolate
CLAUDE_CONFIG_DIR (#515).

Agent sessions export CLAUDE_CONFIG_DIR at a per-account config directory
whose settings.json is a symlink. The registry-preflight probe isolated HOME
but inherited the variable, so the sync-runtime-surfaces
provider-config-untrusted guard tripped before the registry preflight ran and
the case failed in every such session.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class RuntimeSmokeClaudeConfigDirLeakTests(unittest.TestCase):
    def test_registry_preflight_case_passes_with_symlinked_claude_config_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            config_dir = base / "account-config"
            config_dir.mkdir()
            foreign = base / "dotfiles" / "claude-settings.json"
            foreign.parent.mkdir()
            foreign.write_text('{"theme": "light"}\n', encoding="utf-8")
            (config_dir / "settings.json").symlink_to(foreign)
            result = subprocess.run(
                ["bash", "tests/runtime-smoke/run.sh",
                 "--mode", "deterministic", "--domain", "meta"],
                cwd=ROOT,
                env={**os.environ, "CLAUDE_CONFIG_DIR": str(config_dir)},
                text=True, capture_output=True, check=False,
            )
        combined = result.stdout + result.stderr
        self.assertIn(
            "meta.runtime-sync.registry-preflight product=shared-cli status=pass",
            combined,
        )
        self.assertNotIn("status=fail", combined)


if __name__ == "__main__":
    unittest.main()