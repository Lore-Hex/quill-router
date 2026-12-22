from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "scripts" / "deploy"


def test_gateway_5xx_alert_is_immediate_and_debounced() -> None:
    policy = (DEPLOY / "gateway-alerts" / "billing-5xx.yaml").read_text(
        encoding="utf-8"
    )

    assert 'displayName: "TR Gateway: billing path 5xx"' in policy
    assert "conditionMatchedLog:" in policy
    assert 'resource.labels.service_name = "trusted-router"' in policy
    assert "httpRequest.status >= 500" in policy
    assert "httpRequest.status < 600" in policy
    assert "httpRequest.status != 501" in policy
    assert "/internal/gateway/(authorize|settle|refund)" in policy
    # Authorize and settle 503s alone are set aside on Cloud Run, backend-sent
    # settle 503s on the edge load balancer, and backend-sent responses on the
    # direct terminal load balancer (tests/test_billing_5xx_lease_headroom.py
    # and tests/test_billing_settle_503.py evaluate the split).
    assert policy.count("AND NOT (") == 4
    assert 'AND NOT (httpRequest.status = 503 AND httpRequest.requestUrl =~ "/internal/gateway/settle([?].*)?$")' in policy
    assert 'AND NOT (httpRequest.status = 503 AND httpRequest.requestUrl =~ "/internal/gateway/authorize([?].*)?$")' in policy
    assert 'resource.type = "http_load_balancer"' in policy
    assert 'resource.labels.backend_service_name = "tr-fastpath-edge-backend"' in policy
    assert (
        'AND NOT (httpRequest.status = 503 AND jsonPayload.statusDetails = "response_sent_by_backend" '
        'AND httpRequest.requestUrl =~ "^https?://[^/?#]+/internal/gateway/settle([?].*)?$")'
    ) in policy
    assert 'resource.labels.backend_service_name = "trusted-router-control-terminal-c1-backend"' in policy
    assert 'AND NOT (jsonPayload.statusDetails = "response_sent_by_backend")' in policy
    assert policy.count('httpRequest.requestUrl =~ "^https?://[^/?#]+/internal/gateway/(settle|heartbeat)([?].*)?$"') == 2
    assert "notificationRateLimit:" in policy
    assert "period: 1800s" in policy
    assert "autoClose: 1800s" in policy


def test_gateway_pressure_alert_only_tracks_the_billing_path() -> None:
    pressure = (DEPLOY / "gateway-alerts" / "billing-pressure.yaml").read_text(
        encoding="utf-8"
    )
    original = (DEPLOY / "spanner-alerts" / "contention.yaml").read_text(
        encoding="utf-8"
    )

    assert "trustedrouter_gateway_billing_slow" in pressure
    assert "thresholdValue: 2" in pressure
    assert pressure.count("duration: 180s") == 1
    assert pressure.count("crossSeriesReducer: REDUCE_SUM") == 1
    assert pressure.count("groupByFields:") == 0
    assert "EVALUATION_MISSING_DATA_INACTIVE" in pressure
    assert "commit_attempt_count" not in pressure
    assert 'resource.type = "spanner_instance"' not in pressure

    assert "thresholdValue: 1.666666667" in original
    assert "duration: 600s" in original


def test_control_plane_memory_alert_warns_before_oom() -> None:
    policy = (DEPLOY / "gateway-alerts" / "control-plane-memory.yaml").read_text(
        encoding="utf-8"
    )

    assert 'displayName: "TR Control Plane: memory pressure"' in policy
    assert 'resource.labels.service_name = "trusted-router"' in policy
    assert 'metric.type = "run.googleapis.com/container/memory/utilizations"' in policy
    assert "perSeriesAligner: ALIGN_PERCENTILE_99" in policy
    assert "perSeriesAligner: ALIGN_MAX" not in policy
    assert "crossSeriesReducer: REDUCE_MAX" in policy
    assert "resource.label.location" in policy
    assert "thresholdValue: 0.8" in policy
    assert "duration: 300s" in policy
    assert "EVALUATION_MISSING_DATA_INACTIVE" in policy


