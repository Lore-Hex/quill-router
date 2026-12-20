"""Tests for observed production shape signatures, corpus coverage, gate CLI, and runbook."""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

import pytest

from tests.terminal_corpus import (
    async_v1,
    async_v1_answers,
    async_v1_inverse,
    generate_golden,
    observed,
    older,
)
from tests.terminal_corpus._async_v1_test_helpers import _cached_corpus, _drain_real_lines
from trusted_router.services import shape_counts

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK_PATH = ROOT / "docs/runbooks/fastpath-terminal-counts.md"


def _sample_observed_signatures() -> tuple[list[str], list[str]]:
    """Return all older and async-v1 signatures from the checked-in observed kinds file."""
    kinds = observed.read_kinds()
    older_sigs = [sig for sig in kinds if sig.startswith("wire=older ")]
    async_sigs = [sig for sig in kinds if sig.startswith("wire=async-v1 ")]
    return older_sigs, async_sigs


def _extract_runbook_section(text: str, heading: str) -> str:
    """Return the markdown body under `heading` up to the next heading at the same or higher level."""
    match = re.search(rf"(?m)^{re.escape(heading)}\n", text)
    assert match is not None, f"missing heading {heading!r}"
    rest = text[match.end() :]
    next_heading = re.search(r"(?m)^#{1,3} ", rest)
    return rest if next_heading is None else rest[: next_heading.start()]


def test_observed_kinds_file_is_valid_sorted_unique_and_clean(tmp_path: Path) -> None:
    """Every line in observed_kinds.txt is a valid wire signature, sorted, unique, with a trailing newline."""
    raw = observed.KINDS_PATH.read_bytes()
    assert raw.endswith(b"\n"), "observed_kinds.txt must end with a newline"
    assert not raw.endswith(b"\n\n"), "observed_kinds.txt must not end with a blank line"
    assert b"\r" not in raw, "observed_kinds.txt must use LF line endings"

    text = raw.decode("utf-8")
    lines = text[:-1].split("\n")
    assert lines == sorted(lines), "observed_kinds.txt must be sorted"
    assert len(lines) == len(set(lines)), "observed_kinds.txt must contain unique lines"

    allowed = shape_counts.settle_names()
    older_count = 0
    async_count = 0
    for idx, line in enumerate(lines, start=1):
        assert line == line.strip(), f"line {idx}: unexpected leading or trailing whitespace"
        assert line not in (shape_counts.OTHER, shape_counts.INVALID, shape_counts.OLDER_NOT_ADMITTED), (
            f"line {idx}: disallowed non-shape name {line!r}"
        )
        assert allowed(line), f"line {idx}: rejected by shape_counts.settle_names(): {line!r}"
        if line.startswith("wire=older "):
            assert older._OLDER_SIGNATURE_RE.fullmatch(line) is not None, f"line {idx}: {line!r}"
            older_count += 1
        elif line.startswith("wire=async-v1 "):
            assert async_v1_inverse._ASYNC_SIGNATURE_RE.fullmatch(line) is not None, f"line {idx}: {line!r}"
            async_count += 1
        else:
            raise AssertionError(f"line {idx}: unexpected wire prefix: {line!r}")

    # The kinds of the first seven days, and whatever a gate's read has added
    # since: a kind is added and never taken out.
    assert older_count >= 914
    assert async_count >= 1104
    assert len(lines) == older_count + async_count
    assert observed.read_kinds() == tuple(lines)

    # read_kinds rejects blank lines, counts, non-shape names, and duplicates.
    for bad_content in (
        f"{lines[0]}\n\n",
        f"{lines[0]} 5\n",
        f"{shape_counts.OLDER_NOT_ADMITTED}\n",
        f"{shape_counts.OTHER}\n",
        f"{lines[0]}\n{lines[0]}\n",
    ):
        bad_file = tmp_path / "bad_kinds.txt"
        bad_file.write_text(bad_content, encoding="utf-8")
        with pytest.raises(ValueError):
            observed.read_kinds(bad_file)


