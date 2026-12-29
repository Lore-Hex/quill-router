from __future__ import annotations

import copy
import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from trusted_router.config import Settings

from .deploy_script_harness import (
    PUBLIC_SURFACE_ROUTED_MAP,
    SCRIPT_FIXTURES,
    DeployScriptHarness,
    summarise,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = "scripts/deploy/public_surface.sh"
ROUTED_INGRESS = "internal-and-cloud-load-balancing"
REGIONS = {
    "us-central1",
    "us-east4",
    "europe-west4",
    "southamerica-east1",
}
PUBLIC_SA = "tr-public@quill-cloud-proxy.iam.gserviceaccount.com"
IMAGE = (
    "us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/"
    "trusted-router@sha256:" + "1" * 64
)
BASE_ENV = {
    "TR_ENVIRONMENT": "production",
    "TR_SERVICE_SURFACE": "public",
    "TR_GIFT_CARD_SALES_ENABLED": "false",
    "TR_JUICE_DESIGNS_ENABLED": "0",
    "TR_AUCTION_DOCS_ENABLED": "false",
    "TR_FASTPATH_SETTLE_FOLLOWUPS": "false",
    "TR_RELEASE": "cb16dcc",
    "TR_PUBLIC_SOURCE_COMMIT": "cb16dcc",
    "TR_TRUSTED_DOMAIN": "trustedrouter.com",
    "TR_TRUSTED_DOMAIN_ALIASES": "allyrouter.com,uptimerouter.com",
    "TR_API_BASE_URL": "https://api.trustedrouter.com/v1",
    "TR_SUPPORT_EMAIL": "help@trustedrouter.com",
    "TR_GCP_PROJECT_ID": "quill-cloud-proxy",
    "TR_REGIONS": "us-central1,us-east4,europe-west4,southamerica-east1",
    "TR_PRIMARY_REGION": "us-central1",
    "TR_SYNTHETIC_STATUS_PROBE_TYPES": (
        "gateway_authorize,gateway_settle,provider_fallback,openai_sdk_pong,responses_pong,confidential_alias_pong,trusted_alias_pong"
    ),
    "TR_STORAGE_BACKEND": "spanner-clickhouse",
    "TR_SPANNER_INSTANCE_ID": "trusted-router-nam6",
    "TR_SPANNER_DATABASE_ID": "trusted-router",
    "TR_SPANNER_POOL_SIZE": "8",
    "TR_GENERATION_RECORDS_ENABLED": "true",
    "TR_REQUEST_RECORD_WRITE_MODE": "typed",
    "TR_SETTLE_OUTBOX_ENABLED": "true",
    "TR_ANALYTICS_OUTBOX_ENABLED": "true",
    "GOOGLE_CLOUD_SPANNER_MULTIPLEXED_SESSIONS_FOR_RW": "true",
    # The status page this surface serves reports outbox freshness; without
    # this its store has no outbox object and publishes not_configured,
    # failing verify-cloud-complete stage (c) on every deploy.
    "TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED": "true",
    "TR_ENABLE_LIVE_PROVIDERS": "false",
    "TR_GOOGLE_OAUTH_LOGIN_AVAILABLE": "true",
    "TR_GITHUB_OAUTH_LOGIN_AVAILABLE": "true",
    "TR_TRUST_GCP_SOURCE_COMMIT": "source-commit",
    "TR_TRUST_GCP_IMAGE_REFERENCE": "gcp-image-reference",
    "TR_TRUST_GCP_IMAGE_DIGEST": "sha256:" + "2" * 64,
    "TR_TRUST_GCP_RELEASE_URL": (
        "https://trust.trustedrouter.com/trust/gcp-release.json"
    ),
    "TR_TRUST_GCP_RELEASE_FALLBACK_URLS": (
        "https://raw.githubusercontent.com/Lore-Hex/quill-cloud-proxy/"
        "main/trust-page/gcp-release.json"
    ),
    "TR_TRUST_AWS_RELEASE_URL": (
        "https://trust.trustedrouter.com/trust/aws-release.json"
    ),
    "TR_TRUST_AZURE_RELEASE_URL": (
        "https://trust.trustedrouter.com/trust/azure-release.json"
    ),
    "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL": "http://10.128.15.10:8123",
    "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_USER": "tr_control_read",
    "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_DATABASE": "tr",
}
EXPECTED_SECRETS = {
    "TR_ATTRIBUTION_COOKIE_KEY": "trustedrouter-attribution-cookie-key:latest",
    "TR_SENTRY_DSN": "trustedrouter-sentry-dsn:latest",
    "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_PASSWORD": (
        "trustedrouter-clickhouse-control-read-password:latest"
    ),
}
HARNESS_SECRET_VALUES = {
    "TR_ATTRIBUTION_COOKIE_KEY": "aDMnBV9nDwwAD1tr4MpooFMj7i8Kv6lB5Q9LTmrjTfc=",
}
FORBIDDEN_SECRET_FRAGMENTS = {
    "gift-card-keyring",
    "gateway",
    "stripe",
    "paypal",
    "observer",
    "ses",
    "byok",
    "oauth",
    "google-client",
    "github-client",
}


def _ingress_values(call: list[str]) -> list[str]:
    values = []
    for position, argument in enumerate(call):
        if argument == "--ingress" and position + 1 < len(call):
            values.append(call[position + 1])
        elif argument.startswith("--ingress="):
            values.append(argument.partition("=")[2])
    return values


def assert_public_ingress_never_widens(run) -> None:
    """No call in a public deploy may open the service around the balancer.

    Ingress is a setting of the service, so `all` even for seconds lets a direct
    caller reach the serving revision, which trusts the edge client-IP header.
    Every ingress write must be the load-balancer-only value, no YAML replace
    may carry another, no probe may need a direct run.app URL, and no printed
    recovery command may tell an operator to widen it.
    """
    for call in run.calls:
        joined = " ".join(call)
        if call[0] in {"gcloud", "gc"}:
            assert not ({"services", "replace"} <= set(call)), f"ingress widening risk: {joined}"
            for value in _ingress_values(call):
                assert value == ROUTED_INGRESS, f"ingress widened to {value!r}: {joined}"
        if call[0] == "curl":
            assert ".run.app" not in call[-1], f"ingress widening risk, direct probe: {joined}"
    assert not re.search(r"--ingress(=|\s+)all\b", run.stderr), (
        f"ingress widened in printed instructions: {run.stderr}"
    )


@pytest.fixture(autouse=True)
def _every_public_run_keeps_ingress_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Apply the widening guard to every public deploy any test here runs."""
    original = DeployScriptHarness.run

    def checked(self: DeployScriptHarness, script: str, **kwargs: object):
        run = original(self, script, **kwargs)
        if script == SCRIPT:
            assert_public_ingress_never_widens(run)
        return run

    monkeypatch.setattr(DeployScriptHarness, "run", checked)


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory) -> DeployScriptHarness:
    return DeployScriptHarness(tmp_path_factory.mktemp("public-deploy-harness"))


def _deploy_calls(run) -> list[list[str]]:
    return [
        call
        for call in run.calls
        if call[:4] == ["gcloud", "--project", "quill-cloud-proxy", "run"]
        and call[4:6] == ["deploy", "trusted-router-public"]
    ]


def _serialized_mapping(call: list[str], flag: str, delimiter: str) -> dict[str, str]:
    raw = call[call.index(flag) + 1]
    if flag == "--set-env-vars":
        assert raw.startswith("^|^")
        raw = raw.removeprefix("^|^")
    return {
        item.partition("=")[0]: item.partition("=")[2]
        for item in raw.split(delimiter)
    }


def _settings_kwargs(call: list[str]) -> dict[str, object]:
    kwargs: dict[str, object] = {
        name.removeprefix("TR_").lower(): value
        for name, value in _serialized_mapping(call, "--set-env-vars", "|").items()
    }
    for name, reference in _serialized_mapping(call, "--set-secrets", ",").items():
        secret_name = reference.partition(":")[0]
        kwargs[name.removeprefix("TR_").lower()] = HARNESS_SECRET_VALUES.get(
            name,
            f"harness-{secret_name}",
        )
    return kwargs


def test_public_deploy_pins_every_region_and_stage_contract(
    harness: DeployScriptHarness,
) -> None:
    # A control-plane account pin must not widen this surface's env allowlist.
    run = harness.run(
        SCRIPT, args=("routed",), extra_env={"TR_TRUST_STRIPE_ACCOUNT_ID": "acct_repository"}
    )
    assert run.returncode == 0, summarise(run)
    calls = _deploy_calls(run)
    assert len(calls) == 4
    assert {call[call.index("--region") + 1] for call in calls} == REGIONS

    expected_env = {**BASE_ENV, "TR_RATE_LIMIT_CLIENT_IP_MODE": "edge_header"}
    for call in calls:
        assert _serialized_mapping(call, "--set-env-vars", "|") == expected_env
        secrets = _serialized_mapping(call, "--set-secrets", ",")
        assert secrets == EXPECTED_SECRETS
        assert "TR_SENTRY_DSN" in secrets
        lowered = " ".join(f"{name}={value}" for name, value in secrets.items()).lower()
        assert all(fragment not in lowered for fragment in FORBIDDEN_SECRET_FRAGMENTS)
        assert _ingress_values(call) == [ROUTED_INGRESS]
        assert call[call.index("--service-account") + 1] == PUBLIC_SA
        assert call[call.index("--image") + 1] == IMAGE
        assert "--no-traffic" in call
        assert call[call.index("--format") + 1] == (
            "value(status.latestCreatedRevisionName)"
        )
        for flag, value in (
            ("--concurrency", "16"),
            ("--cpu", "1"),
            ("--memory", "2Gi"),
            ("--timeout", "60"),
            ("--max-instances", "20"),
            ("--min-instances", "2"),
            ("--network", "default"),
            ("--subnet", "default"),
            ("--vpc-egress", "private-ranges-only"),
        ):
            assert call[call.index(flag) + 1] == value


def test_exact_emitted_public_settings_validate_and_reject_control_secrets(
    harness: DeployScriptHarness,
) -> None:
    run = harness.run(SCRIPT, args=("routed",))
    assert run.returncode == 0, summarise(run)
    for call in _deploy_calls(run):
        kwargs = _settings_kwargs(call)
        settings = Settings(**kwargs)
        assert settings.service_surface == "public"
        assert "gateway_settle" in settings.synthetic_status_probe_types
        assert settings.internal_gateway_token is None
        assert settings.synthetic_monitor_api_key is None
        for forbidden_name, forbidden_value in (
            ("internal_gateway_token", "gateway-" + "g" * 32),
            ("gift_card_secret", "ab" * 32),
            ("stripe_secret_key", "sk_live_forbidden"),
            ("observer_internal_token", "observer-" + "o" * 32),
        ):
            with pytest.raises(
                ValidationError,
                match=f"unset TR_{forbidden_name.upper()} for TR_SERVICE_SURFACE=public",
            ):
                Settings(**kwargs, **{forbidden_name: forbidden_value})


def test_missing_runtime_service_account_fails_before_cloud_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = SCRIPT_FIXTURES[SCRIPT]
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        SCRIPT,
        replace(
            original,
            failures=(*original.failures, r"iam service-accounts describe"),
        ),
    )
    isolated = DeployScriptHarness(tmp_path / "missing-public-sa")

    run = isolated.run(SCRIPT, args=("routed",))

    assert run.returncode != 0
    assert "required public runtime service account" in run.stderr
    assert "roles/spanner.databaseReader" in run.stderr
    # Bigtable analytics are retired: no Bigtable role is part of the identity.
    assert "bigtable" not in run.stderr
    assert "trustedrouter-clickhouse-control-read-password" in run.stderr
    assert "roles/serviceusage.serviceUsageConsumer" in run.stderr
    mutating = ("create", "update", "deploy", "add-backend", "import")
    assert not any(any(part in mutating for part in call[1:]) for call in run.calls)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("TR_PUBLIC_CONCURRENCY", "0"),
        ("TR_PUBLIC_CONCURRENCY", "many"),
        ("TR_PUBLIC_MIN_INSTANCES", "-1"),
        ("TR_PUBLIC_MIN_INSTANCES", "1.5"),
    ],
)
def test_invalid_public_capacity_fails_before_cloud_mutation(
    tmp_path: Path,
    name: str,
    value: str,
) -> None:
    run = DeployScriptHarness(tmp_path / f"invalid-{name}-{value}").run(
        SCRIPT,
        args=("routed",),
        extra_env={name: value},
    )

    assert run.returncode != 0
    assert "must be a positive integer" in run.stderr
    assert not _deploy_calls(run)



@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("TR_STORAGE_BACKEND", "spanner-bigtable", "still runs TR_STORAGE_BACKEND=spanner-bigtable"),
    ],
)
def test_refuses_a_legacy_revision_that_still_uses_bigtable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
    message: str,
) -> None:
    # Bigtable analytics are retired: this surface follows a control-plane
    # revision that runs spanner-clickhouse. An older legacy revision means
    # the control plane deploys first.
    original = SCRIPT_FIXTURES[SCRIPT]
    responses: list[tuple[str, str]] = []
    for pattern, response in original.responses:
        if "revisions describe trusted-router-active" not in pattern:
            responses.append((pattern, response))
            continue
        revision = json.loads(response)
        for item in revision["spec"]["containers"][0]["env"]:
            if item.get("name") == name:
                item["value"] = value
        responses.append((pattern, json.dumps(revision, separators=(",", ":"))))
    monkeypatch.setitem(
        SCRIPT_FIXTURES,
        SCRIPT,
        replace(original, responses=tuple(responses)),
    )
    harness = DeployScriptHarness(tmp_path / "legacy-bigtable-public")

    run = harness.run(SCRIPT, args=("routed",))

    assert run.returncode != 0, summarise(run)
    assert message in run.stderr
    assert not _deploy_calls(run)


@pytest.mark.parametrize("control_value", ["true", "false"])
def test_pool_pages_are_up_exactly_while_the_control_plane_runs_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    control_value: str,
) -> None:
    original = SCRIPT_FIXTURES[SCRIPT]
    responses: list[tuple[str, str]] = []
    for pattern, response in original.responses:
        if "revisions describe trusted-router-active" in pattern:
            revision = json.loads(response)
            revision["spec"]["containers"][0]["env"] += [
                {"name": "TR_AUCTION_ENABLED", "value": control_value},
                {"name": "TR_AUCTION_DATABASE_URL", "value": "postgresql://not-for-this-service"},
                {"name": "TR_GIFT_CARD_SALES_ENABLED", "value": control_value},
                {"name": "TR_GIFT_CARD_SECRET", "value": "not-for-this-service"},
            ]
            response = json.dumps(revision, separators=(",", ":"))
        responses.append((pattern, response))
    monkeypatch.setitem(
        SCRIPT_FIXTURES, SCRIPT, replace(original, responses=tuple(responses))
    )

    run = DeployScriptHarness(tmp_path / "pool-pages").run(SCRIPT, args=("routed",))

    assert run.returncode == 0, summarise(run)
    deploys = _deploy_calls(run)
    assert deploys
    for call in deploys:
        (env,) = [arg for arg in call if "TR_SERVICE_SURFACE=public" in arg]
        pool = [item for item in env.split("|") if item.startswith("TR_AUCTION_")]
        assert pool == [f"TR_AUCTION_DOCS_ENABLED={control_value}"]
        gifts = [item for item in env.split("|") if item.startswith("TR_GIFT_CARD_")]
        assert gifts == [f"TR_GIFT_CARD_SALES_ENABLED={control_value}"]
        assert _serialized_mapping(call, "--set-secrets", ",") == EXPECTED_SECRETS


@pytest.mark.parametrize("control_value", ["true", "false"])
def test_the_fleet_page_reads_the_follow_ups_heartbeat_exactly_while_the_control_plane_beats_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    control_value: str,
) -> None:
    """The page is this service's, and a process lists that heartbeat only with the
    setting. It takes none of the fast path's others."""
    original = SCRIPT_FIXTURES[SCRIPT]
    responses: list[tuple[str, str]] = []
    for pattern, response in original.responses:
        if "revisions describe trusted-router-active" in pattern:
            revision = json.loads(response)
            revision["spec"]["containers"][0]["env"] += [
                {"name": "TR_FASTPATH_SETTLE_FOLLOWUPS", "value": control_value},
                {"name": "TR_FASTPATH_MARKED_SETTLES", "value": "true"},
                {"name": "TR_FASTPATH_SETTLE_MARK_PERCENT", "value": "10"},
                {"name": "TR_FASTPATH_MARKED_HEARTBEATS", "value": "true"},
                {"name": "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES", "value": "ws-one"},
                {"name": "TR_FASTPATH_HEARTBEAT_MARK_PERCENT", "value": "10"},
                {"name": "TR_FASTPATH_NOT_STREAMING_PERCENT", "value": "10"},
                {"name": "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING", "value": "true"},
                {"name": "TR_FASTPATH_MESSAGES_PERCENT", "value": "10"},
                {"name": "TR_FASTPATH_EDGE_SETTLE_MESSAGES", "value": "true"},
            ]
            response = json.dumps(revision, separators=(",", ":"))
        responses.append((pattern, response))
    monkeypatch.setitem(
        SCRIPT_FIXTURES, SCRIPT, replace(original, responses=tuple(responses))
    )

    run = DeployScriptHarness(tmp_path / "follow-ups").run(SCRIPT, args=("routed",))

    assert run.returncode == 0, summarise(run)
    deploys = _deploy_calls(run)
    assert deploys
    for call in deploys:
        (env,) = [arg for arg in call if "TR_SERVICE_SURFACE=public" in arg]
        fast = [item for item in env.split("|") if item.startswith("TR_FASTPATH_")]
        assert fast == [f"TR_FASTPATH_SETTLE_FOLLOWUPS={control_value}"]
        # The service starts with it: what a process that makes the checks must
        # have (the Stripe key, the mail's sender) is asked of no public one.
        settings = Settings(**_settings_kwargs(call))
        assert settings.service_surface == "public"
        assert settings.fastpath_settle_followups is (control_value == "true")
        assert settings.stripe_secret_key is None and not settings.fastpath_marked_settles
        assert not settings.fastpath_marked_heartbeats and settings.fastpath_heartbeat_mark_percent == 0
        assert settings.fastpath_not_streaming_percent == 0 and not settings.fastpath_edge_settle_not_streaming
        assert settings.fastpath_messages_percent == 0 and not settings.fastpath_edge_settle_messages


def _traffic_calls(run) -> list[list[str]]:
    return [
        call
        for call in run.calls
        if "run" in call and "services" in call and "update-traffic" in call
    ]


def _region_arg(call: list[str]) -> str:
    if "--region" in call:
        return call[call.index("--region") + 1]
    return next(item.removeprefix("--region=") for item in call if item.startswith("--region="))


def _lb_smoke_calls(run, path: str | None = None) -> list[list[str]]:
    """Smoke requests through the load balancer, optionally for one path."""
    calls = []
    for call in run.calls:
        if call[0] != "curl" or not call[-1].startswith("https://trustedrouter.com/"):
            continue
        url_path, _, query = call[-1].removeprefix("https://trustedrouter.com").partition("?")
        assert query.startswith("tr_deploy_smoke="), call
        if path is None or url_path == path:
            calls.append(call)
    return calls


def _candidate_readiness_calls(run) -> list[list[str]]:
    return [
        call
        for call in run.calls
        if call[0] == "gcloud"
        and call[1:4] == ["run", "revisions", "describe"]
        and call[4].startswith("trusted-router-public-candidate-")
    ]


def test_routed_healthy_smoke_promotes_each_region(tmp_path: Path) -> None:
    isolated = DeployScriptHarness(tmp_path / "healthy-routed-public")

    run = isolated.run(SCRIPT, args=("routed",))

    assert run.returncode == 0, summarise(run)
    promotes = [
        call
        for call in _traffic_calls(run)
        if any(item.startswith("--to-revisions=") for item in call)
    ]
    assert len(promotes) == 4
    assert {_region_arg(call) for call in promotes} == REGIONS
    for call in promotes:
        region = _region_arg(call)
        assert f"--to-revisions=trusted-router-public-candidate-{region}=100" in call
    assert run.public_ingress_state == {
        region: "internal-and-cloud-load-balancing" for region in REGIONS
    }
    # Nothing was widened, so nothing needs restricting afterwards.
    assert not [
        call for call in run.calls
        if call[0] == "gcloud" and "update" in call and "trusted-router-public" in call
    ]
    assert len(_candidate_readiness_calls(run)) == 4
    assert run.public_serving_state == {
        region: f"trusted-router-public-candidate-{region}" for region in REGIONS
    }
    # Each smoke request is a distinct cache key, so Cloud CDN cannot answer it.
    smoke_urls = [call[-1] for call in _lb_smoke_calls(run)]
    assert len(smoke_urls) == 4 * 3
    assert len(set(smoke_urls)) == len(smoke_urls)
    assert {path for path in ("/", "/status.json", "/robots.txt")} == {
        url.removeprefix("https://trustedrouter.com").partition("?")[0] for url in smoke_urls
    }


@pytest.mark.parametrize("fail_docs_smoke", [False, True])
def test_qualified_docs_image_uses_existing_smoke_and_rollback(tmp_path: Path, fail_docs_smoke: bool) -> None:
    isolated = DeployScriptHarness(tmp_path / "qualified-docs")
    docs_image = IMAGE.replace("1" * 64, "3" * 64)
    # Mock only external source/build qualification, tested independently in
    # test_public_docs_delivery. Execute the real deployment and rollback shell.
    isolated.write_script("scripts/deploy/public_docs.py",
                          "import sys\nassert sys.argv[1:] == ['candidate']\n"
                          f"print({'b' * 40!r}, {docs_image!r})\n")
    extra = {"TR_PUBLIC_DOCS_MANIFEST": "public-docs-input.json"}
    if fail_docs_smoke:
        extra.update(HARNESS_PUBLIC_SMOKE_FAIL_REGION="us-east4", HARNESS_PUBLIC_SMOKE_FAIL_PATH="/docs")
    run = isolated.run(SCRIPT, args=("routed",), extra_env=extra)
    calls = _deploy_calls(run)
    assert calls, summarise(run)
    for call in calls:
        assert call[call.index("--image") + 1] == docs_image
        env = _serialized_mapping(call, "--set-env-vars", "|")
        assert env["TR_RELEASE"] == BASE_ENV["TR_RELEASE"]
        assert env["TR_PUBLIC_SOURCE_COMMIT"] == "b" * 40
        assert "--no-traffic" in call
    assert _lb_smoke_calls(run, "/docs")
    if fail_docs_smoke:
        assert run.returncode != 0
        assert "rolled back current and all previously promoted regions" in run.stderr
        assert any("--to-revisions=trusted-router-public-active=100" in call for call in _traffic_calls(run))
    else:
        assert run.returncode == 0, summarise(run)
        assert len(calls) == 4
    assert not any("deploy" in call and "trusted-router" in call for call in run.calls)


def test_unqualified_docs_input_cannot_mutate_public_revisions(tmp_path: Path) -> None:
    isolated = DeployScriptHarness(tmp_path / "unqualified-docs")
    run = isolated.run(SCRIPT, args=("routed",), extra_env={"TR_PUBLIC_DOCS_MANIFEST": "untrusted.json"})
    assert run.returncode != 0
    assert "docs-only source/image qualification failed" in run.stderr
    assert not _deploy_calls(run)


def test_manual_routed_deploy_checks_public_source_before_any_mutation(tmp_path: Path) -> None:
    isolated = DeployScriptHarness(tmp_path / "manual-docs-floor")
    isolated.write_script("scripts/deploy/public_docs.py",
                          "import sys\n"
                          f"assert sys.argv[1:] == ['guard-source', '--source', {'b' * 40!r}, '--target', 'cb16dcc']\n"
                          "raise SystemExit('refused newer public source')\n")
    run = isolated.run(SCRIPT, args=("routed",), extra_env={"HARNESS_PUBLIC_SOURCE_COMMIT": "b" * 40})
    assert run.returncode != 0
    assert "refused newer public source" in run.stderr
    assert not _deploy_calls(run)
    assert not _traffic_calls(run)


def test_companion_stage_is_retired_and_mutates_nothing(tmp_path: Path) -> None:
    run = DeployScriptHarness(tmp_path / "retired-companion").run(
        SCRIPT, args=("companion",)
    )

    assert run.returncode == 2
    assert "companion stage is retired" in run.stderr
    assert not [call for call in run.calls if call[0] in {"gcloud", "curl"}]


def test_routed_narrows_a_region_left_at_the_retired_companion_stage(
    tmp_path: Path,
) -> None:
    isolated = DeployScriptHarness(tmp_path / "companion-to-routed-public")

    run = isolated.run(
        SCRIPT,
        args=("routed",),
        extra_env={"HARNESS_PUBLIC_INITIAL_INGRESS": "all"},
    )

    assert run.returncode == 0, summarise(run)
    first_deploy = _deploy_calls(run)[0]
    assert _ingress_values(first_deploy) == [ROUTED_INGRESS]
    assert run.public_ingress_state == {
        region: "internal-and-cloud-load-balancing" for region in REGIONS
    }


def test_retry_proceeds_from_a_companion_revision_behind_restricted_ingress(
    tmp_path: Path,
) -> None:
    # A failed deploy from a companion region rolls back to the companion
    # revision (untrusted client IP) but keeps ingress restricted. That is
    # safe, and the next deploy must accept it rather than block every retry.
    run = DeployScriptHarness(tmp_path / "narrowed-companion-retry").run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "HARNESS_PUBLIC_INITIAL_INGRESS": ROUTED_INGRESS,
            "HARNESS_PUBLIC_ACTIVE_MODE": "untrusted",
        },
    )

    assert run.returncode == 0, summarise(run)
    assert "cloud recovery state detected" not in run.stderr
    assert len(_deploy_calls(run)) == 4


