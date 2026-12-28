"""Signature calculation, inverse reconstruction (`case_for`), and count-line gap reporting."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import cast

from fastapi import HTTPException

from tests.terminal_corpus import count_lines
from tests.terminal_corpus.async_v1_cases import _build_counted_case_from_parts
from tests.terminal_corpus.async_v1_fixtures import (
    NOW,
    AsyncV1Case,
    CandidatesWord,
    HandlerFixture,
    HandoffFixtureName,
    Kind,
    Mode,
    _resolve_fixture,
)
from tests.terminal_corpus.async_v1_refused import RefusedCase
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import shape_counts

# -- signature_of, case_for, and gaps ----------------------------------------

CountLineError = count_lines.CountLineError
_SETTLE_NAMES: Callable[[str], bool] = count_lines.SETTLE_NAMES
_TALLY_VALIDATORS: dict[str, Callable[[str], bool]] = dict(count_lines.TALLY_VALIDATORS)

_ASYNC_SIGNATURE_RE: re.Pattern[str] = re.compile(
    r"wire=async-v1 kind=(?P<kind>settle|refund) mode=(?P<mode>sync|async) "
    r"candidates=(?P<candidates>[1s]) route=(?P<route>\S+) stream=(?P<stream>[tf]) "
    r"raw=(?P<raw>[-ntf01smlp]+) usage=(?P<usage>[-ntf01smlp]+) "
    r"charge=(?P<charge>[01sml]) observed=(?P<observed>[-ntf01smlp]+)"
)


def signature_of(
    case: AsyncV1Case | RefusedCase,
    *,
    fixture: HandlerFixture | HandoffFixtureName | None = None,
    now: int = NOW,
) -> str:
    """Signature production counts for a counted case.

    Refuses uncounted cases and verifies that `case` passes both
    `async_settle_handler.parse` and `async_settle_handler.verify` using the
    case's own fixture (unless an explicit `fixture` is given) before
    computing `shape_counts.async_settle_signature`.
    """
    if not case.counted:
        raise ValueError(f"uncounted case has no production signature: {case.tag!r}")
    resolved_fixture = case.fixture if fixture is None else _resolve_fixture(fixture)
    resolved_runtime = resolved_fixture.build_optional_runtime()
    if resolved_runtime is None:
        raise ValueError(f"case {case.tag!r} has no runtime")
    try:
        parsed = handler.parse(case.wire_bytes())
        handler.verify(parsed, resolved_runtime, case.kind, now)
    except HTTPException as exc:
        raise ValueError(
            f"case {case.tag!r} did not reach the count point: status={exc.status_code}"
        ) from exc
    return shape_counts.async_settle_signature(
        parsed,
        kind=case.kind,
        synchronous=case.synchronous,
    )


def case_for(signature: str) -> AsyncV1Case:
    """Invert any `settle_names()`-valid async-v1 signature into a counted `AsyncV1Case`.

    Prefers an accepted witness passing `billing.evaluate` and `price` whenever
    one exists. For signatures requiring an excluded `observed` cohort, a raw
    versus normalized usage disagreement, or a positive claimed charge with
    zero billed tokens, builds a counted case with an eligible authorization
    snapshot and ticket and attaches the real handler's expected answer. Raises
    `ValueError` only for names `settle_names()` disallows or non-async-v1 names.
    """
    if not _SETTLE_NAMES(signature):
        raise ValueError(f"signature not allowed by settle_names(): {signature!r}")
    match = _ASYNC_SIGNATURE_RE.fullmatch(signature)
    if match is None:
        raise ValueError(f"not an async-v1 shape signature: {signature!r}")

    return _build_counted_case_from_parts(
        kind=cast(Kind, match.group("kind")),
        mode=cast(Mode, match.group("mode")),
        candidates=cast(CandidatesWord, match.group("candidates")),
        route=match.group("route"),
        stream=match.group("stream"),
        raw_classes=tuple(match.group("raw")),
        usage_classes=tuple(match.group("usage")),
        charge_cls=match.group("charge"),
        observed_classes=tuple(match.group("observed")),
        tag="case_for",
    )


@dataclass(frozen=True)
class GapReport:
    """Uncovered async-v1 signatures from count lines and ignored totals.

    Every `settle_names()`-valid `wire=async-v1 ` signature counted in `lines`
    that no counted case covers is reported in `missing` (sorted largest count
    first, ties broken alphabetically) and summed into `missing_total`. Nothing
    valid is set aside as unproducible. `unbuildable` is populated only by
    `diagnose_gaps()` as a diagnostic listing `(signature, count, error)` for
    any gap `case_for()` cannot construct; those signatures stay in `missing`
    and `missing_total`. `more_lines` counts `settle_shapes` lines with
    `more=1`, where the process had names left unwritten.
    """

    missing: tuple[tuple[str, int], ...]
    covered_total: int
    missing_total: int
    other_metrics: int
    older: int
    other: int
    invalid: int
    not_admitted: int
    more_lines: int = 0
    unbuildable: tuple[tuple[str, int, str], ...] = ()


def gaps(
    lines: Iterable[str],
    cases: Iterable[AsyncV1Case | RefusedCase],
) -> GapReport:
    """Report async-v1 signatures counted in `lines` that no counted case covers.

    Uses the shared `count_lines.parse_count_line` strict parser. Does not sign
    tickets or reconstruct missing signatures via `case_for()` (use
    `diagnose_gaps()` for reconstruction diagnostics); it computes each counted
    case's signature via `signature_of()`, which parses the wire payload,
    rebuilds the fixture runtime, and verifies the ticket. Skips uncounted cases
    (`case.counted is False`), sums counts across lines for
    `metric=settle_shapes`, reports every uncovered valid `wire=async-v1 `
    signature in `missing` (sorted largest count first, ties broken
    alphabetically) and `missing_total`, counts `settle_shapes` lines with
    `more=1` in `more_lines`, and reports totals separately for other metrics,
    older-wire signatures, `"other"`, `"invalid"`, and
    `shape_counts.OLDER_NOT_ADMITTED`.
    """
    covered: set[str] = {signature_of(case) for case in cases if case.counted}
    async_counts: dict[str, int] = {}
    other_metrics = 0
    older = 0
    other = 0
    invalid = 0
    not_admitted = 0
    more_lines = 0

    for line_number, line in enumerate(lines, 1):
        parsed = count_lines.parse_count_line(
            line, line_number, tally_validators=_TALLY_VALIDATORS
        )
        if parsed is None:
            continue
        metric, more, counts = parsed
        if metric != shape_counts.SETTLES.metric:
            other_metrics += sum(counts.values())
            continue
        if more:
            more_lines += 1
        for name, count in counts.items():
            if name == shape_counts.OTHER:
                other += count
            elif name == shape_counts.INVALID:
                invalid += count
            elif name == shape_counts.OLDER_NOT_ADMITTED:
                not_admitted += count
            elif name.startswith("wire=older "):
                older += count
            elif name.startswith("wire=async-v1 "):
                async_counts[name] = async_counts.get(name, 0) + count
            else:
                invalid += count

    missing = tuple(
        sorted(
            ((sig, count) for sig, count in async_counts.items() if sig not in covered),
            key=lambda item: (-item[1], item[0]),
        )
    )
    covered_total = sum(count for sig, count in async_counts.items() if sig in covered)
    missing_total = sum(count for _, count in missing)
    return GapReport(
        missing=missing,
        covered_total=covered_total,
        missing_total=missing_total,
        other_metrics=other_metrics,
        older=older,
        other=other,
        invalid=invalid,
        not_admitted=not_admitted,
        more_lines=more_lines,
    )


def diagnose_gaps(report: GapReport) -> GapReport:
    """Attach `case_for` reconstruction diagnostics beside `report.missing`.

    Does not remove anything from `missing` or `missing_total`: any valid
    signature `case_for()` cannot build remains a blocking gap and is also
    recorded in `unbuildable` with its error text.
    """
    unbuildable: list[tuple[str, int, str]] = []
    for sig, count in report.missing:
        try:
            case_for(sig)
        except Exception as exc:  # noqa: BLE001 - diagnostic records any generator failure
            unbuildable.append((sig, count, str(exc)))
    return replace(report, unbuildable=tuple(unbuildable))
