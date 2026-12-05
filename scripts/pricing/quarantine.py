"""Quarantine a provider whose fresh data fails the snapshot's exact-SHA CI.

The hourly refresh (.github/workflows/refresh-prices.yml) publishes a catalog
snapshot only after a successful ci.yml run of that exact commit. One
provider's bad data (a listing that breaks a catalog contract test) used to
fail that run and so block every provider's price update until a person
fixed it. This module isolates such a provider instead:

1. ``diagnose`` runs in the failed refresh job. It reads the failing CI run's
   per-shard failure records (scripts/ci/failure_record.py), reproduces the
   failing tests locally, and searches for the smallest set of changed
   providers whose committed state, restored exactly as a failed refresh
   restores it (scripts/pricing/refresh.py), makes those tests pass. It
   quarantines that set only when the attribution is clean: the tests fail on
   the snapshot as published, pass with every changed provider restored, and
   pass with only the chosen providers restored. Anything else (a flaky or
   environment-dependent test, a failure no provider explains, a collection
   error, too many culprits, an exhausted probe budget) quarantines nothing
   and the failure stays as loud as before.
2. The next refresh (``TR_PRICE_QUARANTINE``, read by refresh.py) treats each
   active quarantined provider exactly like a provider whose fetch failed: it
   keeps the provider's committed manifest, parser and snapshot endpoints and
   lists it under "Held for price review", which opens the held-price issue.
   That snapshot is new, so it goes through the complete exact-SHA CI gate
   like any other. Nothing here publishes anything.

A quarantine lasts QUARANTINE_HOURS, then the provider is refreshed again; if
its data still fails CI, the next failed run quarantines it again (and the
refresh-failed alert fires again). The state travels between runs as the
``price-quarantine`` workflow artifact, which only workflow runs can write.

Two shortcuts keep a data-caused failure from costing more time than it must
(2026-12-05: a rerun that could not pass spent 15 minutes, then a fix in code
left the provider frozen for the rest of its 12 hours):

* ``reproduce`` runs in the publication step when the snapshot's CI run fails
  for the first time. It reruns the failed tests the CI log names, offline on
  the exact snapshot. Only when pytest reports one of them failed again is
  the failure deterministic: the step then skips its one rerun of the failed
  jobs (which could not pass) and goes straight to ``diagnose``, which reuses
  that reproduction instead of repeating it. Anything else, including any
  error, reruns the failed jobs as before.
* ``recheck`` lifts a quarantine early. An entry records the tests that
  quarantined it; refresh.py lets the provider's fresh data in on probation,
  runs those tests on the written snapshot, and keeps the entry (holding the
  provider as before) unless they pass. A lifted provider's fresh data then
  goes through the snapshot's exact-SHA CI like any other provider's.

Usage:
  python -m scripts.pricing.quarantine active STATE
  python -m scripts.pricing.quarantine prune STATE OUT
  python -m scripts.pricing.quarantine diagnose --baseline DIR --failures DIR \
      --state STATE --out STATE --ci-run ID [--reproduced RECORD]
  python -m scripts.pricing.quarantine failures-from-log LOG OUT
  python -m scripts.pricing.quarantine reproduce --repo OWNER/NAME --ci-run ID \
      --sha SHA --out RECORD
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
QUARANTINE_HOURS = 12
# A failure that needs more than this many providers restored is not one bad
# provider: quarantining a large part of the catalog would publish a degraded
# tree, so it stays a loud failure instead.
MAX_CULPRITS = 3
# Each probe is one local pytest run of the failing tests (~20-60 s).
MAX_PROBES = 40
PROBE_TIMEOUT_SECONDS = 600
# Environment the local probes keep. The refresh job's environment holds
# every provider credential; the probes need none of it.
PROBE_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "UV_CACHE_DIR")
PROBE_MARKERS = "not provider_health and not proof_oracle"
# A refresh re-checks at most this many entries (one local pytest run each);
# the rest stay held until they expire, as before.
MAX_RECHECKS = 3
# `reproduce` exit statuses. Only REPRODUCED skips the rerun of the failed jobs.
REPRODUCED, NOT_REPRODUCED, NOT_CHECKED = 0, 3, 4
LOG_TIMEOUT_SECONDS = 300


# --- quarantine state -------------------------------------------------------

@dataclass(frozen=True)
class Entry:
    slug: str
    reason: str
    until: datetime
    # The failed tests that quarantined the provider, which a refresh re-runs
    # on its fresh data (recheck). None recorded: held until it expires.
    tests: tuple[str, ...] = ()

    def as_json(self) -> dict[str, Any]:
        body: dict[str, Any] = {"slug": self.slug, "reason": self.reason, "until": self.until.isoformat()}
        if self.tests:
            body["tests"] = list(self.tests)
        return body


def _recorded_tests(raw: object) -> tuple[str, ...]:
    """An entry's recorded tests. A malformed list records none: the entry is
    then held until it expires, never re-checked against part of its tests."""
    if not isinstance(raw, list) or not all(isinstance(test, str) and _FAILED_TEST.match(test) for test in raw):
        return ()
    return tuple(raw)


def load_state(path: Path) -> list[Entry]:
    """Entries from a state file; a missing or unreadable file is no state."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries: list[Entry] = []
    items = raw.get("quarantined") if isinstance(raw, dict) else None
    for item in items if isinstance(items, list) else []:
        try:
            until = datetime.fromisoformat(item["until"])
            if until.tzinfo is None:
                continue
            entries.append(Entry(str(item["slug"]), str(item["reason"]), until, _recorded_tests(item.get("tests"))))
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return entries


