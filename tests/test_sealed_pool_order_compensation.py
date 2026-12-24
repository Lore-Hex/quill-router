"""scripts/sealed_batch_compensation.py for the order of a sealed Pool job.

An order's hold and release are made by the adapter that the exchange's ledger worker
makes them with (trusted_router/token_auction/ledger.py), and one test lets the worker
itself make them, with the charges between. Every grant is made by the tool. The store
is the Spanner store on the in-process fake (tests/fakes/spanner.py).
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts import sealed_batch_compensation as compensation
from tests.fakes.spanner import make_fake_store
from tests.test_sealed_batch_compensation import money
from tests.test_token_auction_ledger import _pure_grant, _pure_instr, _pure_order
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_models import CreditProvenance
from trusted_router.token_auction.book import Grant, LedgerInstruction, Order, OutboxKind
from trusted_router.token_auction.ledger import (
    AuctionLedgerWorker,
    HoldOutcome,
    StoreAuctionLedger,
    hold_event_id,
    ledger_event_id,
)
from trusted_router.token_auction.lifecycle import OrderState
from trusted_router.typed_balance import live_credit_summary

ROOT = Path(__file__).resolve().parent.parent
MANAGED_BATCH = "batch_" + "a" * 32
BATCH, ORDER = "batch_pool_" + "c" * 32, "pool_" + "c" * 32
OTHER_BATCH, OTHER_ORDER = "batch_pool_" + "d" * 32, "pool_" + "d" * 32
BOOK, OTHER_BOOK = "0123456789ab", "ba9876543210"
HOLD_ID, RELEASE_ID = hold_event_id(BOOK, ORDER), ledger_event_id(BOOK, f"release:{ORDER}")
HELD, RELEASED = 5_000_000, 1_250_000
CHARGED = HELD - RELEASED

# The two claims, and what each gives back for an order without earlier grants.
CLAIMS = pytest.mark.parametrize(
    ("claim", "amount"),
    [(["--agreed-amount", "0.25"], 250_000), (["--whole-order"], CHARGED)],
    ids=["agreed", "whole"],
)
WAITS = (
    "the ledger has no release for this order, so the claim waits: the order is not final yet, or "
    "its release is still on its way. Only an order that was charged its whole hold never gets "
    "one, and --nothing-was-released is for one that somebody has seen in the book as final and "
    "charged that"
)
NOTHING_LEFT = "only $0.00 is left of what the order was charged"


class PoolOrder:
    """A workspace with one order: what was held for it, and what was released, or None
    while the ledger has no release."""

    def __init__(
        self,
        capsys: pytest.CaptureFixture[str],
        *,
        held: int = HELD,
        released: int | None = RELEASED,
    ) -> None:
        self.capsys = capsys
        self.store: Any
        self.database: Any
        self.store, self.database = make_fake_store()
        self.workspace_id = self.funded_workspace()
        assert self.hold(held) is HoldOutcome.ACCEPTED
        if released is not None:
            self.release(released)

    def funded_workspace(self) -> str:
        workspace = self.store.create_workspace("owner", "pool", trial_credit_microdollars=0)
        self.store.credit_workspace_typed_direct(
            workspace.id, 50_000_000, "fixture-funding", provenance=CreditProvenance.system_grant()
        )
        return str(workspace.id)

    def hold(self, amount: int, order_id: str = ORDER) -> HoldOutcome:
        return StoreAuctionLedger(self.store).hold(
            workspace_id=self.workspace_id,
            amount_microdollars=amount,
            event_id=hold_event_id(BOOK, order_id),
        )

    def release(self, amount: int) -> None:
        StoreAuctionLedger(self.store).release(
            workspace_id=self.workspace_id, amount_microdollars=amount, event_id=RELEASE_ID
        )

    def delete_the_hold(self) -> None:
        del self.database.typed["tr_credit_movement"][(self.workspace_id, HOLD_ID)]

    def row(self, event_id: str) -> dict[str, Any]:
        """The ledger's own row of the hold, the release or a grant."""
        table = "tr_credit_movement" if event_id == HOLD_ID else "tr_trust_event"
        found: dict[str, Any] = self.database.typed[table][(self.workspace_id, event_id)]
        return found

    def run(self, *claim: str, now: datetime | None = None, **ids: str) -> tuple[int, str, str]:
        ids = {"workspace_id": self.workspace_id, "batch_id": BATCH, "book_id": BOOK, **ids}
        argv = [f"--{name.replace('_', '-')}={value}" for name, value in ids.items()]
        code = compensation.main([*argv, *claim], store=self.store, now=now)
        return code, *self.capsys.readouterr()

    def gives(self, *claim: str, now: datetime | None = None) -> str:
        """What --apply prints when it makes the grant."""
        code, out, err = self.run(*claim, "--apply", now=now)
        assert (code, err) == (0, "")
        return out

    def stops(self, *claim: str, now: datetime | None = None, **ids: str) -> str:
        """The error that a dry run and --apply both end with. Neither gives anything."""
        credits, said = self.credits(), []
        for apply in ([], ["--apply"]):
            code, out, err = self.run(*claim, *apply, now=now, **ids)
            assert code == 1 and "DRY-RUN" not in out and "result" not in out
            said.append(err.removeprefix("ERROR: ").removesuffix("\n"))
        assert said[0] == said[1] and self.credits() == credits
        return said[0]

    def refuses(self, *claim: str, now: datetime | None = None) -> str:
        """Why --apply is refused, which a dry run says too. Neither gives anything."""
        credits = self.credits()
        code, out, err = self.run(*claim, now=now)
        why = out.partition("DRY-RUN: nothing given back; --apply would be refused: ")[2]
        assert (code, err) == (0, "") and why
        code, out, err = self.run(*claim, "--apply", now=now)
        assert (code, err) == (1, f"ERROR: --apply refused: {why}") and "result" not in out
        assert self.credits() == credits
        return why.removesuffix("\n")

    def grant_id(self, number: int) -> str:
        return f"sealed_batch_compensation:{self.workspace_id}:{BATCH}:{number}"

    def given_back(self) -> list[int]:
        """What the tool's grants gave. They are numbered from 1, without a gap."""
        rows = self.database.typed["tr_trust_event"].values()
        ids = {row["event_id"] for row in rows if row["event_id"].startswith("sealed_batch_")}
        in_order = [self.grant_id(number) for number in range(1, len(ids) + 1)]
        assert ids == set(in_order)
        return [int(self.row(event_id)["credited_micro"]) for event_id in in_order]

    def credits(self) -> int:
        summary = live_credit_summary(self.workspace_id, store=self.store)
        assert summary is not None and summary["total_usage"] == 0
        return summary["total_credits"]

    def shown(self, *grants: int, release: str = "$1.25", charged: int = CHARGED) -> str:
        """What a command shows of the order, before what the claim is."""
        before = [f"grant {at}: gave back {money(gave)}" for at, gave in enumerate(grants, 1)]
        return "\n".join(
            [
                "owner: owner",
                f"order: {ORDER} of the book {BOOK}",
                f"grants of this job in this workspace before: {len(grants)}",
                *before,
                f"hold: $5.00 at {self.row(HOLD_ID)['created_at']:%Y-%m-%dT%H:%M:%SZ}",
                f"release: {release}",
                f"charged: {money(charged)}",
                f"left of the charge: {money(charged - sum(grants))}\n",
            ]
        )


