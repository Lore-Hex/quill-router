#!/usr/bin/env bash
# No real waiting: a sleep moves the fake uptime clock on by its seconds
# instead (refresh_publish_clock.sh), so the step's limits see the time its
# polls take.
case "${1:-}" in
  ''|*[!0-9]*) exit 0 ;;
esac
source "${TMPDIR}/clock.sh"
clock_add "$1"
