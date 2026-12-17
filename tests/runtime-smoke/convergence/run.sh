#!/usr/bin/env bash
# Portable historical-upgrade/read-back/rollback and routing-contract acceptance.

set -euo pipefail

: "${REPO_ROOT:?}"
: "${SCRIPT_DIR:?}"
: "${TMP_ROOT:?}"
: "${ARTIFACTS_DIR:?}"
: "${RESULTS_FILE:?}"

# shellcheck disable=SC1091
. "$SCRIPT_DIR/lib/results.sh"
# shellcheck disable=SC1091
. "$SCRIPT_DIR/lib/runtime-home.sh"

CONVERGENCE_ARTIFACTS_DIR="$ARTIFACTS_DIR/convergence"
mkdir -p "$CONVERGENCE_ARTIFACTS_DIR"

validate_dirty_source_rejected() {
  local dirty_source="$TMP_ROOT/dirty-source"
  local rejected_snapshot="$TMP_ROOT/rejected-snapshot"

  git clone -q --no-hardlinks "$PORTABLE_SOURCE_ROOT" "$dirty_source"
  printf 'operator private material\n' >"$dirty_source/operator-note.txt"
  if runtime_prepare_portable_source "$dirty_source" "$rejected_snapshot" \
    >"$CONVERGENCE_ARTIFACTS_DIR/dirty-source.stdout" \
    2>"$CONVERGENCE_ARTIFACTS_DIR/dirty-source.stderr"; then
    return 1
  fi
  test ! -e "$rejected_snapshot"
  grep -q 'portable source must be clean' \
    "$CONVERGENCE_ARTIFACTS_DIR/dirty-source.stderr"
}

validate_snapshot_ref_boundary() {
  local source="$TMP_ROOT/ref-boundary-source"
  local snapshot="$TMP_ROOT/ref-boundary-snapshot"
  local base_revision private_commit dangling_blob

  base_revision="$(git -C "$REPO_ROOT" rev-parse HEAD)"
  runtime_prepare_portable_source "$REPO_ROOT" "$source" >/dev/null
  git -C "$source" config user.name 'Portable Acceptance'
  git -C "$source" config user.email 'portable-acceptance@example.invalid'
  git -C "$source" switch -q -c private-sentinel
  printf 'private branch sentinel\n' >"$source/private-sentinel.txt"
  git -C "$source" add private-sentinel.txt
  git -C "$source" commit -q -m 'test: private sentinel'
  private_commit="$(git -C "$source" rev-parse HEAD)"
  git -C "$source" -c advice.detachedHead=false checkout -q --detach "$base_revision"
  dangling_blob="$(printf 'dangling private sentinel\n' | git -C "$source" hash-object -w --stdin)"

  runtime_prepare_portable_source "$source" "$snapshot" >/dev/null
  if git -C "$snapshot" cat-file -e "$private_commit^{commit}" 2>/dev/null; then
    return 1
  fi
  if git -C "$snapshot" cat-file -e "$dangling_blob^{blob}" 2>/dev/null; then
    return 1
  fi
  test -z "$(git -C "$snapshot" for-each-ref --format='%(refname)' | grep private-sentinel || true)"
  test "$(git -C "$snapshot" rev-parse HEAD)" = "$base_revision"
}

