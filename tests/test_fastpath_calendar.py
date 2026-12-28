"""Calendar test map for fast admission terminals (docs/design/fast-admission-terminals.md,
sections 4.1 to 4.5, 5.1, and 8.1 "The calendar").

Each entry in CASES maps a time-driven case to the existing Go and Python tests
that exercise it with injected clocks, seeded row timestamps, or deployed
infrastructure definitions.

Parts assigned by the design to later steps are not yet built and have no test
here:
- Step 10 (section 5.1): edge ticket verification keeping a retired signing key
  for five minutes past its policy cache and clock skew.
- Step 12 (sections 5.2 and 8.1): a stream at the reservation's longest life.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from proofs.code_guards import ROOT, _test_exists
from tests.conformance.spanner_schema_source import sql_words, without_comments

CASES: dict[str, tuple[str, ...]] = {
    "Go settles admitted before a daily, weekly, or monthly turn and booked after it write usage to the booking time's window, turn stale counters without summing, and leave untouched shards in their old window.": (
        "fastpath/internal/store TestWriteSettlesBooksInTheWindowsOfItsTime",
        "fastpath/internal/store TestAddUsageBooksWhatPythonBooks",
        "fastpath/internal/store TestWriteSettlesAsksForEachWindowItBooksIn",
    ),
    "Python settles admitted before a daily, weekly, or monthly turn and booked after it write usage to the booking time's window, turn stale counters without summing, and roll back a batch that crosses a turn.": (
        "tests/test_billing_key_window_limits.py::test_open_hold_settled_after_window_turn_books_in_new_window",
        "tests/test_settle_c1.py::test_batch_clock_boundary_matches_main",
    ),
    "Settles on both sides of a daily, weekly, or monthly turn leave separate follow-up rows for the turned window and one shared row for windows that did not turn.": (
        "fastpath/internal/store TestWriteSettlesAsksForEachWindowItBooksIn",
        "tests/test_settle_followup_drain.py::test_the_claims_hold[batches_on_both_sides_of_midnight_are_two_rows]",
        "tests/conformance/test_settle_followups_native.py::test_the_claims_hold_on_spanner[spanner-emulator-batches_on_both_sides_of_midnight_are_two_rows]",
    ),
    "A budget threshold crossed just before a daily, weekly, or monthly window ends is told of after the turn, and batches on both sides of each turn are two checks.": (
        "tests/test_settle_followup_drain.py::test_a_budget_crossed_just_before_midnight_is_told_of_after_it",
        "tests/test_settle_followup_drain.py::test_both_days_over_the_budget_are_two_mails",
        "tests/test_settle_followup_drain.py::test_a_total_is_told_of_as_the_window_that_it_was_summed_for",
    ),
    # That a key is listed for those 55 hours is a person's work, at a rotation
    # (docs/runbooks/fastpath-key-rotation.md): no test holds it.
    "Python accepts a ticket signed with a retired key for as long as the key is listed, including an expired sync replay 55 hours later, and refuses it when the key is not listed.": (
        "tests/test_async_settle_ticket.py::test_the_runtime_takes_the_tickets_of_the_listed_keys_beside_its_own",
        "tests/test_async_settle_handler.py::test_a_ticket_of_a_retired_key_is_taken_while_the_key_is_listed",
    ),
    "A closed lease cannot retire while an open authorization row names it, keeps the workspace open until swept, and retires once every pack is done and every naming row has settled.": (
        "fastpath/internal/store TestOpenRowKeepsClosedLeaseFromRetiringUntilSettledAndPacksDone",
        "fastpath/internal/store TestNullLeaseAndSettledRowsKeepNothing",
        "fastpath/internal/store TestRetireLeaseRechecksInsideTransaction",
        "fastpath/internal/store TestRetireOrdersAgainstInsertReadingRetireAt",
        "fastpath/internal/store TestWorkspaceStatusCountsKeptLeaseUntilSwept",
        "fastpath/internal/auditor TestRetireSweepEndToEndOnEmulator",
    ),
    "A pack arriving after Spanner deletes a settled row finds no row, writes nothing twice, quarantines the winner as missing, and alerts an operator.": (
        "fastpath/internal/store TestWriteSettlesSaysWhatBecameOfEach",
        "fastpath/internal/store TestWriteSettlesQuarantinesSettledRowDeletedByRetention",
        "fastpath/internal/auditor TestSettleWriterQuarantinesWhatItCannotWrite",
    ),
    "A settle arriving after Spanner deletes a settled row finds no row and writes nothing twice.": (
        "tests/test_request_record_retention.py::test_settle_after_settled_rows_are_deleted_finds_no_row_and_writes_nothing",
        "tests/test_fastpath_marked_async_settle.py::test_an_intent_whose_row_is_not_there_says_nothing_of_it",
    ),
    "A zero reap mark disappears when Spanner deletes its authorization row, and a replay after the generation or authorization row is deleted writes, pays, and bills nothing.": (
        "tests/test_zero_reap_settle_readers.py::test_zero_reap_settle_replayed_after_its_generation_is_deleted",
        "tests/test_zero_reap_settle_readers.py::test_zero_reap_mark_goes_with_deleted_authorization_row",
        "tests/conformance/test_zero_reap_settle_native.py::test_native_zero_reap_guards_and_trace_preservation",
    ),
    "The deployed schemas hold the authorization, reservation, and generation tables to 30 days after terminal_at, the lease table to 7 days after retire_at, and follow-up rows to 40 days after window_start while keeping workspace and pending rows.": (
        "tests/test_fastpath_calendar.py::test_schema_deletion_policies_match_the_design",
        "fastpath/internal/store TestSchemaIsAsWritten",
        "fastpath/schema TestTheMigrationAppliesTheSchema",
    ),
    "The record topic and its subscriptions keep messages for 31 days without idle expiry, the archive bucket keeps written records, and the stager and archive lag pages fire at one hour and seven days.": (
        "tests/test_fastpath_alerts.py::test_every_subscription_keeps_31_days_and_the_settle_log_topic_seven",
        "tests/test_fastpath_alerts.py::test_the_record_lag_policies_watch_the_stager_and_records_archive",
        "tests/test_fastpath_alerts.py::test_the_record_lag_policies_match_the_runbook_headings_and_list",
        "tests/test_fastpath_alerts.py::test_the_record_topics_31_days_and_its_two_pages_match_the_calendar",
    ),
}


def _uncommented(path: Path, comment_prefix: str) -> str:
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith(comment_prefix)
    ]
    return "\n".join(lines) + "\n"


def _create_table_block(text: str, table: str, terminator: str) -> str:
    match = re.search(rf"CREATE TABLE {re.escape(table)}\s*\(.*?{re.escape(terminator)}", text, re.S)
    assert match is not None, f"missing CREATE TABLE {table}"
    return " ".join(match.group(0).split())


def test_every_calendar_case_has_existing_tests() -> None:
    assert CASES
    missing: list[str] = []
    for case, tests in CASES.items():
        assert case.strip(), "calendar case description must not be empty"
        assert tests, f"calendar case has no tests: {case}"
        for test in tests:
            if not _test_exists(test, ROOT):
                missing.append(f"{case} -> {test}")
            # A case of a Go test has its name only once it runs.
            assert "::" in test or "/" not in test.partition(" ")[2], test
    assert not missing, "missing calendar tests:\n" + "\n".join(missing)


def test_every_case_of_a_python_test_is_collected() -> None:
    named = {test for tests in CASES.values() for test in tests if test.endswith("]")}
    assert named
    files = sorted({test.partition("::")[0] for test in named})
    listed = subprocess.run(  # noqa: S603 - this repository's own tests, only listed
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *files],
        cwd=ROOT, capture_output=True, text=True)
    assert named <= set(listed.stdout.splitlines()), sorted(named - set(listed.stdout.splitlines())) or listed.stderr


def test_schema_deletion_policies_match_the_design() -> None:
    """Hold fastpath.sql and the deploy scripts to the retention policies
    stated in docs/design/fast-admission-terminals.md sections 4.1, 4.4, and 4.5."""
    fastpath_sql = _uncommented(ROOT / "fastpath" / "schema" / "fastpath.sql", "--")
    request_retention = _uncommented(ROOT / "scripts" / "deploy" / "migrate_request_retention.sh", "#")
    generation_records = _uncommented(ROOT / "scripts" / "deploy" / "migrate_generation_records.sh", "#")
    fastpath_migration = _uncommented(ROOT / "scripts" / "deploy" / "migrate_fastpath.sh", "#")

    # The three request tables that expire together carry terminal_at in fastpath.sql
    # and apply a 30-day row deletion policy on terminal_at in the deploy scripts.
    assert "terminal_at TIMESTAMP," in _create_table_block(fastpath_sql, "tr_gateway_authorization", ";")
    assert "terminal_at TIMESTAMP," in _create_table_block(fastpath_sql, "tr_reservation", ";")
    assert "terminal_at TIMESTAMP NOT NULL," in _create_table_block(fastpath_sql, "tr_generation", ";")

    policy_fn = re.search(r"ensure_policy\(\)\s*\{(.*?)\n\}", request_retention, re.S)
    assert policy_fn is not None, "missing ensure_policy in migrate_request_retention.sh"
    assert 'expected="OLDER_THAN(terminal_at, INTERVAL 30 DAY)"' in policy_fn.group(1)
    assert (
        'ddl "ALTER TABLE $table ADD ROW DELETION POLICY (OLDER_THAN(terminal_at, INTERVAL 30 DAY))"'
        in policy_fn.group(1)
    )
    assert "terminal_at TIMESTAMP," in _create_table_block(request_retention, "tr_gateway_authorization", '"')
    assert re.search(r"^\s*ensure_column\s+tr_reservation\s+terminal_at\b", request_retention, re.M)
    assert re.search(r"^\s*ensure_policy\s+tr_gateway_authorization\b", request_retention, re.M)
    assert re.search(r"^\s*ensure_policy\s+tr_reservation\b", request_retention, re.M)

    generation_ddl = _create_table_block(generation_records, "tr_generation", '"')
    assert "terminal_at TIMESTAMP NOT NULL," in generation_ddl
    assert "ROW DELETION POLICY (OLDER_THAN(terminal_at, INTERVAL 30 DAY))" in generation_ddl

    # Leases expire 7 days after retire_at; follow-up rows expire 40 days after
    # window_start once checked, while workspace rows and pending checks stay.
    for schema_text, terminator in ((fastpath_sql, ";"), (fastpath_migration, '"')):
        lease_ddl = _create_table_block(schema_text, "tr_lease", terminator)
        assert "ROW DELETION POLICY (OLDER_THAN(retire_at, INTERVAL 7 DAY))" in lease_ddl

        followup_ddl = _create_table_block(schema_text, "tr_settle_followup", terminator)
        assert "key_hash = '' OR due_at IS NOT NULL" in followup_ddl
        assert "TIMESTAMP_ADD(window_start, INTERVAL 40 DAY)" in followup_ddl
        assert "ROW DELETION POLICY (OLDER_THAN(expires_at, INTERVAL 0 DAY))" in followup_ddl

    # A lease's record goes with the authorization that it is of, and every one is dated:
    # the column is added with its default, so the rows that are there get a time too.
    # (The migration's own statements are held to these by fastpath/schema, which runs it.)
    stated = [sql_words(statement) for statement in without_comments(fastpath_sql).split(";")]
    of_records = [words for words in stated if words[:3] == ("ALTER", "TABLE", "tr_lease_record")]
    assert of_records == [
        sql_words("ALTER TABLE tr_lease_record ADD COLUMN written_at TIMESTAMP DEFAULT (CURRENT_TIMESTAMP())"),
        sql_words("ALTER TABLE tr_lease_record ADD ROW DELETION POLICY (OLDER_THAN(written_at, INTERVAL 30 DAY))"),
    ]
