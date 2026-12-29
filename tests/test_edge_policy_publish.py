"""Publishing the edge policy, dark (docs/design/routing-snapshot-v1.md, "The edge policy").

The golden files fastpath/testdata/edge_policy_v1.{body,manifest}.json are
held to scripts/fastpath/edge_policy_vectors.py here; the Go reader (G8) holds
itself to the same files.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests.patience import HOLD
from trusted_router.config import Settings
from trusted_router.detached_jws import JWSError, TrustedKey, b64encode
from trusted_router.edge_policy import (
    LIFETIME_SECONDS,
    REFRESH_SECONDS,
    canonical_edge_policy_bytes,
    parse_edge_policy,
)
from trusted_router.main import create_app
from trusted_router.routes.internal.fastpath_edge_policy import PATH
from trusted_router.routing_snapshot import Plane
from trusted_router.routing_snapshot_signing import (
    EDGE_POLICY_TYP,
    PURPOSE,
    TYP,
    EdgePolicySigner,
    RoutingSnapshotSigner,
    edge_policy_manifest_claims,
    verify_edge_policy_manifest,
    verify_manifest,
)
from trusted_router.services import edge_policy_publisher as publisher_module
from trusted_router.services.edge_policy_publisher import (
    EdgePolicyPublisher,
    PolicyUnavailable,
    build_publisher,
)
from trusted_router.services.fastpath_shares import (
    answers_heartbeats_of,
    answers_settles_of,
    marks_heartbeats_of,
    marks_settles_of,
)
from trusted_router.services.routing_snapshot_publisher import AUDIENCE, ISSUER, plane_of

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "internal-token-for-the-edge-policy-tests"  # noqa: S105 - test value
KID = "tr-routing-snapshot-test-run"
T0 = 1_792_368_000  # 2026-10-19T00:00Z, a window start
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
DIGEST_C = "sha256:" + "c" * 64


def _load(name: str) -> ModuleType:
    path = ROOT / "scripts" / "fastpath" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VECTORS = _load("edge_policy_vectors")
ROUTING_VECTORS = VECTORS.ROUTING
GOLDEN_PLANE = Plane(cloud="gcp", region="us-central1")


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return float(self.now)


class Resolver:
    """The Stage D policy resolver's surface the publisher and authorize read."""

    def __init__(self, digests: frozenset[str], *, release: bool = True) -> None:
        self.digests, self.release = digests, release
        self.kicks = self.refreshes = 0
        self.refresh_ok = True
        self.on_refresh: Any = None

    def kick(self) -> None:
        self.kicks += 1

    def release_configured(self) -> bool:
        return self.release

    def refresh(self) -> bool:
        self.refreshes += 1
        if self.on_refresh is not None:
            self.on_refresh()
        return self.refresh_ok

    def refresh_now(self) -> bool:
        return self.refresh()

    def accepted_image_digests(self) -> frozenset[str]:
        return self.digests


class Outbox:
    def activity_insert_statement(self, generation: Any) -> Any:
        return None


class DurableStore:
    _operational_analytics_outbox = Outbox()


@pytest.fixture
def key(tmp_path: Path) -> tuple[Path, str, str]:
    private = Ed25519PrivateKey.generate()
    pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path = tmp_path / "signing.pem"
    path.write_bytes(pem)
    return path, b64encode(private.public_key().public_bytes_raw()), pem.decode("ascii")


def _settings(key: tuple[Path, str, str], **overrides: Any) -> Settings:
    path, public, _pem = key
    values: dict[str, Any] = {
        "environment": "test", "sentry_dsn": None, "internal_gateway_token": TOKEN,
        "edge_policy_publish_enabled": True,
        "read_only": False,
        "routing_snapshot_private_key_file": str(path),
        "routing_snapshot_kid": KID,
        "routing_snapshot_public_key": public,
        "fastpath_settle_mark_workspaces": "",
        "fastpath_settle_mark_percent": 0,
        "fastpath_marked_heartbeats": False,
        "fastpath_heartbeat_mark_workspaces": "",
        "fastpath_heartbeat_mark_percent": 0,
        "fastpath_not_streaming_percent": 0,
        "fastpath_messages_percent": 0,
        "fastpath_edge_settles": False,
        "fastpath_edge_settle_workspaces": "",
        "fastpath_edge_settle_percent": 0,
        "fastpath_edge_settle_not_streaming": False,
        "fastpath_edge_settle_messages": False,
        "fastpath_edge_heartbeats": False,
        "fastpath_edge_heartbeat_workspaces": "",
        "fastpath_edge_heartbeat_percent": 0,
        "rate_limit_enabled": False,
        "max_request_body_bytes": publisher_module.EDGE_HEARTBEAT_MAX_BODY_BYTES,
        "request_body_read_timeout_seconds": publisher_module.EDGE_HEARTBEAT_BODY_READ_TIMEOUT_SECONDS,
        **overrides,
    }
    if values["read_only"] is None:  # as the environment has it
        del values["read_only"]
    return Settings(**values)


class _Finished:
    def is_alive(self) -> bool:
        return False

    def join(self, timeout: float | None = None) -> None:
        return None


def _inline(run: Any) -> _Finished:
    """Runs the background worker inside the poll that starts it: deterministic tests."""
    run()
    return _Finished()


def _publisher(settings: Settings, clock: Clock, resolver: Resolver | None = None,
               store: Any = None, *, background: bool = False,
               runtime: Any = lambda: None) -> EdgePolicyPublisher:
    extra: dict[str, Any] = {} if background else {"spawn": _inline}
    return build_publisher(settings, clock=clock, resolver=lambda: resolver,
                           typed_store=lambda: store, runtime=runtime, **extra)


def _app(settings: Settings, publisher: EdgePolicyPublisher | None = None) -> Any:
    app = create_app(settings, init_observability=False)
    if publisher is not None:
        app.state.edge_policy_publisher = publisher
    return app


def _get(client: TestClient, **headers: str) -> Any:
    return client.get(PATH, headers={"Authorization": f"Bearer {TOKEN}", **headers})


def _trusted(public: str) -> TrustedKey:
    return TrustedKey(KID, PURPOSE, public, ISSUER, AUDIENCE)


def _verify(response: Any, settings: Settings, public: str, now: int) -> tuple[bytes, Any]:
    payload = response.json()
    assert set(payload) == {"v", "kind", "manifest", "body"}
    assert (payload["v"], payload["kind"]) == (1, "tr-edge-policy-publication")
    body = base64.b64decode(payload["body"], validate=True)
    claims = verify_edge_policy_manifest(
        payload["manifest"], [_trusted(public)], body, now=now,
        expected_plane=plane_of(settings), expected_aud=AUDIENCE,
    )
    return body, claims


def _golden_body() -> bytes:
    return VECTORS.OUTPUT_BODY.read_bytes()


def _golden_manifest() -> dict[str, Any]:
    return json.loads(VECTORS.OUTPUT_MANIFEST.read_text())


def _golden_verify(token: str, body: bytes, *, now: int = T0, **overrides: Any) -> Any:
    arguments = {"expected_plane": GOLDEN_PLANE, "expected_aud": VECTORS.TEST_KEY.aud,
                 "allow_test_key": True, **overrides}
    return verify_edge_policy_manifest(token, [VECTORS.TEST_KEY], body, now=now, **arguments)


# --- off by default ------------------------------------------------------------------------


def test_publishing_is_off_by_default_and_the_route_is_absent() -> None:
    settings = Settings(environment="test", sentry_dsn=None, internal_gateway_token=TOKEN)
    assert settings.edge_policy_publish_enabled is False
    app = create_app(settings, init_observability=False)
    assert not hasattr(app.state, "edge_policy_publisher")
    client = TestClient(app)
    assert _get(client).status_code == 404
    assert client.get("/v1" + PATH, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 404


def test_the_setting_reads_its_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TR_EDGE_POLICY_PUBLISH_ENABLED", "true")
    assert Settings(environment="test", sentry_dsn=None).edge_policy_publish_enabled is True
    monkeypatch.setenv("TR_EDGE_POLICY_PUBLISH_ENABLED", "false")
    assert Settings(environment="test", sentry_dsn=None).edge_policy_publish_enabled is False


_EDGE_MODULES = (
    "trusted_router.edge_policy",
    "trusted_router.services.edge_policy_publisher",
    "trusted_router.routes.internal.fastpath_edge_policy",
)


def _modules_loaded_by_an_app(extra_env: dict[str, str]) -> list[str]:
    script = (
        "import sys; from trusted_router.config import Settings; "
        "from trusted_router.main import create_app; "
        "app = create_app(Settings(), init_observability=False); "
        f"print(','.join(m for m in {_EDGE_MODULES!r} if m in sys.modules))"
    )
    env = {**os.environ, "TR_ENVIRONMENT": "test", "TR_STORAGE_BACKEND": "memory",
           "TR_INTERNAL_GATEWAY_TOKEN": TOKEN, "PYTHONPATH": str(ROOT / "src")}
    env.pop("TR_EDGE_POLICY_PUBLISH_ENABLED", None)
    env.pop("TR_ROUTING_SNAPSHOT_PUBLISH_ENABLED", None)
    env.update(extra_env)
    result = subprocess.run(  # noqa: S603 - fixed Python script, no shell or caller input
        [sys.executable, "-c", script], env=env,
        # A cold import of trusted_router.main takes about 13 s on an idle
        # machine and far longer on a loaded one; the bound only catches a hang.
        capture_output=True, text=True, timeout=300, cwd=ROOT, check=False,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    return [m for m in lines[-1].split(",") if m] if lines else []


def test_off_an_app_imports_no_edge_policy_module() -> None:
    # Off, with routing snapshot publishing on too: that signer does not load
    # the edge policy either.
    assert _modules_loaded_by_an_app({}) == []
    assert _modules_loaded_by_an_app({"TR_ROUTING_SNAPSHOT_PUBLISH_ENABLED": "true"}) == []
    # Positive control: on, the publisher and the route are loaded.
    assert sorted(_modules_loaded_by_an_app({"TR_EDGE_POLICY_PUBLISH_ENABLED": "true"})) == \
        sorted(_EDGE_MODULES)


def test_only_the_wiring_publisher_and_signer_import_the_edge_policy_modules() -> None:
    importers = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "src").rglob("*.py")
        if re.search(r"^\s*(from|import)\s+trusted_router\.(edge_policy\b|services\.edge_policy_publisher\b"
                     r"|routes\.internal\.fastpath_edge_policy\b)|"
                     r"^\s*from \. import fastpath_edge_policy\b",
                     path.read_text(), re.MULTILINE)
    )
    assert importers == [
        "src/trusted_router/main.py",
        "src/trusted_router/routes/internal/__init__.py",
        # Inside the route's handler, when it runs.
        "src/trusted_router/routes/internal/fastpath_edge_policy.py",
        "src/trusted_router/routing_snapshot_signing.py",
        "src/trusted_router/services/edge_policy_publisher.py",
    ]


def test_the_route_lives_only_on_the_internal_surfaces(key) -> None:
    for surface, present in (("combined", True), ("internal", True), ("control", False),
                             ("public", False), ("observer", False)):
        settings = _settings(key, service_surface=surface)
        if surface not in {"combined", "internal"}:
            settings = settings.model_copy(update={"internal_gateway_token": None})
        app = _app(settings, _publisher(settings, Clock(T0 + 5)))
        assert (_get(TestClient(app)).status_code == 200) is present, surface


# --- authentication ------------------------------------------------------------------------


