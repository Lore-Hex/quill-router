#!/usr/bin/env bash
# A fake wall clock: `date +%s` is the test's fixed FAKE_EPOCH plus the
# uptime the step's waits have added since FAKE_UPTIME0, plus the wall-clock
# steps (refresh_publish_clock.sh). The step's limits read uptime alone, so
# a step must change nothing they decide. Every other form runs the real date
# unchanged.
set -euo pipefail
if [ "$#" -eq 1 ] && [ "$1" = "+%s" ]; then
  source "${TMPDIR}/clock.sh"
  wall=0
  if [ -f "${TMPDIR}/wall-offset" ]; then read -r wall < "${TMPDIR}/wall-offset"; fi
  echo $(( ${FAKE_EPOCH:?} + $(clock_now) - ${FAKE_UPTIME0:?} + wall ))
else
  exec "${REAL_DATE}" "$@"
fi