@pytest.fixture(autouse=True)
def no_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a store the command opens the ledger that the environment names, which is
    production's when it names none. Here it fails instead."""
    monkeypatch.setattr(compensation, "create_store", None)


@pytest.fixture
def order(capsys: pytest.CaptureFixture[str]) -> PoolOrder:
    return PoolOrder(capsys)


@pytest.fixture
def waiting(capsys: pytest.CaptureFixture[str]) -> PoolOrder:
    """An order without a release."""
    return PoolOrder(capsys, released=None)


def usd(microdollars: int) -> str:
    """As an amount is given on the command line."""
    return f"{microdollars // 1_000_000}.{microdollars % 1_000_000:06d}"


def had(grants: int) -> str:
    """Why a command that knows of fewer grants is refused."""
    return (
        f"the job had {grants} grant{'' if grants == 1 else 's'} in this workspace before; what is "
        f"still owed goes back as an agreed amount, with --after {grants}"
    )


# What the order was charged, and when it is final.


@pytest.mark.parametrize(
    ("claim", "said"),
    [
        (
            ["--agreed-amount", "0.25"],
            "agreed: $0.25; for which items stands in the claim's record, not in the ledger",
        ),
        (["--whole-order"], "whole order: $3.75"),
    ],
    ids=["agreed", "whole"],
)
def test_a_dry_run_shows_the_order_and_writes_nothing(
    claim: list[str], said: str, order: PoolOrder
) -> None:
    commits: list[object] = []
    with order.database.observe_commits(commits.append):
        code, out, err = order.run(*claim)
    assert (code, err, commits) == (0, "", [])
    assert out == (
        f"workspace: {order.workspace_id} (pool)\nbatch: {BATCH}\n"
        "before: available=$46.25 credits=$46.25 usage=$0.00 reserved=$0.00\n"
        f"{order.shown()}{said}\n"
        "DRY-RUN: nothing given back; pass --apply after reviewing the output\n"
    )


