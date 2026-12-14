#!/usr/bin/env bash
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause

set -uo pipefail

STATE_FILE="${STATE_FILE:-/tmp/pkg-example-e2e-state.json}"
SUMMARY_FILE="${SUMMARY_FILE:-/tmp/pkg-example-e2e-summary.md}"
PKG_REPO="${PKG_EXAMPLE_REPO:-qualcomm-linux/pkg-example}"
PKG_BASE_REF="${PKG_EXAMPLE_BASE_REF:-qli-ci}"
RUN_ID_FALLBACK="${GITHUB_RUN_ID:-manual}"
QLI_CI_REF="${QLI_CI_REF:-}"
QLI_CI_PR_NUMBER="${QLI_CI_PR_NUMBER:-}"
IS_FORK_PR="${IS_FORK_PR:-false}"
BOT_TOKEN="${BOT_TOKEN:-}"
FORK_BOT_TOKEN="${FORK_BOT_TOKEN:-}"
FORK_BOT_USER="${FORK_BOT_USER:-}"
FORK_BOT_REPO_NAME="${FORK_BOT_REPO_NAME:-}"
ENABLE_DEBIAN_PATH_RAW="${ENABLE_DEBIAN_PATH:-1}"
ENABLE_UBUNTU_PATH_RAW="${ENABLE_UBUNTU_PATH:-1}"
ENABLE_DEBUSINE_PATH_RAW="${ENABLE_DEBUSINE_PATH:-1}"
PROMOTE_MODE="${PROMOTE_MODE:-source}"

# Root of this qli-ci checkout, so reset logic can source fixtures/templates
# by absolute path regardless of which directory it's operating in (it cds
# into a separate pkg-example clone for most of its work).
QLI_CI_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

TAGS=("v1.0.0" "v1.1.0")
PREBUILT_TAGS=("v1.0.0")
PREBUILT_DISTRO="resolute"
PREBUILT_FIXTURE_ROOT=".e2e-prebuilt-fixtures"

# Debian packaging branch seeded by every reset, used by the debian and
# debusine lanes, and the base the ubuntu lane is branched from. The
# qli/ prefix maps (via lib/resolve-target-branch) to Debusine's qli workspace,
# the qli version identifier and the Production environment, with a single
# internal build-dependency workspace (qli).
#
# TEMPORARY WORKAROUND: this used to be qli-staging/debian/latest, which maps to
# extra_build_dep_workspaces="qli qli-staging" - two internal workspaces. A
# Debusine regression breaks builds whose packaging has more than one internal
# build-dependency workspace, so every debusine-lane build (PR check, daily,
# release) was failing. Targeting qli/ instead drops that to one workspace and
# sidesteps the bug. Revert this constant to qli-staging/debian/latest once the
# Debusine fix lands. See the Production-environment notes at the debusine-lane
# release dispatch below.
DEBIAN_SEED_BRANCH="qli/debian/latest"

# pkg-example's default branch caller workflows with a 1:1 qli-ci template.
DEFAULT_BRANCH_CALLER_FILES=(
  pkg-build.yml
  pkg-pr-hook.yml
  pkg-promote.yml
  pkg-promote-prebuilt.yml
  pkg-release.yml
)

CANCEL_SIGNALLED=0

handle_cancel_signal() {
  CANCEL_SIGNALLED=1
  echo "Cancellation signal received; aborting pkg-example e2e step." >&2
  exit 130
}

abort_if_cancelled() {
  if [[ "$CANCEL_SIGNALLED" -eq 1 ]]; then
    echo "Cancellation requested; stopping current operation." >&2
    exit 130
  fi
}

trap 'handle_cancel_signal' INT TERM

write_output() {
  local key="$1"
  local value="$2"
  if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
    printf '%s=%s\n' "$key" "$value" >> "$GITHUB_OUTPUT"
  fi
}

iso_now() {
  date -u +"%Y-%m-%dT%H:%M:%SZ"
}

# Progress marker visible directly in the Actions log, so long silent polling
# loops (dispatch/wait/find) are traceable without downloading logs.
log() {
  echo "[$(iso_now)] $*" >&2
}

require_cmd() {
  local cmd="$1"
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Missing required command: $cmd" >&2
    exit 1
  fi
}

normalize_bool() {
  local raw="${1:-}"
  local value
  value="$(printf '%s' "$raw" | tr '[:upper:]' '[:lower:]')"
  case "$value" in
    0|false|no|off) echo "false" ;;
    1|true|yes|on|"") echo "true" ;;
    *) echo "true" ;;
  esac
}

gh_bot() {
  GH_TOKEN="$BOT_TOKEN" gh "$@"
}

# Authenticated as the dedicated fork-bot identity (an account with
# deliberately no write access to pkg-example - see perform_fork_pr_check),
# so PRs it opens get GitHub's genuine fork-PR treatment: a read-only,
# secret-less token on the pull_request-triggered hook, and an empty
# workflow_run.pull_requests[] on the reacting check.
gh_fork_bot() {
  GH_TOKEN="$FORK_BOT_TOKEN" gh "$@"
}

state_exists() {
  [[ -f "$STATE_FILE" ]]
}

ensure_state() {
  if ! state_exists; then
    echo "Missing state file: $STATE_FILE" >&2
    exit 1
  fi
}

state_get() {
  local query="$1"
  jq -r "$query" "$STATE_FILE"
}

state_set_meta_bool() {
  local key="$1"
  local value="$2"
  local tmp
  tmp="$(mktemp)"
  jq --arg key "$key" --argjson value "$value" '.meta[$key] = $value' "$STATE_FILE" > "$tmp"
  mv "$tmp" "$STATE_FILE"
}

state_set_meta_str() {
  local key="$1"
  local value="$2"
  local tmp
  tmp="$(mktemp)"
  jq --arg key "$key" --arg value "$value" '.meta[$key] = $value' "$STATE_FILE" > "$tmp"
  mv "$tmp" "$STATE_FILE"
}

mark_overall_failure() {
  local note="$1"
  local tmp
  if [[ -n "$note" ]]; then
    echo "::error::${note}" >&2
  fi
  tmp="$(mktemp)"
  jq --arg note "$note" '.meta.overall_failure = true | if ($note | length) > 0 then .meta.note = $note else . end' "$STATE_FILE" > "$tmp"
  mv "$tmp" "$STATE_FILE"
}

set_lane_phase() {
  local lane="$1"
  local phase="$2"
  local status="$3"
  local url="$4"
  local tmp
  tmp="$(mktemp)"
  jq \
    --arg lane "$lane" \
    --arg phase "$phase" \
    --arg status "$status" \
    --arg url "$url" \
    '.lanes[$lane][$phase].status = $status | .lanes[$lane][$phase].url = $url' \
    "$STATE_FILE" > "$tmp"
  mv "$tmp" "$STATE_FILE"
}

set_tag_phase() {
  local lane="$1"
  local tag="$2"
  local phase="$3"
  local status="$4"
  local url="$5"
  local tmp
  tmp="$(mktemp)"
  jq \
    --arg lane "$lane" \
    --arg tag "$tag" \
    --arg phase "$phase" \
    --arg status "$status" \
    --arg url "$url" \
    '.lanes[$lane].tags[$tag][$phase].status = $status | .lanes[$lane].tags[$tag][$phase].url = $url' \
    "$STATE_FILE" > "$tmp"
  mv "$tmp" "$STATE_FILE"
}

set_tag_pr_meta() {
  local lane="$1"
  local tag="$2"
  local number="$3"
  local url="$4"
  local head="$5"
  local head_sha="$6"
  local tmp
  tmp="$(mktemp)"
  jq \
    --arg lane "$lane" \
    --arg tag "$tag" \
    --arg number "$number" \
    --arg url "$url" \
    --arg head "$head" \
    --arg head_sha "$head_sha" \
    '.lanes[$lane].tags[$tag].pr.number = $number
     | .lanes[$lane].tags[$tag].pr.url = $url
     | .lanes[$lane].tags[$tag].pr.head = $head
     | .lanes[$lane].tags[$tag].pr.head_sha = $head_sha' \
    "$STATE_FILE" > "$tmp"
  mv "$tmp" "$STATE_FILE"
}

get_lane_phase_status() {
  local lane="$1"
  local phase="$2"
  state_get ".lanes[\"$lane\"][\"$phase\"].status"
}

get_tag_phase_status() {
  local lane="$1"
  local tag="$2"
  local phase="$3"
  state_get ".lanes[\"$lane\"].tags[\"$tag\"][\"$phase\"].status"
}

lane_is_enabled() {
  local lane="$1"
  case "$lane" in
    debian) state_get '.meta.enable_debian' ;;
    ubuntu) state_get '.meta.enable_ubuntu' ;;
    debusine) state_get '.meta.enable_debusine' ;;
    *)
      echo "false"
      ;;
  esac
}

lane_branch() {
  case "$1" in
    debian) echo "$DEBIAN_SEED_BRANCH" ;;
    ubuntu) echo "qcom/ubuntu/resolute" ;;
    debusine) echo "$DEBIAN_SEED_BRANCH" ;;
    *)
      echo "Unsupported lane: $1" >&2
      return 1
      ;;
  esac
}

prebuilt_package_name_for_tag() {
  local tag="$1"
  local normalized="${tag#v}"
  echo "libqcom-example_${normalized}_arm64.tar.gz"
}

prebuilt_debian_version_for_tag() {
  local tag="$1"
  local normalized="${tag#v}"
  echo "${normalized}-1"
}

resolve_prebuilt_fixture_compiler() {
  local host_arch
  host_arch="$(uname -m)"

  if command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
    echo "aarch64-linux-gnu-gcc"
    return 0
  fi

  if [[ "$host_arch" == "aarch64" || "$host_arch" == "arm64" ]]; then
    if command -v gcc >/dev/null 2>&1; then
      echo "gcc"
      return 0
    fi
  fi

  return 1
}

create_prebuilt_fixture_archive() {
  local repo_dir="$1"
  local tag="$2"
  local package_name archive_dir staging_dir compiler lib_path lib_info

  compiler="${PREBUILT_FIXTURE_CC:-}"
  if [[ -z "$compiler" ]]; then
    if ! compiler="$(resolve_prebuilt_fixture_compiler)"; then
      echo "No arm64-capable compiler found for prebuilt fixture generation" >&2
      return 1
    fi
  fi

  if ! command -v "$compiler" >/dev/null 2>&1; then
    echo "Configured prebuilt fixture compiler not found: $compiler" >&2
    return 1
  fi

  package_name="$(prebuilt_package_name_for_tag "$tag")"
  archive_dir="${repo_dir}/${PREBUILT_FIXTURE_ROOT}/${tag}/${PREBUILT_DISTRO}"
  mkdir -p "$archive_dir"

  staging_dir="$(mktemp -d)"
  mkdir -p "${staging_dir}/usr/lib" "${staging_dir}/usr/include/qcom"

  cat > "${staging_dir}/qcom_example.c" <<'EOF'
int qcom_example(void) { return 1; }
int qcom_example2(void) { return 2; }
EOF

  cat > "${staging_dir}/usr/include/qcom/qcom_example.h" <<'EOF'
#ifndef QCOM_EXAMPLE_H
#define QCOM_EXAMPLE_H

int qcom_example(void);
int qcom_example2(void);

#endif
EOF

  lib_path="${staging_dir}/usr/lib/libqcom-example.so.1.0.0"

  "$compiler" -shared -fPIC -Wl,-soname,libqcom-example.so.1 \
    -o "$lib_path" \
    "${staging_dir}/qcom_example.c"

  if command -v file >/dev/null 2>&1; then
    lib_info="$(file -b "$lib_path")"
    if [[ "$lib_info" != *"ARM aarch64"* ]]; then
      echo "Generated prebuilt fixture is not arm64: ${lib_info}" >&2
      return 1
    fi
  fi

  ln -sf "libqcom-example.so.1.0.0" "${staging_dir}/usr/lib/libqcom-example.so.1"
  ln -sf "libqcom-example.so.1" "${staging_dir}/usr/lib/libqcom-example.so"

  tar -C "$staging_dir" -czf "${archive_dir}/${package_name}" usr
  rm -rf "$staging_dir"
}

