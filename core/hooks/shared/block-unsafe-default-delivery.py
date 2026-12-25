#!/usr/bin/env python3
"""PreToolUse hook: keep default-branch delivery on governed routes.

PR delivery remains the default. A maintainer-authorized `direct`-mode
direct-main change is authored as one signed commit on a non-default managed
worktree and is delivered through ``forge-cli repo push-default``. A separately
authorized `direct`-mode default-branch task may use
``semantic-commit default-branch`` to author one signed local-only commit in the
primary checkout. This hook blocks raw shell paths that would otherwise bypass
either contract.

This is a mechanical guardrail, not a shell sandbox. Provider branch rules and
the forge-cli expected-base/signature/read-back contract remain authoritative.

Default-branch ``merge`` and ``pull`` are classified as ref-moving effects, not
merely by the branch name. Raw invocations remain refused even with
``--ff-only`` because remote-tracking refs and local pull sources cannot prove
publication. ``git-cli sync-default`` owns the remote-bound fast-forward.

A blocked verdict names what it resolved and what failed, because an agent that
cannot see the discriminator cannot fix the invocation. Every reason leads with
``[default-delivery: blocked]`` for a proven violation or
``[default-delivery: unverified]`` for one that could not be classified — only
the second is worth restating — and names the governed surface for the operation
that was actually attempted. ``semantic-commit`` is
classified against the repository it actually commits in: ``--repo`` binds that
target outright. A bare authoring invocation after an unverified shell command
fails closed because executable resolution may have changed. A literal
checkout or staging edge into a linked worktree still requires the ordinary
branch and managed CLI checks. Raw Git still fails closed after any
shell-context change. Where the target
remains unresolvable, one command may state a reason inline as
``AGENT_RUNTIME_DEFAULT_DELIVERY_WAIVER=<reason> semantic-commit ...``; that
admits only the unresolvable class, only for the governed CLI that re-verifies
worktree, branch, expected head, staging, and signing itself, and only for the
command it is written on. A proven default-branch target never waives.
"""

from __future__ import annotations

import fnmatch
import itertools
import os
import re
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

sys.dont_write_bytecode = True

from hook_common import (
    ALLOW,
    OPAQUE_NESTED_SHELL_COMMAND,
    OPAQUE_WRAPPER_COMMAND,
    UNREADABLE_PUSH_COMMAND,
    UnreadableWord,
    command_from,
    command_context,
    emit_block,
    env_split_expanded_tokens,
    invocation_is_unresolved_nested,
    invocation_tokens,
    launcher_target_index,
    invocation_without_redirections,
    is_managed_cli_home_bin,
    is_assignment,
    nested_shell_payload,
    nested_shell_push_payload,
    opaque_invocation_candidates,
    opaque_invocation_is_literal_shell_test,
    read_payload,
    scoped_simple_commands_with_nested_shells,
    resolves_within_its_directory,
    semantic_commit_invocation_effects,
    semantic_commit_invocation_state,
)

# A refusal is only actionable if the caller can tell "this is forbidden" from
# "restate this so it can be checked", because only the second is worth retrying
# with a different command shape. These markers lead every reason so that
# distinction survives truncation and is greppable.
MARK_BLOCKED = "[default-delivery: blocked]"
MARK_UNVERIFIED = "[default-delivery: unverified]"
POLICY = (
    "Do not author or push an agent change on the default branch through a raw "
    "shell path. PR delivery is the default. When the maintainer explicitly "
    "authorized direct-main delivery in the current task, author one signed "
    "commit in a non-default managed worktree and use `forge-cli repo "
    "push-default` with the expected base and reason file. When default-branch "
    "completion was explicitly authorized instead, use the exact governed "
    "`semantic-commit default-branch` receipt flow."
)
BLOCK_REASON = f"{MARK_BLOCKED} {POLICY}"
AMBIGUOUS_PREFIX = (
    f"{MARK_UNVERIFIED} Default-branch delivery target could not be resolved safely."
)
AMBIGUOUS_REASON = f"{AMBIGUOUS_PREFIX} {POLICY}"
# Remedies name the governed surface for the operation that was actually
# attempted. Offering `forge-cli repo push-default` for a feature-branch push is
# a non-substitute: it publishes the default branch, which is not what was asked.
REMEDY_FEATURE_PUSH = (
    "To publish a branch, use `git-cli push`: it pins the destination to "
    "`refs/heads/<branch>:refs/heads/<branch>`, so `push.default`, "
    "`remote.pushDefault`, and configured push refspecs cannot move it, and it "
    "refuses the default branch. Example: `git-cli push --format json`. A raw "
    "push is classifiable only when it spells the destination out, as in "
    "`git push origin feat/topic:feat/topic`. Publishing the default branch "
    "itself is `forge-cli repo push-default`, never a raw push."
)
# Leads each refusal for syntax. A later push that is proven to target the
# default branch takes precedence, so the classifier reads on after one.
UNREADABLE_PREFIX = f"{AMBIGUOUS_PREFIX} Unreadable push syntax:"
REMEDY_UNREADABLE_PUSH = (
    "Quote a value and put its name in braces, as in `git push origin "
    "\"${SRC}:refs/heads/feat/topic\"`. Write the branch name literally, as in "
    "`git push origin HEAD:feat/topic`. Put redirections last, as in `git push "
    "origin HEAD:feat/topic >push.log 2>&1`. Or use `git-cli push`, which "
    "publishes the current branch and refuses the default branch. Publishing the "
    "default branch itself is `forge-cli repo push-default`, never a raw push."
)
REMEDY_SYNC_DEFAULT = (
    "To advance the local default branch onto a commit already on its remote, "
    "use `git-cli sync-default`. Example: `git-cli sync-default --format json`. "
    "Raw `git merge` and `git pull` cannot prove publication from local state "
    "and remain refused even with `--ff-only`."
)
REMEDY_SHELL_CONTEXT = (
    "A `cd`, `pushd`, `source`, or Git environment assignment earlier in this "
    "command line moves the Git context, so nothing after it can be classified. "
    "Run the Git command on its own with an explicit repository. Example: "
    "`git -C /absolute/path push origin feat/topic`."
)
MERGE_WORKTREE_HINT = (
    "For topic integration, use a single literal absolute target: "
    "`git -C <topic-checkout> merge --no-commit --no-ff --no-edit <sha>`. "
    "Replace <topic-checkout> with the absolute checkout path and <sha> with "
    "the verified integration commit; the target branch is still checked."
)
HEREDOC_TEXT_HINT = (
    " If that word is here-document text, quote the delimiter (`<<'EOF'`) so "
    "the body is data, or write it with a file tool."
)
# A one-shot waiver is spelled on the command it admits, never exported, so it
# cannot outlive that invocation and stays visible in the transcript. It admits
# only an unresolvable `semantic-commit` target, where the governed CLI still
# re-verifies the worktree, branch, expected head, staging, and signing.
WAIVER_ASSIGNMENT_NAME = "AGENT_RUNTIME_DEFAULT_DELIVERY_WAIVER"
# Must equal nils-cli's MIN_DELIVERY_WAIVER_LENGTH. A lower value here would
# admit a delivery whose reason the receipt then refuses to record.
MINIMUM_WAIVER_REASON_LENGTH = 12
CONTROL_CHARACTERS = frozenset(
    chr(codepoint)
    for start, stop in ((0x00, 0x20), (0x7F, 0xA0))
    for codepoint in range(start, stop)
)
WAIVER_HINT = (
    "When the target cannot be made resolvable, state a reason of at least "
    f"{MINIMUM_WAIVER_REASON_LENGTH} characters of text on this one command as "
    f"`{WAIVER_ASSIGNMENT_NAME}=<reason> semantic-commit ...`; an exported "
    "variable is not accepted, and the reason is recorded in the receipt as "
    "`data.delivery_waiver`."
)
REPO_HINT = (
    "Pass `--repo <absolute path>` when the target repository is not the tool "
    "workdir; it binds the target without depending on shell state."
)
GOVERNED_CONTEXT_EXECUTABLES = frozenset({"git", "semantic-commit"})
EXPANDED_EXECUTABLE_PATH_RE = re.compile(
    r"^(?:\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})|~[A-Za-z0-9._-]*)/"
    r"(?:[A-Za-z0-9._+@%=-]+/)*(?P<basename>[A-Za-z0-9._+@%=-]+)$"
)
DIRECTORY_EXPANSION_CHARACTERS = "$`*?[]~"
# Reserved and precommand words that can precede an assignment the shell still
# performs: `! PATH=...`, `then PATH=...`, `time PATH=...`, zsh `nocorrect`.
ASSIGNMENT_PREFIX_WORDS = frozenset(
    {
        "!", "(", "{", "builtin", "command", "coproc", "do", "elif", "else",
        "exec", "if", "noglob", "nocorrect", "then", "time", "-p", "until",
        "while",
    }
)
SHELL_ASSIGNMENT_WORD_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?="
)
GIT_OPTIONS_WITH_VALUE = frozenset(
    {"-C", "-c", "--config-env", "--exec-path", "--git-dir", "--namespace", "--work-tree"}
)
GIT_OPTIONS_WITH_VALUE_PREFIXES = (
    "--config-env=",
    "--exec-path=",
    "--git-dir=",
    "--namespace=",
    "--work-tree=",
)
GIT_REPOSITORY_CONTEXT_OPTIONS = frozenset(
    {"--git-dir", "--namespace", "--work-tree"}
)
GIT_REPOSITORY_CONTEXT_PREFIXES = (
    "--git-dir=",
    "--namespace=",
    "--work-tree=",
)
GIT_REPOSITORY_CONTEXT_FLAGS = frozenset({"--bare"})
GIT_CONFIG_ENVIRONMENT_NAMES = frozenset(
    {"HOME", "XDG_CONFIG_DIRS", "XDG_CONFIG_HOME"}
)
ENV_CONTEXT_OPTIONS = frozenset(
    {"-C", "-P", "-S", "--chdir", "--path", "--split-string"}
)
ENV_CONTEXT_OPTION_PREFIXES = (
    "--chdir=",
    "--path=",
    "--split-string=",
)
# Plumbing that publishes refs without going through `git push`, so the push
# classifier never sees its destination.
GIT_RAW_PUBLISH_COMMANDS = frozenset({"http-push", "send-pack"})
GIT_NON_DELIVERY_COMMANDS_BASELINE = frozenset(
    {
        "add",
        "am",
        "annotate",
        "apply",
        "archive",
        "bisect",
        "blame",
        "branch",
        "bundle",
        "cat-file",
        "checkout",
        "cherry",
        "cherry-pick",
        "clean",
        "clone",
        "commit",
        "config",
        "describe",
        "diff",
        "diff-files",
        "diff-index",
        "diff-tree",
        "difftool",
        "fetch",
        "for-each-ref",
        "format-patch",
        "fsck",
        "gc",
        "grep",
        "hash-object",
        "help",
        "init",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "maintenance",
        "merge",
        "merge-base",
        "mergetool",
        "mv",
        "name-rev",
        "notes",
        "pull",
        "range-diff",
        "rebase",
        "reflog",
        "remote",
        "repack",
        "replace",
        "reset",
        "restore",
        "rev-list",
        "rev-parse",
        "revert",
        "rm",
        "shortlog",
        "show",
        "show-branch",
        "show-ref",
        "sparse-checkout",
        "stash",
        "status",
        "submodule",
        "switch",
        "symbolic-ref",
        "tag",
        "update-index",
        "update-ref",
        "verify-commit",
        "verify-tag",
        "whatchanged",
        "worktree",
    }
)
SHELL_CONTEXT_COMMANDS = frozenset({".", "cd", "popd", "pushd", "source"})
SHELL_EXECUTABLE_RESOLUTION_COMMANDS = frozenset(
    {
        ".",
        "autoload",
        "rehash",
        "source",
    }
)
SHELL_PRECOMMAND_MODIFIERS = frozenset(
    {"-", "builtin", "nocorrect", "noglob"}
)
DELIVERY_PRECOMMAND_MODIFIERS = SHELL_PRECOMMAND_MODIFIERS - {"builtin"}
PROCESS_LAUNCH_WRAPPERS = frozenset(
    {
        "chrt",
        "ionice",
        "nice",
        "nsenter",
        "nohup",
        "perf",
        "prlimit",
        "setpriv",
        "setsid",
        "stdbuf",
        "strace",
        "systemd-run",
        "taskset",
        "timeout",
        "unshare",
        "watch",
    }
)
PROCESS_LAUNCH_VALUE_OPTIONS = {
    "prlimit": frozenset({"--output", "--pid", "-o", "-p"}),
    "setpriv": frozenset(
        {
            "--ambient-caps", "--apparmor-profile", "--bounding-set", "--egid",
            "--euid", "--groups", "--inh-caps", "--pdeathsig", "--regid",
            "--reuid", "--rgid", "--ruid", "--securebits", "--selinux-label",
        }
    ),
    "unshare": frozenset(
        {
            "--boottime", "--load-interp", "--map-group", "--map-groups",
            "--map-user", "--map-users", "--monotonic", "--owner",
            "--propagation", "--root", "--setgid", "--setgroups", "--setuid",
            "--wd", "-G", "-R", "-S", "-W", "-l", "-w",
        }
    ),
    "strace": frozenset(
        {
            "--columns", "--decode-fds", "--decode-pids", "--detach-on",
            "--env", "--fault", "--inject", "--output", "--signal", "--status",
            "--string-limit", "--syscall-limit", "--trace", "--trace-path",
            "--user", "-E", "-I", "-O", "-P", "-S", "-U", "-X", "-a",
            "-b", "-e", "-o", "-p", "-s", "-u",
        }
    ),
    "nsenter": frozenset(
        {"--net-socket", "--target", "--wdns", "-N", "-W", "-t"}
    ),
    "perf": frozenset(
        {
            "--cpu", "--event", "--filter", "--output", "--pid", "--repeat",
            "--tid", "-C", "-e", "-o", "-p", "-r", "-t",
        }
    ),
    "systemd-run": frozenset(
        {
            "--description", "--gid", "--nice", "--property", "--service-type",
            "--setenv", "--slice", "--uid", "--unit", "--working-directory",
            "-E", "-p", "-u",
        }
    ),
    "watch": frozenset({"--equexit", "--interval", "-n", "-q"}),
}
PROCESS_LAUNCH_FLAG_OPTIONS = {
    "prlimit": frozenset({"--help", "--noheadings", "--raw", "--verbose", "--version", "-h", "-V"}),
    "setpriv": frozenset(
        {
            "--clear-groups", "--dump", "--help", "--init-groups",
            "--keep-groups", "--no-new-privs", "--reset-env", "--version",
            "-d", "-h", "-V",
        }
    ),
    "unshare": frozenset(
        {
            "--fork", "--forward-signals", "--help", "--keep-caps",
            "--map-auto", "--map-current-user", "--map-root-user", "--map-subids",
            "--version", "-V", "-c", "-f", "-h", "-r",
        }
    ),
    "strace": frozenset(
        {
            "--failed-only", "--follow-forks", "--help", "--instruction-pointer",
            "--kill-on-exit", "--output-append-mode", "--output-separately",
            "--seccomp-bpf", "--successful-only", "--syscall-number", "--tips",
            "--version", "-A", "-C", "-DD", "-DDD", "-T", "-V", "-c",
            "-d", "-f", "-ff", "-h", "-i", "-n", "-q", "-qq", "-qqq", "-r",
            "-t", "-tt", "-ttt", "-v", "-w", "-x", "-xx", "-y", "-yy", "-z",
            "-Z",
        }
    ),
    "nsenter": frozenset(
        {
            "--all", "--env", "--help", "--join-cgroup", "--keep-caps",
            "--no-fork", "--preserve-credentials", "--user-parent", "--version",
            "-F", "-V", "-a", "-c", "-e", "-h",
        }
    ),
    "perf": frozenset(
        {
            "--all-cpus", "--append", "--help", "--no-big-num", "--no-merge",
            "--null", "--per-core", "--per-socket", "--per-thread", "--quiet",
            "--verbose", "-a", "-A", "-B", "-h", "-q", "-v",
        }
    ),
    "systemd-run": frozenset(
        {
            "--ask-password", "--collect", "--expand-environment", "--pipe",
            "--pty", "--quiet", "--same-dir", "--scope", "--send-sighup",
            "--service-type=exec", "--shell", "--slice-inherit",
            "--slice-inherit", "--user", "--wait", "-G", "-P", "-d",
            "-q", "-S", "-t",
        }
    ),
    "watch": frozenset(
        {
            "--beep", "--chgexit", "--color", "--errexit",
            "--exec", "--help", "--no-rerun", "--no-title", "--precise",
            "--version", "-b", "-C", "-c", "-e", "-g", "-h", "-p", "-r",
            "-t", "-v", "-w", "-x",
        }
    ),
}
PROCESS_LAUNCH_OPTIONAL_VALUE_OPTIONS = {
    "prlimit": frozenset(
        {
            "--as", "--core", "--cpu", "--data", "--fsize", "--locks",
            "--memlock", "--msgqueue", "--nice", "--nofile", "--nproc", "--rss",
            "--rtprio", "--rttime", "--sigpending", "--stack", "-c", "-d", "-e",
            "-f", "-i", "-l", "-m", "-n", "-q", "-r", "-s", "-t", "-u", "-v",
            "-x", "-y",
        }
    ),
    "setpriv": frozenset(),
    "unshare": frozenset(
        {
            "--cgroup", "--ipc", "--kill-child", "--mount", "--mount-binfmt",
            "--mount-proc", "--net", "--pid", "--time", "--user", "--uts", "-C",
            "-T", "-U", "-i", "-m", "-n", "-p", "-u",
        }
    ),
    "strace": frozenset({"--daemonize", "--stack-trace", "-D", "-k"}),
    "nsenter": frozenset(
        {
            "--cgroup", "--ipc", "--mount", "--net", "--pid", "--root",
            "--setgid", "--setuid", "--time", "--user", "--uts", "--wd", "-C",
            "-G", "-S", "-T", "-U", "-i", "-m", "-n", "-p", "-r", "-u", "-w",
        }
    ),
    "perf": frozenset(),
    "systemd-run": frozenset(),
    "watch": frozenset({"--differences", "-d"}),
}
PROCESS_LAUNCH_REPOSITORY_CONTEXT_OPTIONS = {
    "nsenter": frozenset(
        {
            "--all", "--env", "--mount", "--root", "--wd", "--wdns",
            "-W", "-a", "-e", "-m", "-r", "-w",
        }
    ),
    "setpriv": frozenset({"--reset-env"}),
    "strace": frozenset({"--env", "-E"}),
    "systemd-run": frozenset(
        {
            "--property", "--setenv", "--shell", "--working-directory",
            "-E", "-S", "-p",
        }
    ),
    "unshare": frozenset({"--root", "--wd", "-R", "-w"}),
}
PROCESS_LAUNCH_EXECUTABLE_CONTEXT_OPTIONS = {
    "nsenter": frozenset(
        {
            "--all", "--env", "--mount", "--root",
            "-a", "-e", "-m", "-r",
        }
    ),
    "setpriv": frozenset({"--reset-env"}),
    "strace": frozenset({"--env", "-E"}),
    "systemd-run": frozenset(
        {"--property", "--setenv", "--shell", "-E", "-S", "-p"}
    ),
    "unshare": frozenset({"--root", "-R"}),
}
SHELL_BUILTIN_UNWRAP_LIMIT = 8
PUSH_OPTIONS_WITH_VALUE = frozenset(
    {"--exec", "--push-option", "--receive-pack", "--repo", "-o"}
)
PUSH_OPTIONS_WITH_VALUE_PREFIXES = (
    "--exec=",
    "--force-with-lease=",
    "--push-option=",
    "--receive-pack=",
    "--repo=",
    "--signed=",
)
GIT_PROBE_TIMEOUT_SECONDS = 4.0
GIT_PROBE_OUTPUT_LIMIT_BYTES = 1024 * 1024
GIT_PROBE_STATUS_TIMEOUT = "timeout"
GIT_DEFAULT_BRANCH_REWRITE_COMMANDS = frozenset(
    # `pull` is classified rather than skipped. Leaving the strictly broader
    # command unexamined while blocking `merge` admitted the more dangerous
    # shape: a bare `git pull` on the default branch can author a merge commit,
    # which is exactly what this guard exists to prevent.
    {"cherry-pick", "merge", "pull", "reset", "update-ref"}
)


