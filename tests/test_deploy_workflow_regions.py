import os
import re
import subprocess
import time
import tomllib
from pathlib import Path

import pytest
import yaml

from scripts.deploy.coordinate_secondaries import WORKER_TIMEOUT
from scripts.smoke_all_providers import REGIONS as SMOKE_REGIONS
from trusted_router.config import Settings
from trusted_router.enclave_regions import (
    ENCLAVE_REGIONS,
    ENCLAVE_REGIONS_WITHOUT_LOCAL_CONTROL_PLANE,
)

ROOT = Path(__file__).resolve().parents[1]

ROLLOUT_SECONDARIES_DEPLOY_GATE = (
    "if: ${{ github.repository == 'Lore-Hex/quill-router' && success()"
    " && needs.deploy.result == 'success' }}"
)


def _assert_rollout_secondaries_requires_successful_deploy(workflow: str) -> None:
    rollout = workflow.split("\n  rollout-secondaries:\n", 1)[1].split(
        "\n  public-surface-companion:\n", 1
    )[0]
    assert ROLLOUT_SECONDARIES_DEPLOY_GATE in rollout, (
        "rollout-secondaries must require needs.deploy.result == 'success' "
        "before importing deploy outputs"
    )


def test_every_load_balanced_control_plane_region_is_staged() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    deploy = workflow.split("\n  deploy:\n", 1)[1].split("\n  rollout-secondaries:\n", 1)[0]
    ramp = (ROOT / "scripts/deploy/ramp_secondaries.sh").read_text(encoding="utf-8")

    assert "deploy_cold_regions:" not in workflow
    assert "steps.optional.outputs.deploy_cold_regions" not in workflow
    assert "regions=(us-central1 europe-west4 us-east4 southamerica-east1)" in deploy
    assert 'TR_DEPLOY_TARGET_REGIONS="${region}"' in deploy
    for region in ("europe-west4", "us-east4", "southamerica-east1"):
        assert region in ramp


def test_every_rollout_step_receives_the_repository_stripe_account_pin() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    invocations = []
    for step in workflow.split("\n      - ")[1:]:
        metadata, separator, run = step.partition("\n        run:")
        if not separator:
            continue
        commands = "\n".join(
            line for line in run.splitlines() if not line.lstrip().startswith("#")
        )
        if not re.search(r"scripts/(?:deploy/rollout|deploy-gcp)\.sh", commands):
            continue
        invocations.append(metadata.splitlines()[0])
        assert "\n        env:\n" in metadata
        assert (
            "\n          TR_TRUST_STRIPE_ACCOUNT_ID: "
            "${{ vars.TR_TRUST_STRIPE_ACCOUNT_ID || '' }}"
        ) in metadata, metadata
        assert (
            "\n          TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION: "
            "${{ vars.TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION || '' }}"
        ) in metadata, metadata
        assert (
            "\n          TR_STRIPE_NO_LINK_TEST_PERCENT: "
            "${{ vars.TR_STRIPE_NO_LINK_TEST_PERCENT || '' }}"
        ) in metadata, metadata
    assert invocations == ["name: Warm all four regions in parallel (no traffic)"]


@pytest.mark.parametrize("bad_region", ["none", "us-central1", "southamerica-east1"])
def test_regional_smoke_overlaps_and_joins_all_verdicts(tmp_path: Path, bad_region: str) -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text())
    steps = workflow["jobs"]["rollout-secondaries"]["steps"]
    smoke = next(step["run"] for step in steps if step.get("name") == "Smoke test prod")
    regional = smoke[smoke.index("verify_region() {"):smoke.index("python3 - <<'PY'")]
    # A serial launcher cannot cross the barrier. A failed ingress read in the
    # middle of a worker must not be masked by its successful final checks.
    stubs = """
set -euo pipefail
SERVICE=router PROJECT_ID=test SHA=release
cloud_run_service_ingress() {
  [ "$2" != "$BAD" ] || return 7
  echo private
}
gcloud() {
  local target="" arg i
  for arg in "$@"; do
    case "$arg" in --region=*) target="${arg#--region=}";; esac
  done
  if [ "$2" = services ]; then
    touch "start-$target"
    for ((i=0; i<150; i++)); do
      local seen=(start-*)
      [ "${#seen[@]}" -lt 4 ] || break
      sleep .02
    done
    [ "${#seen[@]}" -eq 4 ] || return 9
    echo '{"status":{"latestReadyRevisionName":"r","latestCreatedRevisionName":"r","traffic":[{"percent":100,"revisionName":"r"}]}}'
  else
    touch "checked-$target"
    echo '{"spec":{"containers":[{"env":[{"name":"TR_RELEASE","value":"release"}]}]}}'
  fi
}
"""
    run = subprocess.run(  # noqa: S603 - local workflow fragment with fixed service stubs
        ["/bin/bash", "-c", 'BAD="$1"\n' + stubs + regional, "smoke", bad_region],
        cwd=tmp_path, capture_output=True, text=True, timeout=15, check=False,
    )
    regions = {"us-central1", "us-east4", "europe-west4", "southamerica-east1"}
    assert {p.name.removeprefix("checked-") for p in tmp_path.glob("checked-*")} == regions - {bad_region}
    assert run.returncode == (0 if bad_region == "none" else 1), run.stderr


