#!/usr/bin/env bash
# Fail a rollout when its candidate revision emitted a billing-path 5xx after
# the supplied timestamp. Cloud Run readiness cannot detect exhausted retries.
#
# Four 5xx are excused, and only these, all authorize 503s the app answers
# by design and the enclave retries after Retry-After: the one
# TR_FASTPATH_LEASE_HEADROOM_503 answers when a workspace's shortfall is held
# in fast-path leases, the one answered when a workspace's credit is spread
# across shards while its rebalance cooldown is held, the one answered when
# a strict-budget key cannot get its per-process admission slot, and the one
# answered when a workspace's own concurrent requests took its spread credit
# from every bounded repair ("credit headroom changed concurrently").
# The request log records only status, URL, trace, start timestamp and latency,
# so each such 503 must be paired, by trace and request lifetime window
# [start, start + latency], with the line the app writes for it,
# billing.lease_headroom_unavailable, billing.credit_rebalance_busy,
# billing.strict_budget_busy or billing.credit_headroom_raced
# (billing_5xx_lease_headroom.py).
#
# One heartbeat 503 is excused the same way: a leased stream's heartbeat
# whose fast-path front door answered `retry` to the send and to its resend,
# because the lease's owner did not take it (unreached, past its cutoff, or
# its record not acknowledged within the owner wait). That is the fast
# path's state, not the candidate's, and the enclave retries it; on
# 2026-12-05 one rolled a healthy revision back. It is paired, by trace and
# request lifetime, with billing.heartbeat_owner_retry, and only with that line,
# and at most TR_BILLING_5XX_HEARTBEAT_RETRY_ALLOWANCE (3) are excused per call
# of this gate: one region's candidate revision since its rollout there began. The
# other heartbeat 503s (no front door client, no front door answering, a
# budget too short for the resend, a basis that failed, the kill switch)
# are unmarked and count.
#
# One settle 503 is excused the same way: a leased snapshot settle whose
# fast-path front door answered `failed` to the settle terminal (when its
# full-record publish or owner call failed), which the gateway retries on the
# same settlement identity. That is the fast path's state, not the candidate's.
# It is paired, by trace and request lifetime, with
# billing.settle_frontdoor_failed, and only with that line, and at most
# TR_BILLING_5XX_SETTLE_UNAVAILABLE_ALLOWANCE (3) are excused per call of this
# gate: one region's candidate revision since its rollout there began. Every
# other settle 503 (invalid, missing client, unreachable front door, store
# errors, deadlines, admission or legacy failures) is unmarked and gets the
# mark-ingestion retries before failing; refund 503s and every other settle 5xx
# still fail at once.
#
# A 503 from one of Pool's routes (/internal/gateway/auction/) is not read at
# all. It is how Pool says it is switched off or its exchange database cannot
# be reached, which is Pool's state and not the candidate's, and every gateway
# asks one of those routes about once a minute. On 2026-12-08 the first
# release that had the routes, with Pool off, was rolled back by one. Any
# other 5xx from them (a 500, say) counts.
#
# Every other 5xx fails at once, and a designed-shape 503 with no line fails
# after the line has had time to arrive.
#
# In us-central1 for trusted-router, unversioned /internal/gateway/settle
# carries a 24 s route timeout across both tr-fastpath-edge-backend and
# trusted-router-control-terminal-c1-backend, and unversioned
# /internal/gateway/heartbeat will carry the same 24 s route timeout once its
# weighted route is applied. An
# answer the edge or balancer makes itself (a 502 when Cloud Run cannot be
# reached, a 504 balancer timeout, a balancer 503 when no backend is healthy,
# or a future Go 5xx answer) is in no Cloud Run log. After the candidate
# revision check passes, the gate also reads tr-fastpath-edge-backend and
# trusted-router-control-terminal-c1-backend settle and heartbeat 5xx logs.
# Balancer-generated 5xx (jsonPayload.statusDetails other than
# response_sent_by_backend) fail at once; an edge-sent 5xx is passed on only
# when pairing over the union of every Cloud Run entry that any read returned
# (trace reads, candidate reads and overlap reads, over every attempt) finds
# exactly one Cloud Run entry of that trace and path wholly inside the edge
# entry's window with the same status, and that Cloud Run entry lies within no
# other load balancer entry of that trace and path (or untraced entry of that
# path) that the gate read (either backend included). Every read's evidence is kept across attempts; every
# candidate-revision (or missing-revision) non-503 5xx fails at once, every
# candidate 503 excusing an edge entry counts regardless of start time, and
# every candidate 503 returned by any read takes part in mark ambiguity. When
# new evidence appears, the candidate revision's failures and designed 503s are
# checked again, and edge entries are paired again over the final union of
# every Cloud Run read.
set -euo pipefail

