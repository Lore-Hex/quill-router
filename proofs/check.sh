#!/usr/bin/env bash
# Model-check every TLA+ spec in this directory.
#
# Each <Spec>.tla must have a matching <Spec>.cfg naming its INVARIANT and any
# PROPERTY to check. A spec without a .cfg is a hard error rather than a skip:
# silently not checking something that looks checked is the failure mode this
# whole directory exists to avoid.
#
# -deadlock disables TLC's deadlock detection. These are reactive models where
# "no action is enabled" is a legitimate terminal state (every lease closed,
# clock exhausted), not a bug. Safety invariants and temporal properties are
# still fully checked.
#
# -workers auto because TLC's default is one worker, which was never a choice.
# The retired RegionalQuotaLease spec had not finished at one worker after
# fifteen minutes and took a few with workers, visiting the same 5,844,105
# states either way. Nothing about the RESULT changes with the worker count:
# an exhaustive breadth-first search visits the same states.
#
# One thing does change: a parallel search reports the first counterexample
# any worker hands back, which need not be a shortest one. Re-run a failing
# mutant at -workers 1 before quoting a trace length anywhere.
#
# The model checker is a pinned input. tla2tools.jar is in the repository and
# its sha256 is in tla2tools.jar.sha256, which this script checks before it
# runs anything. It is TLC2 Version 2026.10.04.025638 (rev: 1813307): the
# tlaplus project's v1.8.0 pre-release as built on 2026-10-04. That release's
# asset is rebuilt upstream, so its URL returns different bytes on different
# days, and CI used to run whichever build it had cached first.
#
# To move to another build:
#   1. Try it: `TLA_TOOLS_JAR=/path/to/new/tla2tools.jar ./proofs/check.sh`
#      runs every spec with it, without the digest check. It must pass.
#   2. Replace the jar and its pin, from the repository root:
#        cp /path/to/new/tla2tools.jar proofs/tla2tools.jar
#        (cd proofs && shasum -a 256 tla2tools.jar > tla2tools.jar.sha256)
#      and write its version above: `java -cp proofs/tla2tools.jar tlc2.TLC`
#      prints it on its first line.
#   3. Run `./proofs/check.sh` again, now with the check. CI runs it on the
#      pull request that changes the jar, as it does on every pull request.
#
# After the specs, check_mutants.py checks manifest.toml: each spec's mutants
# (a guard removed must break the invariant named for it), its survivors, its
# variant configurations, that its guard table matches the spec, and that the
# code and tests it names exist. A spec with no entry there fails.
#
# `--shard K/N` (CI) runs the configurations and mutants that shards.py places
# in shard K, so N shards run each of them once. The jar's digest, a missing or
# vacuous .cfg and the manifest are checked by every shard. `--self-test` (CI,
# beside the shards) runs only the tests of the two runners themselves, which
# no shard repeats. Without either the script runs everything.
set -euo pipefail

cd "$(dirname "$0")"

shard=1
shards=1
parts=whole
if [[ "${1:-}" == --self-test && $# -eq 1 ]]; then
  parts=self-test
elif [[ "${1:-}" == --shard && "${2:-}" =~ ^([1-9][0-9]*)/([1-9][0-9]*)$ && $# -eq 2 ]] \
    && (( BASH_REMATCH[1] <= BASH_REMATCH[2] )); then
  shard="${BASH_REMATCH[1]}"
  shards="${BASH_REMATCH[2]}"
  parts=shard
elif (( $# > 0 )); then
  echo "usage: $0 [--shard K/N | --self-test], 1 <= K <= N" >&2
  exit 2
fi
JAR="${TLA_TOOLS_JAR:-tla2tools.jar}"
# TLC_WORKERS lowers the worker count on a machine that is doing other work.
WORKERS="${TLC_WORKERS:-auto}"

if [[ ! -f "$JAR" ]]; then
  echo "error: $JAR not found. proofs/tla2tools.jar is part of the repository; TLA_TOOLS_JAR names another." >&2
  exit 1
fi
digest="$(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$JAR")"
if [[ -z "${TLA_TOOLS_JAR:-}" ]]; then
  pinned="$(cut -d' ' -f1 tla2tools.jar.sha256)"
  if [[ "$digest" != "$pinned" ]]; then
    echo "error: tla2tools.jar has sha256 $digest; tla2tools.jar.sha256 pins $pinned." >&2
    echo "       To move to another build, see the top of this script." >&2
    exit 1
  fi
  echo "tla2tools.jar: sha256 $digest (pinned)"
else
  echo "$JAR: sha256 $digest (TLA_TOOLS_JAR, not the pinned jar)"
fi

self_test() {
  local status=0
  python3 check_mutants.py --self-test || status=1
  # The sweep is not repeated in CI, but the script that runs it is tested.
  python3 guard_sweep.py --self-test || status=1
  return "$status"
}
if [[ "$parts" == self-test ]]; then
  self_test
  exit
fi

shopt -s nullglob
specs=(*.tla)
if (( ${#specs[@]} == 0 )); then
  echo "error: no .tla specs found; this script should not be silently vacuous." >&2
  exit 1
fi

failed=0
plan="$(python3 shards.py "$shard/$shards")"
for spec in "${specs[@]}"; do
  name="${spec%.tla}"
  if [[ ! -f "${name}.cfg" ]]; then
    echo "error: $spec has no ${name}.cfg — every spec must declare what is checked." >&2
    failed=1
    continue
  fi

  # A spec's main configuration is <Spec>.cfg. It may have more, each named
  # <Spec>.<variant>.cfg: another instance of the same model, for a hazard
  # that the main instance's constants cannot reach.
  for cfg in "${name}.cfg" "${name}".*.cfg; do
    # A .cfg naming only a SPECIFICATION checks nothing while looking checked —
    # TLC would explore the state space and report success having verified no
    # claim at all. Require at least one INVARIANT or PROPERTY.
    if ! grep -qE '^[[:space:]]*(INVARIANT|INVARIANTS|PROPERTY|PROPERTIES)\b' "$cfg"; then
      echo "error: $cfg declares no INVARIANT or PROPERTY — it would pass vacuously." >&2
      failed=1
      continue
    fi

    case "$(awk -v name="${cfg%.cfg}" '$1 == name { print $2 }' <<<"$plan")" in
      mine) ;;
      other) continue ;;
      *) echo "error: shards.py places $cfg in no shard" >&2; failed=1; continue ;;
    esac
    echo "=== TLC: ${cfg%.cfg} ==="
    log="$(mktemp)"
    # Write the log first and grep the FILE. Piping straight into `grep -q` makes
    # grep exit on first match, which SIGPIPEs tee/java and — under `pipefail` —
    # reports a passing check as a failure.
    java -XX:+UseParallelGC -cp "$JAR" tlc2.TLC \
        -deadlock -workers "$WORKERS" -config "$cfg" "$spec" >"$log" 2>&1 || true
    cat "$log"
    # A spec can stop TLC's search itself (TLCSet("exit", TRUE)), and TLC then
    # still says checking completed with no error. Its count of the states
    # left on its queue says whether the search finished.
    if grep -qE '^Model checking completed\. No error has been found\.' "$log" \
        && grep -qE '^[0-9]+ states generated, [0-9]+ distinct states found, 0 states left on queue\.$' "$log"; then
      grep -E 'states generated' "$log" | tail -1
      echo "    OK"
    else
      echo "    FAILED — counterexample or error above" >&2
      failed=1
    fi
  done
done

python3 check_mutants.py --shard "$shard/$shards" || failed=1
if [[ "$parts" == whole ]]; then
  self_test || failed=1
fi

exit "$failed"