status_emoji() {
  case "$1" in
    success) echo "✅" ;;
    failure) echo "❌" ;;
    skipped) echo "⏭️" ;;
    n/a) echo "➖" ;;
    *) echo "⚪" ;;
  esac
}

format_cell() {
  local status="$1"
  local url="$2"
  local emoji
  emoji="$(status_emoji "$status")"
  if [[ -n "$url" ]]; then
    echo "[$emoji $status]($url)"
  else
    echo "$emoji $status"
  fi
}

patch_qli_ref_file() {
  local file="$1"
  sed -E -i \
    "s|(uses: qualcomm-linux/qli-ci/.github/workflows/[^@]+)@[^[:space:]]+|\\1@${QLI_CI_REF}|g" \
    "$file"
  sed -E -i \
    "s|(^[[:space:]]*qli-ci-ref:[[:space:]]*).*$|\\1${QLI_CI_REF}|g" \
    "$file"
}

# Succeeds if file $3 at ref $2 of the clone at $1 pins every qli-ci
# reusable workflow and qli-ci-ref to $4, as patch_qli_ref_file leaves it.
qli_ref_pinned_in() {
  local repo_dir="$1"
  local ref="$2"
  local file="$3"
  local expected_ref="$4"

  local content
  if ! content="$(git -C "$repo_dir" show "${ref}:${file}" 2>/dev/null)"; then
    log "${file} not found on ${ref}"
    return 1
  fi

  local pins
  pins="$(grep -oE "uses: qualcomm-linux/qli-ci/.github/workflows/[^@]+@[^[:space:]]+|qli-ci-ref:[[:space:]]*[^[:space:]]+" <<<"$content" \
    | sed -E 's/.*(@|qli-ci-ref:[[:space:]]*)//' | sort -u)"
  if [[ "$pins" != "$expected_ref" ]]; then
    log "${file} on ${ref} is pinned to '${pins//$'\n'/ }', expected ${expected_ref}"
    return 1
  fi
}

# Populates the current (empty) working tree with pkg-example's default
# branch content, sourced from this qli-ci checkout so it always reflects
# the ref under test. Must be called from inside the pkg-example clone.
rebuild_default_branch_tree() {
  mkdir -p .github/workflows

  local wf
  for wf in "${DEFAULT_BRANCH_CALLER_FILES[@]}"; do
    cp "${QLI_CI_ROOT}/pkg-workflows/qli-ci/${wf}" ".github/workflows/${wf}"
    patch_qli_ref_file ".github/workflows/${wf}"
  done

  # pkg-example-specific, not a qli-ci template, but still calls back into
  # qli-ci reusable workflows so it needs the same ref patch.
  cp "${QLI_CI_ROOT}/tests/pkg-example/pkg-pr-build-check.yml" .github/workflows/pkg-pr-build-check.yml
  patch_qli_ref_file .github/workflows/pkg-pr-build-check.yml

  # Debusine default-branch set. These call qli-ci's debusine.yml reusable
  # workflow, so they need the same ref patch.
  cp "${QLI_CI_ROOT}/pkg-workflows/debusine/debusine-daily.yml" .github/workflows/debusine-daily.yml
  patch_qli_ref_file .github/workflows/debusine-daily.yml
  cp "${QLI_CI_ROOT}/pkg-workflows/debusine/debusine-pr-check.yml" .github/workflows/debusine-pr-check.yml
  patch_qli_ref_file .github/workflows/debusine-pr-check.yml
  cp "${QLI_CI_ROOT}/pkg-workflows/debusine/README.debusine.md" .github/workflows/README.debusine.md

  # debusine-release.yml is dispatched against $DEBIAN_SEED_BRANCH, not this
  # branch, but workflow_dispatch requires the workflow file to exist on the
  # repository's actual default branch to be dispatchable via the API at
  # all, regardless of --ref. Seed it here too for that reason alone.
  cp "${QLI_CI_ROOT}/pkg-workflows/debusine/debusine-release.yml" .github/workflows/debusine-release.yml
  patch_qli_ref_file .github/workflows/debusine-release.yml
}

# Populates the current (empty) working tree with the $DEBIAN_SEED_BRANCH
# packaging-branch content. Must be called from inside the pkg-example
# clone.
#
# Deliberately lane-specific: the debusine lane borrows pkg-promote to open
# its promotion PR (no debusine-specific promote flow exists yet), but its
# PR build must stay on the standalone debusine-pr-hook.yml/
# debusine-pr-check.yml split - seeding pkg-pr-hook.yml there too would make
# every debusine-lane promotion PR also trigger
# pkg-build-reusable-workflow.yml, which is what the debian lane exists to
# validate. Once the debusine flow folds into the pkg-* flow this branching
# goes away, but both still need coverage in the meantime.
rebuild_debian_seed_tree() {
  local lane="$1"
  local template_src="${QLI_CI_ROOT}/tests/pkg-example/debian"
  if [[ ! -d "$template_src" ]] || [[ -z "$(find "$template_src" -mindepth 1 -print -quit)" ]]; then
    echo "Missing or empty Debian fixture directory: ${template_src}" >&2
    return 1
  fi

  mkdir -p debian .github/workflows
  cp -a "${template_src}/." debian/
  chmod +x debian/rules

  if [[ "$lane" == "debusine" ]]; then
    # Standalone debusine-*.yml set only. debusine-pr-hook.yml calls qli-ci's
    # debusine-source-package.yml and debusine-release.yml calls its
    # debusine.yml, so both need the ref patch. Promotion and fork PRs branch
    # off this tree, so the hook they run is already pinned to the ref under
    # test and needs no per-PR sync-pr-hook step.
    cp "${QLI_CI_ROOT}/pkg-workflows/debusine/debusine-pr-hook.yml" .github/workflows/debusine-pr-hook.yml
    patch_qli_ref_file .github/workflows/debusine-pr-hook.yml
    cp "${QLI_CI_ROOT}/pkg-workflows/debusine/debusine-release.yml" .github/workflows/debusine-release.yml
    patch_qli_ref_file .github/workflows/debusine-release.yml
    cp "${QLI_CI_ROOT}/pkg-workflows/debusine/README.debusine.md" .github/workflows/README.debusine.md
  else
    cp "${QLI_CI_ROOT}/pkg-workflows/debian/pkg-pr-hook.yml" .github/workflows/pkg-pr-hook.yml
    patch_qli_ref_file .github/workflows/pkg-pr-hook.yml
  fi
}

# Wipes and rebuilds pkg-example from scratch: the default branch
# ($PKG_BASE_REF), all tags, and all qcom/*, qli/*, qli-staging/*, upstream/latest
# and debian/pr/* branches, then reseeds $DEBIAN_SEED_BRANCH. Must be called from inside the
# pkg-example clone (repo_dir), with origin already configured for push.
# qli-staging/* stays in the wipe list so a reset deletes the old seed branch
# left behind by the pre-workaround qli-staging/debian/latest state.
perform_repo_reset() {
  local lane="$1"
  # 1. Rebuild the default branch from scratch as a fresh orphan commit.
  log "Rebuilding ${PKG_BASE_REF} from scratch"
  git checkout --orphan e2e-default-rebuild >/dev/null
  git rm -rf --cached . >/dev/null 2>&1 || true
  find . -mindepth 1 -maxdepth 1 ! -name ".git" -exec rm -rf {} +
  rebuild_default_branch_tree || return 1
  git add -A
  if git diff --cached --quiet; then
    log "No files staged for ${PKG_BASE_REF} rebuild"
    return 1
  fi
  git commit -s -m "ci: rebuild pkg-example sandbox for e2e run" >/dev/null
  git branch -M e2e-default-rebuild "$PKG_BASE_REF"
  if ! git push origin "$PKG_BASE_REF" --force; then
    log "Failed to force-push rebuilt ${PKG_BASE_REF}"
    return 1
  fi

  # 2. Wipe all tags and ephemeral/packaging branches.
  #
  # Query the remote's live tag list directly instead of relying on the
  # local clone's `git tag` (populated at clone time, in cmd_prepare_repo,
  # well before this point) - a stale or racy local view here would leave
  # tags behind on origin, which breaks pkg-promote's "upstream tag not
  # already part of the repo" guard on a later promote-tag call. Retry a
  # few times before giving up, in case a delete hasn't propagated yet.
  log "Wiping tags and qcom/*, qli/*, qli-staging/*, upstream/latest, debian/pr/* branches"
  local remaining_tags attempt tag
  for attempt in 1 2 3; do
    for tag in $(git ls-remote --tags origin | awk '{print $2}' | grep -v '\^{}$' | sed 's#^refs/tags/##'); do
      git push origin --delete "$tag" >/dev/null 2>&1 || true
    done
    remaining_tags="$(git ls-remote --tags origin | awk '{print $2}' | grep -v '\^{}$' | sed 's#^refs/tags/##')"
    if [[ -z "$remaining_tags" ]]; then
      break
    fi
    log "Tags still present on origin after wipe attempt ${attempt}/3: $(echo "$remaining_tags" | tr '\n' ' ')"
    sleep 3
  done
  if [[ -n "$remaining_tags" ]]; then
    log "Failed to wipe all tags on origin after 3 attempts: $(echo "$remaining_tags" | tr '\n' ' ')"
    return 1
  fi
  git tag -l | xargs -r git tag -d >/dev/null 2>&1 || true

  git push origin --delete upstream/latest >/dev/null 2>&1 || true
  local branch
  for branch in $(git for-each-ref --format='%(refname:strip=3)' refs/remotes/origin/qcom refs/remotes/origin/qli refs/remotes/origin/qli-staging); do
    git push origin --delete "$branch" >/dev/null 2>&1 || true
  done
  for branch in $(git branch -r | grep 'origin/debian/pr/' | sed 's|origin/||'); do
    git push origin --delete "$branch" >/dev/null 2>&1 || true
  done

  git branch -D upstream/latest >/dev/null 2>&1 || true
  for branch in $(git for-each-ref --format='%(refname:short)' refs/heads/qcom refs/heads/qli refs/heads/qli-staging); do
    git branch -D "$branch" >/dev/null 2>&1 || true
  done

  # 3. Recreate the Debian seed branch as a fresh orphan branch.
  log "Recreating ${DEBIAN_SEED_BRANCH}"
  git checkout --orphan "$DEBIAN_SEED_BRANCH" >/dev/null
  git rm -rf --cached . >/dev/null 2>&1 || true
  find . -mindepth 1 -maxdepth 1 ! -name ".git" -exec rm -rf {} +
  rebuild_debian_seed_tree "$lane" || return 1
  git add -A
  if git diff --cached --quiet; then
    log "No files staged for ${DEBIAN_SEED_BRANCH} rebuild"
    return 1
  fi
  git commit -s -m "ci: seed ${DEBIAN_SEED_BRANCH} for e2e run" >/dev/null
  if ! git push origin --set-upstream "$DEBIAN_SEED_BRANCH" --force; then
    log "Failed to force-push recreated ${DEBIAN_SEED_BRANCH}"
    return 1
  fi

  git checkout "$PKG_BASE_REF" >/dev/null
  log "Reset complete"
}

