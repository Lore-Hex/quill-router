# When us-central1 is out

The fast path's nodes, its workers and the settle outbox's worker run in
us-central1 only (`docs/design/fast-admission-regions.md`, section 3). When the
region is gone, a gateway's first try fails and its next one goes to Python. This
page takes us-central1's Python out of the balancer's way, and puts it back.

The commands need an owner's `gcloud` and `gh` logins. None needs us-central1.
Terraform's state is there, so nothing here is an apply.

**Status:** the reading in section 1 was run on 2026-12-25, and section 4's command
against a project that does not exist, to see that it is read as meant. Nothing else
has been run. Section 6 is how it is tried.

## 1. Is it time

Read what Python answered in each region, in steps of five minutes, the newest
first:

```bash
curl -sG -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries \
  --data-urlencode 'filter=metric.type="run.googleapis.com/request_count" AND resource.labels.service_name="trusted-router"' \
  --data-urlencode "interval.startTime=$(python3 -c 'import time; print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 900)))')" \
  --data-urlencode "interval.endTime=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --data-urlencode aggregation.alignmentPeriod=300s \
  --data-urlencode aggregation.perSeriesAligner=ALIGN_DELTA \
  --data-urlencode aggregation.crossSeriesReducer=REDUCE_SUM \
  --data-urlencode aggregation.groupByFields=resource.labels.location \
  --data-urlencode aggregation.groupByFields=metric.labels.response_code_class |
  jq -r '.timeSeries[] | [.resource.labels.location, .metric.labels.response_code_class, (.points[] | .value.int64Value)] | @tsv' | sort
```

It is time when us-central1 answers mostly `5xx`, or has no line of its own while
the others have, for ten minutes, **and us-east4 answers `2xx`**. When us-east4 fails
as well, the fault is one that they share, such as the database or a release, and
moving helps nobody. After a deploy, look at the release first: its way back is
faster than this page.

## 2. Stop what would undo it

A deploy puts a missing region back into the balancer, and a Terraform apply puts
the terminals back to us-central1.

```bash
gh workflow disable "Deploy TR control plane" --repo Lore-Hex/quill-router
gh workflow disable "Terraform static infrastructure" --repo Lore-Hex/quill-router
gh run list --repo Lore-Hex/quill-router --status in_progress --branch main
```

If the last command shows a run of either, wait for it or cancel it. A cancelled
deploy keeps its lock: `docs/design/two-cloud-rollouts.md`, "Recovery".

## 3. Take us-central1 out

First the terminals: retried settles, all refunds, and most heartbeats. us-east4 is
added before us-central1 is removed, so that there is never none.

```bash
gcloud compute backend-services add-backend trusted-router-control-terminal-c1-backend \
  --project=quill-cloud-proxy --global \
  --network-endpoint-group=trusted-router-control-neg --network-endpoint-group-region=us-east4
gcloud compute backend-services remove-backend trusted-router-control-terminal-c1-backend \
  --project=quill-cloud-proxy --global --quiet \
  --network-endpoint-group=trusted-router-control-neg --network-endpoint-group-region=us-central1
```

Then everything else of the control plane, and the public site:

```bash
gcloud compute backend-services remove-backend trusted-router-control-backend \
  --project=quill-cloud-proxy --global --quiet \
  --network-endpoint-group=trusted-router-control-neg --network-endpoint-group-region=us-central1
gcloud compute backend-services remove-backend trusted-router-public-backend \
  --project=quill-cloud-proxy --global --quiet \
  --network-endpoint-group=trusted-router-public-neg --network-endpoint-group-region=us-central1
```

Read section 1's numbers again after five minutes. us-east4's `2xx` has to rise and
its `5xx` stay near nothing. us-east4 may start as many instances as us-central1. If
it answers `429` or its latency climbs, give it more:

```bash
gcloud run services update trusted-router --project=quill-cloud-proxy \
  --region=us-east4 --max-instances=24
```