def test_corpus_covers_every_observed_kind_and_gaps_catches_removal() -> None:
    """gaps() of each wire reports zero missing over real count lines and flags a removed observed case."""
    older_sigs, async_sigs = _sample_observed_signatures()
    allowed = shape_counts.settle_names()

    # Older wire: real shape_counts.line() output over all observed older kinds.
    older_corpus = older.generate_cases()
    assert len({case.tag for case in older_corpus}) == len(older_corpus)
    assert [case.tag for case in older_corpus[-len(older_sigs) :]] == [
        observed.case_tag(sig) for sig in older_sigs
    ]

    older_counts = {sig: idx + 1 for idx, sig in enumerate(older_sigs)}
    older_lines = _drain_real_lines(shape_counts.SETTLES.metric, older_counts, allowed)
    assert len(older_lines) > 1
    older_report = older.gaps(older_lines, older_corpus)
    assert older_report.missing == ()
    assert older_report.missing_total == 0
    assert older_report.covered_total == sum(older_counts.values())
    assert older_report.invalid == 0
    assert older_report.invalid_older == ()
    assert older_report.other == 0

    removed_older = older_sigs[0]
    removed_older_tag = observed.case_tag(removed_older)
    reduced_older = [case for case in older_corpus if case.tag != removed_older_tag]
    assert len(reduced_older) == len(older_corpus) - 1
    older_gap = older.gaps(older_lines, reduced_older)
    assert older_gap.missing == ((removed_older, older_counts[removed_older]),)
    assert older_gap.missing_total == older_counts[removed_older]

    # Async-v1 wire: real shape_counts.line() output over all observed async-v1 kinds.
    async_corpus, _ = _cached_corpus()
    assert len({case.tag for case in async_corpus}) == len(async_corpus)
    assert [case.tag for case in async_corpus[-len(async_sigs) :]] == [
        observed.case_tag(sig) for sig in async_sigs
    ]

    async_counts = {sig: idx + 1 for idx, sig in enumerate(async_sigs)}
    async_lines = _drain_real_lines(shape_counts.SETTLES.metric, async_counts, allowed)
    assert len(async_lines) > 1
    async_report = async_v1.gaps(async_lines, async_corpus)
    assert async_report.missing == ()
    assert async_report.missing_total == 0
    assert async_report.covered_total == sum(async_counts.values())
    assert async_report.invalid == 0
    assert async_report.other == 0

    removed_async = async_sigs[0]
    removed_async_tag = observed.case_tag(removed_async)
    reduced_async = [case for case in async_corpus if case.tag != removed_async_tag]
    assert len(reduced_async) == len(async_corpus) - 1
    async_gap = async_v1.gaps(async_lines, reduced_async)
    assert async_gap.missing == ((removed_async, async_counts[removed_async]),)
    assert async_gap.missing_total == async_counts[removed_async]


def test_observed_cases_skip_signatures_already_covered_by_wire(tmp_path: Path) -> None:
    """A signature already produced by the wire's other cases stays allowed in the file without a duplicate case."""
    older_sigs, async_sigs = _sample_observed_signatures()
    base_older_sig = older.signature_of(older.baseline_case())
    base_async_sig = async_v1.signature_of(async_v1.baseline_case())
    extra_older = older_sigs[0]
    extra_async = async_sigs[0]

    kinds_file = tmp_path / "observed_kinds.txt"
    kinds_file.write_text(
        "\n".join(sorted([base_older_sig, base_async_sig, extra_older, extra_async])) + "\n",
        encoding="utf-8",
    )

    built_older = observed.older_cases({base_older_sig}, path=kinds_file)
    assert [case.tag for case in built_older] == [observed.case_tag(extra_older)]
    assert [older.signature_of(case) for case in built_older] == [extra_older]

    built_async = observed.async_v1_cases({base_async_sig}, path=kinds_file)
    assert [case.tag for case in built_async] == [observed.case_tag(extra_async)]
    assert [async_v1.signature_of(case) for case in built_async] == [extra_async]


