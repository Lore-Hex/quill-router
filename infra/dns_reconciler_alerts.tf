# Whether quill-cloud-proxy's DNS reconciler is doing its job, watched.
#
# The reconciler (tools/reconcile-enclave-dns.py there) runs as the Cloud Run
# job enclave-dns-reconciler, scheduled every two minutes. Each pass attests
# every gateway, publishes the ones that pass under the API names, and with
# its balancer setting on, checks the gateway load balancer and withdraws it
# from DNS when a check fails (gateway_balancer_alerts.tf watches that
# verdict). If passes stop finishing, nothing withdraws anything: every name
# keeps whatever the last pass left in it, the balancer's address included.
# Two policies here, both on the channel the balancer's own alerts use.
#
# FATAL. A pass that stops on one of the reconciler's guards exits through
# sys.exit("[FAIL] ..."), which Python writes to stderr and Cloud Run keeps as
# the entry's textPayload, starting with the marker:
#
#   [FAIL] only 1 healthy (< MIN_HEALTHY=2); refusing to shrink DNS ...
#   [FAIL] no running enclave instances discovered
#   [FAIL] trust digest set looks wrong: ...
#
# The first leaves the last-good canonical record and its mirror in place
# (withdraw_balancer_below_the_floor there). What that record holds depends
# on the balancer setting. Under `mixed` the pass first takes the balancer's
# address out, and the last-good instance addresses stay. Under `only` the
# record is the balancer's address alone, and the pass leaves it there:
# nothing attested can take its place. Getting off the balancer below the
# floor then takes the setting `off` and a hand publish of the instances
# (docs/runbooks/gateway-balancer.md there, "Below the floor, by hand"); `off`
# alone publishes nothing while the fleet is below the floor.
#
# The filter is anchored at the start of the line on purpose: every pass also
# lists each instance it attested, indented, and an instance that does not
# attest is listed as `  [FAIL] <region> <address> <name>`. That line is
# routine (an instance booting during a rollout writes it) and must not page.
# Any fatal line notifies.
#
# STALLED. Every pass that finishes, whatever it published, hands its lease
# back with the line
#
#   reconcile: single-flight released into cooldown for <seconds>s
#
# (finish_reconcile_lease). A pass that stops on an exception or a fatal
# guard writes `released into failure cooldown` instead, and an execution
# that finds the lease held writes neither. So that line is the success
# line: no pass has finished while it is absent. The policy fires when it has
# been missing for ten minutes, five scheduled passes. The line exists only
# while the job holds a lease (QUILL_RECONCILE_LOCK_BUCKET, set on the job); a
# job run without one writes no line, and this policy would fire on it.
#
# THE STALL POLICY ARMS ON ITS FIRST POINT. A metric-absence condition only
# watches a series it has seen since the policy was created or last changed
# (Cloud Monitoring's documented limit). If the job is already stalled when an
# apply creates or edits this policy, it stays silent however long the stall
# lasts, until a first completion point arrives. After any apply that touches
# this file, confirm that
# logging.googleapis.com/user/dns_reconciler_pass_completed has a point newer
# than the apply (infra/README.md, "After an apply"), and do not count on this
# policy until it does.
#
# Neither policy reads the balancer verdict line (`balancer setting is mixed;
# verified with ...`) as success: it is absent whenever the setting is off,
# which is the way back, and whenever the balancer is withdrawn, which has its
# own policy.
#
# Lookbacks: ten minutes at most, no PromQL or MQL, so the Monitoring API
# accepts the retest windows (it checks them only when a policy is made).

locals {
  dns_reconciler_job_filter = join(" AND ", [
    "resource.type=\"cloud_run_job\"",
    "resource.labels.job_name=\"${local.gateway_balancer_reconciler_job}\"",
  ])
  dns_reconciler_filters = {
    # A regular expression, so that `^` keeps the indented per-instance lines
    # out. In the filter it reads textPayload=~"^\[FAIL\] ": one backslash
    # before each bracket. That escaping was checked against the job's logs
    # in Cloud Logging, with a positive control: the same form anchored on the
    # indented line matched real per-instance lines, while a doubled
    # backslash, or none, matched nothing.
    fatal     = "${local.dns_reconciler_job_filter} AND textPayload=~\"^\\[FAIL\\] \""
    completed = "${local.dns_reconciler_job_filter} AND textPayload:\"reconcile: single-flight released into cooldown \""
  }
  dns_reconciler_runbook = "docs/runbooks/gateway-balancer.md in Lore-Hex/quill-cloud-proxy"
}

