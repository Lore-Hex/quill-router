"""Run the deployed offer CLI once on the exchange network, never on the scheduler."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import uuid
from typing import Any

PROJECT = "quill-cloud-proxy"
REGIONS = ("us-central1", "us-east4", "europe-west4", "southamerica-east1")
ACCOUNT = f"trusted-router-control-run@{PROJECT}.iam.gserviceaccount.com"
IMAGE = f"us-central1-docker.pkg.dev/{PROJECT}/trusted-router/trusted-router@sha256:"
MODULE = "trusted_router.token_auction.offer_cli"
COMMON = (
    "TR_GCP_PROJECT_ID",
    "TR_SPANNER_INSTANCE_ID",
    "TR_SPANNER_DATABASE_ID",
    "TR_AUCTION_ENABLED",
    "TR_AUCTION_DATABASE_AUTH",
    "TR_AUCTION_DATABASE_URL",
    "TR_AUCTION_DATABASE_CA_PEM",
)
POLICY = ("TR_AUCTION_SELLING_PROVIDERS", "TR_AUCTION_ALLOWED_WORKSPACES", "TR_AUCTION_GRADES")


def cloud(*args: str, region: str = REGIONS[0]) -> dict[str, Any]:
    # Do not let gcloud echo the database settings on failure.
    gcloud = shutil.which("gcloud")
    if not gcloud or not os.path.isabs(gcloud):
        raise SystemExit("gcloud not found on an absolute path")
    result = subprocess.run(  # noqa: S603 - resolved CLI, no shell, bounded argument alphabet
        [
            gcloud,
            "run",
            *args,
            "--region",
            region,
            "--project",
            PROJECT,
            "--format=json",
            "--quiet",
        ],
        capture_output=True,
        timeout=240,
        env={**os.environ, "CLOUDSDK_CORE_LOG_HTTP": "false"},
    )
    if result.returncode:
        raise SystemExit(f"Cloud Run {args[0]} {args[1]} failed; inspect the job before retrying")
    return json.loads(result.stdout or b"{}")


def settings(spec: dict[str, Any], image: str) -> dict[str, str]:
    (container,) = spec["containers"]
    if spec["serviceAccountName"] != ACCOUNT or container["image"] != image:
        raise SystemExit("wrong identity or image; wait for full deployment")
    values = {v["name"]: v["value"] for v in container["env"] if "value" in v}
    if (
        values.get("TR_AUCTION_ENABLED") != "true"
        or values.get("TR_AUCTION_DATABASE_AUTH") != "gcp-iam"
        or values.get("TR_GCP_PROJECT_ID") != PROJECT
        or not all(values.get(k) for k in COMMON)
        or values.get("TR_AUCTION_DATABASE_SCHEMA")
    ):
        raise SystemExit("unsupported exchange settings")
    return values


def verified_environment(image: str) -> dict[str, str]:
    job = cloud("jobs", "describe", "trusted-router-pool-round")
    template = job["spec"]["template"]
    annotations = template["metadata"]["annotations"]
    if (
        json.loads(annotations["run.googleapis.com/network-interfaces"])
        != [{"network": "default", "subnetwork": "default"}]
        or annotations["run.googleapis.com/vpc-access-egress"] != "private-ranges-only"
    ):
        raise SystemExit("unexpected Pool network")
    base = settings(template["spec"]["template"]["spec"], image)
    # Import-time admission is region scoped. Never infer it from local defaults.
    if base.get("TR_SERVING_REGION") != REGIONS[0]:
        raise SystemExit("Pool job region not verified")
    env = {
        k: base[k]
        for k in (
            *COMMON,
            "TR_ENVIRONMENT",
            "TR_SERVING_REGION",
            "TR_SERVICE_SURFACE",
            "TR_STORAGE_BACKEND",
            "TR_SPANNER_POOL_SIZE",
        )
    }
    if (env["TR_ENVIRONMENT"], env["TR_SERVICE_SURFACE"], env["TR_STORAGE_BACKEND"]) != (
        "worker",
        "control",
        "spanner-clickhouse",
    ):
        raise SystemExit("unexpected Pool worker configuration")
    policy = None
    targets = [("trusted-router-pool-rounds", REGIONS[0])]
    targets.extend(("trusted-router", r) for r in REGIONS)
    for name, region in targets:
        svc = cloud("services", "describe", name, region=region)
        status = svc["status"]
        ready = status["latestReadyRevisionName"]
        serving = [
            (t.get("revisionName"), t["percent"]) for t in status["traffic"] if t.get("percent")
        ]
        if ready != status["latestCreatedRevisionName"] or serving != [(ready, 100)]:
            raise SystemExit(f"rollout incomplete in {region}")
        live = settings(svc["spec"]["template"]["spec"], image)
        if any(live[k] != env[k] for k in COMMON) or live.get("TR_SERVING_REGION") != region:
            raise SystemExit(f"exchange or region mismatch for {name} in {region}")
        if name == "trusted-router-pool-rounds":
            continue
        current = {k: live[k] for k in POLICY if k in live}
        if policy is not None and policy != current:
            raise SystemExit(f"exchange or policy mismatch in {region}")
        policy = current
    if not policy or not policy.get("TR_AUCTION_SELLING_PROVIDERS"):
        raise SystemExit("no approved sellers")
    return {**env, **policy}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--digest", required=True, help="verified release sha256:...")
    opts, flags = parser.parse_known_args()
    if not re.fullmatch("sha256:[a-f0-9]{64}", opts.digest):
        parser.error("expected a release image digest")
    if not flags or any(not re.fullmatch("[A-Za-z0-9_./-]+", f) for f in flags):
        parser.error("pass offer CLI arguments as separate words")
    image = IMAGE + opts.digest.removeprefix("sha256:")
    env = verified_environment(image)
    if any("|" in v for v in env.values()):
        raise SystemExit("unsafe environment separator")
    job = "pool-offer-" + uuid.uuid4().hex[:16]
    print(f"Temporary job: {job}", flush=True)
    # No actionable defaults. Even a job invoker cannot repeat the execution
    # without the separate run.jobs.runWithOverrides permission.
    cloud(
        "jobs",
        "create",
        job,
        "--image",
        image,
        "--service-account",
        ACCOUNT,
        "--network=default",
        "--subnet=default",
        "--vpc-egress=private-ranges-only",
        "--command=/app/.venv/bin/python",
        "--args=-m," + MODULE + ",--help",
        "--tasks=1",
        "--max-retries=0",
        "--task-timeout=120s",
        "--memory=1Gi",
        "--set-env-vars=^|^" + "|".join(f"{k}={v}" for k, v in env.items()),
    )
    cloud("jobs", "execute", job, "--wait", "--args=-m," + MODULE + "," + ",".join(flags))
    cloud("jobs", "delete", job)
    print("Read the offer receipt in Cloud Logging for job_name=" + job)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(f"operator job unconfirmed: {type(exc).__name__}") from None
