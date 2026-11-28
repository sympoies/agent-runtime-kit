"""Runtime smoke must exercise the agent-hook selected by its PATH."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class RuntimeSmokeHookSelection(unittest.TestCase):
    def test_inherited_hook_override_does_not_change_registry_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            stale = Path(tmp) / "agent-hook"
            stale.write_text("#!/bin/sh\nexit 1\n")
            stale.chmod(0o700)
            session = Path(tmp) / "agent-session"
            session.write_text("#!/bin/sh\nexit 1\n")
            session.chmod(0o700)
            result = subprocess.run(
                ["bash", "tests/runtime-smoke/run.sh", "--mode", "deterministic", "--domain", "meta"],
                cwd=ROOT,
                env={**os.environ, "AGENT_HOOK_BIN": str(stale), "AGENT_SESSION_BIN": str(session)},
                text=True, capture_output=True, check=False,
            )
        self.assertIn("meta.runtime-sync.registry-preflight product=shared-cli status=pass", result.stdout)


if __name__ == "__main__":
    unittest.main()