def test_prod_smoke_checks_public_origins_and_converges_private_regions() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")

    assert "for region in us-central1 us-east4 europe-west4 southamerica-east1; do" in workflow
    smoke = workflow.split("- name: Smoke test prod", 1)[1]
    assert "source scripts/deploy/_cloud_run_revision_probe.sh" in smoke
    check_url = smoke.split("check_url() {", 1)[1].split("\n          }", 1)[0]
    assert "for attempt in 1 2 3; do" in check_url
    assert "--connect-timeout 5 --max-time 15" in check_url
    assert 'if [[ "$code" == "200" ]]; then' in check_url
    assert 'if [ "$attempt" -lt 3 ]; then' in check_url
    assert 'echo "${name} failed after 3 attempts: ${url}" >&2' in check_url
    assert "return 1" in check_url
    assert "service_ingress=$(cloud_run_service_ingress" in smoke
    assert 'if [ "${service_ingress}" = "all" ]; then' in smoke
    direct = smoke.split('if [ "${service_ingress}" = "all" ]; then', 1)[1].split("else", 1)[0]
    assert 'check_url "ready_${region}" "${service_url}/ready"' in direct
    assert 'check_url "status_${region}" "${service_url}/status.json"' in direct
    assert 'check_url "status_page_${region}" "${service_url}/status"' in direct
    assert 'check_url "leaderboard_${region}" "${service_url}/leaderboard"' in direct
    assert 'check_url "video_leaderboard_${region}" "${service_url}/leaderboard/video"' in direct
    assert "private Cloud Run ingress" in smoke
    assert "active_revision=$(jq -r" in smoke
    assert '[ "${active_count}" != "1" ]' in smoke
    assert '[ "${active_revision}" != "${latest_ready}" ]' in smoke
    assert '[ "${latest_ready}" != "${latest_created}" ]' in smoke
    assert 'gcloud run revisions describe "${active_revision}"' in smoke
    assert '[ "${active_release}" != "${SHA}" ]' in smoke
    assert '[ "${retired_secret_count}" != "0" ]' in smoke
    retired = smoke.split("retired_secret_count=$(jq -r '", 1)[1].split("' <<<", 1)[0]
    for name in (
        "TR_GOOGLE_ADS_CONVERSION_FEED_PASSWORD",
        "TR_OPS_CHAT_WEBHOOK_SECRET",
        "TR_OPS_CHAT_WEBHOOK_URLS",
    ):
        assert f'.name == "{name}"' in retired


def test_snapshot_upload_uses_isolated_iap_acceleration_without_runtime_bloat() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text())
    steps = workflow["jobs"]["sync-public-snapshots"]["steps"]
    install = next(step for step in workflow["jobs"]["migrate-schema"]["steps"]
                   if step.get("name") == "Install migration runtime")
    sync = next(step for step in steps if step.get("name") == "Sync shared public analytics snapshots")

    assert not any(dep.startswith("numpy") for dep in project["project"]["dependencies"])
    assert install["run"] == "uv sync --frozen --no-dev"
    assert "uv run --isolated --no-project --python 3.12 --with numpy==2.4.6 bash -eu -c" in sync["run"]
    assert 'export CLOUDSDK_PYTHON="$(command -v python)"' in sync["run"]
    assert "export CLOUDSDK_PYTHON_SITEPACKAGES=1" in sync["run"]
    assert sync["run"].index('"$CLOUDSDK_PYTHON" -c') < sync["run"].index(
        "scripts/deploy/sync_public_analytics_snapshots.sh --apply"
    )
    assert "import numpy" in sync["run"]


def test_snapshot_failure_is_reported_using_outcome_not_masked_conclusion() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text())
    steps = workflow["jobs"]["sync-public-snapshots"]["steps"]
    sync = next(step for step in steps if step.get("name") == "Sync shared public analytics snapshots")
    report = next(step for step in steps if step.get("name") == "Report snapshot publication failure")

    assert sync["id"] == "snapshot-sync"
    assert sync["continue-on-error"] is True
    assert "steps.snapshot-sync.outcome == 'failure'" in report["if"]
    assert "::warning::" in report["run"]
    assert "GITHUB_STEP_SUMMARY" in report["run"]
    assert "not updated" in report["run"]


