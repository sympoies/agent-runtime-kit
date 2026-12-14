#!/usr/bin/env bash
# Deterministic probes for code review workflow skills.
# shellcheck disable=SC2016,SC2251,SC2317,SC2329

set -euo pipefail

: "${REPO_ROOT:?}"
: "${SCRIPT_DIR:?}"
: "${TMP_ROOT:?}"
: "${ARTIFACTS_DIR:?}"
: "${RESULTS_FILE:?}"

# shellcheck disable=SC1091
# shellcheck source=tests/runtime-smoke/lib/results.sh
. "$SCRIPT_DIR/lib/results.sh"
# shellcheck disable=SC1091
# shellcheck source=tests/runtime-smoke/lib/rendered-contract.sh
. "$SCRIPT_DIR/lib/rendered-contract.sh"

CODE_REVIEW_ARTIFACTS_DIR="$ARTIFACTS_DIR/code-review"
CODE_REVIEW_WORKSPACE="$TMP_ROOT/workspaces/code-review-basic-repo"
mkdir -p "$CODE_REVIEW_ARTIFACTS_DIR" "$CODE_REVIEW_WORKSPACE"

require_code_review_bin() {
  local bin="$1"
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "runtime-smoke code-review: required binary not on PATH: $bin" >&2
    return 1
  fi
}

record_case() {
  results_record_case "$@"
}

run_testing_specialist_contract_probe() {
  local agent="$REPO_ROOT/core/agents/code-review/reviewer-testing/AGENT.md.tera"
  local specialist="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/specialists/testing.md"

  for path in "$agent" "$specialist"; do
    grep -Fiq 'test-delta completeness' "$path"
    grep -Fiq 'lost invariants' "$path"
    grep -Fiq 'duplicate owners' "$path"
    grep -Fiq 'meaningful red' "$path"
    grep -Fiq 'stable behavioral boundary' "$path"
    grep -Fiq 'deterministic fixtures' "$path"
    grep -Fiq 'residual gaps' "$path"
  done
}

run_reviewer_actionability_contract_probe() {
  local contract="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/SPECIALIST_REVIEW_CONTRACT.md"
  local skill="$REPO_ROOT/core/skills/code-review/code-review-specialists/SKILL.md.tera"
  local agent_name
  local golden
  local product
  local rendered
  local reviewer

  grep -Fq -- '- `actionable`' "$contract"
  grep -Fq 'Actionability is independent from severity.' "$contract"
  grep -Fq 'native GitHub review thread' "$contract"
  grep -Fq 'omits an explicit `actionable` boolean' "$skill"

  for reviewer in "$REPO_ROOT"/core/agents/code-review/reviewer-*/AGENT.md.tera; do
    grep -Fq '`actionable` (`true` or `false`)' "$reviewer"
    grep -Fq 'Actionability is independent from severity.' "$reviewer"
    agent_name="$(basename "$(dirname "$reviewer")")"
    for product in codex claude; do
      case "$product" in
        codex)
          rendered="$REPO_ROOT/build/$product/agents/$agent_name.toml"
          golden="$REPO_ROOT/tests/golden/$product/agents/expected/$agent_name.toml"
          ;;
        claude)
          rendered="$REPO_ROOT/build/$product/agents/$agent_name.md"
          golden="$REPO_ROOT/tests/golden/$product/agents/expected/$agent_name.md"
          ;;
      esac
      test -s "$rendered"
      test -s "$golden"
      cmp -s "$rendered" "$golden"
      grep -Fq '`actionable` (`true` or `false`)' "$rendered"
      grep -Fq 'Actionability is independent from severity.' "$rendered"
    done
  done

  rendered_contract_assert_all_contain code-review code-review-specialists 'actionable: true|false'
  rendered_contract_assert_reference code-review code-review-specialists references/SPECIALIST_REVIEW_CONTRACT.md
}

run_reviewer_inspection_scope_contract_probe() {
  local contract="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/SPECIALIST_REVIEW_CONTRACT.md"
  local quick="$REPO_ROOT/core/agents/code-review/reviewer-quick/AGENT.md.tera"
  local reviewer
  local rendered

  grep -Fq 'Start from the diff.' "$contract"
  grep -Fq 'do not survey the codebase' "$contract"
  for reviewer in "$REPO_ROOT"/core/agents/code-review/reviewer-*/AGENT.md.tera; do
    [[ "$(grep -Fc 'Start from the diff.' "$reviewer")" == 2 ]]
    [[ "$(grep -Fc 'do not survey the codebase' "$reviewer")" == 2 ]]
  done
  for rendered in "$REPO_ROOT"/build/codex/agents/reviewer-*.toml "$REPO_ROOT"/build/claude/agents/reviewer-*.md; do
    grep -Fq 'Start from the diff.' "$rendered"
  done
  if grep -Fq 'nearby call sites and tests it touches' "$quick"; then
    return 1
  fi
}

run_codex_reviewer_profile_contract_probe() {
  local repo_out="$CODE_REVIEW_ARTIFACTS_DIR/reviewer-profile-repo.txt"
  local fixture_out="$CODE_REVIEW_ARTIFACTS_DIR/reviewer-profile-fixture.txt"

  bash "$REPO_ROOT/scripts/ci/skill-governance-audit.sh" >"$repo_out" 2>&1
  bash "$REPO_ROOT/scripts/ci/skill-governance-audit.sh" --fixture reviewer-profile >"$fixture_out" 2>&1

  grep -Fq 'skill-governance-audit: repo OK' "$repo_out"
  grep -Fq 'manifest_inventory=true' "$fixture_out"
  grep -Fq 'missing_field_rejected=true' "$fixture_out"
  # The Claude branch pins are fail-closed too: a regenerated golden cannot
  # catch their removal, so the audit must.
  grep -Fq 'claude_pin_missing_rejected=true' "$fixture_out"
  grep -Fq 'claude_pin_drift_rejected=true' "$fixture_out"
  grep -Fq 'generic_fallback_rejected=true' "$fixture_out"
}

