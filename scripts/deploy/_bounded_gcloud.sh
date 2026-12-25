# shellcheck shell=bash
# How a region's worker calls gcloud, which can hang (2026-12-18: two processes
# of one job did). A worker that hangs cannot go back with the other regions.
# Source this before _cloud_run_revision_probe.sh.
#
# A read normally answers in a few seconds.
GCLOUD_READ=(python3 "${SCRIPT_DIR}/with_deadline.py" 45 gcloud)
# A traffic change took up to 124 s in the releases of December 2026. One that
# is cut short may still have happened: the callers go back after it.
GCLOUD_CHANGE=(python3 "${SCRIPT_DIR}/with_deadline.py" 300 gcloud)
