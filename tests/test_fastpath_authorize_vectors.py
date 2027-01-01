"""The authorize golden vectors are what the Python app answers now
(docs/design/fast-admission-e2-decide.md §10.1, §10.2).

fastpath/testdata/authorize_cases_v1.json maps authorize requests, each in
its own world, to Go's answer (Python's exact bytes and rows), Python's 503,
or a pass with its §3 reason and what Python answered;
authorize_fingerprint_v1.json maps requests to the fingerprint and scope
Python wrote, or to Python's refusal; authorize_async_cases_v1.json holds authorizes sent
with X-TR-Settlement-Mode, each naming the shape of the async members
Python answered (the G15 design's §2.2). The generator sends every request
through the ASGI app in its own process (it installs the snapshot fixture
catalog and pins clocks), so this test runs it in a subprocess and compares
the files; the rest checks that each answer is consistent with itself, which
is what the Go edge will have to reproduce.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import TypeAdapter

from scripts.fastpath import vector_files
from trusted_router.catalog_data import MONITOR_MODEL_ID
from trusted_router.catalog_registry import MODELS
from trusted_router.gateway_boot import BOOT_AUTH_DOMAIN
from trusted_router.receipt_keys import b64url_encode
from trusted_router.stage_d import (
    ESTIMATED_USAGE_SNAPSHOT_MODELS,
    LEASED_SNAPSHOT_REASONS,
    MESSAGES_SNAPSHOT_REASON,
)

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "fastpath" / "testdata" / "authorize_cases_v1.json"
FINGERPRINTS = ROOT / "fastpath" / "testdata" / "authorize_fingerprint_v1.json"
ASYNC_CASES = ROOT / "fastpath" / "testdata" / "authorize_async_cases_v1.json"
SNAPSHOT = ROOT / "fastpath" / "testdata" / "routing_snapshot_v3.body.json"
GENERATOR = ROOT / "scripts" / "fastpath" / "authorize_vectors.py"
CONTRACT = ROOT / "docs" / "design" / "fast-admission-e2-decide.md"

# §3's pass reasons that have a Python counterpart: each needs a case
# recording what Python answers. The rest of §3 is the edge's own state
# (cache.*, decide.off, inflight.key, budget.spent, clock.window,
# policy.lookup_hash_mismatch, policy.regions_mismatch).
STREAM_PASSES = {
    "stream.stage_d:stage_d_disabled", "stream.stage_d:workspace_not_pilot", "stream.stage_d:heartbeats_disabled",
    "stream.stage_d:heartbeat_undeclared", "stream.stage_d:route", "stream.stage_d:settlement_backend",
    "stream.undeclared", "stream.hold",
}
SECTION_3 = {
    "body.content_type", "body.unparseable", "body.duplicate_key", "body.float", "body.lax_type",
    "body.strip_ambiguous", "body.dict_key_strip", "body.refused", "body.api_key_hash", "body.stream",
    "body.service_tier", "body.priced_extra", "body.canonical_model",
    "body.custom_model", "body.internal_model", "body.tags", "body.referer", "body.evaluator_input",
    "header.idempotency_key", "header.settlement_async", "header.video_providers",
    "key.missing", "key.disabled", "key.expired", "key.scope", "key.federated", "key.app", "key.key_cap",
    "key.key_window", "key.key_window_alert", "key.budget_strict",
    "workspace.missing", "workspace.paused", "workspace.in_debt", "workspace.tier", "workspace.federated",
    "workspace.deleted", "workspace.broadcast", "tags.merged_invalid",
    "policy.pilot_off", "policy.not_pilot_workspace", "policy.pilot_region", "policy.records_not_durable",
    "policy.async_settle_shadow", "policy.monitor_key", "policy.digest_not_accepted",
    "evaluate.refused", "candidates.byok", "candidates.estimated_usage", "candidates.private_proxy",
    # A provider.max_price spelling the evaluator does not read
    # (fastpath/internal/routingsnapshot/max_price.go).
    "evaluate.max_price.not_object", "evaluate.max_price.option", "evaluate.max_price.type",
    "evaluate.max_price.negative", "evaluate.max_price.exponent", "evaluate.max_price.digits",
    "owner.off", "owner.busy", "owner.invalid", "owner.failed", "owner.unreachable",
    "insert.scope_taken", "insert.failed",
    # An estimate past int64 (the fake store keeps it, where a real Spanner
    # INT64 column refuses the commit), and the boot E1 or decision 8 refuses.
    "evaluate.estimate_overflow", "boot.signature", "boot.unverified", "boot.missing",
    # The stream gates, named only when the edge policy carries
    # fastpath_edge_streams (docs/design/fast-admission-streams.md section
    # 5.1): Python's own pilot reasons for a stream it does not lease.
    *STREAM_PASSES,
}
# The reasons Python's own pilot shares (pilot_reason, the boot, the owner's
# non-admit answers): Python never leases a request tripping one. A stream
# the edge passes as body.stream (the policy carrying no
# fastpath_edge_streams) Python's pilot may lease, its streams switch on.
PYTHON_PASSES = {
    "policy.pilot_off", "policy.not_pilot_workspace", "policy.pilot_region", "policy.records_not_durable",
    "policy.digest_not_accepted", "candidates.byok", "key.key_cap", "key.key_window",
    "key.key_window_alert", "key.budget_strict", "owner.busy", "owner.off", "owner.invalid", "owner.failed", "owner.unreachable",
    "insert.failed", "boot.signature", "boot.unverified", "boot.missing", *STREAM_PASSES,
    # The edge's reasons pilot_reason matches from widening PR 5
    # (docs/design/fast-admission-widening.md section 4(c)).
    "key.federated", "workspace.federated", "policy.async_settle_shadow", "policy.monitor_key",
}
# §10.2: Go passes a body carrying any of these.
PASS_REQUIRED = {
    "float_present", "lax_coercion", "duplicate_key", "strip_ambiguous", "dict_key_strip", "non_ascii_tag",
    "referer_not_strict", "canonical_model_rewrite", "native_batch_key", "partner_key",
    "idempotency_key_too_long", "idempotency_header_repeated", "idempotency_header_non_ascii",
    "content_type", "deep_nesting", "int_over_4000_digits", "bom", "lone_surrogate", "estimate_overflow",
}
DESCRIPTIVE = {
    "null_extra", "null_nested", "app_categories_empty", "input_modalities", "extras", "nested_provider",
    "nested_trace", "nested_metadata", "unicode_extra", "int_near_2_63", "int_beyond_2_63", "attribution",
    "tags", "tags_empty", "whitespace", "models_list", "allow_fallbacks_spelling", "idempotency_header",
    "idempotency_body", "invocation_nonce", "defaults",
    # A float that is a provider.max_price limit Go reads from its literal.
    "max_price_float",
}
TIMING = ["total_ms", "spanner_rpcs", "key_lookup_ms", "routing_ms", "store_ms", "post_commit_ms"]


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _cases(outcome: str | None = None) -> list[dict[str, Any]]:
    return [case for case in _load(CASES)["cases"] if outcome is None or case["expect"]["outcome"] == outcome]


def _written(out: Path, committed: Path, *args: str) -> bytes:
    """What the generator writes below `out` in the place of `committed`, and
    it writes nothing else there."""
    result = subprocess.run(  # noqa: S603 - fixed repository generator, no shell or caller input
        [sys.executable, str(GENERATOR), "--out", str(out), *args],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, cwd=ROOT,
        capture_output=True, text=True, timeout=900, check=False,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    fresh = out / committed.relative_to(ROOT)
    assert [path for path in out.rglob("*") if path.is_file()] == [fresh]
    return fresh.read_bytes()


def _stale(committed: Path) -> str:
    return (f"{committed.relative_to(ROOT)} is stale: run "
            "`uv run python scripts/fastpath/authorize_vectors.py` and check the Go edge against it")


@pytest.mark.parametrize("part", [1, 2, 3])
def test_the_vectors_are_what_the_app_answers_now(tmp_path: Path, part: int) -> None:
    """Each part asks the app every third case, and compares the file with
    the other cases taken out: its head, its layout and those cases."""
    # One case a line (the generator's _lines): the head, a line that opens the list, the cases, the end.
    lines = CASES.read_bytes().decode().split("\n")
    before, rows, after = lines[:2], lines[2:-2], lines[-2:]
    assert len(rows) == len(_cases()) and all(row.endswith("},") for row in rows[:-1])
    own = [row.removesuffix(",") for row in rows[part - 1::3]]
    expected = "\n".join([*before, ",\n".join(own), *after])
    assert _written(tmp_path, CASES, "cases", "--part", f"{part}/3") == expected.encode(), _stale(CASES)


def test_the_fingerprints_are_what_the_app_answers_now(tmp_path: Path) -> None:
    assert _written(tmp_path, FINGERPRINTS, "fingerprints") == FINGERPRINTS.read_bytes(), _stale(FINGERPRINTS)


def test_the_generator_writes_all_its_files_or_the_ones_named(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # As it is run for new files, but without the renders, which take minutes.
    renders = {"a": (Path("x/a.json"), lambda: "a é\n"),
               "b": (Path("b.json"), lambda part=1, parts=1: f"{part} of {parts}")}

    def written(directory: Path) -> dict[str, bytes]:
        return {path.relative_to(directory).as_posix(): path.read_bytes()
                for path in directory.rglob("*") if path.is_file()}

    root, out = tmp_path / "root", tmp_path / "out"
    vector_files.write([], renders, root)
    assert written(root) == {"x/a.json": "a é\n".encode(), "b.json": b"1 of 1"}
    vector_files.write(["--out", str(out), "b", "--part", "2/3"], renders, root)
    assert written(out) == {"b.json": b"2 of 3"}
    capsys.readouterr()
    vector_files.write(["--print", "a"], renders, tmp_path / "none")
    assert capsys.readouterr().out == "a é\n" and not (tmp_path / "none").exists()
    linked = tmp_path / "linked"  # Leads to the repository's file by another way.
    linked.symlink_to(tmp_path / "none", target_is_directory=True)
    for refused in (["c"], ["--part", "1/2"], ["a", "b", "--part", "1/2"], ["b", "--print", "--part", "0/3"],
                    ["b", "--print", "--part", "4/3"], ["b", "--part", "2/3"],
                    ["b", "--part", "2/3", "--out", str(tmp_path / "x/../none")],
                    ["b", "--part", "2/3", "--out", str(linked)]):
        with pytest.raises(SystemExit):
            vector_files.write(refused, renders, tmp_path / "none")
    assert not (tmp_path / "none").exists()
    # A part does not get into a file of the repository by another name.
    other, elsewhere = tmp_path / "other", tmp_path / "ROOT"
    other.mkdir()
    if elsewhere.exists():  # A disk to which it is the same directory.
        with pytest.raises(SystemExit):
            vector_files.write(["b", "--part", "2/3", "--out", str(elsewhere)], renders, root)
    for name, link in (("b.json", "symlink_to"), ("b.json", "hardlink_to"), ("b.json.tmp", "hardlink_to")):
        getattr(other / name, link)(root / "x/a.json")
        vector_files.write(["b", "--part", "2/3", "--out", str(other)], renders, root)
        assert (other / "b.json").read_bytes() == b"2 of 3" and not (other / "b.json").is_symlink()
        (other / "b.json").unlink()
    (other / "x").symlink_to(root / "x", target_is_directory=True)
    with pytest.raises(SystemExit):
        vector_files.write(["a", "--part", "2/3", "--out", str(other)], renders, root)
    (other / "x").unlink()
    assert written(other) == {"b.json.tmp": "a é\n".encode()}  # The one it did not make.
    assert written(root) == {"x/a.json": "a é\n".encode(), "b.json": b"1 of 1"}


def test_retired_creator_vectors_always_pass_to_python_for_rejection() -> None:
    cases = [case for case in _cases() if ":retired:" in case["name"]
             or case["expect"].get("reason") == "body.custom_model"]
    assert len(cases) == 13
    for case in cases:
        expect = case["expect"]
        assert expect["outcome"] == "pass", case["name"]
        assert expect["python"]["status"] == 410, case["name"]
        assert expect["python"]["type"] == "model_not_supported", case["name"]


def test_the_header_carries_pythons_internal_and_estimated_usage_models() -> None:
    """Decisions 7 and 19: Go holds its hardcoded sets equal to these, so a
    catalog that gains an internal_only model, or a changed estimated-usage
    set, must change the file first."""
    vectors = _load(CASES)
    internal = sorted({MONITOR_MODEL_ID, *(model.id for model in MODELS.values() if model.internal_only)})
    assert vectors["internal_models"] == internal
    assert vectors["estimated_usage_models"] == sorted(ESTIMATED_USAGE_SNAPSHOT_MODELS) == [
        "abliterate/abliterate-0.3-balanced", "abliterate/abliterate-0.3-clever", "abliterate/abliterate-0.3-fast",
    ]
    covered = {json.loads(case["request"]["body"])["model"] for case in _cases("pass")
               if case["expect"]["reason"] == "candidates.estimated_usage"}
    assert covered == set(ESTIMATED_USAGE_SNAPSHOT_MODELS)


def test_the_cases_name_their_snapshot_and_policy() -> None:
    vectors = _load(CASES)
    assert vectors["snapshot_sha256"] == hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
    policy = vectors["policy"]
    assert (policy["v"], policy["kind"], policy["plane"]) == (1, "tr-edge-policy", vectors["plane"])
    assert policy["not_after"] - policy["issued_at"] == 60 and policy["refresh_at"] - policy["issued_at"] == 15
    assert policy["internal_models"] == vectors["internal_models"]
    names = [case["name"] for case in vectors["cases"]]
    assert names == sorted(names) and len(set(names)) == len(names)
    # The optional members the header's body predates, which a case's
    # policy adds as the publisher would: the edge's streams
    # (docs/design/fast-admission-streams.md section 5.4) with the
    # async-settle object whose typed_records is Stage D's settlement backend.
    # A stream's ceiling beside its hold (section 12.4, PR 4) is the third,
    # whether a strict key with no limit may stream on a lease
    # (docs/design/fast-admission-e2-strict-keys.md section 10) the fourth, and
    # whose settles are marked (docs/design/fast-admission-terminals.md section
    # 4.1) the last.
    optional = {"fastpath_edge_streams", "async_settle", "fastpath_stream_ceiling", "fastpath_strict_streams",
                "fastpath_settle_mark_workspaces", "fastpath_settle_mark_percent",
                "fastpath_heartbeat_mark_workspaces", "fastpath_heartbeat_mark_percent",
                "fastpath_not_streaming_percent", "fastpath_messages_percent"}
    for case in vectors["cases"]:
        assert set(case["policy_patch"]) <= set(policy) | optional, case["name"]
        assert case["policy_patch"].get("fastpath_edge_streams", True) is True, case["name"]
        assert case["policy_patch"].get("fastpath_stream_ceiling", True) is True, case["name"]
        assert case["policy_patch"].get("fastpath_strict_streams", True) is True, case["name"]
        effective = {**policy, **case["policy_patch"]}
        assert effective["issued_at"] * 1_000_000 < case["at_us"] < effective["not_after"] * 1_000_000, case["name"]
        assert case["labels"] == sorted(case["labels"]), case["name"]


def _instant(us: int) -> str:
    return dt.datetime.fromtimestamp(us / 1_000_000, dt.UTC).isoformat().replace("+00:00", "Z")


def _end_of_life(text: str) -> str:
    """§5: the owner's end of life truncated to microseconds, with its own
    offset (+00:00 as Z), no fraction when the microseconds are 0."""
    parsed = dt.datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", text).replace("Z", "+00:00"))
    return parsed.isoformat().replace("+00:00", "Z")


def test_every_answer_agrees_with_its_rows_and_inputs() -> None:
    answers = _cases("answer")
    assert len(answers) > 150
    token = ["x-trustedrouter-internal-token", _load(CASES)["internal_token"]]
    for case in answers:
        name, expect, ids = case["name"], case["expect"], case["ids"]
        data = json.loads(expect["response"])["data"]
        authorization, reservation = expect["authorization_row"], expect["reservation_row"]
        payload = json.loads(authorization["payload"])
        # The payload is json_body's: sorted keys, compact, ASCII.
        assert authorization["payload"] == json.dumps(payload, sort_keys=True, separators=(",", ":")), name
        # The ids are the case's.
        assert data["authorization_id"] == payload["id"] == authorization["authorization_id"] == ids["authorization_id"]
        assert expect["generation_id"] == data["generation_id"] == "gen-" + uuid.uuid5(
            uuid.NAMESPACE_URL, f"trustedrouter:{ids['authorization_id']}").hex, name
        assert (reservation["reservation_id"] == authorization["reservation_id"] == payload["credit_reservation_id"]
                == data["credit_reservation_id"] == ids["reservation_id"]), name
        assert reservation["authorization_id"] == ids["authorization_id"], name
        # One clock reading: the instant prices, stamps and expires the rows.
        # The reservation's created_at alone is the commit's timestamp (§5):
        # Spanner refuses a reading later than the commit in that column.
        assert authorization["created_at_us"] == case["at_us"], name
        assert "created_at_us" not in reservation and reservation["created_at"] == "commit_timestamp", name
        assert payload["created_at"] == _instant(case["at_us"]), name
        if authorization.get("lease_mark") == "settle,hb":
            assert reservation["expires_at_us"] - case["admitted"]["end_of_life_us"] == 300_000_000, name
        else:
            assert reservation["expires_at_us"] - case["at_us"] == 7_200_000_000, name
        assert authorization["settled"] is False and authorization["terminal_at_us"] is None, name
        # The scope row holds nothing, unsharded, credits.
        assert (reservation["credit_reserved_micro"], reservation["key_reserved_micro"]) == (0, 0), name
        assert (reservation["ws_shard"], reservation["credit_shard"], reservation["key_shard"]) == (0, 0, 0), name
        assert reservation["hold_usage_type"] == "Credits" == payload["usage_type"] == data["usage_type"], name
        # The fingerprint the route hashed, in the payload, the typed column
        # and the scope row; the scope is the idempotency key's, the minted
        # one when none was presented.
        assert hashlib.sha256(expect["fingerprint_material"].encode()).hexdigest() == expect["fingerprint"], name
        assert (payload["idempotency_fingerprint"] == authorization["idempotency_fingerprint"]
                == reservation["idempotency_fingerprint"] == expect["fingerprint"]), name
        facts = case["facts"]["key"]
        assert expect["idempotency_scope"] == reservation["idempotency_scope"] == (
            f"{facts['workspace_id']}#{facts['hash']}#{hashlib.sha256(payload['idempotency_key'].encode()).hexdigest()}")
        if "idempotency.minted" in case["labels"]:
            assert payload["idempotency_key"] == ids["minted_idempotency_key"], name
        material = json.loads(expect["fingerprint_material"])
        assert (material["workspace_id"], material["key_hash"]) == (facts["workspace_id"], facts["hash"]), name
        assert not {"api_key_hash", "api_key_lookup_hash", "idempotency_key", "invocation_nonce"} & set(material), name
        # The estimate, the envelope, the boot and the candidates as answered.
        assert (expect["estimate_microdollars"] == data["estimated_cost_microdollars"]
                == payload["estimated_microdollars"] == authorization["estimated_microdollars"]), name
        assert payload["fastpath_envelope"] == case["admitted"]["envelope"], name
        assert payload["fastpath_end_of_life"] == _end_of_life(case["admitted"]["end_of_life"]), name
        assert payload["stage_d_boot_kid"] == authorization["stage_d_boot_kid"] == case["boot"]["kid"], name
        assert case["boot"]["signature_ok"] and case["boot"]["verified"], name
        assert payload["candidate_endpoint_ids"] == [c["endpoint_id"] for c in data["route_candidates"]], name
        assert payload["endpoint_id"] == data["endpoint_id"] == data["route_candidates"][0]["endpoint_id"], name
        assert expect["decide_region"] == data["region"] == payload["region"], name
        if payload["stage_d_reason"] in LEASED_SNAPSHOT_REASONS:
            assert data["stage_d"]["eligible"] is False and data["stage_d"]["reason"] != "ok", name
        else:
            assert payload["stage_d_reason"] == data["stage_d"]["reason"], name
        _stage_d_members(name, json.loads(case["request"]["body"]), data, authorization, payload)
        assert f"stage_d.{data['stage_d']['reason']}" in case["labels"], name
        assert data["tags"] == payload.get("tags", {}), name
        if case["insert"] == "unknown_landed":
            # Answered from the authorization read back: tags in sorted order.
            assert list(data["tags"]) == sorted(data["tags"]), name
        assert data["broadcast_destinations"] == [], name
        assert data["response_model"] is None and data["idempotent_replay"] is False, name
        assert case["facts"]["key"]["eligible"] and not case["facts"]["workspace"]["pause_causes"], name
        # data.timing is the last key, its keys in a fixed order; EXPECT
        # carries its values (the file's objects are written sorted).
        assert list(data)[-1] == "timing" and list(data["timing"]) == TIMING, name
        assert data["timing"] == expect["timing"], name
        assert token in case["request"]["headers"], name


def _stage_d_members(name: str, body: dict[str, Any], data: dict[str, Any], authorization: dict[str, Any],
                     payload: dict[str, Any]) -> None:
    """An answer's Stage D members: a stream Stage D lets in (ok) carries its
    frozen pricing (the row's pricing_snapshot, the 200's candidate_prices
    read from it and the estimate as cap_micro, candidate_cost_reporting
    true) and heartbeat_seq 0 in the row and the payload; any other answer
    none of them (docs/design/fast-admission-streams.md section 8.4)."""
    eligible = data["stage_d"]["reason"] == "ok"
    assert data["stage_d"]["eligible"] is eligible and data["candidate_cost_reporting"] is eligible, name
    assert eligible is (body.get("stream") is True and payload["stage_d_reason"] != MESSAGES_SNAPSHOT_REASON), name
    if not eligible:
        assert "candidate_prices" not in data and "cap_micro" not in data, name
        if payload["stage_d_reason"] in LEASED_SNAPSHOT_REASONS:
            snapshot = authorization["pricing_snapshot"]
            assert snapshot == payload["pricing_snapshot"], name
            document = json.loads(snapshot)
            assert snapshot == json.dumps(document, sort_keys=True, separators=(",", ":")), name
            assert (document["v"], document["kind"]) == (1, "endpoint"), name
            assert [c["endpoint_id"] for c in document["candidates"]] == payload["candidate_endpoint_ids"], name
            assert authorization["heartbeat_seq"] == payload["heartbeat_seq"] == 0, name
            return
        assert authorization["pricing_snapshot"] is None and authorization["heartbeat_seq"] is None, name
        assert "pricing_snapshot" not in payload and "heartbeat_seq" not in payload, name
        return
    snapshot = authorization["pricing_snapshot"]
    assert snapshot == payload["pricing_snapshot"], name
    document = json.loads(snapshot)
    assert snapshot == json.dumps(document, sort_keys=True, separators=(",", ":")), name
    assert (document["v"], document["kind"]) == (1, "endpoint"), name
    assert data["candidate_prices"] == document["candidates"], name
    assert [c["endpoint_id"] for c in document["candidates"]] == payload["candidate_endpoint_ids"], name
    assert data["cap_micro"] == data["estimated_cost_microdollars"] == authorization["estimated_microdollars"], name
    assert authorization["heartbeat_seq"] == payload["heartbeat_seq"] == 0, name
    keys = list(data)
    assert keys[keys.index("stage_d"):keys.index("stage_d") + 3] == ["stage_d", "candidate_prices", "cap_micro"], name


def test_the_answered_float_is_pydantics_spelling_not_python_repr() -> None:
    """§6: FastAPI renders the route's returned dict through pydantic-core,
    so estimated_cost is its float text (0.00001, 1e-6), not Python's repr
    (1e-05, 1e-06). Error bodies are JSONResponse's json.dumps."""
    float_json = TypeAdapter(float)
    differs = 0
    for case in _cases("answer"):
        response = case["expect"]["response"]
        micro = case["expect"]["estimate_microdollars"]
        text = float_json.dump_json(micro / 1_000_000).decode()
        assert f'"estimated_cost":{text},' in response, case["name"]
        differs += text != repr(micro / 1_000_000)
    assert differs > 5, "some answered estimates must be ones whose two spellings differ"