# The overridden functions are called indirectly by the historical producer.
# shellcheck disable=SC2329
validate_legacy_generated_state_upgrade() (
  local historical_revision=b8f96eae031eb87462aabeb964feab5208658ca3
  local source="$TMP_ROOT/legacy-generated-state-source"
  local artifacts="$CONVERGENCE_ARTIFACTS_DIR/legacy-generated-state"
  local revision

  mkdir -p "$artifacts" || return 1
  runtime_prepare_revision_source "$REPO_ROOT" "$historical_revision" "$source" \
    >"$artifacts/checkout.log" 2>&1 || return 1

  # Run the historical producer without inspecting an operator's CLI installs.
  DRIVER_ROOT="$source/scripts/test-plan-tracking"
  # shellcheck disable=SC2034 # Read by the sourced historical helper.
  KIT_ROOT="$source"
  STATE_DIR="$DRIVER_ROOT/.state"
  mkdir -p "$STATE_DIR/snapshots" || return 1
  # shellcheck disable=SC1091
  source "$DRIVER_ROOT/lib/provenance.sh" || return 1
  cli_version() { printf '0.27.0\n'; }
  cli_source() { printf 'controlled fixture\n'; }
  kit_provenance() { printf '%s\n' "$historical_revision"; }
  skill_declared_floor() { printf '0.27.0\n'; }
  log() { printf '%s\n' "$*"; }
  stamp_provenance legacy-upgrade-fixture >"$artifacts/producer.log" 2>&1 || return 1
  printf '{"fixture":"legacy-upgrade"}\n' >"$STATE_DIR/plan-validate.json" || return 1
  printf '# Synthetic snapshot\n' >"$STATE_DIR/snapshots/execution-state.md" || return 1
  cp -a "$STATE_DIR" "$artifacts/original-state" || return 1
  test -z "$(git -C "$source" status --porcelain --untracked-files=all)" || return 1

  revision="$(git -C "$REPO_ROOT" rev-parse HEAD)" || return 1
  git -C "$source" -c protocol.file.allow=always fetch -q --no-tags origin "$revision" || return 1
  git -C "$source" merge --ff-only --quiet "$revision" || return 1
  # This consumer renders, installs, diagnoses, and verifies the exact receipt
  # in isolated runtime homes. Retained legacy files must not dirty its source.
  runtime_install_product "$source" "$TMP_ROOT/legacy-generated-state-runtime" codex \
    "$artifacts/install" >"$artifacts/install.log" 2>&1 || return 1
  diff -r "$artifacts/original-state" "$STATE_DIR" >"$artifacts/preserved-state.diff" || return 1

  # An unrelated file next to the retired state still blocks installed-runtime
  # diagnosis, proving the historical exception does not hide the whole driver.
  printf 'unrelated fixture content\n' >"$DRIVER_ROOT/operator-note.txt" || return 1
  if agent-runtime doctor --source-root "$source" --product codex \
    --live-home "$TMP_ROOT/legacy-generated-state-runtime/live/codex" \
    --state-home "$TMP_ROOT/legacy-generated-state-runtime/state/codex" \
    --no-overlay --class installed-runtime --format json \
    >"$artifacts/unrelated-file-doctor.json" 2>&1; then
    return 1
  fi
  python3 - "$artifacts/unrelated-file-doctor.json" <<'PY'
import json
import pathlib
import sys

report = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
assert any(item["check"] in {"installed-runtime-source", "installed-runtime-source-clean"}
           and item["severity"] == "block" for item in report["findings"])
PY
)

validate_routing_contract() {
  local product="$1"
  local plans="$CONVERGENCE_ARTIFACTS_DIR/$product/routing-contract.json"

  mkdir -p "$(dirname "$plans")"
  python3 - \
    "$REPO_ROOT" \
    "$SCRIPT_DIR/product/routing-contract-cases.json" \
    "$SCRIPT_DIR/product/prompts" \
    "$product" \
    "$plans" <<'PY'
import hashlib
import json
import pathlib
import re
import sys

root = pathlib.Path(sys.argv[1])
cases = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"))
prompt_root = pathlib.Path(sys.argv[3])
product = sys.argv[4]
output = pathlib.Path(sys.argv[5])

assert cases["schema"] == "agent-runtime-kit.routing-contract.v1"
active_text = (root / "manifests/skills.yaml").read_text(encoding="utf-8")
active_ids = set(re.findall(r"^  - id: ([a-z0-9.-]+)$", active_text, re.M))
retired = json.loads(
    (root / "manifests/retired-skill-ids.json").read_text(encoding="utf-8")
)["skills"]
plans = []

for case in cases["cases"]:
    prompt = (prompt_root / case["prompt"]).read_text(encoding="utf-8")
    lowered = prompt.lower()
    for skill_id in retired:
        leaf = skill_id.split(".", 1)[1]
        assert skill_id not in prompt, (case["id"], skill_id)
        assert leaf not in lowered, (case["id"], leaf)
    route = case["expected_route"]
    if route.startswith("policy:"):
        assert (root / "core/policies" / f'{route.split(":", 1)[1]}.md').is_file(), route
    else:
        assert route in active_ids, route
    plans.append(
        {
            "case": case["id"],
            "product": product,
            "contract_route": route,
            "fixture_contract": True,
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        }
    )

output.write_text(
    json.dumps({"schema": "portable-routing-contract.v1", "plans": plans}, sort_keys=True) + "\n"
)
PY

  python3 - "$plans" <<'PY'
import json
import pathlib
import re
import sys

path = pathlib.Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
data = json.loads(text)
assert data["plans"]
assert len({item["case"] for item in data["plans"]}) == len(data["plans"])
assert all(item["fixture_contract"] for item in data["plans"])
for forbidden in (r"/Users/", r"/home/", r"ssh://", r"@[0-9]", r"token"):
    assert re.search(forbidden, text, re.I) is None, forbidden
PY
  ROUTING_CONTRACT_COUNT="$(python3 - "$plans" <<'PY'
import json
import pathlib
import sys

print(len(json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))["plans"]))
PY
)"
}

