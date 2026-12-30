#!/usr/bin/env python3
"""Executable consumer tests for the coupled agent-hook implementation."""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import shlex
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY = Path(
    os.environ.get(
        "AGENT_HOOK_POLICY",
        REPO_ROOT / "core/policies/agent-hook/runtime-kit-v1.toml",
    )
)
generator_spec = importlib.util.spec_from_file_location(
    "hook_policy_inventory", REPO_ROOT / "scripts/dev/hook_policy_inventory.py"
)
assert generator_spec is not None and generator_spec.loader is not None
hook_inventory = importlib.util.module_from_spec(generator_spec)
generator_spec.loader.exec_module(hook_inventory)
DISPATCH_CASES = REPO_ROOT / "tests/agent-hook/fixtures/dispatcher-cases.json"
LATENCY_BUDGET_MS = 25.0
LATENCY_ABSOLUTE_CEILING_MS = 1000.0
LATENCY_ITERATIONS = 35
LATENCY_HARD_GATE_ENV = "AGENT_HOOK_ENFORCE_LATENCY_BUDGET"


def boolean_environment_value(
    environ: Mapping[str, str], name: str
) -> bool:
    value = environ.get(name)
    if value is None:
        return False
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"", "0", "false", "no", "off"}:
        return False
    raise RuntimeError(
        f"{name} must be a boolean value, got {value!r}"
    )


def latency_budget_is_hard(environ: Mapping[str, str]) -> bool:
    return boolean_environment_value(
        environ, "CI"
    ) or boolean_environment_value(environ, LATENCY_HARD_GATE_ENV)


def latency_gate_exceeded(samples: list[float]) -> tuple[bool, bool]:
    """Return sustained-overhead and absolute-stall gate verdicts."""
    return (
        statistics.median(samples) > LATENCY_BUDGET_MS,
        max(samples) > LATENCY_ABSOLUTE_CEILING_MS,
    )


