# Cloud Monitoring uptime checks on the API names, and a policy on each that
# notifies when the name stops answering from more than one place.
#
# api.trustedrouter.com is moving onto the gateway load balancer
# (gateway_lb.tf): once quill-cloud-proxy's DNS reconciler runs with its
# setting at `only`, the name resolves to the balancer's address and nothing
# else. A bad change to the balancer then takes the whole API down at once,
# and the reconciler's own check of the balancer runs from inside Google's
# network, once a pass, before it publishes.
# These checks are the view from outside: an HTTPS request to each name, every
# minute, from four checker locations, through whatever the name resolves to
# at that moment. With the setting `mixed` a request reaches the balancer only
# when the checker picks the balancer's address out of the record; with `only`
# every request does. With `off` they watch the instances' own addresses.
#
# THE REQUEST
#
# GET /health on port 443. The gateway answers it inside the measured
# workload, ahead of the bearer gate: it authenticates nothing, reads no
# storage, calls neither the control plane nor a provider and mints no
# attestation (the /health branch of serveOneRequest, enclave-go/cmd/enclave/
# main.go in Lore-Hex/quill-cloud-proxy). So a check spends no credit, needs no
# key, touches no customer's data and cannot move a workspace's balance. The
# 401 a keyless request to any other route gets would do as a signal, but it
# comes from the gateway's credential gate, which keeps per-address state on
# failed sign-ins (enclave-go/internal/abuse there) that a check has no
# business feeding every minute; /attestation mints a token on every call.
# The status page's synthetic monitor already polls this same path on the
# canonical name.
#
# The check passes only on 200 with `"status":"ok"` in the body, which is what
# the gateway's handler writes (writeHealthResponse, http_io.go there): a page
# from anything that is not a gateway does not pass. The certificate is
# validated, so a name whose certificate has expired, or that is answered by
# something without the gateway's key, fails as well. TLS still ends inside
# the gateway; the checker sees exactly what a client sees.
#
# THE NAMES
#
# The canonical name, its compatibility mirror (api.quillrouter.com, a
# published base URL) and the two backup names every TrustedRouter SDK fails
# over to (ALIAS_API_BASE_URLS in Lore-Hex/trusted-router-py and its
# counterparts in the other SDKs; quill-cloud-proxy's
# tools/sync-route53-api-aliases.py copies the canonical record into them).
# All four follow the canonical record, so with the setting on, all four
# resolve to the balancer. Not checked here: the per-region names
# (api-<region>.quillrouter.com), which keep the instances' own addresses in
# every setting and are watched by the rollout; the confidential and trusted
# names, which never take the balancer's address; and NYTE's API name, which
# takes the same path as the canonical one.
#
# WHEN IT NOTIFIES
#
# More than one of the four locations failing, for two minutes. One location
# failing alone is that checker's network, or one region the balancer should
# be routing around. The aggregation is Cloud Monitoring's own for uptime
# policies: each location's latest result (ALIGN_NEXT_OLDER over a 20-minute
# window, so a late point is not read as a missing one), the failures counted
# (REDUCE_COUNT_FALSE). No PromQL or MQL, and no lookback longer than 20
# minutes, so the Monitoring API accepts the retest window (`duration`).
# A failure is visible in about three to four minutes: the next check, and two
# minutes of it.
#
# WHAT THE APPLY NEEDS
#
# The applying identity's role (trustedRouterAlertReconciler,
# scripts/deploy/gateway_reliability_iam.sh) has to hold the
# monitoring.uptimeCheckConfigs permissions that script lists, all but delete
# and list, before the first apply of this file; a project IAM administrator
# runs that script with --apply. Like the policies, it cannot delete one:
# taking a name out of the map below plans deletions, which infra-apply's
# plan guard refuses, and is an operator's plan and apply.

