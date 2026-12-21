"""Operator policy does not depend on a running exchange or provider session."""

import json
from dataclasses import replace
from typing import Any

import pytest

from scripts import operate_pool_offer as launcher
from trusted_router.config import Settings
from trusted_router.storage import STORE
from trusted_router.token_auction.offer_cli import Listing, Refused, authorize

pytestmark = pytest.mark.usefixtures("frozen_pool_grades")


def test_only_current_verified_admin_owner_can_list() -> None:
    settings = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_selling_providers="chutes",
        auction_database_url="postgresql://localhost/exchange",
    )
    user = STORE.ensure_user(
        "operator-seller", email="seller@example.test", trial_credit_microdollars=0
    )
    STORE.grant_provider_access(user.id, "chutes", role="admin")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    spec = Listing(
        "chutes",
        "moonshotai/kimi-k3",
        "advanced",
        user.id,
        workspace.id,
        7_940_000,
        10,
        "offer_test",
    )
    with pytest.raises(Refused, match="verified"):
        authorize(settings, STORE, spec)
    STORE.mark_user_email_verified(user.id)
    authorize(settings, STORE, spec)
    other = STORE.ensure_user(
        "other-seller", email="other@example.test", trial_credit_microdollars=0
    )
    other_ws = STORE.list_workspaces_for_user(other.id)[0]
    with pytest.raises(Refused, match="owned by admin"):
        authorize(settings, STORE, replace(spec, workspace=other_ws.id))
    with pytest.raises(Refused, match="not offerable"):
        authorize(settings, STORE, replace(spec, grade="efficient"))
    with pytest.raises(Refused, match="capacity"):
        authorize(settings, STORE, replace(spec, capacity=0))
    for change in (
        {"auction_enabled": False},
        {"auction_selling_providers": ""},
        {"auction_allowed_workspaces": other_ws.id},
    ):
        with pytest.raises(Refused, match="selling not enabled"):
            authorize(settings.model_copy(update=change), STORE, spec)
    STORE.grant_provider_access(user.id, "chutes", role="viewer")
    with pytest.raises(Refused, match="admin grant"):
        authorize(settings, STORE, spec)
    assert spec.confirmation("book1") != spec.confirmation("book2")
    assert spec.confirmation("book1") != replace(spec, workspace=other_ws.id).confirmation("book1")


@pytest.mark.parametrize("fault", ["traffic", "image", "seller", "account", "db", "job", "matcher", ""])
def test_launcher_requires_unanimous_live_policy(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    image = launcher.IMAGE + "a" * 64
    values = dict.fromkeys(launcher.COMMON, "fixture")
    values.update(
        TR_GCP_PROJECT_ID=launcher.PROJECT,
        TR_AUCTION_ENABLED="true",
        TR_AUCTION_DATABASE_AUTH="gcp-iam",
        TR_ENVIRONMENT="worker",
        TR_SPANNER_POOL_SIZE="2",
        TR_SERVICE_SURFACE="control",
        TR_STORAGE_BACKEND="spanner-clickhouse",
        TR_AUCTION_SELLING_PROVIDERS="chutes",
        TR_UNRELATED="do-not-copy",
    )

    def describe(kind: str, verb: str, name: str, region: str = "") -> dict[str, Any]:
        assert verb == "describe"
        fail = fault if region == launcher.REGIONS[-1] else ""
        local = values.copy()
        local["TR_SERVING_REGION"] = region or launcher.REGIONS[0]
        if kind == "jobs" and fault == "job":
            local.pop("TR_SERVING_REGION")
        if name == "trusted-router-pool-rounds" and fault == "matcher":
            local["TR_SERVING_REGION"] = "unknown"
        if fail == "seller":
            local.pop("TR_AUCTION_SELLING_PROVIDERS")
        if fail == "db":
            local["TR_SPANNER_DATABASE_ID"] = "other"
        spec = {
            "serviceAccountName": "other" if fail == "account" else launcher.ACCOUNT,
            "containers": [
                {
                    "image": "older" if fail == "image" else image,
                    "env": [{"name": k, "value": v} for k, v in local.items()],
                }
            ],
        }
        if kind == "jobs":
            annotations = {
                "run.googleapis.com/network-interfaces": json.dumps(
                    [{"network": "default", "subnetwork": "default"}]
                ),
                "run.googleapis.com/vpc-access-egress": "private-ranges-only",
            }
            return {
                "spec": {
                    "template": {
                        "metadata": {"annotations": annotations},
                        "spec": {"template": {"spec": spec}},
                    }
                }
            }
        status = {
            "latestReadyRevisionName": "new",
            "latestCreatedRevisionName": "new",
            "traffic": [{"revisionName": "new", "percent": 50 if fail == "traffic" else 100}],
        }
        return {"spec": {"template": {"spec": spec}}, "status": status}

    monkeypatch.setattr(launcher, "cloud", describe)
    if fault:
        with pytest.raises(SystemExit):
            launcher.verified_environment(image)
    else:
        env = launcher.verified_environment(image)
        assert env["TR_SERVING_REGION"] == launcher.REGIONS[0]
        assert env["TR_AUCTION_SELLING_PROVIDERS"] == "chutes"
        assert "TR_UNRELATED" not in env
