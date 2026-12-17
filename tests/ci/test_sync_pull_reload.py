#!/usr/bin/env python3
"""Exercise a real fast-forward while sync is running."""
import os
from pathlib import Path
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
            overrides = '''\nparse_args() { printf '%s\\0' "$@" >> "$ARGS"; original_parse_args "$@"; }\nrequire_runtime_python() { :; }\nresolve_agent_hook_paths() { AGENT_HOOK_EXECUTABLE=git; }\nvalidate_live_sync_source_root() { :; }\nverify_nils_cli_version_alignment() { :; }\nrequire_commands() { :; }\ncheck_source_counts() { printf '%s\\n' "$STEP" >> "$MARKER"; exit 0; }\n'''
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


if __name__ == "__main__":
    unittest.main()