class Book:
    """One order in the exchange's book, as far as the ledger's worker looks at it. The
    order's states are the book's own (trusted_router/token_auction/lifecycle.py)."""

    def __init__(self, owner: str, requests: int) -> None:
        self.rows: list[LedgerInstruction] = []
        self.grants: dict[str, Grant] = {}
        self.order: Order = _pure_order(
            order_id=ORDER,
            owner=owner,
            hold_microdollars=HELD,
            state=OrderState.received(requests),
        )
        self.write(OutboxKind.HOLD, HELD)

    def write(self, kind: OutboxKind, amount: int, **of_a_charge: Any) -> None:
        number = len(self.rows) + 1
        row = _pure_instr(number, kind, order_id=ORDER, amount_microdollars=amount, **of_a_charge)
        self.rows.append(row)

    def move(self, state: OrderState, charge: int = 0) -> None:
        """The book writes the release when the order becomes final."""
        charged = self.order.charged_microdollars + charge
        self.order = replace(self.order, state=state, charged_microdollars=charged)
        if state.is_final:
            self.write(OutboxKind.RELEASE, HELD - charged)

    def match(self) -> None:
        self.move(self.order.state.filled(1))

    def settle(self, charge: int) -> None:
        grant_id = f"grant-{len(self.rows)}"
        self.grants[grant_id] = _pure_grant(
            grant_id=grant_id,
            order_id=ORDER,
            buyer=self.order.owner,
            charged_microdollars=charge,
        )
        self.write(OutboxKind.CHARGE, charge, grant_id=grant_id, fee_microdollars=charge)
        self.move(self.order.state.delivered(1), charge)

    # What the worker calls (trusted_router/token_auction/ledger.py: AuctionOutboxBook).

    def book_id(self) -> str:
        return BOOK

    def pending_ledger_instructions(
        self, *, limit: int = 100, order_id: str | None = None, after_outbox_id: int = 0
    ) -> tuple[LedgerInstruction, ...]:
        return tuple(row for row in self.rows if row.applied_at is None)[:limit]

    def get_order(self, order_id: str) -> Order | None:
        return self.order

    def get_grant(self, grant_id: str) -> Grant | None:
        return self.grants.get(grant_id)

    def list_order_outbox(self, order_id: str) -> tuple[LedgerInstruction, ...]:
        return tuple(self.rows)

    def record_hold_result(self, order_id: str, *, refused: bool = False) -> Order:
        assert not refused
        self.mark_ledger_instruction_applied(1)
        self.move(self.order.state.funded())
        return self.order

    def mark_ledger_instruction_applied(self, outbox_id: int) -> LedgerInstruction:
        row = replace(self.rows[outbox_id - 1], applied_at=self.order.created_at)
        self.rows[outbox_id - 1] = row
        return row


