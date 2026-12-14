# Review Outcome Posting Contract

Use this contract when a review workflow needs provider-visible PR/MR review
activity for either a single-lens quick-finding/specialist report or a combined
delivery-owner outcome. `review-specialists` is the only report renderer, and
`forge-cli pr review` is the only provider primitive below an optional
environment-owned publisher. On GitHub finding reports pass `--submit-review`
so each post is a native
`COMMENT` pull request review event (the `#pullrequestreview-` object) authored
by the active provider identity. A combined delivery-owner outcome becomes a
native `APPROVE` / `REQUEST_CHANGES` review only when an environment-owned
router guarantees an identity independent from the PR author; otherwise it is
an outcome note with the same semantic decision and lenses. On GitHub,
actionable findings that need owner
changes should be passed as `--thread-file` so they become native, resolvable
review threads under the same review event; clean or informational reviews omit
`--thread-file` and keep the summary-only review body. GitLab has no equivalent
single review event or resolvable-thread creation surface, so it omits
`--submit-review` and `--thread-file` and posts an outcome note (provider parity
is preserved by the guards in the snippets below).

The canonical provider artifact is the `provider-review` profile: the marker,
metadata, and exact five-column findings table are one contract. `pr-comment`
is a compatibility alias for that profile, not a second renderer. Never hand
write a bullet-list alternative or transform the rendered table before
publication.

Reviewer subagents remain read-only. The owning parent, dispatch, or delivery
workflow writes every provider-visible comment. Quick-finding and specialist
review comments are pre-disposition `comments-only` reports. The portable route
may post one after its lens returns; the governed GitHub route retains every
selected lens and posts one combined report through the configured reviewer
identity after the wave. A clean
quick pass skips that redundant progress post and appears once in the final
outcome with `--lens quick`. Combined
delivery-owner outcomes are post-disposition comments posted after the owner has
synthesized findings, decided repairs or tradeoffs, and chosen the final review
decision.

## Designated publication owner

A designated reviewer session takes explicit ownership of the ledger and
publication for the assigned PR head under
`core/policies/session-coordination.md`. It runs the same publication contract
below, including publisher identity, head binding, and findings-before-repair
ordering. The worker does not publish a competing report, append an
observation, or substitute a mailbox verdict for provider evidence. Handover
and final replies carry the published review URL, author, exact head, and
ledger tip for independent read-back. Without an assignment, the existing
parent publication path remains unchanged.

## Canonical Report Artifacts

Render the complete body and actionable thread file from the same admitted,
merged findings. Keep raw reviewer output as evidence; it is not a provider
comment body.

```bash
review-specialists bundle \
  --mode delivery \
  --input "$REVIEW_FINDINGS_JSONL" \
  --out-dir "$REVIEW_BUNDLE_DIR" \
  --profile provider-review \
  --repo "$OWNER_REPO" \
  --ref "$EXPECTED_REVIEW_HEAD" \
  --reviewable "$REVIEWABLE" \
  --lens "$REVIEW_LENS" \
  --lens-verdict "$REVIEW_LENS_VERDICT" \
  --scope "$REVIEW_SCOPE" \
  --evidence-reviewed "$REVIEW_EVIDENCE" \
  --format json

REVIEW_COMMENT_FILE="$REVIEW_BUNDLE_DIR/provider-review.md"
REVIEW_THREAD_FILE="$REVIEW_BUNDLE_DIR/review-threads.json"
```

Bind `--reviewable`, `--lens`, `--lens-verdict`, `--scope`, and
`--evidence-reviewed` for this profile. Four of them — every one except
`--lens-verdict` — are enforced from nils-cli v1.28.0: the renderer refuses to
emit a publication-bound body without them, exiting 64 with
`provider-review-metadata-required` and writing nothing, and it refuses a
placeholder typed in as a value just as firmly, because typing `not provided`
conveys no more than omitting the flag. `pr review validate
--specialist-report` rejects those same sentinels at the publication boundary
for a body built any other way.

`--lens-verdict` stays optional at the CLI because its fallback is derived from
the merged findings (`pass` when empty, `findings` otherwise) rather than
invented. Bind it anyway: the derived value cannot express `blocked` or
`follow-up-pass`, so leaving it to the fallback silently narrows the verdict
vocabulary this contract defines.

Before v1.28.0 both surfaces were permissive: the renderer substituted
`not provided` / `unspecified` and synthesized `Evidence reviewed:` from the
input file list, and the validator accepted the result — so a missing flag was
discovered only after the placeholder had been published under the reviewer's
name. That is the defect the guards exist to close. Bind all five before
rendering regardless of host version.