def test_the_answers_cover_every_label_section_10_1_names() -> None:
    labels = Counter(label for case in _cases("answer") for label in case["labels"])
    for label in ("stage_d.not_streaming", "stage_d.stage_d_disabled", "stage_d.workspace_not_pilot",
                  "stage_d.heartbeats_disabled", "stage_d.heartbeat_undeclared", "wafer_zdr", "multi_candidate",
                  "tags.key_only", "tags.request_only", "tags.merge_overwrite", "float.exponent",
                  "float.integral", "idempotency.presented_body", "idempotency.presented_header",
                  "idempotency.minted", "invocation_nonce", "region.requested", "region.default",
                  "insert.inserted", "insert.unknown_landed", "read_back.sorted_tags", "end_of_life.offset",
                  "affinity.cold", "affinity.warm"):
        assert labels[label] > 0, label


def test_every_section_3_reason_records_pythons_answer() -> None:
    passes = _cases("pass")
    reasons = Counter(case["expect"]["reason"] for case in passes)
    assert set(reasons) == SECTION_3, (sorted(SECTION_3 - set(reasons)), sorted(set(reasons) - SECTION_3))
    for case in passes:
        expect = case["expect"]
        assert case["labels"] == [f"pass.{expect['reason']}"], case["name"]
        python = expect["python"]
        assert python["status"] >= 200, case["name"]
        assert (python["status"] == 200) <= (python["type"] is None), case["name"]
        if expect["reason"] in PYTHON_PASSES:
            assert not python["leased"], case["name"]
        if expect["reason"] == "insert.scope_taken":
            # A replay writes nothing: the stored authorization, or 409.
            assert python["status"] in {200, 409} and not python["leased"], case["name"]
        if python["leased"] and expect["reason"] == "body.stream":
            # Composed by the edge for the shadow alone: Python's leased
            # answer recorded beside it (streams section 8.4).
            assert expect["shadow"]["status"] == 200, case["name"]
        assert ("shadow" in expect) <= (expect["reason"] in {"body.stream", "key.budget_strict", "key.key_cap"}), case["name"]
    # Each cause of body.unparseable and each tags.merged_invalid has a case.
    names = {case["name"] for case in passes}
    for name in ("body.unparseable:bom", "body.unparseable:depth_129", "body.unparseable:int_4001_digits",
                 "body.unparseable:over_4_mib", "header.idempotency_key:repeated", "header.idempotency_key:non_ascii",
                 "tags.merged_invalid:over_50", "tags.merged_invalid:over_4096_bytes",
                 "tags.merged_invalid:corrupt_stored"):
        assert f"pass:{name}" in names, name
    # Positive control: some passes Python leases, so only the edge's own
    # predicate keeps them out of the cohort.
    leased = {case["expect"]["reason"] for case in passes if case["expect"]["python"]["leased"]}
    assert {"body.float", "body.tags", "body.dict_key_strip", "candidates.estimated_usage",
            "workspace.broadcast", "header.settlement_async", "body.unparseable"} <= leased


