#!/usr/bin/env python3
"""The policy sync must name running sessions their bundles cannot serve.

A running managed session keeps the nils-cli bundle it started with. When
`sync-runtime-surfaces.sh --apply` installs a policy that names a handler the
session's older `agent-hook` does not know (or a dispatch group its bundle has
at the executable-capability budget cap for), every prompt in that session is
refused until it is restarted. The sync therefore probes each distinct
reported bundle before it writes anything (sympoies/agent-runtime-kit#615):

- `agent-hook validate` of the staged new policy with the session's bundle;
- the harmless dispatch probes of tests/ci/test_hook_dispatch_budget.py, so a
  policy that is valid but over the per-event budget is caught before the
  write, not at the first tool call of a live session.

A refusing bundle stops the apply before any write and names the session ids
and bundle versions. `--allow-incompatible-hook-sessions` continues anyway but
still lists them. Sessions whose bundle cannot be determined are listed as
unknown and never counted as compatible. A host without a bundle-reporting
`agent-session` gets one warning and the sync continues.

The bundles here are fixture scripts, so the check runs deterministically on
any host regardless of which sessions happen to be live.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SYNC = ROOT / "scripts/sync-runtime-surfaces.sh"

POLICY = 'bundle_id = "runtime-kit"\nversion = "2026.10.29.1"\n'

# The local hook the sync itself resolves through the selected pair. It only
# serves the sync's own version probe and post-write validate.
LOCAL_HOOK = """#!/bin/sh
case "$1" in
  --version) echo "agent-hook 1.47.20" ;;
  validate) echo '{"schema_version":"cli.agent-hook.validate.v1","ok":true}' ;;
  *) echo "unexpected local agent-hook call: $*" >&2; exit 99 ;;
esac
"""

BUNDLE_HOOKS = {
    # Accepts the policy in validate and in every dispatch probe.
    "compatible": """#!/bin/sh
case "$1" in
  validate) echo '{"schema_version":"cli.agent-hook.validate.v1","ok":true}' ;;
  dispatch) echo '{"schema_version":"cli.agent-hook.dispatch.v1","ok":true,"data":{"action":"allow"}}' ;;
  *) echo "unexpected bundle agent-hook call: $*" >&2; exit 99 ;;
esac
""",
    # An older bundle whose compiled handler allowlist lacks a new handler id.
    "refusing": """#!/bin/sh
error='{"schema_version":"cli.agent-hook.validate.v1","ok":false,"error":{"code":"handler-id-unsupported","message":"runtime-kit handler_id is not in the compiled v1 allowlist"}}'
case "$1" in
  validate) echo "$error" ;;
  dispatch) echo '{"schema_version":"cli.agent-hook.dispatch.v1","ok":false,"error":{"code":"handler-id-unsupported","message":"runtime-kit handler_id is not in the compiled v1 allowlist"}}' ;;
  *) echo "unexpected bundle agent-hook call: $*" >&2; exit 99 ;;
esac
""",
    # The policy validates, but the bundle is at the executable-capability
    # budget cap for one dispatch group (#615 review comment).
    "budget": """#!/bin/sh
case "$1" in
  validate) echo '{"schema_version":"cli.agent-hook.validate.v1","ok":true}' ;;
  dispatch) echo '{"schema_version":"cli.agent-hook.dispatch.v1","ok":false,"error":{"code":"dispatch-child-budget-exceeded","message":"dispatch group exceeds the executable-capability budget"}}' ;;
  *) echo "unexpected bundle agent-hook call: $*" >&2; exit 99 ;;
esac
""",
}

# The fake agent-session serves one canned `list` document per scenario.
FAKE_AGENT_SESSION = """#!/bin/sh
if [ "$1" = list ]; then
  cat "$SESSION_LIST"