def test_observed_case_name_is_independent_of_file_neighbors(tmp_path: Path) -> None:
    """Adding or reordering other kinds in the file never renames an observed case."""
    older_sigs, async_sigs = _sample_observed_signatures()
    target_older = older_sigs[10]
    target_async = async_sigs[10]

    alone_file = tmp_path / "alone.txt"
    alone_file.write_text(f"{target_async}\n{target_older}\n", encoding="utf-8")

    crowded_file = tmp_path / "crowded.txt"
    crowded_entries = sorted([
        older_sigs[0],
        older_sigs[5],
        target_older,
        older_sigs[20],
        async_sigs[0],
        async_sigs[5],
        target_async,
        async_sigs[20],
    ])
    crowded_file.write_text("\n".join(crowded_entries) + "\n", encoding="utf-8")

    alone_older = observed.older_cases(path=alone_file)
    crowded_older = observed.older_cases(path=crowded_file)
    assert len(alone_older) == 1
    matching_older = [c for c in crowded_older if older.signature_of(c) == target_older]
    assert len(matching_older) == 1
    assert matching_older[0].tag == alone_older[0].tag
    assert alone_older[0].tag.startswith("observed:")
    assert len({c.tag for c in crowded_older}) == len(crowded_older)

    alone_async = observed.async_v1_cases(path=alone_file)
    crowded_async = observed.async_v1_cases(path=crowded_file)
    assert len(alone_async) == 1
    matching_async = [c for c in crowded_async if async_v1.signature_of(c) == target_async]
    assert len(matching_async) == 1
    assert matching_async[0].tag == alone_async[0].tag
    assert alone_async[0].tag.startswith("observed:")
    assert len({c.tag for c in crowded_async}) == len(crowded_async)


