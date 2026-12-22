#!/usr/bin/env python3
"""Refuse common shell commands that print sensitive files or environment values."""
from __future__ import annotations

import fnmatch
import os
import re
import shlex
import sys
from pathlib import Path

sys.dont_write_bytecode = True
from hook_common import (
    ALLOW,
    SimpleCommand,
    command_from,
    effective_workdir,
    emit_block,
    invocation_tokens,
    invocation_without_redirections,
    output_redirect_targets,
    read_payload,
    scoped_simple_commands_with_nested_shells,
)

PATTERN_ENV = "AGENT_RUNTIME_SENSITIVE_PATH_PATTERNS"
# A leading `!` marks an exception to the other patterns.
DEFAULT_PATTERNS = (
    "*.env", "*.enc.*", "/proc/*/environ",
    "~/.ssh/*", "!~/.ssh/config", "!~/.ssh/known_hosts", "!~/.ssh/*.pub",
)
READERS = frozenset({"cat", "awk", "sed", "head", "tail", "less", "bat"})
# Stages that still show a token value piped into them.
TEXT_FILTERS = READERS | {"tee", "grep", "rg", "cut", "sort", "tr", "fold", "rev", "base64", "xxd", "od"}
TOKEN_NAME = re.compile(r"\w*_TOKEN")
# `${NAME:+word}` and `${#NAME}` never expand to the value.
TOKEN_VALUE = re.compile(r"\$(?:\w*_TOKEN\b|\{\w*_TOKEN(?!:?\+|\w))")


def sensitive_patterns() -> tuple[str, ...]:
    configured = os.environ.get(PATTERN_ENV)
    return tuple(configured.splitlines()) if configured is not None else DEFAULT_PATTERNS


def matches_path(argument: str, cwd: Path, patterns: tuple[str, ...]) -> bool:
    path = os.path.expanduser(os.path.expandvars(argument))
    if not os.path.isabs(path):
        path = os.path.join(str(cwd), path)
    path = os.path.normpath(path)
    paths = (path, os.path.realpath(path))
    sensitive = [os.path.expanduser(pattern) for pattern in patterns if pattern[:1] not in {"", "!"}]
    exceptions = [os.path.expanduser(pattern[1:]) for pattern in patterns if pattern.startswith("!")]
    return any(
        any(fnmatch.fnmatchcase(candidate, pattern) for pattern in sensitive)
        and not any(fnmatch.fnmatchcase(candidate, pattern) for pattern in exceptions)
        for candidate in paths
    )


def environment_read(simple: list[str]) -> list[str] | None:
    """Return the names a command prints from an environment; ``[]`` means all."""
    words = invocation_without_redirections(simple)
    invocation = invocation_tokens(words)
    if not invocation:
        # The parser resolves `env` without a command to an empty invocation.
        lists = any(Path(word).name == "env" for word in words)
        return [] if lists and not {"-v", "-V", "--version", "--help"} & set(words) else None
    name, args = Path(invocation[0]).name, invocation[1:]
    if name == "printenv":
        return [arg for arg in args if not arg.startswith("-")]
    if name == "set" and not args:
        return []
    if name in {"export", "declare", "typeset"}:
        names = [arg for arg in args if not re.fullmatch(r"-[px]+", arg)]
        return names if not names or "-p" in args else None
    if name == "tmux":
        for index, arg in enumerate(args):
            if arg in {"show-environment", "showenv"}:
                rest = args[index + 1 :]
                return [
                    word for position, word in enumerate(rest)
                    if not word.startswith("-") and (position == 0 or rest[position - 1] != "-t")
                ]
    return None


def writes_to_file(simple: list[str]) -> bool:
    return any(
        stdout and (target == "/dev/null" or not target.startswith("/dev/"))
        for target, stdout in output_redirect_targets(simple)
    )