def active(entries: Iterable[Entry], now: datetime) -> list[Entry]:
    """Unexpired entries, the latest per provider, sorted by slug.

    An entry that claims to last longer than one quarantine from now was not
    written by diagnose; it is ignored rather than trusted.
    """
    latest: dict[str, Entry] = {}
    horizon = now + timedelta(hours=QUARANTINE_HOURS, minutes=5)
    for entry in entries:
        if now < entry.until <= horizon and (entry.slug not in latest or entry.until > latest[entry.slug].until):
            latest[entry.slug] = entry
    return [latest[slug] for slug in sorted(latest)]


def dump_state(path: Path, entries: Iterable[Entry]) -> None:
    path.write_text(json.dumps({"quarantined": [e.as_json() for e in entries]}, indent=2) + "\n",
                    encoding="utf-8")


def quarantine_entries(now: datetime | None = None) -> list[Entry]:
    """Active entries of the quarantine named by TR_PRICE_QUARANTINE.

    Activity is judged at TR_PRICE_QUARANTINE_AT, the time the workflow
    loaded the state, so every step of one run sees the same quarantine even
    when an entry expires mid-run (refresh.py discarding a provider's fresh
    data and a later step then editing its committed manifest). Only a lift
    (``lift``, after refresh.py kept the provider's fresh data) changes it.
    """
    path = os.environ.get("TR_PRICE_QUARANTINE", "")
    if not path:
        return []
    if now is None:
        try:
            now = datetime.fromisoformat(os.environ["TR_PRICE_QUARANTINE_AT"])
        except (KeyError, ValueError):
            now = datetime.now(UTC)
        if now.tzinfo is None:
            now = datetime.now(UTC)
    return active(load_state(Path(path)), now)


def quarantined_providers(now: datetime | None = None) -> dict[str, str]:
    """Active quarantine named by TR_PRICE_QUARANTINE: slug -> reason."""
    return {e.slug: e.reason for e in quarantine_entries(now)}


# --- lifting a quarantine early ---------------------------------------------

def recheck(
    entries: Iterable[Entry], run_tests: Callable[[list[str]], bool] | None = None,
) -> tuple[list[Entry], list[Entry]]:
    """(lifted, kept): re-run each entry's recorded tests on the working tree.

    refresh.py calls this once it has written the snapshot with these
    providers' fresh data (on probation). An entry is lifted only when its
    tests ran and passed; the fresh data then goes through the snapshot's
    exact-SHA CI like any provider's, and a failure there quarantines it
    again. Tests that still fail, time out or cannot run, an entry without
    recorded tests, and any error keep the entry until it expires, as before.
    """
    run = run_tests if run_tests is not None else _run_tests
    lifted: list[Entry] = []
    kept: list[Entry] = []
    for entry in entries:
        try:
            passes = bool(entry.tests) and run(list(entry.tests)) is False
        except Exception:  # noqa: BLE001 - a check that cannot run keeps the quarantine
            passes = False
        (lifted if passes else kept).append(entry)
    return lifted, kept