def test_tool_check_reports_coverage_evidence_limits_and_never_prints_counts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--check leaves the kinds file untouched, reports per-wire counts and evidence limits, and hides request counts."""
    older_sigs, async_sigs = _sample_observed_signatures()
    covered_older = older_sigs[0]
    missing_older = older_sigs[1]
    covered_async = async_sigs[0]
    missing_async = async_sigs[1]

    kinds_file = tmp_path / "observed_kinds.txt"
    initial_kinds = "\n".join(sorted([covered_older, covered_async])) + "\n"
    kinds_file.write_text(initial_kinds, encoding="utf-8")

    # Pack enough valid kinds into one drain to produce a real more=1 line,
    # alongside distinctive request counts that must never appear in tool output.
    secret_counts = (87654, 76543, 65432, 54321, 43210, 32109, 21098)
    extra_covered = older_sigs[2:30]
    kinds_file.write_text(
        "\n".join(sorted([covered_older, covered_async, *extra_covered])) + "\n",
        encoding="utf-8",
    )
    initial_kinds = kinds_file.read_text(encoding="utf-8")

    counts_map: dict[str, int] = {
        covered_older: secret_counts[0],
        missing_older: secret_counts[1],
        covered_async: secret_counts[2],
        missing_async: secret_counts[3],
        shape_counts.OTHER: secret_counts[4],
        "not-a-valid-signature": secret_counts[5],
        shape_counts.OLDER_NOT_ADMITTED: secret_counts[6],
    }
    for sig in extra_covered:
        counts_map[sig] = 98765

    settle_lines = _drain_real_lines(
        shape_counts.SETTLES.metric, counts_map, shape_counts.settle_names()
    )
    assert any("more=1 " in ln for ln in settle_lines)
    hb_lines = _drain_real_lines(
        shape_counts.HEARTBEATS.metric,
        {"accepted": 13579},
        shape_counts.heartbeat_names(),
    )
    leased_lines = _drain_real_lines(
        shape_counts.LEASED.metric,
        {"authorize async=ticket": 24680},
        shape_counts.leased_names(),
    )

    export_file = tmp_path / "export.txt"
    export_file.write_text(
        "".join(["INFO app ordinary log line\n", *settle_lines, *hb_lines, *leased_lines]),
        encoding="utf-8",
    )

    rc = observed.main(["--check", "--kinds-file", str(kinds_file), str(export_file)])
    out, err = capsys.readouterr()
    assert rc == 1
    assert err == ""
    assert kinds_file.read_text(encoding="utf-8") == initial_kinds
    assert f"older: {len(extra_covered) + 2} kinds read, {len(extra_covered) + 1} covered, 1 missing." in out
    assert "async-v1: 2 kinds read, 1 covered, 1 missing." in out
    assert "names folded into other on 1 lines" in out
    assert "invalid names on 1 lines" in out
    expected_more = sum(1 for ln in settle_lines if "more=1 " in ln)
    assert f"more=1 on {expected_more} lines." in out
    assert missing_older in out
    assert missing_async in out
    assert shape_counts.OLDER_NOT_ADMITTED not in out
    for secret in (*secret_counts, 98765, 13579, 24680):
        assert str(secret) not in out
        assert str(secret) not in err

    # Once every exported kind is present in the kinds file, --check exits 0.
    kinds_file.write_text(
        "\n".join(sorted([covered_older, missing_older, covered_async, missing_async, *extra_covered])) + "\n",
        encoding="utf-8",
    )
    # ... unless a line counted kinds without naming them: with every named
    # kind covered, the read still does not show that each kind has a case.
    rc_unnamed = observed.main(["--check", "--kinds-file", str(kinds_file), str(export_file)])
    out_unnamed, err_unnamed = capsys.readouterr()
    assert rc_unnamed == 1
    assert err_unnamed == ""
    assert f"older: {len(extra_covered) + 2} kinds read, {len(extra_covered) + 2} covered, 0 missing." in out_unnamed
    assert "Missing kinds:" not in out_unnamed
    assert "Kinds were counted without their names" in out_unnamed
    # Each limit alone fails it too, and a backlog (more=1) alone does not.
    named = {name: count for name, count in counts_map.items() if name not in (shape_counts.OTHER, "not-a-valid-signature")}
    for unnamed, passes in (((), True), ((shape_counts.OTHER,), False), (("not-a-valid-signature",), False)):
        lines = _drain_real_lines(
            shape_counts.SETTLES.metric, named | {name: 11 for name in unnamed}, shape_counts.settle_names())
        assert any("more=1 " in ln for ln in lines)
        export_file.write_text("".join(lines), encoding="utf-8")
        rc_ok = observed.main(["--check", "--kinds-file", str(kinds_file), str(export_file)])
        out_ok, err_ok = capsys.readouterr()
        assert (rc_ok == 0) is passes, unnamed
        assert err_ok == ""
        assert ("Kinds were counted without their names" in out_ok) is not passes
        assert f"older: {len(extra_covered) + 2} kinds read, {len(extra_covered) + 2} covered, 0 missing." in out_ok
        assert "async-v1: 2 kinds read, 2 covered, 0 missing." in out_ok


def test_tool_add_inserts_new_kinds_sorted_unique_without_counts_or_not_admitted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--add writes new missing kinds in sorted unique order and omits counts, already-covered kinds, and non-shapes."""
    older_sigs, async_sigs = _sample_observed_signatures()
    existing_older = older_sigs[5]
    new_older = older_sigs[1]
    existing_async = async_sigs[5]
    new_async = async_sigs[1]
    base_older = older.signature_of(older.baseline_case())
    base_async = async_v1.signature_of(async_v1.baseline_case())

    kinds_file = tmp_path / "observed_kinds.txt"
    kinds_file.write_text("\n".join(sorted([existing_older, existing_async])) + "\n", encoding="utf-8")

    allowed = shape_counts.settle_names()
    export_day_1 = tmp_path / "day1.txt"
    export_day_1.write_text(
        "".join(
            _drain_real_lines(
                shape_counts.SETTLES.metric,
                {
                    existing_older: 91827,
                    new_older: 82736,
                    base_older: 73645,
                    shape_counts.OLDER_NOT_ADMITTED: 64554,
                    shape_counts.OTHER: 55463,
                },
                allowed,
            )
        ),
        encoding="utf-8",
    )
    export_day_2 = tmp_path / "day2.txt"
    export_day_2.write_text(
        "".join(
            [
                *_drain_real_lines(
                    shape_counts.SETTLES.metric,
                    {
                        existing_async: 46372,
                        new_async: 37281,
                        base_async: 28190,
                        new_older: 19099,
                    },
                    allowed,
                ),
                *_drain_real_lines(
                    shape_counts.HEARTBEATS.metric,
                    {"replay": 11223},
                    shape_counts.heartbeat_names(),
                ),
            ]
        ),
        encoding="utf-8",
    )

    rc = observed.main(
        ["--add", "--kinds-file", str(kinds_file), str(export_day_1), str(export_day_2)]
    )
    out, err = capsys.readouterr()
    assert rc == 0
    assert err == ""
    assert "older: 3 kinds read, 2 covered, 1 added." in out
    assert "async-v1: 3 kinds read, 2 covered, 1 added." in out
    assert "names folded into other on 1 lines" in out

    written_text = kinds_file.read_text(encoding="utf-8")
    assert written_text.endswith("\n")
    expected_lines = sorted([existing_older, new_older, existing_async, new_async])
    assert written_text[:-1].split("\n") == expected_lines
    assert base_older not in written_text
    assert base_async not in written_text
    assert shape_counts.OLDER_NOT_ADMITTED not in written_text
    for secret in (91827, 82736, 73645, 64554, 55463, 46372, 37281, 28190, 19099, 11223):
        assert str(secret) not in written_text
        assert str(secret) not in out
        assert str(secret) not in err

    # Re-running --check on the same exports now has 0 missing. The first
    # day's lines folded names into `other`, which the check still fails for;
    # the second day's alone pass.
    rc_after = observed.main(
        ["--check", "--kinds-file", str(kinds_file), str(export_day_1), str(export_day_2)]
    )
    out_after, err_after = capsys.readouterr()
    assert rc_after == 1
    assert err_after == ""
    assert "Missing kinds:" not in out_after
    assert "Kinds were counted without their names" in out_after
    assert observed.main(["--check", "--kinds-file", str(kinds_file), str(export_day_2)]) == 0
    assert "without their names" not in capsys.readouterr().out
    assert "older: 3 kinds read, 3 covered, 0 missing." in out_after
    assert "async-v1: 3 kinds read, 3 covered, 0 missing." in out_after


