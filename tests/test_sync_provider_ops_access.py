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


_AUTHORIZED_SYNC_RUN = "uv run --no-sync python -m scripts.sync_provider_ops_access --apply"


def _walk_yaml_scalars(
    node: yaml.Node | None,
    trail: tuple[str, ...] = (),
):
    if node is None:
        return
    if isinstance(node, yaml.ScalarNode):
        yield trail, node.value
    elif isinstance(node, yaml.SequenceNode):
        for idx, item in enumerate(node.value):
            yield from _walk_yaml_scalars(item, (*trail, str(idx)))
    elif isinstance(node, yaml.MappingNode):
        seen_keys: set[str] = set()
        for key_node, value_node in node.value:
            key_text = key_node.value if isinstance(key_node, yaml.ScalarNode) else ""
            if key_text:
                assert key_text not in seen_keys, f"duplicate YAML key at {trail}: {key_text}"
                seen_keys.add(key_text)
            yield from _walk_yaml_scalars(key_node, (*trail, f"<key:{key_text}>"))
            yield from _walk_yaml_scalars(value_node, (*trail, key_text))


def _assert_workflows_do_not_expose_addresses(workflows: Path) -> None:
    paths = sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")])
    assert paths
    deploy_names = (
        "TR_OPERATOR_IDENTITIES",
        "TR_RETIREMENT_NOTICES_PREVIEW_EMAIL",
        "TR_PARTNER_INQUIRY_EMAIL",
    )
    provider_ops_hits: list[tuple[str, tuple[str, ...], str]] = []
    expected_secret_expr = f"${{{{ secrets.{ops.EMAIL_ENV} }}}}"
    for path in paths:
        raw = path.read_text(encoding="utf-8")
        assert not re.search(r"tojson\s*\(\s*(?:secrets|vars|env)\b", raw, re.IGNORECASE), path.name
        # Walk the YAML AST rather than stripping `#` per line so quoted `#`,
        # unspaced `#`, and block-scalar `#` cannot hide an address reference,
        # while genuine YAML comments are ignored and duplicate keys fail.
        for doc in yaml.compose_all(raw, Loader=yaml.SafeLoader):
            for trail, text in _walk_yaml_scalars(doc):
                assert not re.search(
                    r"tojson\s*\(\s*(?:secrets|vars|env)\b", text, re.IGNORECASE
                ), f"{path.name}:{trail}"
                upper = text.upper()
                for name in deploy_names:
                    assert name not in upper, f"{path.name}:{trail}: {text}"
                if ops.EMAIL_ENV in upper:
                    provider_ops_hits.append((path.name, trail, text))

    assert len(provider_ops_hits) == 2, provider_ops_hits
    step_indices = {
        trail[3]
        for filename, trail, _ in provider_ops_hits
        if filename == "deploy-production.yml"
        and len(trail) == 6
        and trail[:3] == ("jobs", "sync-provider-dashboard-viewers", "steps")
        and trail[4] == "env"
    }
    assert len(step_indices) == 1, provider_ops_hits
    step_idx = next(iter(step_indices))
    assert set(provider_ops_hits) == {
        (
            "deploy-production.yml",
            ("jobs", "sync-provider-dashboard-viewers", "steps", step_idx, "env", f"<key:{ops.EMAIL_ENV}>"),
            ops.EMAIL_ENV,
        ),
        (
            "deploy-production.yml",
            ("jobs", "sync-provider-dashboard-viewers", "steps", step_idx, "env", ops.EMAIL_ENV),
            expected_secret_expr,
        ),
    }, provider_ops_hits

    parsed = yaml.safe_load((workflows / "deploy-production.yml").read_text(encoding="utf-8")) or {}
    job = parsed["jobs"]["sync-provider-dashboard-viewers"]
    step = job["steps"][int(step_idx)]
    # Pin the authorized step to the exact sync invocation with no custom shell
    # or extra shell/env hooks so `printenv`, `env`, `export`, or `set` cannot
    # be appended to dump the secret-backed environment.
    assert set(step) <= {"run", "env", "name", "id", "timeout-minutes"}, step
    assert isinstance(step.get("run"), str) and step["run"].strip() == _AUTHORIZED_SYNC_RUN, step
    assert step.get("env") == {ops.EMAIL_ENV: expected_secret_expr}, step
    assert not ((parsed.get("defaults") or {}).get("run") or {}).get("shell")
    assert not ((job.get("defaults") or {}).get("run") or {}).get("shell")
    for env_map in (parsed.get("env") or {}, job.get("env") or {}):
        for hook in ("BASH_ENV", "ENV", "PYTHONSTARTUP"):
            assert hook not in env_map, hook