def test_each_region_is_gated_by_readiness_before_traffic_and_the_balancer_after(
    tmp_path: Path,
) -> None:
    isolated = DeployScriptHarness(tmp_path / "gated-routed-public")

    run = isolated.run(SCRIPT, args=("routed",))

    assert run.returncode == 0, summarise(run)

    def first(after: int, *tokens: str) -> int:
        """Index of the first call after ``after`` that has every token."""
        return next(
            index for index, call in enumerate(run.calls)
            if index > after and all(token in call for token in tokens)
        )

    cursor = -1
    for region in ("us-central1", "us-east4", "europe-west4", "southamerica-east1"):
        deploy = first(cursor, "deploy", "trusted-router-public", region)
        readback = first(deploy, "describe", "trusted-router-public", f"--region={region}")
        tag = first(
            readback,
            f"--update-tags=public-revision-probe=trusted-router-public-candidate-{region}",
        )
        ready = first(tag, "describe", f"trusted-router-public-candidate-{region}")
        promote = first(ready, f"--to-revisions=trusted-router-public-candidate-{region}=100")
        smoke = first(promote, "curl")
        assert run.calls[smoke][-1].startswith("https://trustedrouter.com/")
        assert deploy < readback < tag < ready < promote < smoke
        cursor = smoke


