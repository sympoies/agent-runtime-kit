"""Shared helpers for product hook scripts.

Hooks should be conservative: if the input payload is missing or has an
unknown shape, allow the tool call and let the normal tool/runtime validation
handle it. Mechanical guardrails should block only when the relevant command
or path is explicit in the payload.

The helpers intentionally fan out across the union of Codex and Claude payload
keys so the hook implementations can stay shared while product activation
stays in `targets/<product>/`.
"""

from __future__ import annotations

import collections
import contextlib
import fcntl
import functools
import hashlib
import itertools
import json
import os
import re
import shlex
import subprocess
import sys
import stat
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

ALLOW = 0
# Contract stems may begin with `.terminal-`; only these exact filenames are
# reserved for the cross-product terminal handshake.
TERMINAL_OWNER_MARKER_NAMES = frozenset(
    {".terminal-codex", ".terminal-claude", ".terminal-shared"}
)

# The supported per-user managed CLI root (NILS_WRAPPER_INSTALL_PREFIX). It is
# trusted next to the packaged prefixes rather than needing an explicit
# override: on Linux hosts the Homebrew prefix is owner-writable too, so this
# location is no weaker than what these hooks already accept. Binaries here are
# regular files, so callers pair it with a leaf-is-not-a-symlink check, exactly
# as they do for /usr/bin. That check must be anchored at the resolved directory
# rather than compared against the whole lexical path, or a symlinked ancestor
# — every path under macOS's `/var` — fails it for a reason unrelated to trust.
MANAGED_CLI_HOME_BIN = os.path.join("~", ".local", "nils-cli", "bin")


def managed_cli_home_bin() -> str:
    return os.path.expanduser(MANAGED_CLI_HOME_BIN)


def resolves_within_its_directory(lexical: str, resolved: str) -> bool:
    """Whether `lexical` is a regular entry of its own directory, not a link out of it.

    `os.path.realpath` resolves ancestor components as well as the leaf, so
    comparing it against the whole lexical path conflates "this binary is a
    symlink" — the property the trusted roots actually care about — with "some
    parent directory is a symlink", which is true of any path reached through a
    link (macOS resolves `/var` to `/private/var`) and says nothing about trust.
    The callers below have already established the directory's identity from its
    resolved form, so anchor the comparison there and let the leaf answer the
    only remaining question.

    This does relax one case: where the trusted bin *directory* is itself a
    symlink, the whole-path comparison used to refuse it. That refusal bought
    nothing, because `is_managed_cli_home_bin` resolves both sides and admits
    the directory anyway, and because anyone able to replace `~/.local/...`
    with a link can equally replace the binaries inside it. `/usr/bin` is
    unaffected either way: `realpath` cannot redirect it.
    """
    anchored = os.path.join(
        os.path.realpath(os.path.dirname(lexical)), os.path.basename(lexical)
    )
    return resolved == anchored


def is_managed_cli_home_bin(directory: str) -> bool:
    """Whether `directory` is the per-user managed CLI bin, lexical or resolved."""
    home_bin = managed_cli_home_bin()
    if directory == home_bin:
        return True
    try:
        return os.path.realpath(directory) == os.path.realpath(home_bin)
    except OSError:
        return False


def read_payload() -> dict[str, Any]:
    try:
        loaded = json.load(sys.stdin)
    except Exception:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def emit_block(reason: str) -> None:
    sys.stdout.write(json.dumps({"decision": "block", "reason": reason}))
    sys.stdout.write("\n")


def tool_input_dict(payload: Mapping[str, Any]) -> dict[str, Any]:
    tool_input = payload.get("tool_input", {})
    return dict(tool_input) if isinstance(tool_input, dict) else {}


def command_from(payload: Mapping[str, Any]) -> str:
    tool_input = payload.get("tool_input", {})
    if isinstance(tool_input, dict):
        command = tool_input.get("command", "")
        return command if isinstance(command, str) else str(command)
    return ""


# Workdir keys used across the union of Codex and Claude tool envelopes. A guard
# that resolves the working repository from the hook process cwd alone misgates a
# command whose effective workdir is elsewhere (issue #601 P0-4), so every guard
# resolves the workdir through the shared ``effective_workdir`` below.
WORKDIR_KEYS = frozenset(
    {"cwd", "current_working_directory", "workdir", "working_directory"}
)


def iter_workdir_values(value: Any) -> list[str]:
    """Every non-empty workdir-key string reachable in a nested mapping."""
    values: list[str] = []
    if not isinstance(value, Mapping):
        return values
    for key, nested in value.items():
        if key in WORKDIR_KEYS and isinstance(nested, str) and nested:
            values.append(nested)
        elif isinstance(nested, Mapping):
            values.extend(iter_workdir_values(nested))
    return values


# Bound the transcript read: the workdir lives in the newest event matching the
# call, so a tail read suffices while capping memory and latency now that the
# resolver runs inside the mutation/lease guards on every command.
MAX_TRANSCRIPT_BYTES = 4 * 1024 * 1024
CODEX_EXEC_PRAGMA_RE = re.compile(
    r"\A[ \t]*// @exec:[ \t]*(?P<options>[^\r\n]+)[ \t]*\r?\n"
)
CODEX_CUSTOM_EXEC_PREFIX_RE = re.compile(
    r"\A\s*(?:const\s+(?P<binding>[A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*"
    r"|(?P<rendered>text\(\s*(?P<grouped>\(\s*)?))?"
    r"await\s+tools\.exec_command\(\s*"
)
# One leading `const NAME = "<JSON string>"` declaration per match. The
# lookahead admits only a JSON string initializer, so the call's own
# `const r = await ...` binding never matches.
CODEX_CUSTOM_EXEC_BINDING_RE = re.compile(
    r"[ \t\r\n]*const[ \t\r\n]+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)"
    r"[ \t\r\n]*=[ \t\r\n]*(?=\")"
)
JS_IDENTIFIER_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
JS_LITERAL_WHITESPACE = " \t\r\n"
_JSON_DECODER = json.JSONDecoder()
# Diagnostics for a transcript event that matched this call but whose own
# workdir could not be decoded. Such a call may carry any workdir, so a session
# checkout must not stand in for it as attested.
TRANSCRIPT_CALL_WORKDIR_UNREADABLE = frozenset(
    {
        "transcript-arguments-malformed",
        "transcript-arguments-missing",
        "transcript-custom-input-ambiguous",
        "transcript-custom-input-malformed",
        "transcript-custom-input-missing",
        "transcript-custom-input-unrecognized",
    }
)
COMMAND_CONTEXT_SOURCES = frozenset(
    {
        "tool-input",
        "matching-transcript-call",
        "payload",
        "session-cwd",
        "managed-session-cwd",
        "process-cwd",
    }
)
MANAGED_SESSION_RECORD_MAX_BYTES = 64 * 1024
MANAGED_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class CommandContext(NamedTuple):
    """Canonical workdir plus its host-observable provenance.

    ``attested`` means the target came from an absolute provider/tool value for
    this call. It is deliberately false for process cwd, relative metadata, and
    a fallback selected after transcript-call matching failed. Consumers can
    therefore retain same-repository compatibility without silently treating a
    process-local fallback as an attested cross-repository target.

    ``diagnostic`` retains a fixed transcript lookup/parser reason even when
    an authenticated session record attests the fallback session root.
    ``call_workdir_unreadable`` is true when a matching call or pending outer
    call's own workdir could not be decoded. A ``managed-session-cwd``
    context then attests only the session root, not the call's target.
    """

    path: Path
    source: str
    attested: bool
    diagnostic: str | None = None
    call_workdir_unreadable: bool = False


class TranscriptWorkdirResult(NamedTuple):
    value: str | None
    diagnostic: str | None


def _custom_exec_remainder_is_canonical(
    remainder: str,
    binding: str | None,
    *,
    rendered: bool = False,
    grouped: bool = False,
) -> bool:
    """Recognize the tiny supported wrapper suffix in one linear scan.

    Every accepted suffix is a fixed token sequence that only renders this
    call's own result, so none can issue a second exec call that would share
    this call's transcript entry. ``rendered`` closes a
    ``text(await tools.exec_command(...))`` prefix, and ``grouped`` its
    ``text((await tools.exec_command(...)).output)`` form.
    """

    def skip_space(index: int) -> int:
        while index < len(remainder) and remainder[index].isspace():
            index += 1
        return index

    def expect(index: int | None, *tokens: str) -> int | None:
        for token in tokens:
            if index is None:
                return None
            index = skip_space(index)
            if not remainder.startswith(token, index):
                return None
            index += len(token)
        return index

    def terminal(index: int | None) -> bool:
        if index is None:
            return False
        index = skip_space(index)
        if index < len(remainder) and remainder[index] == ";":
            index = skip_space(index + 1)
        return index == len(remainder)

    if rendered:
        closing = (")", ")", ".output", ")") if grouped else (")", ")")
        return terminal(expect(0, *closing))
    index = expect(0, ")")
    if index is None:
        return False
    if terminal(index):
        return True
    index = skip_space(index)
    if index < len(remainder) and remainder[index] == ";":
        index += 1
    if binding is None:
        return False
    # Codex 0.162.1 also renders the exit code after rendering the output.
    # Keep template interpolation exact: arbitrary expressions could execute
    # another command, so only this result's exit_code is readable here.
    renders = (
        (f"{binding}.output",),
        ("JSON.stringify", "(", binding, ")"),
        (binding,),
        (f"`exit_code=${{{binding}.exit_code}}`",),
    )
    while True:
        for render in renders:
            end = expect(expect(index, "text", "("), *render, ")")
            if end is not None:
                break
        else:
            return False
        if terminal(end):
            return True
        index = skip_space(end)
        if index < len(remainder) and remainder[index] == ";":
            index += 1
        elif "\n" not in remainder[end:index] and "\r" not in remainder[end:index]:
            return False


def _skip_js_literal_space(source: str, index: int) -> int:
    while index < len(source) and source[index] in JS_LITERAL_WHITESPACE:
        index += 1
    return index


def _js_literal_scalar(
    source: str, index: int, bindings: Mapping[str, str]
) -> tuple[Any, int] | None:
    """Decode a literal scalar or a name bound by a leading const declaration."""
    if source[index : index + 1] == "'":
        # Codex 0.162.1 also emits single-quoted scalar values. Translate only
        # their literal characters and JSON-compatible escapes (plus \') into
        # JSON; unknown JS escapes, line continuations and expressions stay
        # unreadable rather than acquiring JavaScript evaluation semantics.
        encoded = ['"']
        cursor = index + 1
        while cursor < len(source):
            char = source[cursor]
            cursor += 1
            if char == "'":
                encoded.append('"')
                try:
                    return json.loads("".join(encoded)), cursor
                except json.JSONDecodeError:
                    return None
            if char == '"':
                encoded.append('\\"')
            elif char == "\\":
                if cursor == len(source):
                    return None
                escaped = source[cursor]
                cursor += 1
                encoded.append("'" if escaped == "'" else "\\" + escaped)
            else:
                encoded.append(char)
        return None
    identifier = JS_IDENTIFIER_RE.match(source, index)
    if identifier is not None:
        name = identifier.group()
        if name in {"true", "false", "null"}:
            return {"true": True, "false": False, "null": None}[name], identifier.end()
        if name in bindings:
            return bindings[name], identifier.end()
        return None
    if index < len(source) and (source[index] in '"-' or "0" <= source[index] <= "9"):
        try:
            return _JSON_DECODER.raw_decode(source, index)
        except json.JSONDecodeError:
            return None
    return None


def _js_literal_object(
    source: str, bindings: Mapping[str, str]
) -> tuple[dict[str, Any], int] | None:
    """Decode a flat object literal in the JSON-compatible JavaScript subset.

    Keys are identifiers or JSON strings; values are JSON scalars,
    single-quoted literal strings with the same escape subset, or names
    bound by a leading ``const NAME = "<JSON string>"``. Within that subset a
    JSON decoder and a JavaScript engine read identical values, so the decoded
    workdir is the one the call runs with. Duplicate keys, nested values,
    spreads, computed keys, comments, and dynamic string forms are refused
    rather than interpreted. The scan is linear in the source length.
    """
    if source[:1] != "{":
        return None
    members: dict[str, Any] = {}
    index = _skip_js_literal_space(source, 1)
    while True:
        if source[index : index + 1] == "}":
            return members, index + 1
        if source[index : index + 1] == '"':
            try:
                key, index = _JSON_DECODER.raw_decode(source, index)
            except json.JSONDecodeError:
                return None
        else:
            identifier = JS_IDENTIFIER_RE.match(source, index)
            if identifier is None:
                return None
            key, index = identifier.group(), identifier.end()
        if key in members:
            return None
        index = _skip_js_literal_space(source, index)
        if source[index : index + 1] != ":":
            return None
        scalar = _js_literal_scalar(
            source, _skip_js_literal_space(source, index + 1), bindings
        )
        if scalar is None:
            return None
        members[key], index = scalar
        index = _skip_js_literal_space(source, index)
        if source[index : index + 1] == ",":
            index = _skip_js_literal_space(source, index + 1)
            continue
        if source[index : index + 1] != "}":
            return None


def _custom_exec_bindings(source: str) -> tuple[dict[str, str], int] | None:
    """Read leading ``const NAME = "<JSON string>"`` declarations.

    Each declaration ends at ``;`` or a line break, so the next statement is a
    new declaration or the exec call itself. A ``const`` binding cannot be
    reassigned, and nothing but further declarations may precede the call.
    """
    bindings: dict[str, str] = {}
    cursor = 0
    while (declaration := CODEX_CUSTOM_EXEC_BINDING_RE.match(source, cursor)) is not None:
        try:
            value, end = _JSON_DECODER.raw_decode(source, declaration.end())
        except json.JSONDecodeError:
            return None
        name = declaration.group("name")
        if not isinstance(value, str) or name in bindings:
            return None
        while end < len(source) and source[end] in " \t":
            end += 1
        if source[end : end + 1] == ";":
            end += 1
        elif source[end : end + 1] not in {"\n", "\r"}:
            return None
        bindings[name] = value
        cursor = end
    return bindings, cursor


def _custom_exec_arguments(
    event_payload: Mapping[str, Any],
) -> tuple[Mapping[str, Any] | None, str | None]:
    """Decode one canonical Codex custom-tool exec argument object.

    Current Codex transcripts wrap ``tools.exec_command`` in a small JavaScript
    orchestration input instead of exposing the legacy JSON ``arguments``
    field. Trust only an anchored call whose first argument is strict JSON or
    the flat JSON-compatible object-literal subset (see ``_js_literal_object``),
    preceded by nothing but string ``const`` declarations, and whose closing
    parenthesis follows that object. We deliberately do not evaluate
    JavaScript or search arbitrary source text for a ``workdir`` substring:
    either would let command content impersonate host context.
    """
    if (
        event_payload.get("type") != "custom_tool_call"
        or event_payload.get("name") != "exec"
    ):
        return None, "transcript-arguments-missing"
    source = event_payload.get("input")
    if not isinstance(source, str):
        return None, "transcript-custom-input-missing"
    pragma = CODEX_EXEC_PRAGMA_RE.match(source)
    if pragma is not None:
        try:
            pragma_options = json.loads(pragma.group("options"))
        except json.JSONDecodeError:
            return None, "transcript-custom-input-malformed"
        if not isinstance(pragma_options, Mapping):
            return None, "transcript-custom-input-malformed"
        source = source[pragma.end() :]
    elif source.lstrip().startswith("// @exec:"):
        return None, "transcript-custom-input-malformed"
    declared = _custom_exec_bindings(source)
    if declared is None:
        return None, "transcript-custom-input-malformed"
    bindings, declarations_end = declared
    source = source[declarations_end:]
    match = CODEX_CUSTOM_EXEC_PREFIX_RE.match(source)
    if match is None:
        return None, "transcript-custom-input-unrecognized"
    argument_source = source[match.end() :]
    try:
        parsed, end = _JSON_DECODER.raw_decode(argument_source)
    except json.JSONDecodeError:
        literal = _js_literal_object(argument_source, bindings)
        if literal is None:
            return None, "transcript-custom-input-malformed"
        parsed, end = literal
    if not isinstance(parsed, Mapping):
        return None, "transcript-custom-input-malformed"
    binding = match.group("binding")
    if binding is not None and binding in bindings:
        return None, "transcript-custom-input-ambiguous"
    if not _custom_exec_remainder_is_canonical(
        argument_source[end:],
        binding,
        rendered=match.group("rendered") is not None,
        grouped=match.group("grouped") is not None,
    ):
        return None, "transcript-custom-input-ambiguous"
    if not isinstance(parsed.get("cmd"), str):
        return None, "transcript-custom-input-malformed"
    workdir = parsed.get("workdir")
    if workdir is None:
        return {"cmd": parsed["cmd"]}, None
    if not isinstance(workdir, str) or not workdir:
        return None, "transcript-custom-input-malformed"
    # The exec_command schema owns cmd and workdir at the top level. Returning
    # only those fields prevents command or metadata content from impersonating
    # host context through the generic recursive envelope reader.
    return {"cmd": parsed["cmd"], "workdir": workdir}, None


def _transcript_tail_lines(transcript_path: str) -> list[str] | None:
    """Bounded tail of a transcript as lines, or None on ANY read error."""
    try:
        path = Path(transcript_path).expanduser()
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - MAX_TRANSCRIPT_BYTES)
            handle.seek(start)
            data = handle.read(MAX_TRANSCRIPT_BYTES)
        lines = data.decode("utf-8", errors="replace").splitlines()
        # Drop a leading partial line when the tail started mid-file; the newest
        # matching event we care about is at the end and stays intact.
        if start > 0 and lines:
            lines = lines[1:]
        return lines
    except Exception:
        return None


@functools.lru_cache(maxsize=64)
def _transcript_workdir_result(
    transcript_path: str, tool_use_id: str
) -> TranscriptWorkdirResult:
    """Raw workdir and a stable matching diagnostic from a bounded tail read.

    Cached per (path, call id) so repeated guard resolutions in one process read
    the transcript once. Reads only the tail (``MAX_TRANSCRIPT_BYTES``) and fails
    soft on ANY error (missing, unreadable, oversized/OOM, malformed) so a
    hostile or corrupt transcript can never crash a fail-closed guard. The
    context retains only a fixed diagnostic, never transcript contents.
    """
    lines = _transcript_tail_lines(transcript_path)
    if lines is None:
        return TranscriptWorkdirResult(None, "transcript-unavailable")
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        event_payload = event.get("payload") if isinstance(event, Mapping) else None
        if not isinstance(event_payload, Mapping):
            continue
        if event_payload.get("call_id") != tool_use_id:
            continue
        arguments = event_payload.get("arguments")
        if isinstance(arguments, str):
            try:
                parsed_arguments = json.loads(arguments)
            except json.JSONDecodeError:
                return TranscriptWorkdirResult(
                    None, "transcript-arguments-malformed"
                )
        else:
            parsed_arguments, diagnostic = _custom_exec_arguments(event_payload)
            if parsed_arguments is None:
                return TranscriptWorkdirResult(None, diagnostic)
        for value in iter_workdir_values(parsed_arguments):
            return TranscriptWorkdirResult(value, None)
        return TranscriptWorkdirResult(None, "transcript-workdir-missing")
    return TranscriptWorkdirResult(None, "transcript-call-mismatch")


@functools.lru_cache(maxsize=64)
def _pending_outer_call_workdir_result(
    transcript_path: str, command: str
) -> TranscriptWorkdirResult:
    """Workdir or fixed diagnostic of the pending outer exec for ``command``.

    Native Codex code mode reaches the hook with an independent nested ``exec-*``
    id that never appears in the transcript, which records only the outer call.
    The nested call is attributable to an outer call only when exactly one
    still-pending outer call carries a readable, single ``exec_command`` whose
    ``cmd`` equals the hook's command, and every such call names the same
    absolute workdir. A pending unreadable call, or conflicting workdirs,
    yield a fixed diagnostic so the target stays unattested.
    """
    lines = _transcript_tail_lines(transcript_path)
    if lines is None:
        return TranscriptWorkdirResult(None, "transcript-unavailable")
    if not command:
        return TranscriptWorkdirResult(None, "transcript-call-mismatch")
    finished: set[str] = set()
    outer_calls: list[Mapping[str, Any]] = []
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        event_payload = event.get("payload") if isinstance(event, Mapping) else None
        if not isinstance(event_payload, Mapping):
            continue
        event_type = event_payload.get("type")
        call_id = event_payload.get("call_id")
        if event_type == "custom_tool_call_output" and isinstance(call_id, str):
            finished.add(call_id)
        elif event_type == "custom_tool_call" and isinstance(call_id, str):
            outer_calls.append(event_payload)
    workdirs: set[str] = set()
    for event_payload in outer_calls:
        if event_payload.get("call_id") in finished:
            continue
        if event_payload.get("name") != "exec":
            continue
        arguments, diagnostic = _custom_exec_arguments(event_payload)
        if arguments is None:
            # A pending exec call that cannot be decoded may run this command
            # in any checkout, so the binding is ambiguous.
            return TranscriptWorkdirResult(None, diagnostic)
        if arguments.get("cmd") != command:
            continue
        workdir = arguments.get("workdir")
        if not isinstance(workdir, str) or not Path(workdir).is_absolute():
            return TranscriptWorkdirResult(None, "transcript-workdir-missing")
        workdirs.add(workdir)
    if len(workdirs) == 1:
        return TranscriptWorkdirResult(next(iter(workdirs)), None)
    return TranscriptWorkdirResult(
        None,
        "transcript-custom-input-ambiguous" if workdirs else "transcript-call-mismatch",
    )


def _context_from_value(
    value: str,
    *,
    source: str,
    inherited_diagnostic: str | None = None,
) -> CommandContext:
    expanded = Path(value).expanduser()
    absolute = expanded.is_absolute()
    path = expanded if absolute else Path.cwd() / expanded
    diagnostic = inherited_diagnostic
    if not absolute and diagnostic is None:
        diagnostic = "workdir-attestation-missing"
    return CommandContext(
        path.resolve(strict=False),
        source,
        absolute and diagnostic is None,
        diagnostic,
    )


def _managed_session_cwd() -> Path | None:
    """Return the authenticated managed-session cwd when it matches this process.

    Claude's Bash hook envelope does not consistently carry a per-call workdir.
    A target-rooted ``agent-session`` launch still has a durable private record,
    runtime incarnation, and process cwd. Treat that exact three-way match as
    host attestation without starting a subprocess or trusting prompt text.
    Malformed, replaced, symlinked, oversized, foreign-owned, or writable state
    fails soft to the ordinary un-attested process-cwd fallback.
    """
    session_id = os.environ.get("AGENT_SESSION_ID", "").strip()
    state_raw = os.environ.get("AGENT_SESSION_STATE_DIR", "").strip()
    runtime_id = os.environ.get("AGENT_SESSION_RUNTIME_ID", "").strip()
    if (
        not MANAGED_SESSION_ID_RE.fullmatch(session_id)
        or not state_raw
        or not runtime_id
    ):
        return None
    state_root = Path(state_raw).expanduser()
    if not state_root.is_absolute():
        return None
    try:
        state_root = state_root.resolve(strict=True)
        session_dir = state_root / "sessions" / session_id
        session_metadata = os.stat(session_dir, follow_symlinks=False)
        if (
            not stat.S_ISDIR(session_metadata.st_mode)
            or session_metadata.st_uid != os.geteuid()
            or session_metadata.st_mode & stat.S_IWOTH
        ):
            return None
        record_path = session_dir / "session.json"
        flags = (
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        descriptor = os.open(record_path, flags)
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                or metadata.st_size > MANAGED_SESSION_RECORD_MAX_BYTES
            ):
                return None
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                raw = handle.read(MANAGED_SESSION_RECORD_MAX_BYTES + 1)
        finally:
            os.close(descriptor)
        if len(raw) > MANAGED_SESSION_RECORD_MAX_BYTES:
            return None
        record = json.loads(raw)
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(record, Mapping):
        return None
    runtime = record.get("runtime")
    startup = record.get("startup")
    if (
        record.get("id") != session_id
        or not isinstance(runtime, Mapping)
        or runtime.get("launch_id") != runtime_id
        or not isinstance(startup, Mapping)
        or startup.get("state") != "ready"
    ):
        return None
    product = os.environ.get("AGENT_RUNTIME_PRODUCT", "").strip()
    if product and record.get("agent") != product:
        return None
    value = record.get("cwd")
    if not isinstance(value, str) or not value:
        return None
    managed_cwd = Path(value).expanduser()
    if not managed_cwd.is_absolute():
        return None
    try:
        managed_cwd = managed_cwd.resolve(strict=True)
        process_cwd = Path.cwd().resolve(strict=True)
    except OSError:
        return None
    return managed_cwd if managed_cwd == process_cwd else None


def command_context(payload: Mapping[str, Any]) -> CommandContext:
    """Resolve canonical workdir provenance for one provider tool call.

    Fans out across the union of Codex and Claude envelope shapes: explicit
    workdir keys nested anywhere in the tool input, then the Codex transcript
    arguments (referenced by ``call_id``/``tool_use_id``), then non-session
    workdir keys nested elsewhere in the payload, then the top-level session
    ``cwd``, then an authenticated managed-session cwd, and finally process cwd.
    Transcript metadata that cannot be matched prevents an unauthenticated
    payload/session cwd from becoming attested for that call. An independently
    authenticated managed-session record may still attest the same real process
    cwd; this is required for Claude, whose current tool call can reach the hook
    before it is flushed to the transcript. When the transcript did record this
    call but its workdir was unreadable, that managed-session result carries
    ``call_workdir_unreadable`` so a guard can decline to treat the session
    root as the call's target. The resolver is pure in-process except for
    bounded transcript/session-record reads; it never starts a subprocess.
    """
    tool_input = tool_input_dict(payload)
    for value in iter_workdir_values(tool_input):
        return _context_from_value(value, source="tool-input")

    transcript_diagnostic: str | None = None
    transcript_path = payload.get("transcript_path")
    tool_use_id = payload.get("tool_use_id")
    if isinstance(transcript_path, str) and transcript_path:
        if isinstance(tool_use_id, str) and tool_use_id:
            result = _transcript_workdir_result(transcript_path, tool_use_id)
            if result.value is not None:
                return _context_from_value(
                    result.value, source="matching-transcript-call"
                )
            transcript_diagnostic = result.diagnostic
            if (
                transcript_diagnostic == "transcript-call-mismatch"
                and os.environ.get("AGENT_RUNTIME_PRODUCT") == "codex"
                and tool_use_id.startswith("exec-")
            ):
                outer_result = _pending_outer_call_workdir_result(
                    transcript_path, command_from(payload)
                )
                if outer_result.value is not None:
                    return _context_from_value(
                        outer_result.value, source="matching-transcript-call"
                    )
                transcript_diagnostic = outer_result.diagnostic
        else:
            transcript_diagnostic = "transcript-call-id-missing"

    payload_metadata = {
        key: value
        for key, value in payload.items()
        if key not in {"tool_input", "cwd", "transcript_path", "tool_use_id"}
    }
    for value in iter_workdir_values(payload_metadata):
        context = _context_from_value(
            value,
            source="payload",
            inherited_diagnostic=transcript_diagnostic,
        )
        if context.attested:
            return context
        if (managed_cwd := _managed_session_cwd()) == context.path:
            return CommandContext(
                managed_cwd,
                "managed-session-cwd",
                True,
                transcript_diagnostic,
                transcript_diagnostic in TRANSCRIPT_CALL_WORKDIR_UNREADABLE,
            )
        return context
    top_cwd = payload.get("cwd")
    if isinstance(top_cwd, str) and top_cwd:
        context = _context_from_value(
            top_cwd,
            source="session-cwd",
            inherited_diagnostic=transcript_diagnostic,
        )
        if context.attested:
            return context
        if (managed_cwd := _managed_session_cwd()) == context.path:
            return CommandContext(
                managed_cwd,
                "managed-session-cwd",
                True,
                transcript_diagnostic,
                transcript_diagnostic in TRANSCRIPT_CALL_WORKDIR_UNREADABLE,
            )
        return context
    if managed_cwd := _managed_session_cwd():
        return CommandContext(
            managed_cwd,
            "managed-session-cwd",
            True,
            transcript_diagnostic,
            transcript_diagnostic in TRANSCRIPT_CALL_WORKDIR_UNREADABLE,
        )
    return CommandContext(
        Path.cwd().resolve(strict=False),
        "process-cwd",
        False,
        transcript_diagnostic or "workdir-attestation-missing",
    )


def effective_workdir(payload: Mapping[str, Any]) -> Path:
    """Compatibility wrapper returning the shared command-context path."""
    return command_context(payload).path


