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
    command_from,
    emit_block,
    extract_command_substitutions,
    invocation_tokens,
    nested_shell_payload,
    read_payload,
    scoped_simple_commands_with_nested_shells,
)

BLOCK_REASON = (
    "Unsafe tmux cleanup refused. Use crates/agent-session/scripts/tmux_probe.py "
    "in nils-cli for a private probe. Server cleanup requires an explicit "
    "non-default -L or -S selector. Process-pattern termination of tmux is forbidden."
)
# Preserve tmux's own command separator through the shell tokenizer.
SEPARATOR = "__tmux_command_separator__"
CLEANUP = {"kill-server"[:n] for n in range(len("kill-se"), len("kill-server") + 1)}
PROCESS_NAME = re.compile(r"(?<![\w-])tmux(?![\w-])", re.I)


def unresolved(word: str) -> bool:
    return isinstance(word, UnreadableWord) or any(c in word for c in "$`*?[]{}~")


def unsafe_server(args: list[str]) -> bool:
    """Only global options can select the server for this tmux command list."""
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


def unwrap(words: list[str]) -> list[str]:
    invocation = invocation_tokens(words)
    while invocation and os.path.basename(invocation[0]) in {"timeout", "setsid", "stdbuf"}:
        # Skip launcher flags and the timeout duration up to its executable.
        index = 1
        while index < len(invocation) and invocation[index].startswith("-"):
            option = invocation[index]
            index += 2 if option in {"-s", "-k", "--signal", "--kill-after", "-i", "-o", "-e"} else 1
            if option == "--":
                break
        if os.path.basename(invocation[0]) == "timeout":
            index += 1
        invocation = invocation_tokens(invocation[index:])
    return invocation


def classify(
    source: str, depth: int = 0, inherited: frozenset[str] = frozenset()
) -> tuple[bool, bool]:
    """Return (unsafe cleanup, produces tmux process matches) for one shell."""
    if depth > 32:
        return True, False
    rewritten, bodies = extract_command_substitutions(source, drop_comments=True)
    matches = set(inherited)
    for placeholder, body in bodies.items():
        unsafe, produces = classify(body, depth + 1, inherited)
        if unsafe:
            return True, False
        if produces:
            matches.add(placeholder)

    rewritten = rewritten.replace(r"\;", SEPARATOR).replace("';'", SEPARATOR).replace('";"', SEPARATOR)
    nested = {}
    produces = False
    # The plain reading retains pipeline links. The redirection reading
    # removes filenames and operators that would otherwise look like argv.
    for drop in (False, True) if "|" in rewritten else (True,):
        streams = {}
        for words, _ in scoped_simple_commands_with_nested_shells(
            rewritten, strict=True, drop_redirections=drop, max_depth=0
        ):
            invocation = unwrap(words)
            if not invocation:
                continue
            name = os.path.basename(invocation[0])
            args = invocation[1:]
            if name == "tmux" and unsafe_server(args):
                return True, False
            payload = nested_shell_payload(invocation)
            if name == "su" and "-c" in args:
                at = args.index("-c") + 1
                if at < len(args):
                    payload = args[at]
            nested_match = False
            if payload:
                # An outer double-quoted shell string consumes the backslash
                # before a dollar or backtick. Also carry substitutions that
                # were already expanded in the outer shell into this reading.
                received = re.sub(r"\\([$`])", r"\1", payload)
                if received not in nested:
                    nested[received] = classify(received, depth + 1, frozenset(matches))
                unsafe, nested_match = nested[received]
                if unsafe:
                    return True, False

            listing, matched = streams.get(id(words), (False, False))
            listing |= name in {"ps", "pgrep", "pidof"}
            target = any(names_tmux(word) for word in args)
            substituted = any(key in word for word in args for key in matches)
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
    if "k" in command and classify(command)[0]:
        emit_block(BLOCK_REASON)
    return ALLOW


if __name__ == "__main__":
    sys.exit(main())