def lift(lifted: Iterable[Entry]) -> None:
    """Drop lifted entries from this run's state (TR_PRICE_QUARANTINE): the
    later steps and the state saved for the next run no longer hold them."""
    path = os.environ.get("TR_PRICE_QUARANTINE", "")
    gone = set(lifted)
    if not path or not gone:
        return
    dump_state(Path(path), [entry for entry in load_state(Path(path)) if entry not in gone])


# --- culprit search ---------------------------------------------------------

@dataclass
class Diagnosis:
    status: str  # culprits | not_reproduced | not_provider_data | too_many | budget | no_tests
    culprits: list[str] = field(default_factory=list)
    probes: int = 0


class _Budget(Exception):
    pass


def find_culprits(
    units: list[str], fails: Callable[[frozenset[str]], bool], *,
    max_probes: int = MAX_PROBES, max_culprits: int = MAX_CULPRITS,
    known: Mapping[frozenset[str], bool] | None = None,
) -> Diagnosis:
    """Smallest-found set of units whose restoration makes the tests pass.

    ``fails(held)`` runs the failing tests with ``held`` restored and returns
    whether they still fail. The search assumes that restoring more units
    never breaks a passing run (each restored unit is back at a state that
    passed CI); the caller's exact-SHA CI of the next snapshot is the proof.
    Each culprit is found by binary search over a prefix of the remaining
    units: the smallest prefix whose restoration passes ends in a unit that
    is needed. ``known`` holds probe results already measured on this tree
    (the publication step's reproduction); they are not run again.
    """
    cache: dict[frozenset[str], bool] = {}
    measured = dict(known or {})

    def probe(held: Iterable[str]) -> bool:
        key = frozenset(held)
        if key in measured:
            return measured[key]
        if key not in cache:
            if len(cache) >= max_probes:
                raise _Budget
            cache[key] = fails(key)
        return cache[key]

    try:
        if not probe(()):
            return Diagnosis("not_reproduced", probes=len(cache))
        if not units or probe(units):
            return Diagnosis("not_provider_data", probes=len(cache))
        chosen: list[str] = []
        remaining = list(units)
        # Invariant: probe(chosen + remaining) passes.
        while probe(chosen):
            if len(chosen) >= max_culprits:
                return Diagnosis("too_many", sorted(chosen), len(cache))
            low, high = 0, len(remaining)  # fails at low, passes at high
            while high - low > 1:
                mid = (low + high) // 2
                if probe(chosen + remaining[:mid]):
                    low = mid
                else:
                    high = mid
            chosen.append(remaining[high - 1])
            remaining = remaining[: high - 1]
        return Diagnosis("culprits", sorted(chosen), len(cache))
    except _Budget:
        return Diagnosis("budget", probes=len(cache))


# --- the repository side ----------------------------------------------------

def _runnable_node_id(node_id: str) -> str:
    """Drop the "@group" suffix pytest-xdist's loadgroup adds to a recorded ID."""
    return re.sub(r"@[^\[\]:/@]+$", "", node_id)


def failed_tests(failures_dir: Path) -> tuple[list[str], list[str]]:
    """(failed node IDs, collection errors) over every shard's record."""
    failed: set[str] = set()
    collection: set[str] = set()
    for record in sorted(failures_dir.rglob("failures.json")):
        try:
            body = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        failed.update(_runnable_node_id(str(test)) for test in body.get("failed", []))
        collection.update(str(item) for item in body.get("collection_errors", []))
    return sorted(failed), sorted(collection)


# `gh run view --log-failed` prefixes each line with the job, the step and a
# timestamp, tab-separated; pytest's short summary then reads
# "FAILED <node id> - <message>" or "ERROR <node id or path> - <message>".
_LOG_LINE_PREFIX = re.compile(r"^([^\t]*)\t[^\t]*\t\S*\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")
# Only the shards whose records the artifacts carry (ci.yml "test" and
# "test-heavy"): another job's environment (post-cutover clock, emulator) is
# not what the diagnosis reproduces.
_SHARD_JOB = re.compile(r"^test(?:-heavy)? \(\d+\)$")
_SUMMARY_LINE = re.compile(r"^(FAILED|ERROR) (tests/\S.*?)(?: - .*)?$")
_FAILED_TEST = re.compile(r"^tests/[\w./-]+\.py::.+$")
_FAILED_COLLECTOR = re.compile(r"^tests/[\w./-]+$")


