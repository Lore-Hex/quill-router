# shellcheck shell=bash
# Cloud Run active-revision helpers, sourced by _lib.sh.
#
# Intentionally free of top-level cloud calls so tests/shell/test_active_revision.sh
# can source this file standalone with a stubbed `gc`. Every function below
# runs only when called and expects the sourcing script to define `log` and
# `SERVICE`. The gcloud wrapper below is the same one _lib.sh defines: the
# schema-source scanner requires a reviewed library to carry it, and the shell
# contract test redefines it as a stub after sourcing.

gc() { gcloud --project "$PROJECT_ID" "$@"; }

# Resolve the mutable image tag once so every region deploys the same
# immutable artifact even if the tag moves mid-rollout.
resolve_image_digest() {
  local digest
  digest="$(gc artifacts docker images describe "$IMAGE" --format='value(image_summary.digest)')" || return 1
  if ! [[ "$digest" =~ ^sha256:[a-f0-9]{64}$ ]]; then
    log "refusing deploy: selected image has no immutable digest"
    return 1
  fi
  local repository="${IMAGE%%@*}"
  # Strip a tag only from the final path component (registry ports are valid).
  local basename="${repository##*/}"
  IMAGE="${repository%/*}/${basename%%:*}@${digest}"
}

# Exact-service-absent detection for the active-revision resolver below. Only
# the describe command saying that this exact service is absent means "fresh
# environment". A missing revision, denied read, expired login, or any other
# error must not be converted into feature defaults.
_exact_service_not_found() {
  local message="$1"
  local line
  while IFS= read -r line; do
    if [[ "$line" == "ERROR: (gcloud.run.services.describe) NOT_FOUND: Service [${SERVICE}]"* ]] ||
       [[ "$line" == "ERROR: (gcloud.run.services.describe) NOT_FOUND: Service '${SERVICE}'"* ]] ||
       [[ "$line" == "ERROR: (gcloud.run.services.describe) Service [${SERVICE}] could not be found." ]]; then
      return 0
    fi
  done <<<"$message"
  return 1
}

# Describe the one revision of $SERVICE that receives 100% of traffic in a
# region. Returns 3 for a fresh environment when the caller allows it, 1 on
# any other read failure. Deliberately never latestCreatedRevisionName,
# latestReadyRevisionName, or the service template: after a rollback those
# all point at the rejected candidate while 100% traffic serves the safe
# predecessor.
active_revision_json() {
  local region="$1"
  local allow_fresh_environment="${2:-false}"
  local service_json
  local status=0

  service_json="$(
    gc run services describe "$SERVICE" \
      --region="$region" \
      --format=json 2>&1
  )" || status=$?
  if [ "$status" -ne 0 ]; then
    if [ "$allow_fresh_environment" = "true" ] &&
       _exact_service_not_found "$service_json"; then
      return 3
    fi
    log "refusing rollout: cannot read service ${SERVICE} in ${region}: ${service_json}"
    return 1
  fi

  local active_revision
  if ! active_revision="$(python3 -c '
import json
import sys

service = json.load(sys.stdin)
traffic = [
    item
    for item in service.get("status", {}).get("traffic", [])
    if int(item.get("percent") or 0) > 0
]
if len(traffic) != 1 or int(traffic[0].get("percent") or 0) != 100:
    raise SystemExit("expected exactly one 100%-traffic revision")
revision = traffic[0].get("revisionName")
if not isinstance(revision, str) or not revision:
    raise SystemExit("100%-traffic entry has no revisionName")
print(revision)
' <<<"$service_json")"; then
    log "refusing rollout: ${SERVICE} in ${region} has ambiguous active traffic"
    return 1
  fi

  local revision_json
  status=0
  revision_json="$(
    gc run revisions describe "$active_revision" \
      --region="$region" \
      --format=json 2>&1
  )" || status=$?
  if [ "$status" -ne 0 ]; then
    log "refusing rollout: cannot read active revision ${active_revision} in ${region}: ${revision_json}"
    return 1
  fi
  printf '%s\n' "$revision_json"
}

# Read one plain (non-secret) environment value from a revision description.
revision_env() {
  local revision_json="$1"
  local name="$2"
  local default_value="${3:-}"
  python3 -c '
import json
import sys

name = sys.argv[1]
default = sys.argv[2]
revision = json.load(sys.stdin)
matches = [
    item
    for item in revision.get("spec", {}).get("containers", [{}])[0].get("env", [])
    if item.get("name") == name
]
if len(matches) > 1:
    raise SystemExit(f"duplicate environment variable: {name}")
if not matches:
    print(default)
else:
    item = matches[0]
    if "valueFrom" in item:
        raise SystemExit(f"environment variable is not a plain value: {name}")
    value = item.get("value", "")
    if not isinstance(value, str):
        raise SystemExit(f"environment variable is not a plain value: {name}")
    print(value)
' "$name" "$default_value" <<<"$revision_json"
}

