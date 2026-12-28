"""Regression cases observed by the first authenticated production schema audit."""
from __future__ import annotations

import copy
import json
from collections import Counter

import pytest

from scripts import audit_spanner_schema as audit


def schema():
    return {
        "column/t/id": {"ORDINAL_POSITION": 1, "SPANNER_TYPE": "INT64", "IS_NULLABLE": False},
        "column/t/value": {"ORDINAL_POSITION": 2, "SPANNER_TYPE": "STRING(MAX)", "IS_NULLABLE": True},
        "index/t/PRIMARY_KEY": {
            "INDEX_TYPE": "PRIMARY_KEY", "INDEX_STATE": None,
            "columns": [{"COLUMN_NAME": "id", "ORDINAL_POSITION": 1, "COLUMN_ORDERING": "ASC"}],
        },
        "index/t/by_value": {
            "INDEX_TYPE": "INDEX", "INDEX_STATE": "READ_WRITE",
            "columns": [{"COLUMN_NAME": "value", "ORDINAL_POSITION": 1, "COLUMN_ORDERING": "ASC"}],
        },
        "constraint/t/PRIMARY_KEY": {
            "CONSTRAINT_TYPE": "PRIMARY KEY",
            "columns": [{"COLUMN_NAME": "id", "ORDINAL_POSITION": 1}],
        },
    }


@pytest.mark.parametrize("fixture_state", [None, "READ_WRITE"])
def test_primary_key_pseudo_index_null_state_is_not_an_outage(fixture_state):
    production = schema()
    fixture = copy.deepcopy(production)
    fixture["index/t/PRIMARY_KEY"]["INDEX_STATE"] = fixture_state
    assert audit.differences(production, fixture) == []


@pytest.mark.parametrize("key,state", [
    ("index/t/by_value", None),
    ("index/t/by_value", "WRITE_ONLY"),
    ("index/t/PRIMARY_KEY", "WRITE_ONLY"),
])
def test_only_null_primary_key_state_is_exempt_from_readiness(key, state):
    production = schema()
    fixture = copy.deepcopy(production)
    production[key]["INDEX_STATE"] = state
    diffs = audit.differences(production, fixture)
    assert [(d["object"], d["attribute"], d["direction"]) for d in diffs] == [
        (key, "INDEX_STATE", audit.NOT_READY),
    ]


def test_primary_key_name_does_not_exempt_a_secondary_index():
    production = schema()
    production["index/t/PRIMARY_KEY"]["INDEX_TYPE"] = "INDEX"
    diffs = audit.differences(production, copy.deepcopy(production))
    assert [(d["object"], d["direction"]) for d in diffs] == [
        ("index/t/PRIMARY_KEY", audit.NOT_READY),
    ]


def test_named_table_column_reordering_is_not_semantic_schema_drift():
    production = schema()
    fixture = copy.deepcopy(production)
    fixture["column/t/id"]["ORDINAL_POSITION"] = 2
    fixture["column/t/value"]["ORDINAL_POSITION"] = 1
    assert audit.differences(production, fixture) == []
    assert production["column/t/id"]["ORDINAL_POSITION"] == 1
    assert fixture["column/t/id"]["ORDINAL_POSITION"] == 2


@pytest.mark.parametrize("key", ["index/t/PRIMARY_KEY", "index/t/by_value", "constraint/t/PRIMARY_KEY"])
def test_index_and_constraint_key_order_remains_strict(key):
    production = schema()
    fixture = copy.deepcopy(production)
    fixture[key]["columns"][0]["ORDINAL_POSITION"] = 2
    diffs = audit.differences(production, fixture)
    assert [(d["object"], d["attribute"], d["direction"]) for d in diffs] == [
        (key, "columns", "ATTRIBUTE-MISMATCH"),
    ]


@pytest.mark.parametrize("attribute,value", [("SPANNER_TYPE", "STRING(MAX)"), ("IS_NULLABLE", True)])
def test_column_order_does_not_hide_real_column_changes(attribute, value):
    production = schema()
    fixture = copy.deepcopy(production)
    fixture["column/t/id"].update(ORDINAL_POSITION=2, **{attribute: value})
    diffs = audit.differences(production, fixture)
    assert [(d["object"], d["attribute"]) for d in diffs] == [("column/t/id", attribute)]


def test_verified_baseline_contains_only_the_reviewed_exact_differences():
    entries = json.loads(audit.DEFAULT_ALLOWLIST.read_text())
    # Ten historical rolling-upgrade differences, the emulator's STRING(0) for the
    # seven columns of the workspace directory view and the twenty of the welcome
    # mailer's four, and the index that no script makes and production still has.
    assert len(entries) == 38
    (index,) = (entry for entry in entries if entry["object"].startswith("index/") and entry["fixture"] is None)
    # As production's INFORMATION_SCHEMA had it on 2026-12-28.
    assert (index["object"], index["attribute"]) == ("index/tr_generation/tr_generation_by_terminal_at", "object")
    assert audit.exact_value(index["production"], {
        "INDEX_STATE": "READ_WRITE", "INDEX_TYPE": "INDEX", "IS_NULL_FILTERED": False, "IS_UNIQUE": False, "PARENT_TABLE_NAME": "",
        "columns": [{"COLUMN_NAME": "terminal_at", "ORDINAL_POSITION": 1, "COLUMN_ORDERING": "DESC"},
                    {"COLUMN_NAME": "payload", "ORDINAL_POSITION": None, "COLUMN_ORDERING": None}]})
    view_entries = [e for e in entries if e["object"].startswith(("column/tr_workspace_directory_source/", "column/tr_welcome_"))]
    assert Counter(e["object"].split("/")[1] for e in view_entries) == {
        "tr_workspace_directory_source": 7, "tr_welcome_acquisition_attribution": 6, "tr_welcome_queue": 3, "tr_welcome_user": 7, "tr_welcome_workspace": 4}
    assert {(e["attribute"], e["production"], e["fixture"]) for e in view_entries} == {("SPANNER_TYPE", "STRING(MAX)", "STRING(0)")}
    assert all(entry["verified_against_production"] for entry in entries)
    diffs = [{**{key: entry[key] for key in ("object", "attribute", "production", "fixture")},
              "direction": "ATTRIBUTE-MISMATCH"} for entry in entries]
    report = audit.apply_allowlist(diffs, entries)
    assert report["exit_code"] == 0
    assert report["unverified"] == 0
    for position, diff in enumerate(diffs):
        changed = copy.deepcopy(diffs)
        changed[position] = {**diff, "production": {"unexpected": True}}
        report = audit.apply_allowlist(changed, entries)
        assert report["unexplained"] == 1
        assert report["stale"] == [entries[position]]
        assert report["exit_code"] == 1