def test_the_strict_key_cases_record_pythons_strict_path() -> None:
    """docs/design/fast-admission-e2-strict-keys.md section 7: Python's route
    answers a limitless strict key on its strict path, unleased, its 200
    recorded for the edge to match byte for byte under
    fastpath_pilot_strict_keys (Stage D disabled, the estimate held on the
    key), with the key's tr_key_limit row as Python's world held it; and
    402s the same key when that row is missing or mirrors a limit."""
    cases = {case["name"]: case for case in _cases("pass")}
    limitless = cases["pass:key.budget_strict"]
    expect = limitless["expect"]
    assert expect["python"] == {"leased": False, "reservation_microdollars": expect["shadow"]["reservation_microdollars"],
                                "status": 200, "type": None}
    shadow = expect["shadow"]
    data = json.loads(shadow["response"])["data"]
    assert data["stage_d"]["reason"] == "stage_d_disabled"
    assert shadow["reservation_row"]["key_reserved_micro"] == shadow["estimate_microdollars"] > 0
    assert limitless["key_limit_row"] == dict.fromkeys(
        ("day_limit_micro", "limit_micro", "month_limit_micro", "week_limit_micro"))
    no_row, mirrored = cases["pass:key.budget_strict:no_row"], cases["pass:key.budget_strict:mirror_limit"]
    assert no_row["key_limit_row"] is None
    assert mirrored["key_limit_row"]["limit_micro"] == 1
    for case in (no_row, mirrored):
        assert case["expect"]["reason"] == "key.budget_strict"
        assert case["expect"]["python"] == {"leased": False, "status": 402, "type": "key_limit_exceeded"}
        assert "shadow" not in case["expect"]
    sharded = cases["pass:key.budget_strict:two_shards"]
    assert json.loads(sharded["key"]["key_body"])["usage_shard_count"] == 2
    assert sharded["expect"]["reason"] == "key.budget_strict"
    assert sharded["expect"]["python"] == {"leased": False, "status": 500, "type": None}
    assert sharded["key_limit_row"] == limitless["key_limit_row"] and "shadow" not in sharded["expect"]
    # Section 10: the same key's stream, with fastpath_strict_streams and
    # without it. Python never leases it; with the switch its 200 and row are a
    # Stage D stream's, its frozen prices among them.
    for name, reason in (("stream", "ok"), ("stream_disabled", "stage_d_disabled")):
        streamed = cases[f"pass:key.budget_strict:{name}"]
        assert ("fastpath_strict_streams" in streamed["policy_patch"]) is (reason == "ok")
        assert streamed["expect"]["python"]["leased"] is False
        stage_d = json.loads(streamed["expect"]["shadow"]["response"])["data"]["stage_d"]
        assert (stage_d["reason"], stage_d["eligible"]) == (reason, reason == "ok")
        row = streamed["expect"]["shadow"]["authorization_row"]
        assert json.loads(row["payload"])["stage_d_reason"] == reason
        assert (row["pricing_snapshot"] is not None) is (reason == "ok") is (row["heartbeat_seq"] == 0)
        assert streamed["key_limit_row"] == limitless["key_limit_row"]
    capped = cases["pass:key.key_cap:strict"]
    assert capped["expect"]["reason"] == "key.key_cap" and capped["key_limit_row"]["limit_micro"] == 10_000_000
    # Only strict keys carry the row.
    assert all(("key_limit_row" in case) == json.loads(case["key"]["key_body"])["budget_strict"]
               for case in _cases("pass") + _cases("answer") if case["key"]["key_body"] is not None)


def test_the_capped_key_cases_record_pythons_key_hold() -> None:
    """docs/design/fast-admission-e2-soft-caps.md section 7: Python's route
    answers a key with a lifetime cap on today's path, unleased, holding the
    estimate on the key; its 200 is recorded for the edge to match byte for
    byte under fastpath_pilot_soft_caps, with the key's tr_key_limit rows as
    Python's world held them before the request. The room those rows leave is
    what Python's own reserve statement reads: the cases either side of one
    hold answer 200 and 402."""
    cases = {case["name"]: case for case in _cases("pass") if case["name"].startswith("pass:key.key_cap")}
    assert len(cases) == 16
    capped = {name: case for name, case in cases.items() if name != "pass:key.key_cap:strict"}
    for name, case in capped.items():
        expect, rows = case["expect"], case["key_cap_rows"]
        assert expect["reason"] == "key.key_cap", name
        key = json.loads(case["key"]["key_body"])
        assert key["limit_microdollars"] == 10_000_000 and not key["budget_strict"], name
        assert [row["shard"] for row in rows] == list(range(len(rows))), name
        python = expect["python"]
        assert not python["leased"], name
        if python["status"] != 200:
            assert python == {"leased": False, "status": 402, "type": "key_limit_exceeded"}, name
            assert "shadow" not in expect, name
            continue
        shadow = expect["shadow"]
        estimate = shadow["estimate_microdollars"]
        assert estimate == 2_640, name
        reservation = shadow["reservation_row"]
        # Python's hold on the key is the estimate, on the row it reserved
        # from; none where that row carries no limit.
        held = reservation["key_reserved_micro"]
        row = rows[reservation["key_shard"]]
        assert held == (0 if row["limit_micro"] is None else estimate), name
        if held:
            room = row["limit_micro"] - row["usage"] - (row["byok_usage"] if row["include_byok"] else 0) - row["reserved"]
            assert room >= estimate, name
    # Each side of one hold, and of ten.
    def room(name: str) -> int:
        row = capped[name]["key_cap_rows"][0]
        return int(row["limit_micro"] - row["usage"] - row["reserved"])

    assert room("pass:key.key_cap:one_hold") == 2_640 and capped["pass:key.key_cap:one_hold"]["expect"]["python"]["status"] == 200
    assert room("pass:key.key_cap:under_one_hold") == 2_639
    assert capped["pass:key.key_cap:under_one_hold"]["expect"]["python"]["status"] == 402
    assert room("pass:key.key_cap:ten_holds") == 26_400 and room("pass:key.key_cap:under_ten_holds") == 26_399
    assert room("pass:key.key_cap:held") == 26_399 and capped["pass:key.key_cap:held"]["key_cap_rows"][0]["reserved"] > 0
    # No row is Python's KEY_MISSING, a 402 of the same type.
    assert capped["pass:key.key_cap:no_row"]["key_cap_rows"] == []
    assert capped["pass:key.key_cap:no_row"]["expect"]["python"]["status"] == 402
    # BYOK usage counts only when the row says so.
    assert capped["pass:key.key_cap:byok_counted"]["key_cap_rows"][0]["include_byok"] is True
    excluded = capped["pass:key.key_cap:byok_excluded"]["key_cap_rows"][0]
    assert excluded["include_byok"] is False and excluded["byok_usage"] > excluded["limit_micro"]
    # Two shards: the store's own partition of the cap, and Python finds
    # room on the other row when one is spent.
    two = capped["pass:key.key_cap:two_shards"]["key_cap_rows"]
    assert [row["limit_micro"] for row in two] == [5_000_000, 5_000_000]
    spent = capped["pass:key.key_cap:two_shards:one_spent"]
    assert spent["key_cap_rows"][0]["usage"] == 5_000_000
    assert spent["expect"]["shadow"]["reservation_row"]["key_shard"] == 1
    # Windows ride on the same rows.
    assert capped["pass:key.key_cap:windows"]["key_cap_rows"][0]["day_limit_micro"] == 5_000_000
    # Only capped keys that are not strict carry the rows.
    for case in _cases("pass") + _cases("answer"):
        if case["key"]["key_body"] is None:
            continue
        key = json.loads(case["key"]["key_body"])
        soft_capped = key.get("limit_microdollars") is not None and not key.get("budget_strict")
        assert ("key_cap_rows" in case) == soft_capped, case["name"]


