# Notify when a published trust record has stopped matching what is running.
#
# Two workflows compare the records with live attestations: Trust Measurement
# Drift here (.github/workflows/trust-drift.yml) and Verify trust freshness in
# Lore-Hex/quill-cloud-proxy. From 2026-11-23 the first was red on every run
# for nineteen hours and nobody was told: a red scheduled workflow notifies no
# one. Each now re-checks for half an hour before it fails, so a red run is a
# mismatch that lasted.
#
# A third, Check sealing keys (gcp) in Lore-Hex/quill-cloud-proxy, looks every
# hour whether clients can go on sealing batches. It too re-checks for half an
# hour, and fails when the same thing was wrong at least twice and no later look
# saw it good.
#
# The signal is each workflow's public status badge, read by an uptime check:
# it says "passing" only if the newest finished run on main passed. Both
# repositories are public, so the check needs no credential and the workflows
# gain none. Three reads in a row, fifteen minutes, so one bad answer from
# GitHub notifies no one; GitHub refusing the badge for fifteen minutes does,
# and then none of the checks can be seen. The policy closes by itself once a run
# passes.
#
# Not covered: a workflow that stops running keeps its last colour. A skipped
# run reads as passing, so none of the three skips after its own main's events
# (trust-drift.yml checks after a failed deploy too).

locals {
  trust_measurement_failure = "a published measurement did not match a live attestation for the whole of its half hour of checks. Open the run and read its last check. `[DRIFT]` means the record does not describe what is running: publish the measurement, or if a rollout is between its deploy and its publication, let it finish. `[GAP]` naming one Azure region answering for another means the other region is down or drained (docs/runbooks/azure-enclave.md in Lore-Hex/quill-cloud-proxy)."

  trust_checks = {
    drift = {
      name     = "Trust Measurement Drift"
      workflow = "Lore-Hex/quill-router/actions/workflows/trust-drift.yml"
      failure  = local.trust_measurement_failure
    }
    freshness = {
      name     = "Verify trust freshness"
      workflow = "Lore-Hex/quill-cloud-proxy/actions/workflows/verify-trust-freshness.yml"
      failure  = local.trust_measurement_failure
    }
    sealing = {
      name     = "Check sealing keys (gcp)"
      workflow = "Lore-Hex/quill-cloud-proxy/actions/workflows/check-sealing-window.yml"
      failure  = "open the run. If its last step did not run to its end, read where the run stopped. Otherwise the error lines at the end of its log name each thing that was wrong in at least two looks and that no later look saw good; what to do follows them. It can be a gateway: the key that it marks as preferred is good for less than twelve hours, or it marks none, or it gave no answer that verifies. It can be the signed custody list: more than three days old, or not to be had. Or it is one of the two names that give the gateways' addresses: the API's does not resolve, or the membership record is missing, does not agree with its marker or is not kept up. A client seals only to the preferred key of the gateway that it reaches: once that one has run out, it cannot submit a sealed batch. Accepted batches go on."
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
    content   = "The newest run of [${each.value.name}](https://github.com/${each.value.workflow}) on main failed: ${each.value.failure} If the newest run passed, GitHub is refusing the badge: check githubstatus.com. Dispatch the workflow again once fixed; this closes when a run passes. infra/trust_check_alerts.tf in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}
