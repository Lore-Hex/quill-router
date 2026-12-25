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
   restores it (scripts/pricing/refresh.py) and by the hold rule of the
   refresh that wrote the snapshot (whether it held a price spike, which it
   records in TR_PRICE_SPIKE_HOLDS), makes those tests pass. It
   quarantines that set only when the attribution is clean: the tests fail on
   the snapshot as published, pass with every changed provider restored, and
   pass with only the chosen providers restored, each outcome read from
   pytest's junit report (a test passes only if it ran and passed; a skip or a
   test the report does not name is no pass). Anything else (a flaky or
   environment-dependent test, a failure no provider explains, a collection
   error, a probe that neither fails nor passes, too many culprits, an
   exhausted probe budget) quarantines nothing and the failure stays as loud
   as before.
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
  for the first time. It reruns the failed tests the CI log names, offline,
  on the exact snapshot and then on the published data it replaced. Only
  when pytest's junit report records one of them failed again on the
  snapshot, and all of them passed on the published data (so the fresh data,
  not this machine's environment, breaks them), is the failure
  deterministic: the step then
  skips its one rerun of the failed jobs (which could not pass) and goes
  straight to ``diagnose``. Anything else, including any error, reruns the
  failed jobs as before. ``diagnose`` still measures every probe itself, so
  a flake that failed CI and the reproduction quarantines nothing once it
  passes. Stopped by SIGTERM (the step's timeout), it still puts the
  snapshot's tree back and kills its pytest. Every probe, whoever runs it
  (``reproduce``, ``diagnose``, refresh.py's ``recheck``), has its process
  group killed once it ends, however it ends: finished, out of time, or its
  owner stopped by SIGTERM, whenever the SIGTERM comes (while the probe
  starts, runs or is being killed). The group's leader lives until it is
  killed, so the kill can never reach a group that reused its id.
* ``recheck`` lifts a quarantine early. An entry records the tests that
  quarantined it; refresh.py lets the provider's fresh data in on probation,
  runs those tests on the written snapshot, and keeps the entry (holding the
  provider as before) unless every one of them ran and passed. With several
  providers on probation, each one's tests run with the others put back
  (``prepare``): entries quarantined by one failure share its tests. A
  lifted provider's fresh data then goes through the snapshot's exact-SHA CI
  like any other provider's. The lift is recorded beside the state
  (TR_PRICE_QUARANTINE_LIFTED, replaced whole, never left half-written) only
  once the snapshot is final and the lifted providers' tests passed on it
  together; a lift that cannot be recorded keeps the provider held, and a
  refresh that fails afterwards discards the record. This run's later steps
  honour it, and the state saved
  for the next run drops the entry only when this run's snapshot was
  published (``prune --lifted``); otherwise the next refresh re-checks it.

Usage:
  python -m scripts.pricing.quarantine active STATE
  python -m scripts.pricing.quarantine prune STATE OUT [--lifted LIFTED]
  python -m scripts.pricing.quarantine diagnose --baseline DIR --failures DIR \
      --state STATE --out STATE --ci-run ID --spike-holds RECORD
  python -m scripts.pricing.quarantine failures-from-log LOG OUT
  python -m scripts.pricing.quarantine shards-without-record DIR < failed job names
  python -m scripts.pricing.quarantine reproduce --repo OWNER/NAME --ci-run ID --sha SHA
"""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import Any
from xml.parsers import expat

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
# Only a test of today's prices can blame a provider: every other test reads
# the frozen catalog (tests/frozen_catalog.py), which no refresh changes.
PROBE_MARKERS = "live_catalog"
# A refresh re-checks at most this many entries (one local pytest run each),
# within RECHECK_BUDGET_SECONDS in all; the rest stay held until they expire,
# as before.
MAX_RECHECKS = 3
RECHECK_BUDGET_SECONDS = 900
# `reproduce` exit statuses. Only REPRODUCED skips the rerun of the failed jobs.
REPRODUCED, NOT_REPRODUCED, NOT_CHECKED = 0, 3, 4
LOG_TIMEOUT_SECONDS = 300
# Both of `reproduce`'s pytest runs finish within this budget, or the failed
# jobs are rerun as before; the publication step charges the time to its CI
# wait.
REPRODUCE_BUDGET_SECONDS = 900
GIT_TIMEOUT_SECONDS = 120
# How long a killed probe's process group may take to go before it is left.
GROUP_REAP_SECONDS = 10
# The exit status of a process stopped by SIGTERM while a probe ran.
TERMINATED = 128 + signal.SIGTERM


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


def _replace_state(path: Path, entries: Iterable[Entry]) -> None:
    """dump_state, all or nothing (_replace_file)."""
    _replace_file(path, json.dumps({"quarantined": [e.as_json() for e in entries]}, indent=2) + "\n")


def _replace_file(path: Path, body: str) -> None:
    """Write BODY to PATH, all or nothing: it goes to a new file beside PATH,
    written, flushed and closed, which then replaces PATH. An error at any
    point (the write, the flush, the close or the replace) leaves PATH as it
    was: never half a record, nor a whole one the caller was told failed."""
    handle = tempfile.NamedTemporaryFile(  # noqa: SIM115 - closed below, before the replace
        "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False)
    try:
        with handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(handle.name)
        raise


def quarantine_entries(now: datetime | None = None) -> list[Entry]:
    """Active entries of the quarantine named by TR_PRICE_QUARANTINE.

    Activity is judged at TR_PRICE_QUARANTINE_AT, the time the workflow
    loaded the state, so every step of one run sees the same quarantine even
    when an entry expires mid-run (refresh.py discarding a provider's fresh
    data and a later step then editing its committed manifest). Only a lift
    (``lift``, after refresh.py kept the provider's fresh data) changes it:
    the entries named in TR_PRICE_QUARANTINE_LIFTED are no longer active.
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
    return without(active(load_state(Path(path)), now), lift_record())


def without(entries: list[Entry], lifted: Path | None) -> list[Entry]:
    """ENTRIES minus those a lift record names (exactly: a newer quarantine of
    the same provider is not the lifted one)."""
    gone = set(load_state(lifted)) if lifted is not None else set()
    return [entry for entry in entries if entry not in gone]


def quarantined_providers(now: datetime | None = None) -> dict[str, str]:
    """Active quarantine named by TR_PRICE_QUARANTINE: slug -> reason."""
    return {e.slug: e.reason for e in quarantine_entries(now)}


# --- lifting a quarantine early ---------------------------------------------

def recheck(
    entries: Iterable[Entry], passes: Callable[..., bool] | None = None, *,
    budget: float = RECHECK_BUDGET_SECONDS, clock: Callable[[], float] = time.monotonic,
    prepare: Callable[[Entry], object] | None = None,
) -> tuple[list[Entry], list[Entry]]:
    """(lifted, kept): re-run each entry's recorded tests on the working tree.

    refresh.py calls this once it has written the snapshot with these
    providers' fresh data (on probation). An entry is lifted only when every
    one of its tests ran and passed (``tests_pass``); the fresh data then
    goes through the snapshot's exact-SHA CI like any provider's, and a
    failure there quarantines it again. Tests that fail, skip, time out or
    cannot run, an entry without recorded tests, an entry the BUDGET (seconds
    for all the runs) no longer covers, and any error keep the entry until it
    expires, as before.

    PREPARE(entry), when given, readies the working tree for that entry's
    run: refresh.py puts the other probation providers back at their
    committed state, exactly as their hold would keep them
    (restore_providers), so one provider's broken data cannot keep a repaired
    one held (each entry records every test its diagnosis saw fail). A
    PREPARE that raises keeps the entry; putting the tree back afterwards is
    the caller's.
    """
    run = passes if passes is not None else tests_pass
    deadline = clock() + budget
    lifted: list[Entry] = []
    kept: list[Entry] = []
    for entry in entries:
        left = deadline - clock()
        ok = False
        try:
            if entry.tests and left > 0:
                if prepare is not None:
                    prepare(entry)
                ok = run(list(entry.tests), timeout=min(PROBE_TIMEOUT_SECONDS, left)) is True
        except Exception:  # noqa: BLE001 - a check that cannot run keeps the quarantine
            ok = False
        (lifted if ok else kept).append(entry)
    return lifted, kept


def lift_record() -> Path | None:
    """Where this run records its lifts (TR_PRICE_QUARANTINE_LIFTED), if anywhere.
    Only refresh.py writes it, once per run."""
    path = os.environ.get("TR_PRICE_QUARANTINE_LIFTED", "")
    return Path(path) if path else None


def lift(lifted: Iterable[Entry]) -> None:
    """Record lifted entries in the lift record. This run's later steps no
    longer hold them (``quarantine_entries``); the state itself is unchanged,
    so the state saved for the next run drops them only when the workflow says
    this run's snapshot was published (``prune --lifted``).

    Raises OSError when they cannot be recorded, a missing record included:
    the caller must then keep holding their providers, which every later step
    still treats as quarantined. The record is replaced whole
    (_replace_state), so a failed write never leaves it naming them."""
    path = lift_record()
    new = list(lifted)
    if not new:
        return
    if path is None:
        raise FileNotFoundError("no lift record (TR_PRICE_QUARANTINE_LIFTED) to write to")
    recorded = load_state(path)
    _replace_state(path, [*recorded, *(entry for entry in new if entry not in recorded)])


def discard_lifts() -> None:
    """Remove this run's lift record: the refresh that wrote it failed, so its
    snapshot is not published and nothing it lifted may count as lifted."""
    path = lift_record()
    if path is not None:
        path.unlink(missing_ok=True)


def record_spike_holds(slugs: Iterable[str]) -> None:
    """Record the providers this run's refresh holds for a price spike, once
    its spike holds have settled (refresh.py), in TR_PRICE_SPIKE_HOLDS if set.

    A hold drops the held providers' published routes already disabled at
    runtime only in a run that holds a price spike (refresh._keep_held_routes),
    so ``diagnose`` restores providers as this run held them only by reading
    this record (``spike_holds``). It is replaced whole (_replace_file); one
    that cannot be written is removed, and the OSError raised: a diagnosis
    without a record quarantines nothing."""
    raw = os.environ.get("TR_PRICE_SPIKE_HOLDS", "")
    if not raw:
        return
    path = Path(raw)
    try:
        _replace_file(path, json.dumps({"spike_holds": sorted(slugs)}) + "\n")
    except OSError:
        with suppress(OSError):
            path.unlink(missing_ok=True)
        raise


def spike_holds(path: Path) -> list[str] | None:
    """The providers the refresh of this run's snapshot held for a price spike
    (record_spike_holds), or None when the record cannot be read."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    holds = raw.get("spike_holds") if isinstance(raw, dict) else None
    if not isinstance(holds, list) or not all(isinstance(slug, str) for slug in holds):
        return None
    return holds


# --- culprit search ---------------------------------------------------------

@dataclass
class Diagnosis:
    status: str  # culprits | not_reproduced | not_provider_data | ambiguous | too_many | budget | no_tests
    culprits: list[str] = field(default_factory=list)
    probes: int = 0


class _Budget(Exception):
    pass


class _Ambiguous(Exception):
    pass


def find_culprits(
    units: list[str], fails: Callable[[frozenset[str]], bool | None], *,
    max_probes: int = MAX_PROBES, max_culprits: int = MAX_CULPRITS,
) -> Diagnosis:
    """Smallest-found set of units whose restoration makes the tests pass.

    ``fails(held)`` runs the failing tests with ``held`` restored and returns
    whether they still fail, or None when the run answers neither (a skip, a
    timeout, an error, no report). Any such probe ends the search with no
    culprit: read as a failure it would steer the search past the unit it
    restored, read as a pass onto it, and either can name a healthy unit.
    The search assumes that restoring more units
    never breaks a passing run (each restored unit is back at a state that
    passed CI); the caller's exact-SHA CI of the next snapshot is the proof.
    Each culprit is found by binary search over a prefix of the remaining
    units: the smallest prefix whose restoration passes ends in a unit that
    is needed. Every probe is measured here, the first one too: taking it
    from an earlier run (the publication step's reproduction) would let a
    flake that failed twice and then passes name the first unit a culprit.
    """
    cache: dict[frozenset[str], bool] = {}

    def probe(held: Iterable[str]) -> bool:
        key = frozenset(held)
        if key not in cache:
            if len(cache) >= max_probes:
                raise _Budget
            outcome = fails(key)
            if outcome is None:
                raise _Ambiguous
            cache[key] = outcome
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
    except _Ambiguous:
        return Diagnosis("ambiguous", probes=len(cache) + 1)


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
# Only the shards whose records the artifacts carry (ci.yml "test",
# "test-heavy" and "live-catalog"): another job's environment (post-cutover
# clock, emulator) is not what the diagnosis reproduces.
_SHARD_JOB = re.compile(r"^(?:test(?:-heavy)?|live-catalog) \(\d+\)$")
_SUMMARY_LINE = re.compile(r"^(FAILED|ERROR) (tests/\S.*?)(?: - .*)?$")
_FAILED_TEST = re.compile(r"^tests/[\w./-]+\.py::.+$")
_FAILED_COLLECTOR = re.compile(r"^tests/[\w./-]+$")


def shards_without_record(failed_jobs: Iterable[str], records: Path) -> list[str]:
    """Failed shards with no record of a failure among the downloads: one
    upload can fail while the others arrive. On a commit that changes only data
    live-catalog runs under the name "test (N)"; when it runs under its own,
    a "test (N)" that failed left a record of its own."""
    def names_a_failure(path: Path) -> bool:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            return bool(record["failed"] or record["collection_errors"])
        except (OSError, ValueError, KeyError, TypeError):
            return False

    failed_jobs = list(failed_jobs)
    alone = not any(job.startswith("live-catalog (") for job in failed_jobs)
    missing = []
    for job in failed_jobs:
        shard = _SHARD_JOB.match(job)
        if shard is None:
            continue
        number = job[job.index("(") + 1:-1]
        names = {"test-heavy": (f"test-failures-heavy-{number}",), "live-catalog": (f"live-failures-{number}",)}.get(
            job[:job.index(" ")], (f"test-failures-{number}", *([f"live-failures-{number}"] if alone else [])))
        if not any(names_a_failure(path) for name in names for path in records.rglob(f"{name}/failures.json")):
            missing.append(job)
    return missing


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


def restore_providers(baseline: Path, slugs: Iterable[str], *, spike: bool) -> None:
    """Put the providers back as a refresh holds them (refresh.py): their
    committed files, and their published routes kept by the hold's own
    functions (_keep_held_routes, then _write_held_snapshot), so a probe runs
    on the tree a hold would leave. SPIKE says whether that hold is in a run
    that holds a price spike, the one case that drops published routes
    already disabled at runtime."""
    from scripts.pricing import refresh

    held = {slug: ["quarantine probe"] for slug in slugs}
    if not held:
        return
    for slug in held:
        refresh._restore_published_files(baseline, slug)
    merged = json.loads(refresh.SNAPSHOT_PATH.read_text(encoding="utf-8"))
    published = json.loads((baseline / refresh.SNAPSHOT_PATH.name).read_text(encoding="utf-8"))
    refresh._keep_held_routes(merged, published, baseline, held, spike=spike)
    refresh._write_held_snapshot(merged, baseline, held)


@dataclass(frozen=True)
class ProbeRun:
    """One offline pytest run of some tests: pytest's exit status, and each
    requested test's outcome in its junit report (passed, failed, error or
    skipped). A test the report does not name exactly once is absent."""

    returncode: int
    outcomes: dict[str, str] = field(default_factory=dict)


Runner = Callable[[list[str], float], ProbeRun | None]


# The leader of a probe's process group: it starts the probe in its own group
# (so the probe and everything it starts share it), its output going nowhere,
# and prints the probe's exit status. It kills the group itself only when its
# stdin from its owner closes, which happens only once the owner has ended:
# it does not exit on its own while its owner lives, and its owner kills the
# group before reaping it, so the group's id is this unreaped leader's pid at
# every kill and cannot name another group by then. An owner killed outright
# (SIGKILL, no finally) closes the stdin too, so its probe still goes.
PROBE_LEADER = """
import os, signal, subprocess, sys, threading


def owner_gone():
    sys.stdin.buffer.read()
    os.killpg(0, signal.SIGKILL)


watcher = threading.Thread(target=owner_gone, daemon=True)
watcher.start()
probe = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
try:
    print(probe.wait(), flush=True)
finally:
    watcher.join()
"""


def _terminate(_signum: int, _frame: FrameType | None) -> None:
    """Python's default SIGTERM, through unwinding: every finally runs. A
    later SIGTERM is ignored so the cleanup can finish."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise SystemExit(TERMINATED)


@contextmanager
def _sigterm_held() -> Iterator[int | None]:
    """SIGTERM waits for the block: it is only recorded meanwhile, then
    delivered once the block has ended, however it ended (an error
    included), to the handler in place before. Python's default becomes
    _terminate, so the owner still exits with TERMINATED; an owner's own
    handler (reproduce's _exit_on_sigterm) is called. Yields a file
    descriptor that turns readable once a SIGTERM is recorded, for a wait in
    the block to end early. Off the main thread no handler can be set, and
    SIGTERM ignored or handled outside Python is left so: nothing changes
    there, and the descriptor is None."""
    owner = signal.getsignal(signal.SIGTERM)
    if (threading.current_thread() is not threading.main_thread()
            or owner is None or owner == signal.SIG_IGN):
        yield None
        return
    taken: list[FrameType | None] = []
    readable, writable = os.pipe()
    os.set_blocking(writable, False)

    def record(_signum: int, frame: FrameType | None) -> None:
        taken.append(frame)
        with suppress(BlockingIOError):
            os.write(writable, b"\0")

    signal.signal(signal.SIGTERM, record)
    try:
        yield readable
    finally:
        # A SIGTERM taken, with Python's default to deliver it to: _terminate
        # ignores any later one, so ignore it from now on. Restoring the
        # default first would let a second SIGTERM, before _terminate runs,
        # kill the owner without a single finally.
        signal.signal(signal.SIGTERM, signal.SIG_IGN if taken and owner == signal.SIG_DFL else owner)
        os.close(readable)
        os.close(writable)
        if taken:
            deliver = _terminate if owner == signal.SIG_DFL else owner
            if callable(deliver):
                deliver(signal.SIGTERM, taken[0])


def _probe_status(leader: subprocess.Popen[bytes], timeout: float, woken: int | None) -> int | None:
    """The probe's exit status as LEADER prints it; None when it has not
    within TIMEOUT seconds, or a SIGTERM came first (WOKEN turned readable)."""
    assert leader.stdout is not None
    out = leader.stdout.fileno()
    watched = [out] if woken is None else [out, woken]
    end = time.monotonic() + timeout
    line = b""
    while not line.endswith(b"\n"):
        left = end - time.monotonic()
        if left <= 0 or out not in select.select(watched, [], [], left)[0]:
            return None
        chunk = os.read(out, 64)
        if not chunk:
            raise OSError(f"the probe's group leader ended without its exit status: {leader.args!r}")
        line += chunk
    return int(line)


def _kill_group(leader: subprocess.Popen[bytes]) -> None:
    """Kill LEADER's process group (LEADER, the probe and whatever is left of
    what it started), then reap LEADER. Until it is reaped here, LEADER's pid
    is still the group's id, so the kill reaches no other group."""
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(leader.pid, signal.SIGKILL)
    with suppress(subprocess.TimeoutExpired):
        leader.communicate(timeout=GROUP_REAP_SECONDS)


def _run_group(
    command: list[str], *, cwd: Path, env: dict[str, str], timeout: float,
) -> subprocess.CompletedProcess[str] | None:
    """Run COMMAND in a process group of its own, under PROBE_LEADER; None
    when it did not finish within TIMEOUT seconds. Its output is not kept:
    callers read its exit status and its junit report. Whatever the exit
    (finished, the timeout, SIGTERM to its owner, any error), the whole
    group is killed once the run ends, not only the process it started:
    uv's pytest, anything pytest started, and anything that outlived them
    never overlap the next run, the job, or a tree already put back.

    The probe runs in a session of its own (it must not get the signals
    meant for its owner), so nothing else would stop it: its owner's default
    SIGTERM skips every finally and leaves it running. SIGTERM is held from
    before the leader starts until its group is killed and reaped
    (_sigterm_held): one taken while the wait runs ends the wait at once,
    and every SIGTERM is delivered only after the cleanup, so none can cut
    the cleanup short or leave a started group without a handle."""
    with _sigterm_held() as woken:
        leader = subprocess.Popen(  # noqa: S603 - this interpreter, leading the probe command
            [sys.executable, "-I", "-c", PROBE_LEADER, *command], cwd=cwd, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
        try:
            status = _probe_status(leader, timeout, woken)
        finally:
            _kill_group(leader)
    return None if status is None else subprocess.CompletedProcess(command, status, "", "")


def _junit_key(node_id: str) -> tuple[str, str]:
    """(classname, name) of NODE_ID's testcase in pytest's junit report: its
    mangle_test_address (_pytest/junitxml.py) with no --junit-prefix. The node
    path becomes a dotted module, the parameters stay as they are."""
    path, bracket, params = node_id.partition("[")
    names = path.split("::")
    names[0] = re.sub(r"\.py$", "", names[0].replace("/", "."))
    names[-1] += bracket + params
    return ".".join(names[:-1]), names[-1]


class _NotPytestsReport(Exception):
    """A junit report declares a DTD or an entity, which pytest never writes."""


def _junit_testcases(data: bytes) -> list[tuple[str, str, str]] | None:
    """(classname, name, outcome) of each testcase element of a junit report,
    in document order; None when it is not well-formed XML or declares a DTD
    or an entity.

    expat reads the encoding itself (a byte order mark, UTF-16 without one,
    an encoding declaration), and the DTD is refused at the parser's own
    doctype event, in whatever encoding it is written, before anything in it
    can define or expand an entity. The outcome is "error", "failed" or
    "skipped" for a testcase with such a child (an xfail is a skip), else
    "passed"."""
    parser = expat.ParserCreate()

    def forbidden(*_args: object) -> None:
        raise _NotPytestsReport

    parser.StartDoctypeDeclHandler = forbidden
    parser.EntityDeclHandler = forbidden
    parser.UnparsedEntityDeclHandler = forbidden
    parser.ExternalEntityRefHandler = forbidden
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    cases: list[tuple[str, str, str]] = []
    # The testcase being read: classname, name, its children's tags, its depth.
    case: list[Any] = []
    depth = 0

    def start(tag: str, attributes: dict[str, str]) -> None:
        nonlocal depth
        if tag == "testcase" and not case:
            case[:] = [attributes.get("classname", ""), attributes.get("name", ""), set(), depth]
        elif case and depth == case[3] + 1:
            case[2].add(tag)
        depth += 1

    def end(_tag: str) -> None:
        nonlocal depth
        depth -= 1
        if case and depth == case[3]:
            classname, name, tags, _ = case
            cases.append((classname, name, next(
                (outcome for tag, outcome in (("error", "error"), ("failure", "failed"), ("skipped", "skipped"))
                 if tag in tags), "passed")))
            case.clear()

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(data, True)
    except (expat.ExpatError, ValueError, LookupError, _NotPytestsReport):
        return None
    return cases


def _junit_outcomes(report: Path, tests: Iterable[str]) -> dict[str, str]:
    """Each of TESTS's outcome in the junit report pytest wrote at REPORT.

    Only the report's testcase elements count, never pytest's output, which a
    test can print anything into. Each test maps to the (classname, name) pytest
    gives its node ID; a testcase with a failure, error or skipped child (an
    xfail is a skip) is not a pass. A test whose testcase is missing, or shared
    with another test or another testcase, is left out, and a report that is
    unreadable or declares a DTD (_junit_testcases) names none."""
    try:
        found = _junit_testcases(report.read_bytes())
    except OSError:
        found = None
    if found is None:
        return {}
    cases: dict[tuple[str, str], list[str]] = {}
    for classname, name, outcome in found:
        cases.setdefault((classname, name), []).append(outcome)
    keys = {test: _junit_key(test) for test in tests}
    shared = {key for key in keys.values() if list(keys.values()).count(key) > 1}
    return {test: cases[key][0] for test, key in keys.items()
            if key not in shared and len(cases.get(key, [])) == 1}


def _pytest(tests: list[str], timeout: float = PROBE_TIMEOUT_SECONDS) -> ProbeRun | None:
    """The tests run on the working tree, offline and without secrets; None
    when they did not finish within TIMEOUT seconds."""
    env = {name: os.environ[name] for name in PROBE_ENV_KEEP if name in os.environ}
    env["TR_TEST_CATALOG"] = "live"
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
    # Outcomes come from the junit report, never from pytest's output, which a
    # test can print anything into. --junit-prefix= undoes any configured
    # prefix, so each testcase is named as _junit_key expects.
    report = Path(home) / "probe-junit.xml"
    command = ["uv", "run", "--frozen", "python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-m", PROBE_MARKERS,
               f"--junitxml={report}", "--junit-prefix=", "--", *tests]
    try:
        result = _run_group(command, cwd=ROOT, env=env, timeout=timeout)
        return None if result is None else ProbeRun(result.returncode, _junit_outcomes(report, tests))
    finally:
        shutil.rmtree(home, ignore_errors=True)


def tests_fail(
    tests: list[str], run: Runner | None = None, timeout: float = PROBE_TIMEOUT_SECONDS,
) -> bool | None:
    """Whether the tests fail on the working tree, run offline.

    True only when pytest ran them (exit 1) and its junit report records one
    of them failed (not an error: a setup error offline can be this machine's,
    not the data's); False when pytest passed (exit 0). Anything else is
    unknown (None): a timeout, a collection or usage error, no test collected,
    a failure the report does not give one of these tests.
    """
    result = (run if run is not None else _pytest)(tests, timeout)
    if result is None:
        return None
    if result.returncode == 0:
        return False
    if result.returncode == 1 and any(result.outcomes.get(test) == "failed" for test in tests):
        return True
    return None


def tests_pass(tests: list[str], *, timeout: float = PROBE_TIMEOUT_SECONDS, run: Runner | None = None) -> bool:
    """Whether every one of the tests ran and passed on the working tree.

    pytest must exit 0 and its junit report must record each of them passed.
    A test that skips (it needs a database this machine lacks, say), xfails,
    is deselected or no longer exists is not a pass, nor is a timeout or any
    error: the quarantine stays.
    """
    result = (run if run is not None else _pytest)(tests, timeout)
    return (result is not None and result.returncode == 0
            and bool(tests) and all(result.outcomes.get(test) == "passed" for test in tests))


def probe_fails(tests: list[str], run: Runner | None = None,
                timeout: float = PROBE_TIMEOUT_SECONDS) -> bool | None:
    """One run of the tests, read both ways: True when pytest reports one of
    them failed (tests_fail), False when every one of them ran and passed
    (tests_pass), None for anything else."""
    result = (run if run is not None else _pytest)(tests, timeout)

    def same(_tests: list[str], _timeout: float) -> ProbeRun | None:
        return result

    if tests_fail(tests, same) is True:
        return True
    return False if tests_pass(tests, run=same) else None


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


def _git(*args: str) -> None:
    """A fixed git command on ROOT, with SIGTERM held until it has ended
    (_sigterm_held). Unwinding inside subprocess.run would SIGKILL git, and a
    read-tree or reset killed that way can leave the index locked and the
    tree half written; the put-back in _published_tree's finally would not
    even start. The publication step's timeout(1) signals git too, and git
    stops cleanly on SIGTERM."""
    with _sigterm_held():
        subprocess.run(["git", *args], cwd=ROOT, capture_output=True,  # noqa: S603, S607 - fixed git invocations
                       timeout=GIT_TIMEOUT_SECONDS, check=True)


@contextmanager
def _published_tree(sha: str) -> Iterator[None]:
    """The tracked files as SHA's parent has them: the published catalog the
    snapshot commit SHA replaced, under the same code. HEAD does not move;
    the files are put back to SHA afterwards, whatever happens. A SIGTERM
    during either git command waits for it (_git), so a SIGTERM taken while
    the files are put back still lets them be put back, then exits. One that
    comes just before _git holds it (reproduce's handler still in place)
    raises SystemExit before the put-back starts; that handler already
    ignores any later SIGTERM, so the put-back then runs again, whole,
    before the exit goes on."""
    try:
        _git("read-tree", "-u", "--reset", f"{sha}^")
        yield
    finally:
        try:
            _git("reset", "-q", "--hard", sha)
        except SystemExit:
            _git("reset", "-q", "--hard", sha)
            raise


def reproduce(
    repo: str, ci_run: str, sha: str, *,
    fetch_log: Callable[[str, str], str | None] = _failed_log,
    tree_is: Callable[[str], bool] = _tree_is,
    run: Runner | None = None,
    published_tree: Callable[[str], AbstractContextManager[object]] = _published_tree,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Whether the failed tests of CI run CI_RUN fail again offline on SHA
    because of SHA's data.

    The publication step asks this when the snapshot's CI run fails for the
    first time, before it reruns the failed jobs. REPRODUCED needs both:
    pytest, run on exactly SHA's tree, reports a test the CI log names as
    FAILED again; and every one of those tests passes on the published data
    SHA replaced (``tests_pass`` on SHA's parent). The failure is then the
    fresh data's, deterministic, and a rerun cannot pass, so the step goes
    straight to the quarantine. A test that fails offline whatever the data
    (it needs this machine's missing environment) is not reproduced by the
    second run. NOT_REPRODUCED (they all passed on SHA: a flake) and
    NOT_CHECKED (anything that stops a clean answer, including the
    REPRODUCE_BUDGET_SECONDS running out) rerun the failed jobs as before.
    """
    deadline = clock() + REPRODUCE_BUDGET_SECONDS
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
    left = deadline - clock()
    verdict = tests_fail(tests, run, timeout=min(PROBE_TIMEOUT_SECONDS, left)) if left > 0 else None
    print(f"Offline on the snapshot: {({True: 'fails', False: 'passes', None: 'unknown'})[verdict]}")
    if verdict is not True:
        return NOT_REPRODUCED if verdict is False else NOT_CHECKED
    left = deadline - clock()
    if left <= 0:
        print("No time left to run them on the published data; not reproduced.")
        return NOT_CHECKED
    with published_tree(sha):
        control = tests_pass(tests, timeout=min(PROBE_TIMEOUT_SECONDS, left), run=run)
    print(f"Offline on the published data: {'passes' if control else 'does not pass'}")
    if not control:
        print("They do not pass without the fresh data either; the failure may be this machine's.")
        return NOT_CHECKED
    return REPRODUCED


def _exit_on_sigterm() -> None:
    """Exit with NOT_CHECKED on SIGTERM, through Python's unwinding.

    The publication step stops a reproduction that runs too long with
    timeout(1), whose SIGTERM by default kills Python at once: no finally runs,
    so _published_tree would leave the published files in the snapshot's tree.
    Raising instead runs every finally (the tree is put back, the probe's
    process group killed); a second SIGTERM is ignored so the cleanup can
    finish. The step still resets the tree after any exit, SIGKILL included."""
    def stop(_signum: int, _frame: object) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise SystemExit(NOT_CHECKED)

    signal.signal(signal.SIGTERM, stop)


def diagnose(baseline: Path, tests: list[str], run: Runner | None = None, *, spike: bool) -> Diagnosis:
    """Find the providers to quarantine; leaves the working tree as it found it.

    Each probe restores providers by the hold rule of the refresh that wrote
    the snapshot: SPIKE says whether that run held a price spike
    (record_spike_holds), in which case its holds dropped the held providers'
    published routes already disabled at runtime and the probes drop them
    too. The run's own holds (its spike holds among them) stay as the
    snapshot has them in every probe.

    Each probe is read from pytest's junit report. The tests fail only as
    step 1's reproduction reads a failure (tests_fail: pytest reports one of
    them failed), and pass only when every one of them ran and passed
    (tests_pass). A probe that is neither (a skip, a report that names a test
    not at all, a timeout, an error) ends the diagnosis as "ambiguous", with
    nothing quarantined, wherever in the search it comes.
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

        def fails(held: frozenset[str]) -> bool | None:
            refresh._restore_all_published_files(current)
            # By the rule of the run whose snapshot failed: a restored
            # provider no longer differs from what that run would have
            # published holding it, so only its fresh data can be what a
            # probe tests. The recompute that holds a quarantined provider
            # may hold a spike or not; its snapshot goes through the
            # exact-SHA CI gate again either way.
            restore_providers(baseline, sorted(held), spike=spike)
            outcome = probe_fails(tests, run)
            verdict = {True: "fails", False: "passes", None: "neither fails nor passes"}[outcome]
            print(f"  probe restoring {sorted(held) if len(held) < 6 else f'{len(held)} providers'}: "
                  f"{verdict}", flush=True)
            return outcome

        return find_culprits(units, fails)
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
    prune.add_argument("--lifted", type=Path,
                       help="this run's lift record; give it only when this run's snapshot was published")
    run = sub.add_parser("diagnose", help="quarantine the providers that failed snapshot CI")
    run.add_argument("--baseline", type=Path, required=True,
                     help="directory with the published snapshot, provider_models/ and parsers/")
    run.add_argument("--failures", type=Path, required=True, help="downloaded test-failures-* records")
    run.add_argument("--state", type=Path, required=True, help="this run's loaded quarantine state")
    run.add_argument("--out", type=Path, required=True, help="state to save for the next run")
    run.add_argument("--ci-run", required=True)
    run.add_argument("--spike-holds", type=Path, required=True,
                     help="the spike holds the refresh recorded (TR_PRICE_SPIKE_HOLDS)")
    from_log = sub.add_parser("failures-from-log",
                              help="write the failure record pytest's summary in a CI log implies")
    from_log.add_argument("log", type=Path, help="output of gh run view --log-failed")
    from_log.add_argument("out", type=Path, help="failures.json to write")
    unrecorded = sub.add_parser("shards-without-record",
                                help="print the failed shards, from job names on stdin, whose record is not in DIR")
    unrecorded.add_argument("records", type=Path)
    again = sub.add_parser("reproduce", help="exit 0 only if a CI run's failed tests fail again offline")
    again.add_argument("--repo", required=True)
    again.add_argument("--ci-run", required=True)
    again.add_argument("--sha", required=True, help="the commit the CI run tested; must be checked out")
    args = parser.parse_args(argv)
    now = datetime.now(UTC)

    if args.command == "reproduce":
        _exit_on_sigterm()
        try:
            return reproduce(args.repo, args.ci_run, args.sha)
        except Exception as exc:  # noqa: BLE001 - any error reruns the failed jobs as before
            print(f"Could not reproduce ci run {args.ci_run}: {type(exc).__name__}: {exc}")
            return NOT_CHECKED

    if args.command == "shards-without-record":
        for job in shards_without_record(sys.stdin.read().splitlines(), args.records):
            print(job)
        return 0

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
        dump_state(args.out, without(active(load_state(args.state), now), args.lifted))
        return 0

    tests, collection_errors = failed_tests(args.failures)
    if collection_errors:
        print(f"Collection errors {collection_errors[:5]}: not attributable to provider data; nothing quarantined.")
        return 3
    holds = spike_holds(args.spike_holds)
    if holds is None:
        print(f"The refresh's spike holds ({args.spike_holds}) cannot be read, so its hold rule is unknown "
              "and providers cannot be restored as it held them; nothing quarantined.")
        return 3
    if holds:
        print(f"The refresh held price spikes ({', '.join(holds)}): providers are restored as its holds "
              "kept them, without the published routes already disabled at runtime.")
    print(f"Reproducing {len(tests)} failed test(s) from ci run {args.ci_run}:")
    for test in tests[:20]:
        print(f"  {test}")
    result = diagnose(args.baseline, tests, spike=bool(holds))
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
    from trusted_router import refreshed_data

    refreshed_data.require_checkout_of(__file__)
    sys.exit(main())
