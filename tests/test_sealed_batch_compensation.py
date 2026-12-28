"""scripts/sealed_batch_compensation.py against ledgers written as production writes them.

Every fixture goes through a production write path: the workspace and its keys
through the key routes, its funding through the typed ledger's grant, and each
item's authorization, settlement and refund through the internal gateway
routes, under the item's idempotency key as the gateway sends it. The Spanner
store runs on the in-process Spanner fake (tests/fakes/spanner.py), so the
tool's lookup there is the typed replay read the authorize route makes.
"""

from __future__ import annotations

import io
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from scripts import sealed_batch_compensation as compensation
from tests.fakes.spanner import make_fake_store
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.money import format_money_precise
from trusted_router.security import lookup_hash_api_key
from trusted_router.storage import configure_store
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_models import (
    AdverseTrustEvent,
    CreditProvenance,
    GatewayAuthorization,
)
from trusted_router.trust_ownership import WorkspaceOwnerLimitExceeded
from trusted_router.typed_balance import live_credit_summary
from trusted_router.types import UsageType

BATCH = "batch_" + "a" * 32
OTHER_BATCH = "batch_" + "b" * 32
OWNER = {"x-trustedrouter-user": "sealed-batch-owner"}


class Ledger:
    """One owner's workspace, its first API key, and the gateway's two calls."""

    def __init__(self, backend: str, *, paid: int = 0) -> None:
        # Production sets the record mode per deploy; the replay read must find
        # authorizations written in either.
        mode = "legacy" if backend == "spanner-entity-records" else "typed"
        self.store: Any
        self.database: Any
        self.store, self.database = make_fake_store(request_record_write_mode=mode)
        configure_store(self.store)
        self.client = TestClient(
            create_app(
                Settings(environment="test"), configure_store_arg=False, init_observability=False
            )
        )
        self.key_hash, self.lookup = self.new_key()
        if paid:
            self.store.credit_workspace_typed_direct(
                self.workspace_id,
                paid,
                "fixture-payment",
                provenance=CreditProvenance("checkout", "stripe", "pi_1", datetime.now(UTC)),
                payment_amount_microdollars=paid,
                currency="usd",
            )
        else:
            self.store.credit_workspace_typed_direct(
                self.workspace_id,
                50_000_000,
                "fixture-funding",
                provenance=CreditProvenance.system_grant(),
            )

    def new_key(self) -> tuple[str, str]:
        response = self.client.post("/v1/keys", headers=OWNER, json={"name": "batch owner"})
        assert response.status_code == 201, response.text
        created = response.json()
        self.workspace_id = str(created["data"]["workspace_id"])
        return str(created["data"]["hash"]), lookup_hash_api_key(created["key"])

    def authorize(self, lookup: str, index: int, batch_id: str = BATCH, **more: Any) -> str:
        # The gateway authorizes an item with its owner's lookup hash and the
        # item's key (enclave-go internal/batch/service.go, invokeOnce).
        response = self.client.post(
            "/v1/internal/gateway/authorize",
            json={
                "api_key_lookup_hash": lookup,
                "model": "anthropic/claude-haiku-4.5",
                "estimated_input_tokens": 100,
                "max_output_tokens": 100,
                "route_type": "chat.completions",
                "idempotency_key": f"tr-batch:{batch_id}:{index}",
                **more,
            },
        )
        assert response.status_code == 200, response.text
        return str(response.json()["data"]["authorization_id"])

    def settle(self, authorization_id: str, output_tokens: int) -> int:
        response = self.client.post(
            "/v1/internal/gateway/settle",
            json={
                "authorization_id": authorization_id,
                "actual_input_tokens": 100,
                "actual_output_tokens": output_tokens,
            },
        )
        assert response.status_code == 200, response.text
        cost = int(response.json()["data"]["cost_microdollars"])
        assert cost > 0
        return cost

    def charge(self, lookup: str, index: int, batch_id: str = BATCH, more: int = 0) -> int:
        """Authorize and settle one item; each index is charged its own amount."""
        return self.settle(self.authorize(lookup, index, batch_id), output_tokens=10 + index + more)

    def record(self, index: int) -> GatewayAuthorization:
        record = compensation.authorization_of(
            self.store, self.workspace_id, self.key_hash, BATCH, index
        )
        assert record is not None
        return record

    def refund(self, authorization_id: str) -> None:
        response = self.client.post(
            "/v1/internal/gateway/refund", json={"authorization_id": authorization_id}
        )
        assert response.status_code == 200, response.text

    def credits(self) -> int:
        summary = live_credit_summary(self.workspace_id, store=self.store)
        assert summary is not None
        return summary["total_credits"]

    def used(self) -> int:
        summary = live_credit_summary(self.workspace_id, store=self.store)
        assert summary is not None
        return summary["total_usage"]

    def topped_up(self) -> int:
        """What the owner has ever paid in, which other gates go by."""
        workspace = self.store.get_workspace(self.workspace_id)
        assert workspace is not None
        return int(self.store.get_lifetime_topup_microdollars(workspace.owner_user_id))

    def trust_rows(self) -> list[dict[str, Any]]:
        """What the ledger recorded of the workspace's grants and payments."""
        rows = self.database.typed["tr_trust_event"].values()
        return [row for row in rows if row["workspace_id"] == self.workspace_id]

    def event_id(self, number: int) -> str:
        """The ledger's name for the job's grant with this number."""
        return f"sealed_batch_compensation:{self.workspace_id}:{BATCH}:{number}"

    def given_back(self) -> dict[int, int]:
        """What each grant of the job gave the workspace, by its number."""
        made = {
            row["event_id"]: int(row["credited_micro"])
            for row in self.trust_rows()
            if row["event_id"].startswith("sealed_batch_compensation")
        }
        given = {number: made.pop(self.event_id(number)) for number in range(1, len(made) + 1)}
        assert not made
        return given

    def owed(self) -> int:
        """What is left of reversed payments that were spent before."""
        return sum(
            int(row["unrecovered_micro"] or 0)
            for row in self.trust_rows()
            if row["kind"] == "payment"
        )

    def run(
        self,
        capsys: pytest.CaptureFixture[str],
        *args: str,
        apply: bool = False,
        later: timedelta = timedelta(hours=1),
    ) -> tuple[int, str, str]:
        """The command, this long after the items were authorized."""
        code = self.command(datetime.now(UTC) + later, *args, *(["--apply"] if apply else []))
        out, err = capsys.readouterr()
        return code, out, err

    def command(self, now: datetime, *args: str) -> int:
        argv = ["--workspace-id", self.workspace_id, "--batch-id", BATCH, *args]
        return compensation.main(argv, store=self.store, now=now)