Every value the profile renders is published verbatim, so `--reviewable`,
`--scope`, `--evidence-reviewed`, and each finding's `path` must be portable
identifiers — a repository-relative path, the validation command, or a run id —
and never an absolute local path or a `$HOME`-prefixed artifact path. Cite the
artifact's identity, not its location on the machine that produced it. Reviewer
subagents run in managed worktrees under the user's home, so a finding path
copied from a reviewer's own working directory carries the local topology into
a public body; the reviewer contract requires repository-relative paths for
exactly this reason.

Before any GitHub publication, validate the immutable body snapshot and diff
anchors. The environment owns and maintains the governed
`forge-review-publish` adapter outside this repository. The adapter performs
this validation as its first step. It runs the command below for the target PR
using the exact `--comment-file` it will publish and the same `--thread-file`
when present.
If validation fails, the adapter returns the validation error and aborts before
any provider mutation, including review submission, metadata, and issue
mirroring. For direct publication, the calling workflow runs this validation.

Add `--thread-file` only when the generated array has actionable entries; a
clean `[]` means omit the flag.

```bash
forge-cli --provider github --repo "$OWNER_REPO" --format json \
  pr review validate "$PR_NUMBER" \
  --check-diff \
  --specialist-report \
  --comment-file "$REVIEW_COMMENT_FILE" \
  "${THREAD_FILE_ARGS[@]+"${THREAD_FILE_ARGS[@]}"}"
```

## Actionable Finding Threads

Use `--thread-file` only for concrete, actionable findings that require a code,
doc, test, or config change and can be resolved after the owner handles them.
Do not create threads for pass/no-finding reports, summary-only approvals,
informational notes, accepted residual risks, or already-repaired follow-up
summaries. Those stay in the review body.

The thread file is a JSON array. Each item must include `path` and `body`; add
`line` for line-level comments, or omit it for a file-level thread. Optional
fields are `side`, `startLine`, `startSide`, and `subjectType`. Keep bodies
compact and specific enough that the owner can fix and then resolve the thread:

```json
[
  {
    "path": "src/lib.rs",
    "line": 42,
    "body": "This branch can leave the pending review behind if submit fails. Add cleanup coverage for the final submit step."
  }
]
```

`forge-cli` validates this file before provider mutation, caps it at 256 KiB
and 50 threads, caps each path at 1024 bytes and each body at 16 KiB, applies
the local-path / escaped-control privacy guards, and rejects invalid input with
`invalid_review_thread_spec`. If a thread or submit mutation fails after the
pending GitHub review is created, `forge-cli` attempts to delete that pending
review before returning the backend error.

## Cross-Run Thread Idempotency

Re-posting the same finding threads against an unchanged head is safe. On
GitHub, `pr review --submit-review` is idempotent across runs: before creating
threads it reads the PR's existing review threads and, on the current head,
skips creating any thread whose `(path, body)` already matches a **live**
(non-resolved, non-outdated) thread. When every thread in the request is such a
duplicate, the whole review event is skipped; the number of suppressed threads
is reported as `data.threads_skipped_idempotent`. It never deletes, edits, or
sweeps prior reviews or threads — a re-run on an unchanged head is a no-op.

A match against a thread that is already resolved or outdated does **not**
suppress the post: the finding re-posts fresh, because a resolved or outdated
match carries no live conversation to duplicate.

This is a cross-run property; it does not weaken the within-run ordering below.
On the first run, the portable route posts a finding when its lens returns; the
governed GitHub route waits for its selected wave and posts one combined reviewer
report. Idempotency only stops a *later* re-run — a retry after a transient
failure, or a follow-up pass on the same head — from duplicating threads that
already exist. It relieves the workflow of hand-guarding against duplicate posts
on retry.

## Posting order is non-negotiable

A review finding is both work-progress and evidence: it is the cause a fix
commit responds to. Before repairing or committing, preserve it through the
provider route selected below. In the portable fallback, post it the moment the
lens that produced it returns. In a governed GitHub environment, do not post a
per-lens full report outside the configured publisher. Retain each lens result in
the review-ledger input, then publish one combined pre-repair review-generation
report through the configured reviewer identity after the selected lens wave
completes and before repair. A separate provenance step, if the adapter has one,
remains metadata-only.