class GitProbe:
    """Run all Git discovery for one hook command under one bounded budget."""

    def __init__(
        self,
        *,
        timeout_seconds: float = GIT_PROBE_TIMEOUT_SECONDS,
        output_limit_bytes: int = GIT_PROBE_OUTPUT_LIMIT_BYTES,
        executable: str = "git",
    ) -> None:
        self.deadline = time.monotonic() + max(timeout_seconds, 0.0)
        self.output_limit_bytes = max(output_limit_bytes, 0)
        self.executable = executable
        self._builtin_commands: frozenset[str] | None = None

    @staticmethod
    def _kill_group(process: subprocess.Popen[bytes]) -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=0.5)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def run_with_status(
        self, cwd: Path, *args: str
    ) -> tuple[subprocess.CompletedProcess[str] | None, str]:
        """Run Git and distinguish a deadline timeout from other failures."""
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return None, GIT_PROBE_STATUS_TIMEOUT
        command = [self.executable, *args]
        environment = dict(os.environ)
        environment["GIT_OPTIONAL_LOCKS"] = "0"
        try:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except (OSError, ValueError):
            return None, "execution"
        assert process.stdout is not None and process.stderr is not None

        selected = selectors.DefaultSelector()
        buffers = {"stdout": bytearray(), "stderr": bytearray()}
        selected.register(process.stdout, selectors.EVENT_READ, "stdout")
        selected.register(process.stderr, selectors.EVENT_READ, "stderr")
        total = 0
        failure = ""
        try:
            while selected.get_map():
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    failure = GIT_PROBE_STATUS_TIMEOUT
                    break
                events = selected.select(remaining)
                if not events:
                    failure = GIT_PROBE_STATUS_TIMEOUT
                    break
                for key, _mask in events:
                    try:
                        chunk = os.read(key.fd, 65536)
                    except OSError:
                        failure = "read"
                        break
                    if not chunk:
                        selected.unregister(key.fileobj)
                        key.fileobj.close()
                        continue
                    total += len(chunk)
                    if total > self.output_limit_bytes:
                        failure = "output-limit"
                        break
                    buffers[key.data].extend(chunk)
                if failure:
                    break
            if failure:
                self._kill_group(process)
                return None, failure
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                self._kill_group(process)
                return None, GIT_PROBE_STATUS_TIMEOUT
            try:
                returncode = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                self._kill_group(process)
                return None, GIT_PROBE_STATUS_TIMEOUT
            return (
                subprocess.CompletedProcess(
                    command,
                    returncode,
                    buffers["stdout"].decode("utf-8", errors="replace"),
                    buffers["stderr"].decode("utf-8", errors="replace"),
                ),
                "",
            )
        finally:
            selected.close()
            for stream in (process.stdout, process.stderr):
                if not stream.closed:
                    stream.close()

    def run(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
        completed, _status = self.run_with_status(cwd, *args)
        return completed

    def builtin_commands(self) -> frozenset[str]:
        """Return installed builtins plus retained non-delivery helper commands.

        The builtin list is compiled into Git, so it is read from the filesystem
        root: a `-C` target that does not resolve here (a shell variable, a
        missing path) must not reduce it to the baseline for the whole command.
        """
        if self._builtin_commands is None:
            result = self.run(Path("/"), "--list-cmds=builtins")
            discovered = (
                frozenset(result.stdout.split())
                if result is not None and result.returncode == 0
                else frozenset()
            )
            self._builtin_commands = (
                GIT_NON_DELIVERY_COMMANDS_BASELINE | discovered
            )
        return self._builtin_commands


def git_context(
    arguments: list[str], base: Path
) -> tuple[Path, str, list[str], list[str], bool, bool]:
    cwd = base
    config_arguments: list[str] = []
    context_valid = True
    absolute_chdir = False
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token == "--":
            index += 1
            break
        if token == "-C":
            if index + 1 >= len(arguments):
                return cwd, "", [], config_arguments, False, absolute_chdir
            path = Path(arguments[index + 1]).expanduser()
            absolute_chdir = absolute_chdir or path.is_absolute()
            cwd = (path if path.is_absolute() else cwd / path).resolve(strict=False)
            index += 2
            continue
        if token.startswith("-C") and token != "-C":
            path = Path(token[2:]).expanduser()
            absolute_chdir = absolute_chdir or path.is_absolute()
            cwd = (path if path.is_absolute() else cwd / path).resolve(strict=False)
            index += 1
            continue
        if token == "-c":
            if index + 1 >= len(arguments):
                return cwd, "", [], config_arguments, False, absolute_chdir
            value = arguments[index + 1]
            config_arguments.extend((token, value))
            if delivery_sensitive_config(value):
                context_valid = False
            index += 2
            continue
        if token.startswith("-c") and token != "-c":
            config_arguments.append(token)
            if delivery_sensitive_config(token[2:]):
                context_valid = False
            index += 1
            continue
        if token in {"--config-env"}:
            if index + 1 >= len(arguments):
                return cwd, "", [], config_arguments, False, absolute_chdir
            value = arguments[index + 1]
            config_arguments.extend((token, value))
            if delivery_sensitive_config(value):
                context_valid = False
            index += 2
            continue
        if token.startswith("--config-env="):
            config_arguments.append(token)
            if delivery_sensitive_config(token.removeprefix("--config-env=")):
                context_valid = False
            index += 1
            continue
        if token in GIT_REPOSITORY_CONTEXT_OPTIONS:
            context_valid = False
            if index + 1 >= len(arguments):
                return cwd, "", [], config_arguments, False, absolute_chdir
            index += 2
            continue
        if token.startswith(GIT_REPOSITORY_CONTEXT_PREFIXES):
            context_valid = False
            index += 1
            continue
        if token in GIT_REPOSITORY_CONTEXT_FLAGS:
            context_valid = False
            index += 1
            continue
        if token in GIT_OPTIONS_WITH_VALUE:
            if index + 1 >= len(arguments):
                return cwd, "", [], config_arguments, False, absolute_chdir
            index += 2
            continue
        if token.startswith(GIT_OPTIONS_WITH_VALUE_PREFIXES):
            index += 1
            continue
        if token.startswith("-") and token != "-":
            index += 1
            continue
        return (
            cwd,
            token,
            arguments[index + 1 :],
            config_arguments,
            context_valid,
            absolute_chdir,
        )
    if index < len(arguments):
        return (
            cwd,
            arguments[index],
            arguments[index + 1 :],
            config_arguments,
            context_valid,
            absolute_chdir,
        )
    return cwd, "", [], config_arguments, context_valid, absolute_chdir


def delivery_sensitive_config(value: str) -> bool:
    """Reject command-local Git config that can retarget a delivery."""
    key = value.split("=", 1)[0].strip().lower()
    if key in {"remote.pushdefault", "push.default", "include.path"}:
        return True
    if key.startswith("includeif.") and key.endswith(".path"):
        return True
    if key.startswith("remote."):
        return key.endswith((".url", ".pushurl", ".push", ".mirror"))
    if key.startswith("branch."):
        return key.endswith((".remote", ".pushremote", ".merge"))
    return key.startswith("url.") and key.endswith(
        (".insteadof", ".pushinsteadof")
    )


def config_environment_variables(arguments: list[str]) -> set[str]:
    """Return environment names referenced by Git ``--config-env`` options."""
    variables: set[str] = set()
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token == "--config-env" and index + 1 < len(arguments):
            _name, separator, variable = arguments[index + 1].rpartition("=")
            if separator and variable:
                variables.add(variable)
            index += 2
            continue
        if token.startswith("--config-env="):
            _name, separator, variable = token.removeprefix(
                "--config-env="
            ).rpartition("=")
            if separator and variable:
                variables.add(variable)
        index += 1
    return variables


def command_local_git_environment_is_safe(
    simple_command: list[str], invocation: list[str]
) -> bool:
    """Reject command-local environment that can diverge from Git probes.

    ``semantic-commit`` is covered alongside ``git`` because the same overrides
    move where its commit lands, which would make this guard classify a
    different repository than the one the invocation mutates.
    """
    if not invocation:
        return True
    executable = PurePosixPath(invocation[0]).name
    if executable not in GOVERNED_CONTEXT_EXECUTABLES:
        return True
    referenced = config_environment_variables(invocation[1:])
    command_index = next(
        (
            index
            for index, token in enumerate(simple_command)
            if PurePosixPath(token).name == executable
        ),
        len(simple_command),
    )
    prefix = simple_command[:command_index]
    env_index = next(
        (
            index
            for index, token in enumerate(prefix)
            if PurePosixPath(token).name == "env"
        ),
        -1,
    )
    has_env_wrapper = env_index >= 0
    if has_env_wrapper:
        normalized = env_split_expanded_tokens(simple_command, env_index + 1)
        if (
            OPAQUE_WRAPPER_COMMAND in normalized
            or OPAQUE_NESTED_SHELL_COMMAND in normalized
        ):
            return False
        normalized_command_index = next(
            (
                index
                for index, token in enumerate(normalized)
                if PurePosixPath(token).name == executable
            ),
            len(normalized),
        )
        prefix = [*simple_command[:env_index], *normalized[:normalized_command_index]]

    def sensitive(name: str) -> bool:
        # These semantic-commit fields change author metadata, not where its
        # commit lands. All other Git overrides and referenced config variables
        # still invalidate the probe context; raw Git keeps its existing rule.
        author_metadata = executable == "semantic-commit" and name in {
            "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
        }
        return (
            (name.startswith("GIT_") and not author_metadata)
            or name in GIT_CONFIG_ENVIRONMENT_NAMES
            or name in referenced
        )

    for token in prefix:
        if is_assignment(token) and sensitive(token.split("=", 1)[0]):
            return False
    if not has_env_wrapper:
        return True
    index = 0
    while index < len(prefix):
        token = prefix[index]
        if token in {"-i", "--ignore-environment"}:
            return False
        if token in ENV_CONTEXT_OPTIONS or token.startswith(
            ENV_CONTEXT_OPTION_PREFIXES
        ):
            return False
        if (
            token.startswith("-")
            and not token.startswith("--")
            and any(option in token[1:] for option in "iCPS")
        ):
            return False
        if token in {"-u", "--unset"} and index + 1 < len(prefix):
            if sensitive(prefix[index + 1]):
                return False
            index += 2
            continue
        if token.startswith("--unset=") and sensitive(token.split("=", 1)[1]):
            return False
        if token.startswith("-u") and len(token) > 2 and sensitive(token[2:]):
            return False
        index += 1
    return True


def command_local_path_override(
    simple_command: list[str], invocation: list[str]
) -> bool:
    """Detect executable retargeting that must never receive a waiver.

    Scoped to the governed executables this hook classifies. This rule exists to
    stop `git` or `semantic-commit` being swapped for something else; applying it
    to every command blocked ordinary tooling — `PATH=... cargo test` — with a
    message claiming a governed executable was involved, while the strictly
    broader `export PATH=...; cargo test` passed. A nested governed invocation is
    still caught, because opaque candidates are classified against this same
    simple command.
    """
    if not invocation:
        return False
    executable = PurePosixPath(invocation[0]).name
    if executable not in GOVERNED_CONTEXT_EXECUTABLES:
        return False
    command_index = next(
        (
            index
            for index, token in enumerate(simple_command)
            if PurePosixPath(token).name == executable
        ),
        len(simple_command),
    )
    prefix = simple_command[:command_index]
    env_index = next(
        (
            index
            for index, token in enumerate(prefix)
            if PurePosixPath(token).name == "env"
        ),
        -1,
    )
    if env_index >= 0:
        normalized = env_split_expanded_tokens(simple_command, env_index + 1)
        normalized_command_index = next(
            (
                index
                for index, token in enumerate(normalized)
                if PurePosixPath(token).name == executable
            ),
            len(normalized),
        )
        prefix = [
            *simple_command[:env_index],
            *normalized[:normalized_command_index],
        ]
    return any(
        is_assignment(token) and token.split("=", 1)[0] == "PATH"
        for token in prefix
    )


def process_wrapper_hides_governed_invocation(
    simple_command: list[str], invocation: list[str]
) -> bool:
    """Fail closed when a wrapper hides semantic-commit authoring argv."""
    if not invocation:
        return False
    if PurePosixPath(invocation[0]).name == "semantic-commit":
        structural = invocation_tokens(
            simple_command,
            preserve_launchers=PROCESS_LAUNCH_WRAPPERS | frozenset({"sudo", "xargs"}),
        )
        if structural and PurePosixPath(structural[0]).name in {"sudo", "xargs"}:
            authors_commit, _writes_files, _repo = semantic_commit_invocation_effects(invocation[1:])
            return authors_commit
        return False
    candidate = process_wrapper_governed_invocation(simple_command)
    dynamic_must_block_here = False
    if not candidate:
        structural = delivery_invocation_tokens(simple_command)
        if (
            len(structural) >= 3
            and PurePosixPath(structural[0]).name == "builtin"
            and PurePosixPath(structural[1]).name in {"command", "exec"}
            and PurePosixPath(structural[2]).name == "semantic-commit"
        ):
            candidate = structural[2:]
            dynamic_must_block_here = True
    if not candidate or PurePosixPath(candidate[0]).name != "semantic-commit":
        return False
    arguments = candidate[1:]
    if arguments and shell_word_is_dynamic(arguments[0]):
        return dynamic_must_block_here
    authors_commit, _writes_files, _repo = semantic_commit_invocation_effects(
        arguments
    )
    return authors_commit


def delivery_invocation_tokens(simple_command: list[str]) -> list[str]:
    """Resolve bounded shell precommand modifiers to the governed argv."""
    # This guard owns a broader process-wrapper grammar and its depth/context
    # evidence. Keep launchers visible until that classifier accounts for them.
    invocation = invocation_tokens(simple_command, preserve_launchers=PROCESS_LAUNCH_WRAPPERS)
    for _depth in range(SHELL_BUILTIN_UNWRAP_LIMIT):
        if (
            not invocation
            or PurePosixPath(invocation[0]).name
            not in DELIVERY_PRECOMMAND_MODIFIERS
        ):
            return invocation
        if len(invocation) == 1:
            return invocation
        invocation = invocation_tokens(
            invocation[1:], shell_boundary=False, preserve_launchers=PROCESS_LAUNCH_WRAPPERS
        )
    return [OPAQUE_WRAPPER_COMMAND, *invocation]


def shell_word_is_dynamic(token: str) -> bool:
    """Whether shell expansion can change one parsed word's meaning."""
    return token.startswith("=") or any(
        marker in token for marker in "$`*?[]{}()#^~"
    )


# Restricted shell vocabulary for proofs that need quote/operator provenance.
# Anything outside it falls back to the original classifier.
# Bare characters and complete quoted spans have unique boundaries. Keep
# variable-only quotes separate from literal quotes to avoid backtracking
# over competing ways to split a word.
STATIC_SHELL_TOKEN_RE = re.compile(
    r"""[ \t]+|\n|&&|\|\||;;|[;|()]|"""
    r"""(?:[A-Za-z0-9_./*?:=,+@%$-]|'[^'\n]*'"""
    r"""|"[^"\\`$\n]*"|"\$[A-Za-z_][A-Za-z0-9_]*")+"""
)
LITERAL_SHELL_WORD_RE = re.compile(
    r"""(?:[A-Za-z0-9_./:=,+@%-]|'[^'\n]*'|"[^"\\`$\n]*")+"""
)
SIMPLE_CASE_PATTERN_RE = re.compile(r"[A-Za-z0-9_.?*-]+")
LITERAL_TOOL_LOOP_RE = re.compile(
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)=(?P<path>(?:\./|/)[A-Za-z0-9_./+-]+);"
    r"[ \t]*for (?P<item>[A-Za-z_][A-Za-z0-9_]*) in(?: [A-Za-z0-9_.-]+)+;"
    r"""[ \t]*do (?P<word>\$(?P=name)|"\$(?P=name)")"""
    r"""(?: (?:[A-Za-z0-9_./-]+|"\$(?P=item)"))*;[ \t]*done"""
)


