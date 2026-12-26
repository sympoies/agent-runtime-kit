#!/usr/bin/env python3
"""PreToolUse: guard raw GitHub operations and direct GitLab MR creation.

Shared runtime-kit logic accepts the neutral `AGENT_RUNTIME_PR_SKILL` marker.
The exact-name allow-list applies only to GitLab MR creation.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

# Codex may execute hooks through a source symlink; keep the checkout clean.
sys.dont_write_bytecode = True

from hook_common import (
    ALLOW,
    command_from,
    emit_block,
    guard_payload_readings,
    invocation_is_unresolved_nested,
    invocation_tokens,
    marker_environment_before_invocation,
    nested_shell_payload,
    opaque_invocation_candidates,
    read_payload,
    simple_commands,
    simple_commands_with_nested_shells,
)

_BUILTIN_MR_SKILLS: frozenset[str] = frozenset(
    {
        "deliver-pr",
        "pr:deliver-pr",
    }
)


def _overlay_path() -> Path:
    env_override = os.environ.get("AGENT_RUNTIME_PR_SKILLS_OVERLAY_FILE")
    if env_override:
        return Path(env_override)
    return Path(__file__).resolve().parent.parent / "private" / "pr-skills-overlay.txt"


def _load_overlay_skills() -> frozenset[str]:
    path = _overlay_path()
    if not path.is_file():
        return frozenset()
    extras: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        extras.add(line)
    return frozenset(extras)


_OVERLAY_SKILLS = _load_overlay_skills()
ALLOWED_MR_SKILLS: frozenset[str] = _BUILTIN_MR_SKILLS | _OVERLAY_SKILLS
MARKER_ENV_NAMES = ("AGENT_RUNTIME_PR_SKILL",)

BLOCK_REASON_PR = (
    "Raw gh issue/pr writes and other GitHub writes are refused in every agent "
    "session. Use the matching `forge-cli issue` or `forge-cli pr` command "
    "through the owning workflow; create PRs with `forge-cli pr deliver` "
    "or `forge-cli pr create`. Missing equivalents are tracked in "
    "https://github.com/sympoies/nils-cli/issues/2138."
)

BLOCK_REASON_MR = (
    "Do not create GitLab MRs directly. Open MRs through the deliver-pr "
    "workflow with `forge-cli pr deliver` (or `forge-cli pr create` for a "
    "create-only record) so the description, branch handling, and "
    "source-branch policy are reviewable. Skill bypass: prefix the command "
    "with AGENT_RUNTIME_PR_SKILL=<exact allowed MR skill name>."
)

CLI_OPTIONS_WITH_VALUE = {"-R", "--repo"}
CLI_OPTIONS_WITH_VALUE_PREFIXES = ("--repo=",)
GLAB_API_METHOD_FLAGS = {"-X", "--method"}
GLAB_API_FIELD_FLAGS = {"-F", "--field", "-f", "--raw-field", "--form"}
# Options whose next token is data, never a method or endpoint.
GLAB_API_VALUE_FLAGS = {"-H", "--header", "--hostname", "-q", "--jq", "-t", "--template"}
# Match only the create endpoint itself: the bare path, optionally with a
# single trailing slash, at end-of-path or before a query/fragment. A "/"
# followed by a sub-resource segment must NOT match, or sub-resource POSTs
# (review comments, replies, reviews, reactions, MR notes) are wrongly blocked
# as PR/MR creates (agent-runtime-kit#474). Blocking the trailing-slash form
# (.../merge_requests/) too is defense-in-depth: the guard must not depend
# on upstream routing strictness.
MR_ENDPOINT_RE = re.compile(r"(?:^|/)merge_requests/?(?:$|[?#])")


def basename(token: str) -> str:
    return PurePosixPath(token).name


def skip_cli_global_options(tokens: list[str], index: int) -> int:
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if token in CLI_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if any(token.startswith(prefix) for prefix in CLI_OPTIONS_WITH_VALUE_PREFIXES):
            index += 1
            continue
        if token.startswith("-R") and token != "-R":
            index += 1
            continue
        if token.startswith("-") and token != "-":
            index += 1
            continue
        return index
    return index


def cli_subcommands(simple_command: list[str], command_name: str) -> list[str]:
    invocation = invocation_tokens(simple_command)
    if not invocation or basename(invocation[0]) != command_name:
        return []

    index = skip_cli_global_options(invocation, 1)
    return invocation[index:]


HELP_ONLY = (["--help"], ["-h"])


def invokes_gh_pr_create(simple_command: list[str]) -> bool:
    args = cli_subcommands(simple_command, "gh")
    return args[:2] == ["pr", "create"] and args[2:] not in HELP_ONLY


def invokes_glab_mr_create(simple_command: list[str]) -> bool:
    args = cli_subcommands(simple_command, "glab")
    return args[:1] == ["mr"] and args[1:2] in (["create"], ["new"]) and args[2:] not in HELP_ONLY


def glab_api_parts(args: list[str]) -> tuple[str, str, list[str], bool, list[str]]:
    """Return method, endpoint, fields, whether `--input` supplies a body, and the verbs.

    One parse serves the method and the endpoint, so option values are data for
    both: a header or field spelled like `-XGET` or `/merge_requests` can be
    neither. The endpoint is the first positional (glab takes exactly one), a
    method candidate counts only as a bare verb word, any POST candidate wins,
    and fields, multipart `--form`, or `--input` imply POST only without one.
    """
    methods: list[str] = []
    fields: list[str] = []
    positionals: list[str] = []
    input_body = False
    index = 0
    while index < len(args):
        token = args[index]
        if token.startswith("-") and not token.startswith("--") and len(token) > 2:
            # `-i` takes no value, so peel it off the front of a cluster and
            # parse the option it was clustered with (`-iXPOST`, `-if k=v`).
            rest = token[1:].lstrip("i")
            if rest != token[1:]:
                if not rest:
                    index += 1
                    continue
                token = "-" + rest
        flag, has_value, value = token.partition("=")
        if flag in GLAB_API_METHOD_FLAGS | GLAB_API_FIELD_FLAGS | GLAB_API_VALUE_FLAGS | {"--input"}:
            if not has_value:
                index += 1
                value = args[index] if index < len(args) else ""
            if flag in GLAB_API_METHOD_FLAGS:
                methods.append(value)
            elif flag in GLAB_API_FIELD_FLAGS:
                fields.append(value)
            elif flag == "--input":
                input_body = True
        elif token.startswith("-X") and token != "-X":
            methods.append(token[2:].lstrip("="))
        elif token.startswith(("-f", "-F")) and len(token) > 2:
            fields.append(token[2:])
        elif not token.startswith("-"):
            positionals.append(token)
        index += 1
    verbs = [method.upper() for method in methods if re.fullmatch(r"[A-Za-z]+", method)]
    if "POST" in verbs:
        method = "POST"
    elif verbs:
        method = verbs[-1]
    else:
        method = "POST" if fields or input_body else "GET"
    return method, positionals[0] if positionals else "", fields, input_body, verbs


def invokes_glab_api_mr_create(simple_command: list[str]) -> bool:
    args = cli_subcommands(simple_command, "glab")
    if args[:1] != ["api"]:
        return False
    method, endpoint, *_ = glab_api_parts(args[1:])
    return method == "POST" and bool(MR_ENDPOINT_RE.search(endpoint))


def marker_value_before_command(
    simple_command: list[str], command_name: str, marker: str | None = None
) -> str | None:
    invocation = invocation_tokens(simple_command)
    if not invocation or basename(invocation[0]) != command_name:
        return None
    return marker_value_before_invocation(simple_command, marker)


def marker_value_before_invocation(
    tokens: list[str], marker: str | None = None
) -> str | None:
    inherited = {MARKER_ENV_NAMES[0]: marker} if marker is not None else {}
    environment = marker_environment_before_invocation(
        tokens, MARKER_ENV_NAMES, inherited
    )
    return environment.get(MARKER_ENV_NAMES[0])


def command_creates_pr_or_mr(
    command: str,
    *,
    inherited_mr_marker: str | None = None,
    depth: int = 0,
    max_depth: int = 5,
) -> str | None:
    if depth > max_depth:
        return None
    for simple_command in simple_commands(command):
        invocation = invocation_tokens(simple_command)
        for candidate in opaque_invocation_candidates(invocation, {"gh", "glab"}):
            if invocation_is_unresolved_nested(candidate):
                return BLOCK_REASON_PR
            executable = basename(candidate[0])
            if executable == "gh" and invokes_gh_pr_create(candidate):
                return BLOCK_REASON_PR
            if executable == "glab" and (
                invokes_glab_mr_create(candidate)
                or invokes_glab_api_mr_create(candidate)
            ):
                return BLOCK_REASON_MR
        if invokes_gh_pr_create(simple_command):
            return BLOCK_REASON_PR
        mr_marker = marker_value_before_command(
            simple_command, "glab", inherited_mr_marker
        )
        if (
            invokes_glab_mr_create(simple_command)
            or invokes_glab_api_mr_create(simple_command)
        ) and mr_marker not in ALLOWED_MR_SKILLS:
            return BLOCK_REASON_MR
        payload = nested_shell_payload(invocation)
        if payload:
            if depth >= max_depth:
                return BLOCK_REASON_PR
            blocked = command_creates_pr_or_mr(
                payload,
                inherited_mr_marker=marker_value_before_invocation(
                    simple_command, inherited_mr_marker
                ),
                depth=depth + 1,
                max_depth=max_depth,
            )
            if blocked:
                return blocked
    return None


# Classify submitted shell source, never forge-cli's internal provider calls.
# Identity binding and environment markers cannot exempt raw GitHub commands.
GITHUB_WRITES = {
    "release": {"create", "upload", "edit", "delete", "delete-asset"},
    "workflow": {"run", "enable", "disable"},
}
# Provider reads with no write mode. `ls` is gh's alias for `list`.
GH_READ_VERBS = {"view", "list", "ls", "status", "checks", "diff"}
READ_API_METHODS = {"GET", "HEAD", "OPTIONS"}
GLAB_READ_VERBS = GH_READ_VERBS | {"approvers", "issues"}
GLAB_GROUP_WRITES = {
    "release": {"create", "upload", "delete", "update"},
    "ci": {"run", "run-trig", "trigger"},
}
# glab verb spellings and the forge-cli operation that replaces them.
GLAB_VERB_ALIASES = {"new": "create", "note": "comment", "update": "edit", "approve": "review"}
# GitLab REST and GraphQL paths on any host. Other products also use /api/v4,
# so only the GitLab resource roots count.
GITLAB_API_PATH_RE = re.compile(
    r"^/api/(?:v4/(?:projects|groups|issues|merge_requests|snippets)(?:/|$)|graphql/?$)"
)
# GitLab CI job and pipeline actions that forge-cli has no typed command for.
GITLAB_CI_ACTION_PATH_RE = re.compile(
    r"^projects/[^/]+/(?:jobs/[^/]+/(?:play|retry|cancel)|pipelines/[^/]+/(?:retry|cancel))$"
)
SUPPORTED_OPERATIONS = {
    "issue": {"create", "comment", "close", "edit", "reopen", "view", "list"},
    "pr": {"create", "comment", "close", "edit", "merge", "ready", "review",
           "view", "list", "checks"},
}
MISSING_COMMANDS = "https://github.com/sympoies/nils-cli/issues/2138"


def write_hint(group: str, verb: str = "") -> str:
    if group in {"issue", "pr"} and verb in {"", "--help", "-h", "help"}:
        return f"Use `forge-cli {group} --help` to choose a typed command."
    if verb in SUPPORTED_OPERATIONS.get(group, set()):
        if group == "pr" and verb == "create":
            return (
                "Use `forge-cli pr deliver` through the owning workflow, or "
                "`forge-cli pr create` for a create-only record."
            )
        return f"Use `forge-cli {group} {verb}` through the owning workflow."
    missing = {
        "release": "release", "workflow": "workflow",
        "comment-mutation": "comment edit/delete",
    }.get(group)
    if not missing and group in {"issue", "pr"}:
        missing = f"{group} {verb}"
    guidance = (
        "Stop and tell the user in one or two sentences what is needed and why; "
        "give them the exact command to run themselves without tokens or secrets. "
        "In Claude Code they can type `! <command>` to bring output into the session; "
        "never run it for them and do not retry the refused command."
    )
    if missing:
        help_command = f"forge-cli {group} --help" if group in {"issue", "pr"} else "forge-cli --help"
        return (
            f"forge-cli has no {missing} command yet ({MISSING_COMMANDS}). "
            f"Use `{help_command}` for supported operations. {guidance}"
        )
    return (
        "Use the matching typed `forge-cli issue` or `forge-cli pr` command "
        "through the owning workflow. Missing API equivalents are tracked in "
        f"{MISSING_COMMANDS}. {guidance}"
    )


def api_hint(endpoint: str, method: str) -> str:
    path = urlsplit(endpoint).path.strip("/")
    if "/releases" in path:
        return write_hint("release")
    if "/actions/" in path or path.endswith("/dispatches"):
        return write_hint("workflow")
    if re.search(r"/(?:issues|pulls)/comments/[^/]+$", path):
        return write_hint("comment-mutation")
    if re.search(r"/issues/[^/]+/comments$", path) and method == "POST":
        return write_hint("issue", "comment")
    if re.search(r"/pulls/[^/]+/merge$", path):
        return write_hint("pr", "merge")
    if re.search(r"/pulls/[^/]+/reviews$", path):
        return write_hint("pr", "review")
    if re.search(r"/(issues|pulls)(?:/[^/]+)?$", path):
        group = "pr" if "/pulls" in path else "issue"
        verb = "create" if method == "POST" else "delete" if method == "DELETE" else "edit"
        return write_hint(group, verb)
    return write_hint("api")


def gitlab_api_hint(endpoint: str, method: str) -> str:
    path = urlsplit(endpoint).path.strip("/")
    if re.search(r"merge_requests/[^/]+/merge$", path):
        return write_hint("pr", "merge")
    if re.search(r"merge_requests/[^/]+/notes", path):
        return write_hint("pr", "comment")
    if re.search(r"issues/[^/]+/notes", path):
        return write_hint("issue", "comment")
    if re.search(r"(?:^|/)(issues|merge_requests)/?$", path) and method == "POST":
        return write_hint("pr" if "merge_requests" in path else "issue", "create")
    if re.search(r"(?:^|/)(issues|merge_requests)/[^/]+$", path):
        group = "pr" if "merge_requests" in path else "issue"
        return write_hint(group, "delete" if method == "DELETE" else "edit")
    if "releases" in path:
        return write_hint("release")
    if "pipeline" in path:
        return write_hint("workflow")
    return write_hint("api")


def request_parts(args: list[str], *, curl: bool = False) -> tuple[str, list[str], list[str], bool]:
    """Explicit methods override implicit fields regardless of flag order."""
    method = ""
    endpoints: list[str] = []
    fields: list[str] = []
    input_body = False
    upload = False
    read_method = ""
    value_flags = {"-X", "--request" if curl else "--method"}
    upload_flags = {"-T", "--upload-file"} if curl else set()
    field_flags = ({"-d", "--data", "--data-ascii", "--data-raw", "--data-binary", "--data-urlencode",
                    "--json", "-F", "--form", "--form-string"} if curl else
                   {"-f", "-F", "--field", "--raw-field"})
    other_values = ({"-H", "--header", "-o", "--output", "-u", "--user", "--proto-default"} if curl else
                    {"-H", "--header", "--hostname", "--jq", "-q", "--template", "-t",
                     "--cache", "--preview", "-p"})
    # Consume only known no-value short switches at the front of a cluster.
    # Leave the remainder intact for the existing value-option parser, so data
    # such as a header containing -XPOST can never become another option.
    short_switches = ({"a", "f", "G", "g", "I", "i", "k", "j", "l", "L", "M", "n", "N",
                       "q", "J", "O", "R", "s", "S", "v", "V", "0", "1", "2", "3", "4",
                       "6", "B", "Z", "p", "#"} if curl else {"i"})
    i = 0
    while i < len(args):
        token = args[i]
        if token.startswith("-") and not token.startswith("--") and len(token) > 2:
            offset = 1
            while offset < len(token) and token[offset] in short_switches:
                if curl and token[offset] in {"G", "I"}:
                    read_method = "HEAD" if token[offset] == "I" else "GET"
                offset += 1
            if offset > 1:
                if offset == len(token):
                    i += 1
                    continue
                token = "-" + token[offset:]
        flag, sep, value = token.partition("=")
        if curl and token in {"-G", "--get", "-I", "--head"}:
            read_method = "HEAD" if token in {"-I", "--head"} else "GET"
        elif flag in value_flags | field_flags | upload_flags | other_values | {"--input", "--url"}:
            if not sep:
                i += 1
                value = args[i] if i < len(args) else ""
            if flag in value_flags:
                method = value.upper()
            elif flag in field_flags:
                fields.append(value)
            elif flag in upload_flags:
                upload = True
            elif flag == "--input":
                input_body = True
            elif flag == "--url":
                endpoints.append(value)
        elif token.startswith("-X") and len(token) > 2:
            method = token[2:].lstrip("=").upper()
        elif curl and token.startswith("-T") and len(token) > 2:
            upload = True
        elif token.startswith(("-d", "-F") if curl else ("-f", "-F")) and len(token) > 2:
            fields.append(token[2:])
        elif not token.startswith("-") and (curl or not endpoints):
            endpoints.append(token)
        i += 1
    implicit_method = "PUT" if upload else read_method or ("POST" if fields or input_body else "GET")
    return method or implicit_method, endpoints, fields, input_body


def graphql_tokens(document: str) -> str | None:
    """Mask strings and comments in one pass; incomplete strings are unverified."""
    tokens: list[str] = []
    i = 0
    while i < len(document):
        if document[i] == "#":
            while i < len(document) and document[i] not in "\r\n":
                i += 1
        elif document[i] == '"':
            block = document.startswith('"""', i)
            i += 3 if block else 1
            while i < len(document):
                if block and document.startswith('\\"""', i):
                    i += 4
                elif block and document.startswith('"""', i):
                    i += 3
                    break
                elif not block and document[i] == '"':
                    i += 1
                    break
                elif not block and document[i] == "\\":
                    i += 2
                elif not block and document[i] in "\r\n":
                    return None
                else:
                    i += 1
            else:
                return None
            tokens.append('""')
        else:
            tokens.append(document[i])
            i += 1
    return "".join(tokens)