LAST_RUN_ID=""
LAST_RUN_URL=""
LAST_RUN_CONCLUSION=""

find_dispatched_run() {
  local workflow="$1"
  local branch="$2"
  local event="$3"
  local start_iso="$4"

  local run_json
  run_json="$(gh_bot run list \
    -R "$PKG_REPO" \
    --workflow "$workflow" \
    --branch "$branch" \
    --event "$event" \
    --limit 30 \
    --json databaseId,createdAt,url \
    | jq -c --arg start "$start_iso" 'map(select(.createdAt >= $start)) | sort_by(.createdAt) | last')"

  if [[ "$run_json" == "null" || -z "$run_json" ]]; then
    return 1
  fi

  LAST_RUN_ID="$(jq -r '.databaseId' <<<"$run_json")"
  LAST_RUN_URL="$(jq -r '.url' <<<"$run_json")"
  return 0
}

wait_for_run_conclusion() {
  local run_id="$1"
  local max_attempts="${2:-360}"
  local sleep_seconds="${3:-5}"
  local auto_approve_pending="${4:-false}"

  local run_json status conclusion url attempt
  for attempt in $(seq 1 "$max_attempts"); do
    abort_if_cancelled
    run_json="$(gh_bot run view "$run_id" -R "$PKG_REPO" --json status,conclusion,url 2>&1)" || {
      log "Could not query run ${run_id} (attempt ${attempt}/${max_attempts}): ${run_json}"
      run_json=""
    }
    if [[ -n "$run_json" ]]; then
      status="$(jq -r '.status // empty' <<<"$run_json" 2>/dev/null || true)"
      conclusion="$(jq -r '.conclusion // empty' <<<"$run_json" 2>/dev/null || true)"
      url="$(jq -r '.url // empty' <<<"$run_json" 2>/dev/null || true)"

      if [[ -n "$url" ]]; then
        LAST_RUN_URL="$url"
      fi

      if [[ "$status" == "completed" ]]; then
        if [[ -n "$conclusion" && "$conclusion" != "null" ]]; then
          LAST_RUN_CONCLUSION="$conclusion"
        else
          LAST_RUN_CONCLUSION="failure"
        fi

        log "Run ${run_id} completed with conclusion=${LAST_RUN_CONCLUSION} (${LAST_RUN_URL})"
        if [[ "$LAST_RUN_CONCLUSION" == "success" ]]; then
          return 0
        fi
        return 1
      fi

      if (( attempt == 1 || attempt % 12 == 0 )); then
        log "Waiting for run ${run_id} (attempt ${attempt}/${max_attempts}, status=${status:-unknown})"
      fi

      if [[ "$auto_approve_pending" == "true" ]]; then
        approve_pending_deployments "$run_id" || true
      fi
    fi

    abort_if_cancelled
    sleep "$sleep_seconds"
  done

  log "Timed out waiting for run ${run_id} to complete after ${max_attempts} attempts"
  LAST_RUN_CONCLUSION="failure"
  return 1
}

dispatch_workflow_and_wait() {
  local workflow="$1"
  local branch="$2"
  local auto_approve_pending="false"
  shift 2

  if [[ "${1:-}" == "--auto-approve-pending-deployments" ]]; then
    auto_approve_pending="true"
    shift
  fi

  LAST_RUN_ID=""
  LAST_RUN_URL=""
  LAST_RUN_CONCLUSION="failure"

  local start_iso
  start_iso="$(iso_now)"

  log "Dispatching ${workflow} on ${branch} $*"
  if ! gh_bot workflow run "$workflow" -R "$PKG_REPO" --ref "$branch" "$@" >/dev/null; then
    log "Failed to dispatch ${workflow} on ${branch}"
    return 1
  fi

  local found=0 attempt
  for attempt in $(seq 1 80); do
    abort_if_cancelled
    if find_dispatched_run "$workflow" "$branch" "workflow_dispatch" "$start_iso"; then
      found=1
      break
    fi
    if (( attempt == 1 || attempt % 10 == 0 )); then
      log "Waiting for the dispatched ${workflow} run to appear (attempt ${attempt}/80)"
    fi
    abort_if_cancelled
    sleep 3
  done

  if [[ "$found" -ne 1 || -z "$LAST_RUN_ID" ]]; then
    log "Never found a dispatched run of ${workflow} on ${branch} after dispatching it"
    return 1
  fi

  log "Found run ${LAST_RUN_URL}, waiting for it to conclude"
  wait_for_run_conclusion "$LAST_RUN_ID" 360 5 "$auto_approve_pending"
}

approve_pending_deployments() {
  local run_id="$1"
  local env_ids_json payload

  local pending_json
  pending_json="$(gh_bot api \
    -H "Accept: application/vnd.github+json" \
    "/repos/${PKG_REPO}/actions/runs/${run_id}/pending_deployments" 2>/dev/null || true)"

  if [[ -z "$pending_json" || "$pending_json" == "[]" ]]; then
    return 0
  fi

  env_ids_json="$(jq -c '[.[] | select(.current_user_can_approve == true) | .environment.id] | unique' <<<"$pending_json")"
  if [[ "$env_ids_json" == "[]" || -z "$env_ids_json" ]]; then
    return 0
  fi

  payload="$(jq -n \
    --argjson environment_ids "$env_ids_json" \
    --arg state "approved" \
    --arg comment "Auto-approved by qli-ci pkg-example e2e loop" \
    '{state: $state, comment: $comment, environment_ids: $environment_ids}')"

  if ! gh_bot api \
    --method POST \
    -H "Accept: application/vnd.github+json" \
    "/repos/${PKG_REPO}/actions/runs/${run_id}/pending_deployments" \
    --input - >/dev/null 2>&1 <<<"$payload"; then
    echo "Warning: auto-approve call failed for pending deployments on run ${run_id}" >&2
    return 1
  fi

  return 0
}

LAST_PR_NUMBER=""
LAST_PR_URL=""
LAST_PR_HEAD=""
LAST_PR_HEAD_SHA=""

find_promotion_pr() {
  local base_branch="$1"
  local start_iso="$2"

  LAST_PR_NUMBER=""
  LAST_PR_URL=""
  LAST_PR_HEAD=""
  LAST_PR_HEAD_SHA=""

  local pr_json
  pr_json="$(gh_bot pr list \
    -R "$PKG_REPO" \
    --state open \
    --base "$base_branch" \
    --limit 50 \
    --json number,url,headRefName,createdAt \
    | jq -c --arg start "$start_iso" 'map(select(.createdAt >= $start and (.headRefName | startswith("debian/pr/")))) | sort_by(.createdAt) | last')"

  if [[ "$pr_json" == "null" || -z "$pr_json" ]]; then
    log "No open promotion PR found targeting ${base_branch} created since ${start_iso}"
    return 1
  fi

  LAST_PR_NUMBER="$(jq -r '.number' <<<"$pr_json")"
  LAST_PR_URL="$(jq -r '.url' <<<"$pr_json")"
  LAST_PR_HEAD="$(jq -r '.headRefName' <<<"$pr_json")"
  LAST_PR_HEAD_SHA="$(gh_bot pr view "$LAST_PR_NUMBER" -R "$PKG_REPO" --json headRefOid --jq '.headRefOid' 2>&1)" || {
    log "Failed to read head SHA for PR #${LAST_PR_NUMBER}: ${LAST_PR_HEAD_SHA}"
    LAST_PR_HEAD_SHA=""
  }

  if [[ -z "$LAST_PR_NUMBER" || -z "$LAST_PR_HEAD" || -z "$LAST_PR_HEAD_SHA" ]]; then
    log "Promotion PR metadata incomplete: number=${LAST_PR_NUMBER:-<empty>} head=${LAST_PR_HEAD:-<empty>} head_sha=${LAST_PR_HEAD_SHA:-<empty>}"
    return 1
  fi

  log "Found promotion PR ${LAST_PR_URL} (head ${LAST_PR_HEAD})"
  return 0
}

wait_for_pr_build() {
  local pr_branch="$1"
  local pr_head_sha="$2"

  LAST_RUN_ID=""
  LAST_RUN_URL=""
  LAST_RUN_CONCLUSION="failure"

  log "Waiting for a PR Build run on ${pr_branch} matching head SHA ${pr_head_sha}"

  local found=0 attempt
  for attempt in $(seq 1 100); do
    abort_if_cancelled
    local run_json
    run_json="$(gh_bot run list \
      -R "$PKG_REPO" \
      --workflow .github/workflows/pkg-pr-hook.yml \
      --branch "$pr_branch" \
      --event pull_request \
      --limit 40 \
      --json databaseId,headSha,url,createdAt \
      | jq -c --arg sha "$pr_head_sha" 'map(select(.headSha == $sha)) | sort_by(.createdAt) | last')"

    if [[ "$run_json" != "null" && -n "$run_json" ]]; then
      LAST_RUN_ID="$(jq -r '.databaseId' <<<"$run_json")"
      LAST_RUN_URL="$(jq -r '.url' <<<"$run_json")"
      found=1
      break
    fi

    if (( attempt == 1 || attempt % 12 == 0 )); then
      log "Still waiting for a PR Build run on ${pr_branch} (attempt ${attempt}/100)"
    fi

    abort_if_cancelled
    sleep 5
  done

  if [[ "$found" -ne 1 || -z "$LAST_RUN_ID" ]]; then
    log "Never found a PR Build run on ${pr_branch} matching head SHA ${pr_head_sha}"
    return 1
  fi

  log "Found PR Build run ${LAST_RUN_URL}, waiting for it to conclude"
  wait_for_run_conclusion "$LAST_RUN_ID" 360 5
}

DEBUSINE_CHECK_CONTEXT="Debusine CI"