run_portable_review_identity_contract_probe() {
  local gate="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/DELIVERY_SPECIALIST_REVIEW_GATE.md"
  local posting="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/REVIEW_OUTCOME_POSTING_CONTRACT.md"
  local specialist="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/SPECIALIST_REVIEW_COMMENT.md"
  local outcome="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/DELIVERY_REVIEW_OUTCOME_COMMENT.md"
  local delivery="$REPO_ROOT/core/skills/pr/deliver-pr/SKILL.md.tera"
  local dispatch="$REPO_ROOT/core/skills/dispatch/deliver-dispatch-plan/SKILL.md.tera"

  if grep -R -E 'FORGE_BOT_PROFILE|lens bot profile|same lens bot profile|review-testing-bot|review-maintainability|dobi-bot' \
    "$REPO_ROOT/core/skills"; then
    return 1
  fi
  # Every active reference must agree on account-backed human review.
  for review_contract in "$gate" "$posting" "$specialist" "$outcome" "$delivery" "$dispatch"; do
    if grep -Eq 'owner-App report|owner App carries|The App review carries|personal identity records metadata-only|publish through the App' "$review_contract"; then
      echo "retired App-only human publication contract: $review_contract" >&2
      return 1
    fi
  done
  grep -Fq 'Human reviews use a reviewer user account independent' "$posting"
  grep -Fq 'flag verifies authorship and does not select credentials' "$posting"
  grep -Fq 'AGENT_RUNTIME_FORGE_IDENTITY_ROUTER_REQUIRED' "$posting"
  grep -Fq 'AGENT_RUNTIME_REVIEW_PUBLISHER_REQUIRED' "$posting"
  grep -Fq 'REVIEW_PUBLICATION_MODE=personal-escape' "$posting"
  grep -Fq 'REVIEW_PERSONAL_ESCAPE_REASON' "$posting"
  grep -Fq 'REVIEW_PUBLISHER_FAILURE_STATE' "$posting"
  grep -Fq 'REVIEW_PUBLISHER_FAILURE_OBSERVED_THIS_RUN' "$posting"
  [[ "$(grep -Fc 'NATIVE_REVIEW_IDENTITY=(env FORGE_AS=user)' "$posting")" == 1 ]]
  [[ "$(grep -Fc 'NATIVE_REVIEW_IDENTITY=(env FORGE_AS=user)' "$delivery")" == 1 ]]
  [[ "$(grep -Fc 'env FORGE_AS=user forge-cli' "$posting")" == 1 ]]
  [[ "$(grep -Fc 'FINAL_REVIEW_IDENTITY=(env FORGE_AS=user)' "$posting")" == 1 ]]
  [[ "$(grep -Fc 'env FORGE_AS=user forge-cli' "$delivery")" == 1 ]]
  [[ "$(grep -Fc 'FINAL_REVIEW_IDENTITY=(env FORGE_AS=user)' "$outcome")" == 1 ]]
  grep -Fq 'is_truthy "${AGENT_RUNTIME_REVIEW_PUBLISHER_REQUIRED:-}"' "$posting"
  grep -Fq 'is_truthy "${AGENT_RUNTIME_FORGE_IDENTITY_ROUTER_REQUIRED:-}"' "$posting"
  grep -Fq 'no-native-mutation' "$posting"
  grep -Fq 'indeterminate-native-mutation' "$posting"
  grep -Fq 'pending-receipt' "$posting"
  grep -Fq 'governed review publisher is required but unavailable' "$posting"
  grep -Fq -- '--profile provider-review' "$posting"
  grep -Fq -- '--specialist-report' "$posting"
  grep -Fq -- '--metadata-only' "$posting"
  grep -Fq -- '--native-review-url' "$posting"
  grep -Fq -- '--native-review-author' "$posting"
  grep -Fq 'complete report body exactly once' "$posting"
  grep -Fq 'must omit `--comment-file`' "$posting"
  grep -Fq 'ISSUE_MIRROR_ARGS=()' "$posting"
  grep -Fq '[[ -n "${ISSUE:-}" ]]' "$posting"
  grep -Fq '"${ISSUE_MIRROR_ARGS[@]}"' "$posting"
  bash -u -c 'ISSUE_MIRROR_ARGS=(); if [[ -n "${ISSUE:-}" ]]; then ISSUE_MIRROR_ARGS=(--issue "$ISSUE" --mirror-issue); fi; ((${#ISSUE_MIRROR_ARGS[@]} == 0))'
  ISSUE=65 bash -u -c 'ISSUE_MIRROR_ARGS=(); if [[ -n "${ISSUE:-}" ]]; then ISSUE_MIRROR_ARGS=(--issue "$ISSUE" --mirror-issue); fi; [[ "${ISSUE_MIRROR_ARGS[*]}" == "--issue 65 --mirror-issue" ]]'
  grep -Fq 'governed GitHub workflow publishes one combined report through its configured' "$posting"
  grep -Fq 'Resolve `REVIEW_PUBLICATION_MODE`' "$gate"
  grep -Fq 'A required but missing publisher' "$gate"
  grep -Fq 'Only `portable` mode posts one report per lens' "$gate"
  grep -Fq 'A configured publisher failure is not publisher absence' "$posting"
  grep -Fq 'independent review identity: unavailable' "$delivery"
  grep -Fq 'For a clean quick pass' "$posting"
  grep -Fq 'with `--lens quick`; there is no finding to preserve before repair' "$posting"
  grep -Fq 'unsupported review profile: $REVIEW_PROFILE' "$posting"
  ! grep -Fq 'FINAL_SUBMIT_REVIEW' "$posting"
  ! grep -Fq 'FINAL_SUBMIT_REVIEW' "$delivery"
  grep -Fq 'SELECTED_REVIEW_LENSES=(quick)' "$delivery"
  grep -Fq 'SELECTED_REVIEW_LENSES=(testing maintainability)' "$delivery"
  grep -Fq 'unsupported review profile: $REVIEW_PROFILE' "$delivery"
  grep -Fq 'publish the combined report through the configured reviewer' "$delivery"
  for owner in "$delivery" "$dispatch"; do
    grep -Fq -- '--profile provider-review' "$owner"
    grep -Fq 'configured reviewer' "$owner"
    grep -Fq "actual review author's login" "$owner"
    grep -Fq -- '--metadata-only' "$owner"
    grep -Fq -- '--comment-file' "$owner"
    ! grep -Fq 'FINAL_SUBMIT_REVIEW' "$owner"
  done
  grep -Fq -- '--decision comments-only' "$gate"
  grep -Fq 'pull request head changed before personal escape outcome' "$delivery"
  grep -Fq 'pr view "$PR_NUMBER"' "$delivery"
  # Escape authorization is one consolidated confirmation per attempt.
  grep -Fq '### Single escape confirmation' "$posting"
  for field in 'Repository and PR/MR number' 'Exact head SHA' \
    'no-native-mutation evidence' 'Required CI result at that head' \
    'Selected lenses and each lens result' 'The reason that the report will carry' \
    'Exact scope: this PR/MR, this head, and this attempt only'; do
    grep -Fq -- "$field" "$posting"
  done
  grep -Fq 'never split authorization, reason, and' "$posting"
  grep -Fq 'A single affirmative answer sets' "$posting"
  # The negative half of the consent contract: when it may be asked, that any
  # other answer fails closed, and when an earlier answer stops counting.
  local escape_confirmation clause
  escape_confirmation="$(
    sed -n '/^### Single escape confirmation$/,/^## Command$/p' "$posting" |
      tr -s '\n ' '  '
  )"
  for clause in \
    'only after the failure is classified `no-native-mutation`, the required CI result at the reviewed head is known, and the selected lens wave has returned' \
    'Any other answer leaves the branch fail-closed' \
    'A new head, a new attempt, or any change to a shown item needs a new confirmation' \
    'do not carry an earlier answer forward'; do
    [[ "$escape_confirmation" == *"$clause"* ]] || {
      echo "single escape confirmation lacks: $clause" >&2
      return 1
    }
  done
  for owner in "$delivery" "$gate"; do
    grep -Fq 'Single escape confirmation' "$owner"
  done

  for contract in "$posting" "$specialist" "$outcome" "$delivery"; do
    ! grep -Fq 'posts each finding the moment its lens returns' "$contract"
    ! grep -Fq 'post a compact specialist review comment after each reviewer lens returns' "$contract"
    ! grep -Fq 'posts the follow-up review comment with the same' "$contract"
  done

  # Exercise the tri-state route and record both personal-escape provider argv
  # shapes independently of provider access.
  bash -u -c '
    resolve_mode() {
      local provider="$1" publisher="$2" publisher_required="$3"
      local router_required="$4" authorized="$5" reason="$6"
      local failure_state="$7"
      local mode=portable observed=0
      if [[ "$provider" == github ]]; then
        if [[ "$publisher" == 1 ]]; then
          mode=governed
        elif [[ "$publisher_required" == 1 || "$router_required" == 1 ]]; then
          observed=1
          [[ "$observed" == 1 && "$authorized" == 1 ]] || return 69
          [[ -n "$reason" ]] || return 64
          [[ "$failure_state" == no-native-mutation ]] || return 69
          mode=personal-escape
          unset authorized
        fi
      fi
      printf "%s" "$mode"
    }
    record_argv() {
      local tag="$1" arg
      shift
      for arg in "$@"; do printf "%s\t%s\n" "$tag" "$arg"; done
    }
    has_arg() {
      awk -F "\t" -v tag="$1" -v value="$2" \
        '\''$1 == tag && $2 == value { found=1 } END { exit !found }'\'' "$3"
    }
    has_pair() {
      awk -F "\t" -v tag="$1" -v first="$2" -v second="$3" '\''
        $1 != tag { next }
        previous == first && $2 == second { found=1 }
        { previous=$2 }
        END { exit !found }
      '\'' "$4"
    }
    plan_escape_delivery() {
      local inspected_head="$1" refreshed_head="$2" expected_head="$3"
      local semantic_decision="$4" reason="$5" body="$6" record="$7"
      local native_decision=comments-only
      local -a native_submit=(--submit-review --expected-head "$expected_head")
      local -a native native_retry outcome portable
      [[ "$inspected_head" == "$expected_head" ]] || return 65
      [[ "$body" == *"$reason"* ]] || return 65
      [[ "$body" == *"independent review identity: unavailable"* ]] || return 65
      native=(env FORGE_AS=user forge-cli pr review 107 --decision "$native_decision"
        "${native_submit[@]}" "--comment=$body")
      record_argv native "${native[@]}" >>"$record"
      native_retry=("${native[@]}")
      record_argv native-retry "${native_retry[@]}" >>"$record"
      [[ "$refreshed_head" == "$expected_head" ]] || return 65
      outcome=(env FORGE_AS=user forge-cli pr review 107 --decision "$semantic_decision"
        "--comment=$body")
      record_argv outcome "${outcome[@]}" >>"$record"
      portable=(forge-cli pr review 107 --decision "$semantic_decision"
        "--comment=$body")
      record_argv portable "${portable[@]}" >>"$record"
    }

    record="$1"
    body="publisher outage; independent review identity: unavailable"
    head=215dc45f08007e4ba1a3c0498e87fa66738760b2
    [[ "$(resolve_mode github 1 1 1 1 outage no-native-mutation)" == governed ]]
    [[ "$(resolve_mode github 0 0 0 0 "" "")" == portable ]]
    ! resolve_mode github 0 1 0 0 "" "" >/dev/null
    ! resolve_mode github 0 0 1 0 "" "" >/dev/null
    [[ "$(resolve_mode github 0 1 0 1 outage no-native-mutation)" == personal-escape ]]
    ! resolve_mode github 0 1 0 1 "" no-native-mutation >/dev/null
    ! resolve_mode github 0 1 0 1 outage pending-receipt >/dev/null
    ! resolve_mode github 0 1 0 1 outage indeterminate-native-mutation >/dev/null

    : >"$record"
    plan_escape_delivery "$head" "$head" "$head" approve outage "$body" "$record"
    has_pair native --decision comments-only "$record"
    has_arg native FORGE_AS=user "$record"
    has_arg native-retry FORGE_AS=user "$record"
    has_arg native --submit-review "$record"
    has_pair native --expected-head "$head" "$record"
    has_pair outcome --decision approve "$record"
    has_arg outcome FORGE_AS=user "$record"
    ! has_arg outcome --submit-review "$record"
    ! has_arg outcome --expected-head "$record"
    ! has_arg portable FORGE_AS=user "$record"

    : >"$record"
    ! plan_escape_delivery "$head" deadbeef "$head" approve outage "$body" "$record"
    has_arg native --submit-review "$record"
    ! grep -q "^outcome	" "$record"
  ' bash "$CODE_REVIEW_ARTIFACTS_DIR/personal-escape-argv.txt"

  if sed -n '29,125p' "$REPO_ROOT/docs/source/nils-cli-surface.md" |
    grep -Eq 'is the compatibility minimum|remains the compatibility minimum|minimum stays where it is'; then
    echo 'runtime-smoke code-review: historical nils entries claim a current compatibility minimum' >&2
    return 1
  fi
}