def session_id_from_payload(payload: Mapping[str, Any]) -> str:
    """Return the canonical runtime session identifier for this hook process.

    Managed launches provide a trusted identity through ``AGENT_SESSION_ID``.
    Provider payload ids are fallbacks for otherwise-unmanaged sessions.
    """
    managed_session = os.environ.get("AGENT_SESSION_ID", "").strip()
    if managed_session:
        return managed_session
    for key in ("session_id", "sessionId", "session", "conversation_id"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def session_marker_key(payload: Mapping[str, Any]) -> str:
    """Hash a hook session identifier for privacy-safe marker names."""
    identity = session_id_from_payload(payload)
    return hashlib.sha256(identity.encode("utf-8")).hexdigest() if identity else ""


def iter_text_values(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
        return
    if isinstance(value, Mapping):
        for nested in value.values():
            yield from iter_text_values(nested)
        return
    if isinstance(value, (list, tuple)):
        for nested in value:
            yield from iter_text_values(nested)


def patch_text_candidates(payload: Mapping[str, Any]) -> list[str]:
    tool_input = payload.get("tool_input", {})
    if isinstance(tool_input, str):
        return [tool_input]
    if not isinstance(tool_input, dict):
        return []

    candidates: list[str] = []
    for key in ("patch", "input", "content", "diff", "text", "command"):
        value = tool_input.get(key)
        if isinstance(value, str):
            candidates.append(value)

    # Some runtimes wrap the raw patch in nested input structures. Keep this
    # as a fallback after known keys so direct values are tested first.
    for value in iter_text_values(tool_input):
        if value not in candidates:
            candidates.append(value)
    return candidates


def apply_patch_paths(patch_text: str) -> list[str]:
    paths: list[str] = []
    prefixes = (
        "*** Add File: ",
        "*** Update File: ",
        "*** Delete File: ",
        "*** Move to: ",
    )
    for line in patch_text.splitlines():
        for prefix in prefixes:
            if line.startswith(prefix):
                path = line[len(prefix) :].strip()
                if path:
                    paths.append(path)
                break
    return paths


def file_paths_from_payload(payload: Mapping[str, Any]) -> list[str]:
    tool_input = payload.get("tool_input", {})
    paths: list[str] = []
    if isinstance(tool_input, dict):
        for key in ("file_path", "path", "filename"):
            value = tool_input.get(key)
            if isinstance(value, str) and value:
                paths.append(value)
    for candidate in patch_text_candidates(payload):
        paths.extend(apply_patch_paths(candidate))
    return paths


def is_semantic_commit_commit(command: str) -> bool:
    """True for a mutating semantic-commit authoring invocation.

    Dry-run / validate-only / help / non-commit subcommands are excluded so
    message-content gates only fire on commands that actually write a commit.
    Parse argv before classifying operational flags so option values such as
    a message file named ``-h`` or ``--dry-run`` remain data.
    """
    for simple_command in simple_commands_with_nested_shells(command):
        invocation = invocation_tokens(simple_command)
        candidates = [
            invocation,
            *opaque_invocation_candidates(invocation, {"semantic-commit"}),
        ]
        for candidate in candidates:
            if not candidate or PurePosixPath(candidate[0]).name != "semantic-commit":
                continue
            arguments = candidate[1:]
            authors_commit, _writes_files, _repo = semantic_commit_invocation_effects(
                arguments
            )
            if arguments and arguments[0] in {"commit", "default-branch"} and authors_commit:
                return True
    return False


SEMANTIC_COMMIT_VALUE_OPTIONS = frozenset(
    {
        "--body-bullet",
        "--bullet",
        "--expect-head",
        "--format",
        "--max-header-width",
        "--message",
        "--message-file",
        "--message-out",
        "--receipt-out",
        "--repo",
        "--scope",
        "--subject",
        "--summary",
        "--target",
        "--trailer",
        "--type",
    }
)


# `semantic-commit` options that take no value.
SEMANTIC_COMMIT_FLAGS = frozenset(
    {
        "--allow-empty",
        "--amend",
        "--auto-fix",
        "--automation",
        "--json",
        "--message-only",
        "--no-edit",
        "--no-progress",
        "--no-summary",
        "--no-unstaged",
        "--non-interactive",
        "--quiet",
        "--require-clean",
        "--signoff",
    }
)
SEMANTIC_COMMIT_NON_AUTHORING_FLAGS = frozenset(
    {"-h", "--help", "--dry-run", "--validate-only"}
)
# Expansion that can change how many words reach semantic-commit's parser:
# parameter, command, or arithmetic expansion, a glob, an extglob, a zsh glob
# qualifier (`word(N)` can expand to nothing) or alternation group, or a brace
# list. Parsed words have lost their quotes, so a quoted literal that merely
# contains one of these is treated the same way.
_SEMANTIC_COMMIT_DYNAMIC_WORD_RE = re.compile(
    r"[$`*?\[]|[+@!]\(|\)$|\([^)]*\||\{[^}]*(?:,|\.\.)[^}]*\}"
)


def _semantic_commit_word_is_dynamic(token: str) -> bool:
    return bool(_SEMANTIC_COMMIT_DYNAMIC_WORD_RE.search(token))


def _scan_semantic_commit_arguments(
    arguments: list[str],
) -> tuple[bool, bool, bool, str]:
    """Return ``(authors, help_requested, writes_message_out, repo)``.

    A non-authoring flag counts only when every word before it is a literal,
    known option or a known option's literal value
    (sympoies/nils-cli#2016, #2020). A dynamic word can expand into a
    value-taking option or into nothing, and an unknown option may take a
    value; either can swallow the flag in semantic-commit's own parser. A
    redirection is removed by the shell before semantic-commit parses, so in an
    option slot it is skipped. Parsed words have lost their quotes, so one in a
    value slot may be a real redirection (the value is then the next word) or a
    quoted literal value; neither reading is provable, so it authors. The rest
    of the argv is still read for ``--repo`` and ``--message-out``.
    """
    authors: bool | None = None
    help_requested = False
    writes_message_out = False
    repo = ""
    index = 1
    while index < len(arguments):
        token = arguments[index]
        if _REDIRECT_TOKEN_RE.match(token):
            index += 2 if _redirect_consumes_next(token) else 1
            continue
        if token == "--":
            break
        if authors is None and _semantic_commit_word_is_dynamic(token):
            authors = True
        if token in SEMANTIC_COMMIT_NON_AUTHORING_FLAGS:
            help_requested = help_requested or token in {"-h", "--help"}
            if authors is None:
                authors = False
            index += 1
            continue
        attached = token.startswith("--") and "=" in token
        option = token.split("=", 1)[0] if attached else token
        if option in SEMANTIC_COMMIT_VALUE_OPTIONS or token in {"-m", "-F"}:
            if attached:
                value = token.split("=", 1)[1]
                index += 1
            else:
                value = arguments[index + 1] if index + 1 < len(arguments) else ""
                if authors is None and (
                    _semantic_commit_word_is_dynamic(value)
                    or _REDIRECT_TOKEN_RE.match(value)
                ):
                    authors = True
                index += 2
            if option == "--message-out":
                writes_message_out = True
            elif option == "--repo" and value:
                repo = value
            continue
        if token.startswith(("-m", "-F")) and len(token) > 2:
            index += 1
            continue
        if token not in SEMANTIC_COMMIT_FLAGS and authors is None:
            authors = True
        index += 1
    return authors is not False, help_requested, writes_message_out, repo


def semantic_commit_invocation_effects(
    arguments: list[str],
) -> tuple[bool, bool, str]:
    """Return ``(authors_commit, writes_files, repo)`` for an argv tail.

    Whether it authors follows ``_scan_semantic_commit_arguments``: an
    operational flag counts only after every earlier word is proven literal and
    known, so a filename such as ``-h`` or ``--dry-run`` cannot masquerade as
    one. A dry-run or validate-only invocation that writes ``--message-out``
    needs checkout writer admission but does not author a commit. Help exits
    before work.
    """

    if not arguments or arguments[0] not in {
        "commit",
        "fixup",
        "squash",
        "default-branch",
    }:
        return False, False, ""
    authors, help_requested, writes_message_out, repo = (
        _scan_semantic_commit_arguments(arguments)
    )
    if authors:
        return True, True, repo
    if help_requested:
        return False, False, repo
    return False, writes_message_out, repo


def semantic_commit_invocation_state(arguments: list[str]) -> tuple[bool, str]:
    """Return checkout-admission ``(read_only, repo)`` for an argv tail."""
    _authors_commit, writes_files, repo = semantic_commit_invocation_effects(arguments)
    return not writes_files, repo


def normalized_cli_argv(
    words: list[str], executable_name: str
) -> list[str] | None:
    """Rewrite one named pinned absolute CLI argv[0] to its bare name.

    Returns ``None`` when argv[0] is not a usable spelling of the requested
    executable. A relative path containing a separator stays rejected: only a
    bare name or an absolute path may be trust-resolved by the caller.
    """
    if not words:
        return None
    executable = words[0]
    if os.path.basename(executable) != executable_name:
        return None
    if "/" in executable and not os.path.isabs(executable):
        return None
    if executable == executable_name:
        return words
    return [executable_name, *words[1:]]


def extract_message(command: str) -> str | None:
    """Best-effort recovery of the commit message from a semantic-commit command.

    Handles `--message`/`-m` passed as a `$(cat <<TAG ...)` HEREDOC, a
    double-quoted string (with common escapes), or a single-quoted string.
    Returns None when no message argument can be parsed.
    """
    heredoc_re = re.compile(
        r"""(?:--message|-m)
            \s+
            ["']?
            \$\(
            \s*cat\s*<<(?P<dash>-)?
            \s*
            (?P<q>['"])?
            (?P<tag>\w+)
            (?P=q)?
            \s*\n
            (?P<body>.*?)
            \n
            (?P<leading>[ \t]*)
            (?P=tag)
            \s*
            \n?
            \s*\)
            ["']?""",
        re.DOTALL | re.VERBOSE,
    )
    match = heredoc_re.search(command)
    if match:
        return match.group("body")

    double_quoted_re = re.compile(r'(?:--message|-m)\s+"((?:\\.|[^"\\])*)"', re.DOTALL)
    match = double_quoted_re.search(command)
    if match:
        return _unescape_double_quoted(match.group(1))

    single_quoted_re = re.compile(r"(?:--message|-m)\s+'([^']*)'", re.DOTALL)
    match = single_quoted_re.search(command)
    if match:
        return match.group(1)

    return None


def _unescape_double_quoted(raw: str) -> str:
    """Undo the common backslash escapes inside a double-quoted shell string."""
    return (
        raw.replace("\\\\", "\x00")
        .replace('\\"', '"')
        .replace("\\n", "\n")
        .replace("\\t", "\t")
        .replace("\x00", "\\")
    )


def iter_flag_values(command: str, *flags: str) -> list[str]:
    """Recover every value passed to any of `flags` in a shell command.

    Recognizes `--flag value` and `--flag=value`, where the value is a
    single-quoted string, a double-quoted string (with common escapes), or a
    bare unquoted token. Best-effort guardrail parsing, not a real shell, so
    flag names are matched only when followed by `=` or whitespace.
    """
    values: list[str] = []
    for flag in flags:
        pattern = re.compile(
            re.escape(flag)
            + r"""(?:=|\s+)(?:'(?P<sq>[^']*)'|"(?P<dq>(?:\\.|[^"\\])*)"|(?P<bare>[^\s'"]\S*))"""
        )
        for match in pattern.finditer(command):
            if match.group("sq") is not None:
                values.append(match.group("sq"))
            elif match.group("dq") is not None:
                values.append(_unescape_double_quoted(match.group("dq")))
            elif match.group("bare") is not None:
                values.append(match.group("bare"))
    return values


def read_message_file(command: str, *, max_bytes: int = 65536) -> str | None:
    """Best-effort read of a `--message-file` argument's contents.

    Returns the file text (capped at `max_bytes`) for the first readable
    `--message-file` path, or None when no path parses or can be read.
    """
    for path in iter_flag_values(command, "--message-file"):
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                return handle.read(max_bytes)
        except OSError:
            continue
    return None


# --- finish-line validation gate helpers ---------------------------------------
#
# Shared by the PreToolUse recorder (finish-line-record.py) and the Stop gate
# (stop-finish-line-gate.py). The recorder writes evidence markers under each
# declared validation marker directory; the gate reads them to decide whether
# every declared validation contract has run since code was last edited.


def git_toplevel(cwd: str | None = None) -> str | None:
    """Return the git work-tree root for `cwd` (or the process cwd), else None."""
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            cwd=cwd,
            check=False,
        )
    except (OSError, ValueError):
        return None
    if completed.returncode != 0:
        return None
    top = completed.stdout.strip()
    return top or None


def is_checkout_root(directory: str) -> bool:
    """Whether git resolves this physical directory as a work-tree root."""
    top = git_toplevel(directory)
    return top is not None and os.path.realpath(top) == directory


def _git_output(cwd: str, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments], capture_output=True, text=True, cwd=cwd, check=True
    ).stdout


def _git_common_dir(checkout: str) -> str:
    common = _git_output(checkout, "rev-parse", "--git-common-dir").rstrip("\n")
    return os.path.realpath(os.path.join(checkout, common))


def is_worktree_of(repo_root: str, directory: str) -> bool:
    """Whether a physical directory is a work-tree root of this repository.

    The repository must list it: a `.git` file at a path that is not listed can
    claim any common directory. The directory must also agree, because the list
    keeps the path of a worktree that was deleted without `git worktree remove`,
    and a separate clone may occupy it by now. A forged `.git` file at such a
    path is not detected: it can be identical to the real one.
    """
    try:
        listed = [
            os.path.realpath(line[len("worktree ") :])
            for line in _git_output(
                repo_root, "worktree", "list", "--porcelain"
            ).splitlines()
            if line.startswith("worktree ")
        ]
        return (
            directory in listed
            and is_checkout_root(directory)
            and _git_common_dir(directory) == _git_common_dir(repo_root)
        )
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False


GIT_RECOVERY_SUBCOMMANDS = frozenset(
    {"rebase", "merge", "cherry-pick", "revert", "am"}
)
GIT_RECOVERY_FLAGS = frozenset({"--abort", "--quit"})
_GIT_OPTIONS_WITH_VALUES = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
)


def is_git_recovery_argv(argv: list[str]) -> bool:
    """Whether ``argv`` is a single ``git <op> --abort|--quit`` recovery command.

    Recovery commands (`--abort`, `--quit`) restore the pre-operation state and
    author no new content, so both checkout guards admit them even without a
    lease or active project-dev: otherwise a stuck mid-operation checkout cannot
    be aborted to recover in place. ``--continue`` / ``--skip`` advance the
    operation (they author content) and are intentionally excluded. Global
    ``git`` options that take a value (`-C`, `-c`, `--git-dir`, …) are skipped so
    `git -C repo rebase --abort` is still recognized.
    """
    if not argv or os.path.basename(argv[0]) != "git":
        return False
    index = 1
    while index < len(argv):
        token = argv[index]
        if token in _GIT_OPTIONS_WITH_VALUES:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        break
    if index >= len(argv) or argv[index] not in GIT_RECOVERY_SUBCOMMANDS:
        return False
    return any(argument in GIT_RECOVERY_FLAGS for argument in argv[index + 1 :])


RUNTIME_PRODUCTS = ("codex", "claude")


def _runtime_product() -> str | None:
    product = os.environ.get("AGENT_RUNTIME_PRODUCT", "").strip()
    return product if product in RUNTIME_PRODUCTS else None


def _validation_state_root() -> str:
    override = (
        os.environ.get("AGENT_RUNTIME_VALIDATION_STATE_HOME", "").strip()
        or os.environ.get("AGENT_RUNTIME_STATE_HOME", "").strip()
    )
    if override:
        return os.path.realpath(os.path.expanduser(override))
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if not xdg_state:
        xdg_state = os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.realpath(
        os.path.join(os.path.expanduser(xdg_state), "agent-runtime-kit")
    )


def _validation_repo_key(repo_root: str) -> str:
    return hashlib.sha256(os.path.realpath(repo_root).encode("utf-8")).hexdigest()


def validation_tombstone_dir(repo_root: str, session_key: str = "") -> str:
    """Return shared runtime state for fail-closed validation attempts."""
    directory = os.path.join(
        _validation_state_root(),
        "validation-outcomes",
        _validation_repo_key(repo_root),
    )
    if session_key:
        if re.fullmatch(r"[0-9a-f]{64}", session_key) is None:
            raise ValueError("invalid validation session key")
        directory = os.path.join(
            directory, "sessions", f"session-{session_key}"
        )
    return directory


def acquire_validation_state_lock(repo_root: str):
    """Serialize validation state transitions for one repository."""
    directory = validation_tombstone_dir(repo_root)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, ".agent-runtime-validation.lock")
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("validation state lock is not a regular file")
        handle = os.fdopen(descriptor, "a+", encoding="utf-8")
        descriptor = -1
        fcntl.flock(handle, fcntl.LOCK_EX)
        return handle
    except Exception:
        if descriptor >= 0:
            os.close(descriptor)
        raise


SESSION_CHECKOUT_SCHEMA = "agent-runtime-validation.session-checkout.v1"


def session_checkout_record(repo_root: str, session_key: str) -> str:
    """Path of the record that says one session edited one checkout.

    A session's records share one directory, so Stop finds the checkouts it
    must gate without scanning worktrees or other sessions' state.
    """
    if re.fullmatch(r"[0-9a-f]{64}", session_key) is None:
        raise ValueError("invalid validation session key")
    return os.path.join(
        _validation_state_root(),
        "validation-sessions",
        f"session-{session_key}",
        f"{_validation_repo_key(repo_root)}.json",
    )


def session_checkouts(session_key: str) -> list[str]:
    """Roots of the checkouts this session edited and has not settled.

    The record of a checkout that was removed since is deleted. Raises OSError
    or ValueError when a record cannot be read, so a caller cannot mistake
    unreadable state for "no edits".
    """
    directory = os.path.dirname(session_checkout_record("/", session_key))
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        return []
    roots: list[str] = []
    for name in names:
        if name.startswith(".") or not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(directory, name), encoding="utf-8") as handle:
                body = json.load(handle)
        except FileNotFoundError:
            continue
        root = body.get("repo_root") if isinstance(body, dict) else None
        if (
            not isinstance(root, str)
            or body.get("schema_version") != SESSION_CHECKOUT_SCHEMA
        ):
            raise ValueError("invalid session checkout record")
        if os.path.lexists(os.path.join(root, ".git")):
            roots.append(root)
        else:
            forget_session_checkout(root, session_key)
    return roots


def forget_session_checkout(repo_root: str, session_key: str) -> None:
    path = session_checkout_record(repo_root, session_key)
    try:
        os.unlink(path)
        os.rmdir(os.path.dirname(path))
    except OSError:
        pass


VALIDATION_FILE = "VALIDATION.toml"


def _validation_marker_default(context: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", context.strip()).strip(".-")
    if not safe:
        safe = "validation"
    return f".cache/agent-validation/{safe}.ok"


def _toml_value(raw: str) -> Any:
    """Decode one TOML string or array-of-strings value (subset reader)."""
    raw = raw.strip()
    if raw.startswith("["):
        items: list[Any] = []
        body = _skip_blank(raw[1:])
        while not body.startswith("]"):
            value, consumed = _toml_string(body)
            items.append(value)
            body = _skip_blank(body[consumed:])
            if body.startswith(","):
                body = _skip_blank(body[1:])
            elif not body.startswith("]"):
                raise ValueError("array items must be comma-separated")
        if re.sub(r"#[^\n]*", "", body[1:]).strip():
            raise ValueError("unsupported validation value")
        return items
    value, consumed = _toml_string(raw)
    if raw[consumed:].strip():
        raise ValueError("unsupported validation value")
    return value


def _skip_blank(text: str) -> str:
    return re.sub(r"^(?:\s|#[^\n]*)+", "", text)


def _toml_string(text: str) -> tuple[str, int]:
    if text.startswith('"'):
        match = re.match(r'"((?:[^"\\\n]|\\.)*)"', text)
        if match is None:
            raise ValueError("unterminated string")
        return json.loads(match.group(0)), match.end()
    if text.startswith("'"):
        match = re.match(r"'([^'\n]*)'", text)
        if match is None:
            raise ValueError("unterminated string")
        return match.group(1), match.end()
    raise ValueError("unsupported validation value")


def _validation_entries_subset(text: str) -> list[dict[str, Any]]:
    """Read `[[validation]]` tables without tomllib (Python < 3.11 hosts).

    Covers the string and string-array keys the validation contract uses and
    rejects anything else inside a validation table, so a contract this reader
    cannot represent is never used in a partially parsed form.
    """
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    at_root = True
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        index += 1
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            header = line.split("#", 1)[0].strip()
            at_root = False
            if re.fullmatch(r"\[\[\s*validation\s*\]\]", header):
                current = {}
                entries.append(current)
            elif re.match(r"\[+\s*[\"']?validation\b", header):
                raise ValueError("validation must be an array of tables")
            else:
                current = None
            continue
        if current is None:
            if at_root and re.match(r"[\"']?validation[\"']?\s*[.=]", line):
                raise ValueError("validation must be an array of tables")
            continue
        key, sep, raw = line.partition("=")
        key = key.strip()
        if not sep or re.fullmatch(r"[A-Za-z0-9_-]+", key) is None:
            raise ValueError("unsupported validation line")
        if key in current:
            raise ValueError("duplicate validation key")
        raw = raw.strip()
        if raw.startswith("["):
            while not _array_closed(raw) and index < len(lines):
                raw += "\n" + lines[index]
                index += 1
        elif raw.startswith(('"""', "'''")):
            raise ValueError("unsupported validation value")
        else:
            raw = _strip_trailing_comment(raw)
        current[key] = _toml_value(raw)
    return entries


def _array_closed(raw: str) -> bool:
    depth = 0
    quote = ""
    escaped = False
    comment = False
    for char in raw:
        if comment and char != "\n":
            continue
        if quote:
            if escaped:
                escaped = False
            elif char == "\\" and quote == '"':
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "#":
            comment = True
        elif char == "\n":
            comment = False
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return True
    return False


def _strip_trailing_comment(raw: str) -> str:
    _, consumed = _toml_string(raw)
    rest = raw[consumed:].strip()
    if rest and not rest.startswith("#"):
        raise ValueError("unsupported validation value")
    return raw[:consumed]


def _validation_entries(path: str) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        return _validation_entries_subset(text)
    validation = tomllib.loads(text).get("validation", [])
    if not isinstance(validation, list):
        raise ValueError("validation must be an array of tables")
    if not all(isinstance(entry, dict) for entry in validation):
        raise ValueError("validation must be an array of tables")
    return validation


VALIDATION_KEYS = frozenset(
    {"context", "commands", "marker", "description", "product", "products"}
)
# Product selectors a declaration may scope a contract to.
VALIDATION_PRODUCTS = frozenset({"codex", "claude"})


def _products_valid(value: Any, *, allow_scalar: bool) -> bool:
    items = [value] if allow_scalar and isinstance(value, str) else value
    return (
        _string_list(items)
        and bool(items)
        and all(item.strip() in VALIDATION_PRODUCTS for item in items)
    )


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _checked_entry(entry: Any) -> dict[str, Any]:
    """Validate one `[[validation]]` table against the finish-line schema."""
    if not isinstance(entry, dict) or not set(entry) <= VALIDATION_KEYS:
        raise ValueError("validation entry has an unsupported shape")
    context = entry.get("context")
    commands = entry.get("commands")
    if (
        not isinstance(context, str)
        or re.fullmatch(r"[A-Za-z0-9_./-]+", context.strip()) is None
        or not _string_list(commands)
        or not commands
        or any(not command.strip() for command in commands)
        or not isinstance(entry.get("marker", ""), str)
        or not isinstance(entry.get("description", ""), str)
        or ("product" in entry and not _products_valid(entry["product"], allow_scalar=True))
        or ("products" in entry and not _products_valid(entry["products"], allow_scalar=False))
    ):
        raise ValueError("validation entry has an unsupported shape")
    return entry


def _entry_products(entry: Mapping[str, Any]) -> set[str] | None:
    if "product" not in entry and "products" not in entry:
        return None
    products: set[str] = set()
    for key in ("product", "products"):
        value = entry.get(key, [])
        products.update(item.strip() for item in ([value] if isinstance(value, str) else value))
    return products


def _read_contracts(path: str, product: str | None) -> list[dict[str, Any]]:
    contracts: list[dict[str, Any]] = []
    for entry in [_checked_entry(entry) for entry in _validation_entries(path)]:
        products = _entry_products(entry)
        if product and products is not None and product not in products:
            continue
        context = entry["context"].strip()
        existing = next(
            (item for item in contracts if item["context"] == context), None
        )
        if existing is None:
            existing = {"context": context, "commands": [], "marker": ""}
            contracts.append(existing)
        for command in entry["commands"]:
            if command.strip() not in existing["commands"]:
                existing["commands"].append(command.strip())
        if entry.get("marker", "").strip():
            existing["marker"] = entry["marker"].strip()
    for contract in contracts:
        if not contract["marker"]:
            contract["marker"] = _validation_marker_default(contract["context"])
    return contracts


SUPPRESS_ENVS = (
    "AGENT_RUNTIME_SUPPRESS_FINISH_GATE",
    "AGENT_KIT_SUPPRESS_FINISH_GATE",
    "CLAUDE_KIT_SUPPRESS_FINISH_GATE",
)


def env_enabled(names: Iterable[str]) -> bool:
    for name in names:
        value = os.environ.get(name, "")
        if value and value != "0":
            return True
    return False


def load_validation_contracts(
    repo_root: str, *, every_product: bool = False
) -> tuple[list[dict[str, Any]], list[str]]:
    """The repo's declared validation contracts plus invalid declaration files.

    Returns one ``{"context": "...", "commands": [...], "marker": "..."}``
    record per declared context, read from the repository-root
    ``VALIDATION.toml``. Entries scoped
    with ``product``/``products`` apply only to that runtime product;
    ``every_product`` returns them all.

    A declaration file that exists but cannot be read, parsed, or matched to
    the schema is reported in the second element, and no contract is taken
    from it then: callers must fail closed rather than read an invalid
    declaration as "no contract".
    """
    path = os.path.join(repo_root, VALIDATION_FILE)
    if not os.path.lexists(path):
        return [], []
    product = None if every_product else _runtime_product()
    try:
        return _read_contracts(path, product), []
    except (OSError, ValueError, UnicodeDecodeError):
        return [], [VALIDATION_FILE]


def validation_contracts(repo_root: str) -> list[dict[str, Any]]:
    """Valid declared contracts only; see `load_validation_contracts`."""
    return load_validation_contracts(repo_root)[0]


def invalid_declaration_reason(repo_root: str, invalid: list[str]) -> str:
    name = os.path.basename(os.path.abspath(repo_root))
    return (
        f"Validation declaration in {name} is invalid: {', '.join(invalid)}. "
        "An existing finish-line contract that cannot be read, parsed, or matched "
        "to the `[[validation]]` schema (context, non-empty commands, optional "
        "marker, description, product/products) blocks edits and finishing "
        "until it is fixed; the declaration file itself stays editable."
    )


def validation_marker_set(
    repo_root: str, marker: str, *, session_key: str = ""
) -> dict[str, str]:
    """Derive marker file paths for a repo from the contract `marker`.

    Identified sessions receive an opaque session namespace. Within that
    namespace the dirty marker remains shared across products, while command
    outcome markers are also product-scoped. Payloads without a session use
    the shared paths. Marker paths must be repository-relative and their
    directory must remain beneath the real repository root through every
    existing symlink component. Final marker names are atomically replaced
    rather than followed.
    """
    rel = marker.strip()
    if not rel or os.path.isabs(rel):
        raise ValueError("validation marker must be repository-relative")
    root = os.path.realpath(repo_root)
    raw_target = os.path.join(root, rel)
    lexical_target = os.path.abspath(raw_target)
    if lexical_target == root:
        raise ValueError("validation marker resolves to repository root")
    target_name = os.path.basename(lexical_target)
    if target_name in {"", ".", ".."}:
        raise ValueError("validation marker must name a file")
    resolved_parent = os.path.realpath(os.path.dirname(raw_target))
    resolved_target = os.path.join(resolved_parent, target_name)
    try:
        if os.path.commonpath((root, lexical_target)) != root:
            raise ValueError("validation marker escapes repository")
        if os.path.commonpath((root, resolved_parent)) != root:
            raise ValueError("validation marker directory escapes repository")
        if os.path.commonpath((root, resolved_target)) != root:
            raise ValueError("validation marker target escapes repository")
    except ValueError as error:
        raise ValueError("unsafe validation marker") from error
    stem = os.path.splitext(os.path.basename(resolved_target))[0] or "project-dev"
    abs_dir = os.path.dirname(resolved_target)
    relative_identity = os.path.relpath(lexical_target, root).replace(os.sep, "/")
    contract_key = hashlib.sha256(relative_identity.encode("utf-8")).hexdigest()
    if session_key and re.fullmatch(r"[0-9a-f]{64}", session_key) is None:
        raise ValueError("invalid validation session key")
    product = _runtime_product()
    target_stem = f"{stem}.{product}" if product else stem
    command_stem = target_stem
    marker_dir = abs_dir
    if session_key:
        marker_dir = os.path.join(abs_dir, f"session-{session_key}")
        if os.path.lexists(marker_dir):
            metadata = os.lstat(marker_dir)
            if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(
                metadata.st_mode
            ):
                raise ValueError("unsafe validation session directory")
            try:
                if os.path.commonpath((root, os.path.realpath(marker_dir))) != root:
                    raise ValueError("validation session directory escapes repository")
            except ValueError as error:
                raise ValueError("unsafe validation session directory") from error
    return {
        "dir": marker_dir,
        "lock_dir": abs_dir,
        "ok": resolved_target,
        "dirty": os.path.join(marker_dir, f"{stem}.dirty"),
        "edits": os.path.join(marker_dir, f"{stem}.edits.json"),
        "terminal": os.path.join(
            marker_dir, f".terminal-{product or 'shared'}"
        ),
        "stem": stem,
        "command_stem": command_stem,
        "target_stem": target_stem,
        "contract_key": contract_key,
        "product": product or "shared",
        "session_key": session_key,
    }


def command_ran_marker(marker_set: Mapping[str, str], index: int) -> str:
    stem = marker_set.get("command_stem") or marker_set["stem"]
    return os.path.join(marker_set["dir"], f"{stem}.cmd{index}.ran")


def command_ran_marker_candidates(
    marker_set: Mapping[str, str],
    index: int,
    reserved: frozenset[str],
) -> list[str]:
    """Paths where a recorded run of one declared command may live.

    The product-scoped path carries the dispatch product of the recorder that
    wrote it. The unscoped path is what a product-less writer records: the
    recovery lane and an operator shell run without a product assignment
    (#501). Readers that honor either record take the newest.

    ``reserved`` holds the product-scoped record paths of every declared
    contract. An unscoped path that is also one of them belongs to another
    contract's product-scoped record (stem ``foo.codex`` unscoped versus stem
    ``foo`` under product ``codex``), so it is never read as this command's own.
    """
    scoped = command_ran_marker(marker_set, index)
    unscoped = os.path.join(
        marker_set["dir"], f"{marker_set['stem']}.cmd{index}.ran"
    )
    if unscoped == scoped or unscoped in reserved:
        return [scoped]
    return [scoped, unscoped]


def product_scoped_ran_markers(
    marker_set: Mapping[str, str], command_count: int
) -> set[str]:
    """Every product's scoped run-record path for one contract's commands."""
    return {
        os.path.join(
            marker_set["dir"], f"{marker_set['stem']}.{product}.cmd{index}.ran"
        )
        for product in RUNTIME_PRODUCTS
        for index in range(command_count)
    }


def validation_command_target_key(
    marker_set: Mapping[str, str], index: int, declared: str
) -> str:
    """Stable logical identity for one product-scoped declared command."""
    identity = (
        f"{marker_set['contract_key']}\0"
        f"{marker_set.get('target_stem') or marker_set['stem']}\0"
        f"{index}\0{declared.strip()}"
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def command_failed_marker(marker_set: Mapping[str, str], index: int) -> str:
    stem = marker_set.get("command_stem") or marker_set["stem"]
    return os.path.join(marker_set["dir"], f"{stem}.cmd{index}.failed.json")


def routing_review_marker(marker_set: Mapping[str, str]) -> str:
    stem = marker_set.get("command_stem") or marker_set["stem"]
    return os.path.join(marker_set["dir"], f"{stem}.routing-reviewed")


def validation_pending_marker(
    marker_set: Mapping[str, str], token: str
) -> str:
    stem = marker_set.get("command_stem") or marker_set["stem"]
    return os.path.join(marker_set["dir"], f"{stem}.pending.{token}.json")


VALIDATION_WAIVER_SCHEMA = "agent-runtime-validation.waiver.v1"
VALIDATION_WAIVER_MAX_BYTES = 8 * 1024
VALIDATION_WAIVER_MAX_REASON_CHARS = 500


def validation_waiver_marker(marker_set: Mapping[str, str]) -> str:
    """Path of the structured waiver for one contract's edit generation.

    Like the dirty marker it binds to, the waiver is not product-scoped: hook
    handlers run with the product the dispatcher assigns, while the session's
    own shell (where the recovery lane is usually invoked) carries none.
    """
    return os.path.join(marker_set["dir"], f"{marker_set['stem']}.waiver.json")


def validation_edit_generation(marker_set: Mapping[str, str]) -> int:
    """The contract's current edit generation.

    The dirty marker is re-touched on every recorded edit, so its modification
    time in nanoseconds is an exact, integral generation counter. A waiver binds
    to this value, which is what makes it expire when the next edit lands —
    unlike the ambient `AGENT_RUNTIME_VALIDATION_WAIVER` environment variable,
    which stays true for every later Stop in the process.

    A contract with no dirty marker reports generation ``0``; a waiver recorded
    then still expires as soon as an edit creates the marker.
    """
    try:
        metadata = os.stat(marker_set["dirty"], follow_symlinks=False)
    except OSError:
        return 0
    if not stat.S_ISREG(metadata.st_mode):
        return 0
    return metadata.st_mtime_ns


VALIDATION_EDITS_SCHEMA = "agent-runtime-validation.edits.v1"
VALIDATION_EDITS_MAX_BYTES = 1024 * 1024


def edited_file_digest(repo_root: str, relative: str) -> str | None:
    """Content identity of one edited path: ``absent``, a sha256, or unknown."""
    path = os.path.join(repo_root, relative)
    try:
        metadata = os.stat(path)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return None
    if not stat.S_ISREG(metadata.st_mode):
        return None
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def read_validation_edits(marker_set: Mapping[str, str]) -> dict[str, Any] | None:
    """This session's edit record for its *current* edit generation, or None.

    The record maps each repository-relative path the session's edit tools
    touched in this generation to its content before the first such edit.
    """
    path = marker_set["edits"]
    try:
        metadata = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_size > VALIDATION_EDITS_MAX_BYTES
    ):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            body = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict) or body.get("schema_version") != VALIDATION_EDITS_SCHEMA:
        return None
    generation = body.get("edit_generation_ns")
    baselines = body.get("baselines")
    if (
        not isinstance(generation, int)
        or isinstance(generation, bool)
        or generation != validation_edit_generation(marker_set)
        or not isinstance(baselines, dict)
        or not baselines
        or not all(
            isinstance(key, str) and (value is None or isinstance(value, str))
            for key, value in baselines.items()
        )
    ):
        return None
    return body


def own_edits_reverted(marker_set: Mapping[str, str], repo_root: str) -> bool:
    """True when every file this session edited is back at its pre-edit content.

    Only the session's own edit record is consulted, so commits, merges, and
    syncs by other writers never move it. Anything unproven (no record, a stale
    or unreadable record, an unknown baseline, or one differing file) is False.
    A path the session created is never credited: its absence again does not
    prove the content is gone, since a shell move or copy can keep it elsewhere.
    """
    record = read_validation_edits(marker_set)
    if record is None:
        return False
    return all(
        baseline not in (None, "absent")
        and edited_file_digest(repo_root, relative) == baseline
        for relative, baseline in record["baselines"].items()
    )


def read_validation_waiver(
    marker_set: Mapping[str, str], repo_root: str
) -> dict[str, Any] | None:
    """The structured waiver that currently applies, or ``None``.

    Fails closed on every mismatch. A waiver is only honored when it is a small
    private regular file, declares the exact schema, carries a non-empty bounded
    reason, and binds to this repository, contract, session, and the
    contract's *current* edit generation.
    """
    path = validation_waiver_marker(marker_set)
    try:
        metadata = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(metadata.st_mode):
        return None
    if metadata.st_size > VALIDATION_WAIVER_MAX_BYTES:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            body = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    if body.get("schema_version") != VALIDATION_WAIVER_SCHEMA:
        return None
    reason = body.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return None
    if len(reason) > VALIDATION_WAIVER_MAX_REASON_CHARS:
        return None
    if body.get("repository") != os.path.realpath(repo_root):
        return None
    for field in ("contract_key", "session_key"):
        if body.get(field) != marker_set.get(field, ""):
            return None
    generation = body.get("edit_generation_ns")
    if not isinstance(generation, int) or isinstance(generation, bool):
        return None
    if generation != validation_edit_generation(marker_set):
        return None
    return body


SHELL_SEPARATOR_TOKENS = {";", "&&", "||", "|", "(", ")"}
SHELL_CONTROL_PREFIX_TOKENS = frozenset(
    {"!", "if", "then", "elif", "else", "while", "until", "do", "{"}
)
SHELL_CONTROL_TERMINATOR_TOKENS = frozenset({"fi", "done", "}"})
CLOBBER_REDIRECT_MARKER = "__AGENT_CLOBBER_REDIRECT__"

SHELL_EFFECT_READ_ONLY = "read-only"
SHELL_EFFECT_MUTATION = "mutation"
SHELL_EFFECT_UNKNOWN = "unknown"

# Commands with no argument-driven write or command-execution mode. Trust in the
# resolved executable remains a caller-owned decision because the pre-edit and
# coordination hooks have different host boundaries.
AUDITED_READ_ONLY_EXECUTABLES = frozenset(
    {
        "pwd",
        "echo",
        "cat",
        "tac",
        "head",
        "tail",
        "wc",
        "nl",
        "grep",
        "egrep",
        "fgrep",
        "ls",
        "stat",
        "cmp",
        "comm",
        "basename",
        "dirname",
        "realpath",
        "readlink",
        "which",
        "printenv",
        "id",
        "whoami",
        "uname",
        "true",
        "false",
    }
)

PIPELINE_UNQUOTED_CONTROL = frozenset(";&<>`$(){}#*?[]^~\n\r")
PIPELINE_DOUBLE_QUOTED_CONTROL = frozenset("`$")
SED_PRINT_SCRIPT_RE = re.compile(r"^(?:[0-9]+|\$)(?:,(?:[0-9]+|\$))?p$")


class ShellEffect(NamedTuple):
    kind: str
    reason: str


def pipe_only_commands(command: str) -> list[list[str]] | None:
    """Parse one simple command or a pipeline containing only audited `|` edges.

    Any other active shell control, expansion, empty stage, or malformed quoting
    fails closed. Quoted pipes remain ordinary argv content. The returned argv
    stages are syntactic only; callers still own executable trust and per-command
    argument audits.
    """
    if not command.strip():
        return None
    segments: list[str] = []
    current: list[str] = []
    quote = ""
    escaped = False
    index = 0
    while index < len(command):
        character = command[index]
        if quote == "'":
            current.append(character)
            if character == "'":
                quote = ""
            index += 1
            continue
        if escaped:
            current.append(character)
            escaped = False
            index += 1
            continue
        if character == "\\":
            current.append(character)
            escaped = True
            index += 1
            continue
        if quote == '"':
            if character in PIPELINE_DOUBLE_QUOTED_CONTROL:
                return None
            current.append(character)
            if character == '"':
                quote = ""
            index += 1
            continue
        if character in {"'", '"'}:
            quote = character
            current.append(character)
            index += 1
            continue
        if character == "|":
            if index + 1 < len(command) and command[index + 1] == "|":
                return None
            segment = "".join(current).strip()
            if not segment:
                return None
            segments.append(segment)
            current = []
            index += 1
            continue
        if character in PIPELINE_UNQUOTED_CONTROL:
            return None
        current.append(character)
        index += 1
    if quote or escaped:
        return None
    segment = "".join(current).strip()
    if not segment:
        return None
    segments.append(segment)
    commands: list[list[str]] = []
    for segment in segments:
        try:
            words = shlex.split(segment, posix=True)
        except ValueError:
            return None
        if not words:
            return None
        commands.append(words)
    return commands


