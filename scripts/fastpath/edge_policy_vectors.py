"""Golden files for the Go edge-policy reader (E2 P2, docs/design/routing-snapshot-v1.md).

Builds an edge policy v1 body issued at 2026-10-19T00:00Z from synthetic
settings (every value the body reads is passed explicitly, so the process's
environment cannot change the files) through the publisher's own
``settings_facts`` and ``build_policy``, and signs it with the routing
snapshot's TEST key (scripts/fastpath/routing_snapshot_vectors.py, derived from
a public seed) under the edge-policy ``typ``. It writes the exact canonical
body (no trailing newline) and the signed manifest to fastpath/testdata/,
and the optional fastpath_edge_streams member's vectors
(docs/design/fast-admission-streams.md section 5.4) to
fastpath/testdata/edge_policy_streams_v1.json: bodies the publisher writes
from each combination of its three switches, and the member's other
spellings, each with whether Python's EdgePolicyV1 and Go's ParseEdgePolicy
accept it and what the member says, and the async admission members'
vectors (docs/design/fast-admission-e2-g15-async.md sections 4.1 and 4.5)
to fastpath/testdata/edge_policy_admission_v1.json: bodies the publisher
writes from each combination of admission, the async pilot set, the
fast-path overlap list and the fast-path set, each with Python's own
admission answer per workspace, which Go's AsyncSettle.Admits must give, and
the members' other spellings, refused by both readers, with all-mode rows
(docs/design/fast-admission-widening.md section 9, PR 5): the same
combinations with the explicit fast-path set empty and every async pilot
workspace outside the overlap list on the exclude list, as the settings
require, each with and without a reserved list (section 9.1: with the async
pilot set empty, every workspace is admitted but the reserved list's),
every combination again with the edge's leased-answer switch on
(fastpath_edge_async_leased: edge_leased and overlap_workspaces, with
Python's async_settle_admits_request(ws, leased=True) per probe, which Go's
AsyncSettle.AdmitsLeased must give; docs/design/fast-admission-e2-g15-async.md,
"Leased answers"), and those members' other spellings, each refused by both
readers for that member, and
the all-mode golden files (sections 6.3 and 11, PR 3) to
fastpath/testdata/edge_policy_all_v1.{body,manifest}.json: the publisher's
body from the golden settings in all mode (fastpath_pilot_all and
fastpath_pilot_exclude, the explicit list emptied), signed alike, and the
optional fastpath_stream_ceiling member's vectors
(docs/design/fast-admission-streams.md section 12.4, PR 4) to
fastpath/testdata/edge_policy_stream_ceiling_v1.json: the publisher's body
with the setting off and on, and the member's other spellings, each with
whether both readers accept it and what the member says, the optional
fastpath_strict_streams member's (docs/design/fast-admission-e2-strict-keys.md
section 10) in the same shape to
fastpath/testdata/edge_policy_strict_streams_v1.json, and the settle
marks' (docs/design/fast-admission-terminals.md section 4.1) to
fastpath/testdata/settle_marks_v1.json: the publisher's body for each of some
settings with the workspaces that Python marks, the members' other spellings,
and the shares that a step's hundredth is taken from, the heartbeat marks'
(section 5.2, step 12) to fastpath/testdata/heartbeat_marks_v1.json in the
same shape with the shares at step 12, and the edge settles'
(section 5.1, steps 10 and 11) to fastpath/testdata/edge_policy_settles_v1.json:
the publisher's body across switches, ticket authority, key sets, decide_route
and answer controls with the workspaces Python answers, and every refused
spelling for both readers. Workspace
ids, digests and the monitor key are synthetic. Edge-ticket member cases
are written to fastpath/testdata/edge_policy_tickets_v1.json, with expected
Tickets coverage and refused spellings for both readers, and those of
async_settle.image_input to fastpath/testdata/edge_policy_image_input_v1.json.
tests/test_edge_policy_publish.py fails when the files are not what this
script writes now.

    uv run python scripts/fastpath/edge_policy_vectors.py
"""

from __future__ import annotations

import calendar
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)

from trusted_router.async_settle_ticket import PURPOSE as TICKET_PURPOSE  # noqa: E402
from trusted_router.async_settle_ticket import TicketSigner  # noqa: E402
from trusted_router.config import Settings  # noqa: E402
from trusted_router.detached_jws import TrustedKey, b64encode  # noqa: E402
from trusted_router.edge_policy import (  # noqa: E402
    EdgePolicyV1,
    canonical_edge_policy_bytes,
)
from trusted_router.routing_snapshot_signing import (  # noqa: E402
    EdgePolicySigner,
    RoutingSnapshotSigner,
)
from trusted_router.services.async_settle import Runtime  # noqa: E402
from trusted_router.services.edge_policy_publisher import (  # noqa: E402
    EDGE_HEARTBEAT_BODY_READ_TIMEOUT_SECONDS,
    EDGE_HEARTBEAT_MAX_BODY_BYTES,
    build_policy,
    edge_streams_on,
    settings_facts,
    ticket_authority,
)
from trusted_router.services.fastpath_shares import (  # noqa: E402
    STEP_ANSWERS,
    STEP_HEARTBEAT_ANSWERS,
    STEP_HEARTBEATS,
    STEP_MESSAGES,
    STEP_NOT_STREAMING,
    STEP_SETTLES,
    share,
)
from trusted_router.services.routing_snapshot_publisher import plane_of  # noqa: E402

OUTPUT_BODY = ROOT / "fastpath" / "testdata" / "edge_policy_v1.body.json"
OUTPUT_MANIFEST = ROOT / "fastpath" / "testdata" / "edge_policy_v1.manifest.json"
OUTPUT_STREAMS = ROOT / "fastpath" / "testdata" / "edge_policy_streams_v1.json"
OUTPUT_TICKETS = ROOT / "fastpath" / "testdata" / "edge_policy_tickets_v1.json"
OUTPUT_ADMISSION = ROOT / "fastpath" / "testdata" / "edge_policy_admission_v1.json"
OUTPUT_ALL_BODY = ROOT / "fastpath" / "testdata" / "edge_policy_all_v1.body.json"
OUTPUT_ALL_MANIFEST = ROOT / "fastpath" / "testdata" / "edge_policy_all_v1.manifest.json"
OUTPUT_HOSTED = ROOT / "fastpath/testdata/edge_policy_hosted_decide_v1.json"
OUTPUT_IMAGE_INPUT = ROOT / "fastpath" / "testdata" / "edge_policy_image_input_v1.json"
OUTPUT_STREAM_CEILING = ROOT / "fastpath" / "testdata" / "edge_policy_stream_ceiling_v1.json"
OUTPUT_STRICT_STREAMS = ROOT / "fastpath" / "testdata" / "edge_policy_strict_streams_v1.json"
OUTPUT_SETTLE_MARKS = ROOT / "fastpath" / "testdata" / "settle_marks_v1.json"
OUTPUT_HEARTBEAT_MARKS = ROOT / "fastpath" / "testdata" / "heartbeat_marks_v1.json"
OUTPUT_SETTLES = ROOT / "fastpath" / "testdata" / "edge_policy_settles_v1.json"
OUTPUT_HEARTBEATS = ROOT / "fastpath" / "testdata" / "edge_policy_heartbeats_v1.json"
OUTPUT_NOT_STREAMING = ROOT / "fastpath" / "testdata" / "edge_policy_not_streaming_v1.json"
OUTPUT_MESSAGES = ROOT / "fastpath" / "testdata" / "edge_policy_messages_v1.json"
GENERATOR = "scripts/fastpath/edge_policy_vectors.py"

ISSUED_AT = calendar.timegm((2026, 10, 19, 0, 0, 0))  # 2026-10-19T00:00Z


def _routing_vectors() -> ModuleType:
    path = ROOT / "scripts" / "fastpath" / "routing_snapshot_vectors.py"
    spec = importlib.util.spec_from_file_location("routing_snapshot_vectors", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ROUTING = _routing_vectors()
TEST_KEY = ROUTING.TEST_KEY
TEST_KEY_SEED = ROUTING.TEST_KEY_SEED


def _digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("ascii")).hexdigest()


# The verified Stage D policy's set (the resolver's), and one break-glass
# digest that is also in it plus one that is not: the body holds the union.
RESOLVER_DIGESTS = frozenset({_digest("synthetic enclave image 1"), _digest("synthetic enclave image 2")})
BREAK_GLASS_DIGESTS = (_digest("synthetic enclave image 2"), _digest("synthetic enclave image 3"))
MONITOR_KEY = "sk-tr-v1-synthetic-monitor-key-for-golden-files"  # noqa: S105 - synthetic
# Fixed here, not read from the catalog, so a catalog change does not move
# the files; the publisher reads internal_model_access.internal_model_ids().
INTERNAL_MODELS = frozenset({"trustedrouter/monitor", "trustedrouter/fortanix-test"})


