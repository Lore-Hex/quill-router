#!/usr/bin/env python3
"""Say whether a comparison left nothing out of a day, and what it found
(docs/design/fast-admission-terminals.md, section 8.1, "A day that counts").

Each process that compares counts every request in the comparison's scope as it
arrives, and by one word as it ends, and writes its totals since it started, whole,
once a minute, and with last=1 once its last request has ended:

    <instance> ... metric=<what> process=<hex> last=<0|1> at_ms=<epoch> totals={"arrived":<n>,"<word>":<n>,...}

The edge's totals line and Python's heartbeat_rules totals line may carry a
second member after totals={...}, written " held_back={...}". For --of settle
and --of edge_heartbeat it is read with --size alone, which needs it on every
line: it has the ends, by the same words, of the settles or heartbeats that the
edge would have answered but for the hundredth of step 11 or 14, and none rises
between two lines by more than its word does in the totals. For --of heartbeat
it is validated strictly (valid JSON
with no duplicate keys, whole numbers of zero or more, keys of the form
<same|differs>@YYYY-MM-DDTHH naming a valid UTC admission hour, at most 28
distinct hours, never exceeding totals for any word cumulatively or in any
step between lines, and monotonic across lines with eviction only of strictly
older hours when full) and used by --size to check step 12's hundredth from
streams admitted in UTC hours starting at least HELD_BACK_CLOCK_SKEW_MS after
--start.

Those counted apart, by a reason that leaves the request to be looked up, have a line
of their own, numbered among their process's of that word:

    <instance> ... fastpath.heartbeat_rules_apart process=<hex> end=<word> number=<n> authorization_id=<id> ...
    <instance> ... fastpath.settle_apart process=<hex> end=<word> number=<n> authorization_id=<id>

Each request that differs also has a line of its own:

    <instance> ... fastpath.heartbeat_rules_differ authorization_id=<id> ...
    <instance> ... fastpath.settle_differs authorization_id=<id> ...
    <instance> ... fastpath.heartbeat_differs authorization_id=<id> ...

The edge's comparison of heartbeats (--of edge_heartbeat) writes no numbered
apart lines: those counted apart are on its totals line alone.

What the operator must bring:

1. The comparison's logs from twelve minutes before the day, or from twenty for
   --of heartbeat, to twelve after it: totals from before the ten minutes that lead
   up to the day have to be there, and from past the ten after it. They cover
   totals, apart, and differs lines, with the instance label as the first word and
   the log entry's RFC 3339 timestamp as the second word of every line (for example,
   --format='value(labels.instanceId,timestamp,textPayload)').
2. A --served FILE from the platform's request log, where each non-blank line is
   "<instance> <time>" (RFC 3339 with a zone) recording that this instance served
   a request of the compared kind at that time.
3. For --of settle and --of edge_heartbeat, a --passes FILE of the lines that
   each of the edge's processes writes of what it passes ("fastpath edge settle
   pass total:", "fastpath edge heartbeat pass total:"), over the times of the
   logs. A process writes one as it starts and
   each minute, as it does its totals, whatever reaches it. So within the window
   each line of either has one of the other within ten minutes, and a process
   that started within it has both within ten minutes of its start: one that
   ended before its first totals, or that wrote no more of them, is seen here
   alone.
4. Optional --earlier N flags (repeatable, at most seven) giving how many requests
   each earlier day compared, once the comparison has run a day.

Example:

    python3 scripts/fastpath/comparison_day.py --of heartbeat \\
        --start 2026-12-28T10:30:00Z --served served.txt LOG...

What is checked:

- A day is 24 consecutive hours from --start, half-open [start, end):
  a time t is within the day iff start <= t < end (after millisecond flooring).
  With --end, and without --size, it is a gate's window in the place of a day
  (section 8.1 of the design, "The standing comparison"): four hours or more, held
  to all that a day is held to here, and with no --earlier.
- Every totals, apart, and differs line of the chosen comparison must carry its
  instance as the first word, and every differs line must carry its RFC 3339 log
  timestamp as the second word. A line missing these is a fault.
- Every totals line is validated on its own: valid JSON with no duplicate keys,
  every count a whole number of zero or more, and no more ended than arrived.
  A line that fails is a fault and counts for nothing.
- For every served request at time t on an instance within the day, some process
  on that instance must have a valid totals line (including one with last=1) at
  or after t and no later than ten minutes after t. The --served file must name
  at least one request within [start, end); an empty or out-of-window --served
  file is a fault. With --passes, a process that started after t says nothing of
  it. Missing coverage is reported
  once per instance and ten minutes. An instance that served within the day with
  no process at all is reported as such and counts among the five ended by force;
  it may be explained by its instance word. An instance with totals lines that is
  absent from --served is not a fault (the served log is sampled), and its counts
  count.
- A process's day is the difference between its last line from before the day and
  the first from after it by which everything that arrived had ended, or its line
  with last=1. Only what ended between two of its lines within the day counts
  towards the required minimum. Totals that go down, any totals line after a
  process's line with last=1 (for every process read, wherever its lines fall),
  gaps over ten minutes between a process's lines in the day, or requests still
  open at a process's close are faults.
- A process whose lines stop before the day's end without last=1, or whose last
  line is before the day's start without last=1 while its instance served within
  the day or it had requests open at that line, was ended by force. At most five
  may be ended by force (processes and no-process instances together), and each
  must be named with --explained after checking the platform's log.
- Numbered apart lines are checked both ways: every increase in a process's totals
  must have its line, and every apart line whose number is past the process's last
  totals counts as an end of that word in the day (and adds its authorization to
  --apart). A difference counts against the day whether it ended strictly inside
  the window or between the lines on either side of a boundary (section 8.1):
  per instance, the day's differs is the untimestamped differs lines plus the
  larger of its differs lines timestamped from ten minutes before the day until
  ten minutes after it, as the logs are read (a process ended by force says nothing of what it had in
  flight, so one so near is of both days) and the sum over its processes of how
  many more their totals have ten minutes after the day, or at its close if that
  is later, than ten minutes before it. Totals also check for lost differs lines
  both strictly within [start, end) and across that span. Explaining a stop never clears any of these.
- For --of heartbeat, every key in totals must belong to the closed heartbeat
  vocabulary; an unknown word is a fault and discards the line.
- Wrong ends are differs, answered, any asked or asked.<reason>, any failed or
  failed.<reason> (but for a settle's failed.no_snapshot whose line came within a
  minute of the end of its own instance's routing snapshot, by that instance's
  "fastpath edge snapshot: expired" line; "between_snapshots" says how many those
  were), for --of settle and --of edge_heartbeat passed.no_rules, for
  --of edge_heartbeat any gap or gap.<reason>, and for --of heartbeat without --size heartbeat_marked (second
  marks may not exist before step 12's sizes).
- The day must compare at least the larger of 1,000 and half the mean of any
  --earlier days (reported as "least" in the output).
- With --size (and optional --end, defaulting
  to 24 hours after --start), the window [start, end) is four hours or more,
  --earlier is not accepted, and the size counts when it is whole with no wrong ends, the step's
  new path served at least 1,000 strictly within the window, and at least 10 of
  the step's hundredth were compared strictly within it. A difference that the
  totals show within ten minutes of either end is a wrong end too, so the lines
  have to reach past both. One of --of heartbeat is a day at most: a process says
  its held-back ones for the latest HEARTBEAT_HELD_BACK_HOURS hours of admission
  alone, so a longer window would lose the first of them.
- With --size --tenth, for the first size of a step when it has too few for that:
  the window is a day or more, the new path served at least 100 within it, and
  nothing is asked of the hundredth. All else is as of any size, and the size
  after it is a half and not all (design section 8.1).
- With --size --quiet-tenth, beside --not-streaming compared or --messages compared:
  whether the first size of that step got next to none of its settles, so that a
  quarter may take its place (design section 8.1). It is no size that counts for the
  next one. The window is twelve hours or more, and in it the step's own ends, of
  every kind together ("step_ends"), came to fewer than fifty a day and than a
  tenth's hundred ("step_ends_below"). Of all settles there is no
  end but QUIET_TENTH_ENDS, since the edge has many an end before it read whose the
  settle is, and so in no step's count; any other is in "not_quiet". No process was
  ended by force, explained or not, since what it had of the step's is not known. No
  least number is asked, and all else is as of any size.
- With --size --few-tickets, beside --not-streaming compared or --messages compared:
  a quarter whose requests mostly have no ticket, so that the edge compares few of their
  settles however long it runs, once the owner lets all follow it (design section 8.1);
  never all itself. The new path need not have served any. In return the edge compared
  one or more of all settles ("compared"), and their ends are held as with --quiet-tenth
  ("not_quiet", and no process ended by force, explained or not), since few compared is
  also what a broken comparison looks like. All else is as of any size, and
  close_off.py held-back still asks for the hundredth's ten.
- With --not-streaming WHAT, for --of settle --size alone, it is a size of step 17
  (docs/design/fast-admission-not-streaming.md), and its numbers are of the settles
  of requests that do not stream, which the edge's line has apart in
  not_streaming={...}, as well as in its totals. WHAT is what the edge does with
  them. "compared": a share of the workspaces has them marked, and the edge leaves
  each to Python and compares it. The new path served as many as were compared, and
  nothing is asked here of the hundredth, which the routers count
  (close_off.py held-back --not-streaming). One that the edge answered, or asked an
  owner of, is a wrong end: not_streaming.answered, not_streaming.asked.<reason>.
  "answered": the edge answers them, and compares its hundredth alone, of which there
  have to be ten: held_back.same and held_back.differs, which its line has in
  not_streaming={...} beside the words of all of them. What it compared of these and
  not of the hundredth is wrong (compared_beside_the_hundredth): somewhere the
  setting is still off, or a node runs a release that does not say it. It has one size,
  so no --tenth. What stops a size is read of all settles, streams too. A size of step 11 has none of them in its
  numbers: the edge answers them, and holds any back, only by a setting that
  needs step 11 at every workspace.
- With --messages WHAT, in place of --not-streaming, it is a size of step 15
  (docs/design/fast-admission-messages.md) in the same way: of the settles of
  /v1/messages requests, streams or not, which the line has in messages={...}.
- With --size --no-least, for --of heartbeat alone (closing off a step 14 size
  where the edge answers most or all heartbeats): asks for no least number of
  served and held-back compared ones and for nothing else less; it still exits
  0 only when every process reported whole and nothing failed or differed.
  For --of heartbeat (step 12) those are the second-marked heartbeats that
  received an owner verdict (heartbeat_marked), and the held-back ones from
  streams admitted in UTC hours starting at least HELD_BACK_CLOCK_SKEW_MS after
  start and before end. For --of settle (step 11) they are the settles that the
  edge answered (answered), and those held back. There answered is no wrong end,
  and nor is asked.<reason>: the edge asked the lease and had no win to answer
  with, so Python has that settle and answers it.
  For --of edge_heartbeat (step 14) they are the heartbeats that the edge
  answered by their lease owner's verdict (answered.accepted, answered.replay,
  answered.owner_*), and those held back. There no answered.<reason> is a wrong
  end, nor are unwritten, whose caller had gone, same.would_pass and the known
  asked.<reason> words, except asked.accepted, asked.stale, asked.rejected and
  asked.invalid: there the owner gave a verdict that is not as the rules have
  it, and the edge wrote a line of the difference; those four are watched for
  ten minutes on each side of the window in the same way as differs.
- With --size, for --of settle and --of edge_heartbeat, every key of totals and of
  held_back must be a word that the edge writes of such a request; another one, or
  one for what a node did not tell apart, is a fault.

It prints what it found as JSON, writes the authorizations of those counted apart to
the --apart file one per line, and exits 1 unless the day counts.
"""