def ripgrep_read_only_invocation(arguments: list[str]) -> bool:
    """Admit ripgrep only when every command-execution mode is disabled."""
    no_config = False
    for argument in arguments:
        if argument == "--":
            break
        if argument == "--no-config":
            no_config = True
        if argument in {"--pre", "--hostname-bin", "--search-zip"}:
            return False
        if argument.startswith(("--pre=", "--hostname-bin=")):
            return False
        if (
            argument.startswith("-")
            and not argument.startswith("--")
            and "z" in argument[1:]
        ):
            return False
    return no_config


def sed_print_only_invocation(arguments: list[str]) -> bool:
    """Admit only `sed -n '<literal line range>p' [files...]` reads.

    General sed scripts can write files or execute commands even without `-i`.
    This narrow grammar covers line-range inspection without interpreting sed's
    command language.
    """
    index = 0
    quiet = False
    while index < len(arguments):
        argument = arguments[index]
        if argument in {"-n", "--quiet", "--silent"}:
            quiet = True
            index += 1
            continue
        if argument == "--":
            index += 1
        break
    if not quiet or index >= len(arguments):
        return False
    script = arguments[index]
    index += 1
    if not SED_PRINT_SCRIPT_RE.fullmatch(script):
        return False
    return not any(argument.startswith("-") for argument in arguments[index:])


def audited_text_read_invocation(words: list[str]) -> bool:
    """Whether argv has an audited text-inspection shape, excluding trust."""
    if not words:
        return False
    executable = os.path.basename(words[0])
    arguments = words[1:]
    if executable in AUDITED_READ_ONLY_EXECUTABLES:
        return True
    if executable == "rg":
        return ripgrep_read_only_invocation(arguments)
    if executable == "sed":
        return sed_print_only_invocation(arguments)
    return False


def classify_shell_effect(
    command: str,
    *,
    read_only_invocation: Callable[[list[str]], bool],
    mutation_invocation: Callable[[list[str]], bool] | None = None,
) -> ShellEffect:
    """Classify a shell command without conflating unknown with mutation.

    Read-only admission is deliberately narrower than the best-effort mutation
    scan: every pipe stage must be an audited read. A caller-supplied mutation
    classifier may recognize explicit writes across the broader shared shell
    grammar. Everything else remains unknown so advisory and enforcing callers
    can apply different policies without weakening a fail-closed gate.
    """
    pipeline = pipe_only_commands(command)
    if pipeline is not None and all(read_only_invocation(words) for words in pipeline):
        return ShellEffect(SHELL_EFFECT_READ_ONLY, "audited-read-only")
    if mutation_invocation is not None and any(
        mutation_invocation(tokens)
        for tokens in simple_commands_with_nested_shells(command)
    ):
        return ShellEffect(SHELL_EFFECT_MUTATION, "recognized-mutation")
    return ShellEffect(SHELL_EFFECT_UNKNOWN, "unclassified-shell-effect")


def _shield_clobber_redirects(command: str) -> str:
    """Keep Bash `>|` clobber redirects from being tokenized as pipelines."""
    out: list[str] = []
    quote = None
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if quote == "'":
            out.append(char)
            if char == "'":
                quote = None
            index += 1
            continue
        if quote == '"':
            if char == "\\" and index + 1 < length:
                out.append(char)
                out.append(command[index + 1])
                index += 2
                continue
            out.append(char)
            if char == '"':
                quote = None
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            out.append(char)
            out.append(command[index + 1])
            index += 2
            continue
        if char in {"'", '"'}:
            quote = char
            out.append(char)
            index += 1
            continue
        if command.startswith(">|", index):
            out.append(f">{CLOBBER_REDIRECT_MARKER}")
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _shield_dynamic_word_parentheses(command: str) -> str:
    """Keep extglob and zsh qualifier words intact for conservative parsing."""
    out: list[str] = []
    quote = None
    extglob_depth = 0
    index = 0
    while index < len(command):
        char = command[index]
        if quote == "'":
            out.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if quote == '"':
            if char == "\\" and index + 1 < len(command):
                out.append(char)
                out.append(command[index + 1])
                index += 2
                continue
            out.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char == "\\" and index + 1 < len(command):
            out.append(char)
            out.append(command[index + 1])
            index += 2
            continue
        if char in {"'", '"'}:
            quote = char
            out.append(char)
            index += 1
            continue
        if (
            extglob_depth == 0
            and char in "?*+@!"
            and command[index + 1 : index + 2] == "("
        ):
            out.append(char)
            out.append(r"\(")
            extglob_depth = 1
            index += 2
            continue
        if (
            extglob_depth == 0
            and char == "("
            and index > 0
            and not command[index - 1].isspace()
            and command[index - 1] not in ";&|()<>$"
            and command[index + 1 : index + 2] != ")"
        ):
            out.append(r"\(")
            extglob_depth = 1
            index += 1
            continue
        if extglob_depth:
            if char == "(":
                extglob_depth += 1
                out.append(r"\(")
            elif char == ")":
                extglob_depth -= 1
                out.append(r"\)")
            elif char in ";&|":
                out.append("\\" + char)
            else:
                out.append(char)
            index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _odd_dollar_run_ends_at(text: str, index: int) -> bool:
    start = index
    while start > 0 and text[start - 1] == "$":
        start -= 1
    return (index - start) % 2 == 0


def _shield_parameter_expansion_operators(command: str) -> str:
    """Keep ``;``, ``&``, and ``|`` inside an unquoted ``${...}`` in its word.

    ``${m%|*}`` is one parameter expansion, but the tokenizer would split it at
    the ``|`` and read ``*}`` as a command. An expansion that still carries a
    ``$(`` or backtick is left alone, so a substitution body this text did not
    extract stays visible to the tokenizer.
    """
    if "${" not in command:
        return command
    out: list[str] = []
    quote = None
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if quote == "'":
            out.append(char)
            if char == "'":
                quote = None
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            out.append(command[index : index + 2])
            index += 2
            continue
        if quote == '"':
            out.append(char)
            if char == '"':
                quote = None
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            out.append(char)
            index += 1
            continue
        if command.startswith("${", index) and _odd_dollar_run_ends_at(
            command, index
        ):
            # `$${` is the `$$` PID expansion and a literal `{`, not `${`.
            try:
                end = _parameter_expansion_end(command, index, 0, False)
            except _SubstitutionTooDeep:
                end = -1
            span = command[index : end + 1] if end >= 0 else ""
            if span and not any(marker in span for marker in ("$(", "`")):
                out.append(
                    "".join("\\" + c if c in ";&|" else c for c in span)
                )
                index = end + 1
                continue
        out.append(char)
        index += 1
    return "".join(out)


class _QuotedOutputWord(str):
    """A word whose leading output operator was quoted or escaped."""


class UnreadableWord(_QuotedOutputWord):
    """A word that a shell can expand, split, or read differently.

    ``finding`` is its source text. An unquoted redirection never becomes a
    word where findings are recorded, so a leading ``>`` was quoted.
    """

    finding: str
    # Only quoted text is uncertain, so a shell passes exactly one word.
    quoted: bool

    def __new__(cls, text: str, finding: str, quoted: bool) -> UnreadableWord:
        word = super().__new__(cls, text)
        word.finding = finding
        word.quoted = quoted
        return word


def _rebuilt_word(word: str, text: str) -> str:
    """Return ``text`` with the origin that ``word`` carries."""
    if isinstance(word, UnreadableWord):
        return UnreadableWord(text, word.finding, word.quoted)
    return _QuotedOutputWord(text) if isinstance(word, _QuotedOutputWord) else text


class _SyntaxNotes:
    """Source texts that ``_mark_redirections`` could not read with certainty."""

    def __init__(self) -> None:
        self.spellings: list[str] = []
        # Numbers of the words that are uncertain only inside quotes.
        self.quoted: set[int] = set()
        # The text from an unclosed quote, expansion, or group on, and the text
        # from the start of the command that holds it.
        self.unclosed = ""
        self.affected = ""

    def leave_unclosed(self, unclosed: str, affected: str) -> None:
        if not self.unclosed:
            self.unclosed, self.affected = unclosed, affected


_UNQUOTED_REDIRECT_RE = re.compile(r"(?:&>>?|>>?&?)\|?|<<<|<<-?|<[&>]?")
# A zsh numeric glob. In bash the same text is two redirections, so keeping it
# as an argument is the reading that hides no later word.
_ZSH_NUMERIC_GLOB_RE = re.compile(r"<\d*-\d*>")
# A parameter without operators. In a redirection target, it adds no argument.
_PLAIN_PARAMETER_RE = re.compile(r"\$(?:\w+|[$?!#-]|\{\w+\})")
_QUOTED_PARAMETER_RE = re.compile(
    r"\\.|\$[=~^+]*(?:[^\W\d]\w*|\d+|[$@*#?!-])", re.DOTALL
)
# zsh reads `:` and a letter after a parameter as a modifier. Before `refs/`,
# the rest of the word stays long enough that the value cannot select a branch.
_ZSH_MODIFIER_RE = re.compile(r":(?!refs/)[A-Za-z]")


def _has_zsh_modifier(quoted: str) -> bool:
    """Whether zsh can read a modifier in this double-quoted text."""
    if ":" not in quoted:
        return False
    closing: dict[int, int] = {}
    opened: list[int] = []
    for bracket in re.finditer(r"[][]", quoted):
        if bracket.group() == "[":
            opened.append(bracket.start())
        elif opened:
            closing[opened.pop()] = bracket.end()
    for parameter in _QUOTED_PARAMETER_RE.finditer(quoted):
        if parameter.group().startswith("\\"):
            continue
        end = parameter.end()
        while end in closing:
            end = closing[end]
        if _ZSH_MODIFIER_RE.match(quoted, end):
            return True
    return False


# A word before a redirection that some shells pass to the command. A single
# digit is certain, except before ``&>``.
_PASSED_DESCRIPTOR_RE = re.compile(r"[0-9]{2,}|\{\w+(?:\[[^]]*\])?\}")


def _mark_redirections(
    text: str, marker: str, notes: _SyntaxNotes, in_word: bool = False
) -> str:
    """Turn each unquoted redirection into one word that starts with ``marker``.

    The tokenizer would otherwise split the command at the ``&`` of ``2>&1``,
    and glue ``>log`` to the word before it. The marked word keeps only the
    command substitutions of the target. The body of a process substitution in
    the target, as in ``> >(tee log)``, moves behind its command.

    Shells disagree on some forms. ``marker?`` stands before a word that is
    either passed to the command or a part of the redirection, as in ``>! word``,
    ``>&-word``, ``{fd}>file`` and ``10>file``. ``marker%`` shows where the
    command may end: at the ``&`` of ``&>file``, or at the ``#`` of ``>&-#text``.

    A process substitution can also be an argument, as in ``-o <(cat log)``. One
    word takes its place, so the command goes on after it. ``marker*`` stands for
    parentheses after another word, which can be a zsh glob group, as in
    ``-o (a|b)``, or a subshell or pattern, as in ``f() (command)``. A group that
    is attached to a word, as in ``ma(i)n``, stays in that word, and ``marker^``
    follows the second one, as in ``in(|n)(N)``.

    ``notes`` receives each text that a shell can expand, split, or read
    differently. ``marker~`` plus its number and ``~`` is in such a word, or
    stands alone for a redirection. ``in_word`` is true for a group in a word.

    ``text`` must come from ``normalize_command_separators``, after its
    here-document bodies were handled. Text from an unclosed quote, expansion,
    or group on is left unchanged, so nothing in it can be dropped.
    """
    out: list[str] = []
    moved = ""
    command_start = 0
    command_index = 0
    # Where the current word starts in ``out`` and in ``text``.
    word_start = 0
    word_index = 0
    # The number of the note about the current word.
    word_note = -1
    index = 0

    def note(start: int, end: int) -> str:
        notes.spellings.append(text[start:end])
        return f"~{len(notes.spellings) - 1}~"

    def mark_word(quoted: bool = False) -> None:
        nonlocal word_note
        if word_note < 0:
            word_note = len(notes.spellings)
            out.append(marker + note(word_index, word_index))
            notes.quoted.add(word_note)
        if not quoted:
            notes.quoted.discard(word_note)

    def finish_word(end: int) -> None:
        nonlocal word_note
        if word_note >= 0:
            notes.spellings[word_note] = text[word_index:end]
            word_note = -1

    def leave_unclosed() -> None:
        finish_word(len(text))
        notes.leave_unclosed(text[index:], text[command_index:])
        out.append(text[index:])

    def mark_group(raw: str, in_word: bool = False) -> str:
        unclosed = notes.unclosed
        body = _mark_redirections(raw, marker, notes, in_word)
        if notes.unclosed != unclosed:
            notes.affected = text[command_index:]
        return body

    def span_end(start: int) -> int:
        """Return the end of the quoted, escaped, or expanded span, or -1."""
        char = text[start]
        if text.startswith("$'", start):
            end = start + 2
            while end < len(text) and text[end] != "'":
                end += 2 if text[end] == "\\" else 1
            if end >= len(text):
                return -1
        elif char == "\\":
            end = start + 1
        elif char == "'":
            end = text.find("'", start + 1)
        elif char == '"':
            end = _double_quoted_end(text, start, 0)
        elif text.startswith("${", start):
            end = _parameter_expansion_end(text, start, 0, False)
        else:
            end = start
        return min(end + 1, len(text)) if end >= 0 else -1

    def skip_blanks(start: int) -> int:
        blanks = re.compile(r"(?:[ \t]|\\\n)*").match(text, start)
        return blanks.end() if blanks else start

    def read_target(start: int) -> tuple[int, str, bool]:
        """Return the target's end, or -1, its groups, and if it is readable."""
        end = start
        bodies = ""
        readable = True
        while end < len(text):
            parameter = _PLAIN_PARAMETER_RE.match(text, end)
            if parameter:
                end = parameter.end()
                continue
            glob = _ZSH_NUMERIC_GLOB_RE.match(text, end)
            group = re.compile(r"[<>]?\(").match(text, end)
            if glob:
                readable = False
                end = glob.end()
            elif group:
                # A process substitution, a zsh glob group, or a bash extglob.
                closing = _command_substitution_end(text, group.end())
                if closing < 0:
                    return -1, "", False
                body = mark_group(text[group.end() : closing])
                bodies += f" ; ( {body} ) "
                # Only one process substitution on its own is readable.
                following = text[closing + 1 : closing + 2]
                readable = (
                    readable
                    and end == start
                    and len(group.group()) == 2
                    and (not following or following in " \t\r\n;&|)")
                )
                end = closing + 1
            elif text[end] in " \t\r\n;&|()<>":
                break
            else:
                readable = readable and not (
                    text[end] in "*?[`"
                    or text[end] == "$"
                    and text[end + 1 : end + 2] not in ("'", '"')
                )
                end = span_end(end)
                if end < 0:
                    return -1, "", False
        return end, bodies, readable

    while index < len(text):
        if text.startswith("\\\n", index):
            index += 2
            continue
        # `=(` at the start of a word is a process substitution in zsh.
        group = re.compile(r"(?:[<>]|(?<!\S)=)?\(").match(text, index)
        closing = _command_substitution_end(text, group.end()) if group else -1
        if group and closing < 0:
            leave_unclosed()
            break
        if group:
            # A whole group, so its parentheses do not start another command.
            raw = text[group.end() : closing]
            word = "".join(out[word_start:])
            in_a_word = len(group.group()) == 1 and bool(
                word and not word.endswith("$") and raw.strip()
            )
            # The tokenizer keeps the first group in its word. It would split
            # the command at the next one, so that split is one more reading.
            splits = in_a_word and not in_word and word[-1] in ")<>"
            body = mark_group(raw, in_word or in_a_word and not splits)
            after_blank = len(out) > command_start and out[-1].endswith((" ", "\t"))
            if len(group.group()) == 2:
                moved += f" ; ( {body} ) "
                mark_word()
                out.append(text[index])
            elif splits:
                moved += f" ; ( {body} ) "
                escaped = re.sub(
                    r"\\.|\W",
                    lambda match: match.group()
                    if len(match.group()) > 1
                    else "\\" + match.group(),
                    raw,
                    flags=re.DOTALL,
                )
                mark_word()
                out.append(rf"\({escaped}\){marker}^")
            elif in_a_word:
                mark_word()
                out.append(f"({body})")
            elif after_blank and any(
                piece.strip() for piece in itertools.islice(out, command_start, None)
            ):
                moved += f" ; ( {body} ) "
                rest = re.compile(r"[^\s;&|()<>'\"\\$`]*").match(text, closing + 1)
                spelling = note(index, rest.end() if rest else closing + 1)
                out.append(f" {marker}*{spelling} ")
                word_start = len(out)
                word_index = closing + 1
            else:
                finish_word(index)
                out.append(f"({body})")
                word_start = len(out)
                word_index = closing + 1
            index = closing + 1
            continue
        glob = _ZSH_NUMERIC_GLOB_RE.match(text, index)
        operator = _UNQUOTED_REDIRECT_RE.match(text, index)
        if glob:
            end = glob.end()
            mark_word()
        elif operator:
            start = skip_blanks(operator.end())
            either = text.startswith(("! ", "!\t"), operator.end())
            if either:
                start = skip_blanks(operator.end() + 1)
            end, bodies, readable = read_target(start)
            if end < 0:
                leave_unclosed()
                break
            if end > start or either:
                ampersand = operator.group().startswith("&")
                descriptor = re.sub(
                    re.escape(marker) + r"~\d+~", "", "".join(out[word_start:])
                )
                digit = re.fullmatch(r"[0-9]", descriptor)
                redirection = index
                finish_word(index)
                if digit or _PASSED_DESCRIPTOR_RE.fullmatch(descriptor):
                    redirection = word_index
                    del out[word_start:]
                    if ampersand or not digit:
                        readable = False
                        out.append(f" {marker}? {descriptor} ")
                if ampersand:
                    # Readable only at the end of the command.
                    out.append(f" {marker}%{note(redirection, end)} ")
                target = text[start:end]
                passed = either
                if operator.group() in {">&", "<&"} and target.startswith("-"):
                    passed = True
                    target = target[1:]
                    if target.startswith("#"):
                        out.append(f" {marker}% ")
                kept = "".join(
                    match.group()
                    for match in _COMMAND_SUBSTITUTION_PLACEHOLDER_RE.finditer(target)
                )
                if bodies:
                    moved += bodies
                    # What the command receives if the shell passes it on.
                    target = f"/dev/fd/63{kept}"
                if passed and target:
                    readable = False
                    out.append(f" {marker}? {target} ")
                else:
                    out.append(f" {marker}{kept} ")
                if not readable:
                    out.append(f" {marker}{note(redirection, end)} ")
                word_start = len(out)
                word_index = end
                index = end
                continue
            end = operator.end()
        else:
            end = span_end(index)
            if end < 0:
                leave_unclosed()
                break
            char = text[index]
            if (
                char in "*?[`"
                or char == "$"
                and text[index + 1 : index + 2] not in ("'", '"')
            ):
                mark_word()
            elif char == '"' and _has_zsh_modifier(text[index:end]):
                mark_word(quoted=True)
        if not glob and text[index] in " \t\r\n;&|()<>":
            finish_word(index)
        if text[index] in "\r\n;&|()":
            out.append(moved)
            moved = ""
            command_start = len(out) + 1
            command_index = end
        out.append(text[index:end])
        if not glob and text[index] in " \t\r\n;&|()<>":
            word_start = len(out)
            word_index = end
        index = end
    finish_word(index)
    out.append(moved)
    return "".join(out)


# Commands that can start after one of the groups in a command. The last start
# is always read. Past this limit, ``_redirection_readings`` leaves some out.
_GROUP_START_LIMIT = 4
# Uncertain words that are read both ways, independently of each other. Past this
# limit, only two readings are left.
_UNCERTAIN_WORD_LIMIT = 3


def _redirection_readings(
    words: list[str], marker: str, notes: _SyntaxNotes
) -> list[SimpleCommand]:
    """Return the commands that a shell can read in marked ``words``.

    If there are more than the limits above allow, an ``UNREADABLE_PUSH_COMMAND``
    stands for those that are left out.
    """
    readings: list[SimpleCommand] = []
    finding = ""
    left_out = ""

    def spelling(tag: str) -> str:
        number = tag.split("~")[1:2]
        return notes.spellings[int(number[0])] if number else ""

    def unreadable(text: str, tag: str) -> UnreadableWord:
        quoted = int(tag.split("~")[1]) in notes.quoted
        return UnreadableWord(text, spelling(tag), quoted)

    # Each word without its tags, or the tag that stands in its place.
    note_re = re.compile(re.escape(marker) + r"~\d+~")
    marked: list[tuple[str | None, str]] = []
    for word in words:
        noted = note_re.search(word)
        pieces = note_re.sub("", word).split(f"{marker}^")
        text = "".join(pieces)
        if text.startswith(marker):
            marked.append((None, text.removeprefix(marker)))
        elif noted and not text:
            finding = finding or spelling(noted.group())
        else:
            if noted:
                text = unreadable(text, noted.group())
            marked.append((text, f"^{pieces[-1]}" if len(pieces) > 1 else ""))
    # Whether each uncertain word is first read as passed. The order matters,
    # because the first refusal counts: `10` can be a command, `{fd}` cannot.
    first = [
        bool(re.fullmatch(r"[0-9]{2,}", following or ""))
        for (word, tag), (following, _) in zip(marked, marked[1:])
        if word is None and tag == "?"
    ]
    choices: Iterable[tuple[bool, ...]] = itertools.product(
        *((passed, not passed) for passed in first)
    )
    if len(first) > _UNCERTAIN_WORD_LIMIT:
        left_out = finding
        choices = ((False,) * len(first), (True,) * len(first))
    for choice in choices:
        passed = iter(choice)
        commands = [SimpleCommand()]
        current = [commands[0]]
        # Each command without its groups, which can match nothing.
        ungrouped: dict[int, SimpleCommand] = {}
        keep = True
        ended = ""

        def start(*words_after: str) -> None:
            """Let another command start here, and keep reading the others."""
            nonlocal current, left_out
            if len(current) > _GROUP_START_LIMIT:
                left_out = left_out or ended or "("
            commands.append(SimpleCommand(words_after))
            current = [*current[:_GROUP_START_LIMIT], commands[-1]]

        for word, tag in marked:
            if word is not None:
                if keep:
                    finding = finding or ended
                    for command in current:
                        command.append(word)
                        if id(command) in ungrouped:
                            ungrouped[id(command)].append(word)
                    if tag:
                        # The command can also end before the group.
                        commands.append(SimpleCommand(current[-1]))
                        start(*filter(None, [tag[1:]]))
                keep = True
            elif tag == "?":
                keep = next(passed)
            elif tag.startswith("%"):
                ended = ended or spelling(tag)
                for command in current:
                    commands.append(SimpleCommand(command))
                    commands.append(SimpleCommand(ungrouped.get(id(command), ())))
                start()
            elif tag.startswith("*"):
                # The group is one word, or it matches nothing, or a command
                # starts after it.
                ended_before = SimpleCommand(current[-1])
                for command in current:
                    if id(command) not in ungrouped:
                        ungrouped[id(command)] = SimpleCommand(command)
                        commands.append(ungrouped[id(command)])
                    command.append(unreadable("/dev/null", tag))
                commands.append(ended_before)
                start()
        readings.extend(c for c in commands if c and c not in readings)
    if left_out:
        readings.append(SimpleCommand((UNREADABLE_PUSH_COMMAND, left_out)))
    for command in readings:
        command.syntax_finding = finding
    return readings


def _shield_quoted_output_operators(command: str) -> tuple[str, str | None]:
    """Retain output-operator origin through shlex's quote removal."""
    if ">" not in command:
        return command, None
    marker = "__agent_runtime_quoted_output_operator__"
    while marker in command:
        marker += "_"
    out: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'" and index + 1 < len(command):
            following = command[index + 1]
            out.append("\\" + marker if following == ">" else command[index:index + 2])
            index += 2
            continue
        if char in {"'", '"'}:
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
        out.append(marker if char == ">" and quote is not None else char)
        index += 1
    rewritten = "".join(out)
    return rewritten, marker if rewritten != command else None


def shell_tokens(command: str) -> list[str]:
    return _checked_shell_tokens(command) or []


def _checked_shell_tokens(command: str) -> list[str] | None:
    """Return shell tokens, or ``None`` when the text cannot be tokenized."""
    try:
        shielded, quoted_output = _shield_quoted_output_operators(
            _shield_dynamic_word_parentheses(
                _shield_parameter_expansion_operators(
                    _shield_clobber_redirects(command)
                )
            ),
        )
        lexer = shlex.shlex(
            shielded,
            posix=True,
            punctuation_chars=";&|()",
        )
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
        if quoted_output is None:
            return tokens
        return [
            _QuotedOutputWord(word.replace(quoted_output, ">"))
            if re.match(rf"\d*{re.escape(quoted_output)}", word)
            else word.replace(quoted_output, ">")
            for word in tokens
        ]
    except ValueError:
        return None


def is_shell_separator(token: str) -> bool:
    return token in SHELL_SEPARATOR_TOKENS or bool(token) and all(
        char in ";&|()" for char in token
    )


def normalize_command_separators(command: str) -> str:
    """Replace unquoted newlines with `;` so multi-line commands split.

    `shell_tokens` runs `shlex` with `whitespace_split`, which treats a newline
    as ordinary whitespace rather than a command boundary. Without this, a
    common multi-line invocation such as::

        cd /repo
        bash scripts/ci/all.sh && bash tests/hooks/run.sh

    collapses `cd` and the next line's command into one simple command whose
    command-position token is `cd`, so the real command is never recognized.

    Single-quoted spans are preserved verbatim. A backslash escapes the
    following character, except a backslash-LF line continuation — which bash
    removes both when unquoted and inside double quotes — so it is dropped
    entirely and the logical line continues without leaving a stray newline
    token (or a split quoted subcommand) that would hide the real command from
    the guards. A backslash-CR is not a continuation in bash, so it is left
    intact (and a following unquoted LF still acts as a separator).
    """
    out: list[str] = []
    quote = None  # active quote char ("'" or '"'), or None when unquoted
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if quote == "'":
            out.append(char)
            if char == "'":
                quote = None
            index += 1
        elif quote == '"':
            if char == "\\" and index + 1 < length:
                nxt = command[index + 1]
                if nxt == "\n":
                    # Bash removes a backslash-LF line continuation inside double
                    # quotes too, so `"com\<newline>mit"` is the word `commit`.
                    # Drop both so a quoted subcommand is not hidden behind an
                    # embedded newline token (guard bypass).
                    index += 2
                    continue
                out.append(char)
                out.append(nxt)
                index += 2
                continue
            out.append(char)
            if char == '"':
                quote = None
            index += 1
        elif char == "\\" and index + 1 < length:
            nxt = command[index + 1]
            if nxt == "\n":
                # Shell line continuation (backslash-LF): removed entirely so the
                # logical line continues without leaving a stray newline token
                # between an executable and its subcommand (`git \<newline> commit`).
                index += 2
            else:
                # Any other escaped char keeps both chars. A lone CR is NOT a
                # continuation in bash (`\<CR>` escapes the CR; a following LF
                # still separates), so dropping it would false-block
                # `git \<CR><LF> commit`, which bash does not run as a commit.
                out.append(char)
                out.append(nxt)
                index += 2
        elif char in ("'", '"'):
            quote = char
            out.append(char)
            index += 1
        elif char in ("\n", "\r"):
            out.append(";")
            index += 1
        else:
            out.append(char)
            index += 1
    return "".join(out)


def _parse_heredoc_delimiter(line: str, index: int) -> tuple[str, int, bool]:
    """Read a here-doc delimiter word starting at ``index``.

    Returns the *unquoted* delimiter (the form bash compares the closing line
    against) and the index just past it. Quotes and backslash escapes around the
    delimiter are stripped, matching bash.
    """
    out: list[str] = []
    quoted = False
    length = len(line)
    while index < length:
        char = line[index]
        if char in (" ", "\t", "<", ">", "|", "&", ";", "(", ")"):
            break
        if char == "$" and index + 1 < length and line[index + 1] in ("'", '"'):
            quoted = True
            quote = line[index + 1]
            index += 2
            while index < length and line[index] != quote:
                if quote == "'" and line[index] == "\\" and index + 1 < length:
                    out.append(line[index + 1])
                    index += 2
                    continue
                out.append(line[index])
                index += 1
            index += 1  # skip closing quote
            continue
        if char in ("'", '"'):
            quoted = True
            quote = char
            index += 1
            while index < length and line[index] != quote:
                out.append(line[index])
                index += 1
            index += 1  # skip closing quote
            continue
        if char == "\\" and index + 1 < length:
            quoted = True
            out.append(line[index + 1])
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out), index, quoted


SHELL_HEREDOC_EXECUTORS = {"bash", "sh", "dash", "ksh", "zsh"}


def _starts_shell_comment(line: str, index: int) -> bool:
    return index == 0 or line[index - 1] in " \t;&|()"


def _line_has_unquoted_continuation(line: str) -> bool:
    run = len(line) - len(line.rstrip("\\"))
    if run == 0 or run % 2 == 0:
        return False

    quote: str | None = None
    index = 0
    stop = len(line) - run
    while index < stop:
        char = line[index]
        if quote == "'":
            if char == "'":
                quote = None
            index += 1
            continue
        if quote == '"':
            if char == "\\" and index + 1 < stop:
                index += 2
                continue
            if char == '"':
                quote = None
            index += 1
            continue
        if char == "\\" and index + 1 < stop:
            index += 2
            continue
        if char in ("'", '"'):
            quote = char
        index += 1
    return quote != "'"


def _simple_command_spanning(line: str, op_start: int) -> list[str]:
    """Tokens of the simple command containing the redirection at ``op_start``.

    Unlike a prefix-only scan, this also keeps operands and redirections that
    appear AFTER the here-doc operator, so a trailing script-file operand
    (``bash <<EOF ./script.sh``) or a later input redirection stays visible when
    deciding whether the body is the shell's executed script. Splitting exactly
    at ``op_start`` keeps any fd prefix glued to its operator as one token.
    """
    before: list[str] = []
    for token in shell_tokens(line[:op_start]):
        if is_shell_separator(token):
            before = []
            continue
        before.append(token)
    after: list[str] = []
    for token in shell_tokens(line[op_start:]):
        if is_shell_separator(token):
            break
        after.append(token)
    return before + after


# A token that begins a redirection: optional fd digits then an operator. The
# `&>` / `&>>` arms only fire on raw text; `shell_tokens` (shlex with `&` in
# `punctuation_chars`) splits an `&`-redirection into separate tokens, so a
# tokenized operand never reaches the walk starting with `&`.
_CLOBBER_REDIRECT_RE = re.escape(CLOBBER_REDIRECT_MARKER)
_REDIRECT_TOKEN_RE = re.compile(
    rf"^(?:\d*(?:<<<|<<-?|<>|<&|>{_CLOBBER_REDIRECT_RE}|>>|>&|<|>)|&>>|&>)"
)

# Bash invocation options that always bind the FOLLOWING word as an argument.
# When the next token is instead a redirection or here-doc operator, bash never
# reads it as the argument and aborts with "option requires an argument", so the
# here-doc body is never executed.
_OPTIONS_TAKING_WORD_ARG = {"--init-file", "--rcfile"}

# Bash invocation options that print metadata/help/usage or abort before reading
# stdin. The here-doc body is data for these commands, not script text.
_BASH_EXIT_BEFORE_STDIN_LONG_OPTIONS = {"--version", "--help", "--usage"}

# zsh GNU-style `--option-name` invocation options that are valid AND still read
# and run stdin as the script (verified against zsh 5.9). They only toggle
# startup-file loading. Every OTHER zsh long option is excluded on purpose:
# `--noexec`/`--no-exec` parse but do not run the body, `--version`/`--help`
# exit before stdin, `--emulate <mode>` needs a word argument, and an unknown
# name aborts zsh with "no such option" — crediting any of those would be a
# false validation credit. An unlisted-but-valid option is a safe false
# negative, so keep this allowlist tight.
_ZSH_STDIN_SCRIPT_LONG_OPTIONS = {
    "--rcs",
    "--no-rcs",
    "--globalrcs",
    "--no-globalrcs",
}

# Bash's invocation-level -O/+O is special: with no shopt name, it lists shopt
# state and continues to read stdin. With an unknown shopt name, it aborts before
# executing stdin. Keep this list conservative; an unlisted future shopt option
# becomes a false negative rather than an unsafe gate credit.
_BASH_SHOPT_OPTIONS = {
    "assoc_expand_once",
    "autocd",
    "cdable_vars",
    "cdspell",
    "checkhash",
    "checkjobs",
    "checkwinsize",
    "cmdhist",
    "compat31",
    "compat32",
    "compat40",
    "compat41",
    "compat42",
    "compat43",
    "compat44",
    "complete_fullquote",
    "direxpand",
    "dirspell",
    "dotglob",
    "execfail",
    "expand_aliases",
    "extdebug",
    "extglob",
    "extquote",
    "failglob",
    "force_fignore",
    "globasciiranges",
    "globskipdots",
    "globstar",
    "gnu_errfmt",
    "histappend",
    "histreedit",
    "histverify",
    "hostcomplete",
    "huponexit",
    "inherit_errexit",
    "interactive_comments",
    "lastpipe",
    "lithist",
    "localvar_inherit",
    "localvar_unset",
    "login_shell",
    "mailwarn",
    "no_empty_cmd_completion",
    "nocaseglob",
    "nocasematch",
    "noexpand_translation",
    "nullglob",
    "patsub_replacement",
    "progcomp",
    "progcomp_alias",
    "promptvars",
    "restricted_shell",
    "shift_verbose",
    "sourcepath",
    "varredir_close",
    "xpg_echo",
}
_BASH_SHOPT_OPTION_FLAGS = {"-O", "+O"}


def _bash_exits_before_stdin_long_option(token: str) -> bool:
    """Return true for exact and value-suffixed Bash metadata options."""
    option, _, _ = token.partition("=")
    return option in _BASH_EXIT_BEFORE_STDIN_LONG_OPTIONS


def _redirect_consumes_next(token: str) -> bool:
    """True when a redirection operator token carries no attached target word.

    ``<`` / ``<<`` / ``>`` written with a following space take the next token as
    their target (or here-doc delimiter), so that token must be skipped rather
    than mistaken for a script-file operand.
    """
    match = _REDIRECT_TOKEN_RE.match(token)
    return bool(match) and token[match.end() :] == ""