def static_shell_tokens(command: str) -> list[re.Match[str]]:
    tokens: list[re.Match[str]] = []
    end = 0
    for match in STATIC_SHELL_TOKEN_RE.finditer(command):
        if match.start() != end:
            return []
        if not match[0].startswith((" ", "\t")):
            tokens.append(match)
        end = match.end()
    return tokens if end == len(command) else []


def delivery_control_source(command: str, tokens: list[re.Match[str]]) -> str:
    """Expose a literal loop executable and keep case patterns out of argv."""
    binding = LITERAL_TOOL_LOOP_RE.fullmatch(command)
    if binding and binding["item"] != binding["name"]:
        start, stop = binding.span("word")
        return command[:start] + binding["path"] + command[stop:]

    # Recognize flat case clauses in the restricted vocabulary. Strip only
    # each pattern list through its closing parenthesis, not its arm body.
    words = [token[0] for token in tokens]
    if "case" not in words:
        return command
    position = 0
    command_start = True
    inside_case = False
    patterns: list[tuple[int, int]] = []
    boundaries = {"\n", ";", "&&", "||", "|"}
    while position < len(words):
        word = words[position]
        if command_start and word in {"do", "then", "else", "elif", "if", "while", "until", "!"}:
            position += 1
            continue
        if command_start and word == "case":
            if (
                inside_case
                or position + 2 >= len(words)
                or words[position + 1] in boundaries | {"(", ")", ";;"}
                or words[position + 2] != "in"
            ):
                return command
            inside_case = True
            position += 3
        elif inside_case and word == ";;":
            position += 1
        elif inside_case and command_start and word == "esac":
            inside_case = False
            command_start = False
            position += 1
            continue
        elif word in {"(", ")", ";;"}:
            return command
        else:
            command_start = word in boundaries
            position += 1
            continue
        while position < len(words) and words[position] == "\n":
            position += 1
        if position < len(words) and words[position] == "esac":
            command_start = True
            continue
        start = position
        while position < len(words) and SIMPLE_CASE_PATTERN_RE.fullmatch(words[position]):
            position += 1
            if position == len(words) or words[position] != "|":
                break
            position += 1
        if position == start or position == len(words) or words[position] != ")":
            return command
        patterns.append((tokens[start].start(), tokens[position].end()))
        position += 1
        command_start = True
    if inside_case or not patterns:
        return command
    parts: list[str] = []
    end = 0
    for start, stop in patterns:
        parts.extend((command[end:start], ";"))
        end = stop
    return "".join((*parts, command[end:]))


def literal_worktree_commit_prefix(
    tokens: list[re.Match[str]], base: Path, base_resolved: bool, probe: GitProbe
) -> bool:
    """Prove one literal checkout or staging edge into an ordinary commit."""
    words = [token[0] for token in tokens]
    if "&&" not in words:
        return False
    edge = words.index("&&")
    before, after = words[:edge], words[edge + 1:]
    if (
        after[:2] != ["semantic-commit", "commit"]
        or not all(LITERAL_SHELL_WORD_RE.fullmatch(word) for word in [*before, *after])
        # A relative or empty PATH entry can resolve differently after cd.
        or not all(os.path.isabs(path) for path in os.get_exec_path())
        or not trusted_managed_cli_invocation("git", "git")
    ):
        return False
    _read_only, repo = semantic_commit_invocation_state(shlex.split(" ".join(after[1:])))
    if repo and not Path(repo).is_absolute():
        return False
    if len(before) == 2 and before[0] == "cd":
        target_word = before[1]
    elif (
        len(before) >= 6
        and before[:2] == ["git", "-C"]
        and before[3:5] == ["add", "--"]
    ):
        target_word = before[2]
    else:
        return False
    path = Path(shlex.split(target_word)[0])
    if not path.is_absolute():
        return False
    try:
        if before[0] == "git":
            if not repo and not base_resolved:
                return False
            if path.resolve() != (base / repo).resolve():
                return False
        # A linked worktree has a separate per-checkout Git directory.
        dirs = probe.run(path, "rev-parse", "--absolute-git-dir", "--git-common-dir")
        if not dirs or dirs.returncode != 0:
            return False
        git_dir, common_dir = dirs.stdout.splitlines()
        return (path / git_dir).resolve() != (path / common_dir).resolve()
    except (OSError, RuntimeError, ValueError):
        return False


def watch_target(arguments: list[str]) -> tuple[int | None, bool]:
    """Resolve procps ``watch`` target and whether direct exec is explicit."""
    index = 0
    exec_mode = False
    value_options = PROCESS_LAUNCH_VALUE_OPTIONS["watch"]
    flag_options = PROCESS_LAUNCH_FLAG_OPTIONS["watch"]
    optional_value_options = PROCESS_LAUNCH_OPTIONAL_VALUE_OPTIONS["watch"]
    short_flags = frozenset(
        option[1]
        for option in flag_options
        if len(option) == 2 and option.startswith("-")
    )
    short_values = frozenset(
        option[1]
        for option in value_options
        if len(option) == 2 and option.startswith("-")
    )
    short_optional_values = frozenset(
        option[1]
        for option in optional_value_options
        if len(option) == 2 and option.startswith("-")
    )

    def resolved(target_index: int) -> tuple[int | None, bool]:
        if target_index >= len(arguments):
            return None, exec_mode
        return target_index, exec_mode

    while index < len(arguments):
        token = arguments[index]
        if token == "--":
            return resolved(index + 1)
        if token == "-" or not token.startswith("-"):
            return resolved(index)
        if shell_word_is_dynamic(token):
            return -1, exec_mode
        if token.startswith("--"):
            option, separator, _value = token.partition("=")
            if option in value_options:
                if separator:
                    index += 1
                    continue
                if index + 1 >= len(arguments) or shell_word_is_dynamic(
                    arguments[index + 1]
                ):
                    return -1, exec_mode
                index += 2
                continue
            if option in optional_value_options:
                index += 1
                continue
            if option in flag_options and not separator:
                exec_mode = exec_mode or option == "--exec"
                index += 1
                continue
            return -1, exec_mode

        cluster = token[1:]
        cluster_index = 0
        while cluster_index < len(cluster):
            option = cluster[cluster_index]
            if option in short_flags:
                exec_mode = exec_mode or option == "x"
                cluster_index += 1
                continue
            if option in short_values:
                if cluster_index + 1 < len(cluster):
                    cluster_index = len(cluster)
                    continue
                if index + 1 >= len(arguments) or shell_word_is_dynamic(
                    arguments[index + 1]
                ):
                    return -1, exec_mode
                index += 1
                cluster_index = len(cluster)
                continue
            if option in short_optional_values:
                cluster_index = len(cluster)
                continue
            return -1, exec_mode
        index += 1
    return None, exec_mode


def process_wrapper_target_index(
    executable: str, arguments: list[str]
) -> int | None:
    """Return the target offset in wrapper arguments, or fail closed."""
    def resolved(index: int) -> int | None:
        if index >= len(arguments):
            return None
        return -1 if shell_word_is_dynamic(arguments[index]) else index

    if executable == "watch":
        target_index, exec_mode = watch_target(arguments)
        if (
            exec_mode
            and target_index not in {None, -1}
            and shell_word_is_dynamic(arguments[target_index])
        ):
            return -1
        return target_index

    index = 0
    if executable in PROCESS_LAUNCH_VALUE_OPTIONS:
        if executable == "perf":
            if not arguments or shell_word_is_dynamic(arguments[0]):
                return -1
            if arguments[0] not in {"record", "stat", "trace"}:
                return None
            index = 2 if arguments[:2] == ["stat", "record"] else 1
        value_options = PROCESS_LAUNCH_VALUE_OPTIONS[executable]
        flag_options = PROCESS_LAUNCH_FLAG_OPTIONS[executable]
        optional_value_options = PROCESS_LAUNCH_OPTIONAL_VALUE_OPTIONS[
            executable
        ]
        while index < len(arguments):
            token = arguments[index]
            if shell_word_is_dynamic(token):
                return -1
            if token == "--":
                return resolved(index + 1)
            if token in value_options:
                if index + 1 >= len(arguments) or shell_word_is_dynamic(
                    arguments[index + 1]
                ):
                    return -1
                index += 2
                continue
            if token in optional_value_options or token in flag_options:
                index += 1
                continue
            if "=" in token and token.startswith("--"):
                option = token.partition("=")[0]
                if option not in optional_value_options | value_options:
                    return -1
                index += 1
                continue
            if len(token) > 2 and token[:2] in (
                optional_value_options | value_options
            ):
                index += 1
                continue
            if token.startswith("-"):
                return -1
            return resolved(index)
        return None

    if executable in {"nice", "nohup"}:
        target_index = launcher_target_index([executable, *arguments], 0)
        return target_index - 1 if target_index is not None and target_index >= 0 else target_index

    if executable == "timeout":
        while index < len(arguments):
            token = arguments[index]
            if shell_word_is_dynamic(token):
                return -1
            if token == "--":
                index += 1
                break
            if token in {"-k", "--kill-after", "-s", "--signal"}:
                if index + 1 < len(arguments) and shell_word_is_dynamic(
                    arguments[index + 1]
                ):
                    return -1
                index += 2
                continue
            if token in {"--foreground", "--preserve-status", "--verbose"}:
                index += 1
                continue
            if token.startswith(("--kill-after=", "--signal=")):
                index += 1
                continue
            if token.startswith("-"):
                return None
            break
        # `timeout` consumes one duration word before its target command.
        index += 1
        return resolved(index)

    if executable == "stdbuf":
        while index < len(arguments):
            token = arguments[index]
            if shell_word_is_dynamic(token):
                return -1
            if token == "--":
                index += 1
                break
            if token in {"-i", "--input", "-o", "--output", "-e", "--error"}:
                if index + 1 < len(arguments) and shell_word_is_dynamic(
                    arguments[index + 1]
                ):
                    return -1
                index += 2
                continue
            if token.startswith(
                ("-i", "-o", "-e", "--input=", "--output=", "--error=")
            ):
                index += 1
                continue
            if token.startswith("-"):
                return None
            break
        return resolved(index)

    if executable == "setsid":
        while index < len(arguments):
            token = arguments[index]
            if shell_word_is_dynamic(token):
                return -1
            if token == "--":
                index += 1
                break
            if token in {"-c", "--ctty", "-f", "--fork", "-w", "--wait"}:
                index += 1
                continue
            if token.startswith("-"):
                return None
            break
        return resolved(index)

    if executable == "ionice":
        process_selector = False
        while index < len(arguments):
            token = arguments[index]
            if shell_word_is_dynamic(token):
                return -1
            if token == "--":
                index += 1
                break
            if token in {
                "-c", "--class", "-n", "--classdata", "-p", "--pid",
                "-P", "--pgid", "-u", "--uid",
            }:
                process_selector = process_selector or token in {
                    "-p", "--pid", "-P", "--pgid", "-u", "--uid",
                }
                if index + 1 < len(arguments) and shell_word_is_dynamic(
                    arguments[index + 1]
                ):
                    return -1
                index += 2
                continue
            if token in {"-t", "--ignore"}:
                index += 1
                continue
            if token.startswith(("--class=", "--classdata=")):
                index += 1
                continue
            if token.startswith(("--pid=", "--pgid=", "--uid=")):
                process_selector = True
                index += 1
                continue
            if token.startswith("-"):
                return None
            break
        return None if process_selector else resolved(index)

    if executable in {"chrt", "taskset"}:
        process_selector = False
        while index < len(arguments):
            token = arguments[index]
            if shell_word_is_dynamic(token):
                return -1
            if token == "--":
                index += 1
                break
            if token in {"-p", "--pid"}:
                process_selector = True
                index += 1
                continue
            if token in {"-T", "--sched-runtime", "-P", "--sched-period", "-D", "--sched-deadline"}:
                if index + 1 < len(arguments) and shell_word_is_dynamic(
                    arguments[index + 1]
                ):
                    return -1
                index += 2
                continue
            if token.startswith("-"):
                index += 1
                continue
            break
        if process_selector or index >= len(arguments):
            return None
        if shell_word_is_dynamic(arguments[index]):
            return -1
        return resolved(index + 1)
    return None


