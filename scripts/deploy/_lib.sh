# shellcheck shell=bash
# Shared config + helpers for the deploy-gcp phase scripts. Sourced from
# scripts/deploy-gcp.sh (the orchestrator) and each phase under
# scripts/deploy/. Each phase script can also be run standalone for
# partial deploys (`scripts/deploy/rollout.sh` to redeploy without
# re-pushing secrets, etc.).

# Replace email-shaped addresses with [address], keeping *.gserviceaccount.com
# service accounts readable. Buffers output before printing and prints only a
# fixed line if the filter fails. With no arguments, filters stdin to stdout.
# With -- <cmd...> filters both stdout and stderr; with --stderr <cmd...>
# leaves stdout unchanged and filters stderr.
redact_addresses() {
  if [ "${1-}" = "--" ] || [ "${1-}" = "--stderr" ]; then
    local mode="$1"
    shift
    # Expand the repo's gc/gc_router_revision shell functions before applying
    # redirections so bash forks and redirects only the external gcloud child,
    # keeping the parent shell's stderr intact if a signal trap fires mid-call.
    if [ "${1-}" = "gc" ]; then
      shift
      set -- gcloud --project "$PROJECT_ID" "$@"
    elif [ "${1-}" = "gc_router_revision" ]; then
      shift
      if [[ "$(declare -f gc_router_revision 2>/dev/null)" == *"--execution-environment gen2"* ]]; then
        set -- gcloud --project "$PROJECT_ID" "$@" --execution-environment gen2
      else
        set -- gcloud --project "$PROJECT_ID" "$@"
      fi
    fi
    local err_file="" out_file="" status=0 filter_status=0
    if ! err_file="$(mktemp "${TMPDIR:-/tmp}/tr-redact-err.XXXXXX" 2>/dev/null)"; then
      printf '%s\n' "[output suppressed: address filter failed]" >&2
      return 1
    fi
    if [ "$mode" = "--" ]; then
      if ! out_file="$(mktemp "${TMPDIR:-/tmp}/tr-redact-out.XXXXXX" 2>/dev/null)"; then
        rm -f "$err_file"
        printf '%s\n' "[output suppressed: address filter failed]" >&2
        return 1
      fi
      "$@" >"$out_file" 2>"$err_file" || status=$?
      if [ -s "$out_file" ]; then
        redact_addresses <"$out_file" || filter_status=1
      fi
      rm -f "$out_file"
    else
      "$@" 2>"$err_file" || status=$?
    fi
    if [ -s "$err_file" ]; then
      redact_addresses <"$err_file" >&2 || filter_status=1
    fi
    rm -f "$err_file"
    if [ "$status" -ne 0 ]; then
      return "$status"
    fi
    return "$filter_status"
  fi
  local filtered=""
  if ! filtered="$(
    python3 -c '
import re, string, sys
# Each run of characters an address can hold is read once, so a long token
# costs linear time, and a run holding any address is masked whole: the part
# before @ may contain = / | and quotes, so it cannot be told from a prefix.
run = re.compile(r"[^\s()<>\[\]\\,;:\x22]+")
address = re.compile(r"[^@]@[\w-]+\.[\w-]")
service = re.compile(r"[^@]+@[\w.-]+\.gserviceaccount\.com(?:/[^@]*)?", re.I)
def mask(match):
    text = match.group(0)
    if not address.search(text):
        return text
    body = text.lstrip("\x27\x60")
    core = body.rstrip(string.punctuation)
    if service.fullmatch(core):
        return text
    return text[: len(text) - len(body)] + "[address]" + body[len(core) :]
data = sys.stdin.buffer.read().decode("utf-8", "replace")
for line in data.splitlines(True):
    sys.stdout.write((run.sub(mask, line) if "@" in line else line).replace("\0", "\ufffd"))
sys.stdout.write("\n__TR_REDACT_EOF__")
' 2>/dev/null
  )" || [[ "$filtered" != *$'\n__TR_REDACT_EOF__' ]]; then
    printf '%s\n' "[output suppressed: address filter failed]"
    return 1
  fi
  printf '%s' "${filtered%$'\n__TR_REDACT_EOF__'}"
}

if [ "${TR_LIB_HELPERS_ONLY:-0}" = "1" ]; then
  return 0
fi

set -euo pipefail