def fixture_settings(**overrides: object) -> Settings:
    # No .env file and the storage backend pinned, so the developer's
    # environment can neither fail construction nor reach a value read here.
    # overrides replace fixture values, parsed as the deployed settings are.
    values: dict[str, object] = dict(
        environment="test", sentry_dsn=None, storage_backend="memory",
        primary_region="us-central1", serving_region="us-central1",
        regions="us-central1,europe-west4,us-east4",
        multi_region_enabled=True,
        spend_lease_accepted_gcp_image_digests=",".join(BREAK_GLASS_DIGESTS),
        stage_d_eligibility_enabled=True,
        stage_d_heartbeat_enabled=True,
        stage_d_require_heartbeat_declaration=False,
        stage_d_pilot_workspace_ids="ws-synthetic-stage-d-b,ws-synthetic-stage-d-a",
        settle_outbox_enabled=True,
        fastpath_pilot_enabled=True,
        fastpath_pilot_workspaces="ws-synthetic-pilot-2,ws-synthetic-pilot-1",
        fastpath_pilot_regions="us-central1",
        gateway_authorize_max_in_flight_per_key=4,
        synthetic_monitor_api_key=MONITOR_KEY,
        async_settle_shadow_policy="shadow-v2",
        async_settle_shadow_workspaces="ws-synthetic-async-shadow",
        # async_settle: admission and the edge's async switch off, as deployed.
        async_settle_enabled=False,
        async_settle_protection=False,
        fastpath_edge_decide_async=False,
        fastpath_edge_async_ticket_workspaces="",
        # Off in these vectors (production enforces since 2026-11-28): the
        # body carries no fastpath_pilot_key_windows, the member Go nodes
        # accept only from e2-key-windows increment 2.
        fastpath_pilot_key_windows="off",
        # Off in these vectors (production enforces since 2026-11-30): the
        # body carries no fastpath_pilot_strict_keys, the member Go nodes
        # accept only from e2-strict-keys' edge release.
        fastpath_pilot_strict_keys="off",
        # Off, as deployed: the body carries no fastpath_pilot_soft_caps, the
        # member Go nodes accept only from e2-soft-caps' edge release.
        fastpath_pilot_soft_caps="off",
        # None marked and edge settles off, whatever the environment says.
        fastpath_settle_mark_workspaces="",
        fastpath_settle_mark_percent=0,
        fastpath_heartbeat_fields=False,
        fastpath_heartbeat_rules=False,
        fastpath_marked_heartbeats=False,
        fastpath_heartbeat_mark_workspaces="",
        fastpath_heartbeat_mark_percent=0,
        fastpath_not_streaming_percent=0,
        fastpath_messages_percent=0,
        fastpath_edge_settles=False,
        fastpath_edge_settle_workspaces="",
        fastpath_edge_settle_percent=0,
        fastpath_edge_settle_not_streaming=False,
        fastpath_edge_settle_messages=False,
        fastpath_edge_heartbeats=False,
        fastpath_edge_heartbeat_workspaces="",
        fastpath_edge_heartbeat_percent=0,
        read_only=False,
        max_request_body_bytes=EDGE_HEARTBEAT_MAX_BODY_BYTES,
        request_body_read_timeout_seconds=EDGE_HEARTBEAT_BODY_READ_TIMEOUT_SECONDS,
        fastpath_full_record=False,
        fastpath_marked_settles=False,
        fastpath_settle_followups=False,
    )
    values.update(overrides)
    return Settings(_env_file=None, **values)


_DEFAULT_RUNTIME = object()


def policy(settings: Settings | None = None, *, runtime: Runtime | None | object = _DEFAULT_RUNTIME) -> EdgePolicyV1:
    settings = settings or fixture_settings()
    # async_settle: admission and the edge's async switch off (pinned in
    # fixture_settings, as rollout.sh deploys them), a ticket authority and
    # typed records, so the body carries both values. When an explicit runtime
    # is passed, ticket_authority and fastpath_edge_settles both read from it.
    if runtime is _DEFAULT_RUNTIME:
        authority, live_runtime = True, None
    else:
        assert runtime is None or isinstance(runtime, Runtime)
        live_runtime = runtime
        authority = ticket_authority(live_runtime)
    facts = settings_facts(
        settings, accepted=RESOLVER_DIGESTS | settings.stage_d_accepted_gcp_digests, durable=True,
        internal=INTERNAL_MODELS, ticket_authority=authority, typed_records=True, runtime=live_runtime,
    )
    return build_policy(plane_of(settings), ISSUED_AT, facts)


def golden_signer() -> EdgePolicySigner:
    return EdgePolicySigner(RoutingSnapshotSigner(
        Ed25519PrivateKey.from_private_bytes(TEST_KEY_SEED), TEST_KEY, allow_test_key=True,
    ))


def render_body() -> bytes:
    return canonical_edge_policy_bytes(policy())


# The three switches fastpath_edge_streams needs, by name.
STREAMS_SWITCHES = ("fastpath_edge_streams", "fastpath_pilot_streams", "reap_snapshot_booking_enabled")
# The member's spellings the publisher never writes, each refused by both
# readers: present only as true.
STREAMS_REFUSED = (("false", "false"), ("null", "null"), ("one", "1"), ("string", '"true"'))


def streams_cases() -> list[dict[str, object]]:
    """The member's vectors: the publisher's body for every combination of
    the three switches (the member present only with all three on), then
    the all-on body with the member spelled every other way."""
    cases: list[dict[str, object]] = []
    on_body = ""
    for mask in range(1 << len(STREAMS_SWITCHES)):
        switches = {name: bool(mask >> i & 1) for i, name in enumerate(STREAMS_SWITCHES)}
        settings = fixture_settings().model_copy(update=switches)
        body = canonical_edge_policy_bytes(policy(settings)).decode("ascii")
        member = edge_streams_on(settings)
        if member:
            on_body = body
        name = "+".join(n for n, v in switches.items() if v) or "all_off"
        cases.append({"name": f"publisher:{name}", "switches": switches, "body": body, "accept": True,
                      "edge_streams": member})
    member_text = '"fastpath_edge_streams":true'
    if on_body.count(member_text) != 1:
        raise AssertionError("the all-on body does not carry the member once")
    for name, spelling in STREAMS_REFUSED:
        cases.append({"name": f"refused:{name}", "switches": None,
                      "body": on_body.replace(member_text, f'"fastpath_edge_streams":{spelling}'),
                      "accept": False, "edge_streams": False})
    return cases


def render_streams() -> str:
    return json.dumps({"generator": GENERATOR, "cases": streams_cases()}, indent=1, sort_keys=True) + "\n"


# The spellings of a member that is present only as true (fastpath_stream_ceiling,
# fastpath_strict_streams) which the publisher never writes, each refused by
# both readers, as fastpath_edge_streams.
FLAG_REFUSED = STREAMS_REFUSED


def flag_cases(member: str, says: str) -> list[dict[str, object]]:
    """The vectors of such a member, whose setting has its name: the
    publisher's body with the setting off (no member) and on, then the on body
    with the member spelled every other way. `says` names what a reader must
    read."""
    cases: list[dict[str, object]] = []
    bodies: dict[bool, str] = {}
    for on in (False, True):
        settings = fixture_settings().model_copy(update={member: on})
        bodies[on] = canonical_edge_policy_bytes(policy(settings)).decode("ascii")
        cases.append({"name": f"publisher:{'on' if on else 'off'}", "setting": on, "body": bodies[on],
                      "accept": True, says: on})
    member_text = f'"{member}":true'
    if bodies[True].count(member_text) != 1 or member in bodies[False]:
        raise AssertionError("the member is not in the on body once, or is in the off body")
    if bodies[False] != render_body().decode("ascii"):
        raise AssertionError("the off body is not the golden body")
    for name, spelling in FLAG_REFUSED:
        cases.append({"name": f"refused:{name}", "setting": None,
                      "body": bodies[True].replace(member_text, f'"{member}":{spelling}'),
                      "accept": False, says: False})
    return cases


def _render_flag(member: str, says: str) -> str:
    return json.dumps({"generator": GENERATOR, "cases": flag_cases(member, says)}, indent=1, sort_keys=True) + "\n"


def render_stream_ceiling() -> str:
    return _render_flag("fastpath_stream_ceiling", "stream_ceiling")


def render_strict_streams() -> str:
    return _render_flag("fastpath_strict_streams", "strict_streams")


# The settle marks' two members (docs/design/fast-admission-terminals.md section
# 4.1): the settings published, and the spellings the publisher never writes,
# each refused by both readers.
MARK_SETTINGS: tuple[tuple[str, int], ...] = (
    ("", 0), ("ws-synthetic-pilot-1", 0), ("ws-synthetic-pilot-2,ws-synthetic-pilot-1", 0), ("", 1), ("", 10),
    ("ws-synthetic-pilot-1", 10), ("", 100),
)
MARKS_REFUSED: tuple[tuple[str, str], ...] = (
    ("workspaces", "null"), ("workspaces", "[]"), ("workspaces", '"ws-synthetic-pilot-1"'),
    ("workspaces", '["ws-synthetic-pilot-2","ws-synthetic-pilot-1"]'),
    ("workspaces", '["ws-synthetic-pilot-1","ws-synthetic-pilot-1"]'), ("workspaces", '["not an id"]'),
    ("workspaces", json.dumps([f"ws-{n:02d}" for n in range(33)], separators=(",", ":"))),
    ("percent", "null"), ("percent", "0"), ("percent", "101"), ("percent", "-1"), ("percent", "true"),
    ("percent", '"10"'), ("percent", "10.0"),
)


