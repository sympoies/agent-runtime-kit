# Development reference

## What This Document Is

On-demand setup and operations reference for `agent-runtime-kit`: host setup,
runtime synchronization, private overlays, render commands, test matrices,
coupled `nils-cli` work, and release detail. For routine contributor principles
and validation routing, start at the root
[`DEVELOPMENT.md`](../../DEVELOPMENT.md). Repository purpose, runtime model,
and directory map live in [`README.md`](../../README.md).

This repository is the content source of truth for agent runtime surfaces:
skills, plugin metadata, hooks, render templates, manifests, policy docs, and
tests. It does not ship a CLI binary — the `agent-runtime` command and the rest
of the runtime surface live in `sympoies/nils-cli` and install through
`brew install sympoies/tap/nils-cli`. The one artifact this repo itself
publishes is the standalone Linux container image at
`ghcr.io/sympoies/agent-runtime-kit`; see [`RELEASING.md`](../../RELEASING.md) for how
that image is versioned and cut.

The local gate stack is mature. `scripts/ci/all.sh` runs an ordered gate stack
covering policy/skill governance, nils-cli pin alignment, Codex/Claude
render and golden diff, drift audit, surface-registry acceptance, the
skill-surface shape diagnostic, sandbox install rehearsal, runtime-smoke,
project-local overlay smoke, the shared hook contract, version-baseline
mirrors, product leakage audit, and memory policy checks.
`scripts/setup.sh` contains the brew-first host bootstrap path for installing
the released `agent-runtime` binary, rendering home prompt docs (sync wires them),
activating Claude/Codex runtime homes and their `agent-hook`-owned provider
hook ingress (through the `sync-runtime-surfaces.sh` delegation), pruning stale
managed surfaces, and running doctor.

## Setup

Install the released CLI surface first:

```bash
command -v brew >/dev/null 2>&1
brew tap sympoies/tap
brew install sympoies/tap/nils-cli
agent-runtime --version
```

Codex and Claude auto-load the home policy, which routes to `core/policies/` runbooks
by name. General orientation and specialized references remain optional until
the task needs them. The repository's finish-line validation is declared in
`VALIDATION.toml`, which also declares its `[path_classes]`.

### Managed-session coordination documentation

`AGENT_HOME.md` carries the global invariant: coordination helps agents route
already-authorized delivery work and avoid worktree or task-scope collisions,
but it cannot create or expand work authorization.
`core/policies/session-coordination.md` is the canonical detailed policy for
peer-request dispositions, bounded sender waiting, default advisory behavior,
the informational task-start `agent-session board` check, unmanaged sessions,
and explicit enforcement. The home policy routes to it by name.

Keep user authorization, repository policy, and provider consent distinct from
work-context metadata. Global policy and hook guidance belong here; the
`agent-session` CLI and protocol contract belong in `sympoies/nils-cli`.

For a first-time host or clean reinstall, prefer the setup wrapper and preview
it first. If Homebrew is already present or managed by the operator, keep
`--skip-homebrew-install`; otherwise omit that flag so setup can install
Homebrew non-interactively.

```bash
bash scripts/setup.sh --profile core --skip-homebrew-install --dry-run
bash scripts/setup.sh --profile core --skip-homebrew-install
```

Both `setup.sh` and `sync-runtime-surfaces.sh` need Python 3.11+ and resolve it
through `scripts/lib/runtime-python.sh` rather than trusting `python3` on
`PATH`: `AGENT_RUNTIME_PYTHON` first, then `python3.14` … `python3.11`, then
Homebrew's `python3` at its standard prefixes, then `python3` only when it is
new enough. macOS login shells often put the system Python 3.9 ahead of
Homebrew, so every profile installs Homebrew `python@3` on macOS; Linux hosts
use their system `python3`. Without a suitable interpreter, both scripts stop
before mutating anything and name what to install.

The wrapper keeps the Homebrew / CLI-tool and home-prompt gates in shell, then
delegates runtime surface bootstrap to `agent-runtime bootstrap-host` for render,
install, prune-stale, and skill-surface verification. Setup then invokes
`scripts/sync-runtime-surfaces.sh --product claude --no-pull --no-prune
--no-verify` and the matching Codex command so the local `claude-kit` and
`codex-kit` marketplaces are materialized into state home, registered, and
installed when the product CLIs are available.

Manual phase recovery remains supported:

```bash
agent-runtime render --source-root "$HOME/.config/agent-runtime-kit" \
  --target home-prompt
agent-runtime render --source-root "$HOME/.config/agent-runtime-kit" \
  --target home-prompt --product codex
agent-runtime render --source-root "$HOME/.config/agent-runtime-kit" \
  --target home-prompt --product claude
agent-runtime render --source-root "$HOME/.config/agent-runtime-kit" --product codex
agent-runtime render --source-root "$HOME/.config/agent-runtime-kit" --product claude
agent-runtime install --source-root "$HOME/.config/agent-runtime-kit" \
  --product codex --live-home "${CODEX_HOME:-$HOME/.codex}" \
  --state-home \
  "${CODEX_AGENT_STATE_HOME:-$HOME/.local/state/agent-runtime-kit/codex}" \
  --apply
agent-runtime install --source-root "$HOME/.config/agent-runtime-kit" \
  --product claude --live-home "$HOME/.claude" \
  --state-home \
  "${CLAUDE_KIT_STATE_HOME:-$HOME/.local/state/agent-runtime-kit/claude}" \
  --apply
agent-runtime prune-stale --source-root "$HOME/.config/agent-runtime-kit" \
  --product codex --live-home "${CODEX_HOME:-$HOME/.codex}" --apply
agent-runtime prune-stale --source-root "$HOME/.config/agent-runtime-kit" \
  --product claude --live-home "$HOME/.claude" --apply
bash "$HOME/.config/agent-runtime-kit/scripts/sync-runtime-surfaces.sh" \
  --source-root "$HOME/.config/agent-runtime-kit" \
  --product claude --no-pull --no-prune --no-verify --apply
bash "$HOME/.config/agent-runtime-kit/scripts/sync-runtime-surfaces.sh" \
  --source-root "$HOME/.config/agent-runtime-kit" \
  --product codex --no-pull --no-verify --apply
agent-runtime doctor --source-root "$HOME/.config/agent-runtime-kit" \
  --product codex --live-home "${CODEX_HOME:-$HOME/.codex}" \
  --state-home \
  "${CODEX_AGENT_STATE_HOME:-$HOME/.local/state/agent-runtime-kit/codex}" \
  --profile core
agent-runtime doctor --source-root "$HOME/.config/agent-runtime-kit" \
  --product claude --live-home "$HOME/.claude" \
  --state-home \
  "${CLAUDE_KIT_STATE_HOME:-$HOME/.local/state/agent-runtime-kit/claude}" \
  --profile core
```

## Verified-Signature Push Fallback

`main` is protected by repository rules that require verified commit
signatures. Keep that protection in place. If a direct push fails with a rule
error such as:

```text
GH013: Repository rule violations found
Commits must have verified signatures
error: cannot run gpg: No such file or directory
```

use a branch plus PR flow instead of weakening the rule or bypassing signing.
For agent sessions, continue to use the managed worktree, `semantic-commit`,
and `forge-cli` delivery path required by the repo policy. For manual human
maintenance from a fresh machine with `gh auth login` and repo write access, the
fallback is:

```bash
git switch -c docs/<short-topic>
git push -u origin HEAD
gh pr create --base main --head "$(git branch --show-current)"
```

Local GPG or SSH commit signing is optional for this fallback path. Configure it
only when the operator wants signed local commits as part of their normal setup;
do not make GPG installation a bootstrap prerequisite for every contributor.

