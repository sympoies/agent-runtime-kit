"""Exercise the real renderer and an isolated consumer without a provider login."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


class AgyHomePolicy(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "kit"
        self.script = self.source / "scripts/lib/home-policy.py"
        self.script.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / "scripts/lib/home-policy.py", self.script)
        self.template = self.source / "AGENT_HOME.md"
        shutil.copyfile(ROOT / "AGENT_HOME.md", self.template)
        self.guides = self.source / "core/policies"
        self.guides.mkdir(parents=True)
        self.state = self.root / "agy state"
        self.store = self.state / "home-policy"
        self.policy = self.store / "AGENT_HOME.md"
        self.receipt = self.store / "source.json"
        self.home = self.root / "home"
        self.home.mkdir()

    def invoke(self, *flags, ok=True):
        result = subprocess.run(
            [sys.executable, self.script, "agy", "--state-home", self.state, *flags],
            cwd=self.root, capture_output=True, text=True,
            env=dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.home / "state")),
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        self.assertNotIn("Preserve user work", result.stdout + result.stderr)
        self.assertNotIn("foreign content", result.stdout + result.stderr)
        if not ok:
            self.assertEqual(result.stdout, "")
        return result.stdout.strip()

    def consume(self):
        # Only use the buffer whose digest was checked, never reopen after verification.
        digest = self.invoke("--check")
        data = self.policy.read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
        return data.decode("utf-8")

    def test_preview_install_consume_refresh_and_remove(self):
        self.assertIn(str(self.policy), self.invoke())
        self.invoke("--dry-run")
        self.invoke("--check", ok=False)
        self.assertFalse(self.state.exists())
        self.assertFalse((self.source / "build").exists())
        self.invoke("--apply")
        first = self.consume()
        baseline = (ROOT / "tests/golden/neutral/AGENT_HOME.md").read_text()
        self.assertEqual(first, baseline.replace("@KIT_POLICIES_PATH@", str(self.guides) + "/"))
        record = self.receipt.read_bytes()
        self.assertEqual(json.loads(record)["product"], "agy")
        self.invoke("--apply")
        self.assertEqual(self.receipt.read_bytes(), record)
        self.assertEqual(first, self.consume())
        self.template.write_text(self.template.read_text() + "\nNew instruction.\n")
        self.invoke("--check", ok=False)
        self.invoke("--apply")
        self.assertIn("New instruction.", self.consume())
        self.guides.rmdir()
        self.invoke("--check", ok=False)
        neighbor = self.store / "other"
        neighbor.write_text("keep")
        self.invoke("--remove")
        self.assertEqual(neighbor.read_text(), "keep")
        self.assertFalse(self.policy.exists())
        self.assertFalse(self.receipt.exists())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_missing_or_changed_policy_is_never_accepted(self):
        self.invoke("--apply")
        self.policy.unlink()
        self.invoke("--check", ok=False)
        self.invoke("--apply")
        self.consume()
        self.policy.write_bytes(b"foreign content")
        for action in ("--check", "--apply", "--remove"):
            self.invoke(action, ok=False)
            self.assertEqual(self.policy.read_bytes(), b"foreign content")

    def test_unowned_or_malformed_state_is_preserved(self):
        self.invoke("--apply")
        original = self.receipt.read_text()
        for data in (None, "[]", "{", original.replace('"agy"', '"codex"')):
            with self.subTest(data=data):
                if data is None:
                    self.receipt.unlink()
                else:
                    self.receipt.write_text(data)
                for action in ("--check", "--apply", "--remove"):
                    self.invoke(action, ok=False)
                    self.assertTrue(self.policy.is_file())
                    self.assertEqual(self.receipt.read_text() if self.receipt.exists() else None, data)

    def test_stale_revision_and_invalid_bytes_fail_closed(self):
        self.invoke("--apply")
        record = json.loads(self.receipt.read_bytes())
        self.receipt.write_text(json.dumps(dict(record, source_commit="0" * 40)))
        self.invoke("--check", ok=False)
        for data in (b"\xff", b"", b"@KIT_POLICIES_PATH@"):
            with self.subTest(data=data):
                record["sha256"] = hashlib.sha256(data).hexdigest()
                for action in ("--check", "--apply", "--remove"):
                    with self.subTest(action=action):
                        self.policy.write_bytes(data)
                        self.receipt.write_text(json.dumps(record))
                        self.invoke(action, ok=False)
                        self.assertEqual(self.policy.read_bytes(), data)
                        self.assertEqual(json.loads(self.receipt.read_text()), record)

    def test_intervening_writes_during_render_are_preserved(self):
        renderer = shutil.which("agent-runtime")
        self.assertIsNotNone(renderer)
        wrapper = self.root / "agent-runtime"
        wrapper.write_text(
            '#!/bin/sh\nset -e\nmkdir -p "$STORE"\n'
            'printf "foreign content" > "$DEST"\nexec "$RENDERER" "$@"\n'
        )
        wrapper.chmod(0o755)
        for existing in (False, True):
            for name in ("AGENT_HOME.md", "source.json"):
                with self.subTest(existing=existing, name=name):
                    self.state = self.root / f"state-{existing}-{name}"
                    store = self.state / "home-policy"
                    if existing:
                        self.invoke("--apply")
                    expected = {f.name: f.read_bytes() for f in store.glob("*")}
                    expected[name] = b"foreign content"
                    with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"],
                                    STORE=str(store), DEST=str(store / name), RENDERER=renderer):
                        self.invoke("--apply", ok=False)
                    self.assertEqual({f.name: f.read_bytes() for f in store.iterdir()}, expected)

    def interrupt(self, action, target, *, fail=False):
        # Pause at the real namespace operation, after the last ownership read.
        hook = self.root / "sitecustomize.py"
        hook.write_text("""
