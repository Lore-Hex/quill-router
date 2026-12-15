from __future__ import annotations

import hashlib
import re
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from scripts import provision_provider_access as provision
from scripts import sync_provider_ops_access as ops
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_models import ProviderAccessGrant, User

OPS_EMAIL = "ops@provider.example"


@pytest.fixture
def account(monkeypatch):
    monkeypatch.setenv(ops.EMAIL_ENV, OPS_EMAIL)
    user = User(id="ops-id", email=OPS_EMAIL, email_verified=True)
    monkeypatch.setattr(ops, "USER_ID_SHA256", hashlib.sha256(user.id.encode()).hexdigest())
    return user


@pytest.fixture
def db(account):
    store = Mock(spec=SpannerStore)
    store.find_user_by_email.return_value = account
    rows = {("user", account.id): account, ("email_user", OPS_EMAIL): {"user_id": account.id}}
    store.list_provider_access_for_user.side_effect = lambda uid: [
        value for (kind, key), value in rows.items()
        if kind == "provider_access" and key.startswith(f"{uid}#")
    ]
    store._run_in_transaction.side_effect = lambda fn, **_: fn("transaction")
    store._read_entity_from.side_effect = lambda _, kind, key, cls, **kw: rows.get((kind, key))
    store._write_entity_tx.side_effect = lambda _, kind, key, value: rows.update({(kind, key): value})
    return store, rows


def test_only_adds_missing_viewers_and_noops_on_repeat(db, account):
    store, rows = db
    other = ProviderAccessGrant("partner", "private-new", role="admin")
    rows["provider_access", "partner#private-new"] = other
    assert ops.sync(store, {"public", "private-new"}, apply=False) == 2
    store._write_entity_tx.assert_not_called()
    assert ops.sync(store, {"public", "private-new"}, apply=True) == 2
    assert ops.sync(store, {"private-new"}, apply=True) == 0
    assert rows["provider_access", "partner#private-new"] == other
    assert store._write_entity_tx.call_count == 2
    assert all(g.role == "viewer" for g in store.list_provider_access_for_user(account.id))


@pytest.mark.parametrize("diff", [
    {"id": "recreated"}, {"email": "alias@example.com"}, {"email_verified": False},
    {"disabled": True}, {"suspended": True}, {"account_closed_at": "yesterday"},
])
def test_wrong_identity_and_ineligible_accounts_get_no_access(db, account, diff):
    store, _ = db
    store.find_user_by_email.return_value = replace(account, **diff)
    with pytest.raises(ValueError, match="pinned"):
        ops.sync(store, ["future"], apply=True)
    store._write_entity_tx.assert_not_called()


def test_racing_mapping_or_account_change_and_admin_are_preserved(db, account):
    store, rows = db
    rows["user", account.id] = replace(account, disabled=True)
    with pytest.raises(ValueError, match="pinned"):
        ops.sync(store, ["next"], apply=True)
    rows["user", account.id] = account
    rows["email_user", OPS_EMAIL] = {"user_id": "new-owner"}
    with pytest.raises(ValueError, match="mapping"):
        ops.sync(store, ["next"], apply=True)
    rows["provider_access", f"{account.id}#next"] = ProviderAccessGrant(account.id, "next", "admin")
    with pytest.raises(ValueError, match="non-viewer"):
        ops.sync(store, ["next"], apply=True)
    store._write_entity_tx.assert_not_called()


def test_onboarding_private_partner_mirrors_only_viewer(db, monkeypatch):
    store, rows = db
    partner = User(id="partner", email="tech@example.com")
    store.find_user_by_email.side_effect = lambda email: (
        rows["user", "ops-id"] if email == OPS_EMAIL else partner
    )
    store.grant_provider_access.return_value = ProviderAccessGrant(partner.id, "private-new", "admin")
    monkeypatch.setattr(provision, "create_store", lambda _: store)
    monkeypatch.setattr(sys, "argv", [
        "provision", "--email", partner.email, "--provider", "private-new", "--role", "admin", "--apply",
    ])
    assert provision.main() == 0
    assert rows["provider_access", "ops-id#private-new"].role == "viewer"
    store.grant_provider_access.assert_called_once_with("partner", "private-new", role="admin")


def test_operations_address_is_trimmed_and_lowercased(monkeypatch):
    monkeypatch.setenv(ops.EMAIL_ENV, "  Ops@Provider.Example ")
    assert ops.ops_email() == OPS_EMAIL


def test_provisioning_another_database_needs_no_operations_address(monkeypatch):
    # Only the canonical database holds the operations account.
    monkeypatch.delenv(ops.EMAIL_ENV, raising=False)
    store = Mock()
    store.find_user_by_email.return_value = None
    store.ensure_user.return_value = User(id="partner", email="tech@example.com")
    store.grant_provider_access.return_value = ProviderAccessGrant("partner", "private-new", "admin")
    monkeypatch.setattr(provision, "create_store", lambda _: store)
    monkeypatch.setattr(sys, "argv", [
        "provision", "--email", "tech@example.com", "--provider", "private-new", "--role", "admin",
        "--spanner-database", "staging", "--apply",
    ])
    assert provision.main() == 0
    store.grant_provider_access.assert_called_once_with("partner", "private-new", role="admin")