@pytest.mark.parametrize(
    ("filename", "tokens"),
    [
        ("client-invisible-outage.yaml", ["client_observed.invisible_outage"]),
        (
            "client-telemetry-stale.yaml",
            ["client_observed.pipeline_stale", "client_observed.snapshot_missing"],
        ),
    ],
)
def test_client_telemetry_log_alerts_are_valid_and_rate_limited(
    filename: str,
    tokens: list[str],
) -> None:
    policy = yaml.safe_load((DEPLOY / "gateway-alerts" / filename).read_text(encoding="utf-8"))

    condition = policy["conditions"][0]["conditionMatchedLog"]
    assert 'resource.labels.service_name = "trusted-router"' in condition["filter"]
    assert 'textPayload:"' in condition["filter"]
    for token in tokens:
        assert token in condition["filter"]
    assert policy["alertStrategy"]["notificationRateLimit"]["period"] == "1800s"


def test_gateway_alert_deploy_is_idempotent_and_dry_run_by_default() -> None:
    script = (DEPLOY / "gateway_reliability.sh").read_text(encoding="utf-8")

    assert 'if [ "${1:-}" = "--apply" ]' in script
    assert "logging metrics describe" in script
    assert "logging metrics create" in script
    assert "logging metrics update" in script
    assert "monitoring policies create" in script
    assert "monitoring policies update" in script
    assert "TrustedRouter Spanner on-call" in script
    assert 'httpRequest.status < 500' in script
    assert 'httpRequest.latency >= "10s"' in script
    assert "if ! ensure_slow_metric; then" in script
    assert "continuing with alert policies" in script


def test_gateway_alert_workflow_requires_explicit_apply() -> None:
    workflow = (
        ROOT / ".github" / "workflows" / "gateway-reliability.yml"
    ).read_text(encoding="utf-8")

    assert 'if [ "${CONFIRMATION}" != "APPLY" ]' in workflow
    assert "id-token: write" in workflow
    assert "tr-deploy@quill-cloud-proxy.iam.gserviceaccount.com" in workflow
    assert "install_components: beta" in workflow
    assert "gateway_reliability.sh --apply" in workflow


def test_gateway_alert_iam_is_least_privilege_and_dry_run_by_default() -> None:
    script = (DEPLOY / "gateway_reliability_iam.sh").read_text(encoding="utf-8")

    assert 'if [ "${1:-}" = "--apply" ]' in script
    assert "trustedRouterAlertReconciler" in script
    for permission in (
        "logging.logMetrics.create",
        "logging.logMetrics.get",
        "logging.logMetrics.list",
        "logging.logMetrics.update",
        # Cloud Monitoring replaces this associated Logging object whenever a
        # log-matched policy is updated.
        "logging.notificationRules.create",
        "logging.notificationRules.delete",
        "monitoring.alertPolicies.create",
        "monitoring.alertPolicies.get",
        "monitoring.alertPolicies.list",
        "monitoring.alertPolicies.update",
        "monitoring.notificationChannels.create",
        "monitoring.notificationChannels.get",
        "monitoring.notificationChannels.list",
        # infra/gateway_uptime_checks.tf: the apply creates and updates the
        # API names' uptime checks.
        "monitoring.uptimeCheckConfigs.create",
        "monitoring.uptimeCheckConfigs.get",
        "monitoring.uptimeCheckConfigs.update",
    ):
        assert permission in script
    assert "logging.logEntries.list" not in script
    assert "logging.logMetrics.delete" not in script
    assert "monitoring.alertPolicies.delete" not in script
    assert "monitoring.uptimeCheckConfigs.delete" not in script
    # Terraform reads a check by name; nothing here lists them.
    assert "monitoring.uptimeCheckConfigs.list" not in script
    assert "resourcemanager.projects.setIamPolicy" not in script
    assert "roles/logging.admin" not in script
    assert "roles/monitoring.admin" not in script
