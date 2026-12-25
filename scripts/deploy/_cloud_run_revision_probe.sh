# shellcheck shell=bash
# Shared Cloud Run revision-tag helpers. Callers own traps and probe policy.
export CLOUDSDK_CORE_LOG_HTTP=false
# _bounded_gcloud.sh puts a time limit in front of these.
if [ -z "${GCLOUD_READ+set}" ]; then GCLOUD_READ=(gcloud); fi
if [ -z "${GCLOUD_CHANGE+set}" ]; then GCLOUD_CHANGE=(gcloud); fi

if ! declare -F redact_addresses >/dev/null 2>&1; then
  _tr_probe_had_helpers_only="${TR_LIB_HELPERS_ONLY+1}"
  _tr_probe_prev_helpers_only="${TR_LIB_HELPERS_ONLY-}"
  TR_LIB_HELPERS_ONLY=1
  # shellcheck source=scripts/deploy/_lib.sh
  source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_lib.sh"
  if [ -n "$_tr_probe_had_helpers_only" ]; then
    TR_LIB_HELPERS_ONLY="$_tr_probe_prev_helpers_only"
  else
    unset TR_LIB_HELPERS_ONLY
  fi
fi

cloud_run_probe_tag_revision() {
  local service="$1"
  local region="$2"
  local project="$3"
  local tag="$4"
  local document status=0

  document="$("${GCLOUD_READ[@]}" run services describe "$service" \
    --region="$region" \
    --project="$project" \
    --format=json 2>/dev/null)" || status=$?
  if [ "$status" -ne 0 ]; then
    echo "ERROR: cannot read service ${service} in ${region} (exit ${status})" >&2
    return 1
  fi
  printf '%s' "$document" | python3 -c '
import json, sys
tag = sys.argv[1]
try:
    document = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)
matches = [
    entry
    for entry in document.get("status", {}).get("traffic", [])
    if entry.get("tag") == tag
]
if len(matches) > 1:
    raise SystemExit(f"probe tag {tag!r} resolves to more than one traffic entry")
if matches:
    revision = matches[0].get("revisionName")
    if not revision:
        raise SystemExit(f"probe tag {tag!r} has an empty revisionName")
    print(revision)
' "$tag"
}

cloud_run_probe_tag_reconcile() {
  local service="$1"
  local region="$2"
  local project="$3"
  local tag="$4"
  local revision="$5"
  local resolved

  redact_addresses -- "${GCLOUD_CHANGE[@]}" run services update-traffic "$service" \
    --region="$region" \
    --project="$project" \
    --update-tags="${tag}=${revision}" \
    --quiet || return 1
  resolved="$(cloud_run_probe_tag_revision \
    "$service" "$region" "$project" "$tag")" || return 1
  if [ "$resolved" != "$revision" ]; then
    echo "ERROR: probe tag ${tag} resolves to ${resolved:-<nothing>}, expected ${revision}" >&2
    return 1
  fi
}

cloud_run_probe_tag_remove() {
  local service="$1"
  local region="$2"
  local project="$3"
  local tag="$4"
  local attempts="${TR_PROBE_TAG_REMOVE_ATTEMPTS:-3}"
  local retry_seconds="${TR_PROBE_TAG_REMOVE_RETRY_SECONDS:-2}"
  local attempt=1
  local resolved
  case "$attempts" in
    ''|*[!0-9]*|0)
      echo "ERROR: TR_PROBE_TAG_REMOVE_ATTEMPTS must be a positive integer" >&2
      return 1
      ;;
  esac
  while [ "$attempt" -le "$attempts" ]; do
    if redact_addresses -- "${GCLOUD_CHANGE[@]}" run services update-traffic "$service" \
        --region="$region" \
        --project="$project" \
        --remove-tags="$tag" \
        --quiet; then
      if resolved="$(cloud_run_probe_tag_revision \
          "$service" "$region" "$project" "$tag")"; then
        if [ -z "$resolved" ]; then
          return 0
        fi
        echo "WARNING: probe tag ${tag} still resolves to ${resolved} after removal attempt ${attempt}/${attempts}" >&2
      else
        echo "WARNING: could not verify probe tag ${tag} removal in ${region} on attempt ${attempt}/${attempts}" >&2
      fi
    else
      echo "WARNING: could not remove probe tag ${tag} in ${region} on attempt ${attempt}/${attempts}" >&2
    fi
    if [ "$attempt" -lt "$attempts" ]; then
      sleep "$retry_seconds"
    fi
    attempt=$((attempt + 1))
  done
  echo "CRITICAL: probe tag ${tag} may still be addressable. Run exactly: gcloud run services update-traffic ${service} --region=${region} --project=${project} --remove-tags=${tag} --quiet" >&2
  return 1
}