# The two workspaces that the list may name, and a hundred others.
MARKS_ASKED = ("ws-synthetic-pilot-1", "ws-synthetic-pilot-2", *(f"ws-synthetic-{n:03d}" for n in range(100)))


def settle_marks_cases() -> list[dict[str, object]]:
    """Each settings' body, with who is marked of MARKS_ASKED, then one body with a
    member spelled every other way."""
    cases: list[dict[str, object]] = []
    for named, percent in MARK_SETTINGS:
        settings = fixture_settings(
            fastpath_settle_mark_workspaces=named, fastpath_settle_mark_percent=percent, fastpath_full_record=True,
            fastpath_marked_settles=True, fastpath_settle_followups=True)
        body = canonical_edge_policy_bytes(policy(settings)).decode("ascii")
        if not named and not percent and body != render_body().decode("ascii"):
            raise AssertionError("the body that marks none is not the golden body")
        cases.append({"name": f"publisher:{named or 'none'}:{percent}", "body": body, "accept": True,
                      "marked": [w for w in MARKS_ASKED if settings.fastpath_marks_settles_of(w)]})
    full = next(c["body"] for c in cases if c["name"] == "publisher:ws-synthetic-pilot-1:10")
    assert isinstance(full, str)
    written = {"workspaces": '["ws-synthetic-pilot-1"]', "percent": "10"}
    for member, spelling in MARKS_REFUSED:
        text = f'"fastpath_settle_mark_{member}":{written[member]}'
        if full.count(text) != 1:
            raise AssertionError(f"the body does not carry {text} once")
        cases.append({"name": f"refused:{member}:{spelling[:40]}", "accept": False,
                      "body": full.replace(text, f'"fastpath_settle_mark_{member}":{spelling}')})
    return cases


def render_settle_marks() -> str:
    """The cases, with the shares that a step's hundredth is taken from."""
    shares = [{"id": f"gwa-{n:032x}", "step": step, "share": share(f"gwa-{n:032x}", step)}
              for step in (STEP_SETTLES, STEP_ANSWERS) for n in range(250)]
    return json.dumps({
        "generator": GENERATOR,
        "asked": MARKS_ASKED,
        "cases": settle_marks_cases(),
        "shares": shares,
        "steps": {"answers": STEP_ANSWERS, "settles": STEP_SETTLES},
    }, indent=1, sort_keys=True) + "\n"


def heartbeat_marks_cases() -> list[dict[str, object]]:
    """Each settings' body, with who gets the second mark of MARKS_ASKED, then
    one body with a member spelled every other way."""
    cases: list[dict[str, object]] = []
    for named, percent in MARK_SETTINGS:
        settle_named = named if (named and not percent) else ""
        settle_percent = 100 if percent else 0
        settings = fixture_settings(
            fastpath_settle_mark_workspaces=settle_named, fastpath_settle_mark_percent=settle_percent,
            fastpath_heartbeat_mark_workspaces=named, fastpath_heartbeat_mark_percent=percent,
            fastpath_heartbeat_fields=True, fastpath_heartbeat_rules=True,
            fastpath_full_record=True, fastpath_marked_settles=True,
            fastpath_settle_followups=True, fastpath_marked_heartbeats=True,
        )
        body = canonical_edge_policy_bytes(policy(settings)).decode("ascii")
        if not named and not percent and body != render_body().decode("ascii"):
            raise AssertionError("the body that marks no heartbeats is not the golden body")
        cases.append({"name": f"publisher:{named or 'none'}:{percent}", "body": body, "accept": True,
                      "marked": [w for w in MARKS_ASKED if settings.fastpath_marks_heartbeats_of(w)]})
    full = next(c["body"] for c in cases if c["name"] == "publisher:ws-synthetic-pilot-1:10")
    assert isinstance(full, str)
    written = {"workspaces": '["ws-synthetic-pilot-1"]', "percent": "10"}
    for member, spelling in MARKS_REFUSED:
        text = f'"fastpath_heartbeat_mark_{member}":{written[member]}'
        if full.count(text) != 1:
            raise AssertionError(f"the body does not carry {text} once")
        cases.append({"name": f"refused:{member}:{spelling[:40]}", "accept": False,
                      "body": full.replace(text, f'"fastpath_heartbeat_mark_{member}":{spelling}')})
    return cases


def render_heartbeat_marks() -> str:
    """The cases, with the shares that step 12's hundredth is taken from."""
    shares = [{"id": f"gwa-{n:032x}", "step": STEP_HEARTBEATS, "share": share(f"gwa-{n:032x}", STEP_HEARTBEATS)}
              for n in range(250)]
    return json.dumps({
        "generator": GENERATOR,
        "asked": MARKS_ASKED,
        "cases": heartbeat_marks_cases(),
        "shares": shares,
        "steps": {"heartbeats": STEP_HEARTBEATS},
    }, indent=1, sort_keys=True) + "\n"


def ticket_key_pair(
    seed: int, kid: str, *, iss: str = "https://api.trustedrouter.com", aud: str = "router-settlement",
) -> tuple[TicketSigner, TrustedKey]:
    """A deterministic synthetic Ed25519 ticket signer and its TrustedKey."""
    private = Ed25519PrivateKey.from_private_bytes(
        hashlib.sha256(f"synthetic-edge-settle-ticket-key-{seed}".encode("ascii")).digest(),
    )
    trusted = TrustedKey(kid, TICKET_PURPOSE, b64encode(private.public_key().public_bytes_raw()), iss, aud)
    return TicketSigner(private, trusted), trusted


def ticket_runtime(
    *, signer: TicketSigner | None = None, others: tuple[TrustedKey, ...] = (),
    epoch: int = 1, region: str = "us-central1", journal_region: str | None = "us-central1",
) -> Runtime:
    return Runtime(signer, None, region, epoch, journal_region=journal_region, other_ticket_keys=others)


EDGE_SETTLE_ANSWER_SETTINGS: tuple[tuple[str, int], ...] = (
    ("", 0),
    ("ws-synthetic-pilot-1", 0),
    ("ws-synthetic-pilot-2,ws-synthetic-pilot-1", 0),
    ("", 1),
    ("", 10),
    ("ws-synthetic-pilot-1", 10),
    ("", 100),
)


def _edge_settles_case(
    name: str, settings: Settings, runtime: Runtime | None,
) -> dict[str, object]:
    body = canonical_edge_policy_bytes(policy(settings, runtime=runtime)).decode("ascii")
    parsed = json.loads(body)
    present = "fastpath_edge_settles" in parsed
    answered = [w for w in MARKS_ASKED if settings.fastpath_answers_settles_of(w)] if present else []
    decide = bool(parsed["fastpath_edge_settles"].get("decide_route", False)) if present else False
    return {
        "name": name,
        "body": body,
        "accept": True,
        "present": present,
        "decide_route": decide,
        "answered": answered,
    }