# Polls the commit's combined status for the "Debusine CI" context that
# debusine-pr-check.yml posts once its workflow_run reaction to
# debusine-pr-hook.yml resolves. There is no dispatched run to watch here
# (unlike wait_for_pr_build): debusine-pr-check.yml is workflow_run
# triggered, so the only observable signal is the commit status itself.
wait_for_debusine_check() {
  local pr_head_sha="$1"
  local max_attempts="${2:-360}"
  local sleep_seconds="${3:-5}"

  log "Waiting for the ${DEBUSINE_CHECK_CONTEXT} commit status on ${pr_head_sha}"

  local status_json status attempt
  for attempt in $(seq 1 "$max_attempts"); do
    abort_if_cancelled
    status_json="$(gh_bot api "/repos/${PKG_REPO}/commits/${pr_head_sha}/status" 2>&1)" || {
      log "Could not query commit status for ${pr_head_sha} (attempt ${attempt}/${max_attempts}): ${status_json}"
      status_json=""
    }
    if [[ -n "$status_json" ]]; then
      status="$(jq -r --arg ctx "$DEBUSINE_CHECK_CONTEXT" '[.statuses[]? | select(.context == $ctx)] | first | .state // empty' <<<"$status_json" 2>/dev/null || true)"
      case "$status" in
        success)
          log "${DEBUSINE_CHECK_CONTEXT} succeeded for ${pr_head_sha}"
          return 0
          ;;
        failure|error)
          log "${DEBUSINE_CHECK_CONTEXT} concluded ${status} for ${pr_head_sha}"
          return 1
          ;;
      esac
    fi

    if (( attempt == 1 || attempt % 12 == 0 )); then
      log "Still waiting for ${DEBUSINE_CHECK_CONTEXT} on ${pr_head_sha} (attempt ${attempt}/${max_attempts}, current status=${status:-none yet})"
    fi

    abort_if_cancelled
    sleep "$sleep_seconds"
  done

  log "Timed out waiting for ${DEBUSINE_CHECK_CONTEXT} on ${pr_head_sha} after ${max_attempts} attempts"
  return 1
}

merge_promotion_pr() {
  local pr_number="$1"
  local merge_output

  log "Merging promotion PR #${pr_number}"

  local attempt
  for attempt in $(seq 1 12); do
    abort_if_cancelled
    # If merge command itself succeeds, treat that as final success.
    if merge_output="$(gh_bot pr merge "$pr_number" -R "$PKG_REPO" --merge 2>&1)"; then
      log "Merged PR #${pr_number}"
      return 0
    fi

    # Idempotent retries: another attempt might have already merged the PR.
    if [[ "$merge_output" == *"already merged"* ]]; then
      log "PR #${pr_number} was already merged"
      return 0
    fi

    # Fallback probe when API metadata is available.
    if [[ "$(gh_bot pr view "$pr_number" -R "$PKG_REPO" --json merged --jq '.merged' 2>/dev/null || echo "false")" == "true" ]]; then
      log "PR #${pr_number} shows as merged on retry check"
      return 0
    fi
    log "Merge attempt ${attempt}/12 for PR #${pr_number} failed: ${merge_output}"
    abort_if_cancelled
    sleep 10
  done

  if [[ -n "${merge_output:-}" ]]; then
    echo "$merge_output" >&2
  fi
  return 1
}

# Opens a genuine fork PR against $DEBIAN_SEED_BRANCH, authenticated as a
# dedicated bot account that deliberately has no write access to
# pkg-example, then waits for the Debusine CI commit status before closing
# it. Unlike promote-tag's same-repo bot PR (which GitHub always treats as
# trusted, since that bot has write access), this is the only path in the
# loop that exercises the actual condition debusine-pr-check.yml's
# resolve-pr job must handle: workflow_run.pull_requests[] is empty because
# the PR's head repo differs from its base repo and its author lacks write
# access. Must be called from inside the pkg-example clone (repo_dir), with
# origin/$DEBIAN_SEED_BRANCH present.
#
# Only echoes the final PR URL to stdout on success; all progress goes to
# stderr via log(), so callers can capture the URL with a bare $(...).
perform_fork_pr_check() {
  local target_branch="$DEBIAN_SEED_BRANCH"
  local start_ref="origin/${target_branch}"

  if [[ -z "$FORK_BOT_TOKEN" || -z "$FORK_BOT_USER" || -z "$FORK_BOT_REPO_NAME" ]]; then
    log "FORK_BOT_TOKEN, FORK_BOT_USER, and FORK_BOT_REPO_NAME must all be set to run the fork PR check"
    return 1
  fi

  local fork_repo="${FORK_BOT_USER}/${FORK_BOT_REPO_NAME}"
  if ! gh_fork_bot api "repos/${fork_repo}" >/dev/null 2>&1; then
    log "Fork ${fork_repo} is not reachable with FORK_BOT_TOKEN; confirm it exists and the token can access it"
    return 1
  fi

  log "Using fork ${fork_repo} for the fork PR check"

  git remote remove fork >/dev/null 2>&1 || true
  git remote add fork "https://x-access-token:${FORK_BOT_TOKEN}@github.com/${fork_repo}.git"

  local branch="fork-pr-check-${RUN_ID_FALLBACK}-$(date +%s)"
  local checkout_output
  if ! checkout_output="$(git checkout -b "$branch" "$start_ref" 2>&1)"; then
    log "Failed to create branch ${branch} off ${start_ref}: ${checkout_output}"
    return 1
  fi

  # A PR needs a diff and each run a fresh head SHA. Keep the change inside
  # debian/: anything outside it is an unrecorded upstream change for a
  # 3.0 (quilt) package and dpkg-source refuses to build.
  echo "# fork PR check: run ${RUN_ID_FALLBACK} at $(iso_now)" >> debian/copyright
  git add debian/copyright
  local commit_output
  if ! commit_output="$(git -c user.name="pkg-example fork bot" -c user.email="${FORK_BOT_USER}@users.noreply.github.com" \
      commit -s -m "test: fork PR check dummy change" 2>&1)"; then
    log "Failed to commit fork PR check change: ${commit_output}"
    git checkout "$PKG_BASE_REF" >/dev/null 2>&1 || true
    return 1
  fi

  local head_sha
  head_sha="$(git rev-parse HEAD)"

  local push_output
  if ! push_output="$(git push fork "${branch}:${branch}" --force 2>&1)"; then
    log "Failed to push ${branch} to fork ${fork_repo}: ${push_output}"
    git checkout "$PKG_BASE_REF" >/dev/null 2>&1 || true
    return 1
  fi

  log "Opening fork PR from ${FORK_BOT_USER}:${branch} against ${PKG_REPO}:${target_branch}"
  local pr_url
  if ! pr_url="$(gh_fork_bot pr create -R "$PKG_REPO" \
      --base "$target_branch" \
      --head "${FORK_BOT_USER}:${branch}" \
      --title "test: fork PR check smoke test (run ${RUN_ID_FALLBACK})" \
      --body "Disposable PR opened by the qli-ci pkg-example e2e loop to exercise the real fork-PR path of debusine-pr-check.yml (workflow_run.pull_requests[] empty, read-only token, no secrets). Safe to ignore; closed automatically once Debusine CI reports a status." \
      2>&1)"; then
    log "Failed to open fork PR: ${pr_url}"
    git checkout "$PKG_BASE_REF" >/dev/null 2>&1 || true
    return 1
  fi
  local pr_number="${pr_url##*/}"
  log "Opened fork PR ${pr_url} (head SHA ${head_sha})"

  local check_rc=0
  wait_for_debusine_check "$head_sha" || check_rc=$?

  log "Closing fork PR #${pr_number}"
  gh_fork_bot pr close "$pr_number" -R "$PKG_REPO" >/dev/null 2>&1 || \
    log "Failed to close fork PR #${pr_number} (continuing)"
  git push fork --delete "$branch" >/dev/null 2>&1 || \
    log "Failed to delete fork branch ${branch} (continuing)"

  git checkout "$PKG_BASE_REF" >/dev/null 2>&1 || true
  git branch -D "$branch" >/dev/null 2>&1 || true

  if [[ "$check_rc" -ne 0 ]]; then
    return 1
  fi

  echo "$pr_url"
  return 0
}

cmd_init() {
  require_cmd jq
  require_cmd gh
  require_cmd git

  if [[ -z "$QLI_CI_REF" ]]; then
    echo "QLI_CI_REF must be set" >&2
    return 1
  fi

  local enable_debian enable_ubuntu enable_debusine
  enable_debian="$(normalize_bool "$ENABLE_DEBIAN_PATH_RAW")"
  enable_ubuntu="$(normalize_bool "$ENABLE_UBUNTU_PATH_RAW")"
  enable_debusine="$(normalize_bool "$ENABLE_DEBUSINE_PATH_RAW")"

  jq -n \
    --arg qli_ref "$QLI_CI_REF" \
    --arg qli_pr "$QLI_CI_PR_NUMBER" \
    --arg promote_mode "$PROMOTE_MODE" \
    --arg summary "$SUMMARY_FILE" \
    --arg skip "$IS_FORK_PR" \
    --argjson enable_debian "$enable_debian" \
    --argjson enable_ubuntu "$enable_ubuntu" \
    --argjson enable_debusine "$enable_debusine" \
    --arg release_epoch "$(( $(date -u +%s) / 60 ))" \
    '{
      meta: {
        qli_ci_ref: $qli_ref,
        qli_ci_pr_number: $qli_pr,
        promote_mode: $promote_mode,
        summary_file: $summary,
        skip: ($skip == "true"),
        enable_debian: $enable_debian,
        enable_ubuntu: $enable_ubuntu,
        enable_debusine: $enable_debusine,
        prepared: false,
        release_epoch: $release_epoch,
        overall_failure: false,
        note: "",
        repo_dir: ""
      },
      lanes: {
        "fork-pr-check": {
          fork_pr_check: {status: "skipped", url: ""}
        },
        debusine: {
          reset: {status: "skipped", url: ""},
          seed: {status: "n/a", url: ""},
          daily: {status: "skipped", url: ""},
          tags: {
            "v1.0.0": {
              promote: {status: "skipped", url: ""},
              sync: {status: "skipped", url: ""},
              prbuild: {status: "skipped", url: ""},
              merge: {status: "skipped", url: ""},
              release: {status: "skipped", url: ""},
              pr: {number: "", url: "", head: "", head_sha: ""}
            },
            "v1.1.0": {
              promote: {status: "skipped", url: ""},
              sync: {status: "skipped", url: ""},
              prbuild: {status: "skipped", url: ""},
              merge: {status: "skipped", url: ""},
              release: {status: "skipped", url: ""},
              pr: {number: "", url: "", head: "", head_sha: ""}
            }
          }
        },
        debian: {
          reset: {status: "skipped", url: ""},
          seed: {status: "n/a", url: ""},
          tags: {
            "v1.0.0": {
              promote: {status: "skipped", url: ""},
              sync: {status: "skipped", url: ""},
              prbuild: {status: "skipped", url: ""},
              merge: {status: "skipped", url: ""},
              release: {status: "skipped", url: ""},
              pr: {number: "", url: "", head: "", head_sha: ""}
            },
            "v1.1.0": {
              promote: {status: "skipped", url: ""},
              sync: {status: "skipped", url: ""},
              prbuild: {status: "skipped", url: ""},
              merge: {status: "skipped", url: ""},
              release: {status: "skipped", url: ""},
              pr: {number: "", url: "", head: "", head_sha: ""}
            }
          }
        },
        ubuntu: {
          reset: {status: "skipped", url: ""},
          seed: {status: "skipped", url: ""},
          tags: {
            "v1.0.0": {
              promote: {status: "skipped", url: ""},
              sync: {status: "skipped", url: ""},
              prbuild: {status: "skipped", url: ""},
              merge: {status: "skipped", url: ""},
              release: {status: "skipped", url: ""},
              pr: {number: "", url: "", head: "", head_sha: ""}
            },
            "v1.1.0": {
              promote: {status: "skipped", url: ""},
              sync: {status: "skipped", url: ""},
              prbuild: {status: "skipped", url: ""},
              merge: {status: "skipped", url: ""},
              release: {status: "skipped", url: ""},
              pr: {number: "", url: "", head: "", head_sha: ""}
            }
          }
        }
      }
    }' > "$STATE_FILE"

  if [[ "$IS_FORK_PR" == "true" ]]; then
    state_set_meta_str "note" "Fork PR detected; skipping because required secrets are not available to fork-triggered pull_request runs."
  elif [[ "$enable_debian" != "true" || "$enable_ubuntu" != "true" || "$enable_debusine" != "true" ]]; then
    state_set_meta_str "note" "Path toggles: ENABLE_DEBUSINE_PATH=${enable_debusine}, ENABLE_DEBIAN_PATH=${enable_debian}, ENABLE_UBUNTU_PATH=${enable_ubuntu}"
  fi

  write_output "summary_file" "$SUMMARY_FILE"
  return 0
}