def test_affinity_cases_record_pythons_cold_and_warm_orders() -> None:
    """§1 item 5: Python's order for a cache_affinity_key comes from a
    per-process session table only settle seeds, so Go decides the cold
    order. Each affinity case is an answer: Python's 200 with no session
    (the cold order, which Go decides and the case expects), and beside it
    Python's 200 with the case's sessions remembered: the same bytes
    (affinity_cold, which the shadow compares agree_full: no session, an
    expired one, one for another endpoint, a provider.order, the remembered
    endpoint already first) or the remembered endpoint moved to the front of
    its model's run, or kept as the one candidate with fallbacks off, and
    nothing else changed (affinity_warm, a differ named
    differ.affinity_warm)."""
    cases = [case for case in _cases("answer") if "affinity" in case["expect"]]
    assert len(cases) == 18 and all(case["name"].startswith("answer:cache_affinity") for case in cases)
    classes = Counter(case["expect"]["affinity"]["class"] for case in cases)
    assert classes["affinity_cold"] >= 6 and classes["affinity_warm"] >= 10, classes
    # The 200's members written from the first candidate (gwauth/response.go, responseData).
    first_candidate_members = {"model", "upstream_model", "endpoint_id", "provider", "provider_name",
                               "inference_location", "wafer_zdr_required", "route_candidates"}
    missing = object()
    for case in cases:
        name, a = case["name"], case["expect"]["affinity"]
        body = json.loads(case["request"]["body"])
        assert re.fullmatch(r"[0-9a-f]{64}", body["cache_affinity_key"]), name
        # The case's answer is Python's with no session: Go's to decide.
        assert (case["expect"]["response"], case["expect"]["timing"]) == (a["cold_response"], a["cold_timing"]), name
        assert (case["expect"]["estimate_microdollars"], case["expect"]["reservation_microdollars"]) == (
            a["cold_estimate_microdollars"], a["cold_reservation_microdollars"]), name
        cold, warm = json.loads(a["cold_response"])["data"], json.loads(a["response"])["data"]
        cold_ids = [c["endpoint_id"] for c in cold["route_candidates"]]
        warm_ids = [c["endpoint_id"] for c in warm["route_candidates"]]
        assert (cold_ids, warm_ids) == (a["cold_candidates"], a["candidates"]), name
        assert (cold["estimated_cost_microdollars"], warm["estimated_cost_microdollars"]) == (
            a["cold_estimate_microdollars"], a["estimate_microdollars"]), name
        # wafer_zdr_required is written only under a Wafer first candidate.
        members = [k for k in cold if k != "wafer_zdr_required"]
        assert members == [k for k in warm if k != "wafer_zdr_required"] and list(warm)[-1] == "timing", name
        # The key is in neither response nor the payload's material.
        assert "cache_affinity" not in a["response"] and "cache_affinity" not in a["cold_response"], name
        seeded = {endpoint for endpoint, _age in a["sessions"]}
        if a["class"] == "affinity_cold":
            assert a["response"] == a["cold_response"], name
            continue
        assert a["class"] == "affinity_warm" and warm_ids != cold_ids and seeded, name
        changed = {k for k in set(cold) | set(warm) if cold.get(k, missing) != warm.get(k, missing)}
        if len(cold_ids) == 1:
            # Fallbacks off: the remembered endpoint alone, at its own price.
            assert warm_ids[0] in seeded and warm_ids[0] != cold_ids[0], name
            assert changed <= first_candidate_members | {"estimated_cost", "estimated_cost_microdollars"}, name
            continue
        assert sorted(warm_ids) == sorted(cold_ids) and cold["estimated_cost_microdollars"] == warm[
            "estimated_cost_microdollars"], name
        # routing_state.rank's order: a stable sort by the model's first-seen
        # rank (unless provider.sort.partition is none), the remembered
        # endpoint first; provider.order names no provider in a warm case.
        provider = body.get("provider") or {}
        assert not provider.get("order"), name
        by_model = not (isinstance(provider.get("sort"), dict) and provider["sort"].get("partition") == "none")
        model_of = {c["endpoint_id"]: c["model"] for c in cold["route_candidates"]}
        ranks: dict[str, int] = {}
        for endpoint_id in cold_ids:
            ranks.setdefault(model_of[endpoint_id], len(ranks))
        expected = [sorted(cold_ids, key=lambda e: (ranks[model_of[e]] if by_model else 0, e != sticky))
                    for sticky in seeded]
        assert warm_ids in expected, (name, warm_ids, expected)
        assert changed <= first_candidate_members, name
    # Positive controls: a promotion within the second model, and a session
    # kept in place of the first with fallbacks off.
    by_name = {case["name"]: case["expect"]["affinity"] for case in cases}
    fallback = by_name["answer:cache_affinity:warm:fallback_models"]
    assert fallback["candidates"][0] == fallback["cold_candidates"][0] and fallback["class"] == "affinity_warm"
    assert by_name["answer:cache_affinity:warm:no_fallbacks"]["candidates"] != by_name[
        "answer:cache_affinity:warm:no_fallbacks"]["cold_candidates"]
    assert by_name["answer:cache_affinity:cold:expired"]["sessions"][0][1] > 600
    # Partition none moves the remembered endpoint of the second model to
    # the front of the list; the default partition keeps it in its run; an
    # empty provider.order is no order.
    none, model = (by_name[f"answer:cache_affinity:warm:partition_{p}:fallback_models"] for p in ("none", "model"))
    assert none["candidates"][0] != none["cold_candidates"][0] and none["class"] == "affinity_warm"
    assert model["candidates"][0] == model["cold_candidates"][0] and model["class"] == "affinity_warm"
    for case in ("warm:empty_order", "warm:no_fallbacks:empty_order", "warm:top_level_no_fallbacks:empty_order"):
        assert by_name[f"answer:cache_affinity:{case}"]["class"] == "affinity_warm", case
    assert by_name["answer:cache_affinity:cold:order"]["class"] == "affinity_cold"


def test_an_insert_whose_outcome_is_unknown_and_not_landed_is_pythons_exact_503() -> None:
    # A lost answer, and the refusals that prove nothing about a commit that
    # may have applied (§8.4: FailedPrecondition, Aborted once the client's
    # re-runs are spent): the same 503 bytes.
    cases = {case["insert"]: case for case in _cases("unavailable")}
    assert set(cases) == {"unknown_not_landed", "failed_precondition", "aborted"}
    for insert, case in cases.items():
        expect = case["expect"]
        assert expect["status"] == 503 and expect["headers"] == [["retry-after", "1"]], insert
        assert expect["response"] == cases["unknown_not_landed"]["expect"]["response"], insert
        response = json.loads(expect["response"])
        error = response["error"]
        assert (error["code"], error["message"], error["type"]) == (503, "Authorization unavailable; retry",
                                                                    "service_unavailable"), insert
        assert list(response["data"]) == ["timing"] and response["data"]["timing"] == expect["timing"], insert
        assert list(response["data"]["timing"]) == TIMING, insert
    # Python fails a FailedPrecondition from the statements (before a commit
    # could be sent) outright, where Go keeps the hold.
    assert cases["failed_precondition"]["expect"]["python"]["status"] == 500
    assert "python" not in cases["aborted"]["expect"]


def test_the_fingerprint_bodies_cover_what_go_must_pass() -> None:
    bodies = _load(FINGERPRINTS)["cases"]
    assert len(bodies) >= 14_000 and FINGERPRINTS.stat().st_size < 10_000_000
    labels = Counter(label for body in bodies for label in body["labels"])
    assert set(labels) <= PASS_REQUIRED | DESCRIPTIVE, set(labels) - PASS_REQUIRED - DESCRIPTIVE
    # Two hand-written bodies carry a lone surrogate; every other label is
    # drawn at least three times.
    assert all(labels[label] >= 2 for label in PASS_REQUIRED | DESCRIPTIVE), labels
    outcomes = Counter(body["expect"]["outcome"] for body in bodies)
    assert outcomes["fingerprint"] > 5_000 and outcomes["refused"] > 2_000
    for body in bodies:
        expect = body["expect"]
        assert body["labels"] == sorted(body["labels"]), body["name"]
        if expect["outcome"] == "refused":
            assert expect["status"] >= 400, body["name"]
            continue
        assert re.fullmatch(r"[0-9a-f]{64}", expect["fingerprint"]), body["name"]
        presented = expect["idempotency_key"]
        assert expect["idempotency_scope"] == (
            f"{body['workspace_id']}#{body['key_hash']}#{hashlib.sha256(presented.encode()).hexdigest()}"
            if presented else None), body["name"]
    # The same request spelled differently hashes the same: some fingerprint
    # is shared by bodies whose text differs, among bodies Go answers.
    by_fingerprint: dict[str, set[str]] = {}
    for body in bodies:
        if body["expect"]["outcome"] == "fingerprint" and not PASS_REQUIRED & set(body["labels"]):
            by_fingerprint.setdefault(body["expect"]["fingerprint"], set()).add(body["body"])
    assert sum(len(texts) > 1 for texts in by_fingerprint.values()) > 50


