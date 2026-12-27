#!/usr/bin/env python3
"""Measure the two hot hooks in a synthetic session, without installing them."""

import argparse
from collections import Counter, defaultdict
import io
import json
import os
from pathlib import Path
import platform
import resource
import shlex
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
from unittest.mock import patch

sys.dont_write_bytecode = True
from shared_hook_helpers import HOOK_DIR, REPO_ROOT, HookTestCase, command_event_payload

GUARD = "session-coordination-guard.py"
RECORD = "finish-line-record.py"
POLICY = REPO_ROOT / "core/policies/agent-hook/runtime-kit-v1.toml"
RULES = sorted(tomllib.loads(POLICY.read_text())["rules"], key=lambda r: r["priority"])


def handlers(product, event, tool):
    # Only these two handlers, on the allowed path. The dispatcher and other
    # handlers are outside the measurement boundary.
    for rule in RULES:
        if product not in rule["products"] or event not in rule["events"]:
            continue
        if rule.get("matcher") and tool not in rule["matcher"].split("|"):
            continue
        capability = rule["capability"]
        if capability["id"] == "agent-session.coordination.v1":
            yield GUARD
        elif capability.get("handler_id") == "finish-line-record":
            yield RECORD


# Instrument a separate warm-up session. No tracing in the timing samples.
PROFILE = """
import json, os, resource, runpy, sys, time
sys.argv = sys.argv[1:]
sys.path[0] = os.path.dirname(sys.argv[0])
children = []
def audit(event, args):
    if event == 'subprocess.Popen':
        children.append(os.path.basename(args[0]))
sys.addaudithook(audit)
start = time.process_time()
import hook_common
common = time.process_time() - start
load = hook_common.load_validation_contracts
config = 0
def timed_load(*args, **kwargs):
    global config
    start = time.process_time()
    try:
        return load(*args, **kwargs)
    finally:
        config += time.process_time() - start
hook_common.load_validation_contracts = timed_load
start = time.process_time()
module = runpy.run_path(sys.argv[0])
init = time.process_time() - start
status = module['main']()
usage = resource.getrusage(resource.RUSAGE_CHILDREN)
print(json.dumps(dict(common_ms=common*1000, init_ms=init*1000, config_ms=config*1000,
    child_user_ms=usage.ru_utime*1000, child_sys_ms=usage.ru_stime*1000,
    children=children)), file=sys.stderr)
sys.exit(status)
"""


def invoke(repo, env, args, data, samples, key, profile):
    command = [sys.executable, *args]
    if profile is not None:
        command[1:1] = ["-c", PROFILE]
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = time.perf_counter()
    proc = subprocess.run(command, cwd=repo, env=env, input=data,
                          capture_output=True, check=True, timeout=20)
    elapsed = time.perf_counter() - start
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    if profile is not None:
        profile[key] = json.loads(proc.stderr)
    else:
        samples[key].append((after.ru_utime - before.ru_utime,
                             after.ru_stime - before.ru_stime, elapsed))
    return proc.stdout


def events(product):
    for case, command in (("read", "pwd"), ("failed-read", "cat missing.txt"),
                          ("mutation", "git add src"), ("edit", None),
                          ("validation", "bash check.sh")):
        failed = case == "failed-read"
        for event in ("PreToolUse", "PostToolUseFailure" if failed else "PostToolUse"):
            if command is None:
                payload = HookTestCase.edit_event(case, event)
                if product == "codex":
                    patch_text = "".join(f"*** Add File: src/file{i}.py\n+pass\n" for i in range(8))
                    payload.update(tool_name="apply_patch", tool_input={
                        "input": "*** Begin Patch\n" + patch_text + "*** End Patch\n"
                    })
            else:
                payload = command_event_payload(event, command, tool_use_id=case,
                                                tool_response={"success": not failed})
            yield case, payload
    yield "stop", {"hook_event_name": "Stop"}


