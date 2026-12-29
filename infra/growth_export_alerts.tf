# The growth export (docs/marketing/axiom-growth-refresh.md): the Cloud Run job
# trusted-router-growth-sync, scheduled every five minutes. Twice it stopped
# for the better part of a day with nobody told: on December 8 and December 24,
# 2026 its saved state had reached one of its own size limits. Every policy
# here reads the line that a run writes once its state is saved
# (scripts/axiom_growth/runtime.py, Sources.save):
#
#   {"event": "growth.checkpoint_committed", "max_limit_pct": 76.9,
#    "limiting_resource": "state_bytes", "gateway_lag_seconds": 0,
#    "billing_owner_status": "current", "billing_directory_stale_seconds": 0, ...}
#
# STOPPED. No exported checkpoint for an hour, twelve scheduled runs. The mail
# comes some minutes later than that: the counter's zeros and the alert's own
# delay are on top. It covers every way to stop: a run that fails, one that is
# killed, a run that finds the lease taken (it exits 0 and saves nothing, so
# the job's own count of successes does not tell), a run that only replanned
# its source windows (`replanned: true`, which saves a plan without exporting),
# and no run at all. A metric-absence condition watches only a series it has
# seen since the policy was created or last changed: after an apply that does
# either, look for a point newer than the apply (infra/README.md, "After an
# apply").
#
# NEAR A LIMIT. The state or a collector is at 85% or more of its nearest limit
# (`limiting_resource` names which one). At December's growth of about 2% a day
# that is a week before the export stops. Reads all committed lines, including
# replans. One notification a day for as long as it lasts.
#
# GATEWAY LAGGING. Acquisition and usage keep committing while the gateway
# collector's cursor is behind the export's and two hours or more behind the run
# time. Zero when the gateway cursor matches the export cursor, so a healthy
# export catch-up does not fire it. A burst of requests can put the cursor about
# an hour behind, and it then usually catches up: hence two hours. Reads all
# committed lines, including replans. One notification a day while it lasts.
#
# DIRECTORY STALE. Acquisition and usage keep committing while the billing-owner
# directory has been too old, or could not be read, for an hour or more (for
# example when clickhouse/refresh_workspace_directory.py stops refreshing or hits
# its limit). It is good for an hour after its rows' own time, so the line that
# fires it is at the latest that of the first committed run that started two hours
# or more after the last healthy read. Reads all committed lines, including
# replans. One notification a day while it lasts.

locals {
  growth_export_committed_filter = join(" AND ", [
    "resource.type=\"cloud_run_job\"",
    "resource.labels.job_name=\"trusted-router-growth-sync\"",
    "resource.labels.location=\"us-central1\"",
    "jsonPayload.event=\"growth.checkpoint_committed\"",
  ])
}

