import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from scripts.check_price_coverage import (
    _DISCOVERABLE_MANIFEST_PROVIDERS,
    _GLM_DISCOVERABLE_PROVIDER_APIS,
    _OPTIONAL_STALE_MANIFEST_PROVIDER_SLUGS,
)
from tests import wif_tiers
from tests.deploy_script_harness import SCRIPT_FIXTURES, DeployScriptHarness, summarise
from trusted_router.config import Settings
from trusted_router.enclave_regions import (
    ENCLAVE_REGIONS,
    ENCLAVE_REGIONS_WITHOUT_LOCAL_CONTROL_PLANE,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("incoming", ["acct_repository", "", None])
@pytest.mark.parametrize("serving", ["acct_serving", "", None])
@pytest.mark.parametrize("region", ["us-central1", "europe-west4", "us-east4", "southamerica-east1"])
def test_rollout_stripe_account_override_and_preservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    incoming: str | None,
    serving: str | None,
    region: str,
) -> None:
    script = "scripts/deploy/rollout.sh"
    fixture = SCRIPT_FIXTURES[script]
    responses = []
    for pattern, reply in fixture.responses:
        if "run revisions describe trusted-router-active" in pattern:
            revision = json.loads(reply)
            if serving is not None:
                revision["spec"]["containers"][0]["env"].append(
                    {"name": "TR_TRUST_STRIPE_ACCOUNT_ID", "value": serving}
                )
            reply = json.dumps(revision)
        responses.append((pattern, reply))
    monkeypatch.setitem(
        SCRIPT_FIXTURES, script, replace(fixture, responses=tuple(responses))
    )
    # Match the workflow's one-region-per-process rollout invocation. The
    # harness argv recorder does not serialize concurrent CLI writers.
    env = {"TR_DEPLOY_TARGET_REGIONS": region}
    if incoming is not None:
        env["TR_TRUST_STRIPE_ACCOUNT_ID"] = incoming
    run = DeployScriptHarness(tmp_path).run(script, extra_env=env)
    assert run.returncode == 0, summarise(run)
    deploys = [
        call for call in run.calls
        if call[:6] == ["gcloud", "--project", "quill-cloud-proxy", "run", "deploy", "trusted-router"]
    ]
    assert len(deploys) == 1
    assert deploys[0][deploys[0].index("--region") + 1] == region
    for call in deploys:
        # These are the candidate revisions the workflow subsequently ramps.
        assert "--no-traffic" in call
        raw = call[call.index("--set-env-vars") + 1]
        assert raw.startswith("^|^")
        emitted = dict(item.split("=", 1) for item in raw.removeprefix("^|^").split("|"))
        assert emitted["TR_TRUST_STRIPE_ACCOUNT_ID"] == (incoming or serving or "")
    # An ordinary release must not resolve a missing pin by contacting Stripe.
    assert not any("https://api.stripe.com/v1/account" in call for call in run.calls)


def test_top_level_deploy_passes_spanner_config_to_unshared_migration() -> None:
    deploy = (ROOT / "scripts/deploy-gcp.sh").read_text()

    assert 'source "${SCRIPT_DIR}/deploy/_lib.sh"' in deploy
    assert 'GCP_PROJECT_ID="$PROJECT_ID" \\\n' in deploy
    assert 'SPANNER_INSTANCE_ID="$SPANNER_INSTANCE_ID" \\\n' in deploy
    assert 'SPANNER_DATABASE_ID="$SPANNER_DATABASE_ID" \\\n' in deploy
    assert 'bash "${SCRIPT_DIR}/deploy/migrate_typed_counters.sh"' in deploy


