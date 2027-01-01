#!/usr/bin/env python3
"""The policy sync must name running sessions their bundles cannot serve.

A running managed session keeps the nils-cli bundle it started with. When
`sync-runtime-surfaces.sh --apply` installs a policy that names a handler the
session's older `agent-hook` does not know (or a dispatch group its bundle has
at the executable-capability budget cap for), every prompt in that session is
refused until it is restarted. The sync therefore runs a preflight before any
live-home write (sympoies/agent-runtime-kit#615): it enumerates the running
managed sessions' bundles (`agent-session list`), and for each distinct bundle
probes the staged new policy with

- `agent-hook validate` of the staged policy, and
- the harmless dispatch probes of tests/ci/test_hook_dispatch_budget.py, so a
  policy that is valid but over the per-event budget is caught up front.

A refusing bundle stops the apply and names the session ids and bundle
versions. `--allow-incompatible-hook-sessions` continues anyway but still lists
them. Removal is the recovery path: there a refusal lists the sessions, skips
the policy publication and removal continues with the current policy. Sessions
whose bundle cannot be determined — including bundle hooks outside a trusted
nils-cli installation, non-executable files, and probes that time out or are
inconclusive for non-budget reasons — are listed as unknown and never counted
as compatible. A host without a bundle-reporting `agent-session` gets one
warning and the sync continues.

The bundles here are fixture scripts, so the check runs deterministically on
any host regardless of which sessions happen to be live.
"""

from __future__ import annotations

import hashlib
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
    # The codex groups are inconclusive (a non-budget error) while a later
    # claude group breaches the budget: the confirmed refusal must still win
    # over the earlier inconclusive (#615 review).
    "mixed": """#!/bin/sh
case "$1" in
  validate) echo '{"schema_version":"cli.agent-hook.validate.v1","ok":true}' ;;
  dispatch)
    case "$*" in
      *"--product claude"*) echo '{"schema_version":"cli.agent-hook.dispatch.v1","ok":false,"error":{"code":"dispatch-child-budget-exceeded","message":"dispatch group exceeds the executable-capability budget"}}' ;;
      *) echo '{"schema_version":"cli.agent-hook.dispatch.v1","ok":false,"error":{"code":"handler-file-missing","message":"the handler file is not installed"}}' ;;
    esac
    ;;
  *) echo "unexpected bundle agent-hook call: $*" >&2; exit 99 ;;
esac
""",
    # A stalled bundle: validate never answers, so the shared deadline bounds
    # the check and the bundle stays unknown instead of hanging the sync
    # (#615 review). `exec` keeps the sleep the direct child the timeout kills.
    "stalled": """#!/bin/sh
case "$1" in
  validate) exec sleep 30 ;;
  dispatch) echo '{"schema_version":"cli.agent-hook.dispatch.v1","ok":true,"data":{"action":"allow"}}' ;;
  *) echo "unexpected bundle agent-hook call: $*" >&2; exit 99 ;;
esac
""",
}

# A bundle hook outside every trusted installation. It records each invocation
# so the test can prove the sync never executed it (#615 review).
UNTRUSTED_HOOK = """#!/bin/sh
echo "called: $1" >> "$INVOCATION_MARKER"
case "$1" in
  validate) echo '{"schema_version":"cli.agent-hook.validate.v1","ok":true}' ;;
  dispatch) echo '{"schema_version":"cli.agent-hook.dispatch.v1","ok":true,"data":{"action":"allow"}}' ;;
  *) echo "unexpected bundle agent-hook call: $*" >&2; exit 99 ;;
esac
"""

