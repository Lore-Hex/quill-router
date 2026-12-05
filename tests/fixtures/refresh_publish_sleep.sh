#!/usr/bin/env bash
# No real waiting: a sleep moves the fake clock (refresh_publish_date.sh) on by
# its seconds instead, so the step's deadlines see the time its polls take.
# Builtins only: the step sleeps once per poll.
case "${1:-}" in
  ''|*[!0-9]*) exit 0 ;;
esac
clock="${TMPDIR}/clock-offset"
offset=0
if [ -f "${clock}" ]; then read -r offset < "${clock}"; fi
printf '%s\n' "$(( offset + $1 ))" > "${clock}"
