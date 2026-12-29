#!/usr/bin/env python3
"""Validate current installs and reject every blocking finding."""

import json
import pathlib
import sys


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify(report, product, exit_code):
    require(report["schema_version"] == "agent-runtime-cli.doctor.v1", "doctor schema mismatch")
    require(report["product"] == product, "doctor product mismatch")
    block, warn = report["block"], report["warn"]
    require(type(block) is int and block >= 0, "invalid block count")
    require(type(warn) is int and warn >= 0, "invalid warning count")
    require(report["exit_code"] == exit_code == (2 if block else 1 if warn else 0), "doctor exit mismatch")
    findings = [item for item in report["findings"] if item["severity"] == "block"]
    require(len(findings) == block, "blocking finding count mismatch")
    require(block == 0, "current source has blocking doctor findings")


if __name__ == "__main__":
    path, product, observed_exit = sys.argv[1:]
    verify(json.loads(pathlib.Path(path).read_text()), product, int(observed_exit))
