"""Give back what the items of a sealed batch were charged, on its owner's request.

Two cases:

* The gateway gave up a sealed job with its key, so nobody can read its answers:
  every charge made for the job. Pass --count N, the number of requests the owner
  sent; items 0 to N-1 are read. The owner has read the job again an hour or more
  after it first answered 410 sealing_key_lost, got the same answer, and made both
  reads within 28 days after sending the job. When one of them came too late for
  that, an amount is agreed instead.
* Stored answers of a finished job are errors although their items were charged:
  those items' charges. Pass --index I for each of them (items count from 0). A
  long list goes into a file, one --index=I a line, that is passed as @FILE.

Either goes back in one operator grant, which has to be the job's first. So one
command names every item of a claim.

When the ledger cannot show the charges any more, an amount is agreed with the
customer: --agreed-amount USD, which this command checks against no item. What is
still owed after a grant goes back in the same way, with --after N, the number of
grants that the job had before: a charge that settled later, or an item that the
claim left out. The grants of a job to its workspace are numbered from 1, in their
event ids sealed_batch_compensation:<workspace id>:<batch id>:<number>, and the
ledger takes each number once: two commands never both make the same grant, however
they are timed.

The gateway authorizes an item under the item's idempotency key,
tr-batch:<batch id>:<index>, with the job owner's API key. Each item's
authorization is read by that key with the replay lookup the gateway authorize
route uses: one keyed lookup per item, never a scan. To find the owner's key, the
first items are looked up under each of the workspace's keys. An item with an
authorization is held but not settled, or settled with what it took from the
workspace's credits. For an item that ran on the customer's own provider key that
is the fee of a scanned request or nothing, although its record names a cost.

The ledger is production's unless the environment names another, by the upper-case
names of the settings; the first line says which it is. Dry-run is the default, and
shows what each earlier grant of the job gave this workspace. --apply writes one
more, which never counts toward a lifetime top-up, or none when the items took
nothing. It is refused when the number of the earlier grants is not the one that
--after gives (0 without it), and for an agreed amount above the usage that is
booked to the workspace. For the charges it is refused also

* while one of the items is held but not settled;
* when an item named by --index has no authorization;
* for a whole job, until an hour after the last authorization that was found;
* for a whole job with items that have no authorization, when the last one that was
  found is more than 28 days old: their records may be deleted by then. Before that,
  such an item was never authorized, and so never charged.

Example:
  uv run python scripts/sealed_batch_compensation.py \
    --workspace-id WORKSPACE_ID --batch-id BATCH_ID --index 7 --index 12
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

os.environ.setdefault("TR_STORAGE_BACKEND", "spanner-clickhouse")
os.environ.setdefault("TR_GCP_PROJECT_ID", "quill-cloud-proxy")
os.environ.setdefault("TR_SPANNER_INSTANCE_ID", "trusted-router-nam6")
os.environ.setdefault("TR_SPANNER_DATABASE_ID", "trusted-router")

from trusted_router.config import Settings
from trusted_router.money import dollars_to_microdollars, format_money_precise
from trusted_router.storage import create_store
from trusted_router.storage_models import CreditProvenance, GatewayAuthorization
from trusted_router.typed_balance import LiveCreditSummary, live_credit_summary
from trusted_router.types import UsageType

# A batch id as the gateway issues it: "batch_" and 32 lowercase hex digits. A
# managed create draws them at random (quill-cloud-proxy,
# enclave-go/internal/batch/service.go: randomID("batch_", 16)); a sealed
# create takes the first 16 bytes of a SHA-256 over its header and
# encapsulation (enclave-go/internal/batch/sealedfmt/header.go: batchIDOf). The
# promise covers sealed managed jobs: a Pool job's id ("batch_pool_...") does
# not match.
# A Pool job has options of its own: ``_order_parser``, below.
BATCH_ID = re.compile(r"batch_[0-9a-f]{32}")

# The largest batch the gateway accepts, managed or sealed: 50,000 requests
# (enclave-go/internal/batch/validate.go: maxBatchRequests;
# enclave-go/internal/batch/sealedfmt/limits.go: MaxRequests).
MAX_BATCH_REQUESTS = 50_000

# How many of the items are looked up under every key of the workspace to find
# the owner's. The gateway starts a job's items in their order, so one of the
# first was sent if any was. As many after the last one that --count names show
# whether the job has more.
SEARCHED_ITEMS = 20

# One grant is to cover the whole job, so nothing should be charged to it after
# that. An instance that comes back can still finish a job shortly after it was
# given up, and the owner's second read excludes that. This holds the grant back
# meanwhile: a sealed item runs at most 50 minutes (quill-cloud-proxy,
# docs/design/sealed-batches-first-launch.md, "Sealed managed execution").
QUIET = timedelta(hours=1)

# Records are deleted from 30 days after they settle
# (scripts/deploy/migrate_request_retention.sh), and a job's items are authorized
# within 25 hours: none starts after the job's 24, and each runs at most 50
# minutes. So for this long after one of its authorizations every record of the
# job is there, and an item without one was never authorized.
ALL_RECORDS_KEPT = timedelta(days=28)

def item_idempotency_key(batch_id: str, index: int) -> str:
    return f"tr-batch:{batch_id}:{index}"


def compensation_event_id(workspace_id: str, batch_id: str, number: int) -> str:
    """Of the job's grant to this workspace with this number, from 1. The charges
    and an agreed amount share the numbers: the ledger takes an event id once, so
    no two commands can both make a job's first grant, or both make its next."""
    return f"sealed_batch_compensation:{workspace_id}:{batch_id}:{number}"