def test_snapshot_sync_cannot_gate_the_control_plane_deploy() -> None:
    """A public-analytics sync must never hold the control plane hostage.

    It did on 2026-09-04: `gcloud compute scp` pushes a generated SSH key into
    project metadata, that write timed out twice at 1800s behind a backlog of
    stuck setCommonInstanceMetadata operations, and the whole deploy failed
    ~61 minutes in -- with a Stripe-credit fix sitting in the image it was
    carrying. Bounded and non-fatal, so a snapshot problem degrades snapshots.
    """
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    jobs = yaml.safe_load(workflow)["jobs"]
    publisher = jobs["sync-public-snapshots"]

    def ancestors(name: str) -> set[str]:
        return {upstream for dep in jobs[name].get("needs", [])
                for upstream in {dep, *ancestors(dep)}}

    assert {"admit-cloud", "select-release", "migrate-schema", "confirm-regions-ready",
            "confirm-still-on-main"} <= ancestors("sync-public-snapshots")
    assert "needs.confirm-still-on-main.outputs.on_main == 'true'" in publisher["if"]
    assert publisher["steps"][0]["with"]["ref"] == "${{ needs.select-release.outputs.commit }}"
    assert publisher["env"]["TR_DEPLOY_MUTEX_OPERATION"] == "${{ needs.admit-cloud.outputs.TR_DEPLOY_MUTEX_OPERATION }}"
    commands = [s.get("run", "") for s in publisher["steps"]]
    assert commands.index("bash scripts/deploy/deploy_mutex.sh assert") < next(
        i for i, command in enumerate(commands) if "sync_public_analytics_snapshots.sh --apply" in command
    )
    for lane in ("deploy", "rollout-secondaries"):
        assert "sync-public-snapshots" not in ancestors(lane)
        assert lane not in ancestors("sync-public-snapshots")
    assert "sync-public-snapshots" in jobs["finalize-cloud"]["needs"]
    assert workflow.count("sync_public_analytics_snapshots.sh --apply") == 1
    step = workflow.split("- name: Sync shared public analytics snapshots", 1)[1].split(
        "- name:", 1
    )[0]
    assert "continue-on-error: true" in step, (
        "the snapshot sync must not fail the deploy job"
    )
    # The deadline belongs on the upload, not the step: a step-level timeout
    # can sever SSH between the two `mv`s of the remote swap and leave the
    # node with no live source tree, and the next run deletes the backup.
    assert "timeout-minutes:" not in step, (
        "a step deadline can interrupt the remote swap; bound the upload instead"
    )
    script = (ROOT / "scripts/deploy/sync_public_analytics_snapshots.sh").read_text(
        encoding="utf-8"
    )
    upload = script.split("compute scp", 1)[0].rsplit("\n", 3)[-1] + script.split(
        "compute scp", 1
    )[0][-80:]
    assert "timeout -k 30 300" in script, "the snapshot upload must be time-bounded"
    assert "timeout" in upload or "timeout -k 30 300 gcloud" in script, upload
    swap = script.split("compute ssh", 1)[1]
    assert "timeout" not in swap.split("--command", 1)[0], (
        "the remote swap must not carry a deadline that can interrupt it"
    )


def test_snapshot_sync_prunes_metadata_and_uses_short_lived_access() -> None:
    """A fresh CI runner must never leave an unbounded project SSH key."""
    script = (ROOT / "scripts/deploy/sync_public_analytics_snapshots.sh").read_text(
        encoding="utf-8"
    )

    assert "gcp_ssh_metadata_hygiene.py" in script
    assert "--apply" in script
    assert "timeout -k 10 60 python3" in script
    assert "trap cleanup EXIT" in script
    assert "the daily reconciler will retry" in script
    assert script.count("--ssh-key-expire-after=10m") == 2
    assert script.count("--tunnel-through-iap") == 2