def _skip_redirections(invocation: list[str], cursor: int) -> int:
    """Return the next token index after any redirections at ``cursor``."""
    while cursor < len(invocation) and _REDIRECT_TOKEN_RE.match(invocation[cursor]):
        cursor += 2 if _redirect_consumes_next(invocation[cursor]) else 1
    return cursor


def invocation_without_redirections(invocation: list[str]) -> list[str]:
    """Return ``invocation`` with redirection operators and their operands removed.

    A simple command's tokens can carry redirections (``2>/dev/null``,
    ``< /dev/null``, ``>| file``) that the shell consumes before the executable
    runs. Callers that inspect an invocation's executable and real arguments —
    for example when selecting a single positional target — must not mistake a
    redirection operand for an argument. Reuses the same redirection grammar as
    ``_skip_redirections``.
    """
    result: list[str] = []
    index = 0
    while index < len(invocation):
        token = invocation[index]
        if _REDIRECT_TOKEN_RE.match(token):
            index += 2 if _redirect_consumes_next(token) else 1
            continue
        result.append(token)
        index += 1
    return result


# A token that begins an stdin/input redirection: optional fd digits then an
# input operator. Output operators (`>`, `>>`, `>&`) are deliberately excluded.
_INPUT_REDIRECT_TOKEN_RE = re.compile(r"^\d*(?:<<<|<<-?|<>|<&|<)")


def _skip_input_redirections(invocation: list[str], cursor: int) -> int:
    """Skip leading stdin/input redirections when locating an option's word arg.

    This skips only input redirections (a real ``<<EOF`` / ``<`` competing for
    the argument slot) so a later word can still bind as the option argument —
    the legitimate ``--rcfile <<EOF arg`` case, where the argument lands after a
    here-doc redirection. It deliberately does NOT skip output-redirect-shaped
    tokens: the caller inspects the resulting slot and refuses to credit when it
    is output-redirect-shaped (``--rcfile >out``), the conservative reading.
    """
    while cursor < len(invocation) and _INPUT_REDIRECT_TOKEN_RE.match(
        invocation[cursor]
    ):
        cursor += 2 if _redirect_consumes_next(invocation[cursor]) else 1
    return cursor


def _stdin_redirect_kind(token: str) -> str | None:
    """Classify how a token redirects stdin (fd 0 or unspecified).

    Returns ``"heredoc"`` for ``<<`` / ``0<<``, ``"override"`` for a here-string
    ``<<<`` or a plain stdin input redirection (``<``, ``0<``, ``<>``) that
    supersedes a here-doc body, or ``None`` for output redirections and explicit
    non-stdin descriptors. (``<&`` / ``>&`` are split by the tokenizer into
    ``<`` / ``>`` plus ``&``, so a tokenized ``<&`` lands on the plain ``<`` arm.)
    """
    match = re.match(r"^(\d*)(<<<|<<-?|<>|<&|<|>>|>&|>)", token)
    if not match:
        return None
    fd, operator = match.group(1), match.group(2)
    if fd not in ("", "0") or operator.startswith(">"):
        return None
    if operator.startswith("<<") and operator != "<<<":
        return "heredoc"
    return "override"


def _heredoc_body_is_executed_by_shell(
    line: str, op_start: int, fd: int | None
) -> bool:
    # A here-doc on an explicit non-stdin descriptor (e.g. `bash -s 3<<EOF`) is
    # data on that fd, never the shell's executed script.
    if fd is not None and fd != 0:
        return False

    invocation = invocation_tokens(_simple_command_spanning(line, op_start))
    if not invocation:
        return False
    executor = PurePosixPath(invocation[0]).name
    if executor not in SHELL_HEREDOC_EXECUTORS:
        return False
    # The `--rcfile`/`--init-file` word-argument options, the `-O`/`+O` shopt
    # flags, and the `+s` stdin-as-script spelling are Bash-specific. A POSIX
    # `sh`/`dash`/`ksh` invocation aborts on (or never honours) them before the
    # here-doc body runs, so crediting them for those executors is a false
    # validation credit. Gate that grammar on an actual ``bash``. `zsh` is the
    # exception for a small allowlist of GNU-style `--option-name` invocation
    # options (the startup-file toggles in `_ZSH_STDIN_SCRIPT_LONG_OPTIONS`) that
    # still run stdin as the script; every other zsh long option is refused
    # below. `ksh` is intentionally folded into the POSIX reject path as the safe
    # (never over-crediting) default; its `--option` spellings are untested here,
    # so add an `is_ksh` branch only with cases that prove a real ksh here-doc
    # script runs.
    is_bash = executor == "bash"
    is_zsh = executor == "zsh"

    # A second stdin here-doc, a here-string, or a plain `< file` input
    # redirection supersedes or competes with this body, so it is no longer
    # reliably the executed script. Bias to "data" (drop): that can only fail to
    # credit a validation, never wrongly credit one. The count includes the
    # here-doc under evaluation, so `> 1` means a second stdin here-doc exists.
    heredocs = 0
    for token in invocation:
        kind = _stdin_redirect_kind(token)
        if kind == "override":
            return False
        if kind == "heredoc":
            heredocs += 1
    if heredocs > 1:
        return False

    forced_stdin_script = False
    noexec = False
    cursor = 1
    past_options = False
    seen_short_option = False
    while cursor < len(invocation):
        token = invocation[cursor]
        if _REDIRECT_TOKEN_RE.match(token):
            cursor = _skip_redirections(invocation, cursor)
            continue
        if past_options:
            break  # operand after `--`: bash runs it as the script file
        if token in {"-c", "--command"}:
            return False
        if token == "--":
            past_options = True
            cursor += 1
            continue
        if token.startswith("--"):
            if is_zsh:
                # zsh accepts GNU-style `--option-name` invocation options, but
                # only some leave stdin as the executed script. Credit just the
                # verified startup-file toggles, and only before any short
                # option: some zsh short options end option processing (`-b`, or
                # a cluster ending in `-` such as `-x-`), after which `--no-rcs`
                # is a script-file operand and the body is its stdin DATA, not the
                # script. Refusing a long option once a short option has been
                # seen avoids enumerating every zsh terminator letter while never
                # over-crediting; an unknown name aborts zsh, `--noexec` parses
                # but does not run, `--version`/`--help` exit, and `--emulate
                # <mode>` takes a word argument, so refusing the rest is also the
                # safe direction.
                if token in _ZSH_STDIN_SCRIPT_LONG_OPTIONS and not seen_short_option:
                    cursor += 1
                    continue
                return False
            # GNU long options are otherwise Bash-only and, even on Bash, are
            # only recognized before any single-character option (Bash manual).
            # For a POSIX sh/dash/ksh executor, or a late long option after a
            # short flag, the shell aborts or treats the token as the script-file
            # operand before the here-doc body runs, so never credit it.
            if not is_bash or seen_short_option:
                return False
            if _bash_exits_before_stdin_long_option(token):
                return False
            if token in _OPTIONS_TAKING_WORD_ARG:
                # The option needs a following word argument. Skip an input
                # redirection (a real `<<EOF` competing for the arg slot) so a
                # later word can still bind (`--rcfile <<EOF -s`). But an
                # output-redirect-shaped candidate is never a safe argument: an
                # unquoted `>out` is a real redirection bash removes, leaving the
                # option argument-less so it aborts, and a quoted `'>out'` is
                # indistinguishable after quote stripping. Refuse both rather
                # than wrongly credit the body. Input redirections were just
                # consumed, so a remaining `_REDIRECT_TOKEN_RE` match here can
                # only be an output redirection.
                arg_cursor = _skip_input_redirections(invocation, cursor + 1)
                if arg_cursor >= len(invocation) or _REDIRECT_TOKEN_RE.match(
                    invocation[arg_cursor]
                ):
                    return False
                cursor = arg_cursor + 1
                continue
            # Any other long option (e.g. `--posix`) is a single unit, never a
            # compact short-flag cluster, so `--posix` must not be read as `-s`.
            cursor += 1
            continue
        if token in _BASH_SHOPT_OPTION_FLAGS:
            if not is_bash:
                return False
            seen_short_option = True
            arg_cursor = _skip_input_redirections(invocation, cursor + 1)
            if arg_cursor >= len(invocation):
                cursor += 1
                continue
            if invocation[arg_cursor] not in _BASH_SHOPT_OPTIONS:
                return False
            cursor = arg_cursor + 1
            continue
        if token.startswith(("-", "+")) and token != "-":
            sign, cluster = token[0], token[1:]
            seen_short_option = True
            if "c" in cluster:
                return False
            if "n" in cluster:
                noexec = sign == "-"
            # `-s` forces stdin-as-script on every POSIX shell; the `+s` spelling
            # only does so on Bash (dash/sh open the operand as a command file),
            # so credit `+s` for an actual bash executor only.
            if "s" in cluster and (sign == "-" or is_bash):
                forced_stdin_script = True
            cursor += 1
            continue
        break  # first non-option operand: bash runs it, the body is its stdin data

    if noexec:
        return False
    if forced_stdin_script:
        return True
    return cursor >= len(invocation)  # no script-file operand -> stdin is the script


def _heredoc_delimiters_on_line(line: str) -> list[tuple[str, bool, bool, bool, int]]:
    """Return here-doc operators on a shell logical line, in order.

    Ignores `<<<` (here-string, which takes a word not a body), a `<<` inside
    single/double quotes, and a `<<` inside arithmetic `$(( ))` / `(( ))` (left
    shift), so those never start spurious body skipping.

    The third tuple member is true when the body is script content executed by a
    shell command such as ``bash <<EOF``. The fourth member records whether the
    delimiter word was quoted, which disables body expansion for inert
    here-docs. The final member is the redirection operator start index.
    """
    result: list[tuple[str, bool, bool, bool, int]] = []
    index = 0
    length = len(line)
    quote: str | None = None
    arith = 0
    while index < length:
        char = line[index]
        if quote is not None:
            if char == "\\" and quote == '"' and index + 1 < length:
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            index += 1
            continue
        if char == "#" and _starts_shell_comment(line, index):
            break
        if char == "\\" and index + 1 < length:
            index += 2
            continue
        if line.startswith("((", index):
            arith += 1
            index += 2
            continue
        if line.startswith("))", index) and arith > 0:
            arith -= 1
            index += 2
            continue
        if line.startswith("<<", index):
            if line.startswith("<<<", index):
                index += 3  # here-string, not a body
                continue
            if arith > 0:
                index += 2  # arithmetic left shift, not a here-doc
                continue
            # An explicit fd prefix (`0<<`, `3<<`) selects which descriptor the
            # body feeds. Leading digits count as an fd only when they form a
            # standalone redirection token, not the tail of a word like `foo2<<`.
            fd_begin = index
            while fd_begin > 0 and line[fd_begin - 1].isdigit():
                fd_begin -= 1
            fd: int | None = None
            op_start = index
            if fd_begin < index and (
                fd_begin == 0 or line[fd_begin - 1] in " \t;&|()<>"
            ):
                fd = int(line[fd_begin:index])
                op_start = fd_begin
            cursor = index + 2
            strip_tabs = False
            if cursor < length and line[cursor] == "-":
                strip_tabs = True
                cursor += 1
            while cursor < length and line[cursor] in (" ", "\t"):
                cursor += 1
            delimiter, cursor, delimiter_quoted = _parse_heredoc_delimiter(
                line, cursor
            )
            if delimiter:
                result.append(
                    (
                        delimiter,
                        strip_tabs,
                        _heredoc_body_is_executed_by_shell(line, op_start, fd),
                        delimiter_quoted,
                        op_start,
                    )
                )
            index = cursor
            continue
        index += 1
    return result


# Commands that read a here-document as data or as their own non-shell
# language. Only for these is an unquoted body reduced to the substitutions it
# expands; any other command keeps its expandable body visible to the guards.
HEREDOC_DATA_CONSUMERS = frozenset({"cat", "jq", "python", "python3"})
# Any redirection that can open a file for writing: `>`, `>>`, `>|`, `&>`,
# `&>>`, `>&word`, and `<>`. Only `/dev/null` and a numeric `>&N` / `>&-`
# descriptor dup write no file.
_WRITE_REDIRECT_RE = re.compile(
    r"(?:&>>?|<>|>&|>>?\|?)[ \t]*(?P<target>[^\s;&|()<>]*)"
)
_HEREDOC_DATA_CONSUMER_RE = re.compile(r"python3\.\d+")


def _heredoc_feeds_data_consumer(line: str, op_start: int) -> bool:
    """Whether a literal data consumer reads this body and nothing reads it on.

    A consumer whose output feeds a pipe or a process substitution could hand
    the body to a shell, so the body then stays visible as before; so does
    every body of a command that also runs a shell or writes a file anywhere
    (``_command_runs_a_shell``, ``_command_writes_a_file``).
    """
    if ">(" in line or "<(" in line:
        return False
    invocation = invocation_tokens(_simple_command_spanning(line, op_start))
    if not invocation or any(marker in invocation[0] for marker in "$`*?[~"):
        return False
    # A relative or project path (`./cat`, `bin/python3`) may be any script.
    if "/" in invocation[0] and not invocation[0].startswith(
        HEREDOC_CONSUMER_SYSTEM_DIRS
    ):
        return False
    rest = _checked_shell_tokens(line[op_start:])
    if rest is None or any(token in {"|", "|&"} for token in rest):
        return False
    executable = PurePosixPath(invocation[0]).name
    return executable in HEREDOC_DATA_CONSUMERS or bool(
        _HEREDOC_DATA_CONSUMER_RE.fullmatch(executable)
    )


HEREDOC_SHELL_WORDS = frozenset(
    {*SHELL_HEREDOC_EXECUTORS, "busybox", "csh", "fish", "mksh", "tcsh", "yash"}
)
HEREDOC_SHELL_BUILTINS = frozenset({".", "eval", "exec", "source"})
HEREDOC_CONSUMER_SYSTEM_DIRS = ("/bin/", "/usr/bin/")
# Words that can change what a bare consumer name resolves to.
HEREDOC_RESOLUTION_WORDS = frozenset(
    {
        "alias", "autoload", "builtin", "command", "disable", "enable",
        "function", "functions", "hash", "rehash", "unalias", "unfunction",
    }
)
# Precommand modifiers whose next word is still the command: `builtin hash`.
HEREDOC_PRECOMMAND_WORDS = frozenset(
    {"-", "builtin", "command", "nocorrect", "noglob", "time"}
)
HEREDOC_DECLARATION_WORDS = frozenset(
    {"declare", "export", "local", "readonly", "typeset"}
)
# A shell assignment word, including `NAME+=value` and `NAME[key]=value`.
_SHELL_ASSIGNMENT_WORD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=")
_RESOLUTION_ASSIGNMENT_RE = re.compile(r"^(?:PATH|path|commands)(?:\[[^\]]*\])?\+?=")


def _command_runs_a_shell(text: str) -> bool:
    """Whether command text outside here-doc bodies may run a shell script.

    A body written to a file, grouped into a pipe, or substituted into another
    command can still reach a shell elsewhere in the command, so any shell name
    counts, and ``.``/``source``/``eval``/``exec`` count in command position.
    So does an alias, function, hash, or PATH change, which can make a consumer
    name run something else. Text that cannot be tokenized counts too.
    """
    tokens = _checked_shell_tokens(normalize_command_separators(text))
    if tokens is None:
        return True
    previous = ""
    # After an `env` word (also behind a wrapper such as `nice`), until the end
    # of that simple command:
    # its options and NAME=value operands set the environment the consumer is
    # resolved in, and their grammar is not parsed here.
    env_operands = False
    for token in tokens:
        if PurePosixPath(token).name in HEREDOC_SHELL_WORDS:
            return True
        command_position = (
            not previous
            or is_shell_separator(previous)
            or previous in SHELL_CONTROL_PREFIX_TOKENS
            or previous in HEREDOC_PRECOMMAND_WORDS
            or bool(_SHELL_ASSIGNMENT_WORD_RE.match(previous))
        )
        if is_shell_separator(token) or token in SHELL_CONTROL_PREFIX_TOKENS:
            env_operands = False
        elif PurePosixPath(token).name == "env":
            env_operands = True
        # A consumer name the command redefines may no longer be the consumer.
        # Only a word the shell reads as a command or an assignment redefines
        # anything; the same word as an argument (`grep -o 'path=x'`) is data.
        if (
            (command_position and token in HEREDOC_RESOLUTION_WORDS)
            or (
                _RESOLUTION_ASSIGNMENT_RE.match(token)
                and (
                    command_position
                    or env_operands
                    or previous in HEREDOC_DECLARATION_WORDS
                )
            )
            or (previous == "(" and token == ")")
        ):
            return True
        if command_position and token in HEREDOC_SHELL_BUILTINS:
            return True
        previous = token
    return False


def _command_writes_a_file(text: str) -> bool:
    """Whether command text outside here-doc bodies redirects into a file.

    A body written to a file is a script something may run later, and a
    redirection on a group's closing line applies to the here-doc inside it, so
    any write redirection anywhere counts.
    """
    for match in _WRITE_REDIRECT_RE.finditer(text):
        operator = match.group(0)
        target = match.group("target")
        if target == "/dev/null":
            continue
        if operator.startswith(">&") and re.fullmatch(r"\d+|-", target):
            continue
        return True
    return False


def _has_unescaped(text: str, markers: tuple[str, ...]) -> bool:
    index = 0
    while index < len(text):
        if text[index] == "\\":
            index += 2
            continue
        if text.startswith(markers, index):
            return True
        index += 1
    return False


def _expanded_heredoc_body_residue(body: list[str]) -> list[str]:
    """Reduce an unquoted body fed to a data consumer to what it executes.

    The body is data except for its command substitutions. Once those are
    extracted to placeholders, only the placeholders remain, as one ``:`` line
    in place, so each substitution is still classified where the shell runs it.
    A body that still holds an unextracted substitution stays verbatim, and so
    does one with a backslash-newline: the shell joins it before matching the
    delimiter, so the body may end earlier than this line-based scan reads.
    """
    # Quotes are literal in an expanding body, so only the backslash run counts.
    for line in body:
        line = line.rstrip("\r")
        if (len(line) - len(line.rstrip("\\"))) % 2:
            return body
    text = "\n".join(body)
    if _has_unescaped(text, ("$(", "`")):
        return body
    placeholders = _COMMAND_SUBSTITUTION_PLACEHOLDER_RE.findall(text)
    return [": " + " ".join(placeholders)] if placeholders else []


_HEREDOC_BODY_MARKER = "__agent_runtime_heredoc_body_"


def _indirect_heredoc_executes(
    tokens: list[str], marker: str, marker_names: frozenset[str]
) -> bool:
    """Follow a literal body's consumer in body-free command text.

    This only controls blocking classification, never validation credit. The
    marker identifies one redirection, so unrelated shells and document writes
    cannot make every quoted body executable.
    """
    tokens = [part for token in tokens for part in (
        list(token) if is_shell_separator(token) and any(char in token for char in "()")
        else [token]
    )]
    # The tokenizer splits `2>&1` at the `&`, which is no separator there. Read
    # the joined form as well, so a body that either form runs counts.
    joined = list(tokens)
    for index in range(len(joined) - 2, 0, -1):
        if (
            joined[index] == "&"
            and re.fullmatch(r"\d*[<>]", joined[index - 1])
            and joined[index + 1] not in marker_names
        ):
            joined[index - 1 : index + 2] = ["".join(joined[index - 1 : index + 2])]
    if joined != tokens and _indirect_heredoc_executes(joined, marker, marker_names):
        return True

    def boundary(token: str) -> bool:
        return is_shell_separator(token) or token in {"{", "}"}

    def target_of(words: list[str]) -> list[str]:
        """Return the invocation in ``words`` without redirections in front.

        A shell takes them out before it reads the command name. An operator
        without a target stays, because a process substitution follows it.
        """
        while True:
            invocation = invocation_tokens(words)
            cursor = 0
            while cursor < len(invocation) and _REDIRECT_TOKEN_RE.match(invocation[cursor]):
                if _redirect_consumes_next(invocation[cursor]):
                    if cursor + 1 == len(invocation) or _REDIRECT_TOKEN_RE.match(
                        invocation[cursor + 1]
                    ):
                        break
                    cursor += 1
                cursor += 1
            if not cursor:
                return invocation
            words = invocation[cursor:]

    def command_at(index: int) -> tuple[int, int, list[str]]:
        start = index
        while start and not boundary(tokens[start - 1]):
            start -= 1
        end = index
        while end < len(tokens) and not boundary(tokens[end]):
            end += 1
        words = [word for word in tokens[start:end] if word not in marker_names]
        invocation = target_of(words)
        # doas has no shared transparent-launcher contract. Recognize only its
        # literal, option-free shell form here; other forms remain opaque.
        if invocation[:1] == ["doas"]:
            invocation = invocation[1:]
        # Only these option-free, literal launcher forms are transparent here.
        # Their option grammars and dynamic command construction remain opaque.
        if invocation[:1] == ["timeout"] and len(invocation) > 2 and re.fullmatch(
            r"\d+(?:\.\d+)?[smhd]?", invocation[1]
        ):
            invocation = target_of(invocation[2:])
        elif invocation[:1] == ["setsid"] and len(invocation) > 1 and not invocation[1].startswith("-"):
            invocation = target_of(invocation[1:])
        return start, end, invocation

    def stdin_shell(invocation: list[str], *, owns_here_doc: bool = False) -> bool:
        # Bash's lone '-' selects stdin. Keep this blocking-only normalization
        # out of the stricter validation-credit classifier.
        invocation = target_of(invocation)
        argv = invocation_without_redirections(invocation)
        if len(argv) == 2 and PurePosixPath(argv[0]).name == "bash" and argv[1] == "-":
            invocation = [word for word in invocation if word != "-"]
        text = shlex.join(invocation)
        # A downstream consumer's own stdin here-doc competes with the body
        # being followed. The direct executor already carries that body's op.
        if not owns_here_doc:
            text += " <<EOF"
        return _heredoc_body_is_executed_by_shell(text, len(text), 0)

    def stdin_filter(invocation: list[str]) -> bool:
        if any(_stdin_redirect_kind(word) == "override" for word in invocation):
            return False
        argv = invocation_without_redirections(invocation)
        if not argv:
            return False
        program = PurePosixPath(argv[0]).name
        return (program == "cat" and all(
            word in {"-", "/dev/stdin", "/dev/fd/0"} for word in argv[1:]
        )) or (program == "tee" and all(
            not word.startswith("-") or word in {"-", "-a", "-i"}
            for word in argv[1:]
        ))

    def pipeline_shell(separator: int) -> bool:
        while separator + 1 < len(tokens) and tokens[separator] in {"|", "|&"}:
            next_start, next_end, consumer = command_at(separator + 1)
            if stdin_shell(consumer):
                return True
            if not stdin_filter(consumer) or _stdout_redirect_targets(tokens[next_start:next_end]):
                return False
            separator = next_end
        return False

    def pipeline_stdout_open(separator: int) -> bool:
        """Only literal stdin-preserving filters carry this body's stdout."""
        while separator + 1 < len(tokens) and tokens[separator] in {"|", "|&"}:
            next_start, next_end, consumer = command_at(separator + 1)
            if not stdin_filter(consumer) or _stdout_redirect_targets(tokens[next_start:next_end]):
                return False
            separator = next_end
        return True

    index = tokens.index(marker)
    start, end, invocation = command_at(index)
    if not invocation:
        return False
    executable = invocation[0] if invocation[0] == "." else PurePosixPath(invocation[0]).name
    # A later input redirection replaces the body, also before the command name.
    if any(
        _stdin_redirect_kind(word) == "override"
        for word in invocation + tokens[index:end]
    ):
        return False
    if executable in {"source", "."} and invocation[1:2] in (
        ["/dev/stdin"], ["/dev/fd/0"],
    ):
        return True
    if executable in SHELL_HEREDOC_EXECUTORS:
        return stdin_shell(invocation, owns_here_doc=True)
    if executable not in {"cat", "tee"}:
        return False  # an interpreter's own language is not shell text

    operands: list[str] = []
    cursor = 1
    while cursor < len(invocation):
        if _REDIRECT_TOKEN_RE.match(invocation[cursor]):
            cursor = _skip_redirections(invocation, cursor)
        else:
            operands.append(invocation[cursor])
            cursor += 1
    if executable == "cat" and any(
        word not in {"-", "/dev/stdin", "/dev/fd/0"} for word in operands
    ):
        return False

    words = tokens[start:end]
    stdout_targets = _stdout_redirect_targets(words)
    targets = {
        str(PurePosixPath(target)) for target in (
            stdout_targets + _tee_targets(invocation_without_redirections(invocation))
        ) if target and not any(char in target for char in "$`*?[~")
    }

    if not stdout_targets and end < len(tokens) and pipeline_shell(end):
        return True

    # A group/subshell can carry this consumer's output into a shell. A <(
    # group instead becomes a literal script-file argument of the outer shell.
    stack: list[int] = []
    pairs: dict[int, int] = {}
    for position, token in enumerate(tokens):
        if token in {"(", "{"}:
            stack.append(position)
        elif token in {")", "}"} and stack:
            opening = stack.pop()
            if (tokens[opening], token) in {("(", ")"), ("{", "}")}:
                pairs[opening] = position
    # Pairs are collected on close, so inner stdout owners precede outer ones.
    body_stdout_open = not stdout_targets
    for opening, closing in pairs.items():
        if not opening < index < closing:
            continue
        process_substitution = opening > 0 and tokens[opening - 1] in {"<", ">"}
        forwarded_stdout = False
        if body_stdout_open and not process_substitution and closing + 1 < len(tokens):
            _, group_end, _ = command_at(closing + 1)
            group_targets = _stdout_redirect_targets(tokens[closing + 1:group_end])
            targets.update(str(PurePosixPath(target)) for target in group_targets
                           if target and not any(char in target for char in "$`*?[~"))
            if group_targets:
                body_stdout_open = False
            elif pipeline_shell(closing + 1):
                return True
        if body_stdout_open and process_substitution and tokens[opening - 1] == "<":
            outer_start, _, outer = command_at(opening - 1)
            if outer[-1:] == ["<"]:
                if outer[:-1] in (["source"], ["."]):
                    return True
                suffix_end = closing + 1
                if suffix_end < len(tokens):
                    _, suffix_end, _ = command_at(suffix_end)
                suffix = tokens[closing + 1:suffix_end]
                redirected_input = False
                if len(outer) > 1 and _REDIRECT_TOKEN_RE.match(outer[-2]):
                    if outer[-2] not in {"<", "0<"}:
                        body_stdout_open = False
                        continue  # a non-stdin/output fd consumes the script path
                    prefix = outer[:-2]
                    redirected_input = True
                else:
                    prefix = outer[:-1]
                # Redirected input leaves suffix words as shell operands;
                # a direct substitution is the script, with suffix args.
                if stdin_shell(prefix + suffix if redirected_input else prefix):
                    return True
                # A literal cat reads the substituted file operand, or its
                # effective stdin, and forwards that body to its own stdout.
                complete = invocation_without_redirections(prefix) + suffix
                argv = invocation_without_redirections(complete)
                if argv and PurePosixPath(argv[0]).name == "cat":
                    forwarded_stdout = (
                        not any(_stdin_redirect_kind(word) for word in suffix)
                        and stdin_filter(complete)
                    ) if redirected_input else all(
                        not word.startswith("-") or word == "-" for word in argv[1:]
                    )
                if forwarded_stdout:
                    consumer_words = tokens[outer_start:opening - 1] + suffix
                    captures = _stdout_redirect_targets(consumer_words)
                    targets.update(str(PurePosixPath(target)) for target in captures
                                   if target and not any(char in target for char in "$`*?[~"))
                    if captures:
                        body_stdout_open = False
                    elif pipeline_shell(suffix_end):
                        return True
                    else:
                        body_stdout_open = pipeline_stdout_open(suffix_end)
        if process_substitution and not forwarded_stdout:
            # Its stdout belongs to the substituted file, not outer groups.
            body_stdout_open = False

    # A literal consumer write followed by execution of that same literal path.
    # Do not infer future runs, dynamic paths, or a different script's stdin.
    if not targets:
        return False
    cursor = end + 1
    while cursor < len(tokens):
        if boundary(tokens[cursor]):
            cursor += 1
            continue
        _, next_end, later = command_at(cursor)
        cursor = next_end + 1
        if not later:
            continue
        program = later[0] if later[0] == "." else PurePosixPath(later[0]).name
        if "/" in later[0] and str(PurePosixPath(later[0])) in targets:
            return True
        if program in {"source", "."} and later[1:2] and str(PurePosixPath(later[1])) in targets:
            return True
        if program in SHELL_HEREDOC_EXECUTORS:
            options: list[str] = []
            for operand in later[1:]:
                if operand.startswith("-"):
                    options.append(operand)
                    continue
                if str(PurePosixPath(operand)) in targets and stdin_shell([later[0], *options]):
                    return True
                break
    return False


_QUOTE_SCAN_RE = re.compile(r"[\\#\n'\"]")


def _hide_quoted_heredoc_operators(command: str) -> str:
    """Return ``command`` with ``__`` for each ``<<`` in quotes on a later line.

    The callers look for here-documents one line at a time and do not see a
    quote that an earlier line opened. Without this step, they take a ``<<`` in
    a quoted script for an operator of the outer command. Substitutions in
    double quotes stay as they are, and so does all text from an unclosed quote
    on.
    """
    hidden: list[tuple[int, int]] = []
    # The current command line without continuations and quoted substitutions.
    line: list[str] = []
    copied = 0
    line_broken = False
    index = 0
    length = len(command)

    def hide(start: int, end: int) -> None:
        nonlocal line_broken
        if not line_broken:
            start = command.find("\n", start, end)
            if start < 0:
                return
            line_broken = True
        hidden.append((start, end))

    def leave_out(start: int, end: int) -> None:
        nonlocal copied
        line.append(command[copied:start])
        copied = end

    def double_quoted_end(cursor: int) -> int:
        """Hide the text of the string that starts at ``cursor``."""
        nonlocal line_broken
        start = cursor
        cursor += 1
        while cursor < length:
            char = command[cursor]
            if char == '"':
                hide(start, cursor)
                return cursor
            if char == "`":
                end = _backtick_end(command, cursor)
            elif command.startswith("${", cursor):
                end = _parameter_expansion_end(command, cursor, 0, True)
            elif command.startswith("$(", cursor):
                end = _command_substitution_end(command, cursor + 2)
            else:
                cursor += 2 if char == "\\" else 1
                continue
            if end < 0:
                return -1
            hide(start, cursor)
            leave_out(cursor, end + 1)
            line_broken = line_broken or "\n" in command[cursor:end]
            cursor = start = end + 1
        return -1

    while match := _QUOTE_SCAN_RE.search(command, index):
        # The `$` of an escaped `\$` is before ``index``, so it does not count.
        ansi = command[index : match.start()].endswith("$")
        index = match.start()
        char = match.group()
        if char == "\\":
            if command.startswith("\n", index + 1):
                leave_out(index, index + 2)
            index += 2
        elif char == "#":
            end = -1
            if _comment_starts_at(command, index):
                end = command.find("\n", index)
            index = end if end >= 0 else index + 1
        elif char == "\n":
            leave_out(index, index + 1)
            index += 1
            for delimiter, strip_tabs, *_rest in _heredoc_delimiters_on_line(
                "".join(line).rstrip("\r")
            ):
                while index < length:
                    end = command.find("\n", index)
                    end = length if end < 0 else end
                    text = command[index:end].rstrip("\r")
                    index = end + 1
                    if (text.lstrip("\t") if strip_tabs else text) == delimiter:
                        break
            line = []
            copied = index
            line_broken = False
        else:
            if char == '"':
                try:
                    end = double_quoted_end(index)
                except _SubstitutionTooDeep:
                    end = -1
            else:
                end = index + 1
                while end < length and command[end] != "'":
                    end += 2 if ansi and command[end] == "\\" else 1
                end = end if end < length else -1
                hide(index, end)
            if end < 0:
                break
            index = end + 1
    out: list[str] = []
    copied = 0
    for start, end in hidden:
        out += (command[copied:start], command[start:end].replace("<<", "__"))
        copied = end
    return "".join((*out, command[copied:]))


def by_line_reading_differs(command: str, *, inert_only: bool = False) -> bool:
    """Whether ``by_line`` changes how a guard reads ``command``.

    The guard then reads the command both ways, and the stricter verdict counts.
    So no command is allowed that was refused because of a ``<<`` in quotes.
    """
    if "<<" not in command:
        return False
    # The body of a here-document that a shell runs has quotes of its own.
    return _hide_quoted_heredoc_operators(command) != command or (
        strip_heredoc_bodies(command, inert_only=inert_only)
        != strip_heredoc_bodies(command, inert_only=inert_only, by_line=True)
    )


def _heredoc_feeds_ssh_shell(line: str, op_start: int) -> bool:
    """Check remote stdin separately. Remote scripts cannot earn local validation credit."""
    if re.match(r"[1-9]\d*<<", line[op_start:]):
        return False
    words = _simple_command_spanning(line, op_start)
    if [kind for word in words if (kind := _stdin_redirect_kind(word))] != ["heredoc"]:
        return False
    invocation = invocation_tokens(invocation_without_redirections(words))
    if not invocation:
        return False
    for candidate in launcher_candidates(invocation, {"ssh"}):
        if PurePosixPath(candidate[0]).name != "ssh":
            continue
        host = ""
        for remote in ssh_remote_commands(candidate[1:]):
            if remote:
                if _heredoc_body_is_executed_by_shell(remote, len(remote), 0):
                    return True
            # Without a remote command, the login shell runs standard input. After
            # an expansion, a data reader such as `cat` is a command, not the host.
            elif not (re.search(r"\s", host) or host in HEREDOC_DATA_CONSUMERS):
                return True
            host = remote
    return False