resource "google_logging_metric" "dns_reconciler_fatal" {
  project     = local.gcp_project_id
  name        = "dns_reconciler_fatal"
  description = "A pass of the enclave DNS reconciler stopped on one of its [FAIL] guards before it reconciled the canonical names. One line a pass."
  filter      = local.dns_reconciler_filters["fatal"]

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_logging_metric" "dns_reconciler_pass_completed" {
  project     = local.gcp_project_id
  name        = "dns_reconciler_pass_completed"
  description = "A pass of the enclave DNS reconciler finished and released its lease into the ordinary cooldown. One line a pass."
  filter      = local.dns_reconciler_filters["completed"]

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "dns_reconciler_fatal" {
  project      = local.gcp_project_id
  display_name = "TR Gateway: the DNS reconciler stopped a pass on a [FAIL] guard"
  combiner     = "OR"
  severity     = "CRITICAL"

  conditions {
    display_name = "A reconciler pass wrote a [FAIL] line"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"cloud_run_job\"",
        "metric.type = \"logging.googleapis.com/user/${google_logging_metric.dns_reconciler_fatal.name}\"",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"

      aggregations {
        alignment_period     = "600s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "1800s"
  }

  documentation {
    content   = "A pass of the DNS reconciler (Cloud Run job enclave-dns-reconciler) stopped on a `[FAIL]` guard before it reconciled the canonical names. `only N healthy (< MIN_HEALTHY=2)`: fewer than two gateways attested, and the pass left the last-good canonical record and its mirror in place. With the balancer setting `mixed` it first took the balancer's address out of them and the instance addresses stay. With `only` the record is the balancer's address alone and stays: clients are on the balancer with fewer than two attested gateways behind it. To get them off it, set the mode `off` and publish the instance addresses by hand, as ${local.dns_reconciler_runbook} says under \"Below the floor, by hand\"; `off` alone publishes nothing below the floor. Then look for a failed rollout or an image the trust page does not list. `no running enclave instances discovered`: the instance listing came back empty. `trust digest set looks wrong`: the signed digest list on the trust page is unreadable or malformed. Those two stop before any name is reconciled, so every name keeps what the last pass left, api.nytokenexchange.com included, and setting `off` changes nothing until a pass gets past them; to take the balancer out meanwhile, follow the stall page (it fires ten minutes on). The job's lines before the `[FAIL]` show each instance's result. The metric is `logging.googleapis.com/user/dns_reconciler_fatal`. infra/dns_reconciler_alerts.tf in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}

resource "google_monitoring_alert_policy" "dns_reconciler_stalled" {
  project      = local.gcp_project_id
  display_name = "TR Gateway: no DNS reconciler pass has finished in ten minutes"
  combiner     = "OR"
  severity     = "CRITICAL"

  conditions {
    display_name = "No reconciler pass released its lease into cooldown for ten minutes"
    condition_absent {
      filter = join(" AND ", [
        "resource.type = \"cloud_run_job\"",
        "metric.type = \"logging.googleapis.com/user/${google_logging_metric.dns_reconciler_pass_completed.name}\"",
      ])
      duration = "600s"

      aggregations {
        alignment_period     = "60s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  # The longest auto-close Monitoring takes. It closes an open incident once
  # the policy has had no data for this long, and for an absence condition no
  # data is the stall itself: a short one could close the incident, and send
  # its resolved notice, while no pass finishes. The incident closes on its
  # own when completion points come back.
  alert_strategy {
    auto_close = "604800s"
  }

  documentation {
    content   = "No pass of the DNS reconciler (Cloud Run job enclave-dns-reconciler) has finished for ten minutes, five scheduled passes. Every API name keeps the records the last pass left, the gateway load balancer's address included if it is published, and nothing withdraws a failing balancer or instance. Read the job's executions: no executions at all is its Cloud Scheduler trigger; `reconcile: REFUSED` on every pass is a drain record that keeps changing; a `[FAIL]` line on every pass is the fatal page's; a traceback is a bug or a permission. `single-flight skip` on every pass is the lease: read `owner=` and `expires_in=` on those lines. A lease lasts 240 s, a minute past the job's 180-second timeout, so ten minutes of skips is one owner whose `expires_in` stays past 240 s (a lease written to expire far ahead; the lock object is `enclave-dns-reconciler/singleflight.json` in the job's `QUILL_RECONCILE_LOCK_BUCKET`) or a new owner in state `running` every few minutes (each execution takes the lease and hangs until the timeout). Setting the balancer `off` also needs a finished pass. If only the trigger is broken, set `off` and execute the job once by hand; if the job itself is, run one pass from a quill-cloud-proxy checkout with the job's environment except `QUILL_RECONCILE_LOCK_BUCKET`, left unset (its lease needs the metadata server), and `--apply`. Either pass reconciles every Cloud DNS name; the backup names follow on the next Route 53 copy, or copy by hand with `python3 tools/sync-route53-api-aliases.py --apply`; below the floor the canonical record and its mirror still need the hand publish. If no pass can run and the balancer is published and must come out, its address has to be taken out of the records by hand. ${local.dns_reconciler_runbook}, \"Below the floor, by hand\", publishes the canonical record and its mirror and copies them to the backup names. It leaves api.nytokenexchange.com (zone exchange-nytokenexchange-com) alone, because every pass that runs reconciles that name first; with no pass running it keeps the balancer's address too. Take the address out of that record as well: keep its other addresses or, if the balancer's is its only one, delete the record, as a pass does for a name no instance qualifies for. The metric is `logging.googleapis.com/user/dns_reconciler_pass_completed`. infra/dns_reconciler_alerts.tf in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}
