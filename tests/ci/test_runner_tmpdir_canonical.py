#!/usr/bin/env python3
"""Hook test runners hand their tests a canonical TMPDIR (#508).

macOS temporary roots are symlinked (/var -> /private/var), so a test that
compares a literal temp path with a resolved one fails there. Each runner
canonicalizes TMPDIR once, the way #479 did for the runtime-smoke harness.
This runs the runners under /bin/bash, which is bash 3.2 on macOS.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNERS = ("tests/hooks/run.sh", "tests/agent-hook/run.sh")


class RunnerTmpdirTests(unittest.TestCase):
    def test_runners_pass_a_canonical_tmpdir_to_python_tests(self):
        for runner in RUNNERS:
            with self.subTest(runner=runner), tempfile.TemporaryDirectory() as raw:
                base = Path(raw).resolve()
                real = base / "real"
                real.mkdir()
                link = base / "link"
                link.symlink_to(real, target_is_directory=True)
                stub_dir = base / "bin"
                stub_dir.mkdir()
                seen = base / "seen"
                stub = stub_dir / "python3"
                stub.write_text(f'#!/bin/sh\necho "$TMPDIR" >>"{seen}"\n')
                stub.chmod(0o755)
                env = {
                    "PATH": "%s:/usr/bin:/bin" % stub_dir,
                    "HOME": str(base),
                    "TMPDIR": str(link),
                }
                result = subprocess.run(
                    ["/bin/bash", str(ROOT / runner)],
                    env=env, cwd=ROOT, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(set(seen.read_text().split()), {str(real)})


if __name__ == "__main__":
    unittest.main()