def edge_settles_cases() -> list[dict[str, object]]:
    """The fastpath_edge_settles member's vectors (docs/design/
    fast-admission-terminals.md section 5.1): published bodies across switches,
    authority facts, decide_route, answer controls and key sets, then every
    spelling the publisher never writes, refused by both readers."""
    s1, k1 = ticket_key_pair(1, "ticket-key-a")
    _, k2 = ticket_key_pair(2, "ticket-key-b", iss="https://issuer-b.example")
    s3, k3 = ticket_key_pair(3, "ticket-key-c")
    _, k4 = ticket_key_pair(4, "ticket-key-d")
    _, k5 = ticket_key_pair(5, "ticket-key-e")
    _, dup_k3 = ticket_key_pair(6, "ticket-key-c", iss="https://ignored-duplicate.example")
    rt1 = ticket_runtime(signer=s1)
    base_on: dict[str, object] = dict(
        async_settle_enabled=True,
        async_settle_protection=True,
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        fastpath_edge_settles=True,
    )
    cases: list[dict[str, object]] = []
    # Dormant: off with default settings is byte-identical to the golden body.
    dormant_default = fixture_settings()
    if canonical_edge_policy_bytes(policy(dormant_default)) != render_body():
        raise AssertionError("the dormant body with fastpath_edge_settles off is not the golden body")
    # Off with admission and ticket authority still omits fastpath_edge_settles.
    off_with_admission = fixture_settings(
        async_settle_enabled=True, async_settle_protection=True,
        fastpath_full_record=True, fastpath_marked_settles=True,
    )
    off_body = canonical_edge_policy_bytes(policy(off_with_admission, runtime=rt1))
    if off_body != canonical_edge_policy_bytes(policy(off_with_admission)):
        raise AssertionError("fastpath_edge_settles off changed published bytes")
    cases.append(_edge_settles_case("publisher:off", off_with_admission, rt1))
    # On, but missing one part of ticket authority: leaves the member out.
    on_shadow = fixture_settings(**base_on)
    for label, missing in (
        ("no_runtime", None),
        ("no_signer", ticket_runtime(signer=None)),
        ("epoch_zero", ticket_runtime(signer=s1, epoch=0)),
        ("no_journal_region", ticket_runtime(signer=s1, journal_region="")),
    ):
        cases.append(_edge_settles_case(f"publisher:missing:{label}", on_shadow, missing))
    # Answer workspaces and percent combinations.
    for named, percent in EDGE_SETTLE_ANSWER_SETTINGS:
        cfg = fixture_settings(
            **base_on, fastpath_edge_settle_workspaces=named, fastpath_edge_settle_percent=percent,
        )
        cases.append(_edge_settles_case(f"publisher:answers:{named or 'none'}:{percent}", cfg, rt1))
    # decide_route follows async_settle_decide_route alone, independent of hosted decide.
    for hosted in ("off", "on"):
        for decide in (False, True):
            cfg = fixture_settings(**base_on, fastpath_edge_hosted_decide=hosted, async_settle_decide_route=decide)
            cases.append(_edge_settles_case(f"publisher:decide:{hosted}:{decide}", cfg, rt1))
    # Multiple keys (unsorted input, duplicate signer kid ignored, 4-key cap) and custom authority.
    rt2 = ticket_runtime(signer=s3, others=(k1,), epoch=2, region="europe-west4", journal_region=None)
    cases.append(_edge_settles_case("publisher:keys:2:fallback_region", on_shadow, rt2))
    rt4 = ticket_runtime(signer=s3, others=(k4, k1, dup_k3, k2), epoch=3, journal_region="us-east4")
    cases.append(_edge_settles_case("publisher:keys:4:dedup_sorted", on_shadow, rt4))
    # Max 32 answer workspaces.
    thirty_two = ",".join(f"ws-synthetic-{n:03d}" for n in range(32))
    cfg32 = fixture_settings(
        **base_on, fastpath_pilot_workspaces=thirty_two, fastpath_edge_settle_workspaces=thirty_two,
    )
    cases.append(_edge_settles_case("publisher:answers:thirty_two", cfg32, rt1))

    # Full valid body carrying all optional members as the base for refusal mutations.
    full_cfg = fixture_settings(
        **base_on, fastpath_edge_settle_workspaces="ws-synthetic-pilot-1", fastpath_edge_settle_percent=10,
        async_settle_decide_route=True,
    )
    full = json.loads(canonical_edge_policy_bytes(policy(full_cfg, runtime=rt1)))
    if set(full["fastpath_edge_settles"]) != {
        "answer_percent", "answer_workspaces", "decide_route", "epoch", "journal_region", "keys",
    }:
        raise AssertionError("the refusal base body does not carry every fastpath_edge_settles field")

    def canonical_json(doc: dict[str, object]) -> str:
        return json.dumps(doc, sort_keys=True, separators=(",", ":"))

    def refused_top(name: str, value: object) -> None:
        cases.append({
            "name": f"refused:top:{name}",
            "body": canonical_json({**full, "fastpath_edge_settles": value}),
            "accept": False, "present": False, "decide_route": False, "answered": [],
        })

    def refused_member(name: str, **changes: object) -> None:
        section = dict(full["fastpath_edge_settles"])
        for field, value in changes.items():
            if value is _REMOVE:
                section.pop(field, None)
            else:
                section[field] = value
        cases.append({
            "name": f"refused:{name}",
            "body": canonical_json({**full, "fastpath_edge_settles": section}),
            "accept": False, "present": False, "decide_route": False, "answered": [],
        })

    _REMOVE = object()
    value: object
    for name, value in (
        ("null", None), ("false", False), ("true", True), ("int", 1), ("array", []), ("string", "on"),
        ("empty_object", {}),
        ("extra_field", {**full["fastpath_edge_settles"], "extra": True}),
    ):
        refused_top(name, value)
    # Present when async_settle.admission_enabled is false.
    admission_off = json.loads(json.dumps(full))
    admission_off["async_settle"] = {
        "admission_enabled": False, "edge_decide": False, "ticket_authority": True, "typed_records": True,
    }
    cases.append({
        "name": "refused:admission_off",
        "body": canonical_json(admission_off),
        "accept": False, "present": False, "decide_route": False, "answered": [],
    })
    for name, value in (
        ("null", None), ("zero", 0), ("negative", -1), ("over_100", 101),
        ("bool", True), ("string", "10"), ("float", 10.0),
    ):
        refused_member(f"answer_percent:{name}", answer_percent=value)
    for name, value in (
        ("null", None), ("empty", []), ("string", "ws-synthetic-pilot-1"), ("int_elem", [1]), ("null_elem", [None]),
        ("unsorted", ["ws-synthetic-pilot-2", "ws-synthetic-pilot-1"]),
        ("duplicate", ["ws-synthetic-pilot-1", "ws-synthetic-pilot-1"]),
        ("bad_id", ["not an id"]), ("empty_id", [""]), ("wildcard", ["*"]), ("long_id", ["w" * 65]),
        ("thirty_three", [f"ws-{n:02d}" for n in range(33)]),
    ):
        refused_member(f"answer_workspaces:{name}", answer_workspaces=value)
    for name, value in (("false", False), ("null", None), ("one", 1), ("string", "true")):
        refused_member(f"decide_route:{name}", decide_route=value)
    for name, value in (
        ("missing", _REMOVE), ("null", None), ("zero", 0), ("negative", -1),
        ("float", 1.0), ("bool", True), ("string", "1"), ("overflow", 1 << 63),
    ):
        refused_member(f"epoch:{name}", epoch=value)
    for name, value in (
        ("missing", _REMOVE), ("null", None), ("empty", ""), ("space", "us central1"),
        ("long", "r" * 513), ("int", 1),
    ):
        refused_member(f"journal_region:{name}", journal_region=value)

    def key_obj(k: TrustedKey) -> dict[str, object]:
        return {"aud": k.aud, "iss": k.iss, "kid": k.kid, "public_key": k.public_key_b64url}

    k_base = key_obj(k1)
    for name, value in (
        ("missing", _REMOVE), ("null", None), ("empty", []), ("object", {}), ("string", "k"), ("string_elem", ["k"]),
        ("five", [key_obj(k) for k in (k1, k2, k3, k4, k5)]),
        ("unsorted", [key_obj(k2), key_obj(k1)]),
        ("duplicate_kid", [key_obj(k1), key_obj(k1)]),
        ("duplicate_kid_diff_key", [key_obj(k3), key_obj(dup_k3)]),
        ("missing_aud", [{k: v for k, v in k_base.items() if k != "aud"}]),
        ("missing_iss", [{k: v for k, v in k_base.items() if k != "iss"}]),
        ("missing_kid", [{k: v for k, v in k_base.items() if k != "kid"}]),
        ("missing_public_key", [{k: v for k, v in k_base.items() if k != "public_key"}]),
        ("extra_key_field", [{**k_base, "purpose": TICKET_PURPOSE}]),
    ):
        refused_member(f"keys:{name}", keys=value)
    for field in ("aud", "iss", "kid"):
        for name, bad in (("empty", ""), ("space", "bad value"), ("long", "x" * 513), ("null", None), ("int", 1)):
            refused_member(f"key_{field}:{name}", keys=[{**k_base, field: bad}])
    # public_key: 32 bytes in canonical unpadded base64url.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    valid_pub = k1.public_key_b64url
    if alphabet.index(valid_pub[-1]) % 4 != 0:
        raise AssertionError("canonical 32-byte base64url key must have zero trailing bits")
    non_canonical_pub = valid_pub[:-1] + alphabet[alphabet.index(valid_pub[-1]) + 1]
    for name, bad_pub in (
        ("empty", ""),
        ("null", None),
        ("int", 123),
        ("padded", valid_pub + "="),
        ("plus", "+" + valid_pub[1:]),
        ("slash", "/" + valid_pub[1:]),
        ("non_canonical_bits", non_canonical_pub),
        ("31_bytes", b64encode(bytes(range(31)))),
        ("33_bytes", b64encode(bytes(range(33)))),
    ):
        refused_member(f"key_public_key:{name}", keys=[{**k_base, "public_key": bad_pub}])
    return cases


def render_settles() -> str:
    return json.dumps({
        "generator": GENERATOR,
        "asked": MARKS_ASKED,
        "cases": edge_settles_cases(),
    }, indent=1, sort_keys=True) + "\n"


def _edge_heartbeats_case(name: str, settings: Settings) -> dict[str, object]:
    body = canonical_edge_policy_bytes(policy(settings)).decode("ascii")
    parsed = json.loads(body)
    present = "fastpath_edge_heartbeats" in parsed
    answered = [w for w in MARKS_ASKED if settings.fastpath_answers_heartbeats_of(w)] if present else []
    return {
        "name": name,
        "body": body,
        "accept": True,
        "present": present,
        "answered": answered,
    }


