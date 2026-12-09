"""ApiKey.python_admission_only: a key whose every request Python admits.

The fast path edge reads the field (gwstate.ParseKey: key_limit when true,
with a cap or without, key_shape for anything but a JSON bool) and answers no
request on such a key under any fastpath_pilot_soft_caps mode; Python's pilot
keeps it off a lease (fastpath_frontdoor.pilot_key_python_only). So Python's
authorize admits every request and holds its estimate in the key's rows,
where a member's reissue on the chat page counts it. Every chat page key
carries the field (routes/internal/chat_browser_key.py). The Go side is
tested in fastpath/internal/gwstate/facts_test.go and
fastpath/internal/edge/softcap_test.go.

An edge release from before the field ignores it, as it ignores every field
it does not name. Under the soft caps' off and shadow it still answers no
capped key; under enforce it could. So enforce needs a pinned release that
reads the field, and no live chat key issued before every chat key carried
it: the last two tests here hold CI to both.
"""

from __future__ import annotations

import ast
import dataclasses
import datetime as dt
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
from trusted_router.routes.internal.chat_browser_key import CHAT_BROWSER_KEY_TTL_DAYS
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.storage import InMemoryStore, configure_store
from trusted_router.storage_codec import json_body
from trusted_router.storage_gcp_authorize import (
    AuthorizeOutcome,
    SettleOutcome,
    authorize_atomic,
    settle_atomic,
)
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
from trusted_router.storage_gcp_key_escrow import rebalance_key_limit_headroom
from trusted_router.storage_models import ApiKey, CreditAccount, Workspace, decode_auth_record
from trusted_router.strict_budget import strict_budget_slot

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "trusted_router"
FACTS = "fastpath/internal/gwstate/facts.go"
# A Go literal or comment. Matched left to right, so a quote inside a comment
# and a "//" inside a string are each read as what they are.
GO_LITERAL_OR_COMMENT = re.compile(
    r'"(?:\\.|[^"\\\n])*"|`[^`]*`|\'(?:\\.|[^\'\\\n])+\'|//[^\n]*|/\*.*?\*/', re.DOTALL,
)
# A .boolean call on any receiver whose argument is one string literal, which
# _go_code has numbered.
BOOLEAN_READ = re.compile(r'\b[A-Za-z_]\w*\.boolean\(\s*"(\d+)"\s*\)')
PARSE_KEY = re.compile(r'\bfunc\s+ParseKey\s*\(')
# The release pinned when the field was added, which does not read it.
RELEASE_BEFORE_THE_FIELD = "98a89d9e2e13aa5cbfba4b2c5487a5f58a88abfa"
# The chat page sends up to four requests at once and a fusion panel up to
# eight sub-calls, all on one key.
FAN_OUT = 4 + 8
# The last day a chat key without python_admission_only can be live. Chat
# keys issued before every chat key carried the field have none (an owner's
# or admin's lives CHAT_BROWSER_KEY_TTL_DAYS, a member's 24 hours), and under
# the soft caps' enforce the edge could answer requests on them that reach
# their counters only when they settle. It is the UTC day the release that
# marks every chat key finished deploying on every control plane that issues
# chat keys, plus CHAT_BROWSER_KEY_TTL_DAYS; enforce can go on the day after.
# Only GCP's trusted-router services issue them: AWS and Azure run the
# observer surface, which does not mount chat key issuance. #3228's GCP
# deploy finished on 2026-12-06 (UTC), its verify and finalize steps passing
# by 19:09Z, and every region has served revisions built from #3228's merge
# or a later main since. If a release without #3228 ever serves chat key
# issuance again (a rollback), move this to the UTC day that release stops
# serving plus CHAT_BROWSER_KEY_TTL_DAYS.
UNMARKED_CHAT_KEYS_LIVE_UNTIL: dt.date | None = dt.date(2027, 1, 5)
# The day the change that marks every chat key was written. It deploys no
# earlier, so the last unmarked chat key lives at least until this day plus
# CHAT_BROWSER_KEY_TTL_DAYS.
EVERY_CHAT_KEY_MARKED_NO_EARLIER_THAN = dt.date(2026, 12, 6)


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


SHARDED_LIMIT = 100_000


