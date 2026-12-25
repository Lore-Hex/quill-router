#!/usr/bin/env bash
# Flip account creation on every control-plane region and move traffic to the
# resulting revision. Existing users continue to authenticate in either mode.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_lib.sh
source "${SCRIPT_DIR}/_lib.sh"
# shellcheck source=deploy_mutex.sh
source "${SCRIPT_DIR}/deploy_mutex.sh"

case "${1:-}" in
  enable)
    desired=true
    state=on
    ;;
  disable)
    desired=false
    state=off
    ;;
  *)
    echo "usage: $0 enable|disable" >&2
    exit 2
    ;;
esac

command -v jq >/dev/null 2>&1 || { echo "jq is required" >&2; exit 1; }

control_service="${TR_CONTROL_SERVICE:-$SERVICE}"
IFS=',' read -r -a targets <<<"$TR_CONTROL_PLANE_REGIONS"
timestamp="$(date -u +%Y%m%d%H%M%S)"
revision_suffix="signup-${state}-${timestamp}-$$"

serving_revision() {
  local target="$1" doc status=0
  doc="$(gc run services describe "$control_service" --region="$target" --format=json 2>/dev/null)" || status=$?
  if [ "$status" -ne 0 ]; then
    echo "ERROR: cannot read service ${control_service} in ${target} (exit ${status})" >&2
    return 1
  fi
  printf '%s' "$doc" \
    | jq -er '[.status.traffic[]? | select((.percent // 0) == 100) | .revisionName] |
      unique | if length == 1 then .[0] else error("expected exactly one 100% revision") end'
}

revision_env() {
  local target="$1"
  local revision="$2"
  local name="$3"
  local doc status=0
  doc="$(gc run revisions describe "$revision" --region="$target" --format=json 2>/dev/null)" || status=$?
  if [ "$status" -ne 0 ]; then
    echo "ERROR: cannot read revision ${revision} in ${target} (exit ${status})" >&2
    return 1
  fi
  printf '%s' "$doc" \
    | jq -r --arg name "$name" \
      '[.spec.containers[0].env[]? | select(.name == $name) | .value] | first // ""'
}

# The signup authority is the split control surface, or the legacy combined
# service while its deployed-combined bridge is on (the GCP fleet until the
# six-service split replaces it). Any other surface is refused.
authority_surface() {
  local target="$1"
  local revision="$2"
  local surface
  surface="$(revision_env "$target" "$revision" TR_SERVICE_SURFACE)"
  if [ "$surface" = combined ] &&
     [ "$(revision_env "$target" "$revision" TR_ALLOW_DEPLOYED_COMBINED_SURFACE)" != true ]; then
    surface="combined-without-bridge"
  fi
  printf '%s\n' "${surface:-unset}"
}

is_signup_authority() {
  case "$1" in
    control|combined) return 0 ;;
    *) return 1 ;;
  esac
}

# `services update` builds the candidate from the service TEMPLATE, not from
# the serving revision. After a staged or rejected deploy the template still
# holds that deploy's image and config (rollout.sh notes the same), and this
# switch promotes straight to 100% with no canary. So the template, and then
# every candidate, must serve exactly what is serving now apart from the two
# fields this switch sets: the signup gate and the liveness probe. That covers
# the network and its tags: a revision without the router's tag reaches no fast
# path node (docs/runbooks/fastpath-deploy.md, "The nodes' internal port").
config_fingerprint() {
  python3 -c '
import json, sys
doc = json.load(sys.stdin)
part = doc if sys.argv[1] == "revision" else doc["spec"]["template"]
spec = part["spec"]
notes = part.get("metadata", {}).get("annotations") or {}
# The service and its revisions space this JSON differently.
network = json.loads(notes.get("run.googleapis.com/network-interfaces") or "[]")
egress = notes.get("run.googleapis.com/vpc-access-egress")
container = dict(spec["containers"][0])
container.pop("livenessProbe", None)
container.pop("name", None)
container["env"] = [e for e in container.get("env", []) if e.get("name") != "TR_NEW_SIGNUPS_ENABLED"]
print(json.dumps({"container": container, "volumes": spec.get("volumes", []),
                  "network": network, "egress": egress}, sort_keys=True))
' "$1"
}

revision_fingerprint() {
  local doc status=0
  doc="$(gc run revisions describe "$2" --region="$1" --format=json 2>/dev/null)" || status=$?
  if [ "$status" -ne 0 ]; then
    echo "ERROR: cannot read revision $2 in $1 (exit ${status})" >&2
    return 1
  fi
  printf '%s' "$doc" | config_fingerprint revision
}

