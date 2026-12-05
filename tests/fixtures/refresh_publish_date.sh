#!/usr/bin/env bash
# The real date on a clock that fake work can move on: `date +%s` adds the
# seconds in ${TMPDIR}/clock-offset (written by the fake uv), so a slow step
# costs the test no real time. Every other form runs the real date unchanged.
set -euo pipefail
if [ "$#" -eq 1 ] && [ "$1" = "+%s" ]; then
  offset=$(cat "${TMPDIR}/clock-offset" 2>/dev/null || echo 0)
  echo $(( $("${REAL_DATE}" +%s) + offset ))
else
  exec "${REAL_DATE}" "$@"
fi