def test_term_during_promotion_reports_and_restores_the_in_flight_region(
    tmp_path: Path,
) -> None:
    isolated = DeployScriptHarness(tmp_path / "interrupted-promotion")

    run = isolated.run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "HARNESS_PUBLIC_INITIAL_INGRESS": "internal-and-cloud-load-balancing",
            "HARNESS_PUBLIC_TERM_DURING_PROMOTE_REGION": "us-central1",
        },
    )

    assert run.returncode == 143
    assert "interrupted during promotion" in run.stderr
    assert "us-central1" in run.stderr
    assert "trusted-router-public-active" in run.stderr
    assert "trusted-router-public-candidate-us-central1" in run.stderr
    assert any(
        "--to-revisions=trusted-router-public-active=100" in call
        for call in _traffic_calls(run)
    )
    assert run.public_ingress_state["us-central1"] == (
        "internal-and-cloud-load-balancing"
    )


def test_term_before_promotion_moves_no_traffic(
    tmp_path: Path,
) -> None:
    isolated = DeployScriptHarness(tmp_path / "interrupted-smoke")

    run = isolated.run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "HARNESS_PUBLIC_INITIAL_INGRESS": (
                "internal-and-cloud-load-balancing"
            ),
            "HARNESS_PUBLIC_TERM_DURING_PROBE_TAG_REGION": "us-central1",
        },
    )

    assert run.returncode == 143
    assert "interrupted before traffic promotion" in run.stderr
    assert run.public_ingress_state["us-central1"] == (
        "internal-and-cloud-load-balancing"
    )
    assert not any(
        "--to-revisions=trusted-router-public-active=100" in call
        for call in _traffic_calls(run)
    )