def test_no_workflow_exposes_an_address():
    # rollout.sh, synthetic.sh and internal_surface.sh bind the three deploy
    # addresses as Secret Manager references, so no workflow mentions them.
    # TR_PROVIDER_OPS_EMAIL may appear only as the single secret-backed step
    # env mapping into sync_provider_ops_access (never via vars, inputs, run
    # interpolation, with, outputs, job/workflow env, or shell expansion that
    # could print it), and no workflow may serialize secrets, vars or env.
    workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
    _assert_workflows_do_not_expose_addresses(workflows)


_VALID_DEPLOY_PRODUCTION = (
    "name: Roll out\n"
    "on: workflow_call\n"
    "jobs:\n"
    "  sync-provider-dashboard-viewers:\n"
    "    runs-on: ubuntu-latest\n"
    "    steps:\n"
    "      - run: uv run --no-sync python -m scripts.sync_provider_ops_access --apply\n"
    "        env:\n"
    "          TR_PROVIDER_OPS_EMAIL: ${{ secrets.TR_PROVIDER_OPS_EMAIL }}\n"
)


@pytest.mark.parametrize(
    "extra_yaml",
    [
        "name: x\non: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: 'echo \"prefix # ${{ vars.TR_OPERATOR_IDENTITIES }}\"'\n",
        'name: x\non: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo "# ${{ vars.TR_OPERATOR_IDENTITIES }}"\n',
        "name: x\non: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: 'echo \"a#b\" $TR_PARTNER_INQUIRY_EMAIL'\n",
        "name: x\non: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: |\n          echo \"# ${{ vars.TR_RETIREMENT_NOTICES_PREVIEW_EMAIL }}\"\n",
        "name: x\non: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo foo#${{ vars.TR_OPERATOR_IDENTITIES }}\n",
        "name: x\non: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: 'echo \"prefix # ${{ secrets.TR_PROVIDER_OPS_EMAIL }}\"'\n",
    ],
    ids=[
        "single-quoted-double-hash",
        "unspaced-quote-hash",
        "single-quoted-hash",
        "block-scalar-hash",
        "unspaced-hash",
        "provider-ops-after-quoted-hash",
    ],
)
def test_workflow_guard_rejects_address_reference_after_quoted_hash(
    tmp_path: Path, extra_yaml: str
) -> None:
    (tmp_path / "deploy-production.yml").write_text(_VALID_DEPLOY_PRODUCTION, encoding="utf-8")
    (tmp_path / "extra.yml").write_text(extra_yaml, encoding="utf-8")
    with pytest.raises(AssertionError):
        _assert_workflows_do_not_expose_addresses(tmp_path)


@pytest.mark.parametrize(
    "mutated_step",
    [
        "      - run: |\n          printenv\n          uv run --no-sync python -m scripts.sync_provider_ops_access --apply\n",
        "      - run: uv run --no-sync python -m scripts.sync_provider_ops_access --apply && env\n",
        "      - run: export -p; uv run --no-sync python -m scripts.sync_provider_ops_access --apply\n",
        "      - run: set\n",
        "      - run: declare -p; uv run --no-sync python -m scripts.sync_provider_ops_access --apply\n",
        "      - run: uv run --no-sync python -m scripts.sync_provider_ops_access --apply\n        shell: printenv; bash {0}\n",
    ],
    ids=["printenv", "env", "export-p", "set", "declare-p", "custom-shell"],
)
def test_workflow_guard_rejects_env_dump_in_authorized_sync_step(
    tmp_path: Path, mutated_step: str
) -> None:
    workflow = _VALID_DEPLOY_PRODUCTION.replace(
        "      - run: uv run --no-sync python -m scripts.sync_provider_ops_access --apply\n",
        mutated_step,
    )
    (tmp_path / "deploy-production.yml").write_text(workflow, encoding="utf-8")
    with pytest.raises(AssertionError):
        _assert_workflows_do_not_expose_addresses(tmp_path)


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