# A bundle hook that copies the staged policy the probe handed it, so a test
# can compare the probed bytes with the bytes the writer publishes (#615
# review: the preflight must stage exactly what the writer would write).
CAPTURING_HOOK = """#!/bin/sh
case "$1" in
  validate)
    cfg=""
    prev=""
    for arg in "$@"; do
      if [ "$prev" = "--config" ]; then cfg="$arg"; fi
      prev="$arg"
    done
    staged=$(sed -n 's|^path = "\\(.*\\)"$|\\1|p' "$cfg")
    cp "$staged" "$CAPTURE_POLICY"
    echo '{"schema_version":"cli.agent-hook.validate.v1","ok":true}'
    ;;
  dispatch) echo '{"schema_version":"cli.agent-hook.dispatch.v1","ok":true,"data":{"action":"allow"}}' ;;
  *) echo "unexpected bundle agent-hook call: $*" >&2; exit 99 ;;
esac
"""

# The fake agent-session serves one canned `list` document per scenario.
FAKE_AGENT_SESSION = """#!/bin/sh
if [ "$1" = list ]; then
  cat "$SESSION_LIST"
fi
"""

# A fake agent-session whose list call never answers: the enumeration timeout
# must degrade to the one-time warning (#615 review).
STALLED_AGENT_SESSION = """#!/bin/sh
if [ "$1" = list ]; then
  exec sleep 30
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
preflight_session_hook_compat "$4"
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


def bundle_hook(name: str, root: Path) -> str:
    path = write_executable(root / "bundles" / name / "agent-hook", BUNDLE_HOOKS[name])
    return str(path)


def trusted_roots_env(base: Path, *, with_bundles: bool) -> str:
    # The fixture bundles live outside every default trust prefix, so the
    # tests pin them through AGENT_RUNTIME_TRUSTED_CLI_ROOT — the same
    # override the preflight's trust resolution honors.
    if not with_bundles:
        return ""
    dirs = sorted((base / "bundles").glob("*/agent-hook"))
    return os.pathsep.join(os.path.realpath(path.parent) for path in dirs)


class SyncSessionHookCompatTests(unittest.TestCase):
    def run_sync(
        self,
        *,
        rows: list[dict],
        allow: str = "0",
        with_agent_session: bool = True,
        root: Path,
        mode: str = "enforce",
        compat_timeout: str | None = None,
        agent_session_body: str = FAKE_AGENT_SESSION,
        selected_hook_body: str = LOCAL_HOOK,
        sync: Path | None = None,
        extra_env: dict[str, str] | None = None,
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

        write_executable(selected / "agent-hook", selected_hook_body)
        if with_agent_session:
            write_executable(selected / "agent-session", agent_session_body)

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
            AGENT_RUNTIME_TRUSTED_CLI_ROOT=trusted_roots_env(base, with_bundles=with_agent_session),
            AGENT_RUNTIME_PYTHON=sys.executable,
            SESSION_LIST=str(list_path),
        )
        if compat_timeout is not None:
            env["AGENT_RUNTIME_HOOK_COMPAT_TIMEOUT"] = compat_timeout
        if extra_env:
            env.update(extra_env)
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
            ["bash", "-c", SYNC_SCRIPT, "bash", str(sync or SYNC), str(source), allow, mode],
            env=env, text=True, capture_output=True, check=False, timeout=120,
        )

    def test_compatible_bundle_is_probed_and_policy_applies(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            compatible = bundle_hook("compatible", base)
            refusing = bundle_hook("refusing", base)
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
            refusing = bundle_hook("refusing", base)
            rows = [session("session-old", bundle={"version": "1.47.14", "agent_hook": refusing})]
            result = self.run_sync(rows=rows, root=base)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertFalse((base / "home/agent-hook-policy.toml").exists())
            self.assertFalse((base / "home/agent-hook-config.toml").exists())
            self.assertIn("session-old", result.stderr)
            self.assertIn("1.47.14", result.stderr)
            self.assertIn("handler-id-unsupported", result.stderr)

    def test_bundle_that_passes_validate_but_refuses_the_probe_stops_apply(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            budget = bundle_hook("budget", base)
            rows = [session("session-budget", bundle={"version": "1.47.19", "agent_hook": budget})]
            result = self.run_sync(rows=rows, root=base)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertFalse((base / "home/agent-hook-policy.toml").exists())
            self.assertFalse((base / "home/agent-hook-config.toml").exists())
            self.assertIn("session-budget", result.stderr)
            self.assertIn("1.47.19", result.stderr)
            self.assertIn("dispatch-child-budget-exceeded", result.stderr)

    def test_inconclusive_group_does_not_hide_a_later_budget_refusal(self) -> None:
        # #615 review: the codex groups are inconclusive and the claude group
        # breaches the budget; the confirmed refusal takes precedence.
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            mixed = bundle_hook("mixed", base)
            rows = [session("session-mixed", bundle={"version": "1.47.19", "agent_hook": mixed})]
            result = self.run_sync(rows=rows, root=base)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("dispatch budget exceeded for claude/Bash", result.stderr)
            self.assertIn("sessions=1 compatible=0 unknown=0 incompatible=1", result.stdout)

    def test_unknown_bundle_is_listed_and_not_counted_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            compatible = bundle_hook("compatible", base)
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

    def test_untrusted_bundle_executable_is_listed_unknown_and_never_invoked(self) -> None:
        # #615 review: a listing that names an executable outside a trusted
        # nils-cli installation must not hand the sync's environment to it.
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            marker = base / "invocations.log"
            untrusted = write_executable(base / "outside" / "agent-hook", UNTRUSTED_HOOK)
            rows = [session("session-odd", bundle={"version": "1.47.20", "agent_hook": str(untrusted)})]
            result = self.run_sync(
                rows=rows, root=base,
                extra_env={"INVOCATION_MARKER": str(marker)},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("not in a trusted nils-cli installation", result.stdout)
            self.assertIn("sessions=1 compatible=0 unknown=1 incompatible=0", result.stdout)
            self.assertFalse(marker.exists(), result.stdout + result.stderr)

    def test_symlink_from_trusted_root_to_outside_program_is_never_invoked(self) -> None:
        # #615 review F2: trust is judged on the resolved target. A link
        # inside a configured root that points at any other program is not
        # the bundle hook and must never run.
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            marker = base / "invocations.log"
            root = base / "roots"
            root.mkdir()
            outside = write_executable(base / "elsewhere" / "agent-hook", UNTRUSTED_HOOK)
            os.symlink(outside, root / "agent-hook")
            rows = [session("session-odd", bundle={"version": "1.47.20", "agent_hook": str(root / "agent-hook")})]
            result = self.run_sync(
                rows=rows, root=base,
                extra_env={
                    "INVOCATION_MARKER": str(marker),
                    "AGENT_RUNTIME_TRUSTED_CLI_ROOT": str(root),
                },
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("not in a trusted nils-cli installation", result.stdout)
            self.assertFalse(marker.exists(), result.stdout + result.stderr)

    def test_program_that_is_not_agent_hook_is_never_invoked(self) -> None:
        # #615 review F2: only the bundle's own entrypoint qualifies; a
        # differently named program inside a trusted root is not run.
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            marker = base / "invocations.log"
            root = base / "roots"
            tool = write_executable(root / "some-tool", UNTRUSTED_HOOK)
            rows = [session("session-odd", bundle={"version": "1.47.20", "agent_hook": str(tool)})]
            result = self.run_sync(
                rows=rows, root=base,
                extra_env={
                    "INVOCATION_MARKER": str(marker),
                    "AGENT_RUNTIME_TRUSTED_CLI_ROOT": str(root),
                },
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("not in a trusted nils-cli installation", result.stdout)
            self.assertFalse(marker.exists(), result.stdout + result.stderr)

    def test_alias_and_nested_program_in_configured_bin_are_never_invoked(self) -> None:
        for name in ("alias", "nested/agent-hook"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                marker = base / "invocations.log"
                root = base / "bin"
                tool = root / name
                if name == "alias":
                    tool.symlink_to(write_executable(root / "agent-hook", UNTRUSTED_HOOK))
                else:
                    write_executable(tool, UNTRUSTED_HOOK)
                result = self.run_sync(
                    rows=[session("odd", bundle={"version": "1.47.20", "agent_hook": str(tool)})],
                    root=base,
                    extra_env={"INVOCATION_MARKER": str(marker), "AGENT_RUNTIME_TRUSTED_CLI_ROOT": str(root)},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(marker.exists(), result.stdout)
                self.assertIn("sessions=1 compatible=0 unknown=1 incompatible=0", result.stdout)

    def test_versioned_refusal_with_only_package_bin_or_current_bin_configured(self) -> None:
        for directory in ("bin", "Cellar/nils-cli/1.47.20", "Cellar/nils-cli/1.47.20/bin"):
            with self.subTest(root=directory), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary).resolve()
                prefix = base / "brew"
                cellar = prefix / "Cellar/nils-cli"
                current = write_executable(cellar / "1.47.20/bin/agent-hook", BUNDLE_HOOKS["compatible"])
                (prefix / "bin").mkdir()
                (prefix / "bin/agent-hook").symlink_to(current)
                old = write_executable(cellar / "1.47.16/bin/agent-hook", BUNDLE_HOOKS["refusing"])
                # Relocate a built-in prefix in a fixture copy, keeping the real
                # installation and the launch environment out of the test.
                sync = base / SYNC.name
                (base / "lib").symlink_to(SYNC.parent / "lib")
                sync.write_text(SYNC.read_text().replace('"/opt/homebrew"', json.dumps(str(prefix))))
                result = self.run_sync(
                    rows=[session("older", bundle={"version": "1.47.16", "agent_hook": str(old)})],
                    root=base, sync=sync,
                    extra_env={"AGENT_RUNTIME_TRUSTED_CLI_ROOT": str(prefix / directory)},
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("sessions older (bundle 1.47.16", result.stderr)
                self.assertIn("handler-id-unsupported", result.stderr)
                self.assertFalse((base / "home/agent-hook-policy.toml").exists())

    def test_trusted_root_adds_to_defaults_instead_of_replacing_them(self) -> None:
        # #615 review F6: a narrowed AGENT_RUNTIME_TRUSTED_CLI_ROOT (managed
        # panes can set it) must not turn a default-installation bundle into
        # "unknown" and silently skip the probe that catches its refusal.
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            other_root = base / "other-root"
            other_root.mkdir()
            # The managed-home default rule trusts this layout even though the
            # configured root names a different directory.
            default_hook = write_executable(
                base / "home" / ".local" / "nils-cli" / "bin" / "agent-hook",
                BUNDLE_HOOKS["refusing"],
            )
            rows = [session("session-old", bundle={"version": "1.47.16", "agent_hook": str(default_hook)})]
            result = self.run_sync(
                rows=rows, root=base,
                extra_env={"AGENT_RUNTIME_TRUSTED_CLI_ROOT": str(other_root)},
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("session-old", result.stderr)
            self.assertIn("1.47.16", result.stderr)
            self.assertFalse((base / "home/agent-hook-policy.toml").exists())

    def test_malformed_timeout_falls_back_to_default_and_continues(self) -> None:
        # #615 review F5: a malformed timeout knob must not stop the sync or
        # its recovery path; it falls back to the default with one warning.
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            compatible = bundle_hook("compatible", base)
            rows = [session("session-live", bundle={"version": "1.47.20", "agent_hook": compatible})]
            result = self.run_sync(rows=rows, root=base, compat_timeout="not-a-number")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("AGENT_RUNTIME_HOOK_COMPAT_TIMEOUT", result.stderr)
            self.assertTrue((base / "home/agent-hook-policy.toml").is_file())

    def test_undecodable_listing_output_warns_and_does_not_block_removal(self) -> None:
        # #615 review F5: undecodable child output makes the check
        # inconclusive, never a crash that stops --agent-hook-remove --apply
        # before the ingress is removed.
        body = "#!/bin/sh\nif [ \"$1\" = list ]; then\n  printf '\\377\\376 not json'\nfi\n"
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            compatible = bundle_hook("compatible", base)
            rows = [session("session-live", bundle={"version": "1.47.20", "agent_hook": compatible})]
            result = self.run_sync(rows=rows, root=base, agent_session_body=body)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("agent-session list failed", result.stderr)
            self.assertTrue((base / "home/agent-hook-policy.toml").is_file())

            removal = base / "removal"
            result = self.run_sync(rows=[], root=removal, mode="removal", agent_session_body=body)
            self.assertEqual(result.returncode, 10, result.stderr)
            self.assertIn("agent-session list failed", result.stderr)
            self.assertIn("skipping the policy publication", result.stderr)
            self.assertFalse((removal / "home/agent-hook-policy.toml").exists())

    def test_malformed_timeout_skips_publication_in_removal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            result = self.run_sync(rows=[], root=base, mode="removal", compat_timeout="2m")
            self.assertEqual(result.returncode, 10, result.stderr)
            self.assertIn("AGENT_RUNTIME_HOOK_COMPAT_TIMEOUT", result.stderr)
            self.assertIn("skipping the policy publication", result.stderr)
            self.assertFalse((base / "home/agent-hook-policy.toml").exists())

    def test_unusable_sync_hook_does_not_block_removal(self) -> None:
        # #615 review F5: an unusable syncing hook (here: --version fails)
        # makes the check fail open in removal mode; enforcement still stops.
        failing = """#!/bin/sh
