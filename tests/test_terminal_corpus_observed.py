"""Tests for observed production shape signatures, corpus coverage, gate CLI, and runbook."""

from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import os
import re
import shlex
from collections.abc import Sequence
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
    older_replay,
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


def _assert_older_observed_coverage(
    corpus: Sequence[older.OlderCase],
    *,
    base_signatures: frozenset[str],
    listed_signatures: Sequence[str],
) -> str:
    """Verify older-wire observed tail after subtracting base signatures and gap detection on removal."""
    allowed = shape_counts.settle_names()
    assert len({case.tag for case in corpus}) == len(corpus)

    expected_tail = [sig for sig in listed_signatures if sig not in base_signatures]
    assert expected_tail
    observed_tail = [case for case in corpus if case.tag.startswith("observed:")]
    assert [case.tag for case in observed_tail] == [observed.case_tag(sig) for sig in expected_tail]
    assert list(corpus[len(corpus) - len(expected_tail) :]) == observed_tail

    counts = {sig: idx + 1 for idx, sig in enumerate(listed_signatures)}
    lines = _drain_real_lines(shape_counts.SETTLES.metric, counts, allowed)
    assert len(lines) > 1
    report = older.gaps(lines, corpus)
    assert report.missing == ()
    assert report.missing_total == 0
    assert report.covered_total == sum(counts.values())
    assert report.invalid == 0
    assert report.invalid_older == ()
    assert report.other == 0

    removed = expected_tail[0]
    removed_tag = observed.case_tag(removed)
    reduced = [case for case in corpus if case.tag != removed_tag]
    assert len(reduced) == len(corpus) - 1
    gap = older.gaps(lines, reduced)
    assert gap.missing == ((removed, counts[removed]),)
    assert gap.missing_total == counts[removed]
    return removed


def _assert_async_observed_coverage(
    corpus: Sequence[async_v1.AsyncV1Case],
    *,
    base_signatures: frozenset[str],
    listed_signatures: Sequence[str],
) -> str:
    """Verify async-v1 observed tail after subtracting base signatures and gap detection on removal."""
    allowed = shape_counts.settle_names()
    assert len({case.tag for case in corpus}) == len(corpus)

    expected_tail = [sig for sig in listed_signatures if sig not in base_signatures]
    assert expected_tail
    observed_tail = [case for case in corpus if case.tag.startswith("observed:")]
    assert [case.tag for case in observed_tail] == [observed.case_tag(sig) for sig in expected_tail]
    assert list(corpus[len(corpus) - len(expected_tail) :]) == observed_tail

    counts = {sig: idx + 1 for idx, sig in enumerate(listed_signatures)}
    lines = _drain_real_lines(shape_counts.SETTLES.metric, counts, allowed)
    assert len(lines) > 1
    report = async_v1.gaps(lines, corpus)
    assert report.missing == ()
    assert report.missing_total == 0
    assert report.covered_total == sum(counts.values())
    assert report.invalid == 0
    assert report.other == 0

    removed = expected_tail[0]
    removed_tag = observed.case_tag(removed)
    reduced = [case for case in corpus if case.tag != removed_tag]
    assert len(reduced) == len(corpus) - 1
    gap = async_v1.gaps(lines, reduced)
    assert gap.missing == ((removed, counts[removed]),)
    assert gap.missing_total == counts[removed]
    return removed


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

    # read_kinds rejects blank lines, counts, non-shape names, and duplicates without echoing input.
    for bad_content in (
        f"{lines[0]}\n\n",
        f"{lines[0]} 918273\n",
        f"{shape_counts.OLDER_NOT_ADMITTED}\n",
        f"{shape_counts.OTHER}\n",
        f"{lines[0]}\n{lines[0]}\n",
    ):
        bad_file = tmp_path / "bad_kinds.txt"
        bad_file.write_text(bad_content, encoding="utf-8")
        with pytest.raises(observed.InputError) as exc_info:
            observed.read_kinds(bad_file)
        assert "918273" not in str(exc_info.value)


