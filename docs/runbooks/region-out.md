# When us-central1 is out

The fast path's nodes, its workers and the settle outbox's worker run in
us-central1 only (`docs/design/fast-admission-regions.md`, section 3). When the
region is gone, a gateway's first try fails and its next one goes to Python. This
page takes us-central1's Python out of the balancer's way, and puts it back.

The commands need an owner's `gcloud` and `gh` logins. None needs us-central1.
Terraform's state is there, so nothing here is an apply.

One thing keeps asking us-central1: the Token Exchange's own page for an address on its
New York site that does not exist (`token-exchange-not-found`). Nothing here moves it.

**Status:** the readings in sections 1, 2, 4 and 5 were run on 2026-12-25, and the command that
makes the schedule was run against a project that does not exist, to see that it is
read as meant. Nothing else has been run. Section 6 is how it is tried.

Do one block at a time, and read its answer before the next. A block that changes
something says so in its last line. Without that line it did not finish.

## 1. Is it time

Each line is a service, a region, the start of five minutes, an answer's code, and how
many. `trusted-router` is the control plane, and `trusted-router-public` is the site:

```bash
( set -o pipefail
curl -sfG -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries \
  --data-urlencode 'filter=metric.type="run.googleapis.com/request_count" AND resource.labels.service_name=one_of("trusted-router","trusted-router-public")' \
  --data-urlencode "interval.startTime=$(python3 -c 'import time; print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1200)))')" \
  --data-urlencode "interval.endTime=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --data-urlencode aggregation.alignmentPeriod=300s \
  --data-urlencode aggregation.perSeriesAligner=ALIGN_DELTA \
  --data-urlencode aggregation.crossSeriesReducer=REDUCE_SUM \
  --data-urlencode aggregation.groupByFields=resource.labels.service_name \
  --data-urlencode aggregation.groupByFields=resource.labels.location \
  --data-urlencode aggregation.groupByFields=metric.labels.response_code |
  jq -r 'if .executionErrors or (.unreachable // [] | length > 0) then error("the reading is not whole") else . end | .timeSeries[] | . as $s | .points[] | [$s.resource.labels.service_name, $s.resource.labels.location, .interval.startTime[11:16], $s.metric.labels.response_code, .value.int64Value] | @tsv' | sort &&
echo "end of the reading" )
```

It is time when, for ten minutes, `trusted-router` in us-central1 answers mostly with
codes from 500 up, or has no line while the others have, **and `trusted-router` in
us-east4 answers mostly `200`**. The site's lines alone say nothing about that. When
us-east4 fails as well, the fault is one that they share, such as the database or a
release, and moving helps nobody. After a deploy, look at the release first: its way
back is faster than this page.

us-east4 has room for both. It takes 192 requests at once, and in the three days before
2026-12-25 the two regions together had 39 at the most. Requests that find no room are
not in the reading above. This shows them, and nothing when there is none:

```bash
gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.location="us-east4" AND textPayload:"no available instance"' \
  --project=quill-cloud-proxy --freshness=10m --limit=5 --format='value(timestamp, httpRequest.status)'
```

Its limit is not raised here: that makes a new revision, which gets no traffic until a
deploy gives it some.

## 2. Stop what would undo it

A deploy puts a missing region back into the balancer, and a Terraform apply puts
the terminals back to us-central1.

```bash
gh workflow disable "Deploy TR control plane" --repo Lore-Hex/quill-router &&
gh workflow disable "Terraform static infrastructure" --repo Lore-Hex/quill-router &&
echo "both are off"
```

Then the runs that have not ended:

```bash
( set -e
for w in deploy.yml infra-apply.yml; do for s in requested queued waiting pending in_progress; do
  gh run list --repo Lore-Hex/quill-router --all --branch main --workflow $w --status $s \
    --json databaseId,status,workflowName --jq '.[] | [.databaseId, .status, .workflowName] | @tsv'
done; done
echo "end of the list" )
```

A run that waits starts when the one before it ends. Cancel them, the waiting ones
first, with `gh run cancel NUMBER --repo Lore-Hex/quill-router`, and run this second
block again until it shows none. A cancelled deploy can keep its lock. That is for
section 5: `docs/design/two-cloud-rollouts.md`, "Recovery".

## 3. Take us-central1 out