@pytest.mark.parametrize("data", [[], [{"id": "*"}], [{"id": "valid"}, {"id": "valid"}]])
def test_invalid_catalog_refused(monkeypatch, data):
    response = Mock()
    response.json.return_value = {"data": data}
    monkeypatch.setattr(ops.httpx, "get", lambda *args, **kw: response)
    with pytest.raises(ValueError):
        ops.catalog_slugs()


def test_sync_is_after_real_public_promotion_and_separate_from_the_lease():
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/deploy-production.yml"
    jobs = yaml.safe_load(workflow.read_text())["jobs"]
    job = jobs["sync-provider-dashboard-viewers"]
    assert {"select-release", "finalize-cloud", "public-surface-companion"} == set(job["needs"])
    assert "needs.select-release.outputs.proceed == 'true'" in job["if"]
    assert "needs.public-surface-companion.result == 'success'" in job["if"]
    assert job["steps"][0]["with"]["ref"] == "${{ needs.select-release.outputs.commit }}"
    assert "sync-provider-dashboard-viewers" not in jobs["finalize-cloud"]["needs"]
    # The address reaches the sync as a secret, which the runner masks in this
    # public repository's logs; a plain variable would be printed.
    sync = next(step for step in job["steps"] if "sync_provider_ops_access" in step.get("run", ""))
    assert sync["env"] == {ops.EMAIL_ENV: "${{ secrets.TR_PROVIDER_OPS_EMAIL }}"}


def test_no_workflow_exposes_an_address():
    # rollout.sh, synthetic.sh and internal_surface.sh bind the three deploy
    # addresses as Secret Manager references, so no workflow mentions them.
    # TR_PROVIDER_OPS_EMAIL may appear only as the single secret-backed step
    # env mapping into sync_provider_ops_access (never via vars, inputs, run
    # interpolation, with, outputs, job/workflow env, or shell expansion that
    # could print it), and no workflow may serialize secrets, vars or env.
    workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
    paths = sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")])
    assert paths
    deploy_names = (
        "TR_OPERATOR_IDENTITIES",
        "TR_RETIREMENT_NOTICES_PREVIEW_EMAIL",
        "TR_PARTNER_INQUIRY_EMAIL",
    )
    provider_ops_hits: list[tuple[str, str]] = []
    for path in paths:
        raw = path.read_text(encoding="utf-8")
        assert not re.search(r"tojson\s*\(\s*(?:secrets|vars|env)\b", raw, re.IGNORECASE), path.name
        for line in raw.splitlines():
            code = line.split("#", 1)[0]
            upper = code.upper()
            for name in deploy_names:
                assert name not in upper, f"{path.name}: {line.strip()}"
            if ops.EMAIL_ENV in upper:
                provider_ops_hits.append((path.name, code.strip()))
        parsed = yaml.safe_load(raw) or {}
        for key, value in (parsed.get("env") or {}).items():
            assert ops.EMAIL_ENV not in f"{key}={value}".upper(), path.name
        for job_name, job in (parsed.get("jobs") or {}).items():
            for section in ("env", "outputs", "with"):
                for key, value in (job.get(section) or {}).items():
                    assert ops.EMAIL_ENV not in f"{key}={value}".upper(), f"{path.name}:{job_name}"
            for step in job.get("steps") or []:
                for field in ("name", "run"):
                    assert ops.EMAIL_ENV not in str(step.get(field) or "").upper(), (
                        f"{path.name}:{job_name}"
                    )
                for key, value in (step.get("with") or {}).items():
                    assert ops.EMAIL_ENV not in f"{key}={value}".upper(), f"{path.name}:{job_name}"
    assert provider_ops_hits == [
        ("deploy-production.yml", f"{ops.EMAIL_ENV}: ${{{{ secrets.{ops.EMAIL_ENV} }}}}"),
    ], provider_ops_hits


@pytest.mark.parametrize("value", [
    None, "", "  ", "not-an-address", "ops@", "@provider.example", "ops@provider",
    "ops@@provider.example", "two words@provider.example", "ops@provider..example",
])
def test_missing_operations_address_refuses(db, monkeypatch, value):
    store, _ = db
    if value is None:
        monkeypatch.delenv(ops.EMAIL_ENV, raising=False)
    else:
        monkeypatch.setenv(ops.EMAIL_ENV, value)
    with pytest.raises(ValueError, match=ops.EMAIL_ENV):
        ops.sync(store, ["future"], apply=True)
    store.find_user_by_email.assert_not_called()
    store._write_entity_tx.assert_not_called()
