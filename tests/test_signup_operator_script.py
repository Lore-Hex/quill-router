from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _write_harness(
    tmp_path: Path,
    *,
    bad_region: str = "",
    bad_candidate_region: str = "",
    traffic_failure_region: str = "",
    inherited_probe: dict[str, object] | None = None,
    regions: str = "region-a,region-b",
    surface: str = "control",
    bridge: str = "",
    lease_refused: bool = False,
    lease_assert_fails: bool = False,
    template_image: str = "img-serving",
    candidate_image: str = "",
    template_tag: str = "tr-fastpath-client",
    candidate_tag: str = "",
) -> tuple[Path, Path]:
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    script = deploy / "set_new_signups.sh"
    shutil.copy2(ROOT / "scripts/deploy/set_new_signups.sh", script)
    # Exercise the real shared revision policy in every target region.
    for helper in ("_lib.sh", "_active_revision.sh", "deploy_mutex.sh"):
        shutil.copy2(ROOT / "scripts/deploy" / helper, deploy / helper)
    # The real deploy_mutex.sh API over a recording coordinator: every lease
    # call lands in the same log as the gcloud calls, so order is checkable.
    coordinator = deploy / "cloud_rollout.py"
    coordinator.write_text(
        r'''import os
import sys

command = sys.argv[1]
with open(os.environ["FAKE_GCLOUD_LOG"], "a", encoding="utf-8") as log:
    outcome = os.environ.get("TR_DEPLOY_OUTCOME", "")
    component = os.environ.get("TR_DEPLOY_COMPONENT", "")
    log.write(f"lease {command} {component} {outcome}".rstrip() + "\n")
if command == "assert" and os.environ.get("FAKE_LEASE_ASSERT_FAILS") == "1":
    print("lease fence lost", file=sys.stderr)
    sys.exit(1)
if command == "acquire":
    if os.environ.get("FAKE_LEASE_REFUSED") == "1":
        print("gcp/control-plane is blocked; recover it before any other gcp rollout", file=sys.stderr)
        sys.exit(1)
    print("TR_DEPLOY_MUTEX_OPERATION=harness-op")
    print("TR_DEPLOY_MUTEX_GENERATION=0")
    print("TR_DEPLOY_MUTEX_CREATED_AT=2026-12-03T00:00:00+00:00")
    print("TR_DEPLOY_MUTEX_CLOUD=gcp")
''',
        encoding="utf-8",
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "gcloud"
    fake.write_text(
        r'''#!/usr/bin/env bash
set -euo pipefail
# The real library resolves the project number before the operator command.
if [ "$1" = --project ]; then shift 2; fi
if [ "$1 $2" = "projects describe" ]; then echo 123456789; exit 0; fi
printf '%s\n' "$*" >>"$FAKE_GCLOUD_LOG"
region=""
for arg in "$@"; do
  case "$arg" in --region=*) region="${arg#--region=}" ;; esac
done
state="$FAKE_GCLOUD_STATE/$region"
mkdir -p "$state"
if [ "$1 $2 $3" = "run services describe" ]; then
  revision="$(cat "$state/serving" 2>/dev/null || printf 'trusted-router-old')"
  # The template a `services update` builds from: the serving config unless a
  # staged or rejected deploy left another image there.
  # The service writes its network without spaces, and a revision with them.
  printf '{"spec":{"template":{"metadata":{"annotations":{"run.googleapis.com/network-interfaces":"[{\\"network\\":\\"default\\",\\"tags\\":[\\"%s\\"]}]"}},"spec":{"containers":[{"image":"%s","env":[{"name":"TR_SERVICE_SURFACE","value":"%s"},{"name":"TR_ALLOW_DEPLOYED_COMBINED_SURFACE","value":"%s"}]}]}}},"status":{"traffic":[{"percent":100,"revisionName":"%s"}]}}\n' "$FAKE_TEMPLATE_TAG" "${FAKE_TEMPLATE_IMAGE:-img-serving}" "${FAKE_SURFACE:-control}" "${FAKE_BRIDGE:-}" "$revision"
elif [ "$1 $2 $3" = "run revisions describe" ]; then
  revision="$4"
  surface="${FAKE_SURFACE:-control}"
  if [ "$region" = "${FAKE_BAD_REGION:-}" ] && [ "$revision" = trusted-router-old ]; then
    surface=public
  fi
  if [ "$region" = "${FAKE_BAD_CANDIDATE_REGION:-}" ] && [ "$revision" != trusted-router-old ]; then
    surface=public
  fi
  gate="$(cat "$state/gate" 2>/dev/null || printf true)"
  image=img-serving tag=tr-fastpath-client
  if [ "$revision" != trusted-router-old ]; then
    tag="${FAKE_CANDIDATE_TAG:-$FAKE_TEMPLATE_TAG}"
    image="$(cat "$state/candidate_image" 2>/dev/null || printf img-serving)"
  fi
  printf '{"metadata":{"annotations":{"run.googleapis.com/network-interfaces":"[{\\"network\\": \\"default\\", \\"tags\\": [\\"%s\\"]}]"}},"spec":{"containers":[{"image":"%s","env":[{"name":"TR_SERVICE_SURFACE","value":"%s"},{"name":"TR_NEW_SIGNUPS_ENABLED","value":"%s"},{"name":"TR_ALLOW_DEPLOYED_COMBINED_SURFACE","value":"%s"}]}]}}\n' "$tag" "$image" "$surface" "$gate" "${FAKE_BRIDGE:-}"
elif [ "$1 $2 $3" = "run services update" ]; then
  suffix="" desired=""
  probe="${FAKE_INHERITED_PROBE}"
  previous=""
  for arg in "$@"; do
    if [ "$previous" = --liveness-probe ]; then
      probe="$(/usr/bin/python3 -c '
import json,sys
probe={"httpGet": {}}
for field in sys.argv[1].split(","):
    key,value=field.split("=",1)
    if key.startswith("httpGet."):
        probe["httpGet"][key.split(".")[1]]=int(value) if key.endswith("port") else value
    else:
        probe[key]=int(value)
print(json.dumps(probe))
' "$arg")"
    fi
    case "$arg" in
      --revision-suffix=*) suffix="${arg#--revision-suffix=}" ;;
      --update-env-vars=TR_NEW_SIGNUPS_ENABLED=*) desired="${arg##*=}" ;;
    esac
    previous="$arg"
  done
  revision="trusted-router-${suffix}"
  printf '%s\n' "${FAKE_CANDIDATE_IMAGE:-${FAKE_TEMPLATE_IMAGE:-img-serving}}" >"$state/candidate_image"
  printf '%s\n' "$desired" >"$state/gate"
  printf '%s\n' "$probe" >"$state/probe"
  printf '%s\n' "$revision"
elif [ "$1 $2 $3" = "run services update-traffic" ]; then
  for arg in "$@"; do
    case "$arg" in --to-revisions=*) revision="${arg#--to-revisions=}"; revision="${revision%=100}" ;; esac
  done
  if [ "$region" = "${FAKE_TRAFFIC_FAILURE_REGION:-}" ] \
      && [ "$revision" != trusted-router-old ]; then
    printf '%s\n' "$revision" >"$state/serving"
    exit 73
  fi
  printf '%s\n' "$revision" >"$state/serving"
else
  printf 'unexpected fake gcloud call: %s\n' "$*" >&2
  exit 91
fi
''',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    jq = fake_bin / "jq"
    jq.write_text(
        r'''#!/usr/bin/python3
import json
import sys

payload = json.load(sys.stdin)
if "--arg" in sys.argv:
    index = sys.argv.index("--arg")
    name = sys.argv[index + 2]
    env = payload["spec"]["containers"][0].get("env", [])
    print(next((item.get("value", "") for item in env if item.get("name") == name), ""))
else:
    revisions = {
        item["revisionName"]
        for item in payload.get("status", {}).get("traffic", [])
        if item.get("percent", 0) == 100
    }
    if len(revisions) != 1:
        raise SystemExit(5)
    print(next(iter(revisions)))
''',
        encoding="utf-8",
    )
    jq.chmod(0o755)
    log = tmp_path / "gcloud.log"
    state = tmp_path / "state"
    state.mkdir()
    env = tmp_path / "env.json"
    env.write_text(
        json.dumps(
            {
                "PATH": f"{fake_bin}:/bin:/usr/bin",
                "PROJECT_ID": "harness-project",
                "SERVICE": "trusted-router",
                "IMAGE": "harness-image",
                "TR_REGIONS": regions,
                "TR_CONTROL_PLANE_REGIONS": regions,
                "TR_TRUST_STRIPE_ACCOUNT_ID": "acct_harness",
                "FAKE_GCLOUD_LOG": str(log),
                "FAKE_GCLOUD_STATE": str(state),
                "FAKE_BAD_REGION": bad_region,
                "FAKE_BAD_CANDIDATE_REGION": bad_candidate_region,
                "FAKE_TRAFFIC_FAILURE_REGION": traffic_failure_region,
                "FAKE_INHERITED_PROBE": json.dumps(inherited_probe),
                "FAKE_SURFACE": surface,
                "FAKE_BRIDGE": bridge,
                "FAKE_LEASE_REFUSED": "1" if lease_refused else "0",
                "FAKE_LEASE_ASSERT_FAILS": "1" if lease_assert_fails else "0",
                "FAKE_TEMPLATE_IMAGE": template_image,
                "FAKE_CANDIDATE_IMAGE": candidate_image,
                "FAKE_TEMPLATE_TAG": template_tag,
                "FAKE_CANDIDATE_TAG": candidate_tag,
            }
        ),
        encoding="utf-8",
    )
    return script, env


def _run(script: Path, env_file: Path, action: str) -> subprocess.CompletedProcess[str]:
    env = json.loads(env_file.read_text(encoding="utf-8"))
    inherited = {
        name: value for name, value in os.environ.items() if not name.startswith("TR_DEPLOY_")
    }
    return subprocess.run(  # noqa: S603 - copied repo script under a fake CLI PATH.
        ["/bin/bash", str(script), action],
        text=True,
        capture_output=True,
        env={**inherited, **env},
        check=False,
    )


def test_signup_operator_moves_every_control_region_and_verifies_serving_revision(
    tmp_path: Path,
) -> None:
    script, env_file = _write_harness(tmp_path)

    result = _run(script, env_file, "disable")

    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "gcloud.log").read_text(encoding="utf-8").splitlines()
    updates = [call for call in calls if call.startswith("run services update ")]
    traffic = [call for call in calls if call.startswith("run services update-traffic ")]
    assert len(updates) == 2
    assert len(traffic) == 2
    assert all("--no-traffic" in call for call in updates)
    assert all("latestCreatedRevisionName" in call for call in updates)
    assert all("TR_NEW_SIGNUPS_ENABLED=false" in call for call in updates)
    assert all("=100" in call for call in traffic)
    assert "new account creation is off" in result.stderr
    first_traffic = min(index for index, call in enumerate(calls) if call.startswith("run services update-traffic "))
    assert all(
        any(
            call.startswith("run revisions describe") and f"--region={region}" in call
            for call in calls[:first_traffic]
        )
        for region in ("region-a", "region-b")
    )
    assert not any(
        call.startswith("run services describe") and "latestCreatedRevisionName" in call
        for call in calls
    )


def test_signup_operator_preflights_the_whole_fleet_before_any_mutation(
    tmp_path: Path,
) -> None:
    script, env_file = _write_harness(tmp_path, bad_region="region-b")

    result = _run(script, env_file, "disable")

    assert result.returncode != 0
    assert "expected control" in result.stderr
    calls = (tmp_path / "gcloud.log").read_text(encoding="utf-8").splitlines()
    assert not any(call.startswith("run services update ") for call in calls)
    assert not any(call.startswith("run services update-traffic ") for call in calls)


def test_signup_operator_rejects_unknown_action_without_cloud_calls(tmp_path: Path) -> None:
    script, env_file = _write_harness(tmp_path)

    result = _run(script, env_file, "toggle")

    assert result.returncode == 2
    assert "usage:" in result.stderr
    assert not (tmp_path / "gcloud.log").exists()


def test_signup_operator_validates_every_staged_candidate_before_traffic(
    tmp_path: Path,
) -> None:
    script, env_file = _write_harness(tmp_path, bad_candidate_region="region-b")

    result = _run(script, env_file, "disable")

    assert result.returncode != 0
    assert "staged" in result.stderr
    calls = (tmp_path / "gcloud.log").read_text(encoding="utf-8").splitlines()
    assert len([call for call in calls if call.startswith("run services update ")]) == 2
    assert not any(call.startswith("run services update-traffic ") for call in calls)


def test_signup_operator_rolls_back_prior_regions_when_promotion_fails(
    tmp_path: Path,
) -> None:
    script, env_file = _write_harness(tmp_path, traffic_failure_region="region-b")

    result = _run(script, env_file, "disable")

    assert result.returncode != 0
    assert "rolling back" in result.stderr
    state = tmp_path / "state"
    assert (state / "region-a" / "serving").read_text(encoding="utf-8").strip() == (
        "trusted-router-old"
    )


def _calls(tmp_path: Path) -> list[str]:
    return (tmp_path / "gcloud.log").read_text(encoding="utf-8").splitlines()


def test_signup_operator_mutates_only_under_the_deploy_lease(tmp_path: Path) -> None:
    # A deploy ramping while the switch moves traffic (or the reverse) is the
    # race the production lease exists to prevent.
    script, env_file = _write_harness(tmp_path)

    result = _run(script, env_file, "disable")

    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    acquire = calls.index("lease acquire control-plane")
    first_mutation = min(
        index for index, call in enumerate(calls) if call.startswith("run services update")
    )
    assert acquire < first_mutation
    assert calls[-1] == "lease release control-plane success"
    assert calls.count("lease acquire control-plane") == 1


def test_signup_operator_refused_lease_changes_nothing(tmp_path: Path) -> None:
    script, env_file = _write_harness(tmp_path, lease_refused=True)

    result = _run(script, env_file, "disable")

    assert result.returncode != 0
    assert "blocked" in result.stderr
    # The operator is told the way out instead of a bare refusal.
    assert "TR_DEPLOY_WAIT_SECONDS" in result.stderr
    assert "operation=recover" in result.stderr
    calls = _calls(tmp_path)
    assert not any(call.startswith("run services update") for call in calls)
    assert not any(call.startswith("lease release") for call in calls)


def test_signup_operator_refused_preflight_never_takes_the_lease(tmp_path: Path) -> None:
    # A failure under the lease records it blocked; a fleet the script refuses
    # outright must not cost an operator a lease recovery.
    script, env_file = _write_harness(tmp_path, bad_region="region-b")

    result = _run(script, env_file, "disable")

    assert result.returncode != 0
    assert not any(call.startswith("lease ") for call in _calls(tmp_path))


def test_signup_operator_accepts_the_bridged_combined_service(tmp_path: Path) -> None:
    script, env_file = _write_harness(tmp_path, surface="combined", bridge="true")

    result = _run(script, env_file, "disable")

    assert result.returncode == 0, result.stderr
    assert "new account creation is off" in result.stderr


def test_signup_operator_refuses_combined_without_its_bridge(tmp_path: Path) -> None:
    script, env_file = _write_harness(tmp_path, surface="combined", bridge="")

    result = _run(script, env_file, "disable")

    assert result.returncode != 0
    assert "surface=combined-without-bridge" in result.stderr
    assert not any(call.startswith("run services update") for call in _calls(tmp_path))


def test_signup_operator_refuses_a_template_ahead_of_the_serving_revision(tmp_path: Path) -> None:
    # After a rejected deploy the template keeps that deploy's image, and
    # `services update` builds from the template: this switch would promote
    # the rejected image to 100% everywhere with no canary.
    script, env_file = _write_harness(tmp_path, template_image="img-rejected")

    result = _run(script, env_file, "disable")

    assert result.returncode != 0
    assert "template differs from serving" in result.stderr
    calls = _calls(tmp_path)
    assert not any(call.startswith("run services update") for call in calls)
    assert not any(call.startswith("lease ") for call in calls)


def test_signup_operator_refuses_a_template_without_the_serving_network_tag(tmp_path: Path) -> None:
    # Everything else is the same. Without its tag a router reaches no fast path
    # node, and each leased call of it would wait until it times out.
    script, env_file = _write_harness(tmp_path, template_tag="another-tag")

    result = _run(script, env_file, "disable")

    assert result.returncode != 0
    assert "template differs from serving" in result.stderr
    assert not any(call.startswith("run services update") for call in _calls(tmp_path))


def test_signup_operator_never_promotes_a_candidate_without_the_network_tag(tmp_path: Path) -> None:
    script, env_file = _write_harness(tmp_path, candidate_tag="another-tag")

    result = _run(script, env_file, "disable")

    assert result.returncode != 0
    assert "does not match serving" in result.stderr
    assert not any(call.startswith("run services update-traffic ") for call in _calls(tmp_path))


def test_signup_operator_never_promotes_a_candidate_unlike_the_serving_revision(
    tmp_path: Path,
) -> None:
    # A deploy that staged between the preflight and the update would make
    # the candidate differ; it is refused before any traffic moves.
    script, env_file = _write_harness(tmp_path, candidate_image="img-other")

    result = _run(script, env_file, "disable")

    assert result.returncode != 0
    assert "does not match serving" in result.stderr
    calls = _calls(tmp_path)
    assert any(call.startswith("run services update ") for call in calls)
    assert not any(call.startswith("run services update-traffic ") for call in calls)
    # Revisions were created under the lease: it is recorded blocked.
    assert calls[-1] == "lease release control-plane failure"


def test_signup_operator_failure_before_any_change_releases_the_lease_normally(
    tmp_path: Path,
) -> None:
    script, env_file = _write_harness(tmp_path, lease_assert_fails=True)

    result = _run(script, env_file, "disable")

    assert result.returncode != 0
    calls = _calls(tmp_path)
    assert not any(call.startswith("run services update") for call in calls)
    assert calls[-1] == "lease release control-plane success"


def test_signup_operator_pins_the_control_plane_lease_component(tmp_path: Path) -> None:
    script, env_file = _write_harness(tmp_path)
    env = json.loads(env_file.read_text(encoding="utf-8"))
    env["TR_DEPLOY_COMPONENT"] = "gateway"
    env_file.write_text(json.dumps(env), encoding="utf-8")

    result = _run(script, env_file, "disable")

    assert result.returncode == 0, result.stderr
    assert "lease acquire control-plane" in _calls(tmp_path)
