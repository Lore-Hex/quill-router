"""Tests for /internal/chat/issue-browser-key.

The endpoint backs the public /chat playground's auto-key-issuance
flow. See src/trusted_router/routes/internal/chat_browser_key.py for
the full rationale.

Contract being locked:
- Session-gated (no cookie → 302 to /?reason=signin)
- Same-origin only (a missing or foreign Origin → 403, no key)
- At most CHAT_BROWSER_KEY_ISSUES_PER_DAY keys per user per workspace per
  UTC day (the next → 429, no key); other users are counted separately
- Creates a non-management ApiKey scoped to the caller's workspace
- Name follows "chat-browser-YYYYMMDD-..." convention
- Owners and admins: limit_microdollars = a lifetime $5 per key
  (5_000_000), not a daily limit; expires_at = NOW + 30d (ISO, Z suffix);
  each call mints another live key
- Everyone else: at most $5 per rolling 24 hours in total through their
  chat keys in the workspace, however often they reissue; one live chat
  key at a time; keys expire after 24 hours and carry python_admission_only
  (not budget_strict), so Python holds every request on one in its counters
- Sets tr_chat_key cookie (HttpOnly=false, path=/chat, max-age=24h)
- Returns raw key in response body
"""

from __future__ import annotations

import ast
import datetime as dt
import functools
import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.fakes.production_storage import PRODUCTION_SPANNER_STORAGE
from trusted_router.auth import is_api_key_expired
from trusted_router.config import Settings
from trusted_router.domains import configured_control_domains
from trusted_router.main import create_app
from trusted_router.routes.internal import chat_browser_key as chat_key_module
from trusted_router.routes.internal.chat_browser_key import (
    CHAT_BROWSER_KEY_COOKIE_MAX_AGE,
    CHAT_BROWSER_KEY_COOKIE_NAME,
    CHAT_BROWSER_KEY_ISSUES_PER_DAY,
    CHAT_BROWSER_KEY_LIMIT_MICRODOLLARS,
    CHAT_BROWSER_KEY_TTL_DAYS,
)
from trusted_router.spend_windows import KeyLimitExceeded
from trusted_router.storage import STORE, InMemoryStore
from trusted_router.storage_codec import json_body
from trusted_router.storage_models import Member

# The browser's Origin for TestClient's default base URL. Local and test
# environments compare against the request's own base URL.
SAME_ORIGIN = {"origin": "http://testserver"}
ISSUE_PATH = "/internal/chat/issue-browser-key"


def _console_client() -> tuple[TestClient, str, str]:
    """Build a test client with an active console session cookie set.

    Returns (client, user_id, workspace_id) so tests can assert
    against the storage side too.
    """
    settings = Settings(environment="local")
    app = create_app(settings, init_observability=False)
    client = TestClient(app)
    user = STORE.ensure_user("chat-browser-test@example.com")
    workspaces = STORE.list_workspaces_for_user(user.id)
    workspace_id = workspaces[0].id
    raw_token, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="chat-browser-test@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_token)
    client.headers.update(SAME_ORIGIN)
    return client, user.id, workspace_id


@pytest.fixture
def one_utc_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the limiter's clock so a run that crosses UTC midnight cannot
    land two issuances in different daily buckets."""
    original_hit = InMemoryStore.hit_rate_limit

    def same_day(self: InMemoryStore, **kwargs: Any) -> Any:
        return original_hit(self, **{**kwargs, "now": dt.datetime(2026, 11, 16, 12, tzinfo=dt.UTC)})

    monkeypatch.setattr(InMemoryStore, "hit_rate_limit", same_day)


def test_issue_chat_browser_key_requires_session() -> None:
    """No tr_session cookie → 302 to /?reason=signin. The chat client's
    fetch catches the redirect (or specifically a 401/302 with that
    Location) and pops the existing sign-in modal."""
    settings = Settings(environment="local")
    app = create_app(settings, init_observability=False)
    client = TestClient(app)
    resp = client.post(
        "/internal/chat/issue-browser-key", follow_redirects=False
    )
    assert resp.status_code == 302
    assert resp.headers["location"] == "/?reason=signin"


def test_issue_chat_browser_key_creates_scoped_key_and_sets_cookie() -> None:
    """The happy path — POST with session creates the right-shaped
    ApiKey and returns it via body + tr_chat_key cookie."""
    client, user_id, workspace_id = _console_client()

    before_count = len(STORE.list_keys(workspace_id))
    resp = client.post("/internal/chat/issue-browser-key")
    assert resp.status_code == 200, resp.text

    body = resp.json()["data"]
    assert body["raw_key"].startswith("sk-tr-")
    assert body["name"].startswith("chat-browser-")
    # Today's YYYYMMDD prefix should appear in the name
    today = dt.datetime.now(dt.UTC).strftime("%Y%m%d")
    assert today in body["name"]
    assert body["limit_microdollars"] == CHAT_BROWSER_KEY_LIMIT_MICRODOLLARS
    assert body["expires_at"].endswith("Z")  # ISO Z-suffixed UTC

    # ApiKey row exists in storage with the documented shape
    after_keys = STORE.list_keys(workspace_id)
    assert len(after_keys) == before_count + 1
    issued = next(k for k in after_keys if k.hash == body["key_hash"])
    assert issued.workspace_id == workspace_id
    assert issued.creator_user_id == user_id
    assert issued.management is False  # browser keys must NEVER be mgmt
    assert issued.limit_microdollars == CHAT_BROWSER_KEY_LIMIT_MICRODOLLARS
    assert issued.budget_alert_only is False
    assert issued.expires_at is not None

    # Cookie is set with the right attributes for the chat client
    # bootstrap to read it once and clear it.
    set_cookie = resp.headers.get("set-cookie", "")
    assert CHAT_BROWSER_KEY_COOKIE_NAME in set_cookie
    assert body["raw_key"] in set_cookie  # raw key is the cookie value
    assert f"Max-Age={CHAT_BROWSER_KEY_COOKIE_MAX_AGE}" in set_cookie
    assert "Path=/chat" in set_cookie
    # HttpOnly is INTENTIONALLY absent — JS reads this. Confirm.
    assert "HttpOnly" not in set_cookie
    # SameSite=Lax so the redirect-back-from-OAuth flow doesn't drop it
    assert "SameSite=lax" in set_cookie or "samesite=lax" in set_cookie.lower()


def test_issue_chat_browser_key_creates_non_management_key() -> None:
    """Browser keys MUST NOT be management-tier. Management gives access
    to /v1/keys and other admin surfaces — way too much for a chat
    playground key that's lifted out into a JS-readable cookie."""
    client, _, workspace_id = _console_client()
    resp = client.post("/internal/chat/issue-browser-key")
    body = resp.json()["data"]
    key = next(k for k in STORE.list_keys(workspace_id) if k.hash == body["key_hash"])
    assert key.management is False


def test_issue_chat_browser_key_expires_at_is_30_days_out() -> None:
    """Expiry locks at 30 days. If a leaked key isn't otherwise revoked,
    natural rotation bounds long-term exposure."""
    client, _, _ = _console_client()
    resp = client.post("/internal/chat/issue-browser-key")
    body = resp.json()["data"]

    expires_at = dt.datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00"))
    now = dt.datetime.now(dt.UTC)
    delta = expires_at - now
    # Allow a few seconds of slack for the test run time
    assert (
        dt.timedelta(days=CHAT_BROWSER_KEY_TTL_DAYS, seconds=-30)
        <= delta
        <= dt.timedelta(days=CHAT_BROWSER_KEY_TTL_DAYS, seconds=30)
    )