def test_tool_add_refuses_to_write_when_case_for_fails_or_mismatches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """If any missing kind cannot be built or round-tripped, --add names it, exits 1, and leaves the file untouched."""
    older_sigs, async_sigs = _sample_observed_signatures()
    failing_older = older_sigs[0]
    mismatched_async = async_sigs[0]
    good_older = older_sigs[1]

    kinds_file = tmp_path / "observed_kinds.txt"
    initial_content = f"{older_sigs[2]}\n"
    kinds_file.write_text(initial_content, encoding="utf-8")

    export_file = tmp_path / "export.txt"
    export_file.write_text(
        "".join(
            _drain_real_lines(
                shape_counts.SETTLES.metric,
                {failing_older: 1, good_older: 1, mismatched_async: 1},
                shape_counts.settle_names(),
            )
        ),
        encoding="utf-8",
    )

    real_older_case_for = older.case_for

    def _fail_older(sig: str) -> older.OlderCase:
        if sig == failing_older:
            raise ValueError("simulated older case_for failure")
        return real_older_case_for(sig)

    real_async_case_for = async_v1.case_for

    def _mismatch_async(sig: str) -> async_v1.AsyncV1Case:
        if sig == mismatched_async:
            return async_v1.baseline_case()
        return real_async_case_for(sig)

    monkeypatch.setattr(older, "case_for", _fail_older)
    monkeypatch.setattr(async_v1, "case_for", _mismatch_async)

    rc = observed.main(["--add", "--kinds-file", str(kinds_file), str(export_file)])
    out, err = capsys.readouterr()
    assert rc == 1
    assert out == ""
    assert failing_older in err
    assert "simulated older case_for failure" in err
    assert mismatched_async in err
    assert "built case has signature" in err
    assert kinds_file.read_text(encoding="utf-8") == initial_content