def edge_heartbeats_cases() -> list[dict[str, object]]:
    """The fastpath_edge_heartbeats member's vectors (docs/design/
    fast-admission-terminals.md section 5.2, steps 13 and 14): published bodies
    across switches and answer controls, then every spelling the publisher never
    writes, refused by both readers."""
    base_on: dict[str, object] = dict(
        fastpath_heartbeat_fields=True,
        fastpath_heartbeat_rules=True,
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        fastpath_marked_heartbeats=True,
        fastpath_edge_heartbeats=True,
    )
    cases: list[dict[str, object]] = []
    dormant_default = fixture_settings()
    if canonical_edge_policy_bytes(policy(dormant_default)) != render_body():
        raise AssertionError("the dormant body with fastpath_edge_heartbeats off is not the golden body")
    off_with_prereqs = fixture_settings(
        fastpath_heartbeat_fields=True,
        fastpath_heartbeat_rules=True,
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        fastpath_marked_heartbeats=True,
        fastpath_edge_heartbeats=False,
    )
    if canonical_edge_policy_bytes(policy(off_with_prereqs)) != render_body():
        raise AssertionError("fastpath_edge_heartbeats off changed published bytes")
    cases.append(_edge_heartbeats_case("publisher:off", off_with_prereqs))

    for named, percent in EDGE_SETTLE_ANSWER_SETTINGS:
        cfg = fixture_settings(
            **base_on,
            fastpath_edge_heartbeat_workspaces=named,
            fastpath_edge_heartbeat_percent=percent,
        )
        cases.append(_edge_heartbeats_case(f"publisher:answers:{named or 'none'}:{percent}", cfg))

    thirty_two = ",".join(f"ws-synthetic-{n:03d}" for n in range(32))
    cfg32 = fixture_settings(
        **base_on,
        fastpath_pilot_workspaces=thirty_two,
        fastpath_edge_heartbeat_workspaces=thirty_two,
    )
    cases.append(_edge_heartbeats_case("publisher:answers:thirty_two", cfg32))

    full_cfg = fixture_settings(
        **base_on,
        fastpath_edge_heartbeat_workspaces="ws-synthetic-pilot-1",
        fastpath_edge_heartbeat_percent=10,
    )
    full = json.loads(canonical_edge_policy_bytes(policy(full_cfg)))
    if set(full["fastpath_edge_heartbeats"]) != {"answer_percent", "answer_workspaces"}:
        raise AssertionError("the refusal base body does not carry every fastpath_edge_heartbeats field")

    def canonical_json(doc: dict[str, object]) -> str:
        return json.dumps(doc, sort_keys=True, separators=(",", ":"))

    def refused_top(name: str, value: object) -> None:
        cases.append({
            "name": f"refused:top:{name}",
            "body": canonical_json({**full, "fastpath_edge_heartbeats": value}),
            "accept": False,
            "present": False,
            "answered": [],
        })

    def refused_member(name: str, **changes: object) -> None:
        section = dict(full["fastpath_edge_heartbeats"])
        section.update(changes)
        cases.append({
            "name": f"refused:{name}",
            "body": canonical_json({**full, "fastpath_edge_heartbeats": section}),
            "accept": False,
            "present": False,
            "answered": [],
        })

    value: object
    for name, value in (
        ("null", None), ("false", False), ("true", True), ("int", 1), ("array", []), ("string", "on"),
        ("extra_field", {**full["fastpath_edge_heartbeats"], "extra": True}),
    ):
        refused_top(name, value)
    for name, value in (
        ("null", None), ("zero", 0), ("negative", -1), ("over_100", 101),
        ("bool", True), ("string", "10"), ("float", 10.0),
    ):
        refused_member(f"answer_percent:{name}", answer_percent=value)
    for name, value in (
        ("null", None), ("empty", []), ("string", "ws-synthetic-pilot-1"), ("int_elem", [1]), ("null_elem", [None]),
        ("unsorted", ["ws-synthetic-pilot-2", "ws-synthetic-pilot-1"]),
        ("duplicate", ["ws-synthetic-pilot-1", "ws-synthetic-pilot-1"]),
        ("bad_id", ["not an id"]), ("empty_id", [""]), ("wildcard", ["*"]), ("long_id", ["w" * 65]),
        ("thirty_three", [f"ws-{n:02d}" for n in range(33)]),
    ):
        refused_member(f"answer_workspaces:{name}", answer_workspaces=value)

    none_zero = next(c for c in cases if c["name"] == "publisher:answers:none:0")
    no_async = {k: v for k, v in json.loads(str(none_zero["body"])).items() if k != "async_settle"}
    if no_async.get("fastpath_edge_heartbeats") != {}:
        raise AssertionError("publisher:answers:none:0 does not carry empty fastpath_edge_heartbeats")
    cases.append({
        "name": "refused:no_async_settle",
        "body": canonical_json(no_async),
        "accept": False,
        "present": False,
        "answered": [],
    })
    return cases


def render_heartbeats() -> str:
    shares = [{"id": f"gwa-{n:032x}", "heartbeat_answers": share(f"gwa-{n:032x}", STEP_HEARTBEAT_ANSWERS)}
              for n in range(250)]
    return json.dumps({
        "generator": GENERATOR,
        "asked": MARKS_ASKED,
        "cases": edge_heartbeats_cases(),
        "shares": shares,
        "steps": {"heartbeat_answers": STEP_HEARTBEAT_ANSWERS},
    }, indent=1, sort_keys=True) + "\n"


def not_streaming_cases() -> list[dict[str, object]]:
    """The fastpath_not_streaming_percent and fastpath_edge_settle_not_streaming
    members' vectors (docs/design/fast-admission-not-streaming.md section 4):
    published bodies across percents, the answer flag, read_only and missing
    ticket authority, then every refused spelling and broken precondition for
    both readers."""
    s1, _ = ticket_key_pair(1, "ticket-key-a")
    rt1 = ticket_runtime(signer=s1)
    cases: list[dict[str, object]] = []

    def add_published(name: str, settings: Settings, runtime: Runtime | None = rt1) -> None:
        body = canonical_edge_policy_bytes(policy(settings, runtime=runtime)).decode("ascii")
        parsed = json.loads(body)
        cases.append({
            "name": name,
            "body": body,
            "accept": True,
            "freezes": [w for w in MARKS_ASKED if settings.fastpath_freezes_not_streaming_of(w)],
            "answers_not_streaming": bool(parsed.get("fastpath_edge_settle_not_streaming", False)),
        })

    dormant = fixture_settings()
    if canonical_edge_policy_bytes(policy(dormant)) != render_body():
        raise AssertionError("the dormant body with not-streaming off is not the golden body")
    add_published("publisher:dormant", dormant, None)

    mark_base: dict[str, object] = dict(
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        fastpath_settle_followups=True,
        fastpath_settle_mark_percent=100,
    )
    for percent in (0, 1, 10, 50, 100):
        cfg = fixture_settings(**mark_base, fastpath_not_streaming_percent=percent)
        add_published(f"publisher:percent:{percent}", cfg, None)

    answer_base: dict[str, object] = dict(
        **mark_base,
        async_settle_enabled=True,
        async_settle_protection=True,
        fastpath_edge_settles=True,
        fastpath_edge_settle_percent=100,
    )
    add_published("publisher:answer_flag:off", fixture_settings(**answer_base), rt1)
    add_published(
        "publisher:answer_flag:on",
        fixture_settings(**answer_base, fastpath_edge_settle_not_streaming=True),
        rt1,
    )
    add_published(
        "publisher:both:100",
        fixture_settings(
            **answer_base,
            fastpath_not_streaming_percent=100,
            fastpath_edge_settle_not_streaming=True,
        ),
        rt1,
    )
    # read_only omits answer_percent from fastpath_edge_settles, so the flag must
    # also be omitted rather than produce an invalid policy.
    add_published(
        "publisher:answer_flag:read_only",
        fixture_settings(
            **answer_base,
            fastpath_not_streaming_percent=100,
            fastpath_edge_settle_not_streaming=True,
            read_only=True,
        ),
        rt1,
    )
    # Missing ticket authority omits fastpath_edge_settles, so the flag is omitted too.
    add_published(
        "publisher:answer_flag:no_authority",
        fixture_settings(
            **answer_base,
            fastpath_not_streaming_percent=100,
            fastpath_edge_settle_not_streaming=True,
        ),
        None,
    )

    full = json.loads(canonical_edge_policy_bytes(policy(
        fixture_settings(
            **answer_base,
            fastpath_not_streaming_percent=10,
            fastpath_edge_settle_not_streaming=True,
        ),
        runtime=rt1,
    )))
    if full.get("fastpath_not_streaming_percent") != 10 or full.get("fastpath_edge_settle_not_streaming") is not True:
        raise AssertionError("the refusal base body does not carry both not-streaming members")

    def canonical_json(doc: dict[str, object]) -> str:
        return json.dumps(doc, sort_keys=True, separators=(",", ":"))

    def refused(name: str, doc: dict[str, object]) -> None:
        cases.append({
            "name": f"refused:{name}",
            "body": canonical_json(doc),
            "accept": False,
            "freezes": [],
            "answers_not_streaming": False,
        })

    value: object
    for name, value in (
        ("null", None), ("zero", 0), ("negative", -1), ("over_100", 101),
        ("true", True), ("false", False), ("string", "10"), ("float", 10.0), ("array", []), ("object", {}),
    ):
        refused(f"percent:{name}", {**full, "fastpath_not_streaming_percent": value})
    no_settle_mark = {k: v for k, v in full.items() if k != "fastpath_settle_mark_percent"}
    refused("percent:without_settle_mark_percent", no_settle_mark)
    refused("percent:settle_mark_percent_99", {**full, "fastpath_settle_mark_percent": 99})

    for name, value in (
        ("null", None), ("false", False), ("one", 1), ("string", "true"), ("array", []), ("object", {}),
    ):
        refused(f"answer_flag:{name}", {**full, "fastpath_edge_settle_not_streaming": value})
    no_edge_settles = {k: v for k, v in full.items() if k != "fastpath_edge_settles"}
    refused("answer_flag:without_edge_settles", no_edge_settles)
    edge_settles_no_pct = {k: v for k, v in full["fastpath_edge_settles"].items() if k != "answer_percent"}
    refused("answer_flag:without_answer_percent", {**full, "fastpath_edge_settles": edge_settles_no_pct})
    edge_settles_99 = {**full["fastpath_edge_settles"], "answer_percent": 99}
    refused("answer_flag:answer_percent_99", {**full, "fastpath_edge_settles": edge_settles_99})
    return cases


