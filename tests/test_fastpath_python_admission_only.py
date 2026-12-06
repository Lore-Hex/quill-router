"""ApiKey.python_admission_only: a key whose every request Python admits.

The fast path edge reads the field (gwstate.ParseKey: key_limit when true,
with a cap or without, key_shape for anything but a JSON bool) and answers no
request on such a key under any fastpath_pilot_soft_caps mode; Python's pilot
keeps it off a lease (fastpath_frontdoor.pilot_key_python_only). So Python's
authorize admits every request and holds its estimate in the key's rows,
where the chat page's member reissue counts it
(routes/internal/chat_browser_key.py). The Go side is tested in
fastpath/internal/gwstate/facts_test.go and fastpath/internal/edge/softcap_test.go.

An edge release from before the field ignores it, as it ignores every field
it does not name. Under the soft caps' off and shadow it still answers no
capped key; under enforce it could. So enforce needs a pinned release that
reads the field, which the last test here holds CI to.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.fakes.spanner import make_fake_store
from tests.test_fastpath_p1 import _source_at
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.storage import InMemoryStore, configure_store
from trusted_router.storage_codec import json_body
from trusted_router.storage_models import ApiKey, decode_auth_record
from trusted_router.strict_budget import strict_budget_slot

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "trusted_router"
FACTS = "fastpath/internal/gwstate/facts.go"
# The edge reads the field: the parser's own read of it.
READS_THE_FIELD = re.compile(r'f\.boolean\("python_admission_only"\)')
# The release pinned when the field was added, which does not read it.
RELEASE_BEFORE_THE_FIELD = "98a89d9e2e13aa5cbfba4b2c5487a5f58a88abfa"
# The chat page sends up to four requests at once and a fusion panel up to
# eight sub-calls, all on one key.
FAN_OUT = 4 + 8


def _key(**fields: Any) -> ApiKey:
    return ApiKey(
        hash="kh_synthetic", salt="s", secret_hash="x",  # noqa: S106 - inert test fixture digest.
        lookup_hash="lh_synthetic", name="key", label="lbl",
        workspace_id="ws_synthetic", creator_user_id=None, **fields,
    )


def test_python_holds_every_request_on_a_key_python_admits() -> None:
    """On the Spanner store, through the gateway's authorize route: every
    request of the chat page's fan-out on a capped key that carries the field
    and is not strict is admitted, each one's estimate held in the key's
    tr_key_limit rows, which the member's chat key index reads back as
    `reserved`. The key takes no per-key strict slot: with that slot held,
    as a strict key's concurrent authorize would hold it, its requests are
    still admitted."""
    store, db = make_fake_store()
    workspace = store.create_workspace("owner", "chat", trial_credit_microdollars=1_000_000)
    _, key = store.create_api_key(
        workspace_id=workspace.id, creator_user_id="member", name="chat-browser-synthetic",
        limit_microdollars=500_000, include_byok_in_limit=True, python_admission_only=True,
    )
    assert key.python_admission_only is True and key.budget_strict is False
    store.record_chat_browser_key(workspace.id, "member", key.hash, expires_at=key.expires_at)
    stored = store.get_key_by_hash(key.hash)
    assert stored is not None and stored.python_admission_only is True
    assert json.loads(json_body(stored))["python_admission_only"] is True
    configure_store(store)
    client = TestClient(create_app(Settings(environment="test"), configure_store_arg=False,
                                   init_observability=False))
    body = {"api_key_hash": key.hash, "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 10, "max_output_tokens": 10}

    def reserved() -> int:
        return sum(row["reserved"] for (key_hash, _shard), row in db.typed["tr_key_limit"].items()
                   if key_hash == key.hash)

    held: list[int] = []
    with strict_budget_slot(key.hash):
        for _ in range(FAN_OUT):
            before = reserved()
            response = client.post("/v1/internal/gateway/authorize", json=body)
            assert response.status_code == 200, response.text
            held.append(reserved() - before)
    assert all(hold > 0 for hold in held), held
    [snapshot] = store.list_chat_browser_keys(workspace.id, "member")
    assert snapshot.reserved_microdollars == sum(held) == reserved()


OVERRUN_LIMIT = 200_000


@pytest.mark.parametrize(
    "kind", [{"python_admission_only": True}, {"budget_strict": True}], ids=["python_admits", "strict"],
)
def test_a_settle_above_the_estimate_books_the_same_as_on_a_strict_key(kind: dict[str, bool]) -> None:
    """Authorize holds the estimate in the key's rows only while it fits the
    limit (storage_gcp_counter_dml.reserve_key_statement, and
    storage_gcp_strict_budget.reserve_strict_key for a strict key). Settle
    books the actual cost and releases the hold with no limit check
    (release_key_statement); for a catalog route an actual above the
    estimate is logged as billing.settlement_exceeded_reservation and booked
    (routes/internal/gateway.py). So a key Python admits overruns its limit
    by a request's overrun exactly as a strict key does, and the next
    request on either is refused. The prompt delivered here is four times
    its estimate, as tools or a tokenizer that counts more than four
    characters a token can make it. A small request settles first, so the
    key's spend windows start and the overrun's settle takes the release's
    current-window form; the first settle took the form that starts them."""
    store, db = make_fake_store()
    workspace = store.create_workspace("owner", "chat", trial_credit_microdollars=5_000_000)
    _, key = store.create_api_key(
        workspace_id=workspace.id, creator_user_id="member", name="overrun-synthetic",
        limit_microdollars=OVERRUN_LIMIT, include_byok_in_limit=True, **kind,
    )
    configure_store(store)
    client = TestClient(create_app(Settings(environment="test"), configure_store_arg=False,
                                   init_observability=False))
    request = {"api_key_hash": key.hash, "model": "anthropic/claude-opus-4.7",
               "estimated_input_tokens": 20_000, "max_tokens": 1_024}

    def rows() -> tuple[int, int]:
        mine = [row for (key_hash, _shard), row in db.typed["tr_key_limit"].items() if key_hash == key.hash]
        return sum(row["usage"] for row in mine), sum(row["reserved"] for row in mine)

    def settle(authorization_id: str, request_id: str, input_tokens: int, output_tokens: int) -> int:
        settled = client.post("/v1/internal/gateway/settle", json={
            "authorization_id": authorization_id, "actual_input_tokens": input_tokens,
            "actual_output_tokens": output_tokens, "request_id": request_id, "elapsed_seconds": 1.0,
        })
        assert settled.status_code == 200, settled.text
        return int(settled.json()["data"]["cost_microdollars"])

    small = client.post("/v1/internal/gateway/authorize", json={
        **request, "estimated_input_tokens": 10, "max_tokens": 10, "idempotency_key": "small",
    })
    assert small.status_code == 200, small.text
    # It settles below its hold, so booking the hold for the charge would show.
    first = settle(small.json()["data"]["authorization_id"], "small", 5, 5)
    assert 0 < first < small.json()["data"]["estimated_cost_microdollars"] and rows() == (first, 0)

    authorized = client.post("/v1/internal/gateway/authorize", json={**request, "idempotency_key": "overrun"})
    assert authorized.status_code == 200, authorized.text
    estimate = authorized.json()["data"]["estimated_cost_microdollars"]
    assert 0 < first + estimate < OVERRUN_LIMIT and rows() == (first, estimate)
    charged = settle(authorized.json()["data"]["authorization_id"], "overrun", 4 * 20_000, 1_024)
    assert first + charged > OVERRUN_LIMIT > first + estimate
    assert rows() == (first + charged, 0)
    refused = client.post("/v1/internal/gateway/authorize", json={**request, "idempotency_key": "after"})
    assert refused.status_code == 402, refused.text
    assert rows() == (first + charged, 0)


@pytest.mark.parametrize(
    ("value", "kept_off"),
    [(True, True), (False, False), (None, True), ("false", True), ("true", True), (0, True), (1, True), ([], True)],
)
def test_the_pilot_keeps_a_key_python_admits_off_a_lease(value: Any, kept_off: bool) -> None:
    """Anything but False keeps the key off Python's lease, at the cap's
    place (key_cap), under every mode of the key windows, as the edge keeps
    it out as key_limit; False leaves an uncapped key as it was."""
    key = _key(python_admission_only=value)
    assert fd.pilot_key_python_only(key) is kept_off
    for mode in ("off", "alert", "enforce"):
        assert fd.pilot_key_capped(mode, key) is kept_off, mode


def test_a_body_stored_before_the_field_reads_as_false() -> None:
    """A key stored before the field has no python_admission_only in its
    body: Python reads False, as Go reads it absent (facts_test.go)."""
    body = json.loads(json_body(_key(limit_microdollars=5)))
    assert body.pop("python_admission_only") is False
    key = decode_auth_record(json.dumps(body), ApiKey)
    assert key.python_admission_only is False
    assert fd.pilot_key_python_only(key) is False


def test_every_key_creator_stores_the_field() -> None:
    """Every create_api_key, and the key stores' create under them, takes
    python_admission_only beside budget_strict, False unless the caller says
    otherwise, and builds or forwards the key with it; the memory and Spanner
    stores keep it."""
    found = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef) or node.name not in {"create_api_key", "create"}:
                continue
            params = {a.arg for a in node.args.args + node.args.kwonlyargs}
            if "budget_strict" not in params:
                continue
            found.append(f"{path.relative_to(SRC)}:{node.name}")
            assert "python_admission_only" in params, found[-1]
            positional = node.args.posonlyargs + node.args.args
            with_defaults = positional[len(positional) - len(node.args.defaults):]
            defaults = {
                **{a.arg: d for a, d in zip(with_defaults, node.args.defaults, strict=True)},
                **{a.arg: d for a, d in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True) if d is not None},
            }
            default = defaults.get("python_admission_only")
            # A key is the edge's to answer unless its creator says otherwise.
            expected = ... if path.name == "store_protocol.py" else False
            assert isinstance(default, ast.Constant) and default.value is expected, found[-1]
            if path.name == "store_protocol.py":
                continue
            passed = [
                keyword for call in ast.walk(node) if isinstance(call, ast.Call)
                for keyword in call.keywords if keyword.arg == "python_admission_only"
            ]
            assert len(passed) == 1, found[-1]
            value = passed[0].value
            assert isinstance(value, ast.Name) and value.id == "python_admission_only", found[-1]
    assert len(found) >= 6, found
    assert "python_admission_only" in {f.name for f in dataclasses.fields(ApiKey)}

    memory = InMemoryStore()
    spanner, _db = make_fake_store()
    for store in (memory, spanner):
        workspace = store.create_workspace("owner", "w", trial_credit_microdollars=0)
        for flag in (True, False):
            _, created = store.create_api_key(workspace_id=workspace.id, creator_user_id="owner", name="k",
                                              limit_microdollars=5, python_admission_only=flag)
            again = store.get_key_by_hash(created.hash)
            assert again is not None and again.python_admission_only is flag, (type(store).__name__, flag)
        _, default = store.create_api_key(workspace_id=workspace.id, creator_user_id="owner", name="k")
        assert default.python_admission_only is False


def _soft_caps_in(rollout: str) -> str:
    # The ENV_VARS array's own entry line; a comment or note that names the setting is not it.
    [env_vars] = re.findall(r"(?ms)^ENV_VARS=\($(.*?)^\)$", rollout)
    [mode] = re.findall(r'(?m)^\s*"TR_FASTPATH_PILOT_SOFT_CAPS=([^"]*)"\s*$', env_vars)
    return mode


def _rollout_soft_caps() -> str:
    return _soft_caps_in((ROOT / "scripts" / "deploy" / "rollout.sh").read_text())


def test_the_soft_caps_mode_is_read_from_the_env_vars_entry_alone() -> None:
    rollout = (
        '# rollback: set "TR_FASTPATH_PILOT_SOFT_CAPS=off" and redeploy\n'
        "ENV_VARS=(\n"
        '  "TR_FASTPATH_PILOT_STRICT_KEYS=enforce"\n'
        '  # was "TR_FASTPATH_PILOT_SOFT_CAPS=enforce" before the edge rolled back\n'
        '  "TR_FASTPATH_PILOT_SOFT_CAPS=shadow"\n'
        ")\n"
        'echo "TR_FASTPATH_PILOT_SOFT_CAPS=enforce"\n'
    )
    assert _soft_caps_in(rollout) == "shadow"
    with pytest.raises(ValueError):
        _soft_caps_in(rollout.replace('  "TR_FASTPATH_PILOT_SOFT_CAPS=shadow"\n', ""))


def _pinned_release() -> str:
    [commit] = re.findall(r'(?m)^\s*fastpath_release\s*=\s*"([0-9a-f]{40})"', (ROOT / "infra" / "fastpath.tf").read_text())
    return commit


def _enforce_is_safe(mode: str, facts_source: str) -> bool:
    return mode != "enforce" or bool(READS_THE_FIELD.search(facts_source))


@pytest.mark.xdist_group("fastpath-pinned-source")
def test_soft_caps_enforce_needs_a_pinned_edge_that_reads_the_field() -> None:
    """While rollout.sh sets the soft caps to enforce, the edge release
    infra/fastpath.tf pins must read python_admission_only, or the edge could
    answer the chat page's member keys. Shown failing on the release pinned
    when the field was added, and holding on this tree's parser."""
    working = (ROOT / FACTS).read_text()
    before = _source_at(RELEASE_BEFORE_THE_FIELD, FACTS)
    assert READS_THE_FIELD.search(working)
    assert "python_admission_only" not in before
    assert _enforce_is_safe("enforce", working)
    assert not _enforce_is_safe("enforce", before)
    assert _enforce_is_safe("shadow", before) and _enforce_is_safe("off", before)
    mode = _rollout_soft_caps()
    assert mode in {"off", "shadow", "enforce"}
    assert _enforce_is_safe(mode, _source_at(_pinned_release(), FACTS)), (
        "TR_FASTPATH_PILOT_SOFT_CAPS=enforce needs an edge release that reads python_admission_only "
        "pinned in infra/fastpath.tf first"
    )
