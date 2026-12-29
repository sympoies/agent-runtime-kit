#!/usr/bin/env python3
"""Behavioral boundaries for current install diagnostics."""

import importlib.util
import pathlib
import json
import subprocess
import sys
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("verify_doctor", pathlib.Path(__file__).with_name("verify-doctor.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def report(blocked=False, warn=0):
    findings = [{"product": "codex", "severity": "block", "check": "required-cli"}] if blocked else []
    return {"schema_version": "agent-runtime-cli.doctor.v1", "product": "codex",
            "block": len(findings), "warn": warn,
            "exit_code": 2 if findings else 1 if warn else 0, "findings": findings}


class DoctorPolicyTest(unittest.TestCase):
    def test_current_admits_clean_or_warning_only_reports(self):
        for warnings in (0, 2):
            data = report(warn=warnings)
            module.verify(data, "codex", data["exit_code"])

    def test_current_rejects_blocking_findings(self):
        with self.assertRaisesRegex(ValueError, "blocking doctor findings"):
            module.verify(report(blocked=True), "codex", 2)

    def test_optimized_subprocess_still_rejects_unexpected_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = pathlib.Path(tmp) / "doctor.json"
            fixture.write_text(json.dumps(report(blocked=True)))
            result = subprocess.run(
                [sys.executable, "-O", str(pathlib.Path(__file__).with_name("verify-doctor.py")),
                 str(fixture), "codex", "2"], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("blocking doctor findings", result.stderr)

    def test_schema_product_and_exit_must_match(self):
        for field, value in (("schema_version", "invalid"), ("product", "claude"), ("exit_code", 2)):
            data = report()
            data[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                module.verify(data, "codex", 0)


if __name__ == "__main__":
    unittest.main()