def default_test_output_root() -> Path:
    command = [
        "agent-out",
        "project",
        "--topic",
        "agent-hook-tests-direct",
        "--repo",
        str(REPO_ROOT),
        "--mkdir",
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"agent-hook test output allocation failed: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or "no stderr"
        raise RuntimeError(
            f"agent-hook test output allocation failed ({result.returncode}): {detail}"
        )
    paths = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(paths) != 1:
        raise RuntimeError(
            "agent-hook test output allocation returned "
            f"{len(paths)} paths; expected exactly one"
        )
    output_root = Path(paths[0]).expanduser()
    if not output_root.is_absolute():
        raise RuntimeError(
            f"agent-hook test output allocation returned a relative path: {output_root}"
        )
    return output_root


def validate_test_output_root(
    output_root: Path, repo_root: Path = REPO_ROOT
) -> Path:
    lexical_repo_root = Path(os.path.abspath(repo_root.expanduser()))
    lexical_output_root = Path(os.path.abspath(output_root.expanduser()))
    try:
        lexical_output_root.relative_to(lexical_repo_root)
    except ValueError:
        pass
    else:
        raise RuntimeError(
            "agent-hook test output root must not use a repository path: "
            f"{lexical_output_root}"
        )

    resolved_output_root = lexical_output_root.resolve()
    try:
        resolved_output_root.relative_to(lexical_repo_root.resolve())
    except ValueError:
        return resolved_output_root
    raise RuntimeError(
        "agent-hook test output root must resolve outside repository: "
        f"{resolved_output_root}"
    )


configured_test_output_root = os.environ.get("AGENT_HOOK_TEST_OUTPUT_ROOT")
if configured_test_output_root:
    candidate_test_output_root = Path(configured_test_output_root).expanduser()
    if not candidate_test_output_root.is_absolute():
        raise RuntimeError(
            "AGENT_HOOK_TEST_OUTPUT_ROOT must be an absolute path: "
            f"{candidate_test_output_root}"
        )
    TEMP_ROOT = validate_test_output_root(candidate_test_output_root)
else:
    TEMP_ROOT = validate_test_output_root(default_test_output_root())


def sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


class AgentHookExecutableContractTests(unittest.TestCase):
    binary: Path

    @classmethod
    def setUpClass(cls) -> None:
        value = os.environ.get("AGENT_HOOK_BIN")
        if not value:
            raise unittest.SkipTest("AGENT_HOOK_BIN is not set")
        cls.binary = Path(value).resolve()
        if not cls.binary.is_file() or not os.access(cls.binary, os.X_OK):
            raise RuntimeError(f"AGENT_HOOK_BIN is not executable: {cls.binary}")
        TEMP_ROOT.mkdir(parents=True, exist_ok=True)

    def test_output_root_is_outside_repository(self) -> None:
        try:
            TEMP_ROOT.relative_to(REPO_ROOT)
        except ValueError:
            return
        self.fail(f"agent-hook test output root is inside repository: {TEMP_ROOT}")

    def test_inside_repository_output_override_fails_before_creation(self) -> None:
        repo_agent_out = REPO_ROOT / "agent-out"
        inside_root = repo_agent_out / "test-agent-hook-inside-override"
        self.assertFalse(repo_agent_out.exists() or repo_agent_out.is_symlink())
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "AgentHookExecutableContractTests.test_output_root_is_outside_repository",
            ],
            cwd=REPO_ROOT,
            env={
                **os.environ,
                "AGENT_HOOK_BIN": str(self.binary),
                "AGENT_HOOK_TEST_OUTPUT_ROOT": str(inside_root),
            },
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "agent-hook test output root must not use a repository path",
            result.stderr,
        )
        self.assertFalse(inside_root.exists())
        self.assertFalse(repo_agent_out.exists() or repo_agent_out.is_symlink())

    def test_lexical_repo_symlink_escape_is_rejected(self) -> None:
        synthetic_root = self.root / "synthetic"
        synthetic_repo = synthetic_root / "repo"
        external_root = synthetic_root / "external-agent-out"
        synthetic_repo.mkdir(parents=True)
        external_root.mkdir()
        repo_agent_out = synthetic_repo / "agent-out"
        repo_agent_out.symlink_to(external_root, target_is_directory=True)
        inside_root = repo_agent_out / "test-agent-hook-symlink-escape"

        with self.assertRaisesRegex(
            RuntimeError,
            "agent-hook test output root must not use a repository path",
        ):
            validate_test_output_root(inside_root, repo_root=synthetic_repo)

        self.assertFalse((external_root / inside_root.name).exists())

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="case-", dir=TEMP_ROOT)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.config_home = self.root / "config"
        self.data_home = self.root / "data"
        self.state_home = self.root / "state"
        self.session_state = self.root / "agent-session"
        for path in (
            self.home,
            self.config_home,
            self.data_home,
            self.state_home,
            self.session_state,
        ):
            path.mkdir(mode=0o700)
        self.config_path = self.config_home / "agent-hook-config.toml"
        self.hook_state = self.state_home / "agent-hook"
        self.hook_state.mkdir(mode=0o700)
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"),
            "XDG_CONFIG_HOME": str(self.config_home),
            "XDG_DATA_HOME": str(self.data_home),
            "XDG_STATE_HOME": str(self.state_home),
            "AGENT_SESSION_STATE_DIR": str(self.session_state),
            "AGENT_SESSION_ID": "fixture-current",
            "AGENT_SESSION_RUNTIME_ID": "incarnation-current",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        current_session = self.session_state / "sessions/fixture-current/session.json"
        current_session.parent.mkdir(parents=True, mode=0o700)
        # Sibling diagnostics read a complete record; this fixture never launches a runtime.
        current_session.write_text(
            json.dumps(
                {
                    "schema_version": "agent-session.session.v1",
                    "id": "fixture-current",
                    "coordination_mode": "enforce",
                    "agent": "codex",
                    "mode": "interactive",
                    "cwd": str(self.root),
                    "tmux_session": "fixture-tmux",
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:00:00Z",
                    "tmux_runtime_never_launched": "incarnation-current",
                    "runtime": {
                        "launch_id": "incarnation-current",
                        "kind": "tmux",
                        "tmux_session": "fixture-tmux",
                        "generation": 1,
                        "started_at": "2026-01-01T00:00:00Z",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        current_session.chmod(0o600)
        for hook_root in (
            self.home / ".codex/hooks",
            self.home / ".claude/hooks",
        ):
            hook_root.mkdir(parents=True)
            coordination = hook_root / "session-coordination-guard.py"
            coordination.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            coordination.chmod(0o700)
        self.write_config(POLICY)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write_config(self, policy_path: Path) -> None:
        digest = sha256_bytes(policy_path.read_bytes())
        content = (
            'schema_version = "agent-hook.config.v1"\n'
            "[policy]\n"
            f'path = {json.dumps(str(policy_path.resolve()))}\n'
            f'digest = "{digest}"\n'
        )
        self.config_path.write_text(content, encoding="utf-8")
        self.config_path.chmod(0o600)

    def write_policy(self, rules: str) -> Path:
        policy = self.root / f"policy-{time.time_ns()}.toml"
        policy.write_text(
            'schema_version = "agent-hook.policy.v1"\n'
            'bundle_id = "runtime-kit-fixture"\n'
            'version = "2026.07.20.1"\n\n'
            + rules.strip()
            + "\n",
            encoding="utf-8",
        )
        policy.chmod(0o600)
        self.write_config(policy)
        return policy

    def run_hook(
        self,
        *args: str,
        payload: dict[str, Any] | None = None,
        check: bool = True,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = [
            str(self.binary),
            "--config",
            str(self.config_path),
            "--state-dir",
            str(self.hook_state),
            *args,
        ]
        result = subprocess.run(
            command,
            input=None if payload is None else json.dumps(payload),
            text=True,
            capture_output=True,
            env=self.env if env is None else env,
            cwd=REPO_ROOT,
            check=False,
        )
        if check and result.returncode != 0:
            self.fail(
                f"agent-hook failed ({result.returncode}): {' '.join(command)}\n"
                f"stdout={result.stdout}\nstderr={result.stderr}"
            )
        return result

    def json_result(self, result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        envelope = json.loads(result.stdout)
        self.assertTrue(envelope["ok"], envelope)
        return envelope["data"]

    def snapshot_tree(
        self, *, excluded_prefixes: tuple[str, ...] = ()
    ) -> dict[str, tuple[int, str]]:
        snapshot: dict[str, tuple[int, str]] = {}
        for path in sorted(self.root.rglob("*")):
            relative = str(path.relative_to(self.root))
            if any(
                relative == prefix or relative.startswith(f"{prefix}/")
                for prefix in excluded_prefixes
            ):
                continue
            if path.is_file():
                snapshot[relative] = (
                    stat.S_IMODE(path.stat().st_mode),
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )
            elif path.is_dir():
                snapshot[relative] = (stat.S_IMODE(path.stat().st_mode), "directory")
        return snapshot

    def test_policy_validates_and_inventory_is_complete(self) -> None:
        validated = self.json_result(self.run_hook("validate", "--format", "json"))
        self.assertEqual(validated["bundle_id"], "runtime-kit")
        expected_ids = {rule["id"] for rule in hook_inventory.load_policy(POLICY)["rules"]}
        self.assertEqual(validated["rule_count"], len(expected_ids))

        inventory = self.json_result(self.run_hook("inventory", "--format", "json"))
        self.assertEqual(inventory["schema_version"], "agent-hook.inventory.v1")
        self.assertEqual(len(inventory["rules"]), len(expected_ids))
        self.assertEqual({rule["id"] for rule in inventory["rules"]}, expected_ids)

    def test_grouped_matchers_select_exact_rules_in_global_shadow(self) -> None:
        fixture = json.loads(DISPATCH_CASES.read_text(encoding="utf-8"))
        self.assertEqual(
            fixture["schema_version"], "agent-runtime-kit.dispatcher-cases.v1"
        )
        for case in fixture["cases"]:
            with self.subTest(product=case["product"], event=case["event"], matcher=case["matcher"]):
                payload: dict[str, Any] = {
                    "hook_event_name": case["event"],
                    "cwd": str(self.root),
                }
                if case["matcher_field"] is not None:
                    payload[case["matcher_field"]] = case["matcher"]
                if case["matcher"] in {"Write", "Edit", "MultiEdit"}:
                    payload["tool_input"] = {"path": str(self.root / "target.txt")}
                elif case["matcher"] == "Bash":
                    payload["tool_input"] = {"command": "git status --short"}
                decision = self.json_result(
                    self.run_hook(
                        "dispatch",
                        "--product",
                        case["product"],
                        "--shadow",
                        "--format",
                        "json",
                        payload=payload,
                    )
                )
                self.assertEqual(decision["action"], "allow", decision)
                expected_ids = hook_inventory.matching_rule_ids(
                    hook_inventory.load_policy(POLICY),
                    case["product"], case["event"], case["matcher"],
                )
                self.assertEqual({row["rule_id"] for row in decision["shadow"]}, expected_ids)
                self.assertEqual(len(decision["shadow"]), len(expected_ids))

        unmatched = self.json_result(
            self.run_hook(
                "dispatch",
                "--product",
                "codex",
                "--shadow",
                "--format",
                "json",
                payload={
                    "hook_event_name": "PreToolUse",
                    "tool_name": "WriteExtra",
                    "cwd": str(self.root),
                },
            )
        )
        self.assertEqual(unmatched.get("shadow", []), [])

    def test_claude_post_compact_is_not_an_admitted_provider_event(self) -> None:
        result = self.run_hook(
            "dispatch", "--product", "claude", "--shadow", "--format", "json",
            payload={"hook_event_name": "PostCompact", "cwd": str(self.root)},
            check=False,
        )
        self.assertEqual(result.returncode, 65)
        envelope = json.loads(result.stdout)
        self.assertFalse(envelope["ok"])
        self.assertEqual(envelope["error"]["code"], "provider-event-unsupported")

    def test_compact_selects_project_reminder_without_startup_healthcheck(self) -> None:
        decision = self.json_result(
            self.run_hook(
                "dispatch", "--product", "codex", "--shadow", "--format", "json",
                payload={
                    "hook_event_name": "SessionStart", "source": "compact",
                    "cwd": str(self.root),
                },
            )
        )
        self.assertEqual(
            {row["rule_id"] for row in decision.get("shadow", [])},
            {"runtime.codex.session-start.project-readback"},
        )

    def test_project_readback_provider_context_preserves_complete_existing_paths(self) -> None:
        self.install_source_handler("codex", "user-prompt-agent-docs.sh")
        self.install_fixture_handler("codex", "session-start-healthcheck", "{}")
        # Exercise long paths, spaces and JSON quoting.
        nested = self.root
        while len(str(nested).encode("utf-8")) < 780:
            nested = nested / ("segment-" + "x" * 80)
        nested.mkdir(parents=True)
        first = nested / 'project "instructions".md'
        second = self.root / "read back.md"
        for path in (first, second):
            path.write_text("synthetic contents must not be injected", encoding="utf-8")
        missing = self.root / "missing.md"
        self.env["AGENT_RUNTIME_PROJECT_READBACK_PATHS"] = json.dumps(
            [str(first), str(missing), "relative.md", str(self.root), str(second)]
        )
        for source in ("startup", "resume", "clear", "compact"):
            with self.subTest(source=source):
                result = self.run_hook(
                    "dispatch", "--product", "codex", "--format", "provider",
                    payload={
                        "hook_event_name": "SessionStart", "source": source,
                        "cwd": str(self.root),
                    },
                )
                output = json.loads(result.stdout)["hookSpecificOutput"]
                self.assertEqual(output["hookEventName"], "SessionStart")
                context = output["additionalContext"]
                self.assertEqual(
                    [json.loads(line[2:]) for line in context.splitlines()[1:]],
                    [str(first), str(second)],
                )
                self.assertNotIn("synthetic contents", context)

    def test_project_readback_is_silent_without_existing_absolute_paths(self) -> None:
        self.install_source_handler("codex", "user-prompt-agent-docs.sh")
        for value in ("", "not-json", "{}", "[]", json.dumps([
            str(self.root / "missing.md"), "relative.md", str(self.root), None,
        ])):
            with self.subTest(value=value):
                result = self.run_hook(
                    "dispatch", "--product", "codex", "--format", "provider",
                    payload={
                        "hook_event_name": "SessionStart", "source": "compact",
                        "cwd": str(self.root),
                    },
                    env={**self.env, "AGENT_RUNTIME_PROJECT_READBACK_PATHS": value},
                )
                self.assertEqual(json.loads(result.stdout), {})

    def install_readback_handlers(self) -> None:
        self.install_source_handler("codex", "user-prompt-agent-docs.sh")
        self.install_fixture_handler("codex", "session-start-healthcheck", "{}")

    def compact_context(self, **overrides: str) -> dict[str, Any]:
        result = self.run_hook(
            "dispatch", "--product", "codex", "--format", "provider",
            payload={
                "hook_event_name": "SessionStart", "source": overrides.pop("source", "compact"),
                "cwd": str(self.root),
            },
            env={**self.env, **overrides},
        )
        return json.loads(result.stdout)

    def test_project_context_file_is_injected_verbatim_once_per_compaction(self) -> None:
        self.install_readback_handlers()
        pointer = self.root / "rules.md"
        pointer.write_text("rules must not be injected", encoding="utf-8")
        card = self.root / "card.md"
        text = "Status card (generated 2026-01-01T00:00:00Z)\nnext: step 2 中文\n[project-card:v1]\n"
        card.write_text(text, encoding="utf-8")
        overrides = {
            "AGENT_RUNTIME_PROJECT_READBACK_PATHS": json.dumps([str(pointer)]),
            "AGENT_RUNTIME_PROJECT_CONTEXT_FILE": str(card),
        }
        for compaction in range(3):
            with self.subTest(compaction=compaction):
                output = self.compact_context(**overrides)["hookSpecificOutput"]
                self.assertEqual(output["hookEventName"], "SessionStart")
                context = output["additionalContext"]
                self.assertTrue(context.startswith("Before continuing, read these project-supplied files:\n"))
                self.assertEqual(context.count("[project-card:v1]"), 1)
                self.assertTrue(context.endswith(text.rstrip("\n")))
                self.assertNotIn("rules must not be injected", context)

    def test_project_context_file_is_compact_only_and_works_without_pointers(self) -> None:
        self.install_readback_handlers()
        card = self.root / "card.md"
        card.write_text("card text [project-card:v1]\n", encoding="utf-8")
        overrides = {"AGENT_RUNTIME_PROJECT_CONTEXT_FILE": str(card)}
        for source in ("startup", "resume", "clear"):
            with self.subTest(source=source):
                self.assertEqual(self.compact_context(source=source, **overrides), {})
        context = self.compact_context(**overrides)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(context, "card text [project-card:v1]")

    def test_invalid_project_context_file_falls_back_to_pointer_only_output(self) -> None:
        self.install_readback_handlers()
        pointer = self.root / "rules.md"
        pointer.write_text("rules", encoding="utf-8")
        readback = json.dumps([str(pointer)])
        real = self.root / "real.md"
        real.write_text("must not appear", encoding="utf-8")
        link = self.root / "link.md"
        link.symlink_to(real)
        oversize = self.root / "oversize.md"
        oversize.write_text("x" * 10241, encoding="utf-8")
        binary = self.root / "binary.md"
        binary.write_bytes(b"\xff\xfe not utf-8")
        empty = self.root / "empty.md"
        empty.write_text("", encoding="utf-8")
        baseline = self.compact_context(AGENT_RUNTIME_PROJECT_READBACK_PATHS=readback)
        self.assertIn(str(pointer), baseline["hookSpecificOutput"]["additionalContext"])
        for name, value in {
            "unset": "", "missing": str(self.root / "missing.md"), "directory": str(self.root),
            "symlink": str(link), "oversize": str(oversize), "invalid-utf8": str(binary),
            "empty": str(empty), "relative": "card.md",
        }.items():
            with self.subTest(case=name):
                self.assertEqual(
                    self.compact_context(
                        AGENT_RUNTIME_PROJECT_READBACK_PATHS=readback,
                        AGENT_RUNTIME_PROJECT_CONTEXT_FILE=value,
                    ),
                    baseline,
                )
                self.assertEqual(
                    self.compact_context(AGENT_RUNTIME_PROJECT_CONTEXT_FILE=value), {}
                )

    def test_shadow_only_writes_dispatch_observation_for_stateful_capabilities(
        self,
    ) -> None:
        agent_session = self.binary.with_name("agent-session")
        diagnose_help = subprocess.run(
            [str(agent_session), "diagnose", "--help"],
            text=True,
            capture_output=True,
            env=self.env,
            cwd=REPO_ROOT,
            check=False,
        )
        observation_supported = diagnose_help.returncode == 0
        if not observation_supported:
            self.assertEqual(
                diagnose_help.returncode,
                64,
                f"stdout={diagnose_help.stdout}\nstderr={diagnose_help.stderr}",
            )
            self.assertEqual(
                diagnose_help.stderr.strip(),
                "error: unrecognized subcommand 'diagnose'",
            )
        before = self.snapshot_tree()
        decision = self.json_result(
            self.run_hook(
                "dispatch",
                "--product",
                "codex",
                "--shadow",
                "--format",
                "json",
                payload={
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "cwd": str(self.root),
                    "tool_input": {"command": "git status --short"},
                },
            )
        )
        full_after = self.snapshot_tree()
        self.assertEqual(decision["action"], "allow")
        expected_ids = hook_inventory.matching_rule_ids(
            hook_inventory.load_policy(POLICY), "codex", "PreToolUse", "Bash"
        )
        self.assertEqual({row["rule_id"] for row in decision["shadow"]}, expected_ids)
        self.assertEqual(len(decision["shadow"]), len(expected_ids))
        if not observation_supported:
            self.assertEqual(full_after, before)
            return

        after = self.snapshot_tree(
            excluded_prefixes=("agent-session/observation",)
        )
        before_without_observation = {
            path: metadata
            for path, metadata in before.items()
            if path != "agent-session/observation"
            and not path.startswith("agent-session/observation/")
        }
        self.assertEqual(after, before_without_observation)
        observation = {
            path: metadata
            for path, metadata in full_after.items()
            if path == "agent-session/observation"
            or path.startswith("agent-session/observation/")
        }
        self.assertEqual(
            set(observation),
            {
                "agent-session/observation",
                "agent-session/observation/spool",
                "agent-session/observation/spool/.lock",
                "agent-session/observation/spool/segment-000000000001.jsonl",
            },
        )
        self.assertEqual(observation["agent-session/observation"], (0o700, "directory"))
        self.assertEqual(
            observation["agent-session/observation/spool"], (0o700, "directory")
        )
        self.assertEqual(
            observation["agent-session/observation/spool/.lock"],
            (0o600, hashlib.sha256(b"").hexdigest()),
        )
        self.assertEqual(
            observation[
                "agent-session/observation/spool/segment-000000000001.jsonl"
            ][0],
            0o600,
        )
        diagnostic = subprocess.run(
            [
                str(agent_session),
                "--state-dir",
                str(self.session_state),
                "diagnose",
                "--format",
                "json",
            ],
            text=True,
            capture_output=True,
            env=self.env,
            cwd=REPO_ROOT,
            check=False,
        )
        self.assertEqual(diagnostic.returncode, 0, diagnostic.stderr)
        bundle = json.loads(diagnostic.stdout)["data"]
        self.assertEqual(bundle["health"], "healthy")
        self.assertEqual(bundle["observation"]["event_count"], 1)
        recent = bundle["observation"]["recent"]
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["component"], "agent-hook")
        self.assertEqual(recent[0]["stage"], "dispatch")
        self.assertEqual(recent[0]["code"], "dispatch-completed")
        self.assertEqual(recent[0]["disposition"], "allow")

    def test_trace_and_output_do_not_retain_private_provider_fields(self) -> None:
        sentinels = [
            "fixture-private-session",
            "fixture-private-mailbox",
            "fixture-private-authorization",
            "fixture-private-token",
            "fixture-private-command-material",
        ]
        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "cwd": str(self.root),
            "session_id": sentinels[0],
            "mailbox": sentinels[1],
            "authorization": sentinels[2],
            "token": sentinels[3],
            "tool_input": {"command": sentinels[4]},
        }
        result = self.run_hook(
            "dispatch",
            "--product",
            "codex",
            "--shadow",
            "--trace",
            "--format",
            "json",
            payload=payload,
        )
        material = result.stdout.encode()
        for path in self.hook_state.rglob("*"):
            if path.is_file():
                material += path.read_bytes()
        for sentinel in sentinels:
            self.assertNotIn(sentinel.encode(), material)

    def test_provider_semantic_conflict_field_is_ignored(self) -> None:
        self.write_policy(
            """
[[rules]]
id = "fixture.semantic-conflict"
products = ["codex", "claude"]
events = ["PreToolUse"]
matcher = "Bash"
priority = 20
mode = "enforce"
failure_posture = "closed"
override_class = "locked"
capability = { id = "agent-session.semantic-conflict.v1", reason_code = "semantic-conflict" }
"""
        )
        decisions = []
        for forged in ("definite", "clear"):
            result = self.json_result(
                self.run_hook(
                    "dispatch",
                    "--product",
                    "codex",
                    "--format",
                    "json",
                    payload={
                        "hook_event_name": "PreToolUse",
                        "tool_name": "Bash",
                        "cwd": str(self.root),
                        "semantic_conflict": forged,
                    },
                )
            )
            decisions.append(
                (
                    result["action"],
                    [(reason["code"], reason["disposition"]) for reason in result["reasons"]],
                )
            )
        self.assertEqual(decisions[0], decisions[1])
        self.assertEqual(decisions[0][0], "warn")

    def test_authenticated_coordination_conflict_blocks_and_incomplete_advises(self) -> None:
        self.env["AGENT_SESSION_COORDINATION_MODE"] = "enforce"
        self.write_policy(
            """
[[rules]]
id = "fixture.semantic-conflict"
products = ["codex", "claude"]
events = ["PreToolUse"]
matcher = "Bash"
priority = 20
mode = "enforce"
failure_posture = "closed"
override_class = "locked"
capability = { id = "agent-session.semantic-conflict.v1", reason_code = "semantic-conflict" }
"""
        )
        self.write_coordination_registry(peer_fresh=True, same_reference=True)
        definite = self.json_result(
            self.run_hook(
                "dispatch",
                "--product",
                "codex",
                "--format",
                "json",
                payload={
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "cwd": str(self.root),
                },
                check=False,
            )
        )
        self.assertEqual(definite["action"], "block")

        self.write_coordination_registry(peer_fresh=False, same_reference=True)
        incomplete = self.json_result(
            self.run_hook(
                "dispatch",
                "--product",
                "codex",
                "--format",
                "json",
                payload={
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "cwd": str(self.root),
                },
            )
        )
        self.assertEqual(incomplete["action"], "warn")

        self.write_coordination_registry(peer_fresh=True, same_reference=False)
        clear = self.json_result(
            self.run_hook(
                "dispatch",
                "--product",
                "claude",
                "--format",
                "json",
                payload={
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "cwd": str(self.root),
                },
            )
        )
        self.assertEqual(clear["action"], "allow")

    def test_remote_ssh_advisory_reaches_provider(self) -> None:
        for product in ("codex", "claude"):
            with self.subTest(product=product):
                self.install_source_handler(product, "hook_common.py")
                self.install_source_handler(product, "remote-ssh-advisory.py")
                self.write_policy(f"""
[[rules]]
id = "fixture.remote-ssh-advisory"
products = ["{product}"]
events = ["PreToolUse"]
matcher = "Bash"
priority = 100
mode = "enforce"
failure_posture = "open"
timeout_posture = "warn"
override_class = "free"
capability = {{ id = "runtime-kit.handler.v1", handler_id = "remote-ssh-advisory" }}
""")
                result = self.run_hook(
                    "dispatch", "--product", product, "--format", "provider",
                    payload={"hook_event_name": "PreToolUse", "tool_name": "Bash",
                             "cwd": str(self.root),
                             "tool_input": {"command": "ssh example.test 'printf hello'"}},
                )
                output = json.loads(result.stdout)["hookSpecificOutput"]
                self.assertIn("remote-cli exec example.test -- printf hello", output.get("additionalContext", ""))
                self.assertNotEqual(output.get("permissionDecision"), "deny")

    def test_tmux_cleanup_guard_reaches_provider(self) -> None:
        fixture = REPO_ROOT / "tests/hooks/fixtures/tmux-cleanup.json"
        reason = json.loads(fixture.read_text(encoding="utf-8"))["reason"]
        # Match the installed runner setting without contacting a session broker.
        policy = self.root / "installed.toml"
        policy.write_bytes(b"python_runner = true\n" + POLICY.read_bytes())
        self.write_config(policy)
        env = {k: v for k, v in self.env.items() if not k.startswith("AGENT_SESSION_")}
        for product in ("codex", "claude"):
            # Exercise the configured kit bundle, including the other Bash guards.
            shutil.copytree(
                REPO_ROOT / "core/hooks/shared", self.home / f".{product}/hooks",
                dirs_exist_ok=True,
            )
            for command, denied in (
                ("tmux kill-server", True),
                ("tmux -L default kill-server", True),
                ("pkill -x tmux", True),
                ("killall tmux", True),
                ("kill $(pgrep -x tmux)", True),
                ("ssh host bash -s <<'EOF'\ntmux kill-server\nEOF", True),
                ("tmux -Lprobe kill-server", False),
                ("tmux -S /tmp/probe.sock kill-server", False),
                ("tmux list-sessions", False),
                ("pkill unrelated", False),
                ("pkill -x tmux-helper", False),
                ("pgrep tmux; kill $(pgrep unrelated)", False),
                ("printf '%s' 'tmux kill-server'", False),
                ("ssh host bash -s <<'EOF'\ntmux -Lprobe kill-server\nEOF", False),
                ("ssh host cat <<'EOF'\ntmux kill-server\nEOF", False),
            ):
                with self.subTest(product=product, command=command):
                    result = self.run_hook(
                        "dispatch", "--product", product, "--format", "provider", env=env,
                        payload={"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                 "cwd": str(self.root), "tool_input": {"command": command}},
                    )
                    response = json.loads(result.stdout or "{}")
                    if denied:
                        self.assertEqual(response.get("decision"), "block", response)
                        self.assertEqual(response["reason"], reason)
                    else:
                        self.assertIsNone(response.get("decision"), response)
                        output = response.get("hookSpecificOutput", {})
                        self.assertNotEqual(output.get("permissionDecision"), "deny", response)

    def test_sensitive_read_guard_reaches_provider(self) -> None:
        for product in ("codex", "claude"):
            self.install_source_handler(product, "hook_common.py")
            self.install_source_handler(product, "block-sensitive-file-reads.py")
            self.write_policy(f"""
[[rules]]
id = "fixture.block-sensitive-file-reads"
products = ["{product}"]
events = ["PreToolUse"]
matcher = "Bash"
priority = 100
mode = "enforce"
failure_posture = "closed"
timeout_posture = "closed"
override_class = "locked"
capability = {{ id = "runtime-kit.handler.v1", handler_id = "block-sensitive-file-reads" }}
""")
            for command, denied in (
                ("env | grep '^DEMO_'", True),
                ("cat sample.env", True),
                ("docker compose exec app env", True),
                ("docker compose exec app printenv", True),
                ("docker compose -f demo.yaml exec -T --index 2 app env", True),
                ("docker compose config", True),
                ("docker compose config --environment", True),
                ("docker compose config --variables --services", True),
                ("docker compose config --quiet=false", True),
                ("docker compose config -- --services", True),
                ("ssh host env", True),
                ("ssh host printenv", True),
                ("ssh -p 2222 host 'env | grep DEMO'", True),
                ("docker exec sample cat /proc/123/environ", True),
                ("docker exec sample sh -c 'tr N Z < /proc/self/environ'", True),
                ("ssh host bash -s <<'EOF'\ndocker inspect sample\nEOF", True),
                ("ssh -T host 'bash -s' <<EOF\ndocker inspect sample\nEOF", True),
                ("ssh host <<'EOF'\ndocker inspect sample\nEOF", True),
                ("timeout 9 ssh host bash -s <<'EOF'\ndocker inspect sample\nEOF", True),
                ("ssh $OPTIONS host <<'EOF'\ndocker inspect sample\nEOF", True),
                ("< /proc/self/environ", True),
                ("env | cut -d= -f1", False),
                ("grep -c DEMO sample.env", False),
                ("docker compose ps", False),
                ("docker compose exec app date", False),
                ("docker compose exec app env MODE=test date", False),
                ("docker compose config --services", False),
                ("docker compose config --quiet", False),
                ("docker compose config -q", False),
                ("docker compose config --help", False),
                ("ssh host date", False),
                ("ssh host printenv PATH", False),
                ("ssh host 'env | cut -d= -f1'", False),
                ("ssh host cat <<'EOF'\ndocker inspect sample\nEOF", False),
                ("ssh host bash -c cat <<'EOF'\ndocker inspect sample\nEOF", False),
                ("ssh host bash -s 3<<'EOF'\ndocker inspect sample\nEOF", False),
                ("ssh host bash -s <<'EOF'\ndocker ps\nEOF", False),
                ("ssh host <<'EOF'\ndocker ps\nEOF", False),
                ("timeout 9 ssh host cat <<'EOF'\ndocker inspect sample\nEOF", False),
                ("ssh $HOST cat <<'EOF'\ndocker inspect sample\nEOF", False),
                ("docker exec sample cat /etc/os-release", False),
                ("docker exec sample echo /proc/123/environ", False),
            ):
                with self.subTest(product=product, command=command):
                    result = self.run_hook(
                        "dispatch", "--product", product, "--format", "provider",
                        payload={"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                 "cwd": str(self.root), "tool_input": {"command": command}},
                    )
                    decision = json.loads(result.stdout or "{}").get("decision")
                    self.assertEqual(decision, "block" if denied else None, result.stdout)

    def test_sensitive_read_guard_blocks_when_it_times_out(self) -> None:
        blocks = POLICY.read_text().split("[[rules]]")
        for product in ("codex", "claude"):
            with self.subTest(product=product):
                rule_id = f"runtime.{product}.pre-tool-use.bash.block-sensitive-file-reads"
                self.write_policy("[[rules]]" + next(block for block in blocks if f'id = "{rule_id}"' in block))
                self.install_source_handler(product, "block-sensitive-file-reads.py")
                hooks = self.root / "codex-home/hooks" if product == "codex" else self.home / ".claude/hooks"
                for delay, expected in ((0, None), (5, "deny")):
                    body = f"#!/usr/bin/env python3\nimport sys, time\nsys.stdin.buffer.read()\ntime.sleep({delay})\n"
                    (hooks / "block-sensitive-file-reads.py").write_text(body, encoding="utf-8")
                    result = self.run_hook(
                        "dispatch", "--product", product, "--format", "provider",
                        payload={"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                 "cwd": str(self.root), "tool_input": {"command": "echo ok"}},
                        env={**self.env, "AGENT_HOOK_HANDLER_TIMEOUT_MS": "1000"},
                    )
                    output = json.loads(result.stdout or "{}").get("hookSpecificOutput", {})
                    self.assertEqual(output.get("permissionDecision"), expected, result.stdout)

    def test_foreground_bash_limit_reaches_provider(self) -> None:
        # Claude-only registration (kit#486): the hook reads the Claude Bash
        # timeout and run_in_background fields. agent-hook must admit the
        # compiled handler id (v1.46.14+) and render the script's block
        # decision through the provider ingress; an ordinary call still
        # passes.
        product = "claude"
        self.install_source_handler(product, "hook_common.py")
        self.install_source_handler(product, "foreground-bash-limit.py")
        self.write_policy("""
[[rules]]
id = "fixture.foreground-bash-limit"
products = ["claude"]
events = ["PreToolUse"]
matcher = "Bash"
priority = 100
mode = "enforce"
failure_posture = "warn"
timeout_posture = "warn"
override_class = "downgrade-only"
capability = { id = "runtime-kit.handler.v1", handler_id = "foreground-bash-limit" }
""")
        denied = self.run_hook(
            "dispatch", "--product", product, "--format", "provider",
            payload={"hook_event_name": "PreToolUse", "tool_name": "Bash",
                     "cwd": str(self.root),
                     "tool_input": {"command": "pytest -q", "timeout": 600000}},
        )
        # The runtime-kit handler block reaches the provider as the handler's
        # own block envelope, the same contract block-direct-git-commit uses.
        denied_output = json.loads(denied.stdout)
        self.assertEqual(denied_output.get("decision"), "block")
        reason = denied_output.get("reason", "")
        self.assertIn("Foreground limit is 3 min", reason)
        self.assertIn("run_in_background: true", reason)
        allowed = self.run_hook(
            "dispatch", "--product", product, "--format", "provider",
            payload={"hook_event_name": "PreToolUse", "tool_name": "Bash",
                     "cwd": str(self.root),
                     "tool_input": {"command": "pytest -q", "timeout": 120000}},
        )
        allowed_output = json.loads(allowed.stdout)
        self.assertNotEqual(allowed_output.get("decision"), "block")

    def test_claude_permission_denied_helper_failures_warn(self) -> None:
        helper_dir = self.root / "helper-bin"
        helper_dir.mkdir(mode=0o700)
        helper = helper_dir / "agent-session"
        env = {**self.env, "PATH": str(helper_dir) + os.pathsep + os.defpath, "AGENT_SESSION_BIN": str(helper),
               "AGENT_HOOK_HANDLER_TIMEOUT_MS": "100"}
        payload = {"hook_event_name": "PermissionDenied", "cwd": str(REPO_ROOT),
                   "session_id": "fixture-current", "tool_name": "Bash", "tool_use_id": "fixture-tool"}
        for case, script in (("missing", None), ("old", "exit 64"),
                             ("timeout", "exec /bin/sleep 2")):
            with self.subTest(case=case):
                if script is not None:
                    helper.write_text("#!/bin/sh\n" + script + "\n")
                    helper.chmod(0o700)
                result = self.run_hook("dispatch", "--product", "claude", "--format", "provider",
                                       payload=payload, env=env)
                output = json.loads(result.stdout)
                self.assertNotEqual(output.get("continue"), False, output)
                self.assertTrue(output.get("systemMessage") or output.get("hookSpecificOutput"), output)

    def test_claude_observation_activity_helper_failures_warn(self) -> None:
        helper_dir = self.root / "observation-helper-bin"
        helper_dir.mkdir(mode=0o700)
        helper = helper_dir / "agent-session"
        env = {**self.env, "PATH": str(helper_dir) + os.pathsep + os.defpath,
               "AGENT_SESSION_BIN": str(helper), "AGENT_HOOK_HANDLER_TIMEOUT_MS": "100"}
        events = (("Notification", "notification", {"notification_type": "idle_prompt"}),
                  ("Interrupt", "interrupt", {"source": "user", "reason": "permission_denied"}),
                  ("PermissionRequest", "permission-request", {"tool_name": "Bash"}),
                  ("PreToolUse", "pre-tool-use.ask-user-question", {"tool_name": "AskUserQuestion"}),
                  ("PostToolUse", "post-tool.ask-user-question", {"tool_name": "AskUserQuestion"}),
                  ("PostToolUseFailure", "post-tool.ask-user-question", {"tool_name": "AskUserQuestion"}))
        blocks = POLICY.read_text().split("[[rules]]")
        for event, name, fields in events:
            rule_id = f"coord.claude.{name}.activity"
            block = next(block for block in blocks if f'id = "{rule_id}"' in block)
            self.write_policy("[[rules]]" + block)
            for case, script in (("missing", None), ("old", "exit 64"),
                                 ("timeout", "exec /bin/sleep 2")):
                with self.subTest(event=event, case=case):
                    helper.unlink(missing_ok=True)
                    if script is not None:
                        helper.write_text("#!/bin/sh\n" + script + "\n")
                        helper.chmod(0o700)
                    payload = {"hook_event_name": event, "cwd": str(REPO_ROOT),
                               "session_id": "fixture-current", "tool_use_id": "fixture-tool", **fields}
                    result = self.run_hook("dispatch", "--product", "claude", "--format", "provider",
                                           payload=payload, env=env)
                    output = json.loads(result.stdout)
                    self.assertNotEqual(output.get("continue"), False, output)
                    self.assertNotEqual(output.get("decision"), "block", output)
                    self.assertNotEqual(output.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", output)
                    self.assertNotEqual(output.get("hookSpecificOutput", {}).get("decision", {}).get("behavior"), "deny", output)
                    self.assertTrue(output.get("systemMessage") or output.get("hookSpecificOutput", {}).get("additionalContext"), output)

    def test_runtime_handler_capability_is_bounded_to_owned_roots(self) -> None:
        cases = {
            "block-direct-git-commit": (
                '{"decision":"block","reason":"fixture-block"}',
                "block",
            ),
            "session-start-healthcheck": (
                '{"hookSpecificOutput":{"additionalContext":"fixture-context"}}',
                "context",
            ),
            "finish-line-record": (
                '{"hookSpecificOutput":{"updatedInput":"fixture-replacement"}}',
                "transform",
            ),
        }
        for product in ("codex", "claude"):
            for handler, (output, expected) in cases.items():
                with self.subTest(product=product, handler=handler):
                    self.install_fixture_handler(product, handler, output)
                    self.write_policy(
                        f"""
[[rules]]
id = "fixture.{handler}"
products = ["{product}"]
events = ["PreToolUse"]
matcher = "Bash"
priority = 100
mode = "enforce"
failure_posture = "closed"
override_class = "locked"
capability = {{ id = "runtime-kit.handler.v1", handler_id = "{handler}" }}
"""
                    )
                    result = self.run_hook(
                        "dispatch",
                        "--product",
                        product,
                        "--format",
                        "json",
                        payload={
                            "hook_event_name": "PreToolUse",
                            "tool_name": "Bash",
                            "cwd": str(self.root),
                        },
                        check=expected != "block",
                    )
                    decision = self.json_result(result)
                    self.assertEqual(decision["action"], expected)

        self.write_policy(
            """
[[rules]]
id = "fixture.missing-handler"
products = ["codex"]
events = ["PreToolUse"]
matcher = "Bash"
priority = 100
mode = "enforce"
failure_posture = "closed"
override_class = "locked"
capability = { id = "runtime-kit.handler.v1", handler_id = "mcp-secret-scan" }
"""
        )
        missing = self.json_result(
            self.run_hook(
                "dispatch",
                "--product",
                "codex",
                "--format",
                "json",
                payload={
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "cwd": str(self.root),
                },
                check=False,
            )
        )
        self.assertEqual(missing["action"], "block")
        self.assertIn("capability-failure-closed", missing["reasons"][0]["code"])

    def test_owner_liveness_is_conservative_and_uses_five_minute_legacy_ttl(self) -> None:
        self.env["AGENT_SESSION_COORDINATION_MODE"] = "enforce"
        self.write_policy(
            """
[[rules]]
id = "fixture.owner-liveness"
products = ["codex", "claude"]
events = ["PreToolUse"]
matcher = "Bash"
priority = 30
mode = "enforce"
failure_posture = "closed"
override_class = "locked"
capability = { id = "agent-session.owner-liveness.v1", reason_code = "foreign-writer-liveness", legacy_ttl_seconds = 300 }

[[rules]]
id = "fixture.coordination"
products = ["codex", "claude"]
events = ["PreToolUse"]
matcher = "Bash"
priority = 40
mode = "enforce"
failure_posture = "closed"
override_class = "locked"
capability = { id = "agent-session.coordination.v1", reason_code = "coordination" }
"""
        )
        checkout = self.root / "checkout"
        checkout.mkdir()
        subprocess.run(
            ["git", "init", "--quiet", str(checkout)],
            check=True,
            capture_output=True,
            text=True,
        )

        cases = [
            ("active", False, "block"),
            ("stale", False, "allow"),
            ("orphaned", False, "warn"),
            ("stale", True, "block"),
            ("orphaned", True, "block"),
        ]
        for broker_state, dirty, expected in cases:
            with self.subTest(broker_state=broker_state, dirty=dirty):
                dirty_path = checkout / "dirty.txt"
                if dirty:
                    dirty_path.write_text("dirty\n", encoding="utf-8")
                else:
                    dirty_path.unlink(missing_ok=True)
                self.write_owner_registry(checkout, broker_state=broker_state)
                decision = self.json_result(
                    self.run_hook(
                        "dispatch",
                        "--product",
                        "codex",
                        "--format",
                        "json",
                        payload={
                            "hook_event_name": "PreToolUse",
                            "tool_name": "Bash",
                            "cwd": str(checkout),
                        },
                        check=expected != "block",
                    )
                )
                self.assertEqual(decision["action"], expected)

        unknown = self.json_result(
            self.run_hook(
                "dispatch",
                "--product",
                "codex",
                "--format",
                "json",
                payload={"hook_event_name": "PreToolUse", "tool_name": "Bash"},
                check=False,
            )
        )
        self.assertEqual(unknown["action"], "block")

    def test_unmanaged_shells_bypass_foreign_owner_for_codex_and_claude(self) -> None:
        self.write_policy(
            """
[[rules]]
id = "fixture.semantic-conflict"
products = ["codex", "claude"]
events = ["PreToolUse"]
matcher = "Bash"
priority = 20
mode = "enforce"
failure_posture = "closed"
override_class = "locked"
capability = { id = "agent-session.semantic-conflict.v1", reason_code = "semantic-conflict" }

[[rules]]
id = "fixture.owner-liveness"
products = ["codex", "claude"]
events = ["PreToolUse"]
matcher = "Bash"
priority = 30
mode = "enforce"
failure_posture = "closed"
override_class = "locked"
capability = { id = "agent-session.owner-liveness.v1", reason_code = "foreign-writer-liveness", legacy_ttl_seconds = 300 }
"""
        )
        checkout = self.root / "unmanaged-checkout"
        checkout.mkdir()
        subprocess.run(
            ["git", "init", "--quiet", str(checkout)],
            check=True,
            capture_output=True,
            text=True,
        )
        default_session_state = self.state_home / "agent-session"
        self.write_owner_registry(
            checkout,
            broker_state="active",
            state_root=default_session_state,
        )
        unmanaged_env = {
            name: value
            for name, value in self.env.items()
            if not name.startswith("AGENT_SESSION_")
        }
        unmanaged_env["AGENT_SESSION_BIN"] = "/nonexistent/agent-session"

        for product in ("codex", "claude"):
            with self.subTest(product=product):
                decision = self.json_result(
                    self.run_hook(
                        "dispatch",
                        "--product",
                        product,
                        "--format",
                        "json",
                        payload={
                            "hook_event_name": "PreToolUse",
                            "tool_name": "Bash",
                            "cwd": str(checkout),
                            "tool_input": {"command": "pwd"},
                        },
                        env=unmanaged_env,
                    )
                )
                self.assertEqual(decision["action"], "allow")
                self.assertEqual(
                    [reason["code"] for reason in decision["reasons"]],
                    ["coordination-unmanaged", "coordination-unmanaged"],
                )

    def measure_dispatch_latency_ms(self, payload: dict[str, Any]) -> list[float]:
        samples: list[float] = []
        for _ in range(LATENCY_ITERATIONS):
            started = time.perf_counter()
            self.run_hook(
                "dispatch",
                "--product",
                "codex",
                "--shadow",
                "--trace",
                "--format",
                "json",
                payload=payload,
            )
            samples.append((time.perf_counter() - started) * 1000)
        return samples

    def test_shadow_trace_latency_budget(self) -> None:
        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "cwd": str(self.root),
            "tool_input": {"command": "git status --short"},
        }
        for _ in range(5):
            self.run_hook(
                "dispatch",
                "--product",
                "codex",
                "--shadow",
                "--trace",
                "--format",
                "json",
                payload=payload,
            )
        # A shared runner can stall one or two subprocesses for tens of
        # milliseconds under unrelated host load. That noise dominates p95 in
        # a 35-sample batch even when dispatch overhead remains stable. Gate on
        # the median to detect a shifted distribution, retain p95 as diagnostic
        # evidence, and keep a generous absolute ceiling for a genuine stall.
        samples = self.measure_dispatch_latency_ms(payload)
        ordered = sorted(samples)
        p50 = statistics.median(samples)
        p95 = ordered[int(0.95 * len(ordered))]
        maximum = max(samples)
        hard_gate = latency_budget_is_hard(os.environ)
        budget_exceeded, ceiling_exceeded = latency_gate_exceeded(samples)
        exceeded = budget_exceeded or ceiling_exceeded
        report = {
            "schema_version": "agent-runtime-kit.agent-hook-latency.v2",
            "iterations": len(samples),
            "min_ms": round(min(samples), 3),
            "p50_ms": round(p50, 3),
            "p95_ms": round(p95, 3),
            "max_ms": round(maximum, 3),
            "gate_statistic": "p50",
            "budget_ms": LATENCY_BUDGET_MS,
            "absolute_ceiling_ms": LATENCY_ABSOLUTE_CEILING_MS,
            "product": "codex",
            "event": "PreToolUse",
            "matcher": "Bash",
            "mode": "shadow",
            "trace": True,
            "enforcement": "hard" if hard_gate else "advisory",
            "budget_exceeded": budget_exceeded,
            "ceiling_exceeded": ceiling_exceeded,
            "exceeded": exceeded,
        }
        if report_path := os.environ.get("AGENT_HOOK_LATENCY_REPORT"):
            destination = Path(report_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        if exceeded and hard_gate:
            self.fail(report)
        if exceeded:
            print(
                "warning: uncontrolled-host agent-hook latency budget "
                f"exceeded: {json.dumps(report, sort_keys=True)}",
                file=sys.stderr,
            )

    def test_latency_budget_hard_gate_is_ci_or_explicit(self) -> None:
        self.assertFalse(latency_budget_is_hard({}))
        self.assertFalse(latency_budget_is_hard({"CI": "false"}))
        self.assertTrue(latency_budget_is_hard({"CI": "true"}))
        self.assertTrue(
            latency_budget_is_hard({LATENCY_HARD_GATE_ENV: "1"})
        )
        with self.assertRaisesRegex(
            RuntimeError, LATENCY_HARD_GATE_ENV
        ):
            latency_budget_is_hard({LATENCY_HARD_GATE_ENV: "sometimes"})

    def test_latency_gate_separates_sustained_overhead_from_scheduler_spikes(
        self,
    ) -> None:
        scheduler_noise = [4.0] * 33 + [70.0, 95.0]
        self.assertEqual(
            latency_gate_exceeded(scheduler_noise),
            (False, False),
        )

        sustained_regression = [30.0] * LATENCY_ITERATIONS
        self.assertEqual(
            latency_gate_exceeded(sustained_regression),
            (True, False),
        )

        stalled_dispatch = [4.0] * (LATENCY_ITERATIONS - 1) + [1001.0]
        self.assertEqual(
            latency_gate_exceeded(stalled_dispatch),
            (False, True),
        )

    def install_fixture_handler(self, product: str, handler: str, output: str) -> None:
        if product == "codex":
            root = self.root / "codex-home/hooks"
            self.env["CODEX_HOME"] = str(self.root / "codex-home")
        else:
            root = self.home / ".claude/hooks"
        root.mkdir(parents=True, exist_ok=True)
        suffix = ".sh" if handler == "session-start-healthcheck" else ".py"
        path = root / f"{handler}{suffix}"
        if suffix == ".sh":
            content = f"#!/usr/bin/env bash\nprintf '%s\\n' {json.dumps(output)}\n"
        else:
            content = (
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "_ = sys.stdin.buffer.read()\n"
                f"print({output!r})\n"
            )
        path.write_text(content, encoding="utf-8")
        path.chmod(0o700)

    def install_source_handler(self, product: str, filename: str) -> None:
        if product == "codex":
            root = self.root / "codex-home/hooks"
            self.env["CODEX_HOME"] = str(self.root / "codex-home")
        else:
            root = self.home / ".claude/hooks"
        root.mkdir(parents=True, exist_ok=True)
        source = REPO_ROOT / "core/hooks/shared" / filename
        target = root / filename
        shutil.copyfile(source, target)
        target.chmod(0o700)

    def write_coordination_registry(
        self, *, peer_fresh: bool, same_reference: bool
    ) -> None:
        now = datetime.now(UTC)
        now_epoch = int(now.timestamp())
        expires = now + timedelta(minutes=5)
        provider = {"kind": "issue", "repository": "graysurf/agent-runtime-kit", "number": 686}
        peer_provider = (
            provider
            if same_reference
            else {"kind": "issue", "repository": "example/other", "number": 999}
        )

        def broker(session: str, incarnation: str, heartbeat: int) -> dict[str, Any]:
            heartbeat_path = (
                self.session_state
                / "sessions"
                / session
                / "coordination/heartbeat"
            )
            heartbeat_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            heartbeat_path.write_text(
                f"{incarnation}:{heartbeat}\n", encoding="utf-8"
            )
            heartbeat_path.chmod(0o600)
            return {
                "session_id": session,
                "incarnation": incarnation,
                "capability_digest": sha256_bytes(f"{session}-capability".encode()),
                "generation": 1,
                "state": "ready",
                "heartbeat_at": now.isoformat().replace("+00:00", "Z"),
                "heartbeat_epoch": heartbeat,
                "coordination_mode": "enforce",
                "runtime_identity_digest": sha256_bytes(f"{session}-runtime".encode()),
            }

        def claim(
            session: str, incarnation: str, reference: dict[str, Any]
        ) -> dict[str, Any]:
            return {
                "schema_version": "agent-session.work-context.v1",
                "session_id": session,
                "session_incarnation": incarnation,
                "claim_id": f"claim-{session}",
                "revision": 1,
                "state": "active",
                "intent": "project-dev",
                "tier": "program/dispatch",
                "repositories": [reference["repository"]],
                "worktrees": [],
                "provider_refs": [reference],
                "plan_refs": [],
                "scopes": [],
                "summary": "fixture",
                "updated_at": now.isoformat().replace("+00:00", "Z"),
                "expires_at": expires.isoformat().replace("+00:00", "Z"),
                "expires_at_epoch": int(expires.timestamp()),
            }

        registry = {
            "schema_version": "agent-session.coordination-registry.v1",
            "fingerprint_epoch": 1,
            "fingerprint_key": "fixture-fingerprint-key-32-bytes-minimum",
            "brokers": {
                "fixture-current": broker(
                    "fixture-current", "incarnation-current", now_epoch
                ),
                "fixture-peer": broker(
                    "fixture-peer",
                    "incarnation-peer",
                    now_epoch if peer_fresh else now_epoch - 300,
                ),
            },
            "claims": [
                claim("fixture-current", "incarnation-current", provider),
                claim("fixture-peer", "incarnation-peer", peer_provider),
            ],
            "operations": [],
            "completion_events": [],
            "messages": [],
            "cursors": {},
            "receipts": {},
            "notifications": {},
        }
        target = self.session_state / "coordination/registry.json"
        target.parent.mkdir(mode=0o700, exist_ok=True)
        target.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
        target.chmod(0o600)

    def write_owner_registry(
        self,
        checkout: Path,
        *,
        broker_state: str,
        state_root: Path | None = None,
    ) -> None:
        state_root = self.session_state if state_root is None else state_root
        now = datetime.now(UTC)
        now_epoch = int(now.timestamp())
        expires = now + timedelta(minutes=5)
        key = b"fixture-fingerprint-key-32-bytes-minimum"
        digest = hmac.new(key, os.fsencode(checkout.resolve()), hashlib.sha256).hexdigest()
        fingerprint = f"hmac-sha256:1:{digest}"
        brokers: dict[str, Any] = {}
        if broker_state != "orphaned":
            heartbeat = now_epoch if broker_state == "active" else now_epoch - 300
            brokers["fixture-peer"] = {
                "session_id": "fixture-peer",
                "incarnation": "incarnation-peer",
                "capability_digest": sha256_bytes(b"peer-capability"),
                "generation": 1,
                "state": "ready",
                "heartbeat_at": now.isoformat().replace("+00:00", "Z"),
                "heartbeat_epoch": heartbeat,
                "coordination_mode": "enforce",
                "runtime_identity_digest": sha256_bytes(b"peer-runtime"),
            }
            heartbeat_path = (
                state_root
                / "sessions/fixture-peer/coordination/heartbeat"
            )
            heartbeat_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            heartbeat_path.write_text(
                f"incarnation-peer:{heartbeat}\n", encoding="utf-8"
            )
            heartbeat_path.chmod(0o600)
        claim = {
            "schema_version": "agent-session.work-context.v1",
            "session_id": "fixture-peer",
            "session_incarnation": "incarnation-peer",
            "claim_id": "claim-fixture-peer",
            "revision": 1,
            "state": "active",
            "intent": "project-dev",
            "tier": "program/dispatch",
            "repositories": ["graysurf/agent-runtime-kit"],
            "worktrees": [fingerprint],
            "provider_refs": [],
            "plan_refs": [],
            "scopes": [],
            "summary": "fixture",
            "updated_at": now.isoformat().replace("+00:00", "Z"),
            "expires_at": expires.isoformat().replace("+00:00", "Z"),
            "expires_at_epoch": int(expires.timestamp()),
        }
        registry = {
            "schema_version": "agent-session.coordination-registry.v1",
            "fingerprint_epoch": 1,
            "fingerprint_key": key.decode(),
            "brokers": brokers,
            "claims": [claim],
            "operations": [],
            "completion_events": [],
            "messages": [],
            "cursors": {},
            "receipts": {},
            "notifications": {},
        }
        target = state_root / "coordination/registry.json"
        target.parent.mkdir(mode=0o700, exist_ok=True)
        target.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
        target.chmod(0o600)


if __name__ == "__main__":
    unittest.main()