from __future__ import annotations

import argparse
import bisect
import datetime as dt
import fileinput
import hashlib
import itertools
import json
import re
import sys
import types
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

LEAST = 1000
# What a window of the standing comparison is long (section 8.1 of the design).
WINDOW_MS = 4 * 3_600_000
SIZE_SERVED_LEAST = 1000
SIZE_HELD_BACK_LEAST = 10
TENTH_SERVED_LEAST = 100
# A first size with fewer ends of its step than this in a day would need more than two
# days for a tenth's hundred, and it takes half a day to say so of it.
QUIET_TENTH_A_DAY = 50
QUIET_TENTH_MS = 12 * 60 * 60 * 1000
# What a settle that is none of the step's ends as when nothing is wrong with it: the edge
# answered it, asked for its answer, compared it as the same, or read that it has no mark.
QUIET_TENTH_ENDS = frozenset({"answered", "asked", "same", "passed.not_marked"})
QUIET_TENTH_FOR = "--quiet-tenth is for a size with --not-streaming compared or --messages compared, and not with --tenth"
FEW_TICKETS_FOR = (
    "--few-tickets is for a size with --not-streaming compared or --messages compared, and not with --tenth or --quiet-tenth"
)
EARLIER_MAX = 7
FORCED = 5
DAY_MS = 24 * 3_600_000
# Every ten minutes of the day, each process that serves reports (section 8.1).
SILENT = 600_000
# Permitted clock skew between an admitting process's created_at hour and a
# heartbeat router's snapshot time (design sections 4.1 and 4.5).
HELD_BACK_CLOCK_SKEW_MS = 60_000
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
BOUNDARY_PRECISION_ERROR = "window boundary cannot be finer than whole milliseconds"
COMPARED = ("same", "differs")
# How the edge counts, in not_streaming={...} and messages={...}, the ends of theirs that are its hundredth's too.
OF_THE_HUNDREDTH = "held_back."
HUNDREDTH_COMPARED = tuple(f"{OF_THE_HUNDREDTH}{word}" for word in COMPARED)
# What a step's new path did, for the steps whose sizes are read here (12, 11 and 14).
SERVED = {
    "heartbeat": ("heartbeat_marked",),
    "settle": ("answered",),
    # The lease owner's verdicts. What the edge refuses by itself, as when heartbeats are off, asks no owner.
    "edge_heartbeat": (
        "answered.accepted", "answered.replay", "answered.owner_stale_seq",
        "answered.owner_endpoint_mismatch", "answered.owner_usage_regression",
    ),
}
# What the edge does with the settles that do not stream (step 17) or messages
# settles (step 15), by their two settings.
NOT_STREAMING = {"compared": COMPARED, "answered": SERVED["settle"]}
NOT_STREAMING_FOR = "--not-streaming is for a size of --of settle"
NOT_STREAMING_TENTH = "--tenth with --not-streaming is for a size that the edge compares: its answers have one size"
MESSAGES_FOR = "--messages is for a size of --of settle"
MESSAGES_TENTH = "--tenth with --messages is for a size that the edge compares: its answers have one size"
BOTH_SUBSETS = "--not-streaming and --messages cannot be used together"
# The ends that are right at a size and wrong on the day of the gate before it.
SIZE_RIGHT = {
    "heartbeat": frozenset({"heartbeat_marked"}),
    "settle": frozenset({"answered", "asked"}),
    "edge_heartbeat": frozenset({"answered", "asked", "same.would_pass", "unwritten"}),
}
HEARTBEAT_HELD_BACK_HOURS = 28
HEARTBEAT_TOTAL_WORDS = frozenset({
    "arrived",
    "same",
    "differs",
    "no_verdict",
    "decided",
    "other_sequence",
    "not_leased",
    "not_taken",
    "not_asked",
    "heartbeat_marked",
    "failed",
    "answered",
})
HEARTBEAT_HELD_BACK_KEY = re.compile(r"^(same|differs)@([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2})$")
# Every end that the edge counts of a settle (settles.recordEnd in settle.go), by
# asyncsettle's reasons and its own. Read's are of a body that gave no settle, so
# of none that was held back; Compose's, and prepare's, are of one that it gave.
SETTLE_READ_REASONS = frozenset({
    "body", "ticket_form", "ticket_signature", "ticket_claims", "ticket_audience", "refund", "ticket_binding",
    "snapshot_hash", "excluded", "decide_off", "price", "usage", "ticket_expired", "ticket_epoch", "journal_region",
})
SETTLE_COMPOSE_REASONS = frozenset({
    "not_marked", "settled", "not_as_written", "not_the_tickets", "not_let_in", "monitors", "no_provider_name", "unrecordable",
    "record_too_large", "not_taken", "no_row",
})
SETTLE_HELD_BACK_WORDS = frozenset({
    "same", "differs", "undecided", "unanswered", "lost", "expired", "no_verdict",
    "failed.panic", "failed.row_unread", "failed.no_snapshot", "failed.no_admitter",
    *(f"{end}.{why}" for end in ("passed", "gap") for why in SETTLE_COMPOSE_REASONS),
}) - {"gap.not_marked"}
SETTLE_WORDS = SETTLE_HELD_BACK_WORDS | {
    "arrived", "answered", "failed.busy", "failed.body", "passed.no_rules",
    *(f"{end}.{why}" for end in ("passed", "gap") for why in SETTLE_READ_REASONS),
}
# The lease's owner names the cause of an answer that is no win.
SETTLE_ASKED = re.compile(r"asked\.[a-z0-9_-]+")
# Every end that the edge counts of a heartbeat (package heartbeatend). One that was held
# back had its row, open and marked, so it ends in none of those that come before the row is known.
EDGE_HEARTBEAT_HELD_BACK_WORDS = frozenset({
    "same", "differs", "same.would_pass", "owner_refused", "owner_retry", "retry", "row_changed", "unanswered",
    "failed.panic", "passed.no_rules", "passed.no_snapshot", "passed.boot_unread", "passed.boot_unchecked",
    "passed.usage_overflow",
})
# The owner's verdicts that the edge doesn't answer with, as they are not what the rules have. It writes a
# line of each as of a difference, and counts it here alone.
EDGE_HEARTBEAT_NOT_THE_RULES = frozenset({"asked.accepted", "asked.stale", "asked.rejected", "asked.invalid"})
# The answers that the edge counts by their names, and its word for any other.
EDGE_HEARTBEAT_ASKED = EDGE_HEARTBEAT_NOT_THE_RULES | frozenset({
    "asked.retry", "asked.decided", "asked.deadline_passed", "asked.unknown",
})
EDGE_HEARTBEAT_WORDS = EDGE_HEARTBEAT_HELD_BACK_WORDS | frozenset(SERVED["edge_heartbeat"]) | EDGE_HEARTBEAT_ASKED | {
    "arrived", "unwritten", "gap.body", "failed.body", "failed.busy",
    "passed.body", "passed.content_type", "passed.not_marked", "passed.row_canceled", "passed.row_unread",
    "passed.row_unreadable", "passed.boot_missing", "passed.cached_refusal",
    # Its own refusals, by the reasons in verdict.go.
    *(f"answered.{why}" for why in (
        "heartbeats_disabled", "unknown_authorization", "boot_not_accepted", "out_of_cohort", "bad_started_at",
        "bad_usage", "already_terminal", "endpoint_mismatch", "usage_exceeds_cap")),
}
# The words of a size's totals and of its hundredth, for the comparisons whose totals are the edge's.
EDGE_WORDS: dict[str, tuple[frozenset[str], re.Pattern[str] | None, frozenset[str]]] = {
    "settle": (SETTLE_WORDS, SETTLE_ASKED, SETTLE_HELD_BACK_WORDS),
    "edge_heartbeat": (EDGE_HEARTBEAT_WORDS, None, EDGE_HEARTBEAT_HELD_BACK_WORDS),
}
# Every word in totals that says a difference (with its own DIFF_LINE), watched
# for ten minutes on each side of the window.
DIFF_WORDS = {
    "heartbeat": frozenset({"differs"}),
    "settle": frozenset({"differs"}),
    "edge_heartbeat": frozenset({"differs"}) | EDGE_HEARTBEAT_NOT_THE_RULES,
}
METRIC = {"heartbeat": "heartbeat_rules", "settle": "edge_settles", "edge_heartbeat": "edge_heartbeats"}
# A comparison without one writes no numbered lines.
APART_LINE = {"heartbeat": "fastpath.heartbeat_rules_apart", "settle": "fastpath.settle_apart"}
DIFF_LINE = {
    "heartbeat": "fastpath.heartbeat_rules_differ",
    "settle": "fastpath.settle_differs",
    "edge_heartbeat": "fastpath.heartbeat_differs",
}
# A routing snapshot ends when a price or a retirement in it takes effect, and the router compiles the next
# one only then. For those seconds the edge has none and leaves its settles to Python (section 5.1 of the
# design), so one that came so soon after the end that its instance told of is no fault of the comparison.
NO_SNAPSHOT = "failed.no_snapshot"
NO_SNAPSHOT_MS = 60_000
SNAPSHOT_ENDED = re.compile(r"(?<!\S)fastpath edge snapshot: expired sha256=\S+ not_after=(\d+)\s*$")
WRONG_WORDS = {
    "heartbeat": frozenset({"differs", "answered", "heartbeat_marked"}),
    "settle": frozenset({"differs", "passed.no_rules", "answered"}),
    # All but the first two are of an edge that answers, as "answered.<reason>" is.
    "edge_heartbeat": EDGE_HEARTBEAT_NOT_THE_RULES | {"differs", "passed.no_rules", "same.would_pass", "unwritten", "unlisted"},
}
WRONG_PREFIXES = {
    "heartbeat": frozenset({"failed", "asked"}),
    # A settle's gap has a line of its own to look it up by; a heartbeat's has none.
    "settle": frozenset({"failed", "asked"}),
    "edge_heartbeat": frozenset({"failed", "asked", "gap", "answered"}),
}
# The words that have a line each. Of a word with a reason after a dot, what is before it.
APART = {
    "heartbeat": ("no_verdict", "decided", "other_sequence", "not_asked"),
    "settle": ("undecided", "unanswered", "lost", "expired", "no_verdict", "gap", "failed"),
    "edge_heartbeat": (),
}
TOTALS = re.compile(
    r"\bmetric=(\w+) process=([0-9a-f]+) last=([01]) at_ms=(\d+) "
    r"totals=(\{[^{}]*\})(?: held_back=(\{[^{}]*\}))?"
    r"(?: not_streaming=(\{[^{}]*\}))?(?: messages=(\{[^{}]*\}))?\s*$"
)
SETTLE_APART_WORDS = frozenset(word for word in SETTLE_WORDS if word.split(".")[0] in APART["settle"])
ONE_APART = re.compile(
    r"(?<!\S)(fastpath\.\w+_apart) process=([0-9a-f]+) end=(\S+) number=(\d+) authorization_id=(\S+)"
)
ONE_DIFF = re.compile(
    r"(?<!\S)(" + "|".join(re.escape(name) for name in DIFF_LINE.values()) + r") authorization_id=(\S+)"
)
PASSES = {
    of: re.compile(
        rf"(?<!\S)fastpath edge {what} pass total: "
        r"process=([0-9a-f]+) started_ms=(\d+) last=([01]) at_ms=(\d+) totals=(\{.*\})\s*$"
    )
    for of, what in (("settle", "settle"), ("edge_heartbeat", "heartbeat"))
}
METRIC_TAG = {of: re.compile(rf"\bmetric={re.escape(name)}\b") for of, name in METRIC.items()}
# A word of its own: another line can be given the name in an id.
APART_TAG = {of: re.compile(rf"(?<!\S){re.escape(name)}\b") for of, name in APART_LINE.items()}
DIFF_TAG = {of: re.compile(rf"(?<!\S){re.escape(name)}\b") for of, name in DIFF_LINE.items()}