Never invert this. Do not repair and commit first and post the comment after. A
comment posted after its fix reads as caused by nothing, inverts the PR/MR
timeline, and is lost entirely if the run stops between the fix and the post.
Posting is not a closing summary of work already done; it is the record that the
finding existed before anyone acted on it.

Only the final combined delivery-owner outcome — the disposition (`approve` or
`request-changes`) — is posted after repairs, because a disposition can only be
decided once the findings it resolves exist. Finding evidence posts first under
the selected governed or portable ordering; the disposition posts last.

For a clean quick pass, the parent posts only the final delivery-owner outcome
with `--lens quick`; there is no finding to preserve before repair. For quick
findings and full-profile review, the required posting order is:

1. After each reviewer lens returns, the parent adds it to the delivery ledger
   input. The portable fallback also posts a compact single-lens review comment
   with that semantic `--lens`. The governed GitHub route waits for the selected
   wave, then publishes one combined report through the configured reviewer
   identity for that reviewed head;
   it never publishes the report body through the PR author's identity.
2. If the lens blocks delivery, the parent repairs in the delivery branch,
   commits, reruns validation, and reruns the affected lens.
3. The parent publishes the follow-up through the same route: a compact
   same-lens comment for portable delivery, or one combined report through the
   configured reviewer identity after the governed closure wave.
4. After all selected lenses pass or are explicitly dispositioned, the parent
   posts one combined delivery-owner outcome with the selected lenses and final
   `--decision`.

The subagent never calls the provider. This keeps provider credentials in the
parent workflow while still making review progress visible in PR/MR and optional
issue activity. Finding comments report findings and evidence only; the
combined delivery-owner outcome records final dispositions.

## Inputs

- `PROVIDER`: `github` or `gitlab`. The snippets below expect this variable to
  be non-empty. To rely on remote auto-detection, remove the whole
  `--provider "$PROVIDER"` pair instead of passing an empty value.
- `OWNER_REPO`: provider repository slug such as `owner/name`.
- `PR_NUMBER`: numeric PR/MR id.
- `REVIEW_DECISION`: `comments-only`, `approve`, or `request-changes`.
  Specialist review comments use `comments-only`; combined owner outcomes map
  the final delivery decision to `approve` or `request-changes`.
- `REVIEW_COMMENT_FILE`: immutable canonical `provider-review.md` produced by
  the bundle for GitHub specialist/native publication. The delivery outcome
  fallback for GitLab or an environment without a governed publisher follows
  `DELIVERY_REVIEW_OUTCOME_COMMENT.md`.
- Optional `REVIEW_THREAD_FILE`: GitHub-only JSON array of actionable findings
  to create as resolvable review threads. Omit this when there are no requested
  changes or when posting to GitLab.
- `REVIEW_LENS`: `quick` for a quick finding, or the single specialist lens for
  a specialist review comment. For combined owner outcomes, pass repeated
  `--lens` flags from the selected lens list.
- Optional `ISSUE`: tracking or dispatch issue that should receive a compact
  activity mirror.

## Identity

Runtime-kit expresses review identity only through portable forge semantics:
`--provider`, `--decision`, and repeatable `--lens`. Do not set or document
environment-specific identity-profile variables in public skills.

By default, `forge-cli` uses the provider CLI's ambient identity. An optional
environment-owned adapter may map semantic lens and decision flags to separate
accounts, but that configuration stays outside runtime-kit, must be
provider-aware, and must fail closed when a required identity cannot be
selected. Public workflows must continue to work when no adapter exists.

Environments that install an executable forge identity router may export
`AGENT_RUNTIME_FORGE_IDENTITY_ROUTER_REQUIRED=1`. The router should occupy the
canonical `forge-cli` position on PATH so interactive calls, subprocesses, and
nested shells share the same policy. Runtime-kit does not parse arbitrary shell
execution or enforce a private wrapper. Exporting the capability asserts that
the environment selects a GitHub review identity independent from the PR author
for combined native approval outcomes. When the environment also provides a
governed `forge-review-publish` adapter, the owning workflow delegates GitHub
publication to it. The adapter publishes the complete report body exactly once
as a native review through the configured reviewer identity, including
actionable diff threads. Human reviews use a reviewer user account independent
from the PR author; automatic reviews may use an App. Human native decisions,
comments and reviewer-owned ledger observations use that same reviewer account.
Designated handoffs bind the actual review author's login in `--review-author`;
this flag verifies authorship and does not select credentials. If an adapter emits a
separate `--metadata-only` breadcrumb, that call must omit `--comment-file`, bind
`--expected-head`, `--native-review-url`, and `--native-review-author`, and verify
the native review before mutation. A portable installation that does
not require the governed identity or publisher posts the combined decision as
an outcome note instead of attempting native self-approval.

