#!/usr/bin/env python3
"""Exercise a real fast-forward while sync is running."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class SyncPullReload(unittest.TestCase):
    def test_product_selection_before_sync(self):
        for script, group in (("sync-runtime-surfaces.sh", "both"),
                              ("sync-private-skills.sh", "all")):
            command = ["bash", str(ROOT / "scripts" / script)]
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                env = dict(os.environ, HOME=tmp, CODEX_HOME=tmp + "/codex",
                           CLAUDE_CONFIG_DIR=tmp + "/claude")
                help_text = subprocess.check_output(command + ["--help"], env=env, text=True)
                self.assertIn(f"--product codex|claude|{group}", help_text)
                for args in (["--product", "unknown"], ["--product=unknown"]):
                    result = subprocess.run(command + ["--apply", *args], env=env,
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("invalid --product value", result.stderr)
                    self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_pull_reload_and_noop(self):
        for change in ("script", "helper", "deleted-helper", "none"):
            with self.subTest(change=change):
                self.run_pull_case(change)

    def run_pull_case(self, change):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = os.environ.copy()
            env.update(HOME=str(root), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                       GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

            upstream = root / "upstream"
            upstream.mkdir()
            git(upstream, "init", "-q")
            (upstream / "scripts/lib").mkdir(parents=True)
            script = (ROOT / "scripts/sync-runtime-surfaces.sh").read_text()
            script = script.replace("parse_args() {", "original_parse_args() {", 1)
            overrides = '''\nparse_args() { printf '%s\\0' "$@" >> "$ARGS"; original_parse_args "$@"; }\nrequire_runtime_python() { :; }\nresolve_agent_hook_paths() { AGENT_HOOK_EXECUTABLE=git; }\nvalidate_live_sync_source_root() { :; }\nverify_nils_cli_version_alignment() { :; }\nrequire_commands() { :; }\nread_codex_plugin_list() { CODEX_PREFLIGHT_MARKETPLACE=codex-kit; CODEX_PLUGIN_LIST_JSON="{}"; }\ncheck_source_counts() { printf '%s\\n' "$STEP" >> "$MARKER"; exit 0; }\n'''
            script = script.replace('if [ "${SYNC_RUNTIME_SURFACES_LIB:-0}" != "1" ]; then',
                                    overrides + 'if [ "${SYNC_RUNTIME_SURFACES_LIB:-0}" != "1" ]; then')
            target = upstream / "scripts/sync-runtime-surfaces.sh"
            target.write_text(script)
            (upstream / "scripts/lib/runtime-python.sh").write_text("STEP=old\n")
            git(upstream, "add", ".")
            git(upstream, "commit", "-qm", "initial")
            checkout = root / "checkout"
            git(root, "clone", "-q", str(upstream), str(checkout))
            if change == "script":
                target.write_text(script.replace('"$STEP" >> "$MARKER"', '"new" >> "$MARKER"'))
            elif change == "helper":
                (upstream / "scripts/lib/runtime-python.sh").write_text("STEP=new\n")
            elif change == "deleted-helper":
                target.write_text(script.replace('. "$SCRIPT_DIR/lib/runtime-python.sh"', 'STEP=new')
                                  .replace(' "$SCRIPT_DIR/lib/runtime-python.sh"', ''))
                git(upstream, "rm", "scripts/lib/runtime-python.sh")
            if change != "none":
                git(upstream, "add", ".")
                git(upstream, "commit", "-qm", "update")
            marker = root / "marker"
            env["MARKER"] = str(marker)
            args_log = root / "args"
            env["ARGS"] = str(args_log)
            args = ["--apply", "--product", "codex", "--", "", "value with spaces"]
            result = subprocess.run(["bash", str(checkout / "scripts/sync-runtime-surfaces.sh"),
                                     *args], env=env,
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(marker.read_text().splitlines(), ["old" if change == "none" else "new"])
            self.assertEqual(args_log.read_bytes().split(b"\0")[:-1],
                             [arg.encode() for arg in args] * (1 if change == "none" else 2))
            self.assertEqual(result.stdout.count("sync script changed during pull; restarting"),
                             0 if change == "none" else 1)

    def test_codex_timeout_before_pull(self):
        self.run_codex_pull_case("timeout")

    def test_missing_snapshot_timeout_before_pull(self):
        self.run_codex_pull_case("missing")

    def test_codex_listing_reused_after_restart(self):
        self.run_codex_pull_case("restart")

    def test_codex_listing_error_before_pull(self):
        self.run_codex_pull_case("error")

    def run_codex_pull_case(self, scenario):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            home.mkdir()
            env = dict(HOME=str(home), PATH=f"{root}:{os.environ['PATH']}",
                       GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                       GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")

            def git(cwd, *args):
                return subprocess.check_output(["git", *args], cwd=cwd, env=env, text=True).strip()

            calls = root / "calls"
            # A listing from the invoking environment cannot authorize this run.
            env.update(CALLS=str(calls), SCENARIO=scenario, CODEX_PLUGIN_LIST_JSON='{"installed":[]}')
            stub = root / "codex"
            stub.write_text("""#!/bin/sh