def strip_heredoc_bodies(
    command: str,
    *,
    inert_only: bool = False,
    reduce_data_bodies: bool = True,
    by_line: bool = False,
    ssh_scripts: list[list[str]] | None = None,
) -> str:
    """Drop here-doc body (and closing-delimiter) lines from ``command``.

    A here-doc body is data fed to a command, not executed by the shell, so its
    lines must not be parsed as commands. Full stripping is used by the
    validation matcher: erring toward dropping a line is safe there (it can only
    fail to credit a validation, never wrongly credit or unblock one).

    ``inert_only=True`` drops only the bodies that bash treats as pure data with
    no expansion at all: a QUOTED delimiter (``<<'EOF'``) on a command that is
    not a shell executor. Prose in such a body cannot smuggle a command, so
    classifying its lines as commands is a category error, not conservatism —
    it made guards block commit-message and document heredocs whose text merely
    mentioned command-like words. Unquoted-delimiter bodies still expand
    ``$(...)`` and backticks, so they stay visible to the guards, preserving
    the intentional bias toward blocking genuinely ambiguous input; shell
    executor bodies (``bash <<EOF``) remain visible as script text in both
    modes. An unquoted body fed to a ``HEREDOC_DATA_CONSUMERS`` command keeps
    only its command substitutions, so prose or Python in it is not misread as
    shell. ``simple_commands`` applies the inert strip unconditionally.

    ``by_line=True`` also takes a ``<<`` in a quote that an earlier line opened
    for an operator. No shell does. See ``by_line_reading_differs``.
    """
    if "<<" not in command:
        return command
    lines = command.split("\n")
    scan_lines = lines if by_line else _hide_quoted_heredoc_operators(command).split("\n")
    pending: list[tuple[str, bool, bool, bool, bool, list[str]]] = []
    reduced: list[bool] = []
    kept: list[str] = []
    logical_scan_parts: list[str] = []
    logical_raw_lines: list[str] = []
    skeleton: list[str] = []
    indirect: list[tuple[str, int, list[str]]] = []
    pending_markers: list[str | None] = []
    marker_namespace = _HEREDOC_BODY_MARKER
    marker_counter = itertools.count()
    while marker_namespace in command:
        marker_namespace += "_"

    def close_body(
        preserve_body: bool,
        delimiter_quoted: bool,
        data_consumer: bool,
        body: list[str],
    ) -> None:
        if preserve_body:
            if body:
                kept.append(
                    strip_heredoc_bodies(
                        "\n".join(body), inert_only=inert_only, by_line=by_line
                    )
                )
            return
        if inert_only and not delimiter_quoted:
            if data_consumer and reduce_data_bodies:
                kept.extend(_expanded_heredoc_body_residue(body))
                reduced.append(True)
                return
            # Expandable body: keep it visible to the guards verbatim.
            kept.extend(body)

    for raw, scan_line in zip(lines, scan_lines):
        line = raw.rstrip("\r")
        if pending:
            (
                delimiter,
                strip_tabs,
                preserve_body,
                delimiter_quoted,
                data_consumer,
                body,
            ) = pending[0]
            candidate = line.lstrip("\t") if strip_tabs else line
            if candidate == delimiter:
                close_body(preserve_body, delimiter_quoted, data_consumer, body)
                pending.pop(0)  # closing delimiter line: drop it
                marker = pending_markers.pop(0)
                if marker is not None:
                    indirect.append((marker, len(kept), body))
            else:
                body.append(raw)
            continue

        logical_raw_lines.append(raw)
        line = scan_line.rstrip("\r")
        if _line_has_unquoted_continuation(line):
            logical_scan_parts.append(line[:-1])
            continue

        logical_scan_parts.append(line)
        logical_line = "".join(logical_scan_parts)
        marked_line = logical_line
        markers: list[tuple[int, str]] = []
        for (
            delimiter,
            strip_tabs,
            preserve_body,
            delimiter_quoted,
            op_start,
        ) in _heredoc_delimiters_on_line(logical_line):
            marker = None
            if (inert_only and delimiter_quoted and not preserve_body
                    and not re.match(r"[1-9]\d*<<", logical_line[op_start:])):
                marker = f"{marker_namespace}{next(marker_counter)}__"
                markers.append((op_start, marker))
            pending_markers.append(marker)
            body = []
            if ssh_scripts is not None and _heredoc_feeds_ssh_shell(logical_line, op_start):
                ssh_scripts.append(body)
            pending.append(
                (
                    delimiter,
                    strip_tabs,
                    preserve_body,
                    delimiter_quoted,
                    _heredoc_feeds_data_consumer(logical_line, op_start),
                    body,
                )
            )
        for op_start, marker in reversed(markers):
            marked_line = marked_line[:op_start] + " " + marker + " " + marked_line[op_start:]
        skeleton.append(marked_line)
        kept.extend(logical_raw_lines)
        logical_scan_parts = []
        logical_raw_lines = []
    kept.extend(logical_raw_lines)
    for (
        _delimiter,
        _strip_tabs,
        preserve_body,
        delimiter_quoted,
        data_consumer,
        body,
    ) in pending:
        close_body(preserve_body, delimiter_quoted, data_consumer, body)
    if indirect:
        while True:
            tokens = shell_tokens(normalize_command_separators("\n".join(skeleton)))
            if not any(tokens.count(marker) > 1 for marker, _, _ in indirect):
                break
            # Quote concatenation can forge a decoded token without spelling
            # it literally in the input. Rebind only the synthetic namespace,
            # which is absent from the original text, until token identities
            # are unique as well.
            replacement = marker_namespace + "_"
            while replacement in command:
                replacement += "_"
            skeleton = [line.replace(marker_namespace, replacement) for line in skeleton]
            indirect = [
                (marker.replace(marker_namespace, replacement), position, body)
                for marker, position, body in indirect
            ]
            marker_namespace = replacement
        marker_names = frozenset(marker for marker, _, _ in indirect)
        for marker, position, body in reversed(indirect):
            if marker in tokens and _indirect_heredoc_executes(tokens, marker, marker_names):
                kept[position:position] = [
                    strip_heredoc_bodies("\n".join(body), inert_only=True, by_line=by_line)
                ]
    result = "\n".join(kept)
    if reduced and (_command_runs_a_shell(result) or _command_writes_a_file(result)):
        return strip_heredoc_bodies(
            command, inert_only=inert_only, reduce_data_bodies=False, by_line=by_line
        )
    return result


def simple_commands(
    command: str,
    *,
    strip_heredocs: bool = False,
    by_line: bool | None = None,
    strip_comments: bool | None = None,
) -> list[list[str]]:
    # Inert here-doc bodies (quoted delimiter, not shell-executed) are pure
    # data by shell semantics and must never be classified as commands;
    # `strip_heredocs=True` additionally drops expandable bodies for callers
    # that only credit, never block (see strip_heredoc_bodies).
    # The default joins both here-document and comment readings, except for
    # those callers; ``by_line`` and ``strip_comments`` each select one reading.
    if strip_comments is True:
        command = strip_shell_comments(command)
    commands = _split_simple_commands(
        _strip_heredocs_for_parse(command, strip_heredocs, bool(by_line))
    )
    if by_line is None and not strip_heredocs and by_line_reading_differs(
        command, inert_only=True
    ):
        commands += _split_simple_commands(
            _strip_heredocs_for_parse(command, False, True)
        )
    if strip_comments is None and not strip_heredocs and "#" in command:
        stripped = strip_shell_comments(command)
        if stripped != command:
            commands += simple_commands(stripped, by_line=by_line, strip_comments=False)
    return commands


def _strip_heredocs_for_parse(
    command: str, strip_heredocs: bool, by_line: bool = False
) -> str:
    return strip_heredoc_bodies(
        command, inert_only=not strip_heredocs, by_line=by_line
    )


def _split_simple_commands(command: str) -> list[list[str]]:
    return _checked_simple_commands(command) or []


class SimpleCommand(list[str]):
    """Words of one simple command, linked to the pipeline stage it feeds."""

    piped_to: SimpleCommand | None = None
    # The words are a `case` pattern (`name)`), not a command.
    case_label = False
    # A redirection that shells read differently, or that they can expand.
    syntax_finding = ""


def _checked_simple_commands(command: str) -> list[list[str]] | None:
    """Split into simple commands, or ``None`` when tokenizing fails."""
    tokens = _checked_shell_tokens(normalize_command_separators(command))
    if tokens is None:
        return None
    commands: list[list[str]] = []
    current = SimpleCommand()
    upstream: SimpleCommand | None = None
    duplicating: SimpleCommand | None = None
    depth = 0
    for token in [*tokens, ";"]:
        if not is_shell_separator(token):
            current.append(token)
            continue
        depth += token.count("(") - token.count(")")
        if depth < 0:
            current.case_label = True
            depth = 0
        if not current:
            continue
        commands.append(current)
        # The tokenizer splits `2>&1`; its tail still belongs to the same stage.
        stage = duplicating if duplicating is not None else current
        if upstream is not None:
            upstream.piped_to = stage
        duplicating = stage if token == "&" and re.fullmatch(r"\d*[<>]", current[-1]) else None
        upstream = stage if re.fullmatch(r"\|&?;*", token) else None
        current = SimpleCommand()
    return commands


# A command substitution is replaced by one dynamic placeholder word so the
# containing command keeps its shape; its body is parsed as its own source.
# `$[` never starts a parameter name, so no expanded-path or zsh presence-test
# grammar can mistake the placeholder for a stable word.
COMMAND_SUBSTITUTION_PLACEHOLDER = "$[__agent_runtime_command_substitution_{}__]"
_COMMAND_SUBSTITUTION_PLACEHOLDER_RE = re.compile(
    r"\$\[__agent_runtime_command_substitution_(\d+)__\]"
)
COMMAND_SUBSTITUTION_NESTING_LIMIT = 32
_command_substitution_ids = itertools.count()


def reset_handler_state() -> None:
    """Keep process-local parser state scoped to one handler invocation."""
    global _command_substitution_ids
    _command_substitution_ids = itertools.count()
    global _substitution_reading_spent
    _substitution_reading_spent = 0.0
    _transcript_workdir_result.cache_clear()
    _pending_outer_call_workdir_result.cache_clear()


class _SubstitutionTooDeep(Exception):
    """Command substitutions nest deeper than the bounded parser follows."""


def _backtick_end(text: str, index: int) -> int:
    """Return the closing backtick for the one at ``index``, or -1."""
    cursor = index + 1
    while cursor < len(text):
        if text[cursor] == "\\":
            cursor += 2
            continue
        if text[cursor] == "`":
            return cursor
        cursor += 1
    return -1


def _backtick_body(raw: str, double_quoted: bool) -> str:
    """Remove the backslashes the shell strips from a backtick body."""
    specials = "$`\\" + ('"' if double_quoted else "")
    out: list[str] = []
    index = 0
    while index < len(raw):
        if raw[index] == "\\" and index + 1 < len(raw) and raw[index + 1] in specials:
            out.append(raw[index + 1])
            index += 2
            continue
        out.append(raw[index])
        index += 1
    return "".join(out)


def _double_quoted_end(text: str, index: int, nesting: int) -> int:
    """Return the closing quote for the ``"`` at ``index``, or -1."""
    cursor = index + 1
    while cursor < len(text):
        char = text[cursor]
        if char == "\\":
            cursor += 2
            continue
        if char == '"':
            return cursor
        if char == "`":
            end = _backtick_end(text, cursor)
        elif text.startswith("${", cursor):
            end = _parameter_expansion_end(text, cursor, nesting + 1, True)
        elif text.startswith("$(", cursor):
            end = _command_substitution_end(text, cursor + 2, nesting + 1)
        else:
            cursor += 1
            continue
        if end < 0:
            return -1
        cursor = end + 1
    return -1


def _parameter_expansion_end(
    text: str, index: int, nesting: int, double_quoted: bool
) -> int:
    """Return the ``}`` closing the ``${`` at ``index``, or -1.

    A ``)``, ``#``, or quote inside a parameter expansion belongs to the
    expansion, not to an enclosing substitution. Inside double quotes a single
    quote stays literal, which only narrows what is skipped.
    """
    if nesting > COMMAND_SUBSTITUTION_NESTING_LIMIT:
        raise _SubstitutionTooDeep
    depth = 0
    cursor = index + 2
    while cursor < len(text):
        char = text[cursor]
        if char == "\\":
            cursor += 2
            continue
        if char == "}":
            if depth == 0:
                return cursor
            depth -= 1
            cursor += 1
            continue
        if char == "{":
            depth += 1
            cursor += 1
            continue
        if char == "'" and not double_quoted:
            end = text.find("'", cursor + 1)
        elif char == '"':
            end = _double_quoted_end(text, cursor, nesting)
        elif char == "`":
            end = _backtick_end(text, cursor)
        elif text.startswith("${", cursor):
            end = _parameter_expansion_end(text, cursor, nesting + 1, double_quoted)
        elif text.startswith("$(", cursor):
            end = _command_substitution_end(text, cursor + 2, nesting + 1)
        else:
            cursor += 1
            continue
        if end < 0:
            return -1
        cursor = end + 1
    return -1


def _comment_starts_at(text: str, index: int, start: int = 0) -> bool:
    """Whether an unquoted ``#`` at ``index`` certainly starts a comment.

    Deliberately narrow: only at ``start`` or right after an unescaped space,
    tab, newline, ``;``, or ``&``. A ``#`` after ``(``, ``|``, or an escaped
    blank is a word character in regex, extglob, and pattern contexts, and
    callers never ask while a ``[[``, arithmetic, or other parenthesized group
    is open. Missing a real comment is safe: its text is tokenized as before.
    """
    if index == start:
        return True
    if text[index - 1] not in " \t\n;&":
        return False
    backslashes = 0
    cursor = index - 2
    while cursor >= start and text[cursor] == "\\":
        backslashes += 1
        cursor -= 1
    return backslashes % 2 == 0


# Words after which a command, and so a group, can start.
_COMMAND_PREFIX_WORDS = frozenset(
    {"!", "do", "elif", "else", "if", "then", "time", "until", "while", "{"}
)
_EMPTY_PARENTHESES_RE = re.compile(r"\([ \t]*\)")
_LINE_PARENTHESIS_RE = re.compile(r"[()\n]")
_TEXT_PARENTHESIS_RE = re.compile(
    r"""\\.|'[^']*'|"(?:\\.|[^"\\])*"|(?<![^\s;&|()])\#[^\n]*|[()]""", re.DOTALL
)
_SHELL_WORD_RE = re.compile(
    rf"(?<![\w.-])(?:{'|'.join(sorted(SHELL_HEREDOC_EXECUTORS))})(?![\w.-])"
)
_GUARD_SCRIPT_DEPTH = 2
_SHELL_SCRIPT_START = re.compile(r"""[ \t]+(?:(?:--|-e)[ \t]+)?(?=["'])""")
_EVAL_SCRIPT_START = re.compile(r"""[ \t]+(?:[\w./-]+[ \t]+)?(?=["'])""")


class _CommentStripper:
    """Copy shell text without its comments. See ``strip_shell_comments``.

    Each method starts at ``index``, moves it past the construct it reads and
    returns the text to keep. A construct that never closes ends with the text.
    """

    def __init__(
        self, text: str, nesting: int, expanding: bool = False, *, alternate: bool = False,
        script_depth: int | None = None, strict: bool = False,
    ) -> None:
        if nesting > COMMAND_SUBSTITUTION_NESTING_LIMIT:
            raise _SubstitutionTooDeep
        self.text = text
        self.nesting = nesting
        # An outer shell expands this text before a shell reads it as commands.
        self.expanding = expanding
        self.alternate = alternate
        self.script_depth = script_depth
        self.strict = strict
        self.index = 0

    def take(self, end: int) -> str:
        """Return the text up to ``end``, or all of it if ``end`` is negative."""
        start = self.index
        self.index = len(self.text) if end < 0 else min(end, len(self.text))
        return self.text[start : self.index]

    def nested(self, text: str, expanding: bool = False) -> _CommentStripper:
        return _CommentStripper(
            text, self.nesting + 1, expanding, alternate=self.alternate,
            script_depth=self.script_depth, strict=self.strict,
        )

    def quoted(self, in_double_quotes: bool = False) -> str:
        """Read an escape, a quoted string, or an expansion, if one starts here."""
        text, index = self.text, self.index
        char = text[index]
        if char == "\\":
            return self.take(index + 2)
        if char == '"':
            return self.double_quoted()
        if char == "'" and not in_double_quotes:
            return self.take(text.find("'", index + 1) + 1 or -1)
        if char == "$" and text.startswith("'", index + 1) and not in_double_quotes:
            end = index + 2
            while end < len(text) and text[end] != "'":
                end += 2 if text[end] == "\\" else 1
            return self.take(end + 1)
        return self.expansion(in_double_quotes)

    def expansion(self, in_double_quotes: bool = False) -> str:
        """Read the substitution or parameter expansion that starts here, if any."""
        text, index = self.text, self.index
        if text.startswith("$((", index) and self.arithmetic(index + 1):
            return self.take(index + 1) + self.balanced(in_double_quotes)
        if text.startswith("$(", index):
            self.nesting += 1
            if self.nesting > COMMAND_SUBSTITUTION_NESTING_LIMIT:
                raise _SubstitutionTooDeep
            body = self.take(index + 2) + self.commands(substitution=True)
            self.nesting -= 1
            return body
        if text.startswith("${", index):
            out = [self.take(index + 2)]
            while self.index < len(text):
                if text[self.index] == "}":
                    out.append(self.take(self.index + 1))
                    break
                out.append(self.quoted(in_double_quotes))
            return "".join(out)
        end = _backtick_end(text, index) if text[index] == "`" else -1
        if end < 0:
            return self.take(index + 1)
        body = _backtick_body(text[index + 1 : end], in_double_quotes)
        kept = self.nested(body).commands()
        raw = self.take(end + 1)
        if kept == body:
            return raw
        # Put back the backslashes that ``_backtick_body`` removes.
        kept = re.sub(r"\\(?=[$`\\]|$)|`", r"\\\g<0>", kept)
        return "`" + (kept.replace('"', '\\"') if in_double_quotes else kept) + "`"

    def double_quoted(self) -> str:
        out = [self.take(self.index + 1)]
        while self.index < len(self.text):
            if self.text[self.index] == '"':
                out.append(self.take(self.index + 1))
                break
            out.append(self.quoted(in_double_quotes=True))
        return "".join(out)

    @functools.cached_property
    def pairs(self) -> dict[int, int]:
        """The ``)`` for each ``(``: the one on its line, or else a later one.

        On one line no comment can hide it. The search over lines leaves out
        quoted text and what looks like a comment.
        """
        found: dict[int, int] = {}
        opened: list[int] = []
        for pattern in (_LINE_PARENTHESIS_RE, _TEXT_PARENTHESIS_RE):
            opened.clear()
            for match in pattern.finditer(self.text):
                token = match.group()
                if token == "(":
                    opened.append(match.start())
                elif token == ")" and opened:
                    found.setdefault(opened.pop(), match.start())
                elif token == "\n":
                    opened.clear()
        return found

    def closes_on_line(self, index: int) -> bool:
        end = self.pairs.get(index, -1)
        return end >= 0 and self.text.find("\n", index, end) < 0

    def arithmetic(self, index: int) -> bool:
        """Whether the ``((`` at ``index`` is not two groups, as in ``((a); b)``."""
        end = self.pairs.get(index + 1, -1)
        return end >= 0 and self.text.startswith(")", end + 1)

    def balanced(self, in_double_quotes: bool = False) -> str:
        """Read a pattern or arithmetic in parentheses, which has no comments."""
        out: list[str] = []
        depth = 0
        while self.index < len(self.text):
            char = self.text[self.index]
            depth += (char == "(") - (char == ")")
            out.append(self.quoted(in_double_quotes))
            if not depth:
                break
        return "".join(out)

    def comment(self) -> str:
        """Skip a comment. Expansion by an outer shell also happens inside it."""
        kept: list[str] = []
        while self.index < len(self.text) and self.text[self.index] != "\n":
            char = self.text[self.index]
            if self.expanding and char == "\\":
                self.take(self.index + 2)
            elif self.expanding and (char == "`" or self.text.startswith("$(", self.index)):
                kept.append(self.expansion())
            else:
                self.index += 1
        return " ".join(kept)

    def heredoc_body(
        self, delimiter: str, strip_tabs: bool, executed: bool, quoted: bool
    ) -> str:
        start = end = self.index
        closing = ""
        while end < len(self.text):
            line = self.text[end : self.text.find("\n", end) + 1 or len(self.text)]
            if (line.lstrip("\t") if strip_tabs else line).rstrip("\r\n") == delimiter:
                closing = line
                break
            end += len(line)
        self.index = end + len(closing)
        body = self.text[start:end]
        if executed:
            body = self.nested(body, expanding=not quoted).commands()
        elif not quoted:
            data = self.nested(body)
            kept: list[str] = []
            while data.index < len(body):
                kept.append(
                    data.take(data.index + 2)
                    if body[data.index] == "\\"
                    else data.expansion()
                )
            body = "".join(kept)
        return body + closing

    def script_argument(self, previous: str, option: str) -> str | None:
        """Read a quoted script, retaining the launcher for the guard to check."""
        if self.script_depth is None or self.script_depth >= _GUARD_SCRIPT_DEPTH:
            return None
        if option == "eval":
            start = _EVAL_SCRIPT_START
        elif _is_shell_c_option(option) and previous.rsplit("/", 1)[-1] in SHELL_HEREDOC_EXECUTORS:
            start = _SHELL_SCRIPT_START
        else:
            return None
        match = start.match(self.text, self.index)
        if not match:
            return None
        # Locate the end without interpreting nested scripts here and again
        # below. The quoted segment must be the entire shell word.
        begin = match.end()
        end = (
            _double_quoted_end(self.text, begin, self.nesting)
            if self.text[begin] == '"'
            else self.text.find("'", begin + 1)
        )
        if end < 0 or self.text[end + 1:end + 2] not in " \t\n;&|()<>":
            return None
        prefix = self.take(begin)
        quoted = self.take(end + 1)
        script = quoted[1:-1]
        if quoted[0] == '"':
            script = _backtick_body(script, double_quoted=True)
        # eval joins its arguments. A shell consumes -- or -e before the script.
        if option == "eval":
            script = prefix.lstrip() + script
        source = _CommentStripper(
            script, self.nesting + 1, alternate=True, script_depth=self.script_depth + 1,
            strict=self.strict,
        ).commands()
        if self.strict:
            # Strict guards already follow substitutions and use their scopes
            # to distinguish captured output from output sent to the terminal.
            return " " + shlex.quote(source)
        rewritten, bodies = extract_command_substitutions(source)
        if not bodies and source == script:
            return prefix + quoted
        # Keep commands beside a substitution. Some guards only split simple
        # commands, so expose the bodies as commands in the same script too.
        return " " + shlex.quote("\n".join((rewritten, *bodies.values())))

    def commands(self, substitution: bool = False) -> str:
        """Read command text, up to its ``)`` in a ``substitution``."""
        text = self.text
        out: list[str] = []
        # The line that can hold here-document operators. An expansion in it is
        # one `_`.
        line: list[str] = []
        # The word before ``index``. It is empty where a word, and so a comment,
        # can start.
        word = previous = ""
        command_position = True
        in_test = False
        # For each open group: whether a word ends at its `)`, and the number of
        # open `case` commands, whose patterns have a `)` of their own.
        groups: list[list[int]] = [[0, 0]]

        def keep(piece: str, in_word: str = "", in_line: str = "") -> None:
            nonlocal word
            out.append(piece)
            word += in_word
            line.append(in_line or piece)

        def end_word() -> None:
            nonlocal word, previous, command_position, in_test
            if not word:
                return
            if word == "case" and command_position:
                groups[-1][1] += 1
            elif word == "esac" and groups[-1][1] and (
                command_position or previous == "in"
            ):
                groups[-1][1] -= 1
            in_test = word != "]]" and (in_test or word == "[[" and command_position)
            command_position = command_position and word in _COMMAND_PREFIX_WORDS
            word, previous = "", word

        while self.index < len(text):
            index = self.index
            char = text[index]
            if text.startswith("\\\n", index):
                out.append(self.take(index + 2))
            elif char == "#" and not word:
                out.append(self.comment())
            elif char == "\n":
                end_word()
                out.append(self.take(index + 1))
                logical_line = "".join(line).rstrip("\r")
                line.clear()
                for delimiter, strip_tabs, executed, quoted, _start in (
                    _heredoc_delimiters_on_line(logical_line)
                    if "<<" in logical_line
                    else ()
                ):
                    # Another command on the line can pass the text to a shell.
                    executed = executed or quoted and bool(
                        _SHELL_WORD_RE.search(logical_line)
                    )
                    out.append(
                        self.heredoc_body(delimiter, strip_tabs, executed, quoted)
                    )
                command_position = True
                if previous != ";;":
                    previous = ""
            elif char == "(":
                prefix = command_position and word in _COMMAND_PREFIX_WORDS
                if self.alternate and prefix and word == "!":
                    # With extglob off, Bash reads !(...) as a negated subshell.
                    keep(" ")
                ends_word = 1
                if word and not prefix:
                    # `a=(b)` and `f()` hold words and nothing. `@(a)` and
                    # `x(a)` are patterns.
                    group = word.endswith("=") or _EMPTY_PARENTHESES_RE.match(text, index)
                else:
                    end_word()
                    if self.alternate and groups[-1][1] and previous in {"in", ";;"}:
                        # A zsh pattern can end before another alternative or
                        # the label terminator. Keep hashes inside the pattern.
                        end = self.pairs.get(index, -1)
                        follows = (")", "|") if self.script_depth is not None else (")",)
                        if end >= 0 and text.startswith(follows, end + 1):
                            keep(self.balanced(), "_")
                            continue
                    ends_word = text[index - 1 : index] not in ("<", ">")
                    # `ls (a|b)` is a zsh pattern. `case x in (a)` is not.
                    group = not (
                        in_test and previous in {"=", "==", "!=", "=~"}
                        or not (command_position or in_test or previous == "in")
                        and ends_word
                        and self.closes_on_line(index)
                    )
                    if text.startswith("((", index) and self.arithmetic(index):
                        keep(self.balanced())
                        continue
                if group:
                    keep(self.take(index + 1))
                    groups.append([ends_word, 0])
                    word, previous, command_position = "", "", True
                else:
                    keep(self.balanced(), "_")
            elif char == ")":
                end_word()
                keep(self.take(index + 1))
                command_position = True
                if groups[-1][1]:
                    continue  # the end of a `case` pattern
                if len(groups) > 1:
                    word = "" if groups.pop()[0] else "_"
                elif substitution:
                    break
            elif char in " \t;&|<>":
                if self.script_depth is not None and word and char in " \t":
                    argument = self.script_argument(previous, word)
                    if argument is not None:
                        end_word()
                        keep(argument, "_", " _")
                        continue
                end_word()
                keep(self.take(index + 1))
                if char in ";&|":
                    command_position, previous = True, ""
                    if self.script_depth is not None and char == ";" and text[index - 1:index] == ";":
                        previous = ";;"
            else:
                piece = self.quoted()
                if (
                    self.alternate and self.script_depth is None and not word
                    and (previous == "eval" or _is_shell_c_option(previous))
                    and char == '"' and piece.endswith('"')
                    and (r"\$(" in piece or "\\`" in piece)
                ):
                    # shlex keeps the outer escapes on dollars and backticks.
                    # Read the substitutions the inner shell receives, retaining
                    # the launcher so only shell script arguments run as code.
                    script = _backtick_body(piece[1:-1], double_quoted=True)
                    _, bodies = extract_command_substitutions(script)
                    if bodies:
                        piece = shlex.quote("\n".join(bodies.values()))
                nested = "$(" in piece or "`" in piece
                keep(piece, piece if len(piece) == 1 else "_", "_" if nested else "")
        return "".join(out)


def strict_guard_readings(command: str) -> Iterator[str]:
    """Judge the original first. Never mix scopes or counts across readings."""
    yield command
    stripped = strip_shell_comments(command)
    if stripped != command:
        yield stripped
    yield from _guard_command_readings(command, strict=True)


def strip_shell_comments(command: str) -> str:
    """Return ``command`` without what a shell reads as a comment.

    A ``#`` starts a comment wherever a word can start, as in bash and zsh:
    also after a parenthesis, a pipe, or a continued line, in ``[[ ... ]]``, in
    a substitution, and in a here-document that a shell runs. It does not in
    quotes, in a word, in a pattern in parentheses, in arithmetic, or in the
    text of any other here-document.

    Only for a reading that a guard adds to the original one. Where shells or
    their options disagree, this can drop text that runs, so a guard with a
    single reading must not use it.
    """
    if "#" not in command:
        return command
    try:
        return _CommentStripper(command, 0).commands()
    except (_SubstitutionTooDeep, RecursionError):
        return command


def _double_bracket_delta(text: str, index: int, start: int = 0) -> int:
    """Return +1 at a ``[[`` word, -1 at a ``]]`` word, otherwise 0."""
    end = index + 2
    after = end >= len(text) or text[end] in " \t\n;&|)"
    if text.startswith("[[", index) and after and (
        index == start or text[index - 1] in " \t\n;&|(!"
    ):
        return 1
    if text.startswith("]]", index) and after and index > start and (
        text[index - 1] in " \t"
    ):
        return -1
    return 0


def _command_substitution_end(text: str, index: int, nesting: int = 0) -> int:
    """Return the ``)`` closing a ``$(`` whose body starts at ``index``, or -1.

    The body is a new quoting context: quotes, nested substitutions, comments,
    and here-document bodies are skipped so a parenthesis or apostrophe inside
    them cannot end the body early, a ``)`` inside a ``${...}`` parameter
    expansion belongs to that expansion, and a ``case`` pattern's unbalanced
    ``)`` does not close the body while the ``case`` is open.
    """
    if nesting > COMMAND_SUBSTITUTION_NESTING_LIMIT:
        raise _SubstitutionTooDeep
    depth = 0
    open_cases = 0
    open_tests = 0
    line_start = index
    cursor = index
    length = len(text)

    def keyword_at(word: str) -> bool:
        end = cursor + len(word)
        return (
            text.startswith(word, cursor)
            and (cursor == index or text[cursor - 1] in " \t\n;&|()")
            and (end == length or text[end] in " \t\n;&|()")
        )

    def command_position() -> bool:
        before = text[index:cursor].rstrip(" \t")
        if not before or before[-1] in ";&|(\n":
            return True
        previous = before.split()[-1]
        return previous in {"!", "{", "do", "else", "then"}

    while cursor < length:
        char = text[cursor]
        if char == "c" and keyword_at("case") and command_position():
            open_cases += 1
            cursor += 4
            continue
        if char == "e" and open_cases and keyword_at("esac"):
            open_cases -= 1
            cursor += 4
            continue
        if char == "\\":
            cursor += 2
            continue
        if char == "'":
            end = text.find("'", cursor + 1)
        elif char == '"':
            end = _double_quoted_end(text, cursor, nesting)
        elif char == "`":
            end = _backtick_end(text, cursor)
        elif text.startswith("${", cursor):
            end = _parameter_expansion_end(text, cursor, nesting + 1, False)
        elif text.startswith("$(", cursor):
            end = _command_substitution_end(text, cursor + 2, nesting + 1)
        elif char in "[]" and _double_bracket_delta(text, cursor, index):
            open_tests = max(open_tests + _double_bracket_delta(text, cursor, index), 0)
            cursor += 2
            continue
        elif (
            char == "#"
            and not depth
            and not open_tests
            and _comment_starts_at(text, cursor, index)
        ):
            end = text.find("\n", cursor)
            if end < 0:
                return -1
            cursor = end
            continue
        elif char == "(":
            depth += 1
            cursor += 1
            continue
        elif char == ")":
            if depth == 0 and not open_cases:
                return cursor
            depth = max(depth - 1, 0)
            cursor += 1
            continue
        elif char == "\n":
            heredocs = _heredoc_delimiters_on_line(text[line_start:cursor])
            cursor += 1
            for delimiter, strip_tabs, *_rest in heredocs:
                while True:
                    if cursor >= length:
                        return -1
                    line_end = text.find("\n", cursor)
                    if line_end < 0:
                        line_end = length
                    line = text[cursor:line_end].rstrip("\r")
                    cursor = line_end + 1
                    if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                        break
            line_start = cursor
            continue
        else:
            cursor += 1
            continue
        if end < 0:
            return -1
        cursor = end + 1
    return -1


def _escape_word_operators(text: str) -> str:
    """Backslash-escape blanks and shell operators so ``text`` stays one word."""
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            out.append(text[index : index + 2])
            index += 2
            continue
        out.append("\\" + char if char.isspace() or char in ";&|()<>'\"" else char)
        index += 1
    return "".join(out)


def _mentions_push(text: str) -> bool:
    """Whether ``git`` and then ``push`` occur as words, however quoted."""
    # A word can also follow the operator `>&-`.
    plain = re.sub(r"\\\n|[\\'\"]", "", text).replace("&-", "& ")
    git = re.search(r"(?<![\w.-])git(?![\w.-])", plain)
    return bool(
        git and re.compile(r"(?<![\w-])push(?![\w-])").search(plain, git.end())
    )


class _OpenGroup:
    """An unclosed quote, expansion, here-document, or pair of parentheses."""

    def __init__(self, kind: str, start: int, body: int) -> None:
        # `(`, `"`, `{` for `${`, or `<` for a here-document body.
        self.kind = kind
        self.start = start
        self.body = body
        self.command_start = body
        # The current line, without the groups in it, up to ``line_start``.
        self.line = ""
        self.line_start = body
        self.word_start = body
        self.after_case = ""
        self.depth = 0
        self.quoted = False
        self.delimiters: list[tuple[str, bool]] = []


_LITERAL_PUSH_LINE_RE = re.compile(r"\n[ \t]*git push [\w./: -]+\n[ \t]*\)")