def test_cloud_only_mid_promotion_state_is_reported_without_a_local_marker(
    tmp_path: Path,
) -> None:
    isolated = DeployScriptHarness(tmp_path / "cloud-only-mid-promotion")
    state_dir = tmp_path / "empty-local-state"

    run = isolated.run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "TR_PUBLIC_DEPLOY_STATE_DIR": str(state_dir),
            "HARNESS_PUBLIC_INITIAL_INGRESS": "all",
            "HARNESS_PUBLIC_INITIAL_PROBE_TAG_REGION": "us-central1",
        },
    )

    assert not (state_dir / "trusted-router-public.promotion-in-flight").exists()
    assert run.returncode != 0
    assert "cloud recovery state detected" in run.stderr
    assert "serving=trusted-router-public-active" in run.stderr
    assert "ingress=all" in run.stderr
    assert (
        "probe tag public-revision-probe="
        "trusted-router-public-candidate-us-central1"
    ) in run.stderr
    assert "--remove-tags=public-revision-probe" in run.stderr
    assert "--ingress internal-and-cloud-load-balancing" in run.stderr
    assert not _deploy_calls(run)


def test_probe_tag_cleanup_retries_a_transient_failure(tmp_path: Path) -> None:
    isolated = DeployScriptHarness(tmp_path / "transient-tag-cleanup")

    run = isolated.run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "HARNESS_PROBE_TAG_REMOVE_FAILURES": "1",
            "TR_PROBE_TAG_REMOVE_RETRY_SECONDS": "0",
        },
    )

    assert run.returncode == 0, summarise(run)
    remove_calls = [
        call
        for call in _traffic_calls(run)
        if "--remove-tags=public-revision-probe" in call
    ]
    assert len(remove_calls) == 5