def watch_default_shell_payload(invocation: list[str]) -> str | None:
    """Return the shell source procps ``watch`` evaluates without exec mode."""
    if not invocation or PurePosixPath(invocation[0]).name != "watch":
        return None
    arguments = invocation[1:]
    target_index, exec_mode = watch_target(arguments)
    if target_index in {None, -1}:
        return None
    assert target_index is not None
    if exec_mode:
        return None
    return " ".join(arguments[target_index:])


@dataclass(frozen=True)
class ProcessWrapperContext:
    """Execution facts that a process wrapper can retarget."""

    repository_unresolved: bool = False
    executable_unresolved: bool = False

    def merge(self, other: ProcessWrapperContext) -> ProcessWrapperContext:
        return ProcessWrapperContext(
            repository_unresolved=(
                self.repository_unresolved or other.repository_unresolved
            ),
            executable_unresolved=(
                self.executable_unresolved or other.executable_unresolved
            ),
        )


def process_wrapper_changes_execution_context(
    executable: str, arguments: list[str], target_index: int
) -> ProcessWrapperContext:
    """Whether wrapper options can retarget cwd, mounts, env, or shell."""
    repository_options = PROCESS_LAUNCH_REPOSITORY_CONTEXT_OPTIONS.get(
        executable, frozenset()
    )
    executable_options = PROCESS_LAUNCH_EXECUTABLE_CONTEXT_OPTIONS.get(
        executable, frozenset()
    )
    repository_unresolved = False
    executable_unresolved = False
    preserves_systemd_cwd = False
    systemd_scope = False
    for token in arguments[:target_index]:
        option = token.partition("=")[0]
        repository_unresolved = (
            repository_unresolved or option in repository_options
        )
        executable_unresolved = (
            executable_unresolved or option in executable_options
        )
        if executable == "systemd-run" and option in {
            "--same-dir", "-d",
        }:
            preserves_systemd_cwd = True
        if executable == "systemd-run" and option == "--scope":
            systemd_scope = True
        if len(token) > 2 and token.startswith("-") and not token.startswith("--"):
            repository_unresolved = (
                repository_unresolved or token[:2] in repository_options
            )
            executable_unresolved = (
                executable_unresolved or token[:2] in executable_options
            )
    if executable == "systemd-run" and not systemd_scope:
        executable_unresolved = True
        if not preserves_systemd_cwd:
            repository_unresolved = True
    return ProcessWrapperContext(
        repository_unresolved=repository_unresolved,
        executable_unresolved=executable_unresolved,
    )


def process_wrapper_watch_shell_payload(
    simple_command: list[str],
) -> tuple[str | None, bool, ProcessWrapperContext]:
    """Expose a default-mode ``watch`` payload through bounded wrappers."""
    invocation = delivery_invocation_tokens(simple_command)
    if (
        invocation
        and invocation[0] == OPAQUE_WRAPPER_COMMAND
    ) or invocation_is_unresolved_nested(invocation):
        return None, False, ProcessWrapperContext()
    context = ProcessWrapperContext()
    for _depth in range(SHELL_BUILTIN_UNWRAP_LIMIT):
        if not invocation:
            return None, False, context
        executable = PurePosixPath(invocation[0]).name
        if executable == "watch":
            payload = watch_default_shell_payload(invocation)
            if payload:
                return payload, False, context
        shell_payload = nested_shell_payload(invocation)
        if shell_payload:
            return shell_payload, False, context
        if executable not in PROCESS_LAUNCH_WRAPPERS:
            return None, False, context
        target_index = process_wrapper_target_index(executable, invocation[1:])
        if target_index in {None, -1}:
            return None, False, context
        assert target_index is not None
        context = context.merge(
            process_wrapper_changes_execution_context(
                executable, invocation[1:], target_index
            )
        )
        invocation = delivery_invocation_tokens(
            invocation[target_index + 1 :]
        )
    if not invocation:
        return None, False, context
    executable = PurePosixPath(invocation[0]).name
    if executable == "watch":
        payload = watch_default_shell_payload(invocation)
        if payload:
            return payload, False, context
    shell_payload = nested_shell_payload(invocation)
    if shell_payload:
        return shell_payload, False, context
    return (
        None,
        executable in PROCESS_LAUNCH_WRAPPERS,
        context,
    )


def process_wrapper_governed_invocation(
    simple_command: list[str],
) -> list[str]:
    """Expose a governed argv launched by supported process wrappers."""
    invocation = delivery_invocation_tokens(simple_command)
    if (
        invocation
        and invocation[0] == OPAQUE_WRAPPER_COMMAND
    ) or invocation_is_unresolved_nested(invocation):
        return []
    saw_wrapper = False
    for _depth in range(SHELL_BUILTIN_UNWRAP_LIMIT):
        if not invocation:
            return []
        executable = PurePosixPath(invocation[0]).name
        if executable not in PROCESS_LAUNCH_WRAPPERS:
            return (
                invocation
                if saw_wrapper and executable in GOVERNED_CONTEXT_EXECUTABLES
                else []
            )
        if executable == "watch" and watch_default_shell_payload(invocation):
            return []
        saw_wrapper = True
        target_index = process_wrapper_target_index(executable, invocation[1:])
        if target_index in {None, -1}:
            for index, token in enumerate(invocation[1:], start=1):
                if PurePosixPath(token).name in GOVERNED_CONTEXT_EXECUTABLES:
                    return delivery_invocation_tokens(invocation[index:])
            return (
                [OPAQUE_WRAPPER_COMMAND, "$process-wrapper-target"]
                if target_index == -1
                else []
            )
        invocation = delivery_invocation_tokens(
            invocation[target_index + 1 :]
        )
    for index, token in enumerate(invocation):
        if PurePosixPath(token).name in GOVERNED_CONTEXT_EXECUTABLES:
            return delivery_invocation_tokens(invocation[index:])
    return []


def executable_resolution_rejection(
    invocation: list[str], context_safe: bool
) -> str:
    """Reject a bare governed authoring CLI after shell resolution changed.

    Only an authoring invocation depends on the governed CLI re-verifying its
    own target, so only that needs a proven executable identity. Help,
    dry-run, and validate-only forms author nothing and fall through to the
    ordinary classifier. The refusal is unverified, not blocked: the identity
    could not be proven, which says nothing about the default branch. It
    deliberately does not lead with ``AMBIGUOUS_PREFIX``, so the one-shot
    waiver, which presumes the real governed CLI, cannot admit it.
    """
    if context_safe or len(invocation) < 2:
        return ""
    if PurePosixPath(invocation[0]).name != "semantic-commit":
        return ""
    subcommand = invocation[1]
    if subcommand not in {
        "commit", "default-branch", "fixup", "local-default", "squash",
    }:
        return ""
    if subcommand != "local-default":
        authors_commit, _writes_files, _repo = (
            semantic_commit_invocation_effects(invocation[1:])
        )
        if not authors_commit:
            return ""
    evidence = classification_evidence(
        "executable-resolution", f"semantic-commit {subcommand}"
    )
    return (
        f"{MARK_UNVERIFIED} {evidence} An earlier shell command in this tool "
        "call could have changed executable resolution, so this authoring "
        "`semantic-commit` could not be verified as the managed CLI. Run it as "
        "a separate tool call with the target checkout as its top-level "
        "workdir; stage with `git add -- <paths>` in its own call first."
    )


def shell_command_changes_git_context(simple_command: list[str]) -> bool:
    """Whether this command can alter later Git cwd/config interpretation."""
    invocation = invocation_tokens(simple_command, preserve_launchers=PROCESS_LAUNCH_WRAPPERS)
    executable = ""
    arguments: list[str] = []
    if invocation:
        executable = (
            invocation[0]
            if invocation[0] == "."
            else PurePosixPath(invocation[0]).name
        )
        arguments = invocation[1:]
    for _depth in range(SHELL_BUILTIN_UNWRAP_LIMIT):
        if executable not in SHELL_PRECOMMAND_MODIFIERS:
            break
        if not arguments or "$" in arguments[0] or "`" in arguments[0]:
            return True
        executable = (
            arguments[0]
            if arguments[0] == "."
            else PurePosixPath(arguments[0]).name
        )
        arguments = arguments[1:]
    else:
        return True
    if executable in SHELL_CONTEXT_COMMANDS:
        return True
    if not invocation:
        return any(
            is_assignment(token)
            and (
                token.split("=", 1)[0].startswith("GIT_")
                or token.split("=", 1)[0] in GIT_CONFIG_ENVIRONMENT_NAMES
            )
            for token in simple_command
        )
    if executable in {"export", "readonly", "declare", "typeset"}:
        return any(
            is_assignment(token)
            and (
                token.split("=", 1)[0].startswith("GIT_")
                or token.split("=", 1)[0] in GIT_CONFIG_ENVIRONMENT_NAMES
            )
            for token in simple_command
        )
    if executable == "unset":
        return any(
            token.startswith("GIT_") or token in GIT_CONFIG_ENVIRONMENT_NAMES
            for token in arguments
            if not token.startswith("-")
        )
    return False


def shell_command_changes_executable_resolution(
    simple_command: list[str],
) -> bool:
    """Whether later bare command words have lost a verifiable executable.

    Redirections are dropped first: ``alias bat 2>/dev/null`` is still a query,
    and a redirection cannot define an alias, hash, function, or builtin.
    """
    invocation = invocation_without_redirections(
        invocation_tokens(simple_command, preserve_launchers=PROCESS_LAUNCH_WRAPPERS)
    )
    executable = ""
    arguments: list[str] = []
    if invocation:
        executable = PurePosixPath(invocation[0]).name
        arguments = invocation[1:]
    for _depth in range(SHELL_BUILTIN_UNWRAP_LIMIT):
        if executable not in SHELL_PRECOMMAND_MODIFIERS:
            break
        if not arguments:
            return True
        executable = PurePosixPath(arguments[0]).name
        arguments = arguments[1:]
    else:
        return True
    if executable in SHELL_EXECUTABLE_RESOLUTION_COMMANDS:
        return True

    def literal_query_name(token: str) -> bool:
        return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:+-]*", token))

    if executable == "alias":
        # With no definition, both bash and zsh only list aliases or query the
        # named entries. Definitions contain an assignment separator.
        return any(
            "=" in token
            or not (token.startswith("-") or literal_query_name(token))
            for token in arguments
        )
    if executable == "hash":
        # A bare invocation only lists the current command hash table. Other
        # forms can populate, clear, or replace entries across supported shells.
        return bool(arguments) and not (
            arguments[0] == "-t"
            and len(arguments) > 1
            and all(not token.startswith("-") for token in arguments[1:])
        )
    if executable == "functions":
        # Bare and named zsh forms print definitions. Option-bearing forms stay
        # conservative because several copy, autoload, or mutate entries.
        return any(not literal_query_name(token) for token in arguments)
    if executable == "enable":
        # Listing flags without builtin names are query-only. Named, load, and
        # delete forms can change later resolution and remain tainted.
        return bool(arguments) and not all(
            re.fullmatch(r"-[anps]+", token) for token in arguments
        )
    if executable == "disable":
        # zsh `disable` without names only lists disabled elements. A named or
        # pattern form removes a builtin, reserved word, alias, or function
        # from lookup, so a later word of that name can resolve through PATH.
        return bool(arguments) and not all(
            re.fullmatch(r"-[afprs]+", token) for token in arguments
        )
    if executable == "unalias":
        return bool(arguments)

    def resolution_assignment(token: str) -> bool:
        name, separator, _value = token.partition("=")
        name = name.removesuffix("+")
        return bool(separator) and (
            name in {"PATH", "path"}
            or name.startswith("path[")
            or name.startswith("commands[")
        )

    # Only a word in assignment position assigns: the leading words of the
    # simple command, or a declaration builtin's operands. A `path=...` grep
    # pattern or other argument is data.
    words = invocation_without_redirections(simple_command)
    while words and words[0] in ASSIGNMENT_PREFIX_WORDS:
        words = words[1:]
    for token in words:
        if not SHELL_ASSIGNMENT_WORD_RE.match(token):
            break
        if resolution_assignment(token):
            return True
    if executable in {"export", "readonly", "declare", "typeset", "local"}:
        return any(resolution_assignment(token) for token in arguments)
    if executable == "unset":
        return any(
            token in {"PATH", "path", "commands"}
            for token in arguments
            if not token.startswith("-")
        )
    return False


def literal_directory_target(simple_command: list[str]) -> str | None:
    """Return the literal absolute directory a plain ``cd`` moves to.

    Only an unambiguous destination qualifies. A relative path depends on where
    the sequence started, and expansion, globbing, or `~` hides the target, so
    those keep the fail-closed verdict instead of resolving to a guess.
    """
    invocation = invocation_tokens(simple_command, preserve_launchers=PROCESS_LAUNCH_WRAPPERS)
    if len(invocation) != 2 or PurePosixPath(invocation[0]).name != "cd":
        return None
    if simple_command[: len(invocation)] != invocation:
        return None
    target = invocation[1]
    if not target.startswith("/"):
        return None
    if any(character in target for character in DIRECTORY_EXPANSION_CHARACTERS):
        return None
    return target