First the terminals: retried settles, all refunds, and the heartbeats that do not go
to the nodes. us-central1 goes only when us-east4 is there, so that there is never none.

```bash
B=trusted-router-control-terminal-c1-backend
gcloud compute backend-services add-backend $B --project=quill-cloud-proxy --global \
  --network-endpoint-group=trusted-router-control-neg --network-endpoint-group-region=us-east4 &&
gcloud compute backend-services describe $B --project=quill-cloud-proxy --global \
  --format='value(backends[].group)' | grep -q regions/us-east4/ &&
gcloud compute backend-services remove-backend $B --project=quill-cloud-proxy --global --quiet \
  --network-endpoint-group=trusted-router-control-neg --network-endpoint-group-region=us-central1 &&
echo "the terminals are at us-east4"
```

Then everything else of the control plane, and the public site. Three regions stay in
each:

```bash
gcloud compute backend-services remove-backend trusted-router-control-backend \
  --project=quill-cloud-proxy --global --quiet \
  --network-endpoint-group=trusted-router-control-neg --network-endpoint-group-region=us-central1 &&
gcloud compute backend-services remove-backend trusted-router-public-backend \
  --project=quill-cloud-proxy --global --quiet \
  --network-endpoint-group=trusted-router-public-neg --network-endpoint-group-region=us-central1 &&
echo "us-central1 is out of both"
```

Read section 1 again after five minutes, both blocks. us-east4's `200` has to rise in
both services, with few codes from 500 up, and nobody refused for room. Settles from us-east4 are slower, since the database's leader
is elsewhere, and from Europe more of them are tried again. That is expected.

## 4. Finish what was left

In us-central1 a worker books what waits in the settle outbox, and a schedule gives
back the reservations of requests whose gateway died, or charges a stream for what was
delivered before that, as on any other day. A row that is in the outbox with
its creation time is not lost by waiting, but its money stays reserved. Two things are
not in it, and nothing here brings them back: a settle that a lost instance had only in
its memory, and one that a gateway still has because its lease has not answered, which
the gateway sends again by itself. This starts the schedule in us-east4. There it runs every minute and not every five, since it is the only one that
drains. The token goes through a pipe, and `gcloud`'s own log files are off, so that it
is written nowhere:

```bash
( set -e -o pipefail
export CLOUDSDK_CORE_DISABLE_FILE_LOGGING=true CLOUDSDK_CORE_LOG_HTTP=false CLOUDSDK_CORE_VERBOSITY=error
U=$(gcloud run services describe trusted-router --project=quill-cloud-proxy --region=us-east4 --format='value(status.url)')
test -n "$U"
python3 -c 'import json, subprocess
token = subprocess.check_output(["gcloud", "secrets", "versions", "access", "latest", "--secret=trustedrouter-internal-gateway-token", "--project=quill-cloud-proxy"], text=True).strip()
print(json.dumps({"--headers": {"x-trustedrouter-internal-token": token}}))' |
gcloud scheduler jobs create http trusted-router-settle-outbox-drain-east \
  --project=quill-cloud-proxy --location=us-east4 --schedule='* * * * *' \
  --http-method=POST --attempt-deadline=300s \
  --uri="$U/v1/internal/gateway/settle-outbox/drain?limit=100" \
  --flags-file=/dev/stdin --format='value(name,state)'
echo "the schedule is made" )
```

Nothing stands by for this on a normal day. A paused copy would keep an old token
after the next rotation.

**The alert on the outbox's age is silent now.** Only us-central1's worker says how old
the oldest row is. Read it by hand, every quarter of an hour. These are the oldest
twenty that wait or have failed for good, and nothing when there is none:

```bash
gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \
  --project=quill-cloud-proxy --priority=low --timeout=10s \
  --sql="SELECT unresolved_at, authorization_id, intent_kind, status FROM tr_settle_outbox@{FORCE_INDEX=tr_settle_outbox_unresolved} WHERE unresolved_at IS NOT NULL ORDER BY unresolved_at, authorization_id, intent_kind LIMIT 20"
```

The oldest has to get younger. Ask a row that stays why, by both of its keys:

```bash
A=AUTHORIZATION_ID K=INTENT_KIND
gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \
  --project=quill-cloud-proxy --priority=low --timeout=10s \
  --sql="SELECT attempts, last_error FROM tr_settle_outbox WHERE authorization_id = '$A' AND intent_kind = '$K'"
```