def test_probe_tag_cleanup_permanent_failure_is_loud_and_nonzero(
    tmp_path: Path,
) -> None:
    isolated = DeployScriptHarness(tmp_path / "permanent-tag-cleanup")

    run = isolated.run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "HARNESS_PROBE_TAG_REMOVE_ALWAYS_FAIL": "1",
            "TR_PROBE_TAG_REMOVE_RETRY_SECONDS": "0",
        },
    )

    assert run.returncode != 0
    assert "probe tag public-revision-probe may still be addressable" in run.stderr
    assert (
        "gcloud run services update-traffic trusted-router-public "
        "--region=us-central1 --project=quill-cloud-proxy "
        "--remove-tags=public-revision-probe --quiet"
    ) in run.stderr
    remove_calls = [
        call
        for call in _traffic_calls(run)
        if "--remove-tags=public-revision-probe" in call
    ]
    assert len(remove_calls) == 6


def test_candidate_that_never_reports_ready_is_never_promoted(tmp_path: Path) -> None:
    run = DeployScriptHarness(tmp_path / "unready-candidate").run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "HARNESS_PUBLIC_CANDIDATE_NOT_READY_REGION": "us-central1",
            "TR_PUBLIC_READY_RETRY_SECONDS": "0",
        },
    )

    assert run.returncode != 0
    assert "routed public deploy failed in us-central1 at <readiness>" in run.stderr
    assert "FLEET IS SPLIT" not in run.stderr
    assert len(_candidate_readiness_calls(run)) == 12
    assert not any("candidate-us-central1=100" in " ".join(call) for call in _traffic_calls(run))
    assert not _lb_smoke_calls(run)
    assert len(_deploy_calls(run)) == 1


