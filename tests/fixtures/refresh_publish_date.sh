#!/usr/bin/env bash
# A fake clock: `date +%s` is the test's fixed FAKE_EPOCH plus the seconds in
# ${TMPDIR}/clock-offset, which the fake sleep, uv, gh and git move on. The
# step's deadlines and budgets see exactly the time its waits would take,
# however long (or short) the test itself takes. Every other form runs the
# real date unchanged.
set -euo pipefail
if [ "$#" -eq 1 ] && [ "$1" = "+%s" ]; then
  offset=0
  if [ -f "${TMPDIR}/clock-offset" ]; then read -r offset < "${TMPDIR}/clock-offset"; fi
  echo $(( ${FAKE_EPOCH:?} + offset ))
else
  exec "${REAL_DATE}" "$@"
fi