fi
"""

SYNC_SCRIPT = r"""
SYNC_RUNTIME_SURFACES_LIB=1 . "$1"
SOURCE_ROOT="$2"
resolve_agent_hook_paths
AGENT_HOOK_CONFIG="$HOME/agent-hook-config.toml"
AGENT_HOOK_POLICY="$HOME/agent-hook-policy.toml"
AGENT_HOOK_STATE_DIR="$HOME/agent-hook-state"
ALLOW_INCOMPATIBLE_HOOK_SESSIONS="$3"
APPLY=1
sync_agent_hook_policy
"""


def write_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def session(session_id: str, *, status: str = "running", bundle=None, report_bundle: bool = True) -> dict:
    row: dict = {"id": session_id, "status": status}
    if report_bundle:
        row["nils_cli_bundle"] = bundle
    return row


class SyncSessionHookCompatTests(unittest.TestCase):
    def run_sync(
        self,
        *,
        rows: list[dict],
        allow: str = "0",
        with_agent_session: bool = True,
        root: Path,
    ) -> subprocess.CompletedProcess[str]:
        base = root
        home = base / "home"
        home.mkdir(parents=True, exist_ok=True)
        selected = base / "selected"
        selected.mkdir(parents=True, exist_ok=True)

        source = base / "source"
        policy_source = source / "core/policies/agent-hook/runtime-kit-v1.toml"
        policy_source.parent.mkdir(parents=True, exist_ok=True)
        policy_source.write_text(POLICY, encoding="utf-8")

        write_executable(selected / "agent-hook", LOCAL_HOOK)
        if with_agent_session:
            write_executable(selected / "agent-session", FAKE_AGENT_SESSION)

        list_path = base / "session-list.json"
        list_path.write_text(
            json.dumps({"schema_version": "cli.agent-session.list.v1", "ok": True, "data": rows}),
            encoding="utf-8",
        )

        env = os.environ.copy()
        env.update(
            HOME=str(home),
            XDG_CONFIG_HOME=str(base / "config"),
            XDG_DATA_HOME=str(base / "data"),
            XDG_STATE_HOME=str(base / "state"),
            AGENT_SESSION_BIN=str(selected / "agent-session") if with_agent_session else "",
            AGENT_RUNTIME_TRUSTED_CLI_ROOT="",
            AGENT_RUNTIME_PYTHON=sys.executable,
            SESSION_LIST=str(list_path),
        )
        if not with_agent_session:
            # A host with the hook but no agent-session: the pair selector
            # falls back to the PATH hook, whose directory has no sibling.
            # The reduced PATH also keeps the selector's trusted-prefix scan
            # from finding a real host CLI, so the scenario stays hermetic.
            bin_dir = base / "bin"
            bin_dir.mkdir()
            os.symlink(shutil.which("bash") or "/bin/bash", bin_dir / "bash")
            # The script resolves its own directory with dirname at load time.
            os.symlink(shutil.which("dirname") or "/usr/bin/dirname", bin_dir / "dirname")
            os.symlink(selected / "agent-hook", bin_dir / "agent-hook")
            env["PATH"] = str(bin_dir)
        return subprocess.run(
            ["bash", "-c", SYNC_SCRIPT, "bash", str(SYNC), str(source), allow],
            env=env, text=True, capture_output=True, check=False, timeout=120,
        )

    def bundle(self, name: str, root: Path) -> str:
        return str(write_executable(root / "bundles" / name / "agent-hook", BUNDLE_HOOKS[name]))

    def test_compatible_bundle_is_probed_and_policy_applies(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            compatible = self.bundle("compatible", base)
            refusing = self.bundle("refusing", base)
            rows = [
                session("session-live", bundle={"version": "1.47.20", "agent_hook": compatible}),
                # A stopped session is not running and must not be checked.
                session("session-stopped", status="stopped",
                        bundle={"version": "1.47.14", "agent_hook": refusing}),
            ]
            result = self.run_sync(rows=rows, root=base)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((base / "home/agent-hook-policy.toml").is_file())
            self.assertIn("session-live", result.stdout)
            self.assertIn("compatible", result.stdout)
            self.assertNotIn("session-stopped", result.stdout + result.stderr)

    def test_refusing_bundle_stops_apply_before_any_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            refusing = self.bundle("refusing", base)
            rows = [session("session-old", bundle={"version": "1.47.14", "agent_hook": refusing})]
            result = self.run_sync(rows=rows, root=base)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((base / "home/agent-hook-policy.toml").exists())
            self.assertFalse((base / "home/agent-hook-config.toml").exists())
            self.assertIn("session-old", result.stderr)
            self.assertIn("1.47.14", result.stderr)
            self.assertIn("handler-id-unsupported", result.stderr)

    def test_bundle_that_passes_validate_but_refuses_the_probe_stops_apply(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            budget = self.bundle("budget", base)
            rows = [session("session-budget", bundle={"version": "1.47.19", "agent_hook": budget})]
            result = self.run_sync(rows=rows, root=base)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((base / "home/agent-hook-policy.toml").exists())
            self.assertFalse((base / "home/agent-hook-config.toml").exists())
            self.assertIn("session-budget", result.stderr)
            self.assertIn("1.47.19", result.stderr)
            self.assertIn("dispatch-child-budget-exceeded", result.stderr)

    def test_unknown_bundle_is_listed_and_not_counted_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            compatible = self.bundle("compatible", base)
            rows = [
                session("session-known", bundle={"version": "1.47.20", "agent_hook": compatible}),
                session("session-unknown", bundle=None),
            ]
            result = self.run_sync(rows=rows, root=base)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((base / "home/agent-hook-policy.toml").is_file())
            self.assertIn("session-unknown", result.stdout)
            self.assertIn("unknown", result.stdout)
            # The unknown session is never counted as compatible.
            self.assertIn("sessions=2 compatible=1 unknown=1", result.stdout)

    def test_allow_option_continues_and_still_lists_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            refusing = self.bundle("refusing", base)
            rows = [session("session-old", bundle={"version": "1.47.14", "agent_hook": refusing})]
            result = self.run_sync(rows=rows, allow="1", root=base)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((base / "home/agent-hook-policy.toml").is_file())
            output = result.stdout + result.stderr
            self.assertIn("session-old", output)
            self.assertIn("1.47.14", output)

    def test_missing_agent_session_warns_once_and_sync_continues(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            result = self.run_sync(rows=[], with_agent_session=False, root=Path(temporary))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((Path(temporary) / "home/agent-hook-policy.toml").is_file())
            warnings = [
                line for line in result.stderr.splitlines()
                if "running-session hook compatibility check" in line
            ]
            self.assertEqual(len(warnings), 1, result.stderr)
            self.assertNotIn("agent-hook session compatibility:", result.stdout)

    def test_agent_session_without_bundle_reporting_warns_once_and_continues(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            # nils-cli before 1.47.19 has no nils_cli_bundle field at all.
            rows = [session("session-old-cli", report_bundle=False)]
            result = self.run_sync(rows=rows, root=base)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((base / "home/agent-hook-policy.toml").is_file())
            warnings = [
                line for line in result.stderr.splitlines()
                if "running-session hook compatibility check" in line
            ]
            self.assertEqual(len(warnings), 1, result.stderr)
            self.assertIn("1.47.19", warnings[0])

    def test_cli_surface_accepts_the_allow_flag(self) -> None:
        script = (
            'SYNC_RUNTIME_SURFACES_LIB=1 . "$1"\n'
            "parse_args --allow-incompatible-hook-sessions\n"
            'printf "%s" "$ALLOW_INCOMPATIBLE_HOOK_SESSIONS"\n'
        )
        result = subprocess.run(
            ["bash", "-c", script, "bash", str(SYNC)],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "1")
        help_text = subprocess.run(
            ["bash", str(SYNC), "--help"], text=True, capture_output=True, check=True,
        ).stdout
        self.assertIn("--allow-incompatible-hook-sessions", help_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)