def test_guarded_deploy_applies_clickhouse_delivery_schemas_before_rollout() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text()

    generation = "scripts/deploy/migrate_generation_records.sh --apply"
    provider_outbox = "scripts/deploy/migrate_analytics_outbox.sh"
    operational_outbox = "scripts/deploy/migrate_operational_analytics_outbox.sh"
    async_admission = "scripts/deploy/migrate_async_settle_admission.sh"
    rollout = "bash scripts/deploy/rollout.sh"
    assert generation in workflow
    assert provider_outbox in workflow
    assert async_admission in workflow
    assert operational_outbox in workflow
    assert workflow.index(generation) < workflow.index(rollout)
    assert workflow.index(provider_outbox) < workflow.index(rollout)
    assert workflow.index(operational_outbox) < workflow.index(async_admission) < workflow.index(rollout)


def test_legacy_combined_rollout_requires_and_emits_the_workflow_opt_in() -> None:
    rollout_path = ROOT / "scripts/deploy/rollout.sh"
    rollout = rollout_path.read_text(encoding="utf-8")
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")

    env = os.environ.copy()
    env.pop("TR_ALLOW_DEPLOYED_COMBINED_SURFACE", None)
    rejected = subprocess.run(  # noqa: S603 - fixed repo-owned script
        ["bash", str(rollout_path)],  # noqa: S607 - fixed interpreter
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rejected.returncode != 0
    assert (
        "refusing legacy combined rollout: set "
        "TR_ALLOW_DEPLOYED_COMBINED_SURFACE=true" in rejected.stderr
    )

    env_vars = rollout.split("ENV_VARS=(", 1)[1].split("\n)", 1)[0]
    assert '"TR_SERVICE_SURFACE=combined"' in env_vars
    assert (
        '"TR_ALLOW_DEPLOYED_COMBINED_SURFACE=${ALLOW_DEPLOYED_COMBINED_SURFACE}"'
        in env_vars
    )
    assert '"TR_RATE_LIMIT_ENABLED=true"' in env_vars
    assert '"TR_RATE_LIMIT_CLIENT_IP_MODE=ingress_edge_header"' in env_vars
    assert 'TR_ALLOW_DEPLOYED_COMBINED_SURFACE: "true"' in workflow
    assert "#712" in rollout
    assert "#712" in workflow


def test_deploys_take_the_signup_credit_and_fee_uplift_from_settings() -> None:
    """The Settings defaults are the only copy of these money values. A deploy
    that restated one could drift from the default every other cloud and
    surface runs, so no deploy script or workflow may set either variable."""
    money_defaults = (
        "TR_SIGNUP_TRIAL_CREDIT_MICRODOLLARS",
        "TR_STRIPE_PAYPAL_FEE_MULTIPLIER_BASIS_POINTS",
    )
    deploy_files = [
        *sorted((ROOT / "scripts").rglob("*.sh")),
        *sorted((ROOT / "scripts").rglob("*.py")),
        *sorted((ROOT / ".github" / "workflows").glob("*.yml")),
        *sorted((ROOT / "infra").rglob("*.tf")),
    ]
    for helper in ("rollout.sh", "cloud_rollout.py", "prepare_ecs_release.py"):
        assert ROOT / "scripts" / "deploy" / helper in deploy_files, helper
    overrides = [
        f"{path.relative_to(ROOT)}: {name}"
        for path in deploy_files
        for name in money_defaults
        if name in path.read_text(encoding="utf-8")
    ]
    assert overrides == [], "change the Settings default (config.py / money.py), not a deploy"


def test_signup_credit_default_is_a_non_negative_grant() -> None:
    assert Settings.model_fields["signup_trial_credit_microdollars"].default >= 0
    with pytest.raises(ValidationError, match="cannot be negative"):
        Settings(_env_file=None, signup_trial_credit_microdollars=-1)  # type: ignore[call-arg]


def test_deploy_renders_only_the_kept_spend_lease_settings() -> None:
    # The spend-lease and regional-quota pilots are removed (2026-09). Two
    # names outlive them: the authorize-time billing-pause gate, named before
    # the removal, and the Stage D accepted-digest allowlist.
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()
    env_vars = rollout.split("ENV_VARS=(", 1)[1].split("\n)", 1)[0]

    assert '"TR_SPEND_LEASE_TRUST_ELIGIBILITY_ENABLED=true"' in env_vars
    assert '"TR_SPEND_LEASE_ACCEPTED_GCP_IMAGE_DIGESTS="' in env_vars
    rendered = set(
        re.findall(
            r'"((?:TR_SPEND_LEASE|TR_REGIONAL_QUOTA|REGIONAL_QUOTA)_[A-Z0-9_]+)=',
            env_vars,
        )
    )
    assert rendered == {
        "TR_SPEND_LEASE_TRUST_ELIGIBILITY_ENABLED",
        "TR_SPEND_LEASE_ACCEPTED_GCP_IMAGE_DIGESTS",
    }


def test_deploy_removes_only_explicitly_missing_optional_secrets() -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()

    mandatory_block = rollout.split("SECRET_ENVS=(", 1)[1].split(")", 1)[0]
    assert "TR_OPERATOR_TOKEN=trustedrouter-operator-token:latest" not in mandatory_block
    assert (
        'add_secret_env_if_exists "TR_OPERATOR_TOKEN" '
        '"trustedrouter-operator-token"' in rollout
    )
    assert "TR_GOOGLE_ADS_CONVERSION_FEED_PASSWORD" not in mandatory_block
    assert (
        "REMOVE_SECRET_ENVS=(\n"
        '  "TR_GOOGLE_ADS_CONVERSION_FEED_PASSWORD"\n'
        '  "TR_OPS_CHAT_WEBHOOK_SECRET"\n'
        '  "TR_LIGHTNING_FUNDING_TOKEN"\n'
        ")\n"
    ) in rollout
    assert "trustedrouter-google-ads-conversion-feed-password" not in rollout
    assert "gc secrets list --format='value(name)'" in rollout
    assert 'grep -Fxq -- "$secret_name" <<<"$OPTIONAL_SECRET_NAMES"' in rollout
    assert "cannot list optional secret inventory" in rollout
    assert 'gc secrets describe "$secret_name"' not in rollout
    assert 'REMOVE_SECRET_ENVS+=("${env_name}")' in rollout
    assert 'REMOVE_SECRETS_ARGS=(--remove-secrets ' in rollout
    assert '"${REMOVE_SECRETS_ARGS[@]}"' in rollout


def test_deploy_removes_retired_lightning_funding_without_rebinding_it() -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text().replace("\\\n", "")
    retired = "TR_LIGHTNING_FUNDING_TOKEN"
    removal_block = rollout.split("REMOVE_SECRET_ENVS=(", 1)[1].split(")", 1)[0]
    assert f'"{retired}"' in removal_block

    optional_calls = re.findall(r"^\s*add_secret_env_if_exists\s+([^\n]+)", rollout, re.M)
    secret_arrays = re.findall(r"^\s*SECRET_ENVS\+?=\((.*?)\)", rollout, re.M | re.S)
    assert optional_calls
    assert secret_arrays
    assert all(retired not in call for call in optional_calls)
    assert all(retired not in array for array in secret_arrays)


def test_deploy_keeps_retired_user_models_disabled() -> None:
    """Disable dispatch even if an older binary is used during rollback."""
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()

    assert '"TR_USER_MODELS_DISPATCH_ENABLED=false"' in rollout
    internal = (ROOT / "scripts/deploy/internal_surface.sh").read_text()
    assert '"TR_USER_MODELS_DISPATCH_ENABLED=false"' in internal


def test_deploy_wires_veriff_config_and_secrets() -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()
    secrets = (ROOT / "scripts/deploy/secrets.sh").read_text()

    # A PAIR that must agree: enabling the custom-model gate without a
    # reachable Veriff would 403 every create/edit with an unsatisfiable
    # requirement. Activated together 2026-08-16 (secrets exist); if either
    # ever flips back, the other must flip with it in the same commit.
    veriff_enabled = '"TR_VERIFF_ENABLED=true"' in rollout
    gate_enabled = '"TR_CUSTOM_MODELS_REQUIRE_VERIFICATION=true"' in rollout
    assert veriff_enabled == gate_enabled, (
        "TR_VERIFF_ENABLED and TR_CUSTOM_MODELS_REQUIRE_VERIFICATION must flip together"
    )
    assert veriff_enabled, "identity verification is meant to be live in prod"
    assert '"TR_VERIFF_BASE_URL=https://stationapi.veriff.com"' in rollout
    assert (
        'add_secret_env_if_exists "TR_VERIFF_API_KEY" "trustedrouter-veriff-api-key"'
        in rollout
    )
    assert "TR_VERIFF_SHARED_SECRET_KEY" in rollout
    assert '"VERIFF_API_KEY" "trustedrouter-veriff-api-key"' in secrets
    assert "VERIFF_SHARED_SECRET_KEY" in secrets
    assert 'grant_tr_deploy_secret_access "trustedrouter-veriff-api-key"' in secrets
    assert (
        'grant_tr_deploy_secret_access "trustedrouter-veriff-shared-secret-key"'
        in secrets
    )


def test_all_attested_control_plane_regions_remain_warm() -> None:
    library = (ROOT / "scripts/deploy/_lib.sh").read_text()
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()

    # The invariant, not a frozen list. This asserted the exact three region
    # strings until 2026-09-04, so retiring southamerica-east1 failed the test
    # for naming a different set rather than for leaving a region cold -- which
    # is the only thing the test is named for. A golden string also passes
    # happily when a region is added to TR_REGIONS alone, which is the actual
    # defect: an attested region advertised at api-<region>.quillrouter.com
    # with min_scale=0 behind it.
    def _default(name: str) -> str:
        match = re.search(rf'^{name}="\$\{{{name}:-([^}}]*)\}}"', library, re.M)
        assert match is not None, f"{name} default not found in _lib.sh"
        return match.group(1)

    # The shell reads this inventory; deploy execution tests cover that wiring.
    attested = ENCLAVE_REGIONS
    gateway_only = ENCLAVE_REGIONS_WITHOUT_LOCAL_CONTROL_PLANE
    control_plane = [r for r in _default("TR_CONTROL_PLANE_REGIONS").split(",") if r]
    warm = [r for r in _default("TR_WARM_REGIONS").split(",") if r]
    minimums = dict(
        entry.split("=", 1)
        for entry in _default("TR_CLOUD_RUN_MIN_INSTANCES_BY_REGION").split(",")
        if entry
    )

    assert attested, "TR_REGIONS must name at least one attested region"
    # "Attested" stopped implying "has a Cloud Run region" when us-west1 was
    # added as a gateway-only region: its gateway reaches the control plane
    # through the global load balancer. The invariant is therefore stated per
    # kind, and the gateway-only kind is an explicit, attested set -- a typo
    # there must not be able to excuse a real region from the warm check.
    assert gateway_only <= set(attested), (
        "a region without a local control plane must still be an attested region: "
        f"{sorted(gateway_only - set(attested))}"
    )
    with_local_control_plane = [r for r in attested if r not in gateway_only]
    assert with_local_control_plane, "no attested region has a local control plane"
    for region in with_local_control_plane:
        assert region in control_plane, (
            f"attested region {region} claims a local control plane but is not in "
            "TR_CONTROL_PLANE_REGIONS"
        )
        assert region in warm, f"attested region {region} is not in TR_WARM_REGIONS"
        assert region in minimums, f"attested region {region} has no min-instances entry"
        assert int(minimums[region]) >= 1, f"attested region {region} is allowed to scale to zero"
    # The other direction, and the reason the set above exists. Making a
    # gateway-only region pass the old "every attested region is warm" check
    # took nothing more than a warm or min-instances entry for a Cloud Run
    # service that does not exist: inert, and it reads as capacity we run.
    for region in sorted(gateway_only):
        assert region not in control_plane, (
            f"{region} is declared gateway-only but is in TR_CONTROL_PLANE_REGIONS"
        )
        assert region not in warm, f"{region} is declared gateway-only but is in TR_WARM_REGIONS"
        assert region not in minimums, (
            f"{region} is declared gateway-only but has a min-instances entry"
        )
    # And nothing is kept warm that we no longer serve.
    for region in warm:
        assert region in attested, f"{region} is warmed but is not an attested region"
    # São Paulo has no enclave, but is the explicitly warm gateway billing
    # failover. Other non-attested entries still need an inventory decision.
    billing_failover = "southamerica-east1"
    assert billing_failover in control_plane
    assert int(minimums[billing_failover]) >= 2
    for region in minimums:
        assert region in {*attested, billing_failover}, (
            f"{region} has a min-instances entry but serves neither an enclave nor billing failover"
        )
    assert 'TR_CLOUD_RUN_CONCURRENCY="${TR_CLOUD_RUN_CONCURRENCY:-16}"' in library
    assert 'TR_SPANNER_POOL_SIZE="${TR_SPANNER_POOL_SIZE:-8}"' in library
    assert '--concurrency "$TR_CLOUD_RUN_CONCURRENCY"' in rollout
    assert '--min "$min_instances"' in rollout
    assert 'local revision_min_instances="default"' in rollout
    # The warm primer, not the full service minimum: matching service min made
    # the no-traffic deploy wait for that many Ready instances (us-east4 pins
    # 8; the warm step ran 7m37). The primer caps at min(2, service minimum).
    assert 'prewarm_floor="${TR_CLOUD_RUN_PREWARM_MIN_INSTANCES:-2}"' in rollout
    assert "cloud_run_candidate_min_instances()" in rollout
    assert (
        'revision_min_instances="$(cloud_run_candidate_min_instances '
        '"$min_instances")"'
        in rollout
    )
    assert (
        'warm_min_instances="$(cloud_run_candidate_min_instances '
        '"$warm_service_min_instances")"'
        in rollout
    )
    assert '--min-instances "$revision_min_instances"' in rollout
    assert '"TR_SPANNER_POOL_SIZE=${TR_SPANNER_POOL_SIZE}"' in rollout


def test_rollout_preserves_operator_pins_from_the_active_traffic_revision() -> None:
    # The resolver helpers live in a side-effect-free file that _lib.sh sources;
    # tests/shell/test_active_revision.sh executes them against a stubbed gcloud.
    library = (ROOT / "scripts/deploy/_active_revision.sh").read_text()
    assert 'source "${_TR_LIB_DIR}/_active_revision.sh"' in (
        ROOT / "scripts/deploy/_lib.sh"
    ).read_text()
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()
    internal = (ROOT / "scripts/deploy/internal_surface.sh").read_text()
    public = (ROOT / "scripts/deploy/public_surface.sh").read_text()

    # The shared resolver describes the one 100%-traffic revision, never the
    # latest candidate or the service template: after a rollback those point
    # at the rejected revision while traffic serves the safe predecessor.
    assert "active_revision_json() {" in library
    assert "revision_env() {" in library
    assert 'service.get("status", {}).get("traffic", [])' in library
    assert "latestCreatedRevisionName" in library
    assert "latestReadyRevisionName" in library
    assert (
        'PRIMARY_REVISION_JSON="$(active_revision_json "$TR_PRIMARY_REGION" true)"'
        in rollout
    )
    assert 'read_primary_revision_env TR_TRUST_STRIPE_ACCOUNT_ID ""' in rollout
    # Both split surfaces derive their configuration through the same helper,
    # sourced from the shared library.
    for surface in (internal, public):
        assert 'source "${SCRIPT_DIR}/_lib.sh"' in surface
        assert 'active_revision_json "$TR_PRIMARY_REGION" false' in surface
    # The image is pinned to its immutable digest before any revision exists.
    assert "resolve_image_digest() {" in library
    assert "\nresolve_image_digest\n" in rollout


def test_deploy_preserves_request_record_mode_without_silent_legacy_fallback() -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()

    assert '--format=json 2>/dev/null' in rollout
    assert 'select(.name == "TR_REQUEST_RECORD_WRITE_MODE")' in rollout
    assert 'cannot determine TR_REQUEST_RECORD_WRITE_MODE' in rollout
    assert '*) REQUEST_RECORD_WRITE_MODE="legacy"' not in rollout
    assert "[?name='TR_REQUEST_RECORD_WRITE_MODE']" not in rollout


def test_deploy_provider_secrets_include_priced_glm52_backends() -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()
    secrets = (ROOT / "scripts/deploy/secrets.sh").read_text()

    expected = {
        "DEEPINFRA_API_KEY": "trustedrouter-deepinfra-api-key",
        "FIREWORKS_API_KEY": "trustedrouter-fireworks-api-key",
        "NOVITA_API_KEY": "trustedrouter-novita-api-key",
        "BASETEN_API_KEY": "trustedrouter-baseten-api-key",
        "TELNYX_API_KEY": "trustedrouter-telnyx-api-key",
        "THINKING_MACHINES_API_KEY": "trustedrouter-thinking-machines-api-key",
        "WAFER_API_KEY": "trustedrouter-wafer-api-key",
        "CRUSOE_API_KEY": "trustedrouter-crusoe-api-key",
        "MAKORA_API_KEY": "trustedrouter-makora-api-key",
    }
    for env_name, secret_name in expected.items():
        assert f'add_secret_env_if_exists "{env_name}" "{secret_name}"' in rollout
        assert f'ensure_secret_from_env_file "{env_name}" "{secret_name}"' in secrets


def test_deploy_prefers_explicit_google_ai_studio_key() -> None:
    secrets = (ROOT / "scripts/deploy/secrets.sh").read_text()

    assert (
        'ensure_secret_from_env_file "GOOGLE_AI_STUDIO_KEY" '
        '"trustedrouter-gemini-api-key" "GEMINI_API_KEY"'
    ) in secrets
    assert 'for alias in "$@"; do' in secrets
    assert 'value="${!alias:-}"' in secrets


def test_deploy_wires_athena_worker_prompt_secret() -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()
    secrets = (ROOT / "scripts/deploy/secrets.sh").read_text()

    assert "ATHENA_PROMPTS_FILE" in secrets
    assert (
        'ensure_secret_from_prompt_file "trustedrouter-athena-worker-prompt-v1" '
        '"$ATHENA_PROMPTS_FILE" "Worker Prompt V1"'
    ) in secrets
    assert (
        'add_secret_env_if_exists "TR_ATHENA_WORKER_PROMPT" "trustedrouter-athena-worker-prompt-v1"'
    ) in rollout


def test_hourly_cloudflare_discovery_uses_funded_account() -> None:
    workflow = (ROOT / ".github/workflows/refresh-prices.yml").read_text()

    assert "CLOUDFLARE_WORKERS_AI_ACCOUNT_ID=2698c706fd4793c818af14adad4e1a39" in workflow
    assert "TR_CLOUDFLARE_WORKERS_AI_ROUTABLE=1" in workflow
    assert "96781cbfaebf2b28d851b9c677dd2e81" not in workflow


def test_every_authenticated_discovery_feed_is_wired_to_narrow_secret_access() -> None:
    price_reader_grants = wif_tiers.string_lists(ROOT / "infra/ci_identities.tf")["ci_prices_secret_ids"]
    workflow = (ROOT / ".github/workflows/refresh-prices.yml").read_text(
        encoding="utf-8"
    )
    workflow_pairs = dict(
        re.findall(r"\b([A-Z][A-Z0-9_]+):(trustedrouter-[a-z0-9-]+)", workflow)
    )
    # Together is intentionally loaded in its own documented workflow step.
    workflow_pairs["TOGETHER_API_KEY"] = "trustedrouter-together-api-key"

    feeds = [
        (provider, env_names)
        for provider, _url, env_names, _normalize in _DISCOVERABLE_MANIFEST_PROVIDERS
        if env_names
    ]
    feeds.extend(
        (provider, env_names)
        for provider, _url, env_names in _GLM_DISCOVERABLE_PROVIDER_APIS
        if env_names
    )

    for provider, env_names in feeds:
        wired_env = next((name for name in env_names if name in workflow_pairs), None)
        if wired_env is None and provider in _OPTIONAL_STALE_MANIFEST_PROVIDER_SLUGS:
            continue
        assert wired_env is not None, (
            f"{provider} discovery requires one of {env_names}, but the hourly "
            "workflow loads none of them"
        )
        secret_name = workflow_pairs[wired_env]
        assert secret_name in price_reader_grants, (
            f"{provider} discovery loads {secret_name}, but tr-ci-prices lacks its per-secret grant"
        )


def test_provider_portal_uses_private_vpc_and_dedicated_clickhouse_reader() -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text(encoding="utf-8")
    secrets = (ROOT / "scripts/deploy/secrets.sh").read_text(encoding="utf-8")
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    reader = (
        ROOT / "scripts/deploy/clickhouse_provider_reader.sh"
    ).read_text(encoding="utf-8")

    assert "compute addresses describe tr-clickhouse-ilb" in rollout
    assert 'PROVIDER_ANALYTICS_CLICKHOUSE_URL="http://${clickhouse_ilb_ip}:8123"' in rollout
    assert 'PROVIDER_ANALYTICS_CLICKHOUSE_URL+=",http://${clickhouse_replica_ip}:8123"' in rollout
    # No silent fallback that pins every reader to node 1.
    assert "10.128.15.214" not in rollout
    assert "cannot resolve the ClickHouse load balancer address" in rollout
    assert "TR_PROVIDER_ANALYTICS_CLICKHOUSE_USER=tr_provider_read" in rollout
    assert "--vpc-egress private-ranges-only" in rollout
    assert '--network "${TR_CLOUD_RUN_NETWORK:-default}"' in rollout
    assert '--subnet "${TR_CLOUD_RUN_SUBNET:-default}"' in rollout

    for content in (secrets, rollout, reader):
        assert "trustedrouter-clickhouse-provider-read-password" in content

    assert "<readonly>1</readonly>" in reader
    assert "<max_execution_time>60</max_execution_time>" in reader
    assert "<max_memory_usage>536870912</max_memory_usage>" in reader
    assert "<max_result_bytes>536870912</max_result_bytes>" in reader
    assert "GRANT SELECT ON tr.provider_benchmark_samples" in reader
    assert "GRANT SELECT ON tr.provider_analytics_hourly" in reader
    assert "GRANT SELECT ON tr.provider_analytics_daily" in reader
    assert "GRANT SELECT ON tr.provider_analytics_monthly" in reader
    assert "refusing configuration: $NAME has external IP" in reader
    assert (
        "TR_PROVIDER_ANALYTICS_CLICKHOUSE_PASSWORD: "
        "${{ secrets.TR_PROVIDER_ANALYTICS_CLICKHOUSE_PASSWORD }}" in workflow
    )
    assert '"trustedrouter-clickhouse-provider-read-password"' in workflow
    assert "TR_PROVIDER_ANALYTICS_CLICKHOUSE_PASSWORD is required" in workflow


def test_stage_d_probe_secret_is_optional_and_bound_only_to_legacy_and_internal() -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()
    mandatory_block = rollout.split("SECRET_ENVS=(", 1)[1].split(")", 1)[0]
    assert "TR_STAGE_D_PROBE_API_KEY" not in mandatory_block
    assert (
        'add_secret_env_if_exists "TR_STAGE_D_PROBE_API_KEY" '
        '"trustedrouter-stage-d-probe-api-key"' in rollout
    )
    internal = (ROOT / "scripts/deploy/internal_surface.sh").read_text()
    assert 'if secret_reference="$(legacy_secret_reference TR_STAGE_D_PROBE_API_KEY)"; then' in internal
    assert 'SECRET_ENVS+=("TR_STAGE_D_PROBE_API_KEY=${secret_reference}")' in internal
    assert "TR_STAGE_D_PROBE_API_KEY" not in (ROOT / "scripts/deploy/public_surface.sh").read_text()
