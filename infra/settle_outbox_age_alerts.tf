# Pending settle outbox rows that stay unresolved past 60 seconds
# (docs/runbook.md, "Unresolved settle outbox age overdue").
#
# After a health publication wins its claim and its control-row commit returns
# success (storage_gcp_async_admission.publish_health), the publisher classifies
# the committed snapshot solely from the evidence admission already holds in
# memory (no extra database read), using integer-microsecond arithmetic
# matching the serialized SQL bounds after admission's bounded inline-grace
# (5 to 66 s) and leased-wait (5 to 11,101 s, when p95 > 5 s) lookups.
# When a confirmed unresolved pending age is above 60 seconds
# (HEALTH_OLDEST_ALERT_SECONDS), the publisher writes one WARNING line naming
# the overdue counter and aggregate numbers only: no workspace, key,
# authorization or amount. Untouched inline intents are noticed only once their
# creation age exceeds 121 seconds, because the alert makes no read of its own
# beyond admission's 5-to-66 s lookup.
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
# creation timestamp on a pending row, an invalid row status, a non-leased-wait
# pending row aged 66 to 121 s not covered by admission's grace lookup, a
# skipped, capped or failed grace or leased-wait lookup that leaves an old
# pending row unverified (verified rows from the other mutually exclusive
# lookup are preserved), or an unexpected post-commit classifier exception.
# The snapshot cutoff is checked only when a pending row's creation timestamp
# is strictly later than observed_at (intended clock ordering: observed_at <=
# snapshot_read_timestamp <= worker_heartbeat). When the snapshot's own read
# timestamp is available and at most 1.5 s (HEALTH_BACKLOG_READ_SECONDS) ahead
# of max(observed_at, worker_heartbeat), the cutoff is that snapshot timestamp
# plus a 50 ms clock-skew tolerance (inclusive); otherwise (more than 1.5 s
# ahead, unavailable, or accessor error) it falls back to max(observed_at,
# worker_heartbeat). A sustained inconclusive count without an overdue notification can coexist with
# severe real lag (for example, more than 100 unresolved rows inside the
# leased-wait range) and indicates persistent lookup failures, capped
# exclusions, truncated backlogs, or malformed timestamps that need
# investigation.
#
# Delivery semantics: at most one best-effort line per acknowledged winning
# unhealthy publication (emitted only after the control-row commit returns).
# Aborted attempts, retries that lose to a newer observation, and failures
# before commit emit no line. A delayed line after a newer healthy commit is
# possible when an earlier winning unhealthy commit returns to its caller after
# the newer healthy commit lands; the line reflects a genuinely committed
# observation, though not necessarily the latest durable record at emission
# time. A line can be lost on a crash between commit and logging, on a
# swallowed logging handler failure, or on an unknown commit outcome (commit
# lands on the server while the client returns an unknown outcome). Sustained
# incidents recover on later publications.
#
# The log-based metrics count each emitted line, and the alert policy uses a
# log-based condition (condition_matched_log) sharing the overdue filter only
# (not watching the metric itself), notifying at most once an hour while lines
# keep coming and closing automatically half an hour after the last line. The
# monitoring backend tracks crossing, repeat rate and recovery across processes
# and restarts, so the publisher keeps no process-local alert state.
#
# The control plane's application logger writes to stderr as
# "LEVEL logger message" (trusted_router.main, _ApplicationConsoleFormatter),
# which Cloud Run stores in run.googleapis.com%2Fstderr as textPayload.
# Each filter below restricts entries to:
#   - resource.type="cloud_run_revision"
#   - logName="projects/<project>/logs/run.googleapis.com%2Fstderr" (stderr only)
#   - each service in local.settle_outbox_age_services paired strictly with its
#     own anchored, case-sensitive RE2 line shape (textPayload=~"^...$"), using
#     literal dots ([.]) and unsigned decimal integers (no crossed pairs):
#     * "trusted-router-settle-drain" (scripts/deploy/settle_drain_worker.sh),
#       the only service that currently sets TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED=true
#       (scripts/deploy/settle_drain_config.py) and actively calls publish_health,
#       paired only with the scrubbed worker line shape
#       (services/settle_drain_observability.py).
#     * "trusted-router" (scripts/deploy/rollout.sh), which exposes
#       /internal/gateway/settle-outbox/drain and declares the fast-drain env
#       vars (currently TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED=false); included so
#       enabling fast drain there stays covered, paired only with the API-service
#       line shape (_ApplicationConsoleFormatter).
#     Other services (including trusted-router-public, trusted-router-pool-rounds,
#     and trusted-router-internal, which omits fast-drain settings and leaves
#     the flag at its false default) are excluded.
# This rejects entries from other services, crossed service/formatter pairs,
# stdout, different case, INFO wrappers, longer counter names, and extra
# leading or trailing text. It does not prevent a match if code inside one of
# the two listed services writes its own exact full line directly to stderr.

locals {
  settle_outbox_age_services = [
    "trusted-router",
    "trusted-router-settle-drain",
  ]
  settle_outbox_age_worker_tail = "logger=trusted_router[.]storage_gcp_async_admission level=WARNING exception_class=none"
  settle_outbox_age_lines = {
    overdue = {
      metric   = "settle_outbox_unresolved_overdue_total"
      api_tail = "oldest_seconds=[0-9]+ backlog=[0-9]+"
      notify   = true
      title    = "TR Settle: unresolved outbox age overdue"
      severity = "WARNING"
      period   = "3600s"
      what     = "A winning, committed settle-drain health publication confirmed unresolved pending work older than 60 seconds using admission's in-memory evidence after bounded inline-grace and leased-wait exclusions (no alert-only database reads). Untouched inline intents are notified only once past 121 seconds; when a larger fresh backlog keeps admission p95 at or below 5 seconds, pending rows between 60 and 11,101 seconds are counted as inconclusive until p95 exceeds 5 seconds or age passes 11,101 seconds. Dead rows do not trigger this policy. Inconclusive publications are counted in `logging.googleapis.com/user/settle_outbox_unresolved_inconclusive` and are not notified."
    }
    inconclusive = {
      metric   = "settle_outbox_unresolved_inconclusive_total"
      api_tail = "backlog=[0-9]+"
      notify   = false
      what     = "A winning, committed settle-drain health publication could not confirm whether unresolved pending work was within 60 seconds from admission's in-memory evidence (skipped, failed or capped lookup, uncovered pending row aged 66 to 121 seconds, truncated backlog, invalid status, unusable pending timestamp or unexpected classifier error). Counted, not notified."
    }
  }
  settle_outbox_age_filters = {
    for kind, line in local.settle_outbox_age_lines : kind => join(" AND ", [
      "resource.type=\"cloud_run_revision\"",
      "logName=\"projects/${local.gcp_project_id}/logs/run.googleapis.com%2Fstderr\"",
      "((resource.labels.service_name=\"trusted-router\" AND textPayload=~\"^WARNING trusted_router[.]storage_gcp_async_admission metric=${line.metric} ${line.api_tail}$\") OR (resource.labels.service_name=\"trusted-router-settle-drain\" AND textPayload=~\"^WARNING trusted_router[.]storage_gcp_async_admission metric=${line.metric} ${local.settle_outbox_age_worker_tail}$\"))",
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