init_diff_fixture() {
  local tree commit

  rm -rf "$CODE_REVIEW_WORKSPACE"
  mkdir -p "$CODE_REVIEW_WORKSPACE"
  cp -R "$SCRIPT_DIR/workspaces/basic-repo/." "$CODE_REVIEW_WORKSPACE"
  git -C "$CODE_REVIEW_WORKSPACE" init -q
  git -C "$CODE_REVIEW_WORKSPACE" config user.email runtime-smoke@example.invalid
  git -C "$CODE_REVIEW_WORKSPACE" config user.name "Runtime Smoke"
  mkdir -p "$CODE_REVIEW_WORKSPACE/src" "$CODE_REVIEW_WORKSPACE/tests"
  printf 'def handler():\n    return {"ok": True}\n' >"$CODE_REVIEW_WORKSPACE/src/api.py"
  printf 'def test_handler():\n    assert True\n' >"$CODE_REVIEW_WORKSPACE/tests/test_api.py"
  git -C "$CODE_REVIEW_WORKSPACE" add .
  tree="$(git -C "$CODE_REVIEW_WORKSPACE" write-tree)"
  commit="$(printf 'runtime smoke code review base\n' | git -C "$CODE_REVIEW_WORKSPACE" commit-tree "$tree")"
  git -C "$CODE_REVIEW_WORKSPACE" update-ref refs/heads/main "$commit"
  git -C "$CODE_REVIEW_WORKSPACE" symbolic-ref HEAD refs/heads/main
  printf '\n\ndef new_handler():\n    return {"ok": False}\n' >>"$CODE_REVIEW_WORKSPACE/src/api.py"
}

write_findings() {
  local findings="$1"

  cat >"$findings" <<'JSONL'
{"severity":"HIGH","confidence":0.82,"path":"src/api.py","line":1,"category":"api-contract","summary":"Runtime smoke finding.","evidence":"Fixture evidence anchors the changed API file.","recommendation":"Keep the fixture stable.","specialist":"api-contract","test_suggestion":"Keep a focused smoke test.","actionable":true}
{"severity":"MEDIUM","confidence":0.78,"path":"tests/test_api.py","category":"testing","summary":"Runtime smoke file finding.","evidence":"Fixture evidence anchors a file-level test concern.","recommendation":"Keep the file-level fixture stable.","specialist":"testing","test_suggestion":"Keep a file-level smoke test.","actionable":true}
{"severity":"LOW","confidence":0.91,"path":"README.md","category":"testing","summary":"Runtime smoke report-only finding.","evidence":"Fixture evidence anchors a non-actionable informational note.","recommendation":"Keep this finding in the report without opening a thread.","specialist":"testing","fingerprint":"runtime-smoke-report-only-finding","test_suggestion":"Keep the actionability routing assertion.","actionable":false}
JSONL
}

run_recording_publisher_probe() {
  local report="$1"
  local threads="$2"
  local recorder="$CODE_REVIEW_ARTIFACTS_DIR/recording-forge-review-publish"
  local calls="$CODE_REVIEW_ARTIFACTS_DIR/recorded-publication"
  local expected_head='0123456789abcdef0123456789abcdef01234567'

  mkdir -p "$calls"
  cat >"$recorder" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
: "${RECORD_CALLS:?}"
repo=''
pr=''
decision=''
head=''
comment_file=''
thread_file=''
lens=''
submit=0
while (($#)); do
  case "$1" in
    --provider|--format) shift 2 ;;
    --repo) repo="$2"; shift 2 ;;
    --decision) decision="$2"; shift 2 ;;
    --expected-head) head="$2"; shift 2 ;;
    --comment-file) comment_file="$2"; shift 2 ;;
    --thread-file) thread_file="$2"; shift 2 ;;
    --lens) lens="$2"; shift 2 ;;
    --submit-review) submit=1; shift ;;
    pr)
      [[ "${2:-}" == review-publish && "${3:-}" =~ ^[0-9]+$ ]]
      pr="$3"
      shift 3
      ;;
    *) echo "recording publisher: unsupported argument $1" >&2; exit 64 ;;
  esac
