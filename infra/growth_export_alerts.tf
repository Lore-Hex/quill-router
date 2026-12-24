# The growth export (docs/marketing/axiom-growth-refresh.md): the Cloud Run job
# trusted-router-growth-sync, scheduled every five minutes. Twice it stopped
# for the better part of a day with nobody told: on December 8 and December 24,
# 2026 its saved state had reached one of its own size limits. Both policies
# read the line that a run writes once its state is saved
# (scripts/axiom_growth/runtime.py, Sources.save):
#
#   {"event": "growth.checkpoint_committed", "max_limit_pct": 76.9, ...}
#
# STOPPED. No such line for an hour, twelve scheduled runs. The mail comes 60 to
# 70 minutes after the last line: the counter writes zeros for two minutes after
# one, and the condition reads it in steps of five. It covers every way to stop: a run that fails, one that is killed, a run that finds the lease
# taken (it exits 0 and saves nothing, so the job's own count of successes does
# not tell), and no run at all. A metric-absence condition watches only a
# series it has seen since the policy was created or last changed: after an
# apply that does either, look for a point newer than the apply
# (infra/README.md, "After an apply").
#
# NEAR A LIMIT. The state is at 85% or more of its nearest limit. At
# December's growth of about 2% a day that is a week before the export stops.
# One notification a day for as long as it lasts.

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
  description = "The growth export saved its state (docs/marketing/axiom-growth-refresh.md). One line a run that exported."
  filter      = local.growth_export_committed_filter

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
    display_name = "No growth.checkpoint_committed line for an hour"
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
    content   = "The growth export (Cloud Run job trusted-router-growth-sync, us-central1, every five minutes) has saved no state for an hour, so the TR Growth dashboards stand still. No customer request depends on it. Read the job's newest lines: `growth.sync_failed` names the error and, in `failed_at`, the place in the code; no line at all is its Cloud Scheduler trigger or a run that was killed. What to do, and what never to do to the saved state: docs/marketing/axiom-growth-refresh.md in Lore-Hex/quill-router. infra/growth_export_alerts.tf there."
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
    content   = "The growth export's saved state is at 85% or more of its nearest limit (`max_limit_pct` of its `growth.checkpoint_committed` line; the line's sizes and row counts say which). A run that would go over a limit fails, and nothing is exported from then on. The limits are in scripts/axiom_growth/runtime.py. What to do before then: \"Growth capacity\" in docs/marketing/axiom-growth-refresh.md in Lore-Hex/quill-router. infra/growth_export_alerts.tf there."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}
