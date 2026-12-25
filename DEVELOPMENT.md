# Development

Contributor guide for maintaining `agent-runtime-kit`. Repository purpose,
runtime architecture, and the directory map live in [`README.md`](README.md).
Setup recipes, render commands, hook details, targeted test matrices, coupled
`nils-cli` work, and release procedures live in
[`docs/source/development-reference.md`](docs/source/development-reference.md).

## Before editing

- Read [`AGENTS.md`](AGENTS.md), the canonical repository policy. Codex reads
  it natively; Claude Code reads it through the agents-md user setting that
  `scripts/sync-runtime-surfaces.sh` manages.
- Route recurring friction to its earliest owning test, diagnostic, policy, skill, runbook, or external repository. Fix in-scope owners; route authorized durable follow-up to an ordinary issue and public-safe devlog.
- Identify the source owner and every rendered, manifest, fixture, golden, and
  product-adapter surface affected by the change.
- Read the edit contract (`core/policies/files-hooks-validation.md`) and the
  declared finish-line in `VALIDATION.toml` `[[validation]]`.

- Read the optional documentation placement policy before adding, moving,
  promoting, indexing, or deleting durable docs.

## Maintenance principles

- This repository owns shared runtime content; `sympoies/nils-cli` owns stable
  CLI behavior, parsers, exit codes, and machine-readable contracts.
- Edit canonical source under `core/`, `targets/`, and `manifests/`; treat
  `build/` and `tests/golden/` as derived output that must agree with it.
- Keep Codex and Claude as adapters of one shared source. Update every
  declared product surface when a portable contract changes.
- Keep install, link, render, overlay, and drift-audit operations dry-run first.
  Never read or commit auth, sessions, logs, caches, runtime state, or secrets.
- Keep top-level shell glue compatible with macOS Bash 3.2 and Linux Bash.
  Move shared or semver-sensitive behavior into `nils-cli`.
- Use the managed skill lifecycle workflows for skill creation or removal; do
  not hand-maintain only part of the source, manifest, render, sandbox, and
  smoke-test contract.
- Do not advance a released `nils-cli` requirement from an unreleased debug
  binary. Compatibility and validated pins move only through their owning
  release workflow.

## Repository current-contract rule

This rule applies only to development of this repository. Maintain only the
current kit contract: migrate every supported caller in the same change and
remove the replaced format, flag, path, name or schema. Do not introduce old-form
aliases, fallback readers, dual writes or compatibility shims. A required fleet
migration belongs in the delivery handoff, with its deployment owner.

External provider, OS and tool support remains separate: name the supported
external version when retaining its behavior. Current defaults, refusal tests
and immutable retirement/provenance ledgers are not retained old-form support.
Local home layouts, restore snapshots and historical labels alone do not justify
a rollback exception. Only actual cross-host wire/state spanning two named
adjacent releases may use a rollback window, with the coordinator's concrete
next-release removal fence and a calendar deadline. Never invent that pair.

`bash scripts/ci/own-compat-audit.sh` checks tracked active source, tests and
current documentation; immutable history and derived output are excluded.
The exact path/substrings and occurrence counts in
`scripts/ci/own-compat-allowlist.toml` inventory existing debt, not permission to
add compatibility. Every row has a kind, reason, owning public issue and hard
expiry; deletion slices remove their rows. Unlisted, malformed, stale, changed
counts and expired rows fail; rows within 14 days of expiry print a warning.
When fetched `origin/main` is available, the audit also rejects new baselined
occurrences and weakened scheduled removal deadlines or ownership. A scheduled
row may move its expiry later once, by at most 31 days, by adding an `extension`
field that records the coordinator decision. A row that `main` already records as
extended may move one last time, also by at most 31 days, by adding a
`final_extension` field that names the maintainer decision. Once `main` has either
field it cannot be changed or removed, and there is no third extension.

External rows name supported versions. Narrow negative declarations are ignored;
other current defaults, rejection fixtures and immutable provenance references
require explicit classification.

Before release, run `bash scripts/ci/own-compat-audit.sh --release YYYY.MM.DD`
with the actual kit release. Rollback windows require the supplied adjacent
`release_sequence` and fail at or after `remove_before_release`; tag-context CI
also applies that fence. The release script checks before publication, and the
image workflow checks the actual release tag before building. The preference in
this section must never be rendered into home prompts, shared policies, skills,
agents or target consumer rules.

## Change workflow

1. State observable acceptance criteria and how each will be verified before
   implementation. Define the contract delta and list affected source and
   generated surfaces.
2. Follow the test-first tiers in `core/policies/files-hooks-validation.md`:
   A (bug/regression fixes, boundary contracts, security) requires the expected
   assertion to fail first and a verified record or waiver. B (features) needs
   stable-interface tests before merge. No red record is required. C (docs,
   config, generated output, small UI tweaks, spikes) needs repo checks only.
3. Make the smallest source change, then refresh only the affected generated
   output, manifests, fixtures, and current documentation.
4. Run focused checks while iterating. Review generated diffs rather than
   accepting them mechanically.
5. Run the repository-owned finish-line exactly once against the final tree:

   ```bash
   bash scripts/ci/all.sh
   ```

6. Deliver from a managed non-default worktree through `semantic-commit` and
   `forge-cli`. Release or live-runtime mutation requires its separate owner
   and explicit authority.

## Change routing

| Change | Canonical guidance |
| --- | --- |
| Host setup, runtime sync, private overlays, hooks | [`Development reference`](docs/source/development-reference.md#setup) |
| Managed runtime skill creation or removal | [`Skill lifecycle changes`](docs/source/development-reference.md#skill-lifecycle-changes) |
| Project-local skill creation or removal | `meta:setup-project` create/remove references |
| Coupled or pinned `nils-cli` work | [`nils-cli version workflows`](docs/source/nils-cli-version-workflows.md) |
| Render and golden refresh | [`Build and render`](docs/source/development-reference.md#build-and-render) |
| Targeted validation and smoke modes | [`Validation reference`](docs/source/development-reference.md#validation) |
| Container publication | [`RELEASING.md`](RELEASING.md) |
| Documentation placement and retention | [`Docs placement policy`](docs/source/docs-placement-retention-policy-v1.md) |
| Durable outcome history | [`Development log`](docs/source/devlog/README.md) |

## Documentation ownership

- Keep `README.md` focused on repository purpose, runtime model, supported
  surfaces, and stable entrypoints.
- Keep this file focused on contributor principles, the routine workflow, and
  validation/release boundaries.
- Keep cross-cutting architecture, policies, and detailed maintenance
  references under `docs/source/`; keep domain-specific material with its
  owning skill, hook, target, script, or fixture.

All committed repository content is written in English.