done
[[ -n "$repo" && -n "$pr" && -n "$decision" && -n "$head" && -s "$comment_file" && -s "$thread_file" && -n "$lens" && "$submit" == 1 ]]
native_url="https://github.com/$repo/pull/$pr#pullrequestreview-1"
native_author='sympoies-agent-runtime-reviewer[bot]'
printf '%s\n' --repo "$repo" pr review "$pr" --decision "$decision" \
  --expected-head "$head" --comment-file "$comment_file" \
  --thread-file "$thread_file" --submit-review >"$RECORD_CALLS/app.argv"
printf '%s\n' --repo "$repo" pr review "$pr" --decision "$decision" \
  --metadata-only --expected-head "$head" --native-review-url "$native_url" \
  --native-review-author "$native_author" --lens "$lens" >"$RECORD_CALLS/personal.argv"
SH
  chmod 700 "$recorder"
  RECORD_CALLS="$calls" "$recorder" \
    --provider github --repo sympoies/agent-runtime-kit \
    pr review-publish 123 --decision comments-only --submit-review \
    --expected-head "$expected_head" --comment-file "$report" \
    --thread-file "$threads" --lens api-contract --format json

  [[ "$(grep -Fxc -- '--comment-file' "$calls/app.argv")" == 1 ]]
  [[ "$(grep -Fxc -- '--thread-file' "$calls/app.argv")" == 1 ]]
  grep -Fxq -- "$report" "$calls/app.argv"
  grep -Fxq -- "$threads" "$calls/app.argv"
  grep -Fxq -- "$expected_head" "$calls/app.argv"
  grep -Fxq -- '--metadata-only' "$calls/personal.argv"
  grep -Fxq -- "$expected_head" "$calls/personal.argv"
  grep -Fxq -- 'https://github.com/sympoies/agent-runtime-kit/pull/123#pullrequestreview-1' "$calls/personal.argv"
  grep -Fxq -- 'sympoies-agent-runtime-reviewer[bot]' "$calls/personal.argv"
  ! grep -Fxq -- '--comment-file' "$calls/personal.argv"
  ! grep -Fxq -- '--thread-file' "$calls/personal.argv"
}

run_quick_pass_probe() {
  local scope_out="$CODE_REVIEW_ARTIFACTS_DIR/quick-pass-scope.json"
  require_code_review_bin review-specialists || return 1
  init_diff_fixture

  review-specialists scope \
    --repo "$CODE_REVIEW_WORKSPACE" \
    --base main \
    --format json >"$scope_out" 2>&1

  grep -q '"schema_version": "cli.review-specialists.scope.v1"' "$scope_out"
  grep -q '"suggested_specialists"' "$scope_out"
}

run_focused_lens_probe() {
  local scope_out="$CODE_REVIEW_ARTIFACTS_DIR/focused-lens-scope.json"
  require_code_review_bin review-specialists || return 1
  init_diff_fixture

  review-specialists scope \
    --repo "$CODE_REVIEW_WORKSPACE" \
    --base main \
    --testing \
    --api-contract \
    --format json >"$scope_out" 2>&1

  grep -q '"schema_version": "cli.review-specialists.scope.v1"' "$scope_out"
  grep -q '"forced_specialists"' "$scope_out"
  grep -q '"testing"' "$scope_out"
  grep -q '"api-contract"' "$scope_out"
}

run_pre_merge_gate_probe() {
  local scope_out="$CODE_REVIEW_ARTIFACTS_DIR/pre-merge-gate-scope.json"
  require_code_review_bin review-specialists || return 1
  init_diff_fixture

  review-specialists scope \
    --repo "$CODE_REVIEW_WORKSPACE" \
    --base main \
    --testing \
    --maintainability \
    --format json >"$scope_out" 2>&1

  grep -q '"schema_version": "cli.review-specialists.scope.v1"' "$scope_out"
  grep -q '"forced_specialists"' "$scope_out"
  grep -q '"testing"' "$scope_out"
  grep -q '"maintainability"' "$scope_out"
}

run_cli_command_contract_policy_probe() {
  local gate_body="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/DELIVERY_SPECIALIST_REVIEW_GATE.md"
  local api_reviewer="$REPO_ROOT/core/agents/code-review/reviewer-api-contract/AGENT.md.tera"
  local api_fallback="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/specialists/api-contract.md"
  local gate_section
  local reviewer_path

  gate_section="$(awk '
    found && /^## / { exit }
    /^## CLI Command-Block Contract Check$/ { found = 1 }
    found { print }
  ' "$gate_body")"

  grep -Fq 'core/skills/{dispatch,pr}/deliver-*/SKILL.md.tera' <<<"$gate_section"
  grep -Fq 'Force the `api-contract` lens' <<<"$gate_section"
  grep -Fq 'pinned nils-cli surface' <<<"$gate_section"
  grep -Fq 'Check every invocation' <<<"$gate_section"
  grep -Fq '`--dry-run --format json`' <<<"$gate_section"
  grep -Fq 'require `ok=true`' <<<"$gate_section"
  grep -Fq 'plan-bearing field' <<<"$gate_section"
  grep -Fq '`data.plan`' <<<"$gate_section"
  grep -Fq '`data.plan_steps[].plan`' <<<"$gate_section"
  grep -Fq '`guard_plan`' <<<"$gate_section"
  grep -Fq '`issue_plan`' <<<"$gate_section"
  grep -Fq 'read output' <<<"$gate_section"
  grep -Fq 'downstream JSON fields' <<<"$gate_section"
  grep -Fq 'comments-aware fetch' <<<"$gate_section"
  grep -Fq '`forge-cli issue view --with-comments`' <<<"$gate_section"
  grep -Fq 'evidence blocks a passing review outcome.' <<<"$gate_section"
  for reviewer_path in "$api_reviewer" "$api_fallback"; do
    grep -Fq 'CLI command syntax, flags, subcommands, and machine-readable output fields' "$reviewer_path"
    grep -Fq 'non-mutating dry-runs' "$reviewer_path"
  done
}

run_follow_up_probe() {
  local scope_out="$CODE_REVIEW_ARTIFACTS_DIR/follow-up-scope.json"
  local findings="$CODE_REVIEW_ARTIFACTS_DIR/follow-up-findings.jsonl"
  local validate_out="$CODE_REVIEW_ARTIFACTS_DIR/follow-up-validate.json"
  require_code_review_bin review-specialists || return 1
  init_diff_fixture
  write_findings "$findings"

  review-specialists scope \
    --repo "$CODE_REVIEW_WORKSPACE" \
    --base main \
    --testing \
    --maintainability \
    --format json >"$scope_out" 2>&1
  review-specialists validate \
    --input "$findings" \
    --repo "$CODE_REVIEW_WORKSPACE" \
    --validate-paths \
    --validate-lines \
    --format json >"$validate_out" 2>&1

  grep -q '"schema_version": "cli.review-specialists.scope.v1"' "$scope_out"
  grep -q '"schema_version": "cli.review-specialists.validate.v1"' "$validate_out"
}