def test_the_route_refuses_without_the_internal_token(key) -> None:
    settings = _settings(key)
    client = TestClient(_app(settings, _publisher(settings, Clock(T0 + 5))))
    assert client.get(PATH).status_code == 401
    assert client.get(PATH, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get(PATH, headers={"X-TrustedRouter-Internal-Token": TOKEN}).status_code == 200
    ok = _get(client)
    assert ok.status_code == 200
    etag = {"If-None-Match": ok.headers["etag"]}
    assert _get(client, **etag).status_code == 304
    assert client.get(PATH, headers=etag).status_code == 401
    other = b64encode(Ed25519PrivateKey.generate().public_key().public_bytes_raw())
    unsigned = TestClient(_app(_settings(key, routing_snapshot_public_key=other)))
    assert _get(unsigned).status_code == 503
    assert unsigned.get(PATH).status_code == 401


# --- what it serves --------------------------------------------------------------------------


def test_the_response_verifies_for_the_planes_edge(key) -> None:
    settings = _settings(key, fastpath_pilot_enabled=True,
                         fastpath_pilot_workspaces="ws-test-b,ws-test-a",
                         spend_lease_accepted_gcp_image_digests=DIGEST_C)
    now = T0 + 7
    client = TestClient(_app(settings, _publisher(settings, Clock(now), Resolver(frozenset({DIGEST_B, DIGEST_A})))))
    response = _get(client)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body, claims = _verify(response, settings, key[1], now)
    # Issued at the publisher's clock.
    assert (claims.issued_at, claims.not_after) == (now, now + LIFETIME_SECONDS)
    assert claims.iss == ISSUER
    assert json.loads(body)["refresh_at"] == now + REFRESH_SECONDS
    assert response.headers["etag"] == f'"{hashlib.sha256(body).hexdigest()}"'
    policy = parse_edge_policy(body)
    assert canonical_edge_policy_bytes(policy) == body
    assert policy.plane.model_dump() == plane_of(settings).model_dump()
    assert policy.accepted_image_digests == (DIGEST_A, DIGEST_B, DIGEST_C)
    assert policy.fastpath_pilot_enabled is True
    assert policy.fastpath_pilot_workspaces == ("ws-test-a", "ws-test-b")
    unchanged = _get(client, **{"If-None-Match": response.headers["etag"]})
    assert unchanged.status_code == 304 and unchanged.content == b""
    # Another plane's or another consumer's verifier refuses it.
    with pytest.raises(ValueError, match="manifest plane"):
        verify_edge_policy_manifest(
            response.json()["manifest"], [_trusted(key[1])], body, now=now,
            expected_plane=plane_of(settings).model_copy(update={"region": "europe-west4"}),
            expected_aud=AUDIENCE)
    with pytest.raises(ValueError, match="manifest audience"):
        verify_edge_policy_manifest(
            response.json()["manifest"], [_trusted(key[1])], body, now=now,
            expected_plane=plane_of(settings), expected_aud="tr-other")


@pytest.mark.parametrize("cells", ["", "us-central1=10.128.0.0/20"])
def test_a_region_on_trial_stays_in_the_edges_policy(key, cells: str) -> None:
    """Its own edge admits from the first day, while no control plane asks its
    cell (docs/design/fast-admission-regions.md, section 5 rule 7)."""
    # Two regions with the pilot on need the list of cells.
    on = bool(cells)
    settings = _settings(
        key, fastpath_pilot_regions="us-east4,us-central1", fastpath_cells=cells, serving_region="us-east4",
        fastpath_pilot_enabled=on, fastpath_pilot_workspaces="ws-1")
    assert settings.fastpath_admission_region_ids == ({"us-central1"} if cells else {"us-central1", "us-east4"})
    body = json.loads(_publisher(settings, Clock(T0), store=DurableStore()).current().body)
    assert (body["fastpath_pilot_enabled"], body["fastpath_pilot_workspaces"]) == (on, ["ws-1"])
    assert body["fastpath_pilot_regions"] == ["us-central1", "us-east4"]


def test_the_body_carries_every_live_fact(key) -> None:
    monitor = "sk-tr-v1-synthetic-monitor-for-tests"
    settings = _settings(
        key, stage_d_eligibility_enabled=True, stage_d_heartbeat_enabled=False,
        stage_d_require_heartbeat_declaration=True, stage_d_pilot_workspace_ids="ws-sd-2,ws-sd-1",
        settle_outbox_enabled=True, fastpath_pilot_regions="us-east4,us-central1",
        gateway_authorize_max_in_flight_per_key=7, synthetic_monitor_api_key=monitor,
        async_settle_shadow_policy="shadow-v2", async_settle_shadow_workspaces="ws-shadow-1",
        primary_region="us-central1", regions="europe-west4,us-east4", multi_region_enabled=False,
    )
    publication = _publisher(settings, Clock(T0), store=DurableStore()).current()
    body = json.loads(publication.body)
    assert body["stage_d"] == {
        "eligibility_enabled": True, "heartbeat_enabled": False,
        "require_heartbeat_declaration": True, "pilot_workspaces": ["ws-sd-1", "ws-sd-2"],
    }
    assert body["records_durable"] is True
    assert body["fastpath_pilot_regions"] == ["us-central1", "us-east4"]
    assert body["gateway_authorize_max_in_flight_per_key"] == 7
    assert body["monitor_lookup_hash"] == hashlib.sha256(monitor.encode()).hexdigest()
    assert monitor not in publication.body.decode()
    assert (body["async_settle_shadow_policy"], body["async_settle_shadow_workspaces"]) == (
        "shadow-v2", ["ws-shadow-1"])
    # The configured order, primary first when it was not listed (regions.configured_regions).
    assert body["configured_regions"] == ["us-central1", "europe-west4", "us-east4"]
    assert (body["primary_region"], body["multi_region_enabled"]) == ("us-central1", False)
    # Defaults: no monitor key is null, and the settle outbox off is not durable.
    plain_body = _publisher(_settings(key), Clock(T0), store=DurableStore()).current().body
    plain = json.loads(plain_body)
    assert plain["monitor_lookup_hash"] is None and plain["records_durable"] is False
    assert b'"monitor_lookup_hash":null' in plain_body
    assert plain["async_settle_shadow_policy"] == ""


def test_internal_models_are_the_catalogs_internal_only_set(key) -> None:
    """The set require_internal_model_key protects, from the live catalog, sorted."""
    from trusted_router.catalog import MODELS, MONITOR_MODEL_ID
    from trusted_router.internal_model_access import internal_model_ids, requests_internal_model

    published = json.loads(_publisher(_settings(key), Clock(T0)).current().body)["internal_models"]
    assert published == sorted(published) == sorted(internal_model_ids())
    assert published == sorted({MONITOR_MODEL_ID} | {m for m, model in MODELS.items() if model.internal_only})
    assert {"trustedrouter/monitor", "trustedrouter/fortanix-test"} <= set(published)
    # Parity with the admission check itself: exactly the ids it refuses to a public key.
    for model_id in {*MODELS, MONITOR_MODEL_ID}:
        assert requests_internal_model({"model": model_id}) is (model_id in published), model_id


def test_internal_models_are_read_at_signing_time(key, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock(T0)
    publisher = _publisher(_settings(key), clock)
    first = json.loads(publisher.current().body)["internal_models"]
    monkeypatch.setattr(publisher_module, "internal_model_ids",
                        lambda: frozenset({*first, "trustedrouter/new-internal-probe"}))
    clock.now = T0 + REFRESH_SECONDS
    later = json.loads(publisher.current().body)["internal_models"]
    assert later == sorted({*first, "trustedrouter/new-internal-probe"})


def test_the_digests_and_durability_are_what_authorize_reads(key) -> None:
    """Parity with gateway.py: the same union its boot check reads (here,
    after a successful refresh), the same records_durable its pilot reads."""
    from starlette.requests import Request

    from trusted_router.routes.internal import gateway
    from trusted_router.services import fastpath_frontdoor

    for override, resolver in (("", None), (DIGEST_C, None), ("", Resolver(frozenset({DIGEST_A}))),
                               (DIGEST_A, Resolver(frozenset({DIGEST_A, DIGEST_B})))):
        settings = _settings(key, spend_lease_accepted_gcp_image_digests=override)
        app = _app(settings)
        app.state.stage_d_policy_resolver = resolver
        request = Request({"type": "http", "app": app, "headers": [], "method": "GET", "path": "/"})
        expected = gateway._stage_d_accepted_image_digests(request, settings)
        publication = _publisher(settings, Clock(T0), resolver).current()
        assert json.loads(publication.body)["accepted_image_digests"] == sorted(expected)
    for outbox, store, durable in ((False, DurableStore(), False), (True, None, False),
                                   (True, object(), False), (True, DurableStore(), True)):
        settings = _settings(key, settle_outbox_enabled=outbox)
        assert fastpath_frontdoor.records_durable(outbox, store) is durable
        publication = _publisher(settings, Clock(T0), store=store).current()
        assert json.loads(publication.body)["records_durable"] is durable


def _runtime(*, signer: bool = True, epoch: int = 1, journal_region: str | None = "us-central1") -> Any:
    from trusted_router.services.async_settle import Runtime

    return Runtime(cast(Any, object()) if signer else None, None, "us-central1", epoch,
                   journal_region=journal_region)


class TypedStore:
    def __init__(self, mode: str) -> None:
        self.request_record_write_mode = mode


def test_async_settle_admission_and_edge_decide_are_the_settings(key) -> None:
    """admission_enabled is async_settle_admission_enabled (enabled and
    protection, failing closed even on a mutated Settings); edge_decide is
    fastpath_edge_decide_async, default false."""
    assert _settings(key).fastpath_edge_decide_async is False
    assert json.loads(_publisher(_settings(key), Clock(T0)).current().body)["async_settle"] == {
        "admission_enabled": False, "edge_decide": False, "ticket_authority": False,
        "typed_records": False,
    }
    seen = set()
    for enabled in (False, True):
        for protection in (False, True):
            for decide in (False, True):
                settings = _settings(key, async_settle_protection=protection,
                                     fastpath_edge_decide_async=decide)
                # Enabled without protection is refused at construction; set it
                # afterwards, as a caller mutating Settings would.
                settings.async_settle_enabled = enabled
                published = json.loads(_publisher(settings, Clock(T0)).current().body)["async_settle"]
                assert published["admission_enabled"] is (enabled and protection), (enabled, protection)
                assert published["admission_enabled"] is settings.async_settle_admission_enabled
                assert published["edge_decide"] is decide
                seen.add((published["admission_enabled"], published["edge_decide"]))
    assert seen == {(False, False), (False, True), (True, False), (True, True)}


def test_admission_workspaces_is_the_pilot_set_while_admission_is_on(key) -> None:
    """async_settle.admission_workspaces (G15 section 4.1, per workspace):
    the sorted pilot set whenever admission is on and the set is non-empty;
    absent with admission off (it covers no workspace) and with an empty set
    (it covers every one, async_settle_pilot_allows). The body stays
    canonical and parses back."""
    pilots = " ws-synthetic-z,ws-synthetic-a ,ws-synthetic-m,ws-synthetic-a"
    for admission in (False, True):
        for allowlist, expected in (("", None), ("ws-synthetic-p", ["ws-synthetic-p"]),
                                    (pilots, ["ws-synthetic-a", "ws-synthetic-m", "ws-synthetic-z"])):
            settings = _settings(key, async_settle_protection=True, async_settle_pilot_workspaces=allowlist)
            settings.async_settle_enabled = admission
            body = _publisher(settings, Clock(T0)).current().body
            published = json.loads(body)["async_settle"]
            want = expected if admission else None
            if want is None:
                assert "admission_workspaces" not in published, (admission, allowlist)
            else:
                assert published["admission_workspaces"] == want, (admission, allowlist)
                assert want == sorted(settings.async_settle_pilot_workspace_ids)
                assert all(settings.async_settle_pilot_allows(ws) for ws in want)
            assert canonical_edge_policy_bytes(parse_edge_policy(body)) == body
            # Without the member the async_settle object is the four booleans
            # it was before the member existed.
            assert set(published) - {"admission_workspaces"} == {
                "admission_enabled", "edge_decide", "ticket_authority", "typed_records"}


def test_parse_edge_policy_holds_admission_workspaces_strictly() -> None:
    """The member Go reads (routingsnapshot.AsyncSettle): present only with
    admission on, 1 to 32 workspace ids sorted and unique; null, empty, too
    many, unsorted, duplicated, malformed or with admission off is refused.
    A present member round-trips to its own canonical bytes."""
    body = json.loads(_golden_body())

    def with_member(admission: bool, value: Any = None, *, present: bool = True) -> bytes:
        decoded = json.loads(json.dumps(body))
        decoded["async_settle"]["admission_enabled"] = admission
        decoded["async_settle"].pop("admission_workspaces", None)
        if present:
            decoded["async_settle"]["admission_workspaces"] = value
        return json.dumps(decoded, sort_keys=True, separators=(",", ":")).encode()

    thirty_two = [f"ws-synthetic-{i:02d}" for i in range(32)]
    for value in (["ws-synthetic-a"], ["ws-synthetic-a", "ws-synthetic-b"], thirty_two):
        raw = with_member(True, value)
        policy = parse_edge_policy(raw)
        assert policy.async_settle.admission_workspaces == tuple(value)
        assert canonical_edge_policy_bytes(policy) == raw
    for admission in (False, True):
        raw = with_member(admission, present=False)
        policy = parse_edge_policy(raw)
        assert policy.async_settle.admission_workspaces is None
        assert canonical_edge_policy_bytes(policy) == raw
    for name, raw in {
        "admission off": with_member(False, ["ws-synthetic-a"]),
        "null": with_member(True, None),
        "empty": with_member(True, []),
        "thirty-three": with_member(True, [*thirty_two, "ws-synthetic-99"]),
        "unsorted": with_member(True, ["ws-synthetic-b", "ws-synthetic-a"]),
        "duplicate": with_member(True, ["ws-synthetic-a", "ws-synthetic-a"]),
        "space": with_member(True, ["ws a"]),
        "empty string": with_member(True, [""]),
        "too long": with_member(True, ["w" * 65]),
        "an integer": with_member(True, [1]),
        "a string": with_member(True, "ws-synthetic-a"),
    }.items():
        with pytest.raises(ValidationError):
            parse_edge_policy(raw)
            pytest.fail(name)


def test_admission_excluded_workspaces_is_the_fastpath_set_less_the_overlap(key) -> None:
    """async_settle.admission_excluded_workspaces (G15 section 4.5): with
    admission on, the fast-path pilot set less the overlap list, within the
    pilot set when that is non-empty, sorted; absent when that leaves none
    (so a pilot set that names no fast-path workspace, as deployed, publishes
    the same bytes as before the member), with admission off, and whatever
    the fast-path pilot's switch. Every workspace it names is one
    async_settle_pilot_allows refuses and admission_workspaces would cover."""
    fastpath = "ws-synthetic-f2,ws-synthetic-f1"
    for admission in (False, True):
        for enabled in (False, True):
            for pilots, overlap, expected in (
                ("", "", ["ws-synthetic-f1", "ws-synthetic-f2"]),
                ("", "ws-synthetic-f1", ["ws-synthetic-f2"]),
                ("", "ws-synthetic-f1,ws-synthetic-f2", None),
                ("ws-synthetic-a", "", None),
                ("ws-synthetic-a,ws-synthetic-f2", "", ["ws-synthetic-f2"]),
                ("ws-synthetic-a,ws-synthetic-f2", "ws-synthetic-f2", None),
            ):
                settings = _settings(key, async_settle_protection=True, async_settle_pilot_workspaces=pilots,
                                     async_settle_fastpath_overlap_workspaces=overlap,
                                     fastpath_pilot_workspaces=fastpath, fastpath_pilot_enabled=enabled)
                settings.async_settle_enabled = admission
                body = _publisher(settings, Clock(T0)).current().body
                published = json.loads(body)["async_settle"]
                want = expected if admission else None
                case = (admission, enabled, pilots, overlap)
                if want is None:
                    assert "admission_excluded_workspaces" not in published, case
                else:
                    assert published["admission_excluded_workspaces"] == want, case
                    assert not any(settings.async_settle_pilot_allows(ws) for ws in want), case
                    assert set(want) <= set(published.get("admission_workspaces", want)), case
                assert canonical_edge_policy_bytes(parse_edge_policy(body)) == body
    # The control: without the fast-path set, nothing is excluded.
    settings = _settings(key, async_settle_protection=True)
    settings.async_settle_enabled = True
    assert "admission_excluded_workspaces" not in json.loads(_publisher(settings, Clock(T0)).current().body)["async_settle"]


def test_the_deployed_pins_admit_every_workspace_but_the_reserved_list() -> None:
    """rollout.sh's own pins since 2026-11-10
    (docs/design/fast-admission-widening.md section 9.1): all mode, admission
    on and an empty async pilot set. Admission covers every workspace but
    the reserved list, which is the enabler's include list less the overlap
    list; the body carries the reserved list as admission_excluded_workspaces
    and no admission_workspaces, so without a ticket the edge answers
    async-v1 for the reserved workspaces alone (edge tickets, the next test,
    cover the rest). From Python's own answer a leased request takes no
    ticket outside the overlap list. The way back, the async pilot set named again, starts on
    the same pins and reads no reserved list."""
    from tests.test_fastpath_lists import resolved_lists

    rendered = _rendered_rollout_env()
    assert rendered["TR_FASTPATH_PILOT_ALL"] == "true" and rendered["TR_FASTPATH_PILOT_WORKSPACES"] == ""
    assert rendered["TR_ASYNC_SETTLE_ENABLED"] == rendered["TR_ASYNC_SETTLE_PROTECTION"] == "true"
    assert rendered["TR_ASYNC_SETTLE_PILOT_WORKSPACES"] == ""
    common = dict(
        # The one backend rollout.sh deploys (it refuses any other).
        storage_backend="spanner-clickhouse",
        fastpath_pilot_all=rendered["TR_FASTPATH_PILOT_ALL"],
        fastpath_pilot_workspaces=rendered["TR_FASTPATH_PILOT_WORKSPACES"],
        fastpath_pilot_exclude=rendered["TR_FASTPATH_PILOT_EXCLUDE"],
        async_settle_fastpath_overlap_workspaces=rendered["TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES"],
        async_settle_fastpath_reserved_workspaces=rendered["TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES"],
    )
    deployed = VECTORS.fixture_settings(async_settle_enabled=True, async_settle_protection=True,
                                        async_settle_pilot_workspaces=rendered["TR_ASYNC_SETTLE_PILOT_WORKSPACES"],
                                        **common)
    assert deployed.async_settle_admission_enabled and not deployed.async_settle_pilot_workspace_ids
    overlap = deployed.async_settle_fastpath_overlap_workspace_ids
    reserved = deployed.async_settle_fastpath_reserved_workspace_ids
    exclude = deployed.fastpath_pilot_exclude_ids
    include = frozenset(resolved_lists()["TR_FASTPATH_ENABLER_INCLUDE"].split(","))
    assert overlap and reserved and exclude
    assert reserved == include - overlap, (
        "rollout.sh's reserved list is fastpath_lists.sh's enabler include list less the overlap list")
    assert rendered["TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES"].count(",") == len(reserved) - 1
    assert publisher_module.admission_workspaces(deployed) == {"admission_excluded_workspaces": sorted(reserved)}
    # Every workspace but the reserved list: the operator's, the probes the
    # fast path leaves out, and one no list names.
    admitted = (*sorted(overlap), *sorted(exclude), "ws-synthetic-anyone")
    assert all(deployed.async_settle_pilot_allows(ws) for ws in admitted)
    assert all(deployed.async_settle_admits_request(ws, leased=False) for ws in admitted)
    assert not any(deployed.async_settle_pilot_allows(ws) for ws in reserved)
    assert not any(deployed.async_settle_admits_request(ws, leased=leased)
                   for ws in reserved for leased in (False, True))
    # Per request: a leased authorization keeps its lease's settle, but for
    # the overlap list's.
    assert all(deployed.async_settle_admits_request(ws, leased=True) for ws in overlap)
    assert not any(deployed.async_settle_admits_request(ws, leased=True)
                   for ws in (*sorted(exclude), "ws-synthetic-anyone"))
    # The way back is the one pin: with the pilot set named again the same
    # pins start, the reserved list is not read and only the named are covered.
    named = VECTORS.fixture_settings(async_settle_enabled=True, async_settle_protection=True,
                                     async_settle_pilot_workspaces=",".join(sorted(overlap)), **common)
    assert publisher_module.admission_workspaces(named) == {"admission_workspaces": sorted(overlap)}
    assert all(named.async_settle_pilot_allows(ws) for ws in overlap)
    assert not any(named.async_settle_pilot_allows(ws) for ws in (*sorted(reserved), *sorted(exclude),
                                                                  "ws-synthetic-anyone"))
    # Each of the reserved list's is refused there, the former probe's among them.
    for ws in sorted(reserved):
        with pytest.raises(ValueError, match="1 TR_ASYNC_SETTLE_PILOT_WORKSPACES on neither"):
            VECTORS.fixture_settings(async_settle_enabled=True, async_settle_protection=True,
                                     async_settle_pilot_workspaces=",".join((*sorted(overlap), ws)), **common)


def test_the_deployed_pins_publish_edge_tickets_for_every_admitted_workspace() -> None:
    """rollout.sh's ticket pin since 2026-11-14 is "*". With the deployed
    admission, edge decide and leased pins the body carries edge_tickets
    true and no edge_ticket_workspaces, which the edge reads as every
    workspace admission covers (routingsnapshot's AsyncSettle.Tickets); the
    reserved list stays outside admission and so takes no ticket. The ways
    back the pin's comment names: the overlap list's workspaces alone (the
    operator workspace) publish that list, and the pin emptied publishes
    neither member. The leased members ride along in each, so with the pin
    emptied the edge still answers what it leases itself off the overlap
    list (rollout.sh's leased switch)."""
    rendered = _rendered_rollout_env()
    assert rendered["TR_FASTPATH_EDGE_ASYNC_TICKET_WORKSPACES"] == "*"
    assert rendered["TR_FASTPATH_EDGE_DECIDE_ASYNC"] == rendered["TR_FASTPATH_EDGE_ASYNC_LEASED"] == "true"

    def deployed(ticket_pin: str) -> Settings:
        return VECTORS.fixture_settings(
            storage_backend="spanner-clickhouse",
            async_settle_enabled=True, async_settle_protection=True,
            async_settle_pilot_workspaces=rendered["TR_ASYNC_SETTLE_PILOT_WORKSPACES"],
            fastpath_pilot_all=rendered["TR_FASTPATH_PILOT_ALL"],
            fastpath_pilot_workspaces=rendered["TR_FASTPATH_PILOT_WORKSPACES"],
            fastpath_pilot_exclude=rendered["TR_FASTPATH_PILOT_EXCLUDE"],
            async_settle_fastpath_overlap_workspaces=rendered["TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES"],
            async_settle_fastpath_reserved_workspaces=rendered["TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES"],
            fastpath_edge_decide_async=rendered["TR_FASTPATH_EDGE_DECIDE_ASYNC"],
            fastpath_edge_async_leased=rendered["TR_FASTPATH_EDGE_ASYNC_LEASED"],
            fastpath_edge_async_ticket_workspaces=ticket_pin)

    def published(settings: Settings) -> dict[str, Any]:
        body = canonical_edge_policy_bytes(VECTORS.policy(settings))
        assert canonical_edge_policy_bytes(parse_edge_policy(body)) == body
        members = json.loads(body)["async_settle"]
        # The leased members, whatever the ticket pin reads.
        assert members["edge_decide"] is True and members["edge_leased"] is True
        assert members["overlap_workspaces"] == sorted(settings.async_settle_fastpath_overlap_workspace_ids)
        return members

    everyone = deployed(rendered["TR_FASTPATH_EDGE_ASYNC_TICKET_WORKSPACES"])
    overlap = sorted(everyone.async_settle_fastpath_overlap_workspace_ids)
    reserved = sorted(everyone.async_settle_fastpath_reserved_workspace_ids)
    exclude = sorted(everyone.fastpath_pilot_exclude_ids)
    assert overlap and reserved and exclude
    body = published(everyone)
    assert body["admission_enabled"] is True and body["edge_tickets"] is True
    assert "edge_ticket_workspaces" not in body
    assert body["admission_excluded_workspaces"] == reserved
    assert all(everyone.fastpath_edge_async_ticket_allows(ws) for ws in (*overlap, *exclude, "ws-synthetic-anyone"))
    assert not any(everyone.fastpath_edge_async_ticket_allows(ws) for ws in reserved)

    operator = deployed(",".join(overlap))
    body = published(operator)
    assert body["edge_tickets"] is True and body["edge_ticket_workspaces"] == overlap
    assert all(operator.fastpath_edge_async_ticket_allows(ws) for ws in overlap)
    assert not any(operator.fastpath_edge_async_ticket_allows(ws) for ws in (*reserved, *exclude, "ws-synthetic-anyone"))

    off = deployed("")
    body = published(off)
    assert "edge_tickets" not in body and "edge_ticket_workspaces" not in body
    assert not any(off.fastpath_edge_async_ticket_allows(ws) for ws in (*overlap, *reserved, "ws-synthetic-anyone"))


def _rendered_rollout_env() -> dict[str, str]:
    """The TR_ settings rollout.sh's ENV_VARS array pins, as written, with
    the lists it renders from scripts/deploy/fastpath_lists.sh resolved."""
    from tests.test_fastpath_lists import resolved_lists

    text = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text()
    lists = resolved_lists()
    pinned = dict(re.findall(r'^\s*"(TR_[A-Z0-9_]+)=([^"]*)"\s*$', text, flags=re.MULTILINE))
    return {name: lists[value[2:-1]] if value.startswith("${") and value[2:-1] in lists else value
            for name, value in pinned.items()}


def test_parse_edge_policy_holds_admission_excluded_workspaces_strictly() -> None:
    """The member Go reads (routingsnapshot.AsyncSettle): present only with
    admission on, 1 to 32 workspace ids sorted and unique, within
    admission_workspaces when that is present; null, empty, too many,
    unsorted, duplicated, malformed, outside the pilot set or with admission
    off is refused. A present member round-trips to its own canonical bytes."""
    body = json.loads(_golden_body())

    def with_members(admission: bool, excluded: Any = None, workspaces: Any = None, *,
                     present: bool = True) -> bytes:
        decoded = json.loads(json.dumps(body))
        decoded["async_settle"]["admission_enabled"] = admission
        decoded["async_settle"].pop("admission_workspaces", None)
        decoded["async_settle"].pop("admission_excluded_workspaces", None)
        if present:
            decoded["async_settle"]["admission_excluded_workspaces"] = excluded
        if workspaces is not None:
            decoded["async_settle"]["admission_workspaces"] = workspaces
        return json.dumps(decoded, sort_keys=True, separators=(",", ":")).encode()

    thirty_two = [f"ws-synthetic-{i:02d}" for i in range(32)]
    for excluded, workspaces in ((["ws-synthetic-a"], None), (thirty_two, None),
                                 (["ws-synthetic-a"], ["ws-synthetic-a", "ws-synthetic-b"]),
                                 (["ws-synthetic-a", "ws-synthetic-b"], ["ws-synthetic-a", "ws-synthetic-b"])):
        raw = with_members(True, excluded, workspaces)
        policy = parse_edge_policy(raw)
        assert policy.async_settle.admission_excluded_workspaces == tuple(excluded)
        assert canonical_edge_policy_bytes(policy) == raw
    for admission in (False, True):
        raw = with_members(admission, present=False)
        assert parse_edge_policy(raw).async_settle.admission_excluded_workspaces is None
    for name, raw in {
        "admission off": with_members(False, ["ws-synthetic-a"]),
        "null": with_members(True, None),
        "empty": with_members(True, []),
        "thirty-three": with_members(True, [*thirty_two, "ws-synthetic-99"]),
        "unsorted": with_members(True, ["ws-synthetic-b", "ws-synthetic-a"]),
        "duplicate": with_members(True, ["ws-synthetic-a", "ws-synthetic-a"]),
        "space": with_members(True, ["ws a"]),
        "an integer": with_members(True, [1]),
        "a string": with_members(True, "ws-synthetic-a"),
        "outside admission_workspaces": with_members(True, ["ws-synthetic-a"], ["ws-synthetic-b"]),
        "partly outside": with_members(True, ["ws-synthetic-a", "ws-synthetic-b"], ["ws-synthetic-b"]),
    }.items():
        with pytest.raises(ValidationError):
            parse_edge_policy(raw)
            pytest.fail(name)


def test_the_admission_vectors_are_what_the_python_publisher_writes_now() -> None:
    # fastpath/testdata/edge_policy_admission_v1.json is the admission
    # members' shared vector (G15 sections 4.1 and 4.5); the Go reader holds
    # its Admits to every case (routingsnapshot's TestTheAsyncAdmissionVectors).
    assert VECTORS.OUTPUT_ADMISSION.read_text() == VECTORS.render_admission(), (
        "fastpath/testdata/edge_policy_admission_v1.json is stale: run "
        "`uv run python scripts/fastpath/edge_policy_vectors.py` and check the Go reader"
    )


def test_every_admission_vector_is_python_s_own_admission_answer() -> None:
    """Each publisher case's admits is what Python's admission decides for
    that workspace under those settings (admission on and
    async_settle_pilot_allows, the check snapshot_projection and the
    settlement handler make), recomputed here from the case's settings, and
    what its published members say; the refused spellings are refused."""
    vectors = json.loads(VECTORS.OUTPUT_ADMISSION.read_text())
    cases, probes = vectors["cases"], vectors["probes"]
    # The leased-answer switch's cases are checked by
    # test_every_leased_admission_vector_is_python_s_own_leased_answer; this
    # test reads the rest, the bodies from before the switch.
    cases = [c for c in cases if not (c["settings"] or {}).get("leased") and c.get("refused_member") is None]
    published = [c for c in cases if c["settings"] is not None]
    all_mode = [c for c in published if "exclude" in c["settings"]]
    assert len(published) - len(all_mode) == 2 * len(VECTORS.ADMISSION_PILOTS) * len(VECTORS.ADMISSION_OVERLAPS) * 2
    # All mode (widening section 9): every combination the settings accept,
    # each body carrying the members and no admission_excluded_workspaces.
    assert len(all_mode) == len(VECTORS.admission_all_mode_combinations()) == 40
    assert all(parse_edge_policy(c["body"]).fastpath_pilot_all is True for c in all_mode)
    # The member appears in all mode only as the reserved list of section
    # 9.1: admission on, no async pilot set, a reserved list.
    with_member = [c for c in all_mode if "admission_excluded_workspaces" in c["body"]]
    assert len(with_member) == 6 and all(
        c["settings"]["admission"] and not c["settings"]["pilots"] and c["settings"]["reserved"]
        and "admission_workspaces" not in c["body"] for c in with_member)
    assert with_member == [c for c in all_mode if c["settings"]["admission"] and not c["settings"]["pilots"]
                           and c["settings"]["reserved"]]
    # The deployed shape: no pilot set, a reserved list and a workspace on
    # the fast path's exclude list, which the body names under
    # fastpath_pilot_exclude and admission covers all the same.
    deployed = [c for c in with_member if c["settings"]["exclude"]]
    assert len(deployed) == len(VECTORS.ADMISSION_OVERLAPS)
    for case in deployed:
        policy = parse_edge_policy(case["body"])
        assert policy.fastpath_pilot_exclude == (VECTORS.ADMISSION_EXCLUDE_NO_PILOTS,), case["name"]
        assert policy.async_settle.admission_excluded_workspaces == (case["settings"]["reserved"],), case["name"]
        assert case["admits"][VECTORS.ADMISSION_EXCLUDE_NO_PILOTS] is True, case["name"]
        assert case["admits"][case["settings"]["reserved"]] is False, case["name"]
    assert len(cases) - len(published) == len(VECTORS.ADMISSION_REFUSED) + 1
    answers = set()
    for case in cases:
        if not case["accept"]:
            with pytest.raises(ValidationError):
                parse_edge_policy(case["body"])
            continue
        parsed = parse_edge_policy(case["body"]).async_settle
        assert canonical_edge_policy_bytes(parse_edge_policy(case["body"])).decode("ascii") == case["body"]
        s = case["settings"]
        settings = VECTORS.admission_settings(s["admission"], s["pilots"], s["overlap"], s["fastpath"],
                                              s.get("exclude"), s.get("reserved", ""))
        for ws in probes:
            python = settings.async_settle_admission_enabled and settings.async_settle_pilot_allows(ws)
            members = (parsed.admission_enabled
                       and ws not in (parsed.admission_excluded_workspaces or ())
                       and (parsed.admission_workspaces is None or ws in parsed.admission_workspaces))
            assert case["admits"][ws] is python is members, (case["name"], ws)
            answers.add((ws, python))
    # Every probe is both admitted and left out somewhere.
    assert answers == {(ws, value) for ws in probes for value in (False, True)}


def test_every_leased_admission_vector_is_python_s_own_leased_answer() -> None:
    """The leased-answer switch (docs/design/fast-admission-e2-g15-async.md,
    "Leased answers"): every publisher combination comes again with
    fastpath_edge_async_leased on. Its body is the switch-off body plus
    edge_leased and overlap_workspaces, both only with admission on; its
    admits are the switch-off case's; and its admits_leased is Python's
    answer to a leased request per probe (async_settle_admits_request with
    leased=True, which snapshot_projection reads), recomputed here, and what
    the published members say: admitted, and named by overlap_workspaces.
    The members' other spellings are refused, each for its member."""
    vectors = json.loads(VECTORS.OUTPUT_ADMISSION.read_text())
    cases, probes = vectors["cases"], vectors["probes"]
    published = {c["name"]: c for c in cases if c["settings"] is not None}
    leased = [c for c in published.values() if c["settings"]["leased"]]
    assert len(leased) == len(published) // 2 == 72
    answers, members_seen = set(), set()
    for case in leased:
        off = published[case["name"].removesuffix(":leased")]
        assert off["admits_leased"] is None and not off["settings"]["leased"], case["name"]
        assert case["admits"] == off["admits"], case["name"]
        s = case["settings"]
        settings = VECTORS.admission_settings(s["admission"], s["pilots"], s["overlap"], s["fastpath"],
                                              s.get("exclude"), s.get("reserved", ""), leased=True)
        policy = parse_edge_policy(case["body"])
        assert canonical_edge_policy_bytes(policy).decode("ascii") == case["body"]
        parsed, before = policy.async_settle, parse_edge_policy(off["body"]).async_settle
        # The switch adds the two members and changes nothing else.
        assert parsed.model_copy(update={"edge_leased": None, "overlap_workspaces": None}) == before, case["name"]
        assert (parsed.edge_leased is True) is s["admission"], case["name"]
        if not s["admission"]:
            assert case["body"] == off["body"], case["name"]
        for ws in probes:
            python = settings.async_settle_admission_enabled and settings.async_settle_admits_request(ws, leased=True)
            members = case["admits"][ws] and (
                parsed.edge_leased is not True or ws in (parsed.overlap_workspaces or ()))
            assert case["admits_leased"][ws] is python is members, (case["name"], ws)
            answers.add((case["admits"][ws], python))
        if parsed.overlap_workspaces:
            members_seen.add("overlap_workspaces")
    # An admitted workspace whose leased request takes no ticket, one still
    # ticketed (the overlap list's), and one not admitted at all.
    assert answers == {(True, False), (True, True), (False, False)}
    assert members_seen == {"overlap_workspaces"}
    refused = [c for c in cases if c.get("refused_member") is not None]
    assert [c["name"].removeprefix("refused:") for c in refused] == list(VECTORS.LEASED_REFUSED)
    for case in refused:
        assert case["accept"] is False
        with pytest.raises(ValidationError) as caught:
            parse_edge_policy(case["body"])
        assert case["refused_member"] in str(caught.value), case["name"]


def test_the_leased_answer_switch_defaults_off_and_reads_its_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert Settings(_env_file=None, environment="test", sentry_dsn=None).fastpath_edge_async_leased is False  # type: ignore[call-arg]
    monkeypatch.setenv("TR_FASTPATH_EDGE_ASYNC_LEASED", "true")
    assert Settings(_env_file=None, environment="test", sentry_dsn=None).fastpath_edge_async_leased is True  # type: ignore[call-arg]


def test_the_leased_answer_switch_off_preserves_published_bytes() -> None:
    """Off, the body is byte-identical to the committed golden and to the
    body of every admission combination from before the switch; on with
    admission off, too: the members need admission."""
    assert canonical_edge_policy_bytes(VECTORS.policy(VECTORS.fixture_settings())) == VECTORS.OUTPUT_BODY.read_bytes()
    assert "edge_leased" not in VECTORS.OUTPUT_BODY.read_text()
    assert "overlap_workspaces" not in VECTORS.OUTPUT_BODY.read_text()
    on = VECTORS.fixture_settings(fastpath_edge_async_leased=True)
    assert canonical_edge_policy_bytes(VECTORS.policy(on)) == VECTORS.OUTPUT_BODY.read_bytes()


def test_the_publisher_writes_the_leased_members_only_with_admission_and_the_switch() -> None:
    def members(**overrides: Any) -> dict[str, Any]:
        settings = VECTORS.fixture_settings(**overrides)
        async_settle = json.loads(canonical_edge_policy_bytes(VECTORS.policy(settings)))["async_settle"]
        return {k: v for k, v in async_settle.items() if k in ("edge_leased", "overlap_workspaces")}

    admission = {"async_settle_enabled": True, "async_settle_protection": True}
    assert members() == {}
    assert members(fastpath_edge_async_leased=True) == {}
    assert members(**admission) == {}
    assert members(**admission, fastpath_edge_async_leased=True) == {"edge_leased": True}
    # The overlap list's workspaces admission covers, sorted; one admission
    # leaves out (outside a named pilot set) is not named.
    assert members(**admission, fastpath_edge_async_leased=True, fastpath_pilot_workspaces="",
                   async_settle_fastpath_overlap_workspaces="ws-synthetic-b,ws-synthetic-a") == {
        "edge_leased": True, "overlap_workspaces": ["ws-synthetic-a", "ws-synthetic-b"]}
    assert members(**admission, fastpath_edge_async_leased=True, fastpath_pilot_workspaces="",
                   async_settle_pilot_workspaces="ws-synthetic-a",
                   async_settle_fastpath_overlap_workspaces="ws-synthetic-b,ws-synthetic-a") == {
        "edge_leased": True, "overlap_workspaces": ["ws-synthetic-a"]}


def test_rollout_renders_the_leased_answer_switch_as_a_literal_true() -> None:
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text()
    assert re.findall(r'"TR_FASTPATH_EDGE_ASYNC_LEASED=[^"]*"', rollout) == [
        '"TR_FASTPATH_EDGE_ASYNC_LEASED=true"']


def test_edge_decide_reads_its_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TR_FASTPATH_EDGE_DECIDE_ASYNC", "true")
    assert Settings(environment="test", sentry_dsn=None).fastpath_edge_decide_async is True
    monkeypatch.setenv("TR_FASTPATH_EDGE_DECIDE_ASYNC", "false")
    assert Settings(environment="test", sentry_dsn=None).fastpath_edge_decide_async is False


def test_rollout_renders_edge_decide_as_a_literal_true() -> None:
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text()
    assert re.findall(r'"TR_FASTPATH_EDGE_DECIDE_ASYNC=[^"]*"', rollout) == [
        '"TR_FASTPATH_EDGE_DECIDE_ASYNC=true"']


# --- fastpath_pilot_key_windows (docs/design/fast-admission-e2-key-windows.md section 5) ---

def test_key_windows_defaults_off_and_reads_its_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TR_FASTPATH_PILOT_KEY_WINDOWS", raising=False)
    assert Settings(_env_file=None, environment="test", sentry_dsn=None).fastpath_pilot_key_windows == "off"  # type: ignore[call-arg]
    for mode in ("off", "alert", "enforce"):
        monkeypatch.setenv("TR_FASTPATH_PILOT_KEY_WINDOWS", mode)
        assert Settings(_env_file=None, environment="test", sentry_dsn=None).fastpath_pilot_key_windows == mode  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["", "OFF", "Alert", "enforcing", "on", "true", "false", "0", " off"])
def test_key_windows_refuses_any_other_spelling(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A switch with a silent spelling is no switch: anything but the three
    values refuses to start, so the previous revision keeps serving."""
    with pytest.raises(ValidationError, match="fastpath_pilot_key_windows"):
        Settings(environment="test", sentry_dsn=None, fastpath_pilot_key_windows=value)
    monkeypatch.setenv("TR_FASTPATH_PILOT_KEY_WINDOWS", value)
    with pytest.raises(ValidationError, match="fastpath_pilot_key_windows"):
        Settings(_env_file=None, environment="test", sentry_dsn=None)  # type: ignore[call-arg]


def test_off_publishes_no_key_windows_member_and_the_bytes_of_today(key) -> None:
    """Off (the default) the body has no fastpath_pilot_key_windows, so a Go
    node that does not know the member is unaffected: the off body is the
    alert body without that one member, byte for byte, and the golden body
    (written before the member existed, unchanged here) is still what the
    publisher writes (test_the_golden_files_are_what_the_python_publisher_writes_now)."""
    default = _publisher(_settings(key), Clock(T0)).current().body
    assert _settings(key).fastpath_pilot_key_windows == "off"
    assert b"fastpath_pilot_key_windows" not in default
    off = _publisher(_settings(key, fastpath_pilot_key_windows="off"), Clock(T0)).current().body
    assert off == default
    alert = json.loads(_publisher(_settings(key, fastpath_pilot_key_windows="alert"), Clock(T0)).current().body)
    assert alert.pop("fastpath_pilot_key_windows") == "alert"
    assert json.dumps(alert, sort_keys=True, separators=(",", ":")).encode("ascii") == default
    assert b"fastpath_pilot_key_windows" not in VECTORS.render_body()
    assert VECTORS.fixture_settings().fastpath_pilot_key_windows == "off"


@pytest.mark.parametrize("mode", ["alert", "enforce"])
def test_alert_and_enforce_publish_the_member_signed(key, mode: str) -> None:
    settings = _settings(key, fastpath_pilot_key_windows=mode)
    client = TestClient(_app(settings, _publisher(settings, Clock(T0))))
    response = _get(client)
    assert response.status_code == 200
    body, _claims = _verify(response, settings, key[1], T0)
    assert json.loads(body)["fastpath_pilot_key_windows"] == mode
    policy = parse_edge_policy(body)
    assert policy.fastpath_pilot_key_windows == mode
    assert canonical_edge_policy_bytes(policy) == body


def test_the_golden_files_ignore_the_key_windows_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TR_FASTPATH_PILOT_KEY_WINDOWS", "enforce")
    # Positive control: the environment does reach an unpinned Settings.
    assert Settings(environment="test", sentry_dsn=None).fastpath_pilot_key_windows == "enforce"
    assert VECTORS.render_body() == VECTORS.OUTPUT_BODY.read_bytes()
    assert VECTORS.OUTPUT_MANIFEST.read_text() == VECTORS.render_manifest()


def test_rollout_renders_key_windows_as_a_literal_enforce() -> None:
    """Enforce, a literal: docs/design/fast-admission-e2-key-windows.md section
    8.3 records the gate taken on 2026-11-28; off is the way back."""
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text()
    assert re.findall(r'"TR_FASTPATH_PILOT_KEY_WINDOWS=[^"]*"', rollout) == [
        '"TR_FASTPATH_PILOT_KEY_WINDOWS=enforce"']


# --- fastpath_pilot_strict_keys (docs/design/fast-admission-e2-strict-keys.md section 5) ---

def test_strict_keys_defaults_off_and_reads_its_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TR_FASTPATH_PILOT_STRICT_KEYS", raising=False)
    assert Settings(_env_file=None, environment="test", sentry_dsn=None).fastpath_pilot_strict_keys == "off"  # type: ignore[call-arg]
    for mode in ("off", "shadow", "enforce"):
        monkeypatch.setenv("TR_FASTPATH_PILOT_STRICT_KEYS", mode)
        assert Settings(_env_file=None, environment="test", sentry_dsn=None).fastpath_pilot_strict_keys == mode  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["", "OFF", "Shadow", "alert", "on", "true", "false", "0", " off", "enforcing"])
def test_strict_keys_refuses_any_other_spelling(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Anything but the three values refuses to start, so the previous
    revision keeps serving."""
    with pytest.raises(ValidationError, match="fastpath_pilot_strict_keys"):
        Settings(environment="test", sentry_dsn=None, fastpath_pilot_strict_keys=value)
    monkeypatch.setenv("TR_FASTPATH_PILOT_STRICT_KEYS", value)
    with pytest.raises(ValidationError, match="fastpath_pilot_strict_keys"):
        Settings(_env_file=None, environment="test", sentry_dsn=None)  # type: ignore[call-arg]


def test_off_publishes_no_strict_keys_member_and_the_bytes_of_today(key) -> None:
    """Off (the default) the body has no fastpath_pilot_strict_keys, so a Go
    node that does not know the member is unaffected: the off body is the
    shadow body without that one member, byte for byte, and the golden body
    is still what the publisher writes."""
    default = _publisher(_settings(key), Clock(T0)).current().body
    assert _settings(key).fastpath_pilot_strict_keys == "off"
    assert b"fastpath_pilot_strict_keys" not in default
    off = _publisher(_settings(key, fastpath_pilot_strict_keys="off"), Clock(T0)).current().body
    assert off == default
    shadow = json.loads(_publisher(_settings(key, fastpath_pilot_strict_keys="shadow"), Clock(T0)).current().body)
    assert shadow.pop("fastpath_pilot_strict_keys") == "shadow"
    assert json.dumps(shadow, sort_keys=True, separators=(",", ":")).encode("ascii") == default
    assert b"fastpath_pilot_strict_keys" not in VECTORS.render_body()
    assert VECTORS.fixture_settings().fastpath_pilot_strict_keys == "off"


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
def test_shadow_and_enforce_publish_the_strict_member_signed(key, mode: str) -> None:
    settings = _settings(key, fastpath_pilot_strict_keys=mode)
    client = TestClient(_app(settings, _publisher(settings, Clock(T0))))
    response = _get(client)
    assert response.status_code == 200
    body, _claims = _verify(response, settings, key[1], T0)
    assert json.loads(body)["fastpath_pilot_strict_keys"] == mode
    policy = parse_edge_policy(body)
    assert policy.fastpath_pilot_strict_keys == mode
    assert canonical_edge_policy_bytes(policy) == body


def test_the_strict_member_is_independent_of_the_key_windows_member(key) -> None:
    """The two switches publish apart: either alone, both, neither."""
    for windows, strict in (("off", "enforce"), ("enforce", "off"), ("enforce", "shadow"), ("alert", "enforce")):
        body = json.loads(_publisher(_settings(key, fastpath_pilot_key_windows=windows,
                                               fastpath_pilot_strict_keys=strict), Clock(T0)).current().body)
        assert body.get("fastpath_pilot_key_windows") == (None if windows == "off" else windows)
        assert body.get("fastpath_pilot_strict_keys") == (None if strict == "off" else strict)


def test_the_golden_files_ignore_the_strict_keys_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TR_FASTPATH_PILOT_STRICT_KEYS", "enforce")
    # Positive control: the environment does reach an unpinned Settings.
    assert Settings(environment="test", sentry_dsn=None).fastpath_pilot_strict_keys == "enforce"
    assert VECTORS.render_body() == VECTORS.OUTPUT_BODY.read_bytes()
    assert VECTORS.OUTPUT_MANIFEST.read_text() == VECTORS.render_manifest()


def test_rollout_renders_strict_keys_as_a_literal_enforce() -> None:
    """Enforce, a literal (docs/design/fast-admission-e2-strict-keys.md section
    8 step 6): section 6 records the gate taken on 2026-11-30; off is the way
    back."""
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text()
    assert re.findall(r'"TR_FASTPATH_PILOT_STRICT_KEYS=[^"]*"', rollout) == [
        '"TR_FASTPATH_PILOT_STRICT_KEYS=enforce"']


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
def test_a_strict_keys_member_parses_and_stays_canonical(mode: str) -> None:
    decoded = {**json.loads(_golden_body()), "fastpath_pilot_strict_keys": mode}
    raw = json.dumps(decoded, sort_keys=True, separators=(",", ":"))
    policy = parse_edge_policy(raw)
    assert policy.fastpath_pilot_strict_keys == mode
    assert canonical_edge_policy_bytes(policy) == raw.encode("ascii")
    # Absent parses as off (None) and re-encodes without the member.
    assert parse_edge_policy(_golden_body()).fastpath_pilot_strict_keys is None


@pytest.mark.parametrize("value", ["off", None, "Enforce", "alert", True, 1, ""])
def test_the_body_parser_refuses_another_strict_keys_member(value: Any) -> None:
    decoded = json.loads(_golden_body())
    parse_edge_policy(json.dumps(decoded, sort_keys=True, separators=(",", ":")))
    with pytest.raises((ValueError, ValidationError)):
        parse_edge_policy(json.dumps({**decoded, "fastpath_pilot_strict_keys": value}, sort_keys=True,
                                     separators=(",", ":")))


def test_the_strict_keys_setting_is_the_edges_alone() -> None:
    """Python's own pilot keeps every strict key out under every mode
    (pilot_reason's key_cap for budget_strict, tests/test_fastpath_frontdoor.py):
    its leased branch reads no tr_key_limit row, so it could not keep the
    strict path's 402 for a missing one. Only the publisher reads the
    setting."""
    readers = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "src" / "trusted_router").rglob("*.py")
        if "fastpath_pilot_strict_keys" in path.read_text(encoding="utf-8")
    )
    assert readers == [
        "src/trusted_router/config.py",
        "src/trusted_router/edge_policy.py",
        "src/trusted_router/services/edge_policy_publisher.py",
    ]
    source = (ROOT / "src" / "trusted_router" / "routes" / "internal" / "gateway.py").read_text()
    assert "budget_strict=bool(api_key.budget_strict)," in source


