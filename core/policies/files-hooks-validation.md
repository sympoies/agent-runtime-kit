# Engineering Work Contract

## Purpose

This is the compact required `project-dev` edit contract. It defines the
engineering outcome an agent must prove while leaving routine planning, tool
selection, and iteration strategy to the agent. Exact hook internals, evidence
schemas, delivery state machines, and recovery commands belong to their owning
runbooks and CLIs.

## Before Editing

- Start every task with observable acceptance criteria and a verification
  method for each (command, test, or check). Record them before implementation.
- Read the closest repository instructions and only the runbooks relevant to
  the work. Inspect the target plus material callers, loading paths,
  tests, generated surfaces, and local conventions.
- Preserve unrelated and pre-existing work. If a checkout is dirty, ownership
  is unclear, or another session overlaps the same files, remain read-only until
  isolation or explicit ownership is established.
- State a concise contract delta for behavior changes: what stays true, what
  changes or is removed, what is added, and which invariants must remain.
  Refactors with no intended behavior delta say so.

## Proof Strategy

- Treat materially affected tests as part of the change: add or update the
  lowest stable behavioral owner, and merge, refactor, or remove affected cases
  that no longer protect a distinct still-valid risk. Prefer observable
  assertions over implementation shape.
- Test-first is tiered (reversible; #289):
  - **A, red first** applies to bug or regression fixes, boundary contracts,
    and security changes. Before production edits, reproduce the behavior gap
    through the expected assertion failing. Setup, compilation, missing
    symbols, environment errors, fixture errors, timeouts, retry-only
    failures, and unrelated failures do not qualify. Keep a verified
    `test-first-evidence` record or a waiver with the reason red is impractical
    and substitute validation.
  - **B, acceptance criteria first** applies to new features. Write observable
    criteria and verification methods before implementation and have
    stable-interface tests before merge. No red record is required.
  - **C, repository checks only** applies to docs, config, generated output,
    small UI tweaks, and spikes. No record is required.
- Review/CI outweigh ordering. Review checks for deleted tests or weakened assertions
  (no detector). Records: `evidence-control-plane.md`.
- Flaky tests are defects. Quarantine needs an owner, expiry/removal condition,
  and substitute validation.

### Worked examples

- **A, product bug fix** — Reproduce a dropped empty value with the expected response assertion failing, retain the red record, then show the assertion passes after the fix.
- **B, new feature** — Define the observable export contents and how to check them first, then show passing export-interface tests before merge. No red record is required.
- **Test-only addition** — Add a case for an empty value that already works and show it passes against existing behavior. No product-behavior evidence is required (sympoies/nils-cli#4118).
- **A, test race fix** — Reproduce the race so its ordering assertion fails, retain that red record, then show the assertion passes after the fix.

## Files And Sensitive Output

- Isolate fixture Git: [details](../hooks/README.md).
- Follow project conventions for durable files and generated output. Do not
  create a discussion, plan, decision record, or broad index entry unless asked
  or clearly reusable.
- Put evidence (`write-locations.md`) in a project-owned path or an
  `agent-out project --topic <topic> --mkdir` directory outside the repository.
  Never commit runtime evidence, receipts, credentials, logs, or caches. Never
  create an `agent-out` directory for scratch: the command owns the path.
  Nested `agent-out` files must be regular: Git-tracked or literal,
  nonignored and beside a tracked regular file in an existing parent. Scratch
  directories, root artifacts, symlink aliases and cache are blocked.
- A checkout's `.cache/` is not scratch space. Only `.cache/agent-validation/`
  is repo-local by design, holding the validation marker each repository
  declares in `VALIDATION.toml`; route everything else to the allocated
  artifact directory.
- Write provider-visible Markdown to an artifact file and pass it through the
  provider command's file-backed option, such as `forge-cli ... --body-file`.
  Never interpolate Markdown into an inline shell argument: backticks trigger
  command substitution and metacharacters such as redirection are processed
  before the provider CLI can validate the payload.
- Inspect provider, container, stack, and environment objects with narrow field
  projections. Treat auth, token, password, key, secret, config, and environment
  fields as sensitive; prefer presence, count, length, or shape checks over
  values. If a secret reaches the transcript, stop using it and route rotation
  through its owner.

## Hooks And Cross-Repository Work

- Hooks enforce mechanical boundaries but do not grant authority or replace
  judgment. Do not bypass a hook because its check seems redundant. A block
  names the owning policy or recovery route; fix the precondition or report the
  blocker.
- Use the tool call's top-level working directory for ordinary mutation and
  cross-repository staging. Stage each repository separately. A repo-scoped
  `semantic-commit --repo` commit is the sole target-aware commit exception and
  must be its command's sole mutation. Do not hide other cross-repository
  mutation behind shell `cd`, raw `git -C`, dynamic paths, or a nested wrapper
  when the host cannot attest the target.
- Advisory preparation or coordination warnings do not deny work. Explicit
  enforcement, checkout ownership, secrets, destructive actions, provider
  mutations, and unknown-effect failures remain fail-closed according to their
  owner.
- When an authorized local operation cannot run in the current environment,
  load `core/policies/execution-capsules.md` from the runtime kit and use
  its private, supervised handoff. Host access is operator-authorized access
  expansion only; it never waives repository rules, hooks, signing, or
  concurrency guards.
- Hook source, timeout/effect classification, setup, sync, and recovery details
  live in `core/hooks/README.md`. Git and provider boundaries live in
  `core/policies/git-delivery.md`.

## Parent Workflow Routing

`agent-out` allocation is a parent workflow responsibility, not a
user-selected outcome. Keep the CLI callable for diagnostics, explicit cleanup,
and workflows that require retained artifacts.

## Validation And Completion

- During iteration, run the smallest focused checks that answer the current
  question. Expand by risk to affected suites, contract consumers, render/
  generated checks, integration, or manual acceptance.
- Before declaring completion, run every command in the repository's declared
  validation (`VALIDATION.toml`) exactly once against the final change. A canonical gate
  may already include focused suites; do not redeclare or rerun them unless the
  final change invalidated their result.
- Report the commands run, outcomes, and material residual gaps. An explicit
  waiver states why a declared command could not run, what substitute evidence
  exists, and whether the result remains incomplete.
- If code changed after a successful gate, the result is stale. Rerun the
  smallest affected checks and the canonical completion gate required by the
  repository.

### Recovery When The Shell Itself Is Blocked

A capability that fails closed can leave a session unable to run the very
validation the finish-line gate is waiting on, and unable to set the waiver
environment variable because that also needs the blocked shell
(`sympoies/nils-cli#1409`). `scripts/validation-recovery.py` is the out-of-band
lane for that state. It is invoked by an operator or controller, never through a
provider hook, and exposes no general shell escape:

- `status --repo <path>` — the declared contract, what is outstanding for the
  current edit generation, and any recorded waiver.
- `run --repo <path> [--command <declared>]` — executes only a command shape the
  repository declared in `VALIDATION.toml`; anything else is refused. A pass
  records the command outcome, so the gate is satisfied for real.
- `--session <id>` on any verb targets the marker namespace that session's
  hooks actually read. The gate namespaces validation state by the session
  identity, so a managed session needs this (or an ambient `AGENT_SESSION_ID`);
  without it the controller addresses the shared namespace an unidentified
  delivery reads. `status` reports which namespace it addressed.
- `waive --repo <path> --reason <text>` — records an
  `agent-runtime-validation.waiver.v1` record. The reason is required, and the
  record binds to the repository, contract, session, and the current edit
  generation, not to the product, so a waiver recorded from the session's own
  shell reaches its gate. It expires the moment another edit by that session
  lands, and other writers' commits never expire it. Prefer it over
  `AGENT_RUNTIME_VALIDATION_WAIVER`, which stays true for every later Stop in the
  process and has leaked across turns.
- `revoke --repo <path>` — withdraws a waiver.

A structured waiver still takes the one-shot discovered-defect routing review
before the gate releases, exactly as the environment route does.
