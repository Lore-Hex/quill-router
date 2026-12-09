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
# The request log records only status and URL, so each such 503 must be
# paired, by trace, with the line the app writes for it,
# billing.lease_headroom_unavailable, billing.credit_rebalance_busy,
# billing.strict_budget_busy or billing.credit_headroom_raced
# (billing_5xx_lease_headroom.py).
#
# One heartbeat 503 is excused the same way: a leased stream's heartbeat
# whose fast-path front door answered `retry` to the send and to its resend,
# because the lease's owner did not take it (unreached, past its cutoff, or
# its record not acknowledged within the owner wait). That is the fast
# path's state, not the candidate's, and the enclave retries it; on
# 2026-12-05 one rolled a healthy revision back. It is paired, by trace,
# with billing.heartbeat_owner_retry, and only with that line, and at most
# TR_BILLING_5XX_HEARTBEAT_RETRY_ALLOWANCE (3) are excused per call of this
# gate: one region's candidate revision since its rollout there began. The
# other heartbeat 503s (no front door client, no front door answering, a
# budget too short for the resend, a basis that failed, the kill switch)
# are unmarked and count.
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
set -euo pipefail

REGION="${1:?usage: assert_no_billing_5xx.sh REGION SINCE_TIMESTAMP REVISION}"
SINCE="${2:?usage: assert_no_billing_5xx.sh REGION SINCE_TIMESTAMP REVISION}"
REVISION="${3:?usage: assert_no_billing_5xx.sh REGION SINCE_TIMESTAMP REVISION}"
PROJECT_ID="${PROJECT_ID:-quill-cloud-proxy}"
SERVICE="${SERVICE:-trusted-router}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# At this many authorize 503s (or lines) the read may be truncated; the gate
# then fails rather than pass on a partial pairing.
LEASE_503_LIMIT="${TR_BILLING_5XX_LEASE_503_LIMIT:-2000}"
LINE_RETRIES="${TR_BILLING_5XX_LINE_RETRIES:-3}"
LINE_RETRY_SECONDS="${TR_BILLING_5XX_LINE_RETRY_SECONDS:-15}"
# A count that is not a whole number would make the retry test below an
# error, which `if` reads as false, and the loop would retry until the job's
# timeout. Refuse it at once instead.
case "${LINE_RETRIES}" in
  '' | *[!0-9]*)
    echo "billing-path 5xx gate: TR_BILLING_5XX_LINE_RETRIES must be a whole number; failing closed" >&2
    exit 1
    ;;
esac

if [ "${TR_BILLING_5XX_GATE_SKIP:-false}" = "true" ]; then
  echo "hotfix mode: skipping historical billing-path 5xx gate for ${REGION}"
  exit 0
fi

# Give request logs time to become queryable before deciding the rollout is clean.
sleep "${TR_BILLING_5XX_LOG_GRACE_SECONDS:-20}"

revision_scope="resource.type=\"cloud_run_revision\"
resource.labels.service_name=\"${SERVICE}\"
resource.labels.location=\"${REGION}\"
resource.labels.revision_name=\"${REVISION}\"
timestamp>=\"${SINCE}\""
# The request-log shapes of the designed 503s: authorize (four marks) and
# heartbeat (one). Only these are set aside below, and each is set aside
# only when paired with its mark. The alert (gateway-alerts/billing-5xx.yaml)
# sets aside the same authorize shape; it does not read heartbeats.
lease_503_shape='httpRequest.status=503
httpRequest.requestUrl=~"/internal/gateway/(authorize|heartbeat)([?].*)?$"'