template_fingerprint() {
  local doc status=0
  doc="$(gc run services describe "$control_service" --region="$1" --format=json 2>/dev/null)" || status=$?
  if [ "$status" -ne 0 ]; then
    echo "ERROR: cannot read service ${control_service} in $1 (exit ${status})" >&2
    return 1
  fi
  printf '%s' "$doc" | config_fingerprint template
}

# Validate the complete fleet before changing any region. This prevents a
# misnamed service from turning a public or billing process into the signup
# authority halfway through an emergency switch.
clean_targets=()
original_revisions=()
original_fingerprints=()
for target in "${targets[@]}"; do
  target="${target//[[:space:]]/}"
  [ -n "$target" ] || continue
  current_revision="$(serving_revision "$target")"
  current_surface="$(authority_surface "$target" "$current_revision")"
  if ! is_signup_authority "$current_surface"; then
    echo "ERROR: ${control_service}/${target} serves ${current_revision} with surface=${current_surface}, expected control (or combined with its bridge)" >&2
    exit 1
  fi
  current_fingerprint="$(revision_fingerprint "$target" "$current_revision")"
  if [ "$(template_fingerprint "$target")" != "$current_fingerprint" ]; then
    echo "ERROR: ${control_service}/${target} template differs from serving ${current_revision}: a deploy is staged, running, or was rejected, and this switch would promote its image with no canary. Let the deploy finish (or roll forward), then rerun." >&2
    exit 1
  fi
  clean_targets+=("$target")
  original_revisions+=("$current_revision")
  original_fingerprints+=("$current_fingerprint")
done

# Every revision and traffic change below happens under the production deploy
# lease, like rollout.sh and staged_traffic.sh, so a deploy cannot ramp over
# the switch and the switch cannot move traffic under a deploy (a rollout
# copies TR_NEW_SIGNUPS_ENABLED from the serving revision when it starts). The
# read-only preflight above runs first. A failure before the first revision
# change releases the lease normally; after it, the lease is recorded blocked
# for an operator to recover, as for any deploy.
signup_mutated=0
release_signup_deploy_mutex() {
  local status=$?
  trap '' INT TERM
  trap - EXIT
  if [ "${DEPLOY_MUTEX_SCOPE_OWNS_LOCK:-0}" -eq 1 ]; then
    if [ "$signup_mutated" -eq 1 ]; then
      deploy_mutex_finish "$status" || status=1
    else
      deploy_mutex_finish 0 || status=1
    fi
  fi
  exit "$status"
}
trap release_signup_deploy_mutex EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
export TR_DEPLOY_MUTEX_CLOUD=gcp
export TR_DEPLOY_COMPONENT=control-plane
if [ -z "${TR_DEPLOY_MUTEX_OPERATION:-}" ]; then
  if ! deploy_mutex_acquire >/dev/null; then
    cat >&2 <<'MSG'
ERROR: the production deploy lease is not available, so nothing was changed.
The coordinator's reason is printed above. Usually a control-plane deploy
holds or is queued for the lease (deploys copy the live signup switch, so the
switch must not race one). Options: wait for the deploy and rerun; rerun with
TR_DEPLOY_WAIT_SECONDS=<seconds> to queue behind every queued deploy; or, in
an emergency, cancel the running deploy and any queued deploy runs, recover
the lease (infra-apply.yml operation=recover), and rerun.
MSG
    exit 1
  fi
fi
deploy_mutex_assert
# A rollout may have finished between the preflight and the lease.
for index in "${!clean_targets[@]}"; do
  if [ "$(serving_revision "${clean_targets[$index]}")" != "${original_revisions[$index]}" ]; then
    echo "ERROR: ${control_service}/${clean_targets[$index]} changed before the lease was held; rerun" >&2
    exit 1
  fi
done

