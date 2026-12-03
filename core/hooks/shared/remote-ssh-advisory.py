#!/usr/bin/env python3
"""Advise on remote SSH commands and count invocations without their contents."""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
import shlex
import sys
from pathlib import Path, PurePosixPath

sys.dont_write_bytecode = True
from hook_common import command_from, invocation_tokens, nested_shell_payload, normalize_command_separators, read_payload, strip_heredoc_bodies

SEPARATORS = {";", "&&", "||", "|", "(", ")"}
SSH_VALUE_OPTIONS = set("BbcDEeFIiJLlmOopQRSWw")


def tokens(command: str) -> list[str]:
    try:
        lexer = shlex.shlex(normalize_command_separators(strip_heredoc_bodies(command, inert_only=True)), posix=True, punctuation_chars=";&|()<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        return [part for token in lexer for part in (re.findall(r"[<>]+|[;]+|[&|]+|[()]", token) if token and all(c in ";&|()<>" for c in token) else [token])]
    except ValueError:
        return []


def ssh_target(args: list[str]) -> tuple[str, str] | None:
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            i += 1
            break
        if not arg.startswith("-") or arg == "-":
            break
        if arg.startswith("-t") or arg.lower().startswith("-orequesttty=") and arg.split("=", 1)[-1].lower() in {"yes", "force"}:
            return None
        if arg == "-o" and i + 1 < len(args) and args[i + 1].lower() in {"requesttty=yes", "requesttty=force"}:
            return None
        if len(arg) >= 2 and arg[1] in SSH_VALUE_OPTIONS and len(arg) == 2:
            i += 2
        else:
            i += 1
    if i + 1 >= len(args):
        return None
    host, remote = args[i], " ".join(args[i + 1:])
    try:
        words = shlex.split(remote)
    except ValueError:
        words = []
    if words and PurePosixPath(words[0]).name in {"git-upload-pack", "git-receive-pack", "git-upload-archive"}:
        return None
    if words and (words[0] == "tmux" and any(w in {"attach", "attach-session", "a"} for w in words[1:]) or words[0] == "screen" and any(w in {"-r", "-R", "-x"} for w in words[1:])):
        return None
    return host, remote


def advisory(host: str, remote: str) -> str:
    try:
        lexer = shlex.shlex(remote, posix=True, punctuation_chars=";&|()<>\n")
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
    except ValueError:
        words = []
    cwd = None
    if len(words) >= 4 and words[0] == "cd" and words[2] == "&&":
        cwd, words = words[1], words[3:]
    sudo = bool(words and words[0] == "sudo")
    if sudo:
        words = words[1:]
        if words and words[0].startswith("-"):
            words = []
    if words and not any(any(c in word for c in ";&|()<>\n$`*?[]{}~") for word in words):
        parts = ["remote-cli", "exec"]
        if cwd:
            parts.extend(["--cwd", cwd])
        if sudo:
            parts.append("--sudo")
        parts.extend([host, "--", *words])
        return "Consider: " + shlex.join(parts)
    return "Consider: remote-cli shell --script-file <local-script-file> " + shlex.quote(host) + " (put the remote script in the file)."


def invocations(command: str, depth: int = 0, inherited_stdin: bool = False):
    if depth > 5:
        return
    parsed = tokens(command)
    # Input can be inherited by shell groups, loops, heredoc scripts, and
    # later commands after exec. When its scope is unclear, omit rewrites.
    has_input = any(token and all(c in "<>" for c in token) and "<" in token for token in parsed)
    has_pipe = any(token in {"|", "|&"} for token in parsed)
    compound = any(token in {"(", ")", "{", "}", "if", "then", "fi", "while", "until", "for", "do", "done", "case", "esac"} for token in parsed)
    compound_stdin = has_input or (has_pipe and (compound or "\n" in command)) or any(
        parsed[i] == ">" and parsed[i + 1] == "(" for i in range(len(parsed) - 1)
    )
    simple: list[str] = []
    previous = ";"
    for token in [*parsed, ";"]:
        if token in SEPARATORS or token and all(c in ";&|()" for c in token):
            args = invocation_tokens(simple)
            stdin_possible = inherited_stdin or compound_stdin or previous in {"|", "|&"} or any(
                part.startswith("<") for part in simple if part and all(c in "<>" for c in part)
            )
            if args:
                name = PurePosixPath(args[0]).name
                if name == "ssh":
                    result = ssh_target(args[1:])
                    if result:
                        yield "raw_ssh", None if stdin_possible else result
                elif name == "remote-cli" and len(args) > 1 and args[1] in {"exec", "shell"}:
                    yield "remote_cli", None
                else:
                    nested = nested_shell_payload(args)
                    if nested:
                        yield from invocations(nested, depth + 1, stdin_possible)
            if token != ";" or simple or previous not in {"|", "|&"}:
                previous = token
            simple = []
        else:
            simple.append(token)


def count(found: list[tuple[str, object]]) -> None:
    if not found:
        return
    configured = os.environ.get("AGENT_RUNTIME_REMOTE_SSH_COUNTS_DIR", "").strip()
    root = Path(configured) if configured else Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "remote-ssh-advisory"
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        day = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        with (root / (day + ".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = root / (day + ".json")
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                counts = {key: int(data[key]) for key in ("raw_ssh", "remote_cli")}
            except (OSError, ValueError, KeyError, TypeError):
                counts = {"raw_ssh": 0, "remote_cli": 0}
            for kind, _ in found:
                counts[kind] += 1
            path.write_text(json.dumps(counts) + "\n", encoding="utf-8")
            path.chmod(0o600)
    except OSError:
        pass


def main() -> int:
    command = command_from(read_payload())
    found = list(invocations(command))
    count(found)
    messages = [advisory(*value) for kind, value in found if kind == "raw_ssh" and value]
    if messages:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "\n".join(messages)}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