def test_issue_chat_browser_key_multiple_calls_produce_distinct_keys() -> None:
    """Each call creates a fresh key — we don't cache raw keys server-
    side (would violate the "we only ever store hashes" invariant). The
    client preserves continuity across page refreshes via scoped
    browser storage + cookie, so this endpoint is only called when the
    current user/workspace has no reusable browser key or when a stale
    key rotates."""
    client, _, workspace_id = _console_client()
    resp1 = client.post("/internal/chat/issue-browser-key")
    resp2 = client.post("/internal/chat/issue-browser-key")
    assert resp1.status_code == 200
    assert resp2.status_code == 200
    body1 = resp1.json()["data"]
    body2 = resp2.json()["data"]
    # Different keys
    assert body1["raw_key"] != body2["raw_key"]
    assert body1["key_hash"] != body2["key_hash"]
    # Both belong to the same workspace
    keys = STORE.list_keys(workspace_id)
    hashes = {k.hash for k in keys}
    assert body1["key_hash"] in hashes
    assert body2["key_hash"] in hashes


def test_issue_chat_browser_key_secure_flag_in_production() -> None:
    """In production env the Secure flag is set so the cookie is never
    sent over plain HTTP. In local env it's omitted so http://127.0.0.1
    dev still works."""
    # Production app
    prod_settings = Settings(
        environment="production",
        service_surface="control",
        attribution_cookie_secret="attribution-cookie-secret-for-control-test",  # noqa: S106
        stripe_webhook_secret="w",  # noqa: S106 - test fixture.
        stripe_secret_key="s",  # noqa: S106 - test fixture.
        sentry_dsn="https://example@example.ingest.sentry.io/1",
        aws_access_key_id="test-access-key",
        aws_secret_access_key="test-secret-key",  # noqa: S106 - test fixture.
        ses_from_email="noreply@example.com",
        **PRODUCTION_SPANNER_STORAGE,
        byok_kms_key_name=(
            "projects/test/locations/us-central1/keyRings/trusted-router/cryptoKeys/byok-envelope"
        ),
    )
    # Construct the app with prod settings but mock storage so this test
    # doesn't need a real Spanner. We exercise just the cookie-shape
    # behavior.
    app = create_app(prod_settings, init_observability=False, configure_store_arg=False)
    client = TestClient(app)
    # Build a session against the in-memory store
    user = STORE.ensure_user("chat-browser-prod-test@example.com")
    raw_token, _ = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label="chat-browser-prod-test@example.com",
        ttl_seconds=3600,
        state="active",
    )
    client.cookies.set("tr_session", raw_token)
    # Production compares against the control-plane origin, not the Host.
    origin = f"https://{configured_control_domains(prod_settings)[0]}"
    resp = client.post("/internal/chat/issue-browser-key", headers={"origin": origin})
    assert resp.status_code == 200, resp.text
    set_cookie = resp.headers.get("set-cookie", "")
    assert CHAT_BROWSER_KEY_COOKIE_NAME in set_cookie
    assert "Secure" in set_cookie or "secure" in set_cookie.lower()


def _chat_keys(workspace_id: str) -> list[Any]:
    return [k for k in STORE.list_keys(workspace_id) if k.name.startswith("chat-browser-")]


def test_issue_chat_browser_key_refuses_past_the_daily_cap(one_utc_day: None) -> None:
    """Thirty a day per user per workspace, then 429 with no key created and
    no cookie set."""
    client, user_id, workspace_id = _console_client()
    for _ in range(CHAT_BROWSER_KEY_ISSUES_PER_DAY):
        assert client.post(ISSUE_PATH).status_code == 200
    assert len(_chat_keys(workspace_id)) == CHAT_BROWSER_KEY_ISSUES_PER_DAY == 30

    refused = client.post(ISSUE_PATH)
    assert refused.status_code == 429, refused.text
    assert int(refused.headers["Retry-After"]) >= 1
    assert refused.headers["X-RateLimit-Limit"] == "30"
    assert CHAT_BROWSER_KEY_COOKIE_NAME not in refused.headers.get("set-cookie", "")
    assert len(_chat_keys(workspace_id)) == 30

    # A new session for the same user does not reset the count.
    raw_token, _ = STORE.create_auth_session(
        user_id=user_id, provider="google", label="second-session",
        ttl_seconds=3600, state="active",
    )
    client.cookies.set("tr_session", raw_token)
    assert client.post(ISSUE_PATH).status_code == 429
    assert len(_chat_keys(workspace_id)) == 30


def test_issue_chat_browser_key_limit_is_per_user(one_utc_day: None) -> None:
    """One user exhausting the day's keys leaves another member of the same
    workspace unaffected."""
    client, _, workspace_id = _console_client()
    for _ in range(CHAT_BROWSER_KEY_ISSUES_PER_DAY):
        assert client.post(ISSUE_PATH).status_code == 200
    assert client.post(ISSUE_PATH).status_code == 429

    member = STORE.add_members(workspace_id, ["chat-member@example.com"], role="member")[0]
    raw_token, _ = STORE.create_auth_session(
        user_id=member.user_id, provider="google", label="chat-member",
        ttl_seconds=3600, workspace_id=workspace_id, state="active",
    )
    client.cookies.set("tr_session", raw_token)
    resp = client.post(ISSUE_PATH)
    assert resp.status_code == 200, resp.text
    issued = next(k for k in STORE.list_keys(workspace_id) if k.hash == resp.json()["data"]["key_hash"])
    assert issued.creator_user_id == member.user_id
    assert len(_chat_keys(workspace_id)) == CHAT_BROWSER_KEY_ISSUES_PER_DAY + 1


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"origin": "null"},
        {"origin": "https://evil.example"},
        {"origin": "http://testserver.evil.example"},
        {"origin": "https://testserver"},
    ],
    ids=["missing", "null", "foreign", "suffix", "scheme"],
)
def test_issue_chat_browser_key_refuses_cross_origin(headers: dict[str, str]) -> None:
    """Another site cannot mint a key with a signed-in visitor's cookie."""
    client, _, workspace_id = _console_client()
    client.headers.pop("origin")
    resp = client.post(ISSUE_PATH, headers=headers)
    assert resp.status_code == 403, resp.text
    assert CHAT_BROWSER_KEY_COOKIE_NAME not in resp.headers.get("set-cookie", "")
    assert _chat_keys(workspace_id) == []


def test_issue_chat_browser_key_fails_closed_when_the_limiter_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(self: InMemoryStore, **_kwargs: Any) -> Any:
        raise RuntimeError("limiter storage unavailable")

    monkeypatch.setattr(InMemoryStore, "hit_rate_limit", broken)
    client, _, workspace_id = _console_client()
    resp = client.post(ISSUE_PATH)
    assert resp.status_code == 503
    assert "limiter storage" not in resp.text
    assert _chat_keys(workspace_id) == []


# ── Members: at most $5 per rolling 24 hours through chat keys ──────────

DOLLAR = 1_000_000
ALLOWANCE = 5 * DOLLAR


def _member_client(client: TestClient, workspace_id: str, email: str = "chat-member@example.com",
                   role: str = "member") -> tuple[TestClient, str]:
    """A second signed-in client on the same app for a non-owner of the
    workspace. Returns (client, user_id)."""
    member = STORE.add_members(workspace_id, [email], role=role)[0]
    raw_token, _ = STORE.create_auth_session(
        user_id=member.user_id, provider="google", label=email,
        ttl_seconds=3600, workspace_id=workspace_id, state="active",
    )
    other = TestClient(client.app)
    other.cookies.set("tr_session", raw_token)
    other.headers.update(SAME_ORIGIN)
    return other, member.user_id


def _spend(key_hash: str, amount: int) -> int:
    """Spend up to ``amount`` through a key the way the gateway admits it:
    nothing when the key is disabled or expired (gateway.py answers 401),
    otherwise a hold against the key's lifetime limit (KeyLimitExceeded when
    it does not fit), settled at the full amount. Returns what was spent."""
    key = STORE.get_key_by_hash(key_hash)
    if key is None or key.disabled or is_api_key_expired(key.expires_at):
        return 0
    try:
        held = STORE.reserve_key_limit(key_hash, amount, usage_type="Credits").reserved_microdollars
    except KeyLimitExceeded:
        return 0
    STORE.settle_key_limit(key_hash, held, amount, usage_type="Credits")
    STORE.api_keys.add_usage(key_hash, amount, is_byok=False)
    return amount


