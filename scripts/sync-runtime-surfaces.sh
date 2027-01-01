#!/usr/bin/env bash
# scripts/sync-runtime-surfaces.sh - refresh managed surfaces into local runtimes.
#
# Compatibility: must run on macOS (system bash 3.2) and Linux (bash 4+).
# Avoid associative arrays, mapfile, and `${var,,}` lowercasing.

set -euo pipefail

# -----------------------------------------------------------------------------
# Globals
# -----------------------------------------------------------------------------

readonly PROG_NAME="sync-runtime-surfaces.sh"

APPLY=0
PRODUCT="both"
NO_PULL=0
NO_VERIFY=0
NO_PRUNE=0
CHECK_HOME_POLICY=0
SOURCE_ROOT=""
OWNED_SOURCE_ROOTS=()
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/runtime-python.sh
. "$SCRIPT_DIR/lib/runtime-python.sh"
CODEX_PROMPT_STATUS="not-run"
HOME_PROMPT_STATUS="not-run"
CLAUDE_PLUGIN_STATUS="not-run"
CODEX_PLUGIN_STATUS="not-run"
CODEX_NOTICE_EXECUTABLE=""
readonly CODEX_NOTICE_KEY="notice.hide_rate_limit_model_nudge"
PRUNE_SKIPPED_TOTAL=0
PRUNE_LAST_SKIPPED=0
CLAUDE_PLUGIN_PREFLIGHT_DONE=0
CLAUDE_PREFLIGHT_MARKETPLACE=""
CLAUDE_PREFLIGHT_INSTALLED_REFS=""
CLAUDE_PREFLIGHT_MARKETPLACES_JSON=""
CODEX_PLUGIN_PREFLIGHT_DONE=0
unset CODEX_PLUGIN_LIST_JSON
CODEX_PREFLIGHT_MARKETPLACE=""
CODEX_PREFLIGHT_INSTALLED_REFS=""
CODEX_PREFLIGHT_MARKETPLACES_JSON=""
CODEX_PREFLIGHT_MARKETPLACE_QUERY_DEFERRED=0
AGENT_HOOK_CONFIG=""
AGENT_HOOK_POLICY=""
AGENT_HOOK_STATE_DIR=""
AGENT_HOOK_REMOVE=0
AGENT_HOOK_EXECUTABLE=""
ALLOW_INCOMPATIBLE_HOOK_SESSIONS=0
# Claude's builtin agents-md plugin skips AGENTS.md whenever an ancestor holds a
# CLAUDE.md. Under CLAUDE_CONFIG_DIR, ~/.claude/CLAUDE.md is such an ancestor
# for every repo under $HOME, so the kit owns this user setting.
CLAUDE_AGENTS_MD_PLUGIN="agents-md@builtin"
CLAUDE_AGENTS_MD_INSTRUCTION_FILES="claude-md-and-agents-md"

# -----------------------------------------------------------------------------
# Help
# -----------------------------------------------------------------------------

print_help() {
  cat <<EOF
Usage: $PROG_NAME [--apply] [--agent-hook-remove] [--allow-incompatible-hook-sessions] [--product codex|claude|both] [--source-root PATH] [--owned-source-root PATH] [--no-pull] [--no-prune] [--no-verify] [--check-home-policy]

Refresh sympoies/agent-runtime-kit managed runtime surfaces into local Codex and
Claude runtime homes. This is the daily runtime surface refresh
entrypoint after source changes land. For first-time host setup, run
scripts/setup.sh first.

By default, this command is a dry-run: it prints the pull, home-prompt render /
rewire, product render, install, prune, doctor, and optional Codex prompt-input
commands without mutating runtime homes. Pass --apply to run the commands.

Options:
  --apply
      Execute the refresh. Without this flag, commands are printed only.
  --agent-hook-remove
      Remove the agent-hook provider ingress for the selected product instead
      of refreshing runtime surfaces. When a runtime-kit migration snapshot is
      present and provider state has not drifted, restore the exact legacy
      provider bytes captured before cutover. With --apply, a running-session
      compatibility refusal here skips the policy publication and still
      removes the ingress with the current policy.
  --allow-incompatible-hook-sessions
      Before --apply touches the live home, the sync probes each distinct
      running session's reported nils-cli bundle: its agent-hook must resolve
      into a trusted installation, validate the new policy, and pass the
      dispatch-budget probes of tests/ci/test_hook_dispatch_budget.py. A
      refusing bundle stops the apply before any live write and names the
      session ids and bundle versions. This flag continues anyway; the output
      still lists the sessions.
      Sessions whose bundle cannot be determined are listed as unknown and are
      never counted as compatible.
  --product codex|claude|both
      Limit the refresh to one product. Default: both (Codex + Claude).
  --source-root PATH
      Use a specific agent-runtime-kit checkout. Defaults to this script's
      repository root. For --apply, this must be a durable primary checkout;
      linked git worktrees, Codex transient worktrees, and sources inside
      AGENT_HOME are refused.
  --owned-source-root PATH
      Explicitly trust one prior agent-runtime-kit source root when pruning
      stale managed links after a checkout relocation. Repeatable. The path
      must be absolute and is forwarded to agent-runtime prune-stale in both
      preview and apply mode; it never authorizes foreign links or real files.
  --no-pull
      Skip git pull --ff-only and refresh the current checkout state.
  --no-prune
      Skip stale managed-surface pruning. With --apply, stale runtime surfaces
      may remain until a later refresh runs without this flag.
  --no-verify
      Skip post-install skill-surface doctor and Codex prompt-input probes.
  --check-home-policy
      Read-only probe of the Codex and Claude home-policy links. Prints one
      JSON document (schema agent-runtime-kit.home-policy.v1) naming each
      product's link state (healthy, absent, dangling, unreadable, empty,
      foreign), source identity, and remediation; exits 1 unless every
      selected link is healthy. Never mutates and needs no agent-hook.
  -h, --help
      Print this help and exit.
EOF
}

# -----------------------------------------------------------------------------
# Logging helpers
# -----------------------------------------------------------------------------

log() { printf '%s\n' "$*"; }
warn() { printf 'warn: %s\n' "$*" >&2; }
err() { printf 'error: %s\n' "$*" >&2; }

print_cmd() {
  printf '+'
  while [ "$#" -gt 0 ]; do
    printf ' %q' "$1"
    shift
  done
  printf '\n'
}

run_cmd() {
  print_cmd "$@"
  if [ "$APPLY" = "0" ]; then
    return 0
  fi
  "$@"
}

require_commands() {
  local missing=""
  local cmd
  for cmd in "$@"; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
      missing="${missing}${cmd}
"
    fi
  done
  if [ -n "$missing" ]; then
    err "missing required command(s):"
    printf '%s' "$missing" | sed 's/^/  - /' >&2
    exit 127
  fi
}

# -----------------------------------------------------------------------------
# Arg parsing and path resolution
# -----------------------------------------------------------------------------

parse_args() {
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --apply)
        APPLY=1
        shift
        ;;
      --dry-run)
        APPLY=0
        shift
        ;;
      --agent-hook-remove)
        AGENT_HOOK_REMOVE=1
        shift
        ;;
      --allow-incompatible-hook-sessions)
        ALLOW_INCOMPATIBLE_HOOK_SESSIONS=1
        shift
        ;;
      --product)
        if [ "$#" -lt 2 ]; then
          err "--product requires a value"
          exit 2
        fi
        PRODUCT="$2"
        shift 2
        ;;
      --product=*)
        PRODUCT="${1#--product=}"
        shift
        ;;
      --source-root)
        if [ "$#" -lt 2 ]; then
          err "--source-root requires a value"
          exit 2
        fi
        SOURCE_ROOT="$2"
        shift 2
        ;;
      --source-root=*)
        SOURCE_ROOT="${1#--source-root=}"
        shift
        ;;
      --owned-source-root)
        if [ "$#" -lt 2 ]; then
          err "--owned-source-root requires a value"
          exit 2
        fi
        OWNED_SOURCE_ROOTS+=("$2")
        shift 2
        ;;
      --owned-source-root=*)
        OWNED_SOURCE_ROOTS+=("${1#--owned-source-root=}")
        shift
        ;;
      --no-pull)
        NO_PULL=1
        shift
        ;;
      --no-prune)
        NO_PRUNE=1
        shift
        ;;
      --no-verify)
        NO_VERIFY=1
        shift
        ;;
      --check-home-policy)
        CHECK_HOME_POLICY=1
        shift
        ;;
      -h | --help)
        print_help
        exit 0
        ;;
      --)
        shift
        break
        ;;
      *)
        err "unknown argument: $1"
        echo
        print_help
        exit 2
        ;;
    esac
  done

  case "$PRODUCT" in
    codex | claude | both) ;;
    *)
      err "invalid --product value: $PRODUCT (expected codex|claude|both)"
      exit 2
      ;;
  esac
}

resolve_source_root() {
  local root_candidate
  local top_level

  if [ -n "$SOURCE_ROOT" ]; then
    root_candidate="$SOURCE_ROOT"
  else
    root_candidate="$SCRIPT_DIR/.."
  fi

  if [ ! -d "$root_candidate" ]; then
    err "source root does not exist: $root_candidate"
    exit 2
  fi

  if ! top_level="$(git -C "$root_candidate" rev-parse --show-toplevel 2>/dev/null)"; then
    err "source root is not inside a git checkout: $root_candidate"
    exit 2
  fi

  SOURCE_ROOT="$(cd "$top_level" && pwd)"
}