Do not let a reviewer subagent post directly. If the active provider identity
cannot write the review, stop and surface the provider error.

Resolve one workflow-local publication mode before any provider write. Do not
accept an ambient mode or authorization value as a maintainer decision:

- `governed`: publication through the configured independent reviewer identity
  is available and required.
- `portable`: the installation has no governed identity capability or publisher.
- `personal-escape`: a governed attempt failed before any native mutation and a
  maintainer explicitly authorized one reasoned personal-identity delivery.

`AGENT_RUNTIME_REVIEW_PUBLISHER_REQUIRED=1` or the pre-existing
`AGENT_RUNTIME_FORGE_IDENTITY_ROUTER_REQUIRED=1` makes GitHub publication
governed-required. If `forge-review-publish` is then missing or non-executable,
that is a configured-publisher failure, not a portable installation. Ambient
escape inputs never bypass a healthy publisher. After an observed failure, the
parent may set the three workflow-local escape inputs below for one attempt;
absent authorization remains fail-closed:

```bash
REVIEW_PUBLICATION_MODE=portable
REVIEW_PUBLISHER_FAILURE_OBSERVED_THIS_RUN=0
is_truthy() {
  case "$1" in
    1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]) return 0 ;;
    *) return 1 ;;
  esac
}
select_personal_escape_after_failure() {
  [ "$REVIEW_PUBLISHER_FAILURE_OBSERVED_THIS_RUN" = 1 ] || {
    echo "personal review escape requires an observed publisher failure" >&2
    return 69
  }
  [ "${REVIEW_PERSONAL_ESCAPE_AUTHORIZED:-0}" = 1 ] || {
    echo "governed review publisher is required but unavailable; explicit escape authorization is required" >&2
    return 69
  }
  [ -n "${REVIEW_PERSONAL_ESCAPE_REASON:-}" ] || {
    echo "personal review escape requires a non-empty reason" >&2
    return 64
  }
  [ "${REVIEW_PUBLISHER_FAILURE_STATE:-}" = no-native-mutation ] || {
    echo "personal review escape requires a proven no-native-mutation failure" >&2
    return 69
  }
  REVIEW_PUBLICATION_MODE=personal-escape
  unset REVIEW_PERSONAL_ESCAPE_AUTHORIZED
}
if [ "$PROVIDER" = github ]; then
  if command -v forge-review-publish >/dev/null 2>&1; then
    REVIEW_PUBLICATION_MODE=governed
  elif is_truthy "${AGENT_RUNTIME_REVIEW_PUBLISHER_REQUIRED:-}" ||
    is_truthy "${AGENT_RUNTIME_FORGE_IDENTITY_ROUTER_REQUIRED:-}"; then
    REVIEW_PUBLISHER_FAILURE_OBSERVED_THIS_RUN=1
    REVIEW_PUBLISHER_FAILURE_STATE=no-native-mutation
    select_personal_escape_after_failure || exit $?
  fi
fi
```

Classify `REVIEW_PUBLISHER_FAILURE_STATE` from the failed publisher result and
receipt before asking for escape authorization. `indeterminate-native-mutation`
and `pending-receipt` are terminal for the escape branch: resume or verify the
governed operation instead. The report bundle for `personal-escape` must include
the reason and `independent review identity: unavailable` in `Evidence reviewed`
so the native `comments-only` report itself preserves that provenance. When an
available governed publisher fails, set
`REVIEW_PUBLISHER_FAILURE_OBSERVED_THIS_RUN=1` only from that command result,
classify its receipt, and then call `select_personal_escape_after_failure`.
Freeze the final mode, reason, and failure classification before any direct
provider write. The helper consumes the one-attempt authorization; never reuse
it for another PR, head, or retry generation.

The governed publisher's semantic interface follows. Issue mirroring is added only
for a workflow that actually owns a tracking or dispatch issue:

```bash
ISSUE_MIRROR_ARGS=()
if [[ -n "${ISSUE:-}" ]]; then
  ISSUE_MIRROR_ARGS=(--issue "$ISSUE" --mirror-issue)
fi
forge-review-publish --provider github --repo "$OWNER_REPO" \
  pr review-publish "$PR_NUMBER" \
  --decision "$REVIEW_DECISION" \
  --submit-review \
  --expected-head "$EXPECTED_REVIEW_HEAD" \
  --comment-file "$REVIEW_COMMENT_FILE" \
  "${THREAD_FILE_ARGS[@]+"${THREAD_FILE_ARGS[@]}"}" \
  "${REVIEW_LENS_ARGS[@]}" \
  "${ISSUE_MIRROR_ARGS[@]+"${ISSUE_MIRROR_ARGS[@]}"}" \
  --format json
```

