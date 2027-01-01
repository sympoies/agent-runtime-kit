# Development log

A time-ordered narrative of notable work on agent-runtime-kit: what changed,
why it mattered, the evidence, and links worth keeping for future debugging. It
complements, rather than duplicates, the repository's other records:

- Commit messages say what changed. The devlog preserves the non-obvious
  context, validation results, and external references that a diff cannot.
- `README.md`, `DEVELOPMENT.md`, and current policy describe today's contract.
  The devlog is an append-only historical narrative; update the canonical
  owner first when behavior or guidance changes.
- Pull requests and issues retain detailed delivery evidence. The devlog
  summarizes milestones that remain useful after those records close.

## When to add an entry

Add one after non-trivial development work produces a durable outcome worth
future lookup: a shipped runtime change, validated milestone, compatibility or
security decision, incident-relevant finding, or external reference. Skip
trivial, transient, and same-turn fixes with no future debugging or decision
value.

## Conventions

- With the kit fragment switch off, one file per month:
  `docs/source/devlog/YYYY-MM.md`, newest entry first.
- With the switch on, write entries through `devlog new` into `pending/`.
  Never edit month files in a PR; the scheduled CI job folds them. See
  [the canonical capability](../../../core/policies/devlog-capability.md).
- Write in English, like the rest of the repository.
- Keep current docs current. The devlog records history; it does not own the
  current runtime contract, policy, setup, or runbook.
- This is a public repository. Never record secrets, private skill contents,
  personal identifiers, internal hostnames, private topology, machine-local
  paths, or credentials. Use public references and neutral descriptions.
- Search past entries with `devlog search <term> [--month YYYY-MM]`.
- When an entry is committed separately, use
  `docs(devlog): <YYYY-MM> - <subject>`.

### Entry template

```md
## YYYY-MM-DD - <short title>

### Result

- What shipped or changed.

### Why / context

- The non-obvious reasoning or compatibility context.

### Evidence

- Commands run and concrete observations.

### Links

- Commits, issues, pull requests, external references, and relevant docs.

### Follow-ups

- Optional.
```

`Result`, `Why / context`, and `Evidence` are required. `Links` and `Follow-ups`
are optional: omit the whole section rather than leaving a placeholder in it.

## Months

- [2027-01](2027-01.md)
- [2026-12](2026-12.md)
- [2026-11](2026-11.md)
- [2026-10](2026-10.md)
- [2026-09](2026-09.md)
- [2026-08](2026-08.md)
- [2026-07](2026-07.md)
- [2026-06](2026-06.md)
- [2026-05](2026-05.md)

## Pending

<!-- devlog-pending-index -->

- [2026-12-26-classify-tmux-cleanup](pending/2026-12-26-classify-tmux-cleanup.md)
- [2026-12-26-docs-check-revisions](pending/2026-12-26-docs-check-revisions.md)
- [2026-12-26-guard-container-environment-output](pending/2026-12-26-guard-container-environment-output.md)
- [2026-12-26-hook-policy-cutover](pending/2026-12-26-hook-policy-cutover.md)
- [2026-12-26-write-readers-substitutions](pending/2026-12-26-write-readers-substitutions.md)
- [2026-12-25-claude-floor-interrupt-event](pending/2026-12-25-claude-floor-interrupt-event.md)
- [2026-12-25-claude-interrupt-activity](pending/2026-12-25-claude-interrupt-activity.md)
- [2026-12-25-compat-rows-final-extension](pending/2026-12-25-compat-rows-final-extension.md)
- [2026-12-25-deny-zsh-expansion-flags](pending/2026-12-25-deny-zsh-expansion-flags.md)
- [2026-12-25-drop-per-shell-push-model](pending/2026-12-25-drop-per-shell-push-model.md)
- [2026-12-25-finish-line-linked-worktree-edits](pending/2026-12-25-finish-line-linked-worktree-edits.md)
- [2026-12-25-heredoc-in-quoted-script](pending/2026-12-25-heredoc-in-quoted-script.md)
- [2026-12-25-heredoc-leading-redirection](pending/2026-12-25-heredoc-leading-redirection.md)
- [2026-12-25-nils-cli-4292-session-tmpdir-contract](pending/2026-12-25-nils-cli-4292-session-tmpdir-contract.md)
- [2026-12-25-split-hook-suite-ci-shards](pending/2026-12-25-split-hook-suite-ci-shards.md)
- [2026-12-25-stop-gate-completed-unkeyed-attempts](pending/2026-12-25-stop-gate-completed-unkeyed-attempts.md)
- [2026-12-25-stop-gate-unkeyed-attempts](pending/2026-12-25-stop-gate-unkeyed-attempts.md)
- [2026-12-25-unreadable-push-syntax](pending/2026-12-25-unreadable-push-syntax.md)
- [2026-12-24-expanded-push-destination](pending/2026-12-24-expanded-push-destination.md)
- [2026-12-24-push-verdict-gaps](pending/2026-12-24-push-verdict-gaps.md)
- [2026-12-24-refuse-privileged-containers](pending/2026-12-24-refuse-privileged-containers.md)
- [2026-12-24-stop-gate-own-session-state](pending/2026-12-24-stop-gate-own-session-state.md)
- [2026-12-23-guard-environment-dumps](pending/2026-12-23-guard-environment-dumps.md)
- [2026-12-15-retire-shared-recall-4733](pending/2026-12-15-retire-shared-recall-4733.md)
- [2026-12-02-route-claude-tool-completion-activity-18ed64d3da7a4d70-156491](pending/2026-12-02-route-claude-tool-completion-activity-18ed64d3da7a4d70-156491.md)
- [2026-11-06-human-docs-checks](pending/2026-11-06-human-docs-checks.md)
