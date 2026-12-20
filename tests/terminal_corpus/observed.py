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
import errno
import fcntl
import os
import sys
import tempfile
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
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

# Fixed set of sanitized words used for input diagnostics so no text or count
# from a damaged line is ever echoed.
_COUNT_LINE_REASON_RULES: tuple[tuple[str, str], ...] = (
    ("not valid UTF-8", "invalid utf-8"),
    ("exceeds maximum size", "line too long"),
    ("must match", "bad count header"),
    ("unknown metric", "unknown metric"),
    ("more must be 0 or 1", "invalid more flag"),
    ("duplicate key", "duplicate count key"),
    ("must not be empty", "empty counts json"),
    ("must be compact with no extra whitespace", "non-compact counts json"),
    ("invalid count for", "invalid count value"),
    ("name not allowed for metric=", "disallowed count name"),
    ("counts JSON", "malformed counts json"),
    ("invalid JSON constant", "malformed counts json"),
    ("nested object", "malformed counts json"),
    ("nested value", "malformed counts json"),
    ("count key must be a string", "malformed counts json"),
)


class InputError(ValueError):
    """Raised when an export or kinds file cannot be read or contains damaged input."""


class LockBusyError(OSError):
    """Raised when another writer already holds the observed kinds lock."""


def lock_path_for(kinds_path: Path = KINDS_PATH) -> Path:
    """Return the exclusive lock file path beside `kinds_path`."""
    return kinds_path.with_name(f"{kinds_path.name}.lock")


