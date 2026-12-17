# Coordination modes and recovery

Follow [preparation and board checks](../session-coordination.md#trigger-and-preparation)
first. Read these rules before opting into enforcement or recovering a claim.

## Mode contract

- `advisory` is the default, including when the mode variable is absent or
  invalid. Recognized mutations may emit privacy-safe `info`, `warning`, or
  degraded-availability guidance, but the hook always allows the tool call.
  Audited read-only commands and pipe-only pipelines stay silent. Unclassified
  shell effects also stay silent in advisory mode because uncertainty is not
  evidence of a mutation; they remain fail-closed in `enforce` mode. Missing
  context, incomplete peer state, unavailable CLI/broker state, or a definite
  overlap never becomes a mutation blocker.
- `off` is silent and performs no semantic advice, claim admission, operation
  proof, dirty-checkout challenge, or physical checkout lease acquisition.
- Unmanaged launches with no `AGENT_SESSION_*` metadata bypass coordination
  silently. They do not have to be launched through `agent-session`.
- The most recently observed overlap may be suppressed for the current session
  incarnation for at most eight hours with `work-context acknowledge`.
  Changed peers, reasons, repositories, or availability warn again. Target
  churn covered by the same known overlap remains suppressed to avoid warning
  spam; `advise` still reports reasons so suppression cannot hide explicit
  state.

## Explicit enforcement

- `--coordination-mode enforce` is opt-in. In that mode every recognized edit,
  shell mutation, or exact provider mutation requires an authenticated own raw
  claim and an atomic `work-context admit` lease. Explicit path and provider
  targets must be a proven subset of the claim. The physical checkout lease is
  enabled only in this mode.
- A recognized checkout-local shell mutation is projected as one repository
  target plus the exact checkout binding. It requires ordinary authenticated
  scope coverage; no orchestration bootstrap grants an opaque checkout-shell
  permission.
- The shared shell effect classifier does not weaken strict admission:
  redirection, command substitution, unsafe pipeline stages, executable
  shadows, and all other unclassified shell shapes do not receive a read-only
  bypass in `enforce` mode.
- The low-level `claim|show|check|renew|release|admit|complete|reconcile`
  commands remain compatibility and strict-mode primitives. Prefer `set` and
  `clear` for normal declarations; strict automation may still own the raw
  compare-and-swap lifecycle.
- Explicit shell retargeting, unresolved provider targets, definite conflicts,
  missing/expired/replaced claims, and uncovered scopes fail closed only in
  `enforce` mode.
- Bind admission to the product tool-call execution proof. Complete it from the
  matching PostTool outcome. If completion is missed or uncertain, retain the
  private proof, block later owner operations, and use the exact authenticated
  complete/reconcile proof; never guess an outcome or release the claim merely
  because a pane is alive.
- Persist the stable admission replay material before the broker call and retain
  it on timeout, malformed output, or other ambiguous responses. Record the
  PostTool outcome before fresh capability/version probes; retire the operation
  record atomically before best-effort sidecar cleanup.
- Broker aggregate operation counts never prove one retained lease terminal.
  Stop/recovery consumers use the authenticated exact broker-proof surface,
  fenced by session incarnation, generation, claim id/revision, lease id, and
  revision floor. Prefer one bounded batch per session/incarnation group;
  selector conflicts are item-scoped, and only an exact terminal item may
  retire its matching unchanged private record while unrelated active or
  conflicting items remain. Persist a private bounded audit cursor, advance the
  capped record window by one record per audit, always service the first valid
  record's group, and schedule remaining capped group/admission windows by
  digest-only wait and visit counters so stable unknown items or surrounding
  group churn cannot permanently starve later exact terminal evidence; cursor
  corruption in a descriptor-validated owned private regular file resets only
  that non-authoritative cursor under its lock, while unsafe cursor paths or
  persistence failure emit a fixed diagnostic and preserve all operation
  records.
- Recover an `admitting` record from its locally prepared digest-only selector,
  never by blind admission replay. A committed retained receipt may restore its
  exact issued lease only when its retained operation state is exactly `active`
  with no outcome, or prove terminality. `completing`, `reconcile_pending`,
  `status: unknown`, and `provenance: not_retained` prove neither executable
  admission nor replay safety, so retain the admitting record and its private
  proof material unchanged. Promotion to `active` is one shared fail-closed
  private persistence transition for PreTool and Stop recovery.

## Privacy and recovery

Follow the [privacy boundary](../session-coordination.md#privacy-and-recovery).
If admission or completion is uncertain, keep the claim and private operation
record. Use the exact broker proof described above before resuming or retiring it.