@pytest.mark.parametrize(
    ("ends", "charges"),
    [
        ("expired", []),
        *(
            (ends, charges)
            for ends in ("filled", "expired", "canceled with work running")
            for charges in ([1], [1_000_000, 2_750_000], [HELD - 1], [HELD], [1, 1, HELD - 2])
        ),
    ],
)
def test_what_the_ledger_s_worker_charged_goes_back_once_the_order_is_final(
    ends: str, charges: list[int], capsys: pytest.CaptureFixture[str]
) -> None:
    """The exchange's own worker applies the order's hold, charges and release, as the
    book writes them. The tool is asked after every step."""
    order = PoolOrder(capsys, held=0, released=None)
    credits = order.credits()
    book = Book(order.workspace_id, requests=len(charges) + (ends != "filled"))
    worker = AuctionLedgerWorker(book, StoreAuctionLedger(order.store))

    def apply_and_wait() -> None:
        assert worker.apply(ORDER).failed == 0
        assert order.stops("--whole-order") == WAITS

    apply_and_wait()  # held
    for _charge in charges:
        book.match()
    if ends == "canceled with work running":
        book.move(book.order.state.canceled())
    for charge in charges[:-1]:
        book.settle(charge)
        apply_and_wait()
    if charges:
        book.settle(charges[-1])
    if ends == "expired":
        book.move(book.order.state.expired())
    assert book.order.state.is_final and book.rows[-1].kind is OutboxKind.RELEASE

    assert worker.apply(ORDER).failed == 0
    if not charges:
        assert order.refuses("--whole-order") == NOTHING_LEFT
    elif sum(charges) < HELD:
        order.gives("--whole-order")
    else:  # nothing was left to release, and only the book shows it
        assert order.stops("--whole-order") == WAITS
        order.gives("--whole-order", "--nothing-was-released")
    assert order.given_back() == ([sum(charges)] if charges else [])
    assert order.credits() == credits


@CLAIMS
def test_a_claim_waits_for_the_release(claim: list[str], amount: int, waiting: PoolOrder) -> None:
    assert waiting.stops(*claim) == WAITS
    # It shows what is written down when a claim comes in.
    assert waiting.run(*claim)[1].endswith(waiting.shown().partition("release: ")[0])
    waiting.release(RELEASED)
    waiting.gives(*claim)
    assert waiting.given_back() == [amount]


def test_nothing_was_released_is_said_only_without_a_release(
    waiting: PoolOrder, order: PoolOrder
) -> None:
    out = waiting.gives("--whole-order", "--nothing-was-released")
    assert waiting.shown(release="none (--nothing-was-released)", charged=HELD) in out
    assert waiting.given_back() == [HELD]
    why = "--nothing-was-released is wrong: the ledger released $1.25"
    assert order.stops("--whole-order", "--nothing-was-released") == why


# The ledger's rows.


@pytest.mark.parametrize(
    ("wrong", "key"),
    [
        ("workspace", HOLD_ID),
        ("book", hold_event_id(OTHER_BOOK, ORDER)),
        ("batch", hold_event_id(BOOK, OTHER_ORDER)),
        ("refused", hold_event_id(BOOK, OTHER_ORDER)),
    ],
)
def test_an_order_without_a_hold_is_an_error(wrong: str, key: str, order: PoolOrder) -> None:
    ids = {"batch_id": OTHER_BATCH}
    if wrong == "workspace":  # the same owner's, and it has credits too
        ids = {"workspace_id": order.funded_workspace()}
    elif wrong == "book":
        ids = {"book_id": OTHER_BOOK}
    elif wrong == "refused":  # the workspace had less than the order needed
        assert order.hold(1_000_000_000, OTHER_ORDER) is HoldOutcome.REFUSED
    assert order.stops("--whole-order", "--nothing-was-released", **ids) == (
        f"the ledger has no {key} in this workspace: the workspace, the batch or the book id is "
        "wrong, nothing was held for the order yet, or the hold was deleted after 400 days. For a "
        "claim that came before that, --recorded-hold is the hold as the claim's record has it"
    )