def gh_switches(args: list[str]) -> set[str]:
    """Switches outside value slots; a body of '--help' is still a write."""
    values = {"--body", "-b", "--body-file", "-F", "--title", "-t", "--comment", "-c",
              "--reason", "-r", "--assignee", "-a", "--label", "-l", "--milestone", "-m",
              "--project", "-p", "--template", "-T", "--recover", "--name", "--base",
              "--head", "--reviewer", "--subject", "--repo", "-R", "--add-assignee",
              "--remove-assignee", "--add-label", "--remove-label", "--add-project",
              "--remove-project", "--method", "-X", "--field", "-f", "--raw-field",
              "--input", "--header", "-H", "--hostname", "--jq", "-q", "--cache", "--preview"}
    switches: set[str] = set()
    i = 0
    while i < len(args):
        token = args[i]
        flag, sep, _ = token.partition("=")
        if flag in values:
            i += 1 if sep else 2
            continue
        if token.startswith("-"):
            switches.add(flag)
        i += 1
    return switches


def issue_develop_lists_only(args: list[str], verb: str) -> bool:
    rest = args[2:]
    return (
        args[0] == "issue"
        and verb == "develop"
        and "--list" in rest
        and all(item == "--list" or item.isdigit() for item in rest)
    )


def is_read_only_form(args: list[str], verb: str, read_verbs: set[str]) -> bool:
    """Reads and help-only forms; any other flag shape stays a write.

    Help is exempt only as the whole argv (`gh pr --help`, `gh pr merge -h`):
    in a longer argv, an unlisted value option can swallow `--help` as data.
    """
    help_only = args[-1] in ("--help", "-h") and (
        len(args) == 2 or (len(args) == 3 and not args[1].startswith("-"))
    )
    return len(args) == 1 or help_only or verb in read_verbs