REGION="${1:?usage: assert_no_billing_5xx.sh REGION SINCE_TIMESTAMP REVISION}"
SINCE="${2:?usage: assert_no_billing_5xx.sh REGION SINCE_TIMESTAMP REVISION}"
REVISION="${3:?usage: assert_no_billing_5xx.sh REGION SINCE_TIMESTAMP REVISION}"
PROJECT_ID="${PROJECT_ID:-quill-cloud-proxy}"
SERVICE="${SERVICE:-trusted-router}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# At this many authorize, heartbeat and settle 503s (or lines) the read may
# be truncated; the gate then fails rather than pass on a partial pairing.
LEASE_503_LIMIT="${TR_BILLING_5XX_LEASE_503_LIMIT:-2000}"
EDGE_TRACE_CHUNK_SIZE="${TR_BILLING_5XX_EDGE_TRACE_CHUNK_SIZE:-25}"
LINE_RETRIES="${TR_BILLING_5XX_LINE_RETRIES:-3}"
LINE_RETRY_SECONDS="${TR_BILLING_5XX_LINE_RETRY_SECONDS:-15}"
# A request starting right before CUTOFF can run for the longer of the settle
# and heartbeat route timeouts before failing, plus 20 s for Cloud Logging
# ingestion. The timeouts are held equal to the URL map and the URL map script
# by tests: a deploy reads no Terraform for them.
SETTLE_ROUTE_TIMEOUT_SECONDS=24
HEARTBEAT_ROUTE_TIMEOUT_SECONDS=24
EDGE_ROUTE_TIMEOUT_SECONDS="${SETTLE_ROUTE_TIMEOUT_SECONDS}"
if [ "${HEARTBEAT_ROUTE_TIMEOUT_SECONDS}" -gt "${EDGE_ROUTE_TIMEOUT_SECONDS}" ]; then
  EDGE_ROUTE_TIMEOUT_SECONDS="${HEARTBEAT_ROUTE_TIMEOUT_SECONDS}"
fi
LOG_INGESTION_GRACE_SECONDS=20
LOG_GRACE_SECONDS="${TR_BILLING_5XX_LOG_GRACE_SECONDS:-$((EDGE_ROUTE_TIMEOUT_SECONDS + LOG_INGESTION_GRACE_SECONDS))}"
# Match rollout.sh's --timeout: a request starting earlier than this before
# SINCE cannot still be running at SINCE on this service.
SERVICE_REQUEST_TIMEOUT_SECONDS="${TR_CLOUD_RUN_TIMEOUT_SECONDS:-300}"
# A count that is not a whole number would make the retry test below an
# error, which `if` reads as false, and the loop would retry until the job's
# timeout. Refuse it at once instead.
case "${LEASE_503_LIMIT}" in
  '' | *[!0-9]*)
    echo "billing-path 5xx gate: TR_BILLING_5XX_LEASE_503_LIMIT must be a positive whole number; failing closed" >&2
    exit 1
    ;;
esac
LEASE_503_LIMIT="$((10#${LEASE_503_LIMIT}))"
if [ "${LEASE_503_LIMIT}" -le 0 ]; then
  echo "billing-path 5xx gate: TR_BILLING_5XX_LEASE_503_LIMIT must be a positive whole number; failing closed" >&2
  exit 1
fi
LINE_LIMIT="$((LEASE_503_LIMIT * 2))"
case "${EDGE_TRACE_CHUNK_SIZE}" in
  '' | *[!0-9]*)
    echo "billing-path 5xx gate: TR_BILLING_5XX_EDGE_TRACE_CHUNK_SIZE must be a positive whole number; failing closed" >&2
    exit 1
    ;;
esac
EDGE_TRACE_CHUNK_SIZE="$((10#${EDGE_TRACE_CHUNK_SIZE}))"
if [ "${EDGE_TRACE_CHUNK_SIZE}" -le 0 ]; then
  echo "billing-path 5xx gate: TR_BILLING_5XX_EDGE_TRACE_CHUNK_SIZE must be a positive whole number; failing closed" >&2
  exit 1
fi
case "${LINE_RETRIES}" in
  '' | *[!0-9]*)
    echo "billing-path 5xx gate: TR_BILLING_5XX_LINE_RETRIES must be a whole number; failing closed" >&2
    exit 1
    ;;
esac
LINE_RETRIES="$((10#${LINE_RETRIES}))"
case "${LOG_GRACE_SECONDS}" in
  '' | *[!0-9]*)
    echo "billing-path 5xx gate: TR_BILLING_5XX_LOG_GRACE_SECONDS must be a whole number; failing closed" >&2
    exit 1
    ;;
esac
LOG_GRACE_SECONDS="$((10#${LOG_GRACE_SECONDS}))"
case "${SERVICE_REQUEST_TIMEOUT_SECONDS}" in
  '' | *[!0-9]*)
    echo "billing-path 5xx gate: TR_CLOUD_RUN_TIMEOUT_SECONDS must be a positive whole number; failing closed" >&2
    exit 1
    ;;
esac
SERVICE_REQUEST_TIMEOUT_SECONDS="$((10#${SERVICE_REQUEST_TIMEOUT_SECONDS}))"
if [ "${SERVICE_REQUEST_TIMEOUT_SECONDS}" -le 0 ]; then
  echo "billing-path 5xx gate: TR_CLOUD_RUN_TIMEOUT_SECONDS must be a positive whole number; failing closed" >&2
  exit 1
fi

if [ "${TR_BILLING_5XX_GATE_SKIP:-false}" = "true" ]; then
  echo "hotfix mode: skipping historical billing-path 5xx gate for ${REGION}"
  exit 0
fi