def session(root, product, mode, runner, samples, profile=None):
    env = dict(PATH=os.environ["PATH"], HOME=str(root), XDG_STATE_HOME=str(root / "state"),
               GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")
    with patch.dict(os.environ, env, clear=True):
        repo, broker, namespace, _ = HookTestCase().single_slot_coordination_fixture(root)
        HookTestCase._init_contract_repo(str(repo), ("bash check.sh",))
    if mode == "advisory":
        # The single-slot enforcement fixture does not implement advise.
        (root / "bin/agent-session").write_text(
            "#!/bin/sh\necho '" + json.dumps({"ok": True, "data": {
                "schema_version": "agent-session.work-context-advisory.v1",
                "managed": True, "available": True, "severity": "none",
            }}) + "'\n"
        )
    if mode != "unmanaged":
        env.update(broker, AGENT_SESSION_COORDINATION_MODE=mode)
    env["AGENT_RUNTIME_PRODUCT"] = product
    counts = Counter()
    for case, payload in events(product):
        event = payload["hook_event_name"]
        names = list(handlers(product, event, payload.get("tool_name")))
        payload.update(cwd=str(repo), session_id="product-session")
        data = json.dumps(payload).encode()
        key = case + "/" + event
        counts.update(names)
        counts["events"] += 1
        if runner:
            wire = f"{len(data)}\n".encode() + data
            wire += b"".join(f"524288 {name}\n".encode() for name in names)
            stream = io.BytesIO(invoke(repo, env, [HOOK_DIR / "event-runner.py"],
                                       wire, samples, "runner/" + key, None))
            counts["interpreters"] += 1
        for name in names:
            if runner:
                status, size = map(int, stream.readline().split())
                output = stream.read(size)
                if status or len(output) != size:
                    raise RuntimeError(f"invalid runner response for {key}/{name}")
            else:
                output = invoke(repo, env, [HOOK_DIR / name], data, samples,
                                name + "/" + key, profile)
                counts["interpreters"] += 1
            result = json.loads(output or b"{}")
            if result.get("decision") == "block":
                raise RuntimeError(f"unexpected refusal for {key}/{name}")
            if name == RECORD and case == "validation":
                wrapper = result["hookSpecificOutput"]["updatedInput"]["command"]
        if case == "validation" and event == "PreToolUse":
            # Simulate exit 0 directly. Never execute shell text from a hook.
            line = next(line for line in wrapper.splitlines() if " --record-outcome " in line)
            args = shlex.split(line.split(" --record-outcome ")[1])
            invoke(repo, env, [HOOK_DIR / RECORD, "--record-outcome", "0",
                               *args[1:args.index(">/dev/null")]], b"", samples,
                   ("runner/" if runner else "") + "record-outcome", profile)
            counts["record-outcome"] += 1
            counts["interpreters"] += 1
    if not list((repo / ".cache/agent-validation").rglob("*.cmd0.ran")):
        raise RuntimeError("missing validation credit")
    if mode == "enforce":
        leases = json.loads((root / "broker.json").read_text())["leases"]
        if len(leases) != 3 or any(v["state"] != "completed" for v in leases.values()) or (
            HookTestCase.operation_records(namespace)
        ):
            raise RuntimeError("incomplete operation")
    return counts


def summarize(rows):
    return {name: [round(f(column)*1000, 3) for f in (min, statistics.median, max)]
            for name, column in zip(("user", "system", "wall"), zip(*rows))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=3)
    parser.add_argument("--product", choices=("codex", "claude"), default="codex")
    parser.add_argument("--mode", choices=("unmanaged", "advisory", "enforce"), default="enforce")
    parser.add_argument("--path", choices=("standalone", "runner", "both"), default="both")
    args = parser.parse_args()
    if args.iterations < 1:
        parser.error("iterations must be positive")
    samples = defaultdict(list)
    profile = {}
    report = dict(vars(args), python=platform.python_version(), platform=platform.system(),
                  load_start=os.getloadavg(), calls_per_session={}, profile=profile)
    for i in range(args.iterations + 1):
        with tempfile.TemporaryDirectory() as tmp:
            invoke(tmp, {"HOME": tmp, "PATH": os.environ["PATH"]}, ["-c", "pass"],
                   b"", samples if i else defaultdict(list), "interpreter", None)
        for path in ("standalone", "runner"):
            if args.path not in (path, "both"):
                continue
            with tempfile.TemporaryDirectory() as tmp:
                counts = session(Path(tmp).resolve(), args.product, args.mode, path == "runner",
                                 samples if i else defaultdict(list),
                                 profile if not i and path == "standalone" else None)
            if counts != report["calls_per_session"].setdefault(path, counts):
                raise RuntimeError("handler counts changed")
    report["load_end"] = os.getloadavg()
    report["ms_min_median_max"] = {k: summarize(v) for k, v in samples.items()}
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
