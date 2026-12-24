"""Snapshots pending winner packs, waits for them to finish, and reconciles
settle winners against authorization rows and edge wire counts
(docs/design/fast-admission-terminals.md, section 8, steps 10 and 11;
docs/runbooks/fastpath-deploy.md, "Raising the settle route weight", step 5).

    settle_winners.py pending OUTPUT
    settle_winners.py wait INPUT
    settle_winners.py reconcile --start S --end E --through T --comparison FILE --apart FILE --wires FILE [--edge-answers]

Every Spanner read uses gcloud at low priority with a 15 second timeout on a
named index or primary key, and pads rows whose trailing NULL values gcloud
leaves out. No request or authorization body leaves the store except winner
packs.

`pending` pages every pending pack key (workspace_id, lease_id, commit_version)
from `tr_lease_winners` through index `tr_lease_winners_by_work` where
`work_done_at IS NULL` and writes the list atomically to OUTPUT.

`wait` reads each key from INPUT by primary key on `tr_lease_winners` in
batches of 50 until every snapshotted pack has `work_done_at` set, and confirms
`tr_lease_quarantine` is empty. When both hold, it prints `wait_ended_at`,
which is two minutes after the later of the database's current time and the
latest `work_done_at` read, rounded up to a whole UTC second, for `--through`.

`reconcile` checks every finished winner pack with `work_done_at` from two
minutes before `--start` through `--through`. The day is `--start` (a UTC time
at a whole second) to `--end` (24 hours later). It first pages through index
`tr_lease_winners_by_work` for keys, `work_done_at`, and `BYTE_LENGTH(pack)`
only, leaving out the packs that hold no winner (most of a day's), refuses any pack over 8 MiB, and then reads the packs by primary key in
groups whose raw pack lengths sum to at most 4 MiB (reading any single pack
between 4 MiB and 8 MiB alone).

For every settle winner in those packs it reads `tr_lease_record` by primary
key `(authorization_id, 'generation')` in batches of 500, projecting only the
row authorization id, record version, and load-generator shape so no record
body leaves the store. Load-generator records ({boot, charge, request} with
empty or `sync` origin) are counted as `load` and excluded from everything
else. Every other settle winner's row and every row id in `--apart` is read by
primary key from `tr_gateway_authorization` in batches of 500, projecting
`JSON_QUERY(payload, '$.lease_mark')` so the payload mark's JSON type is kept.

Before running any Spanner read, `reconcile` verifies `--comparison` (the JSON
printed by `comparison_day.py --of settle`) passed for the exact `[--start,
--end)` day and matches `--apart` in both count and SHA-256 digest, and sums
the per-minute `fastpath edge settles:` wire lines in `--wires`.

Any duplicate winner across packs, missing or unreadable `work.acked`, missing
or mismatched lease record or authorization row (including any row named in
`--apart`), duplicate row claim, short record (no `v`) with a pack origin or
marked row, payload `lease_mark` that is neither a string nor absent/null,
disagreeing or non-`settle` mark, disallowed origin on a winner or apart row,
mismatched winning origin on a marked row, marked row not finalized as
`settled`, or unmarked row carrying `settle_origins` or any finalization other
than open or `settled` is a problem. Without `--edge-answers`, an `edge` origin
anywhere is a problem; with `--edge-answers`, `edge` is allowed on marked rows
only and is covered by the `async_v1` wire.

A valid non-load winner enters the day's counts only when both its `acked` and
its pack's `work_done_at` are at or after `--start` and its `acked` is before
`--end`, so every counted winner lies in the windows checked by `close_off.py
windows`. Other valid winners read in the window are still checked and counted
as `out_of_day_winners`. Counted winners acknowledged in the last 60 seconds
before `--end` are also counted in `late_band` and `unmarked_late_band`.

With each day count less its own late band, `reconcile` checks that each of the
`older`, `sync`, and `async_v1` wires covers the marked winners of its origin
(`async_v1` and `edge` together when `--edge-answers` is set), and that the sum
of all edge wires (`older`, `sync`, `async_v1`, and `other`, excluding
`no_rules` which double-counts `async_v1`) is at least all day winners
together, marked and unmarked, except those whose winning origin is `drain`.

Exit 0 means the check passed, exit 1 means the check ran and found problems or
pending work (printing counts and at most 20 problems as JSON), and exit 2
means a refused input, oversized pack, or failed read (printing a plain message
to stderr and nothing to stdout).
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from close_off import Refused, read_apart_ids
else:
    try:
        from scripts.fastpath.close_off import Refused, read_apart_ids
    except ImportError:  # pragma: no cover - direct script or spec_from_file_location
        _sibling_dir = str(Path(__file__).resolve().parent)
        if _sibling_dir not in sys.path:
            sys.path.insert(0, _sibling_dir)
        from close_off import Refused, read_apart_ids

SPANNER_DATABASE = "trusted-router"
SPANNER_INSTANCE = "trusted-router-nam6"
SPANNER_PROJECT = "quill-cloud-proxy"
SQL_TIMEOUT = "15s"

WS_RE = re.compile(r"^[A-Za-z0-9_./:@+\-]{1,64}$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
WHOLE_UTC_RE = re.compile(r"^([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}:[0-9]{2}:[0-9]{2})Z$")
TS_RE = re.compile(
    r"^([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?Z$"
)
INT_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
WIRE_LINE_RE = re.compile(r"fastpath edge settles:.*\bwires=(\{[^{}]*\})")

EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
NS_PER_SECOND = 1_000_000_000
DAY_NS = 86_400 * NS_PER_SECOND
SKEW_NS = 120 * NS_PER_SECOND
BAND_NS = 60 * NS_PER_SECOND

PENDING_PAGE = 500
WAIT_CHUNK = 50
PACK_INDEX_PAGE = 1000
# What the auditor writes for a round that settled nothing, most of a day's packs.
# Only these very bytes are left out, so a pack of any other shape is still read.
EMPTY_PACK = '{"v":1,"winners":[]}'
PACK_GROUP_MAX_BYTES = 4 * 1024 * 1024
PACK_SINGLE_MAX_BYTES = 8 * 1024 * 1024
# Spanner refuses a statement of more than 1000 functions, and a key takes up to six.
PACK_GROUP_MAX_KEYS = 150
KEY_CHUNK = 500
MAX_PROBLEMS = 20

STEP10_ORIGINS = frozenset({"async_v1", "older", "sync", "drain"})
STEP11_ORIGINS = STEP10_ORIGINS | frozenset({"edge"})
KNOWN_WIRES = frozenset({"older", "sync", "async_v1", "other", "no_rules"})
# fastpath/internal/edge/settle.go: settleWire assigns every request to one of
# these four disjoint wires; no_rules is incremented alongside async_v1.
EDGE_COUNTED_WIRES = ("older", "sync", "async_v1", "other")


class PackEntry(NamedTuple):
    ws: str
    lease: str
    ver: int
    work_done_ns: int
    pack_bytes: int

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.ws, self.lease, self.ver)


class SettleWinner(NamedTuple):
    ws: str
    lease: str
    origin: str
    acked_ns: int | None
    work_done_ns: int


def _loads_strict(text: str, what: str) -> Any:
    def reject_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise Refused(f"{what}: duplicate JSON key {k!r}")
            out[k] = v
        return out

    def reject_const(token: str) -> Any:
        raise Refused(f"{what}: non-standard JSON constant {token!r}")

    try:
        return json.loads(text, object_pairs_hook=reject_dups, parse_constant=reject_const)
    except ValueError as exc:
        raise Refused(f"{what}: invalid JSON") from exc


def parse_ts_ns(raw: object) -> int | None:
    """Parse a UTC RFC 3339 timestamp with optional fractional seconds into
    nanoseconds since the Unix epoch."""
    if not isinstance(raw, str):
        return None
    m = TS_RE.fullmatch(raw)
    if not m:
        return None
    date_part, time_part, frac = m.groups()
    try:
        base = dt.datetime.fromisoformat(f"{date_part}T{time_part}+00:00")
    except ValueError:
        return None
    if base.year < 1970:
        return None
    delta = base - EPOCH
    return (delta.days * 86400 + delta.seconds) * NS_PER_SECOND + int((frac or "").ljust(9, "0"), 10)


def parse_whole_utc_ns(raw: object) -> int | None:
    """Parse a whole-second UTC timestamp (YYYY-MM-DDTHH:MM:SSZ) into
    nanoseconds since the Unix epoch."""
    if not isinstance(raw, str) or not WHOLE_UTC_RE.fullmatch(raw):
        return None
    return parse_ts_ns(raw)


def format_utc_ns(ns: int) -> str:
    secs, frac = divmod(ns, NS_PER_SECOND)
    base = (EPOCH + dt.timedelta(seconds=secs)).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{base}.{frac:09d}Z" if frac else f"{base}Z"


def ceil_utc(ns: int) -> str:
    secs, rem = divmod(ns, NS_PER_SECOND)
    if rem:
        secs += 1
    return (EPOCH + dt.timedelta(seconds=secs)).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_non_negative_int(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str) and INT_RE.fullmatch(raw):
        return int(raw, 10)
    return None


def parse_pack_key(ws: object, lease: object, ver: object, *, label: str) -> tuple[str, str, int]:
    ver_int = parse_non_negative_int(ver)
    if (
        not isinstance(ws, str)
        or not WS_RE.fullmatch(ws)
        or not isinstance(lease, str)
        or not ID_RE.fullmatch(lease)
        or ver_int is None
    ):
        raise Refused(f"invalid {label}: {(ws, lease, ver)!r}")
    return ws, lease, ver_int


def run_sql(sql: str) -> list[dict[str, Any]]:
    """Run one low-priority SQL query through gcloud and pad any trailing NULLs
    that gcloud leaves off a row."""
    cmd = [
        "gcloud",
        "spanner",
        "databases",
        "execute-sql",
        SPANNER_DATABASE,
        f"--instance={SPANNER_INSTANCE}",
        f"--project={SPANNER_PROJECT}",
        "--priority=low",
        f"--timeout={SQL_TIMEOUT}",
        "--format=json",
        f"--sql={sql}",
    ]
    try:
        out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout  # noqa: S603
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        suffix = f": {detail}" if detail else ""
        raise Refused(f"gcloud execute-sql exited {exc.returncode}{suffix}") from exc
    if not out.strip():
        return []
    try:
        data = json.loads(out)
    except ValueError as exc:
        raise Refused("gcloud execute-sql returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise Refused("gcloud execute-sql returned a non-object JSON value")
    if "rows" not in data:
        return []
    try:
        cols = [f["name"] for f in data["metadata"]["rowType"]["fields"]]
    except (KeyError, TypeError) as exc:
        raise Refused("gcloud execute-sql response is missing column metadata") from exc
    rows_out: list[dict[str, Any]] = []
    for row in data["rows"]:
        if not isinstance(row, list) or len(row) > len(cols):
            raise Refused(f"sql row has unexpected shape for {len(cols)} columns")
        # gcloud leaves trailing NULL values off a row.
        rows_out.append(dict(zip_longest(cols, row)))
    return rows_out


def read_settle_comparison(text: str, what: str = "comparison") -> tuple[int, str, int, int]:
    """Read the successful comparison_day.py --of settle JSON output and return
    (apart_count, apart_sha256, start_ns, end_ns)."""
    data = _loads_strict(text, what)
    if not isinstance(data, dict):
        raise Refused(f"{what}: not a JSON object")
    if data.get("of") != "settle":
        raise Refused(f"{what}: not a settle comparison result")
    if data.get("whole") is not True or data.get("counts") is not True:
        raise Refused(f"{what}: comparison did not pass")
    faults = data.get("faults")
    if type(faults) is not int or faults != 0 or data.get("wrong") != {}:
        raise Refused(f"{what}: comparison reported faults or wrong ends")
    apart_count = data.get("apart")
    if type(apart_count) is not int or apart_count < 0:
        raise Refused(f"{what}: missing non-negative apart count")
    apart_sha256 = data.get("apart_sha256")
    if not isinstance(apart_sha256, str) or not SHA256_RE.fullmatch(apart_sha256):
        raise Refused(f"{what}: missing valid apart_sha256")
    if apart_count == 0 and apart_sha256 != hashlib.sha256(b"").hexdigest():
        raise Refused(f"{what}: apart_sha256 does not match an empty apart list")
    start_ns = parse_whole_utc_ns(data.get("start"))
    if start_ns is None:
        raise Refused(f"{what}: missing valid whole-second UTC start timestamp")
    end_ns = parse_whole_utc_ns(data.get("end"))
    if end_ns is None:
        raise Refused(f"{what}: missing valid whole-second UTC end timestamp")
    if end_ns <= start_ns:
        raise Refused(f"{what}: end timestamp is not after start")
    return apart_count, apart_sha256, start_ns, end_ns


def read_verified_apart(
    comparison_text: str,
    apart_text: str,
    *,
    day_start_ns: int,
    day_end_ns: int,
) -> list[str]:
    """Verify the comparison JSON against the day and the apart file, and
    return the row authorization ids to look up."""
    expected_apart, expected_sha256, comp_start_ns, comp_end_ns = read_settle_comparison(
        comparison_text
    )
    if comp_start_ns != day_start_ns or comp_end_ns != day_end_ns:
        raise Refused("comparison window does not match --start and --end")
    apart_lines = read_apart_ids(apart_text.splitlines())
    if len(apart_lines) != expected_apart:
        raise Refused(
            f"apart file has {len(apart_lines)} authorizations, "
            f"but comparison reported {expected_apart}"
        )
    actual_sha256 = hashlib.sha256(
        "".join(f"{one}\n" for one in apart_lines).encode("utf-8")
    ).hexdigest()
    if actual_sha256 != expected_sha256:
        raise Refused("apart file does not match comparison apart_sha256")
    row_ids: list[str] = []
    for aid in apart_lines:
        if aid == "-":
            continue
        if not ID_RE.fullmatch(aid):
            raise Refused(f"invalid authorization_id in apart file: {aid!r}")
        row_ids.append(aid)
    return row_ids


def read_wires(lines: Iterable[str]) -> Counter[str]:
    """Sum the per-minute edge wire counts from fastpath edge settles lines."""
    wires: Counter[str] = Counter()
    for lineno, raw in enumerate(lines, 1):
        if not raw.strip():
            continue
        m = WIRE_LINE_RE.search(raw)
        if not m:
            raise Refused(f"wires line {lineno}: missing fastpath edge settles wires object")
        obj = _loads_strict(m.group(1), f"wires line {lineno}")
        if not isinstance(obj, dict):
            raise Refused(f"wires line {lineno}: wires value is not a JSON object")
        for key, val in obj.items():
            if not isinstance(key, str) or key not in KNOWN_WIRES:
                raise Refused(f"wires line {lineno}: unknown wire {key!r}")
            if type(val) is not int or val < 0:
                raise Refused(
                    f"wires line {lineno}: wire {key!r} count is not a non-negative integer"
                )
            wires[key] += val
    return wires


def decode_payload_mark(raw: object) -> tuple[bool, str | None]:
    """Decode JSON_QUERY(payload, '$.lease_mark') preserving JSON type.
    Returns (True, str | None) for an absent/null member or JSON string, and
    (False, None) for any other JSON type or unreadable value."""
    if raw is None:
        return True, None
    if not isinstance(raw, str):
        return False, None
    try:
        val = json.loads(raw)
    except ValueError:
        return False, None
    if val is None or isinstance(val, str):
        return True, val
    return False, None


def group_packs(entries: Sequence[PackEntry]) -> list[list[PackEntry]]:
    """Group pack entries for primary-key reads so each multi-pack group's raw
    pack lengths sum to at most 4 MiB, reading a single pack in (4 MiB, 8 MiB]
    alone and refusing any pack over 8 MiB."""
    groups: list[list[PackEntry]] = []
    current: list[PackEntry] = []
    current_bytes = 0
    for entry in entries:
        if entry.pack_bytes > PACK_SINGLE_MAX_BYTES:
            raise Refused(
                f"pack {entry.key!r} is {entry.pack_bytes} bytes, "
                f"over the 8 MiB limit for gcloud execute-sql"
            )
        if entry.pack_bytes > PACK_GROUP_MAX_BYTES:
            if current:
                groups.append(current)
                current = []
                current_bytes = 0
            groups.append([entry])
            continue
        if current and (
            current_bytes + entry.pack_bytes > PACK_GROUP_MAX_BYTES
            or len(current) >= PACK_GROUP_MAX_KEYS
        ):
            groups.append(current)
            current = []
            current_bytes = 0
        current.append(entry)
        current_bytes += entry.pack_bytes
    if current:
        groups.append(current)
    return groups


def _pack_key_predicate(keys: Sequence[tuple[str, str, int]]) -> str:
    return " OR ".join(
        f"(workspace_id = '{ws}' AND lease_id = '{lease}' AND commit_version = {ver})"
        for ws, lease, ver in keys
    )


def cmd_pending(output_path: Path) -> dict[str, Any]:
    keys: list[list[object]] = []
    cursor: tuple[str, str, int] | None = None
    while True:
        if cursor is None:
            where = "work_done_at IS NULL"
        else:
            ws, lease, ver = cursor
            where = (
                "work_done_at IS NULL "
                f"AND (workspace_id > '{ws}' OR (workspace_id = '{ws}' "
                f"AND (lease_id > '{lease}' OR (lease_id = '{lease}' AND commit_version > {ver}))))"
            )
        rows = run_sql(
            "SELECT workspace_id, lease_id, commit_version "  # noqa: S608
            "FROM tr_lease_winners@{FORCE_INDEX=tr_lease_winners_by_work} "
            f"WHERE {where} "
            "ORDER BY workspace_id, lease_id, commit_version "
            f"LIMIT {PENDING_PAGE}"
        )
        last_key: tuple[str, str, int] | None = None
        for row in rows:
            ws, lease, ver = parse_pack_key(
                row.get("workspace_id"),
                row.get("lease_id"),
                row.get("commit_version"),
                label="pending pack key",
            )
            keys.append([ws, lease, ver])
            last_key = (ws, lease, ver)
        if len(rows) < PENDING_PAGE:
            break
        cursor = last_key

    tmp_path = output_path.with_name(output_path.name + ".tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(keys, handle, indent=2)
        os.replace(tmp_path, output_path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise
    return {"pending_snapshot": len(keys)}


def cmd_wait(input_path: Path) -> tuple[dict[str, Any], int]:
    raw_text = input_path.read_text(encoding="utf-8", errors="strict")
    raw_keys = _loads_strict(raw_text, str(input_path))
    if not isinstance(raw_keys, list):
        raise Refused(f"{input_path}: expected a JSON list of pending pack keys")
    keys: list[tuple[str, str, int]] = []
    for item in raw_keys:
        if not isinstance(item, list) or len(item) != 3:
            raise Refused(f"invalid key in {input_path}: {item!r}")
        keys.append(parse_pack_key(item[0], item[1], item[2], label=f"key in {input_path}"))

    done: set[tuple[str, str, int]] = set()
    max_done_ns = 0
    for i in range(0, len(keys), WAIT_CHUNK):
        batch = keys[i : i + WAIT_CHUNK]
        pred = _pack_key_predicate(batch)
        rows = run_sql(
            "SELECT workspace_id, lease_id, commit_version, work_done_at "  # noqa: S608
            f"FROM tr_lease_winners WHERE {pred}"
        )
        for row in rows:
            key = parse_pack_key(
                row.get("workspace_id"),
                row.get("lease_id"),
                row.get("commit_version"),
                label="winner row key",
            )
            done_at = row.get("work_done_at")
            if done_at is not None:
                done_ns = parse_ts_ns(done_at)
                if done_ns is None:
                    raise Refused(f"unreadable work_done_at: {done_at!r}")
                if done_ns > max_done_ns:
                    max_done_ns = done_ns
                done.add(key)

    still_pending = [list(k) for k in keys if k not in done]
    quarantined = run_sql(
        "SELECT authorization_id, reason, quarantined_at "
        "FROM tr_lease_quarantine ORDER BY authorization_id LIMIT 100"
    )
    now_rows = run_sql("SELECT CURRENT_TIMESTAMP() AS now")
    now_ns = parse_ts_ns(now_rows[0].get("now")) if len(now_rows) == 1 else None
    if now_ns is None:
        raise Refused("unreadable database time")
    wait_ended_at = (
        None if (still_pending or quarantined) else ceil_utc(max(now_ns, max_done_ns) + SKEW_NS)
    )
    out = {
        "checked": len(keys),
        "still_pending": len(still_pending),
        "pending_sample": still_pending[:10],
        "quarantined": len(quarantined),
        "quarantined_sample": quarantined[:10],
        "wait_ended_at": wait_ended_at,
    }
    return out, (1 if (still_pending or quarantined) else 0)


def cmd_reconcile(
    *,
    start: str,
    end: str,
    through: str,
    comparison_path: Path,
    apart_path: Path,
    wires_path: Path,
    edge_answers: bool,
) -> tuple[dict[str, Any], int]:
    day_start_ns = parse_whole_utc_ns(start)
    if day_start_ns is None:
        raise Refused(f"invalid --start (must be UTC at a whole second): {start!r}")
    day_end_ns = parse_whole_utc_ns(end)
    if day_end_ns is None or day_end_ns - day_start_ns != DAY_NS:
        raise Refused(f"invalid --end (must be --start + 24h at a whole second): {end!r}")
    t_ns = parse_ts_ns(through)
    if t_ns is None or t_ns < day_end_ns:
        raise Refused(f"invalid --through (must be UTC at or after --end): {through!r}")

    comparison_text = comparison_path.read_text(encoding="utf-8", errors="strict")
    apart_text = apart_path.read_text(encoding="utf-8", errors="strict")
    apart_ids = read_verified_apart(
        comparison_text,
        apart_text,
        day_start_ns=day_start_ns,
        day_end_ns=day_end_ns,
    )
    wires_text = wires_path.read_text(encoding="utf-8", errors="strict")
    wires = read_wires(wires_text.splitlines())

    read_start_ns = day_start_ns - SKEW_NS
    read_start = format_utc_ns(read_start_ns)
    late_start_ns = day_end_ns - BAND_NS
    allowed_origins = STEP11_ORIGINS if edge_answers else STEP10_ORIGINS

    # Step 1: page through the work_done_at index for keys and pack sizes only.
    pack_entries: list[PackEntry] = []
    cursor: tuple[str, str, str, int] | None = None
    while True:
        if cursor is None:
            where = (
                f"work_done_at >= TIMESTAMP '{read_start}' "
                f"AND work_done_at <= TIMESTAMP '{through}'"
            )
        else:
            at, ws, lease, ver = cursor
            where = (
                f"work_done_at >= TIMESTAMP '{at}' "
                f"AND work_done_at <= TIMESTAMP '{through}' "
                f"AND (work_done_at > TIMESTAMP '{at}' OR workspace_id > '{ws}' "
                f"OR (workspace_id = '{ws}' AND (lease_id > '{lease}' "
                f"OR (lease_id = '{lease}' AND commit_version > {ver}))))"
            )
        rows = run_sql(
            "SELECT workspace_id, lease_id, commit_version, work_done_at, "  # noqa: S608
            "BYTE_LENGTH(pack) AS pack_bytes "
            "FROM tr_lease_winners@{FORCE_INDEX=tr_lease_winners_by_work} "
            f"WHERE {where} AND pack != b'{EMPTY_PACK}' "
            "ORDER BY work_done_at, workspace_id, lease_id, commit_version "
            f"LIMIT {PACK_INDEX_PAGE}"
        )
        for row in rows:
            ws, lease, ver = parse_pack_key(
                row.get("workspace_id"),
                row.get("lease_id"),
                row.get("commit_version"),
                label="pack lease key",
            )
            at_val = row.get("work_done_at")
            done_ns = parse_ts_ns(at_val)
            if done_ns is None or done_ns < read_start_ns or done_ns > t_ns:
                raise Refused(f"invalid work_done_at on pack {(ws, lease, ver)!r}: {at_val!r}")
            size_val = parse_non_negative_int(row.get("pack_bytes"))
            if size_val is None:
                raise Refused(
                    f"invalid pack_bytes on pack {(ws, lease, ver)!r}: {row.get('pack_bytes')!r}"
                )
            pack_entries.append(PackEntry(ws, lease, ver, done_ns, size_val))
        if len(rows) < PACK_INDEX_PAGE:
            break
        last_row = rows[-1]
        last_entry = pack_entries[-1]
        cursor = (str(last_row["work_done_at"]), last_entry.ws, last_entry.lease, last_entry.ver)

    # Step 2: read pack bodies by primary key in size-bounded groups.
    pack_groups = group_packs(pack_entries)
    seen_winners: dict[str, tuple[str, str]] = {}
    winners: dict[str, SettleWinner] = {}
    problems: list[str] = []

    for group in pack_groups:
        pred = _pack_key_predicate([entry.key for entry in group])
        fetched_rows = run_sql(
            "SELECT workspace_id, lease_id, commit_version, "  # noqa: S608
            "SAFE_CONVERT_BYTES_TO_STRING(pack) AS pack_json "
            f"FROM tr_lease_winners WHERE {pred}"
        )
        by_key: dict[tuple[str, str, int], object] = {}
        for row in fetched_rows:
            key = parse_pack_key(
                row.get("workspace_id"),
                row.get("lease_id"),
                row.get("commit_version"),
                label="pack row key",
            )
            if key in by_key:
                raise Refused(f"duplicate pack returned for key {key!r}")
            by_key[key] = row.get("pack_json")
        expected_keys = {entry.key for entry in group}
        if set(by_key) != expected_keys:
            missing = sorted(expected_keys - set(by_key))
            extra = sorted(set(by_key) - expected_keys)
            raise Refused(f"pack read key mismatch (missing={missing[:5]!r}, extra={extra[:5]!r})")
        for entry in group:
            pack_raw = by_key[entry.key]
            if not isinstance(pack_raw, str):
                raise Refused(f"unreadable pack {entry.key!r}")
            try:
                pack = json.loads(pack_raw)
            except ValueError as exc:
                raise Refused(f"invalid pack JSON for {entry.key!r}") from exc
            if not isinstance(pack, dict) or not isinstance(pack.get("winners"), list):
                raise Refused(f"malformed pack object for {entry.key!r}")
            for w in pack["winners"]:
                if not isinstance(w, dict):
                    raise Refused(f"malformed winner in pack {entry.key!r}")
                lease_aid = w.get("a")
                if not isinstance(lease_aid, str) or not ID_RE.fullmatch(lease_aid):
                    raise Refused(f"invalid authorization_id in pack: {lease_aid!r}")
                kind = str(w.get("kind") or "")
                work_val = w.get("work")
                work: dict[str, Any] = work_val if isinstance(work_val, dict) else {}
                origin = str(work.get("origin") or "")
                if lease_aid in seen_winners:
                    first_kind, first_origin = seen_winners[lease_aid]
                    problems.append(
                        f"{lease_aid}: duplicate winner (first {first_kind} origin {first_origin!r}, "
                        f"second {kind} origin {origin!r})"
                    )
                    continue
                seen_winners[lease_aid] = (kind, origin)
                if origin == "edge" and (not edge_answers or kind != "settle"):
                    problems.append(f"{lease_aid}: unexpected edge origin in its pack ({kind})")
                if kind == "settle":
                    acked_raw = work.get("acked")
                    acked_ns = parse_ts_ns(acked_raw)
                    if acked_ns is None:
                        problems.append(
                            f"{lease_aid}: settle winner missing or unreadable acked ({acked_raw!r})"
                        )
                    winners[lease_aid] = SettleWinner(
                        entry.ws, entry.lease, origin, acked_ns, entry.work_done_ns
                    )

    # Step 3: read lease records by primary key without transferring body bytes.
    lease_ids = sorted(winners)
    lease_records: dict[str, dict[str, Any]] = {}
    for i in range(0, len(lease_ids), KEY_CHUNK):
        batch = ", ".join(f"'{aid}'" for aid in lease_ids[i : i + KEY_CHUNK])
        for row in run_sql(
            "SELECT authorization_id, workspace_id, lease_id, outcome, "  # noqa: S608
            "JSON_VALUE(body_s, '$.authorization_id') AS row_authorization_id, "
            "JSON_VALUE(body_s, '$.v') AS body_v, "
            "COALESCE(IF("
            "JSON_VALUE(body_s, '$.v') IS NULL "
            "AND JSON_VALUE(body_s, '$.authorization_id') IS NULL "
            "AND JSON_VALUE(body_s, '$.request') IS NOT NULL, "
            "TO_JSON_STRING(JSON_REMOVE(SAFE.PARSE_JSON(body_s), '$.boot', '$.charge', '$.request')) = '{}' "
            "AND JSON_TYPE(JSON_QUERY(SAFE.PARSE_JSON(body_s), '$.boot')) = 'string' "
            "AND JSON_VALUE(body_s, '$.boot') != '' "
            "AND SAFE_CAST(JSON_QUERY(body_s, '$.charge') AS INT64) >= 0 "
            "AND JSON_TYPE(JSON_QUERY(SAFE.PARSE_JSON(body_s), '$.request')) = 'string' "
            "AND JSON_VALUE(body_s, '$.request') != '', "
            "FALSE), FALSE) AS is_load "
            "FROM ("
            "SELECT authorization_id, workspace_id, lease_id, outcome, "
            "SAFE_CONVERT_BYTES_TO_STRING(body) AS body_s "
            "FROM tr_lease_record "
            f"WHERE authorization_id IN ({batch}) AND kind = 'generation'"
            ") AS r"
        ):
            lease_records[str(row["authorization_id"])] = row

    load_winners = 0
    winner_row_ids: dict[str, str] = {}
    short_winners: set[str] = set()
    row_claims: dict[str, list[str]] = defaultdict(list)
    for lease_aid, win in sorted(winners.items()):
        rec = lease_records.get(lease_aid)
        if rec is None:
            problems.append(f"{lease_aid}: missing lease record")
            continue
        if rec.get("workspace_id") != win.ws or rec.get("lease_id") != win.lease:
            problems.append(
                f"{lease_aid}: lease record belongs to "
                f"({rec.get('workspace_id')!r}, {rec.get('lease_id')!r}), "
                f"expected ({win.ws!r}, {win.lease!r})"
            )
            continue
        if rec.get("outcome") != "settled":
            problems.append(f"{lease_aid}: lease record outcome {rec.get('outcome')!r} != 'settled'")
            continue
        if rec.get("is_load") is True:
            if win.origin not in ("", "sync"):
                problems.append(
                    f"{lease_aid}: load generator record has unexpected origin {win.origin!r}"
                )
                continue
            load_winners += 1
            continue
        body_v = rec.get("body_v")
        if body_v not in (None, "1"):
            problems.append(f"{lease_aid}: unsupported lease record version {body_v!r}")
            continue
        row_aid = rec.get("row_authorization_id")
        if not isinstance(row_aid, str) or not ID_RE.fullmatch(row_aid):
            problems.append(f"{lease_aid}: lease record names no valid row authorization")
            continue
        if body_v is None:
            short_winners.add(lease_aid)
        winner_row_ids[lease_aid] = row_aid
        row_claims[row_aid].append(lease_aid)

    duplicate_rows = {row_aid for row_aid, claimants in row_claims.items() if len(claimants) > 1}
    for row_aid in sorted(duplicate_rows):
        problems.append(
            f"{row_aid}: multiple settle winners name the same row {row_claims[row_aid]!r}"
        )

    # Step 4: read authorization rows by primary key with JSON_QUERY for lease_mark.
    all_ids = sorted(set(winner_row_ids.values()) | set(apart_ids))
    auth_rows: dict[str, dict[str, Any]] = {}
    for i in range(0, len(all_ids), KEY_CHUNK):
        batch = ", ".join(f"'{aid}'" for aid in all_ids[i : i + KEY_CHUNK])
        for row in run_sql(
            "SELECT authorization_id, workspace_id, lease_id, lease_mark, "  # noqa: S608
            "JSON_QUERY(payload, '$.lease_mark') AS payload_lease_mark, "
            "settled, finalization_outcome, settle_origins "
            f"FROM tr_gateway_authorization WHERE authorization_id IN ({batch})"
        ):
            auth_rows[str(row["authorization_id"])] = row

    marked_by_origin: Counter[str] = Counter()
    late_band: Counter[str] = Counter()
    unmarked_winners = 0
    unmarked_late_band = 0
    unmarked_drain_winners = 0
    unmarked_drain_late_band = 0
    out_of_day_winners = 0

    for lease_aid, row_aid in sorted(winner_row_ids.items()):
        win = winners[lease_aid]
        is_short = lease_aid in short_winners
        auth_row = auth_rows.get(row_aid)
        if auth_row is None:
            problems.append(f"{lease_aid} ({row_aid}): missing authorization row")
            continue
        if auth_row.get("workspace_id") != win.ws or auth_row.get("lease_id") != win.lease:
            problems.append(
                f"{lease_aid} ({row_aid}): authorization row belongs to "
                f"({auth_row.get('workspace_id')!r}, {auth_row.get('lease_id')!r}), "
                f"expected ({win.ws!r}, {win.lease!r})"
            )
            continue
        mark = auth_row.get("lease_mark")
        raw_payload_mark = auth_row.get("payload_lease_mark")
        payload_ok, payload_mark = decode_payload_mark(raw_payload_mark)
        if not payload_ok:
            problems.append(
                f"{lease_aid} ({row_aid}): payload lease_mark is not a string ({raw_payload_mark!r})"
            )
            continue
        if mark != payload_mark:
            problems.append(
                f"{lease_aid} ({row_aid}): lease_mark {mark!r} != payload lease_mark {payload_mark!r}"
            )
            continue
        if mark not in (None, "settle"):
            problems.append(f"{lease_aid} ({row_aid}): unexpected lease_mark {mark!r}")
            continue
        raw_origins = auth_row.get("settle_origins")
        if raw_origins is not None and not isinstance(raw_origins, list):
            problems.append(f"{lease_aid} ({row_aid}): invalid settle_origins {raw_origins!r}")
            continue
        origins: list[Any] = raw_origins or []
        short_bad = False
        if is_short:
            if win.origin:
                problems.append(f"{lease_aid} ({row_aid}): short record has pack origin {win.origin!r}")
                short_bad = True
            if mark is not None:
                problems.append(f"{lease_aid} ({row_aid}): short record has marked row {mark!r}")
                continue
        in_day = (
            win.acked_ns is not None
            and day_start_ns <= win.acked_ns < day_end_ns
            and win.work_done_ns >= day_start_ns
        )
        if mark == "settle":
            row_ok = True
            if auth_row.get("settled") is not True or auth_row.get("finalization_outcome") != "settled":
                problems.append(
                    f"{lease_aid} ({row_aid}): marked winner not settled "
                    f"({auth_row.get('settled')}, {auth_row.get('finalization_outcome')})"
                )
                row_ok = False
            if not origins:
                problems.append(f"{lease_aid} ({row_aid}): marked winner missing settle_origins")
                continue
            bad_origins = [o for o in origins if not isinstance(o, str) or o not in allowed_origins]
            if bad_origins:
                problems.append(
                    f"{lease_aid} ({row_aid}): disallowed settle_origins {origins!r}"
                )
                row_ok = False
            if not win.origin or origins[0] != win.origin:
                problems.append(
                    f"{lease_aid} ({row_aid}): row origin {origins[0]!r} != pack origin {win.origin!r}"
                )
                row_ok = False
            if row_ok and row_aid not in duplicate_rows and win.acked_ns is not None:
                if in_day:
                    origin_key = str(origins[0])
                    marked_by_origin[origin_key] += 1
                    if win.acked_ns >= late_start_ns:
                        late_band[origin_key] += 1
                else:
                    out_of_day_winners += 1
        else:
            row_ok = not short_bad
            if win.origin == "edge":
                problems.append(f"{lease_aid} ({row_aid}): unmarked winner has edge origin")
                row_ok = False
            if origins:
                problems.append(
                    f"{lease_aid} ({row_aid}): unmarked row carries settle_origins {origins!r}"
                )
                row_ok = False
            settled = auth_row.get("settled")
            outcome = auth_row.get("finalization_outcome")
            if not ((settled is False and outcome is None) or (settled is True and outcome == "settled")):
                problems.append(
                    f"{lease_aid} ({row_aid}): unmarked winner has unexpected finalization "
                    f"({settled!r}, {outcome!r})"
                )
                row_ok = False
            if row_ok and row_aid not in duplicate_rows and win.acked_ns is not None:
                if in_day:
                    unmarked_winners += 1
                    if win.acked_ns >= late_start_ns:
                        unmarked_late_band += 1
                    if win.origin == "drain":
                        unmarked_drain_winners += 1
                        if win.acked_ns >= late_start_ns:
                            unmarked_drain_late_band += 1
                else:
                    out_of_day_winners += 1

    # Step 5: check every row named in apart.txt under the same mark and origin rules.
    apart_summary: Counter[tuple[str, str, str]] = Counter()
    for aid in apart_ids:
        apart_row = auth_rows.get(aid)
        if apart_row is None:
            problems.append(f"apart {aid}: missing authorization row")
            apart_summary[("missing", "-", "-")] += 1
            continue
        mark = apart_row.get("lease_mark")
        raw_payload_mark = apart_row.get("payload_lease_mark")
        payload_ok, payload_mark = decode_payload_mark(raw_payload_mark)
        if not payload_ok:
            problems.append(f"apart {aid}: payload lease_mark is not a string ({raw_payload_mark!r})")
        elif mark != payload_mark:
            problems.append(
                f"apart {aid}: lease_mark {mark!r} != payload lease_mark {payload_mark!r}"
            )
        elif mark not in (None, "settle"):
            problems.append(f"apart {aid}: unexpected lease_mark {mark!r}")
        raw_origins = apart_row.get("settle_origins")
        if raw_origins is not None and not isinstance(raw_origins, list):
            problems.append(f"apart {aid}: invalid settle_origins {raw_origins!r}")
            first_origin = "-"
        else:
            origins = raw_origins or []
            if mark is None:
                if origins:
                    problems.append(f"apart {aid}: unmarked row carries settle_origins {origins!r}")
            else:
                bad_origins = [
                    o for o in origins if not isinstance(o, str) or o not in allowed_origins
                ]
                if bad_origins:
                    problems.append(f"apart {aid}: disallowed settle_origins {origins!r}")
            first_origin = str(origins[0]) if origins else "-"
        apart_summary[
            (str(mark or "unmarked"), str(apart_row.get("finalization_outcome") or "open"), first_origin)
        ] += 1

    # Step 6: reconcile counted day winners (less late band) against edge wire counts.
    net_marked = {origin: marked_by_origin[origin] - late_band[origin] for origin in marked_by_origin}
    wire_needs: list[tuple[str, int]] = [
        ("older", net_marked.get("older", 0)),
        ("sync", net_marked.get("sync", 0)),
        (
            "async_v1",
            net_marked.get("async_v1", 0) + (net_marked.get("edge", 0) if edge_answers else 0),
        ),
    ]
    for wire_name, need in wire_needs:
        got = wires.get(wire_name, 0)
        if got < need:
            problems.append(
                f"wire {wire_name}: edge counted {got} requests, fewer than {need} marked winners less late band"
            )
    total_wires = sum(wires.get(wire_name, 0) for wire_name in EDGE_COUNTED_WIRES)
    marked_edge_need = sum(count for origin, count in net_marked.items() if origin != "drain")
    unmarked_edge_need = (unmarked_winners - unmarked_drain_winners) - (
        unmarked_late_band - unmarked_drain_late_band
    )
    total_need = marked_edge_need + unmarked_edge_need
    if total_wires < total_need:
        problems.append(
            f"wire total: edge counted {total_wires} requests, fewer than {total_need} non-drain day winners less late band"
        )

    out = {
        "marked_winners_by_origin": dict(sorted(marked_by_origin.items())),
        "late_band": dict(sorted(late_band.items())),
        "unmarked_winners": unmarked_winners,
        "unmarked_late_band": unmarked_late_band,
        "unmarked_drain_winners": unmarked_drain_winners,
        "unmarked_drain_late_band": unmarked_drain_late_band,
        "load": load_winners,
        "out_of_day_winners": out_of_day_winners,
        "apart_rows": {":".join(k): v for k, v in sorted(apart_summary.items())},
        "wires": dict(sorted(wires.items())),
        "problems": problems[:MAX_PROBLEMS],
        "problem_count": len(problems),
    }
    return out, (1 if problems else 0)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    pending = commands.add_parser("pending")
    pending.add_argument("output", type=Path)

    wait = commands.add_parser("wait")
    wait.add_argument("input", type=Path)

    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("--start", required=True)
    reconcile.add_argument("--end", required=True)
    reconcile.add_argument("--through", required=True)
    reconcile.add_argument("--comparison", type=Path, required=True)
    reconcile.add_argument("--apart", type=Path, required=True)
    reconcile.add_argument("--wires", type=Path, required=True)
    reconcile.add_argument("--edge-answers", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "pending":
            out = cmd_pending(args.output)
            code = 0
        elif args.command == "wait":
            out, code = cmd_wait(args.input)
        else:
            out, code = cmd_reconcile(
                start=args.start,
                end=args.end,
                through=args.through,
                comparison_path=args.comparison,
                apart_path=args.apart,
                wires_path=args.wires,
                edge_answers=args.edge_answers,
            )
    except (Refused, OSError, UnicodeDecodeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
