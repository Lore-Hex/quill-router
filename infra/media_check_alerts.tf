# The scheduled media checks (one image model every six hours, one speech,
# transcription or music model every four, one video a day): two Cloud Run
# jobs that scripts/deploy/synthetic.sh makes. A route that fails its check is
# reported through the stored samples. A check that stops before it stores one
# reports nothing: from 2026-12-28 00:17Z five runs in a row crashed at import
# and nobody was told. This policy tells.
#
#   - Any failed run of the image and audio job: it exits non-zero only when
#     its samples were not stored, whatever the routes answered.
#   - A Python traceback of the video job: it also exits non-zero when the
#     video itself failed, and that already has its own report.

locals {
  media_check_failed_filter = join(" OR ", [
    join(" AND ", [
      "(resource.type=\"cloud_run_job\"",
      "resource.labels.job_name=\"trusted-router-image-generation-us-central1\"",
      "protoPayload.methodName=\"/Jobs.RunJob\"",
      "severity>=ERROR)",
    ]),
    join(" AND ", [
      "(resource.type=\"cloud_run_job\"",
      "resource.labels.job_name=\"trusted-router-video-generation-us-central1\"",
      "textPayload:\"Traceback (most recent call last)\")",
    ]),
  ])
}

resource "google_monitoring_alert_policy" "media_check_failed" {
  project      = local.gcp_project_id
  display_name = "TR Media checks: a scheduled check stopped before it reported"
  combiner     = "OR"
  severity     = "WARNING"

  conditions {
    display_name = "The image and audio job failed, or the video job crashed"
    condition_matched_log {
      filter = local.media_check_failed_filter
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = "86400s"
    }
    auto_close = "86400s"
  }

  documentation {
    content   = "A scheduled media check (Cloud Run job trusted-router-image-generation-us-central1 or trusted-router-video-generation-us-central1) stopped before it stored a result, so no image, audio or video route is being checked. Read the job's newest `Traceback` first. `ModuleNotFoundError`: the production image has no dev packages; tests/test_production_imports.py should have caught it. No traceback on the image job: the control plane did not take the samples. infra/media_check_alerts.tf in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}
