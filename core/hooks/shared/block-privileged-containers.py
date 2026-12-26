#!/usr/bin/env python3
"""PreToolUse hook: block `docker run` and `docker create` with --privileged.

A privileged container shares the host kernel and devices. An init system in
one rewrites host sysctls and takes over host terminals. The check covers what
the agent runs directly, through a shell string, a common launcher or ssh. It
does not read scripts or Compose files.
"""
from __future__ import annotations

import re
import sys
from pathlib import PurePosixPath

# Codex may execute hooks through a source symlink; keep the checkout clean.
sys.dont_write_bytecode = True

from hook_common import (
    ALLOW,
    SHELL_HEREDOC_EXECUTORS,
    command_from,
    emit_block,
    invocation_is_opaque,
    invocation_tokens,
    nested_shell_payload,
    read_payload,
    scoped_simple_commands_with_nested_shells,
    strict_guard_readings,
    shell_c_payload,
)

BLOCK_REASON = (
    "Do not start a container with --privileged: it shares the host kernel and "
    "devices, so an init system inside it changes host sysctls and logins.\n"
    "Use one of these instead: a fake `systemctl` result in a unit test, "
    "`systemd-analyze verify <unit>`, `systemd-run --user`, or an unprivileged "
    "LXD container.\n"
    "There is no override. If none of these fits, report the need to your "
    "dispatcher."
)

DOCKER_OPTIONS_WITH_VALUE = {
    "--config", "--context", "--host", "--log-level",
    "--tlscacert", "--tlscert", "--tlskey",
    "-c", "-H", "-l",
}
# Every other `docker run` / `docker create` option takes a value.
RUN_FLAGS = {
    "--detach", "--disable-content-trust", "--help", "--init", "--interactive",
    "--no-healthcheck", "--oom-kill-disable", "--publish-all", "--quiet",
    "--read-only", "--rm", "--sig-proxy", "--tty", "--use-api-socket",
}
RUN_SHORT_FLAGS = set("diPqt")
FALSE_VALUES = {"0", "f", "F", "false", "False", "FALSE"}
# A word that is only expansions can stand for options, so it is not the image.
EXPANSION = re.compile(r"(?:\$\w+|\$\{[^}]*\}|\$\[\w+\]|\$[@*])+")
# Launchers `invocation_tokens` does not unwrap.
LAUNCHERS = {"flock", "remote-cli", "setsid", "stdbuf", "systemd-run", "timeout"}
# Not shells, but `-c` takes a shell string.
SHELL_STRING_COMMANDS = {"flock", "sg", "su"}
# Command words worth reading behind a launcher.
INSPECTED = {"docker", "eval", "ssh"} | SHELL_HEREDOC_EXECUTORS | SHELL_STRING_COMMANDS
SSH_OPTIONS_WITH_VALUE = set("BbcDEeFIiJLlmOoPpQRSWw")
# More shell strings than this in one command are refused unread.
MAX_SOURCES = 32


def basename(token: str) -> str:
    return PurePosixPath(token).name


def run_arguments(invocation: list[str]) -> list[str] | None:
    """Return what follows `docker [container] run|create`, else None."""
    if basename(invocation[0]) != "docker":
        return None
    index = 1
    while index < len(invocation) and (
        invocation[index].startswith("-") or EXPANSION.fullmatch(invocation[index])
    ):
        index += 2 if invocation[index] in DOCKER_OPTIONS_WITH_VALUE else 1
    if invocation[index:index + 1] == ["container"]:
        index += 1
    if invocation[index:index + 1] not in (["run"], ["create"]):
        return None
    return invocation[index + 1:]


def is_privileged_run(invocation: list[str]) -> bool:
    """Read options up to the image; later words belong to the container."""
    arguments = run_arguments(invocation) or []
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if EXPANSION.fullmatch(token):
            index += 1
            continue
        if token == "--" or not token.startswith("-"):
            return False
        name, has_value, value = token.partition("=")
        if name == "--privileged":
            # The last occurrence wins, but a repeated flag is not a real case.
            return not has_value or value not in FALSE_VALUES
        if token.startswith("--"):
            takes_next = not has_value and name not in RUN_FLAGS
        else:
            # `-itv SRC:DST`: the first option with a value ends the cluster.
            letters = token[1:].lstrip("".join(RUN_SHORT_FLAGS))
            takes_next = len(letters) == 1
        index += 2 if takes_next else 1
    return False


def skip_ssh_options(words: list[str]) -> list[str]:
    index = 0
    while index < len(words) and words[index].startswith("-") and words[index] != "--":
        value_at = next(
            (at for at, letter in enumerate(words[index]) if letter in SSH_OPTIONS_WITH_VALUE),
            None,
        )
        index += 2 if value_at == len(words[index]) - 1 else 1
    return words[index:]


def ssh_remote_commands(arguments: list[str]) -> list[str]:
    """Return each possible remote command; ssh joins its words into one string."""
    commands = []
    words = skip_ssh_options(arguments)
    while words:
        if words[0] == "--":
            words = words[1:]
        remote = skip_ssh_options(words[1:])
        commands.append(" ".join(remote[1:] if remote[:1] == ["--"] else remote))
        # An expansion is the host, or it holds options and the host follows.
        if not words or not EXPANSION.fullmatch(words[0]):
            break
        words = skip_ssh_options(words[1:])
    return commands


def shell_sources(invocation: list[str]) -> list[str]:
    """Return the shell strings that this command can run, here or over ssh."""
    name = basename(invocation[0])
    if name == "ssh":
        return ssh_remote_commands(invocation[1:])
    if name not in SHELL_STRING_COMMANDS:
        return [nested_shell_payload(invocation) or ""]
    for index, token in enumerate(invocation):
        option, has_value, value = token.partition("=")
        if option in {"--command", "--session-command"}:
            return [value] if has_value else invocation[index + 1:index + 2]
    payload = shell_c_payload(invocation)
    if payload is None and name == "sg":
        # `sg GROUP COMMAND` does not need -c.
        payload = invocation[-1]
    return [payload or ""]


def runs_privileged_container(command: str) -> bool:
    pending = [command]
    seen: set[str] = set()
    while pending:
        source = pending.pop()
        if "--privileged" not in source or source in seen:
            continue
        if len(seen) == MAX_SOURCES:
            return True
        seen.add(source)
        for words, _scope in scoped_simple_commands_with_nested_shells(
            source, strict=True, drop_redirections=True
        ):
            invocation = invocation_tokens(words)
            if not invocation:
                continue
            candidates = [invocation]
            if basename(invocation[0]) in LAUNCHERS or invocation_is_opaque(invocation):
                # Every later launcher is a suffix too, so one pass reads them all.
                candidates += [
                    invocation[index:]
                    for index in range(1, len(invocation))
                    if basename(invocation[index]) in INSPECTED
                ]
            for candidate in candidates:
                if is_privileged_run(candidate):
                    return True
                pending += shell_sources(candidate)
    return False


def main() -> int:
    command = command_from(read_payload())
    if "--privileged" in command and any(
        runs_privileged_container(source) for source in strict_guard_readings(command)
    ):
        emit_block(BLOCK_REASON)
    return ALLOW


if __name__ == "__main__":
    sys.exit(main())
