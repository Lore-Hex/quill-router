"""Observed production shape signatures for the terminal corpus and gate tool.

Reads `tests/terminal_corpus/observed_kinds.txt` and builds `case_for` cases
for both wires (`older` and `async-v1`) in the file's order, with stable tags
derived from each signature so adding a kind never renames another case.

Also provides the CLI tool for each gate's read of production `settle_shapes`
count lines:

    python -m tests.terminal_corpus.observed --check FILE [FILE ...]
    python -m tests.terminal_corpus.observed --add FILE [FILE ...]
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
import os
import sys
import tempfile
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from tests.terminal_corpus import count_lines
from trusted_router.services import shape_counts

if TYPE_CHECKING:
    from tests.terminal_corpus.async_v1_fixtures import AsyncV1Case
    from tests.terminal_corpus.older import OlderCase

KINDS_PATH: Path = Path(__file__).resolve().with_name("observed_kinds.txt")
Wire = Literal["older", "async-v1"]


def case_tag(signature: str) -> str:
    """Derive a stable, collision-free observed case tag from a shape signature.

    Valid shape signatures contain no colons and separate words with single
    spaces, so replacing spaces with colons under the `observed:` prefix is a
    bijection that cannot collide with any other observed or generated tag.
    """
    if (
        not signature
        or ":" in signature
        or any(ch != " " and ch.isspace() for ch in signature)
    ):
        raise ValueError(f"cannot build observed tag for signature: {signature!r}")
    return f"observed:{signature.replace(' ', ':')}"


def wire_of(signature: str) -> Wire | None:
    """Return the wire name for a valid shape signature, or None otherwise."""
    if signature in (shape_counts.OTHER, shape_counts.INVALID, shape_counts.OLDER_NOT_ADMITTED):
        return None
    if not count_lines.SETTLE_NAMES(signature):
        return None
    from tests.terminal_corpus import async_v1_inverse, older

    if older._OLDER_SIGNATURE_RE.fullmatch(signature) is not None:
        return "older"
    if async_v1_inverse._ASYNC_SIGNATURE_RE.fullmatch(signature) is not None:
        return "async-v1"
    return None


def read_kinds(path: Path = KINDS_PATH) -> tuple[str, ...]:
    """Read shape signatures from `path` in file order, rejecting bad or duplicate lines."""
    text = path.read_text(encoding="utf-8")
    if not text:
        return ()
    body = text[:-1] if text.endswith("\n") else text
    lines = body.split("\n")
    seen: set[str] = set()
    result: list[str] = []
    for line_number, line in enumerate(lines, start=1):
        if wire_of(line) is None:
            raise ValueError(f"{path}:{line_number}: invalid shape signature: {line!r}")
        if line in seen:
            raise ValueError(f"{path}:{line_number}: duplicate shape signature: {line!r}")
        seen.add(line)
        result.append(line)
    return tuple(result)


def older_cases(
    existing_signatures: Collection[str] = (),
    *,
    path: Path = KINDS_PATH,
) -> list[OlderCase]:
    """Build observed older-wire cases in file order, skipping signatures already covered."""
    from tests.terminal_corpus import older

    covered = set(existing_signatures)
    cases: list[OlderCase] = []
    for signature in read_kinds(path):
        if wire_of(signature) != "older" or signature in covered:
            continue
        cases.append(dataclasses.replace(older.case_for(signature), tag=case_tag(signature)))
        covered.add(signature)
    return cases


def async_v1_cases(
    existing_signatures: Collection[str] = (),
    *,
    path: Path = KINDS_PATH,
) -> list[AsyncV1Case]:
    """Build observed async-v1 cases in file order, skipping signatures already covered."""
    from tests.terminal_corpus import async_v1

    covered = set(existing_signatures)
    cases: list[AsyncV1Case] = []
    for signature in read_kinds(path):
        if wire_of(signature) != "async-v1" or signature in covered:
            continue
        cases.append(dataclasses.replace(async_v1.case_for(signature), tag=case_tag(signature)))
        covered.add(signature)
    return cases


@dataclass(frozen=True)
class ExportSummary:
    """Distinct shape signatures and evidence-limit line counts from exported count lines."""

    older_seen: frozenset[str]
    async_v1_seen: frozenset[str]
    other_lines: int
    invalid_lines: int
    more_lines: int


def read_exports(paths: Sequence[Path]) -> ExportSummary:
    """Read exported count-line files strictly, collecting shape kinds without request counts."""
    if not paths:
        raise ValueError("At least one export file is required.")

    older_seen: set[str] = set()
    async_v1_seen: set[str] = set()
    other_lines = 0
    invalid_lines = 0
    more_lines = 0

    for path in paths:
        file_count_lines = 0
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                try:
                    parsed = count_lines.parse_count_line(line, line_number)
                except count_lines.CountLineError as exc:
                    raise count_lines.CountLineError(
                        exc.line_number,
                        f"{path}: {exc.reason}",
                        exc.line,
                    ) from exc
                if parsed is None:
                    continue
                file_count_lines += 1
                metric, more, counts = parsed
                if metric != shape_counts.SETTLES.metric:
                    continue
                if more:
                    more_lines += 1
                saw_other = False
                saw_invalid = False
                for name in counts:
                    if name == shape_counts.OTHER:
                        saw_other = True
                    elif name == shape_counts.INVALID:
                        saw_invalid = True
                    elif name == shape_counts.OLDER_NOT_ADMITTED:
                        continue
                    else:
                        wire = wire_of(name)
                        if wire == "older":
                            older_seen.add(name)
                        elif wire == "async-v1":
                            async_v1_seen.add(name)
                        else:
                            saw_invalid = True
                if saw_other:
                    other_lines += 1
                if saw_invalid:
                    invalid_lines += 1
        if file_count_lines == 0:
            raise ValueError(f"{path}: export contains no count lines.")

    return ExportSummary(
        older_seen=frozenset(older_seen),
        async_v1_seen=frozenset(async_v1_seen),
        other_lines=other_lines,
        invalid_lines=invalid_lines,
        more_lines=more_lines,
    )


@functools.lru_cache(maxsize=1)
def _base_signatures() -> tuple[frozenset[str], frozenset[str]]:
    """Signatures produced by each wire's generator before adding observed kinds."""
    from tests.terminal_corpus import async_v1_cases as async_cases_mod
    from tests.terminal_corpus import async_v1_inverse, older

    older_sigs = frozenset(older.signature_of(case) for case in older._base_cases())
    async_sigs = frozenset(
        async_v1_inverse.signature_of(case) for case in async_cases_mod._base_cases()
    )
    return older_sigs, async_sigs


