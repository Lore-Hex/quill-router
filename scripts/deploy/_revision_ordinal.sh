# shellcheck shell=bash
# Order trusted-router Cloud Run revisions by configuration generation, the
# number Cloud Run assigns to every revision in creation order.
#
# An auto-named revision carries it in its name (trusted-router-02069-m7x).
# A revision created with --revision-suffix does not (an operator flip such as
# trusted-router-turnstile-enforce-20261203210646), and parsing only the name
# failed a production deploy on 2026-12-03 and left its lease blocked. Cloud
# Run labels every revision with its generation, so fall back to that label.
#
# usage: revision_ordinal <revision> <region>   (needs PROJECT_ID)
revision_ordinal() {
  local revision="$1"
  local region="${2:-}"
  local generation="" read_status=0
  if [[ "$revision" =~ ^trusted-router-([0-9]{5})-[a-z0-9]+$ ]]; then
    printf '%s\n' "$((10#${BASH_REMATCH[1]}))"
    return 0
  fi
  export CLOUDSDK_CORE_LOG_HTTP=false
  # _bounded_gcloud.sh puts a time limit in front of it.
  if [ -z "${GCLOUD_READ+set}" ]; then GCLOUD_READ=(gcloud); fi
  if [ -n "$region" ] && [ -n "$revision" ]; then
    generation="$("${GCLOUD_READ[@]}" run revisions describe "$revision" \
      --region="$region" --project="${PROJECT_ID:?PROJECT_ID is required}" \
      --format='value(metadata.labels."serving.knative.dev/configurationGeneration")' 2>/dev/null)" \
      || {
        read_status=$?
        echo "ERROR: cannot read revision ${revision} in ${region} (exit ${read_status})" >&2
        generation=""
      }
  fi
  if [[ ! "$generation" =~ ^[0-9]{1,9}$ ]]; then
    echo "::error::cannot parse Cloud Run revision ordinal from ${revision}" >&2
    return 1
  fi
  printf '%s\n' "$((10#${generation}))"
}
