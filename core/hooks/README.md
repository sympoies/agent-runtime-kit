# Runtime Hooks

`core/hooks/shared/` is the canonical source for hook logic shared by Codex and
Claude. `core/policies/agent-hook/runtime-kit-v1.toml` owns selection and
ordering; `agent-hook setup` owns the provider-native ingress.

These hooks do not run in Antigravity (`agy`) sessions: `agent-hook` has no agy
product, so no agy ingress is installed.

The shared scripts accept neutral `AGENT_RUNTIME_*` environment variables. Do
not fork a hook per product unless the payload protocol or runtime harness
requires different behavior.

## Python event runner

`event-runner.py` can run the Python handlers selected for one event in a
single interpreter. The dispatcher sends requests in evaluation order. It
continues to own rule selection, interpretation, failure posture, and
deadlines. In particular, it requests coordination only after applying the
existing aggregate-decision gate. The runner cannot start an unrequested
handler.

The runner's stdin starts with a decimal payload byte count and a newline,
followed by exactly that many bytes (up to 1 MiB). Each subsequent request is
`<stdout-limit> <handler-basename>\n`, where the limit is at most 512 KiB.
The dispatcher must validate the installed runner and each allowlisted
handler before use. Each reply is `<exit-status> <stdout-length>\n` followed
by exactly that many stdout bytes. The runner retains one byte past the limit
to signal overflow and flushes the reply before reading another request.
The dispatcher closes stdin to end the event.

The existing Python entry points receive the original payload and a separate
stdout capture for each invocation. Shared parser state is cleared between
invocations. The dispatcher owns process-group termination. If a deadline
expires and evaluation must continue, it can start a fresh runner for the
next handler without replaying any request.