case "$1" in
  --version) exit 73 ;;
  *) echo "unexpected local agent-hook call: $*" >&2; exit 99 ;;
esac
"""
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            removed = self.run_sync(
                rows=[], root=base, mode="removal", selected_hook_body=failing,
            )
            self.assertEqual(removed.returncode, 10, removed.stderr)
            self.assertIn("could not complete", removed.stderr)
            self.assertIn("removing the ingress with the current policy", removed.stderr)
            self.assertFalse((base / "home/agent-hook-policy.toml").exists())

            enforced = self.run_sync(rows=[], root=base, selected_hook_body=failing)
            self.assertEqual(enforced.returncode, 1, enforced.stderr)
            self.assertFalse((base / "home/agent-hook-policy.toml").exists())

    def test_preflight_stages_the_same_bytes_the_writer_publishes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            capture = base / "captured-policy.toml"
            capturing = write_executable(
                base / "bundles" / "capturing" / "agent-hook", CAPTURING_HOOK
            )
            rows = [session("session-cap", bundle={"version": "1.47.20", "agent_hook": str(capturing)})]
            result = self.run_sync(
                rows=rows, root=base,
                extra_env={"CAPTURE_POLICY": str(capture)},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            published = (base / "home" / "agent-hook-policy.toml").read_bytes()
            self.assertEqual(capture.read_bytes(), published)
            # The runner-marker transformation is part of both computations.
            self.assertIn(b"python_runner = true", published)

    def test_allow_option_continues_and_still_lists_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            refusing = bundle_hook("refusing", base)
            rows = [session("session-old", bundle={"version": "1.47.14", "agent_hook": refusing})]
            result = self.run_sync(rows=rows, allow="1", root=base)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((base / "home/agent-hook-policy.toml").is_file())
            output = result.stdout + result.stderr
            self.assertIn("session-old", output)
            self.assertIn("1.47.14", output)

    def test_removal_mode_lists_refusal_and_skips_publication(self) -> None:
        # #615 review: removal is the recovery path. A refusal exits 10 with
        # the listing so the caller skips the publication and continues.
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            refusing = bundle_hook("refusing", base)
            rows = [session("session-old", bundle={"version": "1.47.14", "agent_hook": refusing})]
            result = self.run_sync(rows=rows, root=base, mode="removal")
            self.assertEqual(result.returncode, 10, result.stderr)
            self.assertFalse((base / "home/agent-hook-policy.toml").exists())
            self.assertIn("session-old", result.stderr)
            self.assertIn("1.47.14", result.stderr)
            self.assertIn("removing the ingress with the current policy", result.stderr)

    def test_removal_mode_with_allow_flag_publishes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            refusing = bundle_hook("refusing", base)
            rows = [session("session-old", bundle={"version": "1.47.14", "agent_hook": refusing})]
            result = self.run_sync(rows=rows, allow="1", root=base, mode="removal")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((base / "home/agent-hook-policy.toml").is_file())

    def test_stalled_probe_is_unknown_and_never_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stalled = bundle_hook("stalled", base)
            rows = [session("session-stall", bundle={"version": "1.47.19", "agent_hook": stalled})]
            result = self.run_sync(rows=rows, root=base, compat_timeout="2")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("validate timed out", result.stdout)
            self.assertIn("sessions=1 compatible=0 unknown=1 incompatible=0", result.stdout)
            self.assertTrue((base / "home/agent-hook-policy.toml").is_file())

    def test_stalled_list_call_warns_once_and_continues(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            compatible = bundle_hook("compatible", base)
            rows = [session("session-live", bundle={"version": "1.47.20", "agent_hook": compatible})]
            result = self.run_sync(
                rows=rows, root=base, compat_timeout="2",
                agent_session_body=STALLED_AGENT_SESSION,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            warnings = [
                line for line in result.stderr.splitlines()
                if "running-session hook compatibility check" in line
            ]
            self.assertEqual(len(warnings), 1, result.stderr)
            self.assertIn("agent-session list timed out", warnings[0])
            self.assertTrue((base / "home/agent-hook-policy.toml").is_file())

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


# Drives the real main() with every live-write step stubbed to a sentinel
# recorder, so a refusal through the full --apply flow proves the preflight
# ran before the first write to a live home (#615 review).
MAIN_DRIVER = r"""
SYNC_RUNTIME_SURFACES_LIB=1 . "$1"
record() { mkdir -p "$SENTINEL_DIR"; : > "$SENTINEL_DIR/$1"; }
require_commands() { :; }
resolve_source_root() { SOURCE_ROOT="$SOURCE_FIXTURE"; }
resolve_agent_hook_paths() {
  AGENT_HOOK_EXECUTABLE="$EXEC_FIXTURE"
  AGENT_HOOK_CONFIG="$LIVE_HOME/agent-hook-config.toml"
  AGENT_HOOK_POLICY="$LIVE_HOME/agent-hook-policy.toml"
  AGENT_HOOK_STATE_DIR="$LIVE_HOME/agent-hook-state"
}
validate_live_sync_source_root() { :; }
verify_nils_cli_version_alignment() { return 0; }
preflight_codex_notice_setter() { :; }
pull_source() { :; }
check_source_counts() { :; }
preflight_selected_product_activation() { :; }
render_home_prompt_base() { record render-home-prompt-base; }
render_home_prompt_product() { record "render-home-prompt-product-$1"; }
ensure_home_prompt() {
  record "ensure-home-prompt-$1"
  mkdir -p "$LIVE_HOME/home-prompt"
  printf 'published\n' > "$LIVE_HOME/home-prompt/AGENTS.md"
}
render_product() { record "render-product-$1"; }
reset_codex_managed_agents_root() {
  record "reset-codex-$1"
  ln -sfn "$LIVE_HOME/home-prompt/AGENTS.md" "$LIVE_HOME/codex-agents"
  return 0
}
sync_agent_hook_handlers() { record "handlers-$1-args$#"; return 0; }
sync_agent_hook_policy() { record policy-writer; }
prepare_agent_hook_cutover() { record "cutover-prepare-$1"; }
sync_product_activation() { record "activation-$1"; return 0; }
complete_agent_hook_cutover() { record "cutover-complete-$1"; }
install_product() { record "install-$1"; return 0; }
prune_product() { record "prune-$1"; return 0; }
run_verification() { record verification; }
print_summary() { record summary; }
remove_agent_hook_cutover() { record "remove-cutover-$1"; return 0; }
main $DRIVER_ARGS
"""


class FullFlowRefusalTests(unittest.TestCase):
    def live_snapshot(self, live: Path) -> dict[str, str]:
        entries: dict[str, str] = {}
        for path in sorted(live.rglob("*")):
            relative = str(path.relative_to(live))
            if path.is_symlink():
                entries[relative] = "symlink:" + os.readlink(path)
            elif path.is_file():
                entries[relative] = "file:" + hashlib.sha256(path.read_bytes()).hexdigest()
            elif path.is_dir():
                entries[relative] = "dir"
        return entries

    def run_main(
        self,
        *,
        rows: list[dict],
        root: Path,
        driver_args: str,
        trusted_root: str,
        driver: str = MAIN_DRIVER,
    ) -> tuple[subprocess.CompletedProcess[str], Path, Path, dict[str, str]]:
        base = root
        live = base / "live"
        # A previously synced host: prompt, agents symlink and handler dir.
        (live / ".codex" / "handlers").mkdir(parents=True)
        (live / ".codex" / "AGENTS.md").write_text("previous prompt\n", encoding="utf-8")
        os.symlink("../AGENTS.md", live / ".codex/agents")
        (live / ".codex" / "handlers" / "old.py").write_text("# old\n", encoding="utf-8")
        sentinel = base / "sentinels"

        source = base / "source"
        policy_source = source / "core/policies/agent-hook/runtime-kit-v1.toml"
        policy_source.parent.mkdir(parents=True, exist_ok=True)
        policy_source.write_text(POLICY, encoding="utf-8")

        selected = base / "selected"
        write_executable(selected / "agent-hook", LOCAL_HOOK)
        write_executable(selected / "agent-session", FAKE_AGENT_SESSION)

        list_path = base / "session-list.json"
        list_path.write_text(
            json.dumps({"schema_version": "cli.agent-session.list.v1", "ok": True, "data": rows}),
            encoding="utf-8",
        )

        env = os.environ.copy()
        env.update(
            HOME=str(live),
            CODEX_HOME=str(live / ".codex"),
            XDG_CONFIG_HOME=str(base / "config"),
            XDG_DATA_HOME=str(base / "data"),
            XDG_STATE_HOME=str(base / "state"),
            AGENT_RUNTIME_PYTHON=sys.executable,
            AGENT_RUNTIME_TRUSTED_CLI_ROOT=trusted_root,
            SESSION_LIST=str(list_path),
            SENTINEL_DIR=str(sentinel),
            LIVE_HOME=str(live),
            SOURCE_FIXTURE=str(source),
            EXEC_FIXTURE=str(selected / "agent-hook"),
            DRIVER_ARGS=driver_args,
        )
        before = self.live_snapshot(live)
        result = subprocess.run(
            ["bash", "-c", driver, "bash", str(SYNC)],
            env=env, text=True, capture_output=True, check=False, timeout=120,
        )
        return result, live, sentinel, before

    def test_refusal_through_main_leaves_the_live_home_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            refusing = bundle_hook("refusing", base)
            rows = [session("session-old", bundle={"version": "1.47.14", "agent_hook": refusing})]
            result, live, sentinel, before = self.run_main(
                rows=rows, root=base,
                driver_args="--apply --product codex",
                trusted_root=trusted_roots_env(base, with_bundles=True),
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("session-old", result.stderr)
            self.assertIn("refuses the new policy", result.stderr)
            # No live-write step ran: the home prompt, the Codex agents
            # symlink and the handler directory are exactly as before.
            self.assertFalse(sentinel.exists(), result.stdout)
            self.assertEqual(self.live_snapshot(live), before)

    def test_compatible_control_through_main_reaches_the_live_writes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            compatible = bundle_hook("compatible", base)
            rows = [session("session-live", bundle={"version": "1.47.20", "agent_hook": compatible})]
            result, live, sentinel, before = self.run_main(
                rows=rows, root=base,
                driver_args="--apply --product codex",
                trusted_root=trusted_roots_env(base, with_bundles=True),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            recorded = {path.name for path in sentinel.iterdir()}
            self.assertIn("ensure-home-prompt-codex", recorded)
            self.assertIn("policy-writer", recorded)
            self.assertIn("summary", recorded)
            self.assertNotEqual(self.live_snapshot(live), before)

    def test_bundle_errors_are_unknown_in_apply_and_removal(self) -> None:
        # A lossy decode would leave a valid success envelope.
        invalid_output = r"""#!/bin/sh
