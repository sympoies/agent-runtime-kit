#!/usr/bin/env python3
"""Compare the event runner with the standalone runtime-kit entry points."""

import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import tempfile
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "core/hooks/shared"
RULES = tomllib.loads(
    (ROOT / "core/policies/agent-hook/runtime-kit-v1.toml").read_text()
)["rules"]
OUTPUT_LIMIT = 512 * 1024


def handlers_for(product, event, matcher):
    handlers = []
    for rule in sorted(RULES, key=lambda rule: (rule["priority"], rule["id"])):
        if product not in rule["products"] or event not in rule["events"]:
            continue
        if rule.get("matcher") and matcher not in rule["matcher"].split("|"):
            continue
        capability = rule["capability"]
        if capability["id"] == "runtime-kit.handler.v1":
            filename = f'{capability["handler_id"]}.py'
            if (HOOKS / filename).is_file():
                handlers.append(filename)
        elif capability["id"] == "agent-session.coordination.v1":
            handlers.append("session-coordination-guard.py")
    return handlers


class EventRunnerTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.cwd = Path(root)
        self.hooks = HOOKS
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": root,
            "XDG_STATE_HOME": str(self.cwd / "state"),
            "AGENT_RUNTIME_PRODUCT": "codex",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def payload(self, event, tool, tool_input):
        return json.dumps(
            {"hook_event_name": event, "tool_name": tool,
             "tool_input": tool_input, "cwd": str(self.cwd)},
            indent=2,
        ).encode()

    def run_runner(self, payload, requests):
        wire = f"{len(payload)}\n".encode() + payload
        wire += b"".join(f"{limit} {name}\n".encode() for name, limit in requests)
        return subprocess.run(
            [self.hooks / "event-runner.py"], input=wire, cwd=self.cwd, env=self.env,
            capture_output=True, timeout=20, check=True,
        ).stdout

    def fixture(self, name, code):
        path = self.hooks / name
        path.write_text("#!/usr/bin/env python3\n" + code)
        path.chmod(0o700)

    def copy_runner(self):
        self.hooks = self.cwd / "hooks"
        self.hooks.mkdir()
        for name in ("event-runner.py", "hook_common.py"):
            shutil.copy2(HOOKS / name, self.hooks / name)

    def test_provider_handler_results_match_standalone(self):
        for product in ("codex", "claude"):
            self.env["AGENT_RUNTIME_PRODUCT"] = product
            for event, tool, tool_input in (
                ("PreToolUse", "Bash", {"command": "pwd"}),
                ("PreToolUse", "Bash", {"command": "git commit -m sample"}),
                ("PreToolUse", "Write", {"file_path": "note.txt", "content": "sample"}),
                ("PreToolUse", "Write", {"file_path": ".mcp.json", "content": '{"apiKey": "sk-proj-abcdefghijklmnopqrstuvwxyz"}'}),
                ("PostToolUse", "Bash", {"command": "pwd"}),
                ("PostToolUseFailure", "Bash", {"command": "pwd"}),
            ):
                with self.subTest(product=product, event=event, tool_input=tool_input):
                    if event.startswith("PostToolUse"):
                        self.env["AGENT_SESSION_ID"] = "fixture"
                    else:
                        self.env.pop("AGENT_SESSION_ID", None)
                    payload = self.payload(event, tool, tool_input)
                    handlers = handlers_for(product, event, tool)
                    self.assertTrue(handlers)
                    expected = bytearray()
                    for name in handlers:
                        result = subprocess.run(
                            [self.hooks / name], input=payload, cwd=self.cwd,
                            env=self.env, capture_output=True, timeout=10,
                        )
                        expected += f"{result.returncode} {len(result.stdout)}\n".encode()
                        expected += result.stdout
                    if tool_input == {"command": "git commit -m sample"}:
                        self.assertIn(b'"decision": "block"', expected)
                    if tool_input.get("file_path") == ".mcp.json":
                        self.assertIn(b'"decision": "block"', expected)
                    if event.startswith("PostToolUse"):
                        self.assertIn(b'"systemMessage"', expected)
                    self.assertEqual(
                        self.run_runner(payload, [(name, OUTPUT_LIMIT) for name in handlers]),
                        expected,
                    )

    def test_a_block_does_not_run_unrequested_handlers(self):
        self.copy_runner()
        self.fixture("block.py", 'print(\'{"decision":"block"}\')\n')
        self.fixture(
            "coordination.py",
            'from pathlib import Path\nPath("admitted").touch()\n',
        )
        payload = self.payload("PreToolUse", "Bash", {"command": "pwd"})
        block = b'0 21\n{"decision":"block"}\n'
        with subprocess.Popen(
            [self.hooks / "event-runner.py"], cwd=self.cwd, env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ) as runner:
            try:
                runner.stdin.write(f"{len(payload)}\n".encode() + payload + b"100 block.py\n")
                runner.stdin.flush()
                readable, _, _ = select.select([runner.stdout], [], [], 10)
                self.assertTrue(readable, "the decision must arrive before EOF or another request")
                self.assertEqual(os.read(runner.stdout.fileno(), len(block)), block)
                runner.stdin.close()
                self.assertEqual(runner.wait(timeout=10), 0)
            finally:
                if runner.poll() is None:
                    runner.kill()
        self.assertFalse((self.cwd / "admitted").exists())
        self.assertEqual(
            self.run_runner(payload, [("block.py", OUTPUT_LIMIT), ("coordination.py", OUTPUT_LIMIT)]),
            block + b"0 0\n",
        )
        self.assertTrue((self.cwd / "admitted").exists())

    def test_runner_keeps_one_pid_and_frames_output_and_failure_per_handler(self):
        self.copy_runner()
        self.fixture("pid.py", "import os\nprint(os.getpid())\n")
        self.fixture("failure.py", 'print("abcdef")\nraise SystemExit(3)\n')
        reply = self.run_runner(b"{}", [("pid.py", 30), ("failure.py", 3), ("pid.py", 30)])
        _, separator, body = reply.partition(b"\n")
        self.assertEqual(separator, b"\n")
        first_pid, separator, rest = body.partition(b"\n")
        self.assertEqual(separator, b"\n")
        self.assertTrue(first_pid.isdigit())
        self.assertEqual(rest, b"3 4\nabcd" + f"0 {len(first_pid) + 1}\n".encode()
                         + first_pid + b"\n")

    def test_input_and_shared_transcript_cache_are_fresh_for_each_handler(self):
        self.copy_runner()
        self.fixture(
            "command-context.py",
            "import json\n"
            "from pathlib import Path\n"
            "from hook_common import read_payload, effective_workdir\n"
            "payload = read_payload()\n"
            "print(effective_workdir(payload).name)\n"
            "Path(payload['transcript_path']).write_text(json.dumps({\n"
            "    'payload': {'call_id': 'sample',\n"
            "                'arguments': json.dumps({'workdir': str(Path('second').resolve())})}\n"
            "}))\n",
        )
        transcript = self.cwd / "transcript.jsonl"
        transcript.write_text(json.dumps({"payload": {
            "call_id": "sample",
            "arguments": json.dumps({"workdir": str(self.cwd / "first")}),
        }}))
        payload = json.dumps({"cwd": str(self.cwd), "tool_name": "Bash",
                              "tool_use_id": "sample", "transcript_path": str(transcript)}).encode()
        self.assertEqual(
            self.run_runner(payload, [("command-context.py", OUTPUT_LIMIT)] * 2),
            b"0 6\nfirst\n0 7\nsecond\n",
        )


    def test_a_raising_handler_fails_and_a_bad_frame_exits_without_a_reply(self):
        self.copy_runner()
        self.fixture("raises.py", 'raise RuntimeError("sample")\n')
        self.fixture("ok.py", 'print("ok")\n')
        self.assertEqual(
            self.run_runner(b"{}", [("raises.py", 100), ("ok.py", 100)]),
            b"1 0\n0 3\nok\n",
        )
        for name, wire in (
            ("bad name", b"2\n{}100 ../ok.py\n"),
            ("oversize limit", b"2\n{}" + f"{OUTPUT_LIMIT + 1} ok.py\n".encode()),
            ("truncated payload", b"9\n{}"),
        ):
            with self.subTest(frame=name):
                result = subprocess.run(
                    [self.hooks / "event-runner.py"], input=wire, cwd=self.cwd,
                    env=self.env, capture_output=True, timeout=20,
                )
                self.assertEqual((result.returncode, result.stdout), (2, b""))


if __name__ == "__main__":
    unittest.main()
