# Notify when a published trust record has stopped matching what is running.
#
# Two workflows compare the records with live attestations: Trust Measurement
# Drift here (.github/workflows/trust-drift.yml) and Verify trust freshness in
# Lore-Hex/quill-cloud-proxy. From 2026-11-23 the first was red on every run
# for nineteen hours and nobody was told: a red scheduled workflow notifies no
# one. Each now re-checks for half an hour before it fails, so a red run is a
# mismatch that lasted.
#
# The signal is each workflow's public status badge, read by an uptime check:
# it says "passing" only if the newest finished run on main passed. Both
# repositories are public, so the check needs no credential and the workflows
# gain none. Three reads in a row, fifteen minutes, so one bad answer from
# GitHub notifies no one; GitHub refusing the badge for fifteen minutes does,
# and then neither check can be seen. The policy closes by itself once a run
# passes.
#
# Not covered: a workflow that stops running keeps its last colour. A skipped
# run reads as passing, so neither workflow skips after its own main's events
# (trust-drift.yml checks after a failed deploy too).

locals {
  trust_checks = {
    drift = {
      name     = "Trust Measurement Drift"
      workflow = "Lore-Hex/quill-router/actions/workflows/trust-drift.yml"
    }
    freshness = {
      name     = "Verify trust freshness"
      workflow = "Lore-Hex/quill-cloud-proxy/actions/workflows/verify-trust-freshness.yml"
    }
  }
}

resource "google_monitoring_uptime_check_config" "trust_check" {
  for_each = local.trust_checks

  project      = local.gcp_project_id
  display_name = "TR Trust: ${each.value.name} is passing"
  period       = "300s"
  timeout      = "10s"

  selected_regions   = local.gateway_uptime_regions
  log_check_failures = true

  http_check {
    request_method = "GET"
    path           = "/${each.value.workflow}/badge.svg?branch=main"
    port           = 443
    use_ssl        = true
    validate_ssl   = true

    accepted_response_status_codes {
      status_value = 200
    }
  }

  # Anything but "passing" counts: a cancelled run, or a badge GitHub no longer
  # words this way, must not look like a check that passed.
  content_matchers {
    content = "passing"
    matcher = "CONTAINS_STRING"
  }

  monitored_resource {
    type = "uptime_url"
    labels = {
      project_id = local.gcp_project_id
      host       = "github.com"
    }
  }
}

resource "google_monitoring_alert_policy" "trust_check" {
  for_each = local.trust_checks

  project      = local.gcp_project_id
  display_name = "TR Trust: ${each.value.name} is not passing"
  combiner     = "OR"
  severity     = "ERROR"

  conditions {
    display_name = "The workflow's badge did not read passing for fifteen minutes"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"uptime_url\"",
        "metric.type = \"monitoring.googleapis.com/uptime_check/check_passed\"",
        "metric.label.check_id = \"${google_monitoring_uptime_check_config.trust_check[each.key].uptime_check_id}\"",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 1
      duration        = "900s"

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
    content   = "The newest run of [${each.value.name}](https://github.com/${each.value.workflow}) on main failed: a published measurement did not match a live attestation for the whole of its half hour of checks. Open the run and read its last check. `[DRIFT]` means the record does not describe what is running: publish the measurement, or if a rollout is between its deploy and its publication, let it finish. `[GAP]` naming one Azure region answering for another means the other region is down or drained (docs/runbooks/azure-enclave.md in Lore-Hex/quill-cloud-proxy). If the newest run passed, GitHub is refusing the badge: check githubstatus.com. Dispatch the workflow again once fixed; this closes when a run passes. infra/trust_check_alerts.tf in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}
