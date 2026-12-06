#!/usr/bin/env bash
# Offline uv double for the publication step. Its one uv command is the
# reproduction of a failed snapshot CI run (scripts/pricing/quarantine.py
# reproduce), answered by the scenario's `reproduce`: "fails" (exit 0,
# reproduced), "passes" (exit 3, the default: a flake), "timeout" (exit 124,
# as timeout(1) reports a run it stopped) or "error" (exit 1).
# Fail closed on anything else.
set -euo pipefail
source "${TMPDIR}/record-event.sh"
record_event uv "$@"

expected=(run python -m scripts.pricing.quarantine reproduce
          --repo "${GITHUB_REPOSITORY}" --ci-run)
if [ "$#" -ne 11 ] || [ "${*:1:8}" != "${expected[*]}" ] || [ "${10}" != --sha ]; then
  echo "Unexpected uv command: $*" >&2
  exit 1
fi
# The step reproduces only on exactly the tree the CI run tested.
if [ "$(git rev-parse HEAD)" != "${11}" ] || ! git diff --quiet HEAD --; then
  echo "reproduce ran on a tree other than ${11}" >&2
  exit 1
fi
scenario="${TMPDIR}/scenario.json"
# A reproduction that takes time (the step charges it to its poll budget)
# moves the fake uptime clock (refresh_publish_clock.sh) on instead of
# sleeping, and the wall clock may step meanwhile (`wall_step` reproduce).
source "${TMPDIR}/clock.sh"
seconds=$(jq -r '.reproduce_seconds // 0' "${scenario}")
if [ "${seconds}" != 0 ]; then
  clock_add "${seconds}"
fi
wall_step_at reproduce
# A reproduction killed inside its control run leaves the published files
# (SHA's parent) in the tree and the index, as `git read-tree -u --reset`
# put them there.
if [ "$(jq -r '.reproduce_leaves_published // false' "${scenario}")" = true ]; then
  git read-tree -u --reset "${11}^"
fi
# A reproduction killed inside `git read-tree -u` of its control run, after
# it wrote the files only the published tree has (those SHA deletes) but
# before the index tracked them: they are left untracked.
if [ "$(jq -r '.reproduce_leaves_untracked // false' "${scenario}")" = true ]; then
  while IFS= read -r path; do
    git show "${11}^:${path}" > "${path}"
  done < <(git diff --no-renames --name-only --diff-filter=D "${11}^" "${11}")
fi
# A reproduction that left HEAD on another commit (SHA's parent), with a
# clean tree there.
if [ "$(jq -r '.reproduce_moves_head // false' "${scenario}")" = true ]; then
  git checkout -q --detach "${11}^"
fi
case "$(jq -r '.reproduce // "passes"' "${scenario}")" in
  fails) exit 0 ;;
  passes) exit 3 ;;
  timeout) exit 124 ;;
  *) echo "simulated reproduction error" >&2; exit 1 ;;
esac