Program work uses an ordinary tracker and child issues when coordination is
needed. Record current decisions, owner, validation, and delivery status on the
relevant issue. Close a superseded PR explicitly after its replacement is
provider-visible.

## Refreshing Runtime Surfaces

For a rollout, fast-forward the checkout first, then run the sync with `--apply`.

After managed runtime surface changes land, use
`scripts/sync-runtime-surfaces.sh` for the daily refresh path. It pulls the
active checkout, renders and wires the per-product home prompts, and renders
Codex and Claude targets. It installs new handlers for all selected products
before publishing the shared, digest-pinned `agent-hook` policy. It keeps
retired handlers until the new policy passes validation. A single-product
refresh leaves the other product's handlers untouched. Use the default
selection to refresh both products when they share the policy.

The sync activates the
`agent-hook setup`-owned provider hook ingress (transactional cutover with
rollback on failure), installs the rendered surfaces into the runtime homes,
registers the local `codex-kit` and `claude-kit`
plugin marketplaces from symlink-free state-home copies when the product CLIs
are available, and runs the skill-surface doctor probes; it is dry-run by
default and writes only with `--apply`. Because the hook ingress is owned by
`agent-hook setup`, `agent-runtime install` never writes hook registrations —
verify hook health with `agent-hook doctor`. With `--apply`, the sync checks the
installed `nils-cli` against the pinned minimum before the pull and again after
it, and a failed check stops the sync before it writes a managed file. Keep
`scripts/setup.sh` for first-time host bootstrap and CLI tool installation; it
delegates the same plugin registry and hook activation after bootstrap.

Codex refresh keeps a marketplace registration when its root already matches
the materialized copy, refreshes active plugins through `plugin add`, and removes
only stale installed managed plugins. Codex 0.160.0 can delete a preceding
foreign managed delimiter when removing or replacing a marketplace table.
Every registry write therefore snapshots the provider config and conserves the
census of exact standalone managed marker lines, without an owner whitelist.
On marker loss, it restores the exact pre-step bytes and mode, emits a
digest/count receipt, and stops with exit 65 before later activation. It never
reconstructs another owner's block or relaxes `agent-hook` validation. Literal
marker-shaped lines inside TOML strings are conservatively included in the
census; layout interpretation remains with `agent-hook`.