def test_gos_declared_fields_are_the_schemas() -> None:
    """Go's parser mirrors schemas.GatewayAuthorizeRequest field for field
    (fastpath/internal/gwauth/request.go's ``declared``). A member the schema
    declares and Go does not is, to Go, an undeclared one: it enters the
    idempotency fingerprint, and an async-v1 request that carries it is
    composed as shape A (gateway_request_id, 2026-11-14, which the enclave
    sends with every authorize). The names agree, and so do the fields the
    schema excludes from its dump."""
    from trusted_router.schemas import GatewayAuthorizeRequest

    text = (ROOT / "fastpath" / "internal" / "gwauth" / "request.go").read_text()
    block = re.search(r"^var declared = map\[string\]field\{\n(.*?)^\}", text, re.DOTALL | re.MULTILINE)
    assert block is not None
    entries = dict(re.findall(r'^\t"([a-z_0-9]+)":\s*\{(.*?)\},$', block.group(1), re.DOTALL | re.MULTILINE))
    fields = GatewayAuthorizeRequest.model_fields
    assert len(entries) == block.group(1).count('":'), "an entry of declared this test did not read"
    assert set(entries) == set(fields), (sorted(set(fields) - set(entries)), sorted(set(entries) - set(fields)))
    assert ({name for name, spec in entries.items() if re.search(r"\bexclude: true\b", spec)}
            == {name for name, field in fields.items() if field.exclude})


def test_the_request_log_id_is_correlation_not_identity() -> None:
    """gateway_request_id through the app: one body sent under two ids, a
    padded id, null and no id at all has one fingerprint; an id off the
    pattern or of another type is refused. An answered case writes the id to
    the authorization row and its payload, and an async-v1 request carrying
    one keeps shape B (and takes an edge ticket)."""
    bodies = [body for body in _load(FINGERPRINTS)["cases"]
              if "gateway_request_id" in body["body"] or body["body"].endswith('"model":"z-ai/glm-5.3"}')]
    sent = [body for body in bodies if "gateway_request_id" in body["body"]]
    assert len(sent) == 9
    plain = [body for body in bodies if body not in sent and body["labels"] == ["defaults"]]
    assert plain, "the same body without an id"
    accepted = [body for body in sent if body["expect"]["outcome"] == "fingerprint"]
    assert len(accepted) == 4 and len({body["body"] for body in accepted}) == 4
    assert {body["expect"]["fingerprint"] for body in accepted} == {plain[-1]["expect"]["fingerprint"]}
    assert all(body["expect"] == {"outcome": "refused", "status": 400, "type": "bad_request"}
               for body in sent if body not in accepted)
    cases = {case["name"]: case for case in _load(CASES)["cases"]}
    for name in ("answer:gateway_request_id", "answer:gateway_request_id:read_back"):
        case = cases[name]
        sent_id = json.loads(case["request"]["body"])["gateway_request_id"]
        row = case["expect"]["authorization_row"]
        assert re.fullmatch(r"rlog_[0-9a-f]{32}", sent_id)
        assert row["gateway_request_id"] == json.loads(row["payload"])["gateway_request_id"] == sent_id
        assert "gateway_request_id" not in case["expect"]["fingerprint_material"]
    assert cases["answer:invocation_nonce"]["expect"]["authorization_row"]["gateway_request_id"] is None
    async_cases = {case["name"]: case for case in _load(ASYNC_CASES)["cases"]}
    assert async_cases["answer:async.B:gateway_request_id"]["expect"]["async_shape"] == "B"
    assert async_cases["answer:async.C:edge_tickets:gateway_request_id"]["expect"]["async_shape"] == "C"
    assert async_cases["answer:async.A:undeclared_member"]["expect"]["async_shape"] == "A"


def _signature(vectors: dict[str, Any], body: bytes) -> str:
    """The boot signature as the file's header says to make it, from its seed alone."""
    key, rule = vectors["boot_test_key"], vectors["boot_auth"]
    seed = bytes.fromhex(key["seed_hex"])
    assert seed == hashlib.sha256(key["seed_preimage"].encode()).digest()
    digest = hashlib.sha256(
        rule["domain"].encode() + rule["method"].encode() + rule["path"].encode() + hashlib.sha256(body).digest(),
    ).digest()
    return b64url_encode(Ed25519PrivateKey.from_private_bytes(seed).sign(digest))


def test_the_contract_names_every_reason_and_label_the_vectors_use() -> None:
    """Every pass reason and fingerprint label here is one the contract
    names (§3, §8.1, §10.2), so the vectors and the doc cannot drift."""
    contract = CONTRACT.read_text(encoding="utf-8")
    named = set(re.findall(r"`([a-z0-9_.<>]+)`", contract))
    for reason in SECTION_3:
        group, _, name = reason.partition(".")
        if group == "key":  # `key.<reason>` for §8.1's reasons
            assert {"key.<reason>", name} <= named, reason
        elif reason == "evaluate.refused":  # `evaluate.<outcome>`
            assert "evaluate.<outcome>" in named, reason
        elif reason.startswith("stream.stage_d:"):  # `stream.stage_d:<reason>`
            assert "stream.stage_d" in named and "stream.stage_d:<reason>" in contract, reason
        else:
            assert reason in named, reason
    assert PASS_REQUIRED | DESCRIPTIVE <= named, sorted((PASS_REQUIRED | DESCRIPTIVE) - named)


def test_the_headers_say_how_to_sign_and_expand_a_request() -> None:
    """Go can remake every boot signature from the header alone, and
    expand a body_expand body to what was sent."""
    vectors = _load(CASES)
    assert vectors["boot_auth"]["domain"].encode() == BOOT_AUTH_DOMAIN
    assert vectors["boot_auth"] == _load(FINGERPRINTS)["boot_auth"]
    assert vectors["boot_test_key"] == _load(FINGERPRINTS)["boot_test_key"]
    kid = vectors["boot_test_key"]["kid"]
    signed = expanded = 0
    for case in vectors["cases"]:
        request = case["request"]
        body = request["body"]
        if "body_expand" in request:
            expand = request["body_expand"]
            assert body.count(expand["marker"]) == 1, case["name"]
            body = body.replace(expand["marker"], expand["repeat"] * expand["count"])
            assert len(body.encode()) > 4 * 1024 * 1024, case["name"]
            expanded += 1
        auth = [value for name, value in request["headers"] if name == "x-tr-boot-auth"]
        if case["boot"] is not None and case["boot"]["signature_ok"]:
            assert auth == [f"kid={kid},sig={_signature(vectors, body.encode())}"], case["name"]
            signed += 1
    assert expanded == 1 and signed > 200


def test_the_facts_are_the_stored_rows_in_section_10_3s_shapes() -> None:
    """KEY_FACTS.tags is the stored key body's tags in its order (json_body
    sorts them; Python merges what it decodes), and the facts carry
    §10.3's fields."""
    key_fields = {"lookup_hash", "eligible", "reason", "hash", "workspace_id", "expires_at_us", "tags", "tags_usable"}
    workspace_fields = {"workspace_id", "missing", "pause_causes", "in_debt", "trust_tier", "federated", "deleted",
                        "byok_slugs", "broadcast_pointer"}
    reordered = 0
    for case in _cases():
        facts = case["facts"]
        assert set(facts["key"]) == key_fields and set(facts["workspace"]) == workspace_fields, case["name"]
        assert facts["workspace"]["missing"] == (case["workspace"]["body"] is None), case["name"]
        stored = json.loads(case["key"]["key_body"]).get("tags", {})
        stored = stored if isinstance(stored, dict) else {}
        assert facts["key"]["tags"] == [[k, v] for k, v in stored.items()], case["name"]
        # Stored tags are sorted, whatever order the key was given them in.
        assert list(stored) == sorted(stored), case["name"]
        reordered += len(stored) > 1
    # Positive control: the answered tag cases and the read-back case give
    # their keys tags out of sorted order, and the facts still list them sorted.
    assert reordered >= 4
    names = {"answer:tags:key_only", "answer:tags:overlap", "answer:tags:stored_sorted_then_request_order",
             "answer:insert_unknown_landed_tags"}
    by_name = {case["name"]: case for case in _cases()}
    for name in names:
        tags = by_name[name]["facts"]["key"]["tags"]
        assert len(tags) == 2 and tags == sorted(tags), name


def test_a_streams_reservation_is_bounded_like_any_other() -> None:
    """Go passes a stream to Python (body.stream); Python's typed store
    reserves the same bounded hold as the matching non-stream request, at
    most HOLD_OUTPUT_TOKENS of the budget, below the estimate (§5, "The two
    figures"). A pilot stream past the bound passes both sides as stream.hold,
    where a lease would cut it at the hold."""
    cases = [*_cases("answer"), *_cases("pass")]
    by_name = {case["name"]: case["expect"] for case in cases}
    for tokens_out in (16384, 131072):
        flash = f"deepseek/deepseek-v4-flash:1000+{tokens_out}"
        answered = by_name[f"answer:estimate:hold_cap:{flash}"]
        streamed = by_name[f"pass:body.stream:hold_cap:{flash}"]["python"]
        assert streamed["status"] == 200 and not streamed["leased"]
        assert streamed["reservation_microdollars"] == answered["reservation_microdollars"]
    past = by_name["answer:estimate:hold_cap:deepseek/deepseek-v4-flash:1000+131072"]
    assert past["reservation_microdollars"] < past["estimate_microdollars"]
    for tokens_out in (16385, 131072):
        held = by_name[f"pass:stream.hold:deepseek/deepseek-v4-flash:1000+{tokens_out}"]
        assert held["reason"] == "stream.hold" and not held["python"]["leased"], held


def test_with_the_ceiling_a_stream_past_the_bound_is_leased_with_its_estimate_as_its_ceiling() -> None:
    """docs/design/fast-admission-streams.md section 12.4, PR 4: the two
    stream.hold cases both ways. With the policy's fastpath_stream_ceiling
    each is leased, its hold the reservation it passed over with and its
    ceiling (the front door's Ceiling) its estimate, the row's spend
    ceiling. At the bound, and for a request that does not stream, no
    ceiling is sent; and no case without the member records one."""
    cases = {case["name"]: case for case in _cases()}
    flash = "deepseek/deepseek-v4-flash:1000+"
    for tokens_out in (16385, 131072):
        held = cases[f"pass:stream.hold:{flash}{tokens_out}"]
        leased = cases[f"answer:stream:ceiling:{flash}{tokens_out}"]
        assert "fastpath_stream_ceiling" not in held["policy_patch"]
        assert leased["policy_patch"]["fastpath_stream_ceiling"] is True
        expect = leased["expect"]
        assert expect["reservation_microdollars"] == held["expect"]["python"]["reservation_microdollars"]
        assert expect["ceiling_microdollars"] == expect["estimate_microdollars"] > expect["reservation_microdollars"]
        assert expect["ceiling_microdollars"] == expect["authorization_row"]["estimated_microdollars"]
        assert json.loads(expect["response"])["data"]["cap_micro"] == expect["ceiling_microdollars"]
    for name in (f"answer:stream:ceiling:{flash}16384", f"answer:estimate:hold_cap:ceiling:{flash}131072"):
        assert cases[name]["policy_patch"]["fastpath_stream_ceiling"] is True, name
        assert "ceiling_microdollars" not in cases[name]["expect"], name
    with_ceiling = sorted(name for name, case in cases.items() if "ceiling_microdollars" in case["expect"])
    assert with_ceiling == [f"answer:stream:ceiling:{flash}131072", f"answer:stream:ceiling:{flash}16385"]


# ------------------------------------------------------------------ async --
# fastpath/testdata/authorize_async_cases_v1.json (docs/design/
# fast-admission-e2-g15-async.md §6.1, P6): authorizes carrying
# X-TR-Settlement-Mode, with Python's async members.

