#!/usr/bin/env python3
"""Verify the Cloud Run service and IAM policy read back after deploy."""

from __future__ import annotations

import json
import sys

PREFIX = "pool_rounds_check: "
WORKER_ARGS = ["-m", "trusted_router.token_auction.round_worker"]


def fail(reason: str) -> int:
    sys.stdout.write(PREFIX + reason + "\n")
    return 1


def main() -> int:
    try:
        _, image, sa, enabled_val = sys.argv
        service_raw, policy_raw = sys.stdin.read().split("\0", 1)
        service = json.loads(service_raw)
        template_spec = service["spec"]["template"]["spec"]
        (container,) = template_spec["containers"]
        annotations = service["metadata"].get("annotations") or {}
        status = service["status"]
        generation = service["metadata"].get("generation")
        observed = status.get("observedGeneration")
        created = status.get("latestCreatedRevisionName")
        ready = status.get("latestReadyRevisionName")
        enabled = [e for e in (container.get("env") or []) if e["name"] == "TR_AUCTION_ENABLED"]
        active = [
            (item.get("revisionName"), item.get("percent") or 0)
            for item in (status.get("traffic") or [])
            if (item.get("percent") or 0) != 0
        ]
        checks = [
            (container.get("image") == image, "image does not match"),
            (container.get("command") == ["/app/.venv/bin/python"], "command does not match"),
            (container.get("args") == WORKER_ARGS, "arguments do not match"),
            (template_spec.get("serviceAccountName") == sa, "service account does not match"),
            (
                len(enabled) == 1 and "valueFrom" not in enabled[0] and enabled[0].get("value") == enabled_val,
                "TR_AUCTION_ENABLED does not match",
            ),
            (
                annotations.get("run.googleapis.com/ingress") == "internal"
                and annotations.get("run.googleapis.com/ingress-status") in (None, "internal"),
                "ingress is not internal",
            ),
            (
                type(generation) is int and type(observed) is int and generation == observed
                and isinstance(created, str) and bool(created) and created == ready,
                "latest created revision is not the latest ready revision",
            ),
            (active == [(ready, 100)], "latest ready revision does not take all traffic"),
        ]
    except Exception:
        return fail("the service document could not be read")

    try:
        policy = json.loads(policy_raw)
        members = {m for b in (policy.get("bindings") or []) for m in (b.get("members") or [])}
        public = bool({"allUsers", "allAuthenticatedUsers"} & members)
    except Exception:
        return fail("the IAM policy document could not be read")

    for ok, reason in [*checks, (not public, "IAM policy allows public or all-authenticated access")]:
        if not ok:
            return fail(reason)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
