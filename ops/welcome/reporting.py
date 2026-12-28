"""Count at most one observed event per SES message per metric. Never store email bodies."""

import json
import time
from datetime import UTC, datetime

import boto3

from mailing import FILES, LIST, TEST_TO, campaign, require

DAY = 86400
METRICS = (
    "DELIVERY",
    "OPEN",
    "CLICK",
    "UNSUBSCRIBED",
    "SUBSCRIPTION",
    "BOUNCE",
    "COMPLAINT",
    "REJECT",
)


def refresh(db, ses, now, limit=35):
    db.execute("CREATE TABLE IF NOT EXISTS polled(mid TEXT PRIMARY KEY, ts INTEGER)")
    rows = db.execute(
        """SELECT message_id,aid FROM delivery d LEFT JOIN polled p ON p.mid=d.message_id
        WHERE status='accepted' AND d.ts>=? AND (p.ts IS NULL OR p.ts<?)
        AND (d.aid!='preview' OR ?)
        ORDER BY coalesce(p.ts,0), d.ts LIMIT ?""",
        (now - 14 * DAY, now - 240, bool(TEST_TO), limit),
    ).fetchall()
    for i, row in enumerate(rows):
        if i:
            time.sleep(1.05)
        mid = row["message_id"]
        try:
            info = ses.get_message_insights(MessageId=mid)
        except ses.exceptions.NotFoundException:
            # SES can take time to index an accepted message. This is not permission to retry.
            with db:
                db.execute("INSERT OR REPLACE INTO polled VALUES (?,?)", (mid, now))
            continue
        require(len(info["Insights"]) == 1, "unexpected recipient count")
        item = info["Insights"][0]
        if row["aid"] == "preview":
            require(item["Destination"].lower() == TEST_TO, "unexpected preview destination")
        kinds = {e["Type"] for e in item["Events"]}
        if "SUBSCRIPTION" in kinds:
            try:
                contact = ses.get_contact(ContactListName=LIST, EmailAddress=item["Destination"])
            except ses.exceptions.NotFoundException:
                contact = {}
            if contact.get("UnsubscribeAll") or any(
                t["SubscriptionStatus"] == "OPT_OUT" for t in contact.get("TopicPreferences") or []
            ):
                kinds.add("UNSUBSCRIBED")
        with db:
            db.executemany("INSERT OR IGNORE INTO events VALUES (?,?)", [(mid, k) for k in kinds])
            db.execute("INSERT OR REPLACE INTO polled VALUES (?,?)", (mid, now))


def summary(db, now):
    result = {"preview": {}, "treatment": {}, "outcomes": {}}
    cutoff = db.execute("SELECT since FROM rollout WHERE id=1").fetchone()
    end = cutoff[0] if cutoff else now + 1
    for group in ("preview", "treatment"):
        for step in FILES:
            events = db.execute(
                """SELECT event,count(*) AS n FROM delivery LEFT JOIN events
              ON events.mid=delivery.message_id WHERE (aid='preview')=? AND step=? GROUP BY event""",
                (int(group == "preview"), step),
            )
            counts = {event: n for event, n in events}
            attempted = db.execute(
                """SELECT count(*),count(message_id) FROM delivery WHERE
                     (aid='preview')=? AND step=?""",
                (int(group == "preview"), step),
            ).fetchone()
            if not attempted[0]:
                continue
            totals = {k.lower(): counts.get(k, 0) for k in METRICS}
            totals.update(accepted=attempted[1], pending=attempted[0] - attempted[1])
            for k in ("open", "click", "unsubscribed"):
                totals[k + "_pct"] = (
                    round(totals[k] * 100 / totals["delivery"], 2) if totals["delivery"] else None
                )
            result[group][step] = totals
    for arm in ("treatment", "control"):
        # Compare all assigned accounts; do not condition results on delivery or engagement.
        arm_stats = {}
        for name, field, days in [
            ("activated_24h", "activated", 1),
            ("activated_7d", "activated", 7),
            ("purchased_7d", "paid", 7),
            ("retained_days_7_14", "retained", 14),
        ]:
            n, hits = db.execute(
                f"""SELECT count(*),coalesce(sum({field} BETWEEN signup+? AND signup+?),0)
             FROM members WHERE arm=? AND signup<=? AND signup<?""",
                (7 * DAY if field == "retained" else 0, days * DAY, arm, now - days * DAY, end),
            ).fetchone()
            arm_stats[name] = {
                "eligible": n,
                "observed": hits,
                "pct": round(hits * 100 / n, 2) if n else None,
            }
        arm_stats["assigned"] = db.execute(
            "SELECT count(*) FROM members WHERE arm=? AND signup<?", (arm, end)
        ).fetchone()[0]
        arm_stats["replies_detected_before_day_two"] = db.execute(
            "SELECT count(*) FROM members WHERE arm=? AND replied=1 AND signup<?", (arm, end)
        ).fetchone()[0]
        result["outcomes"][arm] = arm_stats
    return result


def preview_signals(db, now):
    # Per-step aggregates give early feedback while individual records are
    # being indexed. Never use them for unique rates or for launch approval.
    previews = db.execute(
        "SELECT step,ts FROM delivery WHERE aid='preview' AND status='accepted' "
        "AND ts>? ORDER BY step",
        (now - 14 * DAY,),
    ).fetchall()
    if not previews:
        return {}
    queries = []
    for step, _ts in previews:
        for k in [
            "Send",
            "Delivery",
            "Bounce",
            "Complaint",
            "Open",
            "Click",
            "Reject",
            "Subscription",
        ]:
            metric = {
                "Namespace": "AWS/SES",
                "MetricName": k,
                "Dimensions": [{"Name": "acquisition_campaign", "Value": campaign(step, True)}],
            }
            queries.append(
                {
                    "Id": f"s{step}_{k.lower()}",
                    "MetricStat": {"Metric": metric, "Period": 3600, "Stat": "Sum"},
                }
            )
    client = boto3.client("cloudwatch", region_name="us-east-1")
    data = client.get_metric_data(
        MetricDataQueries=queries,
        StartTime=datetime.fromtimestamp(min(ts for _, ts in previews) - 60, UTC),
        EndTime=datetime.fromtimestamp(now, UTC),
    )
    require(
        not data.get("NextToken")
        and all(r["StatusCode"] == "Complete" for r in data["MetricDataResults"]),
        "incomplete test metrics",
    )
    return {r["Id"]: int(sum(r["Values"])) for r in data["MetricDataResults"] if r["Values"]}


def report(db, ses):
    now = int(time.time())
    refresh(db, ses, now)
    print(
        json.dumps({"preview_raw_events": preview_signals(db, now), **summary(db, now)}, indent=2)
    )