def drops_values(simple: list[str]) -> bool:
    """Recognize a filter that keeps only names or counts of ``NAME=value`` lines."""
    invocation = invocation_tokens(simple)
    if not invocation:
        return False
    name, args = Path(invocation[0]).name, invocation[1:]
    if name == "wc":
        return True
    if name == "grep":
        if any(re.fullmatch(r"-[a-zA-Z]*[cq][a-zA-Z]*|--count|--quiet", arg) for arg in args):
            return True
        return re.fullmatch(r"-E?oE? \^\[(\^=|\w[\w-]*)\][*+]", " ".join(args)) is not None
    joined = " ".join(arg for arg in args if arg not in {"-s", "-z"})
    if name == "cut":
        return re.fullmatch(r"-d ?= -f ?1|-f ?1 -d ?=", joined) is not None
    if name == "sed":
        return re.fullmatch(r"(-[nEe] )?s(.)=\.\*\2\2[gp]?", joined) is not None
    if name == "awk":
        return re.fullmatch(r"-F ?= \{ ?print \$1;? ?\}", joined) is not None
    return False


def prints_environment_values(simple: list[str]) -> bool:
    if writes_to_file(simple):
        return False
    following = simple.piped_to if isinstance(simple, SimpleCommand) else None
    names = environment_read(simple)
    if names == []:
        while following is not None:
            if drops_values(following):
                return False
            following = following.piped_to
        return True
    if names is None:
        invocation = invocation_tokens(simple)
        if not invocation or invocation[0] not in {"echo", "printf", "print"}:
            return False
        exposed = any(TOKEN_VALUE.search(arg) for arg in invocation[1:])
    else:
        exposed = any(TOKEN_NAME.fullmatch(name) for name in names)
    if not exposed or following is None:
        return exposed
    target = invocation_tokens(following)
    return bool(target) and Path(target[0]).name in TEXT_FILTERS and not drops_values(following)


def main() -> int:
    payload = read_payload()
    cwd_by_scope = {(): effective_workdir(payload)}
    patterns = sensitive_patterns()
    for simple, scope in scoped_simple_commands_with_nested_shells(command_from(payload), strict=True):
        if scope not in cwd_by_scope:
            cwd_by_scope[scope] = cwd_by_scope.get(scope[:-1], cwd_by_scope[()])
        cwd = cwd_by_scope[scope]
        if prints_environment_values(simple):
            emit_block(
                "Printing environment values blocked: they would stay in the transcript. "
                "List names with awk 'BEGIN { for (name in ENVIRON) print name }' or append | cut -d= -f1, "
                "read one ordinary variable with printenv NAME, and test a token with ${NAME:+set}."
            )
            return ALLOW
        invocation = invocation_tokens(simple)
        if invocation and invocation[0] == "cd":
            args = invocation[1:]
            while args and args[0] in {"-L", "-P", "-e"}:
                args = args[1:]
            if args and args[0] == "--":
                args = args[1:]
            if len(args) <= 1 and args != ["-"]:
                target = os.path.expanduser(os.path.expandvars(args[0] if args else "~"))
                cwd_by_scope[scope] = Path(os.path.abspath(os.path.join(cwd, target)))
            continue
        if not invocation or Path(invocation[0]).name not in READERS:
            continue
        if Path(invocation[0]).name == "sed" and any(
            re.match(r"-[nErsz]*i|--in-place", arg) for arg in invocation[1:]
        ):
            continue
        written = {target for target, _stdout in output_redirect_targets(invocation)}
        operands = []
        end_options = False
        for arg in invocation[1:]:
            if arg in written:
                continue
            if arg == "--" and not end_options:
                end_options = True
            elif end_options or not arg.startswith("-"):
                operands.append(arg)
        if any(matches_path(arg, cwd, patterns) for arg in operands):
            helper = shlex.quote(str(Path(__file__).with_name("secret-structure")))
            emit_block(f"Sensitive file read blocked. Use {helper} <file> to inspect names and line counts, or grep -c for counts.")
            return ALLOW
    return ALLOW


if __name__ == "__main__":
    sys.exit(main())