cmd_prepare_repo() {
  ensure_state

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    return 0
  fi

  if [[ -z "$BOT_TOKEN" ]]; then
    mark_overall_failure "BOT_TOKEN is required to prepare pkg-example clone"
    return 1
  fi

  local repo_dir
  repo_dir="/tmp/pkg-example-e2e-${RUN_ID_FALLBACK}-${RANDOM}"

  rm -rf "$repo_dir"

  log "Cloning ${PKG_REPO} into ${repo_dir}"
  if ! git clone "https://x-access-token:${BOT_TOKEN}@github.com/${PKG_REPO}.git" "$repo_dir" >/dev/null; then
    mark_overall_failure "Failed to clone ${PKG_REPO}"
    return 1
  fi

  (
    cd "$repo_dir"
    git config user.name "GitHub Service Bot"
    git config user.email "githubservice@qti.qualcomm.com"
    git remote set-url origin "https://x-access-token:${BOT_TOKEN}@github.com/${PKG_REPO}.git"
  )
  rc=$?

  if [[ "$rc" -ne 0 ]]; then
    mark_overall_failure "Failed preparing pkg-example clone"
    return 1
  fi

  state_set_meta_str "repo_dir" "$repo_dir"
  state_set_meta_bool "prepared" "true"
  return 0
}

cmd_reset_lane() {
  ensure_state
  local lane="$1"

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    set_lane_phase "$lane" "reset" "skipped" ""
    return 0
  fi

  if [[ "$(lane_is_enabled "$lane")" != "true" ]]; then
    set_lane_phase "$lane" "reset" "skipped" ""
    return 0
  fi

  if [[ "$(state_get '.meta.prepared')" != "true" ]]; then
    set_lane_phase "$lane" "reset" "skipped" ""
    return 0
  fi

  local repo_dir
  repo_dir="$(state_get '.meta.repo_dir')"

  if [[ -z "$repo_dir" || ! -d "$repo_dir" ]]; then
    set_lane_phase "$lane" "reset" "failure" ""
    mark_overall_failure "Missing local repo clone during reset for lane ${lane}"
    return 1
  fi

  (
    cd "$repo_dir"
    perform_repo_reset "$lane"
  )
  rc=$?

  if [[ "$rc" -eq 0 ]]; then
    set_lane_phase "$lane" "reset" "success" "https://github.com/${PKG_REPO}/tree/${PKG_BASE_REF}"
    return 0
  fi

  set_lane_phase "$lane" "reset" "failure" "https://github.com/${PKG_REPO}/branches"
  mark_overall_failure "Reset failed for lane ${lane}"
  return 1
}

cmd_seed_ubuntu() {
  ensure_state

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    set_lane_phase "ubuntu" "seed" "skipped" ""
    return 0
  fi

  if [[ "$(lane_is_enabled "ubuntu")" != "true" ]]; then
    set_lane_phase "ubuntu" "seed" "skipped" ""
    return 0
  fi

  if [[ "$(get_lane_phase_status "ubuntu" "reset")" != "success" ]]; then
    set_lane_phase "ubuntu" "seed" "skipped" ""
    return 0
  fi

  local repo_dir
  repo_dir="$(state_get '.meta.repo_dir')"

  if [[ -z "$repo_dir" || ! -d "$repo_dir" ]]; then
    set_lane_phase "ubuntu" "seed" "failure" ""
    mark_overall_failure "Missing local repo clone during ubuntu seed"
    return 1
  fi

  log "Seeding qcom/ubuntu/resolute from ${DEBIAN_SEED_BRANCH}"
  (
    cd "$repo_dir"
    git fetch origin "$DEBIAN_SEED_BRANCH" >/dev/null 2>&1
    git checkout -B qcom/ubuntu/resolute "origin/${DEBIAN_SEED_BRANCH}" >/dev/null 2>&1
    git push origin HEAD:refs/heads/qcom/ubuntu/resolute --force >/dev/null 2>&1
    git checkout "$PKG_BASE_REF" >/dev/null 2>&1
  )
  rc=$?

  if [[ "$rc" -eq 0 ]]; then
    set_lane_phase "ubuntu" "seed" "success" "https://github.com/${PKG_REPO}/tree/qcom/ubuntu/resolute"
    return 0
  fi

  set_lane_phase "ubuntu" "seed" "failure" "https://github.com/${PKG_REPO}/branches"
  mark_overall_failure "Failed creating qcom/ubuntu/resolute"
  return 1
}

cmd_seed_prebuilt_fixtures() {
  ensure_state
  local lane="${1:-ubuntu}"

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    return 0
  fi

  if [[ "$(lane_is_enabled "$lane")" != "true" ]]; then
    return 0
  fi

  if [[ "$(get_lane_phase_status "$lane" "reset")" != "success" ]]; then
    return 0
  fi

  if [[ "$lane" == "ubuntu" && "$(get_lane_phase_status "ubuntu" "seed")" != "success" ]]; then
    return 0
  fi

  if [[ -z "$BOT_TOKEN" ]]; then
    mark_overall_failure "BOT_TOKEN is required to seed prebuilt fixtures"
    return 1
  fi

  require_cmd tar

  log "Seeding prebuilt fixtures for ${lane}"

  local prebuilt_fixture_cc
  if ! prebuilt_fixture_cc="$(resolve_prebuilt_fixture_compiler)"; then
    mark_overall_failure "Missing arm64 compiler for prebuilt fixture generation (need aarch64-linux-gnu-gcc, or run on arm64 with gcc)"
    return 1
  fi

  local lane_branch_value repo_dir initial_tag initial_package
  lane_branch_value="$(lane_branch "$lane")"
  repo_dir="$(state_get '.meta.repo_dir')"
  initial_tag="bootstrap"
  initial_package="$(prebuilt_package_name_for_tag "${PREBUILT_TAGS[0]}")"

  if [[ -z "$repo_dir" || ! -d "$repo_dir" ]]; then
    mark_overall_failure "Missing local repo clone during prebuilt fixture seed"
    return 1
  fi

  (
    cd "$repo_dir"
    git remote set-url origin "https://x-access-token:${BOT_TOKEN}@github.com/${PKG_REPO}.git"
    git fetch origin "$lane_branch_value" >/dev/null 2>&1
    git checkout -B "$lane_branch_value" "origin/$lane_branch_value" >/dev/null 2>&1

    rm -rf "$PREBUILT_FIXTURE_ROOT"
    for tag in "${PREBUILT_TAGS[@]}"; do
      PREBUILT_FIXTURE_CC="$prebuilt_fixture_cc" create_prebuilt_fixture_archive "$repo_dir" "$tag"
    done

    cat > upstream.conf <<EOF
export ARTIFACTORY="file://\$(cd "\$(dirname "\${BASH_SOURCE[0]}")" && pwd)/${PREBUILT_FIXTURE_ROOT}"
export TAG="${initial_tag}"
export DISTRO="${PREBUILT_DISTRO}"
export PACKAGE_NAME="${initial_package}"
EOF

    git add upstream.conf "$PREBUILT_FIXTURE_ROOT"
    if ! git diff --cached --quiet; then
      git commit -s -m "ci: seed local prebuilt fixtures for e2e loop" >/dev/null 2>&1 || true
      git push origin "HEAD:refs/heads/${lane_branch_value}" >/dev/null 2>&1
    fi

    git checkout "$PKG_BASE_REF" >/dev/null 2>&1
  )
  rc=$?

  if [[ "$rc" -ne 0 ]]; then
    mark_overall_failure "Failed prebuilt fixture seed for lane ${lane}"
    return 1
  fi

  return 0
}

cmd_promote_tag() {
  ensure_state
  local lane="$1"
  local tag="$2"
  local mode="${3:-$PROMOTE_MODE}"

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    set_tag_phase "$lane" "$tag" "promote" "skipped" ""
    return 0
  fi

  if [[ "$(lane_is_enabled "$lane")" != "true" ]]; then
    set_tag_phase "$lane" "$tag" "promote" "skipped" ""
    return 0
  fi

  if [[ "$(get_lane_phase_status "$lane" "reset")" != "success" ]]; then
    set_tag_phase "$lane" "$tag" "promote" "skipped" ""
    return 0
  fi

  if [[ "$lane" == "ubuntu" && "$(get_lane_phase_status "ubuntu" "seed")" != "success" ]]; then
    set_tag_phase "$lane" "$tag" "promote" "skipped" ""
    return 0
  fi

  local lane_branch promote_start
  lane_branch="$(lane_branch "$lane")"
  promote_start="$(iso_now)"

  if [[ "$mode" == "prebuilt" ]]; then
    local new_package_name new_debian_version
    new_package_name="$(prebuilt_package_name_for_tag "$tag")"
    new_debian_version="$(prebuilt_debian_version_for_tag "$tag")"

    if ! dispatch_workflow_and_wait .github/workflows/pkg-promote-prebuilt.yml "$PKG_BASE_REF" -f debian-branch="$lane_branch" -f new-tag="$tag" -f new-package-name="$new_package_name" -f new-debian-version="$new_debian_version"; then
      set_tag_phase "$lane" "$tag" "promote" "failure" "$LAST_RUN_URL"
      mark_overall_failure "Promote (${mode}) failed for ${lane} ${tag}"
      return 1
    fi
  elif [[ "$mode" == "source" ]]; then
    if ! dispatch_workflow_and_wait .github/workflows/pkg-promote.yml "$PKG_BASE_REF" -f debian-branch="$lane_branch" -f upstream-tag="$tag"; then
      set_tag_phase "$lane" "$tag" "promote" "failure" "$LAST_RUN_URL"
      mark_overall_failure "Promote (${mode}) failed for ${lane} ${tag}"
      return 1
    fi
  else
    set_tag_phase "$lane" "$tag" "promote" "failure" ""
    mark_overall_failure "Unsupported promote mode '${mode}'"
    return 1
  fi

  set_tag_phase "$lane" "$tag" "promote" "success" "$LAST_RUN_URL"

  if ! find_promotion_pr "$lane_branch" "$promote_start"; then
    set_tag_phase "$lane" "$tag" "promote" "failure" "$LAST_RUN_URL"
    mark_overall_failure "Promotion PR not found for ${lane} ${tag}"
    return 1
  fi

  set_tag_pr_meta "$lane" "$tag" "$LAST_PR_NUMBER" "$LAST_PR_URL" "$LAST_PR_HEAD" "$LAST_PR_HEAD_SHA"
  return 0
}