cloud_run_probe_tagged_base_url() {
  local service="$1"
  local region="$2"
  local project="$3"
  local tag="$4"
  local revision="$5"
  local resolved
  local service_url

  resolved="$(cloud_run_probe_tag_revision \
    "$service" "$region" "$project" "$tag")" || return 1
  [ "$resolved" = "$revision" ] || {
    echo "ERROR: probe tag ${tag} resolves to ${resolved:-<nothing>}, expected ${revision}" >&2
    return 1
  }
  local status=0
  service_url="$("${GCLOUD_READ[@]}" run services describe "$service" \
    --region="$region" \
    --project="$project" \
    --format='value(status.url)' 2>/dev/null)" || status=$?
  if [ "$status" -ne 0 ]; then
    echo "ERROR: cannot read service ${service} in ${region} (exit ${status})" >&2
    return 1
  fi
  case "$service_url" in
    https://*.run.app)
      printf 'https://%s---%s\n' "$tag" "${service_url#https://}"
      ;;
    *) return 1 ;;
  esac
}

cloud_run_service_ingress() {
  local service="$1"
  local region="$2"
  local project="$3"
  local document status=0

  document="$("${GCLOUD_READ[@]}" run services describe "$service" \
    --region="$region" \
    --project="$project" \
    --format=json 2>/dev/null)" || status=$?
  if [ "$status" -ne 0 ]; then
    echo "ERROR: cannot read service ${service} in ${region} (exit ${status})" >&2
    return 1
  fi
  printf '%s' "$document" | python3 -c '
import json, sys
try:
    document = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)
ingress = (
    document.get("metadata", {})
    .get("annotations", {})
    .get("run.googleapis.com/ingress")
)
if ingress is None:
    ingress = "all"
if ingress not in {"all", "internal", "internal-and-cloud-load-balancing"}:
    raise SystemExit(1)
print(ingress)
'
}

cloud_run_revision_capacity_ready() {
  local service="$1"
  local region="$2"
  local project="$3"
  local revision="$4"
  local minimum="$5"
  local document status=0

  document="$("${GCLOUD_READ[@]}" run revisions describe "$revision" \
    --region="$region" \
    --project="$project" \
    --format=json 2>/dev/null)" || status=$?
  if [ "$status" -ne 0 ]; then
    echo "ERROR: cannot read revision ${revision} in ${region} (exit ${status})" >&2
    return 1
  fi
  printf '%s' "$document" | python3 -c '
import json, sys
revision, minimum_text = sys.argv[1:3]
try:
    document = json.load(sys.stdin)
    minimum = int(minimum_text)
except Exception:
    raise SystemExit(1)
if document.get("metadata", {}).get("name") not in {None, revision}:
    raise SystemExit(1)
conditions = {
    item.get("type"): str(item.get("status", "")).casefold()
    for item in document.get("status", {}).get("conditions", [])
}
if conditions.get("Ready") != "true":
    raise SystemExit(1)
if minimum > 0 and conditions.get("MinInstancesProvisioned") != "true":
    raise SystemExit(1)
desired = document.get("status", {}).get("desiredReplicas")
if minimum > 0 and (not isinstance(desired, int) or desired < minimum):
    raise SystemExit(1)
' "$revision" "$minimum"
}