def test_scheduled_ssh_hygiene_is_api_only_and_repairs_ci_keys() -> None:
    workflow = (ROOT / ".github/workflows/check-archive-freshness.yml").read_text(
        encoding="utf-8"
    )
    standalone = ROOT / ".github/workflows/clickhouse-ssh-hygiene.yml"

    assert "schedule:" in workflow
    assert "\n  ssh-metadata-hygiene:\n" in workflow
    hygiene_job = workflow.split("\n  ssh-metadata-hygiene:\n", 1)[1]
    assert "gcp_ssh_metadata_hygiene.py" in workflow
    assert "--apply" in workflow
    # Its own group: in the deploy's group a queued hygiene job evicted a
    # pending deploy (GitHub keeps one pending run per group).
    assert "group: deploy-trusted-router" not in hygiene_job
    assert "group: ssh-metadata-hygiene" in hygiene_job
    assert "cancel-in-progress: false" in hygiene_job
    skip = hygiene_job.index("--workflow deploy.yml")
    assert "--status in_progress" in hygiene_job[skip : skip + 200]
    assert hygiene_job.index("Skip while a control-plane deploy runs") < hygiene_job.index(
        "gcp_ssh_metadata_hygiene.py"
    )
    assert "if: steps.deploys.outputs.skip == 'false'" in hygiene_job.split(
        "- name: Reconcile CI SSH metadata", 1
    )[1].split("run:", 1)[0]
    assert "compute ssh" not in hygiene_job
    assert "compute scp" not in hygiene_job
    assert not standalone.exists()


def test_public_snapshot_worker_swap_is_verified_and_rollbackable() -> None:
    script = (ROOT / "scripts/deploy/sync_public_analytics_snapshots.sh").read_text(
        encoding="utf-8"
    )

    assert "systemctl stop tr-clickhouse-public-snapshots.timer" in script
    assert "tr-clickhouse-public-snapshots.service" in script
    assert "previous_builder=" in script
    assert "rollback()" in script
    assert r"if [ \"\$count\" != 5 ]; then" in script
    assert "leaderboard_evidence" in script
    assert r"mv \"\$previous_builder\" \"\$builder\"" in script
    # Upload first, then swap (#1080): the archive must not be streamed over
    # SSH stdin. Asserted by behaviour rather than by one exact spelling, so
    # the line can carry a deadline without breaking this.
    assert "compute scp" in script
    assert '"$archive" "${NAME}:${remote_archive}"' in script
    assert '--ssh-flag="-n"' in script
    assert '--ssh-flag="-T"' in script
    assert 'tar -xzf \\"\\$archive\\" -C \\"\\$stage\\"' in script
    assert '<"$archive"' not in script
    assert 'build_clickhouse_bundle "$ROOT" "$archive" public-snapshots' in script
    assert 'source "${SCRIPT_DIR}/_clickhouse_bundle.sh"' in script
    assert 'bundle_bytes="$(wc -c < "$archive"' in script


def test_all_regions_warm_together_and_none_ramps_before_all_are_warm() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    deploy = workflow.split("\n  deploy:\n", 1)[1].split("\n  rollout-secondaries:\n", 1)[0]
    start = deploy.index("- name: Warm all four regions in parallel (no traffic)")
    end = deploy.index("- name: Wait for secondary no-traffic warms", start)
    warm = deploy[start:end]

    assert "regions=(us-central1 europe-west4 us-east4 southamerica-east1)" in warm
    assert 'if ! TR_DEPLOY_TARGET_REGIONS="${region}"' in warm
    primary_wait = warm.index('if wait "${pids[0]}"; then')
    for region, reconcile_lb, log_index in (
        ("us-central1", "1", 0),
        ("europe-west4", "0", 1),
        ("us-east4", "0", 2),
        ("southamerica-east1", "0", 3),
    ):
        invocation = (
            f'(run_warm "${{status_files[{log_index}]}}" '
            f'"{region}" "{reconcile_lb}" '
            f'"${{revision_files[{log_index}]}}") '
            f'>"${{logs[{log_index}]}}" 2>&1 &'
        )
        assert warm.index(invocation) < primary_wait
    assert warm.count('pids+=("$!")') == 4
    assert "secondary-warms.tsv" in warm
    assert '>>"${secondary_state}"' in warm
    assert "printf '\\n=== warmup: %s ===\\n' \"${regions[0]}\"" in warm
    assert 'cat "${logs[0]}"' in warm
    assert "us-central1 no-traffic warmup failed; no traffic moved" in warm
    assert "TR_DEPLOY_RECONCILE_LB" in warm
    assert "Only the primary process receives 1" in warm

    # The job that ramps needs this one, and this one moves no traffic: it
    # joins every warm, and names update-traffic only to take probe tags off.
    collector = deploy[end:]
    commands = "\n".join(line for line in deploy.splitlines() if not line.lstrip().startswith("#"))
    assert "--to-revisions" not in commands and "staged_traffic.sh" not in commands
    assert commands.count("update-traffic") == commands.count("--remove-tags staged-probe") == 1
    assert "steps.warm_all.outputs.us_central1_revision" in deploy
    assert "if: ${{ always() }}" in collector
    assert 'kill -0 "${pid}"' in collector
    assert 'done <"${secondary_state}"' in collector
    assert 'key="${region//-/_}_revision"' in collector
    for region in ("europe-west4", "us-east4", "southamerica-east1"):
        key = region.replace("-", "_") + "_revision"
        assert f"steps.wait_secondary_warms.outputs.{key}" in deploy
    assert "no traffic moved in any region" in collector
    assert "ramp_secondaries" not in commands and "timeout-minutes: 55" in deploy
    assert "deploy_mutex.sh release" not in deploy
    finalization = yaml.safe_load(workflow)["jobs"]["finalize-cloud"]
    assert "always()" in finalization["if"]
    assert "deploy" in finalization["needs"]
    assert "rollout-secondaries" in finalization["needs"]
    assert 'export TR_DEPLOY_OUTCOME=failure' in str(finalization)