run_code_review_specialists_probe() {
  local scope_out="$CODE_REVIEW_ARTIFACTS_DIR/scope.json"
  local findings="$CODE_REVIEW_ARTIFACTS_DIR/findings.jsonl"
  local validate_out="$CODE_REVIEW_ARTIFACTS_DIR/validate.json"
  local merge_out="$CODE_REVIEW_ARTIFACTS_DIR/merge.json"
  local summary_out="$CODE_REVIEW_ARTIFACTS_DIR/specialist-review.md"
  local render_out="$CODE_REVIEW_ARTIFACTS_DIR/render.json"
  local rendered_report="$CODE_REVIEW_ARTIFACTS_DIR/rendered-report.md"
  local bundle_out="$CODE_REVIEW_ARTIFACTS_DIR/provider-bundle.json"
  local bundle_dir="$CODE_REVIEW_ARTIFACTS_DIR/provider-bundle"
  local provider_report="$bundle_dir/provider-review.md"
  local provider_threads="$bundle_dir/review-threads.json"
  require_code_review_bin review-specialists || return 1
  init_diff_fixture
  write_findings "$findings"

  review-specialists scope \
    --repo "$CODE_REVIEW_WORKSPACE" \
    --base main \
    --format json >"$scope_out" 2>&1
  review-specialists validate \
    --input "$findings" \
    --repo "$CODE_REVIEW_WORKSPACE" \
    --validate-paths \
    --validate-lines \
    --format json >"$validate_out" 2>&1
  review-specialists merge \
    --input "$findings" \
    --summary-out "$summary_out" \
    --format json >"$merge_out" 2>&1
  review-specialists render \
    --profile report \
    --input "$merge_out" \
    --out "$rendered_report" \
    --format json >"$render_out" 2>&1
  review-specialists bundle \
    --input "$findings" \
    --out-dir "$bundle_dir" \
    --profile provider-review \
    --repo sympoies/agent-runtime-kit \
    --ref runtime-smoke \
    --reviewable 'PR #123' \
    --lens api-contract \
    --lens-verdict findings \
    --scope 'runtime smoke provider review contract' \
    --evidence-reviewed 'deterministic fixture' \
    --format json >"$bundle_out" 2>&1

  grep -q '"schema_version": "cli.review-specialists.scope.v1"' "$scope_out"
  grep -q '"schema_version": "cli.review-specialists.validate.v1"' "$validate_out"
  grep -q '"schema_version": "cli.review-specialists.merge.v1"' "$merge_out"
  grep -q '"schema_version": "cli.review-specialists.render.v1"' "$render_out"
  grep -q 'Runtime smoke finding' "$summary_out"
  grep -q 'Specialist Review Report' "$rendered_report"
  grep -q '"profile": "provider-review"' "$bundle_out"
  # The bound metadata must reach the rendered body, not just the command line.
  # Without these, a renderer that drops the header rows stays green while the
  # published review reads "Reviewable: not provided" / "Lens: unspecified".
  grep -Fq -- '- Reviewable: PR #123' "$provider_report"
  grep -Fq -- '- Lens: api-contract' "$provider_report"
  grep -Fq -- '- Lens verdict: findings' "$provider_report"
  grep -Fq -- '- Scope: runtime smoke provider review contract' "$provider_report"
  grep -Fq -- '- Evidence reviewed: deterministic fixture' "$provider_report"
  grep -Fq '<!-- agent-kit:specialist-review-report:v1 -->' "$provider_report"
  grep -Fq '| Finding | Severity | Confidence | Evidence | Recommendation |' "$provider_report"
  grep -Fq 'Runtime smoke finding.' "$provider_report"
  grep -Fq 'Runtime smoke file finding.' "$provider_report"
  grep -Fq 'Runtime smoke report-only finding.' "$provider_report"
  jq -e 'length == 2
    and .[0].path == "src/api.py" and .[0].line == 1
    and .[1].path == "tests/test_api.py" and (.[1] | has("line") | not)' \
    "$provider_threads" >/dev/null
  jq -e 'tostring
    | (contains("runtime-smoke-report-only-finding")
      or contains("README.md")
      or contains("Runtime smoke report-only finding.")
      or contains("Fixture evidence anchors a non-actionable informational note.")
      or contains("Keep this finding in the report without opening a thread."))
    | not' \
    "$provider_threads" >/dev/null
  run_recording_publisher_probe "$provider_report" "$provider_threads"
}

run_code_review_outcome_routing_probe() {
  local skill="$REPO_ROOT/core/skills/code-review/code-review-specialists/SKILL.md.tera"
  local delivery_gate="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/DELIVERY_SPECIALIST_REVIEW_GATE.md"

  grep -Fq '# Code Review' "$skill"
  grep -Fq '## Mode Selection' "$skill"
  grep -Fq '**Quick**' "$skill"
  grep -Fq '**Focused**' "$skill"
  grep -Fq '**Specialist**' "$skill"
  grep -Fq '**Follow-up**' "$skill"
  grep -Fq '**Pre-merge**' "$skill"
  grep -Fq 'The caller requests the review outcome; the workflow selects context and depth.' "$skill"
  grep -Fq 'must dispatch the selected reviewers' "$skill"
  grep -Fq 'Pre-merge is a delivery context, not a review depth.' "$skill"
  grep -Fq '**Quick pre-merge**' "$skill"
  grep -Fq 'A `pass` verdict is' "$skill"
  grep -Fq 'terminal review evidence for the current head' "$skill"
  grep -Fq 'A verdict of `escalate` routes to the full pre-merge' "$skill"
  grep -Fq '## Quick Pre-Merge Profile' "$delivery_gate"
  grep -Fq '## Full Pre-Merge Profile' "$delivery_gate"
  grep -Fq 'not `program/dispatch` delivery' "$delivery_gate"
  grep -Fq 'either `suggested_specialists` or `forced_specialists`' "$delivery_gate"

  rendered_contract_assert_skill code-review code-review-specialists
  rendered_contract_assert_all_contain code-review code-review-specialists '# Code Review'
  rendered_contract_assert_all_contain code-review code-review-specialists '## Mode Selection'
  rendered_contract_assert_all_contain code-review code-review-specialists '**Quick pre-merge**'
  rendered_contract_assert_all_contain code-review code-review-specialists 'Pre-merge is a delivery context, not a review depth.'
  rendered_contract_assert_product_contains code-review code-review-specialists codex '`multi_agent_v1.spawn_agent`'
  rendered_contract_assert_product_omits code-review code-review-specialists codex '`delegate_task`'
  rendered_contract_assert_product_contains code-review code-review-specialists claude '`~/.claude/agents/reviewer-<lens>.md`'
  rendered_contract_assert_product_omits code-review code-review-specialists claude '`delegate_task`'
  rendered_contract_assert_product_contains code-review code-review-specialists hermes '`delegate_task`'
  rendered_contract_assert_product_contains code-review code-review-specialists hermes 'generic read-only task for each selected lens'
  rendered_contract_assert_product_omits code-review code-review-specialists hermes 'managed reviewer'
  rendered_contract_assert_product_omits code-review code-review-specialists hermes '`reviewer-testing`'
  rendered_contract_assert_product_omits code-review code-review-specialists hermes '`multi_agent_v1.spawn_agent`'
}

