#!/usr/bin/env python3
"""Refuse ambiguous tmux server cleanup and process-pattern termination."""
from __future__ import annotations

import os.path
import re
import sys

sys.dont_write_bytecode = True

from hook_common import (
    ALLOW,
    XARGS_INPUT_TOKEN,
    UnreadableWord,
    _invocation_start_index,
    command_from,
    emit_block,
    extract_command_substitutions,
    invocation_tokens,
    is_assignment,
    launcher_candidates,
    read_payload,
    scoped_simple_commands_with_nested_shells,
    shell_sources,
    strict_guard_readings,
    strip_heredoc_bodies,
)

BLOCK_REASON = (
    "Unsafe tmux cleanup refused. Use crates/agent-session/scripts/tmux_probe.py "
    "in nils-cli for a private probe. Server cleanup requires an explicit "
    "non-default -L or -S selector. Process-pattern termination of tmux is forbidden."
)
# Preserve tmux's own command separator through the shell tokenizer.
SEPARATOR = "__tmux_command_separator__"
CLEANUP = {"kill-server"[:n] for n in range(len("kill-se"), len("kill-server") + 1)}
PROCESS_NAME = re.compile(r"(?<![\w-])tmux(?:-[0-9]+)?(?![\w-])", re.I)


def unresolved(word: str) -> bool:
    return isinstance(word, UnreadableWord) or any(c in word for c in "$`*?[]{}~")


def unsafe_server(args: list[str]) -> bool:
    """Only global options can select the server for this tmux command list."""
    # A command separator can also end a tmux argument, as in ls\;.
    expanded = []
    for word in args:
        if word.endswith(";"):
            expanded.extend((word[:-1], SEPARATOR))
        else:
            expanded.append(word)
    args = expanded
    if CLEANUP.isdisjoint(args):
        return False
    selectors = []
    index = 0
    while index < len(args):
        word = args[index]
        if unresolved(word):
            return True
        if not word.startswith("-"):
            break
        index += 1
        if word == "--":
            break
        # In a cluster the first option taking a value owns the entire suffix.
        for at, flag in enumerate(word[1:], 2):
            if flag not in "cfLST":
                continue
            value = word[at:]
            if not value:
                if index >= len(args) or args[index] in CLEANUP:
                    return True
                value = args[index]
                index += 1
            if unresolved(value):
                return True
            if flag in "LS":
                selectors.append(value)
            break
    if not any(
        args[i] in CLEANUP and (i == index or args[i - 1] == SEPARATOR)
        for i in range(index, len(args))
    ):
        return False
    return (
        len(selectors) != 1
        or not selectors[0].strip()
        or os.path.basename(os.path.normpath(selectors[0])) == "default"
    )


def names_tmux(word: str) -> bool:
    # Recognize the common self-excluding grep spelling, without running a
    # supplied regular expression.
    return bool(PROCESS_NAME.search(re.sub(r"\[([tmux])\]", r"\1", word)))


def references_match(word: str, matches: set[str]) -> bool:
    """Match a substitution placeholder or a whole shell variable name."""
    return any(
        token in matches or token[1:].strip("{}") in matches
        for token in re.findall(r"\$(?:\[\w+\]|\{\w+\}|\w+)", word)
    )


# Executables to consider behind an opaque launcher in addition to shells.
TARGETS = {"tmux", "kill", "pkill", "killall", "trap", "ps", "pidof", "pgrep"}


def action_sources(invocation: list[str]) -> list[str]:
    if os.path.basename(invocation[0]) != "trap":
        return shell_sources(invocation)
    args = invocation[2:] if invocation[1:2] == ["--"] else invocation[1:]
    return [] if args[:1] in (["-l"], ["-p"], ["-"]) else args[:1]