resolve_owned_source_roots() {
  local -a resolved=()
  local root
  local physical

  for root in "${OWNED_SOURCE_ROOTS[@]+"${OWNED_SOURCE_ROOTS[@]}"}"; do
    case "$root" in
      /*) ;;
      *)
        err "--owned-source-root must be absolute: $root"
        exit 2
        ;;
    esac
    if [ ! -d "$root" ]; then
      err "owned source root does not exist: $root"
      exit 2
    fi
    physical="$(cd "$root" && pwd -P)"
    resolved+=("$physical")
  done
  OWNED_SOURCE_ROOTS=("${resolved[@]+"${resolved[@]}"}")
}

absolute_git_dir() {
  local path="$1"
  local candidate

  case "$path" in
    /*) candidate="$path" ;;
    *) candidate="$SOURCE_ROOT/$path" ;;
  esac

  if [ ! -d "$candidate" ]; then
    err "git directory does not exist: $candidate"
    exit 2
  fi

  (cd "$candidate" && pwd -P)
}

source_root_is_linked_worktree() {
  local git_dir
  local common_dir
  local git_dir_abs
  local common_dir_abs

  git_dir="$(git -C "$SOURCE_ROOT" rev-parse --git-dir)"
  common_dir="$(git -C "$SOURCE_ROOT" rev-parse --git-common-dir)"
  git_dir_abs="$(absolute_git_dir "$git_dir")"
  common_dir_abs="$(absolute_git_dir "$common_dir")"

  [ "$git_dir_abs" != "$common_dir_abs" ]
}

source_root_is_codex_transient_worktree() {
  local source_physical
  local codex_home
  local codex_worktrees

  source_physical="$(cd "$SOURCE_ROOT" && pwd -P)"
  case "$source_physical" in
    */.codex/worktrees | */.codex/worktrees/*)
      return 0
      ;;
  esac

  codex_home="${CODEX_HOME:-$HOME/.codex}"
  if [ -d "$codex_home" ]; then
    codex_worktrees="$(cd "$codex_home" && pwd -P)/worktrees"
    case "$source_physical" in
      "$codex_worktrees" | "$codex_worktrees"/*)
        return 0
        ;;
    esac
  fi

  return 1
}

source_root_is_agent_runtime_state() {
  local source_physical
  local agent_home
  local agent_home_physical

  source_physical="$(cd "$SOURCE_ROOT" && pwd -P)"
  agent_home="${AGENT_HOME:-${XDG_STATE_HOME:-$HOME/.local/state}/agent-runtime-kit}"
  [ -d "$agent_home" ] || return 1
  agent_home_physical="$(cd "$agent_home" && pwd -P)"

  case "$source_physical" in
    "$agent_home_physical" | "$agent_home_physical"/*)
      return 0
      ;;
  esac

  return 1
}

validate_live_sync_source_root() {
  if [ "$APPLY" = "0" ]; then
    return 0
  fi

  if source_root_is_linked_worktree; then
    err "refusing live sync from a git worktree: $SOURCE_ROOT"
    err "sync-runtime-surfaces --apply installs runtime-home symlinks; run it from a durable primary checkout or pass --source-root to one."
    exit 2
  fi

  if source_root_is_agent_runtime_state; then
    err "refusing live sync from agent runtime state: $SOURCE_ROOT"
    err "sync-runtime-surfaces --apply installs persistent runtime-home symlinks; use a durable primary checkout outside AGENT_HOME."
    exit 2
  fi

  if source_root_is_codex_transient_worktree; then
    err "refusing live sync from a Codex transient worktree: $SOURCE_ROOT"
    err "sync-runtime-surfaces --apply installs runtime-home symlinks; use a durable primary checkout outside runtime scratch worktrees."
    exit 2
  fi
}

selected_products() {
  case "$PRODUCT" in
    codex) printf '%s\n' codex ;;
    claude) printf '%s\n' claude ;;
    both)
      printf '%s\n' codex
      printf '%s\n' claude
      ;;
  esac
}

product_label() {
  case "$PRODUCT" in
    codex) printf '%s\n' codex ;;
    claude) printf '%s\n' claude ;;
    both) printf '%s\n' codex+claude ;;
  esac
}

selected_includes_codex() {
  case "$PRODUCT" in
    codex | both) return 0 ;;
    claude) return 1 ;;
  esac
}

product_live_home() {
  case "$1" in
    claude) printf '%s\n' "$HOME/.claude" ;;
    codex) printf '%s\n' "${CODEX_HOME:-$HOME/.codex}" ;;
    *)
      err "unknown product: $1"
      exit 2
      ;;
  esac
}

product_state_home() {
  local state_root="${XDG_STATE_HOME:-$HOME/.local/state}/agent-runtime-kit"
  case "$1" in
    claude) printf '%s\n' "${CLAUDE_KIT_STATE_HOME:-$state_root/claude}" ;;
    codex) printf '%s\n' "${CODEX_AGENT_STATE_HOME:-$state_root/codex}" ;;
    *)
      err "unknown product: $1"
      exit 2
      ;;
  esac
}

agent_home_source() {
  case "$1" in
    claude | codex) printf '%s\n' "$SOURCE_ROOT/build/$1/AGENT_HOME.md" ;;
    neutral) printf '%s\n' "$SOURCE_ROOT/build/neutral/AGENT_HOME.md" ;;
    *)
      err "unknown product: $1"
      exit 2
      ;;
  esac
}

product_home_prompt_path() {
  case "$1" in
    claude) printf '%s\n' "$HOME/.claude/CLAUDE.md" ;;
    codex) printf '%s\n' "${CODEX_HOME:-$HOME/.codex}/AGENTS.md" ;;
    *)
      err "unknown product: $1"
      exit 2
      ;;
  esac
}

canonical_path() {
  local path="$1"
  local dir
  local base
  dir="$(dirname "$path")"
  base="$(basename "$path")"
  if (
    cd "$dir" 2>/dev/null &&
      printf '%s/%s\n' "$(pwd -P)" "$base"
  ); then
    return 0
  fi
  printf '%s\n' "$path"
}

is_managed_runtime_kit_checkout_root() {
  local candidate_root="$1"
  local top_level
  local candidate_head
  local source_head
  local source_origin
  local source_origin_path

  [ -f "$candidate_root/AGENT_HOME.md" ] || return 1
  [ -f "$candidate_root/manifests/skills.yaml" ] || return 1
  [ -f "$candidate_root/scripts/sync-runtime-surfaces.sh" ] || return 1
  top_level="$(git -C "$candidate_root" rev-parse --show-toplevel 2>/dev/null)" || return 1
  [ "$(canonical_path "$top_level")" = "$(canonical_path "$candidate_root")" ] || return 1
  git -C "$candidate_root" ls-files --error-unmatch -- \
    AGENT_HOME.md manifests/skills.yaml scripts/sync-runtime-surfaces.sh \
    >/dev/null 2>&1 || return 1
  candidate_head="$(git -C "$candidate_root" rev-parse HEAD 2>/dev/null)" || return 1
  source_head="$(git -C "$SOURCE_ROOT" rev-parse HEAD 2>/dev/null)" || return 1
  git -C "$SOURCE_ROOT" cat-file -e "$candidate_head^{commit}" 2>/dev/null || return 1
  if git -C "$SOURCE_ROOT" merge-base --is-ancestor "$candidate_head" "$source_head" 2>/dev/null ||
    git -C "$SOURCE_ROOT" merge-base --is-ancestor "$source_head" "$candidate_head" 2>/dev/null; then
    return 0
  fi

  # A durable independent clone may be on a branch that diverged from the
  # primary checkout. Its local origin still provides an exact ownership link
  # to that checkout; accept only that canonical path relation.
  if source_origin="$(
    runtime_python - "$SOURCE_ROOT" <<'PY'
import subprocess
import sys

root = sys.argv[1]
proc = subprocess.run(
    ["git", "-C", root, "config", "--local", "--null", "--get-all", "remote.origin.url"],
    stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL,
    check=False,
)
if proc.returncode != 0:
    raise SystemExit(1)
records = proc.stdout.split(b"\0")
if not records or records[-1] != b"":
    raise SystemExit(1)
records.pop()
if len(records) != 1:
    raise SystemExit(1)
try:
    value = records[0].decode("utf-8")
except UnicodeDecodeError:
    raise SystemExit(1)
if not value or any(ord(char) < 32 or ord(char) == 127 for char in value):
    raise SystemExit(1)
sys.stdout.write(value)
PY
  )"; then
    :
  else
    source_origin=""
  fi
  case "$source_origin" in
    /*) source_origin_path="$source_origin" ;;
    ./* | ../*) source_origin_path="$SOURCE_ROOT/$source_origin" ;;
    *) source_origin_path="" ;;
  esac
  if [ -n "$source_origin_path" ] && [ -d "$source_origin_path" ] &&
    [ "$(cd "$source_origin_path" && pwd -P)" = "$(cd "$candidate_root" && pwd -P)" ]; then
    return 0
  fi

  return 1
}

resolve_symlink_target() {
  local link_path="$1"
  local raw_target
  local link_dir
  local target_dir
  local target_base

  raw_target="$(readlink "$link_path")" || return 1
  case "$raw_target" in
    /*)
      canonical_path "$raw_target"
      ;;
    *)
      link_dir="$(dirname "$link_path")"
      target_dir="$(dirname "$raw_target")"
      target_base="$(basename "$raw_target")"
      (
        cd "$link_dir" &&
          cd "$target_dir" 2>/dev/null &&
          printf '%s/%s\n' "$(pwd -P)" "$target_base"
      ) || printf '%s/%s\n' "$link_dir" "$raw_target"
      ;;
  esac
}

# -----------------------------------------------------------------------------
# Refresh steps
# -----------------------------------------------------------------------------

pull_source() {
  local before after
  if [ "$NO_PULL" = "1" ]; then
    log "git pull skipped (--no-pull)"
    return 0
  fi
  if [ "$APPLY" = "1" ]; then
    if [ "$AGENT_HOOK_REMOVE" = "0" ] && selected_includes_codex && [ -z "${CODEX_PLUGIN_LIST_JSON+x}" ]; then
      read_codex_plugin_list "$(product_live_home codex)" "$(product_state_home codex)" || return $?
    fi
    before="$(git hash-object "$SCRIPT_DIR/sync-runtime-surfaces.sh" "$SCRIPT_DIR/lib/runtime-python.sh")"
  fi
  run_cmd git -C "$SOURCE_ROOT" pull --ff-only
  if [ "$APPLY" = "1" ]; then
    after="$(git hash-object "$SCRIPT_DIR/sync-runtime-surfaces.sh" "$SCRIPT_DIR/lib/runtime-python.sh" 2>/dev/null)" || after=""
    if [ "$before" != "$after" ]; then
      if [ ! -f "$SCRIPT_DIR/sync-runtime-surfaces.sh" ]; then
        err "sync script was removed during pull; rerun from the updated checkout"
        return 1
      fi
      log "sync script changed during pull; restarting"
      if [ -n "${CODEX_PLUGIN_LIST_JSON+x}" ]; then
        # Only this exec inherits the listing. Load the updated definitions
        # before handing the data to main, keeping stdin and arguments intact.
        exec bash -c '
          SYNC_RUNTIME_SURFACES_LIB=1 . "$0"
          read -r CODEX_PREFLIGHT_MARKETPLACE CODEX_PREFLIGHT_MARKETPLACE_QUERY_DEFERRED <&3
          CODEX_PLUGIN_LIST_JSON="$(cat <&3)"
          exec 3<&-
          main "$@"
        ' "$SCRIPT_DIR/sync-runtime-surfaces.sh" "$@" 3<<<"$CODEX_PREFLIGHT_MARKETPLACE $CODEX_PREFLIGHT_MARKETPLACE_QUERY_DEFERRED
$CODEX_PLUGIN_LIST_JSON"
      fi
      exec bash "$SCRIPT_DIR/sync-runtime-surfaces.sh" "$@"
    fi
    # The pull may have raised the minimum: check it before any managed write.
    verify_nils_cli_version_alignment || return 1
  fi
}

check_source_counts() {
  local audit_script="$SOURCE_ROOT/scripts/ci/skill-governance-audit.sh"

  if [ ! -f "$audit_script" ]; then
    err "source root is missing skill governance audit: $audit_script"
    exit 2
  fi

  log "checking source skill counts"
  print_cmd bash "$audit_script" --check-counts
  bash "$audit_script" --check-counts
}

render_home_prompt_base() {
  log "rendering home prompt product=neutral"
  if [ "$APPLY" = "1" ]; then
    HOME_PROMPT_STATUS="rendered"
  else
    HOME_PROMPT_STATUS="planned"
  fi
  run_cmd agent-runtime render \
    --source-root "$SOURCE_ROOT" \
    --target home-prompt
}

render_home_prompt_product() {
  local product="$1"

  log "rendering home prompt product=$product"
  if [ "$APPLY" = "1" ]; then
    HOME_PROMPT_STATUS="rendered"
  else
    HOME_PROMPT_STATUS="planned"
  fi
  run_cmd agent-runtime render \
    --source-root "$SOURCE_ROOT" \
    --target home-prompt \
    --product "$product"
}

# Claude and Codex read their home policy through a link into an owner-managed
# copy under the product state home, so cleaning disposable `build/` output
# cannot orphan an installed link.
home_policy_store_dir() {
  case "$1" in
    claude | codex) printf '%s\n' "$(product_state_home "$1")/home-policy" ;;
    *) return 1 ;;
  esac
}

ensure_home_prompt() {
  local product="$1"
  local target
  local target_dir
  local rendered
  local expected
  local store_dir
  local existing

  target="$(product_home_prompt_path "$product")"
  target_dir="$(dirname "$target")"
  rendered="$(canonical_path "$(agent_home_source "$product")")"

  if [ "$APPLY" = "1" ] && [ ! -f "$rendered" ]; then
    err "missing home policy source: $rendered"
    exit 1
  fi

  run_cmd runtime_python "$SCRIPT_DIR/lib/home-policy.py" materialize \
    --source "$rendered" --source-root "$SOURCE_ROOT"

  store_dir="$(home_policy_store_dir "$product")"
  run_cmd runtime_python "$SCRIPT_DIR/lib/home-policy.py" publish \
    --product "$product" --source "$rendered" --store-dir "$store_dir" \
    --source-root "$SOURCE_ROOT"
  expected="$(canonical_path "$store_dir/AGENT_HOME.md")"

  if [ -L "$target" ]; then
    existing="$(resolve_symlink_target "$target")"
    if [ "$existing" = "$expected" ]; then
      log "home prompt already wired product=$product target=$target"
      if [ "$APPLY" = "1" ]; then
        HOME_PROMPT_STATUS="wired"
      fi
      return 0
    fi
    # Owner-managed products accept only their own target or an absent link;
    # a link into build output is never re-adopted here.
    if [ "$APPLY" = "0" ]; then
      warn "$target is a symlink to $existing; apply would require $expected"
      return 0
    fi
    err "$target is a symlink to $existing; expected $expected"
    exit 1
  fi

  if [ -e "$target" ]; then
    if [ "$APPLY" = "0" ]; then
      warn "$target exists and is not a symlink to $expected; apply would refuse to overwrite"
      return 0
    fi
    err "$target exists and is not a symlink to $expected; refusing to overwrite"
    exit 1
  fi

  log "wiring home prompt product=$product target=$target"
  run_cmd mkdir -p "$target_dir"
  run_cmd ln -s "$expected" "$target"
  if [ "$APPLY" = "1" ]; then
    HOME_PROMPT_STATUS="wired"
  fi
}

# Probe the Codex and Claude home-policy links of the selected products and
# print one JSON document. Read-only; non-zero unless every link is healthy.
check_home_policy() {
  local product
  local store_dir
  local -a entries=()

  for product in $(selected_products); do
    store_dir="$(home_policy_store_dir "$product")"
    entries+=(--entry "$product" "$(product_home_prompt_path "$product")" "$store_dir")
  done
  runtime_python "$SCRIPT_DIR/lib/home-policy.py" check --source-root "$SOURCE_ROOT" "${entries[@]+"${entries[@]}"}"
}

# Post-sync gate: every selected link must resolve to a nonempty owner-managed
# file. A preview only warns, since nothing has been published yet.
verify_home_policy() {
  local report
  local status

  set +e
  report="$(check_home_policy)"
  status=$?
  set -e
  case "$status" in
    0)
      log "home policy verified (products=$(selected_products | tr '\n' ' ' | sed 's/ *$//'))"
      ;;
    *)
      printf '%s\n' "$report" >&2
      if [ "$APPLY" = "1" ]; then
        err "home policy link is not healthy after sync; see the report above (remediation is in the report)"
        return 1
      fi
      warn "home policy links are not healthy yet; apply would publish and wire them"
      ;;
  esac
}

render_product() {
  local product="$1"
  log "rendering product=$product"
  run_cmd agent-runtime render \
    --source-root "$SOURCE_ROOT" \
    --product "$product"
}

install_product() {
  local product="$1"
  local live_home
  local state_home
  local mode_flag="--dry-run"

  if [ "$APPLY" = "1" ]; then
    mode_flag="--apply"
  fi

  live_home="$(product_live_home "$product")"
  state_home="$(product_state_home "$product")"

  log "installing product=$product live_home=$live_home"
  run_cmd agent-runtime install \
    --source-root "$SOURCE_ROOT" \
    --product "$product" \
    --live-home "$live_home" \
    --state-home "$state_home" \
    "$mode_flag"
}

# True when `path` is the rendered Codex agents tree of a runtime-kit checkout
# this sync is allowed to own: the active source root, a source root the
# operator explicitly authorized with --owned-source-root, or a checkout the
# shared managed-checkout validator accepts.
is_managed_rendered_agents_root() {
  local existing="$1"
  local suffix="/build/codex/agents"
  local candidate_root
  local owned_root

  case "$existing" in
    *"$suffix") candidate_root="${existing%"$suffix"}" ;;
    *) return 1 ;;
  esac
  [ -d "$existing" ] || return 1

  for owned_root in "$SOURCE_ROOT" "${OWNED_SOURCE_ROOTS[@]+"${OWNED_SOURCE_ROOTS[@]}"}"; do
    [ -n "$owned_root" ] || continue
    if [ "$(canonical_path "$owned_root")" = "$(canonical_path "$candidate_root")" ]; then
      return 0
    fi
  done
  is_managed_runtime_kit_checkout_root "$candidate_root"
}

# Normalize `$CODEX_HOME/agents` so `agent-runtime install` can converge it.
#
# codex-cli advertises every `$CODEX_HOME/agents/*.toml` in the `spawn_agent`
# `agent_type` schema but refuses to dispatch a profile whose directory entry is
# a symlink (agent-runtime-kit#58), so the link map installs the whole directory
# as one symlink and every leaf stays a regular file. Only a validated
# directory symlink can be relocated. Never walk or remove a real directory.
reset_codex_managed_agents_root() {
  local live_home="$1"
  local agents_root="$live_home/agents"
  local desired="$SOURCE_ROOT/build/codex/agents"
  local target

  if [ ! -e "$agents_root" ] && [ ! -L "$agents_root" ]; then
    return 0
  fi

  if [ -L "$agents_root" ]; then
    target="$(resolve_symlink_target "$agents_root")" || target=""
    if [ "$target" = "$(canonical_path "$desired")" ]; then
      return 0
    fi
    if ! is_managed_rendered_agents_root "$target"; then
      err "managed Codex agent root points outside this runtime kit: ${target:-$agents_root}"
      return 3
    fi
    if [ "$APPLY" = "1" ]; then
      rm -f "$agents_root"
      log "removed managed Codex agent directory symlink -> $target"
    else
      log "would remove managed Codex agent directory symlink -> $target"
    fi
    return 0
  fi

  err "expected a managed Codex agent directory symlink at $agents_root; move the existing path aside first"
  return 3
}

sync_agent_hook_handlers() {
  local product="$1"
  local live_home="$2"
  local phase="${3:-exact}"
  local source_hooks="$SOURCE_ROOT/core/hooks/shared"
  local live_hooks="$live_home/hooks"

  case "$product" in
    codex | claude) ;;
    *)
      err "unknown product for agent-hook handler materialization: $product"
      return 2
      ;;
  esac

  if [ ! -d "$source_hooks" ]; then
    err "missing runtime-kit agent-hook handlers: $source_hooks"
    return 2
  fi

  log "materializing trusted agent-hook handlers product=$product live_home=$live_home"
  print_cmd "${RUNTIME_PYTHON:-python3}" - "$source_hooks" "$live_hooks" "$product" "$APPLY" "$phase" \
    "$SOURCE_ROOT" "${OWNED_SOURCE_ROOTS[@]+"${OWNED_SOURCE_ROOTS[@]}"}"
  runtime_python - "$source_hooks" "$live_hooks" "$product" "$APPLY" "$phase" \
    "$SOURCE_ROOT" "${OWNED_SOURCE_ROOTS[@]+"${OWNED_SOURCE_ROOTS[@]}"}" <<'PY'
import ctypes
import hashlib
import json
import marshal
import os
import shutil
import stat
import subprocess
import sys
import tempfile

source_path, destination_path, product, apply_flag, phase, source_root, *owned_roots = sys.argv[1:]
apply = apply_flag == "1"
owner = os.getuid()
marker_name = ".agent-runtime-kit-owner.json"
schema = "agent-runtime-kit.trusted-hook-materialization.v1"
source_path = os.path.abspath(source_path)
destination_path = os.path.abspath(destination_path)
live_home = os.path.dirname(destination_path)


def fail(message):
    raise SystemExit(f"trusted agent-hook materialization refused: {message}")


def refuse_live(message):
    if apply:
        fail(message)
    print(f"warn: trusted agent-hook materialization would refuse apply: {message}", file=sys.stderr)
    print(
        f"trusted agent-hook handlers dry-run: product={product} "
        "changed=true review-needed=true"
    )
    raise SystemExit(0)


def mode(metadata):
    return stat.S_IMODE(metadata.st_mode)


def is_owned_bytecode_cache(directory_fd, name):
    metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    if metadata.st_uid != owner or mode(metadata) & 0o022:
        return False
    if name.endswith(".pyc"):
        return stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
    if name != "__pycache__" or not stat.S_ISDIR(metadata.st_mode):
        return False
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        cache_fd = os.open(name, flags, dir_fd=directory_fd)
        try:
            opened = os.fstat(cache_fd)
            if (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino):
                return False
            for child in os.listdir(cache_fd):
                child_metadata = os.stat(child, dir_fd=cache_fd, follow_symlinks=False)
                if not (
                    child.endswith(".pyc")
                    and stat.S_ISREG(child_metadata.st_mode)
                    and child_metadata.st_uid == owner
                    and not mode(child_metadata) & 0o022
                    and child_metadata.st_nlink == 1
                ):
                    return False
            return True
        finally:
            os.close(cache_fd)
    except OSError:
        return False


def read_source_files(source_path):
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        directory_fd = os.open(source_path, flags)
    except OSError as exc:
        fail(f"source handler root is unavailable or symlinked: {source_path}: {exc}")
    try:
        directory_metadata = os.fstat(directory_fd)
        if not stat.S_ISDIR(directory_metadata.st_mode) or directory_metadata.st_uid != owner:
            fail(f"source handler root is not an owner-controlled directory: {source_path}")
        files = []
        for name in sorted(os.listdir(directory_fd)):
            if name == marker_name or name in {".", ".."} or "/" in name:
                fail(f"reserved source handler name: {name}")
            before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if name == "__pycache__" or name.endswith(".pyc"):
                if not is_owned_bytecode_cache(directory_fd, name):
                    fail(f"source bytecode cache is not owner-controlled: {name}")
                continue
            if not stat.S_ISREG(before.st_mode) or before.st_uid != owner:
                fail(f"source handler must be an owner-controlled regular file: {name}")
            file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(name, file_flags, dir_fd=directory_fd)
            try:
                opened = os.fstat(descriptor)
                if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                    fail(f"source handler changed during open: {name}")
                chunks = []
                while True:
                    chunk = os.read(descriptor, 1024 * 1024)
                    if not chunk:
                        break
                    chunks.append(chunk)
                after = os.fstat(descriptor)
                if (
                    (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                    != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                ):
                    fail(f"source handler changed while reading: {name}")
            finally:
                os.close(descriptor)
            content = b"".join(chunks)
            target_mode = 0o700 if mode(before) & 0o111 else 0o600
            files.append(
                {
                    "name": name,
                    "mode": target_mode,
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "content": content,
                }
            )
        if not files:
            fail(f"source handler root is empty: {source_path}")
        return files
    finally:
        os.close(directory_fd)


def trusted_regular(path, expected_digest=None):
    metadata = os.lstat(path)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != owner
        or metadata.st_nlink != 1
    ):
        refuse_live(f"materialized handler is not an owner-controlled regular file: {path}")
    with open(path, "rb") as handle:
        content = handle.read()
    digest = hashlib.sha256(content).hexdigest()
    if expected_digest is not None and digest != expected_digest:
        refuse_live(f"materialized handler content drifted: {path}")
    return metadata, content, digest


def verify_owned_directory(path):
    metadata = os.lstat(path)
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != owner:
        refuse_live(f"live handler root is not an owner-controlled directory: {path}")
    marker_path = os.path.join(path, marker_name)
    try:
        marker_metadata, marker_content, _ = trusted_regular(marker_path)
        record = json.loads(marker_content)
    except FileNotFoundError:
        refuse_live(f"existing live handler directory lacks its ownership marker: {path}")
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        refuse_live(f"live handler ownership marker is invalid: {marker_path}: {exc}")
    if record.get("schema_version") != schema or record.get("product") != product:
        refuse_live(f"live handler ownership marker does not match product={product}: {marker_path}")
    recorded_files = record.get("files")
    if not isinstance(recorded_files, list) or not recorded_files:
        refuse_live(f"live handler ownership marker has no file inventory: {marker_path}")
    expected_names = {marker_name}
    normalized = []
    for entry in recorded_files:
        if not isinstance(entry, dict):
            refuse_live(f"live handler ownership marker has an invalid entry: {marker_path}")
        name = entry.get("name")
        digest = entry.get("sha256")
        recorded_mode = entry.get("mode")
        if (
            not isinstance(name, str)
            or not name
            or name in {".", "..", marker_name}
            or "/" in name
            or not isinstance(digest, str)
            or len(digest) != 64
            or recorded_mode not in {0o600, 0o700}
            or name in expected_names
        ):
            refuse_live(f"live handler ownership marker has an invalid entry: {marker_path}")
        expected_names.add(name)
        child_path = os.path.join(path, name)
        child_metadata, content, child_digest = trusted_regular(child_path, digest)
        normalized.append(
            {"name": name, "mode": recorded_mode, "sha256": child_digest,
             "actual_mode": mode(child_metadata), "content": content}
        )
    directory_fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        actual_names = set(os.listdir(directory_fd))
        extra_names = actual_names - expected_names
        if all(is_owned_bytecode_cache(directory_fd, name) for name in extra_names):
            actual_names -= extra_names
    finally:
        os.close(directory_fd)
    if actual_names != expected_names:
        refuse_live(f"live handler directory contains unowned or missing entries: {path}")
    return metadata, marker_metadata, marker_content, normalized


def allowed_symlink_targets():
    roots = [source_root, *owned_roots]
    return {
        os.path.realpath(os.path.join(root, "core", "hooks", "shared"))
        for root in roots
    }


# Bytecode is only usable by the interpreter version that made it, so this runs
# under the `python3` the runner's `env python3` starts, not sync's own.
bytecode_builder = r'''
import sys

# -c searches the working directory first.
sys.path[:] = [entry for entry in sys.path if entry]
import importlib.util, marshal, os

destination, files = marshal.loads(sys.stdin.buffer.read())
result = []
for source_name, source in files:
    name = "%s.runner.%s.pyc" % (source_name[:-3], sys.implementation.cache_tag)
    try:
        code = compile(source, os.path.join(destination, source_name), "exec",
                       dont_inherit=True, optimize=0)
    except (SyntaxError, ValueError) as exc:
        print("warn: no hook bytecode for %s: %s" % (source_name, exc), file=sys.stderr)
        continue
    # PEP 552 checked hash: magic, flags, then the hash of the source.
    result.append((name, importlib.util.MAGIC_NUMBER + (3).to_bytes(4, "little")
                   + importlib.util.source_hash(source) + marshal.dumps(code)))
sys.stdout.buffer.write(marshal.dumps((sys.implementation.cache_tag, result), 4))
'''


def build_bytecode(files):
    """Compile the runner's bytecode from the sources; return its files and tag."""
    sources = [
        (item["name"], item["content"]) for item in files
        if item["name"].endswith(".py") and item["name"] != "event-runner.py"
    ]
    interpreter = shutil.which("python3") or sys.executable
    # The order of set constants follows the hash seed. Fix it, so that an
    # unchanged source gives the same bytes on every sync.
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("PYTHON")
    }
    environment["PYTHONHASHSEED"] = "0"
    try:
        reply = subprocess.run(
            [interpreter, "-s", "-S", "-c", bytecode_builder],
            input=marshal.dumps((destination_path, sources), 4),
            env=environment, stdout=subprocess.PIPE, check=True,
        ).stdout
        tag, result = marshal.loads(reply)
    except (OSError, subprocess.CalledProcessError, EOFError, ValueError, TypeError) as exc:
        # The sources still install, and the runner compiles them.
        print(f"warn: no hook bytecode from {interpreter}: {exc}", file=sys.stderr)
        return [], "none"
    return [
        {"name": name, "mode": 0o600, "sha256": hashlib.sha256(content).hexdigest(),
         "content": content}
        for name, content in result
    ], tag


def is_installed(item):
    """Whether the installed file is byte for byte what was just compiled."""
    path = os.path.join(destination_path, item["name"])
    try:
        if mode(os.lstat(path)) != item["mode"]:
            return False
        with open(path, "rb") as handle:
            return handle.read() == item["content"]
    except OSError:
        return False


def exchange_handlers(stage, destination):
    # Two separate renames would briefly leave every handler unreachable.
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(stage), os.fsencode(destination)
    if hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, src, -100, dst, 2)  # Linux AT_FDCWD, RENAME_EXCHANGE
    elif hasattr(libc, "renamex_np"):
        result = libc.renamex_np(src, dst, 2)  # macOS RENAME_SWAP
    else:
        fail("atomic handler exchange is unavailable")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


desired_files = read_source_files(source_path)
recorded = []
kind = "missing"
target_snapshot = None
changed = True
if os.path.lexists(destination_path):
    destination_metadata = os.lstat(destination_path)
    target_snapshot = (destination_metadata.st_dev, destination_metadata.st_ino)
    if stat.S_ISLNK(destination_metadata.st_mode):
        resolved = os.path.realpath(destination_path)
        if destination_metadata.st_uid != owner or resolved not in allowed_symlink_targets():
            refuse_live(f"live handler symlink is not owned by an authorized runtime-kit source: {destination_path}")
        if phase == "prepare" and resolved != source_path and os.path.isdir(resolved):
            recorded = read_source_files(resolved)
        kind = "symlink"
        target_snapshot += (os.readlink(destination_path),)
    elif stat.S_ISDIR(destination_metadata.st_mode):
        kind = "directory"
        root_metadata, marker_metadata, marker_content, recorded = verify_owned_directory(
            destination_path
        )
    else:
        refuse_live(f"live handler root is neither an owned directory nor an authorized symlink: {destination_path}")

# Keep verified old-only files (including helpers) until the policy switches.
if phase == "prepare":
    names = {item["name"] for item in desired_files}
    desired_files.extend(item for item in recorded if item["name"] not in names)
    desired_files.sort(key=lambda item: item["name"])

bytecode_files, bytecode_tag = build_bytecode(desired_files)
desired_record = {
    "bytecode": {item["name"]: item["sha256"] for item in bytecode_files},
    "schema_version": schema,
    "product": product,
    "files": [
        {"name": item["name"], "mode": item["mode"], "sha256": item["sha256"]}
        for item in desired_files
    ],
}
desired_marker = (json.dumps(desired_record, sort_keys=True, separators=(",", ":")) + "\n").encode()
if kind == "directory":
    changed = not (
        mode(root_metadata) == 0o700
        and mode(marker_metadata) == 0o600
        and marker_content == desired_marker
        and all(item["actual_mode"] == item["mode"] for item in recorded)
        and all(is_installed(item) for item in bytecode_files)
    )

print(
    f"trusted agent-hook handlers {'apply' if apply else 'dry-run'}: "
    f"product={product} changed={'true' if changed else 'false'} bytecode={bytecode_tag}"
)
if not apply or not changed:
    raise SystemExit(0)

home_metadata = os.lstat(live_home)
if (
    not stat.S_ISDIR(home_metadata.st_mode)
    or home_metadata.st_uid != owner
    or mode(home_metadata) & 0o022
):
    fail(f"live runtime home is not an owner-controlled directory: {live_home}")

stage = tempfile.mkdtemp(prefix=".hooks.agent-runtime-kit-stage.", dir=live_home)
os.chmod(stage, 0o700)
try:
    for item in desired_files + bytecode_files:
        target = os.path.join(stage, item["name"])
        descriptor = os.open(
            target,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            content = item["content"]
            offset = 0
            while offset < len(content):
                offset += os.write(descriptor, content[offset:])
            os.fchmod(descriptor, item["mode"])
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    marker_path = os.path.join(stage, marker_name)
    marker_fd = os.open(
        marker_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        os.write(marker_fd, desired_marker)
        os.fchmod(marker_fd, 0o600)
        os.fsync(marker_fd)
    finally:
        os.close(marker_fd)
    stage_fd = os.open(stage, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(stage_fd)
    finally:
        os.close(stage_fd)

    if kind == "missing":
        if os.path.lexists(destination_path):
            fail(f"live handler root appeared after validation: {destination_path}")
        os.rename(stage, destination_path)
        stage = None
    else:
        current = os.lstat(destination_path)
        current_snapshot = (current.st_dev, current.st_ino)
        if current_snapshot != target_snapshot[:2]:
            fail(f"live handler root changed after validation: {destination_path}")
        if kind == "symlink":
            if not stat.S_ISLNK(current.st_mode) or os.readlink(destination_path) != target_snapshot[2]:
                fail(f"live handler symlink changed after validation: {destination_path}")
        else:
            verify_owned_directory(destination_path)
        exchange_handlers(stage, destination_path)
    parent_fd = os.open(live_home, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)
finally:
    if stage is not None:
        if os.path.islink(stage):
            os.unlink(stage)
        else:
            shutil.rmtree(stage)
PY
}

resolve_agent_hook_paths() {
  AGENT_HOOK_EXECUTABLE="$(runtime_python "$SCRIPT_DIR/lib/selected-cli-pair.py")"
  AGENT_HOOK_CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}/agent-hook/config.toml"
  AGENT_HOOK_POLICY="${XDG_DATA_HOME:-$HOME/.local/share}/agent-hook/policies/runtime-kit-v1.toml"
  AGENT_HOOK_STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/agent-hook"
}

sync_agent_hook_policy() {
  local source_policy="$SOURCE_ROOT/core/policies/agent-hook/runtime-kit-v1.toml"

  if [ ! -f "$source_policy" ]; then
    err "missing runtime-kit agent-hook policy: $source_policy"
    exit 2
  fi

  log "syncing agent-hook policy config=$AGENT_HOOK_CONFIG policy=$AGENT_HOOK_POLICY"
  print_cmd "${RUNTIME_PYTHON:-python3}" - "$source_policy" "$AGENT_HOOK_POLICY" "$AGENT_HOOK_CONFIG" "$AGENT_HOOK_STATE_DIR" "$APPLY" "$AGENT_HOOK_EXECUTABLE"
  runtime_python - "$source_policy" "$AGENT_HOOK_POLICY" "$AGENT_HOOK_CONFIG" "$AGENT_HOOK_STATE_DIR" "$APPLY" "$AGENT_HOOK_EXECUTABLE" <<'PY'
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import tomllib

source_path, policy_path, config_path, state_dir, apply_flag, executable = sys.argv[1:7]
apply = apply_flag == "1"
owner = os.getuid()


def trusted_regular(path, *, required):
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        if required:
            raise SystemExit(f"required agent-hook file is unavailable: {path}")
        return None
    if not stat.S_ISREG(metadata.st_mode):
        raise SystemExit(f"agent-hook refuses non-regular file: {path}")
    if metadata.st_uid != owner:
        raise SystemExit(f"agent-hook refuses file owned by another user: {path}")
    if metadata.st_nlink != 1:
        raise SystemExit(f"agent-hook refuses multiply-linked file: {path}")
    if metadata.st_mode & 0o022:
        raise SystemExit(f"agent-hook refuses group/world-writable file: {path}")
    return metadata


def read_trusted(path, *, required, maximum):
    metadata = trusted_regular(path, required=required)
    if metadata is None:
        return None
    if metadata.st_size > maximum:
        raise SystemExit(f"agent-hook file exceeds {maximum} bytes: {path}")
    with open(path, "rb") as handle:
        return handle.read()


def validate_existing_config(data):
    try:
        text = data.decode("utf-8")
        parsed = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise SystemExit(f"strict agent-hook config rejected: {error}")
    if set(parsed) - {"schema_version", "policy", "providers", "overrides"}:
        raise SystemExit("strict agent-hook config contains unknown root keys")
    if parsed.get("schema_version") != "agent-hook.config.v1":
        raise SystemExit("unsupported agent-hook config schema_version")
    policy = parsed.get("policy")
    if not isinstance(policy, dict) or set(policy) != {"path", "digest"}:
        raise SystemExit("strict agent-hook config requires exact [policy] keys")
    providers = parsed.get("providers", {})
    if not isinstance(providers, dict) or set(providers) - {"codex", "claude"}:
        raise SystemExit("strict agent-hook config contains unsupported providers")
    for provider in providers.values():
        if (
            not isinstance(provider, dict)
            or set(provider) != {"mode"}
            or provider.get("mode") not in {"enforce", "shadow", "disabled"}
        ):
            raise SystemExit("strict agent-hook provider config is invalid")
    overrides = parsed.get("overrides", {})
    if not isinstance(overrides, dict):
        raise SystemExit("strict agent-hook overrides must be a table")
    for override in overrides.values():
        if (
            not isinstance(override, dict)
            or set(override) != {"mode"}
            or override.get("mode") not in {"enforce", "shadow", "disabled"}
        ):
            raise SystemExit("strict agent-hook rule override is invalid")
    return text


def replace_policy_table(text, block):
    starts = list(re.finditer(r"(?m)^\[policy\][ \t]*$", text))
    if len(starts) != 1:
        raise SystemExit("strict agent-hook config requires exactly one [policy] table")
    start = starts[0].start()
    next_table = re.search(r"(?m)^\[[^\n]+\][ \t]*$", text[starts[0].end():])
    end = len(text) if next_table is None else starts[0].end() + next_table.start()
    prefix = text[:start].rstrip()
    suffix = text[end:].lstrip("\r\n")
    parts = [prefix, block]
    if suffix:
        parts.append(suffix.rstrip())
    return "\n\n".join(part for part in parts if part) + "\n"


def atomic_write(path, data, mode):
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    trusted_regular(path, required=False)
    descriptor, temporary = tempfile.mkstemp(prefix=".agent-hook.", dir=directory)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


source = read_trusted(source_path, required=True, maximum=1024 * 1024)
# agent-hook before nils-cli 1.46.1 does not support the runner policy field.
version = subprocess.run([executable, "--version"], check=True, capture_output=True, text=True).stdout
match = re.match(r"agent-hook (\d+)\.(\d+)\.(\d+)(?:\s|$)", version)
if not match:
    raise SystemExit("unable to determine agent-hook version for policy sync")
runner = os.environ.get("AGENT_RUNTIME_HOOK_PYTHON_RUNNER", "1")
if runner not in {"0", "1"}:
    raise SystemExit("AGENT_RUNTIME_HOOK_PYTHON_RUNNER must be 0 or 1")
if tuple(map(int, match.groups())) >= (1, 46, 1) and runner == "1":
    marker = b'bundle_id = "runtime-kit"\n'
    if source.count(marker) != 1:
        raise SystemExit("agent-hook policy must contain exactly one runtime-kit bundle_id")
    source = source.replace(marker, marker + b"python_runner = true\n", 1)
digest = "sha256:" + hashlib.sha256(source).hexdigest()
policy_block = (
    "[policy]\n"
    f"path = {json.dumps(os.path.abspath(policy_path))}\n"
    f"digest = {json.dumps(digest)}"
)
existing = read_trusted(config_path, required=False, maximum=64 * 1024)
if existing is None:
    config = (
        'schema_version = "agent-hook.config.v1"\n\n'
        + policy_block
        + "\n"
    )
else:
    config = replace_policy_table(validate_existing_config(existing), policy_block)
config_bytes = config.encode("utf-8")

policy_changed = read_trusted(policy_path, required=False, maximum=1024 * 1024) != source
config_changed = existing != config_bytes
if not apply:
    print(
        "agent-hook policy dry-run: "
        f"policy_changed={str(policy_changed).lower()} "
        f"config_changed={str(config_changed).lower()}"
    )
    raise SystemExit(0)

os.makedirs(state_dir, mode=0o700, exist_ok=True)
os.chmod(state_dir, 0o700)
if policy_changed:
    atomic_write(policy_path, source, 0o600)
if config_changed:
    atomic_write(config_path, config_bytes, 0o600)
print(
    "agent-hook policy synced: "
    f"policy_changed={str(policy_changed).lower()} "
    f"config_changed={str(config_changed).lower()}"
)
PY

  if [ "$APPLY" = "1" ]; then
    run_cmd "$AGENT_HOOK_EXECUTABLE" validate \
      --config "$AGENT_HOOK_CONFIG" \
      --state-dir "$AGENT_HOOK_STATE_DIR" \
      --format json
  fi
}

# Running-session hook compatibility preflight (#615). Runs before an apply
# writes anything to a live home: it enumerates the running managed sessions'
# nils-cli bundles and probes each distinct bundle with the staged new policy
# (validate + the harmless dispatch-budget probes). A refusing bundle stops the
# apply and names the session ids and bundle versions;
# --allow-incompatible-hook-sessions continues anyway while still listing.
# Removal mode treats removal as the recovery path: a refusal instead skips
# the policy publication (exit 10) and removal continues with the current
# policy. Bundles that cannot be verified — including hooks outside a trusted
# nils-cli installation, non-executable files, timed-out or inconclusive
# probes — are listed as unknown and never counted as compatible.
preflight_session_hook_compat() {
  local mode="${1:-enforce}"
  local source_policy="$SOURCE_ROOT/core/policies/agent-hook/runtime-kit-v1.toml"

  if [ ! -f "$source_policy" ]; then
    # A missing source policy is the writer's error to report; the preflight
    # stays out of its way instead of adding a second failure mode.
    return 0
  fi
  print_cmd "${RUNTIME_PYTHON:-python3}" - "$source_policy" "$AGENT_HOOK_POLICY" "$AGENT_HOOK_EXECUTABLE" "$ALLOW_INCOMPATIBLE_HOOK_SESSIONS" "$mode"
  runtime_python - "$source_policy" "$AGENT_HOOK_POLICY" "$AGENT_HOOK_EXECUTABLE" "$ALLOW_INCOMPATIBLE_HOOK_SESSIONS" "$mode" <<'PY'
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

source_path, policy_path, executable, allow_flag, mode = sys.argv[1:6]
allow_incompatible_sessions = allow_flag == "1"
removal = mode == "removal"

# One shared budget bounds the whole check so a stalled child cannot hang the
# sync; every subprocess call is additionally capped per call. A malformed
# knob value falls back to the default instead of aborting the sync or its
# recovery path (#615 review F5).
try:
    CHECK_TIMEOUT_SECONDS = float(os.environ.get("AGENT_RUNTIME_HOOK_COMPAT_TIMEOUT", "120"))
    if not CHECK_TIMEOUT_SECONDS > 0:
        raise ValueError(CHECK_TIMEOUT_SECONDS)
except ValueError:
    print(
        "warn: AGENT_RUNTIME_HOOK_COMPAT_TIMEOUT is not a positive number of seconds; using 120",
        file=sys.stderr,
    )
    CHECK_TIMEOUT_SECONDS = 120.0
CALL_TIMEOUT_SECONDS = 30.0
deadline = time.monotonic() + CHECK_TIMEOUT_SECONDS


def read_source_policy():
    """The exact bytes the writer would publish, and nothing else.

    Mirrors the writer-side transformation in sync_agent_hook_policy: agent-hook
    from nils-cli 1.46.1 supports the runner policy field, and the writer
    injects `python_runner = true` after the bundle marker before digesting.
    tests/ci/test_sync_session_hook_compat.py pins the two computations to the
    same staged bytes.
    """
    with open(source_path, "rb") as handle:
        source = handle.read(1024 * 1024 + 1)
    if len(source) > 1024 * 1024:
        raise RuntimeError("agent-hook policy source exceeds 1048576 bytes")
    completed = subprocess.run(
        [executable, "--version"],
        check=True, capture_output=True, timeout=CALL_TIMEOUT_SECONDS,
        encoding="utf-8", errors="replace",
    )
    # Child output is decoded lossily: undecodable bytes make the check
    # inconclusive, never a crash that blocks the removal recovery path
    # (#615 review F5).
    version = completed.stdout
    match = re.match(r"agent-hook (\d+)\.(\d+)\.(\d+)(?:\s|$)", version)
    if not match:
        raise RuntimeError("unable to determine agent-hook version for policy sync")
    runner = os.environ.get("AGENT_RUNTIME_HOOK_PYTHON_RUNNER", "1")
    if runner not in {"0", "1"}:
        raise RuntimeError("AGENT_RUNTIME_HOOK_PYTHON_RUNNER must be 0 or 1")
    if tuple(map(int, match.groups())) >= (1, 46, 1) and runner == "1":
        marker = b'bundle_id = "runtime-kit"\n'
        if source.count(marker) != 1:
            raise RuntimeError("agent-hook policy must contain exactly one runtime-kit bundle_id")
        source = source.replace(marker, marker + b"python_runner = true\n", 1)
    return source


def read_installed_policy():
    # Read-only comparison: the writer re-validates ownership and permissions
    # when it publishes, so this only needs the bytes to compare against.
    try:
        with open(policy_path, "rb") as handle:
            return handle.read(1024 * 1024 + 1)
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Trust vocabulary. Mirrors resolved_trusted_cli() from
# core/hooks/shared/session-coordination-guard.py and the leaf rule from
# core/hooks/shared/hook_common.py so a bundle hook is executed only from an
# independently trusted nils-cli installation (#615 review).
# ---------------------------------------------------------------------------

def resolves_within_its_directory(lexical, resolved):
    anchored = os.path.join(
        os.path.realpath(os.path.dirname(lexical)), os.path.basename(lexical)
    )
    return resolved == anchored


def default_trusted_installation(lexical, resolved):
    for prefix in ("/opt/homebrew", "/home/linuxbrew/.linuxbrew", "/usr/local"):
        cellar = os.path.join(prefix, "Cellar", "nils-cli")
        # The reported bundle path lives inside the Cellar; a prefix bin entry
        # that resolves into the same Cellar is the same installation.
        if os.path.commonpath((resolved, cellar)) == cellar:
            return True
        if os.path.dirname(lexical) == os.path.join(prefix, "bin") and resolves_within_its_directory(
            lexical, resolved
        ):
            return True
    if os.path.dirname(lexical) == "/usr/bin" and resolves_within_its_directory(lexical, resolved):
        return True
    home_bin = os.path.realpath(
        os.path.expanduser(os.path.join("~", ".local", "nils-cli", "bin"))
    )
    if os.path.realpath(os.path.dirname(lexical)) == home_bin and resolves_within_its_directory(
        lexical, resolved
    ):
        return True
    return False


def trusted_installation(lexical):
    if not os.path.isabs(lexical):
        return False
    resolved = os.path.realpath(lexical)
    if not os.path.isfile(resolved) or not os.access(resolved, os.X_OK):
        return False
    # Only the bundle's own entrypoint qualifies, and trust is judged on the
    # resolved target: a link or a differently named program inside a trusted
    # directory is not the bundle hook and is never run (#615 review F2).
    if os.path.basename(resolved) != "agent-hook":
        return False
    if default_trusted_installation(lexical, resolved):
        return True
    configured = os.environ.get("AGENT_RUNTIME_TRUSTED_CLI_ROOT", "").strip()
    if not configured:
        return False
    # Configured roots are added to the defaults, never replace them: a host
    # that narrows the variable must not turn the real bundle installation
    # into "unknown" and silently skip the probe that would catch a refusal
    # (#615 review F6).
    directory = os.path.dirname(resolved)
    return any(
        directory == root or directory.startswith(root + os.sep)
        for root in (
            os.path.realpath(item)
            for item in configured.split(os.pathsep)
            if item.strip()
        )
    )


# Mirrors the probe table of tests/ci/test_hook_dispatch_budget.py: the
# PreToolUse tool matchers a real session drives constantly, for the products
# this kit's policy defines.
PROBE_GROUPS = (
    ("codex", "Bash"),
    ("codex", "Write"),
    ("codex", "Edit"),
    ("codex", "MultiEdit"),
    ("claude", "Bash"),
    ("claude", "Write"),
    ("claude", "Edit"),
    ("claude", "MultiEdit"),
)
BUDGET_ERROR = "dispatch-child-budget-exceeded"


def skip_check(reason):
    print(f"warn: {reason}; skipping the running-session hook compatibility check", file=sys.stderr)


def agent_session_sibling():
    # The bundle's agent-session ships beside its agent-hook (and the list
    # output's `nils_cli_bundle` points inside the same bundle directory), so
    # the syncing hook's sibling is the enumeration surface. The syncing
    # executable is already resolved through the sync's trusted CLI machinery;
    # enumeration is read-only, so a missing sibling can only lose the check,
    # never widen what the sync writes.
    candidate = os.path.join(os.path.dirname(os.path.abspath(executable)), "agent-session")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return None


def parse_envelope(text):
    try:
        document = json.loads(text)
    except json.JSONDecodeError:
        return None
    return document if isinstance(document, dict) else None


def error_code(document):
    error = document.get("error")
    if isinstance(error, dict) and error.get("code"):
        return str(error["code"])
    return "unknown"


def probe_bundle(hook, source, digest):
    """Probe one bundle's agent-hook against the staged new policy.

    Returns ("compatible" | "incompatible" | "unknown", reason). Only a
    validate refusal or a dispatch-budget breach is a proven incompatibility; a
    probe that fails for any other reason (including a timeout) proves nothing
    either way and reports unknown instead of a false green. An inconclusive
    group does not end the sweep: a later confirmed refusal takes precedence
    over every unknown (#615 review).
    """
    inconclusive = None
    with tempfile.TemporaryDirectory(prefix="agent-hook-compat-") as temporary:
        staged_policy = os.path.join(temporary, "policy.toml")
        with open(staged_policy, "wb") as handle:
            handle.write(source)
        config = os.path.join(temporary, "config.toml")
        with open(config, "w", encoding="utf-8") as handle:
            handle.write(
                'schema_version = "agent-hook.config.v1"\n\n'
                "[policy]\n"
                f"path = {json.dumps(staged_policy)}\n"
                f"digest = {json.dumps(digest)}\n"
            )
        state = os.path.join(temporary, "state")

        def run(arguments, payload=None):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("check deadline exceeded")
            completed = subprocess.run(
                [hook, *arguments, "--config", config, "--state-dir", state, "--format", "json"],
                input=payload,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                cwd=temporary,
                env={**os.environ, "AGENT_RUNTIME_KIT_HOOK_PHASE": "budget-probe"},
                timeout=min(remaining, CALL_TIMEOUT_SECONDS),
            )
            return parse_envelope(completed.stdout)

        try:
            validated = run(["validate"])
        except (TimeoutError, subprocess.TimeoutExpired):
            return "unknown", "validate timed out"
        if validated is None:
            return "unknown", "validate produced no JSON envelope"
        if validated.get("ok") is not True:
            return "incompatible", f"validate rejected: {error_code(validated)}"
        for product, tool in PROBE_GROUPS:
            payload = json.dumps({
                "hook_event_name": "PreToolUse",
                "tool_name": tool,
                "cwd": temporary,
                "tool_input": {"command": "echo probe", "file_path": "README.md"},
            })
            try:
                probed = run(["dispatch", "--product", product], payload)
            except (TimeoutError, subprocess.TimeoutExpired):
                inconclusive = inconclusive or f"dispatch {product}/{tool} timed out"
                continue
            if probed is None:
                inconclusive = inconclusive or f"dispatch {product}/{tool} produced no JSON envelope"
                continue
            if probed.get("ok") is True:
                continue
            code = error_code(probed)
            if code == BUDGET_ERROR:
                return "incompatible", f"dispatch budget exceeded for {product}/{tool}: {code}"
            inconclusive = inconclusive or f"dispatch {product}/{tool} inconclusive: {code}"
    if inconclusive is not None:
        return "unknown", inconclusive
    return "compatible", ""


def check_running_session_compatibility(source, digest):
    agent_session = agent_session_sibling()
    if agent_session is None:
        skip_check("agent-session is unavailable beside the syncing agent-hook")
        return
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("check deadline exceeded")
        completed = subprocess.run(
            [agent_session, "list", "--format", "json"],
            capture_output=True, check=False,
            encoding="utf-8", errors="replace",
            timeout=min(remaining, CALL_TIMEOUT_SECONDS),
        )
    except (TimeoutError, subprocess.TimeoutExpired):
        skip_check("agent-session list timed out")
        return
    listed = parse_envelope(completed.stdout) if completed.returncode == 0 else None
    if listed is None or listed.get("ok") is not True or not isinstance(listed.get("data"), list):
        skip_check("agent-session list failed")
        return
    sessions = [row for row in listed["data"] if isinstance(row, dict) and row.get("status") == "running"]
    if not sessions:
        print("agent-hook session compatibility: no running sessions")
        return
    if all("nils_cli_bundle" not in row for row in sessions):
        skip_check("agent-session does not report session bundles (nils-cli 1.47.19 or newer is required)")
        return

    bundles = {}
    unknown = []
    for row in sessions:
        session_id = str(row.get("id") or "?")
        bundle = row.get("nils_cli_bundle")
        if not isinstance(bundle, dict) or not bundle.get("version") or not bundle.get("agent_hook"):
            unknown.append(session_id)
            print(f"agent-hook session compatibility: session {session_id} -> unknown (bundle unknown)")
            continue
        hook = str(bundle["agent_hook"])
        entry = bundles.setdefault(hook, {"version": str(bundle["version"]), "sessions": []})
        entry["sessions"].append(session_id)

    incompatible = []
    incompatible_sessions = 0
    compatible_count = 0
    for hook in sorted(bundles):
        entry = bundles[hook]
        names = ",".join(entry["sessions"])
        if not (os.path.isfile(hook) and os.access(hook, os.X_OK)):
            unknown.extend(entry["sessions"])
            print(f"agent-hook session compatibility: sessions {names} bundle {entry['version']} -> unknown (agent-hook is not executable)")
            continue
        if not trusted_installation(hook):
            # An executable outside a trusted nils-cli installation is not run:
            # executing a path merely because a listing named it would hand the
            # sync's environment to an arbitrary binary (#615 review).
            unknown.extend(entry["sessions"])
            print(f"agent-hook session compatibility: sessions {names} bundle {entry['version']} -> unknown (agent-hook is not in a trusted nils-cli installation)")
            continue
        if deadline - time.monotonic() <= 0:
            unknown.extend(entry["sessions"])
            print(f"agent-hook session compatibility: sessions {names} bundle {entry['version']} -> unknown (check deadline exceeded)")
            continue
        status, reason = probe_bundle(hook, source, digest)
        if status == "compatible":
            compatible_count += len(entry["sessions"])
            print(f"agent-hook session compatibility: sessions {names} bundle {entry['version']} -> compatible")
        elif status == "incompatible":
            incompatible.append((names, entry["version"], hook, reason))
            incompatible_sessions += len(entry["sessions"])
        else:
            unknown.extend(entry["sessions"])
            print(f"agent-hook session compatibility: sessions {names} bundle {entry['version']} -> unknown ({reason})")

    print(
        "agent-hook session compatibility: "
        f"sessions={len(sessions)} compatible={compatible_count} "
        f"unknown={len(unknown)} incompatible={incompatible_sessions}"
    )
    if not incompatible:
        return
    listing = "\n".join(
        f"  sessions {names} (bundle {version}, {hook}): {reason}"
        for names, version, hook, reason in incompatible
    )
    if allow_incompatible_sessions:
        print(
            "warn: continuing because --allow-incompatible-hook-sessions was given; "
            "the listed sessions may refuse prompts until restarted:\n"
            f"{listing}",
            file=sys.stderr,
        )
        return
    if removal:
        print(
            "warn: running session agent-hook refuses the new policy; skipping the "
            "policy publication and removing the ingress with the current policy:\n"
            f"{listing}",
            file=sys.stderr,
        )
        raise SystemExit(10)
    print(f"error: running session agent-hook refuses the new policy:\n{listing}", file=sys.stderr)
    print(
        "error: re-run with --allow-incompatible-hook-sessions to write the policy "
        "anyway; the listed sessions may refuse prompts until restarted",
        file=sys.stderr,
    )
    raise SystemExit(1)


def run_compatibility_check():
    source_bytes = read_source_policy()
    digest = "sha256:" + hashlib.sha256(source_bytes).hexdigest()
    if read_installed_policy() == source_bytes:
        # Only a changed policy can break a session; an unchanged one is already
        # served by every running bundle.
        raise SystemExit(0)
    check_running_session_compatibility(source_bytes, digest)


try:
    run_compatibility_check()
except Exception as error:
    # The check must never block its own recovery path: in removal mode any
    # unexpected failure (an unusable syncing hook, undecodable output, a
    # missing executable) skips the publication and lets the sync remove the
    # ingress with the current policy (#615 review F5). Deliberate verdicts
    # (SystemExit 0/1/10) pass through untouched.
    if removal:
        print(
            "warn: the running-session hook compatibility check could not complete "
            f"({error}); skipping the policy publication and removing the ingress "
            "with the current policy",
            file=sys.stderr,
        )
        raise SystemExit(10)
    raise SystemExit(str(error))
PY
}

agent_hook_setup_json_value() {
  local field="$1"
  runtime_python -c '
import json
import sys

field = sys.argv[1]
document = json.load(sys.stdin)
if document.get("schema_version") != "cli.agent-hook.setup.v1" or document.get("ok") is not True:
    raise SystemExit("agent-hook setup returned an invalid success envelope")
data = document.get("data")
if not isinstance(data, dict) or data.get("schema_version") != "agent-hook.setup-result.v1":
    raise SystemExit("agent-hook setup returned an invalid result payload")
value = data.get(field)
if not isinstance(value, (str, bool)):
    raise SystemExit(f"agent-hook setup result is missing {field}")
print(str(value).lower() if isinstance(value, bool) else value)
' "$field"
}

sync_agent_hook_setup() {
  local product="$1"
  local action="${2:-}"
  local preview_json
  local apply_json
  local plan_digest
  local configured
  local expected_configured="true"
  local apply_action="--apply"
  local apply_status

  if [ -n "$action" ] && [ "$action" != "--remove" ]; then
    err "unsupported agent-hook setup action: $action"
    return 2
  fi
  if [ "$action" = "--remove" ]; then
    expected_configured="false"
    apply_action="--remove"
  fi

  log "syncing agent-hook setup product=$product action=${action:---add}"

  if [ "$APPLY" = "0" ]; then
    run_cmd "$AGENT_HOOK_EXECUTABLE" setup \
      --config "$AGENT_HOOK_CONFIG" \
      --state-dir "$AGENT_HOOK_STATE_DIR" \
      --product "$product" \
      ${action:+"$action"} \
      --dry-run \
      --format json
    print_cmd "$AGENT_HOOK_EXECUTABLE" setup \
      --config "$AGENT_HOOK_CONFIG" \
      --state-dir "$AGENT_HOOK_STATE_DIR" \
      --product "$product" \
      "$apply_action" \
      --expected-plan-digest '<preview.data.plan_digest>' \
      --format json
    return 0
  fi

  print_cmd "$AGENT_HOOK_EXECUTABLE" setup \
    --config "$AGENT_HOOK_CONFIG" \
    --state-dir "$AGENT_HOOK_STATE_DIR" \
    --product "$product" \
    ${action:+"$action"} \
    --dry-run \
    --format json
  if preview_json="$("$AGENT_HOOK_EXECUTABLE" setup \
    --config "$AGENT_HOOK_CONFIG" \
    --state-dir "$AGENT_HOOK_STATE_DIR" \
    --product "$product" \
    ${action:+"$action"} \
    --dry-run \
    --format json)"; then
    :
  else
    apply_status=$?
    [ -n "$preview_json" ] && printf '%s\n' "$preview_json" >&2
    return "$apply_status"
  fi
  if plan_digest="$(printf '%s\n' "$preview_json" | agent_hook_setup_json_value plan_digest)"; then
    :
  else
    return $?
  fi

  print_cmd "$AGENT_HOOK_EXECUTABLE" setup \
    --config "$AGENT_HOOK_CONFIG" \
    --state-dir "$AGENT_HOOK_STATE_DIR" \
    --product "$product" \
    "$apply_action" \
    --expected-plan-digest "$plan_digest" \
    --format json
  if apply_json="$("$AGENT_HOOK_EXECUTABLE" setup \
    --config "$AGENT_HOOK_CONFIG" \
    --state-dir "$AGENT_HOOK_STATE_DIR" \
    --product "$product" \
    "$apply_action" \
    --expected-plan-digest "$plan_digest" \
    --format json)"; then
    :
  else
    apply_status=$?
    [ -n "$apply_json" ] && printf '%s\n' "$apply_json" >&2
    return "$apply_status"
  fi
  if configured="$(printf '%s\n' "$apply_json" | agent_hook_setup_json_value configured)"; then
    :
  else
    return $?
  fi
  if [ "$configured" != "$expected_configured" ]; then
    printf '%s\n' "$apply_json" >&2
    err "agent-hook setup did not converge product=$product action=${action:---add}"
    return 1
  fi
  printf '%s\n' "$apply_json"
}

agent_hook_provider_path() {
  case "$1" in
    codex) printf '%s\n' "${CODEX_HOME:-$HOME/.codex}/config.toml" ;;
    claude) printf '%s\n' "$HOME/.claude/settings.json" ;;
    *)
      err "unknown product: $1"
      return 2
      ;;
  esac
}

# agent-hook resolves the Claude provider config from CLAUDE_CONFIG_DIR when it
# is set, but every Claude surface this script owns targets the live home
# (product_live_home claude -> $HOME/.claude, agent_hook_provider_path ->
# $HOME/.claude/settings.json). An account directory whose settings.json is a
# symlink therefore fails agent-hook setup with provider-config-untrusted after
# the migration has begun (#387). Pin the override to the live home when the
# symlink already points at the live file; otherwise name the cause and the
# workaround before anything mutates.
resolve_claude_config_dir_override() {
  local live_home
  local live_settings
  local override_settings
  local override_target

  if [ -z "${CLAUDE_CONFIG_DIR:-}" ]; then
    return 0
  fi
  live_home="$(product_live_home claude)"
  live_settings="$live_home/settings.json"
  override_settings="$CLAUDE_CONFIG_DIR/settings.json"
  if [ ! -L "$override_settings" ]; then
    # Absent or regular settings.json: agent-hook trusts it as-is.
    return 0
  fi
  # Resolve the symlink target, then compare file identity (-ef) instead of
  # path strings: MSYS/macOS path spellings of the same file differ.
  override_target="$(runtime_python -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$override_settings")"
  if [ -e "$live_settings" ] && [ ! -L "$live_settings" ] && [ "$override_target" -ef "$live_settings" ]; then
    log "CLAUDE_CONFIG_DIR=$CLAUDE_CONFIG_DIR exposes settings.json through a symlink to the live home; pinning CLAUDE_CONFIG_DIR=$live_home for managed surfaces (#387)"
    export CLAUDE_CONFIG_DIR="$live_home"
    return 0
  fi
  if [ "$APPLY" = "1" ]; then
    err "CLAUDE_CONFIG_DIR=$CLAUDE_CONFIG_DIR exposes $override_settings as a symlink agent-hook cannot trust (provider-config-untrusted); managed surfaces target the live home $live_home."
    err "workaround: unset CLAUDE_CONFIG_DIR so agent-hook targets $live_home, or replace the symlink with a regular settings.json."
    return 1
  fi
  warn "CLAUDE_CONFIG_DIR=$CLAUDE_CONFIG_DIR exposes $override_settings as a symlink agent-hook cannot trust (provider-config-untrusted); agent-hook setup would fail after the migration begins (#387). Workaround: unset CLAUDE_CONFIG_DIR or replace the symlink with a regular settings.json."
  return 0
}

agent_hook_cutover_state() {
  local product="$1"
  local action="$2"
  local provider_path
  local migration_root="$AGENT_HOOK_STATE_DIR/runtime-kit-migration-v1"

  if ! provider_path="$(agent_hook_provider_path "$product")"; then
    return 0
  fi

  print_cmd "${RUNTIME_PYTHON:-python3}" - "$migration_root" "$product" "$provider_path" "$action"
  runtime_python - "$migration_root" "$product" "$provider_path" "$action" <<'PY'
import hashlib
import json
import os
import stat
import sys
import tempfile

migration_root, product, provider_path, action = sys.argv[1:5]
owner = os.getuid()
product_root = os.path.join(migration_root, product)
pending_path = os.path.join(product_root, "pending.json")
committed_path = os.path.join(product_root, "committed.json")
original_path = os.path.join(product_root, "original.bin")


def trusted_directory(path, *, required=False):
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        if required:
            raise SystemExit(f"required runtime-kit rollback directory is unavailable: {path}")
        return None
    if not stat.S_ISDIR(metadata.st_mode):
        raise SystemExit(f"runtime-kit rollback refuses non-directory path: {path}")
    if metadata.st_uid != owner or metadata.st_mode & 0o022:
        raise SystemExit(f"runtime-kit rollback refuses unsafe directory metadata: {path}")
    return metadata


def ensure_private_directory(path):
    if trusted_directory(path) is None:
        os.makedirs(path, mode=0o700)
    os.chmod(path, 0o700)


def trusted_regular(path, *, required=False, maximum=1024 * 1024):
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        if required:
            raise SystemExit(f"required runtime-kit rollback file is unavailable: {path}")
        return None
    if not stat.S_ISREG(metadata.st_mode):
        raise SystemExit(f"runtime-kit rollback refuses non-regular file: {path}")
    if metadata.st_uid != owner or metadata.st_nlink != 1 or metadata.st_mode & 0o022:
        raise SystemExit(f"runtime-kit rollback refuses unsafe file metadata: {path}")
    if metadata.st_size > maximum:
        raise SystemExit(f"runtime-kit rollback file exceeds {maximum} bytes: {path}")
    return metadata


def read_file(path, *, required=False):
    metadata = trusted_regular(path, required=required)
    if metadata is None:
        return None, None
    with open(path, "rb") as handle:
        return handle.read(), metadata


def atomic_write(path, data, mode=0o600):
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".runtime-kit-rollback.", dir=directory)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def load_metadata(path):
    raw, _ = read_file(path, required=True)
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SystemExit(f"invalid runtime-kit rollback metadata: {error}")
    required = {"schema_version", "product", "provider_path", "original"}
    if not isinstance(data, dict) or not required.issubset(data):
        raise SystemExit("invalid runtime-kit rollback metadata shape")
    if data["schema_version"] != "agent-runtime-kit.hook-rollback.v1":
        raise SystemExit("unsupported runtime-kit rollback metadata schema")
    if data["product"] != product or data["provider_path"] != provider_path:
        raise SystemExit("runtime-kit rollback metadata does not match provider")
    return data


def fingerprint(path):
    raw, metadata = read_file(path)
    if raw is None:
        return {"exists": False, "sha256": None}
    return {
        "exists": True,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "mode": stat.S_IMODE(metadata.st_mode),
    }


def restore_original(metadata):
    original = metadata["original"]
    if original.get("exists") is True:
        raw, _ = read_file(original_path, required=True)
        if hashlib.sha256(raw).hexdigest() != original.get("sha256"):
            raise SystemExit("runtime-kit rollback payload digest mismatch")
        os.makedirs(os.path.dirname(provider_path), mode=0o700, exist_ok=True)
        atomic_write(provider_path, raw, int(original["mode"]))
    elif original.get("exists") is False:
        trusted_regular(provider_path)
        try:
            os.unlink(provider_path)
        except FileNotFoundError:
            pass
    else:
        raise SystemExit("invalid runtime-kit rollback original state")


def cleanup():
    for path in (pending_path, committed_path, original_path):
        if os.path.lexists(path):
            trusted_regular(path, required=True)
            os.unlink(path)
    try:
        os.rmdir(product_root)
    except FileNotFoundError:
        pass
    try:
        os.rmdir(migration_root)
    except OSError:
        pass


state_dir = os.path.dirname(migration_root)
if os.path.lexists(state_dir):
    trusted_directory(state_dir, required=True)
if os.path.lexists(migration_root):
    trusted_directory(migration_root, required=True)
if os.path.lexists(product_root):
    trusted_directory(product_root, required=True)

if action == "begin":
    if os.path.exists(committed_path):
        load_metadata(committed_path)
        print(f"agent-hook rollback retained product={product}")
        raise SystemExit(0)
    if os.path.exists(pending_path):
        raise SystemExit(
            f"incomplete agent-hook cutover requires recovery before retry: {pending_path}"
        )
    original, _ = read_file(provider_path)
    original_state = fingerprint(provider_path)
    record = {
        "schema_version": "agent-runtime-kit.hook-rollback.v1",
        "product": product,
        "provider_path": provider_path,
        "original": original_state,
    }
    ensure_private_directory(state_dir)
    ensure_private_directory(migration_root)
    ensure_private_directory(product_root)
    if original is not None:
        atomic_write(original_path, original)
    atomic_write(pending_path, (json.dumps(record, sort_keys=True) + "\n").encode())
    print(f"agent-hook rollback captured product={product}")
elif action == "discard":
    if os.path.exists(pending_path):
        load_metadata(pending_path)
        cleanup()
    print(f"agent-hook rollback discarded product={product}")
elif action == "rollback":
    if os.path.exists(pending_path):
        metadata = load_metadata(pending_path)
        restore_original(metadata)
        cleanup()
    print(f"agent-hook rollback restored pending product={product}")
elif action == "complete":
    if os.path.exists(committed_path):
        load_metadata(committed_path)
        print(f"agent-hook rollback already committed product={product}")
        raise SystemExit(0)
    metadata = load_metadata(pending_path)
    metadata["post_cutover"] = fingerprint(provider_path)
    atomic_write(committed_path, (json.dumps(metadata, sort_keys=True) + "\n").encode())
    os.unlink(pending_path)
    print(f"agent-hook rollback committed product={product}")
elif action == "preflight-remove":
    if not os.path.exists(committed_path):
        print(f"agent-hook rollback absent product={product}")
        raise SystemExit(0)
    metadata = load_metadata(committed_path)
    if metadata.get("post_cutover") != fingerprint(provider_path):
        raise SystemExit(
            "agent-hook remove refuses provider drift after cutover; preserve newer ownership and review manually"
        )
    print(f"agent-hook rollback remove preflight ok product={product}")
elif action == "restore-committed":
    if os.path.exists(committed_path):
        metadata = load_metadata(committed_path)
        restore_original(metadata)
        cleanup()
    print(f"agent-hook rollback restored committed product={product}")
else:
    raise SystemExit(f"unsupported runtime-kit rollback action: {action}")
PY
}

prepare_agent_hook_cutover() {
  local product="$1"
  local status

  if [ "$APPLY" = "0" ]; then
    sync_agent_hook_setup "$product"
    return $?
  fi

  if agent_hook_cutover_state "$product" begin; then
    :
  else
    return $?
  fi
  if sync_agent_hook_setup "$product"; then
    return 0
  else
    status=$?
  fi
  agent_hook_cutover_state "$product" discard
  return "$status"
}

complete_agent_hook_cutover() {
  local product="$1"
  if [ "$APPLY" = "1" ]; then
    agent_hook_cutover_state "$product" complete
  fi
}

rollback_agent_hook_cutover() {
  local product="$1"
  if [ "$APPLY" = "1" ]; then
    agent_hook_cutover_state "$product" rollback
  fi
}

remove_agent_hook_cutover() {
  local product="$1"
  local status

  if [ "$APPLY" = "0" ]; then
    sync_agent_hook_setup "$product" --remove
    return $?
  fi

  agent_hook_cutover_state "$product" preflight-remove
  if sync_agent_hook_setup "$product" --remove; then
    agent_hook_cutover_state "$product" restore-committed
    return 0
  else
    status=$?
  fi
  return "$status"
}

sync_claude_settings() {
  local live_home="$1"
  local settings_path="$live_home/settings.json"

  log "syncing Claude settings live_home=$live_home"
  print_cmd "${RUNTIME_PYTHON:-python3}" - "$settings_path" "$APPLY" \
    "$CLAUDE_AGENTS_MD_PLUGIN" "$CLAUDE_AGENTS_MD_INSTRUCTION_FILES"
  runtime_python - "$settings_path" "$APPLY" \
    "$CLAUDE_AGENTS_MD_PLUGIN" "$CLAUDE_AGENTS_MD_INSTRUCTION_FILES" <<'PY'
import json
import os
import stat
import sys
import tempfile

settings_path, apply_flag, agents_md_plugin, instruction_files = sys.argv[1:5]


def load_settings(path):
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise SystemExit(f"Claude settings root must be a JSON object: {path}")
    return data


def ensure_agents_md_setting(settings):
    node = settings
    for key, label in (
        ("pluginConfigs", "pluginConfigs"),
        (agents_md_plugin, f"pluginConfigs.{agents_md_plugin}"),
        ("options", f"pluginConfigs.{agents_md_plugin}.options"),
    ):
        node = node.setdefault(key, {})
        if not isinstance(node, dict):
            raise SystemExit(f"Claude settings {label} must be a JSON object: {settings_path}")
    node["instructionFiles"] = instruction_files


def default_auto_memory_off(settings):
    # Only the absent key is defaulted, so an explicit autoMemoryEnabled: true
    # (the documented way to re-enable) survives every later sync.
    settings.setdefault("autoMemoryEnabled", False)


settings = load_settings(settings_path)
if "hooks" in settings and not isinstance(settings["hooks"], dict):
    raise SystemExit(f"Claude settings hooks block must be a JSON object: {settings_path}")

ensure_agents_md_setting(settings)
default_auto_memory_off(settings)
summary = f"agents_md_instruction_files={instruction_files} target={settings_path}"

if apply_flag != "1":
    print(f"claude settings dry-run: {summary}")
    raise SystemExit(0)

settings_dir = os.path.dirname(settings_path)
os.makedirs(settings_dir, exist_ok=True)
mode = stat.S_IMODE(os.stat(settings_path).st_mode) if os.path.exists(settings_path) else 0o600
fd, tmp_path = tempfile.mkstemp(prefix=".settings.json.", dir=settings_dir)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(settings, handle, indent=2)
        handle.write("\n")
        handle.flush()
        os.fchmod(handle.fileno(), mode)
    os.replace(tmp_path, settings_path)
except BaseException:
    os.unlink(tmp_path)
    raise
print(f"claude settings synced: {summary}")
PY
}

verify_claude_agents_md_setting() {
  local live_home="$1"
  local settings_path="$live_home/settings.json"

  runtime_python - "$settings_path" "$CLAUDE_AGENTS_MD_PLUGIN" "$CLAUDE_AGENTS_MD_INSTRUCTION_FILES" <<'PY'
import json
import sys

settings_path, agents_md_plugin, expected = sys.argv[1:4]
actual = None
try:
    with open(settings_path, encoding="utf-8") as handle:
        node = json.load(handle)
    for key in ("pluginConfigs", agents_md_plugin, "options", "instructionFiles"):
        node = node.get(key) if isinstance(node, dict) else None
    actual = node
except (OSError, ValueError):
    pass
if actual != expected:
    print(
        f"claude agents-md setting missing: expected pluginConfigs.{agents_md_plugin}"
        f".options.instructionFiles={expected} actual={actual!r} target={settings_path}",
        file=sys.stderr,
    )
    raise SystemExit(1)
print(f"claude agents-md setting verified: instructionFiles={expected} target={settings_path}")
PY
}

claude_marketplace_json_path() {
  local live_home="$1"
  local live_marketplace="$live_home/.claude-plugin/marketplace.json"
  local source_marketplace="$SOURCE_ROOT/targets/claude/.claude-plugin/marketplace.json"

  if [ -f "$source_marketplace" ]; then
    printf '%s\n' "$source_marketplace"
    return 0
  fi

  if [ -f "$live_marketplace" ]; then
    printf '%s\n' "$live_marketplace"
    return 0
  fi

  err "missing Claude marketplace manifest: $live_marketplace (or source fallback $source_marketplace)"
  return 1
}

claude_marketplace_name() {
  local marketplace_json="$1"
  runtime_python - "$marketplace_json" <<'PY'
import json
import re
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
name = data.get("name")
if not isinstance(name, str) or not name:
    raise SystemExit(f"Claude marketplace manifest missing non-empty name: {sys.argv[1]}")
print(name)
PY
}

claude_marketplace_plugins() {
  local marketplace_json="$1"
  runtime_python - "$marketplace_json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
plugins = data.get("plugins")
if not isinstance(plugins, list):
    raise SystemExit(f"Claude marketplace manifest plugins must be a list: {sys.argv[1]}")
for entry in plugins:
    if not isinstance(entry, dict):
        raise SystemExit(f"Claude marketplace plugin entry must be an object: {sys.argv[1]}")
    name = entry.get("name")
    if not isinstance(name, str) or not name:
        raise SystemExit(f"Claude marketplace plugin entry missing non-empty name: {sys.argv[1]}")
    print(name)
PY
}

claude_materialized_marketplace_home() {
  local state_home="$1"
  local marketplace="$2"

  case "$marketplace" in
    "" | *[!A-Za-z0-9._-]*)
      err "unsafe Claude marketplace name for state path: $marketplace"
      return 1
      ;;
  esac

  printf '%s\n' "$state_home/plugin-marketplaces/$marketplace"
}

materialize_claude_plugin_marketplace() {
  local marketplace_json="$1"
  local materialized_home="$2"

  log "materializing Claude plugin marketplace source=$marketplace_json target=$materialized_home"
  print_cmd "${RUNTIME_PYTHON:-python3}" - "$SOURCE_ROOT" "$marketplace_json" "$materialized_home" "$APPLY"
  runtime_python - "$SOURCE_ROOT" "$marketplace_json" "$materialized_home" "$APPLY" <<'PY'
import json
import os
import shutil
import sys

source_root, marketplace_json, materialized_home, apply_flag = sys.argv[1:5]


def load_marketplace(path):
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    plugins = data.get("plugins")
    if not isinstance(plugins, list):
        raise SystemExit(f"Claude marketplace manifest plugins must be a list: {path}")
    names = []
    for entry in plugins:
        if not isinstance(entry, dict):
            raise SystemExit(f"Claude marketplace plugin entry must be an object: {path}")
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise SystemExit(f"Claude marketplace plugin entry missing non-empty name: {path}")
        if any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for ch in name):
            raise SystemExit(f"Claude marketplace plugin entry has unsafe name: {name}")
        names.append(name)
    return names


plugin_names = load_marketplace(marketplace_json)
if apply_flag != "1":
    print(f"claude plugin marketplace materialize dry-run: target={materialized_home} plugins={len(plugin_names)}")
    raise SystemExit(0)

tmp_home = materialized_home + ".tmp"
if os.path.exists(tmp_home):
    shutil.rmtree(tmp_home)
os.makedirs(os.path.join(tmp_home, ".claude-plugin"), exist_ok=True)
os.makedirs(os.path.join(tmp_home, "plugins"), exist_ok=True)
shutil.copy2(marketplace_json, os.path.join(tmp_home, ".claude-plugin", "marketplace.json"))

for plugin in plugin_names:
    build_plugin = os.path.join(source_root, "build", "claude", "plugins", plugin)
    target_manifest = os.path.join(source_root, "targets", "claude", "plugins", plugin, ".claude-plugin")
    dest_plugin = os.path.join(tmp_home, "plugins", plugin)
    dest_manifest = os.path.join(dest_plugin, ".claude-plugin")

    if not os.path.isdir(build_plugin):
        raise SystemExit(f"missing rendered Claude plugin tree: {build_plugin}")
    if not os.path.isdir(target_manifest):
        raise SystemExit(f"missing Claude plugin manifest tree: {target_manifest}")

    shutil.copytree(build_plugin, dest_plugin, symlinks=False)
    if os.path.exists(dest_manifest):
        shutil.rmtree(dest_manifest)
    shutil.copytree(target_manifest, dest_manifest, symlinks=False)

for root, dirs, files in os.walk(tmp_home):
    for name in dirs + files:
        path = os.path.join(root, name)
        if os.path.islink(path):
            raise SystemExit(f"materialized Claude marketplace contains symlink: {path}")

os.makedirs(os.path.dirname(materialized_home), exist_ok=True)
if os.path.exists(materialized_home):
    shutil.rmtree(materialized_home)
os.replace(tmp_home, materialized_home)
print(f"claude plugin marketplace materialized: target={materialized_home} plugins={len(plugin_names)}")
PY
}

claude_marketplace_registered() {
  local marketplaces_json="$1"
  local marketplace="$2"

  runtime_python - "$marketplaces_json" "$marketplace" <<'PY'
import json
import sys

try:
    data = json.loads(sys.argv[1])
except json.JSONDecodeError:
    raise SystemExit(1)
marketplace = sys.argv[2]
for entry in data:
    if isinstance(entry, dict) and entry.get("name") == marketplace:
        raise SystemExit(0)
raise SystemExit(1)
PY
}

claude_installed_plugin_refs_for_marketplace() {
  local installed_json="$1"
  local marketplace="$2"

  runtime_python - "$installed_json" "$marketplace" <<'PY'
import json
import re
import sys

try:
    data = json.loads(sys.argv[1])
except json.JSONDecodeError:
    raise SystemExit(1)
marketplace = sys.argv[2]
name_re = re.compile(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?")
if name_re.fullmatch(marketplace) is None:
    raise SystemExit("managed Claude marketplace name has invalid syntax")
suffix = "@" + marketplace
for entry in data:
    if not isinstance(entry, dict) or entry.get("scope") != "user":
        continue
    plugin_ref = entry.get("id")
    if not isinstance(plugin_ref, str) or not plugin_ref.endswith(suffix):
        continue
    plugin_name, separator, plugin_marketplace = plugin_ref.rpartition("@")
    if (
        separator != "@"
        or plugin_marketplace != marketplace
        or name_re.fullmatch(plugin_name) is None
    ):
        raise SystemExit("installed Claude plugin id for managed marketplace has invalid syntax")
    print(plugin_ref)
PY
}

validate_claude_marketplace_registry_json() {
  local marketplaces_json="$1"

  runtime_python - "$marketplaces_json" <<'PY'
import json
import re
import sys

try:
    data = json.loads(sys.argv[1])
except json.JSONDecodeError:
    raise SystemExit("Claude marketplace registry returned invalid JSON")
if not isinstance(data, list):
    raise SystemExit("Claude marketplace registry must be a list")
name_re = re.compile(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?")
for entry in data:
    if not isinstance(entry, dict):
        raise SystemExit("Claude marketplace registry entry must be an object")
    name = entry.get("name")
    if not isinstance(name, str) or name_re.fullmatch(name) is None:
        raise SystemExit("Claude marketplace registry entry has invalid name")
PY
}

preflight_claude_plugin_registry() {
  local live_home="$1"
  local marketplace_json
  local marketplace
  local installed_json
  local installed_refs
  local marketplaces_json

  [ "$APPLY" = "1" ] || return 0
  if ! command -v claude >/dev/null 2>&1; then
    CLAUDE_PLUGIN_STATUS="skipped"
    CLAUDE_PLUGIN_PREFLIGHT_DONE=1
    log "claude plugin registry preflight skipped (claude binary not on PATH)"
    return 0
  fi

  marketplace_json="$(claude_marketplace_json_path "$live_home")"
  marketplace="$(claude_marketplace_name "$marketplace_json")"
  installed_json="$(claude plugins list --json)"
  if ! installed_refs="$(claude_installed_plugin_refs_for_marketplace "$installed_json" "$marketplace")"; then
    CLAUDE_PLUGIN_STATUS="failed-invalid-installed-ref"
    err "Claude plugin registry returned an invalid installed plugin id for the managed marketplace; refusing refresh."
    return 1
  fi
  marketplaces_json="$(claude plugin marketplace list --json)"
  if ! validate_claude_marketplace_registry_json "$marketplaces_json"; then
    CLAUDE_PLUGIN_STATUS="failed-invalid-marketplace-registry"
    err "Claude plugin registry returned invalid marketplace data; refusing refresh."
    return 1
  fi

  CLAUDE_PREFLIGHT_MARKETPLACE="$marketplace"
  CLAUDE_PREFLIGHT_INSTALLED_REFS="$installed_refs"
  CLAUDE_PREFLIGHT_MARKETPLACES_JSON="$marketplaces_json"
  CLAUDE_PLUGIN_PREFLIGHT_DONE=1
  log "claude plugin registry preflight passed marketplace=$marketplace"
}

sync_claude_plugin_registry() {
  local live_home="$1"
  local state_home="$2"
  local marketplace_json
  local marketplace
  local materialized_home
  local marketplaces_json=""
  local installed_json=""
  local installed_refs=""
  local plugin_ref
  local plugin
  local plugin_count=0
  local refresh_count=0

  marketplace_json="$(claude_marketplace_json_path "$live_home")"
  marketplace="$(claude_marketplace_name "$marketplace_json")"
  materialized_home="$(claude_materialized_marketplace_home "$state_home" "$marketplace")"

  if [ "$APPLY" = "1" ] && ! command -v claude >/dev/null 2>&1; then
    CLAUDE_PLUGIN_STATUS="skipped"
    log "claude plugin registry skipped (claude binary not on PATH)"
    return 0
  fi

  if [ "$APPLY" = "1" ] && {
    [ "$CLAUDE_PLUGIN_PREFLIGHT_DONE" != "1" ] ||
      [ "$CLAUDE_PREFLIGHT_MARKETPLACE" != "$marketplace" ]
  }; then
    preflight_claude_plugin_registry "$live_home" || return $?
  fi

  materialize_claude_plugin_marketplace "$marketplace_json" "$materialized_home"

  log "syncing Claude plugin registry marketplace=$marketplace source=$materialized_home"
  if [ "$APPLY" = "1" ]; then
    installed_refs="$CLAUDE_PREFLIGHT_INSTALLED_REFS"
    while IFS= read -r plugin_ref; do
      [ -n "$plugin_ref" ] || continue
      run_cmd claude plugin uninstall "$plugin_ref" --scope user --keep-data
      refresh_count=$((refresh_count + 1))
    done <<EOF_REFRESH_PLUGINS
$installed_refs
EOF_REFRESH_PLUGINS

    marketplaces_json="$CLAUDE_PREFLIGHT_MARKETPLACES_JSON"
    if claude_marketplace_registered "$marketplaces_json" "$marketplace"; then
      run_cmd claude plugin marketplace remove "$marketplace" --scope user
    fi
  else
    run_cmd claude plugin marketplace remove "$marketplace" --scope user
  fi
  run_cmd claude plugin marketplace add "$materialized_home" --scope user

  while IFS= read -r plugin; do
    [ -n "$plugin" ] || continue
    plugin_ref="$plugin@$marketplace"
    run_cmd claude plugin install "$plugin_ref" --scope user
    plugin_count=$((plugin_count + 1))
  done <<EOF_PLUGINS
$(claude_marketplace_plugins "$marketplace_json")
EOF_PLUGINS

  if [ "$APPLY" = "1" ]; then
    CLAUDE_PLUGIN_STATUS="installed"
  else
    CLAUDE_PLUGIN_STATUS="planned"
  fi
  log "claude plugin registry ${CLAUDE_PLUGIN_STATUS}: marketplace=$marketplace source=$materialized_home plugins=$plugin_count refreshed=$refresh_count"
}

codex_marketplace_json_path() {
  local live_home="$1"
  local live_marketplace="$live_home/.agents/plugins/marketplace.json"
  local source_marketplace="$SOURCE_ROOT/targets/codex/.agents/plugins/marketplace.json"

  if [ -f "$source_marketplace" ]; then
    printf '%s\n' "$source_marketplace"
    return 0
  fi

  if [ -f "$live_marketplace" ]; then
    printf '%s\n' "$live_marketplace"
    return 0
  fi

  err "missing Codex marketplace manifest: $live_marketplace (or source fallback $source_marketplace)"
  return 1
}

codex_marketplace_name() {
  local marketplace_json="$1"
  runtime_python - "$marketplace_json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
name = data.get("name")
if not isinstance(name, str) or not name:
    raise SystemExit(f"Codex marketplace manifest missing non-empty name: {sys.argv[1]}")
print(name)
PY
}

codex_marketplace_plugins() {
  local marketplace_json="$1"
  runtime_python - "$marketplace_json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
plugins = data.get("plugins")
if not isinstance(plugins, list):
    raise SystemExit(f"Codex marketplace manifest plugins must be a list: {sys.argv[1]}")
for entry in plugins:
    if not isinstance(entry, dict):
        raise SystemExit(f"Codex marketplace plugin entry must be an object: {sys.argv[1]}")
    name = entry.get("name")
    if not isinstance(name, str) or not name:
        raise SystemExit(f"Codex marketplace plugin entry missing non-empty name: {sys.argv[1]}")
    source = entry.get("source")
    if not isinstance(source, dict):
        raise SystemExit(f"Codex marketplace plugin {name} source must be an object: {sys.argv[1]}")
    if source.get("source") != "local":
        raise SystemExit(f"Codex marketplace plugin {name} source.source must be local: {sys.argv[1]}")
    expected_path = f"./plugins/{name}"
    if source.get("path") != expected_path:
        raise SystemExit(f"Codex marketplace plugin {name} source.path must be {expected_path}: {sys.argv[1]}")
    policy = entry.get("policy")
    if not isinstance(policy, dict):
        raise SystemExit(f"Codex marketplace plugin {name} policy must be an object: {sys.argv[1]}")
    if policy.get("installation") != "AVAILABLE":
        raise SystemExit(f"Codex marketplace plugin {name} policy.installation must be AVAILABLE: {sys.argv[1]}")
    if policy.get("authentication") != "ON_INSTALL":
        raise SystemExit(f"Codex marketplace plugin {name} policy.authentication must be ON_INSTALL: {sys.argv[1]}")
    category = entry.get("category")
    if not isinstance(category, str) or not category:
        raise SystemExit(f"Codex marketplace plugin {name} category must be a non-empty string: {sys.argv[1]}")
    print(name)
PY
}

codex_materialized_marketplace_home() {
  local state_home="$1"
  local marketplace="$2"

  case "$marketplace" in
    "" | *[!A-Za-z0-9._-]*)
      err "unsafe Codex marketplace name for state path: $marketplace"
      return 1
      ;;
  esac

  printf '%s\n' "$state_home/plugin-marketplaces/$marketplace"
}

materialize_codex_plugin_marketplace() {
  local marketplace_json="$1"
  local materialized_home="$2"

  log "materializing Codex plugin marketplace source=$marketplace_json target=$materialized_home"
  print_cmd "${RUNTIME_PYTHON:-python3}" - "$SOURCE_ROOT" "$marketplace_json" "$materialized_home" "$APPLY"
  runtime_python - "$SOURCE_ROOT" "$marketplace_json" "$materialized_home" "$APPLY" <<'PY'
import json
import os
import shutil
import sys

source_root, marketplace_json, materialized_home, apply_flag = sys.argv[1:5]


def load_marketplace(path):
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    plugins = data.get("plugins")
    if not isinstance(plugins, list):
        raise SystemExit(f"Codex marketplace manifest plugins must be a list: {path}")
    names = []
    for entry in plugins:
        if not isinstance(entry, dict):
            raise SystemExit(f"Codex marketplace plugin entry must be an object: {path}")
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise SystemExit(f"Codex marketplace plugin entry missing non-empty name: {path}")
        if any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for ch in name):
            raise SystemExit(f"Codex marketplace plugin entry has unsafe name: {name}")
        source = entry.get("source")
        if not isinstance(source, dict):
            raise SystemExit(f"Codex marketplace plugin {name} source must be an object: {path}")
        if source.get("source") != "local":
            raise SystemExit(f"Codex marketplace plugin {name} source.source must be local: {path}")
        expected_path = f"./plugins/{name}"
        if source.get("path") != expected_path:
            raise SystemExit(f"Codex marketplace plugin {name} source.path must be {expected_path}: {path}")
        policy = entry.get("policy")
        if not isinstance(policy, dict):
            raise SystemExit(f"Codex marketplace plugin {name} policy must be an object: {path}")
        if policy.get("installation") != "AVAILABLE":
            raise SystemExit(f"Codex marketplace plugin {name} policy.installation must be AVAILABLE: {path}")
        if policy.get("authentication") != "ON_INSTALL":
            raise SystemExit(f"Codex marketplace plugin {name} policy.authentication must be ON_INSTALL: {path}")
        category = entry.get("category")
        if not isinstance(category, str) or not category:
            raise SystemExit(f"Codex marketplace plugin {name} category must be a non-empty string: {path}")
        names.append(name)
    return names


plugin_names = load_marketplace(marketplace_json)
if apply_flag != "1":
    print(f"codex plugin marketplace materialize dry-run: target={materialized_home} plugins={len(plugin_names)}")
    raise SystemExit(0)

tmp_home = materialized_home + ".tmp"
if os.path.exists(tmp_home):
    shutil.rmtree(tmp_home)
os.makedirs(os.path.join(tmp_home, ".agents", "plugins"), exist_ok=True)
os.makedirs(os.path.join(tmp_home, "plugins"), exist_ok=True)
shutil.copy2(marketplace_json, os.path.join(tmp_home, ".agents", "plugins", "marketplace.json"))

for plugin in plugin_names:
    build_plugin = os.path.join(source_root, "build", "codex", "plugins", plugin)
    target_manifest = os.path.join(source_root, "targets", "codex", "plugins", plugin, ".codex-plugin")
    dest_plugin = os.path.join(tmp_home, "plugins", plugin)
    dest_manifest = os.path.join(dest_plugin, ".codex-plugin")

    if not os.path.isdir(build_plugin):
        raise SystemExit(f"missing rendered Codex plugin tree: {build_plugin}")
    if not os.path.isdir(target_manifest):
        raise SystemExit(f"missing Codex plugin manifest tree: {target_manifest}")

    shutil.copytree(build_plugin, dest_plugin, symlinks=False)
    if os.path.exists(dest_manifest):
        shutil.rmtree(dest_manifest)
    shutil.copytree(target_manifest, dest_manifest, symlinks=False)

for root, dirs, files in os.walk(tmp_home):
    for name in dirs + files:
        path = os.path.join(root, name)
        if os.path.islink(path):
            raise SystemExit(f"materialized Codex marketplace contains symlink: {path}")

os.makedirs(os.path.dirname(materialized_home), exist_ok=True)
if os.path.exists(materialized_home):
    shutil.rmtree(materialized_home)
os.replace(tmp_home, materialized_home)
print(f"codex plugin marketplace materialized: target={materialized_home} plugins={len(plugin_names)}")
PY
}

codex_marketplace_registered() {
  local marketplaces_json="$1"
  local marketplace="$2"

  runtime_python - "$marketplaces_json" "$marketplace" <<'PY'
import json
import sys

try:
    data = json.loads(sys.argv[1])
except json.JSONDecodeError:
    raise SystemExit(1)
marketplace = sys.argv[2]
entries = data.get("marketplaces", []) if isinstance(data, dict) else []
for entry in entries:
    if isinstance(entry, dict) and entry.get("name") == marketplace:
        raise SystemExit(0)
raise SystemExit(1)
PY
}

codex_marketplace_root_matches() {
  runtime_python - "$1" "$2" "$3" <<'PY'
import json
import os
import sys

entries = json.loads(sys.argv[1]).get("marketplaces", [])
expected = os.path.abspath(sys.argv[3])
for entry in entries:
    if entry.get("name") == sys.argv[2]:
        root = entry.get("root")
        raise SystemExit(0 if isinstance(root, str) and os.path.abspath(root) == expected else 1)
raise SystemExit(1)
PY
}

run_codex_registry_write() {
  print_cmd codex "$@"
  [ "$APPLY" = "1" ] || return 0
  runtime_python "$SCRIPT_DIR/lib/codex-config-guard.py" \
    "${CODEX_HOME:-$HOME/.codex}/config.toml" -- codex "$@"
}

codex_installed_plugin_refs_for_marketplace() {
  local installed_json="$1"
  local marketplace="$2"

  runtime_python - "$installed_json" "$marketplace" <<'PY'
import json
import re
import sys

try:
    data = json.loads(sys.argv[1])
except json.JSONDecodeError:
    raise SystemExit(1)
marketplace = sys.argv[2]
name_re = re.compile(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?")
if name_re.fullmatch(marketplace) is None:
    raise SystemExit("managed Codex marketplace name has invalid syntax")
suffix = "@" + marketplace
entries = data.get("installed", []) if isinstance(data, dict) else []
for entry in entries:
    if not isinstance(entry, dict):
        continue
    plugin_id = entry.get("pluginId")
    if not isinstance(plugin_id, str):
        plugin_id = entry.get("plugin_id")
    if not isinstance(plugin_id, str) or not plugin_id.endswith(suffix):
        continue
    plugin_name, separator, plugin_marketplace = plugin_id.rpartition("@")
    if (
        separator != "@"
        or plugin_marketplace != marketplace
        or name_re.fullmatch(plugin_name) is None
    ):
        raise SystemExit("installed Codex plugin id for managed marketplace has invalid syntax")
    print(plugin_id)
PY
}

validate_codex_marketplace_registry_json() {
  local marketplaces_json="$1"

  runtime_python - "$marketplaces_json" <<'PY'
import json
import re
import sys

try:
    data = json.loads(sys.argv[1])
except json.JSONDecodeError:
    raise SystemExit("Codex marketplace registry returned invalid JSON")
entries = data.get("marketplaces") if isinstance(data, dict) else None
if not isinstance(entries, list):
    raise SystemExit("Codex marketplace registry marketplaces must be a list")
name_re = re.compile(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?")
for entry in entries:
    if not isinstance(entry, dict):
        raise SystemExit("Codex marketplace registry entry must be an object")
    name = entry.get("name")
    if not isinstance(name, str) or name_re.fullmatch(name) is None:
        raise SystemExit("Codex marketplace registry entry has invalid name")
PY
}

require_codex_plugin_cli() {
  if ! command -v codex >/dev/null 2>&1; then
    CODEX_PLUGIN_STATUS="missing-codex"
    err "codex plugin registry requires Codex CLI >= 0.141.0 on PATH; install or expose the codex binary before running --apply."
    return 127
  fi

  if ! codex plugin --help >/dev/null 2>&1 ||
    ! codex plugin marketplace --help >/dev/null 2>&1; then
    CODEX_PLUGIN_STATUS="unsupported-codex"
    err "codex plugin registry requires Codex CLI >= 0.141.0 with 'codex plugin marketplace' support; upgrade Codex CLI before running --apply."
    return 1
  fi
}

# Bound the local registry read, including any child started by a CLI launcher.
codex_local_plugin_list() {
  runtime_python - "$@" <<'PYTHON'
import os
import signal
import subprocess
import sys

query = ["--disable", "remote_plugin", "plugin", "list", "--json"]
command = "codex " + " ".join(query)
with subprocess.Popen(["codex", *sys.argv[1:], *query], start_new_session=True) as proc:
    try:
        status = proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        print(f"error: {command} timed out after 10 seconds", file=sys.stderr)
        sys.exit(124)
    if status:
        sys.exit(f"error: {command} failed; check Codex support for remote_plugin")
PYTHON
}

read_codex_plugin_list() {
  local live_home="$1"
  local state_home="$2"
  local marketplace_json
  local marketplace
  local materialized_home
  local source_marketplace_root
  local source_marketplace_override
  CODEX_PREFLIGHT_MARKETPLACE_QUERY_DEFERRED=0

  require_codex_plugin_cli || return $?

  marketplace_json="$(codex_marketplace_json_path "$live_home")" || return $?
  marketplace="$(codex_marketplace_name "$marketplace_json")" || return $?
  materialized_home="$(codex_materialized_marketplace_home "$state_home" "$marketplace")" || return $?
  # Codex cannot inspect its registry while the managed snapshot is missing.
  # Read through the source marketplace for preflight only; the normal refresh
  # materializes the snapshot after render, before any plugin registry writes.
  if [ ! -f "$materialized_home/.agents/plugins/marketplace.json" ]; then
    source_marketplace_root="$SOURCE_ROOT/targets/codex"
    case "$marketplace" in
      "" | *[!A-Za-z0-9_-]*)
        err "unsafe Codex marketplace name for source preflight: $marketplace"
        return 1
        ;;
    esac
    [ -f "$source_marketplace_root/.agents/plugins/marketplace.json" ] || {
      err "missing source Codex marketplace manifest: $source_marketplace_root"
      return 1
    }
    source_marketplace_override="$(runtime_python -c 'import json, sys; print(json.dumps(sys.argv[1]))' "$source_marketplace_root")"
    CODEX_PREFLIGHT_MARKETPLACE_QUERY_DEFERRED=1
    log "Codex marketplace snapshot missing; preflighting against source marketplace: $source_marketplace_root"
    # Without source_type, a host that never registered the marketplace
    # treats the override as a cached snapshot that does not exist (#213).
    CODEX_PLUGIN_LIST_JSON="$(codex_local_plugin_list -c "marketplaces.$marketplace.source=$source_marketplace_override" \
      -c "marketplaces.$marketplace.source_type=\"local\"")" || return $?
  else
    CODEX_PLUGIN_LIST_JSON="$(codex_local_plugin_list)" || return $?
  fi
  CODEX_PREFLIGHT_MARKETPLACE="$marketplace"
}

preflight_codex_plugin_registry() {
  local live_home="$1"
  local state_home="$2"
  local marketplace_json marketplace installed_json installed_refs marketplaces_json

  [ "$APPLY" = "1" ] || return 0
  if [ -z "${CODEX_PLUGIN_LIST_JSON+x}" ]; then
    read_codex_plugin_list "$live_home" "$state_home" || return $?
  else
    marketplace_json="$(codex_marketplace_json_path "$live_home")" || return $?
    marketplace="$(codex_marketplace_name "$marketplace_json")" || return $?
    if [ "$marketplace" != "$CODEX_PREFLIGHT_MARKETPLACE" ]; then
      err "Codex marketplace changed during pull; rerun from the updated checkout"
      return 1
    fi
  fi
  marketplace="$CODEX_PREFLIGHT_MARKETPLACE"
  installed_json="$CODEX_PLUGIN_LIST_JSON"
  unset CODEX_PLUGIN_LIST_JSON
  if ! installed_refs="$(codex_installed_plugin_refs_for_marketplace "$installed_json" "$marketplace")"; then
    CODEX_PLUGIN_STATUS="failed-invalid-installed-ref"
    err "Codex plugin registry returned an invalid installed plugin id for the managed marketplace; refusing refresh."
    return 1
  fi
  marketplaces_json=""
  if [ "$CODEX_PREFLIGHT_MARKETPLACE_QUERY_DEFERRED" != "1" ]; then
    marketplaces_json="$(codex plugin marketplace list --json)"
    if ! validate_codex_marketplace_registry_json "$marketplaces_json"; then
      CODEX_PLUGIN_STATUS="failed-invalid-marketplace-registry"
      err "Codex plugin registry returned invalid marketplace data; refusing refresh."
      return 1
    fi
  fi

  CODEX_PREFLIGHT_INSTALLED_REFS="$installed_refs"
  CODEX_PREFLIGHT_MARKETPLACES_JSON="$marketplaces_json"
  CODEX_PLUGIN_PREFLIGHT_DONE=1
  log "codex plugin registry preflight passed marketplace=$marketplace"
}

# Mirror of sync_claude_plugin_registry for Codex, adapted to the Codex plugin
# CLI (`codex plugin add` / `remove`, `codex plugin marketplace add` / `remove`,
# no `--scope`) and the `{installed:[...],available:[...]}` /
# `{marketplaces:[...]}` JSON shapes. Codex discovers each installed plugin's
# bundled skills/<skill>/SKILL.md and ignores the `.codex-plugin/plugin.json`
# `skills` field, so the audit array stays as-is.
sync_codex_plugin_registry() {
  local live_home="$1"
  local state_home="$2"
  local marketplace_json
  local marketplace
  local materialized_home
  local marketplaces_json=""
  local installed_json=""
  local installed_refs=""
  local plugin_ref
  local plugin
  local plugin_count=0
  local refresh_count=0
  local desired_refs

  marketplace_json="$(codex_marketplace_json_path "$live_home")"
  marketplace="$(codex_marketplace_name "$marketplace_json")"
  materialized_home="$(codex_materialized_marketplace_home "$state_home" "$marketplace")"
  desired_refs="$(codex_marketplace_plugins "$marketplace_json")"

  if [ "$APPLY" = "1" ]; then
    if [ "$CODEX_PLUGIN_PREFLIGHT_DONE" != "1" ] ||
      [ "$CODEX_PREFLIGHT_MARKETPLACE" != "$marketplace" ]; then
      preflight_codex_plugin_registry "$live_home" "$state_home" || return $?
    fi
  fi

  materialize_codex_plugin_marketplace "$marketplace_json" "$materialized_home"

  log "syncing Codex plugin registry marketplace=$marketplace source=$materialized_home"
  if [ "$APPLY" = "1" ]; then
    marketplaces_json="$CODEX_PREFLIGHT_MARKETPLACES_JSON"
    if [ "$CODEX_PREFLIGHT_MARKETPLACE_QUERY_DEFERRED" = "1" ]; then
      marketplaces_json="$(codex plugin marketplace list --json)"
      if ! validate_codex_marketplace_registry_json "$marketplaces_json"; then
        CODEX_PLUGIN_STATUS="failed-invalid-marketplace-registry"
        err "Codex plugin registry returned invalid marketplace data after restoring its snapshot; refusing refresh."
        return 1
      fi
    fi
    installed_refs="$CODEX_PREFLIGHT_INSTALLED_REFS"
    while IFS= read -r plugin_ref; do
      [ -n "$plugin_ref" ] || continue
      plugin="${plugin_ref%@*}"
      if printf '%s\n' "$desired_refs" | grep -Fxq -- "$plugin"; then
        refresh_count=$((refresh_count + 1))
      else
        run_codex_registry_write plugin remove "$plugin_ref" || return $?
      fi
    done <<EOF_REFRESH_CODEX_PLUGINS
$installed_refs
EOF_REFRESH_CODEX_PLUGINS

    # Removing or replacing an existing marketplace can discard an adjacent
    # foreign owner's delimiter. Materialization already refreshed this root;
    # register only a new/relocated root, guarded by exact provider bytes.
    if ! codex_marketplace_root_matches "$marketplaces_json" "$marketplace" "$materialized_home"; then
      # Codex refuses an add from a different source until the old registration
      # is removed. If that unavoidable write loses markers, the guard restores
      # its snapshot and refuses the add and all subsequent activation steps.
      if codex_marketplace_registered "$marketplaces_json" "$marketplace"; then
        run_codex_registry_write plugin marketplace remove "$marketplace" || return $?
      fi
      run_codex_registry_write plugin marketplace add "$materialized_home" || return $?
    fi
  else
    run_codex_registry_write plugin marketplace add "$materialized_home"
  fi

  while IFS= read -r plugin; do
    [ -n "$plugin" ] || continue
    plugin_ref="$plugin@$marketplace"
    run_codex_registry_write plugin add "$plugin_ref" || return $?
    plugin_count=$((plugin_count + 1))
  done <<EOF_CODEX_PLUGINS
$(codex_marketplace_plugins "$marketplace_json")
EOF_CODEX_PLUGINS

  if [ "$APPLY" = "1" ]; then
    CODEX_PLUGIN_STATUS="installed"
  else
    CODEX_PLUGIN_STATUS="planned"
  fi
  log "codex plugin registry ${CODEX_PLUGIN_STATUS}: marketplace=$marketplace source=$materialized_home plugins=$plugin_count refreshed=$refresh_count"
}

preflight_codex_notice_setter() {
  local executable help
  if executable="$(type -P codex-cli)" &&
    help="$("$executable" config set --help 2>/dev/null)" &&
    [[ "$help" == *--persist* && "$help" == *"$CODEX_NOTICE_KEY"* ]]; then
    CODEX_NOTICE_EXECUTABLE="$executable"
  else
    CODEX_NOTICE_EXECUTABLE=""
    warn "Codex rate-limit picker preference skipped: upgrade codex-cli on PATH to nils-cli v1.42.1 or newer (brew upgrade sympoies/tap/nils-cli)."
  fi
}

sync_product_activation() {
  local product="$1"
  local live_home
  local state_home
  local notice_cli

  case "$product" in
    claude)
      live_home="$(product_live_home "$product")"
      state_home="$(product_state_home "$product")"
      sync_claude_settings "$live_home" || return $?
      sync_claude_plugin_registry "$live_home" "$state_home"
      ;;
    codex)
      live_home="$(product_live_home "$product")"
      state_home="$(product_state_home "$product")"
      sync_codex_plugin_registry "$live_home" "$state_home" || return $?
      # Registry writes may reserialize config.toml. Reconcile ingress last.
      sync_agent_hook_setup "$product" || return $?
      notice_cli="$CODEX_NOTICE_EXECUTABLE"
      if [ "$APPLY" = "0" ]; then
        notice_cli=codex-cli
      fi
      if [ -n "$notice_cli" ]; then
        run_cmd env "CODEX_HOME=$live_home" "$notice_cli" config set "$CODEX_NOTICE_KEY" true --persist
      fi
      ;;
    *)
      err "unknown product: $product"
      exit 2
      ;;
  esac
}

preflight_selected_product_activation() {
  local product
  local live_home
  local state_home

  [ "$APPLY" = "1" ] || return 0
  for product in $(selected_products); do
    live_home="$(product_live_home "$product")"
    state_home="$(product_state_home "$product")"
    case "$product" in
      claude) preflight_claude_plugin_registry "$live_home" ;;
      codex) preflight_codex_plugin_registry "$live_home" "$state_home" ;;
      *)
        err "unknown product: $product"
        return 2
        ;;
    esac
  done
}

# Read the skipped count from one prune-stale JSON blob, accumulate it into the
# run-wide total, and surface the skipped rel_paths so the operator sees exactly
# which stale candidates prune-stale could not auto-remove. prune-stale only
# removes provably owned symlinks and empty directories; a retired recursive-file
# managed skill directory (real files, non-empty dir) is reported as skipped and
# left in place, so a blind prune=ok is misleading. See the inbox case
# Historical prune regression coverage.
# Sets PRUNE_LAST_SKIPPED and bumps PRUNE_SKIPPED_TOTAL.
account_prune_skipped() {
  local product="$1"
  local json="$2"
  local skipped

  skipped="$(printf '%s\n' "$json" | json_number skipped)"
  : "${skipped:=0}"
  PRUNE_LAST_SKIPPED="$skipped"

  if [ "$skipped" -gt 0 ]; then
    PRUNE_SKIPPED_TOTAL=$((PRUNE_SKIPPED_TOTAL + skipped))
    local phrase="left stale candidate for review"
    printf '%s\n' "$json" |
      sed -n 's/.*"rel_path"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/  ? prune-stale '"$phrase"' (product='"$product"'): \1/p'
  fi
}

prune_product() {
  local product="$1"
  local live_home
  local prune_json
  local code
  local changes
  local owned_root
  local -a prune_cmd

  live_home="$(product_live_home "$product")"

  if [ "$NO_PRUNE" = "1" ]; then
    if [ "$APPLY" = "1" ]; then
      log "warning: prune skipped (--no-prune) for product=$product; stale managed runtime surfaces may remain"
    else
      log "prune skipped (--no-prune) for product=$product"
    fi
    return 0
  fi

  log "pruning stale managed surfaces product=$product live_home=$live_home"

  prune_cmd=(
    agent-runtime prune-stale
    --source-root "$SOURCE_ROOT"
    --product "$product"
    --live-home "$live_home"
  )
  for owned_root in "${OWNED_SOURCE_ROOTS[@]+"${OWNED_SOURCE_ROOTS[@]}"}"; do
    prune_cmd+=(--owned-source-root "$owned_root")
  done

  if [ "$APPLY" = "0" ]; then
    run_cmd "${prune_cmd[@]+"${prune_cmd[@]}"}" --dry-run
    return 0
  fi

  print_cmd "${prune_cmd[@]+"${prune_cmd[@]}"}" --apply --format json

  set +e
  prune_json="$("${prune_cmd[@]+"${prune_cmd[@]}"}" --apply --format json 2>&1)"
  code=$?
  set -e

  if [ "$code" -ne 0 ]; then
    printf '%s\n' "$prune_json" >&2
    err "prune-stale failed for product=$product (exit=$code); run agent-runtime prune-stale --product $product --live-home $live_home --apply for details"
    return 1
  fi

  changes="$(printf '%s\n' "$prune_json" | json_number changes)"
  account_prune_skipped "$product" "$prune_json"
  log "prune product=$product changes=${changes:-0} skipped=${PRUNE_LAST_SKIPPED:-0}"
}

json_number() {
  local key="$1"
  sed -n "s/.*\"$key\"[[:space:]]*:[[:space:]]*\\([0-9][0-9]*\\).*/\\1/p" | head -n 1
}