run_unassigned_delivery_command_regression() {
  # #219 changes review ownership only. Keep every existing copyable Bash
  # invocation byte-identical on the unassigned path, including provider argv,
  # ledger ordering/CAS and publication modes; prose cannot satisfy this check.
  # #283 accepted exactly one command-block change: the policy-grant provenance
  # check below. #509 accepted bash 3.2 empty-array guards (3 guarded
  # expansions in the hashed deliver-pr bodies; the 9 other guarded sites live
  # in the contract and comment references this hash does not cover);
  # everything else must still hash to the #219 value without it.
  python3 - "$REPO_ROOT" <<'PYCODE'
import hashlib
from pathlib import Path
import re
import sys

root = Path(sys.argv[1])
paths = [root / "core/skills/pr/deliver-pr/SKILL.md.tera"]
paths += [root / "build" / product / "plugins/pr/skills/deliver-pr/SKILL.md"
          for product in ("codex", "claude", "hermes")]
expected = "be91919734446673cc8ced3c770fc5cb83e0ef6d471f471ad3cd0fdda9b41bca"
expected_without_accepted = "b651a1c8101dabb0d7218f4d9451034563aebb82153528b43528657b4dea8e26"
accepted = """  if [ "${REVIEW_ESCAPE_AUTHORIZATION_SOURCE:-}" = policy-grant ]; then
    printf '%s\\n' "$EXPECTED_REVIEW_BODY" |
      grep -Fq -- "escape authorization: policy grant $REVIEW_ESCAPE_GRANT_ID ($REVIEW_ESCAPE_GRANT_POLICY)" || {
        echo "personal escape outcome lacks its policy grant provenance" >&2
        exit 65
      }
  fi
"""
for path in paths:
    blocks = [block for block in re.findall(r"```bash\n(.*?)\n```", path.read_text(), re.S)
              if not block.startswith("# Designated-review route only.")]
    joined = "\n".join(blocks)
    if joined.count(accepted) != 1:
        raise SystemExit("accepted policy-grant command block missing or repeated: " + str(path.relative_to(root)))
    actual = hashlib.sha256(joined.encode()).hexdigest()
    without = hashlib.sha256(joined.replace(accepted, "", 1).encode()).hexdigest()
    if actual != expected or without != expected_without_accepted:
        raise SystemExit("unassigned delivery command contract changed: " + str(path.relative_to(root)))
PYCODE
}

run_designated_review_route_probe() {
  python3 "$REPO_ROOT/tests/runtime-smoke/cases/code-review/designated-route.py" \
    "$REPO_ROOT" "$CODE_REVIEW_ARTIFACTS_DIR/designated-route"
}

run_designated_review_contract_probe() {
  local policy="$REPO_ROOT/core/policies/session-coordination.md"
  local delegation="$REPO_ROOT/core/policies/code-review-delegation-codex.md"
  local convergence="$REPO_ROOT/core/policies/review-thread-convergence.md"
  local delivery="$REPO_ROOT/core/skills/pr/deliver-pr/SKILL.md.tera"
  local skill="$REPO_ROOT/core/skills/code-review/code-review-specialists/SKILL.md.tera"
  local gate="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/DELIVERY_SPECIALIST_REVIEW_GATE.md"
  local posting="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/REVIEW_OUTCOME_POSTING_CONTRACT.md"
  local owner

  for owner in "$policy" "$delegation" "$convergence" "$delivery" "$skill" "$gate" "$posting"; do
    grep -Fq 'designated reviewer' "$owner" || return 1
  done
  local handoff="$REPO_ROOT/core/skills/pr/deliver-pr/references/DESIGNATED_REVIEW_HANDOFF.md"
  for owner in "$delivery" "$handoff"; do
    if grep -Eq 'review-handoff return|Retry/return|repair/return' "$owner"; then
      echo "retired designated-review return terminology" >&2
      return 1
    fi
  done
  grep -Fq 'AGENT_REVIEWER_SESSION' "$policy" || return 1
  grep -Fq 'exactly one ledger and publication writer per PR head' "$policy" || return 1
  grep -Fq 'awaiting designated review' "$delivery" || return 1
  grep -Fq 'mailbox verdict alone' "$gate" || return 1
  grep -Fq 'test-first evidence' "$policy" || return 1
  grep -Fq 'base SHA' "$policy" || return 1
  grep -Fq 'ledger tip' "$policy" || return 1
  grep -Fq 'before a repair is pushed' "$policy" || return 1
  grep -Fq 'coordinator' "$policy" || return 1
  grep -Fq 'correlated `completed` or `failed`' "$policy" || return 1
  rendered_contract_assert_reference pr deliver-pr references/DESIGNATED_REVIEW_HANDOFF.md
  rendered_contract_assert_all_contain pr deliver-pr 'awaiting designated review'
  rendered_contract_assert_all_contain code-review code-review-specialists 'designated reviewer'
}

run_review_convergence_contract_probe() {
  local home_policy="$REPO_ROOT/AGENT_HOME.md"
  local skill="$REPO_ROOT/core/skills/code-review/code-review-specialists/SKILL.md.tera"
  local gate="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/DELIVERY_SPECIALIST_REVIEW_GATE.md"
  local contract="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/SPECIALIST_REVIEW_CONTRACT.md"
  local convergence="$REPO_ROOT/core/policies/review-thread-convergence.md"
  local quick="$REPO_ROOT/core/agents/code-review/reviewer-quick/AGENT.md.tera"
  local deliver="$REPO_ROOT/core/skills/pr/deliver-pr/SKILL.md.tera"
  local dispatch="$REPO_ROOT/core/skills/dispatch/deliver-dispatch-plan/SKILL.md.tera"

  grep -Fq 'possible improvement is not incompleteness' "$home_policy"
  grep -Fq 'Each discovery generation has at most one broad review.' "$convergence"
  grep -Fq 'new discovery generation' "$convergence"
  grep -Fq 'closed-set closure review' "$skill"
  grep -Fq 'Evidence alone does not make a concern blocking.' "$contract"
  grep -Fq 'smallest sufficient local repair' "$contract"
  grep -Fq 'Low and informational observations never block delivery.' "$gate"
  grep -Fq 'Raw diff size alone never activates red-team.' "$gate"
  grep -Fq 'Do not list skipped areas for completeness.' "$quick"
  grep -Fq 'closed-set closure' "$deliver"
  grep -Fq 'finite unresolved admitted finding set' "$deliver"
  grep -Fq 'every actionable current-head summary under the' "$deliver"
  grep -Fq 'the new evidence under the closed-set admission rule' "$deliver"
  grep -Fq 'the new current-head evidence under the closed-set admission' "$deliver"
  grep -Fq 'review-loop ledger' "$dispatch"
  grep -Fq 'typed failure routes to the matching read/disposition path' "$dispatch"
  grep -Fq 'Admitted genuine defect' "$convergence"
  grep -Fq 'do not extend the current repair loop' "$convergence"

  if grep -Fq 'Treat evidence-backed quick or specialist findings as blocking before merge.' "$gate"; then
    return 1
  fi
  if grep -Fq 'Repeat review and repair until no concrete unresolved findings remain' "$gate"; then
    return 1
  fi
  if grep -Fq 'otherwise switch to full.' "$deliver"; then
    return 1
  fi
  if grep -Fq 'disposition the new current-head evidence, refresh' "$deliver"; then
    return 1
  fi
}