PROJECT_ID="${PROJECT_ID:-quill-cloud-proxy}"
REGION="${REGION:-us-central1}"
# Attested gateway regions. Only enumerate regions where a real
# attested-gateway VM is deployed: each entry shows up in /v1/regions, which
# the SDK's region= shortcut resolves against, and becomes a synthetic probe
# target. Adding a region without a backing gateway VM gives callers a
# TLS-broken `api-<region>.quillrouter.com` and weakens the trust story.
#
# An entry here does NOT imply a Cloud Run region. Nothing deploys Cloud Run
# from this list; deploy targets come from TR_CONTROL_PLANE_REGIONS below. A
# gateway-only region (us-west1; ENCLAVE_REGIONS_WITHOUT_LOCAL_CONTROL_PLANE in
# enclave_regions.py) reaches the control plane through the global load
# balancer, which sends it to the nearest control-plane region.
TR_REGIONS="${TR_REGIONS:-$(python3 "$(dirname "${BASH_SOURCE[0]}")/../../src/trusted_router/enclave_regions.py")}"
TR_PRIMARY_REGION="${TR_PRIMARY_REGION:-us-central1}"
# Cloud Run control-plane regions behind trustedrouter.com. Neither this list
# nor TR_REGIONS contains the other: the gateway billing failover region
# (southamerica-east1) stays warm without advertising a
# non-existent regional attested gateway hostname, and a gateway-only region
# (us-west1) has no Cloud Run service.
TR_CONTROL_PLANE_REGIONS="${TR_CONTROL_PLANE_REGIONS:-us-central1,us-east4,europe-west4,southamerica-east1}"
# Comma-separated subset of the control-plane regions that should run with
# always-on warm capacity: every attested gateway region that has a local
# control plane. Anything outside TR_WARM_REGIONS gets min_scale=0 unless the
# per-region map below says otherwise. A gateway-only region gets no entry in
# either list; an entry for a Cloud Run service that does not exist would be
# inert, and would read as warm capacity nobody is running.
TR_WARM_REGIONS="${TR_WARM_REGIONS:-us-central1,europe-west4,us-east4}"
# Service-level minimums stay allocated across staged revision traffic shifts.
# All three primary regions need burst headroom before autoscaling catches up.
# Europe exhausted its two warm instances during the 2026-09-27 billing burst;
# match the US service floor (128 request slots at concurrency 16).
# Keep concurrency and billing admission bounded, but prewarm capacity.
# São Paulo is the gateway billing failover: keep two instances even without
# a local attested enclave. gateway_edge.sh requires two warm failover instances (32 slots at concurrency 16).
TR_CLOUD_RUN_MIN_INSTANCES_BY_REGION="${TR_CLOUD_RUN_MIN_INSTANCES_BY_REGION:-us-central1=8,us-east4=8,europe-west4=8,southamerica-east1=2}"
# Billing handlers are small, synchronous Spanner operations dispatched to a
# worker thread. Measured 2026-11-20 at concurrency 8 over 7 days: worst-hour
# p99 memory 25% of 2 GiB and CPU 43% of one vCPU (us-central1), so 16 fits
# and autoscaling still adds instances under CPU pressure. Requests share the
# SDK's multiplexed session, so this does not need TR_SPANNER_POOL_SIZE to match.
TR_CLOUD_RUN_CONCURRENCY="${TR_CLOUD_RUN_CONCURRENCY:-16}"
# Autoscaling ceiling per revision for the main service. Cloud Run's default (100)
# was never a sizing decision; the async-settle §5 fleet budget projects Spanner
# load from the declared maximum router count (two revisions can overlap during a
# rollout, so the budget cap is twice this value). Observed 2026-10-09: 8 warm
# instances per primary region, 16 only while a rollout overlaps, and the measured
# admission-read CPU (SPANNER_SYS, 1.6 ms/exec) fits under the 45% Spanner alarm
# only up to a declared cap of 24 per region. 12 keeps 1.5x the warm floor
# (192 request slots at concurrency 16) for bursts.
TR_CLOUD_RUN_MAX_INSTANCES="${TR_CLOUD_RUN_MAX_INSTANCES:-12}"
TR_SPANNER_POOL_SIZE="${TR_SPANNER_POOL_SIZE:-8}"
# Cloud Run memory limit. 2Gi as of 2026-05-10.
#
# History of the bloat profile (RSS at idle, then under load):
#   pre-fix:   ~600-900 MB at concurrency=4 → OOM at 1Gi
#   post-fix:  ~150-250 MB at concurrency=2 → comfortable at 1Gi
#
# Where the bytes go (measured 2026-05-10 with tr_mem_profile2.py):
#   ~85 MB    google-cloud SDK imports (Spanner gRPC stubs, KMS,
#             protobuf descriptors) — unavoidable floor
#   ~50 MB    Spanner FixedSizePool(size=10) (SDK default) at first
#             use, ~5 MB per gRPC session × 10 sessions; production pins
#             eight sessions to match request concurrency without using 10
#   ~20 MB    FastAPI + Pydantic + Starlette + uvicorn
#   ~25 MB    create_app() route registration (244 routes worth of
#             Pydantic dataclass shape metadata + dependency graphs)
#   Billing calls are small metadata payloads and mostly wait on Spanner. The
#   browser proxy and public routes remain bounded by the 2 GiB container
#   limit and are covered by staged traffic checks.
#   ~10 MB    Sentry SDK breadcrumb + transport buffers
#
# Lazy-imported only when their first route is hit (not in startup):
#   eth_account (~13 MB)  — wallet OAuth route
#   boto3 (~3 MB)         — SES email send
#
# 2Gi is kept (not lowered to 1Gi) because the per-request peak under
# spiky bursts can still pin a single instance; the surplus is cheap.
TR_CLOUD_RUN_MEMORY="${TR_CLOUD_RUN_MEMORY:-2Gi}"
# The public service must only be reachable from the external Application Load
# Balancer or from an explicitly private Google path. Authentication is a
# separate control: public pages remain unauthenticated, but the run.app origin
# is not an Internet bypass around Cloud Armor.
TR_CLOUD_RUN_INGRESS="${TR_CLOUD_RUN_INGRESS:-internal-and-cloud-load-balancing}"
# The legacy combined service has trusted regional synthetic jobs that use its
# run.app URL through Private Google Access, so it keeps that URL by default.
# Split public/control/billing services override this independently and disable
# the URL when they have no trusted direct consumer.
TR_CLOUD_RUN_DISABLE_DEFAULT_URL="${TR_CLOUD_RUN_DISABLE_DEFAULT_URL:-0}"
# Service-level cost/saturation bulkhead. Split services set their own value;
# 20 per region is the safe intermediate ceiling for the legacy combined
# service. rollout.sh uses Cloud Run's mutable --max service cap, not the
# per-revision --max-instances setting, so staged traffic cannot double it.
TR_CLOUD_RUN_MAX_INSTANCES="${TR_CLOUD_RUN_MAX_INSTANCES:-20}"
SERVICE="${SERVICE:-trusted-router}"
REPO="${REPO:-trusted-router}"
IMAGE="${IMAGE:-${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/${SERVICE}:$(git rev-parse --short HEAD 2>/dev/null || echo local)}"
KEY_FILE="${TR_LOCAL_KEYS_FILE:-${HOME}/.quill_cloud_keys.private}"
SPANNER_INSTANCE_ID="${TR_SPANNER_INSTANCE_ID:-trusted-router-nam6}"
SPANNER_DATABASE_ID="${TR_SPANNER_DATABASE_ID:-trusted-router}"
SPANNER_CONFIG="${TR_SPANNER_CONFIG:-nam6}"
SPANNER_EDITION="${TR_SPANNER_EDITION:-ENTERPRISE_PLUS}"
# 600 since 2026-09-25: at 400 PU a single customer burst of ~15 requests/s
# sustained 25-34% high-priority CPU (60-second peaks to 47%) and opened the
# high-priority CPU policy; every request pays entity reads, finalize updates
# and outbox writes on Spanner.
SPANNER_PROCESSING_UNITS="${TR_SPANNER_PROCESSING_UNITS:-600}"
# Cloud Run active-revision and image-digest helpers. They live in a file with
# no top-level cloud calls so the shell contract test can source them alone.
_TR_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/_active_revision.sh
source "${_TR_LIB_DIR}/_active_revision.sh"