doctor_product() {
  local product="$1"
  local live_home
  local state_home
  local doctor_json
  local code
  local block
  local checks
  local exit_code
  local installed_json
  local installed_code
  local installed_block
  local installed_checks
  local installed_exit_code

  live_home="$(product_live_home "$product")"
  state_home="$(product_state_home "$product")"

  if [ "$APPLY" = "0" ]; then
    run_cmd agent-runtime doctor \
      --source-root "$SOURCE_ROOT" \
      --product "$product" \
      --live-home "$live_home" \
      --state-home "$state_home" \
      --class skill-surface \
      --format json
    run_cmd agent-runtime doctor \
      --source-root "$SOURCE_ROOT" \
      --product "$product" \
      --live-home "$live_home" \
      --state-home "$state_home" \
      --class installed-runtime \
      --format json
    return 0
  fi

  print_cmd agent-runtime doctor \
    --source-root "$SOURCE_ROOT" \
    --product "$product" \
    --live-home "$live_home" \
    --state-home "$state_home" \
    --class skill-surface \
    --format json

  set +e
  doctor_json="$(agent-runtime doctor \
    --source-root "$SOURCE_ROOT" \
    --product "$product" \
    --live-home "$live_home" \
    --state-home "$state_home" \
    --class skill-surface \
    --format json 2>&1)"
  code=$?
  set -e

  block="$(printf '%s\n' "$doctor_json" | json_number block)"
  checks="$(printf '%s\n' "$doctor_json" | json_number checks)"
  exit_code="$(printf '%s\n' "$doctor_json" | json_number exit_code)"

  if [ "$code" -ne 0 ] || [ -z "$block" ] || [ "$block" -gt 0 ]; then
    printf '%s\n' "$doctor_json" >&2
    err "doctor failed for product=$product (exit=$code block=${block:-unknown}); run agent-runtime doctor --product $product --class skill-surface --format json for details"
    return 1
  fi

  log "doctor product=$product ok (checks=${checks:-unknown} block=$block exit=${exit_code:-$code})"

  print_cmd agent-runtime doctor \
    --source-root "$SOURCE_ROOT" \
    --product "$product" \
    --live-home "$live_home" \
    --state-home "$state_home" \
    --class installed-runtime \
    --format json

  set +e
  installed_json="$(agent-runtime doctor \
    --source-root "$SOURCE_ROOT" \
    --product "$product" \
    --live-home "$live_home" \
    --state-home "$state_home" \
    --class installed-runtime \
    --format json 2>&1)"
  installed_code=$?
  set -e

  installed_block="$(printf '%s\n' "$installed_json" | json_number block)"
  installed_checks="$(printf '%s\n' "$installed_json" | json_number checks)"
  installed_exit_code="$(printf '%s\n' "$installed_json" | json_number exit_code)"

  if [ "$installed_code" -ne 0 ] || [ -z "$installed_block" ] || [ "$installed_block" -gt 0 ]; then
    printf '%s\n' "$installed_json" >&2
    err "installed-runtime doctor failed for product=$product (exit=$installed_code block=${installed_block:-unknown}); rerun with --class installed-runtime for receipt details"
    return 1
  fi

  log "installed-runtime doctor product=$product verified (checks=${installed_checks:-unknown} block=$installed_block exit=${installed_exit_code:-$installed_code})"
}