# Stage every candidate at zero traffic, capture the revision returned by the
# update command itself, and validate all candidates before moving one byte of
# traffic. A separate latestCreated lookup is racy with concurrent rollouts.
# Establish the router liveness policy even if the inherited template predates
# it or has drifted. Keep the existing startup probe unchanged.
candidate_revisions=()
signup_mutated=1
for target in "${clean_targets[@]}"; do
  log "setting new_signups=${desired} on ${control_service}/${target}"
  revision="$(redact_addresses -- gc_router_revision run services update "$control_service" \
    --region="$target" \
    --liveness-probe 'httpGet.path=/health,httpGet.port=8080,initialDelaySeconds=0,periodSeconds=10,timeoutSeconds=9,failureThreshold=6' \
    --update-env-vars="TR_NEW_SIGNUPS_ENABLED=${desired}" \
    --revision-suffix="$revision_suffix" \
    --no-traffic \
    --format='value(status.latestCreatedRevisionName)' \
    --quiet)"
  [ -n "$revision" ] || { echo "ERROR: no revision created in ${target}" >&2; exit 1; }
  expected_revision="${control_service}-${revision_suffix}"
  if [ "$revision" != "$expected_revision" ]; then
    echo "ERROR: ${control_service}/${target} created unexpected revision ${revision}; expected ${expected_revision}" >&2
    exit 1
  fi
  candidate_revisions+=("$revision")
done

for index in "${!clean_targets[@]}"; do
  target="${clean_targets[$index]}"
  revision="${candidate_revisions[$index]}"
  if [ "$(revision_fingerprint "$target" "$revision")" != "${original_fingerprints[$index]}" ]; then
    echo "ERROR: staged ${control_service}/${target}/${revision} does not match serving ${original_revisions[$index]} apart from the signup gate; refusing to promote" >&2
    exit 1
  fi
  candidate_surface="$(authority_surface "$target" "$revision")"
  candidate_gate="$(revision_env "$target" "$revision" TR_NEW_SIGNUPS_ENABLED)"
  if ! is_signup_authority "$candidate_surface" || [ "$candidate_gate" != "$desired" ]; then
    echo "ERROR: staged ${control_service}/${target}/${revision} has surface=${candidate_surface} signups=${candidate_gate:-unset}" >&2
    exit 1
  fi
done

# Do not overwrite an unrelated rollout that moved traffic while candidates
# were staging. All regions must still serve the revisions captured during the
# fleet preflight.
for index in "${!clean_targets[@]}"; do
  target="${clean_targets[$index]}"
  current_revision="$(serving_revision "$target")"
  if [ "$current_revision" != "${original_revisions[$index]}" ]; then
    echo "ERROR: ${control_service}/${target} changed from ${original_revisions[$index]} to ${current_revision} while staging; refusing to overwrite concurrent rollout" >&2
    exit 1
  fi
done

rollback_promoted() {
  local count="$1"
  local rollback_index rollback_target rollback_revision
  for ((rollback_index = count - 1; rollback_index >= 0; rollback_index--)); do
    rollback_target="${clean_targets[$rollback_index]}"
    rollback_revision="${original_revisions[$rollback_index]}"
    if ! redact_addresses --stderr gc run services update-traffic "$control_service" \
      --region="$rollback_target" \
      --to-revisions="${rollback_revision}=100" \
      --quiet >/dev/null; then
      echo "CRITICAL: rollback failed for ${control_service}/${rollback_target}/${rollback_revision}" >&2
    fi
  done
}

promoted=0
for index in "${!clean_targets[@]}"; do
  target="${clean_targets[$index]}"
  revision="${candidate_revisions[$index]}"
  if ! redact_addresses --stderr gc run services update-traffic "$control_service" \
    --region="$target" \
    --to-revisions="${revision}=100" \
    --quiet >/dev/null; then
    echo "ERROR: failed to promote ${control_service}/${target}/${revision}; rolling back" >&2
    # A timed-out CLI may have committed the traffic change server-side before
    # returning nonzero, so restore the current attempted region too.
    rollback_promoted "$((promoted + 1))"
    exit 1
  fi
  promoted=$((promoted + 1))
done

for index in "${!clean_targets[@]}"; do
  target="${clean_targets[$index]}"
  revision="$(serving_revision "$target")"
  actual_surface="$(authority_surface "$target" "$revision")"
  actual_gate="$(revision_env "$target" "$revision" TR_NEW_SIGNUPS_ENABLED)"
  if ! is_signup_authority "$actual_surface" || [ "$actual_gate" != "$desired" ]; then
    echo "ERROR: ${control_service}/${target}/${revision} verifies surface=${actual_surface} signups=${actual_gate:-unset}" >&2
    rollback_promoted "$promoted"
    exit 1
  fi
  log "verified ${control_service}/${target}/${revision}: new_signups=${actual_gate}"
done

log "new account creation is ${state} in every control-plane region"