def test_corpus_covers_every_observed_kind_and_gaps_catches_removal() -> None:
    """gaps() of each wire reports zero missing over real count lines and flags a removed observed case."""
    older_sigs, async_sigs = _sample_observed_signatures()

    older_corpus = older.generate_cases()
    older_base_sigs = frozenset(older.signature_of(case) for case in older._base_cases())
    _assert_older_observed_coverage(
        older_corpus,
        base_signatures=older_base_sigs,
        listed_signatures=older_sigs,
    )

    async_corpus, _ = _cached_corpus()
    async_base_sigs = frozenset(
        async_v1.signature_of(case)
        for case in async_corpus
        if not case.tag.startswith("observed:")
    )
    _assert_async_observed_coverage(
        async_corpus,
        base_signatures=async_base_sigs,
        listed_signatures=async_sigs,
    )


def test_base_generator_gaining_listed_signature_skips_observed_duplicate() -> None:
    """When a stand-in base generator already emits a listed signature, its observed duplicate is skipped."""
    older_sigs, async_sigs = _sample_observed_signatures()

    # Older wire: stand-in base gains the first listed observed signature.
    gained_older = older_sigs[0]
    standin_older_base = [
        *older._base_cases(),
        dataclasses.replace(older.case_for(gained_older), tag="standin:base:older"),
    ]
    standin_older_corpus = older.generate_cases(base_cases=standin_older_base)
    assert observed.case_tag(gained_older) not in {c.tag for c in standin_older_corpus}
    standin_older_base_sigs = frozenset(older.signature_of(c) for c in standin_older_base)
    removed_older = _assert_older_observed_coverage(
        standin_older_corpus,
        base_signatures=standin_older_base_sigs,
        listed_signatures=older_sigs,
    )
    assert removed_older != gained_older

    # Async-v1 wire: stand-in base gains the first listed observed signature.
    gained_async = async_sigs[0]
    cached_async, _ = _cached_corpus()
    non_observed_async = [c for c in cached_async if not c.tag.startswith("observed:")]
    standin_async_base = [
        *non_observed_async,
        dataclasses.replace(async_v1.case_for(gained_async), tag="standin:base:async"),
    ]
    standin_async_corpus = async_v1.generate_cases(base_cases=standin_async_base)
    assert observed.case_tag(gained_async) not in {c.tag for c in standin_async_corpus}
    standin_async_base_sigs = frozenset(async_v1.signature_of(c) for c in standin_async_base)
    removed_async = _assert_async_observed_coverage(
        standin_async_corpus,
        base_signatures=standin_async_base_sigs,
        listed_signatures=async_sigs,
    )
    assert removed_async != gained_async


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