def _unreadable_boundary(source: str) -> tuple[str, str, str]:
    """Return ``source`` without its comments, with them, and what hides a push.

    The second value is empty unless a comment in parentheses, or one after a
    continued line, was removed. Those comments used to be read as words, and a
    command that was refused for that reason stays refused. The exception is a
    subshell that holds only a comment line and one literal push. There the
    comment follows a ``:``, so that its ``#`` is not read as a command.

    The third value is empty if every group around or before a push has a
    certain end. Otherwise it is the text that makes an end uncertain: a
    ``case`` in parentheses, whose patterns hold unbalanced parentheses, a
    comment in parentheses that could hide a quote or parenthesis, a ``#`` that
    may not start a comment, a continued line inside an operator, a push in
    ``$((...))``, or a group that never closes. The scan does not try to find
    that end. It only asks whether ``git`` and then ``push`` occur from there
    on, or in a command around it.
    """
    if not _mentions_push(source):
        return source, "", ""
    kept: list[str] = []
    commented: list[str] = []
    typed = 0
    copied = 0
    continued = -1
    groups = [_OpenGroup("", 0, 0)]
    index = 0
    length = len(source)

    def result(cause: str) -> tuple[str, str, str]:
        with_comments = "".join((*commented, source[typed:])) if commented else ""
        return "".join((*kept, source[copied:])), with_comments, cause

    def verdict(cause: str) -> tuple[str, str, str]:
        # The command around the outermost open group, and all of the group.
        affected = source[groups[0].command_start :]
        hidden = _mentions_push(strip_heredoc_bodies(affected, inert_only=True))
        return result(cause if hidden else "")

    def leave_out(start: int, end: int) -> None:
        # The here-documents of a nested group have their bodies in the group.
        group = groups[-1]
        if group.kind != "<":
            group.line += source[group.line_start : start] + "_"
            group.line_start = end

    def unclosed(start: int) -> tuple[str, str, str]:
        del groups[1:]
        return verdict(source[start:])

    while index < length:
        group = groups[-1]
        char = source[index]
        if group.kind == "<" and group.line_start == index:
            line_end = source.find("\n", index)
            line_end = length if line_end < 0 else line_end
            line = source[index:line_end].rstrip("\r")
            delimiter, strip_tabs = group.delimiters[0]
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                group.delimiters.pop(0)
                index = group.line_start = min(line_end + 1, length)
                if not group.delimiters:
                    groups.pop()
                    outer = groups[-1]
                    outer.command_start = outer.line_start = outer.word_start = index
                continue
            if (
                len(groups) > 2
                and re.match(rf"\t*{re.escape(delimiter)}[\s;&|)]", line)
                and _mentions_push(source[index:])
            ):
                # bash can end the here-document and the parentheses here.
                return result(line)
        if char == "\\":
            following = re.compile(r"(?:\\\n)+").match(source, index)
            if following and group.kind != "<":
                before = source[group.word_start : index]
                after = source[following.end() : following.end() + 1]
                if after and (
                    source[index - 1 : index] in ("<", ">")
                    and after in "<>&(|"
                    or source[index - 1 : index] == "$"
                    and after in "({"
                    or group.kind in ("", "(")
                    and after in "<>&"
                    and re.fullmatch(r"\d+|\{.*\}", before, re.DOTALL)
                    or source[index - 1 : index] == "&"
                    and after == ">"
                ):
                    start = min(group.word_start, index - 1)
                    return verdict(source[start : following.end() + 1])
                if index == group.word_start and (
                    index == 0 or source[index - 1] in " \t\n;&"
                ):
                    # A comment can start on the next line.
                    group.word_start = continued = following.end()
                elif after == "#" and group.kind in ("", "("):
                    return verdict(source[max(index - 1, 0) : following.end() + 1])
            index = following.end() if following else index + 2
            continue
        if char == "`":
            end = _backtick_end(source, index)
            if end < 0:
                return unclosed(index)
            leave_out(index, end + 1)
            index = end + 1
            continue
        if source.startswith(("$(", "${"), index):
            inner = _OpenGroup(source[index + 1], index, index + 2)
            inner.quoted = group.kind == '"' or group.kind == "{" and group.quoted
            groups.append(inner)
            index += 2
            continue
        if group.kind == "<":
            index += 1
            if char == "\n":
                group.line_start = index
            continue
        if char == '"':
            if group.kind == '"':
                groups.pop()
                leave_out(group.start, index + 1)
            else:
                groups.append(_OpenGroup('"', index, index + 1))
            index += 1
            continue
        if group.kind == '"':
            index += 1
            continue
        if char == "'" and not (group.kind == "{" and group.quoted):
            ansi = source[index - 1 : index] == "$" and index > group.word_start
            end = index + 1
            while end < length and source[end] != "'":
                end += 2 if ansi and source[end] == "\\" else 1
            if end >= length:
                return unclosed(index)
            index = end + 1
            continue
        if group.kind == "{":
            if char == "}" and not group.depth:
                groups.pop()
                leave_out(group.start, index + 1)
            elif char in "{}":
                group.depth += 1 if char == "{" else -1
            index += 1
            continue
        # Unquoted text of a command, at the top level or in parentheses.
        nested = len(groups) > 1
        if char == "#" and index == group.word_start:
            end = source.find("\n", index)
            end = length if end < 0 else end
            comment = source[index:end]
            certain = index == 0 or source[index - 1] in " \t\n;&"
            if (nested or not certain) and re.search(r"[()'\"`$\\]", comment):
                return verdict(comment)
            if not certain and (source[index - 1] in "<>" or "<" in comment):
                return verdict(comment)
            if index == continued and "<<" in comment:
                # The line before it goes on, so this can look like an operator.
                return result(comment)
            before = source[group.body : index]
            if before.count("[") > before.count("]") and (
                "]" in comment or "[[" in before
            ):
                # The `#` can be a part of `$[...]` or `[[...]]`.
                return verdict(comment)
            if certain and (nested or index == continued):
                # No later step may read a word or an operator in it.
                commented.append(source[typed:index])
                typed = index
                if (
                    re.fullmatch(r"[ \t]*\n[ \t]*", source[group.body : index])
                    and source[max(group.start - 1, 0)] in " \t\n;&|("
                    and _LITERAL_PUSH_LINE_RE.match(source, end)
                    and not _mentions_push(comment)
                ):
                    commented.append(": ")
                kept.append(re.sub(r"(?<!\\)[ \t]+$", "", source[copied:index]))
                if re.compile(r"\s*\)").match(source, end):
                    # Without a blank, the last word of `a=(x # note\n)` would
                    # be read as `x;)`.
                    kept.append(" ")
                copied = end
            elif nested:
                kept.extend((source[copied:index], "\\"))
                copied = index
            index = group.word_start = end
            continue
        if char not in " \t\r\n;&|()<>":
            index += 1
            continue
        word = source[group.word_start : index].replace("\\\n", "")
        if nested and word:
            if group.after_case and (word == "in" or word.startswith("{")):
                return verdict("case")
            if word == "case":
                group.after_case = "word"
            elif group.after_case == "line":
                group.after_case = ""
        operator = _UNQUOTED_REDIRECT_RE.match(source, index)
        if operator:
            index = group.word_start = operator.end()
            continue
        if char == "(":
            groups.append(_OpenGroup("(", index, index + 1))
        elif char == ")" and nested:
            groups.pop()
            leave_out(group.start, index + 1)
            if source[group.start] == "(":
                # zsh can start a new word here, as in `f()case`.
                groups[-1].word_start = index + 1
            elif (
                source.startswith("$((", group.start)
                and source[index - 1] == ")"
                and _mentions_push(source[group.start : index])
            ):
                # A shell runs the text as commands if it is not valid arithmetic.
                return result("$((")
        elif char in ";&|\n":
            if char == "\n":
                group.after_case = group.after_case and "line"
                line = group.line + source[group.line_start : index]
                group.line = ""
                delimiters = [
                    (delimiter, strip_tabs)
                    for delimiter, strip_tabs, executed, *_rest in (
                        _heredoc_delimiters_on_line(line) if "<<" in line else ()
                    )
                    if not executed
                ]
                group.line_start = index + 1
                if delimiters:
                    body = _OpenGroup("<", index, index + 1)
                    body.delimiters = delimiters
                    groups.append(body)
            elif char == ";":
                # zsh also accepts `case a; in`.
                group.after_case = group.after_case and "line"
            else:
                group.after_case = ""
            group.command_start = group.word_start = index + 1
        else:
            group.word_start = index + 1
        index += 1
    opened = [group for group in groups[1:] if group.kind != "<"]
    if opened and groups[-1].kind == "<" and _mentions_push(source[groups[-1].body :]):
        return result("<<" + groups[-1].delimiters[0][0])
    if opened:
        return unclosed(opened[0].start)
    return result("")


def extract_command_substitutions(
    command: str, *, drop_comments: bool = False
) -> tuple[str, dict[str, str]]:
    """Replace each command substitution the shell would run with a placeholder.

    ``$(...)`` and backtick substitutions are found unquoted and inside double
    quotes; single-quoted and ANSI-C quoted text, shell comments, and escaped
    markers stay literal. Returns the rewritten command and a map from
    placeholder word to substitution body, in source order. An unterminated
    substitution is left in place for the ordinary tokenizer. Arithmetic
    ``$((...))`` is not a substitution, but substitutions inside it are still
    found; a ``$((`` whose inner group does not close as ``))`` is
    ``$( (...) )``, as bash reads it. A ``#`` inside ``${...}`` never starts a
    comment.

    Here-document bodies follow bash: an unquoted-delimiter body expands every
    substitution and has no quotes or comments, so its quote characters are
    escaped to stay literal for the tokenizer; a quoted-delimiter body is
    copied verbatim, and a quoted-delimiter body that a shell executes as its
    script is scanned as ordinary shell text. ``drop_comments`` removes shell
    comments instead of copying them, so comment prose cannot break
    tokenization.
    """
    out: list[str] = []
    bodies: dict[str, str] = {}
    double_quoted = False
    # The double-quote state at each open `${`; its `}` closes only in that
    # same state, so a quoted `}` inside the expansion stays literal.
    parameter_quotes: list[bool] = []
    # Open unquoted parentheses (subshells, arithmetic, extglob groups) and
    # `[[` tests: a `#` inside them is never treated as a comment.
    paren_depth = 0
    open_tests = 0
    out_line_start = 0
    index = 0
    length = len(command)

    def placeholder(body: str) -> str:
        word = COMMAND_SUBSTITUTION_PLACEHOLDER.format(next(_command_substitution_ids))
        bodies[word] = body
        return word

    def take_substitution(in_double_quotes: bool) -> bool:
        """Replace a substitution starting at ``index``; return whether one did."""
        nonlocal index
        if command.startswith("$((", index):
            inner_end = _command_substitution_end(command, index + 3)
            if inner_end < 0:
                out.append("$((")
                index += 3
                return True
            if command.startswith(")", inner_end + 1):
                # Arithmetic expansion is one word. Its substitutions are
                # extracted in source order; its operators and blanks are
                # escaped so a leading `$x` never reads as a command word.
                inner, inner_bodies = extract_command_substitutions(
                    command[index + 3 : inner_end]
                )
                bodies.update(inner_bodies)
                if in_double_quotes:
                    out.append(f"$(({inner}))")
                else:
                    out.append(f"$\\(\\({_escape_word_operators(inner)}\\)\\)")
                index = inner_end + 2
                return True
        if command.startswith("$(", index):
            end = _command_substitution_end(command, index + 2)
            if end >= 0:
                out.append(placeholder(command[index + 2 : end]))
                index = end + 1
                return True
        elif command[index] == "`":
            end = _backtick_end(command, index)
            if end >= 0:
                out.append(
                    placeholder(
                        _backtick_body(command[index + 1 : end], in_double_quotes)
                    )
                )
                index = end + 1
                return True
        return False

    def heredoc_body(delimiter: str, strip_tabs: bool, expand: bool) -> None:
        """Copy one here-document body and its closing line from ``index``."""
        nonlocal index
        at_line_start = True
        while index < length:
            if at_line_start:
                line_end = command.find("\n", index)
                line_end = length if line_end < 0 else line_end
                line = command[index:line_end].rstrip("\r")
                if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                    end = min(line_end + 1, length)
                    out.append(command[index:end])
                    index = end
                    return
                at_line_start = False
            char = command[index]
            if char == "\n":
                out.append(char)
                index += 1
                at_line_start = True
                continue
            if expand and char == "\\":
                out.append(command[index : index + 2])
                index += 2
                continue
            if expand and take_substitution(False):
                continue
            if expand and char in "'\"":
                # Quotes are literal in an expanding body; keep them literal
                # for the tokenizer so prose cannot unbalance later commands.
                out.append("\\" + char)
                index += 1
                continue
            out.append(char)
            index += 1

    while index < length:
        char = command[index]
        if char == "\\":
            out.append(command[index : index + 2])
            index += 2
            continue
        if char == "\n" and not double_quoted and not parameter_quotes:
            line = "".join(out[out_line_start:]).rstrip("\r")
            out.append(char)
            index += 1
            for delimiter, strip_tabs, executed, quoted, _start in (
                _heredoc_delimiters_on_line(line)
            ):
                if not (quoted and executed):
                    heredoc_body(delimiter, strip_tabs, expand=not quoted)
            out_line_start = len(out)
            continue
        if (
            not double_quoted
            and not parameter_quotes
            and not paren_depth
            and not open_tests
            and char == "#"
            and _comment_starts_at(command, index)
        ):
            # A comment runs nothing; copy it through unchanged so the ordinary
            # tokenizer treats it exactly as it did before substitutions were
            # extracted.
            end = command.find("\n", index)
            end = length if end < 0 else end
            if not drop_comments:
                out.append(command[index:end])
            index = end
            continue
        if not double_quoted and char == "'":
            end = command.find("'", index + 1)
            end = length if end < 0 else end + 1
            out.append(command[index:end])
            index = end
            continue
        if not double_quoted and command.startswith("$'", index):
            end = index + 2
            while end < length and command[end] != "'":
                end += 2 if command[end] == "\\" else 1
            end = min(end + 1, length)
            out.append(command[index:end])
            index = end
            continue
        if char == '"':
            double_quoted = not double_quoted
            out.append(char)
            index += 1
            continue
        if command.startswith("${", index):
            parameter_quotes.append(double_quoted)
            out.append("${")
            index += 2
            continue
        if char == "}" and parameter_quotes and parameter_quotes[-1] == double_quoted:
            parameter_quotes.pop()
            out.append(char)
            index += 1
            continue
        if not double_quoted and char in "[]":
            delta = _double_bracket_delta(command, index)
            if delta:
                open_tests = max(open_tests + delta, 0)
                out.append(command[index : index + 2])
                index += 2
                continue
        if take_substitution(double_quoted):
            if out[-1] == "$((" and not double_quoted:
                paren_depth += 2
            continue
        if not double_quoted and char == "(":
            paren_depth += 1
        elif not double_quoted and char == ")":
            paren_depth = max(paren_depth - 1, 0)
        out.append(char)
        index += 1
    return "".join(out), bodies


def has_zsh_expansion_flag(command: str) -> bool:
    """Whether the shell would expand a zsh ``${(flags)name}`` in ``command``.

    Text the shell keeps literal does not count: single-quoted and ``$'...'``
    spans, escapes, comments, and here-document bodies with a quoted delimiter,
    even when a nested shell runs them.
    """
    if "${(" not in command:
        return False
    try:
        return _expands_zsh_flag(command)
    except _SubstitutionTooDeep:
        return False


def _expands_zsh_flag(text: str, *, heredoc: bool = False) -> bool:
    # `line` collects the current logical line without substitution bodies and
    # comments, so only this level's here-document operators are found on it.
    line: list[str] = []
    double_quoted = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        start = index
        if text.startswith("${(", index):
            return True
        if char == "\\":
            index += 2
        elif char == "`" and (end := _backtick_end(text, index)) >= 0:
            if _expands_zsh_flag(_backtick_body(text[index + 1 : end], double_quoted)):
                return True
            index = end + 1
            continue
        elif (
            text.startswith("$(", index)
            and not text.startswith("$((", index)
            and (end := _command_substitution_end(text, index + 2)) >= 0
        ):
            if _expands_zsh_flag(text[index + 2 : end]):
                return True
            index = end + 1
            continue
        elif heredoc:
            index += 1
        elif char == '"':
            double_quoted = not double_quoted
            index += 1
        elif double_quoted:
            index += 1
        elif text.startswith("$'", index):
            index += 2
            while index < length and text[index] != "'":
                index += 2 if text[index] == "\\" else 1
            index += 1
        elif char == "'":
            end = text.find("'", index + 1)
            index = length if end < 0 else end + 1
        elif char == "#" and _comment_starts_at(text, index):
            end = text.find("\n", index)
            index = length if end < 0 else end
            continue
        elif char == "\n":
            index += 1
            operators = _heredoc_delimiters_on_line("".join(line).rstrip("\r"))
            line = []
            for delimiter, strip_tabs, _executed, quoted, _start in operators:
                body_start = index
                body_end = length
                while index < length:
                    line_end = text.find("\n", index)
                    line_end = length if line_end < 0 else line_end
                    raw = text[index:line_end].rstrip("\r")
                    if (raw.lstrip("\t") if strip_tabs else raw) == delimiter:
                        body_end = index
                        index = line_end + 1
                        break
                    index = line_end + 1
                if not quoted and _expands_zsh_flag(
                    text[body_start:body_end], heredoc=True
                ):
                    return True
            continue
        else:
            index += 1
        line.append(text[start:index])
    return False


ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*")


def is_assignment(token: str) -> bool:
    return bool(ASSIGNMENT_RE.match(token))


ENV_OPTIONS_WITH_VALUE = {
    "-u",
    "--unset",
    "-C",
    "--chdir",
    "-P",
    "--path",
    "-S",
    "--split-string",
}
ENV_OPTIONS_WITH_VALUE_PREFIXES = (
    "--unset=",
    "--chdir=",
    "--path=",
    "--split-string=",
)
ENV_OPTIONS_WITHOUT_VALUE = {"-i", "--ignore-environment", "-0", "--null"}
ENV_LONG_OPTION_KINDS = {
    "block-signal": "optional",
    "chdir": "value",
    "debug": "flag",
    "default-signal": "optional",
    "help": "stop",
    "ignore-environment": "flag",
    "ignore-signal": "optional",
    "list-signal-handling": "flag",
    "null": "flag",
    "path": "value",
    "split-string": "split",
    "unset": "value",
    "version": "stop",
}
ENV_SPLIT_WORD_SEPARATORS = frozenset({" ", "\t", "\r", "\n"})


def _unique_long_option(
    token: str, option_kinds: Mapping[str, str]
) -> tuple[str, str, bool] | None:
    name, separator, _value = token[2:].partition("=")
    matches = [option for option in option_kinds if option.startswith(name)]
    if len(matches) != 1:
        return None
    option = matches[0]
    return option, option_kinds[option], bool(separator)


def _unique_long_option_kind(
    token: str, option_kinds: Mapping[str, str]
) -> tuple[str, bool] | None:
    resolved = _unique_long_option(token, option_kinds)
    if resolved is None:
        return None
    _option, kind, attached_value = resolved
    return kind, attached_value


def _env_split_requires_opaque(value: str) -> bool:
    """Detect GNU env split syntax that POSIX shlex cannot model safely."""
    # shell_tokens() cannot retain whether apparent split-string quotes were
    # themselves literal content inside an outer double-quoted shell argument.
    # Expansion syntax that now looks single-quoted may therefore run before
    # env receives the value. Without that provenance, dollars and legacy
    # backtick substitutions are both unresolved.
    if "$" in value or "`" in value:
        return True
    quote = ""
    word_started = False
    index = 0
    while index < len(value):
        character = value[index]
        if quote == "'":
            if character == "'":
                quote = ""
            elif character == "\\" and index + 1 < len(value):
                if value[index + 1] in {"'", "\\"}:
                    return True
            index += 1
            continue
        if quote == '"':
            if character == '"':
                quote = ""
            elif character == "\\":
                return True
            index += 1
            continue
        if character == "'":
            quote = "'"
            word_started = True
            index += 1
            continue
        if character == '"':
            quote = '"'
            word_started = True
            index += 1
            continue
        # GNU env discards an active unquoted comment and can then execute argv
        # appended after the split value. Preserve that hidden scope as opaque.
        if character == "#" and not word_started:
            return True
        if character == "\\" or character in {"\f", "\v"}:
            return True
        if character in ENV_SPLIT_WORD_SEPARATORS:
            word_started = False
            index += 1
            continue
        word_started = True
        index += 1
    return False


def _split_env_string(value: str) -> list[str]:
    # GNU env -S has variable and escape semantics beyond POSIX shlex. Retain
    # an opaque marker whenever syntax could alter token boundaries or hide
    # appended argv from the shared command classifiers.
    if _env_split_requires_opaque(value):
        return _opaque_wrapper_invocation([OPAQUE_NESTED_SHELL_COMMAND])
    try:
        return shlex.split(value, posix=True)
    except ValueError:
        return []


def env_split_expanded_tokens(
    tokens: list[str], index: int = 0, *, depth: int = 0, max_depth: int = 5
) -> list[str]:
    """Normalize a GNU env prefix and expand split strings.

    Option values stay distinct from environment assignments so authorization
    consumers can inspect the normalized prefix without reimplementing GNU
    env's short-cluster and unique-long-option grammar.
    """
    if depth > max_depth:
        return _opaque_wrapper_invocation([OPAQUE_NESTED_SHELL_COMMAND])
    expanded: list[str] = []
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return [*expanded, token, *tokens[index + 1 :]]
        if token == "-":
            expanded.append("-i")
            index += 1
            continue
        if is_assignment(token):
            expanded.append(token)
            index += 1
            continue
        if token.startswith("--"):
            resolved = _unique_long_option(token, ENV_LONG_OPTION_KINDS)
            if resolved is None:
                return [*expanded, *_opaque_wrapper_invocation(tokens[index:])]
            option, kind, attached_value = resolved
            if kind == "stop":
                return (
                    [*expanded, *_opaque_wrapper_invocation(tokens[index:])]
                    if attached_value
                    else expanded
                )
            if kind == "flag":
                if attached_value:
                    return [*expanded, *_opaque_wrapper_invocation(tokens[index:])]
                normalized = {
                    "ignore-environment": "-i",
                    "null": "-0",
                }.get(option, f"--{option}")
                expanded.append(normalized)
                index += 1
                continue
            if kind == "optional":
                expanded.append(token)
                index += 1
                continue
            if attached_value:
                value = token.split("=", 1)[1]
                rest = tokens[index + 1 :]
            elif index + 1 < len(tokens):
                value = tokens[index + 1]
                rest = tokens[index + 2 :]
            else:
                return [*expanded, *_opaque_wrapper_invocation(tokens[index:])]
            if kind == "split":
                return [
                    *expanded,
                    *env_split_expanded_tokens(
                        _split_env_string(value) + rest,
                        0,
                        depth=depth + 1,
                        max_depth=max_depth,
                    ),
                ]
            normalized = {
                "unset": "-u",
                "chdir": "-C",
                "path": "-P",
            }[option]
            expanded.extend((normalized, value))
            tokens = rest
            index = 0
            continue
        if token.startswith("-"):
            cluster = token[1:]
            position = 0
            while position < len(cluster):
                option = cluster[position]
                if option in {"i", "0", "v"}:
                    expanded.append(f"-{option}")
                    position += 1
                    continue
                if option not in {"u", "C", "P", "S"}:
                    return [*expanded, *_opaque_wrapper_invocation(tokens[index:])]
                attached_value = cluster[position + 1 :]
                if attached_value:
                    value = attached_value
                    rest = tokens[index + 1 :]
                elif index + 1 < len(tokens):
                    value = tokens[index + 1]
                    rest = tokens[index + 2 :]
                else:
                    return [*expanded, *_opaque_wrapper_invocation(tokens[index:])]
                if option == "S":
                    return [
                        *expanded,
                        *env_split_expanded_tokens(
                            _split_env_string(value) + rest,
                            0,
                            depth=depth + 1,
                            max_depth=max_depth,
                        ),
                    ]
                expanded.extend((f"-{option}", value))
                tokens = rest
                index = 0
                break
            else:
                index += 1
            continue
        return [*expanded, *tokens[index:]]
    return expanded


def env_target_tokens(
    tokens: list[str], index: int = 0, *, depth: int = 0, max_depth: int = 5
) -> list[str]:
    if depth > max_depth:
        return _opaque_wrapper_invocation([OPAQUE_NESTED_SHELL_COMMAND])
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return tokens[index + 1 :]
        if token == "-":
            index += 1
            continue
        if token.startswith("--"):
            resolved = _unique_long_option_kind(token, ENV_LONG_OPTION_KINDS)
            if resolved is None:
                return _opaque_wrapper_invocation(tokens[index:])
            kind, attached_value = resolved
            if kind == "stop":
                return (
                    _opaque_wrapper_invocation(tokens[index:])
                    if attached_value
                    else []
                )
            if kind == "flag":
                if attached_value:
                    return _opaque_wrapper_invocation(tokens[index:])
                index += 1
                continue
            if kind == "optional":
                index += 1
                continue
            if attached_value:
                value = token.split("=", 1)[1]
                rest = tokens[index + 1 :]
            elif index + 1 < len(tokens):
                value = tokens[index + 1]
                rest = tokens[index + 2 :]
            else:
                return _opaque_wrapper_invocation(tokens[index:])
            if kind == "split":
                return env_target_tokens(
                    _split_env_string(value) + rest,
                    0,
                    depth=depth + 1,
                    max_depth=max_depth,
                )
            tokens = rest
            index = 0
            continue
        if is_assignment(token):
            index += 1
            continue
        if token in {"--help", "--version"}:
            return []
        if token in ENV_OPTIONS_WITHOUT_VALUE:
            index += 1
            continue
        if token in ENV_OPTIONS_WITH_VALUE:
            if index + 1 >= len(tokens):
                return []
            if token in {"-S", "--split-string"}:
                split_tokens = _split_env_string(tokens[index + 1])
                return env_target_tokens(
                    split_tokens + tokens[index + 2 :],
                    0,
                    depth=depth + 1,
                    max_depth=max_depth,
                )
            index += 2
            continue
        split_prefix = "--split-string="
        if token.startswith(split_prefix):
            split_tokens = _split_env_string(token.removeprefix(split_prefix))
            return env_target_tokens(
                split_tokens + tokens[index + 1 :],
                0,
                depth=depth + 1,
                max_depth=max_depth,
            )
        if any(token.startswith(prefix) for prefix in ENV_OPTIONS_WITH_VALUE_PREFIXES):
            index += 1
            continue
        if token.startswith("-") and not token.startswith("--"):
            cluster = token[1:]
            position = 0
            while position < len(cluster):
                option = cluster[position]
                if option in {"i", "0", "v"}:
                    position += 1
                    continue
                if option not in {"u", "C", "P", "S"}:
                    return _opaque_wrapper_invocation(tokens[index:])
                attached_value = cluster[position + 1 :]
                if attached_value:
                    value = attached_value
                    rest = tokens[index + 1 :]
                elif index + 1 < len(tokens):
                    value = tokens[index + 1]
                    rest = tokens[index + 2 :]
                else:
                    return _opaque_wrapper_invocation(tokens[index:])
                if option == "S":
                    return env_target_tokens(
                        _split_env_string(value) + rest,
                        0,
                        depth=depth + 1,
                        max_depth=max_depth,
                    )
                tokens = rest
                index = 0
                break
            else:
                index += 1
            continue
        return tokens[index:]
    return []


def skip_env_prefix(tokens: list[str], index: int) -> int:
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if is_assignment(token):
            index += 1
            continue
        if token in {"-i", "--ignore-environment", "-0", "--null"}:
            index += 1
            continue
        if token in {"-u", "--unset"}:
            index += 2
            continue
        if token.startswith("--unset="):
            index += 1
            continue
        if token.startswith("-") and token != "-":
            index += 1
            continue
        return index
    return index


OPAQUE_WRAPPER_COMMAND = "__agent_runtime_opaque_wrapper__"
OPAQUE_NESTED_SHELL_COMMAND = "__agent_runtime_opaque_nested_shell__"
# A push may be in text whose bounds are uncertain. The next word names the cause.
UNREADABLE_PUSH_COMMAND = "__agent_runtime_unreadable_push__"
OPAQUE_CANDIDATE_TOKEN_LIMIT = 4096
OPAQUE_CANDIDATE_WORK_LIMIT = 8192


def _opaque_wrapper_invocation(tokens: list[str] | None = None) -> list[str]:
    """Return a conservative marker when wrapper option parsing is ambiguous."""
    return [OPAQUE_WRAPPER_COMMAND, *(tokens or [])]


def invocation_is_opaque(invocation: list[str]) -> bool:
    return bool(invocation) and invocation[0] == OPAQUE_WRAPPER_COMMAND


def invocation_is_unresolved_nested(invocation: list[str]) -> bool:
    return bool(invocation) and invocation[0] == OPAQUE_NESTED_SHELL_COMMAND


def opaque_invocation_candidates(
    invocation: list[str],
    executables: set[str] | frozenset[str],
    *,
    max_depth: int = 4,
) -> list[list[str]]:
    """Return governed slices within a bounded opaque-wrapper work budget.

    A literal ``[``/``[[`` test executes none of its operands, so they are not
    scanned: a dynamic or glob operand list otherwise exhausts the depth budget
    and reads as an unresolved nested command. A command substitution among
    the operands is still classified as its own simple command.
    """
    if not invocation_is_opaque(invocation):
        return []
    if len(invocation) > 1 and invocation[1] in LITERAL_TEST_COMMAND_WORDS:
        return []
    if len(invocation) > OPAQUE_CANDIDATE_TOKEN_LIMIT:
        return [[OPAQUE_NESTED_SHELL_COMMAND]]
    candidates: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    remaining_work = OPAQUE_CANDIDATE_WORK_LIMIT

    def unresolved() -> None:
        marker = [OPAQUE_NESTED_SHELL_COMMAND]
        if marker not in candidates:
            candidates.append(marker)

    def consume_work(units: int) -> bool:
        nonlocal remaining_work
        if units > remaining_work:
            remaining_work = 0
            unresolved()
            return False
        remaining_work -= units
        return True

    def inspect(tokens: list[str], depth: int) -> None:
        if not tokens or depth > max_depth:
            return
        if not consume_work(len(tokens) + 1):
            return
        if invocation_is_unresolved_nested(tokens):
            unresolved()
            return
        key = tuple(tokens)
        if key in seen:
            return
        seen.add(key)
        for index, token in enumerate(tokens):
            suffix_length = len(tokens) - index
            if not consume_work(suffix_length + 1):
                return
            suffix = tokens[index:]
            if PurePosixPath(token).name in executables:
                candidates.append(suffix)
            parsed = invocation_tokens(suffix, shell_boundary=False)
            if invocation_is_opaque(parsed):
                if depth == max_depth:
                    unresolved()
                    continue
                inspect(parsed[1:], depth + 1)
                continue
            payload = nested_shell_payload(parsed)
            if depth == max_depth:
                if payload:
                    unresolved()
                continue
            if parsed != suffix:
                inspect(parsed, depth + 1)
            if payload:
                for nested in simple_commands_with_nested_shells(
                    payload, max_depth=max_depth - depth - 1
                ):
                    inspect(invocation_tokens(nested), depth + 1)

    inspect(invocation[1:], 0)
    return candidates


def opaque_invocation_has_unresolved_nested(invocation: list[str]) -> bool:
    return any(
        invocation_is_unresolved_nested(candidate)
        for candidate in opaque_invocation_candidates(invocation, set())
    )


LITERAL_TEST_COMMAND_WORDS = frozenset({"[", "[["})
ZSH_PRESENCE_TEST_RE = re.compile(
    r"\$\+[A-Za-z_][A-Za-z0-9_]*(?:\[[A-Za-z0-9_.:+-]+\])?"
)


def opaque_invocation_is_literal_shell_test(invocation: list[str]) -> bool:
    """Whether an "opaque" command word is really literal test syntax.

    The command-position check reads any bracket as a glob, but a lone ``[``
    has no closing bracket to match and ``[[`` is a reserved word, so both are
    the literal test command. A zsh ``$+name[key]`` presence test with a
    literal key expands only to ``0`` or ``1`` (and stays literal in bash).
    None of them can name ``git`` or ``semantic-commit``, and a test operand is
    never executed; a command substitution among the operands is parsed as its
    own simple command by ``simple_commands_with_nested_shells``.
    """
    if len(invocation) < 2 or invocation[0] != OPAQUE_WRAPPER_COMMAND:
        return False
    word = invocation[1]
    return word in LITERAL_TEST_COMMAND_WORDS or bool(
        ZSH_PRESENCE_TEST_RE.fullmatch(word)
    )


def _short_option_cluster_next_index(
    tokens: list[str],
    index: int,
    *,
    flag_options: frozenset[str],
    value_options: frozenset[str],
    stop_options: frozenset[str] = frozenset(),
) -> int | None:
    """Consume one getopt-style short option cluster, including value flags."""
    cluster = tokens[index][1:]
    for position, option in enumerate(cluster):
        if option in stop_options:
            return None
        if option in flag_options:
            continue
        if option not in value_options:
            return -1
        if position + 1 < len(cluster):
            return index + 1
        return index + 2 if index + 1 < len(tokens) else -1
    return index + 1


TIME_LONG_OPTION_KINDS = {
    "append": "flag",
    "format": "value",
    "help": "stop",
    "output": "value",
    "portability": "flag",
    "quiet": "flag",
    "verbose": "flag",
    "version": "stop",
}


def _time_long_option(token: str) -> tuple[str, bool] | None:
    return _unique_long_option_kind(token, TIME_LONG_OPTION_KINDS)


def _time_target_index(tokens: list[str], index: int) -> int | None:
    """Return the command index following shell/GNU ``time`` options."""
    index += 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if token in {"-h", "-V"}:
            return None
        if token.startswith("-") and token != "-" and not token.startswith("--"):
            next_index = _short_option_cluster_next_index(
                tokens,
                index,
                flag_options=frozenset("apqv"),
                value_options=frozenset("fo"),
                stop_options=frozenset("hV"),
            )
            if next_index is None:
                return None
            if next_index >= 0:
                index = next_index
                continue
            return -1
        if token.startswith("--"):
            resolved = _time_long_option(token)
            if resolved is None:
                return -1
            kind, attached_value = resolved
            if kind == "stop":
                return -1 if attached_value else None
            if kind == "flag":
                if attached_value:
                    return -1
                index += 1
                continue
            if attached_value:
                index += 1
                continue
            if index + 1 >= len(tokens):
                return -1
            index += 2
            continue
        return index
    return index


def _command_target_index(tokens: list[str], index: int) -> int | None:
    """Return the command index following POSIX ``command`` options."""
    index += 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if token.startswith("-") and token != "-":
            flags = token[1:]
            if "v" in flags or "V" in flags:
                return None
            if flags and set(flags) == {"p"}:
                index += 1
                continue
            return -1
        return index
    return index


def _exec_target_index(tokens: list[str], index: int) -> int | None:
    """Return the command index following Bash/POSIX ``exec`` options."""
    index += 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if token in {"-a", "--argv0"}:
            if index + 1 >= len(tokens):
                return -1
            index += 2
            continue
        if token.startswith("--argv0="):
            index += 1
            continue
        if token.startswith("-") and token != "-" and not token.startswith("--"):
            next_index = _short_option_cluster_next_index(
                tokens,
                index,
                flag_options=frozenset("cl"),
                value_options=frozenset("a"),
            )
            if next_index is None:
                return -1
            if next_index >= 0:
                index = next_index
                continue
            return -1
        if token.startswith("--"):
            return -1
        return index
    return index