def classify(
    source: str, depth: int = 0, inherited: frozenset[str] = frozenset()
) -> tuple[bool, bool]:
    """Return (unsafe cleanup, produces tmux process matches) for one shell."""
    if depth > 32:
        return True, False
    if "<<" in source:
        # Remote stdin runs in its own shell, with no local PID bindings.
        scripts: list[list[str]] = []
        for by_line in (False, True):
            strip_heredoc_bodies(source, by_line=by_line, ssh_scripts=scripts)
        for script in dict.fromkeys("\n".join(body) for body in scripts):
            if classify(script, depth + 1)[0]:
                return True, False
    # A process substitution on stdin feeds the same consumer as a list
    # of substituted arguments. Keep it attached while parsing its body.
    source = re.sub(r"<[ \t]*<\(", " $(", source)
    rewritten, bodies = extract_command_substitutions(source, drop_comments=True)
    substitutions = set(inherited)
    for placeholder, body in bodies.items():
        unsafe, produces = classify(body, depth + 1, inherited)
        if unsafe:
            return True, False
        if produces:
            substitutions.add(placeholder)

    rewritten = rewritten.replace(r"\;", " " + SEPARATOR).replace("';'", SEPARATOR).replace('";"', SEPARATOR)
    nested = {}
    produces = False
    # The plain reading retains pipeline links. The redirection reading
    # removes filenames and operators that would otherwise look like argv.
    for drop in (False, True) if "|" in rewritten else (True,):
        streams = {}
        matches = set(substitutions)
        for words, _ in scoped_simple_commands_with_nested_shells(
            rewritten, strict=True, drop_redirections=drop, max_depth=0
        ):
            # Track bindings before the executable, including assignment-only
            # commands. A later assignment may be on a branch that never runs.
            for word in words[:_invocation_start_index(words)]:
                if not is_assignment(word):
                    continue
                variable, _, value = word.partition("=")
                if references_match(value, matches):
                    matches.add(variable)
            command = invocation_tokens(words)
            if not command:
                continue
            for invocation in launcher_candidates(command, TARGETS):
                name = os.path.basename(invocation[0])
                args = invocation[1:]
                if name == "tmux" and unsafe_server(args):
                    return True, False
                listing, matched = streams.get(id(words), (False, False))
                if name == "read" and matched:
                    matches.update(arg for arg in args if arg.isidentifier())
                if name == "for" and args[1:2] == ["in"] and any(
                    references_match(word, matches) for word in args[2:]
                ):
                    matches.add(args[0])
                nested_match = False
                for payload in action_sources(invocation):
                    if not payload:
                        continue
                    # An outer double-quoted shell string consumes the backslash
                    # before a dollar or backtick. Also carry substitutions that
                    # were already expanded in the outer shell into this reading.
                    received = re.sub(r"\\([$`])", r"\1", payload)
                    inputs = frozenset(matches)
                    if matched:
                        inputs = inputs | {XARGS_INPUT_TOKEN}
                    key = received, inputs
                    if key not in nested:
                        nested[key] = classify(received, depth + 1, inputs)
                    unsafe, produces_match = nested[key]
                    nested_match |= produces_match
                    if unsafe:
                        return True, False

                listing |= name in {"ps", "pgrep", "pidof"}
                target = any(names_tmux(word) for word in args)
                if name in {"grep", "egrep", "fgrep"} and any(
                    arg == "--invert-match" or re.fullmatch(r"-[a-zA-Z]*v[a-zA-Z]*", arg)
                    for arg in args
                ):
                    target = False
                substituted = any(references_match(word, matches) for word in args)
                if name in {"pkill", "killall", "kill"} and (
                    target or substituted or (matched and XARGS_INPUT_TOKEN in args)
                ):
                    return True, False
                matched |= nested_match or substituted or (listing and target)
                downstream = getattr(words, "piped_to", None)
                if downstream is not None:
                    streams[id(downstream)] = listing, matched
                else:
                    produces |= matched
    return False, produces


def main() -> int:
    command = command_from(read_payload())
    if "k" in command and any(classify(source)[0] for source in strict_guard_readings(command)):
        emit_block(BLOCK_REASON)
    return ALLOW


if __name__ == "__main__":
    sys.exit(main())