def normalized_waiver_reason(value: str) -> str:
    """Normalize a waiver reason the way the receipt writer measures it.

    Admission and recording must agree on what counts as a stated reason. This
    mirrors ``normalized_delivery_waiver`` in nils-cli's
    ``default_branch_receipt``: control characters become spaces and whitespace
    runs collapse, so a reason cannot clear the minimum here through padding
    and then be dropped from the receipt, leaving an admitted delivery with no
    recorded reason. Keep both sides in step, including the minimum length.

    ``CONTROL_CHARACTERS`` is Unicode category Cc, which is exactly what Rust's
    ``char::is_control`` matches, so the two normalizations agree per codepoint.
    """
    return " ".join(
        "".join(
            " " if character in CONTROL_CHARACTERS else character
            for character in value
        ).split()
    )


def command_waiver_reason(simple_command: list[str]) -> str:
    """Return the waiver reason spelled on this command's own prefix."""
    for token in simple_command:
        if not is_assignment(token):
            break
        name, _, value = token.partition("=")
        if name == WAIVER_ASSIGNMENT_NAME:
            return normalized_waiver_reason(value)
    return ""


def waiver_admits(invocation: list[str], reason: str, waiver: str) -> bool:
    """Whether a stated one-shot waiver may admit this blocked invocation."""
    if len(waiver) < MINIMUM_WAIVER_REASON_LENGTH:
        return False
    if not reason.startswith(AMBIGUOUS_PREFIX):
        return False
    return bool(invocation) and PurePosixPath(invocation[0]).name == "semantic-commit"


def unresolved(detail: str) -> str:
    return f"{AMBIGUOUS_PREFIX} {detail} {POLICY}" if detail else AMBIGUOUS_REASON


def classification_evidence(
    rule: str,
    operation: str,
    *,
    context_source: str = "",
    diagnostic: str = "",
    word: str = "",
) -> str:
    """Return stable, compact evidence for a refusal's matched classifier."""
    fields = [f"rule={rule}", f"operation={operation}"]
    if context_source:
        fields.append(f"context={context_source}")
    if diagnostic:
        fields.append(f"diagnostic={diagnostic}")
    if word:
        fields.append(f"word={shell_word_label(word)}")
    return "Classification: " + "; ".join(fields) + "."


def shell_word_label(word: str) -> str:
    """Quote one shell word for a refusal, bounded so a payload cannot flood it."""
    word = " ".join(word.split())
    if len(word) > 80:
        word = word[:77] + "..."
    return f"`{word}`"


def opaque_invocation_has_stable_non_governed_basename(
    invocation: list[str],
) -> bool:
    """Whether expansion changes only a path prefix around a known-safe name.

    ``$HOME/bin/tool`` and ``~/bin/tool`` still identify ``tool`` lexically,
    while ``$tool`` or ``$HOME/bin/$tool`` can resolve to a governed executable
    and remain unverified. Command substitutions remain opaque because they can
    execute a hidden command before producing the path.
    """
    if len(invocation) < 2 or invocation[0] != OPAQUE_WRAPPER_COMMAND:
        return False
    match = EXPANDED_EXECUTABLE_PATH_RE.fullmatch(invocation[1])
    return bool(
        match and match.group("basename") not in GOVERNED_CONTEXT_EXECUTABLES
    )


def resolve_git_alias(
    probe: GitProbe,
    cwd: Path,
    subcommand: str,
    action: list[str],
    config_arguments: list[str],
) -> tuple[str, list[str]] | None:
    seen: set[str] = set()
    for _depth in range(8):
        # Git aliases cannot override a built-in command. In particular, an
        # alias named `push` must never hide the real push classifier.
        if subcommand == "push":
            return subcommand, action
        alias_name = subcommand.casefold()
        if alias_name in seen:
            return None
        seen.add(alias_name)
        result = probe.run(
            cwd, *config_arguments, "config", "--get", f"alias.{subcommand}"
        )
        if result is None or result.returncode not in {0, 1}:
            return None
        if result.returncode == 1:
            return subcommand, action
        value = result.stdout.rstrip("\n")
        if not value or value.lstrip().startswith("!"):
            return None
        try:
            expanded = shlex.split(value)
        except ValueError:
            return None
        if not expanded or expanded[0].startswith("-"):
            return None
        subcommand, action = expanded[0], [*expanded[1:], *action]
    return None


def current_branch(
    probe: GitProbe, cwd: Path, config_arguments: list[str] | None = None
) -> str:
    result = probe.run(
        cwd,
        *(config_arguments or []),
        "symbolic-ref",
        "--quiet",
        "--short",
        "HEAD",
    )
    return result.stdout.strip() if result and result.returncode == 0 else ""


DEFAULT_BRANCH_CORROBORATED = "corroborated"
DEFAULT_BRANCH_UNCORROBORATED = "uncorroborated"
DEFAULT_BRANCH_UNKNOWN = "unknown"


@dataclass(frozen=True)
class DefaultBranchResolution:
    """What is known about a remote's default branch, and how firmly."""

    name: str
    candidates: tuple[str, ...]
    confidence: str

    @property
    def corroborated(self) -> bool:
        return self.confidence == DEFAULT_BRANCH_CORROBORATED

    @property
    def unknown(self) -> bool:
        return self.confidence == DEFAULT_BRANCH_UNKNOWN


def cached_default_branch(
    probe: GitProbe,
    cwd: Path,
    remote: str,
    config_arguments: list[str],
) -> str:
    cached = probe.run(
        cwd,
        *config_arguments,
        "symbolic-ref",
        "--quiet",
        "--short",
        f"refs/remotes/{remote}/HEAD",
    )
    if not cached or cached.returncode != 0 or not cached.stdout.strip():
        return ""
    remote_ref = cached.stdout.strip()
    prefix = f"{remote}/"
    return remote_ref[len(prefix) :] if remote_ref.startswith(prefix) else ""


def primary_worktree_branch(
    probe: GitProbe,
    cwd: Path,
    config_arguments: list[str],
) -> str:
    """Return the primary worktree branch from Git's local worktree inventory."""
    worktrees = probe.run(
        cwd,
        *config_arguments,
        "worktree",
        "list",
        "--porcelain",
    )
    if not worktrees or worktrees.returncode != 0:
        return ""
    branch_prefix = "branch refs/heads/"
    for line in worktrees.stdout.splitlines():
        if not line:
            break
        if line.startswith(branch_prefix):
            return line.removeprefix(branch_prefix)
    return ""


def resolve_default_branch(
    probe: GitProbe,
    cwd: Path,
    remote: str = "origin",
    config_arguments: list[str] | None = None,
) -> DefaultBranchResolution:
    """Resolve the remote's default branch locally, and say how well.

    `refs/remotes/<remote>/HEAD` is locally writable, so a cached name alone is
    not proof: a stale or planted head would reclassify a default-branch push as
    a feature push. The primary worktree's branch is the corroborating witness,
    because the primary checkout conventionally tracks the default branch.

    Disagreement is not the same as no evidence, and the difference decides what
    a caller may conclude:

    * corroborated — both agree, so the name can prove a destination is *or* is
      not the default;
    * uncorroborated — a cached name the witness does not confirm. The default
      is one of the two names, so a destination that is neither is provably
      safe, while either candidate stays unproven;
    * unknown — no cached name at all, so no branch destination is decidable.
    """
    if not remote or "/" in remote or ":" in remote:
        return DefaultBranchResolution("", (), DEFAULT_BRANCH_UNKNOWN)
    git_config = config_arguments or []
    cached = cached_default_branch(probe, cwd, remote, git_config)
    primary = primary_worktree_branch(probe, cwd, git_config)
    if not cached:
        # The witness alone cannot stand in for the cache: a repository whose
        # primary checkout is parked on a feature branch would make the real
        # default look like a safe destination.
        return DefaultBranchResolution("", (), DEFAULT_BRANCH_UNKNOWN)
    if primary and cached == primary:
        return DefaultBranchResolution(
            cached, (cached,), DEFAULT_BRANCH_CORROBORATED
        )
    candidates = (cached,) if not primary else (cached, primary)
    return DefaultBranchResolution(cached, candidates, DEFAULT_BRANCH_UNCORROBORATED)


def default_branch(
    probe: GitProbe,
    cwd: Path,
    remote: str = "origin",
    config_arguments: list[str] | None = None,
) -> str:
    """Return the default branch only when it is corroborated.

    Callers that ask whether a checked-out branch *is* the default need proof in
    both directions, so an uncorroborated name is withheld from them.
    """
    resolution = resolve_default_branch(probe, cwd, remote, config_arguments)
    return resolution.name if resolution.corroborated else ""


def raw_publish_detail(subcommand: str) -> str:
    return (
        f"`git {subcommand}` publishes refs outside the push classifier, so its "
        f"destination was not checked. {REMEDY_FEATURE_PUSH}"
    )


def missing_cached_head_detail(cwd: Path, remote: str = "origin") -> str:
    """Name an unset cached remote HEAD, the usual reason the default is unknown."""
    return (
        f"`refs/remotes/{remote}/HEAD` is not set in {cwd}, so its default "
        f"branch is unknown. Cache it with `git -C {cwd} remote set-head "
        f"{remote} --auto`, then retry."
    )


def unreadable_default_detail(
    probe: GitProbe, cwd: Path, config_arguments: list[str]
) -> str:
    """Say which half of a default-branch comparison could not be read."""
    resolution = resolve_default_branch(probe, cwd, config_arguments=config_arguments)
    if resolution.unknown:
        return missing_cached_head_detail(cwd)
    if not current_branch(probe, cwd, config_arguments):
        return "its checked-out branch could not be read (detached HEAD or no checkout)."
    if not resolution.corroborated:
        return (
            "the cached default branch is not corroborated by the primary "
            "worktree. Return the primary checkout to the default branch, or "
            "refresh the cache with `git remote set-head origin --auto`."
        )
    return ""


def semantic_commit_repo(
    arguments: list[str], base: Path, base_source: str
) -> tuple[Path, str]:
    """Return the repository this invocation commits in, and how it resolved."""
    _read_only, value = semantic_commit_invocation_state(arguments)
    if value:
        path = Path(value).expanduser()
        resolved = (path if path.is_absolute() else base / path).resolve(strict=False)
        return resolved, "`--repo`"
    return base, base_source


def semantic_commit_block_reason(
    probe: GitProbe, arguments: list[str], base: Path, base_source: str
) -> str:
    """Classify a governed ``semantic-commit`` invocation by its own repository."""
    if arguments and arguments[0] == "local-default":
        return BLOCK_REASON
    if arguments and arguments[0] == "default-branch":
        cwd, source = semantic_commit_repo(arguments, base, base_source)
        location = f"Resolved repository: {cwd} (from {source})."
        rejection = default_branch_rejection(probe, arguments, cwd)
        if not rejection:
            return ""
        return f"{MARK_BLOCKED} {location} {rejection} {POLICY} {REPO_HINT}"
    authors_commit, _writes_files, _repo = semantic_commit_invocation_effects(
        arguments
    )
    if not arguments or not authors_commit:
        return ""
    cwd, source = semantic_commit_repo(arguments, base, base_source)
    location = f"Resolved repository: {cwd} (from {source})."
    if arguments[0] not in {"commit", "fixup", "squash"}:
        return ""
    branch = current_branch(probe, cwd)
    # This check only ever needs to disprove that `branch` is the default, so
    # it reads the resolution directly rather than through `default_branch`,
    # which withholds an uncorroborated name from callers that need proof in
    # both directions. Collapsing uncorroborated to "unreadable" here refused
    # every managed worktree on a repository whose primary checkout was parked
    # off the default branch.
    resolution = resolve_default_branch(probe, cwd)
    evidence = classification_evidence(
        "governed-authoring-target",
        f"semantic-commit {arguments[0]}",
        context_source=source,
    )
    if resolution.unknown:
        return unresolved(
            f"{evidence} {location} {missing_cached_head_detail(cwd)} {REPO_HINT}"
        )
    if not branch:
        return unresolved(
            f"{evidence} {location} Its checked-out branch could not be read "
            f"(detached HEAD or no checkout). {REPO_HINT}"
        )
    if not resolution.corroborated:
        # The default is one of the candidate names. That is enough to clear a
        # branch which is none of them, and never enough to condemn one.
        if branch not in resolution.candidates:
            return ""
        return unresolved(
            f"{evidence} {location} The cached default branch is not "
            "corroborated by the primary worktree, and this branch is one of "
            "the candidate names. Return the primary checkout to the default "
            "branch, or refresh the cache with `git remote set-head origin "
            f"--auto`. {REPO_HINT}"
        )
    if branch == resolution.name:
        return f"{MARK_BLOCKED} {evidence} {location} {POLICY}"
    return ""


def update_ref_target(arguments: list[str]) -> str | None:
    """Return the single ref target, or None for an ambiguous update-ref shape."""
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token in {"-h", "--help"}:
            return ""
        if token in {"-m", "--message"}:
            index += 2
            continue
        if token.startswith("--message="):
            index += 1
            continue
        if token in {"--create-reflog", "-d", "--delete", "-z"}:
            index += 1
            continue
        if token in {"--stdin", "--no-deref"}:
            return None
        if token.startswith("-"):
            return None
        return token
    return None


PULL_PREVIEW_FLAGS = frozenset(
    {"--dry-run", "-v", "--verbose", "-q", "--quiet", "--all", "--tags", "--no-tags"}
)


def git_rewrite_is_non_authoring(subcommand: str, arguments: list[str]) -> bool:
    """Recognize the existing no-authoring forms without checkout probes."""
    if subcommand in {"merge", "cherry-pick"} and arguments in (
        ["--abort"], ["--quit"],
    ):
        return True
    if arguments in (["-h"], ["--help"]):
        return True
    options = arguments[: arguments.index("--")] if "--" in arguments else arguments
    if subcommand == "pull":
        # Fetches in preview mode and stops before any merge or rebase. Other
        # flags must be known value-less ones: a value option such as `-X` or
        # `-s` could take `--dry-run` as its value and still fast-forward.
        return "--dry-run" in options and all(
            not token.startswith("-") or token in PULL_PREVIEW_FLAGS
            for token in options
        )
    return subcommand == "reset" and (
        not arguments
        or ("--" in arguments and arguments.index("--") < len(arguments) - 1)
        or reset_target_is_head(options)
    )


def reset_target_is_head(options: list[str]) -> bool:
    """A reset to the current commit (or with no commit) never moves the branch.

    Operands after the commit are paths. Any other first operand, including a
    dynamic word or a value option's separate argument, stays an authoring reset.
    """
    operands = [token for token in options if not token.startswith("-")]
    return not operands or operands[0] in {"HEAD", "@"}


def git_default_branch_rewrite_targets_default(
    probe: GitProbe,
    subcommand: str,
    arguments: list[str],
    cwd: Path,
    config_arguments: list[str],
) -> bool | None:
    """Classify raw ref/commit-producing Git paths that could bypass delivery."""
    if subcommand not in GIT_DEFAULT_BRANCH_REWRITE_COMMANDS:
        return False
    if git_rewrite_is_non_authoring(subcommand, arguments):
        return False

    expected = default_branch(probe, cwd, config_arguments=config_arguments)
    if not expected:
        return None

    current = current_branch(probe, cwd, config_arguments)
    if subcommand != "update-ref":
        if not current:
            return None
        if current != expected:
            return False
        # Raw merge/pull cannot prove publication from local state alone:
        # remote-tracking refs are locally writable and pull accepts local
        # repository paths. The governed sync-default owner performs the
        # remote-bound verification before moving the local default branch.
        return True

    target = update_ref_target(arguments)
    if target is None:
        return None
    if not target:
        return False
    if target in {"HEAD", "@"}:
        if not current:
            return None
        return current == expected
    if target.startswith("refs/heads/"):
        return target.removeprefix("refs/heads/") == expected
    if target.startswith("heads/"):
        return target.removeprefix("heads/") == expected
    if target.startswith("refs/"):
        return False
    return target == expected