cmd_sync_pr_hook() {
  ensure_state
  local lane="$1"
  local tag="$2"

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    set_tag_phase "$lane" "$tag" "sync" "skipped" ""
    return 0
  fi

  if [[ "$(lane_is_enabled "$lane")" != "true" ]]; then
    set_tag_phase "$lane" "$tag" "sync" "skipped" ""
    return 0
  fi

  if [[ "$(get_tag_phase_status "$lane" "$tag" "promote")" != "success" ]]; then
    set_tag_phase "$lane" "$tag" "sync" "skipped" ""
    return 0
  fi

  local pr_number pr_head repo_dir refreshed_sha_file
  pr_number="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.number")"
  pr_head="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.head")"
  repo_dir="$(state_get '.meta.repo_dir')"

  if [[ -z "$pr_number" || -z "$pr_head" || -z "$repo_dir" || ! -d "$repo_dir" ]]; then
    set_tag_phase "$lane" "$tag" "sync" "failure" ""
    mark_overall_failure "Missing PR metadata for sync ${lane} ${tag}"
    return 1
  fi
  refreshed_sha_file="${repo_dir}/.pkg-example-e2e-pr-head-sha"
  rm -f "$refreshed_sha_file"

  (
    cd "$repo_dir"
    git fetch origin "$pr_head" >/dev/null 2>&1
    git checkout -B "$pr_head" "origin/$pr_head" >/dev/null 2>&1
    patch_qli_ref_file .github/workflows/pkg-pr-hook.yml

    if ! git diff --quiet -- .github/workflows/pkg-pr-hook.yml; then
      git add .github/workflows/pkg-pr-hook.yml
      git commit -s -m "ci: pin pr hook to qli-ci ref ${QLI_CI_REF}" >/dev/null 2>&1 || true
      git push origin "HEAD:refs/heads/${pr_head}" >/dev/null 2>&1
    fi

    # Record the exact head SHA we expect PR-build to run against.
    refreshed_sha_local="$(git rev-parse HEAD)"
    printf '%s' "$refreshed_sha_local" > "$refreshed_sha_file"

    git checkout "$PKG_BASE_REF" >/dev/null 2>&1
  )
  rc=$?

  if [[ "$rc" -ne 0 ]]; then
    set_tag_phase "$lane" "$tag" "sync" "failure" "$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.url")"
    mark_overall_failure "Failed sync PR hook for ${lane} ${tag}"
    return 1
  fi

  local refreshed_sha
  if [[ -f "$refreshed_sha_file" ]]; then
    refreshed_sha="$(cat "$refreshed_sha_file")"
    rm -f "$refreshed_sha_file"
  fi

  if [[ -z "$refreshed_sha" ]]; then
    for _ in $(seq 1 12); do
      abort_if_cancelled
      refreshed_sha="$(gh_bot pr view "$pr_number" -R "$PKG_REPO" --json headRefOid --jq '.headRefOid' 2>/dev/null || true)"
      if [[ -n "$refreshed_sha" ]]; then
        break
      fi
      abort_if_cancelled
      sleep 2
    done
  fi

  if [[ -z "$refreshed_sha" ]]; then
    set_tag_phase "$lane" "$tag" "sync" "failure" "$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.url")"
    mark_overall_failure "Unable to read refreshed PR SHA for ${lane} ${tag}"
    return 1
  fi

  set_tag_pr_meta "$lane" "$tag" "$pr_number" "$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.url")" "$pr_head" "$refreshed_sha"
  set_tag_phase "$lane" "$tag" "sync" "success" "$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.url")"
  return 0
}

cmd_wait_pr_build() {
  ensure_state
  local lane="$1"
  local tag="$2"

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    set_tag_phase "$lane" "$tag" "prbuild" "skipped" ""
    return 0
  fi

  if [[ "$(lane_is_enabled "$lane")" != "true" ]]; then
    set_tag_phase "$lane" "$tag" "prbuild" "skipped" ""
    return 0
  fi

  if [[ "$(get_tag_phase_status "$lane" "$tag" "sync")" != "success" ]]; then
    set_tag_phase "$lane" "$tag" "prbuild" "skipped" ""
    return 0
  fi

  local pr_head pr_head_sha
  pr_head="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.head")"
  pr_head_sha="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.head_sha")"

  if [[ -z "$pr_head" || -z "$pr_head_sha" ]]; then
    set_tag_phase "$lane" "$tag" "prbuild" "failure" ""
    mark_overall_failure "Missing PR branch/SHA for wait ${lane} ${tag}"
    return 1
  fi

  if wait_for_pr_build "$pr_head" "$pr_head_sha"; then
    set_tag_phase "$lane" "$tag" "prbuild" "success" "$LAST_RUN_URL"
    return 0
  fi

  set_tag_phase "$lane" "$tag" "prbuild" "failure" "${LAST_RUN_URL:-$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.url")}"
  mark_overall_failure "PR build failed for ${lane} ${tag}"
  return 1
}

# Debusine lane equivalent of cmd_wait_pr_build: there is no dispatched run to
# watch here, and no PR-hook ref to re-patch (reset already pinned
# debusine-pr-hook.yml on qcom/debian/latest), so this gates directly on "promote" and records
# its result in the "prbuild" phase, keeping merge/release gating identical
# across lanes.
cmd_wait_debusine_check() {
  ensure_state
  local lane="$1"
  local tag="$2"

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    set_tag_phase "$lane" "$tag" "prbuild" "skipped" ""
    return 0
  fi

  if [[ "$(lane_is_enabled "$lane")" != "true" ]]; then
    set_tag_phase "$lane" "$tag" "prbuild" "skipped" ""
    return 0
  fi

  if [[ "$(get_tag_phase_status "$lane" "$tag" "promote")" != "success" ]]; then
    set_tag_phase "$lane" "$tag" "prbuild" "skipped" ""
    return 0
  fi

  local pr_head_sha pr_url
  pr_head_sha="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.head_sha")"
  pr_url="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.url")"

  if [[ -z "$pr_head_sha" ]]; then
    set_tag_phase "$lane" "$tag" "prbuild" "failure" "$pr_url"
    mark_overall_failure "Missing PR head SHA for debusine check ${lane} ${tag}"
    return 1
  fi

  if wait_for_debusine_check "$pr_head_sha"; then
    set_tag_phase "$lane" "$tag" "prbuild" "success" "$pr_url"
    return 0
  fi

  set_tag_phase "$lane" "$tag" "prbuild" "failure" "$pr_url"
  mark_overall_failure "Debusine CI check failed for ${lane} ${tag}"
  return 1
}

# Standalone job, run once per e2e run against $DEBIAN_SEED_BRANCH as the
# debusine lane (or an earlier run) left it: a smoke test of the real fork-PR
# path, distinct from the debusine lane's same-repo promotion PRs.
cmd_fork_pr_check() {
  ensure_state

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    set_lane_phase "fork-pr-check" "fork_pr_check" "skipped" ""
    return 0
  fi

  local repo_dir
  repo_dir="$(state_get '.meta.repo_dir')"
  if [[ -z "$repo_dir" || ! -d "$repo_dir" ]]; then
    set_lane_phase "fork-pr-check" "fork_pr_check" "failure" ""
    mark_overall_failure "Missing local repo clone during fork PR check"
    return 1
  fi

  if ! git -C "$repo_dir" rev-parse --verify --quiet "origin/${DEBIAN_SEED_BRANCH}" >/dev/null; then
    set_lane_phase "fork-pr-check" "fork_pr_check" "failure" ""
    mark_overall_failure "${DEBIAN_SEED_BRANCH} branch not found in pkg-example"
    return 1
  fi

  # The fork PR runs the hook from its base branch and the check from the
  # default branch, so both must have been seeded with the qli-ci ref under
  # test. Otherwise (debusine lane disabled, or failed before its reset) this
  # would test whatever qli-ci commit the last run left there. Read the ref
  # under test from the state init recorded: this step's environment does
  # not carry QLI_CI_REF.
  local qli_ci_ref
  qli_ci_ref="$(state_get '.meta.qli_ci_ref')"
  if [[ -z "$qli_ci_ref" ]] || \
     ! qli_ref_pinned_in "$repo_dir" "origin/${DEBIAN_SEED_BRANCH}" .github/workflows/debusine-pr-hook.yml "$qli_ci_ref" || \
     ! qli_ref_pinned_in "$repo_dir" "origin/${PKG_BASE_REF}" .github/workflows/debusine-pr-check.yml "$qli_ci_ref"; then
    set_lane_phase "fork-pr-check" "fork_pr_check" "failure" ""
    mark_overall_failure "Fork PR check: pkg-example was not seeded with qli-ci ref '${qli_ci_ref}' by this run"
    return 1
  fi

  local pr_url=""
  if pr_url="$(cd "$repo_dir" && perform_fork_pr_check)"; then
    set_lane_phase "fork-pr-check" "fork_pr_check" "success" "$pr_url"
    return 0
  fi

  set_lane_phase "fork-pr-check" "fork_pr_check" "failure" ""
  mark_overall_failure "Fork PR check failed"
  return 1
}

cmd_merge_pr() {
  ensure_state
  local lane="$1"
  local tag="$2"

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    set_tag_phase "$lane" "$tag" "merge" "skipped" ""
    return 0
  fi

  if [[ "$(lane_is_enabled "$lane")" != "true" ]]; then
    set_tag_phase "$lane" "$tag" "merge" "skipped" ""
    return 0
  fi

  if [[ "$(get_tag_phase_status "$lane" "$tag" "prbuild")" != "success" ]]; then
    set_tag_phase "$lane" "$tag" "merge" "skipped" ""
    return 0
  fi

  local pr_number pr_url
  pr_number="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.number")"
  pr_url="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].pr.url")"

  if [[ -z "$pr_number" ]]; then
    set_tag_phase "$lane" "$tag" "merge" "failure" "$pr_url"
    mark_overall_failure "Missing PR number during merge ${lane} ${tag}"
    return 1
  fi

  if merge_promotion_pr "$pr_number"; then
    set_tag_phase "$lane" "$tag" "merge" "success" "$pr_url"
    return 0
  fi

  set_tag_phase "$lane" "$tag" "merge" "failure" "$pr_url"
  mark_overall_failure "Merge failed for ${lane} ${tag}"
  return 1
}