class Untouchable:
    """A store that fails the test if the tool reads or writes anything."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the store was used: {name}")


def money(microdollars: int) -> str:
    return format_money_precise(microdollars)


def usd(microdollars: int) -> str:
    """As an amount is given on the command line."""
    return f"0.{microdollars:06d}"


def earlier_grants(*given: int) -> str:
    """How many there were, and what each of them gave."""
    return f"grants of this job in this workspace before: {len(given)}\n" + "".join(
        f"grant {number}: gave back {money(amount)}\n" for number, amount in enumerate(given, 1)
    )


def items_in(out: str) -> list[str]:
    """Every line that says something of an item."""
    return [line for line in out.splitlines() if line.startswith("item ")]


def settled(costs: dict[int, int]) -> list[str]:
    return [f"item {index}: settled, took {money(cost)}" for index, cost in sorted(costs.items())]


def at_times(monkeypatch: pytest.MonkeyPatch, *made: datetime) -> None:
    """Item i was authorized at the i-th of these times."""
    item = compensation._item

    def at_its_time(index: int, authorization: GatewayAuthorization) -> compensation.Item:
        return replace(item(index, authorization), authorized_at=made[index])

    monkeypatch.setattr(compensation, "_item", at_its_time)


def at(
    ledger: Ledger, capsys: pytest.CaptureFixture[str], now: datetime, *args: str
) -> tuple[int, str, str]:
    """The command at this very time."""
    code = ledger.command(now, *args)
    out, err = capsys.readouterr()
    return code, out, err


def without_records(monkeypatch: pytest.MonkeyPatch, *indices: int) -> None:
    """The records of these items are deleted."""
    replay = SpannerStore.get_typed_authorization_by_idempotency
    gone = {f"tr-batch:{BATCH}:{index}" for index in indices}

    def kept(store: SpannerStore, workspace_id: str, key_hash: str, key: str) -> Any:
        return None if key in gone else replay(store, workspace_id, key_hash, key)

    monkeypatch.setattr(SpannerStore, "get_typed_authorization_by_idempotency", kept)


def reads_of(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The idempotency keys that are looked up from here on, in their order."""
    reads: list[str] = []
    replay = SpannerStore.get_typed_authorization_by_idempotency

    def read(store: SpannerStore, workspace_id: str, key_hash: str, key: str) -> Any:
        reads.append(key)
        return replay(store, workspace_id, key_hash, key)

    monkeypatch.setattr(SpannerStore, "get_typed_authorization_by_idempotency", read)
    return reads


def test_a_dry_run_writes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    ledger = Ledger("spanner")
    cost = ledger.charge(ledger.lookup, 0)
    before = ledger.credits()
    commits: list[Any] = []

    with ledger.database.observe_commits(commits.append):
        code, out, err = ledger.run(capsys, "--index", "0")

    assert code == 0, err
    assert commits == []
    assert items_in(out) == settled({0: cost})
    assert earlier_grants() in out
    assert f"total: {money(cost)} taken by 1 item; 0 held, 0 without an authorization" in out
    assert "DRY-RUN: nothing given back; pass --apply after reviewing the output\n" in out
    assert ledger.credits() == before
    assert ledger.given_back() == {}