KMS_KEYRING_ID="${TR_KMS_KEYRING_ID:-trusted-router}"
BYOK_KMS_KEY_ID="${TR_BYOK_KMS_KEY_ID:-byok-envelope}"
BYOK_KMS_KEY_NAME="${TR_BYOK_KMS_KEY_NAME:-projects/${PROJECT_ID}/locations/${REGION}/keyRings/${KMS_KEYRING_ID}/cryptoKeys/${BYOK_KMS_KEY_ID}}"
GOOGLE_ADS_KMS_KEY_ID="${TR_GOOGLE_DATA_MANAGER_KMS_KEY_ID:-google-ads-click-envelope}"
GOOGLE_ADS_KMS_KEY_NAME="${TR_GOOGLE_DATA_MANAGER_KMS_KEY_NAME:-projects/${PROJECT_ID}/locations/${REGION}/keyRings/${KMS_KEYRING_ID}/cryptoKeys/${GOOGLE_ADS_KMS_KEY_ID}}"
TRUST_FILE="${TRUST_FILE:-/Users/jperla/claude/quill-cloud-proxy/trust-page/gcp-release.json}"
TRUST_FILE_URL="${TRUST_FILE_URL:-https://trust.trustedrouter.com/trust/gcp-release.json}"

log() { echo "[$(date +%H:%M:%S)] $*" >&2; }
gc() { gcloud --project "$PROJECT_ID" "$@"; }

