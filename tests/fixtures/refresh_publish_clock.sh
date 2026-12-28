# Sourced by the command doubles: the fake clocks of the publication step's
# tests, which the test's own real time never moves.
#   * ${TMPDIR}/clock-offset holds the machine's uptime in whole seconds, the
#     step's one clock for its limits. Only the step's own waits move it: a
#     sleep, and the doubles' scenario delays. ${TMPDIR}/uptime shows it to
#     the step (REFRESH_UPTIME_FILE) in /proc/uptime's form, until the
#     scenario's `uptime_fault` makes it unreadable.
#   * ${TMPDIR}/wall-offset holds how far the wall clock has been stepped
#     besides (the scenario's `wall_step`). The fake date's `+%s` is the wall
#     clock: it moves with every wait, and with every step too.

clock_now() {
  local now=0
  if [ -f "${TMPDIR}/clock-offset" ]; then read -r now < "${TMPDIR}/clock-offset"; fi
  echo "${now}"
}

# Move the uptime clock on by $1 seconds (back, for a negative number, only
# as a broken clock would).
clock_add() {
  local now
  now=$(( $(clock_now) + $1 ))
  printf '%s\n' "${now}" > "${TMPDIR}/clock-offset"
  if [ -f "${TMPDIR}/uptime-fault" ]; then
    printf 'unreadable\n' > "${TMPDIR}/uptime"
  else
    printf '%s.42 4242.17\n' "${now}" > "${TMPDIR}/uptime"
  fi
}

# Step the wall clock alone, once, at the scenario point $1 (a poll number of
# a dispatch, or dispatch, rerun, reproduce or branch_push) that the
# scenario's `wall_step` [point, seconds] names.
wall_step_at() {
  local at='' seconds=0 offset=0
  if [ -f "${TMPDIR}/wall-step-done" ] || [ ! -f "${TMPDIR}/wall-step" ]; then return 0; fi
  read -r at seconds < "${TMPDIR}/wall-step" || true
  if [ -z "${at}" ] || [ "$1" != "${at}" ]; then return 0; fi
  : > "${TMPDIR}/wall-step-done"
  if [ -f "${TMPDIR}/wall-offset" ]; then read -r offset < "${TMPDIR}/wall-offset"; fi
  printf '%s\n' "$(( offset + seconds ))" > "${TMPDIR}/wall-offset"
}

# From the poll $1 that the scenario's `uptime_fault` names on, the uptime
# cannot be read.
uptime_fault_at() {
  local at=''
  if [ ! -f "${TMPDIR}/uptime-fault-at" ]; then return 0; fi
  read -r at < "${TMPDIR}/uptime-fault-at" || true
  if [ -z "${at}" ] || [ "$1" != "${at}" ]; then return 0; fi
  : > "${TMPDIR}/uptime-fault"
  printf 'unreadable\n' > "${TMPDIR}/uptime"
}