def default_branch_rejection(
    probe: GitProbe, arguments: list[str], cwd: Path
) -> str:
    """Return why this is not the exact governed default-branch shape, else ""."""
    value_options = {
        "-m",
        "--message",
        "-F",
        "--message-file",
        "--expect-head",
        "--receipt-out",
        "--repo",
        "--format",
        "--type",
        "--scope",
        "--subject",
        "--body-bullet",
        "--bullet",
        "--trailer",
        "--max-header-width",
    }
    flag_options = {
        "--json",
        "--dry-run",
        "--automation",
        "--non-interactive",
        "--signoff",
        "--auto-fix",
    }
    unsupported = {
        "--amend",
        "--allow-empty",
        "--message-only",
        "--no-edit",
        "--message-out",
        "--no-progress",
        "--quiet",
        "--expected-branch",
        "--remote-mode",
    }
    values: dict[str, list[str]] = {}
    flags: set[str] = set()
    index = 1
    while index < len(arguments):
        token = arguments[index]
        if token in {"-h", "--help"}:
            return ""
        if token in unsupported:
            return f"default-branch does not support `{token}`."
        if token in flag_options:
            canonical = "--automation" if token == "--non-interactive" else token
            if canonical in flags and canonical not in {"--dry-run"}:
                return f"`{canonical}` is duplicated."
            flags.add(canonical)
            index += 1
            continue
        if token in value_options:
            if index + 1 >= len(arguments):
                return f"`{token}` has no value."
            canonical = {
                "-m": "--message",
                "-F": "--message-file",
                "--bullet": "--body-bullet",
            }.get(token, token)
            values.setdefault(canonical, []).append(arguments[index + 1])
            index += 2
            continue
        return f"`{token}` is not a supported default-branch argument."

    for singleton in (
        "--message",
        "--message-file",
        "--expect-head",
        "--receipt-out",
        "--repo",
        "--format",
        "--type",
        "--scope",
        "--subject",
        "--max-header-width",
    ):
        if len(values.get(singleton, [])) > 1:
            return f"`{singleton}` is duplicated."
    if values.get("--message") and values.get("--message-file"):
        return "`--message` and `--message-file` are mutually exclusive."
    if (
        values.get("--message") or values.get("--message-file")
    ) and any(
        values.get(option)
        for option in (
            "--type",
            "--scope",
            "--subject",
            "--body-bullet",
        )
    ):
        return (
            "A complete `--message` or `--message-file` cannot be combined "
            "with structured message fields."
        )
    if "--json" in flags and values.get("--format"):
        return "`--json` and `--format` are duplicate output formats."
    output_format = values.get("--format", ["text"])[0]
    if output_format not in {"text", "json"}:
        return f"`--format {output_format}` is not supported."

    expected_head = values.get("--expect-head", [""])[0]
    if len(expected_head) not in {40, 64} or any(
        character not in "0123456789abcdef" for character in expected_head
    ):
        return "Its `--expect-head` is not a full lowercase object id."

    repo = values.get("--repo", [""])[0]
    if not repo:
        return "It carries no explicit `--repo`."
    repo_path = Path(repo).expanduser()
    if not repo_path.is_absolute():
        return "Its `--repo` is not an absolute path."
    try:
        if repo_path.resolve(strict=True) != cwd.resolve(strict=True):
            return "Its explicit `--repo` did not resolve to the classified repository."
    except OSError:
        return "Its explicit `--repo` could not be resolved."

    dry_run = "--dry-run" in flags
    receipt = values.get("--receipt-out", [""])[0]
    if dry_run and receipt:
        return "`--receipt-out` is not accepted with `--dry-run`."
    if dry_run:
        receipt_path = None
    elif not receipt:
        return "It carries no mutation `--receipt-out`."
    else:
        receipt_path = Path(receipt).expanduser()
    if receipt_path is not None and (
        not receipt_path.is_absolute() or not receipt_path.parent.exists()
    ):
        return (
            "Its `--receipt-out` is not an absolute path with an existing parent."
        )
    if receipt_path is not None and receipt_path.exists():
        return "Its `--receipt-out` does not name a new file."
    if receipt_path is not None and receipt_path.parent.is_symlink():
        return "Its `--receipt-out` parent is a symlink."
    try:
        repository = cwd.resolve(strict=True)
        receipt_parent = (
            receipt_path.parent.resolve(strict=True)
            if receipt_path is not None
            else None
        )
    except OSError:
        return "The repository or the receipt directory could not be read."
    if receipt_parent is not None and (
        receipt_parent == repository or repository in receipt_parent.parents
    ):
        return (
            "Its `--receipt-out` is inside the repository; allocate the receipt "
            "outside it through `agent-out`."
        )
    head = probe.run(repository, "rev-parse", "--verify", "HEAD")
    git_dir = probe.run(
        repository, "rev-parse", "--path-format=absolute", "--git-dir"
    )
    common_dir = probe.run(
        repository, "rev-parse", "--path-format=absolute", "--git-common-dir"
    )
    if not all(
        result is not None and result.returncode == 0
        for result in (head, git_dir, common_dir)
    ):
        return "The repository did not answer the required Git reads."
    assert head is not None and git_dir is not None and common_dir is not None
    try:
        git_directory = Path(git_dir.stdout.strip()).resolve(strict=True)
        common_directory = Path(common_dir.stdout.strip()).resolve(strict=True)
        primary = git_directory == common_directory
    except OSError:
        return "The repository's Git directories could not be compared."
    if not primary:
        return "The repository is a linked worktree, not the primary checkout."
    branch = current_branch(probe, repository)
    if not branch:
        return "The repository has no attached branch."
    actual_head = head.stdout.strip()
    if actual_head != expected_head:
        return (
            f"Its HEAD is {actual_head[:12]}, not the `--expect-head` "
            f"{expected_head[:12]}."
        )
    staged = probe.run(
        repository,
        "diff",
        "--cached",
        "--name-only",
        "-z",
        "--diff-filter=ACDMRTUXB",
    )
    if (
        staged is None
        or staged.returncode != 0
        or not any(path for path in staged.stdout.split("\0") if path)
    ):
        return "The repository has no staged changes."
    status = probe.run(repository, "status", "--porcelain", "--untracked-files=all")
    if status is None or status.returncode != 0:
        return "The repository status could not be read."
    if any(
        line.startswith("??")
        or (len(line) > 1 and line[1] != " ")
        for line in status.stdout.splitlines()
    ):
        return "The repository has unstaged or untracked changes."
    for marker in (
        "MERGE_HEAD",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "BISECT_LOG",
        "rebase-merge",
        "rebase-apply",
    ):
        if (git_directory / marker).exists():
            return f"The repository has a Git operation in progress ({marker})."
    remotes = probe.run(repository, "remote")
    if remotes is None or remotes.returncode != 0:
        return "The repository's configured remotes could not be read."
    configured = [line for line in remotes.stdout.splitlines() if line.strip()]
    branch_remote = probe.run(
        repository, "config", "--get", f"branch.{branch}.remote"
    )
    branch_merge = probe.run(
        repository, "config", "--get", f"branch.{branch}.merge"
    )
    remote_value = (
        branch_remote.stdout.strip()
        if branch_remote is not None and branch_remote.returncode == 0
        else ""
    )
    merge_value = (
        branch_merge.stdout.strip()
        if branch_merge is not None and branch_merge.returncode == 0
        else ""
    )
    if not configured:
        if remote_value or merge_value:
            return "Remote-free default identity has stale upstream metadata."
        return ""
    if remote_value not in configured or remote_value == ".":
        return "Its configured upstream remote is not authoritative."
    if merge_value != f"refs/heads/{branch}":
        return "Its configured upstream branch does not match the checked-out branch."
    upstream = probe.run(
        repository,
        "rev-parse",
        "--abbrev-ref",
        "--symbolic-full-name",
        "@{upstream}",
    )
    expected_upstream = f"{remote_value}/{branch}"
    if (
        upstream is None
        or upstream.returncode != 0
        or upstream.stdout.strip() != expected_upstream
    ):
        return "Its configured upstream cached ref is not authoritative."
    cached_default = probe.run(
        repository,
        "symbolic-ref",
        "--quiet",
        "--short",
        f"refs/remotes/{remote_value}/HEAD",
    )
    if (
        cached_default is None
        or cached_default.returncode != 0
        or cached_default.stdout.strip() != expected_upstream
    ):
        return "Its checked-out branch is not the authoritative cached default branch."
    upstream_head = probe.run(
        repository, "rev-parse", "--verify", "@{upstream}^{commit}"
    )
    if (
        upstream_head is None
        or upstream_head.returncode != 0
        or upstream_head.stdout.strip() != actual_head
    ):
        return "Its current HEAD is not aligned with the cached default-branch upstream."
    return ""


def trusted_managed_cli_invocation(raw: str, name: str) -> bool:
    """Require an exact invocation of the active trusted managed CLI."""
    candidate = shutil.which(name)
    if raw == name:
        if not candidate or not os.path.isabs(candidate):
            return False
        invoked = candidate
    elif os.path.isabs(raw):
        invoked = raw
    else:
        return False
    try:
        lexical = os.path.abspath(invoked)
        resolved = os.path.realpath(invoked)
    except OSError:
        return False
    if not os.path.isfile(resolved) or not os.access(resolved, os.X_OK):
        return False

    trusted_roots = {
        os.path.realpath(item)
        for item in os.environ.get("AGENT_RUNTIME_TRUSTED_CLI_ROOT", "").split(
            os.pathsep
        )
        if os.path.isabs(item) and os.path.isdir(item)
    }
    session_bin = os.environ.get("AGENT_SESSION_BIN", "").strip()
    if (
        session_bin
        and os.path.isabs(session_bin)
        and os.path.basename(session_bin) == "agent-session"
        and os.path.isfile(os.path.realpath(session_bin))
        and os.access(os.path.realpath(session_bin), os.X_OK)
    ):
        trusted_roots.add(os.path.realpath(os.path.dirname(session_bin)))
    for root in trusted_roots:
        try:
            if os.path.commonpath((resolved, root)) == root:
                return True
        except ValueError:
            continue
    if not candidate or not os.path.isabs(candidate) or os.path.realpath(candidate) != resolved:
        return False
    lexical_dir = os.path.realpath(os.path.dirname(lexical))
    if (
        (lexical_dir == "/usr/bin" or (name == "git" and lexical_dir == "/bin"))
        and resolves_within_its_directory(lexical, resolved)
    ):
        return True
    if is_managed_cli_home_bin(lexical_dir) and resolves_within_its_directory(lexical, resolved):
        return True
    for prefix in ("/opt/homebrew", "/home/linuxbrew/.linuxbrew", "/usr/local"):
        if os.path.dirname(lexical) != os.path.join(prefix, "bin"):
            continue
        cellar = os.path.join(prefix, "Cellar", "git" if name == "git" else "nils-cli")
        try:
            return resolves_within_its_directory(
                lexical, resolved
            ) or os.path.commonpath((resolved, cellar)) == cellar
        except ValueError:
            return False
    return False


def normalized_branch(value: str, current: str) -> str:
    value = value.lstrip("+")
    if value in {"HEAD", "@"}:
        return current
    for prefix in ("refs/heads/", "heads/"):
        if value.startswith(prefix):
            return value[len(prefix) :]
    return value


def refspec_targets_default(refspec: str, default: str, current: str) -> bool:
    refspec = refspec.lstrip("+")
    # A lone colon is Git's "matching branches" refspec. It can update the
    # default branch alongside every other same-named local/remote branch.
    if refspec == ":":
        return True
    if ":" in refspec:
        # Git reads the destination after the last colon.
        source, destination = refspec.rsplit(":", 1)
        target = normalized_branch(destination, current)
    else:
        source = refspec
        target = normalized_branch(source, current)
    if not target and source:
        return False
    if "*" in target:
        return fnmatch.fnmatch(default, target)
    return target == default


def refspec_destination_is_branch(refspec: str) -> bool | None:
    """Whether a refspec's destination is a branch, when that is decidable.

    This is deliberately separate from asking *which* branch a refspec targets.
    That question has no answer for a wildcard, for a destination needing a
    current-branch lookup, and for a destination that is not a branch at all —
    but only the last of those is provable while knowing nothing about the
    remote, and it is the one that keeps tag and note pushes classifiable.

    Returns True for a branch destination, False when the destination provably
    cannot be a branch, and None when the shape does not settle it.
    """
    value = refspec.lstrip("+")
    if not value:
        return None
    # Git's matching refspec pushes every same-named branch.
    if value == ":":
        return True
    destination = value.rsplit(":", 1)[-1]
    if not destination:
        # A delete refspec (`:name`) names its target on the other side.
        source = value.rsplit(":", 1)[0]
        return refspec_destination_is_branch(source) if source else None
    if destination in {"HEAD", "@"}:
        return True
    for prefix in ("refs/heads/", "heads/"):
        if destination.startswith(prefix):
            return True
    if destination.startswith("refs/") or destination.startswith("tags/"):
        # A fully qualified ref outside refs/heads/ — a tag, a note, a
        # replacement — cannot be a branch whatever the default branch is.
        return False
    # A bare name is resolved by Git against the remote and may well be a
    # branch, so it settles nothing here.
    return None


# Greedy, so that a brace nested in the list does not hide the list around it.
BRACE_EXPANSION_RE = re.compile(r"\{.*(?:,|\.\.).*\}")


def refspec_destination_is_expanded(refspec: str) -> bool:
    """Whether a shell expansion decides any part of a refspec's destination.

    Literal text around the expansion proves nothing, so there is no exception
    for `feat/$NAME` or `refs/tags/$TAG`. Git takes the destination after the
    last colon, so `TAG=v1:main` makes the second one push to `main`; unquoted,
    `NAME="x main"` splits the first into two refspecs. The parsed word no
    longer says whether it was quoted.
    """
    destination = refspec.rsplit(":", 1)[-1]
    braces = BRACE_EXPANSION_RE.search(refspec)
    return (
        "$" in destination
        or "`" in destination
        # The last colon belongs to the expansion itself, as in `${B:-main}`.
        or ("${" in refspec and "}" in destination)
        or bool(braces and braces.end() > len(refspec) - len(destination))
    )