The adapter owns credential selection, native-review read-back, receipt/resume,
and any separate metadata-only call. Public skills never set its private identity
profiles. Use the portable direct commands automatically only when the resolved
mode is `portable`; a missing adapter in governed-required mode is an error.
Never claim the governed independent-identity contract was exercised outside
`governed` mode.

A configured publisher failure is not publisher absence. The default response
is to stop and surface the error; never silently rerun the complete report under
the personal identity. The guarded `personal-escape` mode above is the only
exception. It posts the combined report as an exact-head native `comments-only`
review, then posts the final semantic decision as a non-native outcome note.
Identity selection for that authorized escape remains environment-owned and
outside this public skill.

### Single escape confirmation

Ask the maintainer for escape authorization once per attempt, and only after
the failure is classified `no-native-mutation`, the required CI result at the
reviewed head is known, and the selected lens wave has returned. Present one
confirmation, through the host's structured question tool when one is
available, that shows every item below; never split authorization, reason, and
scope into separate questions:

- Repository and PR/MR number.
- Exact head SHA (`EXPECTED_REVIEW_HEAD`).
- Publisher failure classification and its no-native-mutation evidence: the
  failed command result and the receipt state it was classified from.
- Required CI result at that head.
- Selected lenses and each lens result, plus the final semantic decision.
- The reason that the report will carry.
- Exact scope: this PR/MR, this head, and this attempt only; a native
  `comments-only` report followed by a non-native outcome note through the
  environment-owned personal route; no native approval; the report records
  `independent review identity: unavailable`.

A single affirmative answer sets `REVIEW_PERSONAL_ESCAPE_AUTHORIZED` to `1` and
the shown `REVIEW_PERSONAL_ESCAPE_REASON` for that attempt only. Any other answer
leaves the branch fail-closed. A new head, a new attempt, or any change to a
shown item needs a new confirmation; do not carry an earlier answer forward.
A grant obtained through the Policy grant authorization below replaces this
confirmation for that attempt only.

### Policy grant authorization

An environment may install an optional `forge-review-escape-grant` issuer. It
is the only other source of the one-attempt authorization: it evaluates an
environment-owned standing policy that a maintainer approved and can revoke,
and mints a fresh grant for one provider, repository, PR/MR, exact head, and
attempt. Eligibility rules, human principals, approval, revocation, and the
audit trail stay environment-owned and outside this public skill. Never accept
an ambient variable, file, earlier grant, or another workflow's output as a
grant.

Consult the issuer only where the Single escape confirmation would be asked:
after the failure is classified `no-native-mutation`, the CI result and lens
wave are known, and the reason is written. Each call uses a fresh attempt id,
and the helper accepts only a `granted` decision whose binding echoes exactly
that provider, repository, PR/MR, head, and attempt and whose `expires_at`
(UTC, `YYYY-MM-DDTHH:MM:SSZ`) is still in the future:

```bash
REVIEW_ESCAPE_AUTHORIZATION_SOURCE=maintainer-confirmation
REVIEW_ESCAPE_GRANT_ID=
REVIEW_ESCAPE_GRANT_POLICY=
request_policy_escape_grant() {
  local attempt grant
  # Every request starts unauthorized: an earlier grant never survives a
  # refused, mismatched, or skipped request for another head or attempt.
  REVIEW_PERSONAL_ESCAPE_AUTHORIZED="0"
  REVIEW_ESCAPE_AUTHORIZATION_SOURCE=maintainer-confirmation
  REVIEW_ESCAPE_GRANT_ID=
  REVIEW_ESCAPE_GRANT_POLICY=
  [ "${REVIEW_PUBLISHER_FAILURE_STATE:-}" = no-native-mutation ] || return 69
  [ -n "${REVIEW_PERSONAL_ESCAPE_REASON:-}" ] || return 64
  command -v forge-review-escape-grant >/dev/null 2>&1 || return 1
  attempt="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
  [ "${#attempt}" = 32 ] || return 1
  grant="$(
    forge-review-escape-grant issue --provider "$PROVIDER" \
      --repo "$OWNER_REPO" --pr "$PR_NUMBER" \
      --expected-head "$EXPECTED_REVIEW_HEAD" --attempt "$attempt" \
      --failure-state "$REVIEW_PUBLISHER_FAILURE_STATE" \
      --reason "$REVIEW_PERSONAL_ESCAPE_REASON" \
      "${REVIEW_LENS_ARGS[@]}" --format json
  )" || return 1
  printf '%s\n' "$grant" | jq -e --arg provider "$PROVIDER" \
    --arg repo "$OWNER_REPO" --arg pr "$PR_NUMBER" \
    --arg head "$EXPECTED_REVIEW_HEAD" --arg attempt "$attempt" '
      .ok == true and .schema_version == "forge-review-escape-grant.v1"
      and .data.decision == "granted"
      and .data.provider == $provider and .data.repo == $repo
      and (.data.pr | tostring) == $pr and .data.head == $head
      and .data.attempt == $attempt
      and (.data.grant_id | type == "string" and test("^[A-Za-z0-9._-]{8,128}$"))
      and (.data.policy_id | type == "string" and test("^[A-Za-z0-9._-]{1,128}$"))
      and (.data.policy_revision | type == "string" and test("^[A-Za-z0-9._-]{1,128}$"))
      and (.data.expires_at | fromdateiso8601) > now
    ' >/dev/null 2>&1 || return 1
  REVIEW_ESCAPE_GRANT_ID="$(printf '%s\n' "$grant" | jq -r '.data.grant_id')"
  REVIEW_ESCAPE_GRANT_POLICY="$(
    printf '%s\n' "$grant" |
      jq -r '"\(.data.policy_id) revision \(.data.policy_revision)"'
  )"
  REVIEW_ESCAPE_AUTHORIZATION_SOURCE=policy-grant
  REVIEW_PERSONAL_ESCAPE_AUTHORIZED="1"
}
grant_status=0
request_policy_escape_grant || grant_status=$?
case "$grant_status" in
  0) ;;
  1) ;; # No issuer or no grant: ask the Single escape confirmation once.
  *) exit "$grant_status" ;;
esac
```

Status `1` means no issuer or no grant and falls back to the Single escape
confirmation; any other non-zero status is terminal. The issuer is never
consulted for `pending-receipt` or `indeterminate-native-mutation`. Then call
`select_personal_escape_after_failure`, which consumes the authorization as
before. The issuer must mint at most one grant per attempt id and must refuse
a reused attempt id; a retry, a new head, or a new attempt requests a new grant.

In `policy-grant` mode the report's `Evidence reviewed` keeps the reason and
`independent review identity: unavailable`, and adds the line
`escape authorization: policy grant <grant id> (<policy id> revision <revision>)`
from `REVIEW_ESCAPE_GRANT_ID` and `REVIEW_ESCAPE_GRANT_POLICY`. A grant changes
only where the authorization comes from: the native `comments-only` report,
the non-native outcome note, and the head checks are unchanged, and a grant
never permits native approval.

## Command

Native finding/specialist review events and `--thread-file` are GitHub-only. A
combined native approval is issued only by the `governed` publisher. Portable
and `personal-escape` final decisions are outcome notes, which keeps the ambient
PR author from self-approving:

```bash
EXPECTED_REVIEW_HEAD="$(git rev-parse HEAD)"
SUBMIT_REVIEW=()
THREAD_FILE_ARGS=()
[ "$PROVIDER" = github ] &&
  SUBMIT_REVIEW=(--submit-review --expected-head "$EXPECTED_REVIEW_HEAD")
if [ "$PROVIDER" = github ] && [ -n "${REVIEW_THREAD_FILE:-}" ]; then
  THREAD_FILE_ARGS=(--thread-file "$REVIEW_THREAD_FILE")
fi
```

Portable fallback only — single quick-finding or specialist-lens report. A
governed GitHub workflow publishes one combined report through its configured
reviewer identity:

```bash
[ "$REVIEW_PUBLICATION_MODE" = portable ] || {
  echo "single-lens direct publication requires portable mode" >&2
  exit 64
}
forge-cli --provider "$PROVIDER" pr review "$PR_NUMBER" \
  --repo "$OWNER_REPO" \
  --decision comments-only \
  "${SUBMIT_REVIEW[@]+"${SUBMIT_REVIEW[@]}"}" \
  "${THREAD_FILE_ARGS[@]+"${THREAD_FILE_ARGS[@]}"}" \
  --comment-file "$REVIEW_COMMENT_FILE" \
  --lens "$REVIEW_LENS" \
  --format json
```