RECORDED = ["--recorded-hold", "5.00@2026-12-24T10:15:00Z"]
OLD_ENOUGH = datetime(2026, 12, 24, 10, 15, tzinfo=UTC) + timedelta(days=400)
TOO_YOUNG = OLD_ENOUGH - timedelta(seconds=1)


def test_a_claim_is_settled_after_its_hold_was_deleted(waiting: PoolOrder) -> None:
    waiting.delete_the_hold()
    assert waiting.stops("--whole-order", *RECORDED, now=OLD_ENOUGH) == WAITS
    waiting.release(RELEASED)
    out = waiting.gives("--agreed-amount", "1", *RECORDED, now=OLD_ENOUGH)
    assert "\nhold: $5.00 at 2026-12-24T10:15:00Z\nrelease: $1.25\ncharged: $3.75\n" in out
    # The grants before and the limit hold as ever.
    assert waiting.refuses("--whole-order", *RECORDED, now=OLD_ENOUGH) == had(1)
    # By the machine's own clock this one is old enough.
    recorded = ["--recorded-hold", "5.00@2020-01-01T00:00:00Z"]
    waiting.gives("--whole-order", *recorded, "--after", "1")
    assert waiting.given_back() == [1_000_000, CHARGED - 1_000_000]


@pytest.mark.parametrize(
    ("deleted", "now", "why"),
    [
        (False, OLD_ENOUGH, "the ledger has the hold, which is used"),
        (False, TOO_YOUNG, "the ledger has the hold, which is used"),
        (
            True,
            TOO_YOUNG,
            "that hold would still be there, so the workspace, the batch or the book id is wrong",
        ),
    ],
)
def test_a_recorded_hold_is_taken_only_for_a_deleted_one(
    deleted: bool, now: datetime, why: str, order: PoolOrder
) -> None:
    if deleted:
        order.delete_the_hold()
    said = f"--recorded-hold is wrong: {why}"
    assert order.stops("--whole-order", *RECORDED, now=now) == said


def test_the_ledger_keeps_a_hold_for_as_long_as_its_migration_says() -> None:
    migration = (ROOT / "scripts/deploy/migrate_money_primitives.sh").read_text()
    movements = migration.partition("CREATE TABLE tr_credit_movement")[2].partition('"\nfi')[0]
    assert f"(OLDER_THAN(created_at, INTERVAL {compensation.HOLDS_KEPT.days} DAY))" in movements


NOT_A_CREDIT: list[dict[str, Any]] = [
    {"kind": "payment"},
    {"provider": "stripe"},
    {"credited_micro": None},
    {"amount_micro": None},
    {"credited_micro": None, "amount_micro": None},
    {"credited_micro": 0, "amount_micro": 0},
    {"credited_micro": -1, "amount_micro": -1},
    {"credited_micro": 1_000},
]


@pytest.mark.parametrize(
    ("row", "change"),
    [
        *(("hold", {"amount_microdollars": amount}) for amount in (None, 0, HELD)),
        ("hold", {"kind": "user_transfer_out"}),
        *(("release", change) for change in NOT_A_CREDIT),
        ("release", {"provider": "operator"}),
        ("release", {"credited_micro": HELD + 1, "amount_micro": HELD + 1}),
        *(("grant", change) for change in NOT_A_CREDIT),
        ("grant", {"provider": "system"}),
    ],
)
def test_a_row_that_is_not_what_it_should_be_stops_the_command(
    row: str, change: dict[str, Any], order: PoolOrder
) -> None:
    order.gives("--agreed-amount", "1")
    key = {"hold": HOLD_ID, "release": RELEASE_ID, "grant": order.grant_id(1)}[row]
    order.row(key).update(change)
    for claim in (["--agreed-amount", "0.000001"], ["--whole-order"]):
        said = order.stops(*claim, "--after", "1")
        assert said.startswith(f"the ledger's row {key} is not what it should be (")