@pytest.mark.parametrize("shards", [1, 2])
def test_a_settled_overrun_on_one_shard_leaves_the_other_shards_share(shards: int) -> None:
    """A key that is not strict takes its workspace's credit shard count
    (SpannerStore.create_api_key), and its lifetime limit is split into
    per-shard sub-budgets that admit on their own
    (storage_gcp_counters.partition_key_limit). So an overrun already settled
    on one shard does not come out of another shard's share. A member key
    in a workspace on two shards, limit 100,000 split 50,000 each: a request
    holds 10,000 on shard 0 and settles at 60,000; then a request of 50,000,
    trying shard 0 first, is admitted on shard 1 and settles in full. The
    key has spent 110,000, past the limit by 10,000, although no request was
    in flight at its last admission. The bound counts each shard's own
    in-flight overruns: limit plus shard 0's 50,000. A key on one shard, as
    every strict key is, refuses that second request: its one budget has
    40,000 left, and spending that brings it to the limit exactly. A rebalance (rebalance_key_limit_headroom) moves escrow only
    within what every shard has left, so it refuses the next request too."""
    store, database = make_fake_store()
    workspace_id = "ws_synthetic_shards"
    store._write_entity("workspace", workspace_id, Workspace(
        id=workspace_id, name="shards", owner_user_id="owner", billing_paused=True,
    ))
    store._write_entity("credit", workspace_id, CreditAccount(workspace_id=workspace_id, shard_count=shards))
    for shard in range(shards):
        database.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace_id, shard)] = {
            "workspace_id": workspace_id, "shard": shard, "total_credits": 1_000_000,
            "total_usage": 0, "reserved": 0, "source_updated_at": None, "updated_at": None,
        }
    _, key = store.create_api_key(
        workspace_id=workspace_id, creator_user_id="member", name="chat-browser-synthetic",
        limit_microdollars=SHARDED_LIMIT, include_byok_in_limit=True, python_admission_only=True,
    )
    assert key.usage_shard_count == shards and key.budget_strict is False
    rows = database.typed[KEY_LIMIT_TABLE]
    assert [rows[(key.hash, shard)]["limit_micro"] for shard in range(shards)] == [SHARDED_LIMIT // shards] * shards

    def authorize(name: str, estimate: int) -> dict[str, Any]:
        return authorize_atomic(
            store._database, store._param_types, workspace_id=workspace_id, key_hash=key.hash,
            estimate=estimate, has_credit_candidate=True, reservation_usage_type="Credits",
            idempotency_scope=name, idempotency_fingerprint=name, expires_at="2026-12-31T00:00:00Z",
            build_auth_body=lambda authorization_id, reservation_id: json.dumps(
                {"id": authorization_id, "credit_reservation_id": reservation_id}),
            key_shard_candidates=tuple(range(shards)),
        )

    def settle(result: dict[str, Any], actual: int) -> None:
        settled = settle_atomic(store._database, store._param_types, reservation_id=result["reservation_id"],
                                actual_micro=actual, settled_usage_type="Credits", success=True)
        assert settled["outcome"] == SettleOutcome.SETTLED

    def spent() -> int:
        return sum(rows[(key.hash, shard)]["usage"] for shard in range(shards))

    first = authorize("first", 10_000)
    assert first["outcome"] == AuthorizeOutcome.ACCEPTED and first["key_shard"] == 0
    settle(first, 60_000)
    second = authorize("second", 50_000)
    if shards == 1:
        assert second["outcome"] == AuthorizeOutcome.KEY_LIMIT_EXCEEDED
        rest = authorize("rest", SHARDED_LIMIT - 60_000)  # what the one budget has left
        assert rest["outcome"] == AuthorizeOutcome.ACCEPTED
        settle(rest, SHARDED_LIMIT - 60_000)
        assert spent() == SHARDED_LIMIT
    else:
        assert second["outcome"] == AuthorizeOutcome.ACCEPTED and second["key_shard"] == 1
        settle(second, 50_000)
        assert spent() == SHARDED_LIMIT + 10_000 <= SHARDED_LIMIT + (60_000 - 10_000)
        assert not rebalance_key_limit_headroom(
            store._database, store._param_types, key_hash=key.hash, shard_count=shards,
            estimate=1, preferred_shard=0,
        )
    assert authorize("next", 1)["outcome"] == AuthorizeOutcome.KEY_LIMIT_EXCEEDED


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


def _go_code(source: str) -> tuple[str, list[str]]:
    """The source with comments dropped, raw strings and runes emptied, and
    each interpreted string replaced by its number in the returned list of
    their texts. Nothing inside a literal is then code: not a call, a brace,
    or a comment marker."""
    texts: list[str] = []

    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.startswith('"'):
            texts.append(token[1:-1])
            return f'"{len(texts) - 1}"'
        if token.startswith("`"):
            return "``"
        if token.startswith("'"):
            return "' '"
        return " "

    return GO_LITERAL_OR_COMMENT.sub(replace, source), texts


def _parse_key_body(code: str) -> str:
    """ParseKey's body in literal-free code: from the first brace after its
    parameter and result lists to the brace that closes it."""
    match = PARSE_KEY.search(code)
    if match is None:
        return ""
    depth, index = 1, match.end()
    while index < len(code) and (depth or code[index] != "{"):
        depth += {"(": 1, ")": -1}.get(code[index], 0)
        index += 1
    start, depth = index, 0
    for index in range(start, len(code)):
        depth += {"{": 1, "}": -1}.get(code[index], 0)
        if depth == 0:
            return code[start:index + 1]
    return ""


def _parser_reads_the_field(facts_source: str) -> bool:
    """ParseKey itself calls .boolean("python_admission_only"), in code: not
    in a comment, not inside another literal, not in another function."""
    code, texts = _go_code(facts_source)
    return any(
        texts[int(read.group(1))] == "python_admission_only"
        for read in BOOLEAN_READ.finditer(_parse_key_body(code))
    )


def _enforce_is_safe(mode: str, facts_source: str) -> bool:
    return mode != "enforce" or _parser_reads_the_field(facts_source)


def _parse_key(*lines: str) -> str:
    return "func ParseKey(body string) KeyFacts {\n" + "".join(f"\t{line}\n" for line in lines) + "}\n"


@pytest.mark.parametrize(("source", "reads"), [
    (_parse_key('pythonOnly, ok := f.boolean("python_admission_only")'), True),
    (_parse_key('pythonOnly, ok := body.boolean( "python_admission_only" )'), True),
    (_parse_key('u := "http://x"', 'pythonOnly, ok := f.boolean("python_admission_only")'), True),
    (_parse_key("quote := '\"'", 'pythonOnly, ok := f.boolean("python_admission_only")'), True),
    (_parse_key('closing := "}"', 'pythonOnly, ok := f.boolean("python_admission_only")'), True),
    (_parse_key('// pythonOnly, ok := f.boolean("python_admission_only")'), False),
    (_parse_key('/* pythonOnly, ok :=', ' f.boolean("python_admission_only") */'), False),
    (_parse_key('x := 1 // later: f.boolean("python_admission_only")'), False),
    (_parse_key('name := "python_admission_only"'), False),
    (_parse_key('doc := `f.boolean("python_admission_only")`'), False),
    (_parse_key('doc := "f.boolean(\\"python_admission_only\\")"'), False),
    (_parse_key('pythonOnly, ok := f.boolean("python_admission_only_v2")'), False),
    (_parse_key("return KeyFacts{}") + 'func other(f fields) {\n\tf.boolean("python_admission_only")\n}\n', False),
    ('func other(f fields) {\n\tf.boolean("python_admission_only")\n}\n', False),
    (
        'func ParseKey(body string, read func(string) bool) KeyFacts {\n'
        '\tf.boolean("python_admission_only")\n}\n',
        True,
    ),
    ('func ParseKey(opts struct{ strict bool }) KeyFacts {\n\tf.boolean("python_admission_only")\n}\n', True),
    ('func ParseKey(f fields) KeyFacts {return f.boolean("python_admission_only")}', True),
    ('func ParseKey(f fields) KeyFacts {\n\tf.boolean("python_admission_only")\n', False),
    ("func ParseKey(f fields", False),
])
def test_the_guard_reads_the_field_in_parse_key_code_alone(source: str, reads: bool) -> None:
    """A .boolean read of the field's own literal, on any receiver, inside
    ParseKey (whose parameters may hold parentheses and braces); never one
    in a comment, inside a raw or interpreted string, in another function,
    or in a ParseKey whose body never closes."""
    assert _enforce_is_safe("enforce", source) is reads


def test_the_guards_code_view_sets_each_literal_and_comment_aside() -> None:
    """Comments become a space, so no two tokens join; raw strings and runes
    are emptied; each interpreted string becomes its number."""
    code, texts = _go_code('a := "x"+`y`+\'z\' // c\nb := "w"/* d */+c')
    assert code == 'a := "0"+``+\' \'  \nb := "1" +c'
    assert texts == ["x", "w"]


@pytest.mark.xdist_group("fastpath-pinned-source")
def test_soft_caps_enforce_needs_a_pinned_edge_that_reads_the_field() -> None:
    """While rollout.sh sets the soft caps to enforce, the edge release
    infra/fastpath.tf pins must read python_admission_only, or the edge could
    answer the chat page's keys. Shown failing on the release pinned
    when the field was added, and holding on this tree's parser."""
    working = (ROOT / FACTS).read_text()
    before = _source_at(RELEASE_BEFORE_THE_FIELD, FACTS)
    assert _parser_reads_the_field(working)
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


def _unmarked_chat_keys_gone(mode: str, live_until: dt.date | None, today: dt.date) -> bool:
    return mode != "enforce" or (live_until is not None and live_until < today)


def _last_day_can_be(live_until: dt.date | None) -> bool:
    """Unset, or no earlier than this change's day plus a manager key's life."""
    earliest = EVERY_CHAT_KEY_MARKED_NO_EARLIER_THAN + dt.timedelta(days=CHAT_BROWSER_KEY_TTL_DAYS)
    return live_until is None or live_until >= earliest


TODAY = dt.date(2027, 2, 1)


@pytest.mark.parametrize(("mode", "live_until", "gone"), [
    ("off", None, True),
    ("shadow", None, True),
    ("enforce", None, False),
    ("enforce", TODAY + dt.timedelta(days=1), False),
    ("enforce", TODAY, False),
    ("enforce", TODAY - dt.timedelta(days=1), True),
])
def test_the_expiry_gate_opens_only_the_day_after_the_last_unmarked_chat_key(
    mode: str, live_until: dt.date | None, gone: bool,
) -> None:
    """Off and shadow need nothing. Enforce needs the last day set, and
    past: on that day an unmarked key can still be live."""
    assert _unmarked_chat_keys_gone(mode, live_until, TODAY) is gone


@pytest.mark.parametrize(("live_until", "can_be"), [
    (None, True),
    (dt.date(2027, 1, 4), False),
    (dt.date(2027, 1, 5), True),
    (dt.date(2027, 1, 6), True),
])
def test_the_last_day_is_no_earlier_than_a_manager_keys_life_after_this_change(
    live_until: dt.date | None, can_be: bool,
) -> None:
    """This change was written on 2026-12-06 and a manager's chat key lives
    30 days, so the last unmarked key can be live until 2027-01-05 at the
    earliest."""
    assert _last_day_can_be(live_until) is can_be


def test_soft_caps_enforce_waits_for_every_unmarked_chat_key_to_expire() -> None:
    """While rollout.sh sets the soft caps to enforce, every chat key issued
    without python_admission_only must have expired, or the edge could
    answer requests on one that a member's count sees only once they settle.
    Under off and shadow the edge answers no capped key, and every chat key
    is capped, so Python holds every request on those keys too. The last
    day can be no earlier than this change's day plus a manager key's life."""
    assert _last_day_can_be(UNMARKED_CHAT_KEYS_LIVE_UNTIL)
    mode = _rollout_soft_caps()
    assert mode in {"off", "shadow", "enforce"}
    today = dt.datetime.now(dt.UTC).date()
    assert _unmarked_chat_keys_gone(mode, UNMARKED_CHAT_KEYS_LIVE_UNTIL, today), (
        "TR_FASTPATH_PILOT_SOFT_CAPS=enforce waits for every chat key issued without python_admission_only "
        f"to expire: UNMARKED_CHAT_KEYS_LIVE_UNTIL is {UNMARKED_CHAT_KEYS_LIVE_UNTIL} and today is {today} "
        "(UTC); turn enforce on only after that day. If it is None, set it in "
        "tests/test_fastpath_python_admission_only.py to the UTC day the release that marks every chat key "
        f"finished deploying on every control plane that issues chat keys plus {CHAT_BROWSER_KEY_TTL_DAYS} days"
    )