def test_the_job_budgets_cover_their_steps() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text())
    warm = workflow["jobs"]["deploy"]
    steps = warm["steps"]
    # Setup, every warm-up from its start to the end of the join, cleanup.
    assert 5 + 40 + 5 <= warm["timeout-minutes"] <= 60
    # The serial fallback: us-central1 to its worker's limit, three ramps that
    # each hand over within some ten minutes, the last one's drain of up to 20,
    # and the completion gates.
    rollout = workflow["jobs"]["rollout-secondaries"]["timeout-minutes"]
    assert WORKER_TIMEOUT == 35 * 60
    assert 35 + 3 * 10 + 20 + 30 <= rollout <= 130
    collector = next(step for step in steps if step.get("id") == "wait_secondary_warms")["run"]
    assert collector.count("poll_deadline=") == 1
    assert collector.index("poll_deadline=") < collector.index("while IFS=")


@pytest.mark.parametrize(("minutes_ago", "statuses", "passes"), [
    (1, ("0", "0", "0"), True), (45, ("0", "0", "0"), True), (1, ("0", "7", "0"), False), (40, ("0", None, "0"), False)])
def test_the_warm_ups_are_joined_until_40_minutes_after_their_start(
    tmp_path: Path, minutes_ago: int, statuses: tuple[str | None, ...], passes: bool,
) -> None:
    steps = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text())["jobs"]["deploy"]["steps"]
    starts = next(step for step in steps if step.get("id") == "warm_all")["run"]
    assert starts.index('date +%s >"${RUNNER_TEMP}/warms-started"') < starts.index('(run_warm "')
    collector = next(step for step in steps if step.get("id") == "wait_secondary_warms")["run"]
    (tmp_path / "warms-started").write_text(f"{int(time.time()) - minutes_ago * 60}\n")
    regions = ("europe-west4", "us-east4", "southamerica-east1")
    with (tmp_path / "secondary-warms.tsv").open("w") as state:
        for region, status in zip(regions, statuses, strict=True):
            files = [tmp_path / f"{name}-{region}" for name in ("log", "status", "revision")]
            files[0].write_text(f"log of {region}\n")
            files[1].write_text(f"{status}\n" if status else "")
            files[2].write_text(f"new-{region}\n")
            # Without a status its process still runs: this test's own.
            state.write("\t".join([region, str(os.getpid()), *map(str, files)]) + "\n")
    output = tmp_path / "output"
    run = subprocess.run(["bash", "-c", collector], capture_output=True, text=True, timeout=120,  # noqa: S603, S607
                         env={**os.environ, "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(output)})
    assert (run.returncode == 0) is passes, run.stdout + run.stderr
    late = "::error::us-east4 warm produced no status within 40 minutes" in run.stdout
    assert late is (None in statuses)
    assert output.read_text().splitlines() == [
        f"{region.replace('-', '_')}_revision=new-{region}"
        for region, status in zip(regions, statuses, strict=True) if status == "0"]


def test_secondaries_ramp_under_one_coordinator() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    rollout = workflow.split("\n  rollout-secondaries:\n", 1)[1].split(
        "\n  public-surface-companion:\n", 1
    )[0]

    assert "needs: [deploy]" in rollout
    _assert_rollout_secondaries_requires_successful_deploy(workflow)
    first_step = rollout.index("- name: Import production deployment mutex fence")
    checkout = rollout.index("- uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1")
    assert first_step < checkout
    assert "needs.deploy.outputs.TR_DEPLOY_MUTEX_OPERATION" in rollout
    assert "needs.deploy.outputs.TR_DEPLOY_MUTEX_GENERATION" in rollout
    assert 'echo "TR_DEPLOY_MUTEX_OPERATION=${DEPLOY_MUTEX_OPERATION}"' in rollout
    assert 'echo "TR_DEPLOY_MUTEX_GENERATION=${DEPLOY_MUTEX_GENERATION}"' in rollout

    ramp_step = rollout.index("- name: Ramp all four regions with supervised overlapping drains\n")
    ramp = rollout[ramp_step : rollout.index("- name: Deploy synthetic monitor", ramp_step)]
    assert "run: python3 scripts/deploy/coordinate_secondaries.py" in ramp
    # The serial fallback is a repository variable, not a code change.
    assert "TR_DEPLOY_SECONDARIES_SERIAL: ${{ vars.TR_DEPLOY_SECONDARIES_SERIAL }}" in ramp
    # What the worker of each region needs, us-central1 like the others.
    env = next(step["env"] for step in yaml.safe_load(workflow)["jobs"]["rollout-secondaries"]["steps"]
               if step.get("id") == "ramp")
    for name, region in (("US_CENTRAL1", "us_central1"), ("EU", "europe_west4"), ("US_EAST4", "us_east4"),
                         ("SOUTHAMERICA_EAST1", "southamerica_east1")):
        assert env[f"PREV_{name}"] == f"${{{{ needs.deploy.outputs.previous_{region}_revision }}}}"
        assert env[f"NEW_{name}"] == f"${{{{ needs.deploy.outputs.{region}_revision }}}}"
    assert env["TR_WATCHDOG_SLO_CLASS"] == "router_core"
    assert env["TR_STAGED_WATCHDOG_SKIP_BASELINE"] == "${{ inputs.hotfix == true && '1' || '0' }}"
    assert env["TR_BILLING_5XX_GATE_SKIP"] == "${{ inputs.hotfix == true && 'true' || 'false' }}"
    assert "run: |" not in ramp

    script = (ROOT / "scripts/deploy/ramp_secondaries.sh").read_text(encoding="utf-8")
    staged_call = script.index('bash "${SCRIPT_DIR}/staged_traffic.sh"')
    stamp = script.index('rollout_started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"')
    final_gates = script.index("! final_gates ")
    assert stamp < staged_call < final_gates

    assert "Later regions remain warm at zero traffic and never received traffic" in script
    assert "#695 (billing 5xx, 2026-08-20)" in script
    assert "--slo-class router_core" in script
    assert "secondary-started-" not in script

    assert "deploy_mutex.sh release" not in rollout
    finalization = yaml.safe_load(workflow)["jobs"]["finalize-cloud"]
    assert {"rollout-secondaries", "public-surface-companion", "verify-cloud-complete"} <= set(finalization["needs"])


def test_rollout_secondaries_deploy_result_gate_rejects_bare_success_mutation() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    mutated = workflow.replace(
        ROLLOUT_SECONDARIES_DEPLOY_GATE,
        "if: ${{ github.repository == 'Lore-Hex/quill-router' && success() }}",
        1,
    )
    assert mutated != workflow, "mutation target must exist in deploy.yml"

    with pytest.raises(AssertionError, match="must require needs.deploy.result"):
        _assert_rollout_secondaries_requires_successful_deploy(mutated)


def test_full_convergence_jobs_need_rollout_secondaries() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    companion = workflow.split("\n  public-surface-companion:\n", 1)[1].split(
        "\n  verify-cloud-complete:\n", 1
    )[0]
    verify = workflow.split("\n  verify-cloud-complete:\n", 1)[1]

    assert "needs: [rollout-secondaries, admit-cloud, select-release]" in companion
    assert "needs: [rollout-secondaries, select-release]" in verify
    assert "needs.rollout-secondaries.result != 'skipped'" in verify


def test_regional_hold_is_read_by_both_traffic_jobs() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    deploy = workflow.split("\n  deploy:\n", 1)[1].split(
        "\n  rollout-secondaries:\n", 1
    )[0]
    rollout = workflow.split("\n  rollout-secondaries:\n", 1)[1].split(
        "\n  public-surface-companion:\n", 1
    )[0]

    binding = "TR_DEPLOY_HOLD_REGIONS: ${{ vars.TR_DEPLOY_HOLD_REGIONS }}"
    assert binding in deploy
    assert binding in rollout
    assert "deploy_region_is_held \"$region\"" in deploy
    ramp = (ROOT / "scripts/deploy/ramp_secondaries.sh").read_text(encoding="utf-8")
    assert ramp.count('deploy_region_is_held "$region"') == 2


def test_no_step_of_the_workflow_moves_traffic_itself() -> None:
    # The scripts hold the deploy fence before each shift and rollback, and the
    # primary's gates and rollbacks run there (tests/test_region_admission.py).
    jobs = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8"))["jobs"]
    for name, job in jobs.items():
        for step in job.get("steps", []):
            assert "--to-revisions" not in step.get("run", ""), (name, step.get("name"))


def test_billing_path_gate_only_attributes_errors_to_candidate_revision() -> None:
    script = (ROOT / "scripts/deploy/assert_no_billing_5xx.sh").read_text(encoding="utf-8")

    assert 'REVISION="${3:?usage:' in script
    assert 'resource.labels.revision_name=\\"${REVISION}\\"' in script
    ramp = (ROOT / "scripts/deploy/ramp_secondaries.sh").read_text(encoding="utf-8")
    assert 'assert_no_billing_5xx.sh" "${region}" "${started_at}" "${revision}"' in ramp


def test_superseded_push_stops_before_production_mutation() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    confirm = workflow.index("confirm-current-main:")
    admit = workflow.index("\n  admit-cloud:", confirm)
    deploy = workflow.index("\n  deploy:", admit)
    mutation = workflow.index("- name: Capture pre-deploy revisions", deploy)

    # The check precedes the lease (2026-10-22): a superseded run skips before
    # it waits for or holds the production mutex.
    assert confirm < admit < deploy < mutation
    assert "superseded_deploy.py --mode main-head" in workflow[confirm:admit]
    assert 'echo "proceed=false" >> "$GITHUB_OUTPUT"' in workflow[confirm:deploy]
    assert (
        "if: ${{ github.repository == 'Lore-Hex/quill-router' && "
        "needs.confirm-current-main.outputs.proceed == 'true' }}" in workflow
    )


def test_rollback_capture_uses_the_sole_serving_revision() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    start = workflow.index("- name: Capture pre-deploy revisions")
    end = workflow.index("- name: Warm all four regions in parallel", start)
    capture = workflow[start:end]

    assert "set -euo pipefail" in capture
    assert "--format=json" in capture
    assert "scripts/deploy/resolve_active_revision.py" in capture
    assert "status.traffic[0]" not in capture
    assert "|| true" not in capture
    assert "has no unambiguous 100%-traffic rollback revision" in capture


def test_runtime_secret_validation_is_parallel_and_does_not_restore_stale_ses_keys() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    sync = workflow.index("sync-runtime-secrets:")
    end = workflow.index("\n  confirm-still-on-main:", sync)
    section = workflow[sync:end]

    assert "needs: [gate-on-ci, admit-cloud, select-release]" in section
    assert "trustedrouter-aws-access-key-id" in section
    assert "gcloud secrets versions access latest" in section
    assert "secrets.TR_AWS_ACCESS_KEY_ID" not in section
    assert "secrets.TR_AWS_SECRET_ACCESS_KEY" not in section
    assert "trustedrouter-clickhouse-provider-read-password" in section
    assert "run: bash scripts/deploy/secrets.sh" not in workflow


def test_shared_load_balancer_is_reconciled_once_per_workflow() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")

    assert workflow.count('"us-central1" "1" "${revision_files[0]}"') == 1
    for region in ("europe-west4", "us-east4", "southamerica-east1"):
        assert workflow.count(f'"{region}" "0"') == 1
    assert 'TR_DEPLOY_RECONCILE_LB="${reconcile_lb}"' in workflow


def test_probe_tag_is_hoisted_and_watchdog_baseline_overlaps_traffic_shift() -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text(encoding="utf-8")
    staged = (ROOT / "scripts/deploy/staged_traffic.sh").read_text(encoding="utf-8")

    assert "warm_no_traffic_candidate" in rollout
    assert "cloud_run_probe_tag_reconcile" in rollout
    assert '"${base_url}/ready"' in rollout
    verify = staged.index("probe tag already resolves to warmed revision")
    reconcile = staged.index("cloud_run_probe_tag_reconcile", staged.index("configure_probe_tag()"))
    assert verify < reconcile

    watchdog_start = staged.index('python3 "${SCRIPT_DIR}/watchdog.py"', staged.index("start_watchdog()"))
    watchdog_background = staged.index("&", watchdog_start)
    shift = staged.index('shift_traffic "$stage_pct"', watchdog_background)
    gate = staged.index(': >"$WATCHDOG_GATE_FILE"', shift)
    wait = staged.index('wait_or_go_back "$WATCHDOG_PID"', gate)
    assert watchdog_start < watchdog_background < shift < gate < wait
    assert "--start-gate-file" in staged[watchdog_start:shift]
    final_baseline = staged.index("start_final_baseline")
    final_shift = staged.rindex("shift_traffic 100")
    assert final_baseline < final_shift
    final_capture = staged.rindex("\nstart_final_baseline\n")
    final_ready = staged.index("\nfinish_final_baseline\n", final_capture)
    assert final_capture < final_ready < final_shift

    ramp = (ROOT / "scripts/deploy/ramp_secondaries.sh").read_text(encoding="utf-8")
    assert 'watchdog_args+=(--baseline-input "$baseline")' in ramp
    assert '"$rollout_started_at" "$revision" "$watchdog_baseline"; then' in ramp


def test_mutex_acquire_step_cannot_swallow_a_blocked_exit() -> None:
    """A blocked acquire must fail the step.

    GitHub's default run shell is `bash -e` WITHOUT pipefail, so piping
    acquire into tee makes the step's exit code tee's — a refused lock
    would deploy WITHOUT holding it. The acquire invocation must therefore
    never sit on the left of an unguarded pipe.
    """
    workflow = (ROOT / ".github" / "workflows" / "deploy-production.yml").read_text(encoding="utf-8")
    for line in workflow.splitlines():
        if "deploy_mutex.sh acquire" in line and "|" in line.split("acquire", 1)[1]:
            raise AssertionError(
                "deploy_mutex.sh acquire is piped; a blocked acquire would "
                "exit 0 through the pipe under bash -e without pipefail: " + line.strip()
            )


def test_enclave_inventory_is_separate_from_live_control_plane_regions() -> None:
    assert ENCLAVE_REGIONS == ("us-central1", "us-east4", "europe-west4", "us-west1")
    assert "southamerica-east1" not in ENCLAVE_REGIONS
    assert Settings().regions == ",".join(ENCLAVE_REGIONS)
    assert set(SMOKE_REGIONS) - {"us", "europe"} == set(ENCLAVE_REGIONS)
    assert SMOKE_REGIONS["us"] == SMOKE_REGIONS["us-central1"]
    assert SMOKE_REGIONS["europe"] == SMOKE_REGIONS["europe-west4"]
    assert SMOKE_REGIONS["us-west1"] == "https://api-us-west1.quillrouter.com"

    # The two inventories differ in BOTH directions. southamerica-east1 is a
    # control plane with no gateway (its enclave MIG was retired); us-west1 is
    # a gateway with no control plane (it reaches one through the global load
    # balancer). Pinned as sets so that adding a Cloud Run region for us-west1,
    # or a gateway-only region nobody declared, has to be said here.
    assert ENCLAVE_REGIONS_WITHOUT_LOCAL_CONTROL_PLANE == frozenset({"us-west1"})
    assert set(ENCLAVE_REGIONS) >= ENCLAVE_REGIONS_WITHOUT_LOCAL_CONTROL_PLANE

    library = (ROOT / "scripts/deploy/_lib.sh").read_text()
    match = re.search(r'TR_CONTROL_PLANE_REGIONS:-([^}]+)', library)
    assert match is not None
    control_plane_regions = set(match.group(1).split(","))
    assert control_plane_regions == (
        set(ENCLAVE_REGIONS) - ENCLAVE_REGIONS_WITHOUT_LOCAL_CONTROL_PLANE
    ) | {"southamerica-east1"}


def test_settle_worker_follows_router_rollout_and_uses_the_regional_hold() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text())["jobs"]
    worker = jobs["settle-drain-worker"]
    assert worker["needs"] == ["rollout-secondaries", "admit-cloud", "select-release"]
    assert jobs["rollout-secondaries"]["needs"] == ["deploy"]
    assert worker["env"]["TR_DEPLOY_HOLD_REGIONS"] == "${{ vars.TR_DEPLOY_HOLD_REGIONS }}"
    assert worker["env"]["REGION"] == "us-central1"
    script = (ROOT / "scripts/deploy/settle_drain_worker.sh").read_text()
    assert 'REGION=us-central1' in script
    assert script.index('deploy_region_is_held "$REGION"') < script.index('gc run deploy')
    # Admission covers every workspace since 2026-11-10 (an empty pilot set in
    # all mode); protection stays on and router fast drain stays off.
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()
    expected = {
        "TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED": "false",
        "TR_ASYNC_SETTLE_ENABLED": "true",
        "TR_ASYNC_SETTLE_PROTECTION": "true",
        "TR_ASYNC_SETTLE_ADMISSION_REFRESH_ENABLED": "true",
        "TR_ASYNC_SETTLE_HANDOFF_MODE": "memory",
        "TR_ASYNC_SETTLE_PILOT_WORKSPACES": "",
        "TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES": "45819281-0ce9-4811-a0cd-c660ab3a116d",
        "TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES":
            "84cbb802-e054-486a-9226-e3cda4a799fb,8b682b96-d8ef-4631-b0ee-bbf41816f1f8,"
            "162e441a-5d13-414f-92bd-7c6cd805faa3",
    }
    for pin, value in expected.items():
        # Exactly one literal assignment per pin; no caller inheritance or later override.
        assert [line.strip() for line in rollout.splitlines() if pin in line] == [
            f'"{pin}={value}"'
        ]