def push_shape(arguments: list[str]) -> tuple[bool, bool, bool, bool, str, list[str]]:
    """Return dry-run, all/mirror, delete, tags-only, remote, and refspecs."""
    dry_run = False
    all_or_mirror = False
    delete = False
    tags_only = False
    repository = ""
    positionals: list[str] = []
    options_done = False
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if not options_done and token == "--":
            options_done = True
            index += 1
            continue
        if not options_done and token.startswith("-") and token != "-":
            if token == "--dry-run":
                dry_run = True
            if token in {"--all", "--mirror"}:
                all_or_mirror = True
            if token == "--tags":
                tags_only = True
            if token == "--delete":
                delete = True
            if token == "--repo" and index + 1 < len(arguments):
                repository = arguments[index + 1]
                index += 2
                continue
            if token.startswith("--repo="):
                repository = token.split("=", 1)[1]
                index += 1
                continue
            if token in PUSH_OPTIONS_WITH_VALUE:
                index += 2
                continue
            if token.startswith(PUSH_OPTIONS_WITH_VALUE_PREFIXES):
                index += 1
                continue
            if not token.startswith("--"):
                cluster = token[1:]
                consumed_next = False
                for position, option in enumerate(cluster):
                    if option == "n":
                        dry_run = True
                    elif option == "d":
                        delete = True
                    elif option == "o":
                        consumed_next = position + 1 == len(cluster)
                        break
                index += 2 if consumed_next and index + 1 < len(arguments) else 1
                continue
            index += 1
            continue
        positionals.append(token)
        index += 1
    if repository:
        return dry_run, all_or_mirror, delete, tags_only, repository, positionals
    if positionals:
        return (
            dry_run,
            all_or_mirror,
            delete,
            tags_only,
            positionals[0],
            positionals[1:],
        )
    return dry_run, all_or_mirror, delete, tags_only, "origin", []


def push_is_non_publishing(arguments: list[str]) -> bool:
    """A dry run, or help as the whole argv, publishes nothing.

    An unquoted expansion can give no word. In `-o $X --dry-run`, the option
    then becomes the value of `-o`, so only a dry run before it is certain.
    """
    certain = itertools.takewhile(
        lambda word: not (
            isinstance(word, UnreadableWord)
            and not word.quoted
            or BRACE_EXPANSION_RE.search(word)
        ),
        arguments,
    )
    return push_shape(list(certain))[0] or arguments in (["-h"], ["--help"])


# With no explicit refspec, Git may select a destination from
# remote.<name>.push, branch pushRemote/upstream, remote.pushDefault, and
# push.default. The checked-out branch alone cannot prove the destination is
# non-default, so callers must spell out a safe feature refspec.
NO_REFSPEC_DETAIL = (
    "no refspec was given, so the destination comes from `push.default`, "
    "`remote.pushDefault`, or a configured push refspec"
)


def push_classification(
    probe: GitProbe,
    arguments: list[str],
    cwd: Path,
    config_arguments: list[str],
) -> tuple[bool | None, str]:
    """Classify a push, and name the condition when it cannot be classified."""
    dry_run, all_or_mirror, _delete, tags_only, remote, refspecs = push_shape(arguments)
    if dry_run:
        if push_is_non_publishing(arguments):
            return False, ""
        return None, (
            "a shell expansion comes before the dry-run option and can change "
            "what that option means. Put `--dry-run` first, as in `git push "
            "--dry-run origin HEAD:feat/topic`"
        )
    if tags_only and refspecs in ([], ["}"]):
        return False, ""
    # An all-refs or mirror push moves every branch there is, so it needs no
    # default-branch name to be proven bad.
    if all_or_mirror:
        return True, ""
    # In zsh, the first `}` ends the block in `{ git push origin }`.
    if refspecs[:1] == ["}"]:
        return None, NO_REFSPEC_DETAIL
    # Decided before the non-branch exit below, because an expansion can also
    # turn a tag destination into a branch.
    if any(refspec_destination_is_expanded(refspec) for refspec in refspecs):
        return None, (
            "a shell expansion decides its refspec destination, so it could be "
            "the default branch. Write the branch name literally, as in `git "
            "push origin HEAD:feat/topic`"
        )
    # A push whose every destination is outside refs/heads/ cannot move a
    # branch, whatever the default branch turns out to be. Deciding this first
    # keeps tag and note pushes classifiable on a remote nothing is known about.
    if refspecs and all(
        refspec_destination_is_branch(refspec) is False for refspec in refspecs
    ):
        return False, ""

    resolution = resolve_default_branch(probe, cwd, remote, config_arguments)
    if resolution.unknown:
        return None, (
            f"remote `{remote}` has no cached default branch, so no branch "
            f"destination can be checked against it. Cache it with `git remote "
            f"set-head {remote} --auto`. If that fails because the remote has "
            "no branches yet, the remote is empty and no push surface can "
            "publish its first branch; that needs a governed bootstrap publish, "
            "not a raw push"
        )
    current = current_branch(probe, cwd, config_arguments)

    if not resolution.corroborated:
        # The default is one of the candidate names. That is enough to clear a
        # destination which is none of them, and never enough to condemn one.
        if not refspecs:
            return None, NO_REFSPEC_DETAIL
        # `refspec_targets_default` already resolves HEAD, the matching
        # refspec, and wildcards against a candidate, so a destination that
        # matches no candidate is safe under either hypothesis. Delete refspecs
        # are named the same way and need no separate rule.
        if any(
            refspec_targets_default(refspec, candidate, current)
            for refspec in refspecs
            for candidate in resolution.candidates
        ):
            return None, (
                f"the cached default branch of remote `{remote}` is not "
                "corroborated by the primary worktree, and this destination is "
                "one of the candidate names"
            )
        return False, ""

    default = resolution.name
    if refspecs:
        # `--delete origin <ref>` and `origin :<ref>` ask the same question, so
        # they take the same answer. Classifying deletes by name alone would
        # miss a wildcard: `normalized_branch` returns the pattern unchanged, so
        # `--delete origin '*'` compared unequal to the default and was admitted.
        return (
            any(
                refspec_targets_default(refspec, default, current)
                for refspec in refspecs
            ),
            "",
        )
    return None, NO_REFSPEC_DETAIL


def push_targets_default(
    probe: GitProbe,
    arguments: list[str],
    cwd: Path,
    config_arguments: list[str],
) -> bool | None:
    return push_classification(probe, arguments, cwd, config_arguments)[0]


def rewrite_verdict_reason(
    subcommand: str, target: bool | None, detail: str = ""
) -> str:
    """Name what a default-branch rewrite verdict resolved, and its remedy."""
    if target is False:
        return ""
    # `merge` and `pull` on the default branch are almost always an attempt to
    # sync it, so name the surface that does exactly that. The general policy
    # stays, because the command really would move the default branch.
    remedy = f"{POLICY} {REMEDY_SYNC_DEFAULT}" if subcommand in {
        "merge",
        "pull",
    } else POLICY
    if target is True:
        return (
            f"{MARK_BLOCKED} `git {subcommand}` would move the checked-out "
            f"default branch. {remedy}"
        )
    detail = detail or "the default branch or the checked-out branch could not be read."
    return (
        f"{AMBIGUOUS_PREFIX} `git {subcommand}` was not classified: {detail} "
        f"{remedy}"
    )


def push_verdict_reason(target: bool | None, detail: str = "") -> str:
    """Name what a push verdict resolved, with a remedy for that push."""
    if target is False:
        return ""
    if target is True:
        return (
            f"{MARK_BLOCKED} This push resolves to the remote's default branch. "
            f"{POLICY}"
        )
    # An unverified verdict is only actionable if it says which condition
    # tripped; "could not be resolved" sends a caller to surfaces that fail the
    # same way.
    condition = (
        f"The destination branch of this push was not classified: {detail}."
        if detail
        else "The destination branch of this push could not be resolved from "
        "its arguments and configuration."
    )
    return f"{AMBIGUOUS_PREFIX} {condition} {REMEDY_FEATURE_PUSH}"


def push_syntax_finding(invocation: list[str], simple_command: list[str]) -> str:
    """Return the first text of a push that a shell can read differently."""
    for word in invocation:
        if isinstance(word, UnreadableWord):
            return word.finding
    return getattr(simple_command, "syntax_finding", "")


def unreadable_push_reason(finding: str) -> str:
    return (
        f"{UNREADABLE_PREFIX} a shell can expand or split {shell_word_label(finding)}, "
        f"or read it differently from this hook. {REMEDY_UNREADABLE_PUSH}"
    )


def unreadable_boundary_reason(finding: str) -> str:
    return (
        f"{UNREADABLE_PREFIX} {shell_word_label(finding)} makes it uncertain where "
        "the push, or the text around it, begins and ends. Run the push in a "
        f"separate tool call. {REMEDY_UNREADABLE_PUSH}"
    )


def invocation_block_reason(
    probe: GitProbe,
    invocation: list[str],
    base: Path,
    *,
    environment_safe: bool = True,
    target_resolved: bool = True,
    base_source: str = "the tool workdir",
    base_diagnostic: str = "",
    context_note: str = "",
    git_assignment_unsafe: bool = False,
    syntax_finding: str = "",
) -> str:
    def unclassifiable(detail: str) -> str:
        """An unverified verdict, preferring the concrete tripped condition."""
        return f"{AMBIGUOUS_PREFIX} {context_note or detail}"

    if not invocation:
        return ""
    executable = PurePosixPath(invocation[0]).name
    if executable == OPAQUE_NESTED_SHELL_COMMAND:
        return unclassifiable(
            "A nested shell hides the command that would run. " + POLICY
        )
    if executable == "semantic-commit":
        if not trusted_managed_cli_invocation(
            invocation[0], "semantic-commit"
        ):
            return (
                f"{MARK_BLOCKED} Blocked an untrusted `semantic-commit` executable. Invoke the "
                "active managed CLI by its exact command name or trusted absolute "
                "path."
            )
        if len(invocation) > 1 and shell_word_is_dynamic(invocation[1]):
            return unresolved(
                f"{classification_evidence('opaque-governed-operation', 'semantic-commit dynamic')} "
                "The semantic-commit operation depends on shell expansion; use a "
                "literal read-only or authoring mode."
            )
        authors_commit, _writes_files, _effects_repo = (
            semantic_commit_invocation_effects(invocation[1:])
        )
        _read_only, explicit_repo = semantic_commit_invocation_state(invocation[1:])
        explicit_absolute_repo = bool(
            environment_safe
            and explicit_repo
            and Path(explicit_repo).is_absolute()
        )
        if authors_commit and not target_resolved and not explicit_absolute_repo:
            operation = (
                f"semantic-commit {invocation[1]}"
                if len(invocation) > 1
                else "semantic-commit <unknown>"
            )
            evidence = classification_evidence(
                "governed-authoring-target",
                operation,
                context_source=base_source,
                diagnostic=base_diagnostic,
            )
            if git_assignment_unsafe:
                return unresolved(
                    f"{evidence} A Git environment assignment prevents resolving "
                    "the authoring target. Drop the `GIT_*` assignments; the "
                    "identity profile supplies the author, committer, and signing."
                )
            return unresolved(
                f"{evidence} The command context could not attest the repository "
                "where this commit lands, so its repository was not "
                "classified. Run it as the only command of one `exec_command` "
                "call with an absolute `workdir`, or bind it explicitly. "
                f"{REPO_HINT}"
            )
        return semantic_commit_block_reason(probe, invocation[1:], base, base_source)
    if executable == "git":
        (
            cwd,
            subcommand,
            action,
            config_arguments,
            context_valid,
            absolute_chdir,
        ) = git_context(invocation[1:], base)
        if shell_word_is_dynamic(subcommand):
            return unresolved(
                f"{classification_evidence('opaque-governed-operation', 'git dynamic')} "
                "The Git subcommand depends on shell expansion; use a literal "
                "read-only or delivery operation."
            )
        if subcommand == "push" and push_is_non_publishing(action):
            return ""
        if subcommand in GIT_RAW_PUBLISH_COMMANDS:
            return unclassifiable(raw_publish_detail(subcommand))
        known_builtin = (
            subcommand != "push" and subcommand in probe.builtin_commands()
        )
        if known_builtin and subcommand not in GIT_DEFAULT_BRANCH_REWRITE_COMMANDS:
            return ""
        if not environment_safe or not context_valid:
            return unclassifiable(
                f"Command-local Git context can move where `git {subcommand}` "
                f"applies. {POLICY}"
            )
        needs_repository_attestation = (
            (
                subcommand in GIT_DEFAULT_BRANCH_REWRITE_COMMANDS
                and not git_rewrite_is_non_authoring(subcommand, action)
            )
            or subcommand == "push"
            or not known_builtin
        )
        if (
            needs_repository_attestation
            and not target_resolved
            and not absolute_chdir
        ):
            evidence = classification_evidence(
                "governed-authoring-target",
                f"git {subcommand or '<unknown>'}",
                context_source=base_source,
                diagnostic=base_diagnostic,
            )
            return unclassifiable(
                f"{evidence} The command context could not attest the repository "
                "where this Git operation applies. Pass an absolute `git -C "
                "/path/to/repository ...` target or run the Git command in a "
                "separate tool call with that worktree as its workdir."
                + (f" {MERGE_WORKTREE_HINT}" if subcommand == "merge" else "")
            )
        def rewrite_reason(subcommand: str, action: list[str]) -> str:
            target = git_default_branch_rewrite_targets_default(
                probe, subcommand, action, cwd, config_arguments
            )
            detail = (
                unreadable_default_detail(probe, cwd, config_arguments)
                if target is None
                else ""
            )
            return rewrite_verdict_reason(subcommand, target, detail)

        if known_builtin:
            return rewrite_reason(subcommand, action)
        resolved = resolve_git_alias(
            probe, cwd, subcommand, action, config_arguments
        )
        if resolved is None:
            return unclassifiable(
                f"The Git alias `{subcommand}` could not be expanded to a "
                f"classifiable command. {POLICY}"
            )
        subcommand, action = resolved
        if subcommand in GIT_RAW_PUBLISH_COMMANDS:
            return unclassifiable(raw_publish_detail(subcommand))
        if subcommand != "push":
            if subcommand in GIT_DEFAULT_BRANCH_REWRITE_COMMANDS:
                return rewrite_reason(subcommand, action)
            return ""
        if push_is_non_publishing(action):
            return ""
        target, detail = push_classification(probe, action, cwd, config_arguments)
        if syntax_finding and target is not True:
            return unreadable_push_reason(syntax_finding)
        reason = push_verdict_reason(target, detail)
        if reason.startswith(AMBIGUOUS_PREFIX) and context_note:
            return f"{AMBIGUOUS_PREFIX} {context_note}"
        return reason
    return ""


def candidate_block_reason(
    probe: GitProbe,
    simple_command: list[str],
    cwd: Path,
    candidate: list[str],
    *,
    inherited_environment_commands: tuple[tuple[str, ...], ...] = (),
    shell_context_safe: bool,
    directory_resolved: bool,
    base_resolved: bool,
    base_source: str,
    base_diagnostic: str,
) -> str:
    """Classify one invocation shape of a simple command in its own context."""
    environment_commands = (
        *inherited_environment_commands,
        tuple(simple_command),
    )
    if any(
        command_local_path_override(list(command), candidate)
        for command in environment_commands
    ):
        return (
            f"{MARK_BLOCKED} Blocked a command-local `PATH` override around a governed "
            "executable. Invoke the active managed CLI without executable "
            "retargeting."
        )
    command_safe = all(
        command_local_git_environment_is_safe(list(command), candidate)
        for command in environment_commands
    )
    return invocation_block_reason(
        probe,
        candidate,
        cwd,
        environment_safe=command_safe and shell_context_safe,
        git_assignment_unsafe=not command_safe and any(
            is_assignment(token)
            and token.split("=", 1)[0].startswith("GIT_")
            and not command_local_git_environment_is_safe([token, *candidate], candidate)
            for command in environment_commands
            for token in command
        ),
        target_resolved=command_safe
        and (
            (shell_context_safe and base_resolved)
            or (not shell_context_safe and directory_resolved)
        ),
        base_source=base_source,
        base_diagnostic=base_diagnostic,
        # When an earlier command moved the shell context, that — not the Git
        # command itself — is the discriminator, so it is what the message names.
        context_note="" if shell_context_safe else REMEDY_SHELL_CONTEXT,
        syntax_finding=push_syntax_finding(candidate, simple_command),
    )


