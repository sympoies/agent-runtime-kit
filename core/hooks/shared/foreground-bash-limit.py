#!/usr/bin/env python3
"""Deny Claude Bash calls that would stall the turn.

Two kinds are denied: long foreground calls, and calls with a zsh parameter
expansion flag.

Claude Code Bash calls carry a timeout (milliseconds, default 120000) and a
run_in_background flag. A foreground call whose timeout exceeds the foreground
limit keeps the whole turn waiting for no benefit: background calls survive
across turns and notify on exit. Over-limit calls are denied with a three-line
message. The escape hatch AGENT_RUNTIME_ALLOW_LONG_FOREGROUND=<non-blank
reason> lets a call that must keep the turn open through, and the reason goes
to the hook audit file so exceptions can be counted and the rule revisited.

Cheap by design: no subprocesses and no file reads beyond the hook_common
payload parse. The audit file is touched only when the escape hatch is used.

Claude Code cannot parse a zsh flag such as ``${(f)name}``, so it opens the
dangerous-removal dialog even in bypass mode (observed on 2.1.354) and waits
for an answer. No allow decision or rule skips that dialog; a denial returns at
once with a rewrite hint. This hook never approves a call.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
from hook_common import (
    command_from,
    emit_block,
    has_zsh_expansion_flag,
    is_assignment,
    read_payload,
    simple_commands_with_nested_shells,
)

ALLOW_ENV = "AGENT_RUNTIME_ALLOW_LONG_FOREGROUND"
MAX_SECONDS_ENV = "AGENT_RUNTIME_FOREGROUND_MAX_SECONDS"
DEFAULT_MAX_SECONDS = 180
ZSH_FLAG_MESSAGE = (
    "This command uses a zsh expansion flag, `${(...)...}`. Claude Code cannot "
    "parse it and would stop for a permission prompt.\n"
    "Rewrite it in syntax that bash and zsh both read. To loop over lines: "
    "`while IFS= read -r line; do ...; done <<< \"$text\"`. For other flags, "
    "use a tool such as `tr`, `sort` or `awk`."
)


def foreground_max_seconds() -> int:
    """Return the configured foreground limit; invalid values use the default."""
    raw = os.environ.get(MAX_SECONDS_ENV, "").strip()
    try:
        seconds = int(raw)
    except ValueError:
        return DEFAULT_MAX_SECONDS
    return seconds if seconds > 0 else DEFAULT_MAX_SECONDS


def duration_label(seconds: float) -> str:
    # Non-finite values (JSON 1e999 parses to infinity, NaN is NaN) have no
    # integer form; label them instead of raising so the deny message stays
    # total (kit#491).
    if not math.isfinite(seconds):
        return "an unbounded duration"
    if seconds >= 60 and seconds == int(seconds) and int(seconds) % 60 == 0:
        return f"{int(seconds) // 60} min"
    if seconds == int(seconds):
        return f"{int(seconds)} s"
    return f"{seconds:g} s"


def deny_message(requested_seconds: float, limit_seconds: int) -> str:
    return (
        f"Foreground limit is {duration_label(limit_seconds)} "
        f"(this call asks for {duration_label(requested_seconds)}). "
        "Re-run with run_in_background: true and end the turn; you are "
        "notified when it exits. Do not sleep or poll.\n"
        "If the next step needs the result, still background it and "
        "continue after the notification.\n"
        f"Exception: prefix {ALLOW_ENV}=<reason> only when the command "
        "must keep this turn open."
    )


def escape_reason(command: str) -> str | None:
    """Return the escape-hatch reason from a leading assignment, else None.

    Follows shell assignment semantics: the reason is the token value after
    the first ``=``, so unquoted multi-word text after an unquoted ``=`` is
    several words of which only the first is the value. The value is stripped
    of surrounding whitespace; an empty or whitespace-only reason returns
    ``""`` and the caller denies it. Only leading assignments of a simple
    command count, so a command that merely mentions the variable (for
    example ``echo``) does not earn the escape.
    """
    if f"{ALLOW_ENV}=" not in command:
        return None
    for tokens in simple_commands_with_nested_shells(command, strict=True):
        for token in tokens:
            if not is_assignment(token):
                break
            name, _, value = token.partition("=")
            if name == ALLOW_ENV:
                return value.strip()
    return None


def audit_escape(reason: str) -> None:
    """Append the exception reason to the hook audit file. Best-effort."""
    configured = os.environ.get("AGENT_RUNTIME_FOREGROUND_EXCEPTION_DIR", "").strip()
    root = (
        Path(configured)
        if configured
        else Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        / "foreground-bash-limit"
    )
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = root / "exceptions.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            handle.write(json.dumps({"reason": reason}) + "\n")
            path.chmod(0o600)
    except OSError:
        pass


def main() -> int:
    payload = read_payload()
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    if has_zsh_expansion_flag(command_from(payload)):
        emit_block(ZSH_FLAG_MESSAGE)
        return 0
    background = tool_input.get("run_in_background")
    # True is backgrounded. An absent or False value is a foreground call to
    # enforce. Any other non-bool shape fails open, per the shared hooks'
    # conservative-allow philosophy.
    if background is True:
        return 0
    if background is not False and background is not None and not isinstance(background, bool):
        return 0
    timeout = tool_input.get("timeout")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return 0
    limit = foreground_max_seconds()
    try:
        requested = timeout / 1000
    except OverflowError:
        # An integer too large for float raises inside the division itself,
        # before any guard can run. Treat it as unbounded so the isfinite
        # guard below denies it as over the limit (kit#491).
        requested = math.inf
    # A non-finite timeout has no finite duration to compare against the
    # limit; treat it as over the limit so the hook fails closed instead of
    # crashing in the deny message (kit#491).
    if math.isfinite(requested) and requested <= limit:
        return 0
    command = tool_input.get("command")
    reason = escape_reason(command if isinstance(command, str) else "")
    if not reason:
        emit_block(deny_message(requested, limit))
        return 0
    audit_escape(reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())