python3 "$SCRIPT_DIR/lib/test_verify_doctor.py"

PORTABLE_SOURCE_ROOT="$(runtime_prepare_portable_source "$REPO_ROOT" "$TMP_ROOT/portable-source")"
# Historical 66-skill revision used for upgrade and rollback checks.
BASELINE_REVISION=9fd7b418bff38644e293bc9b9d1cf51c7ee2801b
BASELINE_SOURCE_ROOT="$(runtime_prepare_revision_source \
  "$PORTABLE_SOURCE_ROOT" "$BASELINE_REVISION" "$TMP_ROOT/baseline-source")"
products="${PRODUCT:-codex claude}"
failures=0
if validate_dirty_source_rejected && validate_snapshot_ref_boundary &&
  validate_legacy_generated_state_upgrade; then
  results_add "convergence.portable-source-boundary" shared-cli pass 1 \
    "dirty content and unrelated refs or objects were excluded; historical generated state survived upgrade and passed installed-runtime diagnosis"
else
  results_add "convergence.portable-source-boundary" shared-cli fail 0 \
    "dirty source rejection boundary failed"
  failures=1
fi
# Run one product's portable lifecycle + routing-contract in isolation. Each
# product gets its own copies of the portable and baseline snapshots so the
# three never share a mutable `build/<product>/` tree, the global REPO_ROOT, or
# the results file — the render/install/prune-stale steps write build/<product>/
# under their source root, and only isolated copies keep concurrent products
# from stepping on each other. results_add is redirected to a per-product file
# and merged back in the original serial order after the join, so a passing
# parallel run produces a byte-identical RESULTS_FILE to the old serial loop.
# Intended to be launched in a background subshell: the REPO_ROOT and
# RESULTS_FILE reassignments below stay contained to that subshell.
run_one_product() {
  local product="$1"
  local my_portable="$TMP_ROOT/portable-$product"
  local my_baseline="$TMP_ROOT/baseline-$product"
  local lifecycle_status=0
  local product_status=0

  cp -a "$PORTABLE_SOURCE_ROOT" "$my_portable"
  cp -a "$BASELINE_SOURCE_ROOT" "$my_baseline"

  RESULTS_FILE="$TMP_ROOT/results-$product"
  : >"$RESULTS_FILE"

  runtime_convergence_product \
    "$my_portable" "$my_baseline" "$TMP_ROOT" "$product" \
    "$CONVERGENCE_ARTIFACTS_DIR/$product" || lifecycle_status=$?
  if [ "$lifecycle_status" -eq 0 ] &&
    python3 - \
      "$CONVERGENCE_ARTIFACTS_DIR/$product/$product.portable-summary.json" \
      "$my_portable/tests/sandbox/$product/expected-skills.txt" <<'PY'
import json
import pathlib
import sys

summary = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
current_skill_count = len(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8").splitlines())
assert summary["baseline_skill_count"] == 66
assert summary["skill_count"] == current_skill_count
assert summary["retired_macos_helpers_pruned"] is True
assert summary["rollback_macos_helpers_restored"] is True
PY
  then
    results_add "convergence.$product.lifecycle" "$product" pass \
      "$RUNTIME_SMOKE_SKILL_COUNT" \
      "historical upgrade, helper prune, rollback restore, exact registry activation, receipt transition, and idempotent apply passed"
  else
    results_add "convergence.$product.lifecycle" "$product" fail 0 \
      "portable lifecycle acceptance failed"
    product_status=1
  fi

  REPO_ROOT="$my_portable"
  if validate_routing_contract "$product"; then
    results_add "convergence.$product.routing-contract" "$product" pass \
      "$ROUTING_CONTRACT_COUNT" \
      "$ROUTING_CONTRACT_COUNT generic prompt/route fixtures validated; behavioral routing remains live acceptance"
  else
    results_add "convergence.$product.routing-contract" "$product" fail 0 \
      "prompt/route contract validation failed"
    product_status=1
  fi
  return "$product_status"
}

# Fan out the selected products concurrently; the one-time portable/baseline
# snapshot prep and boundary checks above stay serial. Convergence wall-clock
# drops from the sum of the lifecycles to the slowest single one. bash 3.2
# has no `wait -n`, so we track pids in a space-separated list and wait on each.
product_pids=""
for product in $products; do
  ( run_one_product "$product" ) &
  product_pids="$product_pids $product:$!"
done
for entry in $product_pids; do
  wait "${entry##*:}" || failures=1
done
for product in $products; do
  cat "$TMP_ROOT/results-$product" >>"$RESULTS_FILE"
done

exit "$failures"