def graphql_is_literal_read(fields: list[str], input_body: bool) -> bool:
    """One literal query document; files and opaque input cannot be proved."""
    queries = [field.partition("=")[2] for field in fields if field.startswith("query=")]
    if input_body or len(queries) != 1:
        return False
    query_tokens = graphql_tokens(queries[0])
    if query_tokens is None:
        return False
    query_tokens = query_tokens.lstrip()
    return not re.search(r"\bmutation\b", query_tokens) and bool(
        query_tokens.startswith("{") or re.match(r"query(?:\s|\(|\{|$)", query_tokens)
    )


def glab_write_hint(tokens: list[str]) -> str | None:
    """glab mirrors the gh policy; MR creation stays with the marker check."""
    args = cli_subcommands(tokens, "glab")
    if args[:1] in (["issue"], ["mr"]):
        verb_index = skip_cli_global_options(args, 1)
        verb = args[verb_index] if verb_index < len(args) else ""
        if is_read_only_form(args, verb, GLAB_READ_VERBS) or invokes_glab_mr_create(tokens):
            return None
        group = "pr" if args[0] == "mr" else "issue"
        return write_hint(group, GLAB_VERB_ALIASES.get(verb, verb))
    if args[:1] in (["release"], ["ci"]):
        verb_index = skip_cli_global_options(args, 1)
        verb = args[verb_index] if verb_index < len(args) else ""
        if verb in GLAB_GROUP_WRITES[args[0]] and not is_read_only_form(args, "", set()):
            return write_hint("release" if args[0] == "release" else "workflow")
        return None
    if args[:1] != ["api"]:
        return None
    if is_read_only_form(args, "", set()) or invokes_glab_api_mr_create(tokens):
        return None
    method, endpoint, fields, input_body, verbs = glab_api_parts(args[1:])
    if urlsplit(endpoint).path.strip("/") == "graphql":
        if method in {"GET", "POST"} and graphql_is_literal_read(fields, input_body):
            return None
        return write_hint("api")
    if method in READ_API_METHODS:
        return None
    # `method` is POST whenever any explicit verb is, so a CI action also needs
    # every explicit verb to be POST.
    ci_action = GITLAB_CI_ACTION_PATH_RE.match(urlsplit(endpoint).path.strip("/"))
    if ci_action and method == "POST" and set(verbs) <= {"POST"}:
        return None
    return gitlab_api_hint(endpoint, method)


