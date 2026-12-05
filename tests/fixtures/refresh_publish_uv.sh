#!/usr/bin/env bash
# Offline uv double for the publication step. Its one uv command is the
# reproduction of a failed snapshot CI run (scripts/pricing/quarantine.py
# reproduce), answered by the scenario's `reproduce`: "fails" (exit 0,
# reproduced), "passes" (exit 3, the default: a flake) or "error" (exit 1).
# Fail closed on anything else.
set -euo pipefail
source "${TMPDIR}/record-event.sh"
record_event uv "$@"

expected=(run python -m scripts.pricing.quarantine reproduce
          --repo "${GITHUB_REPOSITORY}" --ci-run)
if [ "$#" -ne 13 ] || [ "${*:1:8}" != "${expected[*]}" ] || [ "${10}" != --sha ] || \
   [ "${12}" != --out ]; then
  echo "Unexpected uv command: $*" >&2
  exit 1
fi
# The step reproduces only on exactly the tree the CI run tested.
if [ "$(git rev-parse HEAD)" != "${11}" ] || ! git diff --quiet HEAD --; then
  echo "reproduce ran on a tree other than ${11}" >&2
  exit 1
fi
case "$(jq -r '.reproduce // "passes"' "${TMPDIR}/scenario.json")" in
  fails) exit 0 ;;
  passes) exit 3 ;;
  *) echo "simulated reproduction error" >&2; exit 1 ;;
esac