def render_not_streaming() -> str:
    """The cases, with the shares that step 17's hundredth is taken from."""
    shares = [{"id": f"gwa-{n:032x}", "step": STEP_NOT_STREAMING, "share": share(f"gwa-{n:032x}", STEP_NOT_STREAMING)}
              for n in range(250)]
    return json.dumps({
        "generator": GENERATOR,
        "asked": MARKS_ASKED,
        "cases": not_streaming_cases(),
        "shares": shares,
        "steps": {"not_streaming": STEP_NOT_STREAMING},
    }, indent=1, sort_keys=True) + "\n"


def messages_cases() -> list[dict[str, object]]:
    """The fastpath_messages_percent and fastpath_edge_settle_messages
    members' vectors (docs/design/fast-admission-messages.md section 4):
    published bodies across percents, the answer flag, read_only and missing
    ticket authority, then every refused spelling and broken precondition for
    both readers."""
    s1, _ = ticket_key_pair(1, "ticket-key-a")
    rt1 = ticket_runtime(signer=s1)
    cases: list[dict[str, object]] = []

    def add_published(name: str, settings: Settings, runtime: Runtime | None = rt1) -> None:
        body = canonical_edge_policy_bytes(policy(settings, runtime=runtime)).decode("ascii")
        parsed = json.loads(body)
        cases.append({
            "name": name,
            "body": body,
            "accept": True,
            "freezes": [w for w in MARKS_ASKED if settings.fastpath_freezes_messages_of(w)],
            "answers_messages": bool(parsed.get("fastpath_edge_settle_messages", False)),
        })

    dormant = fixture_settings()
    if canonical_edge_policy_bytes(policy(dormant)) != render_body():
        raise AssertionError("the dormant body with messages off is not the golden body")
    add_published("publisher:dormant", dormant, None)

    mark_base: dict[str, object] = dict(
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        fastpath_settle_followups=True,
        fastpath_settle_mark_percent=100,
    )
    for percent in (0, 1, 10, 50, 100):
        cfg = fixture_settings(**mark_base, fastpath_messages_percent=percent)
        add_published(f"publisher:percent:{percent}", cfg, None)

    answer_base: dict[str, object] = dict(
        **mark_base,
        async_settle_enabled=True,
        async_settle_protection=True,
        fastpath_edge_settles=True,
        fastpath_edge_settle_percent=100,
    )
    add_published("publisher:answer_flag:off", fixture_settings(**answer_base), rt1)
    add_published(
        "publisher:answer_flag:on",
        fixture_settings(**answer_base, fastpath_edge_settle_messages=True),
        rt1,
    )
    add_published(
        "publisher:both:100",
        fixture_settings(
            **answer_base,
            fastpath_messages_percent=100,
            fastpath_edge_settle_messages=True,
        ),
        rt1,
    )
    add_published(
        "publisher:with_not_streaming",
        fixture_settings(
            **answer_base,
            fastpath_not_streaming_percent=50,
            fastpath_edge_settle_not_streaming=True,
            fastpath_messages_percent=25,
            fastpath_edge_settle_messages=True,
        ),
        rt1,
    )
    # read_only omits answer_percent from fastpath_edge_settles, so the flag must
    # also be omitted rather than produce an invalid policy.
    add_published(
        "publisher:answer_flag:read_only",
        fixture_settings(
            **answer_base,
            fastpath_messages_percent=100,
            fastpath_edge_settle_messages=True,
            read_only=True,
        ),
        rt1,
    )
    # Missing ticket authority omits fastpath_edge_settles, so the flag is omitted too.
    add_published(
        "publisher:answer_flag:no_authority",
        fixture_settings(
            **answer_base,
            fastpath_messages_percent=100,
            fastpath_edge_settle_messages=True,
        ),
        None,
    )

    full = json.loads(canonical_edge_policy_bytes(policy(
        fixture_settings(
            **answer_base,
            fastpath_messages_percent=10,
            fastpath_edge_settle_messages=True,
        ),
        runtime=rt1,
    )))
    if full.get("fastpath_messages_percent") != 10 or full.get("fastpath_edge_settle_messages") is not True:
        raise AssertionError("the refusal base body does not carry both messages members")

    def canonical_json(doc: dict[str, object]) -> str:
        return json.dumps(doc, sort_keys=True, separators=(",", ":"))

    def refused(name: str, doc: dict[str, object]) -> None:
        cases.append({
            "name": f"refused:{name}",
            "body": canonical_json(doc),
            "accept": False,
            "freezes": [],
            "answers_messages": False,
        })

    value: object
    for name, value in (
        ("null", None), ("zero", 0), ("negative", -1), ("over_100", 101),
        ("true", True), ("false", False), ("string", "10"), ("float", 10.0), ("array", []), ("object", {}),
    ):
        refused(f"percent:{name}", {**full, "fastpath_messages_percent": value})
    no_settle_mark = {k: v for k, v in full.items() if k != "fastpath_settle_mark_percent"}
    refused("percent:without_settle_mark_percent", no_settle_mark)
    refused("percent:settle_mark_percent_99", {**full, "fastpath_settle_mark_percent": 99})

    for name, value in (
        ("null", None), ("false", False), ("one", 1), ("string", "true"), ("array", []), ("object", {}),
    ):
        refused(f"answer_flag:{name}", {**full, "fastpath_edge_settle_messages": value})
    no_edge_settles = {k: v for k, v in full.items() if k != "fastpath_edge_settles"}
    refused("answer_flag:without_edge_settles", no_edge_settles)
    edge_settles_no_pct = {k: v for k, v in full["fastpath_edge_settles"].items() if k != "answer_percent"}
    refused("answer_flag:without_answer_percent", {**full, "fastpath_edge_settles": edge_settles_no_pct})
    edge_settles_99 = {**full["fastpath_edge_settles"], "answer_percent": 99}
    refused("answer_flag:answer_percent_99", {**full, "fastpath_edge_settles": edge_settles_99})
    return cases


def render_messages() -> str:
    """The cases, with the shares that step 15's hundredth is taken from."""
    shares = [{"id": f"gwa-{n:032x}", "step": STEP_MESSAGES, "share": share(f"gwa-{n:032x}", STEP_MESSAGES)}
              for n in range(250)]
    return json.dumps({
        "generator": GENERATOR,
        "asked": MARKS_ASKED,
        "cases": messages_cases(),
        "shares": shares,
        "steps": {"messages": STEP_MESSAGES},
    }, indent=1, sort_keys=True) + "\n"


def render_hosted() -> str:
    cases = []
    for edge in ("off", "shadow", "on"):
        for decide in (False, True):
            settings = fixture_settings().model_copy(update={
                "fastpath_edge_hosted_decide": edge, "async_settle_decide_route": decide})
            body = canonical_edge_policy_bytes(policy(settings)).decode("ascii")
            if edge == "off" and body != render_body().decode("ascii"):
                raise AssertionError("the dormant policy changed")
            cases.append({"name": f"publisher:{edge}:{decide}", "body": body, "accept": True,
                          "mode": edge, "python_decide": decide,
                          "hosted": edge == "on", "decide": edge != "off" and decide})
    enabled = cases[-1]["body"]
    for member in ("fastpath_edge_hosted_decide", "decide_route"):
        for name, spelling in STREAMS_REFUSED:
            cases.append({"name": f"refused:{member}:{name}", "accept": False,
                          "body": enabled.replace(f'"{member}":true', f'"{member}":{spelling}')})
    return json.dumps({"generator": GENERATOR, "cases": cases}, indent=1, sort_keys=True) + "\n"


def render_image_input() -> str:
    """async_settle.image_input, true only, as async_settle_image_input has it."""
    off, on = (canonical_edge_policy_bytes(policy(fixture_settings(async_settle_image_input=value))).decode("ascii")
               for value in (False, True))
    if off != render_body().decode("ascii") or on.count('"image_input":true') != 1:
        raise AssertionError("the policy without the setting changed, or the one with it does not say so once")
    cases = [{"name": f"publisher:{name}", "body": body, "accept": True, "image_input": name == "on"}
             for name, body in (("off", off), ("on", on))]
    cases += [{"name": f"refused:{name}", "body": on.replace('"image_input":true', f'"image_input":{spelling}'),
               "accept": False, "image_input": False} for name, spelling in STREAMS_REFUSED]
    return json.dumps({"generator": GENERATOR, "cases": cases}, indent=1, sort_keys=True) + "\n"


