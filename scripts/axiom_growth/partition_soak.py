"""Read-only audit of the 5-minute *component* parity schedule. Never authorizes a writer switch."""

import argparse
import datetime as dt
import json
import re
import subprocess
from collections import defaultdict

PROJECT = "quill-cloud-proxy"
JOB = "trusted-router-growth-partition-shadow"
CREATOR = "tr-growth-shadow-trigger@quill-cloud-proxy.iam.gserviceaccount.com"
STEP = dt.timedelta(minutes=5)
WINDOW = dt.timedelta(hours=72)


def date(value):
    result = dt.datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("UTC offset required")
    return result.astimezone(dt.UTC)


def audit(start, now, image, executions, logs, *, hours=72):
    if hours not in (12, 72):
        raise ValueError("only the 12-hour or extended 72-hour window is supported")
    window = dt.timedelta(hours=hours)
    required = window // STEP + 1
    if start.minute % 5 != 2 or start.second or start.microsecond or start > now:
        raise ValueError("start must be a past :02 + five-minute scheduled slot in UTC")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("expected immutable sha256 digest")
    executions_by_slot = defaultdict(list)
    records = defaultdict(list)
    for row in logs:
        name = row.get("labels", {}).get("run.googleapis.com/execution_name")
        if name:
            records[name].append(row)
    for ex in executions:
        meta = ex["metadata"]
        if meta["annotations"].get("run.googleapis.com/creator") != CREATOR:
            continue
        created = date(meta["creationTimestamp"])
        slot = start + ((created - start) // STEP) * STEP
        executions_by_slot[slot].append(ex)
    good, bad, prior_mark, prior_generation = 0, [], None, 0
    slot = start
    # Include both boundaries, and allow the last job to finish and log.
    while slot <= min(now - STEP - dt.timedelta(minutes=1), start + window):
        entries = executions_by_slot[slot]
        reason = None
        if len(entries) != 1:
            reason = f"expected one scheduled execution; found {len(entries)}"
        else:
            ex = entries[0]
            status = ex["status"]
            found = records[ex["metadata"]["name"]]
            ok = [
                r["jsonPayload"]
                for r in found
                if r.get("jsonPayload", {}).get("event") == "growth.partition_shadow_verified"
            ]
            if not ex["spec"]["template"]["spec"]["containers"][0]["image"].endswith("@" + image):
                reason = "image changed"
            elif (
                status.get("succeededCount") != 1
                or status.get("failedCount", 0)
                or not status.get("completionTime")
            ):
                reason = "execution not successful"
            elif len(ok) != 1 or any(
                r.get("severity") in ("ERROR", "CRITICAL", "ALERT", "EMERGENCY")
                or r.get("jsonPayload", {}).get("event") == "growth.partition_shadow_failed"
                for r in found
            ):
                reason = "missing, duplicate or failed parity receipt"
            else:
                p = ok[0]
                mark = date(p["observed_through"])
                generation = int(p["source_generation"])
                if (
                    not 0 <= p["source_lag_seconds"] <= 900
                    or p["component_projections_checked"] <= 0
                    or p.get("billing_directory_status") != "current"
                    or p.get("billing_usage_checked", 0) <= 0
                ):
                    reason = "stale or incomplete component evidence"
                elif (
                    prior_mark is not None and mark <= prior_mark
                ) or generation <= prior_generation:
                    reason = "source generation or cursor did not advance"
                else:
                    prior_mark, prior_generation = mark, generation
        if reason:
            bad.append({"slot": slot.isoformat(), "reason": reason})
        else:
            good += 1
        slot += STEP
    return {
        "first_slot": start.isoformat(),
        "last_audited_slot": (slot - STEP).isoformat() if slot > start else None,
        "earliest_final_slot": (start + window).isoformat(),
        "verified_slots": good,
        "required_slots": required,
        "failures": bad,
        "component_soak_passed": not bad and good == required,
        "writer_switch_authorized": False,
    }


def gcloud(args):
    out = subprocess.check_output(["gcloud", *args], text=True, timeout=240)  # noqa: S603,S607
    return json.loads(out)


def evidence(job, start, stop, events):
    start, stop = start.isoformat(), stop.isoformat()
    ex = gcloud(
        [
            "run",
            "jobs",
            "executions",
            "list",
            "--region=us-central1",
            "--project=" + PROJECT,
            "--job=" + job,
            "--filter=metadata.creationTimestamp>="
            + start
            + " AND metadata.creationTimestamp<"
            + stop,
            "--limit=1500",
            '--format=json(metadata.name,metadata.creationTimestamp,metadata.annotations."run.googleapis.com/creator",'
            "spec.template.spec.containers[0].image,status.completionTime,status.succeededCount,status.failedCount)",
        ]
    )
    logs = gcloud(
        [
            "logging",
            "read",
            f'resource.type="cloud_run_job" AND resource.labels.job_name="{job}" '
            f'AND timestamp>="{start}" AND timestamp<"{stop}" AND ('
            + ' OR '.join(f'jsonPayload.event="{e}"' for e in events) + ' OR severity>=ERROR)',
            "--project=" + PROJECT,
            "--limit=3000",
            '--format=json(timestamp,severity,labels."run.googleapis.com/execution_name",jsonPayload)',
        ]
    )
    if len(ex) >= 1500 or len(logs) >= 3000:
        raise ValueError("qualification evidence may be truncated")
    return ex, logs


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--start", type=date, required=True)
    p.add_argument("--digest", required=True)
    p.add_argument("--hours", type=int, choices=(12, 72), default=72,
                   help="Qualification window; the extended audit remains available.")
    args = p.parse_args()
    ex, logs = evidence(JOB, args.start, args.start + dt.timedelta(hours=args.hours) + STEP + dt.timedelta(minutes=1),
                        ('growth.partition_shadow_verified', 'growth.partition_shadow_failed'))
    result = audit(args.start, dt.datetime.now(dt.UTC), args.digest, ex, logs, hours=args.hours)
    print(json.dumps(result))
    if result["failures"]:
        raise SystemExit(1)
    if not result["component_soak_passed"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
