#!/usr/bin/env bash
# fetch.sh <command...>: run a command that only downloads, up to four times.
# A module proxy or package mirror that drops one connection must not fail CI.
# Never put a test behind it, nor code of ours: what fails once has found
# something. So npm runs here with --ignore-scripts (none of our packages has an
# install script), and nothing that installs into the system: apt has retries of
# its own (Acquire::Retries).
set -uo pipefail
for pause in 5 15 45 0; do
  "$@" && exit 0
  status=$?
  [ "$pause" = 0 ] && break
  echo "::warning::'$*' failed (exit $status); again in ${pause}s"
  sleep "$pause"
done
exit "$status"