query="${revision_scope}
httpRequest.status>=500
httpRequest.requestUrl:\"/internal/gateway/\"
NOT (httpRequest.status=503 AND httpRequest.requestUrl=~\"/internal/gateway/authorize([?].*)?$\")
NOT (httpRequest.status=503 AND httpRequest.requestUrl=~\"/internal/gateway/heartbeat([?].*)?$\")
NOT (httpRequest.status=503 AND httpRequest.requestUrl=~\"^https?://[^/?]+(/v1)?/internal/gateway/auction/\")"

failure="$(gcloud logging read "${query}" \
  --project="${PROJECT_ID}" \
  --limit=1 \
  --order=desc \
  --format='value(timestamp,httpRequest.requestUrl,httpRequest.status,httpRequest.latency)')"

if [ -n "${failure}" ]; then
  echo "billing-path 5xx detected in ${REGION} revision ${REVISION} after ${SINCE}: ${failure}"
  exit 1
fi

work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT

gcloud logging read "${revision_scope}
${lease_503_shape}" \
  --project="${PROJECT_ID}" \
  --limit="${LEASE_503_LIMIT}" \
  --order=desc \
  --format='json(timestamp,trace,httpRequest.requestUrl,httpRequest.status)' >"${work}/requests.json"

count="$(python3 -c 'import json,sys; t=open(sys.argv[1]).read().strip(); print(len(json.loads(t)) if t else 0)' "${work}/requests.json")"
if [ "${count}" -eq 0 ]; then
  echo "billing-path 5xx gate passed for ${REGION} revision ${REVISION}"
  exit 0
fi
if [ "${count}" -ge "${LEASE_503_LIMIT}" ]; then
  echo "billing-path 5xx gate: ${count} authorize and heartbeat 503s in ${REGION} revision ${REVISION} after ${SINCE} reach the read limit; cannot pair them all"
  exit 1
fi

# Any of the app's five lines. The parentheses keep the ORs inside this one
# term.
line_query="${revision_scope}
(textPayload:\"INFO trusted_router.routes.internal.gateway billing.lease_headroom_unavailable \" OR textPayload:\"INFO trusted_router.routes.internal.gateway billing.credit_rebalance_busy \" OR textPayload:\"INFO trusted_router.routes.internal.gateway billing.strict_budget_busy \" OR textPayload:\"INFO trusted_router.routes.internal.gateway billing.credit_headroom_raced \" OR textPayload:\"INFO trusted_router.routes.internal.gateway billing.heartbeat_owner_retry \")"

attempt=0
while :; do
  gcloud logging read "${line_query}" \
    --project="${PROJECT_ID}" \
    --limit="$((LEASE_503_LIMIT * 2))" \
    --order=desc \
    --format='json(timestamp,textPayload)' >"${work}/lines.json"
  set +e
  report="$(python3 "${SCRIPT_DIR}/billing_5xx_lease_headroom.py" "${work}/requests.json" "${work}/lines.json")"
  status=$?
  set -e
  if [ "${status}" -eq 0 ]; then
    echo "${report}"
    echo "billing-path 5xx gate passed for ${REGION} revision ${REVISION} (authorize 503s all lease headroom, rebalance busy, strict budget busy or headroom raced; heartbeat 503s all owner retry)"
    exit 0
  fi
  if [ "${status}" -eq 3 ]; then
    echo "${report}"
    echo "billing-path 5xx detected in ${REGION} revision ${REVISION} after ${SINCE}: more heartbeat owner-retry 503s than one region's rollout may excuse (TR_BILLING_5XX_HEARTBEAT_RETRY_ALLOWANCE)"
    exit 1
  fi
  if [ "${status}" -ne 1 ]; then
    echo "${report}"
    echo "billing-path 5xx gate could not evaluate ${REGION} revision ${REVISION} after ${SINCE} (helper exit ${status}; 2 is an unreadable log read or setting); failing closed"
    exit 1
  fi
  if [ "${attempt}" -ge "${LINE_RETRIES}" ]; then
    echo "${report}"
    echo "billing-path 5xx detected in ${REGION} revision ${REVISION} after ${SINCE}: authorize 503 not paired with a lease-headroom, rebalance-busy, strict-budget-busy or headroom-raced line, or heartbeat 503 not paired with an owner-retry line"
    exit 1
  fi
  attempt=$((attempt + 1))
  # The line and the request log are separate streams; give the line time to
  # be ingested before calling its 503 a real failure.
  sleep "${LINE_RETRY_SECONDS}"
done