doctor_agent_hook_product() {
  local product="$1"
  local expected="converged"
  local doctor_json
  local status

  if [ "$APPLY" = "0" ]; then
    run_cmd "$AGENT_HOOK_EXECUTABLE" doctor \
      --config "$AGENT_HOOK_CONFIG" \
      --state-dir "$AGENT_HOOK_STATE_DIR" \
      --product "$product" \
      --format json
    return 0
  fi

  print_cmd "$AGENT_HOOK_EXECUTABLE" doctor \
    --config "$AGENT_HOOK_CONFIG" \
    --state-dir "$AGENT_HOOK_STATE_DIR" \
    --product "$product" \
    --format json
  doctor_json="$("$AGENT_HOOK_EXECUTABLE" doctor \
    --config "$AGENT_HOOK_CONFIG" \
    --state-dir "$AGENT_HOOK_STATE_DIR" \
    --product "$product" \
    --format json)"
  status="$(printf '%s\n' "$doctor_json" | runtime_python -c '
import json
import sys

document = json.load(sys.stdin)
if document.get("schema_version") != "cli.agent-hook.doctor.v1" or document.get("ok") is not True:
    raise SystemExit("agent-hook doctor returned an invalid success envelope")
data = document.get("data")
if not isinstance(data, list) or len(data) != 1:
    raise SystemExit("agent-hook doctor returned an invalid result payload")
status = data[0].get("status")
if not isinstance(status, str):
    raise SystemExit("agent-hook doctor result is missing status")
print(status)
')"
  if [ "$status" != "$expected" ]; then
    printf '%s\n' "$doctor_json" >&2
    err "agent-hook doctor did not report $expected product=$product status=$status"
    return 1
  fi
  log "agent-hook doctor product=$product status=$status"
}