# When the job behind synthetic/media_rotation.py starts (UTC): an image model has
# its turn in hours divisible by six, a speech or transcription model in hours
# divisible by four.
# shellcheck disable=SC2034 # used by the scripts that source this file
MEDIA_CHECK_SCHEDULE="17 0,4,6,8,12,16,18,20 * * *"

# Cloud Monitoring can take an update of an alert policy, answer success, and
# leave the policy switched off with its old condition and a validity error (on
# 2026-12-24 for a documentation text over its limit of 4,000 characters). So
# read the policy back: exactly one of that name, enabled and with no error.
# The first argument is the caller's gcloud function.
require_alert_policy_on() {
  local gcloud_function="$1" display_name="$2" state
  state="$("$gcloud_function" monitoring policies list \
    --filter="displayName=\"${display_name}\"" \
    --format='csv[no-heading](enabled,validity.code,validity.message)')" || return 1
  if [ "$state" != "True,," ]; then
    log "ERROR: \"${display_name}\" is not on after it was applied, or is there more than once (enabled, error code, error of each): ${state:-no such policy}. Apply the last text that worked, or leave one policy of that name."
    return 1
  fi
}

# Google case 77055262: first-generation sandboxes pause under host contention;
# gen2 runs a microVM. Pin every router revision to gen2 as recommended by Support.
# Gen2 requires >=512 MiB; router revisions use 2 GiB.
gc_router_revision() {
  gc "$@" --execution-environment gen2
}

PROJECT_NUMBER="$(gc projects describe "$PROJECT_ID" --format='value(projectNumber)')"
# Keep gcloud HTTP tracing off so Cloud Run service, revision, and job
# documents (including legacy plain-env values) are never printed to stderr.
# Placed after PROJECT_NUMBER because that lookup does not read Cloud Run and
# the Pool-armed rollout test checks the caller's setting on it.
export CLOUDSDK_CORE_LOG_HTTP=false
RUN_SERVICE_ACCOUNT="${RUN_SERVICE_ACCOUNT:-${PROJECT_NUMBER}-compute@developer.gserviceaccount.com}"
# The regional control-plane services run under a dedicated identity. Keep it
# separate from RUN_SERVICE_ACCOUNT, which still owns legacy jobs and
# synthetics, so KMS grants follow the identity that actually handles signup.
CONTROL_RUN_SERVICE_ACCOUNT="${TR_CONTROL_RUN_SERVICE_ACCOUNT:-trusted-router-control-run@${PROJECT_ID}.iam.gserviceaccount.com}"

read_key_file_var() {
  local env_name="$1"
  shift || true
  if [ ! -f "$KEY_FILE" ]; then
    return 0
  fi
  python3 - "$KEY_FILE" "$env_name" "$@" <<'PY'
from pathlib import Path
import sys
path = Path(sys.argv[1])
wanted = sys.argv[2:]
values = {}
for raw in path.read_text().splitlines():
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, value = line.split("=", 1)
    values[key.strip()] = value.strip().strip('"').strip("'")
for name in wanted:
    if values.get(name):
        print(values[name])
        break
PY
}