def test_every_row_is_read_by_its_complete_primary_key(order: PoolOrder) -> None:
    order.gives("--agreed-amount", "1")
    order.database.snapshot_sql.clear()
    order.database.snapshot_sql_params.clear()
    assert order.run("--whole-order", "--after", "1")[0] == 0

    read = zip(order.database.snapshot_sql, order.database.snapshot_sql_params, strict=True)
    credit = "tr_trust_event WHERE workspace_id=@workspace_id AND event_id=@event_id"
    movement = "tr_credit_movement WHERE account_id=@account_id AND movement_id=@movement_id"
    assert [
        (sql.partition(" FROM ")[2], *params.values())
        for sql, params in read
        if "tr_trust_event" in sql or "tr_credit_movement" in sql
    ] == [
        (credit, order.workspace_id, order.grant_id(1)),
        (credit, order.workspace_id, order.grant_id(2)),
        (movement, order.workspace_id, HOLD_ID),
        (credit, order.workspace_id, RELEASE_ID),
    ]


def test_a_workspace_s_record_with_another_one_s_id_stops_the_command(order: PoolOrder) -> None:
    other = order.funded_workspace()
    record = order.database.rows[("workspace", other)]
    record.body = record.body.replace(other, order.workspace_id)
    said = f"this workspace's record has the id of another one, {order.workspace_id}"
    assert order.stops("--whole-order", workspace_id=other) == said


# One command makes one grant, and all of them together stay within the charge.


def test_all_grants_of_an_order_together_are_at_most_its_charge(order: PoolOrder) -> None:
    credits = order.credits()
    grants: list[int] = []
    for claim, amount in (
        (["--agreed-amount", "0.000001"], 1),
        (["--agreed-amount", "1"], 1_000_000),
        (["--whole-order"], CHARGED - 1_000_001),
    ):
        after = ["--after", str(len(grants))]
        left = CHARGED - sum(grants)
        why = f"only {money(left)} is left of what the order was charged"
        assert order.refuses("--agreed-amount", usd(left + 1), *after) == why

        out = order.gives(*claim, *after)
        assert order.shown(*grants) in out
        grants.append(amount)
        made = order.grant_id(len(grants))
        assert out.endswith(f"\nresult: gave back {money(amount)} in one grant, {made}\n")
        assert order.given_back() == grants and order.credits() == credits + sum(grants)
        # An operator's grant and no payment: other gates go by what the owner paid.
        assert (order.row(made)["kind"], order.row(made)["provider"]) == ("grant", "operator")
    assert order.store.get_lifetime_topup_microdollars("owner") == 0
    for claim in (["--whole-order"], ["--agreed-amount", "0.000001"]):
        assert order.refuses(*claim, "--after", "3") == NOTHING_LEFT


@pytest.mark.parametrize(
    ("made", "known", "why"),
    [
        (0, 1, "the job had 0 grants in this workspace before, not 1"),
        (1, 2, "the job had 1 grant in this workspace before, not 2"),
        (2, 1, had(2)),
    ],
)
def test_a_command_knows_of_every_grant_before(
    made: int, known: int, why: str, order: PoolOrder
) -> None:
    for number in range(made):
        order.gives("--agreed-amount", "1", "--after", str(number))
    for claim in (["--agreed-amount", "1"], ["--whole-order"]):
        assert order.refuses(*claim, "--after", str(known)) == why


@CLAIMS
def test_a_grant_by_somebody_else_after_the_dry_run_is_a_refusal(
    claim: list[str], amount: int, order: PoolOrder
) -> None:
    assert "pass --apply after reviewing the output" in order.run(*claim)[1]
    order.gives("--agreed-amount", "1")
    code, out, err = order.run(*claim, "--apply")
    assert (code, err) == (1, f"ERROR: --apply refused: {had(1)}\n")
    assert order.shown(1_000_000) in out
    assert order.given_back() == [1_000_000]