_EMPTY_COUNTS: Mapping[str, int] = types.MappingProxyType({})


def _whole(totals: Mapping[str, int], held_back: Mapping[str, int]) -> dict[str, int]:
    return {**totals, **{f"{OF_THE_HUNDREDTH}{word}": count for word, count in held_back.items()}}


def _subset(
    raw: str, what: str, whole: Mapping[str, int], *, of: str, size: bool, process: str, at: int, faults: set[str],
) -> dict[str, int] | None:
    """The counts of not_streaming={...} or messages={...}, none if the line has
    no such member, or None if they cannot be: a fault says why. Outside of a size
    nothing is read of the hundredth, theirs neither."""
    if not raw:
        return {}
    if of != "settle":
        faults.add(f"process {process} has unexpected {what} for {of} at {at}")
        return None
    counts = _parse_counts(raw, process=process, at=at, what=what, faults=faults)
    if counts is None:
        return None
    if "arrived" in counts:
        faults.add(f"process {process} has invalid settle word 'arrived' in {what} at {at}")
        return None
    if size:
        words, asked, held_back_words = EDGE_WORDS["settle"]
        known = words | {f"{OF_THE_HUNDREDTH}{word}" for word in held_back_words}
        unknown = next((k for k in counts if k not in known and (asked is None or not asked.fullmatch(k))), None)
        if unknown is not None:
            faults.add(f"process {process} has invalid settle word {unknown!r} in {what} at {at}")
            return None
    else:
        counts = {word: n for word, n in counts.items() if not word.startswith(OF_THE_HUNDREDTH)}
    if any(n > min(whole.get(word, 0), counts.get(word.removeprefix(OF_THE_HUNDREDTH), 0)) for word, n in counts.items()):
        faults.add(f"process {process} has impossible {what} at {at}: more than its totals")
        return None
    return counts


class Line(NamedTuple):
    """A process's totals as it wrote them."""

    at: int
    last: bool
    totals: dict[str, int]
    instance: str = ""
    held_back: Mapping[str, int] = _EMPTY_COUNTS
    not_streaming: Mapping[str, int] = _EMPTY_COUNTS
    has_not_streaming: bool = False
    messages: Mapping[str, int] = _EMPTY_COUNTS
    has_messages: bool = False

    @property
    def whole(self) -> dict[str, int]:
        """What the words of not_streaming and messages are each a part of."""
        return _whole(self.totals, self.held_back)

    @property
    def open(self) -> int:
        """How many had arrived and not ended."""
        return 2 * self.totals.get("arrived", 0) - sum(self.totals.values())


class Parsed(NamedTuple):
    """Everything read from the comparison's log lines."""

    totals: dict[str, list[Line]]
    instances: dict[str, str]
    apart: dict[tuple[str, str], dict[int, str]]
    diffs: dict[str, set[tuple[int | None, str]]]
    faults: list[str]
    # The process and number of each NO_SNAPSHOT that came just after its instance's snapshot had ended.
    between: frozenset[tuple[str, int]]


def _parse_timestamp_token(token: str) -> int | None:
    if "T" not in token and "t" not in token:
        return None
    try:
        return milliseconds(token)
    except argparse.ArgumentTypeError:
        return None


def milliseconds(text: str) -> int:
    try:
        at = dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an RFC 3339 time: {text!r}") from exc
    if at.tzinfo is None:
        raise argparse.ArgumentTypeError("a time needs its zone")
    return (at - EPOCH) // dt.timedelta(milliseconds=1)


_RFC3339_TIME = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.([0-9]{1,9}))?(Z|([+-])([0-9]{2}):([0-9]{2}))"
)


def parse_rfc3339(text: str) -> tuple[dt.datetime, int] | None:
    """Parse an ASCII RFC 3339 timestamp with Z or [+-]HH:MM into UTC
    (whole second, nanoseconds)."""
    match = _RFC3339_TIME.fullmatch(text)
    if match is None:
        return None
    year, month, day, hour, minute, second, frac, zone, sign, tz_h, tz_m = match.groups()
    try:
        local = dt.datetime(int(year), int(month), int(day), int(hour), int(minute), int(second))
    except ValueError:
        return None
    if zone == "Z":
        offset_seconds = 0
    else:
        hh, mm = int(tz_h), int(tz_m)
        if hh > 23 or mm > 59:
            return None
        offset_seconds = (hh * 60 + mm) * 60
        if sign == "-":
            offset_seconds = -offset_seconds
    try:
        utc_second = (local - dt.timedelta(seconds=offset_seconds)).replace(tzinfo=dt.UTC)
    except OverflowError:
        return None
    return utc_second, int(f"{frac or '':0<9}")


def parse_boundary_utc(text: str) -> tuple[dt.datetime, int]:
    """Parse a window boundary timestamp into UTC (whole second, nanoseconds),
    refusing precision finer than whole milliseconds."""
    parsed = parse_rfc3339(text)
    if parsed is None:
        raise ValueError(f"not an RFC 3339 time: {text!r}")
    if parsed[1] % 1_000_000 != 0:
        raise ValueError(BOUNDARY_PRECISION_ERROR)
    return parsed