def _covered_signatures(
    kinds_path: Path,
) -> tuple[frozenset[str], frozenset[str], tuple[str, ...]]:
    """Return `(older_covered, async_v1_covered, file_kinds)` for `kinds_path`."""
    base_older, base_async = _base_signatures()
    file_kinds = read_kinds(kinds_path)
    file_older = {sig for sig in file_kinds if wire_of(sig) == "older"}
    file_async = {sig for sig in file_kinds if wire_of(sig) == "async-v1"}
    return base_older | file_older, base_async | file_async, file_kinds


def _verify_buildable(
    missing_older: Sequence[str],
    missing_async: Sequence[str],
) -> list[tuple[str, str]]:
    """Build a case for every missing signature and check that it round-trips."""
    from tests.terminal_corpus import async_v1, older

    unbuildable: list[tuple[str, str]] = []
    for sig in missing_older:
        try:
            case = older.case_for(sig)
            actual = older.signature_of(case)
            case_tag(sig)
        except Exception as exc:  # noqa: BLE001 - report any generator failure before writing
            unbuildable.append((sig, str(exc)))
        else:
            if actual != sig:
                unbuildable.append((sig, f"built case has signature {actual!r}"))

    for sig in missing_async:
        try:
            case = async_v1.case_for(sig)
            actual = async_v1.signature_of(case)
            case_tag(sig)
        except Exception as exc:  # noqa: BLE001 - report any generator failure before writing
            unbuildable.append((sig, str(exc)))
        else:
            if actual != sig:
                unbuildable.append((sig, f"built case has signature {actual!r}"))

    return unbuildable


