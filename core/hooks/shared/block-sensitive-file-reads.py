#!/usr/bin/env python3
"""Refuse common shell commands that print sensitive files or environment values."""
from __future__ import annotations

import fnmatch
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True
from hook_common import (
    ALLOW,
    command_from,
    effective_workdir,
    emit_block,
    invocation_tokens,
    invocation_without_redirections,
    is_assignment,
    launcher_candidates,
    nested_shell_payload,
    output_redirect_targets,
    read_payload,
    scoped_simple_commands_with_nested_shells,
    shell_sources,
    strict_guard_readings,
)

PATTERN_ENV = "AGENT_RUNTIME_SENSITIVE_PATH_PATTERNS"
# A leading `!` marks an exception to the other patterns.
DEFAULT_PATTERNS = (
    "*.env", "*.enc.*", "~/.ssh/*",
    "!~/.ssh/config", "!~/.ssh/known_hosts", "!~/.ssh/*.pub",
)
READERS = frozenset({"cat", "awk", "sed", "head", "tail", "less", "bat"})
# Stages that still show a value piped into them.
TEXT_FILTERS = READERS | {
    "tee", "grep", "rg", "cut", "sort", "uniq", "tr", "fold", "rev", "strings", "base64", "xxd", "od",
}
ENVIRON_FILE = re.compile(r"/proc/[^/]+/environ")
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


def redirected_words(simple: list[str], operator: str) -> list[str]:
    """Return the words attached to one input redirection operator."""
    found = []
    for index, token in enumerate(simple):
        match = re.fullmatch(rf"\d*{operator}([^<&].*)?", token)
        if match:
            found += [match.group(1)] if match.group(1) else simple[index + 1 : index + 2]
    return found


def command_words(simple: list[str]) -> tuple[str, list[str]]:
    invocation = invocation_tokens(invocation_without_redirections(simple))
    return (Path(invocation[0]).name, invocation[1:]) if invocation else ("", [])


def environment_read(simple: list[str]) -> list[str] | None:
    """Return the names a command prints from an environment; ``[]`` means all."""
    words = invocation_without_redirections(simple)
    name, args = command_words(simple)
    if any(ENVIRON_FILE.fullmatch(path) for path in [*words, *redirected_words(simple, "<")]):
        return [] if name in TEXT_FILTERS or Path(words[0]).name == "xargs" else None
    if not name:
        # The parser resolves `env` without a command to an empty invocation.
        lists = any(Path(word).name == "env" for word in words if not is_assignment(word))
        return [] if lists and not {"-v", "-V", "--version", "--help"} & set(words) else None
    options = "".join(arg for arg in args if arg.startswith("-"))
    names = [arg for arg in args if not arg.startswith("-")]
    if name == "printenv":
        return names
    if name == "set" and not args:
        return []
    if name in {"export", "declare", "typeset"} and "f" not in options.lower():
        return names if not names or "p" in options else None
    if name == "tmux":
        for index, arg in enumerate(args):
            # tmux accepts any unambiguous prefix of a command name.
            if re.fullmatch(r"showenv|show-e[a-z]*", arg):
                rest = args[index + 1 :]
                return [
                    word for position, word in enumerate(rest)
                    if not word.startswith("-") and (position == 0 or rest[position - 1] != "-t")
                ]
    return None


# Accept one known projection. Searching for a safe field would also accept a
# second action, a template pipeline, or a lookup into the whole configuration.
INSPECT_FORMAT = re.compile(
    r"\{\{\s*(?:(?:json\s+)?\.(?:State(?:\.\w+)*|Image(?:Name)?|Config\.Image|"
    r"(?:Config\.)?Labels(?:\.\w+)?|Config\.ExposedPorts|NetworkSettings\.Ports|HostConfig\.PortBindings)"
    r'|index\s+\.(?:Config\.Labels|NetworkSettings\.Ports)\s+"[\w./-]+")\s*\}\}'
)


def safe_inspect(args: list[str]) -> bool:
    """Inspect options can follow the object name, but never a bare --."""
    kind = template = None
    words = iter(args)
    for word in words:
        if word == "--":
            break
        if not word.startswith("-") or word in {"--size", "-s", "--latest", "-l"}:
            continue
        option, equals, value = word.partition("=")
        if option == "--type" and kind is None:
            kind = value if equals else next(words, "")
        elif option in {"--format", "-f"} and template is None:
            template = value if equals else next(words, "")
        elif word.startswith("-f") and template is None:
            template = word[2:]
        else:
            return False
    if template is None:
        return kind in {"network", "volume"}
    return INSPECT_FORMAT.fullmatch(template) is not None


def after_options(args: list[str], short_values: str, *long_values: str) -> list[str]:
    """Skip leading options, including short clusters with an attached value."""
    index = 0
    while index < len(args) and args[index].startswith("-"):
        word = args[index]
        index += 1
        if word == "--":
            break
        if word.startswith("--"):
            if word in long_values:
                index += 1
        else:
            for pos, letter in enumerate(word[1:], 1):
                if letter in short_values:
                    if pos == len(word) - 1:
                        index += 1
                    break
    return args[index:]


def exec_prints_environment(words: list[str]) -> bool:
    name, _ = command_words(words)
    # A bare env resolves to no command, unlike env used as a launcher.
    return name == "printenv" or (not name and environment_read(words) == [])


