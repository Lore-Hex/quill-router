"""The follow-ups' claims on the Spanner emulator, with the DDL that the deploy
scripts run (docs/design/fast-admission-terminals.md, section 4.5)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from google.cloud.spanner_v1 import KeySet

from tests import settle_followup_cases as cases
from tests.conformance.spanner_emulator import emulator_store
from tests.settle_followup_cases import Table

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")


# CI's lane picks its tests by this name.
@pytest.fixture(params=["spanner-emulator"])
def table(request: pytest.FixtureRequest, native_emulator_resources: tuple[Any, str]) -> Any:
    with emulator_store(native_emulator_resources[1]) as store:
        def emptied(transaction: Any) -> None:
            transaction.delete("tr_settle_followup", KeySet(all_=True))

        # A claim takes whatever is due.
        store._database.run_in_transaction(emptied)
        yield Table(store._database, f"ws-{uuid4().hex}", uuid4().hex)


@pytest.mark.parametrize("case", cases.CASES, ids=lambda case: case.__name__)
def test_the_claims_hold_on_spanner(table: Table, case: Callable[[Table], None]) -> None:
    case(table)


def test_followup_stalled_claim_cannot_finish_a_rewritten_key_row(table: Table) -> None:
    cases.a_stalled_claim_cannot_finish_a_rewritten_key_row(table)


def test_followup_stalled_claim_cannot_requeue_a_rewritten_key_row(table: Table) -> None:
    cases.a_stalled_claim_cannot_requeue_a_rewritten_key_row(table)
