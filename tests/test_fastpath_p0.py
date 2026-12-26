"""P0's install, held to the node it starts (infra/fastpath.tf, the startup
script, the release workflow)."""

from __future__ import annotations

import re
from pathlib import Path

from tests.test_fastpath_p1 import _active_terraform

ROOT = Path(__file__).resolve().parents[1]


def test_startup_script_gives_the_node_every_flag_it_needs() -> None:
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    main = (ROOT / "fastpath" / "cmd" / "fastpath" / "main.go").read_text(encoding="utf-8")
    for flag in ("roles", "address", "region", "database", "project", "key-secret", "topics", "subscriptions"):
        assert f'"{flag}"' in main, flag
        assert re.search(rf"^\s*-{flag} ", script, re.M), flag
    # The topics and subscriptions that the script is given are the ones Terraform
    # creates (tests/test_fastpath_second_region.py has which).
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert "-topics ${topics} " in script and "-subscriptions ${subscriptions} " in script
    for name in ("settle-log", "records", "auditor", "stager"):
        assert f'name                       = "{name}"' in tf or f'name = "{name}"' in tf, name
    # A node with no release stays stopped rather than failing the unit.
    assert 'if [ -z "$release" ]' in script


def test_release_workflow_uploads_only_ci_passed_main_commits() -> None:
    workflow = (ROOT / ".github" / "workflows" / "fastpath-release.yml").read_text(encoding="utf-8")
    assert "workflow_run:" in workflow and 'workflows: ["CI"]' in workflow and "branches: [main]" in workflow
    assert "github.event.workflow_run.conclusion == 'success'" in workflow
    assert "ref: ${{ github.event.workflow_run.head_sha }}" in workflow
    assert 'object="$bucket/fastpath/$COMMIT/$file"' in workflow
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert 'fastpath_release_bucket = "tr-fastpath-releases-${local.gcp_project_id}"' in tf
    assert "BUCKETS: tr-fastpath-releases-quill-cloud-proxy tr-fp-releases-us-east4-quill-cloud-proxy\n" in workflow
    wif = (ROOT / "infra" / "gcp_wif.tf").read_text(encoding="utf-8")
    assert "workflows/fastpath-release.yml@refs/heads/main" in wif


def test_release_ignores_runs_from_forks_and_pull_requests() -> None:
    # `branches: [main]` matches the triggering run's head branch by name, so
    # a fork's pull request from a branch named main would match it; the job
    # condition must also require this repository and a push or dispatch run.
    import yaml

    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "fastpath-release.yml").read_text(encoding="utf-8")
    )
    condition = " ".join(workflow["jobs"]["release"]["if"].split())
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in condition
    assert "github.event.workflow_run.event == 'push'" in condition
    assert "github.event.workflow_run.event == 'workflow_dispatch'" in condition
    assert "pull_request" not in condition
    for clause in condition.removeprefix("${{").removesuffix("}}").split("&&"):
        assert "||" not in clause or clause.strip().startswith("("), clause


def test_deploy_identity_edits_no_project_iam_for_the_nodes() -> None:
    """The node's project roles are granted by hand; Terraform binds the
    deploy identity's own roles only through import blocks, never creating a
    project binding the deploy identity would need to edit project IAM for."""
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert 'google_project_iam_member" "fastpath_node' not in tf
    roles = (ROOT / "infra" / "fastpath_deploy_roles.tf").read_text(encoding="utf-8")
    assert "import {" in roles and 'to       = google_project_iam_member.fastpath_deploy[each.key]' in roles
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-p0.md").read_text(encoding="utf-8")
    for role in ("roles/pubsub.admin", "roles/compute.instanceAdmin.v1", "roles/logging.logWriter"):
        assert role in runbook, role


def test_the_nodes_data_role_reads_and_writes_rows_and_nothing_else() -> None:
    """What the store does: sessions, transactions, reads and writes. The
    runbook's command that creates the role names the same permissions."""
    tf = _active_terraform((ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"))
    start = tf.index('resource "google_project_iam_custom_role" "fastpath_data" {')
    role = tf[start:tf.index("\n}\n", start)]
    listed = re.search(r"permissions = \[\n(.*?)\n  \]", role, re.S)
    assert listed is not None
    # Every entry as it is written: a reference to a name would grant what it holds.
    entries = [line.strip().removesuffix(",") for line in listed.group(1).splitlines()]
    permissions = [entry.strip('"') for entry in entries]
    assert entries == [f'"{permission}"' for permission in permissions]
    assert permissions == [
        "spanner.databases.beginOrRollbackReadWriteTransaction",
        "spanner.databases.beginReadOnlyTransaction",
        "spanner.databases.read",
        "spanner.databases.select",
        "spanner.databases.write",
        "spanner.sessions.create",
        "spanner.sessions.delete",
        "spanner.sessions.get",
    ]
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    (created,) = re.findall(r"gcloud iam roles create trustedRouterFastpathData .*?--permissions=(\S+)", runbook)
    assert created.split(",") == permissions
    binding = tf[tf.index('resource "google_spanner_database_iam_member" "fastpath_node_data" {'):]
    binding = binding[:binding.index("\n}\n")]
    assert re.search(r"^  role +(= google_project_iam_custom_role\.fastpath_data\.id)$", binding, re.M), binding
    assert re.search(r"^  member +(= google_service_account\.fastpath_node\.member)$", binding, re.M), binding


def test_the_store_asks_for_no_right_that_the_data_role_lacks() -> None:
    """The client calls that need another permission: partitioned statements
    and reads, a batch transaction, a list of the sessions, and the schema's
    administration. A name is enough, called or not; what a comment says asks
    for nothing."""
    asks = re.compile(r"\.\s*(Partition(?:edUpdate|Read|Query)\w*|BatchReadOnlyTransaction\w*|ListSessions)\b|"
                      r'\b(?:DataBoostEnabled|TransactionOptions_PartitionedDml\w*)\b|"cloud\.google\.com/go/spanner/admin/')
    for asking in ("client.PartitionedUpdate(ctx, s)", "Mode: &pb.TransactionOptions_PartitionedDml_{}", "list := api.ListSessions", "x // a word\n.ListSessions(ctx)"):
        assert asks.search(_active_go(asking)), asking
    for said in ("x() // client.PartitionedUpdate(ctx, s)", "/* api.ListSessions */ x()", "client.Apply(ctx, m)"):
        assert not asks.search(_active_go(said)), said
    found = [f"{path.relative_to(ROOT)}: {m.group(0)}"
             for path in sorted((ROOT / "fastpath").rglob("*.go"))
             if not path.name.endswith("_test.go") and "storetest" not in path.parts
             for m in asks.finditer(_active_go(path.read_text(encoding="utf-8")))]
    assert not found, found


def _active_go(text: str) -> str:
    """The source without its comments. A comment's sign in a string or a rune is text."""
    kept = r'"(?:\\.|[^"\\\n])*"|`[^`]*`|\'(?:\\.|[^\'\\\n])+\''
    return re.sub(rf"(?P<kept>{kept})|/\*.*?\*/|//[^\n]*", lambda m: m["kept"] or "", text, flags=re.S)
