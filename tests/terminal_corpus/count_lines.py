"""Shared strict parser for `shape_counts` minute count lines.

Both `older.gaps` and `async_v1.gaps` read production `metric=settle_shapes`
lines through this parser so damaged lines, wrong metrics, oversized records,
and disallowed names are handled identically across wires.

Evidence limitation on ignored lines:
Mixed application logs may be passed directly to `gaps()`, so only lines
starting at column 0 with the exact `shape_counts.PREFIX` are parsed as count
records. Any other line (including blank lines, ordinary log lines, leading
whitespace before the prefix, a truncated prefix, or a count record embedded
later inside another line) is silently ignored and returns `None`. Callers
reading count-only exports where a damaged prefix would hide missing evidence
should check that every expected count line begins with `shape_counts.PREFIX`
before relying on a zero-gap result.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from trusted_router.services import shape_counts

SETTLE_NAMES: Callable[[str], bool] = shape_counts.settle_names()
TALLY_VALIDATORS: dict[str, Callable[[str], bool]] = {
    shape_counts.SETTLES.metric: SETTLE_NAMES,
    shape_counts.HEARTBEATS.metric: shape_counts.heartbeat_names(),
    shape_counts.LEASED.metric: shape_counts.leased_names(),
}
_COUNT_RECORD_RE: re.Pattern[str] = re.compile(
    r"metric=(?P<metric>\S+) more=(?P<more>\S+) counts=(?P<counts>.*)"
)
MAX_COUNT_LINE_BYTES: int = shape_counts.LINE_BYTES


class CountLineError(ValueError):
    """Raised when a count record line is damaged and cannot be trusted as evidence."""

    def __init__(self, line_number: int, reason: str, line: str) -> None:
        self.line_number = line_number
        self.reason = reason
        self.line = line
        preview = line.strip()
        if len(preview) > 160:
            preview = preview[:157] + "..."
        super().__init__(f"line {line_number}: {reason}: {preview!r}")


def _decode_counts_object(raw_counts: str, line_number: int, line: str) -> dict[str, int]:
    """Decode compact `counts={...}`, rejecting non-compact JSON, nesting, duplicates, or bad counts."""
    if not raw_counts.startswith("{") or not raw_counts.endswith("}"):
        raise CountLineError(
            line_number,
            "counts JSON must be a compact object with nothing before or after it",
            line,
        )

    object_calls = 0

    def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal object_calls
        if object_calls > 0:
            raise CountLineError(line_number, "nested object is not allowed in counts JSON", line)
        object_calls += 1
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise CountLineError(line_number, f"duplicate key in counts JSON: {key!r}", line)
            result[key] = value
        return result

    def _reject_constant(token: str) -> Any:
        raise CountLineError(line_number, f"invalid JSON constant in counts: {token!r}", line)

    try:
        payload = json.loads(
            raw_counts,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except CountLineError:
        raise
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise CountLineError(line_number, f"malformed counts JSON ({exc})", line) from exc

    if not isinstance(payload, dict):
        raise CountLineError(line_number, "counts JSON must be an object", line)
    if not payload:
        raise CountLineError(line_number, "counts JSON must not be empty", line)

    counts: dict[str, int] = {}
    for name, count in payload.items():
        if not isinstance(name, str):
            raise CountLineError(line_number, f"count key must be a string, got {name!r}", line)
        if isinstance(count, (dict, list)):
            raise CountLineError(
                line_number,
                f"nested value is not allowed in counts JSON for {name!r}",
                line,
            )
        if type(count) is not int or count <= 0:
            raise CountLineError(
                line_number,
                f"invalid count for {name!r}: expected positive whole number, got {count!r}",
                line,
            )
        counts[name] = count

    # Require exact compact JSON serialization matching shape_counts.line(),
    # which preserves spaces inside signature strings while rejecting extra
    # whitespace outside strings and non-canonical escapes.
    if raw_counts != json.dumps(counts, separators=(",", ":")):
        raise CountLineError(
            line_number,
            "counts JSON must be compact with no extra whitespace outside strings",
            line,
        )
    return counts


def parse_count_line(
    line: str,
    line_number: int,
    *,
    tally_validators: Mapping[str, Callable[[str], bool]] | None = None,
) -> tuple[str, bool, dict[str, int]] | None:
    """Parse one `shape_counts` count line into `(metric, more, counts)`.

    Expected exact format:
        `<PREFIX>metric=<metric> more=<0|1> counts=<compact JSON object>`

    Lines that do not start at column 0 with the exact `shape_counts.PREFIX`
    are treated as other log lines and silently ignored (`None`); this includes
    leading whitespace before the prefix, a truncated prefix, and a count
    record embedded after another log prefix on the same line. Any line
    starting with `shape_counts.PREFIX` must be under `MAX_COUNT_LINE_BYTES`,
    match the full format, name one of the three known tallies, carry a
    non-empty flat compact JSON object of positive integer counts, and use
    only names allowed by that tally's validator (or `"other"` / `"invalid"`),
    or else `CountLineError` is raised with the 1-based line number.
    """
    raw = line.removesuffix("\n").removesuffix("\r")
    if not raw.startswith(shape_counts.PREFIX):
        return None

    try:
        encoded = raw.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise CountLineError(
            line_number,
            f"count line is not valid UTF-8 ({exc})",
            line,
        ) from exc

    # Match shape_counts.line(), which includes the trailing newline in its
    # strict `< LINE_BYTES` limit.
    if len(encoded) + 1 >= MAX_COUNT_LINE_BYTES:
        raise CountLineError(
            line_number,
            f"count line exceeds maximum size ({MAX_COUNT_LINE_BYTES} bytes)",
            line,
        )

    rest = raw[len(shape_counts.PREFIX) :]
    match = _COUNT_RECORD_RE.fullmatch(rest)
    if match is None:
        raise CountLineError(
            line_number,
            "count line must match 'metric=<metric> more=<0|1> counts=<object>'",
            line,
        )

    validators = TALLY_VALIDATORS if tally_validators is None else tally_validators
    metric = match.group("metric")
    validator = validators.get(metric)
    if validator is None:
        raise CountLineError(line_number, f"unknown metric {metric!r}", line)

    more_text = match.group("more")
    if more_text not in ("0", "1"):
        raise CountLineError(line_number, f"more must be 0 or 1, got {more_text!r}", line)
    more = more_text == "1"

    counts = _decode_counts_object(match.group("counts"), line_number, line)
    for name in counts:
        if name != shape_counts.OTHER and name != shape_counts.INVALID and not validator(name):
            raise CountLineError(
                line_number,
                f"name not allowed for metric={metric}: {name!r}",
                line,
            )
    return metric, more, counts