A settle that says `fast path undecided` has a lease that a lost node held. Only the
lease decides it, so it waits until the nodes are back. For a refund that says so, look
at the settle's row of the same authorization first: `docs/runbook.md`, where it speaks of
the note `fast path undecided`. For anything else, go on there with "unresolved outbox
age overdue".

## 5. Put it back

When us-central1 has answered for half an hour by Google's status page. The balancer
first:

```bash
gcloud compute backend-services add-backend trusted-router-control-backend \
  --project=quill-cloud-proxy --global \
  --network-endpoint-group=trusted-router-control-neg --network-endpoint-group-region=us-central1 &&
gcloud compute backend-services add-backend trusted-router-public-backend \
  --project=quill-cloud-proxy --global \
  --network-endpoint-group=trusted-router-public-neg --network-endpoint-group-region=us-central1 &&
echo "us-central1 is back in both"
```

Read section 1 for ten minutes. When us-central1 answers `200`, the terminals follow:

```bash
B=trusted-router-control-terminal-c1-backend
gcloud compute backend-services add-backend $B --project=quill-cloud-proxy --global \
  --network-endpoint-group=trusted-router-control-neg --network-endpoint-group-region=us-central1 &&
gcloud compute backend-services describe $B --project=quill-cloud-proxy --global \
  --format='value(backends[].group)' | grep -q regions/us-central1/ &&
gcloud compute backend-services remove-backend $B --project=quill-cloud-proxy --global --quiet \
  --network-endpoint-group=trusted-router-control-neg --network-endpoint-group-region=us-east4 &&
echo "the terminals are at us-central1"
```

The schedule in us-east4 goes when both of us-central1's own are back. Its worker says
that it lives every second or so, and this shows how many seconds ago that was:

```bash
gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \
  --project=quill-cloud-proxy --priority=low --timeout=10s \
  --sql="SELECT CAST(UNIX_SECONDS(CURRENT_TIMESTAMP()) - CAST(JSON_VALUE(body, '\$.worker_heartbeat') AS FLOAT64) AS INT64) AS seconds_ago FROM tr_entities WHERE kind = 'settle_drain_control' AND id = 'fleet-v1'"
```

And its schedule is on, and its newest run ended with `200` in the last ten minutes:

```bash
J=trusted-router-settle-outbox-drain L=us-central1 N=1
gcloud scheduler jobs describe $J --project=quill-cloud-proxy --location=$L --format='value(state)' &&
gcloud logging read "resource.type=\"cloud_scheduler_job\" AND resource.labels.job_id=\"$J\" AND jsonPayload.\"@type\":\"AttemptFinished\"" \
  --project=quill-cloud-proxy --freshness=20m --limit=$N --format='value(timestamp, httpRequest.status)'
```

With less than ten seconds from the first, and `ENABLED` and a new `200` from the second:

```bash
gcloud scheduler jobs delete trusted-router-settle-outbox-drain-east \
  --project=quill-cloud-proxy --location=us-east4 --quiet
```

Last the workflows, once a deploy that was cancelled has given its lock back:

```bash
gh workflow enable "Terraform static infrastructure" --repo Lore-Hex/quill-router &&
gh workflow enable "Deploy TR control plane" --repo Lore-Hex/quill-router
```

Terraform's next plan has to show no change to these backends. The nodes come back by
themselves: a node that lost its leases asks for new ones.

## 6. The trial

Once, on a quiet day, with nothing deploying. It moves real requests, so it is
announced to the owner first.

1. Section 2.
2. Section 3's second block for an hour, reading section 1 every ten minutes. Then
   section 5's first block.
3. Section 4 for a quarter of an hour. us-central1's worker goes on beside it: every row
   is claimed before it is worked on. Section 5's second reading, with
   `J=trusted-router-settle-outbox-drain-east L=us-east4 N=20`, shows a `200` for every
   minute, and nothing else. Then delete it.
4. Section 3's first block for an hour, the terminals by themselves. Before it, note the
   times of the requests that this backend served in the last hour, and compare. Give up
   when a code from 500 up comes that a retry did not cure, or when half of them take
   over two seconds. Then section 5's second block.
5. Section 5's last block. Write the date and what was seen into this page's status.
