#!/usr/bin/env python3
"""PreToolUse hook: block `docker run` and `docker create` with --privileged.

A privileged container shares the host kernel and devices. An init system in
one rewrites host sysctls and takes over host terminals. The check covers what
the agent runs directly, through a shell string, a common launcher or ssh. It
does not read scripts or Compose files.
"""
from __future__ import annotations

import sys
from pathlib import PurePosixPath

# Codex may execute hooks through a source symlink; keep the checkout clean.
sys.dont_write_bytecode = True

from hook_common import (
    ALLOW,
    command_from,
    emit_block,
    invocation_is_opaque,
    invocation_tokens,
    read_payload,
    simple_commands_with_nested_shells,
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
# Launchers `invocation_tokens` does not unwrap.
LAUNCHERS = {"remote-cli", "systemd-run", "timeout"}
MAX_REMOTE_DEPTH = 3


def basename(token: str) -> str:
    return PurePosixPath(token).name


def run_arguments(invocation: list[str]) -> list[str] | None:
    """Return what follows `docker [container] run|create`, else None."""
    if basename(invocation[0]) != "docker":
        return None
    index = 1
    while index < len(invocation) and invocation[index].startswith("-"):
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


def runs_privileged_container(command: str, depth: int = 0) -> bool:
    for tokens in simple_commands_with_nested_shells(command, strict=True):
        invocation = invocation_tokens(tokens)
        if not invocation:
            continue
        if is_privileged_run(invocation):
            return True
        tails = [invocation[index:] for index in range(1, len(invocation))]
        if basename(invocation[0]) == "ssh":
            # ssh joins its operands into one remote shell command.
            if depth < MAX_REMOTE_DEPTH and any(
                runs_privileged_container(" ".join(tail), depth + 1) for tail in tails
            ):
                return True
        elif basename(invocation[0]) in LAUNCHERS or invocation_is_opaque(invocation):
            if any(is_privileged_run(tail) for tail in tails):
                return True
    return False


def main() -> int:
    command = command_from(read_payload())
    if "--privileged" in command and runs_privileged_container(command):
        emit_block(BLOCK_REASON)
    return ALLOW


if __name__ == "__main__":
    sys.exit(main())
