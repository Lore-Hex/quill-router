#!/usr/bin/env bash
# Offline gh double. Fail closed on commands outside the publication step.
set -euo pipefail

scenario="${TMPDIR}/scenario.json"
statuses="${TMPDIR}/statuses.json"
source "${TMPDIR}/record-event.sh"
source "${TMPDIR}/clock.sh"
record_event gh "$@"

command=$1
subcommand=${2:-}
third=${3:-}
filter='.'
method=GET
endpoint=''
fields=()
workflow_arg=''
branch_arg=''
ref_arg=''
event_arg=''
failed_arg=''
commit_arg=''
attempt_arg=''
while [ "$#" -gt 0 ]; do
  case "$1" in
    --jq) filter=$2; shift ;;
    --method) method=$2; shift ;;
    -f) fields+=("$2"); shift ;;
    --workflow) workflow_arg=$2; shift ;;
    --branch) branch_arg=$2; shift ;;
    --ref) ref_arg=$2; shift ;;
    --event) event_arg=$2; shift ;;
    --failed) failed_arg=1 ;;
    --commit) commit_arg=$2; shift ;;
    --attempt) attempt_arg=$2; shift ;;
    repos/*/statuses/*) endpoint=$1 ;;
  esac
  shift
done

# A later merge lands at a given poll of the first CI run (`poll_move`).
# The answer to poll $1 of the current dispatch for the jq FILTER $2 over the
# scenario's `polls`, as `jq -c --argjson index ... "$3"` computes it. Polls
# whose entries are identical (from the sequence's last entry on, every poll
# reads the last) answer the same: each distinct entry's answer is computed
# once per dispatch and kind of call (list or view), then read back. A long
# wait (480 polls) spends its time in the step, not in this double's jq.
poll_answer() {
  local poll=$1 key=$2 program=$3 dispatch=0 entry cache='' cached_key='' cached=''
  local -a canon=()
  if [ ! -f "${TMPDIR}/poll-canon" ]; then poll_canon; fi
  mapfile -t canon < "${TMPDIR}/poll-canon"
  if [ -f "${TMPDIR}/dispatch-count" ]; then IFS= read -r dispatch < "${TMPDIR}/dispatch-count" || true; fi
  if [ "${#canon[@]}" -gt 0 ]; then
    entry=$(( poll < ${#canon[@]} ? poll : ${#canon[@]} ))
    cache="${TMPDIR}/poll-answer-${dispatch}-${key%% *}-${canon[entry - 1]}"
  fi
  if [ -n "${cache}" ] && [ -f "${cache}" ]; then
    { IFS= read -r cached_key || true; IFS= read -r cached || true; } < "${cache}"
    if [ "${cached_key}" = "${key}" ]; then
      answer=${cached}
      return 0
    fi
  fi
  answer=$(jq -c --argjson index "$((poll - 1))" "${program}" "${scenario}")
  if [ -n "${cache}" ]; then printf '%s\n%s\n' "${key}" "${answer}" > "${cache}"; fi
}

# For each entry of the scenario's `polls`, the index of the first entry
# identical to it.
poll_canon() {
  jq -r '.polls | map(tojson) as $entries | range(0; length) | . as $i | ($entries | index($entries[$i]))' \
    "${scenario}" > "${TMPDIR}/poll-canon"
}

# Whether poll $1 of the current dispatch fails, as timeout(1) reports a call
# it stopped (scenario `poll_faults`: poll numbers, or "N+" for poll N and
# every later one). Read with builtins only: the step polls up to 480 times.
poll_fault() {
  local fault
  if [ ! -f "${TMPDIR}/poll-faults" ]; then return 1; fi
  while IFS= read -r fault; do
    case "${fault}" in
      *+) if [ "$1" -ge "${fault%+}" ]; then return 0; fi ;;
      *) if [ "$1" = "${fault}" ]; then return 0; fi ;;
    esac
  done < "${TMPDIR}/poll-faults"
  return 1
}

# Main's head on the fixture's origin: its loose ref, as the step's pushes
# leave it, read without a git process; git only for a packed one.
origin_main() {
  local ref="${TMPDIR}/origin.git/refs/heads/main"
  if [ -f "${ref}" ]; then
    IFS= read -r main_sha < "${ref}"
  else
    main_sha=$("${REAL_GIT}" --git-dir="${TMPDIR}/origin.git" rev-parse refs/heads/main)
  fi
}

poll_move() {
  local at='' path peer dispatch=0
  # Read once per dispatch (below): a poll runs no jq it does not need.
  if [ -f "${TMPDIR}/poll-move-at" ]; then
    IFS= read -r at < "${TMPDIR}/poll-move-at" || true
  else
    at=$(jq -r '.poll_move.poll // empty' "${scenario}")
  fi
  if [ -z "${at}" ] || [ "$1" != "${at}" ]; then return 0; fi
  if [ -f "${TMPDIR}/dispatch-count" ]; then read -r dispatch < "${TMPDIR}/dispatch-count"; fi
  if [ "${dispatch}" != 1 ]; then return 0; fi
  peer=$(jq -r .advance_main.clone "${scenario}")
  path=$(jq -r .poll_move.path "${scenario}")
  "${REAL_GIT}" -C "${peer}" pull -q --ff-only origin main
  printf 'later change\n' >> "${peer}/${path}"
  "${REAL_GIT}" -C "${peer}" add -- "${path}"
  "${REAL_GIT}" -C "${peer}" commit -qm "Later main update"
  "${REAL_GIT}" -C "${peer}" push -q origin HEAD:main
  "${REAL_GIT}" -C "${peer}" rev-parse HEAD > "${TMPDIR}/main-moved"
}

# Whether run $1 is one the scenario's polls name: only a run the step can
# have found may be rerun or cancelled, never a guess.
known_run() {
  jq -e --arg id "$1" 'any(.polls[][]; (.databaseId | tostring) == $id)' "${scenario}" >/dev/null
}

if [ "${command}" = workflow ] && [ "${subcommand}" = run ]; then
  case "${third}" in
    ci.yml)
      # The scenario's fault, if any, for this dispatch call (1-based, in
      # call order): "before" fails with no run started; "after" starts the
      # run, then fails as timeout(1) reports a call it stopped.
      calls=0
      if [ -f "${TMPDIR}/dispatch-calls" ]; then read -r calls < "${TMPDIR}/dispatch-calls"; fi
      calls=$((calls + 1))
      printf '%s\n' "${calls}" > "${TMPDIR}/dispatch-calls"
      fault=$(jq -r --argjson call "${calls}" '.dispatch_faults[$call - 1] // empty' "${scenario}")
      if [ "${fault}" = before ]; then
        echo "simulated dispatch failure" >&2
        exit 1
      fi
      # Dispatch runs the pushed remote ref, never the checkout's mutable HEAD.
      if ! dispatched_sha=$(git --git-dir="${TMPDIR}/origin.git" rev-parse --verify "refs/heads/${ref_arg}^{commit}"); then
        echo "Could not resolve dispatched ref: ${ref_arg}" >&2
        exit 1
      fi
      record_event ci-dispatch "${ref_arg}" "${dispatched_sha}"
      # Every dispatch is a new run of the scenario's poll sequence for the
      # SHA it resolved: keep the original answers as the template.
      if [ ! -f "${scenario}.template" ]; then cat "${scenario}" > "${scenario}.template"; fi
      dispatch=0
      if [ -f "${TMPDIR}/dispatch-count" ]; then read -r dispatch < "${TMPDIR}/dispatch-count"; fi
      dispatch=$((dispatch + 1))
      printf '%s\n' "${dispatch}" > "${TMPDIR}/dispatch-count"
      printf '0\n' > "${TMPDIR}/poll-count"
      jq --arg sha "${dispatched_sha}" \
        '(.polls[][] | select(.headSha == "$DISPATCHED_SHA") | .headSha) = $sha' \
        "${scenario}.template" > "${scenario}.new"
      # Use cat rather than mv so the harness only needs the workflow's tools.
      cat "${scenario}.new" > "${scenario}"
      # What every poll of this dispatch reads, read once.
      jq -r '.poll_move.poll // empty' "${scenario}" > "${TMPDIR}/poll-move-at"
      poll_canon
      jq -r '(.poll_faults // [])[] | tostring' "${scenario}" > "${TMPDIR}/poll-faults"
      # A dispatch that takes time (`dispatch_seconds`) moves the fake uptime
      # clock (refresh_publish_clock.sh) on: the step's next poll comes that
      # much later. The wall clock may step meanwhile (`wall_step` dispatch).
      seconds=$(jq -r '.dispatch_seconds // 0' "${scenario}")
      if [ "${seconds}" != 0 ]; then
        clock_add "${seconds}"
      fi
      wall_step_at dispatch
      move_sha=$(jq -r '.move_main.sha // empty' "${scenario}")
      if [ -n "${move_sha}" ]; then
        peer=$(jq -r .move_main.clone "${scenario}")
        git -C "${peer}" push --force origin "${move_sha}:refs/heads/main"
        printf '%s' "${move_sha}" > "${TMPDIR}/main-moved"
      fi
      # A concurrent merge lands on main while this CI run is in progress,
      # for the first `dispatches` dispatches. Peer git runs unrecorded: it is
      # not the step's own push.
      advance=$(jq -c '.advance_main // empty' "${scenario}")
      if [ -n "${advance}" ] && [ "${dispatch}" -le "$(jq -r .dispatches <<<"${advance}")" ]; then
        peer=$(jq -r .clone <<<"${advance}")
        touch_path=$(jq -r '.path // empty' <<<"${advance}")
        "${REAL_GIT}" -C "${peer}" pull -q --ff-only origin main
        if [ -n "${touch_path}" ]; then
          printf '%s %s\n' "$(jq -r '.text // "concurrent"' <<<"${advance}")" "${dispatch}" >> "${peer}/${touch_path}"
          "${REAL_GIT}" -C "${peer}" add -- "${touch_path}"
          "${REAL_GIT}" -C "${peer}" commit -qm "Concurrent main update ${dispatch}"
        else
          "${REAL_GIT}" -C "${peer}" commit -qm "Concurrent main update ${dispatch}" --allow-empty
        fi
        "${REAL_GIT}" -C "${peer}" push -q origin HEAD:main
        "${REAL_GIT}" -C "${peer}" rev-parse HEAD > "${TMPDIR}/main-moved"
      fi
      if [ "${fault}" = after ]; then
        echo "simulated dispatch timeout after the run started" >&2
        exit 124
      fi
      ;;
    refresh-prices.yml|deploy.yml) ;;
    *) echo "Unexpected workflow: ${third}" >&2; exit 1 ;;
  esac
elif [ "${command}" = run ] && [ "${subcommand}" = list ] && [ -n "${commit_arg}" ]; then
  # The ci.yml runs of a main commit (the publication's red-main check):
  # the scenario's `main_ci` list, green push CI by default.
  if [ "${workflow_arg}" != ci.yml ] || [ "${branch_arg}" != main ]; then
    echo "Unexpected commit run selection: workflow=${workflow_arg}" >&2
    exit 1
  fi
  if [ "$(jq -r '.main_ci_fault // empty' "${scenario}")" = error ]; then
    echo 'simulated run listing failure' >&2
    exit 1
  fi
  answer=$(jq -r "(.main_ci // [{\"status\": \"completed\", \"conclusion\": \"success\", \"event\": \"push\"}]) | ${filter}" "${scenario}")
  # A merge lands while GitHub answers this listing (`listing_moves_main`), once.
  if [ "$(jq -r '.listing_moves_main // empty' "${scenario}")" = true ] && [ ! -f "${TMPDIR}/listing-moved" ]; then
    : > "${TMPDIR}/listing-moved"
    peer=$(jq -r .advance_main.clone "${scenario}")
    touch_path=$(jq -r .advance_main.path "${scenario}")
    "${REAL_GIT}" -C "${peer}" pull -q --ff-only origin main
    printf 'during the listing\n' >> "${peer}/${touch_path}"
    "${REAL_GIT}" -C "${peer}" add -- "${touch_path}"
    "${REAL_GIT}" -C "${peer}" commit -qm "Main update during the listing"
    "${REAL_GIT}" -C "${peer}" push -q origin HEAD:main
    "${REAL_GIT}" -C "${peer}" rev-parse HEAD > "${TMPDIR}/main-moved"
  fi
  record_event main-ci "${commit_arg}" "${answer}"
  printf '%s\n' "${answer}"
elif [ "${command}" = run ] && [ "${subcommand}" = list ]; then
  if [ "${workflow_arg}" != ci.yml ] || [ "${event_arg}" != workflow_dispatch ] || \
     [ "${branch_arg}" != "automation/price-refresh-${GITHUB_RUN_ID}" ]; then
    echo "Unexpected run selection: workflow=${workflow_arg} branch=${branch_arg} event=${event_arg}" >&2
    exit 1
  fi
  poll=0
  if [ -f "${TMPDIR}/poll-count" ]; then read -r poll < "${TMPDIR}/poll-count"; fi
  poll=$((poll + 1))
  printf '%s\n' "${poll}" > "${TMPDIR}/poll-count"
  poll_move "${poll}"
  wall_step_at "${poll}"
  uptime_fault_at "${poll}"
  if poll_fault "${poll}"; then
    record_event poll-fault "${poll}"
    echo "simulated run listing timeout" >&2
    exit 124
  fi
  # Apply the caller's actual jq expression, including its headSha selection.
  # Once the sequence ends, repeat its last answer (also covers all 180 polls).
  poll_answer "${poll}" "list ${filter}" \
    ".polls[([\$index, (.polls | length) - 1] | min)] | ${filter}"
  main_sha=''
  if [ -n "${answer}" ]; then
    origin_main
  fi
  record_event poll "${poll}" "${answer}" "${main_sha}"
  printf '%s\n' "${answer}"
elif [ "${command}" = run ] && [ "${subcommand}" = view ] && [ -n "${attempt_arg}" ]; then
  # Diagnostics are a read of the failed attempt, not another poll.
  known_run "${third}" || exit 1
  jq -c --arg id "${third}" --argjson attempt "${attempt_arg}" '
    {headSha: first(.polls[][] | select((.databaseId | tostring) == $id and
             (.attempt // 1) == $attempt) | .headSha),
     jobs: [(.failed_jobs // ["test (1)", "CI"])[] | {name: ., conclusion: "failure"}]}
  ' "${scenario}"
elif [ "${command}" = run ] && [ "${subcommand}" = view ] && [ "${third}" = 9876 ]; then
  [ -f "${TMPDIR}/base-retry" ] || exit 1
  jq -c '.main_ci[0] + (.base_retry // {attempt: 2, status: "queued", conclusion: null})' "${scenario}"
elif [ "${command}" = run ] && [ "${subcommand}" = view ]; then
  # The run selected by id: the scenario's answer for this poll whose
  # databaseId is the requested one, whatever else the listing holds.
  poll=0
  if [ -f "${TMPDIR}/poll-count" ]; then read -r poll < "${TMPDIR}/poll-count"; fi
  poll=$((poll + 1))
  printf '%s\n' "${poll}" > "${TMPDIR}/poll-count"
  poll_move "${poll}"
  wall_step_at "${poll}"
  uptime_fault_at "${poll}"
  if poll_fault "${poll}"; then
    record_event poll-fault "${poll}"
    echo "simulated run view timeout" >&2
    exit 124
  fi
  case "${third}" in
    ''|*[!0-9]*) echo "Unexpected run id: ${third}" >&2; exit 1 ;;
  esac
  poll_answer "${poll}" "view ${third}" \
    ".polls[([\$index, (.polls | length) - 1] | min)] | map(select((.databaseId | tostring) == \"${third}\"))[0] // empty"
  main_sha=''
  if [ -n "${answer}" ]; then
    origin_main
  fi
  record_event poll "${poll}" "${answer}" "${main_sha}"
  printf '%s\n' "${answer}"
elif [ "${command}" = run ] && [ "${subcommand}" = cancel ]; then
  # Only a run the poll can have found may be cancelled: a run id from the
  # scenario's polls, never a guess.
  if ! known_run "${third}"; then
    echo "Unexpected run cancel: ${third}" >&2
    exit 1
  fi
  # GitHub refuses to cancel a run whose latest attempt has completed, as
  # one still reports the failed attempt until its rerun starts. The run's
  # state is the scenario's answer to the last poll.
  poll=0
  if [ -f "${TMPDIR}/poll-count" ]; then read -r poll < "${TMPDIR}/poll-count"; fi
  if [ "${poll}" -gt 0 ] && [ "$(jq -r --argjson index "$((poll - 1))" --arg id "${third}" \
       '.polls[([$index, (.polls | length) - 1] | min)] | map(select((.databaseId | tostring) == $id))[0].status // empty' \
       "${scenario}")" = completed ]; then
    record_event cancel-rejected "${third}"
    echo "Cannot cancel a workflow run that is completed" >&2
    exit 1
  fi
elif [ "${command}" = run ] && [ "${subcommand}" = rerun ]; then
  if [ "${third}" = 9876 ] && [ -n "${failed_arg}" ]; then
    origin_main
    jq -e --arg sha "${main_sha}" '.main_ci[0] | .databaseId == 9876 and .headSha == $sha
      and .event == "push" and .attempt == 1 and (.conclusion | IN("failure", "cancelled", "timed_out"))' "${scenario}" >/dev/null
    [ ! -f "${TMPDIR}/base-retry" ] || exit 1
    : > "${TMPDIR}/base-retry"
    exit 0
  fi
  # Only the failed jobs of a run the poll found, by its id: never a whole
  # rerun, another run or a fresh dispatch. The scenario's later polls answer
  # for the rerun's attempt.
  if ! known_run "${third}" || [ -z "${failed_arg}" ]; then
    echo "Unexpected run rerun: ${third} failed=${failed_arg}" >&2
    exit 1
  fi
  # A request that takes time (`rerun_seconds`) moves the fake uptime clock
  # on; the wall clock may step meanwhile (`wall_step` rerun).
  seconds=$(jq -r '.rerun_seconds // 0' "${scenario}")
  if [ "${seconds}" != 0 ]; then
    clock_add "${seconds}"
  fi
  wall_step_at rerun
  if [ "$(jq -r '.rerun_fault // empty' "${scenario}")" = error ]; then
    echo 'simulated rerun API failure' >&2
    exit 1
  fi
elif [ "${command}" = api ] && [ -n "${endpoint}" ]; then
  fault=$(jq -r '.status_fault // empty' "${scenario}")
  if [ ! -f "${statuses}" ]; then printf '[]' > "${statuses}"; fi
  url="${GITHUB_API_URL}/${endpoint}"
  if [ "${method}" = POST ]; then
    jq --arg url "${url}" --arg sha "${endpoint##*/}" --args '
      (($ARGS.positional | map(capture("^(?<key>[^=]+)=(?<value>.*)$")) | from_entries)
       + {id: (length + 1), url: $url, sha: $sha, creator: {login: "github-actions[bot]"}})
      as $status | . + [$status]
    ' -- "${fields[@]}" < "${statuses}" > "${statuses}.new"
    cat "${statuses}.new" > "${statuses}"
    # GitHub POST omits these fields; the SHA-scoped GET includes them.
    if [ "${fault}" = post_url ]; then
      jq -c '.[-1] | del(.sha, .creator) | .url = "https://api.github.invalid/elsewhere"' "${statuses}"
    else
      jq -c '.[-1] | del(.sha, .creator)' "${statuses}"
    fi
  elif [ "${method}" = GET ]; then
    # Simulate only the final newly-created status missing from the readback.
    # Never create another status or dispatch another CI run to make it visible.
    missing_reads=$(jq -r '.status_missing_reads // 0' "${scenario}")
    if [ "$(jq length "${statuses}")" -eq 5 ]; then
      reads=0
      if [ -f "${TMPDIR}/status-read-count" ]; then read -r reads < "${TMPDIR}/status-read-count"; fi
      reads=$((reads + 1))
      printf '%s\n' "${reads}" > "${TMPDIR}/status-read-count"
      if [ "${reads}" -le "${missing_reads}" ]; then
        printf '\n'
        exit 0
      fi
    fi
    case "${fault}" in
      get_empty) printf '\n' ;;
      get_error) echo 'simulated API read failure' >&2; exit 1 ;;
      get_url|get_context|get_state|get_target)
        case "${fault}" in
          get_url) replacement='.url = "https://api.github.invalid/another-sha"' ;;
          get_context) replacement='.context = "another-test"' ;;
          get_state) replacement='.state = "failure"' ;;
          get_target) replacement='.target_url = "https://github.invalid/another-run"' ;;
        esac
        jq -c --arg url "${url}" \
          "map(select(.url == \$url)) | (${filter}) | ${replacement}" "${statuses}" ;;
      creator)
        jq -c --arg url "${url}" \
          "map(select(.url == \$url) | .creator.login = \"someone-else\") | ${filter}" "${statuses}" ;;
      *) jq -c --arg url "${url}" "map(select(.url == \$url)) | ${filter}" "${statuses}" ;;
    esac
  else
    echo "Unexpected status method: ${method}" >&2; exit 1
  fi
else
  echo "Unexpected gh command: ${command} ${subcommand} ${third}" >&2
  exit 1
fi