def _agent_run_exec_target_index(tokens: list[str], index: int) -> int | None:
    """Return the command index following supported ``agent-run exec`` options."""
    index += 2
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if token in {"-h", "--help"}:
            return None
        if token in {"--cwd", "--direnv"}:
            if index + 1 >= len(tokens):
                return -1
            index += 2
            continue
        if token.startswith(("--cwd=", "--direnv=")):
            index += 1
            continue
        if token.startswith("-") and token != "-":
            return -1
        return index
    return index


def _invocation_start_index(
    simple_command: list[str], *, shell_boundary: bool = True
) -> int:
    """Skip assignments and shell control words before a command position."""
    index = 0
    while index < len(simple_command):
        token = simple_command[index]
        if is_assignment(token):
            index += 1
            continue
        if shell_boundary and token == "function":
            # Bash accepts `function name { ...; }` without the POSIX `()`
            # separator that otherwise exposes the brace body as a new command.
            index += 2  # declaration keyword plus function name
            if index < len(simple_command) and simple_command[index] == "()":
                index += 1
            if index < len(simple_command) and simple_command[index] == "{":
                index += 1
            continue
        if shell_boundary and token in SHELL_CONTROL_PREFIX_TOKENS:
            index += 1
            continue
        if shell_boundary and token in SHELL_CONTROL_TERMINATOR_TOKENS:
            return len(simple_command)
        break
    return index


def invocation_command_position_is_dynamic(
    simple_command: list[str], *, shell_boundary: bool = True
) -> bool:
    """Whether the shell must expand the executable before it can be known."""
    index = _invocation_start_index(simple_command, shell_boundary=shell_boundary)
    if index >= len(simple_command):
        return False
    token = simple_command[index]
    # A standalone zsh indexed parameter assignment is shell state, not an
    # executable glob. Leave it on the existing context-change path so a later
    # governed command receives the specific executable-resolution refusal.
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\[[^\]]+\]=.*", token):
        return False
    return token.startswith("=") or any(
        marker in token for marker in "$`*?[]{}()#^~"
    )


def launcher_target_index(tokens: list[str], index: int) -> int | None:
    """Locate literal sudo/nice/nohup command payloads; queries execute none."""
    command = PurePosixPath(tokens[index]).name
    index += 1
    while index < len(tokens):
        token = tokens[index]
        if invocation_command_position_is_dynamic([token], shell_boundary=False):
            return -1
        if token == "--":
            return index + 1
        if token in {"--help", "--version"}:
            return None
        if not token.startswith("-") or token == "-":
            return index
        if command == "nice":
            if token in {"-n", "--adjustment"}:
                if index + 1 >= len(tokens) or invocation_command_position_is_dynamic(
                    [tokens[index + 1]], shell_boundary=False
                ):
                    return -1
                index += 2
                continue
            if token.startswith("--adjustment=") or token.startswith("-n") or re.fullmatch(r"-\d+", token):
                index += 1
                continue
        elif command == "sudo":
            if token in {"-l", "-v", "-V", "-K", "--list", "--validate", "--remove-timestamp"}:
                return None
            if token in {"--user", "--group", "--prompt"}:
                if index + 1 >= len(tokens) or invocation_command_position_is_dynamic(
                    [tokens[index + 1]], shell_boundary=False
                ):
                    return -1
                index += 2
                continue
            if token.startswith(("--user=", "--group=", "--prompt=")):
                index += 1
                continue
            if token in {"--non-interactive", "--preserve-env", "--set-home", "--stdin", "--background", "--reset-timestamp"}:
                index += 1
                continue
            if not token.startswith("--"):
                next_index = _short_option_cluster_next_index(
                    tokens, index, flag_options=frozenset("nEHASbk"),
                    value_options=frozenset("ugp"),
                )
                if next_index is not None and next_index >= 0:
                    if next_index > index + 1 and invocation_command_position_is_dynamic(
                        [tokens[index + 1]], shell_boundary=False
                    ):
                        return -1
                    index = next_index
                    continue
        return -1
    return index


XARGS_INPUT_TOKEN = "$__agent_runtime_xargs_input"


def _xargs_target_tokens(tokens: list[str], index: int) -> list[str]:
    """Extract the literal program; model appended/replaced stdin as unknown."""
    index += 1
    replacement: str | None = None
    long_values = {"--arg-file", "--delimiter", "--max-args", "--max-procs", "--max-chars"}
    long_flags = {"--null", "--no-run-if-empty", "--verbose", "--interactive", "--exit", "--show-limits"}
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            index += 1
            break
        if token in {"--help", "--version"}:
            return []
        if not token.startswith("-") or token == "-":
            break
        option, equals, value = token.partition("=")
        if option in {"--eof", "--max-lines"}:  # Optional long values must use '='.
            index += 1
            continue
        if option == "--replace":
            replacement = value if equals else "{}"
            index += 1
            continue
        if option in long_values:
            if not equals and index + 1 >= len(tokens):
                return _opaque_wrapper_invocation(tokens[index:])
            index += 1 if equals else 2
            continue
        if token in long_flags:
            index += 1
            continue
        if token.startswith("--"):
            return _opaque_wrapper_invocation(tokens[index:])
        cluster = token[1:]
        for position, option in enumerate(cluster):
            if option in "0rtpx":
                continue
            if option in "eil":  # Optional short values must be attached.
                if option == "i":
                    replacement = cluster[position + 1:] or "{}"
                break
            if option not in "adEILnPsJRS":
                return _opaque_wrapper_invocation(tokens[index:])
            value = cluster[position + 1:]
            if not value:
                index += 1
                if index >= len(tokens):
                    return _opaque_wrapper_invocation()
                value = tokens[index]
            if option in "IJ":
                replacement = value
            break
        index += 1
    payload: list[str] = []
    while index < len(tokens):
        # Shell redirections are not xargs argv. Either input or output syntax
        # can otherwise occupy the governed operation slot.
        if (_REDIRECT_TOKEN_RE.match(tokens[index])
                and not isinstance(tokens[index], _QuotedOutputWord)):
            # Skip one outer redirect at a time: the next word may be a
            # quoted script, even when it also starts with an output operator.
            index += 2 if _redirect_consumes_next(tokens[index]) else 1
        else:
            payload.append(tokens[index])
            index += 1
    if not payload:
        return []  # xargs defaults to echo, not an input-selected executable.
    if replacement is not None:
        if not replacement:
            return _opaque_wrapper_invocation(payload)
        return [
            _rebuilt_word(token, token.replace(replacement, XARGS_INPUT_TOKEN))
            for token in payload
        ]
    return [*payload, XARGS_INPUT_TOKEN]


def invocation_tokens(
    simple_command: list[str], *, shell_boundary: bool = True,
    preserve_launchers: frozenset[str] = frozenset(),
) -> list[str]:
    index = _invocation_start_index(simple_command, shell_boundary=shell_boundary)
    if index >= len(simple_command):
        return []
    if invocation_command_position_is_dynamic(
        simple_command, shell_boundary=shell_boundary
    ):
        return _opaque_wrapper_invocation(simple_command[index:])

    command = PurePosixPath(simple_command[index]).name
    if command in {"sudo", "nice", "nohup"} and command not in preserve_launchers:
        target_index = launcher_target_index(simple_command, index)
        if target_index is None:
            return []
        if target_index < 0:
            return _opaque_wrapper_invocation(simple_command[index + 1:])
        return invocation_tokens(simple_command[target_index:], shell_boundary=False,
                                 preserve_launchers=preserve_launchers)
    if command == "xargs" and command not in preserve_launchers:
        payload = _xargs_target_tokens(simple_command, index)
        if invocation_is_opaque(payload):
            return payload
        return invocation_tokens(payload, shell_boundary=False, preserve_launchers=preserve_launchers)
    if command == "env":
        return invocation_tokens(
            env_target_tokens(simple_command, index + 1), shell_boundary=False,
            preserve_launchers=preserve_launchers,
        )
    if command == "time":
        target_index = _time_target_index(simple_command, index)
        if target_index is None:
            return []
        if target_index < 0:
            return _opaque_wrapper_invocation(simple_command[index + 1 :])
        return invocation_tokens(simple_command[target_index:], shell_boundary=False,
                                 preserve_launchers=preserve_launchers)
    if command == "command":
        target_index = _command_target_index(simple_command, index)
        if target_index is None:
            return []
        if target_index < 0:
            return _opaque_wrapper_invocation(simple_command[index + 1 :])
        return invocation_tokens(simple_command[target_index:], shell_boundary=False,
                                 preserve_launchers=preserve_launchers)
    if command == "exec":
        target_index = _exec_target_index(simple_command, index)
        if target_index is None:
            return []
        if target_index < 0:
            return _opaque_wrapper_invocation(simple_command[index + 1 :])
        return invocation_tokens(simple_command[target_index:], shell_boundary=False,
                                 preserve_launchers=preserve_launchers)

    if index >= len(simple_command):
        return []

    command = PurePosixPath(simple_command[index]).name
    if command == "agent-run" and index + 1 < len(simple_command):
        if simple_command[index + 1] == "exec":
            target_index = _agent_run_exec_target_index(simple_command, index)
            if target_index is None:
                return []
            if target_index < 0:
                return _opaque_wrapper_invocation(simple_command[index + 2 :])
            return invocation_tokens(
                simple_command[target_index:], shell_boundary=False,
                preserve_launchers=preserve_launchers,
            )

    return simple_command[index:]