Build the selected lens list once, then reuse its repeated flags for the
combined owner outcome. Quick uses only `quick`; full starts with `testing` and
`maintainability` and includes every risk lens chosen by scope:

```bash
case "$REVIEW_PROFILE" in
  quick) SELECTED_REVIEW_LENSES=(quick) ;;
  full) SELECTED_REVIEW_LENSES=(testing maintainability) ;;
  *) echo "unsupported review profile: $REVIEW_PROFILE" >&2; exit 64 ;;
esac
# Append every selected risk lens, for example: SELECTED_REVIEW_LENSES+=(security)
REVIEW_LENS_ARGS=()
for selected_lens in "${SELECTED_REVIEW_LENSES[@]}"; do
  REVIEW_LENS_ARGS+=(--lens "$selected_lens")
done
```

In `personal-escape` mode, publish the merged report as an exact-head native
`comments-only` review. Check the report's provenance before this first native
write. Select the environment-owned personal route explicitly; the public
workflow does not name or configure the maintainer account:

```bash
if [ "$REVIEW_PUBLICATION_MODE" = personal-escape ]; then
  grep -Fq -- "$REVIEW_PERSONAL_ESCAPE_REASON" "$REVIEW_COMMENT_FILE" &&
    grep -Fq -- 'independent review identity: unavailable' "$REVIEW_COMMENT_FILE" || {
      echo "personal escape outcome lacks required provenance" >&2
      exit 65
    }
  if [ "${REVIEW_ESCAPE_AUTHORIZATION_SOURCE:-}" = policy-grant ]; then
    grep -Fq -- "escape authorization: policy grant $REVIEW_ESCAPE_GRANT_ID ($REVIEW_ESCAPE_GRANT_POLICY)" \
      "$REVIEW_COMMENT_FILE" || {
        echo "personal escape outcome lacks its policy grant provenance" >&2
        exit 65
      }
  fi
  env FORGE_AS=user forge-cli --provider github pr review "$PR_NUMBER" \
    --repo "$OWNER_REPO" \
    --decision comments-only \
    --submit-review \
    --expected-head "$EXPECTED_REVIEW_HEAD" \
    "${THREAD_FILE_ARGS[@]+"${THREAD_FILE_ARGS[@]}"}" \
    --comment-file "$REVIEW_COMMENT_FILE" \
    "${REVIEW_LENS_ARGS[@]}" \
    --format json
fi
```