def failures_from_log(text: str) -> dict[str, list[str]]:
    """The failure record (scripts/ci/failure_record.py) that pytest's short
    test summary in a CI log implies.

    The fallback for shards whose test-failures artifacts cannot be downloaded
    (on 2026-12-04 GitHub refused artifact downloads for hours with HTTP 503
    "Egress is over the account limit"). "FAILED <node id>" is a failed test,
    and so is "ERROR <node id>" (setup or teardown). "ERROR <path>" with no
    "::" is a collector that failed (a module, or a directory whose conftest
    failed). The summary cuts a node ID whose parameters contain " - "; such an
    ID (unbalanced brackets) is dropped rather than recorded half-read, since
    pytest would not find it and the diagnosis would fail every probe."""
    failed: set[str] = set()
    collection: set[str] = set()
    for raw in text.splitlines():
        raw = raw.lstrip("\ufeff")
        prefix = _LOG_LINE_PREFIX.match(raw)
        if prefix is not None and _SHARD_JOB.match(prefix.group(1).strip()) is None:
            continue
        line = (raw[prefix.end():] if prefix else raw).strip()
        match = _SUMMARY_LINE.match(line)
        if match is None:
            continue
        kind, node = match.groups()
        if node.count("[") != node.count("]"):
            continue
        if kind == "ERROR" and "::" not in node and _FAILED_COLLECTOR.match(node):
            collection.add(node)
        elif _FAILED_TEST.match(node):
            failed.add(node)
    return {"source": "ci-log", "failed": sorted(failed), "collection_errors": sorted(collection)}


def _endpoint_rows(snapshot: dict[str, Any], slug_of: Callable[[str], str]) -> dict[str, list[str]]:
    rows: dict[str, list[str]] = {}
    for model in snapshot.get("models") or []:
        if not isinstance(model, dict):
            continue
        for endpoint in model.get("endpoints") or []:
            provider = endpoint.get("tr_provider_slug") if isinstance(endpoint, dict) else None
            if isinstance(provider, str):
                rows.setdefault(slug_of(provider), []).append(
                    json.dumps([model.get("id"), endpoint], sort_keys=True))
    return {slug: sorted(values) for slug, values in rows.items()}


def changed_providers(baseline: Path) -> list[str]:
    """Refreshed providers whose manifest, parser or snapshot endpoints changed."""
    from scripts.pricing import refresh

    changed: set[str] = set()
    for slug in refresh.PROVIDER_SLUGS:
        manifest = getattr(refresh._import_provider(slug), "MANIFEST_PATH", None)
        files = [refresh.PARSERS_DIR / refresh.parser_path(slug).name]
        if manifest is not None:
            files.append(refresh.PROVIDER_MANIFEST_DIR / Path(manifest).name)
        for path in files:
            published = baseline / path.parent.name / path.name
            now = path.read_bytes() if path.exists() else None
            before = published.read_bytes() if published.exists() else None
            if now != before:
                changed.add(slug)
    current = json.loads(refresh.SNAPSHOT_PATH.read_text(encoding="utf-8"))
    published = json.loads((baseline / refresh.SNAPSHOT_PATH.name).read_text(encoding="utf-8"))
    now_rows = _endpoint_rows(current, refresh._result_slug_for_provider)
    before_rows = _endpoint_rows(published, refresh._result_slug_for_provider)
    for slug in set(now_rows) | set(before_rows):
        if slug in refresh.PROVIDER_SLUGS and now_rows.get(slug) != before_rows.get(slug):
            changed.add(slug)
    return sorted(changed)