def _write_kinds_atomic(path: Path, kinds: Sequence[str]) -> None:
    """Write sorted unique signatures atomically with a trailing newline."""
    content = "".join(f"{sig}\n" for sig in kinds)
    fd, tmp_name = tempfile.mkstemp(prefix=".observed_kinds_", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _print_evidence_limits(summary: ExportSummary) -> None:
    print(
        f"Evidence limits: names folded into other on {summary.other_lines} lines, "
        f"invalid names on {summary.invalid_lines} lines, "
        f"more=1 on {summary.more_lines} lines."
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line argument parser for checking and adding observed kinds."""
    parser = argparse.ArgumentParser(
        prog="python -m tests.terminal_corpus.observed",
        description="Check exported settle_shapes count lines against the corpus or add missing kinds.",
        allow_abbrev=False,
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check",
        action="store_true",
        help="Check exports against the corpus without modifying the kinds file.",
    )
    mode.add_argument(
        "--add",
        action="store_true",
        help="Verify missing kinds are buildable and add them to the kinds file.",
    )
    parser.add_argument(
        "--kinds-file",
        type=Path,
        default=KINDS_PATH,
        help="Path to the observed kinds file.",
    )
    parser.add_argument(
        "files",
        nargs="+",
        type=Path,
        metavar="FILE",
        help="Exported count-line files to read.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for `--check` and `--add` over exported `settle_shapes` count lines."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        summary = read_exports(args.files)
        older_covered, async_covered, file_kinds = _covered_signatures(args.kinds_file)
    except (count_lines.CountLineError, ValueError, OSError, UnicodeDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    older_missing = sorted(summary.older_seen - older_covered)
    async_missing = sorted(summary.async_v1_seen - async_covered)
    older_have = len(summary.older_seen) - len(older_missing)
    async_have = len(summary.async_v1_seen) - len(async_missing)

    if args.check:
        print(
            f"older: {len(summary.older_seen)} kinds read, "
            f"{older_have} covered, {len(older_missing)} missing."
        )
        print(
            f"async-v1: {len(summary.async_v1_seen)} kinds read, "
            f"{async_have} covered, {len(async_missing)} missing."
        )
        _print_evidence_limits(summary)
        if older_missing or async_missing:
            print("Missing kinds:")
            for sig in (*older_missing, *async_missing):
                print(f"  {sig}")
        # A kind that a line folded into `other`, or wrote as `invalid`, has
        # no name here: the read cannot say that it has a case, so it does
        # not pass. (`more=1` is a backlog that later lines carry.)
        unnamed = summary.other_lines or summary.invalid_lines
        if unnamed:
            print("Kinds were counted without their names: the read does not show that each has a case.")
        return 1 if older_missing or async_missing or unnamed else 0

    unbuildable = _verify_buildable(older_missing, async_missing)
    if unbuildable:
        print(
            f"Cannot build {len(unbuildable)} missing kinds; {args.kinds_file} was left unchanged:",
            file=sys.stderr,
        )
        for sig, reason in unbuildable:
            print(f"  {sig}: {reason}", file=sys.stderr)
        return 1

    if older_missing or async_missing:
        updated = sorted(set(file_kinds) | set(older_missing) | set(async_missing))
        _write_kinds_atomic(args.kinds_file, updated)

    print(
        f"older: {len(summary.older_seen)} kinds read, "
        f"{older_have} covered, {len(older_missing)} added."
    )
    print(
        f"async-v1: {len(summary.async_v1_seen)} kinds read, "
        f"{async_have} covered, {len(async_missing)} added."
    )
    _print_evidence_limits(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