def at_the_credit(
    monkeypatch: pytest.MonkeyPatch, happens: Callable[[], object], *, after: bool = False
) -> None:
    """This happens once, right before the next credit is written, or right after it."""
    credit = SpannerStore.credit_workspace_typed_direct

    def written(*args: Any, **kwargs: Any) -> bool:
        monkeypatch.setattr(SpannerStore, "credit_workspace_typed_direct", credit)
        if not after:
            happens()
        granted = credit(*args, **kwargs)
        if after:
            happens()
        return granted

    monkeypatch.setattr(SpannerStore, "credit_workspace_typed_direct", written)


@pytest.mark.parametrize("other", [CHARGED, 1_000_000, None], ids=["all", "some", "whole"])
@CLAIMS
def test_of_two_commands_at_the_same_time_one_makes_its_grant(
    claim: list[str],
    amount: int,
    other: int | None,
    order: PoolOrder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both have read the ledger when the other one writes first."""
    first = ["--whole-order"] if other is None else ["--agreed-amount", usd(other)]
    at_the_credit(monkeypatch, lambda: order.gives(*first))
    code, out, err = order.run(*claim, "--apply")
    gave = CHARGED if other is None else other
    assert code == 1 and "result" not in out
    assert err == (
        f"ERROR: nothing given back: the ledger holds {order.grant_id(1)} already, from another "
        f"run, which gave back {money(gave)}\n"
    )
    assert order.given_back() == [gave]


@pytest.mark.parametrize("after", [False, True], ids=["before the credit", "after it"])
@CLAIMS
def test_a_command_that_was_cut_off_is_run_again(
    claim: list[str],
    amount: int,
    after: bool,
    order: PoolOrder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credits = order.credits()

    def cut_off() -> None:
        raise KeyboardInterrupt

    at_the_credit(monkeypatch, cut_off, after=after)
    with pytest.raises(KeyboardInterrupt):
        order.run(*claim, "--apply")
    assert "result" not in order.capsys.readouterr().out
    assert order.given_back() == ([amount] if after else [])
    if after:
        assert order.refuses(*claim) == had(1)
        assert f"\ngrant 1: gave back {money(amount)}\n" in order.run(*claim)[1]
    else:
        order.gives(*claim)
    assert order.given_back() == [amount] and order.credits() == credits + amount


# The command line.

WHOLE = ["--book-id", BOOK, "--whole-order"]
NOT_EXACT = "must be USD in whole microdollars, as in 0.25"


@pytest.mark.parametrize(
    ("options", "said"),
    [
        (["--whole-order"], "the following arguments are required: --book-id"),
        *(
            (["--whole-order", "--book-id", book], "--book-id: must be 12 lowercase hex digits")
            for book in ("0123456789ag", BOOK.upper(), BOOK + "0", BOOK[1:])
        ),
        (["--book-id", BOOK], "one of the arguments --agreed-amount --whole-order is required"),
        ([*WHOLE, "--agreed-amount", "1"], "not allowed with argument --whole-order"),
        *(
            (["--book-id", BOOK, "--agreed-amount", amount], f"--agreed-amount: {NOT_EXACT}")
            for amount in ("0.0000005", "1.0000001", "1e-7", "-1", "$1", "1,000", "nan", "")
        ),
        (["--book-id", BOOK, "--agreed-amount", "0.0"], "--agreed-amount: must be above zero"),
        ([*WHOLE, "--after", "-1"], "--after: must be a whole number"),
        *(
            (
                [*WHOLE, "--recorded-hold", hold],
                "--recorded-hold: must be USD@TIME, as in 5.00@2026-12-24T10:15:00Z",
            )
            for hold in ("5.00", "5.00@2026-12-24T10:15:00", "5.00@2026-13-24T10:15:00Z")
        ),
        ([*WHOLE, "--recorded-hold", "0.0000005@2026-12-24T10:15:00Z"], NOT_EXACT),
        *(
            ([*WHOLE, *managed], f"unrecognized arguments: {' '.join(managed)}")
            for managed in (["--index", "0"], ["--count", "3"], ["--key-hash", "a"], ["@claim"])
        ),
        *(
            ([*WHOLE, "--batch-id", f"batch_pool_{digits}"], "--batch-id: must be batch_pool_ and")
            for digits in ("C" * 32, "c" * 31, "c" * 33, "g" * 32, "")
        ),
    ],
)
def test_the_command_line_is_checked_before_the_ledger_is_opened(
    options: list[str], said: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as ended:
        compensation.main(["--workspace-id", "workspace", "--batch-id", BATCH, *options])
    out, err = capsys.readouterr()
    assert ended.value.code == 2 and out == "" and said in err


@pytest.mark.parametrize(
    ("argv", "shown"),
    [
        (["--batch-id", BATCH], compensation.ORDER_HELP),
        ([f"--batch-id={BATCH}"], compensation.ORDER_HELP),
        (["--batch", BATCH], compensation.ORDER_HELP),
        (["--batch-id", MANAGED_BATCH, "--batch-id", BATCH], compensation.ORDER_HELP),
        (["--batch-id", BATCH, "--batch-id", MANAGED_BATCH], compensation.__doc__),
        (["--batch-id", MANAGED_BATCH, *WHOLE, f"--key-hash={BATCH}", BATCH], compensation.__doc__),
        (["--batch-id"], compensation.__doc__),
        ([], compensation.__doc__),
    ],
)
def test_the_batch_id_alone_says_which_kind_of_job_it_is(
    argv: list[str], shown: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A managed command and its help know nothing of an order."""
    with pytest.raises(SystemExit) as ended:
        compensation.main(["--help", *argv])
    assert ended.value.code == 0 and shown in capsys.readouterr().out


def test_the_runbook_s_lines_give_the_id_of_a_sealed_batch() -> None:
    """Checked with a batch of the client library's test vectors, which the gateway's own
    code has to give the same id."""
    header = (
        "dHJ1c3RlZHJvdXRlci1zZWFsZWQtdjEvYmF0Y2gtaGVhZGVyAAAAAAgAAAAAAAAAAQAAAB54MjU1MTktaGtk"
        "Zi1zaGEyNTYtYWVzLTI1Ni1nY20AAAAgMDRmNDllM2IwYjE5N2ZlZmFmZmIyYjhmYjNlMjliMDIAAAAUL3Yx"
        "L2NoYXQvY29tcGxldGlvbnMAAAAXdHJ1c3RlZHJvdXRlci9lZmZpY2llbnQAAAAIAAAAAAAAAAMAAABAMWJl"
        "M2ExNTgyY2ZlZjJlZGNlMTc1M2FkY2JlYjI0ZjY2YjdiMmZkNzNhNTFmNzkxOWY0YzgyOTM1NGFmYzliZQAA"
        "ABDhyhAzyI2CHb/dCNlgRE0QAAAAHngyNTUxOS1oa2RmLXNoYTI1Ni1hZXMtMjU2LWdjbQAAACD6BBjeP4mH"
        "DULjjycGB1ztxZs1WGLO7SFmS1boIPDfagAAAE90cnVzdGVkcm91dGVyLXNlYWxlZC12MS9iYXRjaC1oZWFk"
        "ZXItcG9vbAAAAAADNzUlAAAAAjZoAAAABHNwb3QAAAAMY29uZmlkZW50aWFs"
    )
    enc = "Y+B0pRKq3wXz6lUPzujCb3+g3wtPVkFkC+jMnweJPW4="
    runbook = (ROOT / "docs/runbook.md").read_text()
    lines = runbook.partition("python3 - '<header>' '<enc>' <<'EOF'\n")[2].partition("EOF\n")[0]
    printed = subprocess.run(  # noqa: S603 - this Python, on the runbook's own lines
        [sys.executable, "-", header, enc], input=lines, capture_output=True, text=True, check=True
    )
    assert f"batch_pool_{printed.stdout}" == "batch_pool_c56581ca4ca820e0537edeb1b5d42ffa\n"