def boundary_milliseconds(text: str) -> int:
    """Parse a window boundary timestamp, refusing precision finer than whole milliseconds."""
    try:
        sec, nanos = parse_boundary_utc(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return ((sec - EPOCH) // dt.timedelta(seconds=1)) * 1000 + nanos // 1_000_000


def non_negative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a whole number") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("must be zero or more")
    return value


def _held_back_hour_ms(hour: str) -> int | None:
    try:
        return milliseconds(hour + ":00:00Z")
    except argparse.ArgumentTypeError:
        return None


def _iso_ms(ms: int) -> str:
    when = EPOCH + dt.timedelta(milliseconds=ms)
    base = when.strftime("%Y-%m-%dT%H:%M:%S")
    rem_ms = when.microsecond // 1000
    return f"{base}.{rem_ms:03d}Z" if rem_ms else f"{base}Z"


def read_served(lines: Iterable[str]) -> dict[str, list[int]]:
    """Read '<instance> <time>' lines from a --served file."""
    served: dict[str, list[int]] = defaultdict(list)
    for number, raw in enumerate(lines, 1):
        text = raw.rstrip("\r\n")
        if not text.strip():
            continue
        if text[0].isspace():
            raise ValueError(f"served line {number}: missing instance")
        parts = text.split()
        if len(parts) != 2:
            raise ValueError(f"served line {number}: expected '<instance> <time>'")
        instance, when = parts
        try:
            at = milliseconds(when)
        except argparse.ArgumentTypeError as exc:
            raise ValueError(f"served line {number}: {exc}") from exc
        served[instance].append(at)
    return dict(served)


class Passes(NamedTuple):
    began: int
    at: list[int]
    ended: int | None = None


def read_passes(lines: Iterable[str], of: str = "settle") -> dict[str, Passes]:
    """When each process of a --passes file started, the times of its lines, and
    that of its last=1."""
    read: dict[str, Passes] = {}
    for number, raw in enumerate(lines, 1):
        if not raw.strip():
            continue
        said = PASSES[of].search(raw)
        try:
            whole = said is not None and isinstance(json.loads(said.group(5)), dict)
        except json.JSONDecodeError:
            whole = False
        if said is None or not whole:
            raise ValueError(f"passes line {number}: not a whole line of what a process passed for --of {of}")
        process, began, at = said.group(1), int(said.group(2)), int(said.group(4))
        if at < began:
            raise ValueError(f"passes line {number}: process {process} wrote it before it started")
        if read.setdefault(process, Passes(began, [])).began != began:
            raise ValueError(f"passes line {number}: process {process} started at two times")
        read[process].at.append(at)
        if said.group(3) == "1":
            # The first of them, if there are two: the other comes after it.
            read[process] = read[process]._replace(ended=min(at, read[process].ended or at))
    for process, passes in read.items():
        if passes.ended is not None and max(passes.at) > passes.ended:
            raise ValueError(f"passes of process {process} go on after its last at {passes.ended}")
    if not read:
        raise ValueError("the passes file names no process")
    return read


def passes_faults(passes: Mapping[str, Passes], totals: Mapping[str, Sequence[Line]], start: int, end: int) -> list[str]:
    """Where a process left its passes or its totals unsaid. It writes both each
    minute from its start to its end, and its last totals before its last passes."""
    found = []
    for process in sorted(passes.keys() | totals.keys()):
        began, passed, ended = passes.get(process, Passes(0, []))
        said = totals.get(process, ())
        written = {"passes": sorted(passed), "totals": sorted(line.at for line in said)}
        if written["totals"] and written["totals"][0] < began:
            found.append(f"process {process} has totals at {written['totals'][0]}, before it started")
        # The files begin twelve minutes before the window, and a process may have started since.
        first = max(began, start - SILENT)
        until = min(max(written["passes"] + written["totals"]), end)
        # One that was over before those, or that started at its end or later, had no part in it.
        if until < first or began >= end:
            continue
        for of, times in written.items():
            due = [first, *(at for at in times if first <= at <= until), until]
            late = next((one for one, after in itertools.pairwise(due) if after - one > SILENT), None)
            # The first ten minutes of one that started near the end go on after it.
            if late is None and (not times or next((at for at in times if at >= first), until) - first > SILENT):
                late = first
            if late is not None:
                found.append(f"process {process} has no {of} within ten minutes of {late}")
        if ended is not None and not any(line.last and line.at <= ended for line in said):
            found.append(f"process {process} wrote its last passes at {ended} and no last totals by then")
    return found


def _parse_counts(
    raw: str, *, process: str, at: int, what: str, faults: set[str],
) -> dict[str, int] | None:
    """Parse one totals or held_back JSON object, rejecting duplicate keys and
    non-whole or negative counts."""
    duplicate = False

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal duplicate
        out: dict[str, Any] = {}
        for key, value in items:
            if key in out:
                duplicate = True
            out[key] = value
        return out

    try:
        loaded = json.loads(raw, object_pairs_hook=pairs)
    except json.JSONDecodeError:
        faults.add(f"process {process} has invalid {what} at {at}: not valid JSON")
        return None
    if duplicate or not isinstance(loaded, dict):
        faults.add(f"process {process} has invalid {what} at {at}: duplicate keys")
        return None
    cleaned: dict[str, int] = {}
    for key, value in loaded.items():
        if type(key) is not str or not key or type(value) is not int or value < 0:
            faults.add(
                f"process {process} has invalid {what} at {at}: "
                f"count for {key!r} is not a whole number of zero or more"
            )
            return None
        cleaned[key] = value
    return cleaned


def read(lines: Iterable[str], of: str, *, size: bool = False) -> Parsed:
    """Read each process's valid totals in order, its instance, its apart lines,
    each instance's differs lines, and any line-level faults."""
    said_raw: dict[str, set[tuple[str, int, bool, str, str, str, str]]] = defaultdict(set)
    proc_instances: dict[str, set[str]] = defaultdict(set)
    apart: dict[tuple[str, str], dict[int, str]] = defaultdict(dict)
    diffs: dict[str, set[tuple[int | None, str]]] = defaultdict(set)
    snapshot_ends: dict[str, list[int]] = defaultdict(list)
    without_snapshot: list[tuple[str, int, str, int]] = []
    faults: set[str] = set()
    want_metric = METRIC[of]
    want_apart = APART_LINE.get(of)
    want_diff = DIFF_LINE[of]
    apart_words = APART["heartbeat"] if of == "heartbeat" else SETTLE_APART_WORDS if of == "settle" and size else ()

    for raw in lines:
        text = raw.rstrip("\r\n")
        if not text:
            continue
        if text[0].isspace():
            instance, log_ts, rest = "", None, ""
        else:
            parts = text.split(None, 1)
            if len(parts) == 2:
                first, after_first = parts
                if (
                    _parse_timestamp_token(first) is not None
                    or first.startswith("metric=")
                    or first in {want_apart, want_diff}
                ):
                    instance, log_ts, rest = "", None, ""
                else:
                    instance = first
                    second_parts = after_first.split(None, 1)
                    if len(second_parts) == 2:
                        ts = _parse_timestamp_token(second_parts[0])
                        if ts is not None:
                            log_ts, rest = ts, second_parts[1]
                        else:
                            log_ts, rest = None, after_first
                    else:
                        log_ts, rest = None, after_first
            else:
                instance, log_ts, rest = "", None, ""

        m_tot = TOTALS.search(rest) if instance else None
        if m_tot and m_tot.group(1) == want_metric:
            _, process, last, at_str, raw_totals, raw_held_back, raw_not_streaming, raw_messages = m_tot.groups()
            said_raw[process].add((
                instance, int(at_str), last == "1", raw_totals,
                raw_held_back or "", raw_not_streaming or "", raw_messages or "",
            ))
        elif METRIC_TAG[of].search(text):
            m_any = TOTALS.search(text)
            if m_any and m_any.group(1) == want_metric:
                faults.add(f"totals line for process {m_any.group(2)} at {m_any.group(4)} has no instance")
            elif instance and not instance.startswith("metric="):
                faults.add(f"malformed {want_metric} totals line on {instance}")
            else:
                faults.add(f"malformed {want_metric} totals line")

        if instance and (ended := SNAPSHOT_ENDED.search(rest)):
            snapshot_ends[instance].append(int(ended.group(1)) * 1000)

        m_apart = ONE_APART.search(rest) if instance else None
        if m_apart and m_apart.group(1) == want_apart:
            _, process, word, num_str, authorization = m_apart.groups()
            proc_instances[process].add(instance)
            num = int(num_str)
            if apart_words and word not in apart_words:
                faults.add(f"process {process} has unknown {of} apart end {word!r}")
            elif num <= 0:
                faults.add(f"process {process} has invalid {word} number {num}")
            else:
                existing = apart[process, word].get(num)
                if existing is not None and existing != authorization:
                    faults.add(f"process {process} has conflicting authorizations for {word} number {num}")
                else:
                    apart[process, word][num] = authorization
                    if word == NO_SNAPSHOT and log_ts is not None:
                        without_snapshot.append((process, num, instance, log_ts))
        elif want_apart and APART_TAG[of].search(text):
            m_any = ONE_APART.search(text)
            if m_any and m_any.group(1) == want_apart:
                _, process, word, num_str, authorization = m_any.groups()
                faults.add(f"line of {want_apart} for process {process} {word} number {num_str} has no instance")
                num = int(num_str)
                if apart_words and word not in apart_words:
                    faults.add(f"process {process} has unknown {of} apart end {word!r}")
                elif num > 0:
                    existing = apart[process, word].get(num)
                    if existing is not None and existing != authorization:
                        faults.add(f"process {process} has conflicting authorizations for {word} number {num}")
                    else:
                        apart[process, word][num] = authorization
            else:
                faults.add(f"malformed {want_apart} line")

        m_diff = ONE_DIFF.search(rest) if instance else None
        if m_diff and m_diff.group(1) == want_diff:
            if log_ts is None:
                faults.add(f"line of {want_diff} on {instance} has no timestamp")
                diffs[instance].add((None, text))
            else:
                diffs[instance].add((log_ts, text))
        elif DIFF_TAG[of].search(text):
            m_any = ONE_DIFF.search(text)
            if m_any and m_any.group(1) == want_diff:
                faults.add(f"line of {want_diff} has no instance")
                diffs[""].add((None, text))
            else:
                faults.add(f"malformed {want_diff} line")
                diffs["" if not instance or instance == want_diff else instance].add((None, text))

    valid_totals: dict[str, list[Line]] = {}
    for process, found in sorted(said_raw.items()):
        parsed_lines: list[Line] = []
        for instance, at, last, raw_totals, raw_held_back, raw_not_streaming, raw_messages in sorted(found):
            cleaned = _parse_counts(raw_totals, process=process, at=at, what="totals", faults=faults)
            if cleaned is None:
                continue
            if of == "heartbeat":
                unknown = next((k for k in cleaned if k not in HEARTBEAT_TOTAL_WORDS), None)
                if unknown is not None:
                    faults.add(f"process {process} has unknown heartbeat word {unknown!r} in totals at {at}")
                    continue
            if of in EDGE_WORDS and size:
                its_words, asked, held_back_words = EDGE_WORDS[of]
                unknown = next(
                    (k for k in cleaned if k not in its_words and (asked is None or not asked.fullmatch(k))),
                    None,
                )
                if unknown is not None:
                    # "passed.other" and its like: a node that counts 64 words does not tell apart what came after.
                    kind = f"more {of} words than it counts," if unknown.endswith(".other") else f"invalid {of} word"
                    faults.add(f"process {process} has {kind} {unknown!r} in totals at {at}")
                    continue
            arrived_count = cleaned.get("arrived", 0)
            ended_count = sum(v for k, v in cleaned.items() if k != "arrived")
            if ended_count > arrived_count:
                faults.add(
                    f"process {process} has impossible totals at {at}: "
                    f"{ended_count} ended is more than {arrived_count} arrived"
                )
                continue
            cleaned_held: dict[str, int] = {}
            if of in EDGE_WORDS and size:
                if not raw_held_back:
                    faults.add(f"process {process} has no held_back at {at}")
                    continue
                by_word = _parse_counts(raw_held_back, process=process, at=at, what="held_back", faults=faults)
                if by_word is None:
                    continue
                unknown = next((k for k in by_word if k not in held_back_words), None)
                if unknown is not None:
                    faults.add(f"process {process} has invalid {of} word {unknown!r} in held_back at {at}")
                    continue
                if any(count > cleaned.get(word, 0) for word, count in by_word.items()):
                    faults.add(f"process {process} has impossible held_back at {at}: more than its totals")
                    continue
                cleaned_held = by_word
            elif of == "heartbeat" and raw_held_back:
                parsed_held = _parse_counts(raw_held_back, process=process, at=at, what="held_back", faults=faults)
                if parsed_held is None:
                    continue
                held_bad = False
                held_by_word: Counter[str] = Counter()
                held_hours: set[str] = set()
                for key, value in parsed_held.items():
                    matched_key = HEARTBEAT_HELD_BACK_KEY.fullmatch(key)
                    hour_ms = _held_back_hour_ms(matched_key.group(2)) if matched_key is not None else None
                    if matched_key is None or hour_ms is None:
                        faults.add(
                            f"process {process} has invalid held_back at {at}: "
                            f"key {key!r} is not <same|differs>@YYYY-MM-DDTHH"
                        )
                        held_bad = True
                        break
                    if hour_ms > at + HELD_BACK_CLOCK_SKEW_MS:
                        faults.add(
                            f"process {process} has future held_back admission hour "
                            f"{matched_key.group(2)!r} at {at}"
                        )
                        held_bad = True
                        break
                    held_by_word[matched_key.group(1)] += value
                    held_hours.add(matched_key.group(2))
                if held_bad:
                    continue
                if len(held_hours) > HEARTBEAT_HELD_BACK_HOURS:
                    faults.add(
                        f"process {process} has invalid held_back at {at}: "
                        f"more than {HEARTBEAT_HELD_BACK_HOURS} admission hours"
                    )
                    continue
                over = next((word for word, count in held_by_word.items() if count > cleaned.get(word, 0)), None)
                if over is not None:
                    faults.add(
                        f"process {process} has impossible held_back at {at}: "
                        f"{over} exceeds totals"
                    )
                    continue
                cleaned_held = parsed_held
            whole = _whole(cleaned, cleaned_held)
            cleaned_not_streaming, cleaned_messages = (
                _subset(raw, what, whole, of=of, size=size, process=process, at=at, faults=faults)
                for what, raw in (("not_streaming", raw_not_streaming), ("messages", raw_messages))
            )
            if cleaned_not_streaming is None or cleaned_messages is None:
                continue
            if any(
                n + cleaned_messages.get(word, 0) > whole.get(word, 0) for word, n in cleaned_not_streaming.items()
            ):
                faults.add(f"process {process} has impossible not_streaming and messages at {at}: more than its totals")
                continue
            proc_instances[process].add(instance)
            parsed_lines.append(
                Line(
                    at, last, cleaned, instance, cleaned_held,
                    cleaned_not_streaming, bool(raw_not_streaming),
                    cleaned_messages, bool(raw_messages),
                )
            )
        if parsed_lines:
            deduped: list[Line] = []
            seen_parsed: set[
                tuple[
                    int,
                    bool,
                    tuple[tuple[str, int], ...],
                    tuple[tuple[str, int], ...],
                    bool,
                    tuple[tuple[str, int], ...],
                    bool,
                    tuple[tuple[str, int], ...],
                    str,
                ]
            ] = set()
            for one in parsed_lines:
                sig = (
                    one.at,
                    one.last,
                    tuple(sorted(one.totals.items())),
                    tuple(sorted(one.held_back.items())),
                    one.has_not_streaming,
                    tuple(sorted(one.not_streaming.items())),
                    one.has_messages,
                    tuple(sorted(one.messages.items())),
                    one.instance,
                )
                if sig not in seen_parsed:
                    seen_parsed.add(sig)
                    deduped.append(one)
            deduped.sort(
                key=lambda one: (
                    one.at,
                    one.last,
                    one.totals.get("arrived", 0),
                    sum(one.totals.values()),
                    sorted(one.totals.items()),
                    sum(one.held_back.values()),
                    sorted(one.held_back.items()),
                    one.has_not_streaming,
                    sum(one.not_streaming.values()),
                    sorted(one.not_streaming.items()),
                    one.has_messages,
                    sum(one.messages.values()),
                    sorted(one.messages.items()),
                    one.instance,
                )
            )
            valid_totals[process] = deduped

    instances: dict[str, str] = {}
    for process, insts in sorted(proc_instances.items()):
        if len(insts) > 1:
            faults.add(f"process {process} appears on more than one instance: {', '.join(sorted(insts))}")
        instances[process] = min(insts)

    between = frozenset(
        (process, number) for process, number, instance, at in without_snapshot
        if any(0 <= at - ended <= NO_SNAPSHOT_MS for ended in snapshot_ends[instance])
    )
    return Parsed(valid_totals, instances, dict(apart), dict(diffs), sorted(faults), between)


def of_the_day(lines: list[Line], start: int, end: int) -> tuple[Line | None, Line, bool]:
    """What a process had strictly before its day, the line that its day ends
    with, and whether that one has everything. RunningTotals.flush floors
    timestamps to milliseconds, so a line at exactly start can include events
    after start and cannot serve as the pre-window baseline."""
    before = [line for line in lines if line.at < start]
    for line in lines:
        if not line.open and (line.last or line.at >= end):
            return (before[-1] if before else None), line, True
    return (before[-1] if before else None), lines[-1], False


def differed_near(
    said: list[Line], start: int, end: int, words: Iterable[str] = ("differs",),
) -> tuple[Counter[str], int, int]:
    """How many more differences a process's totals have ten minutes after a day
    or a size, or once all that arrived in it has its end, than they had ten
    minutes before it, by word, and between what times: each of those is of it,
    and its own line may be lost. A process without totals from before counts
    from none, whether it started since or its totals are not here."""
    before = [line for line in said if line.at < start - SILENT]
    after = next((line for line in said if line.at >= end + SILENT), said[-1])
    after = max(after, of_the_day(said, start, end)[1], key=said.index)  # as written: two can have one time
    had = before[-1].totals if before else {}
    got = Counter({
        word: n for word in words if (n := after.totals.get(word, 0) - had.get(word, 0)) > 0
    })
    return got, before[-1].at if before else start - SILENT, after.at


def surely_within(
    lines: list[Line],
    start: int,
    end: int,
    *,
    words: Sequence[str] = COMPARED,
    not_streaming: bool = False,
    messages: bool = False,
) -> int:
    """How many ends of `words` from the window's own requests ended between
    the first and the last of its lines within [start, end): those in flight by
    the first are left out, since they may have arrived before. With
    `not_streaming` or `messages`, lines without the member are not read as
    zero: the count starts at the first in-window line that carries it."""
    if not_streaming:
        within = [line for line in lines if start <= line.at < end and line.has_not_streaming]
    elif messages:
        within = [line for line in lines if start <= line.at < end and line.has_messages]
    else:
        within = [line for line in lines if start <= line.at < end]
    if not within:
        return 0
    first, last = within[0], within[-1]
    if not_streaming:
        had, has = first.not_streaming, last.not_streaming
    elif messages:
        had, has = first.messages, last.messages
    else:
        had, has = first.totals, last.totals
    return max(0, sum(has.get(word, 0) - had.get(word, 0) for word in words) - first.open)


def surely_within_held_back(
    lines: list[Line],
    start: int,
    end: int,
    *,
    words: Sequence[str] = COMPARED,
) -> int:
    """How many held-back ends of `words` ended between the first and the last
    of the process's lines within [start, end), less those in flight at the
    first line. Those counted by the hour of admission are taken only from
    streams admitted in UTC hours beginning at least HELD_BACK_CLOCK_SKEW_MS
    after start and before end."""
    within = [line for line in lines if start <= line.at < end]
    if not within:
        return 0
    first, last = within[0], within[-1]
    min_hour_ms = start + HELD_BACK_CLOCK_SKEW_MS
    delta = 0
    for key, count in last.held_back.items():
        word, by_hour, hour = key.partition("@")
        if word not in words:
            continue
        hour_ms = _held_back_hour_ms(hour)
        if by_hour and (
            hour_ms is None or not (min_hour_ms <= hour_ms < end) or hour_ms > last.at + HELD_BACK_CLOCK_SKEW_MS
        ):
            continue
        delta += max(0, count - first.held_back.get(key, 0))
    return max(0, delta - first.open)


def _compared_more(had: Mapping[str, int], has: Mapping[str, int], words: Sequence[str] = COMPARED) -> int:
    return sum(has.get(word, 0) - had.get(word, 0) for word in words)


def compared_beside_the_hundredth(before: Mapping[str, int], close: Mapping[str, int]) -> int:
    """How many comparisons of not_streaming or messages, from a process's last line
    before the window (or from none if it has none) to its closing line, are not of
    the hundredth. A node whose release does not say which are has none that is."""
    return max(0, _compared_more(before, close) - _compared_more(before, close, HUNDREDTH_COMPARED))


def gap_faults(process: str, times: Sequence[int], start: int, end: int) -> list[str]:
    """Gaps over SILENT between consecutive reports overlapping (start, end)."""
    return [
        f"process {process} says nothing from {one} to {after}"
        for one, after in itertools.pairwise(times)
        if after - one > SILENT and after > start and one < end
    ]


def last_line_faults(process: str, lines: list[Line]) -> list[str]:
    """Any totals line after a process's last=1 line, wherever its lines fall."""
    return [
        f"process {process} has a totals line at {after.at} after its last=1 line at {one.at}"
        for one, after in zip(lines, lines[1:], strict=False)
        if one.last
    ]


def faults_of(
    process: str, lines: list[Line], start: int, end: int, *, of: str = "heartbeat", gaps: bool = True
) -> list[str]:
    """What its lines leave unsaid between the day's start and its end. With
    `gaps` False another reader looks for the times it says nothing."""
    found = []
    for one, after in zip(lines, lines[1:], strict=False):
        if any(after.totals.get(word, 0) < n for word, n in one.totals.items()):
            found.append(f"process {process} counts less at {after.at} than at {one.at}")
        if of in EDGE_WORDS:
            had_whole, has_whole = one.whole, after.whole
            for part, had, has in (
                ("held_back", one.held_back, after.held_back),
                ("not_streaming", one.not_streaming, after.not_streaming),
                ("messages", one.messages, after.messages),
            ):
                for word in sorted(had.keys() | has.keys()):
                    more = has.get(word, 0) - had.get(word, 0)
                    if more < 0:
                        found.append(f"process {process} counts less {part} at {after.at} than at {one.at}")
                    elif more > has_whole.get(word, 0) - had_whole.get(word, 0) or (
                        word.startswith(OF_THE_HUNDREDTH)
                        and more > _compared_more(had, has, (word.removeprefix(OF_THE_HUNDREDTH),))
                    ):
                        found.append(
                            f"process {process} {part} increment for {word} at {after.at} "
                            f"exceeds totals increment since {one.at}"
                        )
            for word in sorted(
                one.not_streaming.keys() | after.not_streaming.keys()
                | one.messages.keys() | after.messages.keys()
            ):
                ns_more = after.not_streaming.get(word, 0) - one.not_streaming.get(word, 0)
                msg_more = after.messages.get(word, 0) - one.messages.get(word, 0)
                if ns_more > 0 and msg_more > 0 and ns_more + msg_more > has_whole.get(word, 0) - had_whole.get(word, 0):
                    found.append(
                        f"process {process} not_streaming and messages increment for {word} at {after.at} "
                        f"exceeds totals increment since {one.at}"
                    )
        if of == "heartbeat":
            after_hours = {key.partition("@")[2] for key in after.held_back}
            min_after = min(after_hours) if after_hours else None
            for key, n in one.held_back.items():
                if key in after.held_back:
                    if after.held_back[key] < n:
                        found.append(f"process {process} counts less held_back at {after.at} than at {one.at}")
                        break
                else:
                    hour = key.partition("@")[2]
                    if (
                        len(after_hours) != HEARTBEAT_HELD_BACK_HOURS
                        or min_after is None
                        or not hour < min_after
                    ):
                        found.append(f"process {process} counts less held_back at {after.at} than at {one.at}")
                        break
            for word in COMPARED:
                hb_inc = sum(
                    max(0, count - one.held_back.get(key, 0))
                    for key, count in after.held_back.items()
                    if key.partition("@")[0] == word
                )
                tot_inc = after.totals.get(word, 0) - one.totals.get(word, 0)
                if hb_inc > tot_inc:
                    found.append(
                        f"process {process} held_back increment for {word} at {after.at} "
                        f"exceeds totals increment since {one.at}"
                    )
        if gaps:
            found.extend(gap_faults(process, (one.at, after.at), start, end))
    return found


def size_fault(of: str, start: int, end: int, *, tenth: bool = False, quiet_tenth: bool = False) -> str | None:
    """Why [start, end) is no window of a size, or none."""
    if end <= start:
        return "a size's end must be after its start"
    if end - start < WINDOW_MS:
        return "a size's window is four hours or more"
    if of == "heartbeat" and end - start > DAY_MS:
        return "a size of heartbeats is a day at most"
    if tenth and end - start < DAY_MS:
        return "a tenth with too few has run a day or more"
    if quiet_tenth and end - start < QUIET_TENTH_MS:
        return "a tenth that got next to none has run twelve hours or more"
    return None


def day(
    lines: Iterable[str],
    of: str,
    start: int,
    end: int,
    served: Mapping[str, Sequence[int]],
    explained: Sequence[str] = (),
    earlier: Sequence[int] = (),
    *,
    size: bool = False,
    tenth: bool = False,
    quiet_tenth: bool = False,
    few_tickets: bool = False,
    not_streaming: str | None = None,
    messages: str | None = None,
    no_least: bool = False,
    passes: Mapping[str, Passes] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """What the day (or size, when `size=True`) from `start` to `end`, in
    milliseconds, came to, and the authorizations of the requests counted
    apart. `tenth` is a first size that has too few for the numbers of a size;
    `quiet_tenth` asks of a first size whether it got next to none of its step's;
    `few_tickets` is a size whose requests mostly have no ticket to be compared by;
    `not_streaming` is what the edge does with the settles of a size of step 17;
    `messages` is what the edge does with the settles of a size of step 15.
    `no_least` drops the served and held-back minimums for `--of heartbeat --size`
    while keeping every other check."""
    if tenth and not size:
        raise ValueError("--tenth is for a size")
    if not_streaming and messages:
        raise ValueError(BOTH_SUBSETS)
    if not_streaming and not (size and of == "settle"):
        raise ValueError(NOT_STREAMING_FOR)
    if tenth and not_streaming == "answered":
        raise ValueError(NOT_STREAMING_TENTH)
    if messages and not (size and of == "settle"):
        raise ValueError(MESSAGES_FOR)
    if tenth and messages == "answered":
        raise ValueError(MESSAGES_TENTH)
    if quiet_tenth and (tenth or "compared" not in (not_streaming, messages)):
        raise ValueError(QUIET_TENTH_FOR)
    if few_tickets and (tenth or quiet_tenth or "compared" not in (not_streaming, messages)):
        raise ValueError(FEW_TICKETS_FOR)
    if no_least and (not size or of != "heartbeat"):
        raise ValueError("--no-least is for --of heartbeat --size")
    if no_least and tenth:
        raise ValueError("--no-least cannot be used with --tenth")
    if size:
        fault = size_fault(of, start, end, tenth=tenth, quiet_tenth=quiet_tenth)
        if fault:
            raise ValueError(fault)
        if earlier:
            raise ValueError("--earlier does not apply to a size")
        least = LEAST
    else:
        if end - start < WINDOW_MS:
            raise ValueError("a gate's window is four hours or more")
        if earlier and end - start != DAY_MS:
            raise ValueError("--earlier is for a day of 24 hours")
        if len(earlier) > EARLIER_MAX:
            raise ValueError(f"at most {EARLIER_MAX} earlier days")
        if any(type(n) is not int or n < 0 for n in earlier):
            raise ValueError("earlier day counts must be whole numbers of zero or more")
        if earlier:
            denom = 2 * len(earlier)
            least = max(LEAST, (sum(earlier) + denom - 1) // denom)
        else:
            least = LEAST

    ends: Counter[str] = Counter()
    held_back_ends: Counter[str] = Counter()
    not_streaming_ends: Counter[str] = Counter()
    messages_ends: Counter[str] = Counter()
    parsed = read(lines, of, size=size)
    totals, instances, numbered, diffs = parsed.totals, parsed.instances, parsed.apart, parsed.diffs
    faults: list[str] = list(parsed.faults)
    apart: set[str] = set()
    forced: dict[str, int] = {}
    explained_set = set(explained)
    processes = arrived = compared = 0
    size_served = size_held_back_compared = beside_the_hundredth = between_snapshots = 0
    # Those that started at the end or later: nothing of theirs is the day's but a difference near it.
    later = {process for process, said_of in (passes or {}).items() if said_of.began >= end}

    served_in_day: dict[str, list[int]] = {}
    for inst, times in served.items():
        in_day = sorted(t for t in times if start <= t < end)
        if in_day:
            served_in_day[inst] = in_day
    if not served_in_day:
        faults.append("served file has no requests within the window")

    if passes is not None:
        faults += passes_faults(passes, totals, start, end)
        # A difference near the end may be of one that started in the ten minutes
        # after it, whose totals are wanted from past them too (differed_near).
        for process, said_of in passes.items():
            last = totals.get(process, [])[-1:]
            if end <= said_of.began < end + SILENT and not any(one.last or one.at >= end + SILENT for one in last):
                forced[process] = last[0].at if last else said_of.began

    lines_by_instance: dict[str, list[Line]] = defaultdict(list)
    reports: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for process, said in totals.items():
        began = passes[process].began if passes is not None and process in passes else 0
        for line in said:
            lines_by_instance[line.instance].append(line)
            reports[line.instance].append((line.at, began))

    diff_words = DIFF_WORDS[of]
    within_differs_by_instance: Counter[str] = Counter()
    totals_differs_by_instance: Counter[str] = Counter()
    other_differs_by_instance: dict[str, Counter[str]] = defaultdict(Counter)
    span_lo: dict[str, int] = {}
    span_hi: dict[str, int] = {}
    forced_by_instance: dict[str, list[tuple[str, int]]] = defaultdict(list)

    for process, said in sorted(totals.items()):
        inst = instances[process]
        faults += last_line_faults(process, said)
        got_differs, lo, hi = differed_near(said, start, end, diff_words)
        if passes is not None and process in passes and passes[process].began >= end + SILENT:
            got_differs.clear()
        differed = sum(got_differs.values())
        if differed > 0:
            totals_differs_by_instance[inst] += differed
            for word, n in got_differs.items():
                if word != "differs":
                    other_differs_by_instance[inst][word] += n
            span_lo[inst] = min(span_lo.get(inst, lo), lo)
            span_hi[inst] = max(span_hi.get(inst, hi), hi)

        if process in later:
            if passes is not None and passes[process].began < end + SILENT:
                faults += faults_of(process, said, start, end, of=of, gaps=False)
            continue
        before_line, close, whole = of_the_day(said, start, end)
        had = before_line.totals if before_line is not None else {}

        if close.at < start:
            # The balancer's sample may have none of what it answered after its
            # last line, so at the edge it is no sign that it did not.
            passed = passes[process].at if passes is not None and process in passes else []
            may_have_served = passes is not None and max([close.at, *passed]) >= start - SILENT
            if close.open:
                faults.append(f"process {process} has {close.open} at {close.at} that arrived and did not end")
            if not close.last and (inst in served_in_day or close.open or may_have_served):
                forced[process] = close.at
                forced_by_instance[inst].append((process, close.at))
            faults += faults_of(process, said, start, end, of=of, gaps=False)
            continue

        within = [line for line in said if start <= line.at < end]
        if within:
            diff_increase = sum(
                max(0, within[-1].totals.get(word, 0) - within[0].totals.get(word, 0))
                for word in diff_words
            )
            if diff_increase > 0:
                within_differs_by_instance[inst] += diff_increase

        if close.open:
            faults.append(f"process {process} has {close.open} at {close.at} that arrived and did not end")
        # Its totals are wanted for ten minutes more (differed_near).
        short = not said[-1].last and said[-1].at < end + SILENT
        if short or (not whole and close.at < end):
            forced[process] = said[-1].at
            forced_by_instance[inst].append((process, said[-1].at))
        faults += faults_of(process, said, start, end, of=of, gaps=passes is None)
        compared += surely_within(said, start, end)
        if not_streaming:
            had_ns = before_line.not_streaming if before_line is not None else _EMPTY_COUNTS
            size_served += surely_within(said, start, end, words=NOT_STREAMING[not_streaming], not_streaming=True)
            if not_streaming == "answered":
                size_held_back_compared += surely_within(said, start, end, words=HUNDREDTH_COMPARED, not_streaming=True)
                beside_the_hundredth += compared_beside_the_hundredth(had_ns, close.not_streaming)
            not_streaming_ends.update({
                word: n - had_ns.get(word, 0) for word, n in close.not_streaming.items() if n > had_ns.get(word, 0)
            })
        elif messages:
            had_msg = before_line.messages if before_line is not None else _EMPTY_COUNTS
            size_served += surely_within(said, start, end, words=NOT_STREAMING[messages], messages=True)
            if messages == "answered":
                size_held_back_compared += surely_within(said, start, end, words=HUNDREDTH_COMPARED, messages=True)
                beside_the_hundredth += compared_beside_the_hundredth(had_msg, close.messages)
            messages_ends.update({
                word: n - had_msg.get(word, 0) for word, n in close.messages.items() if n > had_msg.get(word, 0)
            })
        elif size:
            size_served += surely_within(said, start, end, words=SERVED[of])
            size_held_back_compared += surely_within_held_back(said, start, end, words=COMPARED)
        if size:
            had_held = before_line.held_back if before_line is not None else {}
            min_hour_ms = start + HELD_BACK_CLOCK_SKEW_MS
            for key, n in close.held_back.items():
                word, by_hour, hour = key.partition("@")
                hour_ms = _held_back_hour_ms(hour)
                if by_hour and (
                    hour_ms is None or not (min_hour_ms <= hour_ms < end)
                    or hour_ms > close.at + HELD_BACK_CLOCK_SKEW_MS
                ):
                    continue
                delta = n - had_held.get(key, 0)
                if delta > 0:
                    held_back_ends[word] += delta
        came = {word: n - had.get(word, 0) for word, n in close.totals.items() if n > had.get(word, 0)}
        arrived += came.pop("arrived", 0)
        for word in diff_words:
            came.pop(word, 0)
        processes += bool(came) or differed > 0
        ends.update(came)
        for word, n in came.items():
            if word.split(".")[0] not in APART[of]:
                continue
            told = numbered.get((process, word), {})
            for number in range(had.get(word, 0) + 1, had.get(word, 0) + n + 1):
                if number in told:
                    apart.add(told[number])
                    between_snapshots += word == NO_SNAPSHOT and (process, number) in parsed.between
                else:
                    faults.append(f"process {process} has no line of its {word} number {number}")

    for (process, word), told in sorted(numbered.items()):
        if process in later:
            continue
        if process in totals:
            last_count = totals[process][-1].totals.get(word, 0)
        else:
            faults.append(f"process {process} has a line of {word} and no totals")
            last_count = 0
        past = [number for number in told if number > last_count]
        if past:
            highest = max(past)
            ends[word] += highest - last_count
            for number in range(last_count + 1, highest + 1):
                if number in told:
                    apart.add(told[number])
                    between_snapshots += word == NO_SNAPSHOT and (process, number) in parsed.between
                else:
                    faults.append(f"process {process} has no line of its {word} number {number}")

    for inst in sorted(set(diffs) | set(totals_differs_by_instance) | set(within_differs_by_instance)):
        diff_entries = diffs.get(inst, set())
        untimestamped = [text for ts, text in diff_entries if ts is None]
        in_day_diffs = [text for ts, text in diff_entries if ts is not None and start <= ts < end]
        # A process ended by force may have written one just past an end of the
        # day, of a request within it, and no totals of it: so near, all count.
        near = sum(ts is not None and start - SILENT <= ts < end + SILENT for ts, _ in diff_entries)
        if not inst:
            if untimestamped or near:
                ends["differs"] += len(untimestamped) + near
            continue
        reported_span = totals_differs_by_instance.get(inst, 0)
        reported_within = within_differs_by_instance.get(inst, 0)
        if (untimestamped or near) and inst not in lines_by_instance:
            faults.append(f"instance {inst} has a line of {DIFF_LINE[of]} and no totals")
        other_diffs = other_differs_by_instance.get(inst)
        other_total = sum(other_diffs.values()) if other_diffs else 0
        if other_diffs:
            ends.update(other_diffs)
        diff_total = len(untimestamped) + max(near, reported_span) - other_total
        if diff_total:
            ends["differs"] += diff_total
        if reported_within > len(in_day_diffs):
            faults.append(
                f"instance {inst} totals report {reported_within} differs within the day "
                f"but only {len(in_day_diffs)} {DIFF_LINE[of]} lines were timestamped within the day"
            )
        elif reported_span > 0:
            lo = span_lo.get(inst, start)
            hi = span_hi.get(inst, end)
            span_diffs = [text for ts, text in diff_entries if ts is not None and lo <= ts <= hi]
            if reported_span > len(span_diffs):
                faults.append(
                    f"instance {inst} totals report {reported_span} differs across the day boundary "
                    f"but only {len(span_diffs)} {DIFF_LINE[of]} lines were logged in that span"
                )

    for inst, times in sorted(served_in_day.items()):
        inst_lines = lines_by_instance.get(inst, [])
        no_process = not any(line.at >= start for line in inst_lines) and not forced_by_instance.get(inst)
        if no_process:
            forced[inst] = times[-1]
        if no_process and inst in explained_set:
            continue
        said_at = sorted(reports.get(inst, ()))
        # Each until the node's next process started, which had to report for itself.
        starts = sorted({began for _, began in said_at})
        explained_stops = [
            (at, min([at + SILENT, *(began - 1 for began in starts if began > at)]))
            for process, at in forced_by_instance.get(inst, ()) if process in explained_set
        ]
        uncovered: dict[int, int] = {}
        for t in times:
            # A process says nothing of what was served before it started.
            in_time = said_at[bisect.bisect_left(said_at, (t, 0)) : bisect.bisect_left(said_at, (t + SILENT + 1, 0))]
            if any(began <= t for _, began in in_time):
                continue
            # An explained forced stop may have served requests after its last line
            # within the ten-minute reporting window before it died.
            if any(at < t <= until for at, until in explained_stops):
                continue
            bucket = (t - start) // SILENT
            if bucket not in uncovered:
                uncovered[bucket] = t
        for bucket in sorted(uncovered):
            faults.append(f"instance {inst} served at {uncovered[bucket]} with no totals line")

    if len(forced) > FORCED:
        faults.append(f"{len(forced)} processes were ended by force, more than {FORCED}")
    unexplained = {who: at for who, at in forced.items() if who not in explained_set}
    right = SIZE_RIGHT[of] if size else frozenset()
    wrong = {
        word: n
        for word, n in sorted((ends - Counter({NO_SNAPSHOT: between_snapshots})).items())
        if word in WRONG_WORDS[of] - right or word.split(".")[0] in WRONG_PREFIXES[of] - right
    }
    if not_streaming == "compared":
        # The edge is to leave each of these to Python, whatever it does with a stream's.
        wrong |= {f"not_streaming.{word}": n for word, n in sorted(not_streaming_ends.items())
                  if word.split(".")[0] in SIZE_RIGHT[of]}
    if messages == "compared":
        # The edge is to leave each of these to Python, whatever it does with a stream's.
        wrong |= {f"messages.{word}": n for word, n in sorted(messages_ends.items())
                  if word.split(".")[0] in SIZE_RIGHT[of]}
    if beside_the_hundredth:
        # It answers every workspace's by now, so it compares the hundredth and no other.
        wrong["compared_beside_the_hundredth"] = beside_the_hundredth
    whole = not faults and not unexplained
    sorted_apart = sorted(apart)
    apart_sha256 = hashlib.sha256("".join(f"{one}\n" for one in sorted_apart).encode("utf-8")).hexdigest()
    result: dict[str, Any] = {
        "of": of,
        "start": _iso_ms(start),
        "end": _iso_ms(end),
        "processes": processes,
        "arrived": arrived,
        "compared": compared,
        "ends": dict(sorted(ends.items())),
        "faults": len(faults),
        "first_of_them": faults[:20],
        "ended_by_force": dict(sorted(forced.items())),
        "unexplained": sorted(unexplained),
        "wrong": wrong,
        "between_snapshots": between_snapshots,
        "apart": len(sorted_apart),
        "apart_sha256": apart_sha256,
        "whole": whole,
    }
    if size:
        served_least = 0 if no_least or quiet_tenth or few_tickets else (TENTH_SERVED_LEAST if tenth else SIZE_SERVED_LEAST)
        # While the edge compares each of step 17's or step 15's, its hundredth is for close_off.py.
        held_back_least = (
            0 if no_least or tenth or not_streaming == "compared" or messages == "compared"
            else SIZE_HELD_BACK_LEAST
        )
        result.update({
            "size": True,
            "tenth": tenth,
            "no_least": no_least,
            "served": size_served,
            "served_least": served_least,
            "held_back_compared": size_held_back_compared,
            "held_back_least": held_back_least,
            "held_back_ends": dict(sorted(held_back_ends.items())),
            **({"not_streaming": not_streaming, "not_streaming_ends": dict(sorted(not_streaming_ends.items()))}
               if not_streaming else {}),
            **({"messages": messages, "messages_ends": dict(sorted(messages_ends.items()))}
               if messages else {}),
        })
        quiet = True
        if quiet_tenth or few_tickets:
            not_quiet = sorted(word for word in ends if not {word, word.split(".")[0]} & QUIET_TENTH_ENDS)
            quiet = not not_quiet and not forced
            if few_tickets:
                # The step's own may be none. That nothing at all was compared is a comparison that is off.
                quiet = quiet and compared > 0
            result.update({"few_tickets": few_tickets, "not_quiet": not_quiet})
        if quiet_tenth:
            # Of the step's own ends those of its hundredth are there twice.
            own = {word: n for word, n in (not_streaming_ends or messages_ends).items() if not word.startswith("held_back.")}
            below = min(-(-QUIET_TENTH_A_DAY * (end - start) // DAY_MS), TENTH_SERVED_LEAST)
            quiet = quiet and sum(own.values()) < below
            result.update({"quiet_tenth": True, "step_ends": sum(own.values()), "step_ends_below": below})
        result.update({
            "counts": (
                whole
                and not wrong
                and quiet
                and size_served >= served_least
                and size_held_back_compared >= held_back_least
            ),
        })
    else:
        result["least"] = least
        result["counts"] = whole and not wrong and compared >= least
    return result, sorted_apart


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--of", choices=sorted(APART), required=True)
    parser.add_argument("--start", type=boundary_milliseconds, required=True)
    parser.add_argument("--end", type=boundary_milliseconds)
    parser.add_argument("--size", action="store_true")
    parser.add_argument("--tenth", action="store_true")
    parser.add_argument("--quiet-tenth", action="store_true")
    parser.add_argument(
        "--few-tickets", action="store_true",
        help="for a quarter alone, and only once the owner lets all follow it without its thousand; never for all itself")
    parser.add_argument("--not-streaming", choices=sorted(NOT_STREAMING))
    parser.add_argument("--messages", choices=sorted(NOT_STREAMING))
    parser.add_argument("--no-least", action="store_true")
    parser.add_argument("--served", type=Path, required=True, metavar="FILE")
    parser.add_argument("--passes", type=Path, metavar="FILE")
    parser.add_argument("--apart", type=Path)
    parser.add_argument("--explained", action="append", default=[], metavar="PROCESS")
    parser.add_argument("--earlier", action="append", type=non_negative_int, default=[], metavar="N")
    parser.add_argument("logs", nargs="*")
    args = parser.parse_args(argv)
    if args.size and args.earlier:
        parser.error("--earlier cannot be used with --size")
    if (args.of in PASSES) != bool(args.passes):
        parser.error(f"--of {args.of} {'requires' if args.of in PASSES else 'takes no'} --passes")
    if len(args.earlier) > EARLIER_MAX:
        parser.error(f"--earlier takes at most {EARLIER_MAX} days")
    end = args.end if args.end is not None else args.start + DAY_MS
    fault = size_fault(args.of, args.start, end, tenth=args.tenth, quiet_tenth=args.quiet_tenth) if args.size else None
    if fault:
        parser.error(fault)
    if args.tenth and not args.size:
        parser.error("--tenth is for a size")
    if args.not_streaming and args.messages:
        parser.error(BOTH_SUBSETS)
    if args.not_streaming and not (args.size and args.of == "settle"):
        parser.error(NOT_STREAMING_FOR)
    if args.tenth and args.not_streaming == "answered":
        parser.error(NOT_STREAMING_TENTH)
    if args.messages and not (args.size and args.of == "settle"):
        parser.error(MESSAGES_FOR)
    if args.tenth and args.messages == "answered":
        parser.error(MESSAGES_TENTH)
    if args.quiet_tenth and (args.tenth or "compared" not in (args.not_streaming, args.messages)):
        parser.error(QUIET_TENTH_FOR)
    if args.few_tickets and (args.tenth or args.quiet_tenth or "compared" not in (args.not_streaming, args.messages)):
        parser.error(FEW_TICKETS_FOR)
    if args.no_least and (not args.size or args.of != "heartbeat"):
        parser.error("--no-least is for --of heartbeat --size")
    if args.no_least and args.tenth:
        parser.error("--no-least cannot be used with --tenth")
    if args.end is not None and not args.size:
        if end - args.start < WINDOW_MS:
            parser.error("a gate's window is four hours or more")
        if args.earlier:
            parser.error("--earlier is for a day, which has no --end")
    try:
        with args.served.open(encoding="utf-8") as handle:
            served = read_served(handle)
        passes = None
        if args.passes:
            with args.passes.open(encoding="utf-8") as handle:
                passes = read_passes(handle, args.of)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    with fileinput.input(args.logs, encoding="utf-8") as lines:
        found, apart = day(
            lines,
            args.of,
            args.start,
            end,
            served,
            args.explained,
            args.earlier,
            size=args.size,
            tenth=args.tenth,
            quiet_tenth=args.quiet_tenth,
            few_tickets=args.few_tickets,
            not_streaming=args.not_streaming,
            messages=args.messages,
            no_least=args.no_least,
            passes=passes,
        )
    if args.apart:
        args.apart.write_text("".join(f"{one}\n" for one in apart), encoding="utf-8")
    print(json.dumps(found, indent=2))
    return 0 if found["counts"] else 1


if __name__ == "__main__":
    sys.exit(main())
