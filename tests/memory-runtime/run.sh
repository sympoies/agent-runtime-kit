#!/usr/bin/env bash
# Deterministic memory policy and product defaults smoke.

set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"

test -s core/policies/memory.md

python3 - <<'PY'
from pathlib import Path

root = Path.cwd()
policy = (root / "core/policies/memory.md").read_text(encoding="utf-8")
claude_harness = (root / "docs/source/harness-shape-claude.md").read_text(encoding="utf-8")

assert "explicit user approval" in policy
assert "Claude native auto-memory remains project-local" in claude_harness
assert "/Users/" not in policy
assert "/home/" not in policy
PY

echo "memory-runtime: policy and product defaults passed"