@pytest.mark.parametrize("backend", ["spanner", "spanner-entity-records"])
@pytest.mark.parametrize(
    "items", [["--count", "3"], ["--index", "2", "--index", "0", "--index", "02"]]
)
def test_the_items_of_a_claim_go_back_in_one_grant(
    backend: str, items: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = Ledger(backend)
    costs = {index: ledger.charge(ledger.lookup, index) for index in range(3)}
    assert len(set(costs.values())) == 3
    if items[0] == "--index":
        costs.pop(1)
    before, paid_in = ledger.credits(), ledger.topped_up()

    code, out, err = ledger.run(capsys, *items, apply=True)

    assert code == 0, err
    assert ledger.credits() == before + sum(costs.values())
    assert ledger.topped_up() == paid_in  # money given back is no payment
    assert ledger.given_back() == {1: sum(costs.values())}
    assert items_in(out) == settled(costs)  # each item once, however often it is named
    total = money(sum(costs.values()))
    assert f"total: {total} taken by {len(costs)} items; 0 held, 0 w" in out
    assert f"result: gave back {total} in one grant, {ledger.event_id(1)}\n" in out


def test_a_job_costs_the_ledger_one_commit(capsys: pytest.CaptureFixture[str]) -> None:
    ledger = Ledger("spanner")
    for index in range(5):
        ledger.charge(ledger.lookup, index)
    commits: list[Any] = []

    with ledger.database.observe_commits(commits.append):
        code, _out, err = ledger.run(capsys, "--count", "5", apply=True)

    assert code == 0, err
    assert len(commits) == 1


@pytest.mark.parametrize("first", [["--count", "3"], ["--index", "1"]])
def test_the_charges_of_a_job_go_back_once(
    first: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = Ledger("spanner")
    costs = [ledger.charge(ledger.lookup, index) for index in range(3)]
    assert ledger.run(capsys, *first, apply=True)[0] == 0
    before, given_back = ledger.credits(), ledger.given_back()
    refused = "the job had 1 grant in this workspace before; what is still owed goes back as an " \
        "agreed amount, with --after 1\n"

    # Asked for again in either way. The command does not say what the first
    # grant was for, and what an item took can still be read.
    for again, shown in ((["--count", "3"], (0, 1, 2)), (["--index", "2"], (2,))):
        code, out, err = ledger.run(capsys, *again, apply=True)
        assert code == 1
        assert earlier_grants(given_back[1]) in out
        assert f"ERROR: --apply refused: {refused}" in err
        assert items_in(out) == [] and "result" not in out

        code, out, err = ledger.run(capsys, *again)
        assert code == 0, err
        assert f"DRY-RUN: nothing given back; --apply would be refused: {refused}" in out
        assert items_in(out) == settled({index: costs[index] for index in shown})
    assert ledger.credits() == before and ledger.given_back() == given_back


def test_what_a_claim_left_out_goes_back_as_an_agreed_amount(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The claim named item 0 and left out item 1.
    ledger = Ledger("spanner")
    costs = {index: ledger.charge(ledger.lookup, index) for index in range(2)}
    before, paid_in = ledger.credits(), ledger.topped_up()
    assert ledger.run(capsys, "--index", "0", apply=True)[0] == 0
    code, out, err = ledger.run(capsys, "--index", "1")
    assert code == 0 and items_in(out) == settled({1: costs[1]}), err
    left_out = ["--agreed-amount", usd(costs[1]), "--after", "1"]

    commits: list[Any] = []
    with ledger.database.observe_commits(commits.append):
        code, out, err = ledger.run(capsys, *left_out)
    assert code == 0, err
    assert earlier_grants(costs[0]) in out
    assert f"agreed: {money(costs[1])}, checked against no item" in out
    assert "refused" not in out and commits == []

    code, out, err = ledger.run(capsys, *left_out, apply=True)
    assert code == 0, err
    assert f"result: gave back {money(costs[1])} in one grant, {ledger.event_id(2)}\n" in out
    assert ledger.given_back() == {1: costs[0], 2: costs[1]}
    assert ledger.credits() == before + sum(costs.values())
    assert ledger.topped_up() == paid_in

    # The same command makes no third one.
    code, out, err = ledger.run(capsys, *left_out, apply=True)
    assert code == 1 and "result" not in out
    assert earlier_grants(costs[0], costs[1]) in out
    assert "--apply refused: the job had 2 grants in this workspace before; " in err
    assert ledger.credits() == before + sum(costs.values())


@pytest.mark.parametrize(
    ("made", "after", "refused"),
    [
        (0, 1, ", not 1"),
        (1, 0, "; what is still owed goes back as an agreed amount, with --after 1"),
        (1, 2, ", not 2"),
        (2, 0, "; what is still owed goes back as an agreed amount, with --after 2"),
        (2, 1, "; what is still owed goes back as an agreed amount, with --after 2"),
        (3, 2, "; what is still owed goes back as an agreed amount, with --after 3"),
    ],
)
def test_a_grant_is_the_one_after_as_many_as_the_command_says(
    made: int, after: int, refused: str, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = Ledger("spanner")
    ledger.charge(ledger.lookup, 0)
    for earlier in range(made):
        code, _out, err = ledger.run(
            capsys, "--agreed-amount", usd(earlier + 1), "--after", str(earlier), apply=True
        )
        assert code == 0, err
    given_back = {number: number for number in range(1, made + 1)}
    assert ledger.given_back() == given_back
    command = ["--agreed-amount", usd(9), "--after", str(after)]
    grants = "1 grant" if made == 1 else f"{made} grants"
    refused = f"the job had {grants} in this workspace before{refused}\n"

    code, out, err = ledger.run(capsys, *command, apply=True)
    assert code == 1 and earlier_grants(*given_back) in out and "result" not in out
    assert f"ERROR: --apply refused: {refused}" in err

    code, out, err = ledger.run(capsys, *command)
    assert code == 0 and f"DRY-RUN: nothing given back; --apply would be refused: {refused}" in out, err
    assert "pass --apply" not in out, "what would be refused is not asked for"
    assert ledger.given_back() == given_back


CHARGES_OF_BOTH, AN_AMOUNT = ["--count", "2"], ["--agreed-amount", usd(300)]


@pytest.mark.parametrize(
    ("earlier", "one", "another"),
    [
        (0, CHARGES_OF_BOTH, AN_AMOUNT),
        (0, AN_AMOUNT, CHARGES_OF_BOTH),
        (0, CHARGES_OF_BOTH, CHARGES_OF_BOTH),
        (1, [*AN_AMOUNT, "--after", "1"], [*AN_AMOUNT, "--after", "1"]),
    ],
    ids=["charges-then-amount", "amount-then-charges", "charges-twice", "amounts-after-a-grant"],
)
def test_of_two_commands_at_once_one_makes_the_grant(
    earlier: int,
    one: list[str],
    another: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two people work on one request. The other's whole command runs between
    # this one's last read and its write: the ledger decides, not the read.
    ledger = Ledger("spanner")
    both = sum(ledger.charge(ledger.lookup, index) for index in range(2))
    assert both > 300
    now = datetime.now(UTC) + timedelta(hours=1)
    if earlier:
        assert ledger.command(now, "--agreed-amount", usd(7), "--apply") == 0
    before = ledger.credits()
    grant, others = SpannerStore.credit_workspace_typed_direct, iter([another])

    def another_first(store: SpannerStore, *args: Any, **kwargs: Any) -> bool:
        for command in others:  # once: this is the other's way to the ledger too
            assert ledger.command(now, *command, "--apply") == 0
        return grant(store, *args, **kwargs)

    monkeypatch.setattr(SpannerStore, "credit_workspace_typed_direct", another_first)
    code, out, err = ledger.run(capsys, *one, apply=True)

    assert code == 1 and out.count("result: ") == earlier + 1
    taken = ledger.event_id(earlier + 1)
    given = both if another == CHARGES_OF_BOTH else 300
    assert (
        f"ERROR: nothing given back: the ledger holds {taken} already, from another run, "
        f"which gave back {money(given)}\n"
    ) in err
    assert ledger.given_back() == ({1: 7, 2: given} if earlier else {1: given})
    assert ledger.credits() == before + given


@pytest.mark.parametrize("made", [True, False])
def test_a_run_that_was_cut_off_is_run_again(
    made: bool, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The connection broke as the grant was written: before, or after.
    ledger = Ledger("spanner")
    cost = ledger.charge(ledger.lookup, 0)
    before = ledger.credits()
    grant = SpannerStore.credit_workspace_typed_direct

    def cut_off(store: SpannerStore, *args: Any, **kwargs: Any) -> bool:
        if made:
            assert grant(store, *args, **kwargs)
        raise ConnectionError

    with monkeypatch.context() as broken:
        broken.setattr(SpannerStore, "credit_workspace_typed_direct", cut_off)
        with pytest.raises(ConnectionError):
            ledger.run(capsys, "--index", "0", apply=True)
    assert "result" not in capsys.readouterr().out

    code, out, err = ledger.run(capsys, "--index", "0", apply=True)

    # The same command makes the grant, or it shows what the grant gave.
    assert code == (1 if made else 0), err
    assert earlier_grants(*([cost] if made else [])) in out
    assert ("result: gave back" in out) is not made
    assert ledger.given_back() == {1: cost}
    assert ledger.credits() == before + cost


def test_a_charge_that_settles_after_a_grant_goes_back_in_another(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # An amount was agreed while one of the job's items was held.
    ledger = Ledger("spanner")
    charged = ledger.charge(ledger.lookup, 0)
    held = ledger.authorize(ledger.lookup, 1)
    before = ledger.credits()
    code, _out, err = ledger.run(capsys, "--agreed-amount", usd(charged), apply=True)
    assert code == 0, err
    later = ledger.settle(held, output_tokens=11)

    code, out, err = ledger.run(capsys, "--count", "2")
    assert code == 0 and items_in(out) == settled({0: charged, 1: later}), err
    code, _out, err = ledger.run(
        capsys, "--agreed-amount", usd(later), "--after", "1", apply=True
    )
    assert code == 0, err
    assert ledger.given_back() == {1: charged, 2: later}
    assert ledger.credits() == before + charged + later


def test_an_agreed_amount_needs_no_record(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = Ledger("spanner")
    costs = [ledger.charge(ledger.lookup, index) for index in range(2)]
    before = ledger.credits()
    with monkeypatch.context() as deleted:
        without_records(deleted, 0, 1)
        assert ledger.run(capsys, "--count", "2")[0] == 1
        code, out, err = ledger.run(capsys, "--agreed-amount", usd(costs[0]), apply=True)
    assert code == 0, err
    assert earlier_grants() in out
    assert ledger.given_back() == {1: costs[0]}
    assert ledger.credits() == before + costs[0]

    # It is a grant of the job as any other: the charges do not go back beside
    # it, though their records can be read after all.
    code, _out, err = ledger.run(capsys, "--count", "2", apply=True)
    assert code == 1 and "--apply refused: the job had 1 grant in this workspace before; " in err
    assert ledger.given_back() == {1: costs[0]}


def test_an_agreed_amount_above_all_that_was_ever_used_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = Ledger("spanner")
    used = sum(ledger.charge(ledger.lookup, index) for index in range(2))
    assert ledger.used() == used
    refused = "that is more than the usage that is booked to the workspace"

    code, _out, err = ledger.run(capsys, "--agreed-amount", usd(used + 1), apply=True)
    assert code == 1 and f"--apply refused: {refused}" in err
    code, out, _err = ledger.run(capsys, "--agreed-amount", usd(used + 1))
    assert code == 0 and f"DRY-RUN: nothing given back; --apply would be refused: {refused}" in out
    assert ledger.given_back() == {}

    code, _out, err = ledger.run(capsys, "--agreed-amount", usd(used), apply=True)
    assert code == 0, err
    assert ledger.given_back() == {1: used}


def test_a_long_list_of_items_is_read_from_a_file(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Every answer of the largest batch but one is an error: far more than a
    # command line takes.
    ledger = Ledger("spanner")
    costs = {index: ledger.charge(ledger.lookup, index) for index in (0, 1, 49_999)}
    records = {f"tr-batch:{BATCH}:{index}": ledger.record(index) for index in costs}
    claimed = [index for index in range(50_000) if index != 1]
    file = tmp_path / "claim"
    file.write_text("".join(f"--index={index}\n" for index in claimed))
    asked: list[str] = []

    def from_memory(_store: Any, _workspace: str, _key_hash: str, key: str) -> Any:
        asked.append(key)
        return records.get(key, records[f"tr-batch:{BATCH}:0"])

    monkeypatch.setattr(SpannerStore, "get_typed_authorization_by_idempotency", from_memory)
    code, out, err = ledger.run(capsys, f"@{file}", "--key-hash", ledger.key_hash, apply=True)

    assert code == 0, err
    assert asked == [f"tr-batch:{BATCH}:{index}" for index in claimed]
    total = 49_998 * costs[0] + costs[49_999]
    assert f"result: gave back {money(total)} in one grant" in out
    assert ledger.given_back() == {1: total}


def test_an_earlier_grant_is_said_before_the_owners_key_is_looked_for(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = Ledger("spanner")
    cost = ledger.charge(ledger.lookup, 0)
    assert ledger.run(capsys, "--index", "0", apply=True)[0] == 0
    without_records(monkeypatch, 0)

    code, out, err = ledger.run(capsys, "--index", "0")

    assert code == 1
    assert earlier_grants(cost) in out
    assert "no key of the workspace has an authorization for these items" in err


def test_a_grant_that_went_to_another_workspace_does_not_count(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # An amount was agreed for this job and given to the wrong workspace.
    ledger = Ledger("spanner")
    cost = ledger.charge(ledger.lookup, 0)
    paying, before = ledger.workspace_id, ledger.credits()
    wrong = ledger.store.create_workspace("another-owner", "another").id
    ledger.store.credit_workspace_typed_direct(
        wrong, 1_000, "fixture-other", provenance=CreditProvenance.system_grant()
    )
    ledger.workspace_id = wrong
    code, _out, err = ledger.run(capsys, "--agreed-amount", usd(cost), apply=True)
    assert code == 1 and "more than the usage that is booked" in err  # it has used nothing
    now = datetime.now(UTC)
    assert ledger.store.credit_workspace_typed_direct(
        wrong, cost, ledger.event_id(1), provenance=CreditProvenance("grant", "operator", None, now)
    )
    assert ledger.given_back() == {1: cost}

    ledger.workspace_id = paying
    code, out, err = ledger.run(capsys, "--index", "0", apply=True)

    assert code == 0, err
    assert earlier_grants() in out  # none in this workspace
    assert ledger.given_back() == {1: cost}
    assert ledger.credits() == before + cost


def test_items_that_took_nothing_make_no_grant(capsys: pytest.CaptureFixture[str]) -> None:
    ledger = Ledger("spanner")
    ledger.refund(ledger.authorize(ledger.lookup, 0))
    commits: list[Any] = []

    with ledger.database.observe_commits(commits.append):
        code, out, err = ledger.run(capsys, "--index", "0", apply=True)

    assert code == 0, err
    assert items_in(out) == settled({0: 0})
    assert "result: nothing to give back, these items took nothing from credits" in out
    assert commits == [] and ledger.given_back() == {}


def test_a_whole_job_waits_until_nothing_was_authorized_for_an_hour(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = Ledger("spanner")
    costs = [ledger.charge(ledger.lookup, index) for index in range(3)]
    begun = datetime(2026, 5, 1, 12, 0, 0, 250_000, tzinfo=UTC)
    last = begun + timedelta(minutes=30)  # and not the last item's
    at_times(monkeypatch, begun, last, begun + timedelta(minutes=5))
    commits: list[Any] = []
    early = last + timedelta(hours=1) - timedelta(microseconds=1)
    refused = "an item was authorized at 2026-05-01T12:30:00Z, and the job may still run; run " \
        "again from 2026-05-01T13:30:01Z"
    with ledger.database.observe_commits(commits.append):
        code, _out, err = at(ledger, capsys, early, "--count", "3", "--apply")
    assert code == 1 and commits == []
    assert f"--apply refused: {refused}" in err

    code, out, err = at(ledger, capsys, early, "--count", "3")
    assert code == 0, err
    assert f"DRY-RUN: nothing given back; --apply would be refused: {refused}" in out

    # The owner read these items' answers, so their job is finished.
    code, out, err = at(ledger, capsys, early, "--index", "1")
    assert code == 0 and "refused" not in out, err

    code, out, err = at(ledger, capsys, last + timedelta(hours=1), "--count", "3", "--apply")
    assert code == 0, err
    assert f"result: gave back {money(sum(costs))} in one grant" in out


def test_a_count_that_is_too_low_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    # The nearest and the furthest of the 20 items that are looked for.
    for further in (1, 20):
        ledger = Ledger("spanner")
        costs = [ledger.charge(ledger.lookup, index) for index in (0, further)]

        code, _out, err = ledger.run(capsys, "--count", "1", apply=True)

        assert code == 1
        assert f"item {further} has an authorization too: the job has more items" in err
        assert ledger.given_back() == {}

    # The largest batch is a safe count for a job whose size is not known.
    code, out, err = ledger.run(capsys, "--count", "30", apply=True)
    assert code == 0, err
    assert f"total: {money(sum(costs))} taken by 2 items; 0 held, 28 without an auth" in out
    assert f"result: gave back {money(sum(costs))} in one grant" in out


def test_no_item_after_the_largest_batch_is_looked_for(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = Ledger("spanner")
    ledger.charge(ledger.lookup, 0)
    monkeypatch.setattr(compensation, "MAX_BATCH_REQUESTS", 30)
    reads = reads_of(monkeypatch)

    code, _out, err = ledger.run(capsys, "--count", "25", "--key-hash", ledger.key_hash)

    assert code == 0, err
    assert reads == [f"tr-batch:{BATCH}:{index}" for index in range(30)]


def test_an_item_held_but_not_settled_blocks_apply(capsys: pytest.CaptureFixture[str]) -> None:
    ledger = Ledger("spanner")
    cost = ledger.charge(ledger.lookup, 0)
    ledger.authorize(ledger.lookup, 1)
    commits: list[Any] = []

    for items in (["--count", "2"], ["--index", "0", "--index", "1"]):
        with ledger.database.observe_commits(commits.append):
            code, out, err = ledger.run(capsys, *items, apply=True)
        assert code == 1
        assert commits == []
        assert items_in(out) == [*settled({0: cost}), "item 1: held, not settled"]
        assert f"total: {money(cost)} taken by 1 item; 1 held, 0 without an authorization" in out
        assert "--apply refused: 1 item held but not settled" in err

        code, out, _err = ledger.run(capsys, *items)
        assert code == 0
        assert "DRY-RUN: nothing given back; --apply would be refused: 1 item held but not settled" in out
    assert ledger.given_back() == {}

    # It holds back the claims that name it, and no other.
    code, out, err = ledger.run(capsys, "--index", "0", apply=True)
    assert code == 0, err
    assert items_in(out) == settled({0: cost})


def test_an_item_never_authorized_has_nothing_to_give_back(
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = Ledger("spanner")
    first = ledger.charge(ledger.lookup, 0)
    last = ledger.charge(ledger.lookup, 2)
    ledger.refund(ledger.authorize(ledger.lookup, 3))
    before = ledger.credits()

    code, out, err = ledger.run(capsys, "--count", "4", apply=True)

    assert code == 0, err
    assert items_in(out) == settled({0: first, 2: last, 3: 0})
    assert f"total: {money(first + last)} taken by 3 items; 0 held, 1 without an auth" in out
    assert ledger.credits() == before + first + last


def test_a_named_item_without_an_authorization_blocks_apply(
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = Ledger("spanner")
    ledger.charge(ledger.lookup, 0)
    refused = "no authorization for item 1, 4: never charged, or the record is deleted"
    items = ["--index", "4", "--index", "0", "--index", "1"]

    code, _out, err = ledger.run(capsys, *items, apply=True)
    assert code == 1 and f"--apply refused: {refused}" in err
    assert ledger.given_back() == {}

    code, out, err = ledger.run(capsys, *items)
    assert code == 0, err
    assert f"DRY-RUN: nothing given back; --apply would be refused: {refused}" in out


def test_a_whole_job_is_refused_once_its_records_may_be_deleted(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Items 0 and 2 were authorized 20 hours apart, and item 1 never.
    ledger = Ledger("spanner")
    costs = {index: ledger.charge(ledger.lookup, index) for index in (0, 2)}
    before = ledger.credits()
    first = datetime(2026, 5, 1, tzinfo=UTC)
    last = first + timedelta(hours=20)
    at_times(monkeypatch, first, first, last)
    gap = "1 item without an authorization, and the last one that was found is of 2026-05-01: " \
        "records of this job may be deleted"

    # The later one decides: within 28 days of it no record of the job is deleted.
    code, out, err = at(ledger, capsys, last + timedelta(days=28), "--count", "3")
    assert code == 0 and "refused" not in out, err
    assert items_in(out) == settled(costs)
    code, out, err = at(
        ledger, capsys, last + timedelta(days=28, microseconds=1), "--count", "3", "--apply"
    )
    assert code == 1 and f"--apply refused: {gap}" in err

    # Two days later the first record is gone. A grant for the other would
    # stand for the whole job, and what is left is no whole job either.
    with monkeypatch.context() as deleted:
        without_records(deleted, 0)
        code, out, err = at(ledger, capsys, last + timedelta(days=30), "--count", "3", "--apply")
        assert code == 1 and items_in(out) == settled({2: costs[2]})
        assert "--apply refused: 2 items without an authorization" in err
    assert ledger.credits() == before and ledger.given_back() == {}


def test_a_job_with_a_record_of_every_item_goes_back_at_any_age(
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = Ledger("spanner")
    costs = {index: ledger.charge(ledger.lookup, index) for index in range(2)}
    before = ledger.credits()

    code, out, err = ledger.run(capsys, "--count", "2", later=timedelta(days=40), apply=True)

    assert code == 0, err
    assert items_in(out) == settled(costs)
    assert ledger.credits() == before + sum(costs.values())


def test_a_key_hash_that_none_of_the_items_has_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = Ledger("spanner")
    ledger.charge(ledger.lookup, 0)
    other_hash, _lookup = ledger.new_key()

    # Another key of the workspace, and the hash that the gateway looks keys up by.
    for wrong in (other_hash, ledger.lookup):
        code, _out, err = ledger.run(capsys, "--count", "1", "--key-hash", wrong, apply=True)
        assert code == 1
        assert "none of these items has an authorization under --key-hash" in err
        assert "the hash that the key routes give for the key" in err


def test_the_owner_key_is_found_among_the_workspace_keys_even_once_disabled(
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = Ledger("spanner")
    ledger.new_key()
    cost = ledger.charge(ledger.lookup, 0)
    disabled = ledger.client.patch(
        f"/v1/keys/{ledger.key_hash}", headers=OWNER, json={"disabled": True}
    )
    assert disabled.status_code == 200, disabled.text
    before = ledger.credits()

    code, out, err = ledger.run(capsys, "--index", "0", apply=True)

    assert code == 0, err
    assert "owner key: found among the workspace's 2 keys" in out
    assert ledger.credits() == before + cost
    assert ledger.given_back() == {1: cost}


def test_an_item_under_two_keys_is_refused_unless_the_key_is_given(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for chosen in range(2):
        ledger = Ledger("spanner")
        other_hash, other_lookup = ledger.new_key()
        costs = [ledger.charge(ledger.lookup, 1), ledger.charge(other_lookup, 1, more=100)]
        assert costs[0] < costs[1]
        before = ledger.credits()

        code, _out, err = ledger.run(capsys, "--count", "2", apply=True)

        assert code == 1
        assert "more than one of the workspace's keys has an authorization for item 1" in err
        assert ledger.credits() == before

        key_hash = [ledger.key_hash, other_hash][chosen]
        code, out, err = ledger.run(capsys, "--count", "2", "--key-hash", key_hash, apply=True)

        assert code == 0, err
        assert "taken by 1 item; 0 held, 1 without an authorization" in out
        assert ledger.credits() == before + costs[chosen]


def test_the_owner_key_is_looked_for_among_the_first_items_alone(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = Ledger("spanner")
    ledger.new_key()
    cost = ledger.charge(ledger.lookup, 20)
    reads = reads_of(monkeypatch)
    code, _out, err = ledger.run(capsys, "--count", "1000")
    assert code == 1
    assert "has an authorization for the first 20 of these items; pass --key-hash" in err
    assert reads == [f"tr-batch:{BATCH}:{index}" for index in range(20) for _key in range(2)]

    reads.clear()
    code, out, err = ledger.run(capsys, "--count", "25", "--key-hash", ledger.key_hash)
    assert code == 0, err
    assert f"total: {money(cost)} taken by 1 item; 0 held, 24 without an authorization" in out
    # And the 20 after the last, for a count that is too low.
    assert reads == [f"tr-batch:{BATCH}:{index}" for index in range(25 + 20)]

    # Found at the first item that has one, and then each item is read once.
    ledger.charge(ledger.lookup, 1)
    reads.clear()
    assert ledger.run(capsys, "--index", "0", "--index", "1", "--index", "4")[0] == 0
    assert len(reads) == 2 * 2 + 3


@pytest.mark.parametrize("backend", ["spanner", "spanner-entity-records"])
@pytest.mark.parametrize(
    ("more", "takes_credits"),
    [
        ({}, True),
        # The customer's own provider key: the record names a cost, and the
        # settle takes nothing from credits, or a scanned request's fee alone.
        ({"provider": {"usage": "byok"}}, False),
        ({"provider": {"usage": "byok"}, "rampart_applied": True}, True),
    ],
    ids=["credits", "own-key", "own-key-scanned"],
)
def test_what_goes_back_is_what_the_settle_took_from_credits(
    backend: str, more: dict[str, Any], takes_credits: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = Ledger(backend)
    registered = ledger.client.put(
        "/v1/byok/providers/anthropic",
        headers=OWNER,
        json={"api_key": "synthetic-compensation-own-key", "key_hint": "****9999"},
    )
    assert registered.status_code == 201, registered.text
    used = ledger.used()
    named = ledger.settle(ledger.authorize(ledger.lookup, 0, **more), output_tokens=90_000)
    taken = ledger.used() - used
    assert named > 0 and taken == (named if takes_credits else 0)
    record = ledger.record(0)
    assert UsageType.coerce(str(record.finalized_usage_type)).is_byok() is bool(more)
    assert bool(record.rampart_fee_basis_points) is ("rampart_applied" in more)
    before = ledger.credits()

    code, out, err = ledger.run(capsys, "--index", "0", apply=True)

    assert code == 0, err
    assert ledger.credits() == before + taken
    assert ledger.given_back() == ({1: taken} if takes_credits else {})
    assert items_in(out) == settled({0: taken})


def test_a_settled_item_whose_record_does_not_say_what_it_took_is_refused() -> None:
    authorization = GatewayAuthorization(
        id="authorization", workspace_id="workspace", key_hash="key", model_id="model",
        provider="provider", usage_type=UsageType.CREDITS, estimated_microdollars=5, settled=True,
    )
    for cost, usage in ((None, "Credits"), (5, None)):
        authorization.finalized_cost_microdollars = cost
        authorization.finalized_usage_type = usage
        with pytest.raises(ValueError, match="item 3 is settled without a recorded charge"):
            compensation._item(3, authorization)


@pytest.mark.parametrize("makes_room", ["the owner deletes one", "a higher limit"])
def test_a_deleted_workspace_gets_what_is_owed_once_it_is_restored(
    makes_room: str, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = Ledger("spanner")
    costs = [ledger.charge(ledger.lookup, index) for index in range(2)]
    assert ledger.run(capsys, "--index", "0", apply=True)[0] == 0
    before = ledger.credits()
    rest = ["--agreed-amount", usd(costs[1]), "--after", "1"]
    owner = ledger.store.get_workspace(ledger.workspace_id).owner_user_id
    ledger.store.update_workspace(ledger.workspace_id, deleted=True)

    for claim in (rest, ["--index", "1"]):
        code, out, err = ledger.run(capsys, *claim, apply=True)
        assert code == 1 and out == "" and err == "ERROR: workspace not found\n"
    assert ledger.given_back() == {1: costs[0]}

    # Another one took its place, and the owner has as many as they may have.
    workspace = ledger.store.create_workspace(owner, "in its place")
    ledger.store.max_workspaces_per_owner = 1
    with pytest.raises(WorkspaceOwnerLimitExceeded):
        ledger.store.update_workspace(ledger.workspace_id, deleted=False)
    assert ledger.run(capsys, *rest, apply=True)[0] == 1
    if makes_room == "the owner deletes one":
        ledger.store.update_workspace(workspace.id, deleted=True)
    else:
        ledger.store.max_workspaces_per_owner = 2
    ledger.store.update_workspace(ledger.workspace_id, deleted=False)
    code, out, err = ledger.run(capsys, *rest, apply=True)

    assert code == 0, err
    assert earlier_grants(costs[0]) in out
    assert ledger.given_back() == {1: costs[0], 2: costs[1]}
    assert ledger.credits() == before + costs[1]


def test_a_workspace_deleted_during_the_run_gets_nothing(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = Ledger("spanner")
    ledger.charge(ledger.lookup, 0)
    before = ledger.credits()
    grant = SpannerStore.credit_workspace_typed_direct

    def deleted_first(store: SpannerStore, *args: Any, **kwargs: Any) -> bool:
        store.update_workspace(ledger.workspace_id, deleted=True)
        assert store.get_workspace(ledger.workspace_id) is None
        return grant(store, *args, **kwargs)

    monkeypatch.setattr(SpannerStore, "credit_workspace_typed_direct", deleted_first)
    code, out, err = ledger.run(capsys, "--index", "0", apply=True)

    assert code == 1
    assert "nothing given back: the ledger refused the grant (credit_workspace_owner_mismatch)" in err
    assert "result" not in out
    assert ledger.credits() == before and ledger.given_back() == {}


def test_a_grant_that_repays_a_debt_is_a_give_back(capsys: pytest.CaptureFixture[str]) -> None:
    # The owner's payment was reversed after part of it was spent. The grants
    # clear what is owed for it, so the workspace's credits do not move.
    ledger = Ledger("spanner", paid=1_000_000)
    costs = [ledger.charge(ledger.lookup, index) for index in range(2)]
    reversed_payment = AdverseTrustEvent(
        event_id="evt_refund", provider="stripe", kind="refund", adverse_ref="re_1",
        original_payment_ref="pi_1", amount_micro=1_000_000, provider_subtype="refund.updated",
        lifecycle_status="succeeded", occurred_at=datetime.now(UTC),
        provider_ordering_watermark="1", payload="{}",
    )
    assert ledger.store.record_adverse_trust_event(reversed_payment).outcome == "applied"
    before = ledger.credits()

    def paused_for() -> list[str]:
        return list(ledger.store.get_workspace(ledger.workspace_id).billing_pause_causes)

    assert ledger.owed() == sum(costs) and paused_for() == ["principal_recovery"]
    code, out, err = ledger.run(capsys, "--index", "0", apply=True)
    assert code == 0, err
    assert f"result: gave back {money(costs[0])} in one grant" in out
    assert ledger.owed() == costs[1] and paused_for() == ["principal_recovery"]

    code, _out, err = ledger.run(
        capsys, "--agreed-amount", usd(costs[1]), "--after", "1", apply=True
    )
    assert code == 0, err
    assert ledger.owed() == 0 and paused_for() == []
    assert ledger.given_back() == {1: costs[0], 2: costs[1]}
    assert ledger.credits() == before


def test_no_key_with_the_items_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    ledger = Ledger("spanner")
    ledger.charge(ledger.lookup, 0, batch_id=OTHER_BATCH)

    code, _out, err = ledger.run(capsys, "--count", "1")

    assert code == 1
    assert "no key of the workspace has an authorization for these items" in err


COMMAND = ["--workspace-id", "workspace", "--batch-id", BATCH, "--index", "0"]
# The settings read a variable's name in any case, and the later one decides.
LEDGER, OTHER = "spanner-clickhouse", "postgres"


@pytest.mark.parametrize("mode", [[], ["--apply"]], ids=["dry-run", "apply"])
@pytest.mark.parametrize("before", [None, LEDGER])
def test_another_backend_is_refused_before_its_store_is_opened(
    before: str | None,
    mode: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A Postgres store creates its tables as it is opened.
    def opened(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a store was opened")

    monkeypatch.setattr(compensation, "create_store", opened)
    monkeypatch.setenv("TR_STORAGE_BACKEND", before or OTHER)
    if before:
        monkeypatch.setenv("tr_storage_backend", OTHER)
    assert compensation.main([*COMMAND, *mode]) == 2
    assert "ERROR: this requires TR_STORAGE_BACKEND=spanner-clickhouse" in capsys.readouterr().err


def test_the_store_is_opened_with_the_settings_that_were_checked(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Settings] = []

    def open_store(settings: Settings) -> Untouchable:
        opened.append(settings)
        return Untouchable()

    monkeypatch.setattr(compensation, "create_store", open_store)
    monkeypatch.setenv("TR_STORAGE_BACKEND", OTHER)
    monkeypatch.setenv("tr_storage_backend", LEDGER)
    monkeypatch.setenv("TR_GCP_PROJECT_ID", "a-project")
    monkeypatch.setenv("TR_SPANNER_INSTANCE_ID", "another-instance")
    monkeypatch.setenv("tr_spanner_instance_id", "an-instance")
    monkeypatch.setenv("TR_SPANNER_DATABASE_ID", "a-database")
    with pytest.raises(AssertionError, match="the store was used: get_workspace"):
        compensation.main(COMMAND)
    assert [settings.storage_backend for settings in opened] == [LEDGER]
    # The operator sees which ledger it is, however the environment names it.
    assert capsys.readouterr().out == "ledger: a-project/an-instance/a-database\n"


def test_the_ledger_is_shown_before_its_store_is_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    """Also to somebody who sees the output through a pipe."""
    pipe, shown = io.BytesIO(), []

    def open_store(_settings: Settings) -> Untouchable:
        shown.append(pipe.getvalue())
        return Untouchable()

    monkeypatch.setattr(compensation, "create_store", open_store)
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(pipe))
    monkeypatch.setenv("TR_STORAGE_BACKEND", LEDGER)
    monkeypatch.setenv("TR_GCP_PROJECT_ID", "a-project")
    with pytest.raises(AssertionError, match="the store was used: get_workspace"):
        compensation.main(COMMAND)
    assert len(shown) == 1 and shown[0].startswith(b"ledger: a-project/")


@pytest.mark.parametrize(
    "batch_id",
    [
        "batch_" + "A" * 32,
        "batch_" + "a" * 31,
        "batch_" + "a" * 33,
        "batch_" + "g" * 32,
        "batch_pool_" + "a" * 32,
        "Batch_" + "a" * 32,
        "batch-" + "a" * 32,
        " batch_" + "a" * 32,
        "batch_" + "a" * 32 + "\n",
        "",
    ],
)
def test_a_malformed_batch_id_is_refused_before_any_read(batch_id: str) -> None:
    with pytest.raises(SystemExit) as refused:
        compensation.main(
            ["--workspace-id", "workspace", "--batch-id", batch_id, "--index", "0"],
            store=Untouchable(),
        )
    assert refused.value.code == 2


@pytest.mark.parametrize(
    "items",
    [
        ["--count", "50001"],
        ["--count", "0"],
        ["--index", "50000"],
        ["--index", "-1"],
        ["--count", "1e3"],
        ["--count", "3", "--index", "1"],
        ["--index", "1", "--agreed-amount", "1"],
        ["--agreed-amount", "0"],
        ["--agreed-amount", "0.0000004"],
        ["--agreed-amount", "-1"],
        ["--agreed-amount", "nan"],
        ["--agreed-amount", "a dollar"],
        ["--agreed-amount", "1", "--after", "-1"],
        ["--agreed-amount", "1", "--after", "one"],
        ["--count", "3", "--after", "1"],  # only a job's first grant is for its charges
        ["--index", "1", "--after", "1"],
    ],
)
def test_what_goes_back_is_checked_before_any_read(items: list[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        compensation.main(
            ["--workspace-id", "workspace", "--batch-id", BATCH, *items], store=Untouchable()
        )
    assert refused.value.code == 2


def test_a_command_without_a_claim_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        compensation.main(["--workspace-id", "workspace", "--batch-id", BATCH], store=Untouchable())
    assert refused.value.code == 2
    needed = "one of the arguments --index --count --agreed-amount is required"
    assert needed in capsys.readouterr().err


@pytest.mark.parametrize("whole_job", [True, False])
def test_the_largest_batch_is_read_to_its_last_item(
    whole_job: bool, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = Ledger("spanner")
    costs = {index: ledger.charge(ledger.lookup, index) for index in (0, 49_999)}
    records = {f"tr-batch:{BATCH}:{index}": ledger.record(index) for index in costs}
    asked: list[str] = []

    def from_memory(_store: Any, _workspace: str, _key_hash: str, key: str) -> Any:
        asked.append(key)
        return records.get(key)

    monkeypatch.setattr(SpannerStore, "get_typed_authorization_by_idempotency", from_memory)
    items = ["--count", "50000"] if whole_job else ["--index", "0", "--index", "49999"]
    code, out, err = ledger.run(capsys, *items, "--key-hash", ledger.key_hash, apply=True)

    assert code == 0, err
    assert f"result: gave back {money(sum(costs.values()))} in one grant" in out
    assert ledger.given_back() == {1: sum(costs.values())}
    # Each item once, in order, and none past the last.
    expected = range(50_000) if whole_job else (0, 49_999)
    assert asked == [f"tr-batch:{BATCH}:{index}" for index in expected]