For the final direct outcome note, first re-read the head when using the escape
route (the same body's provenance was checked before the native report), and
never pass `--submit-review` or `--expected-head`:

```bash
if [ "$REVIEW_PUBLICATION_MODE" = personal-escape ]; then
  ESCAPE_PR="$(
    forge-cli --provider github --repo "$OWNER_REPO" \
      --format json pr view "$PR_NUMBER"
  )"
  ESCAPE_HEAD="$(
    printf '%s\n' "$ESCAPE_PR" |
      jq -er 'select(.ok == true) | .data.head_sha'
  )" || exit $?
  [ "$ESCAPE_HEAD" = "$EXPECTED_REVIEW_HEAD" ] || {
    echo "pull request head changed before personal escape outcome" >&2
    exit 65
  }
fi

FINAL_REVIEW_IDENTITY=()
[ "$REVIEW_PUBLICATION_MODE" = portable ] ||
  [ "$REVIEW_PUBLICATION_MODE" = personal-escape ] || {
    echo "governed final outcomes use forge-review-publish" >&2
    exit 64
  }
[ "$REVIEW_PUBLICATION_MODE" = personal-escape ] &&
  FINAL_REVIEW_IDENTITY=(env FORGE_AS=user)
"${FINAL_REVIEW_IDENTITY[@]+"${FINAL_REVIEW_IDENTITY[@]}"}" forge-cli --provider "$PROVIDER" pr review "$PR_NUMBER" \
  --repo "$OWNER_REPO" \
  --decision "$REVIEW_DECISION" \
  --comment-file "$REVIEW_COMMENT_FILE" \
  "${REVIEW_LENS_ARGS[@]}" \
  --format json
```

Add issue mirroring only when an owning tracking or dispatch issue should show a
compact activity breadcrumb:

```bash
--issue "$ISSUE" --mirror-issue
```

The issue mirror records the PR/MR review URL and metadata. It does not
duplicate the full review body.

Keep account names and credentials out of the command. The authorized escape
selects the environment-owned `user` route explicitly; single-lens and
combined-owner posts are distinguished by semantic `--lens` cardinality and
`--decision`.

## Pending Draft Recovery

`forge-cli >=1.22.12` separates provider-valid pending drafts into
`data.pending_reviews[]`; they are not submitted-review activity and do not
participate in convergence. Recovery is exceptional and must never run merely
because a pending item is visible.

Only after a GitHub `pr review --submit-review` call returns
`github_pending_review_exists`, preserve the failed command status and JSON,
then inspect a fresh post-conflict `pr reviews` snapshot.
The command binds the native review to the provider head inspected through
`pr view` with `--expected-head`; GitHub's review snapshot must report that
same head before submission. It captures the review body once, then uses
those immutable bytes for initial submission, exact-body deletion, and the
single retry. Continue only when exactly
one current-viewer pending node is the abandoned attempt for this PR and the
intended body, decision, and head are still current. Clear stale selector state
before the native submission, then delete only the freshly selected exact node.
The delete primitive revalidates PR head, draft commit and body, current-viewer
ownership, and abandonment confirmation immediately before mutation:

```bash
PRE_SUBMIT_PR="$(
  forge-cli --provider "$PROVIDER" --repo "$OWNER_REPO" \
    --format json pr view "$PR_NUMBER"
)"
EXPECTED_REVIEW_HEAD="$(
  printf '%s\n' "$PRE_SUBMIT_PR" |
    jq -er 'select(.ok == true) | .data.head_sha'
)" || exit $?
readonly EXPECTED_REVIEW_HEAD
PRE_SUBMIT_REVIEWS="$(
  forge-cli --provider "$PROVIDER" --repo "$OWNER_REPO" \
    --format json pr reviews "$PR_NUMBER"
)"
printf '%s\n' "$PRE_SUBMIT_REVIEWS" |
  jq -e --arg head "$EXPECTED_REVIEW_HEAD" \
    '.ok == true and .data.head_sha == $head' >/dev/null
# Capture the intended body once so submission, guarded deletion, and retry
# compare and send the same immutable bytes. Preserve capture failure before
# freezing it; use `--option=value` so hyphen-leading Markdown remains data.
EXPECTED_REVIEW_BODY="$(cat "$REVIEW_COMMENT_FILE")" || exit $?
readonly EXPECTED_REVIEW_BODY
NATIVE_REVIEW_IDENTITY=()
if [ "$REVIEW_PUBLICATION_MODE" = personal-escape ]; then
  NATIVE_REVIEW_IDENTITY=(env FORGE_AS=user)
fi
NATIVE_REVIEW_CMD=(
  "${NATIVE_REVIEW_IDENTITY[@]+"${NATIVE_REVIEW_IDENTITY[@]}"}"
  forge-cli --provider "$PROVIDER" --repo "$OWNER_REPO" --format json
  pr review "$PR_NUMBER"
  --decision "$REVIEW_DECISION"
  --submit-review
  --expected-head "$EXPECTED_REVIEW_HEAD"
  --comment="$EXPECTED_REVIEW_BODY"
  --recover-pending
  "${REVIEW_LENS_ARGS[@]}"
)
NATIVE_REVIEW_JSON="$("${NATIVE_REVIEW_CMD[@]}")" || exit $?
printf '%s\n' "$NATIVE_REVIEW_JSON"
```

`--recover-pending` (forge-cli >=1.28.30) makes
`github_pending_review_exists` recoverable inside the command: the one
abandoned viewer-owned pending review this submission would have replaced is
deleted, then the submission proceeds. The conflict is raised by a preflight,
before any provider mutation, so there is nothing half-applied to reconcile and
no retry to sequence.

Do not reconstruct that recovery here. The guard wraps an unundoable delete and
the command owns it end to end: exactly one viewer-authored pending review the
viewer may delete, re-proved under a cross-process lease to be still bound to
`--expected-head`, free of inline draft comments, and byte-identical to the body
being submitted, then confirmed gone by read-back. A refusal names the guard
that rejected it — `pending_review_body_mismatch` means the pending review is
not the attempt this submission would have replaced — and only the absence of a
single nameable candidate returns `github_pending_review_exists` unchanged.
Read the refusal; never select a node by hand, delete submitted reviews, sweep
pending drafts, or downgrade a requested native review to an outcome note.

## Read-Back

For live identity-adapter smoke tests, read the created comment back from the
provider and confirm its author. Portable runtime-kit validation checks the
semantic command shape and does not require a bot account.
