# The scheduled media checks (one image model every six hours, one speech,
# transcription or music model every four, one video a day): two Cloud Run
# jobs that scripts/deploy/synthetic.sh makes. The control plane reports a
# failed route from the samples that a run stores (synthetic/route_health.py).
# A run that stops before it stores one reports nothing: from 2026-12-28 00:17Z
# five runs in a row crashed at import and nobody was told.
#
# Cloud Run writes one ERROR line for each run of a job that did not succeed,
# whatever the reason: a crash, a timeout, no memory, samples not taken. The
# video job also exits non-zero when the video did not pass its check.

locals {
  media_check_failed_filter = join(" AND ", [
    "resource.type=\"cloud_run_job\"",
    "resource.labels.job_name=(\"trusted-router-image-generation-us-central1\" OR \"trusted-router-video-generation-us-central1\")",
    "protoPayload.methodName=\"/Jobs.RunJob\"",
    "severity>=ERROR",
  ])
}

resource "google_monitoring_alert_policy" "media_check_failed" {
  project      = local.gcp_project_id
  display_name = "TR Media checks: a scheduled run failed"
  combiner     = "OR"
  severity     = "WARNING"

  conditions {
    display_name = "A run of the image and audio job or of the video job did not succeed"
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
    content   = "A run of a scheduled media check did not succeed. trusted-router-image-generation-us-central1 checks the image, speech, music and transcription models in turn; trusted-router-video-generation-us-central1 checks one video model a day. The job's name is on the log line. Read that run's log. A `Traceback` is a crash of the check itself; an import error in it means that every run will crash until a new image is out. On the video job, a JSON line with a `status` other than `up` means that the video's check did not pass (`error_type` says why), and one with an `ingest_status` other than 200 that the control plane did not confirm the sample. With neither, look for a missing setting, a timeout or a memory limit. infra/media_check_alerts.tf in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}