def restore_providers(baseline: Path, slugs: Iterable[str]) -> None:
    """Put the providers back as a failed refresh keeps them (refresh.py)."""
    from scripts.pricing import refresh

    held = {slug: ["quarantine probe"] for slug in slugs}
    if not held:
        return
    for slug in held:
        refresh._restore_published_files(baseline, slug)
    merged = json.loads(refresh.SNAPSHOT_PATH.read_text(encoding="utf-8"))
    published = json.loads((baseline / refresh.SNAPSHOT_PATH.name).read_text(encoding="utf-8"))
    disabled = refresh._published_disabled_held_routes(baseline, published, held)
    refresh._keep_failed_snapshot_routes(merged, published, held, disabled_routes=disabled)
    refresh._write_snapshot(merged)
    if refresh._held_routes_changed(baseline, held):
        published = json.loads((baseline / refresh.SNAPSHOT_PATH.name).read_text(encoding="utf-8"))
        refresh._hold_inexact_snapshot_models(
            merged, published, held, refresh._published_disabled_held_routes(baseline, published, held))
        refresh._write_snapshot(merged)


def _pytest(tests: list[str]) -> subprocess.CompletedProcess[str] | None:
    """The tests run on the working tree, offline and without secrets; None
    when they did not finish within PROBE_TIMEOUT_SECONDS."""
    env = {name: os.environ[name] for name in PROBE_ENV_KEEP if name in os.environ}
    env["TR_STORAGE_BACKEND"] = "memory"
    # A fresh home and gcloud configuration: the refresh job's gcloud login
    # and any credential file in the real home stay out of reach. uv keeps
    # its package cache, which holds no credential.
    home = tempfile.mkdtemp(prefix="quarantine-probe-home-")
    real_home = env.get("HOME", "")
    if real_home:
        env.setdefault("UV_CACHE_DIR", str(Path(real_home) / ".cache" / "uv"))
    env["HOME"] = home
    env["CLOUDSDK_CONFIG"] = str(Path(home) / "gcloud")
    env["XDG_CONFIG_HOME"] = str(Path(home) / ".config")
    # -rf: the short summary names each failed test, which `tests_fail` reads.
    command = ["uv", "run", "--frozen", "pytest", "-q", "-rf", "-p", "no:cacheprovider",
               "-m", PROBE_MARKERS, "--", *tests]
    try:
        return subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True,  # noqa: S603
                              timeout=PROBE_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        return None
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _run_tests(tests: list[str]) -> bool:
    """Whether the tests fail on the working tree; a timeout counts as failing."""
    result = _pytest(tests)
    return result is None or result.returncode != 0


def _reported_failures(output: str) -> set[str]:
    """The tests pytest's short summary reports FAILED (not ERROR: a setup
    error offline can be this machine's, not the data's)."""
    failed: set[str] = set()
    for line in output.splitlines():
        match = _SUMMARY_LINE.match(line.strip())
        if match is not None and match.group(1) == "FAILED":
            failed.add(_runnable_node_id(match.group(2)))
    return failed


def tests_fail(
    tests: list[str],
    run: Callable[[list[str]], subprocess.CompletedProcess[str] | None] | None = None,
) -> bool | None:
    """Whether the tests fail on the working tree, run offline.

    True only when pytest ran them (exit 1) and its summary names one of them
    FAILED; False when every one passed (exit 0). Anything else is unknown
    (None): a timeout, a collection or usage error, no test collected, a
    failure pytest does not attribute to one of these tests.
    """
    result = (run if run is not None else _pytest)(tests)
    if result is None:
        return None
    if result.returncode == 0:
        return False
    if result.returncode == 1 and _reported_failures(result.stdout or "") & set(tests):
        return True
    return None


def _failed_log(repo: str, ci_run: str) -> str | None:
    """`gh run view --log-failed` of the CI run; None (reason printed) on any failure."""
    try:
        result = subprocess.run(  # noqa: S603 - fixed gh invocation; arguments are a run id and a repo name
            ["gh", "run", "view", ci_run, "--repo", repo, "--log-failed"],  # noqa: S607
            capture_output=True, text=True, errors="replace", timeout=LOG_TIMEOUT_SECONDS, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Could not read the failed logs of ci run {ci_run}: {exc}")
        return None
    if result.returncode != 0:
        print(f"Could not read the failed logs of ci run {ci_run}: {result.stderr.strip()[:300]}")
        return None
    return result.stdout


def _tree_is(sha: str) -> bool:
    """Whether HEAD is SHA and no tracked file differs from it."""
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,  # noqa: S603, S607
                              text=True, timeout=60, check=False)
        clean = subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=ROOT,  # noqa: S603, S607
                               capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return head.returncode == 0 and head.stdout.strip() == sha and clean.returncode == 0