Before writing runtime surfaces, Codex apply checks whether the `codex-cli`
on `PATH` advertises `notice.hide_rate_limit_model_nudge` in its persistent
setter help. If it does, activation sets the preference in the selected Codex
home after hook setup, using the same executable. A setter error stops sync
and returns the setter's exit status. When the capability is unavailable, sync
warns and continues without setting the preference. Upgrade to
[nils-cli v1.42.1](https://github.com/sympoies/nils-cli/releases/tag/v1.42.1) or
newer to enable it. Dry-run prints the command with the resolved home.

Run refresh with other provider-config writers idle. Restoration uses a
content/identity recheck followed by atomic replacement, rather than a kernel
fence against concurrent writers. If the post-step target cannot be safely read
or restoration encounters drift, the private `.codex-config-snapshot.*` file is
retained for operator inspection and the command stops. Keep that recovery
state private and resolve the refusal before retrying.

`manifests/retired-skill-ids.json` defines the retired skill IDs for both products.
CI uses full Git history to replay the upgrade and rollback from the 66-skill
revision pinned in `tests/runtime-smoke/convergence/run.sh`.

For non-technical operators setting up another Mac through an agent, use the
copyable clean-reinstall prompt in
[`macos-agent-bootstrap-prompt.md`](macos-agent-bootstrap-prompt.md).

## Opt-in agy author policy

The Antigravity (`agy`) home uses the shared author rules for edits, testing,
validation and delivery. It uses generic question routing. Codex and Claude
remain the only full products. Default setup, sync and doctor stay scoped to
those products. The [support matrix](../../SUPPORT_MATRIX.md#antigravity-agy)
lists the agy status of each surface.

### How agy loads rules

[Google Antigravity Rules, “Managing rules in Antigravity CLI”](https://antigravity.google/docs/rules/#managing-rules-in-antigravity-cli)
describes prompt expansion. The CLI checks the launch directory and ancestors
through the repository root for `AGENTS.md`, `GEMINI.md` and `.agents/rules/*.md`.
It also supports global rule files under `~/.gemini` and `~/.gemini/config`,
modular rules under `~/.gemini/config/rules` and installed plugin rules.
Repository rules therefore have their own native discovery path.

The kit state directory is outside those documented locations. Rendering and
installation alone do not inject a prompt. A launcher must verify and include
the policy once in the initial prompt of a fresh session. Leave resumed
conversations intact. The launcher owns permissions and transport. Installing
the policy grants no additional rights and changes no provider settings,
credentials, plugins, hooks or workspace files.

### Install and verify

Run from a durable kit checkout with Python 3.11+ and the pinned
`agent-runtime` available. Select a dedicated agy state root outside the
checkout. Set `AGY_KIT_STATE_HOME` to that directory in the example below.
The helper takes the path through `--state-home`. Preview is the default.

```bash
state="${AGY_KIT_STATE_HOME:?Choose a dedicated agy state directory}"
python3 scripts/lib/home-policy.py agy --state-home "$state" --dry-run
python3 scripts/lib/home-policy.py agy --state-home "$state" --apply
python3 scripts/lib/home-policy.py agy --state-home "$state" --check
```

Preview prints the two destinations without writing. Apply renders an isolated
copy of the current template with `agent-runtime render --target home-prompt
--product agy`, expands the checkout’s absolute `core/policies/` path and
publishes two owned files relative to the chosen root.

- `home-policy/AGENT_HOME.md` contains the UTF-8 policy. Preserve its exact bytes.
- `home-policy/source.json` uses `agent-runtime-kit.home-policy.v1` with
  `product` set to `agy`, `source_root`, `source_commit` (null outside Git),
  `template_sha256` for the source template and `sha256` for the installed bytes.

Use the same checkout and state root for the read-only `--check`. Require
exit zero and capture its single lowercase SHA-256 digest. Read the policy
once, compare the digest of that buffer with the returned value, decode
strict UTF-8 and pass that same buffer privately. Stop before launch on
any error or mismatch. Never log policy text. The receipt detects drift and
assumes a trusted local state directory.

After a revision or template change, preview and apply again. Apply can
restore a missing policy with an intact receipt. A missing receipt beside an
existing policy, a foreign owner, a redirected file or invalid content requires
manual inspection. The owner checks the shared sections and required rules
as well as the digest. Refresh and removal capture and verify the displaced
files before discarding them. On publication failure the owner restores the
previous files without replacing a competing entry. If restoration conflicts,
inspect the reported private recovery directory and preserve unfamiliar files.
To remove the owned pair while keeping other files, run
`python3 scripts/lib/home-policy.py agy --state-home "$state" --remove`.

## Opt-in agy settings defaults

Antigravity CLI reads user settings from `~/.gemini/antigravity-cli/settings.json`.
Managed `agent-session start --agent agy` sessions admit only a reviewed set of
keys, an empty `permissions.allow`, an empty `statusLine.command`,
`useG1Credits: false`, and no MCP servers, and refuse unknown keys.

### Settings, permission and MCP parity

| Setting or surface | Claude default | Codex default | agy equivalent | Status | Source |
| --- | --- | --- | --- | --- | --- |
| Project `AGENTS.md` loading | `pluginConfigs["agents-md@builtin"].options.instructionFiles = "claude-md-and-agents-md"` in `$HOME/.claude/settings.json` | Native (no setting required) | Native (`AGENTS.md`, `GEMINI.md`, `.agents/rules/*.md` discovered automatically) | not wanted | [`sync-runtime-surfaces.sh`](../../scripts/sync-runtime-surfaces.sh), [`harness-shape-claude.md`](harness-shape-claude.md#2-project-scope-prompt-agentsmd), [How agy loads rules](#how-agy-loads-rules) |
| Native auto-memory off by default | `autoMemoryEnabled: false` in `$HOME/.claude/settings.json` when absent | Not shipped (no equivalent setting) | No native auto-memory toggle in `settings.json`; adding an unreviewed key fails managed launch admission | not possible | [`sync-runtime-surfaces.sh`](../../scripts/sync-runtime-surfaces.sh), [`memory.md`](../../core/policies/memory.md), [launch checks](https://github.com/sympoies/nils-cli/blob/main/crates/agent-session/docs/specs/agy-provider-design.md#launch-and-guarded-input) |
| Tool permission mode and `permissions.allow` | Not shipped (native Claude config and launch flags govern permissions) | Not shipped in user `config.toml` (only reviewer subagent profiles set `sandbox_mode = "read-only"`) | `toolPermission: "request-review"` and `permissions.allow: []` when absent; preserves user `ask`/`deny` rules and never adds an `allow` rule | the same | [`agy-settings.py`](../../scripts/lib/agy-settings.py), [Antigravity CLI permissions](https://antigravity.google/docs/cli-permissions), [launch checks](https://github.com/sympoies/nils-cli/blob/main/crates/agent-session/docs/specs/agy-provider-design.md#launch-and-guarded-input) |
| Paid credits opt-out (`useG1Credits`) | Not applicable | Not applicable | `useG1Credits: false` when absent; never turns on paid credits | the same | [`agy-settings.py`](../../scripts/lib/agy-settings.py), [Antigravity CLI reference](https://antigravity.google/docs/cli/reference), [launch checks](https://github.com/sympoies/nils-cli/blob/main/crates/agent-session/docs/specs/agy-provider-design.md#launch-and-guarded-input) |
| Status line (`statusLine`) | Not shipped | Not applicable | Not managed by the kit; managed agy sessions require `statusLine.command` to stay empty | not wanted | [`SUPPORT_MATRIX.md`](../../SUPPORT_MATRIX.md#antigravity-agy), [`harness-shape-claude.md`](harness-shape-claude.md#11-status-line-statusline-in-settingsjson), [launch checks](https://github.com/sympoies/nils-cli/blob/main/crates/agent-session/docs/specs/agy-provider-design.md#launch-and-guarded-input) |
| MCP servers (`mcp_config.json`) | Not shipped (secret boundary) | Not shipped (secret boundary) | Not managed by the kit; managed agy sessions start with no MCP servers and refuse any configured server | not wanted | [`SUPPORT_MATRIX.md`](../../SUPPORT_MATRIX.md#antigravity-agy), [`harness-shape-claude.md`](harness-shape-claude.md#12-mcp-servers-per-user-mcp-config), [launch checks](https://github.com/sympoies/nils-cli/blob/main/crates/agent-session/docs/specs/agy-provider-design.md#launch-and-guarded-input) |
| Hook registration in settings | `hooks` block in `$HOME/.claude/settings.json` via `agent-hook setup` | `config.toml` via `agent-hook setup` | Not in `settings.json`; agy reads `~/.gemini/config/hooks.json` (tracked separately from settings parity) | not possible | [`SUPPORT_MATRIX.md`](../../SUPPORT_MATRIX.md#antigravity-agy), [launch checks](https://github.com/sympoies/nils-cli/blob/main/crates/agent-session/docs/specs/agy-provider-design.md#launch-and-guarded-input) |

### Apply and verify

Use `scripts/lib/agy-settings.py` to preview, apply, or verify the safe agy
defaults. Preview (`--dry-run`) is the default and prints a unified diff without
writing. Pass `--settings-path <path>` to target a disposable or non-default
file.

```bash
python3 scripts/lib/agy-settings.py --dry-run
python3 scripts/lib/agy-settings.py --apply
python3 scripts/lib/agy-settings.py --check
```

`--apply` flushes the unified diff to stdout before writing atomically with
mode `0600` (tightening an existing broader mode to `0600`). It defaults only
absent keys (`toolPermission: "request-review"`, `permissions.allow: []`,
`useG1Credits: false`), uses compact JSON when pretty-printing would exceed the
64 KiB managed-session size limit, and keeps all existing user keys intact. It
refuses symlinked paths or ancestors, non-regular files, malformed JSON
(including nonstandard constants such as `NaN`), duplicate keys, and outputs
that still exceed 64 KiB. If an existing file holds a key or value that managed
agy sessions refuse (for example, an unknown key, a non-empty
`permissions.allow`, `useG1Credits: true`, or a non-empty `statusLine.command`),
`--apply` preserves the user's setting with a warning on stderr and `--check`
exits non-zero.

## Diagnosing Untrusted-Input Failures

Agent runtime trust checks intentionally reject writable policy, handler, or
producer inputs. A checkout created under a group-writable umask such as `0002`
can materialize group-writable files even when Git records only the executable
bit. When a clean source revision reports an untrusted-input failure, inspect
the resolved path and mode before diagnosing a repository defect; installed
managed surfaces use stricter modes, and `tests/hooks/run.sh` sets `umask 022`
for the same reason.

Long-running agent processes also keep the environment present at launch.
Removing an export from shell configuration does not remove it from an existing
Codex, Claude, tmux, or gateway process. Compare a fresh process or a narrowly
sanitized invocation before attributing a sudden suite-wide change to source.

## Overlaying Private Skills

Personal **global skills** — ones that should be available in every session but
do not belong in this repo's governed, rendered catalog — are created under
`$AGENT_PRIVATE_SKILLS_HOME`, not committed here and not hand-placed in the
runtime homes. This is the canonical home for opening a new global skill
(including sensitive or machine-local ones): scaffold it with the
the `setup-project` creation helper into `$AGENT_PRIVATE_SKILLS_HOME/.agents/skills/<name>/`,
then manage it from here through `scripts/sync-private-skills.sh`. The script
keeps that private skill SOURCE tree separate and symlinks each skill into the
per-user skill namespaces the local agent products discover:

- Codex: `$CODEX_HOME/skills/<name>` (default `$HOME/.codex/skills/<name>`)
- Claude: `$HOME/.claude/skills/<name>`

Unlike `sync-runtime-surfaces.sh`, this overlay does not render, install through
nils-cli, or touch any manifest — project-local `SKILL.md` is already the
native format these products consume. The target namespaces do not collide with
the managed plugins under `plugins/<domain>/skills/`. The overlay
refuses to clobber any path it does not own, so a private skill named after a
runtime-kit domain dir is skipped rather than overwriting it. The script is
dry-run by default; pass `--apply` to write, and `--prune` to drop overlay
symlinks whose source skill was removed or no longer targets that product.
When `$AGENT_PRIVATE_SKILLS_HOME` is unset it is a safe no-op, so hosts without
a private tree are unaffected.

By default a private skill is exposed to both products. To target a
subset, add `<skill>/agents/products.txt` with one exact product per line:
`codex` or `claude`. A missing file preserves the all-product
behavior. An existing file must be non-empty and must not contain blank,
duplicate, or unknown entries. The sync validates every declaration before it
creates a runtime directory, updates a link, or prunes an owned link, so invalid
metadata fails closed without partial runtime mutation. Product narrowing takes
effect on existing owned links when `--prune` is supplied; real directories and
foreign symlinks remain untouched.

The private `.agents/skills` root, each skill directory, and every subordinate
resource inside a skill must resolve to real paths below the declared private
home. Symlinked resources or canonically escaped source boundaries fail closed
before apply or prune can mutate a runtime home. Each selected product's skills
target components must also be real, canonical children of its configured
runtime home. The sync preflights every selected target before starting the
first product, so one redirected Codex or Claude root cannot receive
links, lose pruned entries, or leave a partial multi-product update.

Offline coverage lives in `tests/smoke/sync-private-skills.sh`.

## Repository Layout

The directory map is owned by [`README.md`](../../README.md) ("Repository map"), which
is the orientation entrypoint for this repo. The validation sections below name
the `tests/` and `scripts/ci/` paths they exercise directly, so this guide does
not duplicate the tree.

## Documentation Changes

`docs/source/docs-placement-retention-policy-v1.md` is optional canonical
context. Read it when adding, promoting, moving, indexing, or
cleaning durable docs; an ordinary edit to an existing document does not need
to reload the placement manual.

## Helper And Script Boundary

Durable runtime behavior belongs in `sympoies/nils-cli`: render, install,
uninstall, doctor, drift audit, JSON contracts, exit-code contracts, parsers,
and shared capability binaries.

Top-level repository scripts under `scripts/` are Bash glue. They may bootstrap
a host, chain CI gates, compare fixture output, or call released nils-cli
binaries. Keep them compatible with macOS system Bash 3.2 and Linux Bash; avoid
Bash 4-only features unless the script declares a narrower host contract.

Python is acceptable for skill-local helpers under `core/skills/**/bin/` when the
logic is owned by one skill and does not define a shared runtime contract. Render
those helpers through a thin shell wrapper when a product expects an executable
script. If the helper becomes cross-skill, semver-sensitive, or relied on for
stable machine output, extract it to nils-cli and declare it in `required_clis`.

## Skill Lifecycle Changes

Use these procedures for managed catalog creation and removal. These procedures apply only to this kit. Consuming-repo
project-local adoption, creation and removal use `meta:setup-project` and its
on-demand references; they must not edit kit manifests or product output.

### Managed skill creation

#### Contract

Prereqs:

- Run from the `agent-runtime-kit` repository root.
- The request is for a repo-owned managed skill, not a project-local overlay.
- `agent-runtime` is installed from the released nils-cli package and available
  on `PATH`.
- The caller has supplied or accepted a canonical skill ID in the form
  `<domain>.<skill>`.

Inputs:

- Skill ID, domain, skill name, supported products, description,
  `required_clis` floors, parent intents, example user request, and admission
  rationale.
- Optional skill-owned `scripts/`, `bin/`, `fixtures/`, or docs support
  folders when the workflow needs them.
- Explicit approval for any new plugin domain.

Outputs:

- `core/skills/<domain>/<skill>/SKILL.md.tera`.
- `manifests/skills.yaml` v2 entry with complete `invocation`, honest
  `exposure.profile: default`, and concrete `required_clis` values or an
  explicit empty map for prose-only skills.
- `manifests/plugins.yaml` containment update, and product plugin metadata
  only when a new domain was approved.
- Rendered product output, golden snapshots, sandbox expected skill list
  updates, and runtime-smoke matrix/case coverage.

Failure modes:

- The skill ID is malformed or collides with an existing source or manifest
  entry.
- A new domain was requested without explicit user approval.
- `required_clis` contains placeholders or references an unreleased binary.
- The capability is agent bookkeeping, a one-command wrapper, execution mode,
  or child lifecycle phase without a reviewed direct-user outcome.
- The entry claims `advanced`, `internal`, or `opt-in` exposure that neither
  product installer can implement.
- The workflow would leave a skill without render, sandbox, or runtime-smoke
  acceptance coverage.

#### Entrypoint

Use the repository shape directly:

```bash
skill_id="<domain>.<skill>"
domain="${skill_id%%.*}"
skill="${skill_id#*.}"

mkdir -p "core/skills/$domain/$skill"
$EDITOR "core/skills/$domain/$skill/SKILL.md.tera"
$EDITOR manifests/skills.yaml
$EDITOR manifests/plugins.yaml
```

After editing, run governance and render validation:

```bash
bash scripts/ci/skill-governance-audit.sh --update-counts
bash scripts/ci/skill-governance-audit.sh
agent-runtime render --product codex --update-golden
agent-runtime render --product claude --update-golden
bash scripts/ci/sandbox-install-rehearsal.sh
bash tests/runtime-smoke/run.sh --mode deterministic --domain "$domain"
```

Use the full gate before committing or opening a PR:

```bash
bash scripts/ci/all.sh
```

#### Workflow

1. Resolve the canonical ID and reject project-local overlay requests.
2. Inspect existing `core/skills/<domain>/`, `manifests/skills.yaml`, and
   `manifests/plugins.yaml` before editing.
3. If the domain is new, stop and get explicit approval because it changes both
   product surfaces.
4. Create `SKILL.md.tera` with the standard front matter, H1, Contract,
   Entrypoint, Workflow, and Boundary sections.
5. Add the v2 skill manifest entry for every supported product. Name the parent
   intent, a direct example request, and why this is a user outcome. New skills
   must never enter `migration.pending_disposition` or the #562 ledger.
6. Add plugin containment for the skill. For existing domains, do not touch
   unrelated plugin metadata.
7. Add runtime-smoke matrix coverage and any case-runner probe needed to prove
   the skill surface.
8. Run `bash scripts/ci/skill-governance-audit.sh --update-counts` after the
   source, manifest, sandbox, and runtime-smoke surfaces are in place.
9. Render all supported products, refresh golden snapshots, run governance audit, and
   run the relevant smoke checks.
10. Leave staging, commit, PR creation, and issue state updates to the caller's
    delivery workflow.

#### Boundary

This skill owns scope judgment and the ordered lifecycle checklist for adding a
repo-owned skill. It does not hide broad YAML rewrites inside prose. If repeated
adds require structured mutation, dry-run/apply plans, or reference graph
output, extract that behavior to released `nils-cli` first and then call it
from this workflow, following
[Commands for procedures](../../core/policies/commands-and-documents.md).

### Managed skill removal

#### Contract

Prereqs:

- Run from the `agent-runtime-kit` repository root.
- The target is a repo-owned managed skill in `manifests/skills.yaml`.
- The first pass is dry-run only. File mutation requires explicit apply
  approval from the user or the active delivery plan.
- `agent-runtime` is installed from the released nils-cli package and available
  on `PATH`.

Inputs:

- Canonical skill ID in the form `<domain>.<skill>`.
- Optional explicit cleanup approval for retained historical docs. Historical
  plan records are retained by default.

Outputs:

- A dry-run list of active files and reference classes that would change.
- After apply approval: removed `core/skills/<domain>/<skill>/` source,
  `manifests/skills.yaml` entry, `manifests/plugins.yaml` containment, product
  render metadata, golden snapshots, sandbox expected skill pins, runtime-smoke
  cases, hook metadata, and maintained docs references.
- A reviewed `manifests/skill-dispositions.yaml` row is retained when the skill
  belongs to the frozen #562 migration cohort; it records destination,
  replacement/compatibility needs, and live cleanup instead of deleting history.
- A validation summary proving no active references remain.

Failure modes:

- The target skill is ambiguous or not represented in the manifest.
- Active references remain after apply.
- The workflow would edit historical `docs/plans/**` records without explicit
  cleanup approval.
- The validation gate fails after removal.

#### Entrypoint

Start with a dry-run reference inventory:

```bash
skill_id="<domain>.<skill>"
domain="${skill_id%%.*}"
skill="${skill_id#*.}"

rg -n "$skill_id|$skill" \
  core manifests targets tests docs/source SUPPORT_MATRIX.md DEVELOPMENT.md
```

Classify matches before editing:

- source skill directory
- skill manifest entry
- plugin containment
- product plugin metadata or target path
- rendered build output and golden snapshots
- sandbox expected skill lists
- runtime-smoke matrix and case-runner probes
- hook metadata
- maintained docs
- retained historical records under `docs/plans/**`

After apply approval and edits:

```bash
bash scripts/ci/skill-governance-audit.sh --update-counts
bash scripts/ci/skill-governance-audit.sh
agent-runtime render --product codex --update-golden
agent-runtime render --product claude --update-golden
bash scripts/ci/sandbox-install-rehearsal.sh
bash tests/runtime-smoke/run.sh --mode deterministic --domain "$domain"
bash scripts/ci/all.sh
```

#### Workflow

1. Confirm the skill ID exists exactly once in `manifests/skills.yaml`.
2. Build the dry-run inventory with `rg` and classify every active reference.
3. Exclude `docs/plans/**` from default mutation. Keep those records as
   historical evidence unless the user explicitly asks for cleanup.
4. Present the planned active delta and stop unless apply approval is already
   part of the active plan.
5. Remove the source directory and active manifest entry. If the ID belongs to
   the frozen migration cohort, update its disposition row to `reviewed`; never
   delete or replace a baseline row to make a new pending skill fit.
6. Remove plugin containment and product metadata for the target skill.
7. Remove rendered/golden/sandbox/runtime-smoke/hook references.
8. Run `bash scripts/ci/skill-governance-audit.sh --update-counts` to refresh
   maintained active skill-count surfaces without touching historical
   `docs/plans/**` records.
9. Re-run the reference inventory and fail if active references remain outside
   the allowed historical set.
10. Run governance, render, sandbox, runtime-smoke, and full CI validation.

#### Boundary

This skill owns safe removal sequencing and the decision to retain historical
records. It does not own a general-purpose deletion engine. If removal needs a
stable dry-run/apply planner or machine-readable reference graph, implement and
release that primitive in `sympoies/nils-cli`, then pin the consumed binary in
`manifests/skills.yaml`.

## Coupled nils-cli Work

Many changes here need unreleased `nils-cli` behavior. That work stays in
`sympoies/nils-cli`, not this repo. Build a debug binary without replacing the
Homebrew release and point the content gates at it:

```bash
cargo build -p nils-agent-runtime \
  --manifest-path "$HOME/Project/sympoies/nils-cli/Cargo.toml"

AGENT_RUNTIME="$HOME/Project/sympoies/nils-cli/target/debug/agent-runtime"
"$AGENT_RUNTIME" render --product codex
"$AGENT_RUNTIME" audit-drift
```

`scripts/dev/with-nils-version.sh` wraps this — it resolves a released, source,
or local nils-cli surface, puts the full binary set on `PATH`, prints the
resolved version, and runs your command:

```bash
scripts/dev/with-nils-version.sh local           -- \
  agent-runtime render --product codex
scripts/dev/with-nils-version.sh src:my-fix      -- bash tests/hooks/run.sh
scripts/dev/with-nils-version.sh release:v1.0.0  -- agent-runtime audit-drift
```

Mind the version-policy gate: Position 1 blocks below the compatibility minimum,
admits exact minimum through validated, and warns while continuing when the host
is newer than validated. This lets coupled development run the full behavior
stack without calling an unreleased/ahead surface validated. Policy movement is
governed by the authorized adoption workflow; `cargo install --path` is never the default loop.

`docs/source/nils-cli-version-workflows.md` owns the full clone / worktree /
downgrade / coupled-dev / bump procedures and the exact content-gate command
list.

For installed broker-proof recovery acceptance, run:

```bash
python3 scripts/ci/session-coordination-installed-acceptance.py
```

This opt-in entrypoint requires matching released `agent-session` and
`agent-hook` binaries, plus installed Codex hook bytes matching this checkout.
By default it resolves the selected `agent-session` and its executable
`agent-hook` sibling; it falls back to `PATH` when no selection is configured.
Use `--agent-session-bin` and `--agent-hook-bin` with absolute paths to override
both binaries, and `--installed-hooks` to select the hook directory explicitly.

The entrypoint copies only the coordination guard and its shared helper into a
temporary runtime home, constructs fixture-owned authority/state, and discards a
real successful admission reply.

Recovery must use prepare-admission-proof/proof without replay; terminal retirement preserves
active and unrelated data, and unknown proof blocks execution. Stdout is a JSON
receipt containing versions, SHA-256 digests, command counts, and outcome
metadata; prompts and authority values are omitted. No live sessions are
started or inspected. Existing source-linked coupled acceptance remains
separate. Position 13 runs the receipt oracle's negative controls without
requiring an installed matching pair.

## Build And Render

Regenerate product outputs from repository root:

```bash
agent-runtime render --target home-prompt --product agy
agent-runtime render --product codex
agent-runtime render --product claude
agent-runtime render --target support-matrix
```

Refresh render-golden snapshots when the intended output changes:

```bash
agent-runtime render --target home-prompt --product agy --update-golden
agent-runtime render --product codex --update-golden
agent-runtime render --product claude --update-golden
agent-runtime render --target support-matrix --update-golden
git diff -- tests/golden/
```

Review the generated diff before committing it.

The root `SUPPORT_MATRIX.md` is the rendered matrix followed by a
hand-maintained [agy section](../../SUPPORT_MATRIX.md#antigravity-agy).
The `manifests/surfaces.yaml` reader in `agent-runtime` rejects an `agy`
product, so those rows cannot be generated. When the rendered matrix changes,
replace only the text above that section and keep the section itself.

## Historical convergence boundary

The convergence fixture installs and rolls back an immutable 66-skill source.
Under the explicit `v1.31.1` plan retirement, its old plan workflows are no
longer executable. Baseline and rollback verify exactly the three missing plan
CLI diagnostics; every other blocking finding still fails. Current-source
installs require zero blocking findings. Warning admission, exact inventories,
installed receipts, registry ownership and idempotence
remain checked throughout the lifecycle.

## Validation

Run the current full local gate:

```bash
bash scripts/ci/all.sh
```

Print its coverage boundary without running the gates:

```bash
bash scripts/ci/all.sh --describe-coverage
```

The local command runs the canonical repository stack against the active
`nils-cli` surface. It requires a clean committed source because position 8
executes convergence acceptance from the surface registry; a dirty source is
rejected before position 1 instead of after the earlier gates have run. Use
targeted checks while editing, then commit the reviewed change before the
canonical pre-PR run. GitHub CI replays that stack at the minimum and validated
release lanes. Each lane splits the shared-hook cases over two runners with
`HOOKS_TEST_SHARD`: one runs `scripts/ci/all.sh` with shard `1/2`, the other runs
`tests/hooks/run.sh` with shard `2/2`. Leave the variable unset to run every case
locally. Host/authenticated product acceptance remains conditional; run
it when the affected contract calls for it rather than describing an ordinary
local pass as proof of that lane.

That currently performs:

1. nils-cli minimum/validated policy: `agent-runtime doctor --class
   version-alignment --pin docs/source/nils-cli-pin.yaml` — blocks below
   `minimum_supported_tag` or any `required_clis[]` floor, admits through
   `validated_tag`, and warns above validated before continuing downstream
2. `scripts/ci/skill-governance-audit.sh` repo/create/remove fixture checks,
   plus the human documentation checks: `npm ci --ignore-scripts --prefix
   tools/docs-readability`, `npm test --prefix tools/docs-readability`,
   `npm run lint --prefix tools/docs-readability`, and
   `node tools/docs-readability/test-consumer.cjs`. The shared writing policy
   is in [`human-docs.md`](../../core/policies/human-docs.md).
   The kit also runs [`docs-check`](../../tools/docs-readability/README.md#opt-in-to-reference-checks)
   over all committed Markdown. It compares structural findings with
   `.docs-check-baseline.json` and rejects increases against fetched main
   once that baseline exists there. CI tests privacy with invented terms.
   A real denylist belongs only in a trusted job.
3. `agent-runtime render --target home-prompt` for neutral, Codex, Claude and agy,
   then `agent-runtime render --product codex`
4. `agent-runtime render --product claude`
5. `agent-runtime render --target support-matrix`
6. render-golden refresh plus `git diff --exit-code -- tests/golden/`
7. `agent-runtime audit-drift` plus all fixtures under `tests/drift/`
8. `python3 scripts/ci/security-hardening-audit.py` plus
   `bash scripts/ci/validate-surfaces-manifest.sh --execute-acceptance`
9. `agent-runtime doctor --class skill-surface --product codex` shape preflight
10. sandbox install rehearsal dry-run plus expected skill-list diff
11. `bash tests/runtime-smoke/run.sh --mode deterministic`
12. `bash tests/projects/project-local-smoke/run.sh`
13. `bash tests/agent-hook/run.sh`, then `bash tests/hooks/run.sh`
14. `python3 scripts/ci/version-baseline-audit.py check` — deterministic,
    network-free consistency gate over the version-baseline mirrors: the
    `README.md` "Version baseline" table, each `docs/source/harness-shape-*.md`
    "Version Floors" statement and Codex/Claude "Coverage Summary" table, and
    `docs/source/nils-cli-surface.md` must agree with their sources of truth
    (`manifests/runtime-roots.yaml` for the product floor,
    `docs/source/nils-cli-pin.yaml` for both nils-cli roles, and
    `manifests/surfaces.yaml` for per-surface floors). Run `… report` for an
    advisory installed-vs-latest probe.
15. `bash scripts/ci/product-leak-audit.sh --self-test` plus
    `bash scripts/ci/product-leak-audit.sh` — broad-sentinel leakage audit over
    rendered/loaded product artifacts, with documented allowlist reasons in
    `scripts/ci/product-leak-allow.yaml`. The same position runs three more
    static audits: `bash scripts/ci/macos-portability-audit.sh` (after its
    `--self-test`), which fails on the bash 3.2 and BSD-tooling spellings that
    Linux CI cannot execute; `python3 core/hooks/shared/portable-paths-scan.py
    --tracked`, which rejects machine-local home paths in tracked active docs
    and canonical sources; and `python3 tests/ci/test_write_location_audit.py`
    plus `python3 scripts/ci/write-location-audit.py`, which flag new
    hard-coded agent state directories unless they name a class declared in
    `core/policies/write-locations.md` or carry a reasoned entry in
    `scripts/ci/write-location-allow.toml`. The position also runs
    `python3 tests/ci/test_native_escape_bash32.py`, the dynamic bash 3.2
    counterpart of the portability audit: it executes the review contract's
    escape and final-outcome hooks under a real bash 3.x when the host has one
    (#509) and skips with a notice otherwise.
16. `bash tests/memory-runtime/run.sh` — memory policy and product defaults.
17. `python3 tests/ci/test_ci_gate_coverage.py`,
    `python3 tests/ci/test_policy_simplification.py`, and
    `python3 tests/ci/test_context_budget_skill_bodies.py` plus the
    context-budget audit self-test/check — executable coverage disclosure,
    rendered home prompts, resolved edit requirements, intent routing,
    validation deduplication, unchanged-prompt budgets, and per-skill rendered
    body budgets. Skill-body surfaces are discovered from
    `build/<product>/plugins/*/skills/*/SKILL.md` rather than listed inline, so
    a new oversized skill fails the gate on the commit that adds it; a body over
    target needs an `allow`/`reason`/`tracking` override in
    `SKILL_BODY_OVERRIDES`.

Position 6 is deliberately a consistency check, not an independent semantic
oracle: it regenerates committed goldens from the same canonical source before
comparing them. The repository-wide audit behind #148 found these semantic
owners for the rendered classes:

| Rendered class | Position 6 proves | Independent semantic owners |
| --- | --- | --- |
| Home prompts | source/render agreement | policy-simplification and context-budget contracts at position 17 |
| Product skills and reviewer agents | source/render agreement | skill governance, exposure, sandbox-install, deterministic-smoke, and product-leak gates at positions 2 and 8-15 |
| Support matrix | source/render agreement | surface-manifest acceptance and version-baseline consistency at positions 8 and 14 |

Add or change a semantic invariant at its lowest stable owner and capture a
meaningful failing mutation there. A refreshed golden alone is never evidence
that the invariant is protected.

Position 1 retains the silent-drift protection while separating admission from
reproducibility. As of nils-cli v1.25.0 the schema-v2 doctor owns stable-version
comparison: below minimum blocks, above validated warns and must still traverse
the behavior stack, and exact minimum/validated provider lanes retain formal
reproducibility. Blocking CI verifies role-owned archive digests before running
downloaded surfaces. Docker and published images always use validated plus its
checked-in release digests.

The surface manifest validation at position 8 also executes the promoted
acceptance entries, which currently cover one `kind=ci` command and one
`kind=live` command from the registry.

The skill-surface shape diagnostic at position 9 is a deterministic
preflight, not live Codex Desktop acceptance. It validates only the
runtime-kit source/link-map surface that Codex would discover; live skill
visibility still requires `codex debug prompt-input` in a fresh Codex
Desktop session. When the source surface grows new entries, bump
`SHAPE_EXPECTED_MIN_CHECKS` only if the doctor-reported check count changes,
and record the reason in the bump commit.

The executable hook consumer suite accepts `AGENT_HOOK_BIN` for an independently
built binary. Check the [test preconditions](#agent-hook-test-preconditions) before a
macOS, non-admin or direct run.

For targeted checks:

```bash
bash scripts/ci/skill-governance-audit.sh
bash scripts/ci/skill-governance-audit.sh --fixture create
bash scripts/ci/skill-governance-audit.sh --fixture remove
python3 scripts/ci/security-hardening-audit.py
bash scripts/ci/validate-surfaces-manifest.sh
bash scripts/ci/validate-surfaces-manifest.sh --execute-acceptance
if bash scripts/ci/validate-surfaces-manifest.sh \
  tests/surfaces/invalid-acceptance.yaml; then exit 1; else test $? -ne 0; fi
agent-runtime audit-drift
agent-runtime audit-drift --source-root tests/drift/source-manifest-missing/
bash scripts/ci/sandbox-install-rehearsal.sh
bash tests/runtime-smoke/run.sh --mode matrix
bash tests/runtime-smoke/run.sh --mode install
bash tests/runtime-smoke/run.sh --mode install --format json
bash tests/runtime-smoke/run.sh --mode deterministic
bash tests/runtime-smoke/run.sh --mode deterministic --domain meta
bash tests/runtime-smoke/run.sh --mode deterministic --domain media
bash tests/runtime-smoke/run.sh --mode deterministic --domain browser
bash tests/runtime-smoke/run.sh --mode deterministic --domain conversation
bash tests/runtime-smoke/run.sh --mode deterministic --domain evidence
bash tests/runtime-smoke/run.sh --mode deterministic --domain pr
bash tests/runtime-smoke/run.sh --mode deterministic --domain dispatch
bash tests/runtime-smoke/run.sh --mode deterministic --domain reporting
bash tests/projects/project-local-smoke/run.sh
bash tests/runtime-smoke/run.sh --mode product --product codex
bash tests/runtime-smoke/run.sh --mode product --product claude
bash tests/runtime-smoke/run.sh --mode product --product codex --probe-only
bash tests/runtime-smoke/run.sh --mode product --product claude --probe-only
bash tests/runtime-smoke/run.sh --mode convergence
bash tests/runtime-smoke/run.sh --mode product --format json \
  > /tmp/runtime-smoke-product-summary.json
diff -u tests/runtime-smoke/product/expected/product-summary.json \
  /tmp/runtime-smoke-product-summary.json
if bash tests/smoke/deliver-lifecycle.sh; then exit 1; else test $? -ne 0; fi
bash tests/smoke/deliver-lifecycle.sh \
  --scratch-fork sympoies/agent-runtime-kit-smoke \
  --scratch-branch agent-runtime-kit-delivery-smoke
```

Runtime smoke install mode creates temporary Codex and Claude `live_home` and
`state_home` roots, runs `agent-runtime install --apply`, compares installed
skill surfaces with `tests/sandbox/<product>/expected-skills.txt`, and accepts
`agent-runtime doctor` only when its summary reports `block=0`. Host warnings
can vary and are not treated as install-smoke blockers.

Runtime smoke deterministic mode runs command-level probes inside temporary
fixture workspaces and writes artifacts under the run artifact directory.
Current deterministic coverage includes the `meta`, `media`, `browser`,
`conversation`, `evidence`, `issue`, `code-review`, `pr`, `dispatch`, and
`reporting` domains.
`screen-record` is host-sensitive: the deterministic media probe records a pass
when `screen-record --preflight` succeeds and records `skip-host-capability`
when the host capture prerequisites are unavailable.

`tests/projects/project-local-smoke/run.sh` validates project-local shim
coverage for `bootstrap`, `deploy`, `pre-pr`, and `release`. It executes
fixture `.agents/scripts/*.sh` files, installs Codex into a temp runtime home,
runs `agent-runtime doctor --check-project`, verifies both wired and
missing-script overlay reports, and exercises `setup-project` adoption
diagnostics against temporary repositories.

`tests/smoke/deliver-lifecycle.sh` is a controlled PR delivery smoke.
It refuses to run without a scratch fork and branch, and its default mode is a
credential-free `forge-cli pr deliver --dry-run`. Use `--execute-live` only for
an intentional scratch-repository PR lifecycle run.

Runtime smoke product mode is quarantined outside the default CI gate. Use
`--probe-only` to validate that Codex and Claude can be invoked with temporary
runtime homes only:

```bash
bash tests/runtime-smoke/run.sh --mode product --product codex --probe-only
bash tests/runtime-smoke/run.sh --mode product --product claude --probe-only
```

The probe is allowed to pass with a manual-only prompt note when the product CLI
is isolated correctly but the host lacks an isolated local provider or API key.
Without `--probe-only`, product mode also installs the current runtime surface
into temporary product homes and records prompt cases for representative skills.
Prompt execution is skipped by default. Set `RUNTIME_SMOKE_PRODUCT_EXECUTE=1`
only when the host has isolated provider/auth state for the product prompt path.
Product mode must not read or mutate real `$HOME/.codex`, `$HOME/.claude`,
auth, sessions, history, logs, or caches.

### Agent-hook test preconditions

`bash tests/agent-hook/run.sh` and direct runs of its test files need three things from the caller. They matter most
on macOS, where the default temporary directory is behind a symlink and socket paths are shorter than on Linux.

**A physical TMPDIR for direct runs.** `agent-hook setup` refuses a state directory with a symlink in its path and
reports `setup-state-dir-untrusted`. On macOS, `/var` and `/tmp` are symlinks. `run.sh` resolves TMPDIR itself. A
direct run must do the same:

```bash
TMPDIR="$(cd "${TMPDIR:-/tmp}" && pwd -P)" \
  AGENT_HOOK_BIN="$(command -v agent-hook)" \
  python3 tests/agent-hook/test_setup_migration.py
```

**A TMPDIR of at most 81 bytes on macOS.** The isolated launch test creates its tmux socket 22 bytes below TMPDIR, and
macOS allows 103 bytes for a socket path. Count the resolved path, including `/private`. A longer TMPDIR fails with
`tmux new-session failed` and `File name too long`.

**A toolchain directory the invoking user can trust.** The entrypoint resolves links to the real `agent-hook` file and
checks the directory that holds it. That directory must belong to the invoking user or root, and must not be writable
by group or others. Otherwise setup reports `No selectable agent-hook in the trusted toolchain`.

A package-manager install owned by an administrator therefore fails for any other user. Setting
`AGENT_RUNTIME_TRUSTED_CLI_ROOT` to that install does not help, because the ownership check still applies. Copy
`agent-hook` and `agent-session` from the same release into a directory that user owns, with mode `0755` or stricter.
Put it first on `PATH` and set `AGENT_RUNTIME_TRUSTED_CLI_ROOT` to it.

### Tester runbook: isolated full-policy fixture profile

Use the **isolated full-policy fixture** profile for disposable Claude
acceptance (#408, option b). It runs the canonical policy with every locked
guard present. There is no activity-only policy or profile selector for a
governed session to use; attempts to disable the checkout rule through config
are rejected. A synthetic working directory does not waive authenticated
mutation admission.

`agent-session activity setup` installs provider ingress, not runtime-kit
handler files. In particular, `CLAUDE_CONFIG_DIR` selects Claude settings,
while `agent-hook` resolves Claude handlers under `$HOME/.claude/hooks`.
An isolated settings directory with an empty HOME therefore still refuses
prompts with `checkout-lease-guard:capability-failure-closed`. That diagnostic
can mean **missing handler**, rather than missing session capability. Inspect
`agent-hook doctor --product claude`; do not remove or downgrade guard groups.

The credential-free executable recipe uses a stub provider, a private tmux
socket, fresh runtime-issued authority, and the actual installed prompt/Stop
ingress. It verifies working/idle reporting, the missing-handler refusal,
restoration and locked-override rejection:

```bash
TMPDIR="$(cd "${TMPDIR:-/tmp}" && pwd -P)" \
  AGENT_HOOK_BIN="$(command -v agent-hook)" \
  python3 tests/agent-hook/test_setup_migration.py \
  AgentHookSetupMigrationTests.test_isolated_full_policy_launch_keeps_guards
```

It requires the matching `agent-hook`/`agent-session` pair, tmux and the
[test preconditions](#agent-hook-test-preconditions). Missing
tmux fails the test, so the canonical gate cannot pass by skipping this
scenario. The canonical gate includes this test. On Linux, apply the
repository/dispatcher resource budget when invoking a focused test directly.

For a tester-owned candidate launch, allocate a new artifact root with
`agent-out project --topic isolated-acceptance --mkdir`. Set `kit_root` to the
candidate checkout, `fixture_root` to that allocation, `cli_root` to the
candidate CLI pair's directory, `python_root` to the directory of a supported
Python 3.11+ interpreter, and `provider_bin` to the synthetic provider
executable. Set `socket_parent` to a short writable OS temporary directory;
tmux sockets must fit the platform's Unix socket path limit. Their fresh
`socket_root` stays separate from the evidence root and provider `TMPDIR`.
Use absolute paths. Start with empty directories; never copy a
live provider home, environment, session record, capability or checkpoint.

```bash
socket_root="$(mktemp -d "${socket_parent:?}/acceptance-tmux.XXXXXXXX")"
mkdir -p "$fixture_root/provider-home/.claude" "$fixture_root/provider-config" \
  "$fixture_root/cwd" "$fixture_root/tmp"
chmod 700 "$fixture_root/provider-home" "$fixture_root/provider-home/.claude" "$fixture_root/provider-config" \
  "$fixture_root/tmp" "$socket_root"
env -i PATH="$cli_root:$python_root:/usr/bin:/bin" SHELL=/bin/sh TERM=xterm \
  HOME="$fixture_root/provider-home" CLAUDE_CONFIG_DIR="$fixture_root/provider-config" \
  XDG_CONFIG_HOME="$fixture_root/config" XDG_DATA_HOME="$fixture_root/data" \
  XDG_STATE_HOME="$fixture_root/state" AGENT_HOME="$fixture_root/runtime" \
  AGENT_RUNTIME_STATE_HOME="$fixture_root/runtime-state" \
  AGENT_SESSION_STATE_DIR="$fixture_root/session-state" \
  AGENT_SESSION_BIN="$cli_root/agent-session" \
  AGENT_RUNTIME_TRUSTED_CLI_ROOT="$cli_root" \
  TMPDIR="$fixture_root/tmp" TMUX_TMPDIR="$socket_root" \
  bash -s -- "$kit_root" "$provider_bin" "$fixture_root/cwd" <<'SH'
set -euo pipefail
kit_root=$1
provider_bin=$2
fixture_cwd=$3
SYNC_RUNTIME_SURFACES_LIB=1 . "$kit_root/scripts/sync-runtime-surfaces.sh"
SOURCE_ROOT=$kit_root
resolve_agent_hook_paths
# Preview only these fixture surfaces; do not run the live-runtime sync main.
sync_agent_hook_handlers claude "$HOME/.claude"
sync_agent_hook_policy
APPLY=1
sync_agent_hook_handlers claude "$HOME/.claude"
sync_agent_hook_policy
# Activity setup targets $CLAUDE_CONFIG_DIR/settings.json in this environment.
agent-session activity setup --agent claude --dry-run --format json
agent-session activity setup --agent claude --apply --format json
agent-hook doctor --product claude --format json
agent-session start --agent claude --agent-bin "$provider_bin" \
  --cwd "$fixture_cwd" --id fixture --coordination-mode enforce --format json
SH
```

`agent-session start` must provision the following inputs together; do not
invent their contents or copy them from another launch:

| Input | Required binding |
| --- | --- |
| `AGENT_SESSION_ID`, `AGENT_SESSION_RUNTIME_ID` | The new session record and its current runtime incarnation |
| `AGENT_SESSION_STATE_DIR` | The isolated session state root, including its broker/heartbeat |
| `AGENT_SESSION_CAPABILITY_FILE` | Runtime-issued owner capability, private regular file (mode `0600`) |
| `AGENT_SESSION_CHECKPOINT_FILE` | Runtime-issued checkpoint for this session/runtime |
| `AGENT_SESSION_ATTENTION_AUTHORITY` | Authority installed by this launch for provider activity |
| `AGENT_SESSION_COORDINATION_MODE` | `enforce`, with the normal claim/operation requirements |
| Provider event `session_id` | The provider conversation identity selected by this launch, not the managed session ID |

From inside the launched provider, `agent-session readiness --format json`
must pass before acceptance. Submit a synthetic prompt through registered
ingress and verify `agent-session activity status fixture --format json`
reports `working`, then `waiting` (idle) after provider completion evidence
(the fixture uses a Stop followed by a Claude `idle_prompt` notification).
Mutation acceptance additionally needs
a valid work-context claim and clean eligible checkout; the profile grants
neither automatically. Keep the full policy and trusted handler copies intact.

Use the same isolated environment and tmux socket directory for inspection
and cleanup. Stop only the fixture runtime, then remove its disposable state
through its owner. This profile proves hook/runtime integration with synthetic
inputs. It does not prove native provider UI behavior, authentication,
compaction/resume, deployment, or shared-device behavior. Route native
provider/device acceptance to the designated tester with separately
authorized test credentials.

Portable convergence mode stays credential-free and isolated. From a clean
committed clone, it verifies a historical 66-to-current-skill upgrade, receipt
  revision transition, independently rebuilt receipt entry/plan digests,
  baseline re-sync rollback, retired-surface prune, exact plugin refs and active
  skill IDs, operator-state preservation, and idempotency. Its four
redacted prompt/route fixtures validate only the declared routing contract;
authenticated routing and the bounded desktop action remain the post-merge
live acceptance lane.

## Release Boundary

Two independent release axes touch this repo:

- **This repo's own artifact** is the GHCR container image, cut from `main` on a
  CalVer tag. It is fully owned by [`RELEASING.md`](../../RELEASING.md) — that is the
  entrypoint for publishing a kit snapshot through `scripts/release.sh` /
  `.agents/scripts/release.sh`, not anything below.
- **The nils-cli surface** is an upstream dependency pinned by
  `docs/source/nils-cli-pin.yaml`. The steps below cover promoting a stable
  coupled nils-cli change into that pin.

Unreleased nils-cli debug binaries can be used to develop and validate this
repo, but they do not satisfy a released `required_clis` contract. After a
coupled change is stable:

1. Land the nils-cli PR.
2. Cut the nils-cli release.
3. Bump `sympoies/homebrew-tap`.
4. Upgrade the local Homebrew install and verify `agent-runtime --version`.
5. Refresh `docs/source/nils-cli-surface.md`.
6. Bump affected `required_clis` floors in `manifests/`.
7. Re-run `bash scripts/ci/all.sh`.

Do not touch `sympoies/homebrew-tap` for ordinary day-to-day development. It is
the release destination only.

## Product-floor bumps

Only make a floor bump when explicitly authorized. Check and report are verify-only; `python3 scripts/ci/version-baseline-audit.py check` is also CI Position 14. The sources are `manifests/runtime-roots.yaml`, `docs/source/nils-cli-pin.yaml`, and `manifests/surfaces.yaml`.


Only the **product floor** moves here. Follow
`.github/PULL_REQUEST_TEMPLATE/min-version-bump.md`.

1. Confirm target: `python3 scripts/ci/version-baseline-audit.py report` shows the latest stable; the dev host should already
   run it.
2. Edit the **lockstep set** to the new version:
   - `manifests/runtime-roots.yaml` — `<product>.min_version` and
     `recommended_version` → new version; `min_version_effective_from` → a
     forward date (~14-day runway from today).
   - `README.md` "Version baseline" row for the product (value + `(effective …)`).
   - `docs/source/harness-shape-<product>.md` "Version Floors" statement
     (`min_version` / `recommended_version` and `min_version_effective_from`).
   - The container pins, which must equal `recommended_version`:
     `CLAUDE_CODE_VERSION` or `CODEX_VERSION` in `docker/Dockerfile`, and the
     product's package in `docker/npm-cli-pins/package.json` and
     `docker/npm-cli-pins/package-lock.json`.
3. **Do NOT** touch per-surface `min_product` in `manifests/surfaces.yaml`,
   `SUPPORT_MATRIX.md` / goldens, or the nils-cli policy (those are
   independent / rendered / owned by the separate `adopt` procedure).
4. `agent-runtime render --product codex && … --product claude && … --target
   support-matrix`, then confirm `git diff -- tests/golden/` is clean (a pure
   floor bump produces no golden churn).
5. `bash scripts/ci/all.sh && bash tests/hooks/run.sh` — Position 8
   (container pins) and Position 14 (mirrors) must be green.
6. Commit via `semantic-commit` (`chore(runtime): …`) and open the PR via
   `forge-cli`, filling the `min-version-bump` template (include
   `agent-runtime doctor --product <product> --suggest-upgrade` output).
