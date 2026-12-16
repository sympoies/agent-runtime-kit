#!/usr/bin/env python3
"""A Python without PyYAML skips the workflow-parsing devlog tests (#508).

The macOS system python3 ships no PyYAML. `test_devlog_fragments.py` must then
skip only the tests that parse the workflow file, with a message naming the
missing module, instead of failing the whole gate at import time.
"""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGET = ROOT / 'tests/ci/test_devlog_fragments.py'


class WithoutPyYamlTests(unittest.TestCase):
    def test_missing_pyyaml_skips_with_a_clear_message(self):
        result = subprocess.run(
            [sys.executable, '-c',
             "import runpy, sys; sys.modules['yaml'] = None; sys.argv = [%r, '-v']; "
             "runpy.run_path(%r, run_name='__main__')" % (str(TARGET), str(TARGET))],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('PyYAML', result.stderr)
        self.assertIn('skipped', result.stderr)


if __name__ == '__main__':
    unittest.main()