def authorization_of(
    store: Any, workspace_id: str, key_hash: str, batch_id: str, index: int
) -> GatewayAuthorization | None:
    """An item's authorization, by the read that the gateway authorize route
    replays an idempotency key with (routes/internal/gateway.py, _lookup_replay).

    The typed authorize records the key's scope only on its reservation row
    (tr_reservation's unique idempotency_scope index) and never writes the entity
    index that get_gateway_authorization_by_idempotency_key reads, which would
    find none of it."""
    found: GatewayAuthorization | None = store.get_typed_authorization_by_idempotency(
        workspace_id, key_hash, item_idempotency_key(batch_id, index)
    )
    return found


@dataclass(frozen=True)
class Item:
    """An item with an authorization, and what it took from credits: None while
    it is held but not settled."""

    index: int
    authorized_at: datetime
    charged: int | None

    def line(self) -> str:
        if self.charged is None:
            return f"item {self.index}: held, not settled"
        return f"item {self.index}: settled, took {format_money_precise(self.charged)}"


def _whole_number(value: str) -> int:
    if not re.fullmatch(r"[0-9]+", value):
        raise argparse.ArgumentTypeError("must be a whole number")
    return int(value)


def _batch_id(value: str) -> str:
    if not BATCH_ID.fullmatch(value):
        raise argparse.ArgumentTypeError(
            "must be a batch id as the gateway issues it: batch_ and 32 lowercase hex digits"
        )
    return value


def _index(value: str) -> int:
    index = _whole_number(value)
    if index >= MAX_BATCH_REQUESTS:
        raise argparse.ArgumentTypeError(
            f"must be below {MAX_BATCH_REQUESTS}, the largest batch the gateway accepts"
        )
    return index


def _count(value: str) -> int:
    count = _whole_number(value)
    if not 1 <= count <= MAX_BATCH_REQUESTS:
        raise argparse.ArgumentTypeError(
            f"must be from 1 to {MAX_BATCH_REQUESTS}, the largest batch the gateway accepts"
        )
    return count