# --- fastpath_pilot_soft_caps (docs/design/fast-admission-e2-soft-caps.md section 5) ---

def test_soft_caps_defaults_off_and_reads_its_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TR_FASTPATH_PILOT_SOFT_CAPS", raising=False)
    assert Settings(_env_file=None, environment="test", sentry_dsn=None).fastpath_pilot_soft_caps == "off"  # type: ignore[call-arg]
    for mode in ("off", "shadow", "enforce"):
        monkeypatch.setenv("TR_FASTPATH_PILOT_SOFT_CAPS", mode)
        assert Settings(_env_file=None, environment="test", sentry_dsn=None).fastpath_pilot_soft_caps == mode  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["", "OFF", "Shadow", "alert", "on", "true", "false", "0", " off", "enforcing", "10"])
def test_soft_caps_refuses_any_other_spelling(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Anything but the three values refuses to start, so the previous
    revision keeps serving."""
    with pytest.raises(ValidationError, match="fastpath_pilot_soft_caps"):
        Settings(environment="test", sentry_dsn=None, fastpath_pilot_soft_caps=value)
    monkeypatch.setenv("TR_FASTPATH_PILOT_SOFT_CAPS", value)
    with pytest.raises(ValidationError, match="fastpath_pilot_soft_caps"):
        Settings(_env_file=None, environment="test", sentry_dsn=None)  # type: ignore[call-arg]


def test_off_publishes_no_soft_caps_member_and_the_bytes_of_today(key) -> None:
    """Off (the default) the body has no fastpath_pilot_soft_caps, so a Go
    node that does not know the member is unaffected: the off body is the
    shadow body without that one member, byte for byte, and the golden body
    is still what the publisher writes."""
    default = _publisher(_settings(key), Clock(T0)).current().body
    assert _settings(key).fastpath_pilot_soft_caps == "off"
    assert b"fastpath_pilot_soft_caps" not in default
    off = _publisher(_settings(key, fastpath_pilot_soft_caps="off"), Clock(T0)).current().body
    assert off == default
    shadow = json.loads(_publisher(_settings(key, fastpath_pilot_soft_caps="shadow"), Clock(T0)).current().body)
    assert shadow.pop("fastpath_pilot_soft_caps") == "shadow"
    assert json.dumps(shadow, sort_keys=True, separators=(",", ":")).encode("ascii") == default
    assert b"fastpath_pilot_soft_caps" not in VECTORS.render_body()
    assert VECTORS.fixture_settings().fastpath_pilot_soft_caps == "off"


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
def test_shadow_and_enforce_publish_the_soft_caps_member_signed(key, mode: str) -> None:
    settings = _settings(key, fastpath_pilot_soft_caps=mode)
    client = TestClient(_app(settings, _publisher(settings, Clock(T0))))
    response = _get(client)
    assert response.status_code == 200
    body, _claims = _verify(response, settings, key[1], T0)
    assert json.loads(body)["fastpath_pilot_soft_caps"] == mode
    policy = parse_edge_policy(body)
    assert policy.fastpath_pilot_soft_caps == mode
    assert canonical_edge_policy_bytes(policy) == body


def test_the_soft_caps_member_is_independent_of_the_other_key_members(key) -> None:
    """The three key switches publish apart: any alone, all, none; and the
    canonical order puts soft_caps before strict_keys."""
    for windows, strict, soft in (("off", "off", "enforce"), ("enforce", "off", "off"), ("enforce", "enforce", "shadow"),
                                  ("alert", "shadow", "enforce"), ("off", "enforce", "off")):
        raw = _publisher(_settings(key, fastpath_pilot_key_windows=windows, fastpath_pilot_strict_keys=strict,
                                   fastpath_pilot_soft_caps=soft), Clock(T0)).current().body
        body = json.loads(raw)
        assert body.get("fastpath_pilot_key_windows") == (None if windows == "off" else windows)
        assert body.get("fastpath_pilot_strict_keys") == (None if strict == "off" else strict)
        assert body.get("fastpath_pilot_soft_caps") == (None if soft == "off" else soft)
        if soft != "off" and strict != "off":
            assert raw.index(b'"fastpath_pilot_soft_caps"') < raw.index(b'"fastpath_pilot_strict_keys"')
        assert canonical_edge_policy_bytes(parse_edge_policy(raw)) == raw


def test_the_golden_files_ignore_the_soft_caps_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TR_FASTPATH_PILOT_SOFT_CAPS", "enforce")
    # Positive control: the environment does reach an unpinned Settings.
    assert Settings(environment="test", sentry_dsn=None).fastpath_pilot_soft_caps == "enforce"
    assert VECTORS.render_body() == VECTORS.OUTPUT_BODY.read_bytes()
    assert VECTORS.OUTPUT_MANIFEST.read_text() == VECTORS.render_manifest()


def test_rollout_renders_soft_caps_as_a_literal_shadow() -> None:
    """Shadow, a literal (docs/design/fast-admission-e2-soft-caps.md section
    6, docs/runbooks/fastpath-edge-decide.md section 8): enforce waits for the
    gate, 20,000 soft_cap_admits with zero soft_cap_would_admit_python_refused
    and zero soft_cap_race_unconfirmed, beside 100 near-cap refusals across
    10 keys."""
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text()
    assert re.findall(r'"TR_FASTPATH_PILOT_SOFT_CAPS=[^"]*"', rollout) == [
        '"TR_FASTPATH_PILOT_SOFT_CAPS=shadow"']


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
def test_a_soft_caps_member_parses_and_stays_canonical(mode: str) -> None:
    decoded = {**json.loads(_golden_body()), "fastpath_pilot_soft_caps": mode}
    raw = json.dumps(decoded, sort_keys=True, separators=(",", ":"))
    policy = parse_edge_policy(raw)
    assert policy.fastpath_pilot_soft_caps == mode
    assert canonical_edge_policy_bytes(policy) == raw.encode("ascii")
    # Absent parses as off (None) and re-encodes without the member.
    assert parse_edge_policy(_golden_body()).fastpath_pilot_soft_caps is None


@pytest.mark.parametrize("value", ["off", None, "Enforce", "alert", True, 1, 10, ""])
def test_the_body_parser_refuses_another_soft_caps_member(value: Any) -> None:
    decoded = json.loads(_golden_body())
    parse_edge_policy(json.dumps(decoded, sort_keys=True, separators=(",", ":")))
    with pytest.raises((ValueError, ValidationError)):
        parse_edge_policy(json.dumps({**decoded, "fastpath_pilot_soft_caps": value}, sort_keys=True,
                                     separators=(",", ":")))


def test_the_soft_caps_setting_is_the_edges_alone() -> None:
    """Python's own pilot keeps every capped key out under every mode
    (pilot_key_capped, tests/test_fastpath_frontdoor.py): its leased branch
    reads no tr_key_limit row, so it could not tell a key far from its cap
    from one at it. Only the publisher reads the setting, and the route still
    reserves on every capped key it answers."""
    readers = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "src" / "trusted_router").rglob("*.py")
        if "fastpath_pilot_soft_caps" in path.read_text(encoding="utf-8")
    )
    assert readers == [
        "src/trusted_router/config.py",
        "src/trusted_router/edge_policy.py",
        "src/trusted_router/services/edge_policy_publisher.py",
    ]
    source = (ROOT / "src" / "trusted_router" / "routes" / "internal" / "gateway.py").read_text()
    assert "key_capped=_fastpath.pilot_key_capped(settings.fastpath_pilot_key_windows, api_key)," in source
    assert "skip_key_limit=api_key.limit_microdollars is None and not api_key.budget_strict," in source
    from trusted_router.services.fastpath_frontdoor import pilot_key_capped
    from trusted_router.storage_models import ApiKey

    capped = ApiKey(hash="kh", salt="s", secret_hash="x", lookup_hash="lh", name="n", label="l",  # noqa: S106
                    workspace_id="ws", creator_user_id="u", limit_microdollars=10_000_000)
    for mode in ("off", "alert", "enforce"):
        assert pilot_key_capped(mode, capped)


def test_ticket_authority_is_the_runtime_read_at_each_signing(key) -> None:
    """A signer, an epoch of at least 1 and a journal region, each required,
    read from the runtime when signing, not when the publisher was built."""
    clock = Clock(T0)
    holder: dict[str, Any] = {"runtime": None}
    publisher = _publisher(_settings(key), clock, runtime=lambda: holder["runtime"])
    cases = [
        (None, False),
        (_runtime(), True),
        (_runtime(signer=False), False),
        (_runtime(epoch=0), False),
        (_runtime(epoch=2), True),
        (_runtime(journal_region=""), False),
        # No journal region of its own: the serving region stands for it.
        (_runtime(journal_region=None), True),
    ]
    for runtime, authority in cases:
        holder["runtime"] = runtime
        published = json.loads(publisher.current().body)["async_settle"]
        assert published["ticket_authority"] is authority, runtime
        clock.now += REFRESH_SECONDS


def test_typed_records_is_the_async_authorize_branchs_typed(key) -> None:
    """gateway.py passes typed = a typed billing store whose
    request_record_write_mode is "typed"."""
    for store, typed in ((None, False), (object(), False), (TypedStore("legacy"), False),
                         (TypedStore("dual"), False), (TypedStore("typed"), True)):
        published = json.loads(_publisher(_settings(key), Clock(T0), store=store).current().body)
        assert published["async_settle"]["typed_records"] is typed, store


def _signed(publisher: EdgePolicyPublisher) -> Any:
    publisher._clock = Clock(T0)
    publisher._monotonic = Clock(1_000.53125)
    try:
        return publisher.current()
    except PolicyUnavailable:
        assert publisher.idle(120)
        return publisher.current()


def test_the_installed_publisher_reads_the_apps_runtime_when_it_signs(key) -> None:
    """main.py installs the publisher before app.state.async_settle: the
    publisher must read the runtime when it signs. Without a ticket key the
    app's own runtime has no authority; one installed afterwards does."""
    settings = _settings(key)
    own = _app(settings)
    assert own.state.async_settle.signer is None
    assert json.loads(_signed(own.state.edge_policy_publisher).body)["async_settle"]["ticket_authority"] is False
    replaced = _app(settings)
    replaced.state.async_settle = _runtime()
    published = json.loads(_signed(replaced.state.edge_policy_publisher).body)
    assert published["async_settle"]["ticket_authority"] is True


def test_each_signing_refreshes_the_stage_d_policy_first(key) -> None:
    clock = Clock(T0)
    resolver = Resolver(frozenset({DIGEST_A}))
    publisher = _publisher(_settings(key), clock, resolver)
    # The refresh lands a new set: the body signed after it carries that set.
    resolver.on_refresh = lambda: setattr(resolver, "digests", frozenset({DIGEST_A, DIGEST_B}))
    first = publisher.current()
    assert json.loads(first.body)["accepted_image_digests"] == [DIGEST_A, DIGEST_B]
    # Bounded by the interval cache: polls before refresh_at neither refresh nor sign.
    for instant in (T0 + 1, T0 + REFRESH_SECONDS - 1):
        clock.now = instant
        assert publisher.current() is first
    assert (resolver.refreshes, publisher.signatures, resolver.kicks) == (1, 1, 0)
    clock.now = T0 + REFRESH_SECONDS
    publisher.current()
    assert (resolver.refreshes, publisher.signatures) == (2, 2)


def test_a_failed_refresh_signs_nothing_and_answers_503_after_not_after(key, caplog) -> None:
    settings = _settings(key)
    clock = Clock(T0)
    resolver = Resolver(frozenset({DIGEST_A}))
    publisher = _publisher(settings, clock, resolver)
    first = publisher.current()
    resolver.refresh_ok = False
    caplog.set_level(logging.WARNING)
    # Past refresh_at the refresh fails: nothing new is signed, and the last
    # copy is served while it is within its not_after.
    clock.now = T0 + REFRESH_SECONDS
    assert publisher.current() is first
    assert (resolver.refreshes, publisher.signatures) == (2, 1)
    assert "edge policy unavailable: digest-policy-unavailable" in [r.getMessage() for r in caplog.records]
    # Within the backoff, no second refresh.
    clock.now = T0 + REFRESH_SECONDS + publisher_module.ERROR_RETRY_SECONDS - 1
    assert publisher.current() is first and resolver.refreshes == 2
    # At not_after the copy is gone: 503 digest-policy-unavailable.
    clock.now = T0 + LIFETIME_SECONDS
    client = TestClient(_app(settings, publisher))
    response = _get(client)
    assert response.status_code == 503
    assert response.json() == {"status": "digest-policy-unavailable",
                               "retry_at": clock.now + publisher_module.ERROR_RETRY_SECONDS}
    assert response.headers["retry-after"] == str(publisher_module.ERROR_RETRY_SECONDS)
    assert (resolver.refreshes, publisher.signatures) == (3, 1)
    clock.now += publisher_module.ERROR_RETRY_SECONDS - 1
    assert _get(client).json()["status"] == "digest-policy-unavailable"
    assert resolver.refreshes == 3
    # Positive control: the refresh succeeds again, and a new body is signed.
    resolver.refresh_ok = True
    clock.now += 1
    assert _get(client).status_code == 200
    assert (resolver.refreshes, publisher.signatures) == (4, 2)


def test_without_a_release_the_set_is_the_break_glass_override_alone(key) -> None:
    settings = _settings(key, spend_lease_accepted_gcp_image_digests=DIGEST_C)
    resolver = Resolver(frozenset({DIGEST_A}), release=False)
    body = json.loads(_publisher(settings, Clock(T0), resolver).current().body)
    assert body["accepted_image_digests"] == [DIGEST_C] and resolver.refreshes == 0
    # No resolver at all: the same.
    body = json.loads(_publisher(settings, Clock(T0), None).current().body)
    assert body["accepted_image_digests"] == [DIGEST_C]
    # Positive control: with a release, the refreshed set joins the override.
    resolver.release = True
    body = json.loads(_publisher(settings, Clock(T0), resolver).current().body)
    assert body["accepted_image_digests"] == [DIGEST_A, DIGEST_C] and resolver.refreshes == 1


def test_the_real_resolver_refreshes_and_its_failure_is_a_503(key, monkeypatch) -> None:
    import httpx

    from trusted_router import stage_d_policy
    from trusted_router.stage_d_policy import StageDPolicyResolver

    # The wait for the fetch's thread is a real one: a limit for a hang alone.
    monkeypatch.setattr(stage_d_policy, "REFRESH_TIMEOUT_SECONDS", 180.0)
    fetches: list[Any] = []

    def unreachable(**kwargs: Any) -> Any:
        fetches.append(kwargs)
        raise httpx.ConnectError("unreachable")

    settings = _settings(key, spend_lease_accepted_gcp_image_digests=DIGEST_C)
    # The resolver reads the watermark as a floor before it fetches: none yet.
    no_watermark = SimpleNamespace(highest_sequence=lambda plane: None)
    failing = StageDPolicyResolver(settings, no_watermark, verifier=object(),  # type: ignore[arg-type]
                                   release_urls=["https://release.invalid/trust"],
                                   client_factory=unreachable)
    assert failing.release_configured() is True
    with pytest.raises(PolicyUnavailable) as refused:
        _publisher(settings, Clock(T0), failing).current()  # type: ignore[arg-type]
    assert refused.value.status == "digest-policy-unavailable" and len(fetches) == 1
    # Positive control: no release configured, no fetch, the override alone.
    idle = StageDPolicyResolver(settings, object(), verifier=object(),  # type: ignore[arg-type]
                                release_urls=[], client_factory=unreachable)
    assert idle.release_configured() is False
    body = json.loads(_publisher(settings, Clock(T0), idle).current().body)  # type: ignore[arg-type]
    assert body["accepted_image_digests"] == [DIGEST_C] and len(fetches) == 1


def _joins_of_workers(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """Each wait for one of the publisher's background workers to end, from
    the moment its thread exists."""
    import threading

    joins: list[float | None] = []
    join = threading.Thread.join

    def recorded(thread: threading.Thread, timeout: float | None = None) -> None:
        if thread.name == "edge-policy-sign":
            joins.append(timeout)
        join(thread, timeout)

    monkeypatch.setattr(threading.Thread, "join", recorded)
    return joins


def test_a_hanging_refresh_never_delays_a_poll_and_runs_once(key, monkeypatch) -> None:
    """The refresh and signing run in one background worker: polls neither
    wait on it nor start a second one."""
    import threading

    # Release happens only after every poll has returned, so returning proves
    # no poll waited on the worker.
    entered, release = threading.Event(), threading.Event()
    resolver = Resolver(frozenset({DIGEST_A}))
    resolver.on_refresh = lambda: (entered.set(), release.wait(HOLD))
    settings = _settings(key)
    clock = Clock(T0)
    publisher = _publisher(settings, clock, resolver, background=True)
    publisher._monotonic = Clock(1_000.53125)
    joins = _joins_of_workers(monkeypatch)
    client = TestClient(_app(settings, publisher))
    try:
        # No copy yet: 503 compiling at once, while the worker hangs.
        response = _get(client)
        assert response.status_code == 503 and response.json()["status"] == "compiling"
        assert response.headers["retry-after"] == str(publisher_module.COMPILING_RETRY_SECONDS)
        assert entered.wait(120)
        # Concurrent polls: every one answers at once, and none starts a second refresh.
        answers: list[int] = []

        def poll() -> None:
            try:
                publisher.current()
                answers.append(200)
            except PolicyUnavailable as exc:
                answers.append(503 if exc.status == "compiling" else 0)

        threads = [threading.Thread(target=poll) for _ in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(120)
        assert all(not thread.is_alive() for thread in threads)
        assert answers == [503] * 16
        assert resolver.refreshes == 1 and publisher.attempts == 1
        assert joins == []
        assert not release.is_set()
    finally:
        release.set()
    assert publisher.idle(120)
    first = publisher.current()
    assert resolver.refreshes == 1 and publisher.signatures == 1
    # Past refresh_at, a hanging refresh: the cached copy is served at once.
    entered.clear()
    release.clear()
    joins.clear()
    clock.now = first.refresh_at
    try:
        for _ in range(8):
            assert publisher.current() is first
        assert entered.wait(120)
        assert resolver.refreshes == 2 and publisher.attempts == 2
        assert joins == []
        assert not release.is_set()
    finally:
        release.set()
    assert publisher.idle(120)
    # Positive control: the background signing landed and is now served.
    later = publisher.current()
    assert later is not first and later.issued_at == first.refresh_at


def test_a_hung_worker_is_abandoned_after_its_deadline(key, caplog) -> None:
    import threading

    entered, release = threading.Event(), threading.Event()
    resolver = Resolver(frozenset({DIGEST_A}))
    hang = {"on": True}

    def maybe_hang() -> None:
        if hang["on"]:
            entered.set()
            release.wait(120)

    resolver.on_refresh = maybe_hang
    settings = _settings(key)
    ticks = Clock(1_000.53125)
    publisher = build_publisher(settings, clock=Clock(T0), resolver=lambda: resolver,
                                typed_store=lambda: None, monotonic=ticks)
    caplog.set_level(logging.WARNING)
    abandoned_worker: Any = None
    try:
        with pytest.raises(PolicyUnavailable) as busy:
            publisher.current()
        assert busy.value.status == "compiling" and entered.wait(120)
        abandoned_worker = publisher._worker
        assert abandoned_worker is not None
        # Within the deadline: still in flight, no second worker.
        ticks.now += int(publisher_module.WORKER_DEADLINE_SECONDS)
        with pytest.raises(PolicyUnavailable):
            publisher.current()
        assert (publisher.attempts, publisher.abandoned) == (1, 0)
        # Past it: the hung worker is abandoned and a fresh one starts.
        hang["on"] = False
        ticks.now += 1
        try:
            publisher.current()
        except PolicyUnavailable as exc:
            assert exc.status == "compiling"
        assert (publisher.attempts, publisher.abandoned) == (2, 1)
        deadline = int(publisher_module.WORKER_DEADLINE_SECONDS)
        assert f"edge policy signing worker abandoned after {deadline} s" in [
            r.getMessage() for r in caplog.records]
        assert publisher.idle(120)
        fresh = publisher.current()
        assert publisher.signatures == 1
    finally:
        release.set()
    # The abandoned worker finishes late: its outcome is discarded.
    abandoned_worker.join(timeout=120)
    assert not abandoned_worker.is_alive()
    assert publisher.signatures == 2
    assert publisher.current() is fresh


def test_resolver_refreshes_are_serialized_with_kicks_worker(key) -> None:
    """refresh_now() waits for an in-flight kick refresh: two refreshes never
    overlap, so an older verified policy cannot land after a newer one."""
    import threading

    from trusted_router.stage_d_policy import StageDPolicyResolver

    settings = _settings(key)
    resolver = StageDPolicyResolver(settings, object(), verifier=object(),  # type: ignore[arg-type]
                                    release_urls=["https://release.invalid/trust"])
    gate, entered = threading.Event(), threading.Semaphore(0)
    waiting_for_lock = threading.Event()
    state = {"active": 0, "peak": 0, "calls": 0}
    lock = threading.Lock()
    real_refresh_lock = resolver._refresh_lock

    class _ObservedLock:
        def __enter__(self) -> None:
            if not real_refresh_lock.acquire(blocking=False):
                waiting_for_lock.set()
                real_refresh_lock.acquire()

        def __exit__(self, *exc: Any) -> None:
            real_refresh_lock.release()

    resolver._refresh_lock = _ObservedLock()  # type: ignore[assignment]

    def slow_refresh() -> bool:
        with lock:
            state["active"] += 1
            state["calls"] += 1
            state["peak"] = max(state["peak"], state["active"])
            if state["calls"] >= 2:
                waiting_for_lock.set()
        entered.release()
        gate.wait(120)
        with lock:
            state["active"] -= 1
        return True

    resolver.refresh = slow_refresh  # type: ignore[method-assign]
    publisher_refresh = threading.Thread(target=resolver.refresh_now)
    try:
        resolver.kick()
        assert entered.acquire(timeout=120)
        publisher_refresh.start()
        # It waits on the kick worker's refresh rather than overlapping it.
        assert waiting_for_lock.wait(timeout=120)
        assert state["calls"] == 1 and publisher_refresh.is_alive()
    finally:
        gate.set()
        if publisher_refresh.ident is not None:
            publisher_refresh.join(120)
    assert not publisher_refresh.is_alive()
    assert state["calls"] == 2 and state["peak"] == 1
    # Positive control: the unserialized refresh() would overlap. The second
    # refresh above left its permit; these two count from none.
    entered = threading.Semaphore(0)
    gate.clear()
    state.update(active=0, peak=0, calls=0)
    overlapping = [threading.Thread(target=resolver.refresh) for _ in range(2)]
    try:
        for thread in overlapping:
            thread.start()
        assert entered.acquire(timeout=120) and entered.acquire(timeout=120)
    finally:
        gate.set()
        for thread in overlapping:
            if thread.ident is not None:
                thread.join(120)
    assert all(not thread.is_alive() for thread in overlapping)
    assert state["peak"] == 2


STAGE_D_FIXTURE = ROOT / "tests" / "fixtures" / "stage_d" / "stage-d-accepted.json"


class Ticks:
    """A monotonic clock the fake release host advances, shared by the
    resolver's fetches and the publisher's worker deadline."""

    def __init__(self, now: float = 1_000.53125) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class SlowReleaseHost:
    """A release host behind StageDPolicyResolver's ``client_factory`` that
    takes ``op_seconds`` of ``ticks`` to answer each request. ``unavailable``
    hosts answer a bundle 503. ``hold`` maps a request's index to an event
    it waits on before answering, and ``arrived`` to one it sets on arrival.
    """

    def __init__(self, ticks: Ticks, documents: list[bytes]) -> None:
        import threading

        self.ticks, self.documents = ticks, documents
        self.op_seconds = 1.0
        self.unavailable: set[str] = set()
        self.requests = 0
        self.hold: dict[int, Any] = {}
        self.arrived: dict[int, Any] = {}
        self._lock = threading.Lock()

    def __call__(self, **kwargs: Any) -> Any:
        return _HostClient(self)


class _HostClient:
    def __init__(self, host: SlowReleaseHost) -> None:
        self.host = host

    def __enter__(self) -> _HostClient:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def stream(self, method: str, url: Any, headers: Any = None) -> Any:
        import contextlib

        import httpx

        host = self.host
        with host._lock:
            index = host.requests
            host.requests += 1
        if index in host.arrived:
            host.arrived[index].set()
        if index in host.hold:
            assert host.hold[index].wait(120)
        host.ticks.now += host.op_seconds
        url = httpx.URL(str(url))
        bundle = url.path.endswith(".bundle")
        status = 503 if bundle and url.host in host.unavailable else 200
        body = b"bundle" if bundle else host.documents[0]

        def chunks() -> Any:
            yield body

        def raise_for_status() -> None:
            if status != 200:
                request = httpx.Request(method, url)
                raise httpx.HTTPStatusError(
                    "unavailable", request=request,
                    response=httpx.Response(status, request=request))

        response = SimpleNamespace(headers={}, iter_bytes=chunks,
                                   raise_for_status=raise_for_status)
        return contextlib.nullcontext(response)


class AcceptAll:
    def verify(self, document: bytes, bundle: bytes, **kwargs: Any) -> None:
        return None

    def advance(self, **kwargs: Any) -> bool:
        return True

    def highest_sequence(self, **kwargs: Any) -> int | None:
        return None


def _stage_d_document(sequence: int) -> bytes:
    value = json.loads(STAGE_D_FIXTURE.read_bytes())
    value["sequence"] = sequence
    return json.dumps(value).encode()


def _real_resolver(settings: Settings, host: Any, ticks: Ticks,
                   release_urls: list[str] | None = None) -> Any:
    from datetime import UTC, datetime

    from trusted_router.stage_d_policy import StageDPolicyResolver

    return StageDPolicyResolver(
        settings, AcceptAll(), verifier=AcceptAll(), release_urls=release_urls,
        monotonic=ticks, wall_clock=lambda: datetime(2026, 9, 3, 22, tzinfo=UTC),
        client_factory=host,
    )


def _within(seconds: float, target: Any) -> Any:
    """Runs target in a thread and returns or raises its outcome, failing
    when it is still running after ``seconds``."""
    import threading

    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["value"] = target()
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "still running"
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def test_a_slow_release_host_within_its_timeouts_does_not_trip_the_signing_deadline(key, monkeypatch) -> None:
    """Two release URLs, every fetch 4.9 s, the primary's bundle 503: each
    refresh takes 19.6 s, and the publisher's queues behind kick's. The
    worker runs 34 s, past the old fixed 30 s deadline, and is not
    abandoned: the deadline covers two refreshes' bound."""
    import threading

    from trusted_router import stage_d_policy

    # The release host takes its time on the test's clock: the resolver's wait
    # for its fetch, a real one, is no part of it.
    monkeypatch.setattr(stage_d_policy, "REFRESH_TIMEOUT_SECONDS", 180.0)

    ticks = Ticks()
    host = SlowReleaseHost(ticks, [_stage_d_document(1200)])
    host.op_seconds = 4.9
    host.unavailable = {"primary.invalid"}
    settings = _settings(
        key, trust_gcp_release_url="https://primary.invalid/trust/gcp-release.json",
        trust_gcp_release_fallback_urls="https://fallback.invalid/trust/gcp-release.json")
    resolver = _real_resolver(settings, host, ticks)
    publisher = build_publisher(settings, clock=Clock(T0), resolver=lambda: resolver,
                                typed_store=lambda: None, monotonic=ticks)
    # Requests 0-3 are kick's refresh, 4-7 the publisher's.
    kick_in, kick_go = threading.Event(), threading.Event()
    publisher_last, publisher_go = threading.Event(), threading.Event()
    host.hold, host.arrived = {0: kick_go, 7: publisher_go}, {0: kick_in, 7: publisher_last}
    try:
        resolver.kick()
        # Kick's refresh holds _refresh_lock before the publisher's worker starts.
        assert kick_in.wait(120)
        with pytest.raises(PolicyUnavailable) as busy:
            publisher.current()
        assert busy.value.status == "compiling"
        kick_go.set()
        assert publisher_last.wait(120)
        assert ticks.now - 1_000.53125 > 30
        with pytest.raises(PolicyUnavailable) as still:
            publisher.current()
        assert still.value.status == "compiling"
        assert (publisher.attempts, publisher.abandoned) == (1, 0)
    finally:
        kick_go.set()
        publisher_go.set()
    assert publisher.idle(120)
    served = publisher.current()
    assert json.loads(served.body)["accepted_image_digests"] == sorted(
        resolver.accepted_image_digests())
    assert (publisher.attempts, publisher.abandoned, host.requests) == (1, 0, 8)


def test_a_release_host_that_never_finishes_keeps_the_last_verified_set_and_signs_nothing(
    key, caplog, monkeypatch,
) -> None:
    """Through the real httpx client: a header drip fails the publisher's
    refresh at its fetch's deadline. The cached copy is served, then
    503 digest-policy-unavailable; nothing unverified or empty is signed."""
    from tests.fakes.release_host import ReleaseHost, plain_http_client_factory
    from trusted_router import stage_d_policy

    host = ReleaseHost(_stage_d_document(1200))
    settings = _settings(key)
    # The resolver's fetch deadlines run on ticks, which only the host moves:
    # the healthy baseline cannot pass its deadline however slow the runner,
    # and each drip moves ticks to its fetch's deadline as it begins.
    # The real limits of its sockets and its join are no shorter than these.
    monkeypatch.setattr(stage_d_policy, "_FETCH_TIMEOUT_SECONDS", 120.0)
    monkeypatch.setattr(stage_d_policy, "REFRESH_TIMEOUT_SECONDS", 180.0)
    ticks = Ticks()
    left: list[float] = []  # Of its deadline, as each fetch begins.

    def client(**kwargs: Any) -> Any:
        deadline, clock = stage_d_policy._fetch_deadline.get()
        left.append(deadline - clock())
        return plain_http_client_factory(**kwargs)

    resolver = _real_resolver(settings, client, ticks, [host.release_url])
    clock = Clock(T0)
    publisher = build_publisher(settings, clock=clock, resolver=lambda: resolver,
                                typed_store=lambda: None, spawn=_inline)

    def expire() -> None:
        ticks.now += stage_d_policy._FETCH_TIMEOUT_SECONDS

    host.on_drip = expire
    caplog.set_level(logging.WARNING, logger="trusted_router.stage_d_policy")
    try:
        first = publisher.current()
        digests = json.loads(first.body)["accepted_image_digests"]
        assert digests == sorted(resolver.accepted_image_digests()) and digests
        host.mode = "header-drip"
        host.document = _stage_d_document(1201)
        clock.now = first.refresh_at
        # The 240 s here and below only detect a hang: the drip lasts until
        # end_drips(), so a refresh that waited it out would never return.
        assert _within(240, publisher.current) is first
        assert publisher.signatures == 1
        assert sorted(resolver.accepted_image_digests()) == digests
        clock.now = first.not_after
        with pytest.raises(PolicyUnavailable) as refused:
            _within(240, publisher.current)
        assert refused.value.status == "digest-policy-unavailable"
        assert publisher.signatures == 1
        assert sorted(resolver.accepted_image_digests()) == digests
        # Each refresh failed on its own fetch's deadline: not on the join's
        # TimeoutError, nor on PreviousFetchRunning behind an abandoned one.
        assert [record.getMessage() for record in caplog.records
                if record.name == "trusted_router.stage_d_policy"] == [
            "stage_d.policy_refresh_failed error_class=ReadTimeout"] * 2
        # The healthy document and its bundle, then one document per drip.
        assert left == [120.0] * 4
    finally:
        host.end_drips()
        network = getattr(resolver._network, "thread", resolver._network)
        if network is not None:
            network.join(120)
            assert not network.is_alive()
        host.close()

def test_one_signature_per_refresh_interval_served_until_refresh_at(key) -> None:
    clock = Clock(T0 + 1)
    resolver = Resolver(frozenset({DIGEST_A}))
    publisher = _publisher(_settings(key), clock, resolver)
    first = publisher.current()
    assert (first.issued_at, first.refresh_at, first.not_after) == (
        T0 + 1, T0 + 16, T0 + 61)
    # Every poll until refresh_at gets that publication, even after a fact changed.
    resolver.digests = frozenset({DIGEST_A, DIGEST_B})
    clock.now = first.refresh_at - 1
    assert publisher.current() is first and publisher.signatures == 1
    # The first poll at refresh_at reads the facts afresh and signs once.
    clock.now = first.refresh_at
    later = publisher.current()
    assert later.issued_at == first.refresh_at and publisher.signatures == 2
    assert json.loads(later.body)["accepted_image_digests"] == [DIGEST_A, DIGEST_B]
    assert publisher.current() is later and publisher.signatures == 2


def test_two_instances_at_one_instant_serve_identical_bytes(key) -> None:
    # Ed25519 signatures are deterministic: same facts, same clock, same bytes.
    settings = _settings(key)
    first = _publisher(settings, Clock(T0), Resolver(frozenset({DIGEST_A})))
    second = _publisher(settings, Clock(T0), Resolver(frozenset({DIGEST_A})))
    assert first.current().response == second.current().response


def test_a_fact_outside_the_schema_answers_503_and_recovers(key, caplog) -> None:
    settings = _settings(key)
    clock = Clock(T0)
    resolver = Resolver(frozenset({"sha256:not-a-digest"}))
    publisher = _publisher(settings, clock, resolver)
    caplog.set_level(logging.WARNING)
    with pytest.raises(PolicyUnavailable) as failed:
        publisher.current()
    assert failed.value.status == "policy-error"
    assert failed.value.retry_after == publisher_module.ERROR_RETRY_SECONDS
    response = _get(TestClient(_app(settings, publisher)))
    assert response.status_code == 503
    assert response.json() == {"status": "policy-error", "retry_at": T0 + publisher_module.ERROR_RETRY_SECONDS}
    assert response.headers["retry-after"] == str(publisher_module.ERROR_RETRY_SECONDS)
    assert "edge policy publication failed: ValidationError" in [r.getMessage() for r in caplog.records]
    # Within the backoff, no second attempt even with a valid set; after it, a valid set publishes.
    resolver.digests = frozenset({DIGEST_A})
    clock.now += publisher_module.ERROR_RETRY_SECONDS - 1
    assert _get(TestClient(_app(settings, publisher))).status_code == 503
    assert resolver.refreshes == 1
    clock.now += 1
    assert _get(TestClient(_app(settings, publisher))).status_code == 200


def test_an_unusable_key_leaves_the_route_answering_signer_unavailable(key) -> None:
    other = b64encode(Ed25519PrivateKey.generate().public_key().public_bytes_raw())
    app = create_app(_settings(key, routing_snapshot_public_key=other), init_observability=False)
    assert app.state.edge_policy_publisher is None
    response = _get(TestClient(app))
    assert response.status_code == 503 and response.json() == {"status": "signer-unavailable"}
    # Positive control: the pinned key installs a publisher that signs in the
    # background (the first poll finds it compiling) and then serves.
    app = create_app(_settings(key), init_observability=False)
    publisher = app.state.edge_policy_publisher
    assert isinstance(publisher, EdgePolicyPublisher)
    publisher._clock = Clock(T0)
    publisher._monotonic = Clock(1_000.53125)
    client = TestClient(app)
    first = _get(client)
    assert first.status_code in {200, 503}
    if first.status_code == 503:
        assert first.json()["status"] == "compiling"
    assert publisher.idle(120)
    assert _get(client).status_code == 200


def test_no_secret_appears_in_responses_or_logs(key, caplog: pytest.LogCaptureFixture) -> None:
    path, public, pem = key
    raw = serialization.load_pem_private_key(path.read_bytes(), password=None)
    assert isinstance(raw, Ed25519PrivateKey)
    private_raw = raw.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption(),
    )
    monitor = "sk-tr-v1-synthetic-monitor-secret-for-tests"
    secrets = [TOKEN, pem, pem.splitlines()[1], b64encode(private_raw), monitor,
               base64.b64encode(private_raw).decode("ascii"), private_raw.hex()]
    caplog.set_level(logging.DEBUG)
    seen: list[str] = []
    settings = _settings(key, synthetic_monitor_api_key=monitor)
    client = TestClient(_app(settings, _publisher(settings, Clock(T0))))
    for response in (_get(client), client.get(PATH)):
        seen += [response.text, json.dumps(dict(response.headers))]
    seen.append(base64.b64decode(_get(client).json()["body"]).decode("ascii"))
    broken = _publisher(settings, Clock(T0), Resolver(frozenset({"bad"})))
    seen.append(_get(TestClient(_app(settings, broken))).text)
    other = b64encode(Ed25519PrivateKey.generate().public_key().public_bytes_raw())
    seen.append(_get(TestClient(create_app(
        _settings(key, routing_snapshot_public_key=other), init_observability=False))).text)
    seen += [record.getMessage() for record in caplog.records]
    assert any("edge policy published" in line for line in seen)
    assert any("edge policy publication failed" in line for line in seen)
    assert any("edge policy publisher disabled" in line for line in seen)
    for line in seen:
        for secret in secrets:
            assert secret not in line


# --- signing: the edge policy and the routing snapshot cannot stand in for each other ------


def test_each_verifier_refuses_the_others_manifest() -> None:
    edge_body, edge_token = _golden_body(), _golden_manifest()["jws"]
    routing_body = ROUTING_VECTORS.OUTPUT_BODY.read_bytes()
    routing_token = json.loads(ROUTING_VECTORS.OUTPUT_MANIFEST.read_text())["jws"]
    key = VECTORS.TEST_KEY
    routing_now = json.loads(base64.urlsafe_b64decode(routing_token.split(".")[1] + "=="))["compiled_at"]
    routing_args = {"expected_plane": GOLDEN_PLANE, "expected_aud": key.aud, "allow_test_key": True}
    # Positive controls: each verifies under its own verifier.
    _golden_verify(edge_token, edge_body)
    verify_manifest(routing_token, [key], routing_body, now=routing_now, **routing_args)
    # The refusal is the header type, before any claim is read: the same key,
    # purpose, plane and audience are not enough.
    for body in (edge_body, routing_body):
        with pytest.raises(JWSError, match="^type$"):
            verify_manifest(edge_token, [key], body, now=T0, **routing_args)
        with pytest.raises(JWSError, match="^type$"):
            _golden_verify(routing_token, body, now=routing_now)
    assert (TYP, EDGE_POLICY_TYP) == ("tr-routing-snapshot-v3", "tr-edge-policy-v1")


def test_the_claims_differ_too() -> None:
    """Under the other's typ, the claims still would not validate."""
    from trusted_router.routing_snapshot_signing import EdgePolicyManifestClaims, ManifestClaims

    edge_claims = json.loads(base64.urlsafe_b64decode(_golden_manifest()["jws"].split(".")[1] + "=="))
    routing_token = json.loads(ROUTING_VECTORS.OUTPUT_MANIFEST.read_text())["jws"]
    routing_claims = json.loads(base64.urlsafe_b64decode(routing_token.split(".")[1] + "=="))
    assert set(edge_claims) == {"v", "sha256", "size", "issued_at", "not_after", "plane", "iss", "aud"}
    with pytest.raises(ValidationError):
        ManifestClaims.model_validate(edge_claims)
    with pytest.raises(ValidationError):
        EdgePolicyManifestClaims.model_validate(routing_claims)
    # Positive control.
    EdgePolicyManifestClaims.model_validate(edge_claims)
    ManifestClaims.model_validate(routing_claims)


def test_the_edge_signer_keeps_the_routing_signers_key_checks() -> None:
    private = Ed25519PrivateKey.from_private_bytes(VECTORS.TEST_KEY_SEED)
    # The public test key is refused outside test mode, by the routing signer it is built from.
    with pytest.raises(ValueError, match="test key"):
        EdgePolicySigner(RoutingSnapshotSigner(private, VECTORS.TEST_KEY))
    with pytest.raises(ValueError, match="test key outside test mode"):
        _golden_verify(_golden_manifest()["jws"], _golden_body(), allow_test_key=False)
    # Positive control: a non-test key signs and verifies without test mode.
    other = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    production = TrustedKey("routing-snapshot-prod-1", PURPOSE,
                            b64encode(other.public_key().public_bytes_raw()), ISSUER, AUDIENCE)
    token = EdgePolicySigner(RoutingSnapshotSigner(other, production)).sign(_golden_body())
    verify_edge_policy_manifest(token, [production], _golden_body(), now=T0,
                                expected_plane=GOLDEN_PLANE, expected_aud=AUDIENCE)


# --- the golden files ----------------------------------------------------------------------


def test_the_golden_files_are_what_the_python_publisher_writes_now() -> None:
    stale = (
        "fastpath/testdata/edge_policy_v1.*.json is stale: run "
        "`uv run python scripts/fastpath/edge_policy_vectors.py` and check the Go reader"
    )
    assert _golden_body() == VECTORS.render_body(), stale
    assert VECTORS.OUTPUT_MANIFEST.read_text() == VECTORS.render_manifest(), stale
    # Deterministic: a second render is byte-identical.
    assert VECTORS.render_body() == VECTORS.render_body()
    assert VECTORS.render_manifest() == VECTORS.render_manifest()


def test_the_golden_files_ignore_the_async_settle_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The generator pins every setting async_settle reads, so a developer's
    environment cannot move the files."""
    for name in ("TR_FASTPATH_EDGE_DECIDE_ASYNC", "TR_ASYNC_SETTLE_ENABLED", "TR_ASYNC_SETTLE_PROTECTION"):
        monkeypatch.setenv(name, "true")
    # Positive control: the environment does reach an unpinned Settings.
    unpinned = Settings(environment="test", sentry_dsn=None)
    assert unpinned.fastpath_edge_decide_async and unpinned.async_settle_admission_enabled
    assert VECTORS.render_body() == VECTORS.OUTPUT_BODY.read_bytes()
    assert VECTORS.render_manifest() == VECTORS.OUTPUT_MANIFEST.read_text()


def test_the_golden_body_is_canonical_and_covers_every_field() -> None:
    body = _golden_body()
    assert body.isascii() and not body.endswith(b"\n")
    policy = parse_edge_policy(body)
    assert canonical_edge_policy_bytes(policy) == body
    decoded = json.loads(body)
    assert set(decoded) == {
        "v", "kind", "plane", "issued_at", "refresh_at", "not_after", "accepted_image_digests",
        "stage_d", "records_durable", "fastpath_pilot_enabled", "fastpath_pilot_workspaces",
        "fastpath_pilot_regions", "gateway_authorize_max_in_flight_per_key", "monitor_lookup_hash",
        "async_settle_shadow_policy", "async_settle_shadow_workspaces",
        "configured_regions", "primary_region", "multi_region_enabled", "internal_models",
        "async_settle",
    }
    # The union of the resolver's set and the break-glass override, deduplicated.
    assert len(decoded["accepted_image_digests"]) == 3
    # Every set non-empty and the booleans not all one value, so the Go reader
    # is exercised on each shape.
    for name in ("fastpath_pilot_workspaces", "async_settle_shadow_workspaces", "configured_regions",
                 "internal_models"):
        assert decoded[name], name
    assert decoded["stage_d"]["pilot_workspaces"] and decoded["monitor_lookup_hash"]
    flags = [decoded[n] for n in ("records_durable", "fastpath_pilot_enabled", "multi_region_enabled")]
    flags += [decoded["stage_d"][n] for n in ("eligibility_enabled", "heartbeat_enabled",
                                              "require_heartbeat_declaration")]
    assert True in flags and False in flags
    assert set(decoded["async_settle"]) == {
        "admission_enabled", "edge_decide", "ticket_authority", "typed_records"}
    assert True in decoded["async_settle"].values() and False in decoded["async_settle"].values()
    # Synthetic workspace ids only.
    for name in ("fastpath_pilot_workspaces", "async_settle_shadow_workspaces"):
        assert all(ws.startswith("ws-synthetic-") for ws in decoded[name])
    assert all(ws.startswith("ws-synthetic-") for ws in decoded["stage_d"]["pilot_workspaces"])


def test_the_golden_manifest_verifies_and_binds_the_body() -> None:
    body, manifest = _golden_body(), _golden_manifest()
    key = TrustedKey(manifest["kid"], manifest["purpose"], manifest["public_key_b64url"],
                     manifest["iss"], manifest["aud"])
    # Shaped exactly like the routing snapshot's golden manifest.
    routing = json.loads(ROUTING_VECTORS.OUTPUT_MANIFEST.read_text())
    assert set(manifest) == set(routing) == {
        "aud", "generator", "iss", "jws", "kid", "public_key_b64url", "purpose", "test_key"}
    assert manifest["test_key"] is True
    assert (manifest["kid"], manifest["purpose"]) == (ROUTING_VECTORS.TEST_KEY.kid, PURPOSE)
    header = json.loads(base64.urlsafe_b64decode(manifest["jws"].split(".")[0] + "=="))
    assert header == {"alg": "EdDSA", "kid": manifest["kid"], "typ": "tr-edge-policy-v1"}
    claims = verify_edge_policy_manifest(manifest["jws"], [key], body, now=T0,
                                         expected_plane=GOLDEN_PLANE, expected_aud=key.aud,
                                         allow_test_key=True)
    assert claims.sha256 == hashlib.sha256(body).hexdigest() and claims.size == len(body)
    assert claims.model_dump(mode="json") == edge_policy_manifest_claims(body, iss=key.iss, aud=key.aud)


def test_verification_refuses_tampering_staleness_and_the_wrong_key() -> None:
    body, token = _golden_body(), _golden_manifest()["jws"]
    # Positive control: the untouched pair verifies across its window.
    for instant in (T0, T0 + LIFETIME_SECONDS - 1):
        _golden_verify(token, body, now=instant)
    with pytest.raises(ValueError, match="freshness"):
        _golden_verify(token, body, now=T0 + LIFETIME_SECONDS)
    with pytest.raises(ValueError, match="freshness"):
        _golden_verify(token, body, now=T0 - 1)
    altered = body.replace(b'"gateway_authorize_max_in_flight_per_key":4',
                           b'"gateway_authorize_max_in_flight_per_key":5')
    assert altered != body
    with pytest.raises(ValueError, match="manifest binding"):
        _golden_verify(token, altered, now=T0)
    with pytest.raises(ValueError, match="not canonical"):
        _golden_verify(token, body + b"\n", now=T0)
    with pytest.raises(ValueError, match="manifest plane"):
        _golden_verify(token, body, expected_plane=Plane(cloud="gcp", region="europe-west4"))
    with pytest.raises(ValueError, match="manifest audience"):
        _golden_verify(token, body, expected_aud="tr-other")
    other = Ed25519PrivateKey.from_private_bytes(bytes(32)).public_key().public_bytes_raw()
    key = VECTORS.TEST_KEY
    impostor = TrustedKey(key.kid, key.purpose, b64encode(other), key.iss, key.aud)
    with pytest.raises(JWSError, match="signature"):
        verify_edge_policy_manifest(token, [impostor], body, now=T0, expected_plane=GOLDEN_PLANE,
                                    expected_aud=key.aud, allow_test_key=True)
    wrong_purpose = TrustedKey(key.kid, "async-settle-ticket", key.public_key_b64url, key.iss, key.aud)
    with pytest.raises(JWSError, match="purpose"):
        verify_edge_policy_manifest(token, [wrong_purpose], body, now=T0, expected_plane=GOLDEN_PLANE,
                                    expected_aud=key.aud, allow_test_key=True)


@pytest.mark.parametrize(("name", "edit"), [
    ("a float", lambda d: {**d, "gateway_authorize_max_in_flight_per_key": 4.0}),
    ("a string integer", lambda d: {**d, "issued_at": str(d["issued_at"])}),
    ("an integer boolean", lambda d: {**d, "records_durable": 1}),
    ("a null where none is allowed", lambda d: {**d, "primary_region": None}),
    ("an empty monitor hash", lambda d: {**d, "monitor_lookup_hash": ""}),
    ("an unknown field", lambda d: {**d, "extra": 1}),
    ("a missing field", lambda d: {k: v for k, v in d.items() if k != "multi_region_enabled"}),
    ("another version", lambda d: {**d, "v": 2}),
    ("another kind", lambda d: {**d, "kind": "tr-routing-snapshot"}),
    ("an unsorted set", lambda d: {**d, "accepted_image_digests": d["accepted_image_digests"][::-1]}),
    ("a duplicate set member", lambda d: {**d, "fastpath_pilot_workspaces": ["ws-a", "ws-a"]}),
    ("a malformed digest", lambda d: {**d, "accepted_image_digests": ["sha256:abc"]}),
    ("a primary outside the regions", lambda d: {**d, "primary_region": "us-west1"}),
    ("a window past the lifetime", lambda d: {**d, "not_after": d["issued_at"] + 61}),
    ("a short window", lambda d: {**d, "not_after": d["issued_at"] + 59}),
    ("a refresh off by one", lambda d: {**d, "refresh_at": d["issued_at"] + 16}),
    ("a zero in-flight limit", lambda d: {**d, "gateway_authorize_max_in_flight_per_key": 0}),
    ("unsorted internal models", lambda d: {**d, "internal_models": d["internal_models"][::-1]}),
    ("no internal models field", lambda d: {k: v for k, v in d.items() if k != "internal_models"}),
    ("no async_settle", lambda d: {k: v for k, v in d.items() if k != "async_settle"}),
    ("a null async_settle", lambda d: {**d, "async_settle": None}),
    ("an integer async_settle member", lambda d: {**d, "async_settle": {**d["async_settle"], "edge_decide": 0}}),
    ("a missing async_settle member", lambda d: {**d, "async_settle": {
        k: v for k, v in d["async_settle"].items() if k != "typed_records"}}),
    ("an extra async_settle member", lambda d: {**d, "async_settle": {**d["async_settle"], "epoch": True}}),
    # Optional, but absent is its only encoding of off.
    ("an off key windows member", lambda d: {**d, "fastpath_pilot_key_windows": "off"}),
    ("a null key windows member", lambda d: {**d, "fastpath_pilot_key_windows": None}),
    ("an unknown key windows mode", lambda d: {**d, "fastpath_pilot_key_windows": "Enforce"}),
    ("a boolean key windows member", lambda d: {**d, "fastpath_pilot_key_windows": True}),
])
def test_the_body_parser_is_strict(name: str, edit: Any) -> None:
    decoded = json.loads(_golden_body())
    # Positive control: the untouched body re-encoded the same way parses.
    parse_edge_policy(json.dumps(decoded, sort_keys=True, separators=(",", ":")))
    with pytest.raises((ValueError, ValidationError)):
        parse_edge_policy(json.dumps(edit(decoded), sort_keys=True, separators=(",", ":")))


def test_the_body_parser_refuses_duplicate_keys() -> None:
    body = _golden_body()
    duplicated = body[:-1] + b',"v":1}'
    with pytest.raises((ValueError, ValidationError)):
        parse_edge_policy(duplicated)


def test_the_window_is_code_not_configuration() -> None:
    assert (REFRESH_SECONDS, LIFETIME_SECONDS) == (15, 60)
    assert publisher_module.RESPONSE_KIND == "tr-edge-policy-publication"


@pytest.mark.parametrize("mode", ["alert", "enforce"])
def test_a_key_windows_member_parses_and_stays_canonical(mode: str) -> None:
    decoded = {**json.loads(_golden_body()), "fastpath_pilot_key_windows": mode}
    raw = json.dumps(decoded, sort_keys=True, separators=(",", ":"))
    policy = parse_edge_policy(raw)
    assert policy.fastpath_pilot_key_windows == mode
    assert canonical_edge_policy_bytes(policy) == raw.encode("ascii")
    # Absent parses as off (None) and re-encodes without the member.
    assert parse_edge_policy(_golden_body()).fastpath_pilot_key_windows is None


def test_a_null_monitor_hash_parses() -> None:
    decoded = {**json.loads(_golden_body()), "monitor_lookup_hash": None}
    assert parse_edge_policy(json.dumps(decoded, sort_keys=True, separators=(",", ":"))) \
        .monitor_lookup_hash is None


class PolicyScheduler:
    """Deterministic background threads/timers; work never runs inside a poll."""

    def __init__(self) -> None:
        self.now = float(T0)
        self.jobs: list[Any] = []

    def clock(self) -> float:
        return self.now

    def later(self, delay: float, run: Any) -> Any:
        job = SimpleNamespace(at=self.now + delay, run=run, alive=True)
        job.is_alive = lambda: job.alive
        job.cancel = lambda: setattr(job, "alive", False)
        self.jobs.append(job)
        return job

    def spawn(self, run: Any) -> Any:
        return self.later(0.1, run)

    def advance(self, instant: float) -> None:
        while True:
            pending = [job for job in self.jobs if job.alive and job.at <= instant]
            if not pending:
                break
            job = min(pending, key=lambda job: job.at)
            self.now = job.at
            job.run()
            job.alive = False
        self.now = instant


@pytest.mark.parametrize("distribution", ["round-robin", "random"])
def test_ten_publishers_keep_policies_valid_between_load_balanced_polls(
    key, monkeypatch, distribution,
) -> None:
    import random

    scheduler = PolicyScheduler()
    # raising=False lets this identical regression run on the old publisher.
    monkeypatch.setattr(publisher_module, "_schedule_refresh", scheduler.later, raising=False)
    settings = _settings(key)
    publishers = [build_publisher(
        settings, clock=scheduler.clock, monotonic=scheduler.clock, spawn=scheduler.spawn,
        resolver=lambda: Resolver(frozenset({DIGEST_A})), typed_store=lambda: None,
    ) for _ in range(10)]
    for publisher in publishers:
        if hasattr(publisher, "start"):
            publisher.start()
        else:
            # Give main the same initial warm publication, excluding cold-start 503s.
            with pytest.raises(PolicyUnavailable):
                publisher.current()
    scheduler.advance(T0 + 1)
    rng = random.Random(43)  # noqa: S311 - reproducible load balancing, not cryptography
    failures = []
    for poll in range(240):
        scheduler.advance(T0 + 1 + 15 * poll)
        index = poll % 10 if distribution == "round-robin" else rng.randrange(10)
        publisher = publishers[index]
        try:
            publication = publisher.current()
        except PolicyUnavailable:
            failures.append((poll, index))
        else:
            assert publication.issued_at <= int(scheduler.now) < publication.not_after
            verify_edge_policy_manifest(
                publication.manifest, [_trusted(key[1])], publication.body,
                now=int(scheduler.now), expected_plane=plane_of(settings), expected_aud=AUDIENCE,
            )
    assert not failures, f"{len(failures)}/240 healthy fleet polls returned 503 ({distribution})"
    scheduler.advance(scheduler.now + 0.1)  # Complete the final poll's queued signing, if any.
    # Timer-only renewal costs 120/hour; polls can renew after the signed
    # +15 s hint. Even if every poll adds a signing, stay within that budget.
    signatures = [publisher.signatures for publisher in publishers]
    assert all(publisher.signatures == publisher.attempts for publisher in publishers)
    assert all(120 <= count <= 240 for count in signatures)
    assert sum(signatures) <= 120 * len(publishers) + 240
    for publisher in publishers:
        publisher.stop()


def test_background_refresh_stops_at_idle_timeout_and_restarts_on_poll(key, monkeypatch) -> None:
    scheduler = PolicyScheduler()
    monkeypatch.setattr(publisher_module, "_schedule_refresh", scheduler.later)
    resolver = Resolver(frozenset({DIGEST_A}))
    publisher = build_publisher(
        _settings(key), clock=scheduler.clock, monotonic=scheduler.clock,
        spawn=scheduler.spawn, resolver=lambda: resolver, typed_store=lambda: None,
    )
    publisher.start()
    publisher.start()  # Idempotent: no extra worker or timer.
    assert publisher.attempts == 1
    scheduler.advance(T0 + 1)
    first = publisher.current()
    scheduler.advance(T0 + publisher_module.IDLE_TIMEOUT_SECONDS + 1)
    attempts = publisher.attempts
    assert attempts <= 1 + publisher_module.IDLE_TIMEOUT_SECONDS // publisher_module.BACKGROUND_RENEW_SECONDS
    assert resolver.refreshes == publisher.signatures == attempts
    assert not any(job.alive for job in scheduler.jobs)
    scheduler.advance(T0 + 2 * publisher_module.IDLE_TIMEOUT_SECONDS)
    assert publisher.attempts == attempts
    # An arbitrarily late return cannot be both nonblocking and already warm.
    with pytest.raises(PolicyUnavailable, match="compiling"):
        publisher.current()
    scheduler.advance(scheduler.now + 1)
    assert publisher.current().issued_at > first.issued_at
    assert publisher.attempts == attempts + 1
    publisher.stop()
    scheduler.advance(scheduler.now + publisher_module.IDLE_TIMEOUT_SECONDS)
    assert publisher.attempts == attempts + 1
    assert not any(job.alive for job in scheduler.jobs)


@pytest.mark.parametrize("failure", ["facts", "signer"])
def test_background_failures_back_off_expire_and_recover_without_polls(
    key, monkeypatch, failure,
) -> None:
    scheduler = PolicyScheduler()
    monkeypatch.setattr(publisher_module, "_schedule_refresh", scheduler.later)
    resolver = Resolver(frozenset({DIGEST_A}))
    publisher = build_publisher(
        _settings(key), clock=scheduler.clock, monotonic=scheduler.clock,
        spawn=scheduler.spawn, resolver=lambda: resolver, typed_store=lambda: None,
    )
    publisher.start()
    scheduler.advance(T0 + 1)
    first = publisher.current()
    original_sign = EdgePolicySigner.sign

    def broken_sign(*args: Any) -> str:
        raise ValueError("unavailable")

    if failure == "facts":
        resolver.refresh_ok = False
    else:
        monkeypatch.setattr(EdgePolicySigner, "sign", broken_sign)
    scheduler.advance(T0 + 16)
    assert publisher.current() is first
    assert publisher.signatures == 1
    scheduler.advance(T0 + 61)
    with pytest.raises(PolicyUnavailable) as refused:
        publisher.current()
    assert refused.value.status == ("digest-policy-unavailable" if failure == "facts" else "policy-error")
    assert publisher.signatures == 1
    assert publisher.attempts <= 1 + 60 // publisher_module.ERROR_RETRY_SECONDS
    resolver.refresh_ok = True
    monkeypatch.setattr(EdgePolicySigner, "sign", original_sign)
    # Recovery runs on the timer even with no further poll to trigger it.
    scheduler.advance(T0 + 76)
    assert publisher.signatures > 1
    assert publisher.current().not_after > scheduler.now
    publisher.stop()


def test_shutdown_discards_inflight_startup_publication(key, monkeypatch) -> None:
    scheduler = PolicyScheduler()
    monkeypatch.setattr(publisher_module, "_schedule_refresh", scheduler.later)
    publisher = build_publisher(
        _settings(key), clock=scheduler.clock, monotonic=scheduler.clock,
        spawn=scheduler.spawn, typed_store=lambda: None,
    )
    publisher.start()
    publisher.stop()
    scheduler.advance(T0 + 100)
    assert publisher.signatures == 1
    assert publisher._cached is None
    assert publisher.attempts == 1
    assert not any(job.alive for job in scheduler.jobs)


def test_maintenance_timer_and_polls_share_one_slow_worker(key, monkeypatch) -> None:
    scheduler = PolicyScheduler()
    monkeypatch.setattr(publisher_module, "_schedule_refresh", scheduler.later)
    publisher = build_publisher(
        _settings(key), clock=scheduler.clock, monotonic=scheduler.clock,
        spawn=lambda run: scheduler.later(40, run), typed_store=lambda: None,
    )
    publisher.start()
    for second in (1, 15, 30, 39):
        scheduler.advance(T0 + second)
        with pytest.raises(PolicyUnavailable, match="compiling"):
            publisher.current()
        assert publisher.attempts == 1
    scheduler.advance(T0 + 41)
    first = publisher.current()
    assert publisher.signatures == 1
    # A scheduled refresh is slow, but the previous copy remains valid.
    scheduler.advance(T0 + 56)
    assert publisher.current() is first
    assert publisher.attempts == 2
    scheduler.advance(T0 + 96)
    assert publisher.current().issued_at > first.issued_at
    assert publisher.signatures == publisher.attempts == 2
    publisher.stop()


def test_lifespan_starts_warming_and_stops_timer(key) -> None:
    settings = _settings(key)
    app = _app(settings)
    publisher = app.state.edge_policy_publisher
    # The application's own publisher signs by the wall clock.
    assert (publisher._clock, publisher._monotonic) == (time.time, time.monotonic)
    publisher._clock = Clock(T0)
    publisher._monotonic = Clock(1_000.53125)
    assert publisher.attempts == 0
    with TestClient(app) as client:
        assert publisher.attempts == 1  # Startup started the worker without a poll.
        assert publisher.idle(120)
        assert publisher.signatures == 1
        response = _get(client)
        assert response.status_code == 200
        _verify(response, settings, key[1], T0)
        assert _get(client, **{"If-None-Match": response.headers["etag"]}).status_code == 304
    assert publisher._stopped and publisher._timer is None


async def test_real_lifespan_completes_while_startup_facts_are_blocked(key, monkeypatch) -> None:
    import asyncio
    import threading

    from fastapi import FastAPI

    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    settings = _settings(key)
    publisher = build_publisher(
        settings, clock=Clock(T0), monotonic=Clock(1_000.53125), typed_store=lambda: None,
    )
    live_facts = publisher._facts
    joins = _joins_of_workers(monkeypatch)

    def blocked_facts() -> dict[str, Any]:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(120)
        return live_facts()

    publisher._facts = blocked_facts
    monkeypatch.setattr(publisher_module, "build_publisher", lambda *args, **kwargs: publisher)
    app = FastAPI()
    publisher_module.install(app, settings)
    ready, shutdown = asyncio.Event(), asyncio.Event()
    messages: list[str] = []

    async def receive() -> dict[str, str]:
        if not messages:
            return {"type": "lifespan.startup"}
        await shutdown.wait()
        return {"type": "lifespan.shutdown"}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message["type"])
        if message["type"] == "lifespan.startup.complete":
            ready.set()

    task = asyncio.create_task(app(
        {"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send,
    ))
    # The waits with a limit that startup makes: on the loop, or blocking it.
    waits: list[float] = []
    call_at, wait, here = loop.call_at, threading.Condition.wait, threading.get_ident()

    def scheduled(when: float, *args: Any, **kwargs: Any) -> Any:
        if asyncio.current_task() is task and not messages:
            waits.append(when - loop.time())
        return call_at(when, *args, **kwargs)

    def waited(condition: threading.Condition, timeout: float | None = None) -> bool:
        if timeout is not None and threading.get_ident() == here and not messages:
            waits.append(timeout)
        return wait(condition, timeout)

    monkeypatch.setattr(loop, "call_at", scheduled)
    monkeypatch.setattr(threading.Condition, "wait", waited)

    async def startup_and_worker_started() -> None:
        await ready.wait()
        await entered.wait()

    try:
        # Facts cannot finish until finally releases them. Readiness must not
        # depend on that release or the publisher's 65-second worker deadline.
        await asyncio.wait_for(startup_and_worker_started(), timeout=120)
        assert messages == ["lifespan.startup.complete"]
        assert not release.is_set() and publisher.signatures == 0
        assert publisher.attempts == 1
        with pytest.raises(PolicyUnavailable, match="compiling"):
            publisher.current()
        assert publisher.attempts == 1
        assert joins == [] and waits == []
    finally:
        release.set()
        shutdown.set()
        await asyncio.wait_for(task, timeout=120)
        publisher.stop()
        assert publisher.idle(120)
    assert entered.is_set()
    assert messages[-1] == "lifespan.shutdown.complete"


def test_background_renewal_is_at_thirty_seconds_but_polls_refresh_at_fifteen(key, monkeypatch) -> None:
    scheduler = PolicyScheduler()
    monkeypatch.setattr(publisher_module, "_schedule_refresh", scheduler.later)
    publisher = build_publisher(
        _settings(key), clock=scheduler.clock, monotonic=scheduler.clock,
        spawn=scheduler.spawn, typed_store=lambda: None,
    )
    publisher.start()
    scheduler.advance(T0 + 29)
    assert publisher.attempts == publisher.signatures == 1
    scheduler.advance(T0 + 30)
    assert publisher.attempts == 2 and publisher.signatures == 1
    scheduler.advance(T0 + 31)
    second = publisher.current()
    assert (second.issued_at, second.refresh_at, second.not_after) == (T0 + 30, T0 + 45, T0 + 90)
    scheduler.advance(T0 + 45)
    assert publisher.attempts == 2  # Timer does not use the poll hint.
    assert publisher.current() is second  # Poll still starts a nonblocking refresh.
    assert publisher.attempts == 3
    scheduler.advance(T0 + 46)
    third = publisher.current()
    assert third.issued_at == T0 + 45
    scheduler.advance(T0 + 74)
    assert publisher.attempts == 3  # Old timer's deadline cannot refresh too early.
    scheduler.advance(T0 + 75)
    assert publisher.attempts == 4
    publisher.stop()


@pytest.mark.parametrize("refresh_latency", [29, 31])
def test_background_renewal_margin_does_not_extend_policy_validity(key, monkeypatch, refresh_latency) -> None:
    scheduler = PolicyScheduler()
    monkeypatch.setattr(publisher_module, "_schedule_refresh", scheduler.later)
    delays = iter((0.1, refresh_latency))
    publisher = build_publisher(
        _settings(key), clock=scheduler.clock, monotonic=scheduler.clock,
        spawn=lambda run: scheduler.later(next(delays), run), typed_store=lambda: None,
    )
    publisher.start()
    scheduler.advance(T0 + 60)
    assert publisher.attempts == 2
    if refresh_latency == 29:
        assert publisher.current().issued_at == T0 + 59
    else:
        # The 30 s margin is finite. A slower successful build cannot make
        # an expired publication serveable while its replacement is pending.
        with pytest.raises(PolicyUnavailable, match="compiling"):
            publisher.current()
        scheduler.advance(T0 + 61)
        assert publisher.current().issued_at == T0 + 61
    publisher.stop()


@pytest.mark.parametrize("distribution", ["round-robin", "random"])
def test_fleet_with_edge_two_second_minimum_poll_interval(key, monkeypatch, distribution) -> None:
    import random

    scheduler = PolicyScheduler()
    monkeypatch.setattr(publisher_module, "_schedule_refresh", scheduler.later)
    settings = _settings(key)
    publishers = [build_publisher(
        settings, clock=scheduler.clock, monotonic=scheduler.clock,
        spawn=scheduler.spawn, typed_store=lambda: None,
    ) for _ in range(10)]
    for publisher in publishers:
        publisher.start()
    rng = random.Random(43)  # noqa: S311 - deterministic load balancing
    held = None
    next_poll, polls = float(T0 + 1), 0
    while next_poll < T0 + 3600:
        scheduler.advance(next_poll)
        index = polls % 10 if distribution == "round-robin" else rng.randrange(10)
        publication = publishers[index].current()  # Any unavailable poll fails the test.
        assert publication.issued_at <= int(scheduler.now) < publication.not_after
        if held is None or publication.issued_at > held.issued_at:
            held = publication
        assert held.issued_at <= int(scheduler.now) < held.not_after
        verify_edge_policy_manifest(
            held.manifest, [_trusted(key[1])], held.body,
            now=int(scheduler.now), expected_plane=plane_of(settings), expected_aud=AUDIENCE,
        )
        # Go retains an unchanged/older valid copy, then retries after its
        # two-second MinInterval if that copy's refresh_at is already past.
        next_poll = max(scheduler.now + 2, held.refresh_at)
        polls += 1
    assert polls > 240  # Exercise those extra cheap polls, not just +15 s.
    scheduler.advance(scheduler.now + 0.1)
    assert all(publisher.signatures == publisher.attempts <= 240 for publisher in publishers)
    for publisher in publishers:
        publisher.stop()


# ------------------------------------------- the fastpath_edge_streams member --


def test_the_streams_member_vectors_are_what_the_python_publisher_writes_now() -> None:
    # fastpath/testdata/edge_policy_streams_v1.json is the member's shared
    # vector (docs/design/fast-admission-streams.md section 5.4); the Go
    # reader holds every case too (routingsnapshot's
    # TestTheStreamsMemberVectors).
    assert VECTORS.OUTPUT_STREAMS.read_text() == VECTORS.render_streams(), (
        "fastpath/testdata/edge_policy_streams_v1.json is stale: run "
        "`uv run python scripts/fastpath/edge_policy_vectors.py` and check the Go reader"
    )


def test_every_streams_member_vector_is_what_python_reads() -> None:
    cases = json.loads(VECTORS.OUTPUT_STREAMS.read_text())["cases"]
    published = [c for c in cases if c["switches"] is not None]
    # Every combination of the three switches, the member only with all on.
    assert len(published) == 1 << len(VECTORS.STREAMS_SWITCHES)
    assert [c["edge_streams"] for c in published].count(True) == 1
    assert len(cases) - len(published) == len(VECTORS.STREAMS_REFUSED)
    for case in cases:
        if not case["accept"]:
            with pytest.raises(ValidationError):
                parse_edge_policy(case["body"])
            continue
        parsed = parse_edge_policy(case["body"])
        assert (parsed.fastpath_edge_streams is True) is case["edge_streams"], case["name"]
        assert ("fastpath_edge_streams" in case["body"]) is case["edge_streams"], case["name"]
        assert canonical_edge_policy_bytes(parsed).decode("ascii") == case["body"], case["name"]
        if case["switches"] is not None:
            settings = VECTORS.fixture_settings().model_copy(update=case["switches"])
            assert publisher_module.edge_streams_on(settings) is case["edge_streams"], case["name"]


# ------------------------------------------ the fastpath_stream_ceiling member --


def test_the_stream_ceiling_member_vectors_are_what_the_python_publisher_writes_now() -> None:
    # fastpath/testdata/edge_policy_stream_ceiling_v1.json is the member's
    # shared vector (docs/design/fast-admission-streams.md section 12.4, PR
    # 4); the Go reader holds every case too (routingsnapshot's
    # TestTheStreamCeilingMemberVectors).
    assert VECTORS.OUTPUT_STREAM_CEILING.read_text() == VECTORS.render_stream_ceiling(), (
        "fastpath/testdata/edge_policy_stream_ceiling_v1.json is stale: run "
        "`uv run python scripts/fastpath/edge_policy_vectors.py` and check the Go reader"
    )


def test_every_stream_ceiling_member_vector_is_what_python_reads() -> None:
    cases = json.loads(VECTORS.OUTPUT_STREAM_CEILING.read_text())["cases"]
    published = [c for c in cases if c["setting"] is not None]
    assert [c["setting"] for c in published] == [False, True]
    assert [c["stream_ceiling"] for c in published] == [False, True]
    assert len(cases) - len(published) == len(VECTORS.FLAG_REFUSED)
    # Off, the body is the golden body from before the member: byte for byte.
    assert published[0]["body"].encode("ascii") == VECTORS.OUTPUT_BODY.read_bytes()
    for case in cases:
        if not case["accept"]:
            with pytest.raises(ValidationError):
                parse_edge_policy(case["body"])
            continue
        parsed = parse_edge_policy(case["body"])
        assert (parsed.fastpath_stream_ceiling is True) is case["stream_ceiling"], case["name"]
        assert ("fastpath_stream_ceiling" in case["body"]) is case["stream_ceiling"], case["name"]
        assert canonical_edge_policy_bytes(parsed).decode("ascii") == case["body"], case["name"]


# ----------------------------------------- the fastpath_strict_streams member --


def test_the_strict_streams_member_vectors_are_what_the_python_publisher_writes_now() -> None:
    # fastpath/testdata/edge_policy_strict_streams_v1.json is the member's
    # shared vector (docs/design/fast-admission-e2-strict-keys.md section 10);
    # the Go reader holds every case too (routingsnapshot's
    # TestTheStrictStreamsMemberVectors).
    assert VECTORS.OUTPUT_STRICT_STREAMS.read_text() == VECTORS.render_strict_streams(), (
        "fastpath/testdata/edge_policy_strict_streams_v1.json is stale: run "
        "`uv run python scripts/fastpath/edge_policy_vectors.py` and check the Go reader"
    )


def test_every_strict_streams_member_vector_is_what_python_reads() -> None:
    cases = json.loads(VECTORS.OUTPUT_STRICT_STREAMS.read_text())["cases"]
    published = [c for c in cases if c["setting"] is not None]
    assert [(c["setting"], c["strict_streams"]) for c in published] == [(False, False), (True, True)]
    assert len(cases) - len(published) == len(VECTORS.FLAG_REFUSED) > 0
    # Off, the body is the golden body from before the member: byte for byte.
    assert published[0]["body"].encode("ascii") == VECTORS.OUTPUT_BODY.read_bytes()
    for case in cases:
        if not case["accept"]:
            with pytest.raises(ValidationError):
                parse_edge_policy(case["body"])
            continue
        parsed = parse_edge_policy(case["body"])
        assert (parsed.fastpath_strict_streams is True) is case["strict_streams"], case["name"]
        assert ("fastpath_strict_streams" in case["body"]) is case["strict_streams"], case["name"]
        assert canonical_edge_policy_bytes(parsed).decode("ascii") == case["body"], case["name"]


# ------------------------------------------------- the settle marks' two members --


def test_the_settle_mark_vectors_are_what_the_python_publisher_writes_now() -> None:
    # fastpath/testdata/settle_marks_v1.json holds the two members
    # (docs/design/fast-admission-terminals.md section 4.1) and the shares they
    # are read by. The Go reader holds every case too (routingsnapshot's
    # TestTheSettleMarkMemberVectors, package marks's TestSharesArePythons).
    assert VECTORS.OUTPUT_SETTLE_MARKS.read_text() == VECTORS.render_settle_marks(), (
        "fastpath/testdata/settle_marks_v1.json is stale: run "
        "`uv run python scripts/fastpath/edge_policy_vectors.py` and check the Go reader"
    )


def test_the_marked_workspaces_are_published_in_order() -> None:
    # The settings keep a set, whose order is another in every process.
    named = [f"ws-{n:02}" for n in range(20)]
    settings = Settings(
        _env_file=None, environment="test", fastpath_pilot_enabled=True, fastpath_pilot_workspaces=",".join(named),
        fastpath_full_record=True, fastpath_marked_settles=True, fastpath_settle_followups=True,
        fastpath_settle_mark_workspaces=",".join(reversed(named)), fastpath_settle_mark_percent=0)
    assert publisher_module.settle_marks(settings) == {"fastpath_settle_mark_workspaces": named}


def test_every_settle_mark_vector_is_what_python_reads() -> None:
    cases = json.loads(VECTORS.OUTPUT_SETTLE_MARKS.read_text())["cases"]
    accepted = [c for c in cases if c["accept"]]
    assert len(accepted) == len(VECTORS.MARK_SETTINGS)
    assert len(cases) - len(accepted) == len(VECTORS.MARKS_REFUSED)
    # None marked, the body is the golden body from before the members.
    assert accepted[0]["body"].encode("ascii") == VECTORS.OUTPUT_BODY.read_bytes() and not accepted[0]["marked"]
    for case in cases:
        if not case["accept"]:
            with pytest.raises(ValidationError):
                parse_edge_policy(case["body"])
            continue
        parsed = parse_edge_policy(case["body"])
        assert canonical_edge_policy_bytes(parsed).decode("ascii") == case["body"], case["name"]
        marked = [w for w in VECTORS.MARKS_ASKED if marks_settles_of(
            w, workspaces=frozenset(parsed.fastpath_settle_mark_workspaces or ()),
            percent=parsed.fastpath_settle_mark_percent or 0)]
        assert marked == case["marked"], case["name"]


# ---------------------------------------------- the heartbeat marks' two members --


def test_the_heartbeat_mark_vectors_are_what_the_python_publisher_writes_now() -> None:
    # fastpath/testdata/heartbeat_marks_v1.json holds the two members
    # (docs/design/fast-admission-terminals.md section 5.2, step 12) and the
    # step 12 shares they are read by. The Go reader holds every case too
    # (routingsnapshot's TestTheHeartbeatMarkMemberVectors, package marks's
    # TestHeartbeatSharesArePythons).
    assert VECTORS.OUTPUT_HEARTBEAT_MARKS.read_text() == VECTORS.render_heartbeat_marks(), (
        "fastpath/testdata/heartbeat_marks_v1.json is stale: run "
        "`uv run python scripts/fastpath/edge_policy_vectors.py` and check the Go reader"
    )


def test_the_heartbeat_marked_workspaces_are_published_in_order() -> None:
    # The settings keep a set, whose order is another in every process.
    named = [f"ws-{n:02}" for n in range(20)]
    settings = Settings(
        _env_file=None, environment="test", fastpath_pilot_enabled=True, fastpath_pilot_workspaces=",".join(named),
        fastpath_heartbeat_fields=True, fastpath_heartbeat_rules=True,
        fastpath_full_record=True, fastpath_marked_settles=True, fastpath_settle_followups=True,
        fastpath_marked_heartbeats=True,
        fastpath_settle_mark_workspaces=",".join(named), fastpath_settle_mark_percent=0,
        fastpath_heartbeat_mark_workspaces=",".join(reversed(named)), fastpath_heartbeat_mark_percent=0,
    )
    assert publisher_module.heartbeat_marks(settings) == {"fastpath_heartbeat_mark_workspaces": named}
    dormant = Settings(
        _env_file=None, environment="test", fastpath_heartbeat_mark_workspaces="", fastpath_heartbeat_mark_percent=0,
    )
    assert publisher_module.heartbeat_marks(dormant) == {}


def test_every_heartbeat_mark_vector_is_what_python_reads() -> None:
    cases = json.loads(VECTORS.OUTPUT_HEARTBEAT_MARKS.read_text())["cases"]
    accepted = [c for c in cases if c["accept"]]
    assert len(accepted) == len(VECTORS.MARK_SETTINGS)
    assert len(cases) - len(accepted) == len(VECTORS.MARKS_REFUSED)
    # None marked, the body is the golden body from before the members.
    assert accepted[0]["body"].encode("ascii") == VECTORS.OUTPUT_BODY.read_bytes() and not accepted[0]["marked"]
    for case in cases:
        if not case["accept"]:
            with pytest.raises(ValidationError):
                parse_edge_policy(case["body"])
            continue
        parsed = parse_edge_policy(case["body"])
        assert canonical_edge_policy_bytes(parsed).decode("ascii") == case["body"], case["name"]
        marked = [w for w in VECTORS.MARKS_ASKED if marks_heartbeats_of(
            w, workspaces=frozenset(parsed.fastpath_heartbeat_mark_workspaces or ()),
            percent=parsed.fastpath_heartbeat_mark_percent or 0)]
        assert marked == case["marked"], case["name"]


# --------------------------------- fastpath_pilot_all and fastpath_pilot_exclude --


def _all_body() -> bytes:
    return VECTORS.OUTPUT_ALL_BODY.read_bytes()


def test_the_all_mode_golden_files_are_what_the_script_writes_now() -> None:
    # fastpath/testdata/edge_policy_all_v1.{body,manifest}.json are the
    # all-mode members' golden files (docs/design/fast-admission-widening.md
    # section 11, PR 3); the Go reader holds them too (routingsnapshot's
    # TestTheAllModeGoldenPolicyVerifies).
    stale = (
        "fastpath/testdata/edge_policy_all_v1.*.json is stale: run "
        "`uv run python scripts/fastpath/edge_policy_vectors.py` and check the Go reader"
    )
    assert _all_body() == VECTORS.render_all_body(), stale
    assert VECTORS.OUTPUT_ALL_MANIFEST.read_text() == VECTORS.render_all_manifest(), stale


def test_the_all_mode_golden_body_is_the_golden_one_with_the_members() -> None:
    body = _all_body()
    assert body.isascii() and not body.endswith(b"\n")
    policy = parse_edge_policy(body)
    assert canonical_edge_policy_bytes(policy) == body
    assert policy.fastpath_pilot_all is True
    assert policy.fastpath_pilot_exclude == VECTORS.ALL_EXCLUDE and len(VECTORS.ALL_EXCLUDE) > 1
    assert policy.fastpath_pilot_workspaces == ()
    assert all(ws.startswith("ws-synthetic-") for ws in VECTORS.ALL_EXCLUDE)
    # Every other field is the golden body's.
    decoded, golden = json.loads(body), json.loads(_golden_body())
    assert set(decoded) - set(golden) == {"fastpath_pilot_all", "fastpath_pilot_exclude"}
    assert {k: v for k, v in decoded.items() if k in golden and k != "fastpath_pilot_workspaces"} == {
        k: v for k, v in golden.items() if k != "fastpath_pilot_workspaces"}


def test_the_all_mode_golden_manifest_verifies_and_binds_the_body() -> None:
    body = _all_body()
    token = json.loads(VECTORS.OUTPUT_ALL_MANIFEST.read_text())["jws"]
    claims = _golden_verify(token, body)
    assert claims.sha256 == hashlib.sha256(body).hexdigest() and claims.size == len(body)
    # The default golden manifest does not bind the all-mode body.
    with pytest.raises(ValueError, match="manifest binding"):
        _golden_verify(_golden_manifest()["jws"], body)


def test_the_publisher_writes_the_all_mode_members_only_in_all_mode() -> None:
    # PR 5 publishes them from the settings, only with fastpath_pilot_all
    # on; otherwise the default body is byte-identical to one from before
    # the members existed (tests/test_fastpath_pilot_all.py holds that for
    # any exclude list).
    for member in (b"fastpath_pilot_all", b"fastpath_pilot_exclude"):
        assert member not in VECTORS.render_body()
        assert member not in _golden_body()
        assert member in VECTORS.render_all_body()
    assert parse_edge_policy(_golden_body()).fastpath_pilot_all is None
    assert VECTORS.render_all_body() == canonical_edge_policy_bytes(VECTORS.policy(VECTORS.all_mode_settings()))


_EXCLUDE_64 = [f"ws-synthetic-x{i:02d}" for i in range(64)]


@pytest.mark.parametrize(("name", "edit"), [
    ("an empty exclude list", lambda d: {**d, "fastpath_pilot_exclude": []}),
    ("64 excluded", lambda d: {**d, "fastpath_pilot_exclude": _EXCLUDE_64}),
])
def test_the_all_mode_members_parse_and_stay_canonical(name: str, edit: Any) -> None:
    raw = json.dumps(edit(json.loads(_all_body())), sort_keys=True, separators=(",", ":"))
    policy = parse_edge_policy(raw)
    assert policy.fastpath_pilot_all is True, name
    assert canonical_edge_policy_bytes(policy) == raw.encode("ascii"), name


def _without_all_members(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if k not in ("fastpath_pilot_all", "fastpath_pilot_exclude")}


@pytest.mark.parametrize(("name", "edit"), [
    ("all false", lambda d: {**d, "fastpath_pilot_all": False}),
    ("all null", lambda d: {**d, "fastpath_pilot_all": None}),
    ("all an integer", lambda d: {**d, "fastpath_pilot_all": 1}),
    ("all a string", lambda d: {**d, "fastpath_pilot_all": "true"}),
    ("exclude null", lambda d: {**d, "fastpath_pilot_exclude": None}),
    ("exclude without all", lambda d: {
        **_without_all_members(d), "fastpath_pilot_exclude": ["ws-synthetic-excluded-a"]}),
    ("an empty exclude without all", lambda d: {**_without_all_members(d), "fastpath_pilot_exclude": []}),
    ("all without exclude", lambda d: {k: v for k, v in d.items() if k != "fastpath_pilot_exclude"}),
    ("exclude unsorted", lambda d: {**d, "fastpath_pilot_exclude": d["fastpath_pilot_exclude"][::-1]}),
    ("exclude duplicated", lambda d: {**d, "fastpath_pilot_exclude": ["ws-synthetic-excluded-a"] * 2}),
    ("65 excluded", lambda d: {**d, "fastpath_pilot_exclude": sorted([*_EXCLUDE_64, "ws-synthetic-x64"])}),
    ("an exclude id out of form", lambda d: {**d, "fastpath_pilot_exclude": ["ws synthetic"]}),
    ("the wildcard excluded", lambda d: {**d, "fastpath_pilot_exclude": ["*"]}),
    ("an explicit list with all", lambda d: {**d, "fastpath_pilot_workspaces": ["ws-synthetic-pilot-1"]}),
])
def test_the_all_mode_members_are_strict(name: str, edit: Any) -> None:
    decoded = json.loads(_all_body())
    # Positive control: the untouched all-mode body re-encoded parses.
    parse_edge_policy(json.dumps(decoded, sort_keys=True, separators=(",", ":")))
    with pytest.raises((ValueError, ValidationError)):
        parse_edge_policy(json.dumps(edit(decoded), sort_keys=True, separators=(",", ":")))


@pytest.mark.parametrize("case", json.loads(VECTORS.OUTPUT_TICKETS.read_text())["cases"], ids=lambda case: case["name"])
def test_edge_ticket_policy_vectors(case):
    if not case["accept"]:
        with pytest.raises(ValidationError):
            parse_edge_policy(case["body"])
        return
    policy = parse_edge_policy(case["body"])
    assert canonical_edge_policy_bytes(policy).decode() == case["body"]
    async_policy = policy.async_settle
    for workspace, expected in case["tickets"].items():
        admits = (async_policy.admission_enabled
                  and (async_policy.admission_workspaces is None or workspace in async_policy.admission_workspaces)
                  and workspace not in (async_policy.admission_excluded_workspaces or ()))
        tickets = (async_policy.edge_tickets is True and admits
                   and (async_policy.edge_ticket_workspaces is None or workspace in async_policy.edge_ticket_workspaces))
        assert tickets is expected


def test_edge_ticket_vector_file_current():
    assert VECTORS.OUTPUT_TICKETS.read_text() == VECTORS.render_tickets()


def test_edge_ticket_off_preserves_published_bytes():
    # The pre-change committed golden is unchanged, including its signature.
    cfg = VECTORS.fixture_settings(fastpath_edge_async_ticket_workspaces="")
    assert canonical_edge_policy_bytes(VECTORS.policy(cfg)) == VECTORS.OUTPUT_BODY.read_bytes()
    assert "edge_tickets" not in VECTORS.OUTPUT_BODY.read_text()
    for admission in (False, True):
        cfg = VECTORS.fixture_settings(async_settle_enabled=admission, async_settle_protection=admission)
        before = canonical_edge_policy_bytes(VECTORS.policy(cfg))
        cfg.fastpath_edge_async_ticket_workspaces = ""
        cfg.parse_fastpath_edge_async_ticket_workspaces()
        assert canonical_edge_policy_bytes(VECTORS.policy(cfg)) == before


@pytest.mark.parametrize("case", json.loads(VECTORS.OUTPUT_HOSTED.read_text())["cases"], ids=lambda c: c["name"])
def test_hosted_decide_policy_vectors(case):
    if not case["accept"]:
        with pytest.raises(ValidationError):
            parse_edge_policy(case["body"])
        return
    policy = parse_edge_policy(case["body"])
    assert (policy.fastpath_edge_hosted_decide is True) is case["hosted"]
    assert (policy.async_settle.decide_route is True) is case["decide"]
    assert canonical_edge_policy_bytes(policy).decode() == case["body"]


def test_hosted_decide_policy_dormancy_and_current_vectors():
    deployed = _rendered_rollout_env()
    # The deployed stage: nodes answer hosted decide. The policy carries
    # Python's decide support and the permission to answer.
    assert deployed["TR_FASTPATH_EDGE_HOSTED_DECIDE"] == "on"
    assert deployed["TR_ASYNC_SETTLE_DECIDE_ROUTE"] == "true"
    staged = VECTORS.policy(VECTORS.fixture_settings(
        fastpath_edge_hosted_decide=deployed["TR_FASTPATH_EDGE_HOSTED_DECIDE"],
        async_settle_decide_route=deployed["TR_ASYNC_SETTLE_DECIDE_ROUTE"] == "true",
    ))
    assert staged.async_settle.decide_route is True
    assert staged.fastpath_edge_hosted_decide is True
    assert VECTORS.OUTPUT_HOSTED.read_text() == VECTORS.render_hosted()
    # The committed pre-member body is the baseline, with production's
    # decide setting on but the new switch off. No new bytes reach old nodes.
    for decide in (False, True):
        cfg = VECTORS.fixture_settings(fastpath_edge_hosted_decide="off", async_settle_decide_route=decide)
        assert canonical_edge_policy_bytes(VECTORS.policy(cfg)) == VECTORS.OUTPUT_BODY.read_bytes()


def test_the_image_input_member_is_what_the_setting_says_and_true_only():
    text = VECTORS.OUTPUT_IMAGE_INPUT.read_text()
    assert text == VECTORS.render_image_input()
    for case in json.loads(text)["cases"]:
        if case["accept"]:
            read = parse_edge_policy(case["body"].encode())
            assert (read.async_settle.image_input is True) is case["image_input"], case["name"]
            assert canonical_edge_policy_bytes(read).decode() == case["body"]
        else:
            with pytest.raises(ValueError, match="image_input"):
                parse_edge_policy(case["body"].encode())


def test_hosted_decide_setting_default_and_environment(monkeypatch):
    monkeypatch.delenv("TR_FASTPATH_EDGE_HOSTED_DECIDE", raising=False)
    assert Settings(_env_file=None).fastpath_edge_hosted_decide == "off"
    for mode in ("off", "shadow", "on"):
        monkeypatch.setenv("TR_FASTPATH_EDGE_HOSTED_DECIDE", mode)
        assert Settings(_env_file=None).fastpath_edge_hosted_decide == mode
    for mode in ("true", "false", "preview", "ON"):
        monkeypatch.setenv("TR_FASTPATH_EDGE_HOSTED_DECIDE", mode)
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


# ------------------------------------------- the fastpath_edge_settles member --


def test_the_edge_settles_vectors_are_what_the_python_publisher_writes_now() -> None:
    # fastpath/testdata/edge_policy_settles_v1.json holds fastpath_edge_settles
    # across publisher settings and refused spellings; Go's routingsnapshot
    # holds every case too (TestTheEdgeSettlesMemberVectors).
    assert VECTORS.OUTPUT_SETTLES.read_text() == VECTORS.render_settles(), (
        "fastpath/testdata/edge_policy_settles_v1.json is stale: run "
        "`uv run python scripts/fastpath/edge_policy_vectors.py` and check the Go reader"
    )


def test_every_edge_settles_vector_is_what_python_reads() -> None:
    data = json.loads(VECTORS.OUTPUT_SETTLES.read_text())
    cases, asked = data["cases"], data["asked"]
    accepted = [c for c in cases if c["accept"]]
    refused = [c for c in cases if not c["accept"]]
    assert len(accepted) == 19 and len(refused) == 85
    for case in cases:
        if not case["accept"]:
            with pytest.raises(ValidationError):
                parse_edge_policy(case["body"])
            continue
        parsed = parse_edge_policy(case["body"])
        assert canonical_edge_policy_bytes(parsed).decode("ascii") == case["body"], case["name"]
        rules = parsed.fastpath_edge_settles
        assert (rules is not None) is case["present"], case["name"]
        assert (rules is not None and rules.decide_route is True) is case["decide_route"], case["name"]
        answered = (
            [w for w in asked if answers_settles_of(
                w, workspaces=frozenset(rules.answer_workspaces or ()), percent=rules.answer_percent or 0)]
            if rules is not None else []
        )
        assert answered == case["answered"], case["name"]


def test_edge_settles_off_preserves_published_bytes() -> None:
    # With fastpath_edge_settles off, the golden body and a body with admission
    # and ticket authority are byte-identical to before the member existed.
    s1, _ = VECTORS.ticket_key_pair(1, "ticket-key-a")
    rt = VECTORS.ticket_runtime(signer=s1)
    default_cfg = VECTORS.fixture_settings(fastpath_edge_settles=False)
    assert canonical_edge_policy_bytes(VECTORS.policy(default_cfg)) == VECTORS.OUTPUT_BODY.read_bytes()
    assert "fastpath_edge_settles" not in VECTORS.OUTPUT_BODY.read_text()
    admitted = VECTORS.fixture_settings(
        async_settle_enabled=True, async_settle_protection=True,
        fastpath_full_record=True, fastpath_marked_settles=True, fastpath_edge_settles=False,
    )
    assert canonical_edge_policy_bytes(VECTORS.policy(admitted, runtime=rt)) == canonical_edge_policy_bytes(
        VECTORS.policy(admitted),
    )


def test_edge_settles_is_read_from_the_live_runtime_and_omitted_without_authority(key) -> None:
    """The publisher writes fastpath_edge_settles when fastpath_edge_settles is
    on and the live runtime holds a signer, epoch >= 1 and journal region, and
    leaves the member out whenever any of those is missing."""
    s1, k1 = VECTORS.ticket_key_pair(10, "key-b")
    _, k0 = VECTORS.ticket_key_pair(11, "key-a", iss="https://issuer-a.example")
    _, dup_k1 = VECTORS.ticket_key_pair(12, "key-b", iss="https://ignored.example")
    settings = _settings(
        key,
        async_settle_enabled=True, async_settle_protection=True,
        fastpath_full_record=True, fastpath_marked_settles=True,
        fastpath_pilot_enabled=True, fastpath_pilot_workspaces="ws-1,ws-2",
        fastpath_edge_settles=True, fastpath_edge_settle_workspaces="ws-2,ws-1",
        fastpath_edge_settle_percent=10,
    )
    clock = Clock(T0)
    holder: dict[str, Any] = {"runtime": None}
    publisher = _publisher(settings, clock, runtime=lambda: holder["runtime"])
    for missing in (
        None,
        VECTORS.ticket_runtime(signer=None),
        VECTORS.ticket_runtime(signer=s1, epoch=0),
        VECTORS.ticket_runtime(signer=s1, journal_region=""),
    ):
        holder["runtime"] = missing
        published = json.loads(publisher.current().body)
        assert "fastpath_edge_settles" not in published, missing
        clock.now += REFRESH_SECONDS
    holder["runtime"] = VECTORS.ticket_runtime(signer=s1, others=(k0, dup_k1), epoch=2, journal_region="europe-west4")
    published = json.loads(publisher.current().body)
    assert published["fastpath_edge_settles"] == {
        "answer_percent": 10,
        "answer_workspaces": ["ws-1", "ws-2"],
        "epoch": 2,
        "journal_region": "europe-west4",
        "keys": [
            {"aud": k0.aud, "iss": k0.iss, "kid": k0.kid, "public_key": k0.public_key_b64url},
            {"aud": k1.aud, "iss": k1.iss, "kid": k1.kid, "public_key": k1.public_key_b64url},
        ],
    }
    clock.now += REFRESH_SECONDS
    holder["runtime"] = VECTORS.ticket_runtime(signer=None)
    assert "fastpath_edge_settles" not in json.loads(publisher.current().body)


def test_edge_settles_decide_route_follows_async_settle_decide_route_alone(key) -> None:
    """fastpath_edge_settles.decide_route is settings.async_settle_decide_route
    alone, while async_settle.decide_route stays tied to fastpath_edge_hosted_decide."""
    s1, _ = VECTORS.ticket_key_pair(20, "key-decide")
    rt = VECTORS.ticket_runtime(signer=s1)
    for hosted in ("off", "shadow", "on"):
        for decide in (False, True):
            settings = _settings(
                key,
                async_settle_enabled=True, async_settle_protection=True,
                fastpath_full_record=True, fastpath_marked_settles=True,
                fastpath_edge_settles=True, fastpath_edge_hosted_decide=hosted,
                async_settle_decide_route=decide,
            )
            body = _publisher(settings, Clock(T0), runtime=lambda: rt).current().body
            parsed = json.loads(body)
            assert ("decide_route" in parsed["fastpath_edge_settles"]) is decide, (hosted, decide)
            assert ("decide_route" in parsed["async_settle"]) is (hosted != "off" and decide), (hosted, decide)


def test_edge_settles_workspaces_are_published_in_order() -> None:
    s1, _ = VECTORS.ticket_key_pair(21, "key-order")
    rt = VECTORS.ticket_runtime(signer=s1)
    named = [f"ws-{n:02}" for n in range(20)]
    settings = Settings(
        _env_file=None, environment="test", read_only=False,
        async_settle_enabled=True, async_settle_protection=True,
        fastpath_pilot_enabled=True, fastpath_pilot_workspaces=",".join(named),
        fastpath_full_record=True, fastpath_marked_settles=True,
        fastpath_edge_settles=True, fastpath_edge_settle_workspaces=",".join(reversed(named)),
        fastpath_edge_settle_percent=0,
    )
    published = publisher_module.edge_settles(settings, rt)
    assert published["fastpath_edge_settles"]["answer_workspaces"] == named


def test_edge_settles_omits_answers_in_read_only_mode(key: Any) -> None:
    """A read-only router refuses settles with 503, so it publishes no settle
    answers while keeping the authority facts the edge needs for comparison."""
    s1, k1 = VECTORS.ticket_key_pair(22, "key-ro")
    rt = VECTORS.ticket_runtime(signer=s1, epoch=3, journal_region="us-east4")
    base: dict[str, Any] = {
        "async_settle_enabled": True, "async_settle_protection": True,
        "fastpath_full_record": True, "fastpath_marked_settles": True,
        "fastpath_pilot_enabled": True, "fastpath_pilot_workspaces": "ws-1,ws-2",
        "fastpath_edge_settles": True, "async_settle_decide_route": True,
    }
    expected_compare = {
        "decide_route": True,
        "epoch": 3,
        "journal_region": "us-east4",
        "keys": [{"aud": k1.aud, "iss": k1.iss, "kid": k1.kid, "public_key": k1.public_key_b64url}],
    }
    writable = _settings(
        key, **base, read_only=False,
        fastpath_edge_settle_workspaces="ws-2,ws-1", fastpath_edge_settle_percent=10,
    )
    writable_body = _publisher(writable, Clock(T0), runtime=lambda: rt).current().body
    assert json.loads(writable_body)["fastpath_edge_settles"] == {
        "answer_percent": 10,
        "answer_workspaces": ["ws-1", "ws-2"],
        **expected_compare,
    }
    answers_off = _settings(
        key, **base, fastpath_edge_settle_workspaces="", fastpath_edge_settle_percent=0,
    )
    off_body = _publisher(answers_off, Clock(T0), runtime=lambda: rt).current().body
    for workspaces, percent in (("ws-2,ws-1", 10), ("ws-1", 0), ("", 10), ("", 0)):
        ro = _settings(
            key, **base, read_only=True,
            fastpath_edge_settle_workspaces=workspaces, fastpath_edge_settle_percent=percent,
        )
        ro_body = _publisher(ro, Clock(T0), runtime=lambda: rt).current().body
        assert json.loads(ro_body)["fastpath_edge_settles"] == expected_compare
        assert ro_body == off_body, (workspaces, percent)
        parsed = parse_edge_policy(ro_body)
        assert parsed.fastpath_edge_settles is not None
        assert parsed.fastpath_edge_settles.answer_workspaces is None
        assert parsed.fastpath_edge_settles.answer_percent is None


def test_edge_settles_four_keys_publish_and_five_keys_fail_at_start(key, tmp_path: Path) -> None:
    """Up to four distinct ticket keys start and publish cleanly through
    load_runtime; a fifth key is refused at Settings startup, never at publish."""
    from trusted_router.services.async_settle import load_runtime

    signers = [VECTORS.ticket_key_pair(30 + i, f"key-{i}") for i in range(5)]
    pem_path = tmp_path / "ticket.pem"
    pem_path.write_bytes(signers[0][0].private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    base: dict[str, Any] = {
        "async_settle_enabled": True, "async_settle_protection": True,
        "fastpath_full_record": True, "fastpath_marked_settles": True,
        "fastpath_edge_settles": True,
        "async_settle_ticket_private_key_file": str(pem_path),
        "async_settle_ticket_kid": "key-0",
        "async_settle_ticket_issuer": "https://api.trustedrouter.com",
        "async_settle_ticket_audience": "router-settlement",
        "async_settle_authority_epoch": 1,
    }
    # Four distinct keys (with the signer's kid repeated in public_keys): accepted and published.
    four = {k.kid: f"{k.iss}~{k.public_key_b64url}" for _, k in signers[:4]}
    ok_settings = _settings(key, **base, async_settle_ticket_public_keys=json.dumps(four))
    rt = load_runtime(ok_settings, None)
    assert len(rt.ticket_keys) == 4
    body = _publisher(ok_settings, Clock(T0), runtime=lambda: rt).current().body
    parsed = parse_edge_policy(body)
    assert parsed.fastpath_edge_settles is not None
    assert [k.kid for k in parsed.fastpath_edge_settles.keys] == ["key-0", "key-1", "key-2", "key-3"]
    # Four other keys beside a distinct signer kid makes five: refused at start.
    four_other = {k.kid: f"{k.iss}~{k.public_key_b64url}" for _, k in signers[1:5]}
    with pytest.raises(ValidationError, match="TR_FASTPATH_EDGE_SETTLES"):
        _settings(key, **base, async_settle_ticket_public_keys=json.dumps(four_other))
    # Five keys in TR_ASYNC_SETTLE_TICKET_PUBLIC_KEYS alone: refused at start.
    five = {k.kid: f"{k.iss}~{k.public_key_b64url}" for _, k in signers}
    with pytest.raises(ValidationError, match="TR_ASYNC_SETTLE_TICKET_PUBLIC_KEYS"):
        _settings(key, **{**base, "async_settle_ticket_kid": ""}, async_settle_ticket_public_keys=json.dumps(five))


def test_edge_settles_epoch_at_max_int64_publishes_and_two_to_63_fails_at_start(key, tmp_path: Path) -> None:
    """An epoch of 2**63 - 1 starts and publishes cleanly; 2**63 fails at
    Settings startup rather than when the policy is built."""
    from trusted_router.services.async_settle import load_runtime

    signer, _ = VECTORS.ticket_key_pair(40, "key-epoch")
    pem_path = tmp_path / "ticket.pem"
    pem_path.write_bytes(signer.private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    base: dict[str, Any] = {
        "async_settle_enabled": True, "async_settle_protection": True,
        "fastpath_full_record": True, "fastpath_marked_settles": True,
        "fastpath_edge_settles": True,
        "async_settle_ticket_private_key_file": str(pem_path),
        "async_settle_ticket_kid": "key-epoch",
        "async_settle_ticket_issuer": "https://api.trustedrouter.com",
        "async_settle_ticket_audience": "router-settlement",
    }
    max_epoch = (1 << 63) - 1
    ok_settings = _settings(key, **base, async_settle_authority_epoch=max_epoch)
    rt = load_runtime(ok_settings, None)
    body = _publisher(ok_settings, Clock(T0), runtime=lambda: rt).current().body
    parsed = parse_edge_policy(body)
    assert parsed.fastpath_edge_settles is not None
    assert parsed.fastpath_edge_settles.epoch == max_epoch
    with pytest.raises(ValidationError, match="TR_ASYNC_SETTLE_AUTHORITY_EPOCH"):
        _settings(key, **base, async_settle_authority_epoch=1 << 63)


# ------------------------------------------- the fastpath_edge_heartbeats member --


def test_the_edge_heartbeats_vectors_are_what_the_python_publisher_writes_now() -> None:
    # fastpath/testdata/edge_policy_heartbeats_v1.json holds fastpath_edge_heartbeats
    # across publisher settings and refused spellings; Go's routingsnapshot holds
    # every case too (TestTheEdgeHeartbeatsMemberVectors).
    assert VECTORS.OUTPUT_HEARTBEATS.read_text() == VECTORS.render_heartbeats(), (
        "fastpath/testdata/edge_policy_heartbeats_v1.json is stale: run "
        "`uv run python scripts/fastpath/edge_policy_vectors.py` and check the Go reader"
    )


def test_every_edge_heartbeats_vector_is_what_python_reads() -> None:
    data = json.loads(VECTORS.OUTPUT_HEARTBEATS.read_text())
    cases, asked = data["cases"], data["asked"]
    accepted = [c for c in cases if c["accept"]]
    refused = [c for c in cases if not c["accept"]]
    assert len(accepted) == 9 and len(refused) == 27
    assert any(c["name"] == "refused:no_async_settle" for c in refused)
    for case in cases:
        if not case["accept"]:
            with pytest.raises(ValidationError):
                parse_edge_policy(case["body"])
            continue
        parsed = parse_edge_policy(case["body"])
        assert canonical_edge_policy_bytes(parsed).decode("ascii") == case["body"], case["name"]
        rules = parsed.fastpath_edge_heartbeats
        assert (rules is not None) is case["present"], case["name"]
        answered = (
            [w for w in asked if answers_heartbeats_of(
                w, workspaces=frozenset(rules.answer_workspaces or ()), percent=rules.answer_percent or 0)]
            if rules is not None else []
        )
        assert answered == case["answered"], case["name"]


def test_edge_heartbeats_off_preserves_published_bytes() -> None:
    # With fastpath_edge_heartbeats off, the golden body and a body with its
    # prerequisites on are byte-identical to before the member existed.
    default_cfg = VECTORS.fixture_settings(fastpath_edge_heartbeats=False)
    assert canonical_edge_policy_bytes(VECTORS.policy(default_cfg)) == VECTORS.OUTPUT_BODY.read_bytes()
    assert "fastpath_edge_heartbeats" not in VECTORS.OUTPUT_BODY.read_text()
    prereqs = VECTORS.fixture_settings(
        fastpath_heartbeat_fields=True, fastpath_heartbeat_rules=True,
        fastpath_full_record=True, fastpath_marked_settles=True,
        fastpath_marked_heartbeats=True, fastpath_edge_heartbeats=False,
    )
    assert canonical_edge_policy_bytes(VECTORS.policy(prereqs)) == VECTORS.OUTPUT_BODY.read_bytes()


def test_edge_heartbeats_published_with_and_without_answer_controls(key) -> None:
    base = {
        "fastpath_heartbeat_fields": True, "fastpath_heartbeat_rules": True,
        "fastpath_full_record": True, "fastpath_marked_settles": True,
        "fastpath_marked_heartbeats": True,
        "fastpath_pilot_enabled": True, "fastpath_pilot_workspaces": "ws-1,ws-2",
    }
    off_settings = _settings(key, **base, fastpath_edge_heartbeats=False)
    off_body = _publisher(off_settings, Clock(T0)).current().body
    assert "fastpath_edge_heartbeats" not in json.loads(off_body)

    shadow_settings = _settings(key, **base, fastpath_edge_heartbeats=True)
    shadow_body = _publisher(shadow_settings, Clock(T0)).current().body
    assert json.loads(shadow_body)["fastpath_edge_heartbeats"] == {}

    answering_settings = _settings(
        key, **base, fastpath_edge_heartbeats=True,
        fastpath_edge_heartbeat_workspaces="ws-2,ws-1", fastpath_edge_heartbeat_percent=10,
        read_only=False,
    )
    answering_body = _publisher(answering_settings, Clock(T0)).current().body
    assert json.loads(answering_body)["fastpath_edge_heartbeats"] == {
        "answer_percent": 10,
        "answer_workspaces": ["ws-1", "ws-2"],
    }


def test_edge_heartbeats_workspaces_are_published_in_order() -> None:
    named = [f"ws-{n:02}" for n in range(20)]
    settings = Settings(
        _env_file=None, environment="test",
        read_only=False,
        max_request_body_bytes=publisher_module.EDGE_HEARTBEAT_MAX_BODY_BYTES,
        request_body_read_timeout_seconds=publisher_module.EDGE_HEARTBEAT_BODY_READ_TIMEOUT_SECONDS,
        fastpath_heartbeat_fields=True, fastpath_heartbeat_rules=True,
        fastpath_full_record=True, fastpath_marked_settles=True, fastpath_marked_heartbeats=True,
        fastpath_pilot_enabled=True, fastpath_pilot_workspaces=",".join(named),
        fastpath_edge_heartbeats=True, fastpath_edge_heartbeat_workspaces=",".join(reversed(named)),
        fastpath_edge_heartbeat_percent=0,
    )
    published = publisher_module.edge_heartbeats(settings)
    assert published["fastpath_edge_heartbeats"]["answer_workspaces"] == named


def test_edge_heartbeats_omits_answer_members_in_read_only_mode(
    key, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While TR_READ_ONLY is set, the policy publishes no heartbeat answer
    controls so the edge passes every heartbeat to Python's 503 maintenance
    middleware instead of advancing an owner hold."""
    base = {
        "fastpath_heartbeat_fields": True, "fastpath_heartbeat_rules": True,
        "fastpath_full_record": True, "fastpath_marked_settles": True,
        "fastpath_marked_heartbeats": True,
        "fastpath_pilot_enabled": True, "fastpath_pilot_workspaces": "ws-1,ws-2",
        "fastpath_edge_heartbeats": True,
        "fastpath_edge_heartbeat_workspaces": "ws-2,ws-1",
        "fastpath_edge_heartbeat_percent": 25,
    }
    writable = _settings(key, **base, read_only=False)
    writable_body = json.loads(_publisher(writable, Clock(T0)).current().body)
    assert writable_body["fastpath_edge_heartbeats"] == {
        "answer_percent": 25,
        "answer_workspaces": ["ws-1", "ws-2"],
    }

    ro_settings = _settings(key, **base, read_only=True)
    ro_pub = _publisher(ro_settings, Clock(T0))
    ro_raw = ro_pub.current().body
    ro_body = json.loads(ro_raw)
    assert ro_body["fastpath_edge_heartbeats"] == {}
    parsed = parse_edge_policy(ro_raw)
    assert parsed.fastpath_edge_heartbeats is not None
    assert parsed.fastpath_edge_heartbeats.answer_workspaces is None
    assert parsed.fastpath_edge_heartbeats.answer_percent is None

    # Through the real app, GET edge-policy still serves the policy with no
    # answer members while POST /internal/gateway/heartbeat returns 503.
    client = TestClient(_app(ro_settings, ro_pub))
    pol_resp = _get(client)
    assert pol_resp.status_code == 200
    served_body, _ = _verify(pol_resp, ro_settings, key[1], T0)
    assert json.loads(served_body)["fastpath_edge_heartbeats"] == {}
    hb_resp = client.post(
        "/internal/gateway/heartbeat",
        headers={"Authorization": f"Bearer {TOKEN}"},
        json={},
    )
    assert hb_resp.status_code == 503
    assert hb_resp.headers.get("retry-after") == "1800"

    # TR_READ_ONLY=1 from the environment produces the same empty member, and
    # with fastpath_edge_heartbeats off the member remains absent.
    monkeypatch.setenv("TR_READ_ONLY", "1")
    env_settings = _settings(key, **base, read_only=None)
    assert env_settings.read_only is True
    assert publisher_module.edge_heartbeats(env_settings) == {"fastpath_edge_heartbeats": {}}
    off_ro = _settings(
        key,
        **{
            **base,
            "fastpath_edge_heartbeats": False,
            "fastpath_edge_heartbeat_workspaces": "",
            "fastpath_edge_heartbeat_percent": 0,
            "read_only": None,
        },
    )
    assert "fastpath_edge_heartbeats" not in json.loads(_publisher(off_ro, Clock(T0)).current().body)


def test_edge_heartbeats_omits_answer_members_when_body_limits_differ(
    key, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Withhold heartbeat answer controls whenever the router's body limit or
    upload deadline differs from the edge's defaults (stricter or looser), and
    not for its rate limit, which every region has on."""
    default_bytes = Settings.model_fields["max_request_body_bytes"].default
    default_timeout = Settings.model_fields["request_body_read_timeout_seconds"].default
    base = {
        "fastpath_heartbeat_fields": True, "fastpath_heartbeat_rules": True,
        "fastpath_full_record": True, "fastpath_marked_settles": True,
        "fastpath_marked_heartbeats": True,
        "fastpath_pilot_enabled": True, "fastpath_pilot_workspaces": "ws-1,ws-2",
        "fastpath_edge_heartbeats": True,
        "fastpath_edge_heartbeat_workspaces": "ws-2,ws-1",
        "fastpath_edge_heartbeat_percent": 25,
    }
    want_answers = {"answer_percent": 25, "answer_workspaces": ["ws-1", "ws-2"]}

    # At the exact edge defaults, answer controls are published.
    for limited in (False, True):
        cfg = _settings(
            key,
            **base,
            read_only=False,
            rate_limit_enabled=limited,
            max_request_body_bytes=default_bytes,
            request_body_read_timeout_seconds=default_timeout,
        )
        published = json.loads(_publisher(cfg, Clock(T0)).current().body)
        assert published["fastpath_edge_heartbeats"] == want_answers, limited

    # Any stricter or looser body limit or upload deadline withholds them.
    for overrides in (
        {"max_request_body_bytes": default_bytes - 1},
        {"max_request_body_bytes": default_bytes + 1},
        {"max_request_body_bytes": 1_048_576},
        {"max_request_body_bytes": default_bytes * 2},
        {"request_body_read_timeout_seconds": default_timeout - 0.5},
        {"request_body_read_timeout_seconds": default_timeout + 5.0},
        {"request_body_read_timeout_seconds": 10.0},
        {"request_body_read_timeout_seconds": 60.0},
        {"max_request_body_bytes": 1_048_576, "request_body_read_timeout_seconds": 10.0},
        {"max_request_body_bytes": default_bytes + 1, "request_body_read_timeout_seconds": 60.0},
    ):
        cfg = _settings(key, **base, **{"read_only": False, **overrides})
        raw = _publisher(cfg, Clock(T0)).current().body
        assert json.loads(raw)["fastpath_edge_heartbeats"] == {}, overrides
        parsed = parse_edge_policy(raw)
        assert parsed.fastpath_edge_heartbeats is not None
        assert parsed.fastpath_edge_heartbeats.answer_workspaces is None
        assert parsed.fastpath_edge_heartbeats.answer_percent is None

    # Environment overrides follow the same rule (each tested with the other
    # guards pinned so only the variable under test decides), and off still
    # omits the member.
    env_guards: dict[str, Any] = {
        "read_only": False,
        "max_request_body_bytes": default_bytes,
        "request_body_read_timeout_seconds": default_timeout,
    }
    for env_name, env_val, field_name, expected_val in (
        ("TR_MAX_REQUEST_BODY_BYTES", "1048576", "max_request_body_bytes", 1_048_576),
        ("TR_MAX_REQUEST_BODY_BYTES", str(default_bytes + 1), "max_request_body_bytes", default_bytes + 1),
        ("TR_REQUEST_BODY_READ_TIMEOUT_SECONDS", "10", "request_body_read_timeout_seconds", 10.0),
        ("TR_REQUEST_BODY_READ_TIMEOUT_SECONDS", "60", "request_body_read_timeout_seconds", 60.0),
    ):
        monkeypatch.setenv(env_name, env_val)
        pinned = {k: v for k, v in env_guards.items() if k != field_name}
        env_cfg = Settings(_env_file=None, environment="test", **base, **pinned)
        assert getattr(env_cfg, field_name) == expected_val, (env_name, env_val)
        assert publisher_module.edge_heartbeats(env_cfg) == {"fastpath_edge_heartbeats": {}}, (
            env_name,
            env_val,
        )
        monkeypatch.delenv(env_name)

    off_diff = _settings(
        key,
        **{
            **base,
            "fastpath_edge_heartbeats": False,
            "fastpath_edge_heartbeat_workspaces": "",
            "fastpath_edge_heartbeat_percent": 0,
            "max_request_body_bytes": 1_048_576,
            "request_body_read_timeout_seconds": 60.0,
        },
    )
    assert "fastpath_edge_heartbeats" not in json.loads(_publisher(off_diff, Clock(T0)).current().body)


def test_edge_policy_fixtures_pin_body_limits_against_env(
    key, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exported body-limit overrides must not alter _settings or the policy
    vector generator."""
    monkeypatch.setenv("TR_MAX_REQUEST_BODY_BYTES", "1048576")
    monkeypatch.setenv("TR_REQUEST_BODY_READ_TIMEOUT_SECONDS", "60")

    base = {
        "fastpath_heartbeat_fields": True, "fastpath_heartbeat_rules": True,
        "fastpath_full_record": True, "fastpath_marked_settles": True,
        "fastpath_marked_heartbeats": True,
        "fastpath_pilot_enabled": True, "fastpath_pilot_workspaces": "ws-1,ws-2",
        "fastpath_edge_heartbeats": True,
        "fastpath_edge_heartbeat_workspaces": "ws-2,ws-1",
        "fastpath_edge_heartbeat_percent": 25,
    }
    writable = _settings(key, **base, read_only=False)
    assert writable.max_request_body_bytes == publisher_module.EDGE_HEARTBEAT_MAX_BODY_BYTES
    assert writable.request_body_read_timeout_seconds == publisher_module.EDGE_HEARTBEAT_BODY_READ_TIMEOUT_SECONDS
    assert json.loads(_publisher(writable, Clock(T0)).current().body)["fastpath_edge_heartbeats"] == {
        "answer_percent": 25,
        "answer_workspaces": ["ws-1", "ws-2"],
    }

    vec_cfg = VECTORS.fixture_settings()
    assert vec_cfg.max_request_body_bytes == publisher_module.EDGE_HEARTBEAT_MAX_BODY_BYTES
    assert vec_cfg.request_body_read_timeout_seconds == publisher_module.EDGE_HEARTBEAT_BODY_READ_TIMEOUT_SECONDS
    assert VECTORS.OUTPUT_HEARTBEATS.read_text() == VECTORS.render_heartbeats()


def test_edge_policy_docstring_optional_field_count_matches_schema() -> None:
    from trusted_router import edge_policy as edge_policy_module
    from trusted_router.edge_policy import EdgePolicyV1

    optional_count = sum(1 for field in EdgePolicyV1.model_fields.values() if not field.is_required())
    assert optional_count == 19
    doc = edge_policy_module.__doc__ or ""
    assert "Nineteen top-level fields are optional:" in doc


def test_the_not_streaming_member_vectors(key: tuple[Path, str, str]) -> None:
    """Both readers accept or refuse every vector in edge_policy_not_streaming_v1.json,
    and publisher output respects read_only and ticket authority."""
    from trusted_router.services.fastpath_shares import freezes_not_streaming_of

    assert VECTORS.OUTPUT_NOT_STREAMING.read_text() == VECTORS.render_not_streaming()
    vectors = json.loads(VECTORS.OUTPUT_NOT_STREAMING.read_text())
    asked = vectors["asked"]
    accepted = refused = 0
    for case in vectors["cases"]:
        if case["accept"]:
            parsed = parse_edge_policy(case["body"])
            assert canonical_edge_policy_bytes(parsed).decode("ascii") == case["body"], case["name"]
            percent = parsed.fastpath_not_streaming_percent or 0
            assert [w for w in asked if freezes_not_streaming_of(w, percent=percent)] == case["freezes"], case["name"]
            assert bool(parsed.fastpath_edge_settle_not_streaming) is case["answers_not_streaming"], case["name"]
            accepted += 1
        else:
            with pytest.raises(ValidationError):
                parse_edge_policy(case["body"])
            refused += 1
    assert accepted == 11 and refused == 21
    # Publisher omits fastpath_edge_settle_not_streaming under read_only and missing runtime.
    s1, _ = VECTORS.ticket_key_pair(1, "ticket-key-a")
    rt1 = VECTORS.ticket_runtime(signer=s1)
    base_cfg = _settings(
        key,
        async_settle_enabled=True,
        async_settle_protection=True,
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        fastpath_settle_followups=True,
        fastpath_settle_mark_percent=100,
        fastpath_not_streaming_percent=25,
        fastpath_edge_settles=True,
        fastpath_edge_settle_percent=100,
        fastpath_edge_settle_not_streaming=True,
    )
    pub_on = json.loads(_publisher(base_cfg, Clock(T0), runtime=lambda: rt1).current().body)
    assert pub_on["fastpath_not_streaming_percent"] == 25
    assert pub_on["fastpath_edge_settle_not_streaming"] is True
    pub_ro = json.loads(_publisher(base_cfg.model_copy(update={"read_only": True}), Clock(T0), runtime=lambda: rt1).current().body)
    assert pub_ro["fastpath_not_streaming_percent"] == 25
    assert "fastpath_edge_settle_not_streaming" not in pub_ro
    assert "answer_percent" not in pub_ro["fastpath_edge_settles"]
    pub_no_rt = json.loads(_publisher(base_cfg, Clock(T0), runtime=lambda: None).current().body)
    assert pub_no_rt["fastpath_not_streaming_percent"] == 25
    assert "fastpath_edge_settle_not_streaming" not in pub_no_rt
    assert "fastpath_edge_settles" not in pub_no_rt


def test_the_messages_member_vectors(key: tuple[Path, str, str]) -> None:
    """Both readers accept or refuse every vector in edge_policy_messages_v1.json,
    and publisher output respects read_only and ticket authority."""
    from trusted_router.services.fastpath_shares import freezes_messages_of

    assert VECTORS.OUTPUT_MESSAGES.read_text() == VECTORS.render_messages()
    vectors = json.loads(VECTORS.OUTPUT_MESSAGES.read_text())
    asked = vectors["asked"]
    accepted = refused = 0
    for case in vectors["cases"]:
        if case["accept"]:
            parsed = parse_edge_policy(case["body"])
            assert canonical_edge_policy_bytes(parsed).decode("ascii") == case["body"], case["name"]
            percent = parsed.fastpath_messages_percent or 0
            assert [w for w in asked if freezes_messages_of(w, percent=percent)] == case["freezes"], case["name"]
            assert bool(parsed.fastpath_edge_settle_messages) is case["answers_messages"], case["name"]
            accepted += 1
        else:
            with pytest.raises(ValidationError):
                parse_edge_policy(case["body"])
            refused += 1
    assert accepted == 12 and refused == 21
    # Publisher omits fastpath_edge_settle_messages under read_only and missing runtime.
    s1, _ = VECTORS.ticket_key_pair(1, "ticket-key-a")
    rt1 = VECTORS.ticket_runtime(signer=s1)
    base_cfg = _settings(
        key,
        async_settle_enabled=True,
        async_settle_protection=True,
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        fastpath_settle_followups=True,
        fastpath_settle_mark_percent=100,
        fastpath_messages_percent=25,
        fastpath_edge_settles=True,
        fastpath_edge_settle_percent=100,
        fastpath_edge_settle_messages=True,
    )
    pub_on = json.loads(_publisher(base_cfg, Clock(T0), runtime=lambda: rt1).current().body)
    assert pub_on["fastpath_messages_percent"] == 25
    assert pub_on["fastpath_edge_settle_messages"] is True
    pub_ro = json.loads(_publisher(base_cfg.model_copy(update={"read_only": True}), Clock(T0), runtime=lambda: rt1).current().body)
    assert pub_ro["fastpath_messages_percent"] == 25
    assert "fastpath_edge_settle_messages" not in pub_ro
    assert "answer_percent" not in pub_ro["fastpath_edge_settles"]
    pub_no_rt = json.loads(_publisher(base_cfg, Clock(T0), runtime=lambda: None).current().body)
    assert pub_no_rt["fastpath_messages_percent"] == 25
    assert "fastpath_edge_settle_messages" not in pub_no_rt
    assert "fastpath_edge_settles" not in pub_no_rt