def test_readiness_is_polled_until_the_candidate_reports_ready(tmp_path: Path) -> None:
    run = DeployScriptHarness(tmp_path / "slow-candidate").run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "HARNESS_PUBLIC_CANDIDATE_PENDING_READS": "2",
            "TR_PUBLIC_READY_RETRY_SECONDS": "0",
        },
    )

    assert run.returncode == 0, summarise(run)
    assert len(_candidate_readiness_calls(run)) == 4 + 2


def test_ingress_that_does_not_read_back_stops_before_traffic(tmp_path: Path) -> None:
    # A deploy that left the service open (drift, or a platform that ignored
    # the flag) is caught by the read-back before the region goes further.
    run = DeployScriptHarness(tmp_path / "ingress-drift").run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "HARNESS_PUBLIC_INITIAL_INGRESS": "all",
            "HARNESS_PUBLIC_DEPLOY_IGNORES_INGRESS": "1",
        },
    )

    assert run.returncode != 0
    assert "routed public deploy failed in us-central1 at <ingress>" in run.stderr
    assert not _candidate_readiness_calls(run)
    assert not any("candidate-us-central1=100" in " ".join(call) for call in _traffic_calls(run))
    # The rollback narrows the region instead of restoring the recorded `all`.
    assert run.public_ingress_state["us-central1"] == ROUTED_INGRESS


def test_load_balancer_smoke_failure_rolls_back_the_promoted_region(
    tmp_path: Path,
) -> None:
    run = DeployScriptHarness(tmp_path / "failing-routed-public").run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "HARNESS_PUBLIC_SMOKE_FAIL_REGION": "us-central1",
            "HARNESS_PUBLIC_SMOKE_FAIL_PATH": "/robots.txt",
        },
    )

    assert run.returncode != 0
    assert "routed public deploy failed in us-central1 at /robots.txt" in run.stderr
    assert "got 500" in run.stderr
    assert "FLEET IS SPLIT" not in run.stderr
    assert "JSONDecodeError" not in run.stderr
    traffic = _traffic_calls(run)
    promote = next(i for i, c in enumerate(traffic) if "--to-revisions=trusted-router-public-candidate-us-central1=100" in c)
    assert any(
        "--to-revisions=trusted-router-public-active=100" in call and _region_arg(call) == "us-central1"
        for call in traffic[promote + 1:]
    )
    assert len(_deploy_calls(run)) == 1
    assert run.public_serving_state == {region: "trusted-router-public-active" for region in REGIONS}


def test_region_three_failure_restores_every_earlier_public_promotion(
    tmp_path: Path,
) -> None:
    run = DeployScriptHarness(tmp_path / "public-region-three-failure").run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "HARNESS_PUBLIC_SMOKE_FAIL_REGION": "europe-west4",
            "HARNESS_PUBLIC_SMOKE_FAIL_PATH": "/status.json",
        },
    )

    assert run.returncode != 0
    assert "FLEET IS SPLIT" not in run.stderr
    assert "JSONDecodeError" not in run.stderr
    traffic = _traffic_calls(run)
    for region in ("us-central1", "us-east4", "europe-west4"):
        assert any(
            _region_arg(call) == region
            and "--to-revisions=trusted-router-public-active=100" in call
            for call in traffic
        )
    assert len(_deploy_calls(run)) == 3
    assert run.public_serving_state == {region: "trusted-router-public-active" for region in REGIONS}


def test_restart_restores_every_public_region_from_durable_promotion_history(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "public-promotion-state"
    state_dir.mkdir()
    (state_dir / "trusted-router-public.promotion-history").write_text(
        "us-central1\ttrusted-router-public-active\t"
        "trusted-router-public-candidate-us-central1\t"
        "internal-and-cloud-load-balancing\n"
        "us-east4\ttrusted-router-public-active\t"
        "trusted-router-public-candidate-us-east4\t"
        "internal-and-cloud-load-balancing\n"
    )

    run = DeployScriptHarness(tmp_path / "public-restart-restore").run(
        SCRIPT,
        args=("routed",),
        extra_env={"TR_PUBLIC_DEPLOY_STATE_DIR": str(state_dir)},
    )

    assert run.returncode == 0, summarise(run)
    traffic = _traffic_calls(run)
    for region in ("us-central1", "us-east4"):
        assert any(
            _region_arg(call) == region
            and "--to-revisions=trusted-router-public-active=100" in call
            for call in traffic
        )
    assert not (state_dir / "trusted-router-public.promotion-history").exists()


def test_failed_public_fleet_restore_reports_every_exact_command(
    tmp_path: Path,
) -> None:
    run = DeployScriptHarness(tmp_path / "public-restore-failure").run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "HARNESS_PUBLIC_SMOKE_FAIL_REGION": "europe-west4",
            "HARNESS_PUBLIC_SMOKE_FAIL_PATH": "/status.json",
            "HARNESS_PUBLIC_RESTORE_FAIL_REGION": "us-east4",
        },
    )

    assert run.returncode != 0
    assert "FLEET IS SPLIT" in run.stderr
    for region in ("us-central1", "us-east4", "europe-west4"):
        assert (
            "gcloud --project quill-cloud-proxy run services update-traffic "
            f"trusted-router-public --region {region} "
            "--to-revisions=trusted-router-public-active=100 --quiet"
        ) in run.stderr
        assert (
            "gcloud --project quill-cloud-proxy run services update "
            f"trusted-router-public --region {region} "
            "--ingress internal-and-cloud-load-balancing --quiet"
        ) in run.stderr