# Async admission per workspace (docs/design/fast-admission-e2-g15-async.md
# sections 4.1 and 4.5): the settings Python's admission reads, the fast-path
# set among them. Two fast-path workspaces, one async-only workspace, one in
# neither.
ADMISSION_FASTPATH = "ws-synthetic-pilot-1,ws-synthetic-pilot-2"
ADMISSION_PROBES = ("ws-synthetic-async-a", "ws-synthetic-neither", "ws-synthetic-pilot-1", "ws-synthetic-pilot-2")
ADMISSION_PILOTS = ("", "ws-synthetic-async-a", "ws-synthetic-async-a,ws-synthetic-pilot-1",
                    "ws-synthetic-pilot-1,ws-synthetic-pilot-2")
ADMISSION_OVERLAPS = ("", "ws-synthetic-pilot-1")
# All mode's reserved lists (docs/design/fast-admission-widening.md section
# 9.1): with a named async pilot set, none or one workspace outside it; with
# the pilot set empty, also a list of two, given unsorted.
ADMISSION_RESERVED = ("", "ws-synthetic-neither")
ADMISSION_RESERVED_NO_PILOTS = (*ADMISSION_RESERVED, "ws-synthetic-pilot-2,ws-synthetic-neither")
# The deployed shape (section 9.1, "The deployed pins"): the pilot set empty,
# a reserved list, and a workspace on the fast path's exclude list, which
# async admission then covers like any other.
ADMISSION_EXCLUDE_NO_PILOTS = "ws-synthetic-async-a"
# The members' spellings the publisher never writes, each refused by both
# readers, spliced into the async_settle object of the all-workspaces body
# (admission on, no pilot set, no fast-path set), and one into the
# admission-off body.
ADMISSION_REFUSED = (
    ("excluded_null", '"admission_excluded_workspaces":null'),
    ("excluded_empty", '"admission_excluded_workspaces":[]'),
    ("excluded_unsorted", '"admission_excluded_workspaces":["ws-synthetic-pilot-2","ws-synthetic-pilot-1"]'),
    ("excluded_duplicate", '"admission_excluded_workspaces":["ws-synthetic-pilot-1","ws-synthetic-pilot-1"]'),
    ("excluded_outside_admission_workspaces",
     '"admission_excluded_workspaces":["ws-synthetic-pilot-1"],"admission_workspaces":["ws-synthetic-async-a"]'),
)
ADMISSION_OFF_REFUSED = ("excluded_admission_off", '"admission_excluded_workspaces":["ws-synthetic-pilot-1"]')


def admission_settings(admission: bool, pilots: str, overlap: str, fastpath: str,
                       exclude: str | None = None, reserved: str = "", leased: bool = False) -> Settings:
    """The admission settings; with ``exclude`` set, all mode (the explicit
    fast-path set then empty, and the typed Spanner store it requires), and
    ``reserved`` its reserved list; ``leased`` the edge's leased-answer
    switch (fastpath_edge_async_leased)."""
    pilot_all = {} if exclude is None else dict(
        fastpath_pilot_all=True, fastpath_pilot_exclude=exclude, storage_backend="spanner-clickhouse",
        async_settle_fastpath_reserved_workspaces=reserved)
    return fixture_settings(
        async_settle_enabled=admission, async_settle_protection=admission,
        async_settle_pilot_workspaces=pilots, async_settle_fastpath_overlap_workspaces=overlap,
        fastpath_pilot_workspaces=fastpath, fastpath_edge_async_leased=leased, **pilot_all,
    )


def admission_case(name: str, settings_record: dict[str, object], settings: Settings) -> dict[str, object]:
    """One publisher case: the body, Python's admission answer per probe
    (async_settle_admission_enabled and async_settle_pilot_allows), and,
    with the leased-answer switch on, Python's answer per probe for a
    request the pilot leased (async_settle_admits_request with leased=True,
    which snapshot_projection reads): whether its answer carries a ticket.
    With the switch off the policy does not say, and admits_leased is null."""
    on = settings.async_settle_admission_enabled
    leased = settings.fastpath_edge_async_leased
    return {
        "name": name + (":leased" if leased else ""),
        "settings": {**settings_record, "leased": leased},
        "body": canonical_edge_policy_bytes(policy(settings)).decode("ascii"),
        "accept": True,
        "admits": {ws: on and settings.async_settle_pilot_allows(ws) for ws in ADMISSION_PROBES},
        "admits_leased": ({ws: on and settings.async_settle_admits_request(ws, leased=True)
                           for ws in ADMISSION_PROBES} if leased else None),
    }


# The leased-answer members' spellings the publisher never writes
# (docs/design/fast-admission-e2-g15-async.md, "Leased answers"), each
# refused by both readers for that member: changes to the async_settle
# object of the body with admission and the switch on and one overlap
# workspace (ws-synthetic-pilot-1, the fast-path set empty), re-encoded
# canonically so neither reader refuses the body for its encoding.
LEASED_REFUSED: dict[str, dict[str, object]] = {
    "leased_false": {"edge_leased": False},
    "leased_null": {"edge_leased": None},
    "leased_integer": {"edge_leased": 1},
    "leased_string": {"edge_leased": "true"},
    "leased_admission_off": {"admission_enabled": False, "overlap_workspaces": None},
    "overlap_without_leased": {"edge_leased": None},
    "overlap_null": {"overlap_workspaces": None},
    "overlap_empty": {"overlap_workspaces": []},
    "overlap_unsorted": {"overlap_workspaces": ["ws-synthetic-pilot-2", "ws-synthetic-pilot-1"]},
    "overlap_duplicate": {"overlap_workspaces": ["ws-synthetic-pilot-1", "ws-synthetic-pilot-1"]},
    "overlap_thirty_three": {"overlap_workspaces": [f"ws-synthetic-{i:02}" for i in range(33)]},
    "overlap_bad_id": {"overlap_workspaces": ["ws synthetic"]},
    "overlap_string": {"overlap_workspaces": "ws-synthetic-pilot-1"},
    "overlap_outside_admission_workspaces": {"admission_workspaces": ["ws-synthetic-async-a"]},
    "overlap_excluded": {"admission_excluded_workspaces": ["ws-synthetic-pilot-1"]},
}
# The member each refusal is about: both readers' errors name it.
LEASED_REFUSED_MEMBER = {name: "edge_leased" if name.startswith("leased_") else "overlap_workspaces"
                         for name in LEASED_REFUSED}


def leased_refused_cases() -> list[dict[str, object]]:
    base = json.loads(canonical_edge_policy_bytes(policy(admission_settings(
        True, "", "ws-synthetic-pilot-1", "", leased=True))))
    if base["async_settle"].get("overlap_workspaces") != ["ws-synthetic-pilot-1"]:
        raise AssertionError("the leased refusals' base body does not carry its overlap workspace")
    cases: list[dict[str, object]] = []
    for name, changes in LEASED_REFUSED.items():
        async_settle = dict(base["async_settle"])
        for member, value in changes.items():
            # None removes a member the change leaves out; a null spelling is
            # written as the value None under a member that stays.
            if value is None and not name.endswith("_null"):
                async_settle.pop(member, None)
            else:
                async_settle[member] = value
        body = json.dumps({**base, "async_settle": async_settle}, sort_keys=True, separators=(",", ":"))
        cases.append({"name": f"refused:{name}", "settings": None, "body": body, "accept": False,
                      "admits": None, "admits_leased": None, "refused_member": LEASED_REFUSED_MEMBER[name]})
    return cases


def all_mode_exclude(pilots: str, overlap: str) -> str:
    """The exclude list all mode's settings require for these lists: every
    async pilot workspace the overlap list does not name."""
    return ",".join(sorted({ws for ws in pilots.split(",") if ws} - {ws for ws in overlap.split(",") if ws}))


def admission_all_mode_combinations() -> list[tuple[bool, str, str, str, str]]:
    """(admission, pilots, overlap, exclude, reserved) for the all-mode rows:
    every combination with the exclude list the settings require, the empty
    async pilot set with admission on among them (section 9.1: every
    workspace admitted but the reserved list); then the empty pilot set
    beside a reserved list and an exclude list the settings do not require,
    which is the deployed shape."""
    required = [(admission, pilots, overlap, all_mode_exclude(pilots, overlap), reserved)
                for admission in (False, True) for pilots in ADMISSION_PILOTS for overlap in ADMISSION_OVERLAPS
                for reserved in (ADMISSION_RESERVED if pilots else ADMISSION_RESERVED_NO_PILOTS)]
    deployed = [(admission, "", overlap, ADMISSION_EXCLUDE_NO_PILOTS, ADMISSION_RESERVED[1])
                for admission in (False, True) for overlap in ADMISSION_OVERLAPS]
    return required + deployed


def _spliced(settings: Settings, members: str) -> str:
    body = canonical_edge_policy_bytes(policy(settings)).decode("ascii")
    anchor = f'"async_settle":{{"admission_enabled":{str(settings.async_settle_admission_enabled).lower()},'
    if body.count(anchor) != 1 or "admission_workspaces" in body or "admission_excluded" in body:
        raise AssertionError("the splice's base body has a member already")
    return body.replace(anchor, anchor + members + ",")