cmd_release_tag() {
  ensure_state
  local lane="$1"
  local tag="$2"

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    set_tag_phase "$lane" "$tag" "release" "skipped" ""
    return 0
  fi

  if [[ "$(lane_is_enabled "$lane")" != "true" ]]; then
    set_tag_phase "$lane" "$tag" "release" "skipped" ""
    return 0
  fi

  if [[ "$(get_tag_phase_status "$lane" "$tag" "merge")" != "success" ]]; then
    set_tag_phase "$lane" "$tag" "release" "skipped" ""
    return 0
  fi

  local lane_branch
  lane_branch="$(lane_branch "$lane")"

  # The debusine lane exercises the standalone debusine-* release path only:
  # debusine-release.yml with release=true runs debusine.yml's Release job,
  # which publishes into the branch prefix's Debusine workspace and pushes
  # the release commit and tag back. The pkg-* release path is covered by
  # the debian and ubuntu lanes.
  #
  # The qli/ seed branch maps to the Production environment (qli-staging mapped
  # to Staging), so this Release job now runs under pkg-example's Production
  # GitHub environment. Auto-approve its pending deployment the same way the
  # debian/ubuntu pkg-release lane does, or it would block on approval and time
  # out. This only approves the GitHub deployment gate; the publish still runs
  # against pkg-example's stage Debusine instance, into stage's qli workspace.
  if [[ "$lane" == "debusine" ]]; then
    if ! apply_release_epoch "$lane_branch"; then
      set_tag_phase "$lane" "$tag" "release" "failure" ""
      mark_overall_failure "Failed applying the release epoch for ${lane} ${tag}"
      return 1
    fi

    if ! dispatch_workflow_and_wait .github/workflows/debusine-release.yml "$lane_branch" --auto-approve-pending-deployments -f release=true; then
      set_tag_phase "$lane" "$tag" "release" "failure" "$LAST_RUN_URL"
      mark_overall_failure "debusine-release.yml failed for ${lane} ${tag}"
      return 1
    fi

    local release_url="$LAST_RUN_URL"
    if ! verify_debusine_release "$LAST_RUN_ID" "$lane_branch"; then
      set_tag_phase "$lane" "$tag" "release" "failure" "$release_url"
      mark_overall_failure "Debusine release for ${lane} ${tag} did not complete"
      return 1
    fi

    if ! clear_release_epoch "$lane_branch"; then
      set_tag_phase "$lane" "$tag" "release" "failure" "$release_url"
      mark_overall_failure "Failed clearing the release epoch for ${lane} ${tag}"
      return 1
    fi

    set_tag_phase "$lane" "$tag" "release" "success" "$release_url"
    return 0
  fi

  if ! dispatch_workflow_and_wait .github/workflows/pkg-release.yml "$PKG_BASE_REF" --auto-approve-pending-deployments -f debian-branch="$lane_branch"; then
    set_tag_phase "$lane" "$tag" "release" "failure" "$LAST_RUN_URL"
    mark_overall_failure "Release failed for ${lane} ${tag}"
    return 1
  fi

  set_tag_phase "$lane" "$tag" "release" "success" "$LAST_RUN_URL"
  return 0
}

# Debusine will not publish a version into a suite that already holds the
# same or a higher one, and every e2e run releases the same upstream versions
# into the same qli-staging suite. Before each Debusine release, give the top
# changelog entry an epoch taken from this run's start time (Unix minutes, so
# it stays within dpkg's 2^31-1 epoch limit): every run then sorts above all
# earlier runs, and v1.0.0 < v1.1.0 still holds within a run because both
# share the epoch.
#
# The archive pool also refuses a file name it already holds, and file names
# drop the epoch. So the same value also goes into the Debian revision, right
# after its leading "0" (1.0.0-0qli+staging1 -> 1.0.0-0e2e<epoch>qli+staging1).
# That keeps every .dsc/.deb name unique per run, leaves the upstream version
# and the orig tarball alone, and keeps the vendor identifier at the end, so
# push-release's next_qcom_version still bumps it normally. The entry stays
# UNRELEASED with its trailing "~", so the release itself goes through the
# unmodified production path.
apply_release_epoch() {
  local branch="$1"
  local epoch repo_dir
  epoch="$(state_get '.meta.release_epoch')"
  repo_dir="$(state_get '.meta.repo_dir')"

  if [[ ! "$epoch" =~ ^[1-9][0-9]*$ ]]; then
    log "Invalid release epoch '${epoch}' in state"
    return 1
  fi

  (
    cd "$repo_dir" || exit 1
    git fetch origin "$branch" >/dev/null 2>&1 || exit 1
    git checkout -B "$branch" "origin/$branch" >/dev/null 2>&1 || exit 1

    local header version new_version
    header="$(head -n 1 debian/changelog)"
    version="$(sed -n '1s/^[^ ]* (\([^)]*\)).*/\1/p' debian/changelog)"
    if [[ -z "$version" || "$header" != *UNRELEASED* ]]; then
      log "Unexpected top changelog entry on ${branch}: ${header}"
      exit 1
    fi
    if [[ "$version" == *:* ]]; then
      log "Top changelog version on ${branch} already has an epoch: ${version}"
      exit 1
    fi
    local upstream revision
    upstream="${version%-*}"
    revision="${version##*-}"
    if [[ "$upstream" == "$version" || "$revision" != 0* ]]; then
      log "Unexpected Debian revision in ${branch} changelog version: ${version}"
      exit 1
    fi
    new_version="${epoch}:${upstream}-0e2e${epoch}${revision#0}"

    sed -i "1s/(${version//./\\.})/(${new_version})/" debian/changelog
    if [[ "$(sed -n '1s/^[^ ]* (\([^)]*\)).*/\1/p' debian/changelog)" != "$new_version" ]]; then
      log "Failed rewriting changelog version to ${new_version}"
      exit 1
    fi

    git add debian/changelog
    git commit -s -m "debian/changelog: add e2e release epoch ${epoch}" >/dev/null || exit 1
    git push origin "HEAD:refs/heads/${branch}" >/dev/null 2>&1 || exit 1
    log "Set ${branch} changelog version to ${new_version}"
    git checkout "$PKG_BASE_REF" >/dev/null 2>&1
  )
}

# Undoes apply_release_epoch on the entry push-release opened after the
# release, so the rest of the lane (the next promote in particular, which
# writes a plain version and refuses to go below the current one) sees the
# same changelog as in production. Only the top entry changes; the released
# entry and its tag keep the epoch.
clear_release_epoch() {
  local branch="$1"
  local epoch repo_dir
  epoch="$(state_get '.meta.release_epoch')"
  repo_dir="$(state_get '.meta.repo_dir')"

  (
    cd "$repo_dir" || exit 1
    git fetch origin "$branch" >/dev/null 2>&1 || exit 1
    git checkout -B "$branch" "origin/$branch" >/dev/null 2>&1 || exit 1

    local header version prefix new_version
    header="$(head -n 1 debian/changelog)"
    version="$(sed -n '1s/^[^ ]* (\([^)]*\)).*/\1/p' debian/changelog)"
    prefix="${epoch}:"
    if [[ "$header" != *UNRELEASED* || "$version" != "${prefix}"*"-0e2e${epoch}"* ]]; then
      log "Unexpected top changelog entry on ${branch} after release: ${header}"
      exit 1
    fi
    new_version="${version#"$prefix"}"
    new_version="${new_version/-0e2e${epoch}/-0}"

    sed -i "1s/(${version//./\\.})/(${new_version})/" debian/changelog
    if [[ "$(sed -n '1s/^[^ ]* (\([^)]*\)).*/\1/p' debian/changelog)" != "$new_version" ]]; then
      log "Failed rewriting changelog version to ${new_version}"
      exit 1
    fi

    git add debian/changelog
    git commit -s -m "debian/changelog: drop e2e release epoch ${epoch}" >/dev/null || exit 1
    git push origin "HEAD:refs/heads/${branch}" >/dev/null 2>&1 || exit 1
    log "Set ${branch} changelog version back to ${new_version}"
    git checkout "$PKG_BASE_REF" >/dev/null 2>&1
  )
}

# Prints the conclusion of the first job in run $1 whose name matches the jq
# test expression $2 (applied to the job name), or an empty string if there
# is none. GitHub can report a run as completed a moment before the
# conclusion of its last job is filled in, so an empty conclusion is
# re-read for up to about 30 seconds before it is returned.
run_job_conclusion() {
  local run_id="$1"
  local name_test="$2"

  local conclusion attempt
  for attempt in $(seq 1 10); do
    conclusion="$(gh_bot run view "$run_id" -R "$PKG_REPO" --json jobs \
      --jq "[.jobs[] | select(.name | ${name_test}) | .conclusion] | first // \"\"" 2>/dev/null || true)"
    if [[ -n "$conclusion" ]]; then
      break
    fi
    sleep 3
  done
  printf '%s\n' "$conclusion"
}

# Checks that a successful debusine-release.yml run really released: its
# Release job ran (rather than being skipped), and lib/push-release left the
# release tag and the follow-up "open" commit on the packaging branch. The
# Debusine publish itself is already checked inside the job, which waits on
# the package-publish workflow and fails if it fails.
verify_debusine_release() {
  local run_id="$1"
  local branch="$2"

  local release_job_conclusion
  release_job_conclusion="$(run_job_conclusion "$run_id" 'endswith("/ Release")')"
  if [[ "$release_job_conclusion" != "success" ]]; then
    log "Release job of run ${run_id} concluded '${release_job_conclusion:-missing}', expected 'success'"
    return 1
  fi

  local repo_dir
  repo_dir="$(state_get '.meta.repo_dir')"
  (
    cd "$repo_dir" || exit 1
    git fetch --force --tags origin "$branch" >/dev/null 2>&1 || exit 1

    local tip_subject workspace release_tag
    tip_subject="$(git log -1 --format=%s FETCH_HEAD)"
    if [[ "$tip_subject" != "d/changelog: open "* ]]; then
      log "Tip of ${branch} is '${tip_subject}', expected the 'd/changelog: open ...' commit from push-release"
      exit 1
    fi

    # The release commit is the tip's parent. prepare-release tags it as
    # <workspace>/debian/<version>, with the branch prefix as workspace, and
    # finalizes its changelog (no longer UNRELEASED, no trailing "~").
    local release_commit release_header
    release_commit="$(git rev-parse FETCH_HEAD^)"
    release_header="$(git show "${release_commit}:debian/changelog" | head -n 1)"
    if [[ "$release_header" == *UNRELEASED* || "$release_header" =~ \(.*~\) ]]; then
      log "Release commit changelog header is not finalized: ${release_header}"
      exit 1
    fi

    workspace="${branch%%/*}"
    release_tag="$(git tag --points-at "$release_commit" --list "${workspace}/debian/*" | head -n 1)"
    if [[ -z "$release_tag" ]]; then
      log "No ${workspace}/debian/* release tag points at release commit ${release_commit}"
      exit 1
    fi
    log "Verified Debusine release ${release_tag} (${release_header}) on ${branch}"
  )
}

# Dispatches debusine-daily.yml (from the default branch, where it lives)
# and requires a successful build job for the lane's packaging branch, so an
# empty branch matrix can't pass.
cmd_daily_check() {
  ensure_state
  local lane="$1"

  if [[ "$(state_get '.meta.skip')" == "true" || "$(lane_is_enabled "$lane")" != "true" ]]; then
    set_lane_phase "$lane" "daily" "skipped" ""
    return 0
  fi

  if [[ "$(get_lane_phase_status "$lane" "reset")" != "success" ]]; then
    set_lane_phase "$lane" "daily" "skipped" ""
    return 0
  fi

  local lane_branch
  lane_branch="$(lane_branch "$lane")"

  if ! dispatch_workflow_and_wait .github/workflows/debusine-daily.yml "$PKG_BASE_REF"; then
    set_lane_phase "$lane" "daily" "failure" "$LAST_RUN_URL"
    mark_overall_failure "debusine-daily.yml failed for ${lane}"
    return 1
  fi

  local build_conclusion
  # Match the Debusine build job itself: since debusine.yml calls nested
  # workflows, "Debusine (<branch>) / Build / ..." also covers the resolve
  # and validate jobs listed before it.
  build_conclusion="$(run_job_conclusion "$LAST_RUN_ID" \
    "startswith(\"Debusine (${lane_branch}) / \") and endswith(\"/ Build in Debusine\")")"
  if [[ "$build_conclusion" != "success" ]]; then
    log "debusine-daily.yml build job for ${lane_branch} concluded '${build_conclusion:-missing}', expected 'success'"
    set_lane_phase "$lane" "daily" "failure" "$LAST_RUN_URL"
    mark_overall_failure "debusine-daily.yml did not build ${lane_branch}"
    return 1
  fi

  set_lane_phase "$lane" "daily" "success" "$LAST_RUN_URL"
  return 0
}

cmd_curate_ubuntu_wip_after_first_release() {
  ensure_state

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    return 0
  fi

  if [[ "$(lane_is_enabled "ubuntu")" != "true" ]]; then
    return 0
  fi

  # Only needed between the first and second Ubuntu release in the loop.
  if [[ "$(get_tag_phase_status "ubuntu" "v1.0.0" "release")" != "success" ]]; then
    return 0
  fi

  if [[ -z "$BOT_TOKEN" ]]; then
    mark_overall_failure "BOT_TOKEN is required for ubuntu changelog curation"
    return 1
  fi

  local repo_dir ubuntu_branch
  repo_dir="$(state_get '.meta.repo_dir')"
  ubuntu_branch="$(lane_branch "ubuntu")"

  if [[ -z "$repo_dir" || ! -d "$repo_dir" ]]; then
    mark_overall_failure "Missing local repo clone during ubuntu changelog curation"
    return 1
  fi

  (
    cd "$repo_dir"

    git remote set-url origin "https://x-access-token:${BOT_TOKEN}@github.com/${PKG_REPO}.git"
    git fetch origin "$ubuntu_branch" >/dev/null 2>&1
    git checkout -B "$ubuntu_branch" "origin/$ubuntu_branch" >/dev/null 2>&1

    # The release flow deliberately seeds a WIP reminder entry for human curation.
    # For this automated e2e loop, replace WIP lines in the top changelog stanza.
    if grep -q 'WIP' debian/changelog; then
      awk '
        BEGIN { in_head = 1 }
        {
          if (in_head && $0 ~ /^ -- /) {
            in_head = 0
          }
          if (in_head && $0 ~ /WIP/) {
            sub(/WIP.*/, "New upstream release")
          }
          print
        }
      ' debian/changelog > debian/changelog.new
      mv debian/changelog.new debian/changelog
    fi

    if grep -q 'WIP' debian/changelog; then
      echo "Unable to clear WIP marker from ubuntu changelog entry" >&2
      git checkout "$PKG_BASE_REF" >/dev/null 2>&1
      exit 1
    fi

    if ! git diff --quiet -- debian/changelog; then
      git add debian/changelog
      git commit -s -m "debian/changelog: curate post-release entry for e2e loop" >/dev/null 2>&1 || true
      git push origin "HEAD:refs/heads/${ubuntu_branch}" >/dev/null 2>&1
    fi

    git checkout "$PKG_BASE_REF" >/dev/null 2>&1
  )
  rc=$?

  if [[ "$rc" -ne 0 ]]; then
    mark_overall_failure "Failed ubuntu changelog curation after v1.0.0 release"
    return 1
  fi

  return 0
}