def _amount(value: str) -> int:
    try:
        amount = dollars_to_microdollars(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    if amount <= 0:
        raise argparse.ArgumentTypeError("must be above zero")
    return amount


def _owner_key(
    store: Any, workspace_id: str, batch_id: str, indices: list[int]
) -> tuple[str, str]:
    """The API key that the items were authorized under, and how it was found.

    Every key of the workspace is tried, disabled and expired ones too: the
    owner may have disabled the key since. A job has one owner key, so the first
    item that has an authorization decides.
    """
    keys = [key.hash for key in store.list_keys(workspace_id)]
    searched = indices[:SEARCHED_ITEMS]
    for index in searched:
        matched = [
            key
            for key in keys
            if authorization_of(store, workspace_id, key, batch_id, index) is not None
        ]
        if len(matched) > 1:
            raise ValueError(
                f"more than one of the workspace's keys has an authorization for item {index}; "
                "pass --key-hash"
            )
        if matched:
            return matched[0], f"found among the workspace's {len(keys)} keys"
    raise ValueError(
        "no key of the workspace has an authorization for "
        f"{'these items' if searched == indices else f'the first {len(searched)} of these items'}"
        "; pass --key-hash if you know the owner's"
    )


def _taken_from_credits(authorization: GatewayAuthorization) -> int | None:
    """What the item's settle took from the workspace's credits, or None when
    the record does not say. The record names a cost for a request on the
    customer's own provider key too, and the settle takes none for it, except
    for the fee of a scanned one (storage_gcp_authorize: wallet_usage_type)."""
    cost, usage = authorization.finalized_cost_microdollars, authorization.finalized_usage_type
    if cost is None or usage is None:
        return None
    if UsageType.coerce(usage).is_byok() and not authorization.rampart_fee_basis_points:
        return 0
    return cost


def _item(index: int, authorization: GatewayAuthorization) -> Item:
    charged = _taken_from_credits(authorization) if authorization.settled else None
    if authorization.settled and charged is None:
        raise ValueError(f"item {index} is settled without a recorded charge")
    return Item(index, datetime.fromisoformat(authorization.created_at), charged)


def _print_summary(label: str, summary: LiveCreditSummary) -> None:
    print(
        f"{label}: available={format_money_precise(summary['available'])} "
        f"credits={format_money_precise(summary['total_credits'])} "
        f"usage={format_money_precise(summary['total_usage'])} "
        f"reserved={format_money_precise(summary['reserved'])}"
    )


def _items(count: int) -> str:
    return f"{count} item" if count == 1 else f"{count} items"


def _given(store: Any, workspace_id: str, event_id: str) -> int | None:
    """What the grant with this event id gave the workspace, or None when there is
    no such grant: one read by the primary key of tr_trust_event."""
    with store._database.snapshot() as snapshot:
        rows = list(
            snapshot.execute_sql(
                "SELECT credited_micro FROM tr_trust_event WHERE workspace_id=@workspace_id "
                "AND event_id=@event_id",
                params={"workspace_id": workspace_id, "event_id": event_id},
                param_types={
                    "workspace_id": store._param_types.STRING,
                    "event_id": store._param_types.STRING,
                },
            )
        )
    return int(rows[0][0]) if rows else None


def _grants_before(store: Any, workspace_id: str, batch_id: str) -> list[int]:
    """What each grant of the job gave this workspace, in the order of their
    numbers. A grant is made only with the number after theirs, so the first
    number that the ledger lacks ends them."""
    grants: list[int] = []
    while True:
        event_id = compensation_event_id(workspace_id, batch_id, len(grants) + 1)
        given = _given(store, workspace_id, event_id)
        if given is None:
            return grants
        grants.append(given)


def _why_not_next(made: int, after: int) -> str:
    """Why the grant after this many is not the job's next, or nothing when it is."""
    if made == after:
        return ""
    had = f"the job had {made} grant{'' if made == 1 else 's'} in this workspace before"
    if made < after:
        return f"{had}, not {after}"
    return f"{had}; what is still owed goes back as an agreed amount, with --after {made}"


def _refuse_a_short_count(lookup: Callable[[int], GatewayAuthorization | None], count: int) -> None:
    """Nothing in the ledger says how many items a job has. A count that is too
    low shows in the items after its last one."""
    for index in range(count, min(count + SEARCHED_ITEMS, MAX_BATCH_REQUESTS)):
        if lookup(index) is not None:
            raise ValueError(f"item {index} has an authorization too: the job has more items")


def _why_not(found: list[Item], missing: list[int], whole_job: bool, now: datetime) -> str:
    """Why nothing may go back now, or nothing when it may."""
    held = [item for item in found if item.charged is None]
    if held:
        return f"{_items(len(held))} held but not settled; run again once they settle"
    if not whole_job:
        return (
            f"no authorization for item {', '.join(map(str, missing))}: "
            "never charged, or the record is deleted"
            if missing
            else ""
        )
    last = max(item.authorized_at for item in found)
    if now - last < QUIET:
        again = (last + QUIET + timedelta(seconds=1)).replace(microsecond=0)
        return (
            f"an item was authorized at {last:%Y-%m-%dT%H:%M:%SZ}, and the job may still "
            f"run; run again from {again:%Y-%m-%dT%H:%M:%SZ}"
        )
    if missing and now - last > ALL_RECORDS_KEPT:
        return (
            f"{_items(len(missing))} without an authorization, and the last one that was found "
            f"is of {last:%Y-%m-%d}: records of this job may be deleted"
        )
    return ""


def _charges(
    store: Any, workspace_id: str, args: argparse.Namespace, now: datetime | None
) -> tuple[int, str]:
    """What the items took, each of them printed, and why it may not go back now."""
    whole_job = args.count is not None
    indices = list(range(args.count)) if whole_job else sorted(set(args.index))
    key_hash, owner_key = args.key_hash, "as given by --key-hash"
    if key_hash is None:
        key_hash, owner_key = _owner_key(store, workspace_id, args.batch_id, indices)

    def lookup(index: int) -> GatewayAuthorization | None:
        return authorization_of(store, workspace_id, key_hash, args.batch_id, index)

    found: list[Item] = []
    missing: list[int] = []
    for index in indices:
        authorization = lookup(index)
        if authorization is None:
            missing.append(index)
        else:
            found.append(_item(index, authorization))
    if not found:
        raise ValueError(
            "none of these items has an authorization under --key-hash, which is the hash "
            "that the key routes give for the key"
        )
    if whole_job:
        _refuse_a_short_count(lookup, args.count)
    print(f"owner key: {owner_key}")
    for item in found:
        print(item.line())
    settled = [item.charged for item in found if item.charged is not None]
    total = sum(settled)
    print(
        f"total: {format_money_precise(total)} taken by {_items(len(settled))}; "
        f"{len(found) - len(settled)} held, {len(missing)} without an authorization"
    )
    return total, _why_not(found, missing, whole_job, now or datetime.now(UTC))


# A sealed Pool job. This part works out what goes back for the job's order, and
# ``_give_back`` grants it, as for a managed job. No managed command comes here.

ORDER_HELP = """Give back what the order of a sealed Pool job was charged, on its owner's request.

The exchange's book charges an order by portions, so the ledger does not say what one
item cost. There are two claims:

* Answers that can be read are errors although their items were charged. An amount is
  agreed with the customer, one for all these items: --agreed-amount USD.
* The customer could use no answer in the time for reading: --whole-order, all that is
  left of what the order was charged.

This command cannot tell a sealed Pool job from another one. docs/runbook.md ("Sealed
Pool order compensation") says how to, what is written down for a claim, and where the
id of the book is found.

An order was charged its hold less its release. The book makes the release once, when
the order is final, and the ledger gets it after every charge. Without a release the
claim waits. Only an order that was charged its whole hold never gets one: when somebody
has seen in the book that it is final and was charged that, --nothing-was-released says
so. The ledger keeps a hold for 400 days. For a claim that came in time and is settled
after them, --recorded-hold USD@TIME is the hold as the claim's record has it. The
ledger's marker of that hold, which stays, has to name this workspace and that time. The
amount is taken from the record as it is.

One command makes one grant. An order's grants are numbered from 1, as a managed job's
are. --after N says how many it had before, 0 without it, and the command is refused
when it had others. The ledger takes each number once. So all that goes back for an
order is at most what it was charged, however two commands are timed. The number belongs
to the claim: a command that is repeated for it has the same --after.

The ledger is production's unless the environment names another, and the first line says
which it is. Dry-run is the default, also for a deleted workspace, and --apply makes the
grant.

Example:
  uv run python scripts/sealed_batch_compensation.py --workspace-id WORKSPACE_ID \\
    --batch-id BATCH_ID --book-id BOOK_ID --agreed-amount 0.25
"""

# How long the ledger keeps a hold: the row deletion policy of tr_credit_movement
# (scripts/deploy/migrate_money_primitives.sh).
HOLDS_KEPT = timedelta(days=400)

# What --whole-order puts in the place of an agreed amount.
ALL_THAT_IS_LEFT = "all that is left"

# A hold's time, as the ledger's marker has it (storage_gcp.py: debit_workspace_guarded).
TIME = "%Y-%m-%dT%H:%M:%SZ"


def _is_a_pool_job(argv: list[str] | None) -> bool:
    """By the value of --batch-id alone, as argparse reads it: the last one counts."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--batch-id", nargs="?")
    batch_id = parser.parse_known_args(argv)[0].batch_id
    return batch_id is not None and batch_id.startswith("batch_pool_")


def _of_the_form(pattern: str, form: str) -> Callable[[str], str]:
    def check(value: str) -> str:
        if not re.fullmatch(pattern, value):
            raise argparse.ArgumentTypeError(f"must be {form}")
        return value

    return check


def _exact_amount(value: str) -> int:
    """Refuses a fraction of a microdollar, which ``_amount`` rounds."""
    exact = _of_the_form(r"[0-9]+(\.[0-9]{1,6})?", "USD in whole microdollars, as in 0.25")
    return _amount(exact(value))


def _recorded_hold(value: str) -> tuple[int, datetime]:
    amount, _, time = value.partition("@")
    try:
        held_at = datetime.strptime(time, TIME).replace(tzinfo=UTC)
    except ValueError:
        form = "must be USD@TIME, as in 5.00@2026-12-24T10:15:00Z"
        raise argparse.ArgumentTypeError(form) from None
    return _exact_amount(amount), held_at


def _order_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=ORDER_HELP, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    batch_id = _of_the_form("batch_pool_[0-9a-f]{32}", "batch_pool_ and 32 lowercase hex digits")
    book_id = _of_the_form("[0-9a-f]{12}", "12 lowercase hex digits")
    parser.add_argument("--workspace-id", required=True)
    parser.add_argument("--batch-id", required=True, type=batch_id)
    parser.add_argument("--book-id", required=True, type=book_id)
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--agreed-amount", type=_exact_amount, metavar="USD")
    what.add_argument(
        "--whole-order", dest="agreed_amount", action="store_const", const=ALL_THAT_IS_LEFT
    )
    parser.add_argument("--after", type=_whole_number, default=0, metavar="N")
    parser.add_argument("--nothing-was-released", action="store_true")
    parser.add_argument("--recorded-hold", type=_recorded_hold, metavar="USD@TIME")
    parser.add_argument("--apply", action="store_true")
    return parser


def _row(store: Any, sql: str, **key: str) -> Any:
    """The row with this complete primary key, or None."""
    types = dict.fromkeys(key, store._param_types.STRING)
    with store._database.snapshot() as snapshot:
        rows = list(snapshot.execute_sql(sql, params=key, param_types=types))
    return rows[0] if rows else None


def _unexpected(event_id: str, *found: object) -> ValueError:
    return ValueError(
        f"the ledger's row {event_id} is not what it should be ({', '.join(map(str, found))}): "
        "nothing goes back until somebody has looked at it"
    )


def _credited(store: Any, workspace_id: str, event_id: str, provider: str) -> int | None:
    """What this grant of the provider credited, or None when there is none."""
    row = _row(
        store,
        "SELECT kind, provider, lifecycle_status, amount_micro, credited_micro FROM tr_trust_event "
        "WHERE workspace_id=@workspace_id AND event_id=@event_id",
        workspace_id=workspace_id,
        event_id=event_id,
    )
    if row is None:
        return None
    amount, credited = row[3:]
    is_one = tuple(row[:3]) == ("grant", provider, "succeeded")
    if not is_one or credited != amount or not credited or credited < 0:
        raise _unexpected(event_id, *row)
    return int(credited)


def _hold(
    store: Any,
    workspace_id: str,
    event_id: str,
    recorded: tuple[int, datetime] | None,
    now: datetime,
) -> tuple[int, datetime]:
    """What the order's hold took from the workspace's credits, and when."""
    from trusted_router.token_auction.ledger import AUCTION_HOLD_KIND
    from trusted_router.token_auction.pricing import MAX_HOLD_MICRODOLLARS

    row = _row(
        store,
        "SELECT kind, amount_microdollars, created_at FROM tr_credit_movement "
        "WHERE account_id=@account_id AND movement_id=@movement_id",
        account_id=workspace_id,
        movement_id=event_id,
    )
    if row is not None:
        kind, amount, held_at = row
        if kind != AUCTION_HOLD_KIND or not -MAX_HOLD_MICRODOLLARS <= (amount or 0) < 0:
            raise _unexpected(event_id, *row)
        if recorded is not None:
            raise ValueError("--recorded-hold is wrong: the ledger has the hold, which is used")
        return -int(amount), held_at
    wrong = "the workspace, the batch or the book id is wrong"
    if recorded is None:
        raise ValueError(
            f"the ledger has no {event_id} in this workspace: {wrong}, nothing was held for the "
            "order yet, or the hold was deleted after 400 days. For a claim that was made within "
            "a year after the job's create, --recorded-hold is the hold as the claim's record "
            "has it"
        )
    held, held_at = recorded
    # The hold was written together with this marker, which has no deletion rule.
    marker = store._read_entity("stripe_event", event_id, dict) or {}
    for it_is_so, why in (
        (now - held_at < HOLDS_KEPT, f"that hold would still be there, so {wrong}"),
        (held > MAX_HOLD_MICRODOLLARS, "the book never holds that much for an order"),
        (not marker, "the ledger never had this hold, so the batch or the book id is wrong"),
        ("outcome" in marker, "the order's hold was refused"),
        (marker.get("workspace_id") != workspace_id, "the order's hold is another workspace's"),
        (marker.get("created_at") != f"{held_at:{TIME}}", "the order's hold has another time"),
    ):
        if it_is_so:
            raise ValueError(f"--recorded-hold is wrong: {why}")
    return recorded


def _claim_on_an_order(store: Any, args: argparse.Namespace, now: datetime) -> int:
    """Shows the order and what goes back for it, and makes the grant with --apply.

    A hold, a release and a grant never change once they are made. So the number of the
    grants before stands for all that is worked out here, and of the commands that worked
    out the same, the ledger takes the next number from one."""
    # Here and in ``_hold``: a managed command loads nothing of the exchange.
    from trusted_router.token_auction.ledger import hold_event_id, ledger_event_id

    workspace = store.get_workspace_for_owner_check(args.workspace_id)
    if workspace is not None and workspace.id != args.workspace_id:
        raise ValueError(f"this workspace's record has the id of another one, {workspace.id}")
    if workspace is None or (workspace.deleted and args.apply):
        raise ValueError("workspace not found")
    print(f"workspace: {workspace.id} ({workspace.name}){', deleted' if workspace.deleted else ''}")
    print(f"batch: {args.batch_id}")
    if not workspace.deleted:
        before = live_credit_summary(workspace.id, store=store)
        if before is None:
            raise ValueError("authoritative credit account not found")
        _print_summary("before", before)
    order_id = args.batch_id.removeprefix("batch_")
    print(f"owner: {workspace.owner_user_id}")
    print(f"order: {order_id} of the book {args.book_id}")

    grants: list[int] = []
    while True:
        event_id = compensation_event_id(workspace.id, args.batch_id, len(grants) + 1)
        given = _credited(store, workspace.id, event_id, "operator")
        if given is None:
            break
        grants.append(given)
    print(f"grants of this job in this workspace before: {len(grants)}")
    for number, given in enumerate(grants, 1):
        print(f"grant {number}: gave back {format_money_precise(given)}")

    event_id = hold_event_id(args.book_id, order_id)
    held, held_at = _hold(store, workspace.id, event_id, args.recorded_hold, now)
    print(f"hold: {format_money_precise(held)} at {held_at:{TIME}}")
    event_id = ledger_event_id(args.book_id, f"release:{order_id}")
    released = _credited(store, workspace.id, event_id, "system")
    if released is None and not args.nothing_was_released:
        raise ValueError(
            "the ledger has no release for this order, so the claim waits: the order is not "
            "final yet, or its release is still on its way. Only an order that was charged its "
            "whole hold never gets one, and --nothing-was-released is for one that somebody has "
            "seen in the book as final and charged that"
        )
    release = "none (--nothing-was-released)"
    if released is not None:
        release = format_money_precise(released)
        if args.nothing_was_released:
            raise ValueError(f"--nothing-was-released is wrong: the ledger released {release}")
        if released > held:
            raise _unexpected(event_id, f"{release} is more than the hold")
    print(f"release: {release}")
    charged = held - (released or 0)
    left = charged - sum(grants)
    print(f"charged: {format_money_precise(charged)}")
    print(f"left of the charge: {format_money_precise(left)}")

    total = args.agreed_amount
    if total == ALL_THAT_IS_LEFT:
        total = left
        print(f"whole order: {format_money_precise(total)}")
    else:
        said = "for which items stands in the claim's record, not in the ledger"
        print(f"agreed: {format_money_precise(total)}; {said}")

    why_not = ""
    made = len(grants)
    if workspace.deleted:
        why_not = "the workspace is deleted, and nothing can go back before it is restored"
    elif made != args.after:
        why_not = f"the order had {made} grant{'' if made == 1 else 's'} before, not {args.after}"
        if made > args.after:
            why_not += (
                ". Look into the claim's record: when one of them is this claim's, it is paid. "
                f"Only a later claim takes --after {made}, for an amount or for the whole order"
            )
    # The usage that is booked to the workspace is no limit here, unlike for an amount
    # agreed for a managed job: an order's charges are no part of it.
    elif not 0 < total <= left:
        why_not = f"only {format_money_precise(left)} is left of what the order was charged"
    return _give_back(store, workspace, args, total, "", why_not)


def main(
    argv: list[str] | None = None, *, store: Any | None = None, now: datetime | None = None
) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        fromfile_prefix_chars="@",
    )
    parser.add_argument("--workspace-id", required=True)
    parser.add_argument("--batch-id", required=True, type=_batch_id)
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument(
        "--index", type=_index, action="append", help="an item's index, from 0; repeatable"
    )
    what.add_argument(
        "--count", type=_count, help="the whole job, by the number of requests the owner sent"
    )
    what.add_argument(
        "--agreed-amount", type=_amount, help="USD agreed for what no grant for the charges covers"
    )
    parser.add_argument(
        "--after",
        type=_whole_number,
        default=0,
        metavar="N",
        help="with --agreed-amount: make the next grant after the job's N earlier ones",
    )
    parser.add_argument(
        "--key-hash",
        help="the owner's API key hash, never the key itself; by default the workspace's "
        "key the items were authorized under",
    )
    parser.add_argument("--apply", action="store_true")
    for_an_order = _is_a_pool_job(argv)
    if for_an_order:
        parser = _order_parser()
    args = parser.parse_args(argv)

    agreed = args.agreed_amount is not None
    if args.after and not agreed:
        parser.error("--after goes with --agreed-amount: only a job's first grant is for its charges")
    try:
        if store is None:
            settings = Settings()
            # Another backend's store may write its tables as soon as it is opened,
            # and these settings are what decides which one is.
            if settings.storage_backend != "spanner-clickhouse":
                print("ERROR: this requires TR_STORAGE_BACKEND=spanner-clickhouse", file=sys.stderr)
                return 2
            print(
                f"ledger: {settings.gcp_project_id}/{settings.spanner_instance_id}/"
                f"{settings.spanner_database_id}",
                flush=True,  # it is seen before the store is opened, in a pipe too
            )
            store = create_store(settings)
        if for_an_order:
            return _claim_on_an_order(store, args, now or datetime.now(UTC))
        workspace = store.get_workspace(args.workspace_id)
        if workspace is None or workspace.deleted:
            raise ValueError("workspace not found")
        print(f"workspace: {workspace.id} ({workspace.name})")
        print(f"batch: {args.batch_id}")
        before = live_credit_summary(workspace.id, store=store)
        if before is None:
            raise ValueError("authoritative credit account not found")
        _print_summary("before", before)
        grants = _grants_before(store, workspace.id, args.batch_id)
        print(f"grants of this job in this workspace before: {len(grants)}")
        for number, given in enumerate(grants, 1):
            print(f"grant {number}: gave back {format_money_precise(given)}")
        not_next = _why_not_next(len(grants), args.after)
        if args.apply and not_next:
            raise ValueError(f"--apply refused: {not_next}")
        if agreed:
            total, why_not = args.agreed_amount, ""
            print(f"agreed: {format_money_precise(total)}, checked against no item")
            if total > before["total_usage"]:
                why_not = "that is more than the usage that is booked to the workspace"
        else:
            total, why_not = _charges(store, workspace.id, args, now)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return _give_back(store, workspace, args, total, not_next, why_not)


def _give_back(
    store: Any, workspace: Any, args: argparse.Namespace, total: int, not_next: str, why_not: str
) -> int:
    """Makes the job's next grant, or says why not. A dry run only says it."""

    why_not = not_next or why_not
    if not args.apply:
        if why_not:
            print(f"DRY-RUN: nothing given back; --apply would be refused: {why_not}")
        else:
            print("DRY-RUN: nothing given back; pass --apply after reviewing the output")
        return 0
    if why_not:
        print(f"ERROR: --apply refused: {why_not}", file=sys.stderr)
        return 1
    if not total:
        print("result: nothing to give back, these items took nothing from credits")
        return 0
    event_id = compensation_event_id(workspace.id, args.batch_id, args.after + 1)
    try:
        granted = store.credit_workspace_typed_direct(
            workspace.id,
            total,
            event_id,
            provenance=CreditProvenance(
                source="grant",
                provider="operator",
                external_ref=None,
                occurred_at=datetime.now(UTC),
            ),
            lifetime_topup_user_id=None,
            required_owner_user_id=workspace.owner_user_id,
        )
    except ValueError as exc:  # the workspace was deleted, or is another owner's by now
        print(f"ERROR: nothing given back: the ledger refused the grant ({exc})", file=sys.stderr)
        return 1
    if not granted:  # another run made it after this one had looked
        made = _given(store, workspace.id, event_id)
        gave = "" if made is None else f", which gave back {format_money_precise(made)}"
        print(
            f"ERROR: nothing given back: the ledger holds {event_id} already, from another run"
            f"{gave}",
            file=sys.stderr,
        )
        return 1
    after = live_credit_summary(workspace.id, store=store)
    if after is not None:
        # Other charges and payments move these too, and credits repay a debt first.
        _print_summary("after", after)
    print(f"result: gave back {format_money_precise(total)} in one grant, {event_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