def command_block_reason(command: str, base: Path, **context: Any) -> str:
    """Return the refusal of a command, preferring a proven violation."""
    unreadable: list[str] = []
    reason = classified_block_reason(command, base, unreadable, **context)
    if unreadable and not reason.startswith(MARK_BLOCKED):
        return unreadable[0]
    return reason


def classified_block_reason(
    command: str,
    base: Path,
    unreadable: list[str],
    *,
    base_source: str = "the tool workdir",
    base_resolved: bool = True,
    base_diagnostic: str = "",
    watch_shell_depth: int = 0,
    probe: GitProbe | None = None,
    inherited_environment_commands: tuple[tuple[str, ...], ...] = (),
    initial_shell_context_safe: bool = True,
    initial_executable_resolution_safe: bool = True,
    initial_executable_resolution_tainted: bool = False,
    initial_directory_resolved: bool = True,
    initial_repository_context_unresolved: bool = False,
    initial_executable_identity_unresolved: bool = False,
) -> str:
    """Return the first refusal, and add those for syntax to ``unreadable``."""
    probe = probe or GitProbe()
    shell_context_safe = initial_shell_context_safe
    executable_resolution_safe = initial_executable_resolution_safe
    executable_resolution_tainted = initial_executable_resolution_tainted
    # The command that tainted executable resolution, named in the refusal.
    resolution_taint_source = ""
    repository_context_unresolved = initial_repository_context_unresolved
    executable_identity_unresolved = initial_executable_identity_unresolved
    # Keep the raw spelling for narrow proofs that depend on the actual shell
    # structure rather than quote-stripped argv.
    source = command.strip(" \t\n")
    static_tokens = static_shell_tokens(source) if "&&" in source or "case" in source else []
    classified_source = delivery_control_source(source, static_tokens)
    scoped_commands = scoped_simple_commands_with_nested_shells(
        classified_source if classified_source != source else command,
        strict=True,
        drop_redirections=True,
    )
    literal_commit_edge = (
        not inherited_environment_commands
        and initial_shell_context_safe
        and initial_directory_resolved
        and initial_executable_resolution_safe
        and not initial_executable_resolution_tainted
        and len(scoped_commands) == 2
        and literal_worktree_commit_prefix(static_tokens, base, base_resolved, probe)
    )
    # A nested shell hides where its own `cd` stops applying, so a resolved
    # directory is only trustworthy across a flat command sequence.
    resolves_directories = not any(
        nested_shell_payload(invocation_tokens(tokens, preserve_launchers=PROCESS_LAUNCH_WRAPPERS))
        for tokens, _scope in scoped_commands
    )
    directory_resolved = initial_directory_resolved
    cwd = base
    # A command substitution body runs in a subshell: shell state it changes
    # applies to later commands of the same body only. Entering a body saves
    # the enclosing state and leaving it restores that state, so the command
    # a substitution expands keeps the classification it would have alone.
    saved_scopes: list[tuple[tuple[int, ...], tuple[Any, ...]]] = []
    for index, (simple_command, scope) in enumerate(scoped_commands):
        if simple_command[0] == UNREADABLE_PUSH_COMMAND:
            unreadable.append(unreadable_boundary_reason(simple_command[1]))
            continue
        while saved_scopes and scope[: len(saved_scopes[-1][0])] != saved_scopes[-1][0]:
            (
                shell_context_safe,
                executable_resolution_safe,
                executable_resolution_tainted,
                resolution_taint_source,
                directory_resolved,
                cwd,
                base_source,
            ) = saved_scopes.pop()[1]
        entered = len(saved_scopes[-1][0]) if saved_scopes else 0
        for level in range(entered + 1, len(scope) + 1):
            saved_scopes.append(
                (
                    scope[:level],
                    (
                        shell_context_safe,
                        executable_resolution_safe,
                        executable_resolution_tainted,
                        resolution_taint_source,
                        directory_resolved,
                        cwd,
                        base_source,
                    ),
                )
            )
        invocation = delivery_invocation_tokens(simple_command)
        if (
            executable_resolution_tainted
            and invocation
            and not invocation[0].startswith("/")
        ):
            word = invocation[1] if invocation[0] == OPAQUE_WRAPPER_COMMAND else invocation[0]
            source = (
                f" ({shell_word_label(resolution_taint_source)})"
                if resolution_taint_source
                else ""
            )
            return unresolved(
                f"{classification_evidence('opaque-shell-resolution', 'dynamic-executable', word=word)} "
                f"Earlier shell state{source} can resolve {shell_word_label(word)} "
                "to `git` or `semantic-commit`; run it in a separate tool call "
                "or invoke it by absolute path."
            )
        (
            watch_payload,
            watch_wrapper_depth_exhausted,
            watch_wrapper_context,
        ) = (
            process_wrapper_watch_shell_payload(simple_command)
        )
        if watch_wrapper_depth_exhausted:
            return unresolved(
                f"{classification_evidence('opaque-watch-shell', 'wrapper-depth-limit')} "
                "A `watch` payload may be hidden beyond the bounded process-wrapper depth."
            )
        simple_command_repository_context_unresolved = (
            repository_context_unresolved
            or watch_wrapper_context.repository_unresolved
        )
        simple_command_executable_identity_unresolved = (
            executable_identity_unresolved
            or watch_wrapper_context.executable_unresolved
        )
        if watch_payload:
            if watch_shell_depth >= SHELL_BUILTIN_UNWRAP_LIMIT:
                return unresolved(
                    f"{classification_evidence('opaque-watch-shell', 'depth-limit')} "
                    "Nested `watch` shell payloads exceed the bounded classifier depth."
                )
            for payload in filter(
                None, (nested_shell_push_payload(watch_payload), watch_payload)
            ):
                reason = classified_block_reason(
                    payload,
                    cwd,
                    unreadable,
                    base_source=base_source,
                    base_resolved=base_resolved,
                    base_diagnostic=base_diagnostic,
                    watch_shell_depth=watch_shell_depth + 1,
                    probe=probe,
                    inherited_environment_commands=(
                        *inherited_environment_commands,
                        tuple(simple_command),
                    ),
                    initial_shell_context_safe=shell_context_safe,
                    initial_executable_resolution_safe=executable_resolution_safe,
                    initial_executable_resolution_tainted=executable_resolution_tainted,
                    initial_directory_resolved=(
                        directory_resolved
                        and not watch_wrapper_context.repository_unresolved
                    ),
                    initial_repository_context_unresolved=(
                        simple_command_repository_context_unresolved
                    ),
                    initial_executable_identity_unresolved=(
                        simple_command_executable_identity_unresolved
                    ),
                )
                if reason:
                    return reason
        waiver = command_waiver_reason(simple_command)
        if process_wrapper_hides_governed_invocation(
            simple_command, invocation
        ):
            return (
                f"{MARK_BLOCKED} Blocked a governed `semantic-commit` authoring invocation "
                "behind a process wrapper. Invoke the active managed CLI "
                "directly so its executable and argv can be verified."
            )
        def classify(candidate: list[str]) -> str:
            if (
                simple_command_executable_identity_unresolved
                and candidate
                and PurePosixPath(candidate[0]).name
                in GOVERNED_CONTEXT_EXECUTABLES
            ):
                return unresolved(
                    f"{classification_evidence('opaque-process-wrapper-executable', 'unresolved-executable-identity')} "
                    "A process wrapper can replace the governed executable or "
                    "its environment; invoke it without environment, root, or "
                    "mount retargeting."
                )
            if (
                simple_command_repository_context_unresolved
                and candidate
                and PurePosixPath(candidate[0]).name
                in GOVERNED_CONTEXT_EXECUTABLES
            ):
                context_reason = candidate_block_reason(
                    probe,
                    simple_command,
                    cwd,
                    candidate,
                    inherited_environment_commands=(
                        inherited_environment_commands
                    ),
                    shell_context_safe=False,
                    directory_resolved=False,
                    base_resolved=False,
                    base_source=base_source,
                    base_diagnostic=base_diagnostic,
                )
                executable = PurePosixPath(candidate[0]).name
                semantic_authors_commit = False
                if executable == "semantic-commit":
                    semantic_authors_commit, _writes, _repo = (
                        semantic_commit_invocation_effects(candidate[1:])
                    )
                if not context_reason and not semantic_authors_commit:
                    return ""
                if (
                    "rule=opaque-governed-operation" in context_reason
                    or "command-local `PATH` override" in context_reason
                    or "untrusted `semantic-commit`" in context_reason
                ):
                    return context_reason
                return unresolved(
                    f"{classification_evidence('opaque-process-wrapper-context', 'unresolved-repository-context')} "
                    "A process wrapper can retarget the repository used by this "
                    "governed operation; invoke it without context-changing "
                    "wrapper options."
                )
            reason = executable_resolution_rejection(
                candidate, executable_resolution_safe
            ) or candidate_block_reason(
                probe,
                simple_command,
                cwd,
                candidate,
                inherited_environment_commands=inherited_environment_commands,
                shell_context_safe=shell_context_safe,
                directory_resolved=directory_resolved,
                base_resolved=base_resolved,
                base_source=base_source,
                base_diagnostic=base_diagnostic,
            )
            if reason.startswith(UNREADABLE_PREFIX):
                unreadable.append(reason)
                return ""
            return reason

        wrapper_governed = process_wrapper_governed_invocation(simple_command)
        if wrapper_governed:
            if wrapper_governed[0] == OPAQUE_WRAPPER_COMMAND:
                word = wrapper_governed[1] if len(wrapper_governed) > 1 else ""
                return unresolved(
                    f"{classification_evidence('opaque-process-wrapper', 'dynamic-executable', word=word)} "
                    "A process wrapper can expand its target to `git` or "
                    "`semantic-commit`; use a literal wrapper target or a "
                    "separate tool call."
                )
            reason = classify(wrapper_governed)
            if reason and not waiver_admits(wrapper_governed, reason, waiver):
                return reason
        reason = classify(invocation)
        if reason and not waiver_admits(invocation, reason, waiver):
            return reason
        if invocation_is_unresolved_nested(invocation):
            return AMBIGUOUS_REASON
        opaque_candidates = opaque_invocation_candidates(
            invocation, {"git", "semantic-commit"}
        )
        if (
            invocation
            and invocation[0] == OPAQUE_WRAPPER_COMMAND
            and not opaque_candidates
            and not opaque_invocation_has_stable_non_governed_basename(invocation)
            and not opaque_invocation_is_literal_shell_test(invocation)
        ):
            word = invocation[1] if len(invocation) > 1 else ""
            return unresolved(
                f"{classification_evidence('opaque-executable', 'dynamic-executable', word=word)} "
                f"The executable word {shell_word_label(word)} could expand to "
                "`git` or `semantic-commit`; spell the command literally, as its "
                "command name or absolute path (for a variable, the literal value "
                f"assigned to it).{HEREDOC_TEXT_HINT if '<<' in command else ''}"
            )
        for candidate in opaque_candidates:
            if invocation_is_unresolved_nested(candidate):
                word = invocation[1] if len(invocation) > 1 else ""
                return unresolved(
                    f"{classification_evidence('opaque-nested-command', 'work-limit', word=word)} "
                    f"The words after {shell_word_label(word)} could hide a nested "
                    "command beyond the classifier's bounded work budget (nesting "
                    "or word count); split the command or spell its executable "
                    "words literally."
                )
            reason = classify(candidate)
            if reason and not waiver_admits(candidate, reason, waiver):
                return reason
        if not executable_resolution_tainted and (
            shell_command_changes_executable_resolution(simple_command)
        ):
            executable_resolution_tainted = True
            resolution_taint_source = " ".join(simple_command)
        # An unverified preceding command can alter PATH, command tables,
        # aliases, functions, hashes, or sourced state in ways this hook cannot
        # prove exhaustively. No later authoring invocation retains executable
        # identity; use a separate tool call with an attested top-level workdir.
        executable_resolution_safe = literal_commit_edge and index == 0
        if not shell_command_changes_git_context(simple_command):
            continue
        # Raw Git keeps failing closed after any context change. Only the
        # governed CLI, which re-verifies its own repository, follows a literal
        # destination this guard can name.
        shell_context_safe = False
        target = (
            literal_directory_target(simple_command) if resolves_directories else None
        )
        if target is not None:
            try:
                is_directory = stat.S_ISDIR(Path(target).stat().st_mode)
            except PermissionError:
                candidate = cwd / target
                while candidate != candidate.parent:
                    candidate = candidate.parent
                    try:
                        if candidate.is_dir():
                            os.stat(os.fspath(candidate) + "/.")
                            cwd = candidate
                            base_source = "the nearest searchable ancestor of a literal `cd`"
                            break
                    except PermissionError:
                        continue
                is_directory = False
                continue
            except (FileNotFoundError, NotADirectoryError):
                is_directory = False
            except OSError:
                return unresolved(f"Cannot inspect directory target {target}.")
            if is_directory:
                try:
                    os.stat(os.fspath(Path(target)) + "/.")
                except PermissionError:
                    return unresolved(f"Cannot search directory target {target}.")
                cwd = Path(target)
                base_source = "a literal `cd` in the same command"
                continue
        directory_resolved = False
    return ""


def normalize_refusal_reason(reason: str) -> str:
    """Put one stable classification marker at byte zero of every refusal."""
    if reason.startswith((MARK_BLOCKED, MARK_UNVERIFIED)):
        return reason
    return f"{MARK_BLOCKED} {reason}"


def main() -> int:
    payload = read_payload()
    command = command_from(payload)
    if command:
        context = command_context(payload)
        # With no provider workdir metadata to contradict it, the hook process
        # cwd remains the compatibility target used by unmanaged/test runners.
        # Once a transcript claims to describe the current call, a failed match
        # must not fall back to that cwd as if it were attested.
        base_resolved = context.attested or (
            context.source == "process-cwd"
            and not isinstance(payload.get("transcript_path"), str)
        )
        base_diagnostic = context.diagnostic or ""
        # A Codex code-mode session record authenticates the session root, not
        # a recorded call whose own workdir could not be decoded; that call may
        # run in any checkout, so its repository stays unresolved.
        # Native Codex code-mode hooks use an independent exec-* id. If it
        # cannot be matched to a call workdir, a session/process fallback is
        # not evidence of the checkout this nested command actually targets.
        tool_use_id = payload.get("tool_use_id")
        unbound_codex_nested_call = (
            os.environ.get("AGENT_RUNTIME_PRODUCT") == "codex"
            and isinstance(tool_use_id, str)
            and tool_use_id.startswith("exec-")
            and context.source in {
                "managed-session-cwd", "session-cwd", "process-cwd"
            }
        )
        if context.call_workdir_unreadable or unbound_codex_nested_call:
            base_resolved = False
            base_diagnostic = context.diagnostic or "workdir-attestation-missing"
        reason = command_block_reason(
            command,
            context.path,
            base_source=context.source,
            base_resolved=base_resolved,
            base_diagnostic=base_diagnostic,
        )
        if reason:
            emit_block(normalize_refusal_reason(reason))
    return ALLOW


if __name__ == "__main__":
    sys.exit(main())