import os
import subprocess
import sys

target = os.environ["INJECT_AT"]
def audit(event, args):
    global target
    if event not in ("os.rename", "os.remove", "os.link") or not target:
        return
    if target not in args[:2]:
        return
    path, target = target, None
    if os.environ["FAIL_WRITE"] == "1":
        if args[1] != path:
            target = path
            return
        raise OSError("injected publication failure")
    subprocess.run([sys.executable, "-I", "-S", "-c",
                    "import os, sys; os.replace(sys.argv[1], sys.argv[2])",
                    os.environ["COMPETITOR"], path], check=True)

sys.addaudithook(audit)
""")
        competitor = self.root / "replacement"
        competitor.write_bytes(b"foreign content")
        with patch.dict(os.environ, PYTHONPATH=str(self.root), INJECT_AT=str(target),
                        FAIL_WRITE="1" if fail else "0", COMPETITOR=str(competitor)):
            self.invoke(action, ok=False)

    def test_replacement_at_final_mutation_is_preserved(self):
        self.invoke("--apply")
        original = {path: path.read_bytes() for path in (self.policy, self.receipt)}
        for action in ("--apply", "--remove"):
            for target in original:
                with self.subTest(action=action, target=target.name):
                    for path, content in original.items():
                        path.write_bytes(content)
                    before = target.read_bytes()
                    self.interrupt(action, target)
                    self.assertEqual(target.read_bytes(), b"foreign content")
                    target.write_bytes(before)
                    self.consume()

    def test_second_write_failure_restores_the_previous_pair(self):
        with self.subTest(existing=False):
            self.interrupt("--apply", self.receipt, fail=True)
            self.assertFalse(self.policy.exists())
            self.assertFalse(self.receipt.exists())

    def test_second_write_failure_on_refresh_is_recoverable(self):
        self.invoke("--apply")
        before = self.policy.read_bytes(), self.receipt.read_bytes()
        self.template.write_text(self.template.read_text() + "\nUpdated.\n")
        self.interrupt("--apply", self.receipt, fail=True)
        self.assertEqual((self.policy.read_bytes(), self.receipt.read_bytes()), before)
        self.invoke("--apply")
        self.assertIn("Updated.", self.consume())

    def test_matching_digest_does_not_authorize_malformed_policy(self):
        self.invoke("--apply")
        policy = self.policy.read_bytes()
        record = json.loads(self.receipt.read_bytes())
        foreign = f"foreign content `{self.guides}/`".encode()
        for data in (policy[:-500], policy * 2, foreign):
            record["sha256"] = hashlib.sha256(data).hexdigest()
            for action in ("--check", "--apply", "--remove"):
                with self.subTest(length=len(data), action=action):
                    self.policy.write_bytes(data)
                    self.receipt.write_text(json.dumps(record))
                    self.invoke(action, ok=False)
                    self.assertEqual(self.policy.read_bytes(), data)
                    self.assertEqual(json.loads(self.receipt.read_text()), record)

    def test_failed_render_keeps_the_previous_pair(self):
        self.invoke("--apply")
        original = (self.policy.read_bytes(), self.receipt.read_bytes())
        self.template.write_text("foreign content {% if %}")
        self.invoke("--apply", ok=False)
        self.assertEqual((self.policy.read_bytes(), self.receipt.read_bytes()), original)
        self.invoke("--check", ok=False)

    def test_never_follow_redirected_state(self):
        self.invoke("--apply")
        for path in (self.policy, self.receipt, self.store, self.state):
            with self.subTest(path=path):
                other = path.with_name("redirect")
                path.rename(other)
                path.symlink_to(other)
                for action in ("--check", "--apply", "--remove"):
                    self.invoke(action, ok=False)
                self.assertTrue(path.is_symlink())
                path.unlink()
                other.rename(path)
                self.consume()


if __name__ == "__main__":
    unittest.main()