case "$*" in
    *--help) exit 0 ;;
    "plugin marketplace list --json") echo '{"marketplaces":[]}' ;;
    *"plugin list --json")
        echo "$*" >> "$CALLS"
        case "$SCENARIO:$*" in
            missing:-c*) exec sleep 15 ;;
            missing:*) exit 1 ;;
            restart:*)
                [ "$(wc -l < "$CALLS")" -eq 1 ] || exec sleep 15
                echo '{"installed":[{"pluginId":"fixture@codex-kit"}]}' ;;
            error:*) echo "unsupported feature" >&2; exit 1 ;;
            *) exec sleep 15 ;;
        esac ;;
    *) exit 1 ;;
esac
""")
            stub.chmod(0o755)
            upstream = root / "upstream"
            shutil.copytree(ROOT / "scripts/lib", upstream / "scripts/lib")
            shutil.copytree(ROOT / "core/hooks/shared", upstream / "core/hooks/shared")
            shutil.copy(ROOT / "scripts/sync-runtime-surfaces.sh", upstream / "scripts")
            shutil.copytree(ROOT / "targets/codex/.agents", upstream / "targets/codex/.agents")
            (upstream / "scripts/ci").mkdir()
            audit = upstream / "scripts/ci/skill-governance-audit.sh"
            audit.write_text("exit 0\n")
            git(upstream, "init", "-q")
            git(upstream, "add", ".")
            git(upstream, "commit", "-qm", "initial")
            checkout = root / "checkout"
            git(root, "clone", "-q", str(upstream), str(checkout))
            before = git(checkout, "rev-parse", "HEAD")
            tracked = checkout / audit.relative_to(upstream)
            original = tracked.read_bytes()
            audit.write_text("# updated\nexit 0\n")
            if scenario in ("timeout", "restart"):
                env["CODEX_AGENT_STATE_HOME"] = str(root / "state")
                snapshot = root / "state/plugin-marketplaces/codex-kit/.agents/plugins"
                snapshot.mkdir(parents=True)
                shutil.copy(upstream / "targets/codex/.agents/plugins/marketplace.json", snapshot)
            if scenario == "restart":
                # Stop the updated script after the real preflight validates the saved result.
                script = upstream / "scripts/sync-runtime-surfaces.sh"
                guard = 'if [ "${SYNC_RUNTIME_SURFACES_LIB:-0}" != "1" ]; then'
                self.assertEqual(script.read_text().count(guard), 1)
                script.write_text(script.read_text().replace(
                    guard, 'render_home_prompt_base() { test "$CODEX_PREFLIGHT_INSTALLED_REFS" '
                           '= fixture@codex-kit && exit 0; exit 1; }\n' + guard))
            git(upstream, "commit", "-qam", "update")

            result = subprocess.run(
                ["bash", "scripts/sync-runtime-surfaces.sh", "--apply", "--product", "codex"],
                cwd=checkout, env=env, capture_output=True, text=True, timeout=30)
            output = result.stdout + result.stderr
            query = "--disable remote_plugin plugin list --json"
            if scenario == "restart":
                self.assertEqual(result.returncode, 0, output)
                self.assertEqual(calls.read_text().splitlines(), [query])
                self.assertIn("sync script changed during pull; restarting", output)
                self.assertEqual(git(checkout, "rev-parse", "HEAD"),
                                 git(upstream, "rev-parse", "HEAD"))
                return

            if scenario == "error":
                self.assertEqual(result.returncode, 1, output)
                self.assertIn("unsupported feature", result.stderr)
            else:
                self.assertEqual(result.returncode, 124, output)
                self.assertIn("timed out", result.stderr)
            self.assertIn("codex " + query, result.stderr)
            self.assertEqual(list(home.iterdir()), [])
            self.assertEqual(git(checkout, "rev-parse", "HEAD"), before)
            self.assertEqual(tracked.read_bytes(), original)
            if scenario == "timeout":
                self.assertEqual(calls.read_text().splitlines(), [query])
            if scenario == "missing":
                self.assertEqual(calls.read_text().splitlines(), [
                    f'-c marketplaces.codex-kit.source="{checkout}/targets/codex" '
                    f'-c marketplaces.codex-kit.source_type="local" {query}'])

    def test_pull_that_raises_minimum_is_blocked_before_managed_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            home.mkdir()
            env = {key: value for key, value in os.environ.items()
                   if key not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "AGENT_SESSION_BIN",
                                  "AGENT_RUNTIME_TRUSTED_CLI_ROOT")}
            env.update(HOME=str(home), AGENT_HOME=str(home / "agent-home"),
                       XDG_CONFIG_HOME=str(home / "config"), XDG_DATA_HOME=str(home / "data"),
                       XDG_STATE_HOME=str(home / "state"), XDG_CACHE_HOME=str(home / "cache"),
                       GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                       GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True).stdout.strip()

            upstream = root / "upstream"
            for source in ("scripts/lib", "core/hooks/shared", "core/policies/agent-hook"):
                shutil.copytree(ROOT / source, upstream / source,
                                ignore=shutil.ignore_patterns("__pycache__"))
            # Exercise handler and policy publication, stopping before provider setup.
            script = (ROOT / "scripts/sync-runtime-surfaces.sh").read_text()
            guard = 'if [ "${SYNC_RUNTIME_SURFACES_LIB:-0}" != "1" ]; then'
            self.assertEqual(script.count(guard), 1)
            self.assertEqual(script.count("resolve_agent_hook_paths() {"), 1)
            script = script.replace(
                "resolve_agent_hook_paths() {",
                "original_resolve_agent_hook_paths() {",
                1,
            )
            (upstream / "scripts/sync-runtime-surfaces.sh").write_text(script.replace(
                guard, "check_source_counts() { :; }\n"
                       "preflight_selected_product_activation() { :; }\n"
                       "render_home_prompt_base() { :; }\n"
                       "render_home_prompt_product() { :; }\n"
                       'ensure_home_prompt() { mkdir -p "$HOME/.claude"; }\n'
                       "render_product() { :; }\n"
                       "prepare_agent_hook_cutover() { exit 0; }\n"
                       # Pin the #615 running-session enumeration surface: the
                       # policy sync probes the agent-session beside its own
                       # hook, and the fixture-home shim has no sibling, so the
                       # check warns and skips instead of probing live host
                       # sessions the way this test's stripped environment
                       # cannot predict.
                       "resolve_agent_hook_paths() {\n"
                       "  original_resolve_agent_hook_paths\n"
                       '  resolved_hook="$AGENT_HOOK_EXECUTABLE"\n'
                       '  printf \'#!/bin/sh\\nexec "%s" "$@"\\n\' "$resolved_hook" > "$HOME/hook-shim"\n'
                       '  chmod 700 "$HOME/hook-shim"\n'
                       '  AGENT_HOOK_EXECUTABLE="$HOME/hook-shim"\n'
                       "}\n" + guard))
            pin = upstream / "docs/source/nils-cli-pin.yaml"
            pin.parent.mkdir(parents=True)
            shutil.copy(ROOT / "docs/source/nils-cli-pin.yaml", pin)
            git(upstream, "init", "-q")
            git(upstream, "add", ".")
            git(upstream, "commit", "-qm", "initial")
            checkout = root / "checkout"
            git(root, "clone", "-q", str(upstream), str(checkout))

            def sync(*args):
                return subprocess.run(
                    ["bash", str(checkout / "scripts/sync-runtime-surfaces.sh"),
                     "--apply", "--product", "claude", *args],
                    env=env, capture_output=True, text=True, timeout=60)

            result = sync("--no-pull")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            policy = home / "data/agent-hook/policies/runtime-kit-v1.toml"
            config = home / "config/agent-hook/config.toml"
            installed = policy.read_bytes(), config.read_bytes()
            marker = home / ".claude/hooks/.agent-runtime-kit-owner.json"
            inventory = marker.read_bytes()

            text, count = re.subn(r'(?m)^(  (?:minimum_supported|validated)_tag: )"[^"]+"$',
                                  r'\1"v999.0.0"', pin.read_text())
            self.assertEqual(count, 2)
            pin.write_text(text)
            with (upstream / "core/policies/agent-hook/runtime-kit-v1.toml").open("a") as handle:
                handle.write("\n# Pulled policy.\n")
            (upstream / "core/hooks/shared/added.py").write_text("# New handler.\n")
            git(upstream, "add", "core/hooks/shared/added.py")
            git(upstream, "commit", "-qam", "raise minimum")

            before = git(checkout, "rev-parse", "HEAD")
            result = sync("--no-pull")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(git(checkout, "rev-parse", "HEAD"), before)

            result = sync()
            output = result.stdout + result.stderr
            self.assertEqual(git(checkout, "rev-parse", "HEAD"),
                             git(upstream, "rev-parse", "HEAD"), output)
            self.assertEqual((policy.read_bytes(), config.read_bytes()), installed,
                             "a blocked sync must leave the installed policy in place")
            self.assertEqual(marker.read_bytes(), inventory)
            self.assertFalse((marker.parent / "added.py").exists())
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn("installed nils-cli is below the pinned minimum", output)
            subprocess.run(["agent-hook", "validate", "--config", str(config),
                            "--state-dir", str(home / "state/agent-hook")],
                           env=env, check=True, capture_output=True)


if __name__ == "__main__":
    unittest.main()