The provider-facing integration is tracked in
[nils-cli#4214](https://github.com/sympoies/nils-cli/issues/4214).

### Installed bytecode

`sync-runtime-surfaces.sh` writes `<name>.runner.<cache-tag>.pyc` beside
`hook_common.py` and each installed Python entry point. These are
[checked-hash](https://peps.python.org/pep-0552/) files with mode `0600`, and
sync records their digests in the ownership marker. They are published with
the sources in one directory exchange, so a retired source leaves no bytecode.

Sync compiles every source on each run, with a fixed hash seed, and compares
each installed file with the result byte for byte. A file that differs is
reported and replaced even if the marker records its digest. Sync never loads
an installed bytecode file.

The bytecode decides what is blocked, so the runner loads a file only when all
of these hold:

- the file and the marker are private regular files with one link, owned by
  the current user, in a directory that only that user can write;
- the file's digest matches the marker;
- its magic number matches the running interpreter and its hash matches the
  current source.

Otherwise the runner compiles the source. It never writes bytecode, and Python's
own bytecode caches are not read for these files. Standalone entry points always
compile. Whoever can write these files can also rewrite the sources beside them.

Bytecode works only with the Python version that made it, so sync builds it
with the `python3` on its `PATH`, which the runner's `env python3` also starts,
not with sync's own interpreter. The summary line reports its cache tag. Run
sync with the same first `python3` as the hook environment: with another
version every file falls back to its source, so decisions are unchanged but the
CPU saving is lost.

### Measuring hook CPU

Run `python3 tests/hooks/benchmark_hook_cpu.py` to compare the coordination
guard and finish-line recorder in fresh processes and in the event runner.
Use `--help` to select a product, coordination mode, execution path or sample
count. The benchmark uses temporary Git checkouts and a synthetic broker.
It installs nothing and reads no session history.

Each session models two reads (one fails), a mutation, an edit (eight files
for Codex or one Write for Claude), a declared validation and Stop. The
benchmark by default requests only these two handlers on the allowed path. Counts
include the separate outcome process. They describe this workload, not
observed traffic. Runner timings cover the requested handlers together.

After one warm-up, the report gives minimum, median and maximum milliseconds
per call. User and system CPU include reaped descendants. The empty
interpreter is a startup control. A separate instrumented standalone warm-up
reports CPU for loading the shared module, initializing each handler,
reading validation contracts and running children. These figures explain
where time goes and should not be added to the timed totals. Compare runs
on the same host and interpreter and check the reported load averages.

The checkout carries no bytecode. To measure the installed form, pass
`--hooks-dir` the `hooks` directory of a temporary home that sync populated.
`--handlers all` requests every Python handler the policy selects (use
`--mode advisory` or `unmanaged`; the synthetic broker does not support all of
them under enforcement). `runner_self_cpu_ms` is each runner process's own
user plus system CPU at exit, all threads, without its children.

## Sensitive files and environment values

`block-sensitive-file-reads.py` runs before every Codex and Claude Bash call and
fails closed. It checks files, the shell environment and container output.

- **Files:** it refuses common value-printing readers (`cat`, `awk`, `sed`,
  `head`, `tail`, `less`, and `bat`) when an argument matches a sensitive path
  pattern. Writing such a file (`cat > sample.env`, `sed -i`) stays allowed.
- **Environment:** it refuses a listing that shows values (`env`, `printenv`,
  `set`, `export -p`, `declare -x`, `tmux show-environment`, or reading
  `/proc/<pid>/environ`), and printing a variable whose name ends in `_TOKEN`
  with `echo`, `printf` or `printenv`. Capturing a value with `$(...)` without
  printing it stays allowed.
- **Docker and Podman:** `inspect`, `container inspect` and `image inspect`
  can include environment values. Use `--format` or `-f` with one recognized
  field for state, health, image, labels or ports. Only `inspect --type network`
  and `inspect --type volume` may omit the format. The guard also refuses
  `exec` and `container exec` commands that print values with `env`,
  `printenv` or a reader of `/proc/<pid>/environ`, including in a shell string.
  It checks the source command even when the output goes to `grep` or `jq`.
- **Compose:** `docker compose exec` has the same checks. Plain
  `docker compose config` can print resolved values. Use `--services` to
  list service names or `--quiet` (`-q`) to validate without printing the
  model. The guard allows only these single options and `--help`.
- **SSH:** the guard checks remote commands for environment listings. It also
  checks scripts sent to a remote shell on standard input, such as a
  here-document for `ssh HOST bash -s` or for `ssh HOST` without a command,
  also behind a launcher such as `timeout`. A here-document for `ssh HOST cat`
  stays data.

Plain `env | cut -d= -f1` is allowed too, but it shows later lines of a
multi-line value in full. The NUL-separated form below does not.

| To do this | Use |
| --- | --- |
| List variable names | `awk 'BEGIN { for (name in ENVIRON) print name }'` or `env -0 \| cut -z -d= -f1` |
| Read one ordinary variable | `printenv NAME` |
| Check that a token is set | `echo "${NAME:+set}"` |
| Pass a token to a program | Pipe `printf` into it, for example `curl -K -` |
| Check container ports | `docker port NAME` or `docker ps --format '{{.Ports}}'` |
| Check container health | `docker inspect --format '{{.State.Health.Status}}' NAME` |

The handler does not read file contents, and its diagnostic names no path or
value. Other tools, including `grep -c`, are outside this narrow command guard.
The container checks follow shell strings, SSH commands (including
`ssh $OPTS host ...`) and the launchers listed under
[Privileged containers](#privileged-containers). They do not follow unlisted
launchers or launchers inside the container. They do not read script files or
here-documents sent directly to a container shell, evaluate arbitrary shell
expressions, or cover direct engine API calls.

By default the path patterns are `*.env`, `*.enc.*`, and `~/.ssh/*` except
`config`, `known_hosts` and `*.pub`. A pattern that starts with `!` is an
exception to the others. Set
`AGENT_RUNTIME_SENSITIVE_PATH_PATTERNS` in the deployment environment to a
newline-separated replacement list; patterns use shell-style wildcards against
absolute paths, and `~` expands to the deployment user's home. An empty list
disables matching. Add deployment-specific paths through configuration rather
than this shared default. Avoid embedding sensitive values in path names.

For a structure-only view, run the helper in the selected product's hooks
directory, for example <code>$HOME/.codex/hooks/secret&#45;structure &lt;file&gt;</code>.
It prints the line count and recognized assignment keys or known directive names, omitting
values. It treats the left side of an assignment as a
key, so use it only on structured configuration files whose key names are not
themselves sensitive. Error messages do not include the filename or contents.
When a line is unrecognized or could contain multiline or embedded values, the
helper emits only the line count and a generic suppression notice instead of any
names, including names seen before that line.

## Provider and Git command guards

`block-direct-pr-create.py` refuses raw GitHub writes in Codex and Claude agent
sessions: `gh issue` / `gh pr` write verbs (create, comment, close, edit,
reopen, merge, ready, review, and any unrecognized verb), `gh pr checkout`,
release/workflow writes, non-read `gh api` requests (including implicit POST
from fields or input), GraphQL mutations, and GitHub API writes through `curl`.
Reads and help stay available: `gh issue|pr` `view`, `list`, `status`, `checks`,
`diff`, `issue develop --list`, a bare `gh issue` / `gh pr`, and help as the
whole argv (`gh pr --help`, `gh pr merge -h`; in a longer argv an unlisted value
option can take `--help` as data, so it stays a write). Identity binding is
irrelevant; the guard does not query the session broker or read forge
credentials.

REST `GET`, `HEAD`, and `OPTIONS` requests remain available. A GraphQL request
is admitted, as `GET` or its normal `POST`, only with one literal read document:
mutations, `@file` documents, `--input`, and variable documents are refused.
Explicit REST methods take precedence over fields and curl uploads regardless of
flag order. Curl `-T`/`--upload-file` implies PUT; `--next` resets transfer
options. GraphQL strings and comments are masked in one pass; incomplete strings
are refused because the document cannot be proved read-only.

Write refusals name the matching typed `forge-cli` operation when available and
link [missing equivalents](https://github.com/sympoies/nils-cli/issues/2138).
Unsupported operations must wait for their typed equivalent. The PR-skill
marker and command-local environment clearing cannot exempt raw GitHub
operations.

`glab` follows the same policy as `gh`: `glab issue` / `glab mr`
reads (`view`, `list`, `diff`, `approvers`, `issues`), a bare group, and help as
the whole argv stay available, while every other verb (`create`, `new`, `note`,
`update`, `close`, `reopen`, `merge`, `approve`, `rebase`, `delete`, ...) is
refused with the matching `forge-cli` operation. So are `glab release`
`create|upload|delete|update` and `glab ci run|run-trig|trigger` (the verb is
found after persistent options such as `--repo`), `glab api` requests that
are not `GET`/`HEAD`/`OPTIONS` (one parse reads the method, the endpoint, and
the fields, so option values are data, and the value-less `-i` is peeled off a
clustered option such as `-iXPOST`: an explicit method decides regardless of
flag order, and fields, multipart `--form`, or `--input` imply POST only without
one; a POST to the GitLab CI `jobs/:id/(play|retry|cancel)` and
`pipelines/:id/(retry|cancel)` actions is admitted because forge-cli has no
typed equivalent), GraphQL other than one
literal read document, and `curl` writes to GitLab REST or GraphQL paths
(`/api/v4/{projects,groups,issues,merge_requests,snippets}/...`,
`/api/graphql`) on any host. Other products' `/api/v4` paths are not matched.
The exact marker allow-list remains available for GitLab MR creation
(`glab mr create|new`, and a `glab api` POST whose endpoint, the first
positional, is the `merge_requests` create endpoint; field and header values
that merely contain that text do not count) and admits nothing else; `glab mr create --help` is not a creation.
`forge-cli` invocations remain available: the hook inspects submitted
shell source, not the governed executable's internal `gh` or `git`
subprocesses. Appending a raw GitHub operation to a forge-cli call still
triggers the guard.

`block-direct-git-commit.py` refuses `git commit`; `git commit --help`/`-h`, and
`--dry-run` combined only with value-less status flags (`--short`, `-a`, ...),
author nothing and stay available. A value option such as `-m` or `-F` can take
`--help` or `--dry-run` as its value, so those forms stay refused.
`block-direct-git-worktree.py` refuses mutating `git worktree` verbs; help as the
whole remaining argv and `prune --dry-run`/`-n` stay available.

This is a guard, not a Bash sandbox. It recognizes literal command forms,
ordinary wrappers, command substitutions, and nested shell command strings
through the shared bounded parser. It does not execute or inspect sourced files,
arbitrary scripts, aliases/functions, or dynamically constructed commands.
The curl host check covers the exact public `api.github.com` authority;
custom enterprise API hosts need an owning configured guard. Provider
authentication and authorization remain the final boundary. Any downstream
runtime that copies these shared hooks must mirror the contract and fixtures;
this repository has no separate downstream deployment owner.

## Tmux cleanup

`block-unsafe-tmux-cleanup.py` classifies Codex and Claude Bash commands.
Registration is pending [handler admission](https://github.com/sympoies/nils-cli/issues/5192)
on all managed hosts. An unknown handler ID invalidates the policy bundle.

An inherited `TMUX` can select the caller's server even when `TMUX_TMPDIR`
points elsewhere. For a private probe, use
`crates/agent-session/scripts/tmux_probe.py` in nils-cli. Server cleanup
requires one explicit, statically resolved, non-default `-L` label or `-S`
socket on that invocation. Repeated selectors, a socket named `default`
and environment changes alone do not qualify. The guard cannot verify socket
ownership or resolve symlinks. For live probes, unset `TMUX` and use an
absolute private socket throughout.

The classifier also refuses `pkill`, `killall` and pattern-based `kill`
targeting tmux, including process matches passed through substitutions or
piped to `xargs`. Within the same input it follows simple assignments
(including those after shell control words), `for` bindings and piped
`read` variables. Listing sessions or processes alone stays available.

The guard does not reliably track process IDs through `local`, `export`,
`declare`, `readonly` or `typeset` assignments, arrays or `mapfile`. It can
also miss a loop fed by process substitution
(`while read p; do kill $p; done < <(pgrep tmux)`) or a shell that receives
positional arguments from `xargs` (`pgrep tmux | xargs sh -c 'kill "$@"' _`).
It retains a possible tmux match for a variable throughout the input, so reusing
that variable for a fixed PID can cause a false refusal.

Inspection covers inline shell text, including command chains, shell `-c`
strings, `eval`, trap actions, substitutions and shell-executed here-documents. It does
not open files. Direct execution (`./cleanup`), interpreter file arguments
(`sh cleanup.sh`, `python3 cleanup.py`), sourcing (`.` or `source`), stdin
redirected from a file and generated scripts run later all escape content
inspection. Arbitrary subprocesses, dynamically assembled commands, aliases,
functions and general regular expressions cannot be reliably resolved.
Other gaps include text piped to a shell, here-strings, `tmux run-shell`,
PIDs reported by tmux itself, indirect variable references and commands
followed by an unterminated quote.

## Finish-line validation

The finish-line hooks read each repository's declared validation contract
from its root `VALIDATION.toml`: `[[validation]]` tables with `context`,
`commands`, an optional `marker`, and optional `product`/`products` scoping to
`codex` or `claude`. An unknown product invalidates the whole file before
product filtering, so edits and finishing are blocked until the file is fixed.
`AGENT_DOCS.toml` is no longer read.

The finish-line hooks credit declared validation only after an observed
successful exit. `PreToolUse` wraps each matched Bash command with a tokenized
EXIT recorder that persists bounded outcome metadata and preserves the command's
status. Composite commands are credited only when their shell control flow
consists entirely of declared validation commands, apart from the leading `cd`
described below, because an input rewrite also grants permission to the complete
rewritten command. The authorization matcher retains operator and
evaluation-sensitive quote syntax while normalizing harmless quoted words, so a
quoted literal cannot be reinterpreted as live shell control flow.

When a submitted command contains declared validation but unrelated setup or
control flow makes the aggregate status unprovable, `PreToolUse` emits one fixed
`validation_outcome_unprovable` advisory and runs the command unchanged. It does
not register an outcome or echo the submitted command. Repositories whose
validation requires a particular runtime, environment, or other setup should
declare one repository-owned wrapper that performs and verifies that setup, runs
the complete validation contract with failure-preserving semantics, and returns
its aggregate status. Put toolchain selection inside that declared wrapper,
never in an uncredited caller-side `eval`, `source`, environment preamble,
directory change, or shell suffix.

Attempts are ordered at PreToolUse creation, so a stale completion cannot
overwrite a newer attempt; an outcome that cannot persist leaves its pending
attempt blocking the gate. A bounded recovery descriptor travels with the
wrapper so removal of the pending directory recreates authoritative dirty and
failure state. Each active attempt also has an authoritative tombstone under
shared runtime state (`AGENT_RUNTIME_VALIDATION_STATE_HOME`, then
`AGENT_RUNTIME_STATE_HOME`, then the XDG state root). It remains blocking when
repo-local state cannot persist; if either side cannot register before launch,
the matching validation command is blocked and can be retried after repair.

An edit belongs to the innermost checkout with a `VALIDATION.toml` that contains
the edited file, whatever the session's current directory is. The recorder marks
that checkout dirty and, for an identified session, writes one record under
`validation-sessions/session-<key>/` in shared runtime state that holds the
checkout's root. Stop evaluates the current checkout and then each recorded one,
so it finds a session's edits without scanning worktrees, and it names a
checkout outside the current directory by its full path. The record is dropped
when the checkout was removed, or when Stop allows the checkout because its
validation passed, a structured waiver covers the current edit generation, or no
contract is declared any more. It stays while another product in the same
session still owes validation there. The next edit records the checkout again. A
checkout that git no longer resolves is skipped. An unreadable record blocks
Stop. A session can have at most 32 checkouts recorded, so that Stop stays
inside the handler deadline; a further edit is refused before it starts, unless
the gate is suppressed for the session. The host keeps records for the 512
sessions that edited most recently, and an older session is then gated only on
its current checkout. Payloads without a session identifier have no record, so
they are gated only on their current checkout.

`cd <worktree> && <declared command>` is credited to that worktree, pass or
fail, when it is the whole command and `<worktree>` is the literal absolute path
of the root of a worktree of the current repository. The command must be
declared in the worktree's own `VALIDATION.toml`. The current repository must
list the worktree in `git worktree list`, and the worktree must use the same
common directory; if the lookup fails, nothing is credited. Every other form
that changes the directory stays uncredited.

This is limited to one repository because a credited command is also approved:
the rewrite skips the provider's permission prompt. A worktree's declared
commands are approved in the same way as those of the current checkout. A
separate clone could otherwise approve the commands that it declares itself, so
it gets no approval and no credit. Validate it with
`validation-recovery.py run --repo <checkout>`; the block text gives the exact
command.

Known limit: a `.git` file that claims this repository is refused only at a path
that `git worktree list` does not name. The list keeps the path of a worktree
that was deleted without `git worktree remove`. If that path is recreated with a
forged `.git` file, the commands declared there are approved without a prompt.
No check can tell the two apart, because the forged file can be identical to the
real one. `git worktree prune` removes such an entry only while the path is
still missing.

Code-edit hooks are also fail-closed before the edit starts when shared dirty
state cannot be registered, preventing an unwritable marker directory from
hiding a later real edit. Multi-contract and multi-checkout edits acquire every
marker-directory lock in stable order and roll back provisional markers if any
write fails; generation checks preserve a newer marker from a concurrent edit. A
repo-scoped runtime-state lock serializes edit, validation-outcome, Stop, and
terminal-cleanup transitions; cleanup also compares the exact satisfied state
snapshot after taking the local namespace lock and fails closed on change.

Tombstones use a stable lexical contract identity plus target keys that include
the product and declared command. When the hook payload identifies a runtime
session, dirty markers, command outcomes, and tombstones live in directly
addressable namespaces keyed by an opaque hash of that session identifier, so
unrelated retained state is not scanned on the current session's hot path. An
editing session still shares its dirty generation across products, but unrelated
and newly started sessions do not inherit its outstanding session-scoped work.
Payloads without a session identifier use the shared markers. The shared dirty
marker gates only those payloads: an identified session's Stop neither reads nor
removes it. A runtime tombstone without a session identity also gates only those
payloads, whether its validation was killed or its result could not be stored in
the repository. Its edit generation is never charged to an identified session's
own attempt. A newer successful validation by any session clears the targets it
covers there. A newer attempt otherwise reduces only its exact session and
command targets; it cannot clear another identified session's state.

The dirty generation counts only the session's own edit-tool calls. With it the
recorder keeps the pre-edit content hash of every path those calls touched, from
the first touch in the generation. When every recorded path is back at that
content, the generation carries no outstanding validation and Stop retires it,
so commits, merges, and syncs by other writers in a shared checkout never gate
the session. A missing, stale, or unreadable record, or any path that still
differs, keeps the generation outstanding. That includes an unvalidated edit
another writer has committed. A path the session created is never credited, so
create-then-move or create-then-delete stays outstanding until validation or a
waiver. The check compares only the edited paths' content, so shell-only writes
are not covered: copying an edit elsewhere and then restoring the path, or
retargeting a symlink to a copy, still releases. Shell-only writes were never
gated before this record existed either.

Successful Stop retires the completed session's repo-local marker namespace.
When products share a session, terminal product markers let the last successful
product retire the whole namespace. Any later shared edit invalidates every
product's terminal marker, and a new validation attempt invalidates its active
product's terminal marker until the attempt completes. Cleanup also rejects a
foreign terminal generation older than the current dirty generation; any foreign
evidence owner is parsed from its complete contract stem and structured product
suffix, with unknown or ambiguous names retained fail-closed. Any unresolved
product therefore keeps the namespace fail-closed. Removed, replaced, or
reordered commands become an explicit contract-change blocker. Only the exact
internal names `.terminal-codex`, `.terminal-claude`, and `.terminal-shared` are
terminal metadata; validation contract stems may safely begin with `.terminal-`
or overlap another contract stem.

Each tombstone also retains the original edit generation (or an explicit no-edit
value), so another product in the same session sees a real edit without
inheriting its failure or being invalidated by retries for the same edit.
Unmatched contract state remains scoped to its owning product.

Marker paths and their derived state directory must remain beneath the real
repository root; atomic marker writes do not follow final symlinks, and marker
ordering accepts only non-symlink regular files.

The wrapped shell's `EXIT` trap is the only outcome recorder; there is no broad
PostToolUse hook on ordinary Bash completions. Equivalent persistence-failure
blockers are compacted under a shared lock so fail-closed state remains bounded.
A failed outcome stays outstanding and the Stop gate proposes owner-based
routing before honoring a validation waiver. The hooks retain neither raw
command output nor provider artifacts and never open an issue automatically.

Hooks that resolve a managed nils-cli executable require it to live in a
known managed CLI directory (`/opt/homebrew/bin`,
`/home/linuxbrew/.linuxbrew/bin`, `/usr/local/bin`, `/usr/bin`, or the
per-user `~/.local/nils-cli/bin` produced by `NILS_WRAPPER_INSTALL_PREFIX`);
Homebrew links must resolve under that prefix's `Cellar/nils-cli` package,
while `/usr/bin` and the per-user root hold regular files and so must resolve to
themselves. Any other installation requires an explicit launch-time
`AGENT_RUNTIME_TRUSTED_CLI_ROOT`, which narrows trust to exactly the roots it
names. The hooks always reject repository-local candidates. The sync preflight
described below uses a separate rule for bundles of running sessions.
The product launch environment, managed runtime home, and explicit trusted
roots remain host trust boundaries.

## Command context

The shared `command_context` helper in `hook_common.py` resolves the canonical
working directory, source, attestation, and optional stable diagnostic for a
tool call. Its `effective_workdir` compatibility wrapper means
`checkout-lease-guard.py`, `block-unsafe-default-delivery.py`,
`agent-scope-lock-guard.py`, and `block-direct-python.py` all agree on the
target repository instead of each reading the hook process cwd (issue #601
P0-4). It fans out across the union of Codex and Claude tool envelopes: explicit
workdir keys (`workdir`, `cwd`, `current_working_directory`,
`working_directory`) nested anywhere in the tool input; then the Codex
`exec_command` transcript, whose legacy `arguments` or anchored custom-tool
`tools.exec_command(<strict JSON>)` input carries the `workdir` in the event
matching this call's `tool_use_id`/`call_id`; then non-session payload metadata;
then the top-level session `cwd`; then a bounded 64 KiB private managed-session
record whose id, agent, ready state, runtime incarnation, owner/mode, and cwd all
match the current hook process; and finally process cwd.

Absolute inline,
matching-transcript, payload, ordinary session-cwd, and authenticated
managed-session-cwd values are attested. Relative values and plain process cwd
are not. A transcript-call mismatch keeps payload/session cwd un-attested, but
does not suppress an independently authenticated managed-session cwd matching
that same resolved path. Command-local `GIT_AUTHOR_NAME` and
`GIT_AUTHOR_EMAIL` are author metadata for `semantic-commit` and preserve an
otherwise attested target.
Repository/configuration environment overrides and raw Git retain their existing
checks. The transcript tail remains capped at 4 MiB.
The custom-tool form accepts one optional strict-JSON `// @exec:` pragma and
one complete canonical wrapper only; additional JavaScript or another exec
call makes the workdir ambiguous rather than borrowing the first call's target.
Its argument is strict JSON or a flat object literal whose keys are identifiers
or JSON strings and whose values are JSON scalars, single-quoted literal
strings, or names bound by leading `const NAME = "<JSON string>"` declarations.
The decoder preserves the same literal values as the JavaScript engine. In the
object-literal form, duplicate keys, nested values, spreads, computed keys, comments, template strings,
and other bindings stay unreadable. Single-quoted values use JSON-compatible
escapes plus escaped apostrophes; unknown JavaScript escapes and line
continuations remain unreadable. Strict JSON keeps its own rules, where the last
duplicate key wins as it does in JavaScript and only the top-level `workdir` is
read.

The wrapper may bind the result and render it with `text(r)`,
`text(r.output)`, or `text(JSON.stringify(r))`, including multiple such
rendering statements. The fixed result rendering
``text(`exit_code=${r.exit_code}`)`` may follow the output; other template
interpolations remain unreadable. The wrapper may also render the call directly as
`text(await tools.exec_command(...))` or
`text((await tools.exec_command(...)).output)`. When the matching transcript
call exists but its workdir is unreadable, a managed-session-cwd result
reports `call_workdir_unreadable`: that session record attests the session
root, not this call, and `block-unsafe-default-delivery.py` then treats the
call's repository as unresolved. Native Codex nested calls use an independent
`exec-*` id. When the transcript has exactly one still-pending outer `exec`
call whose single `exec_command` has the identical `cmd` and an absolute
`workdir` (all such calls agreeing), that workdir attests the nested call;
otherwise, with only a session/process cwd fallback, the
default-delivery guard treats their repository as unresolved. Rejections retain
the fixed transcript lookup or pending-outer parser diagnostic, such as
`transcript-call-mismatch` or `transcript-custom-input-ambiguous`, without
exposing transcript contents. Its merge
refusal names the literal absolute `git -C <topic-checkout> merge --no-commit
--no-ff --no-edit <sha>` route, which still verifies the target branch.
Direct-edit verification stays target-based; shell verification is
command-context based.

## Checkout writer lease

`checkout-lease-guard.py` coordinates one writer per physical Git checkout
across Codex and Claude only when the managed launch explicitly selects
`AGENT_SESSION_COORDINATION_MODE=enforce`. Missing, invalid, `advisory`, and
`off` modes bypass the lease without acquiring or blocking, so ordinary
iTerm-launched agents remain valid non-participants. In enforce mode, explicit
edit tools participate; Bash
participates only for conservative high-confidence mutations, including known
nested shell / `agent-run exec` forms and managed worktree removal, so read-only
recovery remains available. In particular, `semantic-commit` help and dry-run
forms do not acquire a writer lease unless the command includes the
file-writing `--message-out` option; a mutating `default-branch` invocation is
classified as a checkout writer too. Managed worktree slugs resolve through the
authoritative `git-cli` inventory, and removal must be the command's sole
mutation with exactly one removal target.

In every mode a trusted
`git-cli worktree remove <target> --format json` delegates fencing and
preservation to the CLI without claiming a writer lease in PreToolUse.
Optional `--safe`, `--acknowledge-backup-omissions`, and `--format text|json`
may appear in any order around the target; unrelated flags are refused. Literal
`cd <primary> && git-cli worktree remove <target>` also works. Enforce mode
still rejects a live foreign target lease but admits
the caller's own lease. Raw `git worktree remove` remains blocked even with
`ALLOW_DIRECT_GIT_WORKTREE=1`.

Raw filesystem deletion detection is based on
command patterns: `rm`, `unlink`, `shred`, and `find` with `-delete` or a direct
`rm`/`unlink`/`shred` payload in `-exec`, `-execdir`, `-ok`, or `-okdir`. Search
roots bound substituted find targets; literal payload targets use ordinary
path resolution. These patterns refuse registered checkout roots and their
ancestors, unresolved targets, and ambiguous directory contexts; ordinary
literal file deletion remains admitted. This detector does not inspect
interpreter code such as `python -c` with `shutil.rmtree` or `perl -e`, and
`rsync --delete` and `mv` are outside its command-pattern contract. It is not a
sandbox for arbitrary programs. Agents must still use the preserving lifecycle
command to remove registered worktrees.

The shared invocation parser also resolves literal `sudo`, `nice`, `nohup`, and
`xargs` payloads. It respects launcher option values, `--`, and non-executing
help/version forms. `nice` supports adjustment options; `sudo` supports ordinary
non-shell execution with user/group/prompt options. Inherited environment
markers and installed Git extension lookup are unproven through `sudo`; literal
environment setup after the launcher can establish the configuration target.
`xargs` append and GNU/BSD replacement forms mark input-derived operands as
unknown, so deletion guards refuse unresolved targets while literal read
programs remain readable. The parser does not evaluate pipeline input or scripts
constructed from that input. Unsupported options, dynamic program selection,
and `sudo` shell/login/chdir/chroot modes remain opaque rather than transparent;
the raw-deletion contract covers recognized literal payloads. Default-delivery
keeps its broader process-wrapper context and depth accounting while sharing the
`nice`/`nohup` option grammar.

Blocking classifiers retain terminated quoted here-document bodies when their
literal consumer feeds a shell: supported transparent shell launchers, the
option-free `doas` shell form, `source`/`.` reading `/dev/stdin` or `/dev/fd/0`,
stdin-reading `cat`/`tee` piped directly, through further literal `cat`/`tee`
stages, or through a group/subshell into a shell, and `cat` inside a shell's
`<(...)` script argument or stdin redirection. Bash's lone `-` stdin spelling
and option-free `source`/`.` process-substitution arguments are inspected too.
A literal `cat`/`tee` output file or group stdout capture followed by that same
path's shell/source or direct execution is also inspected, including execution
behind option-free `setsid` or `timeout <literal-duration>` (numeric duration
with an optional `s`, `m`, `h`, or `d` suffix).
Redirections in front of the command name do not hide that consumer. A
duplication such as `2>&1` does not hide a shell that reads the body from its
stdin. A redirection between a shell and its script argument, or between a group
and its pipe, still does.
Explicit non-stdin descriptors, replaced stdin, redirected pipe output, other
`cat` file operands, document prose, and interpreter-language bodies stay data.
These indirect bodies do not earn validation credit. Source commands retain
existing executable-resolution checks; absolute executable paths keep read
controls verifiable. Shell input and output redirections are removed from
`xargs` argv, while its input-derived operation remains unknown and cannot
prove a governed read. Other pipeline filters, launcher option forms, dynamic
routing, and scripts constructed by other languages remain outside this
mechanical classifier.

Older CLIs may retain stricter removal checks; hook admission does not bypass
their refusal. Batch `git-cli branch cleanup --remove-worktrees` remains blocked in
agent shells because older CLIs bypass fencing; remove each target with the
sole sanctioned command, then clean up branches separately. Nested repositories and submodules
retain independent lease boundaries. A clean linked worktree may acquire a
lease. The primary checkout may acquire one only while clean, on its resolved
default branch, and outside a pre-existing Git operation. The owning session
refreshes the lease after its own edits; live foreign ownership and unowned
dirty state block with managed-worktree guidance. Lease files contain hashed
session identity,
timestamps, and local checkout identity paths under shared XDG runtime state;
they never retain the raw session identifier. A random sentinel under the
checkout's Git admin directory distinguishes a removed/recreated linked
worktree at the same path. Expired leases are reclaimable only while clean;
`AGENT_RUNTIME_CHECKOUT_LEASE_TTL_SECONDS` tunes the eight-hour default. Stop
releases clean matching owner leases across the current repository and prunes
lease state for physically removed worktrees while retaining the stable
per-checkout lock inode; dirty or mismatched ownership is retained and reported.
Stop never removes a worktree, branch, commit, or dirty file.

## Session coordination

`session-coordination-guard.py` is a separate semantic awareness layer for
managed Codex and Claude launches. `advisory` is the default when the mode is
missing or invalid. Broker-ready sessions automatically participate through
presence; recognized mutations call privacy-safe `work-context advise` and may
emit fixed informational, overlap, or degraded-availability guidance, but never
block the tool call. Audited read-only argv shapes and pipe-only pipelines whose
every stage is audited stay silent. Unknown shell effects also stay silent in
advisory mode instead of being presented as observed mutations; strict
`enforce` admission remains fail-closed for them. The shared tri-state shell
effect result is `read-only`, `mutation`, or `unknown`; redirection, command
substitution, unsafe stages, executable shadows, and shell control other than a
plain pipe never receive the read-only result. `work-context set|clear` can add
optional bounded task context without requiring session IDs, capability
arguments, revision numbers, or a pre-written JSON file. `work-context
acknowledge` suppresses only the
most recently observed overlap for a bounded incarnation-specific window;
changed peers, reasons, repositories, or availability warn again, while target
churn covered by the same overlap stays quiet and explicit advice retains the
reasons. `off` and unmanaged launches are silent.

When a managed launch explicitly selects `enforce` and provides
`AGENT_SESSION_ID`, `AGENT_SESSION_CAPABILITY_FILE`, and
`AGENT_SESSION_STATE_DIR` on the released v1.24.5 surface, recognized direct
edits, repository shell mutations, and exact provider mutations require an
authenticated active work context and atomic operation lease. Direct edits carry
every repository-relative target; simple shell effects require repository scope;
compound or otherwise opaque shell effects, explicit cross-repository
destinations, commands outside a governed repository, wrapped provider clients,
and unresolved provider targets fail closed. Provider `--repo`/`-R` overrides
bind the effective provider reference rather than the hook checkout.

The guard derives both the nils-cli v1.47.17–v1.47.19 checkout name and
the full-path name from the same origin. Ordinary two-component origins and
local paths need no probe when the names agree. When they differ, including
for origins ending in `.git/`, the guard checks a synthetic three-component
candidate in an isolated state directory before admission. Acceptance selects
the full-path rules. Only the explicit owner/name validation error selects
the released rules. An inconclusive check or an invalid name under the
selected rules blocks enforced edits. The guard never retries a refusal
under another name.

Missing managed owner metadata or a missing/unsafe capability file refuses
governed mutations in `enforce` mode with a bounded diagnostic. Audited reads
and exact diagnostic/lifecycle commands keep their existing admission lane;
the session runtime (`agent-session`) owns capability recovery. The hook never
creates or repairs capabilities. Enforced audited text reads refuse the session
state root, the selected capability file, and hook session-coordination proof
state. The guard resolves literal paths through symlinks and parent traversal,
including pattern-file options and effective recursive search roots (explicit
paths or the current directory) that contain protected descendants,
and emits only a fixed diagnostic without reading private file bytes. Project
and documentation reads outside these locations retain their admission lane.
Advisory, off, and unmanaged behavior is unchanged.

`forge-cli pr create` and `forge-cli pr deliver --no-merge` name their pull
request by head branch, so they resolve to one `pull-request-head` target
(repository from `--repo` or the checkout origin, head from `--head` or the
current branch) that only a Main Agent worker's private head grant covers;
another branch or repository is denied as uncovered. A repeated option, a
`--host` or `--provider` override or non-origin `--remote` (the target carries
no forge host), a detached checkout, or an invalid branch name stays unresolved.
The guard emits this additive `pull_requests` field only when the admitting
`agent-session` is at or above the first release that accepts it; the released
v1.29.0 surface rejects the unknown field, so it keeps the unresolved result. A
delivery that would merge, every numbered `pr <action> <N>` (which cannot be
bound to a head without a provider lookup and keeps its `pr` provider reference,
never held by a worker claim), `gh pr create`, and `issue create` keep their
released behavior, leaving merges and new issues with the Main Agent.

Nested `sh`/`bash`/`zsh` command strings are unwrapped before destination
checks, and Git forms that may invoke configured fsmonitor, pager,
external-diff, or filter programs do not bypass admission.

A definite peer conflict and uncovered or uncertain own scope block, while
potential/unknown/no-known- conflict classifications remain bounded advisories.
PostTool success/failure is durably recorded before runtime probes and
completes the exact token-bound
lease. Admission intent, replay key, token, targets, and completion proof remain
in a mode-0600 hashed session namespace across timeouts for exact duplicate/Stop
replay rather than being guessed or released.
`work-context admit` commits a lease only in its final save, so a well-formed
refusal (for example a parallel sibling refused while another call holds the
session's single operation slot) retires its intent; a lost process, timeout, or
unparseable reply stays pending.

Before admitting a new mutation, the guard recovers up to four other calls'
records of the current incarnation within a 1.5-second slice and without waiting
on their locks: with no nonterminal broker operation it retires them; otherwise
it replays a lost admission by its exact idempotency key when the CLI lacks the
broker proof surface (a replay retires only on refusals raised after admit's
idempotency lookup), completes a recorded outcome, or asks `work-context
reconcile` to finalize a lease whose PostToolUse never arrived. That command
proves the call inactive from controller-owned turn and descendant evidence, so
a sibling still running in the same turn is kept; an outcome that was never
observed is reported as `fail`. A PostToolUse whose admission reply was lost
replays it and completes the lease with the observed result, and a background
shell call completes when the provider reports its launch. Same-call
Pre/Post/Stop activity is serialized by a stable local lock.

`agent-hook` evaluates every ordinary rule first and invokes the locked
`agent-session.coordination.v1` capability only after an aggregate allow. A
prerequisite denial remains blocked; no orchestration bootstrap may supersede
owner-liveness admission. The guard applies one 50-second global subprocess
budget inside the setup-owned dispatcher timeout.

For Stop, the guard emits `runtime-kit.session-coordination-result.v1` with a
`not-run`, `clean`, `pending`, or `unavailable` status. This typed transaction
result is separate from provider presentation: `agent-hook` may prescribe
reconciliation only for `pending`, while legacy `systemMessage` or generic
decision output proves no broker state. A typed `pending` result also carries
the legacy provider block fields during the nils-cli rollout so the released
consumer remains fail-closed.

In advisory mode, older/missing coordination surfaces remain usable with bounded
degraded guidance; in enforce mode they retain accurate no-enforcement guidance.
Hook output never includes raw session/capability/incarnation/checkout values,
peer summaries, mailbox bodies, or private registry paths. The physical checkout
lease above shares the same explicit enforce-mode boundary.

The guard accepts `--capabilities --format json` as a side-effect-free
self-probe. Its capability map contains no retired orchestration admission
contracts; ordinary intent and coordination enforcement still applies.

## Runtime deadlines and degraded outcomes

Executable runtime rules use independent child deadlines and an explicit
`timeout_posture`. A timeout no longer erases completed outcomes or skips later
mandatory rules. Allowed `warn` or `effect_gated` timeouts create mode-0600,
redacted incidents under the XDG state `agent-hook/degraded` tree; terminal
PostTool success/failure correlates them without retaining raw commands,
paths, prompts, or provider identifiers. A bounded summary keyed by policy,
rule, error, effect, product, and platform aggregates recurrence and the latest
completion. Completed blocks and closed/unknown effect outcomes remain
authoritative.

## Dirty-checkout adoption

Dirty-checkout adoption is an opt-in advisory layered over the enforce-mode
checkout gate. With `AGENT_RUNTIME_DIRTY_CHECKOUT_ADOPTION` set to `1` and
coordination mode set to `enforce`, a dirty
`UserPromptSubmit` may use released `git-cli worktree dirty-snapshot` to issue a
mode-0600, one-time, five-minute bearer challenge bound to the exact repository,
checkout instance, session digest, authorization-turn digest, HEAD/branch state,
and content snapshot. The private context keeps Q&A read-only and asks the agent
to obtain explicit takeover authorization or use `git-cli worktree add`; it does
not parse natural-language authorization or adopt automatically. Snapshot failure,
unsupported state, malformed output, an active Git operation, or existing lease
makes the advisory silent while later file/index mutation continues to fail
closed.

After exact authorization, the PreToolUse gate admits the transition only through
the resolved managed `git-cli` executable, or through this hook's own
`checkout-lease-guard.py adopt-dirty` launcher, and only when the private
challenge or adopted receipt belongs to the current agent session. A released
git-cli that reads the challenge only through `--challenge-fd`
(sympoies/nils-cli#1761) gets the launcher command. The launcher reads the
one-time challenge from stdin, requires it to match the issued reason-file
digest, and parents git-cli through a private Unix socket, so the challenge
never reaches argv. An older git-cli gets the legacy argv command. Released `git-cli worktree
adopt-dirty` then rechecks and consumes the challenge under the lease lock, and
publishes one privacy-safe receipt and an adopted lease-v2 record in the same
transaction. The strict embedded lease-v2 adoption block is the guard's
authoritative provenance input; it preserves receipt ID/schema, snapshot ID,
authorization-turn and reason digests, adoption time, and challenge issue time
across same-session refresh. `git-cli worktree revoke-dirty` removes only
matching receipt-bound ownership and never changes checkout content. Challenge
records, adoption-provenance fields, and provider-visible evidence exclude raw
prompts, bearer values, reason text, filenames, paths, diffs, and file contents,
and require this one-time value to remain private.

A separate dirty-checkout exception admits only one recognized ref-only operation
through the resolved `git` executable: selected branch delete/move/copy forms, or
tag deletion and lightweight/forced tag creation with explicit `--no-sign`. It
mints no lease, requires a valid session and safe checkout state, and remains
blocked by live foreign ownership, stale/unowned lease state, Git operations,
an executable `reference-transaction` hook, or an off-default primary checkout.
Redirects, dynamic arguments, command-local Git/executable retargeting, compound
mutations, and every co-resident working-tree/index write are rejected. File and
index protection remains unconditional for staged, unstaged, and untracked-only
dirt. Codex and Claude register the shared guard on `UserPromptSubmit`.

## Default-branch delivery guard

`block-unsafe-default-delivery.py` owns the shell-side delivery-mode boundary.
It admits a non-governed executable when shell expansion changes only its path
prefix (for example `$HOME/.local/bin/tool` or `~/.local/bin/tool`) while
retaining the literal basename; every suffix component must be literal, so a
wholly dynamic executable, shell glob/brace/extglob syntax, or an expanded path
ending in `git` or `semantic-commit` remains fail-closed. Refusals include the
matched rule, extracted operation, command-context provenance, and, when one
word could not be classified, that word (`word=`), so an unverified target is
distinguishable from a proven default-branch write and the word to spell
literally is named.

In a simple `for` loop, the hook classifies a command variable assigned a
literal path just before the loop if the loop cannot reassign that variable.
Simple `case` patterns are not command words, but the arm bodies are still
classified.

The same opaque classification applies when glob, brace, extglob, tilde, zsh
`=command`, or zsh glob-qualifier syntax appears directly in command position,
even without a variable prefix. The zsh extended-glob repetition, exclusion, and
negation operators (`#`, `~`, and `^`) are opaque there as well. A lone `[`, the
`[[` reserved word, and a zsh `$+name[key]` presence test with a literal key are
literal test syntax that cannot name `git` or `semantic-commit`, so they stay
classifiable. A `[`/`[[` test never executes its operands, so they are not
scanned for hidden commands; a substitution among them is still classified.
`block-direct-git-commit.py` shares that literal-test helper and does not scan
test operands for a Git subcommand, because the test never executes them.

Both Git guards classify every command substitution the shell would run:
`$(...)` unquoted or inside double quotes, and backticks quoted or not,
including in test operands and assignments. The shared tokenizer parses each
body as its own simple command ahead of the command it expands and leaves a
dynamic placeholder word in its place, so several substitutions in one command
stay arguments instead of leaving a stray `$` in command position. A `)` inside
`${...}` stays part of the expansion, as does a `|`, `;`, or `&` (`${m%|*}` is
one word), and `$((cmd) )` is read as a substitution as bash reads it; an
arithmetic `$(( ... ))` is one word whose substitutions are still classified.

Single-quoted text, shell comments, escaped markers, and quoted-delimiter
here-doc bodies stay literal; an unquoted-delimiter here-doc body expands every
substitution (it has no quotes or comments, so an apostrophe there stays
literal), and inside a substitution its lines are classified like any other
script text. When that body feeds `cat`, `python`/`python3`, or `jq` by bare
name or from `/bin` or `/usr/bin`, no pipe or process substitution reads its
output on, the body has no line continuation, and nothing else in the command
runs a shell (a shell name anywhere, or `.`/`source`/`eval`/`exec` in command
position), redefines command resolution (an alias, function, hash, or `PATH`
change), or redirects into a file (anything but `/dev/null` or a numeric `>&N`
dup), only its substitutions are classified; the rest is data. A refusal caused
by here-doc text suggests quoting the delimiter (`<<'EOF'`). Both Git guards
parse strictly: shell comments are dropped before tokenizing (only a `#` after
an unescaped blank, newline, `;`, or `&`, outside `[[ ]]` and any open
parenthesized group, counts as a comment), and a command the tokenizer still
cannot parse (for example an unterminated quote) is refused as unresolved
instead of yielding no commands.

A substitution body runs in a subshell, so default-delivery applies the shell
state it changes (aliases, PATH, `cd`, executable resolution) only within that
body: a governed `semantic-commit commit --message "$(cat <<'EOF' ... EOF)"`
keeps the classification it has without the substitution. The commit guard's
program-lookup scan stays conservative and still counts PATH changes inside
substitution bodies.

The commit guard also refuses literal `git config --global` writes unless
`GIT_CONFIG_GLOBAL` selects a temporary or `AGENT_HOME/out` child without
symlink redirects. It recognizes inline environment assignments, literal
unconditional exports, and their scope in nested shell strings and
substitutions. Global reads and repository-local configuration remain allowed.
System writes are always refused because `GIT_CONFIG_GLOBAL` does not redirect
`--system`. Fixture setup must also use `GIT_CONFIG_NOSYSTEM=1`; `HOME` alone
leaves the real XDG Git configuration exposed. Dynamic target paths remain
unresolved: pass a literal output target or establish it in the hook's inherited
environment. Conditional or subprocess setup cannot prove the inherited target;
use an inline target assignment on the Git invocation instead.

After alias, hash, command-table, PATH, sourced-function, `enable`, or zsh
`disable` state changes, later bare command words are opaque. This taint is
monotonic across the conservative flattened shell scan: nested removals never
make an outer executable trusted. Redirections are ignored when judging such a
command, so a query such as `alias name 2>/dev/null` stays query-only. Only a
word in assignment position assigns `PATH` or `path`: a leading assignment (also
after `!`, `{`, `then`, `do`, `time`, or zsh `nocorrect`) or a declaration
builtin's operand, never an argument such as a `grep -o 'path=[^ ]*'` pattern.
`$${` is the `$$` PID expansion followed by a literal `{`, so it is not read as
`${`.

`block-unsafe-default-delivery.py` resolves the selected remote's cached local
default branch and blocks raw `git push` forms that target it, including force,
force-with-lease, deletion, wildcard, matching-branch (`:` / `+:`), and implicit
current-default pushes. It also blocks mutating `semantic-commit commit`,
`fixup`, and `squash` on the default branch of the repository that invocation
actually commits in. Ambiguous pushes without an explicit refspec fail closed
because Git configuration can retarget them. So does any refspec destination
that contains a shell expansion. The hook drops redirections before it reads a
command. zsh, bash, and dash read some forms differently, such as `>! word`,
`{fd}>file`, `10>file`, and `&>file`. The hook reads such a command with and
without each word that a shell may pass on, and refuses it if any reading is
refused. It refuses every command that has too many of these forms to try them
all, whatever the command runs. The hook also refuses a push whose
text it cannot read with certainty: an unquoted expansion, glob, or parenthesis
in a push word or redirection target, a quoted `"$NAME:x"` that zsh can read as
a modifier, or an uncertain boundary around the push, such as a `case` or a
comment with quotes inside parentheses. A push proven to target the default
branch keeps its `blocked` marker.
PreToolUse performs no live `ls-remote` or provider probe; implicit, all/mirror,
delete, matching, wildcard, and missing-cache cases fail closed, while live
remote truth remains owned by the delivery CLI. It leaves explicit
feature-branch pushes, `git push --dry-run` (unless an unquoted expansion comes
before the option), `git push --help`, semantic-commit
help/dry-run, and the governed `forge-cli repo push-default` invocation
available. On the checked-out default branch it also leaves `git pull --dry-run`
(with only value-less flags, since a value option could take `--dry-run` as its
value and still fast-forward) and a `git reset` whose commit is absent or
`HEAD`/`@` available, because neither can move the branch; a reset to any other
commit, a dynamic word, or a merge, pull, cherry-pick, or `update-ref` that
moves the default branch stays refused.

A semantic-commit `--help`, `--dry-run`, or
`--validate-only` counts only when every word before it is a literal, known
option or value: a dynamic word, an unknown option, or a redirection-like word
in a value slot could swallow it in semantic-commit's own parser, so the
invocation is classified as authoring. A zsh glob qualifier or alternation group
(`word(N)`, `(a|b)`) counts as dynamic. Raw `git send-pack` and `git http-push`
publish refs outside the push classifier and fail closed toward `git-cli push`.

Exact authorized `semantic-commit default-branch` preview and mutation forms are
admitted only through the active trusted managed CLI with a full expected HEAD,
explicit absolute repository, primary checkout, authoritative remote-free or
aligned cached-default identity, and correct receipt behavior: preview uses
`--dry-run` without a receipt, while mutation requires a new outside-repository
receipt. The removed `local-default` spelling and ordinary default-branch commit
forms remain blocked.

A `semantic-commit` target resolves from explicit `--repo`, so a
cross-repository invocation is classified against the repository it mutates
rather than the tool workdir. A bare authoring invocation after an unverified
shell command fails closed as `[default-delivery: unverified]`
(`rule=executable-resolution`) because PATH, hashes, aliases, functions, or
shell command tables may have changed; that refusal says the executable identity
is unproven, not that the target is the default branch, and the one-shot waiver
never admits it. The hook can classify a literal `cd /worktree && semantic-commit
commit ...`, or `git -C /worktree add -- <paths> && semantic-commit commit ...`
when the commit runs in or explicitly targets that same linked worktree and
PATH contains only absolute directories.
The managed executable and non-default commit target still have to pass their
usual checks. Other compound forms should use a separate tool call with the
target checkout as its top-level workdir. Help, `--dry-run`, and
`--validate-only` forms author nothing and stay available after earlier
commands. Relative or expanded destinations,
nested shells, and command-local `GIT_*`/`HOME` overrides also fail closed, and
raw Git still fails closed after every shell-context change or missing per-call
workdir attestation. An absolute `git -C /path/to/repository ...` target remains
independently classifiable. A blocked verdict names the resolved repository, how
it resolved, and the first failing precondition.

When a `semantic-commit` target stays unresolvable, one command may state a
reason inline as `AGENT_RUNTIME_DEFAULT_DELIVERY_WAIVER=<reason>`; that is
handler admission, not a rule override, and it never reaches a proven
default-branch target or a raw Git path. Hook admission is intentionally
independent of cached upstream ancestry: `semantic-commit default-branch` owns
the full transaction proof and rejects already-ahead, behind, diverged, or
unknown relations. The hook is a guardrail rather than a shell sandbox; provider
rules and the forge-cli expected-base, one-signed-commit, verified-fast-forward,
exact-old-object compare-and-swap, and post-push read-back contract are
authoritative. The internal exact lease does not make raw or caller-controlled
`--force-with-lease` an allowed route.

`scripts/sync-runtime-surfaces.sh` materializes shared handlers under
`$CODEX_HOME/hooks/` and `$HOME/.claude/hooks/`. It installs the shared
digest-pinned policy and delegates provider registration to `agent-hook setup`.
Codex registry writes run before the final setup reconciliation. Claude
settings updates preserve the provider's hook groups.

A running session keeps the nils-cli bundle it started with, so before an
apply touches the live home the sync runs a compatibility preflight: it
enumerates the running sessions and probes each distinct bundle whose
`agent-hook` resolves into a trusted nils-cli installation, which must
validate the new policy and pass the dispatch-budget probes of
`tests/ci/test_hook_dispatch_budget.py`. A refusing bundle stops the apply
before any live write and names the session ids and bundle versions;
`--allow-incompatible-hook-sessions` continues anyway and still lists them.

Only for these bundle probes, `AGENT_RUNTIME_TRUSTED_CLI_ROOT` adds the
exact executable directories it names to the default managed and system
locations. An older version in a supported Homebrew prefix's
`Cellar/nils-cli` remains eligible even when the variable names only the
package `bin` directory or the current version. Both the reported name and
the resolved target must be `agent-hook`. The sync runs the resolved file
only if it belongs to a trusted installation.

All probes share one deadline. A missing or untrusted executable, a timeout,
an execution error, or undecodable output leaves the affected sessions
unknown. Only successful validation and dispatch probes count as compatible.
A host without a bundle-reporting `agent-session` warns once and continues.

During `--agent-hook-remove --apply`, a refusal without the override or a
failure of the preflight itself triggers a warning. The sync skips policy
publication and removes the ingress with the current policy. An unknown
bundle alone does not prevent publication.

The installed policy enables the shared Python runner with agent-hook 1.46.1
and newer; older versions retain standalone handlers. To restore standalone
handlers without reinstalling the binary, run from the kit checkout:

```sh
AGENT_RUNTIME_HOOK_PYTHON_RUNNER=0 bash scripts/sync-runtime-surfaces.sh --apply
```

Run the normal sync without that setting to enable the runner again. The sync
updates the policy digest together with the policy.

## Project read-back reminders

Codex SessionStart routes `compact` to `user-prompt-agent-docs.sh`, using an
existing dispatcher handler slot. A separate rule uses the existing
`startup|resume|clear` group, so native ingress groups do not overlap and run
the same policy twice. The health check keeps its original matcher.

The consuming project launcher supplies `AGENT_RUNTIME_PROJECT_READBACK_PATHS`
in the Codex process environment: a JSON array of **complete absolute file
paths**, in read-back order. For example, a project can construct the value
from its own resolved paths:

```python
import json
import os

os.environ["AGENT_RUNTIME_PROJECT_READBACK_PATHS"] = json.dumps(
    [str(instructions_path.resolve()), str(current_work_path.resolve())]
)
# Launch Codex with this environment through the project-owned launcher.
```

The project owns path selection and any role-specific instructions inside
those files. The adapter does not discover roles, search parent directories,
execute project scripts, or read file contents. It emits a SessionStart
`hookSpecificOutput.additionalContext` reminder listing existing absolute
files, preserving complete paths.
Missing files, directories, relative paths, and non-string entries are omitted.
An absent, malformed, non-array, or empty setting produces no reminder. It is
stateless, so a later compact boundary checks file existence again.

For one narrow case the adapter does read a file: on `compact` only, the
launcher may also set `AGENT_RUNTIME_PROJECT_CONTEXT_FILE` to one absolute file
path (a short, project-maintained status card). The adapter appends the file's
text verbatim to the same `additionalContext`, after the path list, when the
file is a regular file whose final path component is not a symlink, is owned by
the current user, is non-empty, is at most 10240 bytes, and is valid UTF-8.
Any failed check, a relative path, or an unset variable falls back to the
path-only output with no error, and `startup`, `resume`, and `clear` never
inject it. Nothing is executed or parsed, the adapter keeps no state, and the
project owns what the file says and how fresh it is (for example by rewriting it
atomically on a schedule). The size cap keeps the output well below Codex's
per-hook-output limit of roughly 2,500 tokens.

Normal sync materializes the handler and `agent-hook setup` previews and owns
the new compact ingress; never hand-edit the legacy target fragments or
bypass provider hook trust review. Source dispatch/setup fixtures establish
policy and output behavior only. Fresh native acceptance requires an
authorized tester to trust the exact hook normally and confirm that real
Codex 0.162.x automatic compaction delivers the reminder before the next model
request, following the [native SessionStart contract](https://learn.chatgpt.com/docs/hooks#sessionstart).
The trusted ingress probe is recorded in
[#297](https://github.com/sympoies/agent-runtime-kit/issues/297); it does not
establish installation or consumer adoption of this adapter.

### Remote command advisory

The Bash pre-tool hook allows non-interactive remote `ssh` commands and suggests
`remote-cli exec` for literal argument vectors or `remote-cli shell --script-file`
for shell scripts. SSH connection options may need corresponding host configuration.
Interactive SSH, session attachment, file transfer and Git transport are excluded.

When shell input may reach SSH, the hook omits the rewrite suggestion because
the proposed command cannot safely preserve that input. Detected SSH is still
included in the best-effort counts.

The hook records only UTC daily counts of detected raw SSH and `remote-cli exec` or
`shell` invocations under `${AGENT_RUNTIME_REMOTE_SSH_COUNTS_DIR}`, defaulting to `${XDG_STATE_HOME}/remote-ssh-advisory/`.
Counts describe detected tool invocations, not successful remote operations.

### Privileged containers

The Bash pre-tool hook refuses `docker run` and `docker create` with
`--privileged`, for Codex and Claude. Such a container shares the host kernel
and devices, so an init system inside it changes host sysctls and logins. The
message lists alternatives: a fake `systemctl` result, `systemd-analyze verify`,
`systemd-run --user`, or an unprivileged LXD container.

The check covers direct commands, shell strings, `ssh`, and commands behind
`sudo`, `flock`, `remote-cli`, `setsid`, `sg`, `stdbuf`, `su`, `systemd-run` and
`timeout`, also in combination. A command with more than 32 nested shell strings
that mention the flag is refused unread.

A word that is only an expansion can hold options, so two harmless forms are
refused too: `docker run $IMAGE --privileged`, and a search for the text over
`ssh $HOST`. Write the host name out for such a search.

It does not read scripts, Compose files or a here-document sent to a remote
shell. It does not see a command name or the flag held in a variable, or a
command behind a launcher that is not listed. It does not check `docker start` or
`docker restart` of an existing container. There is no allowlist or override. A
script that needs a privileged container is reviewed in its own repository.

### Foreground Bash limit

The Bash pre-tool hook denies a foreground call whose timeout exceeds the
foreground limit (default 180 s, override `AGENT_RUNTIME_FOREGROUND_MAX_SECONDS`;
an invalid value uses the default). A non-finite or out-of-float-range timeout
(for example `1e999`, which parses to infinity, or an integer too large for
float) is denied as over the limit. The deny message points at
`run_in_background: true`, which survives across turns and notifies on
exit; background calls are always allowed. A call that must keep the turn open
may prefix `AGENT_RUNTIME_ALLOW_LONG_FOREGROUND=<non-blank reason>`; the
stripped reason is appended to a best-effort JSONL audit file under
`${AGENT_RUNTIME_FOREGROUND_EXCEPTION_DIR}`, defaulting to
`${XDG_STATE_HOME}/foreground-bash-limit/`, and a whitespace-only reason is
denied like an empty one. The hook is registered for Claude only: it reads the
Claude Bash timeout and `run_in_background` fields, which the Codex hook
surface does not expose.

The same hook denies a command with a zsh parameter expansion flag, such as
`${(f)name}`, in the foreground or background. Claude Code (observed on 2.1.354)
cannot parse the flag and opens its dangerous-removal dialog even in bypass
mode, so an unattended session would wait. No hook or allow rule can answer that
dialog. The denial suggests syntax that bash and zsh both read, such as
`while IFS= read -r`. Text the shell keeps literal is not denied: single quotes,
escapes, comments, and a here-document with a quoted delimiter. The hook never
approves a call, so the dialog still covers real dangerous removals.