# Operator and inbox addresses (TR_OPERATOR_IDENTITIES and the like) stay out
# of this public repository and out of public workflow logs. Like other sticky
# operator values, an explicit value wins; otherwise the value on the revision
# serving 100% of primary traffic carries forward. A manual or break-glass
# rollout therefore needs no GitHub access. Prints the value; on failure names
# the variable, never a value.
sticky_address_env() {
  local name="$1"
  local revision_json="$2"
  local value="${!name:-}"
  if [ -z "${value//[[:space:]]/}" ] && [ -n "$revision_json" ]; then
    value="$(revision_env "$revision_json" "$name" "")" || return 1
  fi
  if [ -z "${value//[[:space:]]/}" ]; then
    echo "refusing rollout: ${name} is not set and the serving primary revision has none; export it for this run" >&2
    return 1
  fi
  # gcloud's env-var list is joined with "|" (^|^), so a "|" would split the
  # value into another variable; a line break cannot pass either.
  case "$value" in
    *'|'* | *$'\n'* | *$'\r'*)
      echo "refusing rollout: ${name} contains a character the deploy cannot pass (| or a line break)" >&2
      return 1
      ;;
  esac
  if [ -z "${value//[[:space:],]/}" ]; then
    echo "refusing rollout: ${name} lists no address" >&2
    return 1
  fi
  printf '%s\n' "$value"
}

DEPLOY_ADDRESS_NAMES=(TR_OPERATOR_IDENTITIES TR_RETIREMENT_NOTICES_PREVIEW_EMAIL TR_PARTNER_INQUIRY_EMAIL)

# Resolve every deploy address the way the rollout will, before the deploy
# mutex is taken, so a release that cannot resolve one stops with nothing
# reserved. Reads the primary revision only when an address is not exported.
# The rollout's own read under the mutex stays authoritative.
deploy_address_preflight() {
  local name revision_json="" status=0 need_read=0
  for name in "${DEPLOY_ADDRESS_NAMES[@]}"; do
    local value="${!name:-}"
    if [ -z "${value//[[:space:]]/}" ]; then
      need_read=1
    fi
  done
  if [ "$need_read" -eq 1 ]; then
    revision_json="$(active_revision_json "$TR_PRIMARY_REGION" true)" || status=$?
    if [ "$status" -eq 3 ]; then
      revision_json=""
    elif [ "$status" -ne 0 ]; then
      return "$status"
    fi
  fi
  for name in "${DEPLOY_ADDRESS_NAMES[@]}"; do
    sticky_address_env "$name" "$revision_json" >/dev/null || return 1
  done
}

# Print a text with every deploy address replaced by [redacted]: each
# variable's whole value and each comma-separated entry on its own, longest
# first. For gcloud output about to be shown, whose error text can repeat a
# refused --set-env-vars argument in a public workflow log.
deploy_address_redact_text() {
  local text="${1-}"
  local -a needles=()
  local name value remaining entry
  for name in "${DEPLOY_ADDRESS_NAMES[@]}"; do
    value="${!name-}"
    if [ -z "${value//[[:space:]]/}" ]; then
      continue
    fi
    needles+=("$value")
    remaining="${value},"
    while [ -n "$remaining" ]; do
      entry="${remaining%%,*}"
      remaining="${remaining#*,}"
      entry="${entry#"${entry%%[![:space:]]*}"}"
      entry="${entry%"${entry##*[![:space:]]}"}"
      if [ -n "$entry" ]; then
        needles+=("$entry")
      fi
    done
  done
  if [ "${#needles[@]}" -gt 0 ]; then
    while IFS= read -r entry; do
      if [ -n "$entry" ]; then
        text="${text//"$entry"/[redacted]}"
      fi
    done < <(
      for entry in "${needles[@]}"; do
        printf '%d\t%s\n' "${#entry}" "$entry"
      done | sort -rn -k1,1 | cut -f2-
    )
  fi
  printf '%s' "$text"
}

# gcloud, with its standard error shown only after the deploy addresses are
# replaced (deploy_address_redact_text).
gc_address_redacted() {
  local err_file status=0
  err_file="$(mktemp)"
  gc "$@" 2>"$err_file" || status=$?
  if [ -s "$err_file" ]; then
    printf '%s\n' "$(deploy_address_redact_text "$(cat "$err_file")")" >&2
  fi
  rm -f "$err_file"
  return "$status"
}