if [ "$1" = "%s" ]; then
  printf '{"ok":true,"message":"\377"}\n'
else
  echo '{"ok":true}'
fi
"""
        for phase, body in (
            ("exec", "invalid executable format\n"),
            ("validate", invalid_output % "validate"),
            ("dispatch", invalid_output % "dispatch"),
        ):
            for removal in (False, True):
                with self.subTest(phase=phase, removal=removal), tempfile.TemporaryDirectory() as temporary:
                    base = Path(temporary)
                    broken = write_executable(base / "bundles/broken/agent-hook", body)
                    rows = [
                        session("broken", bundle={"version": "1.47.16", "agent_hook": str(broken)}),
                        session("good", bundle={"version": "1.47.20", "agent_hook": bundle_hook("compatible", base)}),
                    ]
                    result, _, sentinel, _ = self.run_main(
                        rows=rows, root=base,
                        driver_args="--apply --product codex" + (" --agent-hook-remove" if removal else ""),
                        trusted_root=trusted_roots_env(base, with_bundles=True),
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("sessions broken bundle 1.47.16 -> unknown", result.stdout)
                    self.assertIn("sessions=2 compatible=1 unknown=1 incompatible=0", result.stdout)
                    self.assertTrue((sentinel / "policy-writer").exists())
                    if removal:
                        self.assertTrue((sentinel / "remove-cutover-codex").exists())

    def test_removal_survives_failure_to_launch_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            # A launcher error cannot reach the embedded Python exception handler.
            driver = MAIN_DRIVER.replace("main $DRIVER_ARGS", "runtime_python() { return 73; }\nmain $DRIVER_ARGS")
            result, live, sentinel, before = self.run_main(
                rows=[], root=Path(temporary), driver_args="--apply --agent-hook-remove --product codex",
                trusted_root="", driver=driver,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("warn:", result.stderr)
            self.assertIn("73", result.stderr)
            self.assertFalse((sentinel / "policy-writer").exists())
            self.assertTrue((sentinel / "remove-cutover-codex").exists())
            self.assertEqual(self.live_snapshot(live), before)

    def test_refusal_through_the_removal_entry_continues_removal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            refusing = bundle_hook("refusing", base)
            rows = [session("session-old", bundle={"version": "1.47.14", "agent_hook": refusing})]
            result, live, sentinel, before = self.run_main(
                rows=rows, root=base,
                driver_args="--apply --agent-hook-remove --product codex",
                trusted_root=trusted_roots_env(base, with_bundles=True),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("session-old", result.stderr)
            self.assertIn("removing the ingress with the current policy", result.stderr)
            recorded = {path.name for path in sentinel.iterdir()}
            # The ingress removal ran; the incompatible publication did not.
            self.assertIn("remove-cutover-codex", recorded)
            self.assertNotIn("policy-writer", recorded)
            # Removal with the current policy leaves the live home as it was.
            self.assertEqual(self.live_snapshot(live), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