def _spend_everything(key_hashes: list[str]) -> int:
    """Try to spend as much as possible through every key ever issued, in
    cent steps, the way a churning client would."""
    total = 0
    for key_hash in key_hashes:
        while _spend(key_hash, 10_000):
            total += 10_000
    return total


def _live_chat_keys(workspace_id: str, user_id: str) -> list[Any]:
    return [
        k for k in _chat_keys(workspace_id)
        if k.creator_user_id == user_id and not k.disabled and not is_api_key_expired(k.expires_at)
    ]


@pytest.fixture
def no_issuance_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lift the daily issuance cap so a test shows the spend allowance
    holding on its own, however many times a member reissues."""
    monkeypatch.setattr(chat_key_module, "CHAT_BROWSER_KEY_ISSUES_PER_DAY", 1_000)


def test_member_churn_cannot_spend_more_than_5_dollars_in_24_hours(no_issuance_cap: None) -> None:
    """Mint, spend close to $5, mint again and again: the member's total
    through all their chat keys stays at $5, superseded keys are refused,
    and once the allowance is spent a new key is refused."""
    owner, _, workspace_id = _console_client()
    member, member_id = _member_client(owner, workspace_id)

    first = member.post(ISSUE_PATH)
    assert first.status_code == 200, first.text
    first_key = first.json()["data"]
    assert first_key["limit_microdollars"] == ALLOWANCE
    expires_at = dt.datetime.fromisoformat(first_key["expires_at"].replace("Z", "+00:00"))
    assert dt.timedelta(hours=23, minutes=59) < expires_at - dt.datetime.now(dt.UTC) <= dt.timedelta(hours=24)
    issued = [first_key["key_hash"]]
    spent = _spend(first_key["key_hash"], 4_900_000)
    assert spent == 4_900_000

    second = member.post(ISSUE_PATH)
    assert second.status_code == 200, second.text
    assert second.json()["data"]["limit_microdollars"] == 100_000
    issued.append(second.json()["data"]["key_hash"])
    # The superseded key is disabled: its remaining $0.10 cannot be spent.
    assert STORE.get_key_by_hash(first_key["key_hash"]).disabled is True
    assert _spend(first_key["key_hash"], 10_000) == 0
    assert [k.hash for k in _live_chat_keys(workspace_id, member_id)] == [issued[-1]]

    statuses = []
    for _ in range(12):
        spent += _spend_everything(issued)
        response = member.post(ISSUE_PATH)
        statuses.append(response.status_code)
        if response.status_code == 200:
            issued.append(response.json()["data"]["key_hash"])
        assert len(_live_chat_keys(workspace_id, member_id)) <= 1
    spent += _spend_everything(issued)

    assert spent == ALLOWANCE
    assert statuses == [429] * 12
    # A refusal creates no key and leaves the member's current key alone.
    assert len(_chat_keys(workspace_id)) == len(issued) == 2
    assert [k.hash for k in _live_chat_keys(workspace_id, member_id)] == [issued[-1]]
    refused = member.post(ISSUE_PATH)
    assert refused.status_code == 429
    assert "$5 chat allowance for the last 24 hours" in refused.json()["error"]["message"]
    # Every key the member ever held, live counters included, adds up to $5.
    total = sum(
        s.usage_microdollars + s.byok_usage_microdollars + s.reserved_microdollars
        for s in STORE.list_api_keys_with_usage(workspace_id)
        if s.api_key.creator_user_id == member_id
    )
    assert total == ALLOWANCE


def test_member_reissue_counts_holds_still_in_flight(no_issuance_cap: None) -> None:
    """A hold on the superseded key (a request still running) counts against
    the allowance as if spent."""
    owner, _, workspace_id = _console_client()
    member, _ = _member_client(owner, workspace_id)
    first = member.post(ISSUE_PATH).json()["data"]["key_hash"]
    assert STORE.reserve_key_limit(first, 3 * DOLLAR, usage_type="Credits").reserved_microdollars == 3 * DOLLAR
    assert _spend(first, DOLLAR) == DOLLAR
    second = member.post(ISSUE_PATH)
    assert second.status_code == 200
    assert second.json()["data"]["limit_microdollars"] == DOLLAR


KEY_CAP_VECTORS = Path(__file__).resolve().parents[1] / "scripts" / "fastpath" / "key_cap_vectors.py"


@functools.lru_cache(maxsize=1)
def _key_cap_vectors() -> Any:
    """scripts/fastpath/key_cap_vectors.py, loaded once. The script clears
    every TR_ variable when imported (its own runs must not read the
    shell's); they are put back at once."""
    saved = {name: value for name, value in os.environ.items() if name.startswith("TR_")}
    try:
        spec = importlib.util.spec_from_file_location("_chat_key_cap_vectors", KEY_CAP_VECTORS)
        assert spec is not None and spec.loader is not None
        vectors = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(vectors)
    finally:
        os.environ.update(saved)
    return vectors


def _edge_reads_a_cap(key_hash: str) -> bool:
    """Whether the fast path edge reads a lifetime cap on the stored key:
    gwstate.ParseKey's reading as scripts/fastpath/key_cap_vectors.py's
    _go_facts states it, which fastpath/testdata/key_cap_vectors_v1.json
    holds the Go port to. Under fastpath_pilot_soft_caps=enforce the edge
    may answer a request on such a key itself."""
    return isinstance(_key_cap_vectors()._go_facts(json_body(STORE.get_key_by_hash(key_hash))), dict)


def test_the_edge_cap_oracle_tells_a_capped_key_from_one_python_admits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A positive control for _edge_reads_a_cap, which the member tests read
    only as false: a capped key without python_admission_only is a cap to
    the edge, and the same key with it is not. Loading the script puts back
    the TR_ variables it clears."""
    workspace = STORE.create_workspace("oracle-owner", "oracle", trial_credit_microdollars=0)
    _, plain = STORE.create_api_key(
        workspace_id=workspace.id, name="plain", creator_user_id="oracle-owner", limit_microdollars=ALLOWANCE,
    )
    _, marked = STORE.create_api_key(
        workspace_id=workspace.id, name="marked", creator_user_id="oracle-owner", limit_microdollars=ALLOWANCE,
        python_admission_only=True,
    )
    assert _edge_reads_a_cap(plain.hash) is True
    assert _edge_reads_a_cap(marked.hash) is False
    monkeypatch.setenv("TR_SYNTHETIC_SENTINEL", "kept")
    _key_cap_vectors.cache_clear()
    assert _edge_reads_a_cap(plain.hash) is True
    assert os.environ.get("TR_SYNTHETIC_SENTINEL") == "kept"


def test_member_chat_keys_python_admits_and_are_not_strict(no_issuance_cap: None) -> None:
    """Every member key, the first and each reissue, carries
    python_admission_only and is not budget_strict, so the edge reads no cap
    on it and its authorizes take no per-key strict slot."""
    owner, _, workspace_id = _console_client()
    member, _ = _member_client(owner, workspace_id)
    for _ in range(3):
        key = STORE.get_key_by_hash(member.post(ISSUE_PATH).json()["data"]["key_hash"])
        assert key.python_admission_only is True and key.budget_strict is False
        assert key.limit_microdollars is not None and not _edge_reads_a_cap(key.hash)


def test_member_reissue_counts_requests_in_flight_the_edge_could_answer(no_issuance_cap: None) -> None:
    """With soft caps enforced, the edge answers a request on a key it reads
    a cap on and writes nothing to the key's rows until the request settles
    (docs/design/fast-admission-e2-soft-caps.md). Had a member's chat key
    been such a key, a reissue would read none of its requests in flight,
    freeze it at what it saw, and mint a new key with the whole allowance,
    once per reissue. A member's key carries python_admission_only, so the
    edge reads no cap on it, every request on it is Python's hold in
    `reserved`, and the reissue counts the requests still running."""
    owner, _, workspace_id = _console_client()
    member, member_id = _member_client(owner, workspace_id)
    first = member.post(ISSUE_PATH).json()["data"]["key_hash"]
    in_flight = [DOLLAR, DOLLAR, DOLLAR]
    edge_answers = _edge_reads_a_cap(first)
    # The edge holds nothing on the key; Python's authorize holds each
    # request's estimate against the key's limit.
    held = [
        0 if edge_answers else STORE.reserve_key_limit(first, amount, usage_type="Credits").reserved_microdollars
        for amount in in_flight
    ]

    second = member.post(ISSUE_PATH)
    assert second.status_code == 200, second.text
    # The requests settle on the frozen key at their estimates: a leased
    # settle books the charge and releases no key hold (key_cap_vectors.py,
    # PINNED_SOURCE), Python's settle releases the hold it took.
    for hold, amount in zip(held, in_flight, strict=True):
        STORE.settle_key_limit(first, hold, amount, usage_type="Credits")
        STORE.api_keys.add_usage(first, amount, is_byok=False)
    spent = sum(in_flight) + _spend_everything([second.json()["data"]["key_hash"]])

    assert spent <= ALLOWANCE, {"spent": spent, "edge_reads_a_cap": edge_answers}
    assert not edge_answers
    total = sum(
        s.usage_microdollars + s.byok_usage_microdollars + s.reserved_microdollars
        for s in STORE.list_api_keys_with_usage(workspace_id)
        if s.api_key.creator_user_id == member_id
    )
    assert total == spent == ALLOWANCE


# A request on the chat page: the enclave estimates its prompt as chars/4 over
# the messages; the provider's tokenizer can count several times that (text
# that splits finer than four characters a token, tool definitions the
# estimate does not see).
OVERRUN_MODEL = "anthropic/claude-opus-4.7"
PROMPT_ESTIMATE = 20_000
PROMPT_DELIVERED = 4 * PROMPT_ESTIMATE
OUTPUT_BUDGET = 1_024


def test_member_reissue_bound_when_a_request_settles_above_its_estimate(
    no_issuance_cap: None, client: TestClient,
) -> None:
    """The allowance is exact in estimates, not in charges. Python's
    authorize holds a request's estimate against the key's limit
    (storage_gcp_counter_dml.reserve_key_statement: limit minus usage minus
    reserved must cover it), and its settle releases that hold and books the
    actual charge with no limit in its predicate (release_key_statement;
    gateway.py logs billing.settlement_exceeded_reservation and books it).
    A reissue freezes the old key at usage plus reserved and gives the new
    key the rest. So a request in flight at the reissue that settles above
    its estimate takes the member past the allowance by exactly that
    overrun: the bound is the allowance plus, for each key, the overruns of
    the requests in flight when it stopped admitting. A strict key has the
    same bound (its reserve also holds the estimate and its settle is the
    same statement) without the enclave's cap cut on streams, which Stage D
    gives only keys that are not strict (gateway.py, eligibility_enabled)."""
    owner, _, workspace_id = _console_client()
    member, member_id = _member_client(owner, workspace_id)
    first = member.post(ISSUE_PATH).json()["data"]["key_hash"]
    assert _spend(first, DOLLAR) == DOLLAR  # spent and settled before the reissue
    authorized = client.post("/v1/internal/gateway/authorize", json={
        "api_key_hash": first, "model": OVERRUN_MODEL, "estimated_input_tokens": PROMPT_ESTIMATE,
        "max_tokens": OUTPUT_BUDGET, "idempotency_key": "chat-member-overrun",
    })
    assert authorized.status_code == 200, authorized.text
    estimate = authorized.json()["data"]["estimated_cost_microdollars"]
    [held] = [s for s in STORE.list_api_keys_with_usage(workspace_id) if s.api_key.hash == first]
    assert held.reserved_microdollars == estimate > 0

    second = member.post(ISSUE_PATH)
    assert second.status_code == 200, second.text
    second_key = second.json()["data"]
    frozen = STORE.get_key_by_hash(first)
    assert frozen.disabled is True and frozen.limit_microdollars == DOLLAR + estimate
    assert second_key["limit_microdollars"] == ALLOWANCE - DOLLAR - estimate

    settled = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": authorized.json()["data"]["authorization_id"],
        "actual_input_tokens": PROMPT_DELIVERED, "actual_output_tokens": OUTPUT_BUDGET,
        "request_id": "chat-member-overrun", "elapsed_seconds": 1.0,
    })
    assert settled.status_code == 200, settled.text
    charged = settled.json()["data"]["cost_microdollars"]
    overrun = charged - estimate
    assert overrun > 0
    [old] = [s for s in STORE.list_api_keys_with_usage(workspace_id) if s.api_key.hash == first]
    assert old.usage_microdollars == DOLLAR + charged > frozen.limit_microdollars
    assert old.reserved_microdollars == 0

    assert _spend(second_key["key_hash"], second_key["limit_microdollars"]) == ALLOWANCE - DOLLAR - estimate
    assert _spend(second_key["key_hash"], 1) == 0
    total = sum(
        s.usage_microdollars + s.byok_usage_microdollars + s.reserved_microdollars
        for s in STORE.list_api_keys_with_usage(workspace_id)
        if s.api_key.creator_user_id == member_id
    )
    assert total == ALLOWANCE + overrun


SRC = Path(__file__).resolve().parents[1] / "src" / "trusted_router"
# Every store method that writes a membership role today, keyed by module and
# Class.method (a function nested in a method counts as the method). Each
# writes a manager role, except add_members, which keeps an owner's or
# admin's row as it is (storage_models.MANAGER_ROLES).
MEMBERSHIP_ROLE_WRITERS = {
    ("storage.py", "InMemoryStore.add_members"),
    ("storage.py", "InMemoryStore.create_workspace"),
    ("storage.py", "InMemoryStore.transfer_workspace_ownership"),
    ("storage_gcp.py", "SpannerStore.add_members"),
    ("storage_gcp.py", "SpannerStore.create_wallet_user"),
    ("storage_gcp.py", "SpannerStore.create_workspace"),
    ("storage_gcp.py", "SpannerStore.ensure_user"),
    ("storage_gcp.py", "SpannerStore.transfer_workspace_ownership"),
    ("storage_postgres.py", "PostgresStore._create_workspace_tx"),
    ("storage_postgres.py", "PostgresStore.add_members"),
    ("storage_postgres.py", "PostgresStore.transfer_workspace_ownership"),
}


def _membership_role_writers(source: str, module: str) -> set[tuple[str, str]]:
    """Where a module constructs a Member with a role, writes the member
    entity kind, or (in a storage module) assigns a .role."""
    found: set[tuple[str, str]] = set()

    def visit(node: ast.AST, scope: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, [*scope, child.name])
                continue
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                visit(child, [*scope, child.name] if len(scope) < 2 else scope)
                continue
            writes = False
            if isinstance(child, ast.Call):
                func = child.func
                name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
                # Member(**row) decodes a stored row; a role keyword or a third
                # positional argument writes one.
                writes = (name == "Member" and (
                    any(k.arg == "role" for k in child.keywords) or len(child.args) >= 3
                )) or ("write" in name and any(
                    isinstance(a, ast.Constant) and a.value == "member" for a in child.args
                ))
            elif Path(module).name.startswith("storage") and isinstance(child, ast.Assign | ast.AnnAssign | ast.AugAssign):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                writes = any(isinstance(t, ast.Attribute) and t.attr == "role" for t in targets)
            if writes:
                found.add((module, ".".join(scope)))
            visit(child, scope)

    visit(ast.parse(source), [])
    return found


def _planted(body: str) -> str:
    return "class S:\n    def m(self, t, w, u, r, row, key, m):\n" + "".join(
        f"        {line}\n" for line in body.splitlines()
    )


@pytest.mark.parametrize(("module", "source", "writes"), [
    ("storage_x.py", _planted("Member(workspace_id=w, user_id=u, role=r)"), True),
    ("routes/x.py", _planted("Member(workspace_id=w, user_id=u, role=r)"), True),
    ("storage_x.py", _planted("Member(w, u, r)"), True),
    ("storage_x.py", _planted("Member(w, u)"), False),
    ("storage_x.py", _planted("Member(**row)"), False),
    ("storage_x.py", _planted('self._write_entity_tx(t, "member", key, m)'), True),
    ("storage_x.py", _planted('self._write_entity_batch(t, "member", key, m)'), True),
    ("storage_x.py", _planted('self._write_entity_tx(t, "user", key, m)'), False),
    ("storage_x.py", _planted('self._read_entity_tx(t, "member", key, Member)'), False),
    ("storage_x.py", _planted("m.role = r"), True),
    ("storage_x.py", _planted("m.role: str = r"), True),
    ("storage_x.py", _planted("m.role += r"), True),
    ("storage_x.py", _planted("m.name = r"), False),
    ("routes/x.py", _planted("m.role = r"), False),
    ("storage_x.py", _planted("def txn(t):\n    Member(w, u, r)"), True),
])
def test_the_inventory_sees_each_way_a_store_writes_a_role(module: str, source: str, writes: bool) -> None:
    """Each form the inventory below reads, planted alone in a method: a
    nested function counts as its method."""
    assert _membership_role_writers(source, module) == ({(module, "S.m")} if writes else set())


def test_the_store_methods_that_write_a_membership_role_are_the_known_ones() -> None:
    """An owner's or admin's chat keys carry no python_admission_only, so
    under soft caps the edge may answer requests on them and write nothing
    to their rows until they settle. Were the user made a member, the
    member's first reissue would read none of those still in flight. The
    stores enforce that no add makes a manager a member: add_members keeps
    an owner's or admin's row as it is
    (tests/conformance/test_key_management.py
    ::test_add_members_never_rewrites_an_owner_or_admin, on every backend).
    The other writers write only manager roles. A new writer must keep that
    rule (or retire the user's chat keys first) and then join this list."""
    found: set[tuple[str, str]] = set()
    for path in sorted(SRC.rglob("*.py")):
        found |= _membership_role_writers(path.read_text(), str(path.relative_to(SRC)))
    assert found == MEMBERSHIP_ROLE_WRITERS


def test_adding_an_owner_or_admin_as_a_member_keeps_their_keys_unmarked(no_issuance_cap: None) -> None:
    """Through the chat page: adding the owner and an admin as members
    changes neither role, so each still gets an owner's or admin's key,
    with neither field, and a member added beside them gets a member's."""
    owner, owner_id, workspace_id = _console_client()
    admin, admin_id = _member_client(owner, workspace_id, "chat-admin@example.com", role="admin")
    owner_email = STORE.get_user(owner_id).email
    returned = STORE.add_members(workspace_id, [owner_email, "chat-admin@example.com", "chat-new@example.com"])
    assert [m.role for m in returned] == ["owner", "admin", "member"]
    roles = {m.user_id: m.role for m in STORE.list_members(workspace_id)}
    assert roles[owner_id] == "owner" and roles[admin_id] == "admin"
    for client in (owner, admin):
        body = client.post(ISSUE_PATH).json()["data"]
        assert body["limit_microdollars"] == CHAT_BROWSER_KEY_LIMIT_MICRODOLLARS
        key = STORE.get_key_by_hash(body["key_hash"])
        assert key.python_admission_only is False and key.budget_strict is False
    newcomer, _ = _member_client(owner, workspace_id, "chat-new@example.com")
    key = STORE.get_key_by_hash(newcomer.post(ISSUE_PATH).json()["data"]["key_hash"])
    assert key.python_admission_only is True


def test_member_switching_between_two_devices_fits_the_daily_cap(one_utc_day: None) -> None:
    """Each switch re-issues and freezes the other device's key. Thirty
    switches a day go through; the thirty-first is refused by the cap."""
    owner, _, workspace_id = _console_client()
    member, member_id = _member_client(owner, workspace_id)
    previous = None
    for _ in range(CHAT_BROWSER_KEY_ISSUES_PER_DAY):
        response = member.post(ISSUE_PATH)
        assert response.status_code == 200, response.text
        assert response.json()["data"]["limit_microdollars"] == ALLOWANCE
        current = response.json()["data"]["key_hash"]
        if previous is not None:
            assert STORE.get_key_by_hash(previous).disabled is True
        assert [k.hash for k in _live_chat_keys(workspace_id, member_id)] == [current]
        previous = current
    refused = member.post(ISSUE_PATH)
    assert refused.status_code == 429
    assert refused.headers["X-RateLimit-Limit"] == "30"


def test_allowance_refusals_do_not_use_up_the_issuance_cap(
    monkeypatch: pytest.MonkeyPatch, one_utc_day: None,
) -> None:
    """Only issuances that go ahead count: forty refusals while the $5 is
    used up leave the day's cap untouched."""
    owner, _, workspace_id = _console_client()
    member, _ = _member_client(owner, workspace_id)
    only = member.post(ISSUE_PATH).json()["data"]["key_hash"]
    assert _spend(only, ALLOWANCE) == ALLOWANCE
    for _ in range(40):
        refused = member.post(ISSUE_PATH)
        assert refused.status_code == 429
        assert "$5 chat allowance" in refused.json()["error"]["message"]
    # Two days on the allowance is back; the limiter's day is pinned, so a
    # 200 here means the refusals were not counted.
    real_now = dt.datetime.now(dt.UTC)
    monkeypatch.setattr(chat_key_module, "_utcnow", lambda: real_now + dt.timedelta(hours=49))
    for _ in range(CHAT_BROWSER_KEY_ISSUES_PER_DAY - 1):
        assert member.post(ISSUE_PATH).status_code == 200
    assert member.post(ISSUE_PATH).status_code == 429


def test_member_allowance_returns_once_spend_leaves_the_window(
    monkeypatch: pytest.MonkeyPatch, no_issuance_cap: None,
) -> None:
    """Superseded keys stop counting 24 hours after they were disabled; the
    last key stops counting 24 hours after it expired."""
    owner, _, workspace_id = _console_client()
    member, member_id = _member_client(owner, workspace_id)
    first = member.post(ISSUE_PATH).json()["data"]["key_hash"]
    assert _spend(first, 3 * DOLLAR) == 3 * DOLLAR
    second = member.post(ISSUE_PATH).json()["data"]
    assert second["limit_microdollars"] == 2 * DOLLAR
    assert _spend(second["key_hash"], 2 * DOLLAR) == 2 * DOLLAR
    assert member.post(ISSUE_PATH).status_code == 429

    real_now = dt.datetime.now(dt.UTC)

    def later(hours: float) -> None:
        monkeypatch.setattr(chat_key_module, "_utcnow", lambda: real_now + dt.timedelta(hours=hours))

    # 23 hours on, everything still counts.
    later(23)
    assert member.post(ISSUE_PATH).status_code == 429
    # 25 hours on, the first key (disabled a day ago) no longer counts; the
    # second may have spent within the window, so its $2 still does.
    later(25)
    third = member.post(ISSUE_PATH)
    assert third.status_code == 200, third.text
    assert third.json()["data"]["limit_microdollars"] == 3 * DOLLAR
    # By then the second key had expired (24-hour life); the third is the
    # member's only key that has not.
    fake_now = real_now + dt.timedelta(hours=25)
    unexpired = [
        k.hash for k in _chat_keys(workspace_id)
        if k.creator_user_id == member_id and not k.disabled
        and dt.datetime.fromisoformat(k.expires_at.replace("Z", "+00:00")) > fake_now
    ]
    assert unexpired == [third.json()["data"]["key_hash"]]


def test_member_whole_allowance_returns_two_days_after_spend(
    monkeypatch: pytest.MonkeyPatch, no_issuance_cap: None,
) -> None:
    owner, _, workspace_id = _console_client()
    member, _ = _member_client(owner, workspace_id)
    only = member.post(ISSUE_PATH).json()["data"]["key_hash"]
    assert _spend(only, ALLOWANCE) == ALLOWANCE
    # Any update stamps updated_at (here an owner tags the key). For a live
    # key that says nothing about when it spent, so it must not end the count.
    assert STORE.update_key(only, {"tags": {"reviewed": "yes"}}) is not None
    real_now = dt.datetime.now(dt.UTC)
    # The key expires after 24 hours but may have spent until then.
    monkeypatch.setattr(chat_key_module, "_utcnow", lambda: real_now + dt.timedelta(hours=47))
    assert member.post(ISSUE_PATH).status_code == 429
    monkeypatch.setattr(chat_key_module, "_utcnow", lambda: real_now + dt.timedelta(hours=49))
    fresh = member.post(ISSUE_PATH)
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["data"]["limit_microdollars"] == ALLOWANCE
    # The old key can no longer count, so its index row is dropped: the
    # member's index stays as small as their recent keys.
    member_id = STORE.get_key_by_hash(only).creator_user_id
    assert STORE.chat_browser_key_hashes(workspace_id, member_id) == [fresh.json()["data"]["key_hash"]]


@pytest.mark.parametrize("role", ["owner", "admin"])
def test_owners_and_admins_keep_independent_5_dollar_keys(role: str, no_issuance_cap: None) -> None:
    owner, _, workspace_id = _console_client()
    if role == "owner":
        client, user_id = owner, STORE.get_workspace(workspace_id).owner_user_id
    else:
        client, user_id = _member_client(owner, workspace_id, "chat-admin@example.com", role="admin")
    hashes = []
    for _ in range(3):
        body = client.post(ISSUE_PATH).json()["data"]
        assert body["limit_microdollars"] == CHAT_BROWSER_KEY_LIMIT_MICRODOLLARS
        expires_at = dt.datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00"))
        assert expires_at - dt.datetime.now(dt.UTC) > dt.timedelta(days=CHAT_BROWSER_KEY_TTL_DAYS - 1)
        hashes.append(body["key_hash"])
        # Neither field: they can create ordinary keys, so the limit bounds a
        # leaked key, and soft caps may let requests in flight pass it briefly.
        key = STORE.get_key_by_hash(body["key_hash"])
        assert key.python_admission_only is False and key.budget_strict is False
        assert _spend(body["key_hash"], 4 * DOLLAR) == 4 * DOLLAR
    assert sorted(k.hash for k in _live_chat_keys(workspace_id, user_id)) == sorted(hashes)


def test_member_reissue_racing_another_issuance_only_lowers_the_limit(
    monkeypatch: pytest.MonkeyPatch, no_issuance_cap: None,
) -> None:
    """A key another request created after this one counted the allowance,
    already holding $3, is disabled and counted: the new key gets $2."""
    owner, _, workspace_id = _console_client()
    member, member_id = _member_client(owner, workspace_id)
    original_create = InMemoryStore.create_api_key
    racer: list[str] = []

    def create_with_a_racing_issuance(self: InMemoryStore, **kwargs: Any) -> Any:
        if not racer:
            _raw, other = original_create(self, **kwargs)
            self.record_chat_browser_key(workspace_id, member_id, other.hash)
            racer.append(other.hash)
            assert self.reserve_key_limit(other.hash, 3 * DOLLAR, usage_type="Credits").reserved_microdollars
        return original_create(self, **kwargs)

    monkeypatch.setattr(InMemoryStore, "create_api_key", create_with_a_racing_issuance)
    response = member.post(ISSUE_PATH)
    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert body["limit_microdollars"] == 2 * DOLLAR
    assert STORE.get_key_by_hash(body["key_hash"]).limit_microdollars == 2 * DOLLAR
    assert STORE.get_key_by_hash(racer[0]).disabled is True
    assert [k.hash for k in _live_chat_keys(workspace_id, member_id)] == [body["key_hash"]]


def _with_a_racing_key(
    monkeypatch: pytest.MonkeyPatch, workspace_id: str, member_id: str, hold: int,
) -> list[str]:
    """Patch key creation so the first call first creates (and indexes) a
    key for a concurrent issuance, already holding ``hold``."""
    original_create = InMemoryStore.create_api_key
    racer: list[str] = []

    def create_with_a_racing_issuance(self: InMemoryStore, **kwargs: Any) -> Any:
        if not racer:
            _raw, other = original_create(self, **kwargs)
            self.record_chat_browser_key(workspace_id, member_id, other.hash)
            racer.append(other.hash)
            assert self.reserve_key_limit(other.hash, hold, usage_type="Credits").reserved_microdollars
        return original_create(self, **kwargs)

    monkeypatch.setattr(InMemoryStore, "create_api_key", create_with_a_racing_issuance)
    return racer


def test_recount_counts_a_frozen_key_at_its_limit_when_a_hold_settles_low(
    monkeypatch: pytest.MonkeyPatch, no_issuance_cap: None,
) -> None:
    """The racing key is frozen at $3 (its hold at estimate). Its hold then
    settles at $1 before the recount, giving the frozen key $2 of headroom a
    request that read it before the freeze can still use. The recount counts
    the key at its $3 limit, so the new key gets $2 and the total stays $5."""
    owner, _, workspace_id = _console_client()
    member, member_id = _member_client(owner, workspace_id)
    racer = _with_a_racing_key(monkeypatch, workspace_id, member_id, 3 * DOLLAR)
    original_update = InMemoryStore.update_key

    def freeze_then_settle_low(self: InMemoryStore, key_hash: str, patch: dict[str, Any]) -> Any:
        result = original_update(self, key_hash, patch)
        if racer and key_hash == racer[0] and patch.get("disabled"):
            self.settle_key_limit(key_hash, 3 * DOLLAR, DOLLAR, usage_type="Credits")
            self.api_keys.add_usage(key_hash, DOLLAR, is_byok=False)
        return result

    monkeypatch.setattr(InMemoryStore, "update_key", freeze_then_settle_low)
    response = member.post(ISSUE_PATH)
    monkeypatch.setattr(InMemoryStore, "update_key", original_update)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["limit_microdollars"] == 2 * DOLLAR

    # Spend everything either key will still admit, ignoring "disabled" as a
    # request that read the racing key before its freeze would.
    for key_hash in (racer[0], response.json()["data"]["key_hash"]):
        while True:
            try:
                held = STORE.reserve_key_limit(key_hash, 10_000, usage_type="Credits").reserved_microdollars
            except KeyLimitExceeded:
                break
            STORE.settle_key_limit(key_hash, held, held, usage_type="Credits")
            STORE.api_keys.add_usage(key_hash, held, is_byok=False)
    total = sum(
        s.usage_microdollars + s.byok_usage_microdollars + s.reserved_microdollars
        for s in STORE.list_chat_browser_keys(workspace_id, member_id)
    )
    assert total == ALLOWANCE


def test_lowering_the_new_key_never_undoes_a_concurrent_freeze_of_it(
    monkeypatch: pytest.MonkeyPatch, no_issuance_cap: None,
) -> None:
    """A concurrent issuance freezes this request's new key (limit $0) after
    the recount and before this request lowers the key to $2. The lower is
    conditional, so the freeze stands and the request answers 409."""
    owner, _, workspace_id = _console_client()
    member, member_id = _member_client(owner, workspace_id)
    _with_a_racing_key(monkeypatch, workspace_id, member_id, 3 * DOLLAR)
    original_update = InMemoryStore.update_key
    frozen: list[str] = []

    def freeze_before_the_lower(self: InMemoryStore, key_hash: str, patch: dict[str, Any]) -> Any:
        if "limit_microdollars_at_most" in patch and not patch.get("disabled"):
            original_update(self, key_hash, {"disabled": True, "limit_microdollars_at_most": 0})
            frozen.append(key_hash)
        return original_update(self, key_hash, patch)

    monkeypatch.setattr(InMemoryStore, "update_key", freeze_before_the_lower)
    response = member.post(ISSUE_PATH)
    monkeypatch.setattr(InMemoryStore, "update_key", original_update)
    assert response.status_code == 409, response.text
    assert "raw_key" not in response.text
    [ours] = frozen
    key = STORE.get_key_by_hash(ours)
    assert key.disabled is True and key.limit_microdollars == 0


def test_a_freeze_from_an_older_read_never_raises_a_lower_freeze(
    monkeypatch: pytest.MonkeyPatch, no_issuance_cap: None,
) -> None:
    """This request read the old key with a $3 hold. Before its freeze lands,
    the hold settles at $1 and a concurrent issuance freezes the key at $1.
    This request's freeze (at $3, from its older read) is a conditional
    lower, so the key stays capped at $1 instead of regaining $2."""
    owner, _, workspace_id = _console_client()
    member, _ = _member_client(owner, workspace_id)
    old = member.post(ISSUE_PATH).json()["data"]["key_hash"]
    assert STORE.reserve_key_limit(old, 3 * DOLLAR, usage_type="Credits").reserved_microdollars
    original_update = InMemoryStore.update_key

    def concurrent_freeze_first(self: InMemoryStore, key_hash: str, patch: dict[str, Any]) -> Any:
        if key_hash == old and patch.get("disabled") and not self.get_key_by_hash(old).disabled:
            self.settle_key_limit(old, 3 * DOLLAR, DOLLAR, usage_type="Credits")
            self.api_keys.add_usage(old, DOLLAR, is_byok=False)
            original_update(self, old, {"disabled": True, "limit_microdollars_at_most": DOLLAR})
        return original_update(self, key_hash, patch)

    monkeypatch.setattr(InMemoryStore, "update_key", concurrent_freeze_first)
    second = member.post(ISSUE_PATH)
    monkeypatch.setattr(InMemoryStore, "update_key", original_update)
    assert second.status_code == 200, second.text
    assert STORE.get_key_by_hash(old).limit_microdollars == DOLLAR
    with pytest.raises(KeyLimitExceeded):
        STORE.reserve_key_limit(old, 10_000, usage_type="Credits")
    # The first count saw the $3 hold, and the new limit only goes down.
    assert second.json()["data"]["limit_microdollars"] == 2 * DOLLAR


def test_a_race_refusal_after_creation_uses_an_issuance_slot(
    monkeypatch: pytest.MonkeyPatch, one_utc_day: None,
) -> None:
    """Documented accounting: the slot is taken just before a key is created,
    so a 409 for a concurrent issuance uses one. (Allowance refusals, before
    creation, do not; see test_allowance_refusals_do_not_use_up_the_issuance_cap.)"""
    owner, _, workspace_id = _console_client()
    member, member_id = _member_client(owner, workspace_id)
    original_hashes = InMemoryStore.chat_browser_key_hashes
    raced: list[int] = []

    def hashes_after_a_racing_issuance(self: InMemoryStore, workspace: str, user: str) -> Any:
        ours = original_hashes(self, workspace, user)
        if raced:
            return ours
        raced.append(1)
        _raw, racer = self.create_api_key(
            workspace_id=workspace, name="chat-browser-racer", creator_user_id=user,
            limit_microdollars=ALLOWANCE,
        )
        self.record_chat_browser_key(workspace, user, racer.hash)
        for key_hash in ours:  # the racer's own supersede pass
            self.update_key(key_hash, {"disabled": True, "limit_microdollars_at_most": 0})
        return original_hashes(self, workspace, user)

    monkeypatch.setattr(InMemoryStore, "chat_browser_key_hashes", hashes_after_a_racing_issuance)
    assert member.post(ISSUE_PATH).status_code == 409
    monkeypatch.setattr(InMemoryStore, "chat_browser_key_hashes", original_hashes)
    for _ in range(CHAT_BROWSER_KEY_ISSUES_PER_DAY - 1):
        assert member.post(ISSUE_PATH).status_code == 200
    refused = member.post(ISSUE_PATH)
    assert refused.status_code == 429
    assert refused.headers["X-RateLimit-Remaining"] == "0"
    assert "Too many chat keys" in refused.json()["error"]["message"]


def test_manager_issuance_prunes_index_rows_of_keys_that_can_no_longer_count(
    monkeypatch: pytest.MonkeyPatch, no_issuance_cap: None,
) -> None:
    """An owner's chat keys are indexed too; rows of keys that expired before
    the 24-hour window began are removed at the owner's next issuance."""
    owner, owner_id, workspace_id = _console_client()
    old = owner.post(ISSUE_PATH).json()["data"]["key_hash"]
    real_now = dt.datetime.now(dt.UTC)

    # 29 days on, the old key has not expired: its row stays.
    monkeypatch.setattr(chat_key_module, "_utcnow", lambda: real_now + dt.timedelta(days=29))
    middle = owner.post(ISSUE_PATH).json()["data"]["key_hash"]
    assert sorted(STORE.chat_browser_key_hashes(workspace_id, owner_id)) == sorted([old, middle])

    # 31 days and 1 hour on, the old key expired more than 24 hours ago.
    monkeypatch.setattr(
        chat_key_module, "_utcnow", lambda: real_now + dt.timedelta(days=31, hours=1),
    )
    newest = owner.post(ISSUE_PATH).json()["data"]["key_hash"]
    assert sorted(STORE.chat_browser_key_hashes(workspace_id, owner_id)) == sorted([middle, newest])


def test_member_reissue_refused_when_a_racing_key_holds_the_whole_allowance(
    monkeypatch: pytest.MonkeyPatch, no_issuance_cap: None,
) -> None:
    """The first count saw $5 free, but a key another request created in the
    meantime already holds all of it: the recount refuses, and the new key is
    frozen so it can take nothing."""
    owner, _, workspace_id = _console_client()
    member, member_id = _member_client(owner, workspace_id)
    original_create = InMemoryStore.create_api_key
    created: list[str] = []

    def create_with_a_racing_issuance(self: InMemoryStore, **kwargs: Any) -> Any:
        if not created:
            _raw, other = original_create(self, **kwargs)
            self.record_chat_browser_key(workspace_id, member_id, other.hash)
            assert self.reserve_key_limit(other.hash, ALLOWANCE, usage_type="Credits").reserved_microdollars
            created.append(other.hash)
        raw, key = original_create(self, **kwargs)
        created.append(key.hash)
        return raw, key

    monkeypatch.setattr(InMemoryStore, "create_api_key", create_with_a_racing_issuance)
    refused = member.post(ISSUE_PATH)
    assert refused.status_code == 429, refused.text
    assert "raw_key" not in refused.text
    racer, ours = created
    assert STORE.get_key_by_hash(ours).disabled is True
    assert STORE.get_key_by_hash(ours).limit_microdollars == 0
    # The racer is at its cap (its hold is the whole $5), so no key of the
    # member's has room for another hold.
    with pytest.raises(KeyLimitExceeded):
        STORE.reserve_key_limit(racer, 10_000, usage_type="Credits")
    with pytest.raises(KeyLimitExceeded):
        STORE.reserve_key_limit(ours, 10_000, usage_type="Credits")


def test_member_reissue_superseded_by_a_racing_issuance_returns_no_key(
    monkeypatch: pytest.MonkeyPatch, no_issuance_cap: None,
) -> None:
    """If a concurrent issuance records its key and freezes this request's new
    key before this request recounts, the request returns 409 and no raw key."""
    owner, _, workspace_id = _console_client()
    member, member_id = _member_client(owner, workspace_id)
    original_hashes = InMemoryStore.chat_browser_key_hashes

    def hashes_after_a_racing_issuance(self: InMemoryStore, workspace: str, user: str) -> Any:
        ours = original_hashes(self, workspace, user)
        _raw, racer = self.create_api_key(
            workspace_id=workspace, name="chat-browser-racer", creator_user_id=user,
            limit_microdollars=ALLOWANCE,
        )
        self.record_chat_browser_key(workspace, user, racer.hash)
        for key_hash in ours:  # the racer's own supersede pass
            self.update_key(key_hash, {"disabled": True, "limit_microdollars": 0})
        return original_hashes(self, workspace, user)

    monkeypatch.setattr(InMemoryStore, "chat_browser_key_hashes", hashes_after_a_racing_issuance)
    response = member.post(ISSUE_PATH)
    assert response.status_code == 409, response.text
    assert "raw_key" not in response.text
    assert CHAT_BROWSER_KEY_COOKIE_NAME not in response.headers.get("set-cookie", "")
    # This request froze the racer in turn: neither key can take a hold.
    assert _live_chat_keys(workspace_id, member_id) == []


def test_reserves_racing_a_supersede_cannot_take_the_member_past_5_dollars(
    monkeypatch: pytest.MonkeyPatch, no_issuance_cap: None,
) -> None:
    """Two requests that read the old key before it was superseded: one holds
    $1 just before the freeze commits, the other tries after it, before the
    recount. The store's reserve checks only the key's limit (as the typed
    gateway reserve does), so only the freeze's limit cut can refuse it."""
    owner, _, workspace_id = _console_client()
    member, member_id = _member_client(owner, workspace_id)
    first = member.post(ISSUE_PATH).json()["data"]["key_hash"]
    assert _spend(first, 2 * DOLLAR) == 2 * DOLLAR

    original_update = InMemoryStore.update_key
    races: dict[str, Any] = {}

    def update_between_racing_reserves(self: InMemoryStore, key_hash: str, patch: dict[str, Any]) -> Any:
        if key_hash != first or not patch.get("disabled"):
            return original_update(self, key_hash, patch)
        races["before"] = self.reserve_key_limit(first, DOLLAR, usage_type="Credits").reserved_microdollars
        result = original_update(self, key_hash, patch)
        try:
            races["after"] = self.reserve_key_limit(first, 2 * DOLLAR, usage_type="Credits").reserved_microdollars
        except KeyLimitExceeded:
            races["after"] = "refused"
        return result

    monkeypatch.setattr(InMemoryStore, "update_key", update_between_racing_reserves)
    second = member.post(ISSUE_PATH)
    monkeypatch.setattr(InMemoryStore, "update_key", original_update)
    assert second.status_code == 200, second.text
    assert races == {"before": DOLLAR, "after": "refused"}
    # The recount saw the $1 held just before the freeze: $5 - $2 - $1.
    assert second.json()["data"]["limit_microdollars"] == 2 * DOLLAR

    # Settle the racing hold at its full $1, then spend everything anything
    # will still admit, through either key, ignoring "disabled" as a request
    # that read the key earlier would.
    STORE.settle_key_limit(first, DOLLAR, DOLLAR, usage_type="Credits")
    STORE.api_keys.add_usage(first, DOLLAR, is_byok=False)
    for key_hash in (first, second.json()["data"]["key_hash"]):
        while True:
            try:
                held = STORE.reserve_key_limit(key_hash, 10_000, usage_type="Credits").reserved_microdollars
            except KeyLimitExceeded:
                break
            STORE.settle_key_limit(key_hash, held, held, usage_type="Credits")
            STORE.api_keys.add_usage(key_hash, held, is_byok=False)
    total = sum(
        s.usage_microdollars + s.byok_usage_microdollars + s.reserved_microdollars
        for s in STORE.list_chat_browser_keys(workspace_id, member_id)
    )
    assert total == ALLOWANCE


def test_owner_era_chat_keys_count_after_the_owner_becomes_a_member(no_issuance_cap: None) -> None:
    """An admin's chat keys are indexed too; demoted to member, their live
    $5 keys are counted and frozen at the next issuance. No store method
    demotes a manager (add_members keeps the row, as the first assertion
    shows), so the demotion here is a direct row write, as a data change
    would be."""
    owner, _, workspace_id = _console_client()
    admin, admin_id = _member_client(owner, workspace_id, "chat-demoted@example.com", role="admin")
    first = admin.post(ISSUE_PATH).json()["data"]["key_hash"]
    second = admin.post(ISSUE_PATH).json()["data"]["key_hash"]
    assert _spend(first, 2 * DOLLAR) == 2 * DOLLAR
    assert _spend(second, DOLLAR) == DOLLAR
    [kept] = STORE.add_members(workspace_id, ["chat-demoted@example.com"], role="member")
    assert kept.role == "admin" and STORE.user_can_manage(admin_id, workspace_id)
    STORE.members[(workspace_id, admin_id)] = Member(workspace_id=workspace_id, user_id=admin_id, role="member")
    assert not STORE.user_can_manage(admin_id, workspace_id)

    as_member = admin.post(ISSUE_PATH)
    assert as_member.status_code == 200, as_member.text
    assert as_member.json()["data"]["limit_microdollars"] == 2 * DOLLAR
    for key_hash in (first, second):
        frozen = STORE.get_key_by_hash(key_hash)
        assert frozen.disabled is True
    assert [k.hash for k in _live_chat_keys(workspace_id, admin_id)] == [as_member.json()["data"]["key_hash"]]


def test_reissue_freezes_a_chat_key_disabled_some_other_way(no_issuance_cap: None) -> None:
    """An owner's console disable is a metadata write, which a request that
    already read the key can outrun. Reissue cuts that key's limit too."""
    owner, _, workspace_id = _console_client()
    member, _ = _member_client(owner, workspace_id)
    first = member.post(ISSUE_PATH).json()["data"]["key_hash"]
    assert _spend(first, DOLLAR) == DOLLAR
    STORE.update_key(first, {"disabled": True})  # disable only, limit still $5
    assert member.post(ISSUE_PATH).json()["data"]["limit_microdollars"] == 4 * DOLLAR
    assert STORE.get_key_by_hash(first).limit_microdollars == DOLLAR
    with pytest.raises(KeyLimitExceeded):
        STORE.reserve_key_limit(first, 10_000, usage_type="Credits")


def test_superseded_member_key_is_refused_by_the_gateway() -> None:
    """The real authorize path refuses the superseded key and admits the new
    one, and the new key's limit already excludes the old key's hold."""
    owner, _, workspace_id = _console_client()
    member, _ = _member_client(owner, workspace_id)

    def authorize(key_hash: str) -> Any:
        key = STORE.get_key_by_hash(key_hash)
        return owner.post(
            "/v1/internal/gateway/authorize",
            json={
                "api_key_lookup_hash": key.lookup_hash,
                "model": "anthropic/claude-haiku-4.5",
                "estimated_input_tokens": 100,
                "max_output_tokens": 20,
                "idempotency_key": f"chat-{key_hash[:12]}",
            },
        )

    first = member.post(ISSUE_PATH).json()["data"]["key_hash"]
    admitted = authorize(first)
    assert admitted.status_code == 200, admitted.text
    held = next(s for s in STORE.list_api_keys_with_usage(workspace_id) if s.api_key.hash == first)
    assert held.reserved_microdollars > 0

    second = member.post(ISSUE_PATH).json()["data"]
    assert second["limit_microdollars"] == ALLOWANCE - held.reserved_microdollars
    refused = authorize(first)
    assert refused.status_code == 401, refused.text
    assert authorize(second["key_hash"]).status_code == 200