ASYNC_MEMBERS = ("async_eligible", "billing_snapshot", "billing_snapshot_hash", "settlement_ticket",
                 "settlement_status_url")
# §2.2's shapes by the members present, in order.
ASYNC_SHAPES = {(): "none", ASYNC_MEMBERS[:1]: "A", ASYNC_MEMBERS[:3]: "B", ASYNC_MEMBERS: "C"}
PRICE_FIELDS = ("endpoint_id", "price_history_version", "rates", "tiers", "request_fee_micro", "rounding")


def _shape(response: str) -> str:
    """The shape of a 200's async members, which sit, in order, between
    stage_d and tags (§2.1), after a Stage D stream's candidate_prices and
    cap_micro (streams section 8.4); async_eligible is false in shapes A
    and B."""
    data = json.loads(response)["data"]
    keys = list(data)
    present = tuple(k for k in keys if k in ASYNC_MEMBERS)
    assert present in ASYNC_SHAPES, present
    if present:
        start = keys.index("stage_d") + 1
        if keys[start:start + 2] == ["candidate_prices", "cap_micro"]:
            start += 2
        assert tuple(keys[start:start + len(present)]) == present and keys[start + len(present)] == "tags"
    shape = ASYNC_SHAPES[present]
    if shape in ("A", "B"):
        assert data["async_eligible"] is False
    return shape


def _ticket_claims(ticket: str) -> dict[str, Any]:
    """A compact ticket's claims, read without checking the signature."""
    header, claims, signature = ticket.split(".")
    assert header and signature
    return json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))


def _named_shape(name: str) -> str:
    (shape,) = re.findall(r":async\.(none|A|B|C)(?::|$)", name)
    return shape


def _async_snapshot(vectors: dict[str, Any]) -> dict[str, dict[str, Any]]:
    snapshot = json.loads(vectors["snapshot_body"])
    return {endpoint["id"]: endpoint for endpoint in snapshot["endpoints"]}


def _epoch(endpoint: dict[str, Any], at_us: int) -> dict[str, Any]:
    """The price epoch at an instant: the last starting at or before it."""
    return [e for e in endpoint["epochs"] if e["starts_at"] * 1_000_000 <= at_us][-1]