def raw_write_hint(tokens: list[str]) -> str | None:
    # These tokens already name a process argv, not a new shell boundary.
    invocation = invocation_tokens(tokens, shell_boundary=False)
    if not invocation:
        return None
    executable = basename(invocation[0])
    if executable == "gh":
        args = cli_subcommands(tokens, "gh")
        switches = gh_switches(args)
        if args[:1] in (["issue"], ["pr"]):
            verb_index = skip_cli_global_options(args, 1)
            verb = args[verb_index] if verb_index < len(args) else ""
            if verb == "comment" and switches & {"--edit-last", "--delete-last"}:
                return write_hint("comment-mutation")
            if issue_develop_lists_only(args, verb) or is_read_only_form(
                args, verb, GH_READ_VERBS
            ):
                return None
            return write_hint(args[0], "create" if verb == "new" else verb)
        # Only an unambiguous help-only form is exempt. In a larger argv,
        # '--help' can be data for a value option (e.g. release --notes).
        if len(args) == 3 and args[2] in {"--help", "-h"}:
            return None
        if len(args) >= 2 and args[1] in GITHUB_WRITES.get(args[0], set()):
            return write_hint(args[0], "create" if args[1] == "new" else args[1])
        if args[:1] != ["api"]:
            return None
        method, endpoints, fields, input_body = request_parts(args[1:])
        endpoint = endpoints[0] if endpoints else ""
        if urlsplit(endpoint).path.strip("/") == "graphql":
            # GraphQL always travels as POST; a literal read document is a read
            # in either method, and mutations, files and opaque input are not.
            if method in {"GET", "POST"} and graphql_is_literal_read(fields, input_body):
                return None
            return write_hint("api")
        if method not in READ_API_METHODS:
            return api_hint(endpoint, method)
    elif executable == "glab":
        return glab_write_hint(tokens)
    elif executable == "curl":
        # --next resets curl's local request options; one transfer's GET must
        # never hide an earlier POST, nor inherit its method into a later read.
        groups: list[list[str]] = [[]]
        for token in invocation[1:]:
            if token in {"--next", "-:"}:
                groups.append([])
            else:
                groups[-1].append(token)
        for group in groups:
            method, endpoints, _, _ = request_parts(group, curl=True)
            if method in {"GET", "HEAD", "OPTIONS"}:
                continue
            for target in endpoints:
                try:
                    parsed = urlsplit(target if "://" in target else "//" + target)
                    if parsed.hostname == "api.github.com":
                        return api_hint(target, method)
                    if GITLAB_API_PATH_RE.match(parsed.path):
                        return gitlab_api_hint(parsed.path, method)
                except ValueError:
                    continue
    return None