def test_tool_passes_over_other_metrics_refuses_damaged_lines_and_rejects_empty_exports(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Other metrics are ignored, damaged count lines fail strictly, and empty exports are errors."""
    older_sigs, _ = _sample_observed_signatures()
    kinds_file = tmp_path / "observed_kinds.txt"
    initial_content = f"{older_sigs[0]}\n"
    kinds_file.write_text(initial_content, encoding="utf-8")

    # Other metrics only: valid export with 0 settle_shapes kinds read.
    other_metrics_file = tmp_path / "other_metrics.txt"
    other_metrics_file.write_text(
        "".join(
            [
                *_drain_real_lines(
                    shape_counts.HEARTBEATS.metric,
                    {"accepted": 3},
                    shape_counts.heartbeat_names(),
                ),
                *_drain_real_lines(
                    shape_counts.LEASED.metric,
                    {"authorize async=ticket": 2},
                    shape_counts.leased_names(),
                ),
            ]
        ),
        encoding="utf-8",
    )
    for flag in ("--check", "--add"):
        rc = observed.main([flag, "--kinds-file", str(kinds_file), str(other_metrics_file)])
        out, err = capsys.readouterr()
        assert rc == 0
        assert err == ""
        assert "older: 0 kinds read, 0 covered, 0 missing." in out or "older: 0 kinds read, 0 covered, 0 added." in out
        assert kinds_file.read_text(encoding="utf-8") == initial_content

    # Damaged count line is refused by both --check and --add.
    damaged_file = tmp_path / "damaged.txt"
    damaged_file.write_text(
        f"INFO unrelated line\n{shape_counts.PREFIX}metric=settle_shapes more=0 counts={{\"other\": 1}}\n",
        encoding="utf-8",
    )
    for flag in ("--check", "--add"):
        rc = observed.main([flag, "--kinds-file", str(kinds_file), str(damaged_file)])
        out, err = capsys.readouterr()
        assert rc == 1
        assert out == ""
        assert "line 2:" in err and "damaged.txt" in err
        assert kinds_file.read_text(encoding="utf-8") == initial_content

    # Empty export and non-count-only export are errors, including alongside a valid file.
    empty_file = tmp_path / "empty.txt"
    empty_file.write_text("", encoding="utf-8")
    logs_only_file = tmp_path / "logs_only.txt"
    logs_only_file.write_text("INFO trusted_router.app started\n", encoding="utf-8")
    valid_file = tmp_path / "valid.txt"
    valid_file.write_text(
        "".join(
            _drain_real_lines(
                shape_counts.SETTLES.metric,
                {older_sigs[0]: 1},
                shape_counts.settle_names(),
            )
        ),
        encoding="utf-8",
    )

    for bad_args in (
        [str(empty_file)],
        [str(logs_only_file)],
        [str(valid_file), str(empty_file)],
    ):
        for flag in ("--check", "--add"):
            rc = observed.main([flag, "--kinds-file", str(kinds_file), *bad_args])
            out, err = capsys.readouterr()
            assert rc == 1
            assert out == ""
            assert "no count lines" in err
            assert kinds_file.read_text(encoding="utf-8") == initial_content


def test_runbook_gate_read_commands_match_tools_and_style(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate's read section in the runbook holds real CLI arguments for each tool and avoids long dashes."""
    doc = RUNBOOK_PATH.read_text(encoding="utf-8")
    limits_pos = doc.index("### Reading lines and evidence limits")
    gate_pos = doc.index("### The gate's read")
    shapes_pos = doc.index("### `settle_shapes`")
    assert limits_pos < gate_pos < shapes_pos

    section = _extract_runbook_section(doc, "### The gate's read")
    assert "\u2014" not in section and "\u2013" not in section

    blocks = re.findall(r"```(?:bash|sh|text)?\n(.*?)```", section, flags=re.DOTALL)
    assert len(blocks) >= 3

    commands = [
        line.strip()
        for block in blocks
        for line in block.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    gcloud_cmds = [cmd for cmd in commands if cmd.startswith("gcloud logging read ")]
    assert len(gcloud_cmds) == 1
    assert 'textPayload:"trusted_router.services.shape_counts metric=settle_shapes"' in gcloud_cmds[0]
    assert "--project=quill-cloud-proxy" in gcloud_cmds[0]
    assert "--limit=60000" in gcloud_cmds[0]
    assert "--format='value(textPayload)'" in gcloud_cmds[0]

    parser = observed.build_parser()
    observed_modes: set[str] = set()
    saw_generate_golden = False
    async_answers_args: list[list[str]] = []

    for cmd in commands:
        tokens = shlex.split(cmd)
        # Drop leading KEY=VALUE environment assignments (such as PYTHONPATH=src).
        while tokens and "=" in tokens[0] and not tokens[0].startswith("-"):
            tokens = tokens[1:]
        if "-m" not in tokens:
            continue
        mod_idx = tokens.index("-m") + 1
        module = tokens[mod_idx]
        cli_args = tokens[mod_idx + 1 :]
        if module == "tests.terminal_corpus.observed":
            parsed = parser.parse_args(cli_args)
            assert parsed.files
            observed_modes.add("check" if parsed.check else "add")
        elif module == "tests.terminal_corpus.generate_golden":
            assert cli_args == []
            assert callable(generate_golden.main)
            saw_generate_golden = True
        elif module == "tests.terminal_corpus.async_v1_answers":
            async_answers_args.append(cli_args)

    assert observed_modes == {"check", "add"}
    assert saw_generate_golden
    assert async_answers_args == [["--write"]]

    # Drive async_v1_answers.main's real argument parser with the runbook's arguments without writing disk.
    wrote_paths: list[Path] = []
    monkeypatch.setattr(async_v1_answers, "_setup_standalone_env", lambda: None)
    monkeypatch.setattr(async_v1_answers, "collect_answers", lambda: [])

    def _fake_write(_records: Any, path: Path = async_v1_answers.ANSWERS_PATH) -> Path:
        wrote_paths.append(path)
        return path

    monkeypatch.setattr(async_v1_answers, "write_answers", _fake_write)
    assert async_v1_answers.main(async_answers_args[0]) == 0
    assert wrote_paths == [async_v1_answers.ANSWERS_PATH]