def reproduce(
    repo: str, ci_run: str, sha: str, out: Path, *,
    fetch_log: Callable[[str, str], str | None] = _failed_log,
    tree_is: Callable[[str], bool] = _tree_is,
    run: Callable[[list[str]], subprocess.CompletedProcess[str] | None] | None = None,
) -> int:
    """Whether the failed tests of CI run CI_RUN fail again offline on SHA.

    The publication step asks this when the snapshot's CI run fails for the
    first time, before it reruns the failed jobs. REPRODUCED means pytest,
    run on exactly SHA's tree, reported a test the CI log names as FAILED
    again: the failure is deterministic and a rerun cannot pass, so the step
    goes straight to the quarantine. NOT_REPRODUCED (they all passed: a
    flake) and NOT_CHECKED (anything that stops a clean answer) rerun the
    failed jobs as before. The record at OUT lets ``diagnose`` skip the same
    probe.
    """
    if not tree_is(sha):
        print(f"The working tree is not exactly {sha}; not reproducing ci run {ci_run}.")
        return NOT_CHECKED
    text = fetch_log(repo, ci_run)
    if text is None:
        return NOT_CHECKED
    record = failures_from_log(text)
    tests = sorted({_runnable_node_id(test) for test in record["failed"]})
    if record["collection_errors"] or not tests:
        print(f"The log of ci run {ci_run} names {len(tests)} failed test(s) and "
              f"{len(record['collection_errors'])} collection error(s); not reproducing.")
        return NOT_CHECKED
    print(f"Reproducing {len(tests)} failed test(s) of ci run {ci_run} offline on {sha}:")
    for test in tests[:20]:
        print(f"  {test}")
    verdict = tests_fail(tests, run)
    outcome = {True: "fails", False: "passes", None: "unknown"}[verdict]
    out.write_text(json.dumps({"ci_run": ci_run, "sha": sha, "tests": tests, "outcome": outcome}) + "\n",
                   encoding="utf-8")
    print(f"Offline: {outcome}")
    if verdict is True:
        return REPRODUCED
    return NOT_REPRODUCED if verdict is False else NOT_CHECKED


def reproduced_failure(record_path: Path, ci_run: str, tests: list[str]) -> bool:
    """Whether ``reproduce`` already saw these tests fail on this tree.

    It must be the same CI run (so the same SHA, which the quarantine step
    checks out again), a failing verdict, and only tests that diagnose runs
    too: tests that fail fail again among more tests. Anything else, or an
    unreadable record, is no reproduction.
    """
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(record, dict) or record.get("ci_run") != ci_run or record.get("outcome") != "fails":
        return False
    reproduced = record.get("tests")
    return (isinstance(reproduced, list) and bool(reproduced)
            and all(isinstance(test, str) for test in reproduced) and set(reproduced) <= set(tests))