# Fix the observation cutoff once before the ingestion grace: count only
# requests that started at or before it, and reuse the same request cutoff on
# every retry so late-visible requests get the same grace. Each line read is
# bounded by the later of cutoff plus grace and the latest end
# (start + latency) among the eligible requests read on that attempt.
window="$(python3 -c '
import datetime as dt, sys
now = dt.datetime.now(dt.timezone.utc)
grace = dt.timedelta(seconds=int(sys.argv[1], 10))
fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
print(now.strftime(fmt), (now + grace).strftime(fmt))
' "${LOG_GRACE_SECONDS}")"
CUTOFF="${window%% *}"
LINE_CUTOFF="${window#* }"

# Give request logs time to become queryable before deciding the rollout is clean.
sleep "${LOG_GRACE_SECONDS}"

revision_base_scope="resource.type=\"cloud_run_revision\"
resource.labels.service_name=\"${SERVICE}\"
resource.labels.location=\"${REGION}\"
resource.labels.revision_name=\"${REVISION}\""
revision_scope="${revision_base_scope}
timestamp>=\"${SINCE}\""
request_scope="${revision_scope}
timestamp<=\"${CUTOFF}\""
# The request-log shapes of the designed 503s: authorize (four marks),
# heartbeat (one) and settle (one). Only these are set aside below, and each
# is set aside only when paired with its mark. The alert
# (gateway-alerts/billing-5xx.yaml) sets aside the same authorize and settle
# shapes; it does not read heartbeats.
lease_503_shape='httpRequest.status=503
httpRequest.requestUrl=~"^https?://[^/?#]+(/v1)?/internal/gateway/(authorize|heartbeat|settle)([?].*)?$"'

