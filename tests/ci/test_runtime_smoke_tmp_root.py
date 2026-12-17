"""Runtime smoke must survive a TMPDIR whose path has symlinked components."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class RuntimeSmokeTmpRoot(unittest.TestCase):
    def test_meta_smoke_with_symlinked_tmpdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            real = base / "real"
            real.mkdir()
            symlinked_tmpdir = base / "t"
            symlinked_tmpdir.symlink_to(real, target_is_directory=True)
            result = subprocess.run(
                ["bash", "tests/runtime-smoke/run.sh", "--mode", "deterministic", "--domain", "meta"],
                cwd=ROOT,
                env={**os.environ, "TMPDIR": str(symlinked_tmpdir)},
                text=True, capture_output=True, check=False,
            )
        combined = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, combined)


if __name__ == "__main__":
    unittest.main()