def diagnose(baseline: Path, tests: list[str],
             run_tests: Callable[[list[str]], bool] = _run_tests, *, reproduced: bool = False) -> Diagnosis:
    """Find the providers to quarantine; leaves the working tree as it found it.

    ``reproduced``: the tests are known to fail on this tree as it stands
    (``reproduced_failure``), so the first probe is not run again.
    """
    from scripts.pricing import refresh

    if not tests:
        return Diagnosis("no_tests")
    current = Path(tempfile.mkdtemp(prefix="quarantine-current-"))
    try:
        shutil.copyfile(refresh.SNAPSHOT_PATH, current / refresh.SNAPSHOT_PATH.name)
        shutil.copytree(refresh.PROVIDER_MANIFEST_DIR, current / refresh.PROVIDER_MANIFEST_DIR.name)
        shutil.copytree(refresh.PARSERS_DIR, current / refresh.PARSERS_DIR.name)
        units = changed_providers(baseline)

        def fails(held: frozenset[str]) -> bool:
            refresh._restore_all_published_files(current)
            restore_providers(baseline, sorted(held))
            outcome = run_tests(tests)
            print(f"  probe restoring {sorted(held) if len(held) < 6 else f'{len(held)} providers'}: "
                  f"{'fails' if outcome else 'passes'}", flush=True)
            return outcome

        if reproduced:
            print("  probe restoring []: fails (reproduced offline before the rerun decision)", flush=True)
        return find_culprits(units, fails, known={frozenset(): True} if reproduced else None)
    finally:
        refresh._restore_all_published_files(current)
        shutil.rmtree(current, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    show = sub.add_parser("active", help="print the active quarantine, one 'slug: reason' per line")
    show.add_argument("state", type=Path)
    prune = sub.add_parser("prune", help="write only the active entries of a state, for the next run")
    prune.add_argument("state", type=Path)
    prune.add_argument("out", type=Path)
    run = sub.add_parser("diagnose", help="quarantine the providers that failed snapshot CI")
    run.add_argument("--baseline", type=Path, required=True,
                     help="directory with the published snapshot, provider_models/ and parsers/")
    run.add_argument("--failures", type=Path, required=True, help="downloaded test-failures-* records")
    run.add_argument("--state", type=Path, required=True, help="this run's loaded quarantine state")
    run.add_argument("--out", type=Path, required=True, help="state to save for the next run")
    run.add_argument("--ci-run", required=True)
    run.add_argument("--reproduced", type=Path,
                     help="the publication step's reproduce record; reused when it matches")
    from_log = sub.add_parser("failures-from-log",
                              help="write the failure record pytest's summary in a CI log implies")
    from_log.add_argument("log", type=Path, help="output of gh run view --log-failed")
    from_log.add_argument("out", type=Path, help="failures.json to write")
    again = sub.add_parser("reproduce", help="exit 0 only if a CI run's failed tests fail again offline")
    again.add_argument("--repo", required=True)
    again.add_argument("--ci-run", required=True)
    again.add_argument("--sha", required=True, help="the commit the CI run tested; must be checked out")
    again.add_argument("--out", type=Path, required=True, help="record for diagnose --reproduced")
    args = parser.parse_args(argv)
    now = datetime.now(UTC)

    if args.command == "reproduce":
        try:
            return reproduce(args.repo, args.ci_run, args.sha, args.out)
        except Exception as exc:  # noqa: BLE001 - any error reruns the failed jobs as before
            print(f"Could not reproduce ci run {args.ci_run}: {type(exc).__name__}: {exc}")
            return NOT_CHECKED

    if args.command == "failures-from-log":
        record = failures_from_log(args.log.read_text(encoding="utf-8", errors="replace"))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(record), encoding="utf-8")
        print(f"CI log: {len(record['failed'])} failed test(s), "
              f"{len(record['collection_errors'])} collection error(s)")
        return 0

    if args.command == "active":
        for entry in active(load_state(args.state), now):
            print(f"{entry.slug}: {entry.reason} (until {entry.until.isoformat()})")
        return 0
    if args.command == "prune":
        dump_state(args.out, active(load_state(args.state), now))
        return 0

    tests, collection_errors = failed_tests(args.failures)
    if collection_errors:
        print(f"Collection errors {collection_errors[:5]}: not attributable to provider data; nothing quarantined.")
        return 3
    print(f"Reproducing {len(tests)} failed test(s) from ci run {args.ci_run}:")
    for test in tests[:20]:
        print(f"  {test}")
    reproduced = args.reproduced is not None and reproduced_failure(args.reproduced, args.ci_run, tests)
    result = diagnose(args.baseline, tests, reproduced=reproduced)
    print(f"Diagnosis: {result.status} after {result.probes} probe(s)")
    if result.status != "culprits":
        print("Nothing quarantined; the snapshot CI failure stands.")
        return 3
    reason = (f"its fresh data failed snapshot CI run {args.ci_run} "
              f"({', '.join(tests[:3])}{', ...' if len(tests) > 3 else ''})")
    until = now + timedelta(hours=QUARANTINE_HOURS)
    # Each entry records the failed tests: a later refresh lifts it early
    # once its fresh data passes them (recheck).
    entries = active([*load_state(args.state),
                      *(Entry(slug, reason, until, tuple(tests)) for slug in result.culprits)], now)
    dump_state(args.out, entries)
    for slug in result.culprits:
        print(f"::error title=Provider quarantined from price refresh::{slug}: {reason}. "
              f"The next refreshes keep its committed prices until {until.isoformat()}, "
              "or until its fresh data passes those tests.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
