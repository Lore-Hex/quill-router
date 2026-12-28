#!/usr/bin/env bash
set -euo pipefail
source "${TMPDIR}/record-event.sh"
for arg in "$@"; do
  if [ "${arg}" = push ]; then
    record_event git "$@"
    break
  fi
done
scenario="${TMPDIR}/scenario.json"
if [ "$*" = "fetch -q origin main" ] && [ -n "${FAIL_FETCHES:-}" ]; then
  count_file="${TMPDIR}/main-fetch-count"
  count=$(cat "$count_file" 2>/dev/null || echo 0)
  count=$((count + 1))
  echo "$count" > "$count_file"
  case " $FAIL_FETCHES " in
    *" $count "*)
      echo "fatal: ${FETCH_ERROR:-Failed to connect to github.com port 443 after 35 ms: Could not connect to server}" >&2
      exit 128 ;;
  esac
fi
# A reset to an exact SHA (the step putting the snapshot back after its
# reproduction) that fails, or that exits 0 having changed nothing
# (scenario `reset_fault`: "fails" or "noop").
if [ "$#" -eq 4 ] && [ "$1 $2 $3" = "reset -q --hard" ] && [ "$4" != HEAD ] && [ -f "${scenario}" ]; then
  case "$(jq -r '.reset_fault // empty' "${scenario}")" in
    fails) echo "simulated reset failure" >&2; exit 1 ;;
    noop) exit 0 ;;
  esac
fi
# A status that fails, printing nothing (scenario `git_status_fails`):
# "tracked", the status of the tracked files; "published", the status of the
# files only the published tree has.
if [ "$#" -ge 3 ] && [ "$1 $2" = "status --porcelain" ] && [ -f "${scenario}" ]; then
  status_fails=$(jq -r '.git_status_fails // empty' "${scenario}")
  if { [ "${status_fails}" = tracked ] && [ "$#" -eq 3 ] && [ "$3" = --untracked-files=no ]; } || \
     { [ "${status_fails}" = published ] && [ "$3" = --untracked-files=all ]; }; then
    echo "simulated status failure" >&2
    exit 128
  fi
fi
# A clean that exits 0 having removed nothing (scenario `clean_noop`).
if [ "$1" = clean ] && [ -f "${scenario}" ] && [ "$(jq -r '.clean_noop // false' "${scenario}")" = true ]; then
  exit 0
fi
# A merge lands on main's head on the fixture's origin, as another pull
# request's would, recorded in main-moved.
merge_onto_main() {
  local origin tree moved
  origin=$("${REAL_GIT}" remote get-url origin)
  tree=$("${REAL_GIT}" -C "${origin}" rev-parse 'main^{tree}')
  moved=$(echo "Concurrent main update" | "${REAL_GIT}" -C "${origin}" commit-tree "${tree}" -p main)
  "${REAL_GIT}" -C "${origin}" update-ref refs/heads/main "${moved}"
  printf '%s' "${moved}" > "${TMPDIR}/main-moved"
}
# A main push that takes time (scenario `main_push_seconds`) moves the fake
# uptime clock (refresh_publish_clock.sh) on, as a slow push would.
for arg in "$@"; do
  if [ "${arg}" = "HEAD:refs/heads/main" ] && [ -f "${scenario}" ]; then
    seconds=$(jq -r '.main_push_seconds // 0' "${scenario}")
    if [ "${seconds}" != 0 ]; then
      source "${TMPDIR}/clock.sh"
      clock_add "${seconds}"
    fi
  fi
done
# The first main push cut off by its timeout (scenario `main_push_cut_off`):
# "landed" after it reached the remote, "landed_then_merged" after it reached
# the remote and another merge landed on top before the step's fetch, "lost"
# before. Either way it exits 124, as timeout(1) reports a command it stopped.
for arg in "$@"; do
  if [ "${arg}" = "HEAD:refs/heads/main" ] && [ -f "${scenario}" ] && [ ! -f "${TMPDIR}/main-push-cut-off" ]; then
    cut_off=$(jq -r '.main_push_cut_off // empty' "${scenario}")
    if [ -n "${cut_off}" ]; then
      : > "${TMPDIR}/main-push-cut-off"
      case "${cut_off}" in
        landed) "${REAL_GIT}" "$@" ;;
        landed_then_merged) "${REAL_GIT}" "$@"; merge_onto_main ;;
      esac
      echo "simulated push timeout" >&2
      exit 124
    fi
  fi
done
# A push of the round's CI branch that takes time (scenario
# `branch_push_seconds`) moves the fake uptime clock (refresh_publish_clock.sh)
# on, as a slow push would, and the wall clock may step meanwhile
# (`wall_step` branch_push).
for arg in "$@"; do
  case "${arg}" in
    HEAD:refs/heads/automation/*)
      if [ -f "${scenario}" ]; then
        source "${TMPDIR}/clock.sh"
        seconds=$(jq -r '.branch_push_seconds // 0' "${scenario}")
        if [ "${seconds}" != 0 ]; then
          clock_add "${seconds}"
        fi
        wall_step_at branch_push
      fi
      ;;
  esac
done
# GitHub's protected-branch hook, as seen by the step's main push: reject the
# first `protection_rejects` main pushes with `protection_message`.
for arg in "$@"; do
  if [ "${arg}" = "HEAD:refs/heads/main" ] && [ -f "${scenario}" ]; then
    rejects=$(jq -r '.protection_rejects // 0' "${scenario}")
    seen_file="${TMPDIR}/protection-rejected"
    seen=$(cat "${seen_file}" 2>/dev/null || echo 0)
    if [ "${seen}" -lt "${rejects}" ]; then
      echo $((seen + 1)) > "${seen_file}"
      if [ "$(jq -r '.protection_moves_main // false' "${scenario}")" = true ]; then
        # A merge lands on main just before the hook answers.
        merge_onto_main
      fi
      message=$(jq -r '.protection_message // "Required status check \"CI\" is expected."' "${scenario}")
      {
        echo "remote: error: GH006: Protected branch update failed for refs/heads/main."
        echo "remote: "
        echo "remote: - ${message}"
        echo " ! [remote rejected]     HEAD -> main (protected branch hook declined)"
        echo "error: failed to push some refs"
      } >&2
      exit 1
    fi
  fi
done
exec "${REAL_GIT}" "$@"