def admission_cases() -> list[dict[str, object]]:
    """The admission members' vectors: the publisher's body for every
    combination of admission, the async pilot set, the overlap list and the
    fast-path set, each with Python's own admission answer per probe
    workspace (async_settle_admission_enabled and async_settle_pilot_allows,
    which snapshot_projection and the settlement handler read); then the
    members spelled every way the publisher never writes, refused."""
    cases: list[dict[str, object]] = []
    # Each combination twice: with the edge's leased-answer switch off (the
    # body as before the switch existed) and on (edge_leased and
    # overlap_workspaces, with admission on).
    for admission in (False, True):
        for pilots in ADMISSION_PILOTS:
            for overlap in ADMISSION_OVERLAPS:
                for fastpath in ("", ADMISSION_FASTPATH):
                    for leased in (False, True):
                        cases.append(admission_case(
                            f"publisher:admission={str(admission).lower()}:pilots={pilots or '-'}"
                            f":overlap={overlap or '-'}:fastpath={'set' if fastpath else '-'}",
                            {"admission": admission, "pilots": pilots, "overlap": overlap, "fastpath": fastpath},
                            admission_settings(admission, pilots, overlap, fastpath, leased=leased)))
    # All mode: ws-synthetic-neither stands for a workspace the enabler turns
    # on (covered, on no list). A named async pilot set leaves it out; an
    # empty one admits it unless the reserved list names it, and admits a
    # workspace on the exclude list too. With the leased-answer switch on, a
    # leased request of an admitted workspace is ticketed only on the
    # overlap list (widening section 9.1).
    for admission, pilots, overlap, exclude, reserved in admission_all_mode_combinations():
        for leased in (False, True):
            cases.append(admission_case(
                f"publisher:all:admission={str(admission).lower()}:pilots={pilots or '-'}"
                f":overlap={overlap or '-'}:exclude={exclude or '-'}:reserved={reserved or '-'}",
                {"admission": admission, "pilots": pilots, "overlap": overlap, "fastpath": "",
                 "exclude": exclude, "reserved": reserved},
                admission_settings(admission, pilots, overlap, "", exclude, reserved, leased=leased)))
    on = admission_settings(True, "", "", "")
    for name, members in ADMISSION_REFUSED:
        cases.append({"name": f"refused:{name}", "settings": None, "body": _spliced(on, members),
                      "accept": False, "admits": None, "admits_leased": None, "refused_member": None})
    name, members = ADMISSION_OFF_REFUSED
    cases.append({"name": f"refused:{name}", "settings": None,
                  "body": _spliced(admission_settings(False, "", "", ""), members), "accept": False, "admits": None,
                  "admits_leased": None, "refused_member": None})
    return cases + leased_refused_cases()


def ticket_cases() -> list[dict[str, object]]:
    """Optional ticket members, with the settings' own answer per workspace."""
    cases: list[dict[str, object]] = []
    probes = ["ws_test_1", "ws_test_2", "ws_test_3"]
    for admission in (False, True):
        for switch in ("", "*", "ws_test_2,ws_test_1", ",".join(f"ws_test_{i:02}" for i in range(32))):
            for pilots, excluded in (("", ""), ("ws_test_1", ""), ("", "ws_test_1")):
                cfg = fixture_settings(
                    async_settle_enabled=admission, async_settle_protection=admission,
                    fastpath_pilot_workspaces=excluded, async_settle_pilot_workspaces=pilots,
                    fastpath_edge_async_ticket_workspaces=switch,
                )
                cases.append({
                    "name": f"publisher:{admission}:{switch}:{pilots}:{excluded}",
                    "body": canonical_edge_policy_bytes(policy(cfg)).decode(), "accept": True,
                    "tickets": {ws: cfg.fastpath_edge_async_ticket_allows(ws) for ws in probes},
                })
    base = json.loads(canonical_edge_policy_bytes(policy(fixture_settings(
        async_settle_enabled=True, async_settle_protection=True, fastpath_pilot_workspaces="",
    ))))
    refused: dict[str, dict[str, object]] = {
        "false": {"edge_tickets": False}, "null": {"edge_tickets": None},
        "integer": {"edge_tickets": 1}, "string": {"edge_tickets": "true"},
        "admission_off": {"edge_tickets": True, "admission_enabled": False},
        "without_tickets": {"edge_ticket_workspaces": ["ws_test_1"]},
    }
    for name, value in {
        "null": None, "empty": [], "unsorted": ["ws_test_2", "ws_test_1"],
        "duplicate": ["ws_test_1", "ws_test_1"],
        "thirty_three": [f"ws_test_{i:02}" for i in range(33)],
        "bad_id": ["ws test"], "long_id": ["w" * 65], "empty_id": [""],
        "wrong_type": [1], "string": "ws_test_1",
    }.items():
        refused[f"workspaces_{name}"] = {"edge_tickets": True, "edge_ticket_workspaces": value}
    for name, members in refused.items():
        body = {**base, "async_settle": {**base["async_settle"], **members}}
        cases.append({"name": f"refused:{name}", "body": json.dumps(body, sort_keys=True, separators=(",", ":")),
                      "accept": False, "tickets": None})
    return cases


def render_tickets() -> str:
    return json.dumps({"generator": GENERATOR, "cases": ticket_cases()}, indent=1, sort_keys=True) + "\n"


def render_admission() -> str:
    return json.dumps({"generator": GENERATOR, "probes": list(ADMISSION_PROBES), "cases": admission_cases()},
                      indent=1, sort_keys=True) + "\n"


# All mode's exclude list: two synthetic workspaces, so the Go reader is
# exercised on a list of more than one.
ALL_EXCLUDE = ("ws-synthetic-excluded-a", "ws-synthetic-excluded-b")


def all_mode_settings() -> Settings:
    """The golden settings in all mode: fastpath_pilot_all on, the exclude
    list (given unsorted, as an operator may write it), the explicit list
    emptied and the typed Spanner store, as the settings require."""
    return fixture_settings(fastpath_pilot_workspaces="", fastpath_pilot_all=True,
                            fastpath_pilot_exclude=",".join(reversed(ALL_EXCLUDE)),
                            storage_backend="spanner-clickhouse")


def all_policy() -> EdgePolicyV1:
    """The publisher's policy from the all-mode settings; every other field
    the golden body's."""
    return policy(all_mode_settings())


def render_all_body() -> bytes:
    return canonical_edge_policy_bytes(all_policy())


def render_all_manifest() -> str:
    return _manifest(render_all_body())


def render_manifest() -> str:
    return _manifest(render_body())


def _manifest(body: bytes) -> str:
    manifest = {
        "generator": GENERATOR,
        "test_key": True,
        "kid": TEST_KEY.kid,
        "purpose": TEST_KEY.purpose,
        "iss": TEST_KEY.iss,
        "aud": TEST_KEY.aud,
        "public_key_b64url": TEST_KEY.public_key_b64url,
        "jws": golden_signer().sign(body),
    }
    return json.dumps(manifest, indent=1, sort_keys=True) + "\n"


if __name__ == "__main__":
    OUTPUT_HOSTED.write_text(render_hosted())
    OUTPUT_IMAGE_INPUT.write_text(render_image_input())
    OUTPUT_BODY.write_bytes(render_body())
    OUTPUT_MANIFEST.write_text(render_manifest())
    OUTPUT_STREAMS.write_text(render_streams())
    OUTPUT_ADMISSION.write_text(render_admission())
    OUTPUT_TICKETS.write_text(render_tickets())
    OUTPUT_ALL_BODY.write_bytes(render_all_body())
    OUTPUT_ALL_MANIFEST.write_text(render_all_manifest())
    OUTPUT_STREAM_CEILING.write_text(render_stream_ceiling())
    OUTPUT_STRICT_STREAMS.write_text(render_strict_streams())
    OUTPUT_SETTLE_MARKS.write_text(render_settle_marks())
    OUTPUT_HEARTBEAT_MARKS.write_text(render_heartbeat_marks())
    OUTPUT_SETTLES.write_text(render_settles())
    OUTPUT_HEARTBEATS.write_text(render_heartbeats())
    OUTPUT_NOT_STREAMING.write_text(render_not_streaming())
    OUTPUT_MESSAGES.write_text(render_messages())
    print(f"wrote {OUTPUT_BODY.relative_to(ROOT)}, {OUTPUT_MANIFEST.relative_to(ROOT)}, "
          f"{OUTPUT_STREAMS.relative_to(ROOT)}, {OUTPUT_ADMISSION.relative_to(ROOT)}, "
          f"{OUTPUT_ALL_BODY.relative_to(ROOT)}, {OUTPUT_ALL_MANIFEST.relative_to(ROOT)}, "
          f"{OUTPUT_STREAM_CEILING.relative_to(ROOT)}, {OUTPUT_STRICT_STREAMS.relative_to(ROOT)}, "
          f"{OUTPUT_TICKETS.relative_to(ROOT)}, "
          f"{OUTPUT_SETTLE_MARKS.relative_to(ROOT)}, {OUTPUT_HEARTBEAT_MARKS.relative_to(ROOT)}, "
          f"{OUTPUT_SETTLES.relative_to(ROOT)}, {OUTPUT_HEARTBEATS.relative_to(ROOT)}, "
          f"{OUTPUT_NOT_STREAMING.relative_to(ROOT)} "
          f"and {OUTPUT_MESSAGES.relative_to(ROOT)}")
