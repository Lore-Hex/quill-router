# Email verification sends (src/trusted_router/services/verification_send_guard.py).
#
# Every message the service sends, receipts and operator alerts included,
# leaves from one SES account. A verification code sent to a made-up address
# is a hard bounce, and SES puts an account under review near a 5% bounce rate
# and can pause its sending near 10%. Organic verification volume is a handful
# of sends a day, so a few dozen bounces move the rate quickly. Three
# policies, all to the security channel:
#
# - Breaker tripped: when permanent bounces of verification codes reach the
#   threshold within a clock hour (TR_EMAIL_VERIFY_BOUNCE_BREAKER_THRESHOLD,
#   default 5), the control plane stops sending codes to accounts with no
#   sign of payment or verification for an hour and writes one WARNING line
#   naming the breaker. The policy notifies on that line.
# - Ceiling reached: the first time in a clock hour that the service-wide
#   send ceiling (TR_EMAIL_VERIFY_SENDS_PER_HOUR, default 60) refuses a send,
#   the control plane writes one WARNING line. The policy notifies on it, so
#   an exhausted ceiling, which also refuses real sign-ups, is seen.
# - Verification bounces: the SES feedback handler
#   (src/trusted_router/routes/ses_notifications.py) writes one
#   ses_feedback.received line per delivered SNS notification, naming the
#   bounce type and the mail class from the message tags. A log-based metric
#   counts the permanent bounces of class email_verification, and the policy
#   notifies when five or more arrive in any hour. It reads the bounces, not
#   the breaker, so it also fires if the breaker itself is broken.
#
# The application logger writes to stderr as "LEVEL logger message"
# (trusted_router.main, _ApplicationConsoleFormatter), which Cloud Run keeps
# as the entry's textPayload. Each filter matches the level, the logger and
# the line's event name with the space after it, so no other line, and no
# longer event name, matches. No line names an address, account or
# client. tests/test_email_verification_alerts.py renders each line and
# holds them to these filters.
#
# Additive only: one log-based metric and three alert policies, nothing
# replaced. The channel exists already and is read here, not managed
# (laptop_key_use_alert.tf).

locals {
  email_verify_breaker_filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "textPayload:\"WARNING trusted_router.services.verification_send_guard email_verify.breaker_tripped \"",
  ])
  email_verify_ceiling_filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "textPayload:\"WARNING trusted_router.services.verification_send_guard email_verify.global_ceiling_reached \"",
  ])
  email_verify_bounce_filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "textPayload:\"WARNING trusted_router.routes.ses_notifications ses_feedback.received kind=bounce bounce_type=Permanent \"",
    "textPayload:\" class=email_verification \"",
  ])
}

resource "google_logging_metric" "email_verify_permanent_bounces" {
  project     = local.gcp_project_id
  name        = "email_verification_permanent_bounces"
  description = "SES reported a permanent bounce of an email verification code: one ses_feedback.received line of class email_verification (src/trusted_router/routes/ses_notifications.py)."
  filter      = local.email_verify_bounce_filter

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "email_verify_breaker" {
  project      = local.gcp_project_id
  display_name = "TR Email: verification send breaker tripped"
  combiner     = "OR"
  severity     = "ERROR"

  conditions {
    display_name = "The control plane wrote an email_verify.breaker_tripped line"
    condition_matched_log {
      filter = local.email_verify_breaker_filter
    }
  }

  # A log-matched policy must carry the rate limit. The breaker trips at
  # most once a clock hour, so one notification an hour while it keeps
  # tripping; the incident closes on its own an hour after the last line.
  alert_strategy {
    notification_rate_limit {
      period = "3600s"
    }
    auto_close = "3600s"
  }

  documentation {
    content   = <<-EOT
      Permanent bounces of email verification codes reached the breaker's threshold within a clock hour. For the next hour the control plane sends no code to an account without a sign of payment, a verified phone or identity, and answers those requests with the usual rate-limit page. The line names no address, account or client.

      Every SES send shares one account's bounce rate (review near 5%, pause near 10%), so check it first: the SES console's reputation metrics for the account, and the CloudWatch reputation-by-mail-class metrics. Then look at the refusal lines (`email_verify.send_refused reason=...`) for what the guard is already refusing, and the `ses_feedback.received` lines of `class=email_verification` for the bounce volume. Nothing needs undoing: the pause ends by itself, and trips again while bounces keep arriving.

      Managed in infra/email_verification_alerts.tf in Lore-Hex/quill-router. The guard is src/trusted_router/services/verification_send_guard.py.
    EOT
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}

resource "google_monitoring_alert_policy" "email_verify_ceiling" {
  project      = local.gcp_project_id
  display_name = "TR Email: verification send ceiling reached"
  combiner     = "OR"
  severity     = "WARNING"

  conditions {
    display_name = "The control plane wrote an email_verify.global_ceiling_reached line"
    condition_matched_log {
      filter = local.email_verify_ceiling_filter
    }
  }

  # As the breaker: the line is written at most once a clock hour (the first
  # refusal by the ceiling), so one notification an hour while it keeps
  # coming, closing on its own an hour after the last.
  alert_strategy {
    notification_rate_limit {
      period = "3600s"
    }
    auto_close = "3600s"
  }

  documentation {
    content   = <<-EOT
      The service-wide ceiling on email verification sends (TR_EMAIL_VERIFY_SENDS_PER_HOUR, default 60 a clock hour) refused a send. Until the hour ends, accounts without a sign of payment or verification get the usual rate-limit page instead of a code; trusted accounts still get theirs. Organic volume is a handful a day, so a full ceiling usually means scripted requests. The line names no address, account or client.

      Look at the `email_verify.send_refused reason=...` lines for the mix of refusals, and at "TR Email: verification codes bouncing" and the SES reputation metrics for whether those sends bounced. Nothing needs undoing: the ceiling resets each hour. If real sign-ups are being refused, raise the setting in scripts/deploy/rollout.sh.

      Managed in infra/email_verification_alerts.tf in Lore-Hex/quill-router.
    EOT
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}

resource "google_monitoring_alert_policy" "email_verify_bounces" {
  project      = local.gcp_project_id
  display_name = "TR Email: verification codes bouncing"
  combiner     = "OR"
  severity     = "WARNING"

  conditions {
    display_name = "Five or more permanent bounces of verification codes in an hour"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"cloud_run_revision\"",
        "metric.type = \"logging.googleapis.com/user/${google_logging_metric.email_verify_permanent_bounces.name}\"",
      ])
      # Counts are whole numbers: more than four is five or more.
      comparison      = "COMPARISON_GT"
      threshold_value = 4
      duration        = "0s"

      # The alignment window slides with each evaluation, so this is any
      # sixty minutes, not the clock hour the breaker counts in.
      aggregations {
        alignment_period     = "3600s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "7200s"
  }

  documentation {
    content   = <<-EOT
      Five or more email verification codes bounced permanently within an hour (metric `logging.googleapis.com/user/email_verification_permanent_bounces`). Organic volume is a handful of sends a day, so this is almost always codes requested for made-up or third-party addresses.

      Every SES send shares one account's bounce rate (review near 5%, pause near 10%). Check the account's reputation metrics in SES and CloudWatch, then whether the send breaker tripped ("TR Email: verification send breaker tripped"); if bounces continue without it, the guard in src/trusted_router/services/verification_send_guard.py is not seeing them. The `email_verify.send_refused reason=...` lines show what the guard refuses.

      Managed in infra/email_verification_alerts.tf in Lore-Hex/quill-router.
    EOT
    mime_type = "text/markdown"
  }

  notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]
}
