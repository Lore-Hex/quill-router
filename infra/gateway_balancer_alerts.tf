# What the DNS reconciler says about the gateway load balancer, watched.
#
# quill-cloud-proxy's reconciler (tools/reconcile-enclave-dns.py there) runs
# as the Cloud Run job enclave-dns-reconciler every two minutes. While its
# balancer setting is on (mixed or only; docs/design/gateway-load-balancer.md)
# each pass checks the balancer before it publishes the balancer's address,
# and writes one line with the verdict to stderr, which Cloud Run keeps as the
# entry's textPayload:
#
#   reconcile: balancer setting is <mode>; verified with ...   published
#   reconcile: BALANCER WITHDRAWN (setting <mode>): <reasons>  not published
#   reconcile: EMERGENCY gateway path check failed (B7); ...   see below
#
# The setting has been `only` since 2026-12-06. With the setting off, which
# is the way back, the job checks nothing of the balancer and writes none of
# them, so neither policy can fire.
#
# EMERGENCY. A gateway believes the PROXY line on a connection from the
# balancer because the balancer writes its own line first. Each pass sends a
# line of its own through the balancer and then a TLS handshake; if that
# handshake completes, the balancer is not writing its line, and a caller
# could name any address to the gateway's limit on failed sign-ins. The
# reconciler has by then withdrawn the balancer from every name. It pages,
# on the security channel.
#
# WITHDRAWN. Any check that fails makes the pass publish the instances' own
# addresses, exactly what the setting off publishes. One such pass is not
# news: a read of the balancer's state that fails once does it. Passes that
# keep withdrawing mean the balancer is carrying no named traffic while the
# setting says it should, usually because one instance does not attest. The
# count of those lines is a log-based metric, and the policy fires on more
# than three in ten minutes (the job makes five passes in that time).
#
# The lines never carry the balancer's address: the reconciler redacts it
# from everything it logs. Nothing here names it either.
#
# The filters match each line's fixed prefix with the space after it, so no
# other line of the job matches (tests/test_gateway_balancer_alerts.py holds
# the prefixes to the ones the reconciler writes).

locals {
  gateway_balancer_reconciler_job = "enclave-dns-reconciler"
  gateway_balancer_lines = {
    emergency = "reconcile: EMERGENCY gateway path check failed "
    withdrawn = "reconcile: BALANCER WITHDRAWN (setting "
  }
  gateway_balancer_filters = {
    for kind, payload in local.gateway_balancer_lines : kind => join(" AND ", [
      "resource.type=\"cloud_run_job\"",
      "resource.labels.job_name=\"${local.gateway_balancer_reconciler_job}\"",
      "textPayload:\"${payload}\"",
    ])
  }
  gateway_balancer_runbook = "docs/runbooks/gateway-balancer.md in Lore-Hex/quill-cloud-proxy"
}

resource "google_monitoring_alert_policy" "gateway_balancer_emergency" {
  project      = local.gcp_project_id
  display_name = "TR Security: the gateway load balancer took a caller's PROXY line"
  combiner     = "OR"
  severity     = "CRITICAL"

  conditions {
    display_name = "The DNS reconciler wrote its EMERGENCY line"
    condition_matched_log {
      filter = local.gateway_balancer_filters["emergency"]
    }
  }

  # The job writes the line every two minutes while it stands. One
  # notification an hour, the incident closing on its own half an hour after
  # the last line. A log-matched policy must carry the rate limit.
  alert_strategy {
    notification_rate_limit {
      period = "3600s"
    }
    auto_close = "1800s"
  }

  documentation {
    content   = "The DNS reconciler sent a PROXY line of its own through the gateway load balancer and the TLS handshake after it completed, so the balancer is not writing its line first: a caller could name any address to the gateways' limit on failed sign-ins. The reconciler has already withdrawn the balancer from every API name and publishes the instances' own addresses. Leave its setting as it is, check that the balancer's TCP proxy still has its header set to PROXY_V1, find what changed it in the audit log, and re-apply this repository's infra root. Never fix it by making gateways accept proxied connections without a line. Steps: ${local.gateway_balancer_runbook} (B7). infra/gateway_balancer_alerts.tf in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}

resource "google_logging_metric" "gateway_balancer_withdrawn" {
  project     = local.gcp_project_id
  name        = "gateway_balancer_withdrawn"
  description = "A pass of the DNS reconciler did not publish the gateway load balancer although its setting is on, and published the instances' own addresses. One line a pass."
  filter      = local.gateway_balancer_filters["withdrawn"]

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "gateway_balancer_withdrawn" {
  project      = local.gcp_project_id
  display_name = "TR Gateway: the load balancer stays withdrawn from DNS"
  combiner     = "OR"
  severity     = "WARNING"

  conditions {
    display_name = "More than three reconciler passes in ten minutes withdrew the balancer"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"cloud_run_job\"",
        "metric.type = \"logging.googleapis.com/user/${google_logging_metric.gateway_balancer_withdrawn.name}\"",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 3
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
    content   = "The DNS reconciler's balancer setting is on, and for most of the last ten minutes its passes did not publish the gateway load balancer: the API names resolve to the instances' own addresses, as with the setting off. Clients are served. The job's line `reconcile: BALANCER WITHDRAWN (setting ...)` gives the reasons; the usual one is an instance that does not attest, and draining its region or deleting it makes the balancer publishable again. The count is the metric `logging.googleapis.com/user/gateway_balancer_withdrawn`. What each reason means: ${local.gateway_balancer_runbook}. infra/gateway_balancer_alerts.tf in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}