cmd_write_summary() {
  ensure_state

  local overall_status
  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    overall_status="skipped"
  elif [[ "$(state_get '.meta.overall_failure')" == "true" ]]; then
    overall_status="failure"
  else
    overall_status="success"
  fi

  local qli_ci_ref qli_ci_pr_number note promote_mode
  local enable_debian enable_ubuntu enable_debusine
  qli_ci_ref="$(state_get '.meta.qli_ci_ref')"
  qli_ci_pr_number="$(state_get '.meta.qli_ci_pr_number')"
  promote_mode="$(state_get '.meta.promote_mode')"
  note="$(state_get '.meta.note')"
  enable_debian="$(state_get '.meta.enable_debian')"
  enable_ubuntu="$(state_get '.meta.enable_ubuntu')"
  enable_debusine="$(state_get '.meta.enable_debusine')"

  {
    echo "## pkg-example e2e loop"
    echo
    echo "- qli-ci ref under test: \`$qli_ci_ref\`"
    if [[ -n "$qli_ci_pr_number" ]]; then
      echo "- qli-ci PR: #$qli_ci_pr_number"
    fi
    echo "- pkg-example is rebuilt from scratch on \`$PKG_BASE_REF\` each run"
    echo "- promote mode: \`$promote_mode\`"
    echo "- path toggles: debusine=${enable_debusine}, debian=${enable_debian}, ubuntu=${enable_ubuntu}"
    echo "- result: **$overall_status**"
    if [[ -n "$note" ]]; then
      echo "- note: $note"
    fi
    echo
    echo "| Lane | Tag | Reset | Seed Ubuntu | Promote | PR Build | Merge PR | Release |"
    echo "| --- | --- | --- | --- | --- | --- | --- | --- |"

    for lane in debusine debian ubuntu; do
      local_reset_status="$(state_get ".lanes[\"$lane\"].reset.status")"
      local_reset_url="$(state_get ".lanes[\"$lane\"].reset.url")"
      local_seed_status="$(state_get ".lanes[\"$lane\"].seed.status")"
      local_seed_url="$(state_get ".lanes[\"$lane\"].seed.url")"

      for tag_index in "${!TAGS[@]}"; do
        tag="${TAGS[$tag_index]}"
        promote_status="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].promote.status")"
        promote_url="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].promote.url")"
        prbuild_status="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].prbuild.status")"
        prbuild_url="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].prbuild.url")"
        merge_status="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].merge.status")"
        merge_url="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].merge.url")"
        release_status="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].release.status")"
        release_url="$(state_get ".lanes[\"$lane\"].tags[\"$tag\"].release.url")"

        if [[ "$tag_index" -eq 0 ]]; then
          reset_cell="$(format_cell "$local_reset_status" "$local_reset_url")"
          seed_cell="$(format_cell "$local_seed_status" "$local_seed_url")"
        else
          reset_cell="$(format_cell "n/a" "")"
          seed_cell="$(format_cell "n/a" "")"
        fi

        echo "| $lane | $tag | $reset_cell | $seed_cell | $(format_cell "$promote_status" "$promote_url") | $(format_cell "$prbuild_status" "$prbuild_url") | $(format_cell "$merge_status" "$merge_url") | $(format_cell "$release_status" "$release_url") |"
      done
    done

    echo
    echo "- Debusine Daily: $(format_cell "$(state_get '.lanes["debusine"].daily.status // "skipped"')" "$(state_get '.lanes["debusine"].daily.url // ""')")"
    echo "- fork PR check: $(format_cell "$(state_get '.lanes["fork-pr-check"].fork_pr_check.status')" "$(state_get '.lanes["fork-pr-check"].fork_pr_check.url')")"
    echo
    echo "Generated: $(iso_now)"
  } > "$SUMMARY_FILE"

  write_output "overall_status" "$overall_status"
  write_output "summary_file" "$SUMMARY_FILE"
  return 0
}

cmd_merge_lane_state() {
  ensure_state

  local source_state="${1:-}"
  local lane="${2:-}"
  if [[ -z "$source_state" || ! -f "$source_state" ]]; then
    echo "Source state file does not exist: $source_state" >&2
    return 1
  fi
  if [[ "$lane" != "debusine" && "$lane" != "debian" && "$lane" != "ubuntu" ]]; then
    echo "Unsupported lane for state merge: $lane" >&2
    return 1
  fi

  local target_ref source_ref tmp
  target_ref="$(state_get '.meta.qli_ci_ref')"
  source_ref="$(jq -r '.meta.qli_ci_ref // empty' "$source_state")"
  if [[ -z "$source_ref" || "$source_ref" != "$target_ref" ]]; then
    echo "Ref mismatch while merging $lane state: target=$target_ref source=$source_ref" >&2
    return 1
  fi

  tmp="$(mktemp)"
  jq -s --arg lane "$lane" '
    .[0] as $target
    | .[1] as $source
    | $target
    | .lanes[$lane] = $source.lanes[$lane]
    | .meta.overall_failure = ($target.meta.overall_failure or $source.meta.overall_failure)
    | .meta["enable_" + $lane] = $source.meta["enable_" + $lane]
  ' "$STATE_FILE" "$source_state" > "$tmp"
  mv "$tmp" "$STATE_FILE"
}

cmd_cleanup() {
  ensure_state

  local repo_dir
  repo_dir="$(state_get '.meta.repo_dir')"

  if [[ -n "$repo_dir" && -d "$repo_dir" ]]; then
    rm -rf "$repo_dir"
  fi

  return 0
}

cmd_fail_if_needed() {
  ensure_state

  if [[ "$(state_get '.meta.skip')" == "true" ]]; then
    return 0
  fi

  if [[ "$(state_get '.meta.overall_failure')" == "true" ]]; then
    return 1
  fi

  return 0
}

usage() {
  cat <<USAGE
Usage:
  $0 init
  $0 prepare-repo
  $0 reset-lane <debian|ubuntu|debusine>
  $0 seed-ubuntu
  $0 seed-prebuilt-fixtures [ubuntu]
  $0 promote-tag <debian|ubuntu|debusine> <tag> [source|prebuilt]
  $0 sync-pr-hook <debian|ubuntu> <tag>
  $0 wait-pr-build <debian|ubuntu> <tag>
  $0 wait-debusine-check <debusine> <tag>
  $0 fork-pr-check
  $0 merge-pr <debian|ubuntu|debusine> <tag>
  $0 release-tag <debian|ubuntu|debusine> <tag>
  $0 daily-check <debusine>
  $0 curate-ubuntu-wip-after-first-release
  $0 merge-lane-state <source-state-file> <debian|ubuntu|debusine>
  $0 write-summary
  $0 cleanup
  $0 fail-if-needed
USAGE
}

main() {
  local cmd="${1:-}"
  case "$cmd" in
    init)
      cmd_init
      ;;
    prepare-repo)
      cmd_prepare_repo
      ;;
    reset-lane)
      shift
      cmd_reset_lane "${1:-}"
      ;;
    seed-ubuntu)
      cmd_seed_ubuntu
      ;;
    seed-prebuilt-fixtures)
      shift
      cmd_seed_prebuilt_fixtures "${1:-ubuntu}"
      ;;
    promote-tag)
      shift
      cmd_promote_tag "${1:-}" "${2:-}" "${3:-}"
      ;;
    sync-pr-hook)
      shift
      cmd_sync_pr_hook "${1:-}" "${2:-}"
      ;;
    wait-pr-build)
      shift
      cmd_wait_pr_build "${1:-}" "${2:-}"
      ;;
    wait-debusine-check)
      shift
      cmd_wait_debusine_check "${1:-}" "${2:-}"
      ;;
    fork-pr-check)
      cmd_fork_pr_check
      ;;
    merge-pr)
      shift
      cmd_merge_pr "${1:-}" "${2:-}"
      ;;
    release-tag)
      shift
      cmd_release_tag "${1:-}" "${2:-}"
      ;;
    daily-check)
      shift
      cmd_daily_check "${1:-}"
      ;;
    curate-ubuntu-wip-after-first-release)
      cmd_curate_ubuntu_wip_after_first_release
      ;;
    merge-lane-state)
      shift
      cmd_merge_lane_state "${1:-}" "${2:-}"
      ;;
    write-summary)
      cmd_write_summary
      ;;
    cleanup)
      cmd_cleanup
      ;;
    fail-if-needed)
      cmd_fail_if_needed
      ;;
    *)
      usage
      return 1
      ;;
  esac
}

main "$@"