def test_observed_replay_answers_are_stable_across_earlier_insertion(tmp_path: Path) -> None:
    """Inserting an earlier-sorting kind never changes any existing observed case's answer on either wire."""
    older_sigs, async_sigs = _sample_observed_signatures()

    # Choose diverse older-wire observed kinds (refund, settle, again=1, partner) and
    # an additional refund kind that sorts before all of them.
    inserted_older = older_sigs[0]
    existing_older = sorted({
        next(sig for sig in older_sigs[1:] if " kind=refund " in sig),
        next(sig for sig in older_sigs[1:] if " kind=settle " in sig and " again=0 " in sig),
        next(sig for sig in older_sigs[1:] if " again=1 " in sig),
        next(sig for sig in older_sigs[1:] if " route=partner" in sig),
    })
    assert all(inserted_older < sig for sig in existing_older)

    inserted_async = async_sigs[0]
    existing_async = sorted({
        async_sigs[5],
        async_sigs[25],
        async_sigs[50],
        next(sig for sig in async_sigs[1:] if " mode=sync " in sig),
    })
    assert all(inserted_async < sig for sig in existing_async)

    before_file = tmp_path / "before_kinds.txt"
    before_file.write_text("\n".join(sorted([*existing_older, *existing_async])) + "\n", encoding="utf-8")
    after_file = tmp_path / "after_kinds.txt"
    after_file.write_text(
        "\n".join(sorted([inserted_older, *existing_older, inserted_async, *existing_async])) + "\n",
        encoding="utf-8",
    )

    # Older wire: replay both files and confirm every shared case shifts index yet keeps its exact digest.
    older_before_cases = observed.older_cases(path=before_file)
    older_after_cases = observed.older_cases(path=after_file)
    assert len(older_after_cases) == len(older_before_cases) + 1
    assert older_after_cases[0].tag == observed.case_tag(inserted_older)

    bundle_before = older_replay.replay_cases(older_before_cases)
    bundle_after = older_replay.replay_cases(older_after_cases)
    for case in older_before_cases:
        obs_a = bundle_before.by_tag[case.tag]
        obs_b = bundle_after.by_tag[case.tag]
        assert obs_b.case_index == obs_a.case_index + 1
        assert obs_a.digest == obs_b.digest, case.tag
        assert obs_a.authorization_id == obs_b.authorization_id, case.tag
        assert obs_a.response_generation_id == obs_b.response_generation_id, case.tag
        assert obs_a.outcome_kind == obs_b.outcome_kind, case.tag

        sig_digest = hashlib.sha256(obs_a.declared_signature.encode("utf-8")).hexdigest()[:16]
        expected_token = f"obs-{sig_digest}"
        assert obs_a.authorization_id == f"gwa-corpus-{expected_token}"
        assert obs_a.authorization_credit_reservation_id == f"res-gwa-corpus-{expected_token}"
        built_a = older_replay.build_fixture(case, 0)
        built_b = older_replay.build_fixture(case, 99_999)
        assert built_a.authorization == built_b.authorization
        assert built_a.authorization.idempotency_key.endswith(expected_token)
        if case.again and built_a.authorization.finalized_generation_id is not None:
            assert built_a.authorization.finalized_generation_id == f"gen-prior-{expected_token}"

    # Generated non-observed cases retain positional numeric ids in a disjoint space.
    gen_fixture = older_replay.build_fixture(older.baseline_case(), 0)
    assert gen_fixture.authorization.id == "gwa-corpus-000000"
    assert gen_fixture.authorization.idempotency_key == "idem-corpus-0"

    # Async-v1 wire: collect answers for both files and confirm every shared case has the exact same record.
    async_before_cases = observed.async_v1_cases(path=before_file)
    async_after_cases = observed.async_v1_cases(path=after_file)
    assert len(async_after_cases) == len(async_before_cases) + 1
    assert async_after_cases[0].tag == observed.case_tag(inserted_async)

    ans_before = {
        rec["id"]: rec
        for rec in async_v1_answers.collect_answers(
            async_before_cases,
            refused=(),
            include_state_scenarios=False,
            include_storage_faults=False,
        )
    }
    ans_after = {
        rec["id"]: rec
        for rec in async_v1_answers.collect_answers(
            async_after_cases,
            refused=(),
            include_state_scenarios=False,
            include_storage_faults=False,
        )
    }
    for case in async_before_cases:
        assert ans_before[case.tag] == ans_after[case.tag], case.tag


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

    # Pack enough valid kinds into one drain to produce a real more=1 line,
    # alongside distinctive request counts that must never appear in tool output.
    secret_counts = (87654, 76543, 65432, 54321, 43210, 32109, 21098)
    extra_covered = older_sigs[2:30]
    kinds_file = tmp_path / "observed_kinds.txt"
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

    # Blank lines (as emitted by gcloud logging read --format='value(textPayload)') are allowed.
    export_file = tmp_path / "export.txt"
    export_file.write_text(
        "\n".join(["", *settle_lines, "", *hb_lines, *leased_lines]),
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


def test_tool_check_verifies_reconstructed_case_signatures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--check constructs both wires' cases and rejects listed kinds whose built case has another signature."""
    older_sigs, async_sigs = _sample_observed_signatures()
    listed_older = older_sigs[0]
    healthy_older = older_sigs[1]
    listed_async = async_sigs[0]
    healthy_async = async_sigs[1]

    kinds_file = tmp_path / "observed_kinds.txt"
    kinds_file.write_text(
        "\n".join(sorted([listed_older, healthy_older, listed_async, healthy_async])) + "\n",
        encoding="utf-8",
    )

    export_same = tmp_path / "export_same.txt"
    export_same.write_text(
        "".join(
            _drain_real_lines(
                shape_counts.SETTLES.metric,
                {listed_older: 1, listed_async: 1},
                shape_counts.settle_names(),
            )
        ),
        encoding="utf-8",
    )
    export_other = tmp_path / "export_other.txt"
    export_other.write_text(
        "".join(
            _drain_real_lines(
                shape_counts.SETTLES.metric,
                {healthy_older: 1, healthy_async: 1},
                shape_counts.settle_names(),
            )
        ),
        encoding="utf-8",
    )

    real_older_case_for = older.case_for
    real_async_case_for = async_v1.case_for

    # Older wire: listed signature builds a baseline case instead of its own signature.
    def _bad_older(sig: str) -> older.OlderCase:
        if sig == listed_older:
            return older.baseline_case()
        return real_older_case_for(sig)

    with monkeypatch.context() as mp:
        mp.setattr(older, "case_for", _bad_older)
        rc = observed.main(["--check", "--kinds-file", str(kinds_file), str(export_same)])
        out, err = capsys.readouterr()
        assert rc == 1
        assert err == ""
        assert "older: 1 kinds read, 0 covered, 1 missing." in out
        assert listed_older in out
        assert "Mismatched listed kinds:" in out

        # Even when the export only names healthy kinds, a broken listed kind fails --check.
        rc_other = observed.main(["--check", "--kinds-file", str(kinds_file), str(export_other)])
        out_other, err_other = capsys.readouterr()
        assert rc_other == 1
        assert err_other == ""
        assert "older: 1 kinds read, 1 covered, 0 missing." in out_other
        assert "Mismatched listed kinds:" in out_other
        assert listed_older in out_other

    # Async-v1 wire: listed signature builds a baseline case instead of its own signature.
    def _bad_async(sig: str) -> async_v1.AsyncV1Case:
        if sig == listed_async:
            return async_v1.baseline_case()
        return real_async_case_for(sig)

    with monkeypatch.context() as mp:
        mp.setattr(async_v1, "case_for", _bad_async)
        rc = observed.main(["--check", "--kinds-file", str(kinds_file), str(export_same)])
        out, err = capsys.readouterr()
        assert rc == 1
        assert err == ""
        assert "async-v1: 1 kinds read, 0 covered, 1 missing." in out
        assert listed_async in out
        assert "Mismatched listed kinds:" in out

    # Raising inside case_for for an already-listed signature also fails --check and names it.
    def _raise_older(sig: str) -> older.OlderCase:
        if sig == listed_older:
            raise ValueError("simulated regression")
        return real_older_case_for(sig)

    with monkeypatch.context() as mp:
        mp.setattr(older, "case_for", _raise_older)
        rc = observed.main(["--check", "--kinds-file", str(kinds_file), str(export_same)])
        out, err = capsys.readouterr()
        assert rc == 1
        assert out == ""
        assert listed_older in err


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


def test_tool_rejects_damaged_exports_heartbeat_only_files_and_sanitizes_diagnostics(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every non-blank line must parse as a count line, every file needs settle lines, and no input leaks."""
    older_sigs, _ = _sample_observed_signatures()
    covered_sig = older_sigs[0]
    uncovered_sig = older_sigs[1]
    kinds_file = tmp_path / "observed_kinds.txt"
    initial_content = f"{covered_sig}\n"
    kinds_file.write_text(initial_content, encoding="utf-8")

    valid_settle_line = _drain_real_lines(
        shape_counts.SETTLES.metric,
        {covered_sig: 1},
        shape_counts.settle_names(),
    )[0]
    valid_file = tmp_path / "valid.txt"
    valid_file.write_text(f"\n{valid_settle_line}\n", encoding="utf-8")

    # Files with only heartbeat or leased-wire lines, empty files, or blank-only files fail with exit 2.
    other_metrics_file = tmp_path / "other_metrics.txt"
    other_metrics_file.write_text(
        "".join(
            [
                *_drain_real_lines(
                    shape_counts.HEARTBEATS.metric,
                    {"accepted": 918273},
                    shape_counts.heartbeat_names(),
                ),
                *_drain_real_lines(
                    shape_counts.LEASED.metric,
                    {"authorize async=ticket": 918273},
                    shape_counts.leased_names(),
                ),
            ]
        ),
        encoding="utf-8",
    )
    empty_file = tmp_path / "empty.txt"
    empty_file.write_text("", encoding="utf-8")
    blank_only_file = tmp_path / "blank_only.txt"
    blank_only_file.write_text("\n   \n\n", encoding="utf-8")

    for bad_args, expected_name in (
        ([str(other_metrics_file)], "other_metrics.txt"),
        ([str(valid_file), str(other_metrics_file)], "other_metrics.txt"),
        ([str(empty_file)], "empty.txt"),
        ([str(valid_file), str(empty_file)], "empty.txt"),
        ([str(blank_only_file)], "blank_only.txt"),
    ):
        for flag in ("--check", "--add"):
            rc = observed.main([flag, "--kinds-file", str(kinds_file), *bad_args])
            out, err = capsys.readouterr()
            assert rc == 2, (flag, bad_args)
            assert out == ""
            assert expected_name in err
            assert "no settle count lines" in err
            assert "918273" not in err
            assert kinds_file.read_text(encoding="utf-8") == initial_content

    # Damaged lines in many forms holding both a distinctive count and name must fail with exit 2
    # and never echo any part of the line on stdout or stderr.
    sentinel_num = "918273"
    sentinel_name = "canary_input_name_xyz"
    prefix = shape_counts.PREFIX
    oversized_counts = (
        f'{prefix}metric=settle_shapes more=0 counts={{"{sentinel_name}":'
        + sentinel_num
        + ',"'
        + ("a" * shape_counts.LINE_BYTES)
        + '":1}\n'
    )
    damaged_cases: tuple[tuple[str, bytes], ...] = (
        (
            "leading_space_uncovered",
            f'{valid_settle_line} {prefix}metric=settle_shapes more=0 counts={{"{uncovered_sig}":{sentinel_num}}}\n'.encode(),
        ),
        (
            "embedded_other",
            f'{valid_settle_line}2026-12-19 {sentinel_name} {prefix}metric=settle_shapes more=0 counts={{"other":{sentinel_num}}}\n'.encode(),
        ),
        (
            "truncated_prefix",
            f'{valid_settle_line}INFO trusted_router.services.shape_count metric=settle_shapes more=0 counts={{"{sentinel_name}":{sentinel_num}}}\n'.encode(),
        ),
        (
            "ordinary_log_line",
            f"{valid_settle_line}INFO app ordinary log {sentinel_name} count={sentinel_num}\n".encode(),
        ),
        (
            "non_compact_json",
            f'{valid_settle_line}{prefix}metric=settle_shapes more=0 counts={{"other": {sentinel_num}}}\n'.encode(),
        ),
        (
            "disallowed_name",
            f'{valid_settle_line}{prefix}metric=settle_shapes more=0 counts={{"{sentinel_name}":{sentinel_num}}}\n'.encode(),
        ),
        (
            "unknown_metric",
            f'{valid_settle_line}{prefix}metric={sentinel_name} more=0 counts={{"other":{sentinel_num}}}\n'.encode(),
        ),
        (
            "bad_more_flag",
            f'{valid_settle_line}{prefix}metric=settle_shapes more={sentinel_num} counts={{"{sentinel_name}":1}}\n'.encode(),
        ),
        (
            "duplicate_key",
            f'{valid_settle_line}{prefix}metric=settle_shapes more=0 counts={{"{sentinel_name}":{sentinel_num},"{sentinel_name}":1}}\n'.encode(),
        ),
        (
            "bad_count_value",
            f'{valid_settle_line}{prefix}metric=settle_shapes more=0 counts={{"{sentinel_name}":"{sentinel_num}"}}\n'.encode(),
        ),
        (
            "truncated_json",
            f'{valid_settle_line}{prefix}metric=settle_shapes more=0 counts={{"{sentinel_name}":{sentinel_num}\n'.encode(),
        ),
        (
            "oversized_line",
            f"{valid_settle_line}{oversized_counts}".encode(),
        ),
        (
            "invalid_utf8",
            valid_settle_line.encode() + f"{sentinel_name} {sentinel_num} ".encode() + b"\xff\n",
        ),
    )

    for label, payload in damaged_cases:
        damaged_file = tmp_path / f"damaged_{label}.txt"
        damaged_file.write_bytes(payload)
        for flag in ("--check", "--add"):
            rc = observed.main([flag, "--kinds-file", str(kinds_file), str(damaged_file)])
            out, err = capsys.readouterr()
            assert rc == 2, (label, flag)
            assert out == "", (label, flag)
            assert damaged_file.name in err, (label, flag, err)
            assert ":2:" in err, (label, flag, err)
            assert sentinel_num not in out and sentinel_num not in err, (label, flag, err)
            assert sentinel_name not in out and sentinel_name not in err, (label, flag, err)
            assert uncovered_sig not in out and uncovered_sig not in err, (label, flag, err)
            assert kinds_file.read_text(encoding="utf-8") == initial_content

    # A damaged kinds file also exits 2 without echoing any input token or number.
    bad_kinds = tmp_path / "bad_kinds_file.txt"
    bad_kinds.write_text(f"{covered_sig}\n{sentinel_name} {sentinel_num}\n", encoding="utf-8")
    for flag in ("--check", "--add"):
        rc = observed.main([flag, "--kinds-file", str(bad_kinds), str(valid_file)])
        out, err = capsys.readouterr()
        assert rc == 2, flag
        assert out == ""
        assert bad_kinds.name in err and ":2:" in err
        assert sentinel_num not in err and sentinel_name not in err


def test_tool_add_holds_exclusive_nonblocking_lock_and_lock_file_is_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--add takes a non-blocking exclusive lock beside the kinds file from before read until after replace."""
    older_sigs, _ = _sample_observed_signatures()
    existing = older_sigs[0]
    added = older_sigs[1]

    kinds_file = tmp_path / "observed_kinds.txt"
    initial_content = f"{existing}\n"
    kinds_file.write_text(initial_content, encoding="utf-8")
    lock_file = observed.lock_path_for(kinds_file)
    assert lock_file.parent == kinds_file.parent

    export_file = tmp_path / "export.txt"
    export_file.write_text(
        "".join(
            _drain_real_lines(
                shape_counts.SETTLES.metric,
                {existing: 12345, added: 67890},
                shape_counts.settle_names(),
            )
        ),
        encoding="utf-8",
    )

    # Holding the lock prevents a second --add immediately without blocking or modifying the kinds file.
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc = observed.main(["--add", "--kinds-file", str(kinds_file), str(export_file)])
        out, err = capsys.readouterr()
        assert rc == 1
        assert out == ""
        assert "another --add" in err
        assert "12345" not in err and "67890" not in err
        assert kinds_file.read_text(encoding="utf-8") == initial_content
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    # Verify the lock is actually held both before reading kinds_file and during atomic replace.
    def _probe_locked() -> bool:
        probe_fd = os.open(lock_file, os.O_RDWR)
        try:
            try:
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            else:
                fcntl.flock(probe_fd, fcntl.LOCK_UN)
                return False
        finally:
            os.close(probe_fd)

    events: list[tuple[str, bool]] = []
    real_read_kinds = observed.read_kinds
    real_write_kinds = observed._write_kinds_atomic

    def _wrapped_read_kinds(path: Path = observed.KINDS_PATH) -> tuple[str, ...]:
        if path == kinds_file:
            events.append(("read", _probe_locked()))
        return real_read_kinds(path)

    def _wrapped_write_kinds(path: Path, kinds: Sequence[str]) -> None:
        if path == kinds_file:
            events.append(("write_before", _probe_locked()))
        real_write_kinds(path, kinds)
        if path == kinds_file:
            events.append(("write_after", _probe_locked()))

    with monkeypatch.context() as mp:
        mp.setattr(observed, "read_kinds", _wrapped_read_kinds)
        mp.setattr(observed, "_write_kinds_atomic", _wrapped_write_kinds)
        rc_ok = observed.main(["--add", "--kinds-file", str(kinds_file), str(export_file)])
        out_ok, err_ok = capsys.readouterr()

    assert rc_ok == 0
    assert err_ok == ""
    assert "older: 2 kinds read, 1 covered, 1 added." in out_ok
    assert events and all(held for _stage, held in events), events
    assert {stage for stage, _ in events} >= {"read", "write_before", "write_after"}
    assert not _probe_locked()
    assert kinds_file.read_text(encoding="utf-8") == "\n".join(sorted([existing, added])) + "\n"

    # The repository's lock file beside observed_kinds.txt must be ignored by git.
    repo_lock_rel = observed.lock_path_for(observed.KINDS_PATH).relative_to(ROOT).as_posix()
    gitignore_entries = {
        line.strip()
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert f"/{repo_lock_rel}" in gitignore_entries or repo_lock_rel in gitignore_entries


def test_runbook_gate_read_commands_match_tools_and_style(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The gate's read section holds real CLI commands in order, documents exit codes, and ends with a final check."""
    doc = RUNBOOK_PATH.read_text(encoding="utf-8")
    limits_pos = doc.index("### Reading lines and evidence limits")
    gate_pos = doc.index("### The gate's read")
    shapes_pos = doc.index("### `settle_shapes`")
    assert limits_pos < gate_pos < shapes_pos

    section = _extract_runbook_section(doc, "### The gate's read")
    assert "\u2014" not in section and "\u2013" not in section
    assert "heartbeat_verdicts" in section and "separately" in section
    assert "`2`" in section

    blocks = re.findall(r"```(?:bash|sh|text)?\n(.*?)```", section, flags=re.DOTALL)
    assert len(blocks) >= 5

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
    step_order: list[str] = []
    async_answers_args: list[list[str]] = []

    for cmd in commands:
        if cmd.startswith("gcloud logging read "):
            step_order.append("gcloud_read")
            continue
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
            step_order.append("observed_check" if parsed.check else "observed_add")
        elif module == "tests.terminal_corpus.generate_golden":
            assert cli_args == []
            assert callable(generate_golden.main)
            step_order.append("generate_golden")
        elif module == "tests.terminal_corpus.async_v1_answers":
            async_answers_args.append(cli_args)
            step_order.append("async_v1_answers")
        elif module == "pytest":
            assert "tests/test_terminal_corpus_*.py" in cli_args
            step_order.append("corpus_tests")

    assert step_order == [
        "gcloud_read",
        "observed_check",
        "observed_add",
        "generate_golden",
        "async_v1_answers",
        "corpus_tests",
        "observed_check",
    ]
    assert async_answers_args == [["--write"]]

    # The closing paragraph after the final --check requires exit 0 over every daily file
    # after regenerating answers and passing the corpus tests, and holds the gate until then.
    last_block_end = section.rfind("```") + 3
    closing = section[last_block_end:].strip()
    assert "gate waits" in closing
    assert "corpus tests" in closing
    assert "final `--check` over every daily file exits 0" in closing
    # And the step before it says why the check is made again, and of what.
    flat_section = " ".join(section.split())
    assert ("Finally, run `--check` again over every daily file after regenerating the answers and passing "
            "the corpus tests, because `--add` can succeed while `other` or `invalid` still fails `--check`:"
            ) in flat_section

    # Simulated output of the runbook's gcloud --format='value(textPayload)' read (with blank lines)
    # is accepted by observed --check, while a leading-space line matching the same filter is refused.
    older_sigs, _ = _sample_observed_signatures()
    kinds_file = tmp_path / "observed_kinds.txt"
    kinds_file.write_text(f"{older_sigs[0]}\n", encoding="utf-8")
    real_line = _drain_real_lines(
        shape_counts.SETTLES.metric, {older_sigs[0]: 3}, shape_counts.settle_names()
    )[0]
    runbook_output = tmp_path / "settle_shapes-2026-12-19.txt"
    runbook_output.write_text(f"{real_line}\n{real_line}\n", encoding="utf-8")
    assert observed.main(["--check", "--kinds-file", str(kinds_file), str(runbook_output)]) == 0
    capsys.readouterr()

    spaced_output = tmp_path / "settle_shapes-spaced.txt"
    spaced_output.write_text(f"{real_line} {real_line}", encoding="utf-8")
    assert observed.main(["--check", "--kinds-file", str(kinds_file), str(spaced_output)]) == 2
    capsys.readouterr()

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
