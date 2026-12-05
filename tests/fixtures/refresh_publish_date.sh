#!/usr/bin/env bash
# The real date on a fake clock: `date +%s` adds the seconds in
# ${TMPDIR}/clock-offset, which the fake sleep and the fake uv move on, so the
# step's deadlines and budgets see the time its waits would take while the
# test takes none of it. Every other form runs the real date unchanged.
set -euo pipefail
if [ "$#" -eq 1 ] && [ "$1" = "+%s" ]; then
  offset=0
  if [ -f "${TMPDIR}/clock-offset" ]; then read -r offset < "${TMPDIR}/clock-offset"; fi
  echo $(( $("${REAL_DATE}" +%s) + offset ))
else
  exec "${REAL_DATE}" "$@"
fi
