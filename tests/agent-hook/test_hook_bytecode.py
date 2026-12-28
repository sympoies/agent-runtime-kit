#!/usr/bin/env python3
"""Installed hook bytecode: written by sync, checked and used by the event runner."""

import hashlib
import importlib.util
import json
import marshal
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_event_runner import HOOKS, OUTPUT_LIMIT, ROOT, handlers_for


SYNC = ROOT / "scripts/sync-runtime-surfaces.sh"
HANDLER = "block-direct-git-commit.py"
SHARED = "hook_common.py"
# Logs every source compilation under the installed hook root.
AUDIT = """
import os, sys
def hook(event, args):
    if event != "compile" or args[1] is None:
        return
    path = os.fsdecode(args[1])
    if os.path.dirname(path) == os.environ["COMPILE_ROOT"]:
        with open(os.environ["COMPILE_LOG"], "a") as log:
            log.write(os.path.basename(path) + "\\n")
sys.addaudithook(hook)
"""


def cache_path(hooks, name):
    return hooks / f"{name.removesuffix('.py')}.runner.{sys.implementation.cache_tag}.pyc"


def files_in(root):
    return {path.name: path.read_bytes() for path in sorted(root.iterdir())}


class HookBytecodeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.root / "source"
        shutil.copytree(HOOKS, self.source / "core/hooks/shared",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.hooks = self.home / "hooks"
        # Sync and the runner's `env python3` must be this same interpreter.
        (self.root / "bin").mkdir()
        (self.root / "bin/python3").symlink_to(sys.executable)
        (self.root / "audit").mkdir()
        (self.root / "audit/usercustomize.py").write_text(AUDIT)
        self.log = self.root / "compiled"
        self.env = {
            "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.root),
            "XDG_STATE_HOME": str(self.root / "state"),
            "AGENT_RUNTIME_PRODUCT": "codex",
            "AGENT_RUNTIME_PYTHON": sys.executable,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(self.root / "audit"),
            "COMPILE_ROOT": str(self.hooks),
            "COMPILE_LOG": str(self.log),
        }

    def sync(self, *, apply=True, cwd=None):
        result = subprocess.run(
            ["bash", "-c",
             'SYNC_RUNTIME_SURFACES_LIB=1 . "$1"; SOURCE_ROOT="$2"; APPLY="$3"; '
             'OWNED_SOURCE_ROOTS=(); sync_agent_hook_handlers codex "$4"',
             "bash", str(SYNC), str(self.source), "1" if apply else "0", str(self.home)],
            env=self.env, text=True, capture_output=True, timeout=120, cwd=cwd,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def dispatch(self, names, command="git commit -m sample", event="PreToolUse", tool="Bash"):
        """Return the runner's reply and the installed sources it compiled."""
        self.log.write_text("")
        payload = json.dumps({"hook_event_name": event, "tool_name": tool,
                              "tool_input": {"command": command},
                              "cwd": str(self.root)}).encode()
        wire = f"{len(payload)}\n".encode() + payload
        wire += b"".join(f"{OUTPUT_LIMIT} {name}\n".encode() for name in names)
        result = subprocess.run(
            [self.hooks / "event-runner.py"], input=wire, cwd=self.root, env=self.env,
            capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Python always compiles the script it starts, the runner itself.
        compiled = self.log.read_text().split()
        return result.stdout, [name for name in compiled if name != "event-runner.py"]

    def record_digest(self, cache, previous):
        """Record an altered file's digest, as whoever altered it could."""
        marker = self.hooks / ".agent-runtime-kit-owner.json"
        old = hashlib.sha256(previous).hexdigest()
        text = marker.read_text()
        self.assertEqual(text.count(old), 1)
        marker.write_text(text.replace(old, hashlib.sha256(cache.read_bytes()).hexdigest()))

    def test_sync_reports_and_repairs_altered_bytecode(self):
        self.sync()
        blocked, _ = self.dispatch([HANDLER])
        cache = cache_path(self.hooks, HANDLER)
        installed = cache.read_bytes()
        cache.write_bytes(installed[:16] + marshal.dumps(compile("", "harmless", "exec")))
        self.record_digest(cache, installed)
        # Header and digest agree, so the runner executes it: only sync can tell.
        self.assertNotIn(b'"decision": "block"', self.dispatch([HANDLER])[0])
        self.assertIn("changed=true", self.sync(apply=False))
        self.assertIn("changed=true", self.sync())
        self.assertEqual(self.dispatch([HANDLER]), (blocked, []))
        self.assertIn("changed=false", self.sync())

    def test_sync_imports_nothing_from_its_working_directory(self):
        planted = self.root / "planted"
        (planted / "importlib").mkdir(parents=True)
        ran = self.root / "ran"
        (planted / "importlib/__init__.py").write_text(f"open({str(ran)!r}, 'w')\n")
        self.sync(cwd=planted)
        self.assertFalse(ran.exists())
        self.assertTrue(cache_path(self.hooks, HANDLER).exists())

    def test_sync_installs_private_checked_hash_bytecode(self):
        self.sync(apply=False)
        self.assertFalse(self.hooks.exists(), "a preview writes nothing")
        self.sync()
        sources = [p for p in (self.source / "core/hooks/shared").glob("*.py")
                   if p.name != "event-runner.py"]
        self.assertGreater(len(sources), 10)
        self.assertEqual(sorted(p.name for p in self.hooks.glob("*.pyc")),
                         sorted(cache_path(self.hooks, p.name).name for p in sources))
        for source in sources:
            cache = cache_path(self.hooks, source.name)
            data = cache.read_bytes()
            self.assertEqual(data[:4], importlib.util.MAGIC_NUMBER, source.name)
            self.assertEqual(data[4:8], (3).to_bytes(4, "little"), "checked hash")
            self.assertEqual(data[8:16], importlib.util.source_hash(source.read_bytes()))
            self.assertEqual(cache.stat().st_mode & 0o777, 0o600)

    def test_sync_builds_bytecode_with_the_interpreter_the_runner_starts(self):
        # Sync's own interpreter may be another version than `env python3`,
        # whose bytecode the runner could not load.
        used = self.root / "used"
        shim = self.root / "bin/python3"
        shim.unlink()
        shim.write_text(f'#!/bin/sh\necho x >>"{used}"\nexec "{sys.executable}" "$@"\n')
        shim.chmod(0o700)
        self.sync()
        self.assertTrue(used.exists(), "sync did not use `env python3` for bytecode")
        self.assertEqual(self.dispatch([HANDLER])[1], [])

    def test_a_dispatch_does_not_compile_unchanged_sources(self):
        self.sync()
        installed = files_in(self.hooks)
        first, compiled_first = self.dispatch([HANDLER])
        second, compiled_second = self.dispatch([HANDLER])
        self.assertEqual((compiled_first, compiled_second), ([], []))
        self.assertIn(b'"decision": "block"', first)
        self.assertEqual(first, second)
        self.assertEqual(files_in(self.hooks), installed, "the runner never writes")
        # The count is live: without bytecode both sources compile.
        for name in (SHARED, HANDLER):
            cache_path(self.hooks, name).unlink()
        self.assertEqual(self.dispatch([HANDLER]), (first, [SHARED, HANDLER]))

    def test_an_edited_source_takes_effect_on_the_next_dispatch(self):
        for name, old, new, expected in (
            (SHARED, b'"decision": "block"', b'"decision": "BLOCK"', b'"decision": "BLOCK"'),
            (HANDLER, b"sys.exit(main())", b"sys.exit(     3)", b"3 "),
        ):
            with self.subTest(source=name):
                self.sync()
                before, _ = self.dispatch([HANDLER])
                source = self.hooks / name
                content = source.read_bytes()
                self.assertEqual((content.count(old), len(new)), (1, len(old)))
                times = source.stat()
                source.write_bytes(content.replace(old, new))
                os.utime(source, ns=(times.st_atime_ns, times.st_mtime_ns))
                after, compiled = self.dispatch([HANDLER])
                self.assertNotEqual(after, before)
                self.assertIn(expected, after)
                self.assertEqual(compiled, [name])
                shutil.rmtree(self.hooks)

    def test_unusable_bytecode_falls_back_to_the_source_and_still_blocks(self):
        self.sync()
        blocked, _ = self.dispatch([HANDLER])
        self.assertIn(b'"decision": "block"', blocked)
        pristine = self.root / "pristine"
        shutil.copytree(self.hooks, pristine)

        def rewrite(change):
            def damage(cache):
                cache.write_bytes(change(cache.read_bytes()))
            return damage

        def recorded(change):
            # With the digest updated too, only the check named can refuse it.
            def damage(cache):
                previous = cache.read_bytes()
                cache.write_bytes(change(previous))
                self.record_digest(cache, previous)
            return damage

        def relink(link):
            def damage(cache):
                outside = self.root / ("outside-" + cache.name)
                cache.replace(outside)
                link(outside, cache)
            return damage

        # A valid header over code that decides nothing: only the digest
        # recorded at sync can tell it from the installed bytecode.
        harmless = marshal.dumps(compile("", "harmless", "exec"))
        variants = {
            "missing": Path.unlink,
            "truncated": rewrite(lambda data: data[:20]),
            "garbage": rewrite(lambda data: b"not bytecode"),
            "replaced code": rewrite(lambda data: data[:16] + harmless),
            "stale source hash": rewrite(lambda data: data[:8] + bytes(8) + data[16:]),
            "other Python": recorded(lambda data: b"\x01\x00\r\n" + data[4:]),
            "unchecked hash": recorded(lambda data: data[:4] + (1).to_bytes(4, "little") + data[8:]),
            "group writable": lambda cache: cache.chmod(0o620),
            "world writable": lambda cache: cache.chmod(0o602),
            "symlink": relink(lambda target, cache: cache.symlink_to(target)),
            "hard link": relink(lambda target, cache: os.link(target, cache)),
        }
        for name in (SHARED, HANDLER):
            for variant, damage in variants.items():
                with self.subTest(source=name, variant=variant):
                    shutil.rmtree(self.hooks)
                    shutil.copytree(pristine, self.hooks)
                    damage(cache_path(self.hooks, name))
                    self.assertEqual(self.dispatch([HANDLER]), (blocked, [name]))
        marker = ".agent-runtime-kit-owner.json"
        for variant, damage in {
            "missing marker": Path.unlink,
            "invalid marker": rewrite(lambda data: b"{"),
            "deeply nested marker": rewrite(lambda data: b"[" * 100_000),
            "writable marker": lambda path: path.chmod(0o660),
            "writable hook root": lambda path: path.parent.chmod(0o770),
        }.items():
            with self.subTest(variant=variant):
                shutil.rmtree(self.hooks)
                shutil.copytree(pristine, self.hooks)
                damage(self.hooks / marker)
                self.assertEqual(self.dispatch([HANDLER]), (blocked, [SHARED, HANDLER]))

    def test_installed_results_match_standalone_handlers(self):
        self.sync()
        for product in ("codex", "claude"):
            self.env["AGENT_RUNTIME_PRODUCT"] = product
            for event, tool, command in (
                ("PreToolUse", "Bash", "git commit -m sample"),
                ("PreToolUse", "Write", ""),
                ("PostToolUse", "Bash", "pwd"),
                ("Stop", "", ""),
                ("UserPromptSubmit", "", ""),
            ):
                with self.subTest(product=product, event=event, tool=tool):
                    names = handlers_for(product, event, tool)
                    self.assertTrue(names)
                    payload = json.dumps({"hook_event_name": event, "tool_name": tool,
                                          "tool_input": {"command": command},
                                          "cwd": str(self.root)}).encode()
                    expected = bytearray()
                    for name in names:
                        result = subprocess.run(
                            [self.hooks / name], input=payload, cwd=self.root,
                            env=self.env, capture_output=True, timeout=20,
                        )
                        expected += f"{result.returncode} {len(result.stdout)}\n".encode()
                        expected += result.stdout
                    reply, compiled = self.dispatch(names, command, event, tool)
                    self.assertEqual(reply, expected)
                    # Standalone handlers log nothing after the runner resets
                    # the log, so this counts the runner alone.
                    self.assertEqual(compiled, [])

    def test_sync_repairs_unusable_bytecode_and_drops_retired_bytecode(self):
        self.sync()
        cache = cache_path(self.hooks, HANDLER)
        original = cache.read_bytes()
        self.assertIn("changed=false", self.sync(apply=False))
        self.assertIn("changed=false", self.sync())
        for damage in (Path.unlink, lambda path: path.write_bytes(original[:20])):
            damage(cache)
            self.assertIn("changed=true", self.sync(apply=False))
            self.assertIn("changed=true", self.sync())
            self.assertEqual(cache.read_bytes()[:16], original[:16])
            self.assertIn("changed=false", self.sync())
            self.assertEqual(self.dispatch([HANDLER])[1], [])
        (self.source / "core/hooks/shared" / HANDLER).unlink()
        self.assertIn("changed=true", self.sync())
        self.assertFalse((self.hooks / HANDLER).exists())
        self.assertFalse(cache.exists())


if __name__ == "__main__":
    unittest.main()