locals {
  gateway_uptime_path = "/health"
  # Four locations, one beside each of the balancer's backend regions
  # (us-west1, us-central1, us-east4, europe-west4). Cloud Monitoring needs
  # at least three.
  gateway_uptime_regions = ["USA_OREGON", "USA_IOWA", "USA_VIRGINIA", "EUROPE"]
  gateway_uptime_names = {
    canonical = { host = "api.trustedrouter.com", severity = "CRITICAL" }
    mirror    = { host = "api.quillrouter.com", severity = "CRITICAL" }
    # The SDKs' last candidates: no client reaches them while the canonical
    # name answers.
    ally   = { host = "api.allyrouter.com", severity = "ERROR" }
    uptime = { host = "api.uptimerouter.com", severity = "ERROR" }
  }
  gateway_uptime_runbook = "docs/runbooks/gateway-balancer.md in Lore-Hex/quill-cloud-proxy"
}

resource "google_monitoring_uptime_check_config" "gateway_api" {
  for_each = local.gateway_uptime_names

  project      = local.gcp_project_id
  display_name = "TR Gateway API ${each.value.host}${local.gateway_uptime_path}"
  period       = "60s"
  timeout      = "10s"

  selected_regions = local.gateway_uptime_regions
  # Each failure's reason (DNS, connect, TLS, status, body) is written to
  # Cloud Logging, which is where the triage starts.
  log_check_failures = true

  http_check {
    request_method = "GET"
    path           = local.gateway_uptime_path
    port           = 443
    use_ssl        = true
    validate_ssl   = true

    accepted_response_status_codes {
      status_value = 200
    }
  }

  content_matchers {
    content = "\"status\":\"ok\""
    matcher = "CONTAINS_STRING"
  }

  monitored_resource {
    type = "uptime_url"
    labels = {
      project_id = local.gcp_project_id
      host       = each.value.host
    }
  }
}

resource "google_monitoring_alert_policy" "gateway_api_uptime" {
  for_each = local.gateway_uptime_names

  project      = local.gcp_project_id
  display_name = "TR Gateway: https://${each.value.host}${local.gateway_uptime_path} fails from two or more regions"
  combiner     = "OR"
  severity     = each.value.severity

  conditions {
    display_name = "Two or more checker locations failed for two minutes"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"uptime_url\"",
        "metric.type = \"monitoring.googleapis.com/uptime_check/check_passed\"",
        "metric.label.check_id = \"${google_monitoring_uptime_check_config.gateway_api[each.key].uptime_check_id}\"",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 1
      duration        = "120s"

      aggregations {
        alignment_period     = "1200s"
        per_series_aligner   = "ALIGN_NEXT_OLDER"
        cross_series_reducer = "REDUCE_COUNT_FALSE"
        group_by_fields      = ["resource.label.host"]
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
    content   = "Cloud Monitoring's uptime check of `https://${each.value.host}${local.gateway_uptime_path}` failed from two or more of its four locations for two minutes. The gateway answers that path itself, with no key, storage, control plane or provider behind it, so the failure is in the name's DNS, the gateway load balancer, TLS or the gateways. The check's failure log says which: DNS, connect, TLS or the response. First ask whether the balancer is published (`python3 tools/gcp_gateway_balancer.py mode` in quill-cloud-proxy prints `mixed` or `only`). If it is, and the instances' own addresses answer `/health`, set it `off` (${local.gateway_uptime_runbook}, \"The way back\"). With at least two gateways attested, the next pass publishes the instances and one record lifetime (60 s) later no resolver holds the balancer. Answering `/health` is not attesting: below that floor (the reconciler's `[FAIL] only <n> healthy` page) `off` publishes nothing, a record that is the balancer's address alone stays, and the way off it is \"Below the floor, by hand\" there. The backup names (api.allyrouter.com, api.uptimerouter.com) follow on the next Route 53 copy, which the five-minute workflow runs; if they still hold the balancer's address once the canonical record does not, copy by hand with `python3 tools/sync-route53-api-aliases.py --apply` (\"The way back\"). The backup domains themselves: docs/runbooks/backup-domain-dns.md there. infra/gateway_uptime_checks.tf in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}
