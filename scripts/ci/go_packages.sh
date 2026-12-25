#!/usr/bin/env bash
# The Go packages one part of ci.yml's fastpath job tests, as a line for
# $GITHUB_ENV. Run in fastpath/. PACKAGES names packages by directory; without
# it, the part is every package of the module except those BUT names. A name
# that is no package is an error: it would leave a package to no part.
set -euo pipefail

module="$(go list -m)"
all="$(go list ./...)"
chosen="$all"
for name in ${PACKAGES:-} ${BUT:-}; do
  grep -qxF "${module}/${name}" <<<"$all" || { echo "error: no package ${name} in ${module}" >&2; exit 1; }
done
if [[ -n "${PACKAGES:-}" ]]; then
  chosen="$(for name in $PACKAGES; do echo "${module}/${name}"; done)"
else
  for name in ${BUT:-}; do
    chosen="$(grep -vxF "${module}/${name}" <<<"$chosen")"
  done
fi
echo "GO_PACKAGES=$(tr '\n' ' ' <<<"$chosen")"
