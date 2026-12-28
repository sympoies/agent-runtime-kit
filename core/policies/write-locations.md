# Agent Write-Location Contract

## Purpose

Every file an agent or agent tool produces belongs to one declared class with
one owner, one env selector, and one retention bound. Owners implement against
this table; cleaners only enforce the retention a class declares and never
reverse-engineer a tool's paths. Tracking:
[#302](https://github.com/sympoies/agent-runtime-kit/issues/302).

## Root

All agent-produced writes go under one root, `AGENT_HOME` (default
`${XDG_STATE_HOME:-$HOME/.local/state}/agent-runtime-kit`). Moving the root,
for example to another disk on a shared agent host, must be a single env change;
no class may hard-code the default. The session tmp directory is named by
eight characters derived from the session ID, and `TMPDIR` is its resolved path
with no symlink component. An `AGENT_HOME` of at most 48 bytes, measured after
resolving symlinks, keeps browser sockets under `TMPDIR` within the macOS and
Linux path limits. The owner file inside the directory, not its name, identifies
the session.

## Classes

| Class | Path | Selected by | Owner (writes / reclaims) | Content | Retention |
| --- | --- | --- | --- | --- | --- |
| evidence | `${AGENT_HOME}/out/projects/<owner__repo>/<ts>-<topic>/` | `AGENT_HOME` via `agent-out project` | `agent-out` allocates; `agent-out cleanup` reclaims | Small kept artifacts: logs, screenshots, reports, receipts | Short local retention (fleet default 3 days); promote long-term evidence to an archive outside the git tree. No build trees. |
| scratch | `${AGENT_HOME}/out/scratch/<owner__repo>/<ts>-<topic>/` | `AGENT_HOME` via `agent-out project --kind scratch` (planned) | `agent-out` | Rebuildable run intermediates: fixtures, unpacked archives, one-off clones | Short (default 3 days) |
| build | `${AGENT_HOME}/build/<repo-key>/<slug>/` or `${AGENT_HOME}/build/run/<run-id>/` | `CARGO_TARGET_DIR` and equivalents, exported by the worktree or run owner | `git-cli` for worktree builds; `agent-out` for run builds | Compiler and bundler output | Deleted with its worktree or run; never inside `out/` |
| tmp | `${AGENT_HOME}/tmp/<short-id>/` | `TMPDIR`, injected by the session launcher | `agent-session` creates at start, reclaims at stop | Harness scratchpads, `mktemp` output | Directory removed at session stop plus a grace period (default 24 h); orphans swept when the session record is gone |
| worktrees | `${AGENT_HOME}/worktrees/<repo>-<hash>/<slug>` | `AGENT_HOME` | `git-cli worktree`; `worktree-triage` | Managed checkouts | Delivered or idle policy (unchanged) |
| tool state | `${XDG_STATE_HOME}/<tool>/` or a tool env such as `AGENT_SESSION_STATE_DIR` | Tool-specific env, XDG fallback | The tool | Durable tool state with its own bound | Owner-declared bound (size or age) |

For a managed worktree, evaluate `git-cli worktree go <slug> --build --shell`
to select the checkout and export `CARGO_TARGET_DIR`, or use the `build_dir`
from the worktree add record. No per-worktree Cargo configuration is written.
Evidence cleanup requires an explicit retention setting, such as
`agent-out cleanup plan --include-projects --project-retention-days 3`.
For long-term retention, promote evidence to an archive outside the git tree:
a private release asset of the owning repository, linked by its SHA-256.

The `scratch` selector and per-session `TMPDIR` are owner implementations that
follow this contract. Until the scratch kind ships, allocate temporary and debug
artifacts with `agent-out project --topic <topic> --mkdir`; never hand-build an
`out/scratch` directory.

## Rules

1. A tool that writes outside these classes must declare a class and an env
   override. Do not add a hard-coded `~/.local/state/<dir>`,
   `${AGENT_HOME}/<dir>`, or `/tmp/<fixed-name>` path; derive the path from the
   class selector (`AGENT_HOME`, `TMPDIR`, or the tool's own env).
2. Build output never goes into `out/`. Point `CARGO_TARGET_DIR` and its
   equivalents at the `build` class; a worktree-local `target/` is acceptable
   only because it is deleted with the worktree.
3. `TMUX_TMPDIR` (sockets) stays separate from `TMPDIR` so socket paths stay
   short.
4. Harness homes (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`) are out of scope for this
   contract version because of login and broker risk.
5. Each class has one reclaiming owner. Other cleaners may only enforce that
   class's declared retention; they never invent new path rules.
6. On macOS, the per-session `TMPDIR` applies only to agent sessions, never to
   launchd services.

## Lint

`scripts/ci/write-location-audit.py` (gate position 15) flags new literals of
`~/.local/state/<name>`, `$HOME/.local/state/<name>`, `${AGENT_HOME}/<name>`, and
fixed `/tmp/<name>` roots in tracked tool sources and runbooks. A literal passes
when it names a declared class root above or an entry in
`scripts/ci/write-location-allow.toml`; every allowlist entry carries a reason,
and a stale entry fails the gate. Each finding names the class to use instead.

## Changes

Record each change to a class, path, selector, owner, or default retention here
with its tracking reference.

- Initial contract adopted from #302 as designed.
- Aligned build paths, evidence retention, and build environment with the
  shipped implementation (#305).
- Made the session `TMPDIR` a real short path and dropped the per-session
  symlink under `/tmp` (sympoies/nils-cli#4292).