query="${request_scope}
httpRequest.status>=500
httpRequest.requestUrl:\"/internal/gateway/\"
NOT (httpRequest.status=503 AND httpRequest.requestUrl=~\"^https?://[^/?#]+(/v1)?/internal/gateway/authorize([?].*)?$\")
NOT (httpRequest.status=503 AND httpRequest.requestUrl=~\"^https?://[^/?#]+(/v1)?/internal/gateway/heartbeat([?].*)?$\")
NOT (httpRequest.status=503 AND httpRequest.requestUrl=~\"^https?://[^/?#]+(/v1)?/internal/gateway/settle([?].*)?$\")
NOT (httpRequest.status=503 AND httpRequest.requestUrl=~\"^https?://[^/?#]+(/v1)?/internal/gateway/auction/\")"

check_candidate_immediate_5xx() {
  local failure
  if ! failure="$(gcloud logging read "${query}" \
    --project="${PROJECT_ID}" \
    --limit=1 \
    --order=desc \
    --format='value(timestamp,httpRequest.requestUrl,httpRequest.status,httpRequest.latency)')"; then
    echo "billing-path 5xx gate could not read billing 5xx logs in ${REGION} revision ${REVISION} after ${SINCE}; failing closed"
    return 1
  fi
  if [ -n "${failure}" ]; then
    echo "billing-path 5xx detected in ${REGION} revision ${REVISION} after ${SINCE}: ${failure}"
    return 1
  fi
  return 0
}

if ! check_candidate_immediate_5xx; then
  exit 1
fi

work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT

# Any of the app's six lines. The parentheses keep the ORs inside this one
# term.
line_filter='(textPayload:"INFO trusted_router.routes.internal.gateway billing.lease_headroom_unavailable " OR textPayload:"INFO trusted_router.routes.internal.gateway billing.credit_rebalance_busy " OR textPayload:"INFO trusted_router.routes.internal.gateway billing.strict_budget_busy " OR textPayload:"INFO trusted_router.routes.internal.gateway billing.credit_headroom_raced " OR textPayload:"INFO trusted_router.routes.internal.gateway billing.heartbeat_owner_retry " OR textPayload:"INFO trusted_router.routes.settlements billing.settle_frontdoor_failed ")'

echo '[]' >"${work}/requests_read.json"
echo '[]' >"${work}/edge_promoted.json"
echo '[]' >"${work}/requests.json"
echo '[]' >"${work}/pre_overlap_read.json"
echo '[]' >"${work}/overlap_read.json"
echo '[]' >"${work}/edge_overlap_503s.json"
echo '[]' >"${work}/overlap.json"
echo '[]' >"${work}/marks.json"
echo '[]' >"${work}/edge.json"
echo '[]' >"${work}/edge_overlap.json"
echo '[]' >"${work}/edge_cr.json"
echo '[]' >"${work}/cr_union.json"

# Add the read in $1.new.json to what earlier attempts read. A 503 seen once
# counts for the rest of this call, even when a later read leaves it out. Mark
# lines are not kept: a pass needs its marks in the read that passes.
keep_seen() {
  python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --keep-seen \
    "${work}/$1.json" "${work}/$1.new.json" >"${work}/$1.seen.json" &&
    mv "${work}/$1.seen.json" "${work}/$1.json"
}

# Build the union of every Cloud Run entry that any read returned (by-trace
# reads, candidate 503 reads and post-cutoff overlap reads).
build_cr_union() {
  python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --union-cloud-run \
    "${REVISION}" "${work}/edge_cr.json" "${work}/requests_read.json" "${work}/overlap_read.json" >"${work}/cr_union.json"
}

# Count edge-originated and balancer-originated settle and heartbeat 5xx on
# tr-fastpath-edge-backend and trusted-router-control-terminal-c1-backend in
# us-central1. Every command's exit status is checked explicitly because Bash
# disables errexit inside functions called under `if !`.
EDGE_SAW_ENTRIES=0
check_edge_billing_5xx() {
  if [ "${REGION}" != "us-central1" ] || [ "${SERVICE}" != "trusted-router" ]; then
    return 0
  fi
  local edge_query edge_overlap_scope edge_cr_scope pre_since edge_attempt=0 edge_new_count edge_count edge_cr_cutoff latest_edge_end trace_clause edge_cr_chunk_count edge_overlap_count edge_report edge_status
  if ! pre_since="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --before "${SINCE}" "${EDGE_ROUTE_TIMEOUT_SECONDS}")"; then
    echo "billing-path 5xx gate could not compute pre-window overlap start for ${REGION} before ${SINCE}; failing closed"
    return 1
  fi
  edge_query="resource.type=\"http_load_balancer\"
timestamp>=\"${SINCE}\"
timestamp<=\"${CUTOFF}\"
httpRequest.status>=500
httpRequest.status<600
httpRequest.requestUrl=~\"^https?://[^/?#]+/internal/gateway/(settle|heartbeat)([?].*)?$\"
(resource.labels.backend_service_name=\"tr-fastpath-edge-backend\" OR resource.labels.backend_service_name=\"trusted-router-control-terminal-c1-backend\")"
  edge_overlap_scope="resource.type=\"http_load_balancer\"
httpRequest.status>=500
httpRequest.status<600
httpRequest.requestUrl=~\"^https?://[^/?#]+/internal/gateway/(settle|heartbeat)([?].*)?$\"
(resource.labels.backend_service_name=\"tr-fastpath-edge-backend\" OR resource.labels.backend_service_name=\"trusted-router-control-terminal-c1-backend\")"
  edge_cr_scope="resource.type=\"cloud_run_revision\"
resource.labels.service_name=\"${SERVICE}\"
resource.labels.location=\"${REGION}\"
timestamp>=\"${SINCE}\"
httpRequest.requestUrl=~\"^https?://[^/?#]+/internal/gateway/(settle|heartbeat)([?].*)?$\""

  while :; do
    if ! gcloud logging read "${edge_query}" \
      --project="${PROJECT_ID}" \
      --limit="${LEASE_503_LIMIT}" \
      --order=desc \
      --format='json(insertId,timestamp,trace,resource.type,resource.labels.backend_service_name,httpRequest.requestUrl,httpRequest.status,httpRequest.latency,jsonPayload.statusDetails)' >"${work}/edge.new.json"; then
      echo "billing-path 5xx gate could not read settle/heartbeat load balancer 5xx logs for ${REGION} after ${SINCE}; failing closed"
      return 1
    fi
    if ! edge_new_count="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --count "${work}/edge.new.json")"; then
      echo "billing-path 5xx gate could not read settle/heartbeat load balancer 5xx logs for ${REGION} after ${SINCE}; failing closed"
      return 1
    fi
    if [ "${edge_new_count}" -ge "${LEASE_503_LIMIT}" ]; then
      echo "billing-path 5xx gate: ${edge_new_count} settle/heartbeat load balancer 5xx entries for ${REGION} after ${SINCE} reach the read limit; cannot pair them all"
      return 1
    fi
    if ! keep_seen edge || ! edge_count="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --count "${work}/edge.json")"; then
      echo "billing-path 5xx gate could not read settle/heartbeat load balancer 5xx logs for ${REGION} after ${SINCE}; failing closed"
      return 1
    fi
    if [ "${edge_attempt}" -eq 0 ] && [ "${edge_count}" -eq 0 ]; then
      return 0
    fi
    EDGE_SAW_ENTRIES=1
    if [ "${edge_count}" -ge "${LEASE_503_LIMIT}" ]; then
      echo "billing-path 5xx gate: ${edge_count} settle/heartbeat load balancer 5xx entries for ${REGION} after ${SINCE} reach the read limit; cannot pair them all"
      return 1
    fi
    if ! edge_cr_cutoff="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --edge-cutoff "${work}/edge.json" "${LINE_CUTOFF}")"; then
      echo "billing-path 5xx gate could not compute edge Cloud Run cutoff for ${REGION} after ${SINCE}; failing closed"
      return 1
    fi
    if ! latest_edge_end="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --edge-cutoff "${work}/edge.json" "${CUTOFF}")"; then
      echo "billing-path 5xx gate could not compute edge overlap cutoff for ${REGION} after ${SINCE}; failing closed"
      return 1
    fi
    if ! python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --edge-traces "${work}/edge.json" "${EDGE_TRACE_CHUNK_SIZE}" >"${work}/edge_traces.txt"; then
      echo "billing-path 5xx gate could not extract edge settle/heartbeat traces for ${REGION} after ${SINCE}; failing closed"
      return 1
    fi
    while IFS= read -r trace_clause || [ -n "${trace_clause}" ]; do
      if [ -z "${trace_clause}" ]; then
        continue
      fi
      if ! gcloud logging read "${edge_cr_scope}
timestamp<=\"${edge_cr_cutoff}\"
${trace_clause}" \
        --project="${PROJECT_ID}" \
        --limit="${LINE_LIMIT}" \
        --order=desc \
        --format='json(insertId,timestamp,trace,resource.type,resource.labels.revision_name,httpRequest.requestUrl,httpRequest.status,httpRequest.latency)' >"${work}/edge_cr.new.json"; then
        echo "billing-path 5xx gate could not read Cloud Run settle/heartbeat logs for ${REGION} after ${SINCE}; failing closed"
        return 1
      fi
      if ! edge_cr_chunk_count="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --count "${work}/edge_cr.new.json")"; then
        echo "billing-path 5xx gate could not read Cloud Run settle/heartbeat logs for ${REGION} after ${SINCE}; failing closed"
        return 1
      fi
      if [ "${edge_cr_chunk_count}" -ge "${LINE_LIMIT}" ]; then
        echo "billing-path 5xx gate: ${edge_cr_chunk_count} Cloud Run settle/heartbeat entries for ${REGION} after ${SINCE} reach the read limit; cannot pair edge logs"
        return 1
      fi
      if ! keep_seen edge_cr; then
        echo "billing-path 5xx gate could not merge Cloud Run settle/heartbeat logs for ${REGION} after ${SINCE}; failing closed"
        return 1
      fi
    done <"${work}/edge_traces.txt"
    # Fetch overlapping load balancer 5xx before SINCE (by the route timeout)
    # and after CUTOFF by time overlap, not by trace, so an untraced direct
    # C1 failure overlapping an edge window keeps pairing ambiguous without
    # adding pre-SINCE failures to the gate.
    if [ -s "${work}/edge_traces.txt" ]; then
      if ! gcloud logging read "${edge_overlap_scope}
timestamp>=\"${pre_since}\"
timestamp<\"${SINCE}\"" \
        --project="${PROJECT_ID}" \
        --limit="${LEASE_503_LIMIT}" \
        --order=desc \
        --format='json(insertId,timestamp,trace,resource.type,resource.labels.backend_service_name,httpRequest.requestUrl,httpRequest.status,httpRequest.latency,jsonPayload.statusDetails)' >"${work}/edge_overlap.new.json"; then
        echo "billing-path 5xx gate could not read pre-window overlapping load balancer settle/heartbeat 5xx logs for ${REGION} before ${SINCE}; failing closed"
        return 1
      fi
      if ! edge_overlap_count="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --count "${work}/edge_overlap.new.json")"; then
        echo "billing-path 5xx gate could not read pre-window overlapping load balancer settle/heartbeat 5xx logs for ${REGION} before ${SINCE}; failing closed"
        return 1
      fi
      if [ "${edge_overlap_count}" -ge "${LEASE_503_LIMIT}" ]; then
        echo "billing-path 5xx gate: ${edge_overlap_count} pre-window overlapping load balancer settle/heartbeat 5xx entries for ${REGION} before ${SINCE} reach the read limit; cannot pair edge logs"
        return 1
      fi
      if ! keep_seen edge_overlap; then
        echo "billing-path 5xx gate could not merge pre-window overlapping load balancer settle/heartbeat 5xx logs for ${REGION} before ${SINCE}; failing closed"
        return 1
      fi
    fi
    if [ -s "${work}/edge_traces.txt" ] && [ "${latest_edge_end}" != "${CUTOFF}" ]; then
      if ! gcloud logging read "${edge_overlap_scope}
timestamp>\"${CUTOFF}\"
timestamp<=\"${latest_edge_end}\"" \
        --project="${PROJECT_ID}" \
        --limit="${LEASE_503_LIMIT}" \
        --order=desc \
        --format='json(insertId,timestamp,trace,resource.type,resource.labels.backend_service_name,httpRequest.requestUrl,httpRequest.status,httpRequest.latency,jsonPayload.statusDetails)' >"${work}/edge_overlap.new.json"; then
        echo "billing-path 5xx gate could not read overlapping load balancer settle/heartbeat 5xx logs for ${REGION} after ${SINCE}; failing closed"
        return 1
      fi
      if ! edge_overlap_count="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --count "${work}/edge_overlap.new.json")"; then
        echo "billing-path 5xx gate could not read overlapping load balancer settle/heartbeat 5xx logs for ${REGION} after ${SINCE}; failing closed"
        return 1
      fi
      if [ "${edge_overlap_count}" -ge "${LEASE_503_LIMIT}" ]; then
        echo "billing-path 5xx gate: ${edge_overlap_count} overlapping load balancer settle/heartbeat 5xx entries for ${REGION} after ${SINCE} reach the read limit; cannot pair edge logs"
        return 1
      fi
      if ! keep_seen edge_overlap; then
        echo "billing-path 5xx gate could not merge overlapping load balancer settle/heartbeat 5xx logs for ${REGION} after ${SINCE}; failing closed"
        return 1
      fi
    fi
    if ! build_cr_union; then
      echo "billing-path 5xx gate could not merge Cloud Run logs for ${REGION} after ${SINCE}; failing closed"
      return 1
    fi
    edge_status=0
    edge_report="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --edge-5xx "${work}/edge.json" "${work}/cr_union.json" "${REVISION}" "${work}/edge_overlap.json")" || edge_status=$?
    if [ "${edge_status}" -le 1 ]; then
      # Keep candidate 503 evidence from every read and pairing attempt:
      # pre-cutoff and edge-excusing 503s must each be marked, and unpromoted
      # post-cutoff 503s still take part in mark ambiguity.
      if ! python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --candidate-503s \
        "${work}/cr_union.json" "${REVISION}" "${CUTOFF}" "${work}/edge.json" "${work}/edge_overlap.json" >"${work}/edge_promoted.new.json" \
        || ! keep_seen edge_promoted \
        || ! python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --candidate-overlap-503s \
        "${work}/cr_union.json" "${REVISION}" "${CUTOFF}" "${work}/edge.json" "${work}/edge_overlap.json" >"${work}/edge_overlap_503s.new.json" \
        || ! keep_seen edge_overlap_503s; then
        echo "billing-path 5xx gate could not carry candidate settle/heartbeat 503s for ${REGION} revision ${REVISION}; failing closed"
        return 1
      fi
    fi
    if [ "${edge_status}" -eq 0 ]; then
      echo "${edge_report}"
      return 0
    fi
    if [ "${edge_status}" -eq 3 ]; then
      echo "${edge_report}"
      echo "billing-path 5xx detected on settle/heartbeat load balancer in ${REGION} after ${SINCE}: balancer-generated settle/heartbeat 5xx"
      return 1
    fi
    if [ "${edge_status}" -eq 4 ]; then
      echo "${edge_report}"
      echo "billing-path 5xx detected in ${REGION} revision ${REVISION} after ${SINCE}: Cloud Run settle/heartbeat 5xx on candidate revision"
      return 1
    fi
    if [ "${edge_status}" -ne 1 ]; then
      echo "${edge_report}"
      echo "billing-path 5xx gate could not evaluate settle/heartbeat load balancer 5xx in ${REGION} after ${SINCE} (helper exit ${edge_status}); failing closed"
      return 1
    fi
    if [ "${edge_attempt}" -ge "${LINE_RETRIES}" ]; then
      echo "${edge_report}"
      echo "billing-path 5xx detected on tr-fastpath-edge-backend in ${REGION} after ${SINCE}: edge settle/heartbeat 5xx not matched by a Cloud Run request log"
      return 1
    fi
    edge_attempt=$((edge_attempt + 1))
    sleep "${LINE_RETRY_SECONDS}"
  done
}

# Pair edge entries again over the final union of every Cloud Run read so any
# entry discovered by a later candidate or overlap read takes part in its
# trace's containment.
recheck_edge_billing_5xx() {
  local edge_report edge_status
  if ! build_cr_union; then
    echo "billing-path 5xx gate could not merge Cloud Run logs for ${REGION} after ${SINCE}; failing closed"
    return 1
  fi
  edge_status=0
  edge_report="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --edge-5xx "${work}/edge.json" "${work}/cr_union.json" "${REVISION}" "${work}/edge_overlap.json")" || edge_status=$?
  if [ "${edge_status}" -eq 0 ]; then
    return 0
  fi
  echo "${edge_report}"
  if [ "${edge_status}" -eq 3 ]; then
    echo "billing-path 5xx detected on settle/heartbeat load balancer in ${REGION} after ${SINCE}: balancer-generated settle/heartbeat 5xx"
    return 1
  fi
  if [ "${edge_status}" -eq 4 ]; then
    echo "billing-path 5xx detected in ${REGION} revision ${REVISION} after ${SINCE}: Cloud Run settle/heartbeat 5xx on candidate revision"
    return 1
  fi
  if [ "${edge_status}" -eq 1 ]; then
    echo "billing-path 5xx detected on tr-fastpath-edge-backend in ${REGION} after ${SINCE}: edge settle/heartbeat 5xx not matched by a Cloud Run request log"
    return 1
  fi
  echo "billing-path 5xx gate could not evaluate settle/heartbeat load balancer 5xx in ${REGION} after ${SINCE} (helper exit ${edge_status}); failing closed"
  return 1
}

CANDIDATE_503_COUNT=0
check_candidate_designed_503s() {
  local attempt=0 confirmations=0 count report status attempt_line_cutoff line_query line_count pre_since_cr pre_overlap_new_count pre_overlap_count latest_end overlap_count waiting
  if ! pre_since_cr="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --before "${SINCE}" "${SERVICE_REQUEST_TIMEOUT_SECONDS}")"; then
    echo "billing-path 5xx gate could not compute pre-window overlap start for ${REGION} revision ${REVISION} before ${SINCE}; failing closed"
    return 1
  fi
  while :; do
    if [ "${attempt}" -gt 0 ] || [ "${confirmations}" -gt 0 ]; then
      if ! check_candidate_immediate_5xx; then
        return 1
      fi
    fi
    # Re-read requests together with lines on every attempt so a later retry's
    # mark line cannot excuse an earlier unmarked 503 from a stale snapshot.
    if ! gcloud logging read "${request_scope}
${lease_503_shape}" \
      --project="${PROJECT_ID}" \
      --limit="${LEASE_503_LIMIT}" \
      --order=desc \
      --format='json(insertId,timestamp,trace,httpRequest.requestUrl,httpRequest.status,httpRequest.latency)' >"${work}/requests_read.new.json"; then
      echo "billing-path 5xx gate could not read 503 request logs in ${REGION} revision ${REVISION} after ${SINCE}; failing closed"
      return 1
    fi

    if ! keep_seen requests_read \
      || ! python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --keep-seen "${work}/requests_read.json" "${work}/edge_promoted.json" >"${work}/requests.json" \
      || ! count="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --count "${work}/requests.json")"; then
      echo "billing-path 5xx gate could not read 503 request logs in ${REGION} revision ${REVISION} after ${SINCE}; failing closed"
      return 1
    fi
    CANDIDATE_503_COUNT="${count}"
    if [ "${attempt}" -eq 0 ] && [ "${count}" -eq 0 ]; then
      status=0
      report="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" "${work}/requests.json" "${work}/requests.json")" || status=$?
      if [ "${status}" -eq 0 ]; then
        return 0
      fi
      echo "${report}"
      echo "billing-path 5xx gate could not evaluate ${REGION} revision ${REVISION} after ${SINCE} (helper exit ${status}; 2 is an unreadable log read or setting); failing closed"
      return 1
    fi
    if [ "${count}" -ge "${LEASE_503_LIMIT}" ]; then
      echo "billing-path 5xx gate: ${count} authorize, heartbeat and settle 503s in ${REGION} revision ${REVISION} after ${SINCE} reach the read limit; cannot pair them all"
      return 1
    fi

    if ! attempt_line_cutoff="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --line-cutoff "${work}/requests.json" "${LINE_CUTOFF}")"; then
      echo "billing-path 5xx gate could not compute mark line cutoff in ${REGION} revision ${REVISION} after ${SINCE}; failing closed"
      return 1
    fi
    line_query="${revision_scope}
timestamp<=\"${attempt_line_cutoff}\"
${line_filter}"
    if ! gcloud logging read "${line_query}" \
      --project="${PROJECT_ID}" \
      --limit="${LINE_LIMIT}" \
      --order=desc \
      --format='json(insertId,timestamp,textPayload)' >"${work}/lines.json"; then
      echo "billing-path 5xx gate could not read mark lines in ${REGION} revision ${REVISION} after ${SINCE}; failing closed"
      return 1
    fi
    if ! line_count="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --count "${work}/lines.json")"; then
      echo "billing-path 5xx gate could not read mark lines in ${REGION} revision ${REVISION} after ${SINCE}; failing closed"
      return 1
    fi
    if [ "${line_count}" -ge "${LINE_LIMIT}" ]; then
      echo "billing-path 5xx gate: ${line_count} mark lines in ${REGION} revision ${REVISION} after ${SINCE} reach the read limit; cannot pair them all"
      return 1
    fi
    # A 503 that started before SINCE and was still running at SINCE is never
    # judged here, but a mark read in [SINCE, ...] may be that earlier
    # request's. Read those too, bounded below by the service request timeout,
    # so such a mark is ambiguous and excuses neither.
    if ! gcloud logging read "${revision_base_scope}
timestamp>=\"${pre_since_cr}\"
timestamp<\"${SINCE}\"
${lease_503_shape}" \
      --project="${PROJECT_ID}" \
      --limit="${LEASE_503_LIMIT}" \
      --order=desc \
      --format='json(insertId,timestamp,trace,httpRequest.requestUrl,httpRequest.status,httpRequest.latency)' >"${work}/pre_overlap_read.new.json"; then
      echo "billing-path 5xx gate could not read pre-window overlapping 503 request logs in ${REGION} revision ${REVISION} before ${SINCE}; failing closed"
      return 1
    fi
    if ! pre_overlap_new_count="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --count "${work}/pre_overlap_read.new.json")"; then
      echo "billing-path 5xx gate could not read pre-window overlapping 503 request logs in ${REGION} revision ${REVISION} before ${SINCE}; failing closed"
      return 1
    fi
    if [ "${pre_overlap_new_count}" -ge "${LEASE_503_LIMIT}" ]; then
      echo "billing-path 5xx gate: ${pre_overlap_new_count} pre-window overlapping 503s in ${REGION} revision ${REVISION} before ${SINCE} reach the read limit; cannot pair them all"
      return 1
    fi
    if ! keep_seen pre_overlap_read || ! pre_overlap_count="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --count "${work}/pre_overlap_read.json")"; then
      echo "billing-path 5xx gate could not read pre-window overlapping 503 request logs in ${REGION} revision ${REVISION} before ${SINCE}; failing closed"
      return 1
    fi
    if [ "${pre_overlap_count}" -ge "${LEASE_503_LIMIT}" ]; then
      echo "billing-path 5xx gate: ${pre_overlap_count} pre-window overlapping 503s in ${REGION} revision ${REVISION} before ${SINCE} reach the read limit; cannot pair them all"
      return 1
    fi
    # A request that started after the cutoff is not judged here, but a mark read
    # for a request still running at the cutoff may be the later one's. Read those
    # too, so such a mark is ambiguous and excuses neither.
    if ! latest_end="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --line-cutoff "${work}/requests.json" "${CUTOFF}")"; then
      echo "billing-path 5xx gate could not compute the overlap cutoff in ${REGION} revision ${REVISION} after ${SINCE}; failing closed"
      return 1
    fi
    if [ "${latest_end}" != "${CUTOFF}" ]; then
      if ! gcloud logging read "${revision_scope}
timestamp>\"${CUTOFF}\"
timestamp<=\"${latest_end}\"
${lease_503_shape}" \
        --project="${PROJECT_ID}" \
        --limit="${LEASE_503_LIMIT}" \
        --order=desc \
        --format='json(insertId,timestamp,trace,httpRequest.requestUrl,httpRequest.status,httpRequest.latency)' >"${work}/overlap_read.new.json"; then
        echo "billing-path 5xx gate could not read overlapping 503 request logs in ${REGION} revision ${REVISION} after ${SINCE}; failing closed"
        return 1
      fi
      if ! keep_seen overlap_read || ! overlap_count="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --count "${work}/overlap_read.json")"; then
        echo "billing-path 5xx gate could not read overlapping 503 request logs in ${REGION} revision ${REVISION} after ${SINCE}; failing closed"
        return 1
      fi
      if [ "${overlap_count}" -ge "${LEASE_503_LIMIT}" ]; then
        echo "billing-path 5xx gate: ${overlap_count} overlapping 503s in ${REGION} revision ${REVISION} after ${SINCE} reach the read limit; cannot pair them all"
        return 1
      fi
    fi
    if ! python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --keep-seen "${work}/pre_overlap_read.json" "${work}/overlap_read.json" "${work}/edge_overlap_503s.json" >"${work}/overlap.json"; then
      echo "billing-path 5xx gate could not merge overlapping 503 request logs in ${REGION} revision ${REVISION} after ${SINCE}; failing closed"
      return 1
    fi
    status=0
    report="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" "${work}/requests.json" "${work}/lines.json" "${work}/overlap.json")" || status=$?
    # On every evaluated read, so that a mark an unpaired read returned counts as
    # seen by the next.
    if [ "${status}" -le 1 ]; then
      if ! waiting="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" --unconfirmed "${work}/requests.json" "${work}/lines.json" "${work}/overlap.json" "${CUTOFF}" "${work}/marks.json")"; then
        echo "billing-path 5xx gate could not check the marks written after the cutoff in ${REGION} revision ${REVISION} after ${SINCE}; failing closed"
        return 1
      fi
      if [ "${status}" -eq 0 ] && [ "${waiting}" != "0" ]; then
        # A mark written after the cutoff may be a later request's whose own log
        # has not arrived yet. Pass only once each excused request has a mark that
        # an earlier read returned too.
        if [ "${confirmations}" -gt "${LINE_RETRIES}" ]; then
          echo "${report}"
          echo "billing-path 5xx gate: the marks written after the cutoff kept changing in ${REGION} revision ${REVISION} after ${SINCE}; failing closed"
          return 1
        fi
        confirmations=$((confirmations + 1))
        sleep "${LINE_RETRY_SECONDS}"
        continue
      fi
    fi
    if [ "${status}" -eq 0 ]; then
      echo "${report}"
      return 0
    fi
    if [ "${status}" -eq 3 ]; then
      echo "${report}"
      case "${report}" in
        *"heartbeat owner-retry 503s:"*)
          echo "billing-path 5xx detected in ${REGION} revision ${REVISION} after ${SINCE}: more heartbeat owner-retry 503s than one region's rollout may excuse (TR_BILLING_5XX_HEARTBEAT_RETRY_ALLOWANCE)"
          ;;
      esac
      case "${report}" in
        *"settle frontdoor-failed 503s:"*)
          echo "billing-path 5xx detected in ${REGION} revision ${REVISION} after ${SINCE}: more settle frontdoor-failed 503s than one region's rollout may excuse (TR_BILLING_5XX_SETTLE_UNAVAILABLE_ALLOWANCE)"
          ;;
      esac
      return 1
    fi
    if [ "${status}" -ne 1 ]; then
      echo "${report}"
      echo "billing-path 5xx gate could not evaluate ${REGION} revision ${REVISION} after ${SINCE} (helper exit ${status}; 2 is an unreadable log read or setting); failing closed"
      return 1
    fi
    if [ "${attempt}" -ge "${LINE_RETRIES}" ]; then
      echo "${report}"
      echo "billing-path 5xx detected in ${REGION} revision ${REVISION} after ${SINCE}: authorize 503 not paired with a lease-headroom, rebalance-busy, strict-budget-busy or headroom-raced line, or heartbeat 503 not paired with an owner-retry line, or settle 503 not paired with a frontdoor-failed line"
      return 1
    fi
    attempt=$((attempt + 1))
    # The line and the request log are separate streams; give the line time to
    # be ingested before calling its 503 a real failure.
    sleep "${LINE_RETRY_SECONDS}"
  done
}

if ! check_candidate_designed_503s; then
  exit 1
fi
if ! check_edge_billing_5xx; then
  exit 1
fi
if [ "${EDGE_SAW_ENTRIES}" -ne 0 ]; then
  # New load balancer evidence came in; re-read the candidate revision's
  # failures and designed 503s so a late candidate failure cannot pass, then
  # pair edge entries again over the final union of every Cloud Run read.
  if ! check_candidate_immediate_5xx; then
    exit 1
  fi
  if ! check_candidate_designed_503s; then
    exit 1
  fi
  if ! recheck_edge_billing_5xx; then
    exit 1
  fi
fi
if [ "${CANDIDATE_503_COUNT}" -eq 0 ]; then
  echo "billing-path 5xx gate passed for ${REGION} revision ${REVISION}"
else
  echo "billing-path 5xx gate passed for ${REGION} revision ${REVISION} (authorize 503s all lease headroom, rebalance busy, strict budget busy or headroom raced; heartbeat 503s all owner retry; settle 503s all frontdoor failed)"
fi
exit 0