def test_routed_transport_failure_retries_and_fails_safe(tmp_path: Path) -> None:
    isolated = DeployScriptHarness(tmp_path / "transport-routed-public")

    run = isolated.run(
        SCRIPT,
        args=("routed",),
        extra_env={"HARNESS_PUBLIC_SMOKE_TRANSPORT_PATH": "/status.json"},
    )

    assert run.returncode != 0
    assert len(_lb_smoke_calls(run, "/status.json")) == 3
    assert "inconclusive" in run.stderr
    assert any(
        "--to-revisions=trusted-router-public-active=100" in call
        and _region_arg(call) == "us-central1"
        for call in _traffic_calls(run)
    )


@pytest.mark.parametrize(
    ("state_file", "contents"),
    [
        # An in-flight marker left by the earlier version of this script,
        # interrupted while it held the region open.
        (
            "trusted-router-public.promotion-in-flight",
            "us-central1\ttrusted-router-public-active\tnone\tall\tingress-armed\n",
        ),
        # A promotion history whose region started from the companion stage.
        (
            "trusted-router-public.promotion-history",
            "us-central1\ttrusted-router-public-active\t"
            "trusted-router-public-candidate-us-central1\tall\n",
        ),
    ],
)
def test_recovery_narrows_and_never_restores_a_recorded_all(
    tmp_path: Path,
    state_file: str,
    contents: str,
) -> None:
    state_dir = tmp_path / "legacy-public-state"
    state_dir.mkdir()
    (state_dir / state_file).write_text(contents)

    run = DeployScriptHarness(tmp_path / "legacy-recovery").run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "TR_PUBLIC_DEPLOY_STATE_DIR": str(state_dir),
            "HARNESS_PUBLIC_INITIAL_INGRESS": "all",
        },
    )

    assert run.returncode == 0, summarise(run)
    recovery = next(
        call for call in run.calls
        if call[0] == "gcloud" and "update" in call and "trusted-router-public" in call
        and _region_arg(call) == "us-central1"
    )
    assert _ingress_values(recovery) == [ROUTED_INGRESS]
    assert run.calls.index(recovery) < run.calls.index(_deploy_calls(run)[0])
    assert not (state_dir / state_file).exists()
    assert run.public_ingress_state == {region: ROUTED_INGRESS for region in REGIONS}


#: Any spelling of "open this service's ingress to everyone".
_WIDENING = re.compile(
    r"--ingress(?:=|\s+)[\"']?all\b"
    r"|run\.googleapis\.com/ingress[\"']?\s*[:=]\s*[\"']?all\b"
    r"|\bINGRESS=[\"']?all\b"
)


def test_no_public_deploy_code_can_widen_ingress() -> None:
    """The execution guard above covers the paths tests reach; this covers text.

    Every file that names the public service is scanned for a widening
    spelling, and every ingress flag in the deploy script must name the one
    load-balancer-only value, so a restore of a recorded value cannot return.
    """
    offenders = []
    for root in (ROOT / "scripts", ROOT / ".github"):
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix in {".png", ".jpg", ".gz", ".jar"}:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if "trusted-router-public" not in text and "PUBLIC_SERVICE" not in text:
                continue
            offenders += [
                f"{path.relative_to(ROOT)}: {match.group(0)}"
                for match in _WIDENING.finditer(text)
            ]
    assert offenders == []

    script = (ROOT / SCRIPT).read_text(encoding="utf-8")
    flags = re.findall(r"--ingress(?:=|\s+)(\S+)", script)
    assert flags
    assert set(flags) <= {'"$PUBLIC_INGRESS"', "${PUBLIC_INGRESS}", ROUTED_INGRESS}, flags
    assert re.findall(r"^\s*PUBLIC_INGRESS=.*$", script, re.MULTILINE) == [
        f'PUBLIC_INGRESS="{ROUTED_INGRESS}"'
    ]


def test_static_guard_detects_each_widening_spelling() -> None:
    for spelling in (
        "--ingress all",
        "--ingress=all",
        '--ingress "all"',
        "run.googleapis.com/ingress: all",
        '"run.googleapis.com/ingress": "all"',
        "INGRESS=all",
    ):
        assert _WIDENING.search(spelling), spelling
    assert not _WIDENING.search("--ingress internal-and-cloud-load-balancing")
    assert not _WIDENING.search('--ingress "$PUBLIC_INGRESS"')


@pytest.mark.parametrize(
    ("name", "old", "new", "extra_env"),
    [
        (
            "candidate-deploy-opens-ingress",
            '    --ingress "$PUBLIC_INGRESS"\n    --service-account',
            "    --ingress all\n    --service-account",
            {},
        ),
        (
            "rollback-restores-recorded-ingress",
            '--ingress "$PUBLIC_INGRESS" --quiet >/dev/null; then\n'
            '      restore_failed=1\n    fi\n    active_json=""',
            '--ingress "${ORIGINAL_INGRESSES[$index]}" --quiet >/dev/null; then\n'
            '      restore_failed=1\n    fi\n    active_json=""',
            {
                "HARNESS_PUBLIC_INITIAL_INGRESS": "all",
                "HARNESS_PUBLIC_CANDIDATE_NOT_READY_REGION": "us-central1",
                "TR_PUBLIC_READY_RETRY_SECONDS": "0",
            },
        ),
    ],
)
def test_widening_guard_fails_a_script_that_opens_ingress(
    tmp_path: Path,
    name: str,
    old: str,
    new: str,
    extra_env: dict[str, str],
) -> None:
    """Prove the execution guard is not vacuous: a widening copy must trip it."""
    text = (ROOT / SCRIPT).read_text(encoding="utf-8")
    assert text.count(old) == 1, name
    isolated = DeployScriptHarness(tmp_path / name)
    isolated.write_script(SCRIPT, text.replace(old, new))

    with pytest.raises(AssertionError, match="ingress widened to 'all'"):
        isolated.run(SCRIPT, args=("routed",), extra_env=extra_env)


