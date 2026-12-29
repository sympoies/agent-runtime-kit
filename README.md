# agent-runtime-kit

`agent-runtime-kit` is the source repository for the local agent runtime layer
shared by **Codex CLI** and **Claude Code**. Skills, hooks,
policy docs, plugin metadata, manifests, and adapter templates are edited here,
then rendered into product-specific runtime homes.

**Antigravity** (`agy`) is not a full product here. The kit installs only an
opt-in home policy for it. See [Antigravity status](#antigravity-status).

Per-surface ship state is tracked in [`SUPPORT_MATRIX.md`](SUPPORT_MATRIX.md).

For repository maintenance, start with [`DEVELOPMENT.md`](DEVELOPMENT.md).
Detailed setup, render, hook, validation, coupled dependency, and release
procedures are in the
[`development reference`](docs/source/development-reference.md).

## What this repo owns

- Portable runtime source under `core/`: skills, hooks, policies, schemas, and
  product-independent helper content.
- Product adapters under `targets/`: Codex and Claude link maps,
  templates, and activation surfaces.
- Machine-readable inventory under `manifests/`: skills, plugins, product
  capabilities, runtime roots, CLI floors, and labels.
- Generated product output under `build/`, pinned by `tests/golden/`.
- Repository docs, plans, fixtures, and validation scripts.

This repo does **not** ship binaries and does not track host runtime state,
auth, sessions, logs, caches, generated backups, or secrets.

## Version baseline

| component | floor | source |
|---|---|---|
| Codex CLI (`codex --version`) | `0.153.0` (effective 2026-09-21) | `manifests/runtime-roots.yaml` |
| Claude Code (`claude --version`) | `2.1.335` (effective 2026-12-26) | `manifests/runtime-roots.yaml` |
| `nils-cli` surface (`agent-runtime --version`) | minimum `v1.47.17`; validated `v1.47.17` | `docs/source/nils-cli-surface.md` |

Per-skill `nils-cli` floors live in `manifests/skills.yaml` `required_clis`.
They may document older individual surfaces but cannot exceed the release-wide
compatibility floor.

The kit sets no `agy` floor. `nils-cli` [requires agy 1.5.32 or newer](https://github.com/sympoies/nils-cli/blob/main/crates/agent-session/README.md#start-and-observe-sessions)
for managed sessions.

## Antigravity status

| Need | Status | Where |
| --- | --- | --- |
| Author home policy | Opt-in. The kit installs a verified file. A launcher must put it in the first prompt. | [Install and verify](docs/source/development-reference.md#opt-in-agy-author-policy) |
| Settings and permissions | Opt-in. `agy-settings.py` previews and applies reviewed defaults while preserving user keys. | [Parity and usage](docs/source/development-reference.md#opt-in-agy-settings-defaults) |
| Skills, plugins, hooks, reviewer agents | Not shipped for agy | [`SUPPORT_MATRIX.md`](SUPPORT_MATRIX.md#antigravity-agy) |
| Default setup, sync and doctor | Codex and Claude only | [`SUPPORT_MATRIX.md`](SUPPORT_MATRIX.md#antigravity-agy) |
| Managed sessions (`agent-session start --agent agy`) | Owned by `nils-cli` | [`agent-session`](https://github.com/sympoies/nils-cli/blob/main/crates/agent-session/README.md#start-and-observe-sessions), [provider design](https://github.com/sympoies/nils-cli/blob/main/crates/agent-session/docs/specs/agy-provider-design.md), [capability inventory](https://github.com/sympoies/nils-cli/blob/main/crates/agent-session/docs/specs/agy-capability-inventory.md) |
| Login status, models, usage and account profiles | Owned by `nils-cli` | [`agy-cli`](https://github.com/sympoies/nils-cli/blob/main/crates/agy-cli/README.md) |

Do not rely on follow-up turns. A later prompt or mailbox wake to an idle agy
session can end without doing any work
([nils-cli#5044](https://github.com/sympoies/nils-cli/issues/5044), open).

## Runtime model

The repo separates source, rendered output, installed runtime homes, and
writable per-host state.

```text
core/                     manifests/         targets/
  skills/  hooks/  docs/  *.yaml             codex/   claude/
  policies/                                  link-map.yaml + adapter files
        |                     |                      |
        +---------------------+----------------------+
                              |
                              | agent-runtime render --product <codex|claude>
                              v
                         build/<product>/      (regenerated, golden-pinned)
                              |
                              | agent-runtime install --apply
                              v
       live_home: $CODEX_HOME   $HOME/.claude
       state_home: Codex and Claude use the XDG agent-runtime-kit state tree
```

Product output is manifest-selected rather than a recursive copy of `core/`.
The default `product` render target emits declared skills and agents; run
`agent-runtime render --target home-prompt --product <product>` for the separate
home-prompt target. Canonical policy documents stay under `core/policies/` and
the home prompt routes to them by name; they are not duplicated under
`build/<product>/core/policies/`.

Live Codex skill discovery reads installed `codex-kit` plugin bundles as
`<plugin>:<skill>` entries; live Claude discovery reads
`$HOME/.claude/plugins/<p>/skills/`. Both are populated from this repo's
rendered `build/` output by the runtime sync and install surfaces.

## CLI boundary

The `agent-runtime` command and the rest of the runtime surface
(`agent-hook`, `agent-out`, `forge-cli`, and related tools) live in
[`sympoies/nils-cli`](https://github.com/sympoies/nils-cli) and install via
Homebrew.

```bash
brew tap sympoies/tap
brew install sympoies/tap/nils-cli
agent-runtime --version
```

Skills declare the binaries they need through `required_clis`. Released
contracts are pinned only after the upstream nils-cli release and Homebrew tap
update complete. Local debug builds are validation tools, not the default
development loop.

Shell and Python helpers in this repo are glue: CI gates, fixture checks, and
skill-local data helpers. Stable parsers, exit-code contracts, cross-product
behavior, and shared capabilities belong upstream in nils-cli.

## Local setup

Clone or enter your local checkout. For persistent hook integration, add a
host-local path to `~/.zshenv` so hooks can name this checkout's validation
recovery lane by absolute path:

```zsh
# Replace this with your local checkout path.
export AGENT_RUNTIME_SOURCE_ROOT="/path/to/agent-runtime-kit"
```

Do not commit a personal absolute path to this repo. Do not point
`AGENT_RUNTIME_SOURCE_ROOT` at `$AGENT_HOME`, `$HOME/.agents`, `$HOME/.codex`, or
`$HOME/.claude`; it should point at the checked-out `agent-runtime-kit`. `$AGENT_HOME` is reserved for writable `agent-out` state.

For an agent-driven clean install or reinstall on another Mac, use the
copyable prompt in
[`docs/source/macos-agent-bootstrap-prompt.md`](docs/source/macos-agent-bootstrap-prompt.md).

## Development workflow

Codex and Claude auto-load the home policy, which names the installed checkout’s
`core/policies/` path. Run `bash scripts/sync-runtime-surfaces.sh
--check-home-policy` to check the installed links and policies directory. Each repository declares its finish-line validation in
a root `VALIDATION.toml`; the finish-line hooks enforce it.

Documentation placement changes can load
[`docs/source/docs-placement-retention-policy-v1.md`](docs/source/docs-placement-retention-policy-v1.md),
which remains canonical but is optional `project-dev` context rather than
required reading for every edit.

The full local validation gate is:

```bash
bash scripts/ci/all.sh
```

See [`DEVELOPMENT.md`](DEVELOPMENT.md) for contributor principles and the
routine finish-line. The
[`development reference`](docs/source/development-reference.md) owns setup,
render, drift-audit, smoke-test, and coupled `nils-cli` detail.

## Repository map

```text
.
├── AGENT_HOME.md        # shared home policy for Codex, Claude and agy
├── AGENTS.md            # repo-local policy for this checkout
├── DEVELOPMENT.md       # concise contributor principles and finish-line routing
├── RELEASING.md         # how the GHCR container image is versioned and cut
├── SUPPORT_MATRIX.md    # per-surface ship state
├── VALIDATION.toml      # finish-line validation contract + project path classes
├── core/
│   ├── docs/            # schemas and shared source docs
│   ├── hooks/           # shared and product-specific hook sources
│   ├── policies/        # portable runtime policies and retained records
│   └── skills/          # portable skill source by domain
├── targets/             # Codex and Claude adapter surfaces
├── manifests/           # machine-checkable runtime inventory
├── docs/
│   ├── source/          # architecture, policies, specs, and references
│   │   └── devlog/      # retained monthly implementation narrative
│   └── discussions/     # captured discussion / implementation-readiness specs
├── build/               # generated render output
├── docker/              # container image build context (published to GHCR)
├── tests/
│   ├── golden/          # render-golden snapshots
│   ├── drift/           # drift-audit fixtures
│   ├── fixtures/        # shared test fixtures, including the vendorable tracker row grammar corpus
│   ├── runtime-smoke/   # runtime skill acceptance harness
│   ├── projects/        # project-local overlay smoke fixtures
│   ├── surfaces/        # surface-registry acceptance fixtures
│   ├── sandbox/         # install-rehearsal expected surfaces
│   ├── smoke/           # PR delivery lifecycle smoke
│   └── hooks/           # shared hook contract smoke
└── scripts/             # setup, sync, CI, dev, and validation glue
```

## Skills

The manifest-declared skill domains are rendered for Codex and Claude, not for agy.

`code-review` · `computer-use` · `conversation` · `dispatch` · `issue` ·
`media` · `meta` · `pr` · `reporting`

Representative skills include `pr:deliver-pr`,
`dispatch:deliver-dispatch-plan`, `issue:issue-triage`,
`meta:setup-project`, `reporting:project-retro`, and
`computer-use:macos-desktop`.

The authoritative skill list and CLI floors live in `manifests/skills.yaml`.
The skill catalog is summarized in [`core/skills/README.md`](core/skills/README.md).

## Policy wiring

For agy author sessions, follow the [opt-in home policy instructions](docs/source/development-reference.md#opt-in-agy-author-policy).
The launcher verifies the installed policy and includes it in the initial
prompt. The default sync manages only the two linked homes below.

Use a trusted agy state directory with a **single local writer**. Run install,
refresh, check and removal one at a time. Wait for each to finish before
editing either file. Concurrent edits can be lost during rollback. The receipt
detects drift against the recorded digest. Someone who rewrites both the policy
and the receipt can change the rules while retaining the required markers.
A successful check therefore cannot establish who approved the policy.

```text
AGENT_HOME.md   <- single source of global agent policy
       ^                 ^
       | symlink         | symlink
$HOME/.codex/AGENTS.md   $HOME/.claude/CLAUDE.md

AGENTS.md       <- project-scope policy for this repo, read natively by
                   Codex and by Claude Code through the
                   sync-managed agents-md user setting
```

`AGENT_HOME.md` intentionally has a different name from `AGENTS.md` and
`CLAUDE.md`, so Codex and Claude do not read the same policy twice when this
source repo is the active project.

## Next reading

- [`DEVELOPMENT.md`](DEVELOPMENT.md): contributor principles and routine workflow.
- [`docs/source/development-reference.md`](docs/source/development-reference.md):
  setup, render, hook, targeted validation, and dependency/release detail.
- [`SUPPORT_MATRIX.md`](SUPPORT_MATRIX.md): per-surface ship state and acceptance lanes.
- [`docs/source/devlog/README.md`](docs/source/devlog/README.md): notable implementation history.
- [`docs/source/macos-agent-bootstrap-prompt.md`](docs/source/macos-agent-bootstrap-prompt.md):
  copyable macOS agent prompt for clean zsh-kit / agent-runtime-kit setup.
- [`core/skills/README.md`](core/skills/README.md): skill catalog by category and series.
- [`AGENT_HOME.md`](AGENT_HOME.md): shared home policy template.
- [`AGENTS.md`](AGENTS.md): project-scope policy and current boundaries.
