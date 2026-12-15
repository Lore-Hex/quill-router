# Pending settle outbox rows that stay unresolved past 60 seconds
# (docs/runbook.md, "Unresolved settle outbox age overdue").
#
# After a health publication wins its claim and commits
# (storage_gcp_async_admission.publish_health), the publisher evaluates the
# oldest confirmed unresolved pending age after two bounded exclusions:
# untouched non-async intents still within their 60-second inline grace, and
# leased intents parked while the fast path has not decided their terminal.
# When that confirmed age is above 60 seconds (HEALTH_OLDEST_ALERT_SECONDS),
# the publisher writes one WARNING line naming the overdue counter and
# aggregate numbers only: no workspace, key, authorization or amount.
#
# Not notified: dead rows and inconclusive publications.
#
# Dead rows stay in the published health record and admission accounting, but
# they do not drive either counter here. Existing lost-charge and
# exhausted-retries alerts already cover actionable dead transitions, and
# deterministic invalid rows are unpaged by design
# (docs/design/durable-settle-outbox.md).
#
# Inconclusive publications are written under a second counter's name, which
# has a log-based metric and no alert policy. A publication is inconclusive
# when no pending row is confirmed past 60 seconds, yet the evidence cannot
# rule it out: a truncated backlog, a missing, epoch or substantially future
# creation timestamp on a pending row, an invalid row status, or a skipped or
# failed grace or leased-wait lookup that leaves an old pending row unverified.
# A row created between observation start and the snapshot read timestamp is
# treated as age zero for alerting rather than inconclusive. A sustained
# inconclusive count without an overdue notification indicates persistent
# lookup failures, capped exclusions, or malformed timestamps that need
# investigation.
#
# The log-based metrics count each emitted line, and the alert policy watches
# the overdue filter only, notifying at most once an hour while lines keep
# coming and closing automatically half an hour after the last line. Cloud
# Monitoring tracks crossing, repeat rate and recovery across processes and
# restarts, so the publisher keeps no process-local alert state.
#
# The control plane's application logger writes to stderr as
# "LEVEL logger message" (trusted_router.main, _ApplicationConsoleFormatter),
# which Cloud Run keeps as the entry's textPayload. The filter matches the
# level, the logger and the counter's name with the space after it, so no
# other line, and no longer name, matches. The settle drain worker's output
# boundary keeps a listed counter's name in the same place
# (services/settle_drain_observability.py), so the one filter matches the
# line on an API service and on the worker.

locals {
  settle_outbox_age_lines = {
    overdue = {
      payload  = "WARNING trusted_router.storage_gcp_async_admission metric=settle_outbox_unresolved_overdue_total "
      notify   = true
      title    = "TR Settle: unresolved outbox age overdue"
      severity = "WARNING"
      period   = "3600s"
      what     = "A winning, committed settle-drain health publication confirmed unresolved pending work older than 60 seconds after inline-grace and leased-wait exclusions. This catches rows parked under typed-store unavailability, overdue retries and overdue leased-wait parks even when a larger fresh backlog keeps admission p95 low. Dead rows do not trigger this policy. Inconclusive publications (lookup failures, read caps, truncated backlogs or unusable pending timestamps) are counted in `logging.googleapis.com/user/settle_outbox_unresolved_inconclusive` and are not notified."
    }
    inconclusive = {
      payload = "WARNING trusted_router.storage_gcp_async_admission metric=settle_outbox_unresolved_inconclusive_total "
      notify  = false
      what    = "A winning, committed settle-drain health publication could not confirm whether unresolved pending work was within 60 seconds (lookup failure, read cap, truncated backlog, invalid status or unusable pending timestamp). Counted, not notified."
    }
  }
  settle_outbox_age_filters = {
    for kind, line in local.settle_outbox_age_lines : kind => join(" AND ", [
      "resource.type=\"cloud_run_revision\"",
      "textPayload:\"${line.payload}\"",
    ])
  }
}

resource "google_logging_metric" "settle_outbox_age" {
  for_each = local.settle_outbox_age_lines

  project     = local.gcp_project_id
  name        = "settle_outbox_unresolved_${each.key}"
  description = "${each.value.what} One line per winning publication (docs/runbook.md, Unresolved settle outbox age overdue)."
  filter      = local.settle_outbox_age_filters[each.key]

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "settle_outbox_age" {
  for_each = { for kind, line in local.settle_outbox_age_lines : kind => line if line.notify }

  project      = local.gcp_project_id
  display_name = each.value.title
  combiner     = "OR"
  severity     = each.value.severity

  conditions {
    display_name = "The control plane wrote a ${each.key} unresolved outbox age line"
    condition_matched_log {
      filter = local.settle_outbox_age_filters[each.key]
    }
  }

  # One notification per period while lines keep coming, the incident
  # closing on its own half an hour after the last line. A log-matched
  # policy must carry the rate limit.
  alert_strategy {
    notification_rate_limit {
      period = each.value.period
    }
    auto_close = "1800s"
  }

  documentation {
    content   = "${each.value.what} The line carries aggregate counts only and names no row or customer; the count is the metric `logging.googleapis.com/user/settle_outbox_unresolved_${each.key}`. What it means and what to do: docs/runbook.md (Unresolved settle outbox age overdue) in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}