@contextmanager
def _exclusive_kinds_lock(kinds_path: Path) -> Iterator[None]:
    """Acquire a non-blocking exclusive lock beside `kinds_path` for `--add`."""
    lp = lock_path_for(kinds_path)
    try:
        fd = os.open(lp, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise InputError(f"{lp}: cannot open lock file ({exc.strerror or type(exc).__name__})") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockBusyError(f"{lp}: another --add is already running") from exc
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise LockBusyError(f"{lp}: another --add is already running") from exc
            raise InputError(f"{lp}: cannot lock file ({exc.strerror or type(exc).__name__})") from exc
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _classify_count_line_error(reason: str) -> str:
    """Map a shared-parser error reason to a fixed diagnostic phrase without echoing input."""
    for needle, label in _COUNT_LINE_REASON_RULES:
        if needle in reason:
            return label
    return "malformed count line"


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


def _signature_from_tag(tag: str) -> str:
    """Invert `case_tag` back to its shape signature."""
    if not tag.startswith("observed:"):
        raise ValueError(f"not an observed case tag: {tag!r}")
    return tag.removeprefix("observed:").replace(":", " ")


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
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise InputError(f"{path}: cannot read file ({exc.strerror or type(exc).__name__})") from exc
    if not raw:
        return ()
    body = raw[:-1] if raw.endswith(b"\n") else raw
    raw_lines = body.split(b"\n")
    seen: set[str] = set()
    result: list[str] = []
    for line_number, raw_line in enumerate(raw_lines, start=1):
        try:
            line = raw_line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InputError(f"{path}:{line_number}: invalid utf-8") from exc
        if wire_of(line) is None:
            raise InputError(f"{path}:{line_number}: invalid shape signature")
        if line in seen:
            raise InputError(f"{path}:{line_number}: duplicate shape signature")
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
        try:
            built = older.case_for(signature)
        except Exception as exc:
            raise ValueError(f"{signature}: {exc}") from exc
        cases.append(dataclasses.replace(built, tag=case_tag(signature)))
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
        try:
            built = async_v1.case_for(signature)
        except Exception as exc:
            raise ValueError(f"{signature}: {exc}") from exc
        cases.append(dataclasses.replace(built, tag=case_tag(signature)))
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
        raise InputError("At least one export file is required.")

    older_seen: set[str] = set()
    async_v1_seen: set[str] = set()
    other_lines = 0
    invalid_lines = 0
    more_lines = 0

    for path in paths:
        file_settle_lines = 0
        try:
            handle = path.open("rb")
        except OSError as exc:
            raise InputError(f"{path}: cannot read file ({exc.strerror or type(exc).__name__})") from exc
        with handle:
            for line_number, raw_bytes in enumerate(handle, start=1):
                try:
                    line = raw_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise InputError(f"{path}:{line_number}: invalid utf-8") from exc
                stripped = line.removesuffix("\n").removesuffix("\r")
                if not stripped.strip():
                    continue
                try:
                    parsed = count_lines.parse_count_line(line, line_number)
                except count_lines.CountLineError as exc:
                    raise InputError(
                        f"{path}:{line_number}: {_classify_count_line_error(exc.reason)}"
                    ) from None
                if parsed is None:
                    raise InputError(f"{path}:{line_number}: not a count line")
                metric, more, counts = parsed
                if metric != shape_counts.SETTLES.metric:
                    continue
                file_settle_lines += 1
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
        if file_settle_lines == 0:
            raise InputError(f"{path}: no settle count lines")

    return ExportSummary(
        older_seen=frozenset(older_seen),
        async_v1_seen=frozenset(async_v1_seen),
        other_lines=other_lines,
        invalid_lines=invalid_lines,
        more_lines=more_lines,
    )


def _generated_coverage(
    kinds_path: Path,
) -> tuple[frozenset[str], frozenset[str], list[tuple[str, str]], tuple[str, ...]]:
    """Build both wires' corpora and verify every generated case's real signature."""
    from tests.terminal_corpus import async_v1, older

    file_kinds = read_kinds(kinds_path)
    older_covered: set[str] = set()
    async_covered: set[str] = set()
    mismatched: list[tuple[str, str]] = []

    for case in older.generate_cases(kinds_path=kinds_path):
        expected = _signature_from_tag(case.tag) if case.tag.startswith("observed:") else None
        try:
            actual = older.signature_of(case)
        except Exception as exc:  # noqa: BLE001 - report failing listed kind without crashing
            if expected is not None:
                mismatched.append((expected, f"signature_of failed ({type(exc).__name__})"))
                continue
            raise
        if expected is not None and actual != expected:
            mismatched.append((expected, f"built case has signature {actual!r}"))
            continue
        older_covered.add(actual)

    for case in async_v1.generate_cases(kinds_path=kinds_path):
        expected = _signature_from_tag(case.tag) if case.tag.startswith("observed:") else None
        try:
            actual = async_v1.signature_of(case)
        except Exception as exc:  # noqa: BLE001 - report failing listed kind without crashing
            if expected is not None:
                mismatched.append((expected, f"signature_of failed ({type(exc).__name__})"))
                continue
            raise
        if expected is not None and actual != expected:
            mismatched.append((expected, f"built case has signature {actual!r}"))
            continue
        async_covered.add(actual)

    mismatched_names = {sig for sig, _ in mismatched}
    all_covered = older_covered | async_covered
    for sig in file_kinds:
        if sig not in all_covered and sig not in mismatched_names:
            mismatched.append((sig, "not generated by corpus"))

    return frozenset(older_covered), frozenset(async_covered), mismatched, file_kinds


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
    except InputError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.check:
        try:
            older_covered, async_covered, mismatched, _file_kinds = _generated_coverage(args.kinds_file)
        except InputError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except Exception as exc:  # noqa: BLE001 - report corpus build failure cleanly
            print(f"Error: corpus build failed: {exc}", file=sys.stderr)
            return 1

        older_missing = sorted(summary.older_seen - older_covered)
        async_missing = sorted(summary.async_v1_seen - async_covered)
        older_have = len(summary.older_seen) - len(older_missing)
        async_have = len(summary.async_v1_seen) - len(async_missing)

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
        if mismatched:
            print("Mismatched listed kinds:")
            for sig, reason in mismatched:
                print(f"  {sig}: {reason}")
        # A kind that a line folded into `other`, or wrote as `invalid`, has
        # no name here: the read cannot say that it has a case, so it does
        # not pass. (`more=1` is a backlog that later lines carry.)
        unnamed = summary.other_lines or summary.invalid_lines
        if unnamed:
            print("Kinds were counted without their names: the read does not show that each has a case.")
        return 1 if older_missing or async_missing or mismatched or unnamed else 0

    try:
        with _exclusive_kinds_lock(args.kinds_file):
            try:
                older_covered, async_covered, mismatched, file_kinds = _generated_coverage(
                    args.kinds_file
                )
            except InputError:
                raise
            except Exception as exc:  # noqa: BLE001 - report corpus build failure cleanly
                print(f"Error: corpus build failed: {exc}", file=sys.stderr)
                return 1

            if mismatched:
                print(
                    f"Cannot update {args.kinds_file}: {len(mismatched)} listed kinds did not match:",
                    file=sys.stderr,
                )
                for sig, reason in mismatched:
                    print(f"  {sig}: {reason}", file=sys.stderr)
                return 1

            older_missing = sorted(summary.older_seen - older_covered)
            async_missing = sorted(summary.async_v1_seen - async_covered)
            older_have = len(summary.older_seen) - len(older_missing)
            async_have = len(summary.async_v1_seen) - len(async_missing)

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
    except LockBusyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except InputError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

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