# Print every fenced block in one Markdown file that contains a
# `--profile provider-review` invocation, so assertions can target the copyable
# command instead of prose that merely mentions the same flags.
provider_review_command_block() {
  awk '
    /^```/ {
      if (in_block) {
        if (buf ~ /--profile provider-review/) printf "%s", buf
        in_block = 0
        buf = ""
      } else {
        in_block = 1
        buf = ""
      }
      next
    }
    in_block { buf = buf $0 "\n" }
  ' "$1"
}

run_provider_review_metadata_contract_probe() {
  local skill="$REPO_ROOT/core/skills/code-review/code-review-specialists/SKILL.md.tera"
  local posting="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/REVIEW_OUTCOME_POSTING_CONTRACT.md"
  local delivery="$REPO_ROOT/core/skills/pr/deliver-pr/SKILL.md.tera"
  local dispatch="$REPO_ROOT/core/skills/dispatch/deliver-dispatch-plan/SKILL.md.tera"
  local flag owner block

  # A copyable `--profile provider-review` command must carry every metadata
  # flag the provider body renders. Omitting one publishes a placeholder
  # header ("Reviewable: not provided", "Lens: unspecified") into a real review.
  #
  # Assert against the fenced command block, never the whole file: both of these
  # files also describe the flags in prose, and a whole-file grep is satisfied by
  # that prose while the command it guards silently loses the flag.
  for owner in "$skill" "$posting"; do
    block="$(provider_review_command_block "$owner")"
    [ -n "$block" ] || return 1
    for flag in --mode --repo --ref --reviewable --lens-verdict --scope --evidence-reviewed; do
      printf '%s' "$block" | grep -Fq -- "$flag" || return 1
    done
    # `--lens` needs a delimiter or `--lens-verdict` satisfies it.
    printf '%s' "$block" | grep -Eq -- '--lens[[:space:]]' || return 1
  done

  # The prose owners must name the same requirement, so a reader who never
  # opens the reference contract still passes the metadata through. These are
  # narrative, not copyable commands, so a whole-file grep is the right scope.
  for owner in "$delivery" "$dispatch"; do
    grep -Fq -- '--reviewable' "$owner" || return 1
    grep -Fq -- '--lens-verdict' "$owner" || return 1
    grep -Fq -- '--scope' "$owner" || return 1
    grep -Fq -- '--evidence-reviewed' "$owner" || return 1
  done

  # `--evidence-reviewed` reaches a public review body, so an absolute local
  # path or `$HOME` prefix is never an acceptable evidence identifier.
  grep -Fq 'never an absolute local path' "$skill" || return 1
  grep -Fq 'never an absolute local path' "$posting" || return 1

  # Consume the actual hand-written example through its released owner. Golden
  # parity alone can reproduce a template that the publication guard rejects.
  require_code_review_bin forge-cli || return 1
  local specialist="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/SPECIALIST_REVIEW_COMMENT.md"
  local example="$CODE_REVIEW_ARTIFACTS_DIR/specialist-template-example.md"
  python3 - "$specialist" "$example" <<'PY'
import re
import sys
from pathlib import Path

source = Path(sys.argv[1]).read_text(encoding="utf-8")
example = re.search(r"```markdown\n(.*?)\n```", source, re.S)
if example is None:
    raise SystemExit("specialist comment has no Markdown example")
body = example.group(1).replace(
    "pass | findings | blocked | follow-up-pass", "findings"
)
Path(sys.argv[2]).write_text(body + "\n", encoding="utf-8")
PY
  forge-cli --provider local --repo local:specialist-template --format json \
    pr review validate --specialist-report --comment-file "$example" \
    >"$CODE_REVIEW_ARTIFACTS_DIR/specialist-template-validation.json"
  grep -Fq -- '--specialist-report' "$skill" || return 1
}

failures=0
run_personal_escape_policy_grant_probe() {
  local posting="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/REVIEW_OUTCOME_POSTING_CONTRACT.md"
  local delivery="$REPO_ROOT/core/skills/pr/deliver-pr/SKILL.md.tera"
  local gate="$REPO_ROOT/core/skills/code-review/code-review-specialists/references/DELIVERY_SPECIALIST_REVIEW_GATE.md"
  local probe_dir="$TMP_ROOT/personal-escape-policy-grant"
  local helper="$probe_dir/request-policy-escape-grant.sh"
  local fake_bin="$probe_dir/bin"

  grep -Fq '### Policy grant authorization' "$posting"
  grep -Fq 'forge-review-escape-grant.v1' "$posting"
  grep -Fq 'escape authorization: policy grant' "$posting"
  grep -Fq 'escape authorization: policy grant' "$delivery"
  grep -Fq 'Policy grant authorization' "$delivery"
  grep -Fq 'Policy grant authorization' "$gate"

  # Execute the contract's own helper, not a copy, against a fake issuer.
  mkdir -p "$fake_bin"
  awk '/^request_policy_escape_grant\(\) \{$/ { on=1 } on { print } on && /^\}$/ { exit }' \
    "$posting" >"$helper"
  grep -Fq 'forge-review-escape-grant issue' "$helper"
  cat >"$fake_bin/forge-review-escape-grant" <<'FAKE'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >>"$FAKE_GRANT_CALLS"
attempt='' head='' repo='' pr=''
while (($#)); do
  case "$1" in
    --attempt) attempt="$2"; shift 2 ;;
    --expected-head) head="$2"; shift 2 ;;
    --repo) repo="$2"; shift 2 ;;
    --pr) pr="$2"; shift 2 ;;
    *) shift ;;
  esac
done
expires=2999-01-01T00:00:00Z decision=granted schema=forge-review-escape-grant.v1
case "$FAKE_GRANT_MODE" in
  granted) ;;
  exit-refused) exit 77 ;;
  refused) decision=refused ;;
  expired) expires=2000-01-01T00:00:00Z ;;
  wrong-head) head=0000000000000000000000000000000000000000 ;;
  wrong-repo) repo=other/repo ;;
  wrong-pr) pr=999 ;;
  replayed-attempt) attempt=replayed-attempt-id ;;
  wrong-schema) schema=forge-review-escape-grant.v0 ;;
esac
jq -cn --arg schema "$schema" --arg decision "$decision" --arg repo "$repo" \
  --argjson pr "$pr" --arg head "$head" --arg attempt "$attempt" \
  --arg expires "$expires" '{
    schema_version: $schema, ok: true,
    data: {decision: $decision, grant_id: "grant-0123456789",
      policy_id: "principal-a", policy_revision: "3", provider: "github",
      repo: $repo, pr: $pr, head: $head, attempt: $attempt,
      issued_at: "2026-01-01T00:00:00Z", expires_at: $expires}}'
FAKE
  chmod +x "$fake_bin/forge-review-escape-grant"

  # Assertions are fatal: errexit stays on, and expected failures are captured
  # with `|| status=$?`.
  PATH="$fake_bin:$PATH" FAKE_GRANT_CALLS="$probe_dir/calls" \
    bash -u -c '
    set -eo pipefail
    . "$1"
    # Only inputs are set here; outputs carry over between calls exactly as in
    # one workflow shell, so a stale grant must be cleared by the helper.
    run_case() {
      local mode="$1" failure_state="$2"
      FAKE_GRANT_MODE="$mode"
      export FAKE_GRANT_MODE
      PROVIDER=github OWNER_REPO=acme/widget PR_NUMBER=107
      EXPECTED_REVIEW_HEAD=215dc45f08007e4ba1a3c0498e87fa66738760b2
      REVIEW_PUBLISHER_FAILURE_STATE="$failure_state"
      REVIEW_PERSONAL_ESCAPE_REASON="publisher refused the author session"
      REVIEW_LENS_ARGS=(--lens testing --lens maintainability)
      request_policy_escape_grant
    }
    expect_cleared() {
      [[ "$REVIEW_PERSONAL_ESCAPE_AUTHORIZED" == 0 ]]
      [[ "$REVIEW_ESCAPE_AUTHORIZATION_SOURCE" == maintainer-confirmation ]]
      [[ -z "$REVIEW_ESCAPE_GRANT_ID" && -z "$REVIEW_ESCAPE_GRANT_POLICY" ]]
    }
    : >"$FAKE_GRANT_CALLS"
    run_case granted no-native-mutation
    [[ "$REVIEW_PERSONAL_ESCAPE_AUTHORIZED" == 1 ]]
    [[ "$REVIEW_ESCAPE_AUTHORIZATION_SOURCE" == policy-grant ]]
    [[ "$REVIEW_ESCAPE_GRANT_ID" == grant-0123456789 ]]
    [[ "$REVIEW_ESCAPE_GRANT_POLICY" == "principal-a revision 3" ]]
    run_case granted no-native-mutation
    # Every request carries a fresh attempt id bound to this PR and head.
    [[ "$(grep -c -- "--expected-head 215dc45f08007e4ba1a3c0498e87fa66738760b2" "$FAKE_GRANT_CALLS")" == 2 ]]
    attempts="$(grep -o -- "--attempt [0-9a-f]*" "$FAKE_GRANT_CALLS" | sort -u | wc -l)"
    [[ "$attempts" -eq 2 ]]
    grep -Fq -- "--lens testing --lens maintainability" "$FAKE_GRANT_CALLS"

    # A grant never survives a later request: each refusal follows a fresh
    # grant in the same shell and must leave no authorization behind.
    for mode in exit-refused refused expired wrong-head wrong-repo wrong-pr \
      replayed-attempt wrong-schema; do
      run_case granted no-native-mutation
      [[ "$REVIEW_PERSONAL_ESCAPE_AUTHORIZED" == 1 ]]
      status=0
      run_case "$mode" no-native-mutation || status=$?
      [[ "$status" == 1 ]] || { echo "policy grant accepted: $mode" >&2; exit 1; }
      expect_cleared
    done

    # Pending and indeterminate failures never reach the issuer and also clear
    # an earlier grant.
    for failure_state in pending-receipt indeterminate-native-mutation; do
      run_case granted no-native-mutation
      : >"$FAKE_GRANT_CALLS"
      status=0
      run_case granted "$failure_state" || status=$?
      [[ "$status" == 69 ]]
      expect_cleared
      [[ ! -s "$FAKE_GRANT_CALLS" ]]
    done

    # A missing issuer falls back to the single confirmation, again clearing
    # an earlier grant.
    run_case granted no-native-mutation
    PATH=/usr/bin:/bin
    status=0
    run_case granted no-native-mutation || status=$?
    [[ "$status" == 1 ]]
    expect_cleared
  ' bash "$helper"

  # The native comments-only report is the first provider write: provenance is
  # checked before it. Run the contract's own block against a fake provider.
  local native_block="$probe_dir/native-escape-block.sh"
  python3 - "$posting" "$native_block" <<'PYCODE'
import re
import sys
from pathlib import Path

text = Path(sys.argv[1]).read_text()
anchor = text.index("In `personal-escape` mode, publish the merged report")
block = re.search(r"```bash\n(.*?)\n```", text[anchor:], re.S).group(1)
assert "--submit-review" in block and "forge-cli" in block
Path(sys.argv[2]).write_text(block + "\n")
PYCODE
  cat >"$fake_bin/forge-cli" <<'FAKE'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$FAKE_PROVIDER_CALLS"
FAKE
  chmod +x "$fake_bin/forge-cli"
  PATH="$fake_bin:$PATH" FAKE_PROVIDER_CALLS="$probe_dir/provider-calls" \
    bash -u -c '
    set -eo pipefail
    block="$1" dir="$2"
    publish() {
      local body="$1" source="$2"
      : >"$FAKE_PROVIDER_CALLS"
      printf "%s\n" "$body" >"$dir/report.md"
      (
        REVIEW_PUBLICATION_MODE=personal-escape PR_NUMBER=107 OWNER_REPO=acme/widget
        EXPECTED_REVIEW_HEAD=215dc45f08007e4ba1a3c0498e87fa66738760b2
        THREAD_FILE_ARGS=() REVIEW_LENS_ARGS=(--lens testing)
        REVIEW_COMMENT_FILE="$dir/report.md"
        REVIEW_PERSONAL_ESCAPE_REASON="publisher refused the author session"
        REVIEW_ESCAPE_AUTHORIZATION_SOURCE="$source"
        REVIEW_ESCAPE_GRANT_ID=grant-0123456789
        REVIEW_ESCAPE_GRANT_POLICY="principal-a revision 3"
        . "$block"
      )
    }
    base="publisher refused the author session; independent review identity: unavailable"
    grant_line="escape authorization: policy grant grant-0123456789 (principal-a revision 3)"
    for case in "missing-grant|$base|policy-grant" "missing-reason|independent review identity: unavailable|maintainer-confirmation" \
      "missing-identity|publisher refused the author session|maintainer-confirmation"; do
      IFS="|" read -r label body source <<<"$case"
      status=0
      publish "$body" "$source" 2>/dev/null || status=$?
      [[ "$status" == 65 ]] || { echo "native escape write without provenance: $label" >&2; exit 1; }
      [[ ! -s "$FAKE_PROVIDER_CALLS" ]] || { echo "provider written before provenance: $label" >&2; exit 1; }
    done
    publish "$base
$grant_line" policy-grant
    grep -Fq -- "--submit-review" "$FAKE_PROVIDER_CALLS"
    publish "$base" maintainer-confirmation
    grep -Fq -- "--decision comments-only" "$FAKE_PROVIDER_CALLS"
  ' bash "$native_block" "$probe_dir"
}

record_case "code-review.unassigned-delivery.commands" "unassigned delivery Bash invocations remain byte-identical across products" run_unassigned_delivery_command_regression
record_case "code-review.designated-review.route" "designated route stops on missing capability or publication and retries the private mailbox" run_designated_review_route_probe
record_case "code-review.designated-review.contract" "designated reviewer ownership and handoff are mandatory across source and products" run_designated_review_contract_probe
record_case "code-review.outcome-routing.testing-contract" "testing reviewer and specialist share the durable test-maintenance contract" run_testing_specialist_contract_probe
record_case "code-review.outcome-routing.actionability-contract" "every reviewer finding explicitly classifies actionability for native thread publication" run_reviewer_actionability_contract_probe
record_case "code-review.outcome-routing.inspection-scope" "every reviewer starts from the diff and opens other files only to validate a specific concern" run_reviewer_inspection_scope_contract_probe
record_case "code-review.outcome-routing.reviewer-profiles" "manifest-driven Codex reviewer profiles and custom-agent dispatch contract passed" run_codex_reviewer_profile_contract_probe
record_case "code-review.outcome-routing.portable-identity" "public review workflows preserve ambient identity, independent native approval, and selected lenses" run_portable_review_identity_contract_probe
record_case "code-review.outcome-routing.personal-escape-policy-grant" "personal escape accepts only a fresh issuer grant bound to this PR, head, and attempt" run_personal_escape_policy_grant_probe
record_case "code-review.outcome-routing.provider-review-metadata" "provider-review bundle call sites carry the report metadata the body renders" run_provider_review_metadata_contract_probe
record_case "code-review.outcome-routing.focused" "focused lens scope with forced specialists passed" run_focused_lens_probe
record_case "code-review.outcome-routing.follow-up" "follow-up validation and affected lens scope passed" run_follow_up_probe
record_case "code-review.outcome-routing.pre-merge" "full pre-merge profile forced specialists passed" run_pre_merge_gate_probe
record_case "code-review.cli-command-contract-policy" "delivery skill CLI command blocks require pinned-surface dry-run contract evidence" run_cli_command_contract_policy_probe
record_case "code-review.outcome-routing.quick" "quick-pass scope sizing probe passed" run_quick_pass_probe
record_case "code-review.code-review-specialists" "review-specialists scope, validate, merge, and render probes passed" run_code_review_specialists_probe
record_case "code-review.outcome-routing.contract" "one review outcome selects delivery context and risk-appropriate review depth" run_code_review_outcome_routing_probe
record_case "code-review.convergence.contract" "review discovery, closure, blocking admission, and stopping rules are bounded" run_review_convergence_contract_probe

exit "$failures"