def container_environment_read(simple: list[str]) -> bool:
    pending = [simple]
    seen: set[str] = set()
    while pending:
        invocation = invocation_tokens(invocation_without_redirections(pending.pop()))
        if not invocation:
            continue
        for candidate in launcher_candidates(invocation, {"docker", "podman"}):
            if Path(candidate[0]).name in {"docker", "podman"}:
                if container_command_prints_environment(candidate[1:]):
                    return True
                continue
            for source in shell_sources(candidate):
                if source and source not in seen:
                    seen.add(source)
                    pending.extend(
                        words for words, _ in scoped_simple_commands_with_nested_shells(source, strict=True)
                    )
    return False


def container_command_prints_environment(args: list[str]) -> bool:
    args = after_options(
        args, "cHl", "--config", "--context", "--host", "--log-level",
        "--tlscacert", "--tlscert", "--tlskey", "--connection", "--url",
    )
    if args[:1] == ["container"] or args[:2] == ["image", "inspect"]:
        args = args[1:]
    if args[:1] == ["inspect"]:
        return not safe_inspect(args[1:])
    if args[:1] != ["exec"]:
        return False
    # exec passes argv verbatim. Only a shell inside it interprets a script.
    target = after_options(
        args[1:], "euw", "--detach-keys", "--env", "--env-file", "--user", "--workdir",
    )[1:]
    if exec_prints_environment(target):
        return True
    source = nested_shell_payload(invocation_tokens(target))
    return bool(source) and any(
        exec_prints_environment(words)
        for words, _ in scoped_simple_commands_with_nested_shells(source, strict=True)
    )


def writes_to_file(simple: list[str]) -> bool:
    return any(
        stdout and (target == "/dev/null" or not target.startswith("/dev/"))
        for target, stdout in output_redirect_targets(simple)
    )


def drops_values(simple: list[str]) -> bool:
    """Recognize a filter that keeps only names or counts of ``NAME=value`` lines."""
    name, args = command_words(simple)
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


def pipeline(simple: list[str]) -> list[list[str]]:
    stages = [simple]
    while getattr(stages[-1], "piped_to", None) is not None:
        stages.append(stages[-1].piped_to)
    return stages


def prints_environment_values(simple: list[str], captured: bool) -> bool:
    """Tell whether the output shows values; ``captured`` ones come from a substitution."""
    stages = pipeline(simple)
    if any(getattr(stage, "case_label", False) for stage in stages):
        return False
    names = environment_read(simple)
    if names:
        exposed = any(TOKEN_NAME.fullmatch(name) for name in names)
    elif names is None:
        name, args = command_words(simple)
        text = args if name in {"echo", "printf", "print"} else []
        if name in TEXT_FILTERS:
            text = redirected_words(simple, "<<<")
        exposed = bool(text) and (captured or any(TOKEN_VALUE.search(word) for word in text))
    else:
        exposed = True
    if not exposed or any(writes_to_file(stage) or drops_values(stage) for stage in stages):
        return False
    # A program that consumes one token keeps it; a full listing must lose its values first.
    return names == [] or all(command_words(stage)[0] in TEXT_FILTERS for stage in stages[1:])


def main() -> int:
    payload = read_payload()
    # A scope must mean a substitution here, so judge each here-document reading
    # alone. Either can refuse the command.
    for command in strict_guard_readings(command_from(payload)):
        reason = block_reason(payload, command, by_line=False)
        if not reason and "<<" in command:
            reason = block_reason(payload, command, by_line=True)
        if reason:
            emit_block(reason)
            break
    return ALLOW


def block_reason(payload: dict[str, Any], command: str, *, by_line: bool) -> str:
    cwd_by_scope = {(): effective_workdir(payload)}
    patterns = sensitive_patterns()
    captured: set[tuple[int, ...]] = set()
    for simple, scope in scoped_simple_commands_with_nested_shells(
        command, strict=True, strip_heredocs=True, by_line=by_line
    ):
        if scope not in cwd_by_scope:
            cwd_by_scope[scope] = cwd_by_scope.get(scope[:-1], cwd_by_scope[()])
        cwd = cwd_by_scope[scope]
        inner = {child for child in captured if child[:-1] == scope and child}
        captured -= inner
        if container_environment_read(simple):
            return (
                "Printing container environment values blocked. Use docker port, "
                "docker ps --format, or docker inspect --format '{{.State.Health.Status}}' "
                "to request one safe field."
            )
        if prints_environment_values(simple, bool(inner)):
            if scope:
                captured.add(scope)
                continue
            return (
                "Printing environment values blocked: they would stay in the transcript. "
                "List names with awk 'BEGIN { for (name in ENVIRON) print name }' or env -0 | cut -z -d= -f1, "
                "read one ordinary variable with printenv NAME, and test a token with ${NAME:+set}."
            )
        invocation = invocation_tokens(invocation_without_redirections(simple))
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
        operands = redirected_words(simple, "<")
        end_options = False
        for arg in invocation[1:]:
            if arg == "--" and not end_options:
                end_options = True
            elif end_options or not arg.startswith("-"):
                operands.append(arg)
        if any(matches_path(arg, cwd, patterns) for arg in operands):
            helper = shlex.quote(str(Path(__file__).with_name("secret-structure")))
            return f"Sensitive file read blocked. Use {helper} <file> to inspect names and line counts, or grep -c for counts."
    return ""


if __name__ == "__main__":
    sys.exit(main())
