#!/usr/bin/env bash
# Dedicated worker only. Invoke within the reviewed GCP release coordinator,
# after the parent's CI decision and attestation/rollout gates; router is serving.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/_deploy_hold.sh"
REGION=us-central1
WORKER_SERVICE=trusted-router-settle-drain
if deploy_region_is_held "$REGION"; then
  echo 'held: settle-drain worker not deployed'
  exit 0
fi
# Never acquire an independent release scope or bypass the parent's gates.
: "${TR_DEPLOY_MUTEX_OPERATION:?run inside the reviewed GCP release coordinator}"
[ "${TR_DEPLOY_MUTEX_CLOUD:-}" = gcp ]
# Only the same release's boolean workflow input can waive the CI check.
HOTFIX="${TR_SETTLE_DRAIN_HOTFIX:-false}"
case "$HOTFIX" in
  true|false) ;;
  *) echo 'TR_SETTLE_DRAIN_HOTFIX must be true or false' >&2; exit 1 ;;
esac
source "${SCRIPT_DIR}/_lib.sh"
source "${SCRIPT_DIR}/deploy_mutex.sh"
source "${SCRIPT_DIR}/cloud_bake_gate.sh"
deploy_mutex_assert
cloud_bake_gate gcp
SERVICE=trusted-router
ROUTER_REVISION="$(active_revision_json "$REGION" false)"
PLAN="$(python3 "${SCRIPT_DIR}/settle_drain_config.py" <<<"$ROUTER_REVISION")"
plan_field() {
  python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1" <<<"$PLAN"
}
IMAGE="$(plan_field image)"
RUNTIME_SA="$(plan_field service_account)"
SOURCE_REVISION="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["env"]["TR_SOURCE_REVISION"])' <<<"$PLAN")"
if [ "$HOTFIX" = true ]; then
  echo "::warning::HOTFIX MODE — skipping the CI-green gate."
else
  # Push and dispatch runs only: a pull_request run checks a merge commit
  # and skips the jobs its pull request did not change. This check runs an
  # hour after the release's own CI gate, so a first attempt still running
  # (CI dispatched again for this commit meanwhile) has no result yet and is
  # passed over. Every other run must be finished, and the one that finished
  # last decides: a re-run finishes after runs created later. A re-run still
  # running hides the result of the attempt before it, so it refuses, as
  # does any run that cannot be read.
  CI_RUNS="$(gh run list --repo Lore-Hex/quill-router --workflow ci.yml --limit 200 \
    --commit "$SOURCE_REVISION" --json headSha,status,conclusion,event,attempt,updatedAt)"
  python3 -c '
import json,sys
sha=sys.argv[1]
runs=[run for run in json.load(sys.stdin) if run.get("event") in ("push", "workflow_dispatch")]
unfinished=("requested", "queued", "pending", "waiting", "in_progress")
def first_attempt_running(run):
    return (run.get("status") in unfinished and type(run.get("attempt")) is int and run["attempt"]==1
            and run.get("headSha")==sha and not run.get("conclusion"))
runs=[run for run in runs if not first_attempt_running(run)]
assert runs and all(run.get("headSha")==sha and run.get("status")=="completed" for run in runs)
assert all(isinstance(run.get("updatedAt"), str) for run in runs)
assert max(runs, key=lambda run: run["updatedAt"])["conclusion"]=="success"
' "$SOURCE_REVISION" <<<"$CI_RUNS"
fi
# Revision overlap is safe under the existing row/reservation and publisher
# fences. Do not require the serving worker to be disabled before replacement.
SET_ENV_VARS="$(python3 -c 'import json,sys; print("^|^"+"|".join(k+"="+v for k,v in json.load(sys.stdin)["env"].items()))' <<<"$PLAN")"
SET_SECRETS="$(python3 -c 'import json,sys; s=json.load(sys.stdin)["secrets"]["TR_SENTRY_DSN"]; print("TR_SENTRY_DSN="+s["name"]+":"+s["key"])' <<<"$PLAN")"
deploy_mutex_assert
# Only Sentry paging; no network reader credentials, LB routes, scheduler edits,
# router env writes or unauthenticated invoker grants.
redact_addresses -- gc run deploy "$WORKER_SERVICE" --region "$REGION" --image "$IMAGE" \
  --service-account "$RUNTIME_SA" --port 8080 --cpu 1 --memory 2Gi \
  --min 1 --max 1 --min-instances 1 --max-instances 1 --no-cpu-throttling \
  --concurrency 1 --timeout 10 --ingress internal --no-allow-unauthenticated \
  --network "${TR_CLOUD_RUN_NETWORK:-default}" \
  --subnet "${TR_CLOUD_RUN_SUBNET:-default}" \
  --vpc-egress private-ranges-only \
  --set-secrets "$SET_SECRETS" --set-env-vars "$SET_ENV_VARS" \
  --startup-probe 'httpGet.path=/health,httpGet.port=8080,periodSeconds=5,timeoutSeconds=2,failureThreshold=12' \
  --liveness-probe 'httpGet.path=/health,httpGet.port=8080,periodSeconds=5,timeoutSeconds=2,failureThreshold=3' \
  --quiet
SERVICE="$WORKER_SERVICE"
ACTUAL="$(active_revision_json "$REGION" false)"
python3 -c '
import json,sys
actual=json.loads(sys.argv[1]); plan=json.load(sys.stdin)
spec=actual["spec"]; [container]=spec["containers"]
assert container["image"]==plan["image"] and spec["serviceAccountName"]==plan["service_account"]
# Cloud Run gives a plain entry that is empty with no "value" member at all.
assert {e["name"]: e.get("value", "") for e in container["env"] if "valueFrom" not in e}==plan["env"]
assert {e["name"]: e["valueFrom"]["secretKeyRef"] for e in container["env"] if "valueFrom" in e}==plan["secrets"]
assert len(container["env"])==len(plan["env"])+len(plan["secrets"])
assert not spec.get("volumes")
' "$ACTUAL" <<<"$PLAN"
POLICY="$(redact_addresses --stderr gc run services get-iam-policy "$WORKER_SERVICE" --region "$REGION" --format=json)"
python3 -c '
import json,sys
assert not any(m in {"allUsers","allAuthenticatedUsers"}
 for b in json.load(sys.stdin).get("bindings",[]) for m in b.get("members",[]))
' <<<"$POLICY"
echo 'Worker configured. Acceptance still requires instance count, fleet-v1 freshness, idle Spanner rate/alerts, row latency, and a real fastpath-envelope retry reaching its private front door.'