Settles from us-east4 are slower, since the database's leader is elsewhere, and from
Europe more of them are tried again. That is expected.

## 4. Finish what was left

A settle that its own request did not finish waits in the outbox, and the
reservation of a request whose gateway died waits for its reap. In us-central1 a
worker and a schedule see to both. Neither is lost by waiting, but the money stays
reserved. This starts the same schedule in us-east4, every minute. The token goes
through a pipe and appears in no command:

```bash
python3 -c 'import json, subprocess
token = subprocess.check_output(["gcloud", "secrets", "versions", "access", "latest", "--secret=trustedrouter-internal-gateway-token", "--project=quill-cloud-proxy"], text=True).strip()
print(json.dumps({"--headers": {"x-trustedrouter-internal-token": token}}))' |
gcloud scheduler jobs create http trusted-router-settle-outbox-drain-east \
  --project=quill-cloud-proxy --location=us-east4 --schedule='* * * * *' \
  --http-method=POST --attempt-deadline=300s \
  --uri="$(gcloud run services describe trusted-router --project=quill-cloud-proxy --region=us-east4 --format='value(status.url)')/v1/internal/gateway/settle-outbox/drain?limit=100" \
  --flags-file=/dev/stdin --format='value(name,state)'
```

Nothing stands by for this on a normal day. A paused copy would keep an old token
after the next rotation.

What still waits is a settle whose lease was held by a lost node. Only the lease
decides it, and the row stays pending until the nodes are back. The alert "TR
Settle: unresolved outbox age overdue" will say so.

## 5. Put it back

When us-central1 has answered for half an hour, by its own health and Google's
status page. The order is the reverse: the schedule, the balancer, the workflows.

```bash
gcloud scheduler jobs delete trusted-router-settle-outbox-drain-east \
  --project=quill-cloud-proxy --location=us-east4 --quiet
gcloud compute backend-services add-backend trusted-router-control-backend \
  --project=quill-cloud-proxy --global \
  --network-endpoint-group=trusted-router-control-neg --network-endpoint-group-region=us-central1
gcloud compute backend-services add-backend trusted-router-public-backend \
  --project=quill-cloud-proxy --global \
  --network-endpoint-group=trusted-router-public-neg --network-endpoint-group-region=us-central1
```

Read section 1's numbers for ten minutes. If us-central1 answers `2xx`, the terminals
follow:

```bash
gcloud compute backend-services add-backend trusted-router-control-terminal-c1-backend \
  --project=quill-cloud-proxy --global \
  --network-endpoint-group=trusted-router-control-neg --network-endpoint-group-region=us-central1
gcloud compute backend-services remove-backend trusted-router-control-terminal-c1-backend \
  --project=quill-cloud-proxy --global --quiet \
  --network-endpoint-group=trusted-router-control-neg --network-endpoint-group-region=us-east4
gh workflow enable "Terraform static infrastructure" --repo Lore-Hex/quill-router
gh workflow enable "Deploy TR control plane" --repo Lore-Hex/quill-router
```

A larger number of instances in us-east4 is set back by the next deploy. Terraform's
next plan has to show no change to these backends. The nodes come back by
themselves: a node that lost its leases asks for new ones.

## 6. The trial

Once, on a quiet day, for an hour, with nothing deploying. It moves real requests,
so it is announced to the owner first.

1. Section 2.
2. Section 3's second block, for the control plane and the public site. Read
   section 1 every ten minutes. Then their part of section 5.
3. Section 4. The schedule's runs answer `200`, and `claimed` is what it found.
   us-central1's worker goes on beside it: every row is claimed before it is worked
   on. Then delete the schedule.
4. The terminals by themselves. Before it, note the times of the requests that this
   backend served in the last hour, and compare. Give up when a `5xx` comes that a
   retry did not cure, or when half of them take over two seconds.
5. Section 5, and write the date and what was seen into this page's status.