def provider_invocation(tokens: list[str]) -> list[str]:
    """Unwrap common literal process launchers without executing them."""
    invocation = invocation_tokens(tokens)
    for _ in range(5):
        if not invocation:
            break
        wrapper = basename(invocation[0])
        if wrapper not in {"timeout", "gtimeout", "nice", "nohup", "stdbuf"}:
            break
        index = 1
        value_options = {"-s", "--signal", "-k", "--kill-after", "-n", "--adjustment", "-i", "-o", "-e"}
        while index < len(invocation) and invocation[index].startswith("-"):
            option = invocation[index]
            if option == "--":
                index += 1
                break
            index += 2 if option in value_options else 1
        if wrapper in {"timeout", "gtimeout"}:
            index += 1  # duration precedes the launched command
        invocation = invocation_tokens(invocation[index:], shell_boundary=False)
    return invocation


def command_raw_write(command: str, depth: int = 0) -> str | None:
    for tokens in simple_commands_with_nested_shells(command):
        invocation = provider_invocation(tokens)
        hint = raw_write_hint(invocation)
        if hint:
            return hint
        nested = nested_shell_payload(invocation)
        if nested and invocation != invocation_tokens(tokens) and depth < 5:
            hint = command_raw_write(nested, depth + 1)
            if hint:
                return hint
        for candidate in opaque_invocation_candidates(invocation, {"gh", "glab", "curl"}):
            hint = raw_write_hint(candidate)
            if hint:
                return hint
    return None


def block_reason(command: str) -> str | None:
    hint = command_raw_write(command)
    if hint:
        return (
            "[forge-write: blocked] Raw gh/glab issue, pr and mr writes and other "
            f"forge writes are refused in every agent session. {hint}"
        )
    return command_creates_pr_or_mr(command)


def main() -> int:
    for payload in guard_payload_readings(read_payload()):
        command = command_from(payload)
        if command and (reason := block_reason(command)):
            emit_block(reason)
            break
    return ALLOW


if __name__ == "__main__":
    sys.exit(main())