def test_restore_that_changes_nothing_is_reported_and_keeps_recovery_history(
    tmp_path: Path,
) -> None:
    # A traffic restore can report success yet leave the candidate serving.
    # The read-back must catch it, keep the durable history for the next run,
    # and print the exact commands, never claim a clean rollback.
    state_dir = tmp_path / "noop-restore-state"
    run = DeployScriptHarness(tmp_path / "noop-restore").run(
        SCRIPT,
        args=("routed",),
        extra_env={
            "TR_PUBLIC_DEPLOY_STATE_DIR": str(state_dir),
            "HARNESS_PUBLIC_SMOKE_FAIL_REGION": "europe-west4",
            "HARNESS_PUBLIC_SMOKE_FAIL_PATH": "/status.json",
            "HARNESS_PUBLIC_RESTORE_NOOP_REGION": "us-east4",
        },
    )

    assert run.returncode != 0
    assert "FLEET IS SPLIT" in run.stderr
    assert run.public_serving_state["us-east4"] == "trusted-router-public-candidate-us-east4"
    assert run.public_serving_state["us-central1"] == "trusted-router-public-active"
    assert run.public_serving_state["europe-west4"] == "trusted-router-public-active"
    assert (state_dir / "trusted-router-public.promotion-history").exists()


def test_smoke_setup_failure_after_promotion_rolls_back(tmp_path: Path) -> None:
    isolated = DeployScriptHarness(tmp_path / "smoke-setup-failure")
    # Fail only the smoke's temporary file; every other mktemp is real.
    real_mktemp = (isolated.bin / "mktemp").resolve()
    (isolated.bin / "mktemp").unlink()
    isolated.write_script(
        "../bin/mktemp",
        "#!/usr/bin/env bash\n"
        'case "$*" in *tr-public-smoke-*) exit 1 ;; esac\n'
        f'exec {str(real_mktemp)!r} "$@"\n',
    )

    run = isolated.run(SCRIPT, args=("routed",))

    assert run.returncode != 0
    assert "routed public deploy failed in us-central1 at <smoke>" in run.stderr
    assert "FLEET IS SPLIT" not in run.stderr
    assert not _lb_smoke_calls(run)
    assert run.public_serving_state == {region: "trusted-router-public-active" for region in REGIONS}


def test_truncated_response_is_not_a_pass(tmp_path: Path) -> None:
    # A 200 status line followed by a timeout is an incomplete transfer.
    run = DeployScriptHarness(tmp_path / "truncated-smoke").run(
        SCRIPT,
        args=("routed",),
        extra_env={"HARNESS_PUBLIC_SMOKE_TRUNCATED_PATH": "/status.json"},
    )

    assert run.returncode != 0
    assert len(_lb_smoke_calls(run, "/status.json")) == 3
    assert "transport inconclusive" in run.stderr
    assert "curl exit 28" in run.stderr
    assert run.public_serving_state == {region: "trusted-router-public-active" for region in REGIONS}


_BACKENDS = PUBLIC_SURFACE_ROUTED_MAP["defaultService"].rsplit("/", 1)[0] + "/"


def _host_matcher_default_is_control(url_map: dict) -> None:
    url_map["pathMatchers"][0]["defaultService"] = _BACKENDS + "trusted-router-control-backend"


def _status_json_rule_to_control(url_map: dict) -> None:
    url_map["pathMatchers"][0]["pathRules"].append(
        {"paths": ["/status.json"], "service": _BACKENDS + "trusted-router-control-backend"}
    )


def _catch_all_prefix_to_control(url_map: dict) -> None:
    url_map["pathMatchers"][0]["pathRules"].append(
        {"paths": ["/*"], "service": _BACKENDS + "trusted-router-control-backend"}
    )


def _host_unrouted_and_map_default_is_control(url_map: dict) -> None:
    url_map["hostRules"] = [rule for rule in url_map["hostRules"] if "trustedrouter.com" not in rule["hosts"]]
    url_map["defaultService"] = _BACKENDS + "trusted-router-control-backend"


def _wildcard_host_to_control_once_exact_rule_is_gone(url_map: dict) -> None:
    url_map["hostRules"] = [rule for rule in url_map["hostRules"] if "trustedrouter.com" not in rule["hosts"]]
    url_map["hostRules"].append({"hosts": ["*.com"], "pathMatcher": "exchange-nytex"})


def _route_rules_cannot_be_followed(url_map: dict) -> None:
    url_map["pathMatchers"][0]["routeRules"] = [{"priority": 1, "service": _BACKENDS + "trusted-router-public-backend"}]


@pytest.mark.parametrize(
    "mutate",
    [
        _host_matcher_default_is_control,
        _status_json_rule_to_control,
        _catch_all_prefix_to_control,
        _host_unrouted_and_map_default_is_control,
        _wildcard_host_to_control_once_exact_rule_is_gone,
        _route_rules_cannot_be_followed,
    ],
)
def test_smoke_paths_must_reach_the_public_backend_before_any_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutate,
) -> None:
    # Otherwise the load-balancer smoke would check some other backend and
    # pass every candidate.
    url_map = copy.deepcopy(PUBLIC_SURFACE_ROUTED_MAP)
    mutate(url_map)
    original = SCRIPT_FIXTURES[SCRIPT]
    responses = tuple(
        (pattern, json.dumps(url_map) if "url-maps describe" in pattern else response)
        for pattern, response in original.responses
    )
    monkeypatch.setitem(SCRIPT_FIXTURES, SCRIPT, replace(original, responses=responses))

    run = DeployScriptHarness(tmp_path / mutate.__name__).run(SCRIPT, args=("routed",))

    assert run.returncode != 0
    assert "refusing to deploy" in run.stderr
    assert not _deploy_calls(run)
    assert not _traffic_calls(run)


def test_more_specific_rules_and_wildcards_elsewhere_do_not_block_the_smoke(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fixture already routes /v1/* to the control backend; a docs run adds
    # /health and /ready, which must still resolve to the matcher's default.
    url_map = copy.deepcopy(PUBLIC_SURFACE_ROUTED_MAP)
    url_map["pathMatchers"][0]["pathRules"].append(
        {"paths": ["/v1/health", "/docs/internal/*"], "service": _BACKENDS + "trusted-router-control-backend"}
    )
    # An exact host rule beats a wildcard that would send the host elsewhere.
    url_map["hostRules"].append({"hosts": ["*.com"], "pathMatcher": "exchange-nytex"})
    original = SCRIPT_FIXTURES[SCRIPT]
    responses = tuple(
        (pattern, json.dumps(url_map) if "url-maps describe" in pattern else response)
        for pattern, response in original.responses
    )
    monkeypatch.setitem(SCRIPT_FIXTURES, SCRIPT, replace(original, responses=responses))

    run = DeployScriptHarness(tmp_path / "specific-rules").run(SCRIPT, args=("routed",))

    assert run.returncode == 0, summarise(run)