verify_codex_prompt_input() {
  if ! selected_includes_codex; then
    CODEX_PROMPT_STATUS="skipped"
    log "codex prompt-input skipped (product=$PRODUCT)"
    return 0
  fi

  if ! command -v codex >/dev/null 2>&1; then
    CODEX_PROMPT_STATUS="skipped"
    log "codex prompt-input skipped (binary not on PATH)"
    return 0
  fi

  if [ "$APPLY" = "0" ]; then
    CODEX_PROMPT_STATUS="planned"
    run_cmd codex debug prompt-input
    return 0
  fi

  CODEX_PROMPT_STATUS="verified"
  run_cmd codex debug prompt-input
}

verify_nils_cli_version_alignment() {
  # F7-sync: guard against a stale/split nils-cli install at sync time. Reuses
  # the exact CI admission floor (agent-runtime doctor --class version-alignment)
  # so a --apply sync never installs surfaces against binaries below the pinned
  # minimum -- the root cause when a host runs an older binary than the source it
  # renders from. Read-only: the doctor blocks below minimum_supported_tag and
  # warns above validated_tag; this wrapper propagates the block.
  local pin="$SOURCE_ROOT/docs/source/nils-cli-pin.yaml"
  if [ ! -f "$pin" ]; then
    log "warning: nils-cli pin manifest not found ($pin); skipping version-alignment check"
    return 0
  fi
  log "verifying installed nils-cli against pin ($pin)"
  if ! agent-runtime doctor --class version-alignment --pin "$pin" --format text; then
    log "error: installed nils-cli is below the pinned minimum; refusing to sync surfaces against a stale toolchain (upgrade nils-cli, or move the pin via docs/source/nils-cli-version-workflows.md)"
    return 1
  fi
  return 0
}