def marker_environment_before_invocation(
    tokens: list[str],
    marker_names: Iterable[str],
    inherited: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return marker variables visible to the final wrapped executable.

    The walk follows the same wrapper target grammar as ``invocation_tokens``
    while preserving ordered assignment, reset, and unset effects. Ambiguous
    wrappers and split-string expansion fail closed by returning no markers.
    """
    names = frozenset(marker_names)
    state = {
        name: value
        for name, value in (inherited or {}).items()
        if name in names
    }

    def apply_assignment(token: str) -> bool:
        if not is_assignment(token):
            return False
        name, value = token.split("=", 1)
        if name in names:
            state[name] = value.strip("\"'")
        return True

    index = 0
    while index < len(tokens) and apply_assignment(tokens[index]):
        index += 1
    if index >= len(tokens):
        return state

    command = PurePosixPath(tokens[index]).name
    if command == "env":
        normalized = env_split_expanded_tokens(tokens[index + 1 :])
        option_mode = True
        env_index = 0
        while env_index < len(normalized):
            token = normalized[env_index]
            if invocation_is_opaque(normalized[env_index:]):
                return {}
            if option_mode and token == "--":
                option_mode = False
                env_index += 1
                continue
            if option_mode and token in {"-i", "--ignore-environment"}:
                state.clear()
                env_index += 1
                continue
            if option_mode and token in {"-u", "--unset"}:
                if env_index + 1 >= len(normalized):
                    return {}
                state.pop(normalized[env_index + 1], None)
                env_index += 2
                continue
            if option_mode and token in {"-C", "--chdir", "-P", "--path"}:
                if env_index + 1 >= len(normalized):
                    return {}
                env_index += 2
                continue
            if option_mode and token.startswith("-") and token != "-":
                env_index += 1
                continue
            if apply_assignment(token):
                env_index += 1
                continue
            return marker_environment_before_invocation(
                normalized[env_index:], names, state
            )
        return state

    target_index: int | None = index
    if command in {"sudo", "nice", "nohup"}:
        target_index = launcher_target_index(tokens, index)
        if command == "sudo":
            state.clear()  # sudo policy may reset inherited variables.
    elif command == "xargs":
        payload = _xargs_target_tokens(tokens, index)
        if invocation_is_opaque(payload):
            return {}
        return marker_environment_before_invocation(payload, names, state)
    elif command == "time":
        target_index = _time_target_index(tokens, index)
    elif command == "command":
        target_index = _command_target_index(tokens, index)
    elif command == "exec":
        target_index = _exec_target_index(tokens, index)
    elif command == "agent-run" and tokens[index + 1 : index + 2] == ["exec"]:
        target_index = _agent_run_exec_target_index(tokens, index)
    else:
        return state

    if target_index is None:
        return state
    if target_index < 0:
        return {}
    return marker_environment_before_invocation(tokens[target_index:], names, state)


def _is_shell_c_option(token: str) -> bool:
    return token.startswith("-") and not token.startswith("--") and "c" in token[1:]


def shell_c_payload(tokens: list[str], index: int = 0) -> str | None:
    """Return the command string passed to a shell short option containing ``c``."""
    index += 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return None
        if _is_shell_c_option(token):
            if index + 1 < len(tokens):
                return tokens[index + 1]
            return None
        index += 1
    return None


def nested_shell_payload(invocation: list[str]) -> str | None:
    """Return nested shell source carried by ``bash -c``/``sh -c`` or ``eval``."""
    if not invocation:
        return None
    command = PurePosixPath(invocation[0]).name
    if command in SHELL_HEREDOC_EXECUTORS:
        return shell_c_payload(invocation, 0)
    if command == "eval" and len(invocation) > 1:
        return " ".join(invocation[1:])
    return None


# A word made up of expansions can stand for one or more launcher options.
SHELL_EXPANSION_WORD = re.compile(r"(?:\$\w+|\$\{[^}]*\}|\$\[\w+\]|\$[@*])+")
# Launchers `invocation_tokens` does not unwrap.
LAUNCHERS = {"flock", "remote-cli", "setsid", "stdbuf", "systemd-run", "timeout"}
# Not shells, but `-c` takes a shell string.
SHELL_STRING_COMMANDS = {"flock", "sg", "su"}
# Command words worth reading behind a launcher.
SHELL_LAUNCH_TARGETS = {"eval", "ssh"} | SHELL_HEREDOC_EXECUTORS | SHELL_STRING_COMMANDS
SSH_OPTIONS_WITH_VALUE = set("BbcDEeFIiJLlmOoPpQRSWw")


def launcher_candidates(invocation: list[str], targets: set[str]) -> list[list[str]]:
    """Include relevant command suffixes behind launchers with uncertain argv."""
    candidates = [invocation]
    if PurePosixPath(invocation[0]).name in LAUNCHERS or invocation_is_opaque(invocation):
        inspected = targets | SHELL_LAUNCH_TARGETS
        candidates.extend(
            invocation[index:]
            for index in range(1, len(invocation))
            if PurePosixPath(invocation[index]).name in inspected
        )
    return candidates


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
        if not words or not SHELL_EXPANSION_WORD.fullmatch(words[0]):
            break
        words = skip_ssh_options(words[1:])
    return commands


def shell_sources(invocation: list[str]) -> list[str]:
    """Return the shell strings that this command can run, here or over ssh."""
    name = PurePosixPath(invocation[0]).name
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


def nested_shell_push_payload(payload: str) -> str:
    """Return ``payload`` as the nested shell receives it, if it may push.

    In double quotes, the outer shell removes the backslash of an escaped ``$``
    or backtick, and the tokenizer keeps it. The result is empty if nothing
    changes, or if the payload cannot spell a push.
    """
    received = re.sub(r"\\([$`])", r"\1", payload)
    return received if received != payload and _mentions_push(received) else ""


def simple_commands_with_nested_shells(
    command: str,
    *,
    strip_heredocs: bool = False,
    max_depth: int = 5,
    strict: bool = False,
    by_line: bool | None = None,
    strip_comments: bool | None = None,
) -> list[list[str]]:
    """Return simple commands, recursively descending into shell command strings.

    This intentionally reuses the same best-effort shell grammar as
    ``simple_commands``. If a command-position shell invocation carries a
    ``-c``/``--command`` payload, or the command is ``eval``, the payload is
    parsed as another shell command string so guard hooks inspect equivalent
    wrapper forms of a blocked action.

    Command substitutions, unquoted, double-quoted, or backtick, are parsed the
    same way and their simple commands are emitted before the command whose
    words they expand, which the shell also runs first. The containing word
    keeps a dynamic placeholder (``COMMAND_SUBSTITUTION_PLACEHOLDER``), so
    several substitutions in one command stay argument words rather than
    leaving a stray ``$`` in command position.

    ``strict`` is for enforcing guards: shell comments are dropped before
    tokenizing, and a source the tokenizer cannot parse yields an
    ``OPAQUE_NESTED_SHELL_COMMAND`` marker instead of no commands.

    ``by_line`` selects one here-document reading and ``strip_comments``
    selects one comment reading when ``strict`` is false. The default joins
    both, so a caller that counts commands must select one: a command can be
    in both.
    """
    return [
        tokens
        for tokens, _scope in scoped_simple_commands_with_nested_shells(
            command,
            strip_heredocs=strip_heredocs,
            max_depth=max_depth,
            strict=strict,
            by_line=by_line,
            strip_comments=strip_comments,
        )
    ]


def scoped_simple_commands_with_nested_shells(
    command: str,
    *,
    strip_heredocs: bool = False,
    max_depth: int = 5,
    strict: bool = False,
    drop_redirections: bool = False,
    by_line: bool | None = None,
    strip_comments: bool | None = None,
) -> list[tuple[list[str], tuple[int, ...]]]:
    """Return ``simple_commands_with_nested_shells`` with substitution scopes.

    Each command carries the path of command substitutions it runs inside:
    ``()`` for the top-level shell, ``(n,)`` for a substitution body, and a
    longer path for nested substitutions. A substitution body runs in a
    subshell, so shell state it changes (aliases, functions, hashes, PATH,
    cwd) reaches later commands in the same scope but never the enclosing
    one. Commands of one scope are contiguous in the returned order.

    ``drop_redirections`` leaves unquoted redirections out of the words, so a
    command reads the same with and without them. It also records the syntax
    that the parser cannot read with certainty: in an ``UnreadableWord``, in
    ``SimpleCommand.syntax_finding``, or, if a push may be in text without
    certain bounds, in an ``UNREADABLE_PUSH_COMMAND`` after all other commands.
    """
    commands: list[tuple[list[str], tuple[int, ...]]] = []
    scope_ids = itertools.count()
    join_readings = by_line is None
    join_comment_readings = not strict and strip_comments is None

    def visit(
        source: str,
        depth: int,
        scope: tuple[int, ...] = (),
        nesting: int = 0,
        with_comments: bool = False,
        by_line: bool = False,
        drop_comments: bool = False,
    ) -> None:
        # No textual deduplication: identical text at another position is a
        # distinct execution under different inherited shell state. Recursion
        # stays bounded because a payload visit increases ``depth`` and a
        # substitution body is strictly shorter than its source.
        if depth > max_depth:
            return
        boundary = ""
        if drop_redirections:
            if not with_comments:
                source, typed_source, boundary = _unreadable_boundary(source)
                if typed_source:
                    # One more reading, whose shell state stays its own. Payloads
                    # in it keep their comments too, so the readings do not
                    # multiply with each level.
                    inner = (*scope, next(scope_ids))
                    visit(
                        typed_source,
                        depth,
                        inner,
                        nesting,
                        True,
                        by_line,
                        drop_comments,
                    )
        # Extraction reads here-document bodies itself (inert bodies stay
        # verbatim), so the inert strip runs on the rewritten text.
        if drop_comments:
            source = strip_shell_comments(source)
        try:
            rewritten, substitutions = extract_command_substitutions(
                source, drop_comments=strict
            )
        except _SubstitutionTooDeep:
            commands.append(([OPAQUE_NESTED_SHELL_COMMAND], scope))
            return
        if (
            join_comment_readings
            and not drop_comments
            and "#" in source
            and strip_shell_comments(source) != source
        ):
            # One more reading without comments, whose shell state stays its own.
            inner = (*scope, next(scope_ids))
            visit(source, depth, inner, nesting, with_comments, by_line, True)
        if join_readings and not by_line and by_line_reading_differs(
            rewritten, inert_only=not strip_heredocs
        ):
            # One more reading, whose shell state stays its own.
            inner = (*scope, next(scope_ids))
            visit(
                source, depth, inner, nesting, with_comments, True, drop_comments
            )
        rewritten = _strip_heredocs_for_parse(rewritten, strip_heredocs, by_line)
        typed = dict(substitutions)

        def as_typed(text: str) -> str:
            """Undo what the parser did to a source text."""

            def body(match: re.Match[str]) -> str:
                raw = typed.get(match.group(), "")
                return f"`{raw}`" if f"`{raw}`" in source else f"$({raw})"

            text = re.sub(
                r"\$\\\(\\\((.*?)\\\)\\\)",
                lambda match: "$((" + re.sub(r"\\(.)", r"\1", match[1]) + "))",
                text,
                flags=re.DOTALL,
            )
            return _COMMAND_SUBSTITUTION_PLACEHOLDER_RE.sub(body, text)

        notes = _SyntaxNotes()
        marker = ""
        if drop_redirections:
            import secrets

            # Unpredictable, so no word of the command can spell it.
            marker = f"__agent_runtime_redirection_{secrets.token_hex(8)}_"
            # A continued line next to an operator makes a digit before it, or a
            # group after it, as uncertain as in `10>file` and `>! (`.
            rewritten = re.sub(r"(?<=[<>])(?:\\\n)+(?=\()", "! ", rewritten)
            rewritten = re.sub(
                r"(?<![^\s;&|()])([0-9])(?=(?:\\\n)+[<>&])", r"0\1", rewritten
            )
            try:
                rewritten = _mark_redirections(
                    normalize_command_separators(rewritten), marker, notes
                )
            except (_SubstitutionTooDeep, RecursionError):
                commands.append(([OPAQUE_NESTED_SHELL_COMMAND], scope))
                return

        def expand(words: Iterable[str]) -> None:
            for word in words:
                body = substitutions.pop(word, None)
                if body is None:
                    continue
                if nesting >= COMMAND_SUBSTITUTION_NESTING_LIMIT:
                    commands.append(([OPAQUE_NESTED_SHELL_COMMAND], scope))
                    continue
                inner = (*scope, next(scope_ids))
                visit(
                    body, depth, inner, nesting + 1, with_comments, by_line, drop_comments
                )

        notes.spellings = [as_typed(text) for text in notes.spellings]
        parsed = _checked_simple_commands(rewritten)
        if parsed is None:
            parsed = []
            if strict:
                commands.append(([OPAQUE_NESTED_SHELL_COMMAND], scope))
        for tokens in parsed:
            if not tokens:
                continue
            expand(
                match.group(0)
                for token in tokens
                for match in _COMMAND_SUBSTITUTION_PLACEHOLDER_RE.finditer(token)
            )
            for words in (
                _redirection_readings(tokens, marker, notes) if marker else [tokens]
            ):
                commands.append((words, scope))
                payload = nested_shell_payload(invocation_tokens(words))
                if payload:
                    if depth >= max_depth:
                        commands.append(([OPAQUE_NESTED_SHELL_COMMAND], scope))
                    else:
                        received = (
                            nested_shell_push_payload(payload)
                            if drop_redirections
                            else ""
                        )
                        if received:
                            # One more reading, whose shell state stays its own.
                            inner = (*scope, next(scope_ids))
                            visit(
                                received,
                                depth + 1,
                                inner,
                                nesting,
                                with_comments,
                                by_line,
                                drop_comments,
                            )
                        visit(
                            payload,
                            depth + 1,
                            scope,
                            nesting,
                            with_comments,
                            by_line,
                            drop_comments,
                        )
        # A substitution whose word the tokenizer dropped still runs.
        expand(list(substitutions))
        if (
            notes.unclosed
            and not boundary
            and not with_comments
            and _mentions_push(notes.affected)
        ):
            boundary = as_typed(notes.unclosed)
        if boundary:
            commands.append(([UNREADABLE_PUSH_COMMAND, boundary], scope))

    drop_comments = bool(strip_comments) and not strict
    visit(command, 0, by_line=bool(by_line), drop_comments=drop_comments)
    return commands


def output_redirect_targets(tokens: list[str]) -> list[tuple[str, bool]]:
    """Return output redirection targets and whether stdout content is inspectable."""
    targets: list[tuple[str, bool]] = []
    index = 0
    clobber_op = f">{CLOBBER_REDIRECT_MARKER}"
    while index < len(tokens):
        token = tokens[index]
        if token in {">", ">>", clobber_op}:
            if index + 1 < len(tokens):
                targets.append((tokens[index + 1], True))
            index += 2
            continue
        if token in {"&>", "&>>", f"&{clobber_op}"}:
            if index + 1 < len(tokens):
                targets.append((tokens[index + 1], False))
            index += 2
            continue
        split_fd = re.match(
            rf"^(?P<fd>\d+)(?P<op>>>?|>{_CLOBBER_REDIRECT_RE})$", token
        )
        if split_fd:
            if index + 1 < len(tokens):
                targets.append((tokens[index + 1], split_fd.group("fd") == "1"))
            index += 2
            continue
        combined = re.match(
            rf"^&(?P<op>>>?|>{_CLOBBER_REDIRECT_RE})(?P<path>.+)$", token
        )
        if combined and combined.group("path"):
            targets.append((combined.group("path"), False))
            index += 1
            continue
        clobber = re.match(
            rf"^(?P<fd>\d*)(?P<op>>{_CLOBBER_REDIRECT_RE})(?P<path>.+)$",
            token,
        )
        if clobber and clobber.group("path"):
            targets.append((clobber.group("path"), clobber.group("fd") in {"", "1"}))
            index += 1
            continue
        match = re.match(r"^(?P<fd>\d*)(?P<op>>>?)(?P<path>.+)$", token)
        if match and match.group("path"):
            targets.append((match.group("path"), match.group("fd") in {"", "1"}))
            index += 1
            continue
        index += 1
    return targets


def _stdout_redirect_targets(tokens: list[str]) -> list[str]:
    return [
        target for target, inspectable in output_redirect_targets(tokens) if inspectable
    ]


def _opaque_output_redirect_targets(tokens: list[str]) -> list[str]:
    return [
        target for target, inspectable in output_redirect_targets(tokens) if not inspectable
    ]


def _tee_targets(tokens: list[str]) -> list[str]:
    invocation = invocation_tokens(tokens)
    if not invocation or PurePosixPath(invocation[0]).name != "tee":
        return []
    targets: list[str] = []
    index = 1
    while index < len(invocation):
        token = invocation[index]
        if token == "--":
            targets.extend(invocation[index + 1 :])
            break
        if token in {"-a", "--append", "-i", "--ignore-interrupts"}:
            index += 1
            continue
        if token in {"-p", "--output-error"}:
            index += 1
            continue
        if token.startswith("--output-error="):
            index += 1
            continue
        if token.startswith("-") and token != "-":
            index += 1
            continue
        targets.append(token)
        index += 1
    return targets


def bash_write_targets_from_tokens(tokens: list[str]) -> list[str]:
    """Best-effort output paths for a shell simple command."""
    return _stdout_redirect_targets(tokens) + _tee_targets(tokens)


def _absolute_or_expanded_path(path: str) -> bool:
    return path.startswith(("/", "~", "$"))


def _resolve_bash_path(path: str, cwd: str = "") -> str:
    if not cwd or cwd == "." or _absolute_or_expanded_path(path):
        return path
    if path == ".":
        return cwd
    if path.startswith("./"):
        path = path[2:]
    return f"{cwd.rstrip('/')}/{path}"


def _directory_like_target(path: str, known_dirs: set[str] | None = None) -> bool:
    if known_dirs and path in known_dirs:
        return True
    if path in {".", "./", "~", "~/"}:
        return True
    if path.endswith("/"):
        return True
    expanded = os.path.expanduser(path)
    return bool(expanded) and os.path.isdir(expanded)


def _join_directory_target(directory: str, basename: str) -> str:
    if not basename:
        return directory
    if directory in {".", "./"}:
        return f"./{basename}"
    if directory in {"~", "~/"}:
        return f"~/{basename}"
    return f"{directory.rstrip('/')}/{basename}"


def _copy_style_targets_from_invocation(
    invocation: list[str], *, cwd: str = "", known_dirs: set[str] | None = None,
    non_regular_source_root: Path | None = None,
) -> list[str]:
    if not invocation:
        return []
    name = PurePosixPath(invocation[0]).name
    if name not in {"cp", "install", "mv"}:
        return []

    positional: list[str] = []
    target_directory: str | None = None
    index = 1
    while index < len(invocation):
        token = invocation[index]
        if token == "--":
            positional.extend(invocation[index + 1 :])
            break
        if token in {"-t", "--target-directory"} and index + 1 < len(invocation):
            target_directory = invocation[index + 1]
            index += 2
            continue
        if token.startswith("--target-directory="):
            target_directory = token.split("=", 1)[1]
            index += 1
            continue
        if token.startswith("-t") and token != "-t":
            target_directory = token[2:]
            index += 1
            continue
        if token.startswith("-") and token != "-":
            index += 1
            continue
        positional.append(token)
        index += 1

    if target_directory is not None:
        sources = positional
        destinations = [target_directory]
    elif len(positional) >= 2:
        sources = positional[:-1]
        destinations = [positional[-1]]
    else:
        return []

    if non_regular_source_root is not None:
        source_paths = [
            non_regular_source_root / os.path.expanduser(_resolve_bash_path(source, cwd))
            for source in sources
        ]
        if all(path.is_file() and not path.is_symlink() for path in source_paths):
            return []

    expanded: list[str] = []
    for destination in destinations:
        resolved_destination = _resolve_bash_path(destination, cwd)
        expanded.append(resolved_destination)
        if _directory_like_target(resolved_destination, known_dirs):
            for source in sources:
                basename = PurePosixPath(source.replace("\\", "/")).name
                if basename:
                    expanded.append(_join_directory_target(resolved_destination, basename))
    return expanded


def _mkdir_created_dirs_from_invocation(invocation: list[str], cwd: str = "") -> list[str]:
    if not invocation or PurePosixPath(invocation[0]).name != "mkdir":
        return []
    dirs: list[str] = []
    index = 1
    while index < len(invocation):
        token = invocation[index]
        if token == "--":
            dirs.extend(_resolve_bash_path(path, cwd) for path in invocation[index + 1 :])
            break
        if token in {"-m", "--mode", "-Z", "--context"}:
            index += 2
            continue
        if token.startswith(("--mode=", "--context=")):
            index += 1
            continue
        if token.startswith("-") and token != "-":
            index += 1
            continue
        dirs.append(_resolve_bash_path(token, cwd))
        index += 1
    return dirs


def _cd_target_from_invocation(invocation: list[str], cwd: str = "") -> str | None:
    if not invocation or PurePosixPath(invocation[0]).name != "cd":
        return None
    index = 1
    while index < len(invocation) and invocation[index] in {"-L", "-P", "-e"}:
        index += 1
    if index < len(invocation) and invocation[index] == "--":
        index += 1
    if index >= len(invocation):
        return "~"
    target = invocation[index]
    if target == "-":
        return None
    return _resolve_bash_path(target, cwd)


def _touch_targets_from_invocation(invocation: list[str], cwd: str = "") -> list[str]:
    if not invocation or PurePosixPath(invocation[0]).name != "touch":
        return []
    targets: list[str] = []
    index = 1
    while index < len(invocation):
        token = invocation[index]
        if token == "--":
            targets.extend(_resolve_bash_path(path, cwd) for path in invocation[index + 1 :])
            break
        if token in {"-d", "--date", "-r", "--reference", "-t", "--time"}:
            index += 2
            continue
        if token.startswith(("--date=", "--reference=", "--time=")):
            index += 1
            continue
        if token.startswith("-") and token != "-":
            index += 1
            continue
        targets.append(_resolve_bash_path(token, cwd))
        index += 1
    return targets


# CPU seconds that one handler run can spend on the added reading of command
# substitution bodies. A guard that passes its deadline can allow the command,
# and the cost of this reading grows with each level of nesting.
_SUBSTITUTION_READING_CPU_SECONDS = 0.5
_substitution_reading_spent = 0.0
_substitution_reading_started: float | None = None
# Each here-document operator costs a read of its whole line, so a parsing step
# on a long line with many of them costs far more than the text is long, and it
# cannot stop at the time limit. This is the most operators times line length
# that the added reading takes on; real commands stay far below it.
_SUBSTITUTION_READING_HEREDOC_WORK = 200_000


# None during normal reading. During the first pass, record whether any
# command reached the point where the readers would inspect substitutions.
_substitution_deferred: bool | None = None


def refusal_before_substitutions(check: Callable[[], str | None]) -> str | None:
    """Give both portable paths checks a chance to refuse before extra parsing.

    This guard only warns on timeout. Even splitting out substitution bodies
    can exhaust its deadline before the reader can check its CPU budget.
    """
    global _substitution_deferred
    previous = _substitution_deferred
    _substitution_deferred = False
    try:
        reason = check()
        deferred = _substitution_deferred
    finally:
        _substitution_deferred = previous
    if reason is None and deferred:
        return check()
    return reason


@contextlib.contextmanager
def _substitution_reading() -> Iterator[None]:
    """Count the CPU time of this block, once if blocks are nested."""
    global _substitution_reading_spent, _substitution_reading_started
    if _substitution_reading_started is not None:
        yield
        return
    _substitution_reading_started = time.process_time()
    try:
        yield
    finally:
        _substitution_reading_spent += (
            time.process_time() - _substitution_reading_started
        )
        _substitution_reading_started = None


def _substitution_reading_time_left() -> bool:
    spent = _substitution_reading_spent
    if _substitution_reading_started is not None:
        spent += time.process_time() - _substitution_reading_started
    return spent < _SUBSTITUTION_READING_CPU_SECONDS


def guard_payload_readings(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Finish the normal checks, including substitutions, before any extra work."""
    yield payload
    for source in _guard_command_readings(command_from(payload), strict=False):
        yield {**payload, "tool_input": {**tool_input_dict(payload), "command": source}}


def _guard_command_readings(command: str, *, strict: bool) -> Iterator[str]:
    """Try extra shell readings independently under the shared CPU budget."""
    isolated = (
        "!(" in command or ("case" in command and "))" in command and "#" in command)
        or r"\$(" in command or "\\`" in command
    )
    grouped = "$(!(" in command or "$( (" in command
    if not (isolated or grouped or ("#" in command and (")|" in command or "-c" in command))):
        return
    if not _substitution_reading_time_left():
        return
    if _heredoc_work(command) > _SUBSTITUTION_READING_HEREDOC_WORK:
        return
    with _substitution_reading():
        try:
            prior = command
            if isolated and not strict:
                # Preserve the independent substitution-only check. A change
                # of directory in the surrounding script can alter a verdict.
                prior = _CommentStripper(command, 0, alternate=True).commands()
                if prior != command and _substitution_reading_time_left():
                    yield prior
            if not _substitution_reading_time_left():
                return
            source = _CommentStripper(
                command, 0, alternate=True, script_depth=0, strict=strict
            ).commands()
            if source != command and source != prior and _substitution_reading_time_left():
                yield source
            if grouped and not strict and _substitution_reading_time_left():
                _, bodies = extract_command_substitutions(source)
                for body in bodies.values():
                    if body.startswith(("! (", " (")) and _substitution_reading_time_left():
                        yield body
        except (_SubstitutionTooDeep, RecursionError):
            return


def _heredoc_work(command: str) -> int:
    """Return the sum over command lines of ``<<`` count times line length."""
    lines = command.replace("\r\n", "\n").replace("\\\n", "").split("\n")
    return sum(line.count("<<") * len(line) for line in lines)


def _number_here_documents(
    text: str, *, by_line: bool, marker: str = "", has_bodies: bool = True
) -> tuple[str, dict[str, int], int]:
    """Number the here-document operators of ``text`` in the order they open.

    Return the command lines with ``marker`` and the number as one more word
    before each operator, the number of the operator whose body holds each
    substitution placeholder, and the count of operators. Text that already
    has no bodies is read with ``has_bodies=False``. Lines are read once, as
    ``strip_heredoc_bodies`` reads them.
    """
    lines = text.split("\n")
    scan_lines = lines if by_line else _hide_quoted_heredoc_operators(text).split("\n")
    marked: list[str] = []
    owners: dict[str, int] = {}
    # Delimiter, tabs stripped, body run as a script, operator number.
    open_bodies: collections.deque[tuple[str, bool, bool, int]] = collections.deque()
    count = 0
    raw_parts: list[str] = []
    scan_parts: list[str] = []
    for raw, scan_line in zip(lines, scan_lines):
        line = raw.rstrip("\r")
        if open_bodies:
            delimiter, strip_tabs, script, number = open_bodies[0]
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                open_bodies.popleft()
                continue
            if not script:
                for match in _COMMAND_SUBSTITUTION_PLACEHOLDER_RE.finditer(line):
                    owners[match.group(0)] = number
                continue
        scanned = scan_line.rstrip("\r")
        if _line_has_unquoted_continuation(scanned):
            raw_parts.append(line[:-1])
            scan_parts.append(scanned[:-1])
            continue
        logical_line = "".join([*raw_parts, line])
        operators = _heredoc_delimiters_on_line("".join([*scan_parts, scanned]))
        raw_parts, scan_parts = [], []
        pieces, copied, opened = [], 0, []
        for delimiter, strip_tabs, script, _quoted, start in operators:
            pieces += [logical_line[copied:start], f" {marker}{count} "]
            copied = start
            if has_bodies:
                opened.append((delimiter, strip_tabs, script, count))
            count += 1
        marked.append("".join([*pieces, logical_line[copied:]]))
        # The bodies of this line come before those of a script that holds it.
        open_bodies.extendleft(reversed(opened))
    marked.extend(raw_parts)
    return "\n".join(marked), owners, count


def _commands_with_directories(
    text: str, cwd: str, made: list[str], marker: str
) -> Iterator[tuple[list[str], str, int]]:
    """Yield each simple command with the directory that it starts in.

    ``mkdir`` directories are appended to ``made``, and each command comes with
    the number of entries that ``made`` has then. A copy of the directories for
    each command would cost commands times directories. Words that start with
    ``marker`` are not part of the command. The walk stops when the CPU time of
    the added reading is used up.
    """
    current: list[str] = []
    for token in [*shell_tokens(normalize_command_separators(text)), ";"]:
        if not is_shell_separator(token):
            current.append(token)
            continue
        if not current:
            continue
        if not _substitution_reading_time_left():
            return
        yield current, cwd, len(made)
        if token in {";", "&&"}:
            invocation = invocation_tokens(
                [word for word in current if not (marker and word.startswith(marker))]
            )
            made.extend(_mkdir_created_dirs_from_invocation(invocation, cwd))
            cwd = _cd_target_from_invocation(invocation, cwd) or cwd
        current = []


def _substitution_sites(
    command: str,
    *,
    seen: set[tuple],
    reading: tuple,
    by_line: bool,
    cwd: str,
    known_dirs: set[str] | frozenset[str] | None = None,
) -> Iterator[tuple[str, str, frozenset[str]]]:
    """Yield each command substitution body that the shell runs in ``command``.

    The write readers read each body as one more command, so a write is seen
    in a quoted or backtick substitution too. Each body comes with the
    directory, and the directories made by ``mkdir``, at the command that
    holds it or that opens its here-document.

    ``reading`` names the caller's reading. A body that ``seen`` already has
    for that reading is left out, so the joined readings do not multiply with
    each level of nesting.

    This reading is only added to the others, so it stops when its CPU time is
    used up. The caller reads each body while this generator waits, so that
    time counts too.
    """
    global _substitution_deferred
    if "$(" not in command and "`" not in command:
        return
    if _substitution_deferred is not None:
        _substitution_deferred = True
        return
    if not _substitution_reading_time_left():
        return
    if _heredoc_work(command) > _SUBSTITUTION_READING_HEREDOC_WORK:
        return
    with _substitution_reading():
        inherited = frozenset(known_dirs or ())
        try:
            rewritten, bodies = extract_command_substitutions(command)
        except (_SubstitutionTooDeep, RecursionError):
            return
        unplaced = dict(bodies)
        stripped = strip_heredoc_bodies(rewritten, by_line=by_line)
        marker, owners = "", {}
        if "<<" in rewritten:
            import secrets

            # Random, so that no word of the command can pass for it.
            marker = f"__heredoc_{secrets.token_hex(8)}_"
            _, owners, count = _number_here_documents(rewritten, by_line=by_line)
            marked, _, kept = _number_here_documents(
                stripped, by_line=by_line, marker=marker, has_bodies=False
            )
            # The numbers name the same operators only if none was dropped.
            if count == kept:
                stripped = marked
            else:
                marker, owners = "", {}
        # The directories at a command: its cwd, and how many of the ``mkdir``
        # directories the walk had made then.
        sites: list[tuple[str, tuple[str, int]]] = []
        at_operator: dict[int, tuple[str, int]] = {}
        made: list[str] = []
        directories = (cwd, 0)
        for words, at, count in _commands_with_directories(stripped, cwd, made, marker):
            directories = (at, count)
            for word in words:
                if marker and word.startswith(marker):
                    at_operator[int(word[len(marker):])] = directories
                    continue
                for match in _COMMAND_SUBSTITUTION_PLACEHOLDER_RE.finditer(word):
                    body = unplaced.pop(match.group(0), None)
                    if body is not None:
                        sites.append((body, directories))
        # A body in a here-document takes the directories at its operator.
        # Other bodies that are not in a word take those at the last command.
        sites.extend(
            (body, at_operator.get(owners.get(placeholder), directories))
            for placeholder, body in unplaced.items()
        )
    # The last set of directories that was built, for the next body to use.
    built, known = 0, inherited
    for body, (at, count) in sites:
        if not _substitution_reading_time_left():
            return
        with _substitution_reading():
            if count != built:
                built, known = count, inherited.union(made[:count])
            # The hash, so that ``seen`` keeps no set of directories alive.
            key = (*reading, by_line, body, at, hash(known))
            if key not in seen:
                seen.add(key)
                yield body, at, known


def bash_path_creation_targets(
    command: str,
    *,
    directories_only: bool = False,
    by_line: bool = False,
    strip_comments: bool = False,
    cwd: str = "",
    seen: set[tuple] | None = None,
) -> list[str]:
    """Return paths a command brings into existence without writing content.

    ``bash_write_operations`` models content writes and
    ``bash_copy_style_write_targets`` models ``cp``/``install``/``mv``. Neither
    reports a bare ``mkdir`` or ``touch``, whose created path is the whole
    point for a guard that owns *where a directory may exist* rather than what
    lands inside it.
    """
    seen = set() if seen is None else seen
    if strip_comments:
        command = strip_shell_comments(command)
    targets: list[str] = []
    if not strip_comments and "#" in command:
        stripped = strip_shell_comments(command)
        if stripped != command:
            targets.extend(
                bash_path_creation_targets(
                    stripped,
                    directories_only=directories_only,
                    by_line=by_line,
                    strip_comments=True,
                    cwd=cwd,
                    seen=seen,
                )
            )
    if not by_line and by_line_reading_differs(command):
        targets.extend(
            bash_path_creation_targets(
                command,
                directories_only=directories_only,
                by_line=True,
                strip_comments=strip_comments,
                cwd=cwd,
                seen=seen,
            )
        )
    for body, body_cwd, _known in _substitution_sites(
        command,
        seen=seen,
        reading=(directories_only, strip_comments),
        by_line=by_line,
        cwd=cwd,
    ):
        targets.extend(
            bash_path_creation_targets(
                body,
                directories_only=directories_only,
                by_line=by_line,
                strip_comments=strip_comments,
                cwd=body_cwd,
                seen=seen,
            )
        )
    current: list[str] = []

    def flush(separator: str | None) -> None:
        nonlocal current, cwd
        if not current:
            return
        invocation = invocation_tokens(current)
        targets.extend(_mkdir_created_dirs_from_invocation(invocation, cwd))
        if not directories_only:
            targets.extend(_touch_targets_from_invocation(invocation, cwd))
        payload = nested_shell_payload(invocation)
        if payload:
            targets.extend(
                bash_path_creation_targets(
                    payload,
                    directories_only=directories_only,
                    by_line=by_line,
                    strip_comments=strip_comments,
                    seen=seen,
                )
            )
        if separator in {";", "&&"}:
            cwd = _cd_target_from_invocation(invocation, cwd) or cwd
        current = []

    text = strip_heredoc_bodies(command, by_line=by_line)
    for token in shell_tokens(normalize_command_separators(text)):
        if is_shell_separator(token):
            flush(token)
            continue
        current.append(token)
    flush(None)
    return targets


def bash_copy_style_write_targets(
    command: str,
    *,
    non_regular_source_root: Path | None = None,
    by_line: bool = False,
    strip_comments: bool = False,
    cwd: str = "",
    known_dirs: set[str] | None = None,
    seen: set[tuple] | None = None,
) -> list[str]:
    known_dirs = set(known_dirs or ())
    seen = set() if seen is None else seen
    if strip_comments:
        command = strip_shell_comments(command)
    targets: list[str] = []
    if not strip_comments and "#" in command:
        stripped = strip_shell_comments(command)
        if stripped != command:
            targets.extend(
                bash_copy_style_write_targets(
                    stripped,
                    non_regular_source_root=non_regular_source_root,
                    by_line=by_line,
                    strip_comments=True,
                    cwd=cwd,
                    known_dirs=known_dirs,
                    seen=seen,
                )
            )
    if not by_line and by_line_reading_differs(command):
        targets.extend(
            bash_copy_style_write_targets(
                command,
                non_regular_source_root=non_regular_source_root,
                by_line=True,
                strip_comments=strip_comments,
                cwd=cwd,
                known_dirs=known_dirs,
                seen=seen,
            )
        )
    for body, body_cwd, body_known_dirs in _substitution_sites(
        command,
        seen=seen,
        reading=(strip_comments,),
        by_line=by_line,
        cwd=cwd,
        known_dirs=known_dirs,
    ):
        targets.extend(
            bash_copy_style_write_targets(
                body,
                non_regular_source_root=non_regular_source_root,
                by_line=by_line,
                strip_comments=strip_comments,
                cwd=body_cwd,
                known_dirs=body_known_dirs,
                seen=seen,
            )
        )
    current: list[str] = []

    def flush(separator: str | None) -> None:
        nonlocal current, cwd
        if not current:
            return
        invocation = invocation_tokens(current)
        targets.extend(
            _copy_style_targets_from_invocation(
                invocation,
                cwd=cwd,
                known_dirs=known_dirs,
                non_regular_source_root=non_regular_source_root,
            )
        )
        payload = nested_shell_payload(invocation)
        if payload:
            targets.extend(
                bash_copy_style_write_targets(
                    payload,
                    non_regular_source_root=non_regular_source_root,
                    by_line=by_line,
                    strip_comments=strip_comments,
                    seen=seen,
                )
            )
        if separator in {";", "&&"}:
            known_dirs.update(_mkdir_created_dirs_from_invocation(invocation, cwd))
            cwd = _cd_target_from_invocation(invocation, cwd) or cwd
        current = []

    text = strip_heredoc_bodies(command, by_line=by_line)
    for token in shell_tokens(normalize_command_separators(text)):
        if is_shell_separator(token):
            flush(token)
            continue
        current.append(token)
    flush(None)
    return targets


def _tokens_without_redirections(tokens: list[str]) -> list[str]:
    kept: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if _REDIRECT_TOKEN_RE.match(token):
            index += 2 if _redirect_consumes_next(token) else 1
            continue
        kept.append(token)
        index += 1
    return kept


def _literal_stdout_from_tokens(tokens: list[str]) -> str:
    invocation = invocation_tokens(_tokens_without_redirections(tokens))
    if not invocation:
        return ""
    command = PurePosixPath(invocation[0]).name
    args = invocation[1:]
    generated_escape_re = r"\\(?:x[0-9A-Fa-f]{1,2}|[0-7]{1,3}|u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8})"
    if command == "echo":
        expands_backslash = False
        while args and re.fullmatch(r"-[neE]+", args[0]):
            for flag in args[0][1:]:
                if flag == "e":
                    expands_backslash = True
                elif flag == "E":
                    expands_backslash = False
            args = args[1:]
        content = " ".join(args)
        if expands_backslash and re.search(generated_escape_re, content):
            return ""
        return "" if re.search(r"[$`]", content) else content
    if command == "printf":
        # Do not approximate printf formatting. Multi-argument printf output is
        # opaque to this parser, so protected writes fail closed instead of
        # scanning a string that differs from the shell's real output.
        if len(args) == 1:
            return "" if re.search(rf"[$`]|{generated_escape_re}", args[0]) else args[0]
        return ""
    return ""


def _record_literal_bash_writes(
    command: str, by_line: bool = False, cwd: str = ""
) -> list[tuple[str, str]]:
    writes: list[tuple[str, str]] = []
    current: list[str] = []
    piped_content: str | None = None

    def flush(separator: str | None) -> None:
        nonlocal current, piped_content, cwd
        if not current:
            piped_content = None if separator != "|" else piped_content
            return
        if any(token in {"<<", "<<-"} or token.startswith(("<<", "<<-")) for token in current):
            if separator in {";", "&&"}:
                invocation = invocation_tokens(current)
                cwd = _cd_target_from_invocation(invocation, cwd) or cwd
            current = []
            piped_content = None if separator != "|" else piped_content
            return
        targets = bash_write_targets_from_tokens(current)
        opaque_targets = _opaque_output_redirect_targets(current)
        content = _literal_stdout_from_tokens(current)
        if targets:
            payload = content or piped_content or ""
            writes.extend((_resolve_bash_path(target, cwd), payload) for target in targets)
        if opaque_targets:
            writes.extend((_resolve_bash_path(target, cwd), "") for target in opaque_targets)
        if separator in {";", "&&"}:
            invocation = invocation_tokens(current)
            cwd = _cd_target_from_invocation(invocation, cwd) or cwd
        piped_content = content if separator == "|" else None
        current = []

    text = strip_heredoc_bodies(command, by_line=by_line)
    for token in shell_tokens(normalize_command_separators(text)):
        if is_shell_separator(token):
            flush(token)
            continue
        current.append(token)
    flush(None)
    return writes


def _record_heredoc_bash_writes(command: str, depth: int) -> list[tuple[str, str]]:
    if "<<" not in command:
        return []
    writes: list[tuple[str, str]] = []
    lines = command.split("\n")
    pending: list[tuple[str, bool, bool, bool, list[str], list[str], list[str]]] = []
    logical_scan_parts: list[str] = []

    def inspected_heredoc_content(
        body_text: str, *, preserve_body: bool, delimiter_quoted: bool
    ) -> str:
        if preserve_body:
            return ""
        if not delimiter_quoted and re.search(r"[$`]", body_text):
            return ""
        return body_text

    for raw in lines:
        line = raw.rstrip("\r")
        if pending:
            (
                delimiter,
                strip_tabs,
                preserve_body,
                delimiter_quoted,
                targets,
                opaque_targets,
                body,
            ) = pending[0]
            candidate = line.lstrip("\t") if strip_tabs else line
            if candidate == delimiter:
                body_text = "\n".join(body)
                if preserve_body:
                    writes.extend(_bash_write_operations(body_text, depth=depth + 1))
                inspected_content = inspected_heredoc_content(
                    body_text,
                    preserve_body=preserve_body,
                    delimiter_quoted=delimiter_quoted,
                )
                for target in targets:
                    writes.append((target, inspected_content))
                for target in opaque_targets:
                    writes.append((target, ""))
                pending.pop(0)
            else:
                body.append(raw)
            continue

        if _line_has_unquoted_continuation(line):
            logical_scan_parts.append(line[:-1])
            continue

        logical_scan_parts.append(line)
        logical_line = "".join(logical_scan_parts)
        for (
            delimiter,
            strip_tabs,
            preserve_body,
            delimiter_quoted,
            op_start,
        ) in _heredoc_delimiters_on_line(logical_line):
            tokens = _simple_command_spanning(logical_line, op_start)
            targets = bash_write_targets_from_tokens(tokens)
            opaque_targets = _opaque_output_redirect_targets(tokens)
            pending.append(
                (
                    delimiter,
                    strip_tabs,
                    preserve_body,
                    delimiter_quoted,
                    targets,
                    opaque_targets,
                    [],
                )
            )
        logical_scan_parts = []
    for (
        _delimiter,
        _strip_tabs,
        preserve_body,
        delimiter_quoted,
        targets,
        opaque_targets,
        body,
    ) in pending:
        body_text = "\n".join(body)
        if preserve_body:
            writes.extend(_bash_write_operations(body_text, depth=depth + 1))
        inspected_content = inspected_heredoc_content(
            body_text,
            preserve_body=preserve_body,
            delimiter_quoted=delimiter_quoted,
        )
        for target in targets:
            writes.append((target, inspected_content))
        for target in opaque_targets:
            writes.append((target, ""))
    return writes


def _bash_write_operations(
    command: str,
    *,
    depth: int = 0,
    max_depth: int = 5,
    by_line: bool = False,
    strip_comments: bool = False,
    cwd: str = "",
    seen: set[tuple] | None = None,
) -> list[tuple[str, str]]:
    if depth > max_depth:
        return []
    seen = set() if seen is None else seen
    if strip_comments:
        command = strip_shell_comments(command)
    writes: list[tuple[str, str]] = []
    if not strip_comments and "#" in command:
        stripped = strip_shell_comments(command)
        if stripped != command:
            writes.extend(
                _bash_write_operations(
                    stripped,
                    depth=depth,
                    by_line=by_line,
                    strip_comments=True,
                    cwd=cwd,
                    seen=seen,
                )
            )
    scan_text = command
    if not by_line and by_line_reading_differs(command):
        writes.extend(
            _bash_write_operations(
                command,
                depth=depth,
                by_line=True,
                strip_comments=strip_comments,
                cwd=cwd,
                seen=seen,
            )
        )
        scan_text = _hide_quoted_heredoc_operators(command)
    for body, body_cwd, _known in _substitution_sites(
        command,
        seen=seen,
        reading=(depth, strip_comments),
        by_line=by_line,
        cwd=cwd,
    ):
        writes.extend(
            _bash_write_operations(
                body,
                depth=depth,
                by_line=by_line,
                strip_comments=strip_comments,
                cwd=body_cwd,
                seen=seen,
            )
        )
    writes.extend(_record_heredoc_bash_writes(scan_text, depth))
    writes.extend(_record_literal_bash_writes(command, by_line, cwd))
    text = _strip_heredocs_for_parse(command, True, by_line)
    for tokens in _split_simple_commands(text):
        payload = nested_shell_payload(invocation_tokens(tokens))
        if payload:
            writes.extend(
                _bash_write_operations(
                    payload,
                    depth=depth + 1,
                    by_line=by_line,
                    strip_comments=strip_comments,
                    seen=seen,
                )
            )
    return writes


def bash_write_operations(command: str) -> list[tuple[str, str]]:
    """Best-effort ``(path, content)`` pairs for Bash-authored file writes."""
    return _bash_write_operations(command)


def normalize_pathish(token: str) -> str:
    normalized = token
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def token_matches_declared(actual: str, declared: str, *, command_position: bool) -> bool:
    if actual == declared:
        return True
    if command_position and PurePosixPath(actual).name == declared:
        return True
    if "/" in declared:
        expected = normalize_pathish(declared)
        observed = normalize_pathish(actual)
        return observed == expected or observed.endswith(f"/{expected}")
    return False


def invocation_matches_declared(actual_tokens: list[str], declared_tokens: list[str]) -> bool:
    if len(actual_tokens) < len(declared_tokens):
        return False
    for index, declared in enumerate(declared_tokens):
        if not token_matches_declared(
            actual_tokens[index], declared, command_position=(index == 0)
        ):
            return False
    return True


def command_matches_validation(actual: str, declared: str) -> bool:
    """True when a Bash command invokes a declared validation command.

    The check is intentionally shell-segment based, not substring based. A
    command that merely prints or mentions `bash scripts/ci/all.sh` must not
    satisfy the finish-line gate. Known wrappers such as
    `agent-run exec -- bash scripts/ci/all.sh` are unwrapped before matching,
    and here-doc bodies are stripped so a validation command that only appears
    as data fed to another command (e.g. `cat <<EOF ... EOF`) is not credited.

    This is a best-effort static matcher: it cannot evaluate runtime control
    flow, so a validation command inside an uncalled function body or a
    not-taken `if`/loop branch may still be credited. The finish-line gate is
    the agent's own workflow guardrail and is intentionally waivable
    (`AGENT_RUNTIME_VALIDATION_WAIVER`), so this residual is acceptable.
    """
    if not actual or not declared:
        return False
    declared_invocations = [
        invocation_tokens(command)
        for command in simple_commands(declared.strip(), strip_heredocs=True)
    ]
    if not declared_invocations or any(not command for command in declared_invocations):
        return False
    actual_invocations = [
        invocation_tokens(command)
        for command in simple_commands(actual, strip_heredocs=True)
        if command
    ]
    return all(
        any(
            invocation_matches_declared(actual_tokens, declared_tokens)
            for actual_tokens in actual_invocations
        )
        for declared_tokens in declared_invocations
    )


def touch_marker(path: str) -> bool:
    """Atomically create/refresh an empty marker without following a final symlink."""
    import tempfile

    temporary = ""
    try:
        directory = os.path.dirname(path)
        os.makedirs(directory, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{os.path.basename(path)}.",
            suffix=".tmp",
            dir=directory,
        )
        os.close(descriptor)
        os.replace(temporary, path)
        return True
    except OSError:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        return False


# --- agent artifact routing ------------------------------------------------
#
# `agent-out` is the CLI that allocates a per-project run directory outside the
# checkout. It is not a directory name. Agents that read the routing rule as a
# directory hand-build `./agent-out/<topic>` in the checkout, or an `agent-out/`
# tree under the state or home root, which leaks artifacts into checkouts and
# splits the artifact tree across roots (sympoies/agent-runtime-kit#90).
#
# Repo-local `.cache/` picks up the same spillover. `.cache/agent-validation/`
# is the declared validation marker root and stays allowed;
# everything else under a checkout's `.cache/` is scratch that belongs on the
# allocated route.
#
# This lives here rather than in its own handler because a dispatch group has a
# hard executable-capability budget, and the Bash group was already at it. It is
# carried by `portable-paths-scan`, whose posture (closed/warn/locked) and
# domain (path policy) both match.

ARTIFACT_FORBIDDEN_SEGMENT = "agent-out"
ARTIFACT_CACHE_SEGMENT = ".cache"
ARTIFACT_CACHE_MARKER_SEGMENT = "agent-validation"

_ARTIFACT_ALLOCATION_ROUTE = """Allocate one, then write inside the path it prints:
  agent-out project --topic <topic> --mkdir --format json
  -> result.path, under the product state home's out/projects/<slug>/<run-id>/

Do not hand-build that path and never create an `agent-out` directory:
`agent-out` is the command that owns the path, not the directory name.
Owner: core/policies/files-hooks-validation.md"""

ARTIFACT_AGENT_OUT_REASON = f"""[agent-artifact-routing] Blocked write to an `agent-out` directory: {{path}}
Agent artifacts must live outside the checkout, in an allocated run directory.

{_ARTIFACT_ALLOCATION_ROUTE}"""

ARTIFACT_CACHE_REASON = f"""[agent-artifact-routing] Blocked scratch write to repo-local `.cache/`: {{path}}
Only `.cache/agent-validation/` is repo-local by design; it holds the
validation marker declared in VALIDATION.toml. Other scratch
belongs on the allocated artifact route.

{_ARTIFACT_ALLOCATION_ROUTE}"""


def artifact_candidate_paths(payload: Mapping[str, Any]) -> list[str]:
    paths = file_paths_from_payload(payload)
    # `file_paths_from_payload` does not model `notebook_path`, and NotebookEdit
    # is a registered matcher. Sibling handlers read the key locally too.
    notebook_path = tool_input_dict(payload).get("notebook_path")
    if isinstance(notebook_path, str) and notebook_path:
        paths.append(notebook_path)
    if str(payload.get("tool_name", "")) == "Bash":
        command = command_from(payload)
        paths.extend(path for path, _content in bash_write_operations(command))
        paths.extend(bash_copy_style_write_targets(command))
        # A guard that owns *where a directory may exist* must see the commands
        # that bring one into existence, not only those that write into it.
        paths.extend(bash_path_creation_targets(command))
    return paths


def artifact_normalized(path: str, workdir: Path) -> Path:
    expanded = os.path.expanduser(path.replace("\\", "/"))
    candidate = Path(expanded)
    if not candidate.is_absolute():
        candidate = workdir / candidate
    return Path(os.path.normpath(str(candidate)))


def artifact_physical(path: Path) -> Path:
    """Resolve existing components, leaving a not-yet-created tail intact.

    Two distinct reasons, not only symlinked aliases into the guarded tree:
    `git rev-parse --show-toplevel` reports the physical root, while the
    command context reports the logical workdir, so a checkout reached through
    a symlink would make the `.cache` comparison fail to relate two spellings
    of the same directory and silently stop enforcing.
    """
    try:
        return Path(os.path.realpath(str(path)))
    except OSError:
        return path


def is_agent_out_path(path: Path) -> bool:
    return ARTIFACT_FORBIDDEN_SEGMENT in path.parts


def tracked_artifact_source(
    named: Path, target: Path, repo_root: Path, *, allow_untracked: bool = True,
) -> bool:
    """Allow regular source files in tracked directories, never scratch or aliases."""
    try:
        relative = target.relative_to(repo_root)
    except ValueError:
        return False
    if not relative.parts or relative.parts[0] in {
        ARTIFACT_FORBIDDEN_SEGMENT, ARTIFACT_CACHE_SEGMENT
    }:
        return False
    try:
        if named.is_symlink() or (target.exists() and not target.is_file()):
            return False
    except PermissionError:
        return False
    # Git reports a physical root. Preserve the same relative spelling when
    # system ancestors resolve differently, while rejecting aliases inside it.
    # Choose the outermost root spelling: an internal alias pointing back to
    # the root must remain part of the relative path rather than hide itself.
    lexical_root = next(
        (parent for parent in reversed(named.parents)
         if artifact_physical(parent) == repo_root),
        None,
    )
    if lexical_root is None or named.relative_to(lexical_root) != relative:
        return False
    try:
        tracked = subprocess.run(
            ["git", "--literal-pathspecs", "ls-files", "--stage", "-z", "--",
             relative.as_posix()],
            cwd=repo_root, capture_output=True, check=False,
        )
    except (OSError, ValueError):
        return False
    entries = tracked.stdout.split(b"\0")
    if tracked.returncode != 0 or entries[-1]:
        return False
    metadata, separator, filename = entries[0].partition(b"\t")
    fields = metadata.split()
    if (
        len(entries) == 2 and separator
        and filename == os.fsencode(relative.as_posix())
        and len(fields) == 3 and fields[0] in {b"100644", b"100755"}
        and fields[2] == b"0"
    ):
        try:
            return target.is_file()
        except PermissionError:
            return False
    # An untracked source file needs an existing parent with a tracked regular
    # sibling. Repository membership alone must not authorize a scratch tree.
    try:
        if not allow_untracked or entries != [b""] or not target.parent.is_dir():
            return False
    except PermissionError:
        return False
    if any(character in relative.as_posix() for character in "*?["):
        return False
    try:
        ignored = subprocess.run(
            ["git", "check-ignore", "--quiet", "--", relative.as_posix()],
            cwd=repo_root, capture_output=True, check=False,
        )
        if ignored.returncode != 1:
            return False
        siblings = subprocess.run(
            ["git", "--literal-pathspecs", "ls-files", "--stage", "-z", "--",
             relative.parent.as_posix() + "/"],
            cwd=repo_root, capture_output=True, check=False,
        )
    except (OSError, ValueError):
        return False
    if siblings.returncode != 0:
        return False
    for entry in siblings.stdout.split(b"\0"):
        metadata, separator, filename = entry.partition(b"\t")
        fields = metadata.split()
        if (separator and len(fields) == 3
                and fields[0] in {b"100644", b"100755"} and fields[2] == b"0"
                and Path(os.fsdecode(filename)).parent == relative.parent):
            return True
    return False


def repo_local_cache_scratch(path: Path, repo_root: Path | None) -> bool:
    """True for a checkout's `.cache/` write outside the marker subtree.

    The XDG cache is not a checkout, so the rule is scoped to the repository
    root rather than matching a bare `.cache` segment anywhere.
    """
    if repo_root is None:
        return False
    cache_root = repo_root / ARTIFACT_CACHE_SEGMENT
    try:
        relative = path.relative_to(cache_root)
    except ValueError:
        return False
    if not relative.parts:
        # The container itself, not scratch inside it. The sanctioned marker
        # lives under it, so blocking its creation while allowing its child is
        # incoherent.
        return False
    return relative.parts[:1] != (ARTIFACT_CACHE_MARKER_SEGMENT,)


def artifact_routing_block_reason(payload: Mapping[str, Any]) -> str | None:
    """Return the block reason for a misrouted artifact write, else None."""
    paths = artifact_candidate_paths(payload)
    if not paths:
        return None

    workdir = effective_workdir(payload)
    # Each candidate is judged in both spellings: the lexical path the command
    # named, and the physical path it actually reaches. A symlinked alias
    # resolves into the guarded tree only in the latter.
    lexical = [artifact_normalized(path, workdir) for path in paths]
    # Resolve the original spelling: collapsing `..` first changes its meaning
    # when the preceding component is a symlink.
    resolved = [
        artifact_physical(workdir / os.path.expanduser(path.replace("\\", "/")))
        for path in paths
    ]

    # Git source may itself contain an agent-out component. Resolve its index
    # only for guarded candidates; ordinary writes keep the no-Git fast path.
    if not any(
        is_agent_out_path(path) or ARTIFACT_CACHE_SEGMENT in path.parts
        for path in (*lexical, *resolved)
    ):
        return None

    toplevel = git_toplevel(str(workdir))
    repo_root = artifact_physical(Path(toplevel)) if toplevel else None
    # Prospective files need regular copy/move inputs; mkdir and directory or
    # unproven copy effects cannot borrow a parent's tracked-source proof.
    non_regular_targets = {
        artifact_normalized(path, workdir)
        for path in (
            *bash_path_creation_targets(command_from(payload), directories_only=True),
            *bash_copy_style_write_targets(
                command_from(payload), non_regular_source_root=workdir),
        )
    } if str(payload.get("tool_name", "")) == "Bash" else set()
    for named, target in zip(lexical, resolved):
        if is_agent_out_path(named) or is_agent_out_path(target):
            if (repo_root is not None and tracked_artifact_source(
                    named, target, repo_root,
                    allow_untracked=named not in non_regular_targets)):
                continue
            return ARTIFACT_AGENT_OUT_REASON.format(path=named)
    for path in resolved:
        if repo_local_cache_scratch(path, repo_root):
            return ARTIFACT_CACHE_REASON.format(path=path)

    return None


RAW_DELETION_VERBS = frozenset({"rm", "unlink", "shred"})
FIND_EXEC_END = "__agent_runtime_find_exec_end__"


def raw_deletion_arguments(invocation: list[str]) -> list[str] | None:
    """Resolve operands of supported deletion patterns, not arbitrary programs."""
    if not invocation:
        return None
    executable = os.path.basename(invocation[0])
    if executable in RAW_DELETION_VERBS:
        return [argument for argument in invocation[1:] if not argument.startswith("-")]
    if executable != "find":
        return None
    arguments = invocation[1:]
    paths: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument in {"-H", "-L", "-P", "--"} or argument.startswith("-O"):
            index += 1
        elif argument == "-D":
            index += 2
        elif argument == "-f" and index + 1 < len(arguments):
            paths.append(arguments[index + 1])
            index += 2
        elif argument.startswith("-") or argument in {"!", "(", "__find_expression_open__"}:
            break
        else:
            paths.append(argument)
            index += 1
    destructive = False
    deletes_search_results = False
    extra_targets: list[str] = []
    # Predicate operands and exec payloads are data: a name or echo argument
    # equal to -delete must not become a deletion action.
    predicates_with_value = {
        "-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename",
        "-regex", "-iregex", "-lname", "-ilname", "-type", "-xtype",
        "-user", "-group", "-uid", "-gid", "-inum", "-links", "-perm",
        "-size", "-amin", "-atime", "-cmin", "-ctime", "-mmin", "-mtime",
        "-newer", "-anewer", "-cnewer", "-newermt", "-maxdepth", "-mindepth",
        "-regextype", "-printf", "-fprint", "-fprint0", "-fls",
    }
    while index < len(arguments):
        argument = arguments[index]
        if argument == "-delete":
            destructive = True
            deletes_search_results = True
        elif argument in {"-exec", "-execdir", "-ok", "-okdir"}:
            end = index + 1
            while end < len(arguments) and arguments[end] not in {"+", FIND_EXEC_END}:
                end += 1
            payload = invocation_tokens(arguments[index + 1:end])
            if payload and os.path.basename(payload[0]) in RAW_DELETION_VERBS:
                destructive = True
                for target in raw_deletion_arguments(payload) or []:
                    if "{}" in target:
                        deletes_search_results = True
                        continue  # The search roots bound substituted find results.
                    if argument in {"-execdir", "-okdir"} and not Path(target).is_absolute():
                        target = "$unresolved_find_directory"
                    extra_targets.append(target)
            index = end
        elif argument == "-fprintf":
            index += 2
        elif argument in predicates_with_value:
            index += 1
        index += 1
    if not destructive:
        return None
    return ((paths or ["."]) if deletes_search_results else []) + extra_targets
