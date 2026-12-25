#!/usr/bin/env bash
# One part of a Go package's tests, as the pattern for `go test -run`.
#
#   go_test_part.sh K/N PACKAGE [go test flags]
#
# prints ^(TestA|TestB)$ with the K-th of every N of the package's tests,
# examples and fuzz seeds, in the order the package lists them. Run in the
# module's directory, with the flags the tests will be built with.
set -euo pipefail

if [[ ! "${1:-}" =~ ^([1-9][0-9]*)/([1-9][0-9]*)$ || $# -lt 2 ]] || (( BASH_REMATCH[1] > BASH_REMATCH[2] )); then
  echo "usage: $0 K/N PACKAGE [go test flags], 1 <= K <= N" >&2
  exit 2
fi
part="${BASH_REMATCH[1]}"
parts="${BASH_REMATCH[2]}"
package="$2"
shift 2

listed="$(go test "$@" -list . "$package")"
# The last line is go's own ("ok  	package	0.1s").
names="$(grep -E '^(Test|Example|Fuzz)' <<<"$listed" || true)"
own="$(awk -v part="$part" -v parts="$parts" '(NR - 1) % parts == part - 1' <<<"$names" | paste -sd'|' -)"
if [[ -z "$own" ]]; then
  # `-run '^()$'` would pass with no test.
  echo "error: ${package} has no test for part ${part} of ${parts}" >&2
  exit 1
fi
echo "^(${own})\$"