run_verification() {
  local product

  if [ "$NO_VERIFY" = "1" ]; then
    CODEX_PROMPT_STATUS="skipped"
    log "verification skipped (--no-verify)"
    return 0
  fi

  verify_home_policy
  for product in $(selected_products); do
    doctor_product "$product"
    doctor_agent_hook_product "$product"
    if [ "$product" = "claude" ]; then
      if [ "$APPLY" = "1" ]; then
        verify_claude_agents_md_setting "$(product_live_home claude)"
      else
        log "claude agents-md setting verification planned"
      fi
    fi
  done

  verify_codex_prompt_input
}

print_summary() {
  local mode="dry-run"
  local doctor_status="planned"
  local prune_status="planned"

  if [ "$APPLY" = "1" ]; then
    mode="apply"
    doctor_status="ok"
    prune_status="ok"
    if [ "$PRUNE_SKIPPED_TOTAL" -gt 0 ]; then
      prune_status="review-needed"
    fi
  fi
  if [ "$NO_PRUNE" = "1" ]; then
    prune_status="skipped"
  fi
  if [ "$NO_VERIFY" = "1" ]; then
    doctor_status="skipped"
  fi

  log "summary: synced surfaces for $(product_label); mode=$mode; prune=$prune_status; doctor=$doctor_status; codex prompt-input=$CODEX_PROMPT_STATUS; codex plugins=$CODEX_PLUGIN_STATUS; claude plugins=$CLAUDE_PLUGIN_STATUS; home-prompt=$HOME_PROMPT_STATUS"

  if [ "$prune_status" = "review-needed" ]; then
    log "note: prune-stale left $PRUNE_SKIPPED_TOTAL path(s) it does not own (real files / non-empty dirs that are not kit-owned symlinks); they were left untouched. Review the paths above and remove any retired managed skill directory by hand."
  fi
}

# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------

main() {
  local product
  local status

  parse_args "$@"
  require_commands git
  require_runtime_python
  resolve_source_root
  resolve_owned_source_roots
  if [ "$CHECK_HOME_POLICY" = "1" ]; then
    check_home_policy
    return $?
  fi
  resolve_agent_hook_paths
  if [ "$PRODUCT" != "codex" ]; then
    if ! resolve_claude_config_dir_override; then
      return 1
    fi
  fi
  validate_live_sync_source_root

  if [ "$APPLY" = "1" ]; then
    require_commands agent-runtime "$AGENT_HOOK_EXECUTABLE"
    if ! verify_nils_cli_version_alignment; then
      return 1
    fi
    if [ "$AGENT_HOOK_REMOVE" = "0" ] && selected_includes_codex; then
      preflight_codex_notice_setter
    fi
  fi

  log "$PROG_NAME starting (source_root=$SOURCE_ROOT product=$PRODUCT apply=$APPLY no_pull=$NO_PULL no_prune=$NO_PRUNE no_verify=$NO_VERIFY)"

  pull_source "$@"
  check_source_counts
  if [ "$APPLY" = "1" ] && [ "$AGENT_HOOK_REMOVE" = "0" ]; then
    # Name every running session the new policy would break before any live
    # home write (#615). Under errexit a refusal exits here, so the host keeps
    # the old policy, the old prompt and the old handlers.
    preflight_session_hook_compat enforce
  fi
  if [ "$AGENT_HOOK_REMOVE" = "1" ] && [ "$APPLY" = "1" ]; then
    # Removal can refuse after publication, leaving the ingress active.
    local removal_policy_ready=1
    for product in $(selected_products); do
      if ! sync_agent_hook_handlers "$product" "$(product_live_home "$product")" prepare; then
        warn "handler preparation failed for $product, removing ingress with the current policy"
        removal_policy_ready=0
        break
      fi
    done
    if [ "$removal_policy_ready" = "1" ]; then
      # Removal is the recovery path: a refusal must not block it. List the
      # affected sessions, skip an incompatible publication, and continue
      # removal with the current policy (#615 review).
      if preflight_session_hook_compat removal; then
        sync_agent_hook_policy
      else
        status=$?
        if [ "$status" -ne 10 ]; then
          return "$status"
        fi
      fi
    fi
  elif [ "$APPLY" = "0" ]; then
    sync_agent_hook_policy
  fi
  if [ "$AGENT_HOOK_REMOVE" = "1" ]; then
    for product in $(selected_products); do
      remove_agent_hook_cutover "$product"
    done
    log "summary: removed agent-hook ingress for $(product_label); mode=$([ "$APPLY" = "1" ] && printf apply || printf dry-run)"
    return 0
  fi
  preflight_selected_product_activation
  render_home_prompt_base
  for product in $(selected_products); do
    render_home_prompt_product "$product"
    ensure_home_prompt "$product"
    render_product "$product"
    if [ "$product" = "codex" ]; then
      if reset_codex_managed_agents_root "$(product_live_home "$product")"; then
        :
      else
        return $?
      fi
    fi
    if [ "$APPLY" = "1" ]; then
      sync_agent_hook_handlers "$product" "$(product_live_home "$product")" prepare
    fi
  done

  # One shared policy serves all products. Retire files only after validation.
  if [ "$APPLY" = "1" ]; then
    sync_agent_hook_policy
  fi
  for product in $(selected_products); do
    sync_agent_hook_handlers "$product" "$(product_live_home "$product")"
    prepare_agent_hook_cutover "$product"
    if install_product "$product"; then
      :
    else
      status=$?
      rollback_agent_hook_cutover "$product"
      return "$status"
    fi
    if prune_product "$product"; then
      :
    else
      status=$?
      rollback_agent_hook_cutover "$product"
      return "$status"
    fi
    if sync_product_activation "$product"; then
      :
    else
      status=$?
      rollback_agent_hook_cutover "$product"
      return "$status"
    fi
    complete_agent_hook_cutover "$product"
  done
  run_verification
  print_summary
}

# Allow tests to source this script as a library (to exercise helpers like
# account_prune_skipped / print_summary in isolation) without running main.
if [ "${SYNC_RUNTIME_SURFACES_LIB:-0}" != "1" ]; then
  main "$@"
fi