resource "google_logging_metric" "growth_checkpoint_committed" {
  project     = local.gcp_project_id
  name        = "growth_checkpoint_committed"
  description = "The growth export saved its state after exporting (docs/marketing/axiom-growth-refresh.md). Excludes plan-only capacity replans."
  filter      = "${local.growth_export_committed_filter} AND NOT jsonPayload.replanned=true"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "growth_export_stopped" {
  project      = local.gcp_project_id
  display_name = "TR Growth: the analytics export has saved nothing for an hour"
  combiner     = "OR"
  severity     = "ERROR"

  conditions {
    display_name = "No exported growth.checkpoint_committed line for an hour"
    condition_absent {
      filter = join(" AND ", [
        "resource.type = \"cloud_run_job\"",
        "metric.type = \"logging.googleapis.com/user/${google_logging_metric.growth_checkpoint_committed.name}\"",
      ])
      duration = "3600s"

      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  # The longest that Monitoring takes: for an absence, no data is the stop
  # itself, and a short one would close the incident while it lasts.
  alert_strategy {
    auto_close = "604800s"
  }

  documentation {
    content   = "The growth export (Cloud Run job trusted-router-growth-sync, us-central1, every five minutes) has exported nothing for an hour, so the TR Growth dashboards stand still. No customer request depends on it. Read the job's newest lines: `growth.sync_failed` names the error and, in `failed_at`, the place in the code; `growth.source_replanned` (with `replanned: true` on `growth.checkpoint_committed`) means runs are only narrowing source windows without exporting; no line at all is its Cloud Scheduler trigger or a run that was killed. What to do, and what never to do to the saved state: docs/marketing/axiom-growth-refresh.md in Lore-Hex/quill-router. infra/growth_export_alerts.tf there."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}

resource "google_monitoring_alert_policy" "growth_export_near_limit" {
  project      = local.gcp_project_id
  display_name = "TR Growth: the analytics export's state is near a size limit"
  combiner     = "OR"
  severity     = "WARNING"

  conditions {
    display_name = "The saved state is at 85% or more of its nearest limit"
    condition_matched_log {
      filter = "${local.growth_export_committed_filter} AND jsonPayload.max_limit_pct>=85"
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = "86400s"
    }
    auto_close = "86400s"
  }

  documentation {
    content   = "The growth export's saved state is at 85% or more of its nearest limit (`max_limit_pct` and `limiting_resource` on its `growth.checkpoint_committed` line). `limiting_resource` names the nearest limit of what was saved; a read refused for its size never reaches the saved counts, so the cause of a failure is in the failure line (`growth.sync_failed`, `growth.gateway_collection_failed`, or `growth.billing_directory_failed`, via its error class and `failed_at`). Exceeding `state_bytes`, `compressed_bytes`, `events`, `usage`, or `hashes` stops the whole export; exceeding `gateway_audits` or `gateway_milestones` stops only the gateway collector (`gateway_status=unavailable`); exceeding `billing_owners` stops only the billing-owner directory refresh (`billing_owner_status=stale`). The limits live in scripts/axiom_growth/runtime.py, checkpoint_index.py, and gateway_attempts.py. What to do for each resource: \"Growth capacity\" in docs/marketing/axiom-growth-refresh.md in Lore-Hex/quill-router. infra/growth_export_alerts.tf there."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}

resource "google_monitoring_alert_policy" "growth_export_gateway_stalled" {
  project      = local.gcp_project_id
  display_name = "TR Growth: the gateway collector lags by two hours or more"
  combiner     = "OR"
  severity     = "WARNING"

  conditions {
    display_name = "The gateway cursor is behind the export cursor and two hours or more behind run time"
    condition_matched_log {
      filter = "${local.growth_export_committed_filter} AND jsonPayload.gateway_lag_seconds>=7200"
    }
  }

  # Each late run, every five minutes, keeps the incident open. It closes an hour
  # after the last of them.
  alert_strategy {
    notification_rate_limit {
      period = "86400s"
    }
    auto_close = "3600s"
  }

  documentation {
    content   = "The growth export's gateway collector cursor is behind the committed export cursor and two hours or more behind run time (`gateway_lag_seconds` on `growth.checkpoint_committed`, which is 0 when the gateway cursor is not behind the export cursor). A burst of requests can put the cursor about an hour behind, and it then usually catches up; at two hours it has not. Traffic alone can still be the cause, if one window has more than a run may read or the saved state may hold. Acquisition and daily usage continue exporting, but gateway attempts are unavailable or lagging and the independent writer trial cannot get reference receipts. While it catches up, `gateway_lag_seconds` falls over several runs; if it does not, read the job's newest lines: `growth.gateway_collection_failed` names the failure cause via `error_class` and `failed_at`, and `growth.gateway_replanned` shows a narrower historical window. `limiting_resource` on `growth.checkpoint_committed` names only the nearest limit of what was saved; a read refused for its size never gets there. Recovery steps: \"Gateway Attempt Recovery\" and \"Growth capacity\" in docs/marketing/axiom-growth-refresh.md in Lore-Hex/quill-router. infra/growth_export_alerts.tf there."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}

resource "google_monitoring_alert_policy" "growth_export_directory_stale" {
  project      = local.gcp_project_id
  display_name = "TR Growth: the billing-owner directory has been stale for an hour"
  combiner     = "OR"
  severity     = "WARNING"

  conditions {
    display_name = "The billing-owner directory has not been current for an hour"
    condition_matched_log {
      filter = "${local.growth_export_committed_filter} AND (jsonPayload.billing_owner_status=\"stale\" OR jsonPayload.billing_owner_status=\"unavailable\") AND jsonPayload.billing_directory_stale_seconds>=3600"
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = "86400s"
    }
    auto_close = "86400s"
  }

  documentation {
    content   = "The growth export's billing-owner directory has been too old, or could not be read, for an hour or more (`billing_owner_status` and `billing_directory_stale_seconds` on `growth.checkpoint_committed`, counted to the run's time from an hour after the rows' own time, or after the last healthy read if that was earlier). Acquisition and daily usage continue exporting, but commercial ownership attribution uses a cached snapshot or is unresolved and writer qualification cannot pass. Check `growth.billing_directory_failed` (`error_class` and `failed_at`; `limiting_resource` on `growth.checkpoint_committed` names only what was saved, not a refused read) in the job logs, and check `tr-clickhouse-workspace-directory.service` (`clickhouse/refresh_workspace_directory.py`, capped at 50,000 workspaces) on the ClickHouse host. Recovery steps: \"Growth capacity\" in docs/marketing/axiom-growth-refresh.md in Lore-Hex/quill-router. infra/growth_export_alerts.tf there."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}