def test_the_async_vectors_are_what_the_app_answers_now() -> None:
    result = subprocess.run(  # noqa: S603 - fixed repository generator, no shell or caller input
        [sys.executable, str(GENERATOR), "--print", "async"],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, cwd=ROOT,
        capture_output=True, timeout=900, check=False,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    assert ASYNC_CASES.read_bytes() == result.stdout, (
        f"{ASYNC_CASES.relative_to(ROOT)} is stale: run `uv run python scripts/fastpath/authorize_vectors.py`")


def test_a_developers_own_settings_change_no_vector(tmp_path: Path) -> None:
    """Settings reads the environment, in letters of either size, and a .env of
    the folder that it runs in. What a setting holds is not printed."""
    (tmp_path / ".env").write_text("TR_SERVICE_NAME=of the file\n")
    program = (
        "import os, sys; sys.path.insert(0, sys.argv[1]); import authorize_vectors as vectors\n"
        "from trusted_router.config import Settings\n"
        "os.environ['TR_ASYNC_SETTLE_ACTIVITY'] = 'true'\n"
        "pinned = vectors.settings_for(vectors.FINGERPRINT_POLICY, vectors.FINGERPRINT_KEY)\n"
        "print([[s.async_settle_activity, s.service_name == 'of the file'] for s in (Settings(environment='test'), pinned)])")
    result = subprocess.run(  # noqa: S603 - fixed program and repository files, no shell or caller input
        [sys.executable, "-c", program, str(GENERATOR.parent)],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "tr_service_name": "of the shell"}, cwd=tmp_path,
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    assert result.stdout.splitlines()[-1] == "[[True, True], [False, False]]"


def test_every_async_case_has_the_shape_its_name_claims() -> None:
    cases = _load(ASYNC_CASES)["cases"]
    seen = Counter()
    edge_ticketed = 0
    for case in cases:
        name, expect = case["name"], case["expect"]
        if "affinity" in expect:
            # §4.4: Python's warm answer in one shape, its cold one in another.
            warm, cold = re.fullmatch(r".*:async\.warm_(A|B)\.cold_(A|B):.*", name).groups()
            affinity = expect["affinity"]
            assert (_shape(affinity["response"]), _shape(affinity["cold_response"])) == (warm, cold), name
            assert (affinity["async_shape"], affinity["cold_async_shape"]) == (warm, cold), name
            # The case's answer is Python's cold one, which Go decides.
            assert expect["outcome"] == "answer" and expect["async_shape"] == cold, name
            seen[f"affinity.warm_{warm}.cold_{cold}"] += 1
            continue
        claimed = _named_shape(name)
        seen[claimed] += 1
        if expect["outcome"] == "answer":
            assert _shape(expect["response"]) == expect["async_shape"] == claimed, name
            # The edge answers shape C only where the policy has it ask
            # Python for the ticket; every other shape C stays Python's.
            assert (claimed == "C") is (":edge_tickets" in name), name
            edge_ticketed += claimed == "C"
            continue
        assert expect["outcome"] == "pass" and ":edge_tickets" not in name, name
        python = expect["python"]
        assert python["status"] == 200 and python["async_shape"] == claimed, name
        if claimed == "C":
            # Admission on: only that Python ticketed it, never the ticket.
            # A leased answer's request a later gate passes with its own
            # reason (a key cap) is one Python's pilot did not lease, so
            # Python tickets it too.
            assert "response" not in python, name
            assert expect["reason"] == "policy.async_admission" or (
                ":leased" in name and not python["leased"]), name
        else:
            assert _shape(python["response"]) == claimed, name
    assert seen["B"] >= 10 and seen["A"] >= 12 and seen["none"] >= 8, seen
    assert edge_ticketed == 12 and seen["C"] == 5 + edge_ticketed, seen
    assert seen["affinity.warm_A.cold_B"] == 1, seen


def test_the_async_cases_send_exactly_async_v1_unless_they_add_nothing() -> None:
    """§2.1: only the header list exactly ["async-v1"] (one value, that case,
    no surrounding whitespace; the name case-insensitive) adds members. The
    edge answers with no header and passes any other present header list
    (header.settlement_async, which G15c keeps for these)."""
    absent = 0
    for case in _load(ASYNC_CASES)["cases"]:
        modes = [v for k, v in case["request"]["headers"] if k.lower() == "x-tr-settlement-mode"]
        if ":async.none:" not in case["name"]:
            assert modes == ["async-v1"], case["name"]
        elif not modes:
            absent += 1
            assert case["expect"]["outcome"] == "answer", case["name"]
        else:
            assert modes != ["async-v1"], case["name"]
            assert (case["expect"]["outcome"], case["expect"]["reason"]) == (
                "pass", "header.settlement_async"), case["name"]
    assert absent == 1


def test_the_async_header_carries_pythons_sets_snapshot_and_policy() -> None:
    from trusted_router.services.async_settle import ORDINARY_PARAMETERS

    vectors = _load(ASYNC_CASES)
    assert vectors["ordinary_parameters"] == sorted(ORDINARY_PARAMETERS)
    assert vectors["async_members"] == list(ASYNC_MEMBERS)
    _check_rule_vectors(vectors)
    assert vectors["snapshot_sha256"] == hashlib.sha256(vectors["snapshot_body"].encode()).hexdigest()
    # Admission off in every case but the admission-on ones.
    assert vectors["policy"]["async_settle"] == {
        "admission_enabled": False, "edge_decide": True, "ticket_authority": True, "typed_records": True}
    names = [case["name"] for case in vectors["cases"]]
    assert names == sorted(names) and len(set(names)) == len(names)
    named = other = excluded = ticketed = leased = 0
    for case in vectors["cases"]:
        name = case["name"]
        effective = {**vectors["policy"], **case["policy_patch"]}["async_settle"]
        edge_tickets = ":edge_tickets" in name
        assert effective["admission_enabled"] is (
            name.startswith("pass:policy.async_admission:") or ":admission_workspaces_" in name
            or ":fastpath_excluded" in name or edge_tickets or ":leased" in name), name
        # The policy member is true or absent, and only the edge-ticket
        # cases carry it or its workspace list.
        assert effective.get("edge_tickets", False) is edge_tickets, name
        assert ("edge_ticket_workspaces" in effective) is (":edge_tickets:listed" in name), name
        # So is the image member: true or absent, in its own cases alone.
        assert effective.get("image_input", False) is (":image_input" in name), name
        if edge_tickets:
            # Admission on with the edge asking for the ticket: the case
            # records Python's own signed shape C once, in the 200 alone.
            ticketed += 1
            assert name.startswith("answer:async.C:edge_tickets"), name
            assert case["expect"]["outcome"] == "answer" and case["expect"]["async_shape"] == "C", name
            data = json.loads(case["expect"]["response"])["data"]
            assert data["settlement_status_url"] == f"/v1/settlements/{data['authorization_id']}.settle", name
            claims = _ticket_claims(data["settlement_ticket"])
            assert claims["authorization_id"] == data["authorization_id"], name
            assert claims["reservation_id"] == data["credit_reservation_id"], name
            assert claims["snapshot_hash"] == data["billing_snapshot_hash"], name
            assert claims["workspace_id"] == case["facts"]["key"]["workspace_id"], name
            assert claims["streamed"] is (json.loads(case["request"]["body"]).get("stream") is True), name
            assert effective.get("edge_ticket_workspaces", [claims["workspace_id"]]) == [claims["workspace_id"]], name
            if ":leased" in name:
                # Beside the leased answers: the policy carries all three
                # members, and edge tickets take the request.
                assert effective.get("edge_leased") is True, name
                assert effective.get("overlap_workspaces") == [claims["workspace_id"]], name
            assert json.dumps(case).count("settlement_ticket") == 1, name
            assert json.dumps(case).count("settlement_status_url") == 1, name
            assert data["settlement_ticket"] not in json.dumps(case["expect"]["authorization_row"]), name
            continue
        assert "settlement_ticket" not in json.dumps(case), name
        assert "settlement_status_url" not in json.dumps(case), name
        # Leased answers (G15 "Leased answers", widening section 9.1): all
        # mode with admission on and no async pilot set, so admission covers
        # the cohort workspace, and Python answers a request its pilot
        # leased as with admission off. The policy says so with edge_leased
        # (absent in the one case that shows the edge passing such a
        # request without it), names the workspace in overlap_workspaces
        # only for the overlap case (Python tickets it leased), and excludes
        # it only for the reserved case (outside admission altogether).
        if ":leased" in name:
            leased += 1
            workspace = case["facts"]["key"]["workspace_id"]
            patch = case["policy_patch"]
            assert patch["fastpath_pilot_all"] is True and patch["fastpath_pilot_workspaces"] == [], name
            assert "admission_workspaces" not in effective, name
            assert ("edge_leased" in effective) is not name.endswith(":leased_member_absent"), name
            assert effective.get("edge_leased", True) is True, name
            assert effective.get("overlap_workspaces") == ([workspace] if name.endswith(":overlap") else None), name
            assert effective.get("admission_excluded_workspaces") == (
                [workspace] if name.endswith(":reserved") else None), name
            expect = case["expect"]
            if expect["outcome"] == "answer":
                assert expect["async_shape"] in ("A", "B"), name
                assert json.loads(expect["response"])["data"]["async_eligible"] is False, name
            if name.endswith(":leased_member_absent"):
                # Why the member: without it the edge passes a request whose
                # Python answer is the leased, admission-off one.
                python = expect["python"]
                assert expect["reason"] == "policy.async_admission", name
                assert python["leased"] and python["async_shape"] == "B", name
            continue
        # Async settle takes no request the fast path takes (G15 §4.5): the
        # cohort workspace is a fast-path one, so without the overlap list
        # admission excludes it (the policy names it in
        # admission_excluded_workspaces) and the edge answers Python's
        # admission-off shape, with or without a pilot set naming it.
        excluded_set = effective.get("admission_excluded_workspaces")
        assert (excluded_set is not None) is (":fastpath_excluded" in name), name
        if excluded_set is not None:
            excluded += 1
            workspace = case["facts"]["key"]["workspace_id"]
            assert excluded_set == [workspace], name
            assert workspace in {**vectors["policy"], **case["policy_patch"]}["fastpath_pilot_workspaces"], name
            assert case["expect"]["outcome"] == "answer" and case["expect"]["async_shape"] in ("A", "B"), name
            assert json.loads(case["expect"]["response"])["data"]["async_eligible"] is False, name
            continue
        # Admission on for a pilot set (§4.1, per workspace): one naming the
        # key's workspace passes (Python tickets it); one leaving it out is
        # answered, Python's admission-off shape for that workspace.
        workspaces = effective.get("admission_workspaces")
        assert (workspaces is not None) is (":admission_workspaces_" in name), name
        if workspaces is None:
            continue
        assert workspaces == sorted(set(workspaces)), name
        if name.endswith(":admission_workspaces_named"):
            named += 1
            assert case["facts"]["key"]["workspace_id"] in workspaces, name
            assert case["expect"]["reason"] == "policy.async_admission", name
            assert case["expect"]["python"]["async_shape"] == "C", name
        else:
            assert name.endswith(":admission_workspaces_other"), name
            other += 1
            assert case["facts"]["key"]["workspace_id"] not in workspaces, name
            assert case["expect"]["outcome"] == "answer" and case["expect"]["async_shape"] in ("A", "B"), name
            data = json.loads(case["expect"]["response"])["data"]
            assert data["async_eligible"] is False, name
    assert named == 1 and other == 3 and excluded == 4 and ticketed == 12 and leased == 11
    # The edge's async switch off is a pass with Python's admission-off answer.
    (off,) = [case for case in vectors["cases"] if case["expect"].get("reason") == "async.off"
              and ":leased" not in case["name"]]
    assert off["policy_patch"]["async_settle"]["edge_decide"] is False
    # typed_records false: Python leases nothing without typed records, so
    # the pilot is off too (the edge passes) and Python answers shape A.
    (untyped,) = [case for case in vectors["cases"] if case["policy_patch"].get("async_settle", {}).get(
        "typed_records") is False]
    assert untyped["expect"]["reason"] == "policy.pilot_off" and untyped["expect"]["python"]["async_shape"] == "A"


def _check_rule_vectors(vectors: dict[str, Any]) -> None:
    """The model and provider rules the edge holds its own copies to
    (fastpath/internal/gwauth/async.go): each is Python's, and the program
    name answers are names_program_model's over spellings that reach both
    answers (the namespace, its nyte/ alias, variants, letter case,
    surrounding spaces; ordinary names of any publisher)."""
    from trusted_router.polyphemus import MODEL_ID as POLYPHEMUS_MODEL_ID
    from trusted_router.provider_contracts import (
        CACHE_EXCLUSIVE_INPUT_PROVIDERS,
        CACHE_EXCLUSIVE_INPUT_PUBLISHER_PREFIX,
        CACHE_EXCLUSIVE_INPUT_RESELLERS,
        PRIVATE_PRICE_TIER_BASIS_PROVIDER_MODELS,
        provider_input_excludes_cache,
    )
    from trusted_router.services.async_settle import PROGRAM_MODEL_PREFIXES, names_program_model

    assert vectors["program_model_prefixes"] == list(PROGRAM_MODEL_PREFIXES) == ["trustedrouter/", "parasail/liberty-2.0"]
    assert vectors["polyphemus_model"] == POLYPHEMUS_MODEL_ID
    assert vectors["cache_exclusive_input_providers"] == sorted(CACHE_EXCLUSIVE_INPUT_PROVIDERS) == ["anthropic"]
    assert vectors["cache_exclusive_input_resellers"] == sorted(CACHE_EXCLUSIVE_INPUT_RESELLERS) == [
        "amazon-bedrock", "google-vertex"]
    assert vectors["cache_exclusive_input_publisher_prefix"] == CACHE_EXCLUSIVE_INPUT_PUBLISHER_PREFIX == "anthropic/"
    answers = vectors["input_excludes_cache"]
    assert answers == [[provider, model, provider_input_excludes_cache(provider, model)] for provider, model, _ in answers]
    assert {(p, m) for p, m, a in answers if a} >= {
        ("anthropic", "openai/gpt-4.1"), ("amazon-bedrock", "anthropic/claude-sonnet-5"),
        ("google-vertex", "anthropic/claude-sonnet-4.6")}
    assert {(p, m) for p, m, a in answers if not a} >= {
        ("amazon-bedrock", "z-ai/glm-5.3"), ("google-vertex", "google/gemini-3.1-pro-preview"),
        ("together", "anthropic/claude-opus-fixture"), ("deepinfra", "anthropic/claude-opus-5"),
        ("amazon-bedrock", "Anthropic/claude-x"), ("anthropic ", "anthropic/claude-opus-fixture")}
    assert vectors["private_tier_basis_models"] == sorted(
        list(pair) for pair in PRIVATE_PRICE_TIER_BASIS_PROVIDER_MODELS) == [["sakana", "sakana-ai/fugu-ultra-v1.1"]]
    names = vectors["program_model_names"]
    assert names == {name: names_program_model(name) for name in names}
    assert all(name.isascii() and name.isprintable() for name in names)
    programs = {name for name, is_program in names.items() if is_program}
    assert {"trustedrouter/auto", "TrustedRouter/auto", " trustedrouter/auto ", "nyte/auto", "trustedrouter/auto:nitro",
            "parasail/liberty-2.0", "parasail/liberty-2.0:nitro", POLYPHEMUS_MODEL_ID} <= programs
    assert {"openai/gpt-4.1", "z-ai/glm-5.3", "trustedrouterx/auto", "openai/trustedrouter/auto", "parasail/liberty-2",
            "trustedrouter", ""} <= set(names) - programs
    assert len(programs) >= 15 and len(names) - len(programs) >= 20


def test_the_async_cases_cover_every_providers_candidates() -> None:
    """Every provider's Credits endpoint is a candidate the snapshot takes
    (shape B): a model resold by other providers, a provider's own model, a
    tiered endpoint, an anthropic/ model direct and resold by the two
    resellers relaying Anthropic-native usage (every candidate exclusive),
    several providers in one answer, and a stream of a resold model; a requested
    program or alias name, as the model or a fallback, is shape A (partner)
    in Python while the edge's evaluator passes it before the compose; a
    private tier basis candidate is shape A."""
    vectors = _load(ASYNC_CASES)
    by_name = {case["name"]: case for case in vectors["cases"]}
    snapshot_of = lambda name: json.loads(by_name[name]["expect"]["response"])["data"]["billing_snapshot"]  # noqa: E731
    providers_of = lambda name: Counter(c["provider"] for c in snapshot_of(name)["candidates"])  # noqa: E731
    conventions_of = lambda name: {(c["provider"], c["prompt_convention"]) for c in snapshot_of(name)["candidates"]}  # noqa: E731
    assert not any(":partner:z-ai/" in name for name in by_name)
    resold = providers_of("answer:async.B:resold:z-ai/glm-5.3")
    assert len(resold) >= 2 and "openai" not in resold and "anthropic" not in resold
    assert all(c["model_id"] == "z-ai/glm-5.3" for c in snapshot_of("answer:async.B:resold:z-ai/glm-5.3")["candidates"])
    open_weights = providers_of("answer:async.B:resold:openai/open-weights-fixture")
    assert set(open_weights) == {"together", "fireworks", "amazon-bedrock"}
    assert conventions_of("answer:async.B:resold:openai/open-weights-fixture") == {
        ("together", "includes_cache"), ("fireworks", "includes_cache"), ("amazon-bedrock", "includes_cache")}
    assert set(providers_of("answer:async.B:own_publisher:deepseek/deepseek-v4-flash")) == {"deepseek"}
    tiered = snapshot_of("answer:async.B:tiered:google/gemini-3.1-pro-preview")["candidates"]
    assert any(len(c["tiers"]) >= 2 for c in tiered) and {c["provider"] for c in tiered} == {"google-ai-studio"}
    assert conventions_of("answer:async.B:resold_claude:anthropic/claude-opus-fixture") == {
        ("anthropic", "excludes_cache"), ("google-vertex", "excludes_cache"), ("amazon-bedrock", "excludes_cache")}
    # Both conventions in one answer: the mixed-provider case (openai and anthropic).
    assert {convention for _p, convention in conventions_of("answer:async.B:mixed_provider:openai/gpt-4.1+anthropic/claude-sonnet-4.5")} == {
        "includes_cache", "excludes_cache"}
    several = providers_of("answer:async.B:several_providers:openai/gpt-4.1+z-ai/glm-5.3")
    assert "openai" in several and len(several) >= 3
    assert snapshot_of("answer:async.B:stream:resold:z-ai/glm-5.3") == snapshot_of("answer:async.B:resold:z-ai/glm-5.3")
    for name in ("pass:evaluate.pass:async.A:partner:trustedrouter/auto", "pass:evaluate.pass:async.A:partner:trustedrouter/zdr",
                 "pass:evaluate.pass:async.A:partner:fallback:openai/gpt-4.1+trustedrouter/auto",
                 "pass:evaluate.pass:async.A:partner:trustedrouter/auto:stream"):
        expect = by_name[name]["expect"]
        assert expect["outcome"] == "pass" and expect["reason"] == "evaluate.pass"
        assert expect["python"]["async_shape"] == "A"
        assert json.loads(expect["python"]["response"])["data"]["async_eligible"] is False
        body = json.loads(by_name[name]["request"]["body"])
        assert "trustedrouter/" in body["model"] or any("trustedrouter/" in m for m in body.get("models") or ())
    for name in ("answer:async.A:private_tier_basis:sakana-ai/fugu-ultra-v1.1",
                 "answer:async.A:private_tier_basis:openai/gpt-4.1+sakana-ai/fugu-ultra-v1.1"):
        data = json.loads(by_name[name]["expect"]["response"])["data"]
        assert data["async_eligible"] is False and "billing_snapshot" not in data
        assert any(c["endpoint_id"].startswith("sakana-ai/fugu-ultra-v1.1@sakana/") for c in data["route_candidates"])


def test_a_shape_b_snapshot_is_the_composed_candidates_epoch_prices() -> None:
    """What G15b rebuilds: the candidates kept, sorted by endpoint_id, each
    the snapshot's epoch price at the case's instant with billing_valid
    true, and the hash over the sorted-key encoding (§2.2, §3.2)."""
    vectors = _load(ASYNC_CASES)
    endpoints = _async_snapshot(vectors)
    answers = [case for case in vectors["cases"] if case["expect"].get("async_shape") == "B"]
    assert answers
    for case in answers:
        data = json.loads(case["expect"]["response"])["data"]
        snapshot = data["billing_snapshot"]
        canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        assert data["billing_snapshot_hash"] == hashlib.sha256(canonical.encode()).hexdigest(), case["name"]
        ids = [candidate["endpoint_id"] for candidate in snapshot["candidates"]]
        assert ids == sorted(ids) == sorted(c["endpoint_id"] for c in data["route_candidates"]), case["name"]
        for candidate in snapshot["candidates"]:
            endpoint = endpoints[candidate["endpoint_id"]]
            epoch = _epoch(endpoint, case["at_us"])
            assert epoch["billing_valid"] is True, case["name"]
            assert {k: candidate[k] for k in PRICE_FIELDS} == epoch["price"], case["name"]
            assert (candidate["provider"], candidate["model_id"], candidate["usage_type"]) == (
                endpoint["provider"], endpoint["model_id"], endpoint["usage_type"]), case["name"]
    mixed = [case for case in answers if ":mixed_provider:" in case["name"]]
    assert mixed and {c["provider"] for c in json.loads(mixed[0]["expect"]["response"])["data"]["billing_snapshot"][
        "candidates"]} == {"anthropic", "openai"}


def test_a_billing_valid_false_case_names_a_candidate_the_snapshot_refuses() -> None:
    vectors = _load(ASYNC_CASES)
    endpoints = _async_snapshot(vectors)
    cases = [case for case in vectors["cases"] if ":async.A:billing_valid_false:" in case["name"]]
    assert cases
    for case in cases:
        ids = [c["endpoint_id"] for c in json.loads(case["expect"]["response"])["data"]["route_candidates"]]
        assert [_epoch(endpoints[i], case["at_us"])["billing_valid"] for i in ids].count(False) == 1, case["name"]


def test_an_eligible_ticket_carries_the_requests_nonce() -> None:
    """The enclave binds async settlement only when the 200's invocation_nonce
    is the ticket's own claim. Python writes that member right after
    idempotent_replay when async_eligible is true, and leaves it out of a
    fresh answer otherwise: every ticketed golden is held to that, and the
    eligible ones exist, fresh, read back and for a stream."""
    eligible: list[str] = []
    for case in _load(ASYNC_CASES)["cases"]:
        expect = case["expect"]
        if expect.get("async_shape") != "C" or expect["outcome"] != "answer":
            continue
        data = json.loads(expect["response"])["data"]
        sent = json.loads(case["request"]["body"]).get("invocation_nonce")
        assert sent, case["name"]
        assert data["idempotent_replay"] is False, case["name"]
        ticket = json.loads(base64.urlsafe_b64decode(data["settlement_ticket"].split(".")[1] + "=="))
        assert ticket["invocation_nonce"] == sent and ticket["async_eligible"] is data["async_eligible"], case["name"]
        members = list(data)
        if data["async_eligible"]:
            eligible.append(case["name"])
            assert data["invocation_nonce"] == sent, case["name"]
            assert members.index("invocation_nonce") == members.index("idempotent_replay") + 1, case["name"]
            assert members.index("invocation_nonce") + 1 == members.index(
                "additional_cost_reservation_microdollars"), case["name"]
        else:
            assert "invocation_nonce" not in data, case["name"]
    assert eligible == ["answer:async.C:edge_tickets:eligible", "answer:async.C:edge_tickets:eligible:read_back",
                        "answer:async.C:edge_tickets:eligible:stream",
                        "answer:async.C:edge_tickets:image_input:eligible",
                        "answer:async.C:edge_tickets:image_input:eligible:responses",
                        "answer:async.C:edge_tickets:image_input:eligible:stream"]


def test_the_image_setting_changes_an_answers_async_members_alone() -> None:
    """The same request with an image, with async_settle_image_input off and
    on: Python's 200 is the same but for its ids, its timing and the members
    of async settle, so its models, prices and hold are the same."""
    by_name = {case["name"]: case for case in _load(ASYNC_CASES)["cases"]}
    off = by_name["answer:async.A:input_modalities:text+image"]
    on = by_name["answer:async.B:image_input:text+image"]
    assert json.loads(off["request"]["body"]) == json.loads(on["request"]["body"])
    before, after = (json.loads(case["expect"]["response"])["data"] for case in (off, on))
    per_request = {"authorization_id", "generation_id", "credit_reservation_id", "timing"}
    differing = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    assert differing - per_request == {"billing_snapshot", "billing_snapshot_hash"}


def test_an_async_stream_carries_the_same_members_as_without_stream() -> None:
    """Streams section 8.5.1: outside admission, Python's async members to an
    async-v1 stream are the same request's without stream (body.stream is
    read only into a ticket's claims); the stream's 200 differs from it only
    in its Stage D members, and its rows are a stream's."""
    by_name = {case["name"]: case for case in _load(ASYNC_CASES)["cases"]}
    plain = json.loads(by_name["answer:async.B:single:openai/gpt-4.1"]["expect"]["response"])["data"]
    streamed_bodies = [body for case in by_name.values() if (body := json.loads(case["request"]["body"])).get("stream") is True]
    assert len([body for body in streamed_bodies if body.get("route_type") != "messages"]) == 16
    # And for a leased answer's stream (G15 "Leased answers"): Python's
    # leased answer to it in a workspace admission covers is the same.
    for name in ("answer:async.B:stream", "pass:body.stream:async.B:member_absent", "answer:async.B:leased:stream",
                 "pass:body.stream:async.B:leased:member_absent"):
        expect = by_name[name]["expect"]
        streamed = json.loads((expect.get("shadow") or expect)["response"])["data"]
        assert streamed["stage_d"] == {"eligible": True, "reason": "ok"}, name
        for member in ("async_eligible", "billing_snapshot", "billing_snapshot_hash"):
            assert streamed[member] == plain[member], (name, member)
        ignored = {"authorization_id", "generation_id", "credit_reservation_id", "stage_d", "candidate_cost_reporting",
                   "candidate_prices", "cap_micro", "timing"}
        assert {k: v for k, v in streamed.items() if k not in ignored} == {
            k: v for k, v in plain.items() if k not in ignored}, name
        assert list(streamed).index("cap_micro") + 1 == list(streamed).index("async_eligible"), name
    # The same holds where the edge asks for the ticket: the stream's shape C
    # differs from the one without stream in its Stage D members and in the
    # ticket itself (its ids and its streamed claim).
    ticketed = json.loads(by_name["answer:async.C:edge_tickets"]["expect"]["response"])["data"]
    ticketed_stream = json.loads(by_name["answer:async.C:edge_tickets:stream"]["expect"]["response"])["data"]
    assert ticketed_stream["stage_d"] == {"eligible": True, "reason": "ok"}
    per_request = ignored | {"settlement_ticket", "settlement_status_url"}
    assert {k: v for k, v in ticketed_stream.items() if k not in per_request} == {
        k: v for k, v in ticketed.items() if k not in per_request}
    assert {k: v for k, v in ticketed.items() if k not in per_request} == {
        k: v for k, v in plain.items() if k not in per_request}
    assert list(ticketed_stream).index("cap_micro") + 1 == list(ticketed_stream).index("async_eligible")
    # And of a messages request, whose prices only a lease freezes, so that one
    # without has neither a snapshot nor a ticket (fast-admission-messages.md section 2).
    for name, leased in (("answer:async.B:messages", True), ("pass:key.key_cap:async.A:messages", False)):
        one, stream = (json.loads((expect.get("shadow") or expect)["response"])["data"]
                       for expect in (by_name[name]["expect"], by_name[f"{name}:stream"]["expect"]))
        assert (one["stage_d"]["reason"], stream["stage_d"]["reason"]) == ("not_streaming", "route"), name
        members = [member for member in one if member.startswith(("async_", "billing_snapshot", "settlement_"))]
        assert members == [member for member in stream if member.startswith(("async_", "billing_snapshot", "settlement_"))]
        assert members == (["async_eligible", "billing_snapshot", "billing_snapshot_hash"] if leased else ["async_eligible"]), name
        assert one["async_eligible"] is stream["async_eligible"] is False
    member_absent = by_name["pass:body.stream:async.B:member_absent"]["expect"]
    assert member_absent["python"]["leased"] and member_absent["shadow"]["status"] == 200
    shadow_row = json.loads(member_absent["shadow"]["authorization_row"]["payload"])
    assert shadow_row["heartbeat_seq"] == 0 and "billing_snapshot" not in shadow_row


def test_hosted_decide_vectors_are_the_real_app_answers():
    target = ROOT / "fastpath/testdata/authorize_hosted_decide_v1.json"
    result = subprocess.run(  # noqa: S603 - fixed local generator
        [sys.executable, str(GENERATOR), "--print", "hosted"],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, cwd=ROOT,
        capture_output=True, timeout=900, check=False,
    )
    assert result.returncode == 0, "hosted generator failed"
    assert target.read_bytes() == result.stdout, "hosted vectors are stale"
    cases = {case["name"]: case for case in json.loads(result.stdout)["cases"]}
    for name, case in cases.items():
        if case["expect"]["outcome"] == "answer":
            response = json.loads(case["expect"]["response"])["data"]
            assert response["stage_d"]["eligible"] is False
            if "settlement_ticket" in response:
                from trusted_router.detached_jws import b64decode
                claims = json.loads(b64decode(response["settlement_ticket"].split(".")[1]))
                assert claims["route_type"] == "decide" and claims["streamed"] is False
        if ":A:" in name:
            assert case["expect"]["async_shape"] == "A"
    for name in ("pass:hosted:stream", "pass:native:stream"):
        assert cases[name]["expect"]["python"]["async_shape"] == "B"


@pytest.mark.parametrize(
    "golden", sorted(path.name for path in (ROOT / "fastpath/testdata").glob("*.json")),
)
def test_no_golden_spells_a_schema_change_carrier(golden):
    """Every generated golden, not only the hosted one: any of them can hold a
    ticket or digest whose text spells a token of the carrier scan by chance."""
    from tests.conformance.spanner_schema_source import ddl_transport_matches

    text = (ROOT / "fastpath/testdata" / golden).read_text()
    spelled = [text.count("\n", 0, match.start()) + 1 for match in ddl_transport_matches(text)]
    assert not spelled, (
        f"lines {spelled} of fastpath/testdata/{golden} spell a carrier token inside generated "
        "text: change an input of that case in its generator and regenerate"
    )


def test_hosted_decide_nonce_passes_record_python_shapes():
    cases = {c["name"]: c for c in json.loads(
        (ROOT / "fastpath/testdata/authorize_hosted_decide_v1.json").read_text())["cases"]}
    for suffix, shape in (("absent", "A"), ("invalid", "A"), ("out_of_region", "B")):
        expect = cases[f"pass:hosted:nonce_{suffix}"]["expect"]
        assert expect["outcome"] == "pass"
        assert expect["reason"] == "compose.refused"
        assert expect["python"]["async_shape"] == shape