# Trust-tier arm identity (decision 76, runbook step 1). The Stripe account id
# is part of the trust marker primary key for the backfill job, the recurring
# reconciler and PR 2's MarkerRequirement: a byte difference makes the marker
# invisible forever, so every job reads the one pin below. Resolution order is
# the same as the other deploy pins: explicit env, the operator key file, then
# the deployed account itself (Secret Manager stripe key -> GET /v1/account;
# the key travels on curl's stdin config, never on a command line).
TR_TRUST_STRIPE_ACCOUNT_ID="${TR_TRUST_STRIPE_ACCOUNT_ID:-$(read_key_file_var TR_TRUST_STRIPE_ACCOUNT_ID STRIPE_ACCOUNT_ID)}"
TR_TRUST_STRIPE_SECRET_NAME="${TR_TRUST_STRIPE_SECRET_NAME:-trustedrouter-stripe-secret-key}"
# Trust jobs (reconciler + tier) are wired into every release but deploy only
# on explicit opt-in so a release never creates or re-images a production
# schedule by accident. Set TR_TRUST_JOBS_DEPLOY=1 to arm the wiring.
TR_TRUST_JOBS_DEPLOY="${TR_TRUST_JOBS_DEPLOY:-0}"

resolve_trust_stripe_account_id_from_deployed_account() {
  local key account_id
  key="$(gc secrets versions access latest --secret="$TR_TRUST_STRIPE_SECRET_NAME" 2>/dev/null || true)"
  [ -n "$key" ] || return 0
  account_id="$(
    printf 'header = "Authorization: Bearer %s"\n' "$key" \
      | curl --fail --silent --show-error --max-time 20 \
          --config - https://api.stripe.com/v1/account 2>/dev/null \
      | python3 -c 'import json,sys
try:
    body = json.load(sys.stdin)
except Exception:
    sys.exit(0)
account = body.get("id") if isinstance(body, dict) else None
if isinstance(account, str) and account.startswith("acct_"):
    print(account)' || true
  )"
  printf '%s' "$account_id"
}

# Fails closed: the trust jobs must never deploy with an empty account id,
# because the marker they write would be keyed under "" forever.
require_trust_stripe_account_id() {
  if [ -z "$TR_TRUST_STRIPE_ACCOUNT_ID" ]; then
    TR_TRUST_STRIPE_ACCOUNT_ID="$(resolve_trust_stripe_account_id_from_deployed_account)"
  fi
  case "$TR_TRUST_STRIPE_ACCOUNT_ID" in
    acct_*) ;;
    "")
      log "refusing trust job deploy: TR_TRUST_STRIPE_ACCOUNT_ID is empty and the deployed Stripe account could not be resolved"
      exit 1
      ;;
    *)
      log "refusing trust job deploy: TR_TRUST_STRIPE_ACCOUNT_ID must be a Stripe account id (acct_...), got '${TR_TRUST_STRIPE_ACCOUNT_ID}'"
      exit 1
      ;;
  esac
  export TR_TRUST_STRIPE_ACCOUNT_ID
}

ensure_secret_value() {
  local secret_name="$1"
  local value="$2"
  if ! gc secrets describe "$secret_name" >/dev/null 2>&1; then
    printf '%s' "$value" | gc secrets create "$secret_name" \
      --replication-policy=automatic \
      --data-file=-
  else
    local current
    current="$(gc secrets versions access latest --secret="$secret_name" 2>/dev/null || true)"
    if [ "$current" != "$value" ]; then
      printf '%s' "$value" | gc secrets versions add "$secret_name" --data-file=- >/dev/null
    fi
  fi
}

ensure_project_role() {
  local member="$1"
  local role="$2"
  local bound_roles=""
  if bound_roles="$(gc projects get-iam-policy "$PROJECT_ID" \
      --flatten='bindings[].members' \
      --filter="bindings.role=${role} AND bindings.members=${member}" \
      --format='value(bindings.role)' 2>/dev/null)"; then
    if grep -Fxq "$role" <<<"$bound_roles"; then
      return 0
    fi
  fi

  # Retry only etag conflicts. Retrying an authorization failure creates a
  # burst of misleading ERROR audit entries and cannot make the call succeed.
  local attempt=0
  local max_attempts=6
  local last_stderr=""
  while [ "$attempt" -lt "$max_attempts" ]; do
    if last_stderr="$(gc projects add-iam-policy-binding "$PROJECT_ID" \
        --member="$member" \
        --role="$role" \
        --quiet 2>&1 >/dev/null)"; then
      return 0
    fi
    attempt=$((attempt + 1))
    if echo "$last_stderr" | grep -qE 'PERMISSION_DENIED|setIamPolicy|Policy update access denied'; then
      break
    fi
    if [ "$attempt" -lt "$max_attempts" ]; then
      sleep "$attempt"
    fi
  done
  echo "ERROR: failed to bind ${role} to ${member} after ${attempt} attempt(s). Last stderr: ${last_stderr}" >&2
  return 1
}
