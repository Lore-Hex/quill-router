locals {
  project  = "quill-cloud-proxy"
  region   = "us-central1"
  name     = "trusted-router-welcome"
  role     = "tr-welcome-cloud-run"
  ses      = "arn:aws:ses:us-east-1:330422590279"
  config   = "${local.ses}:configuration-set/trustedrouter-welcome"
  identity = "${local.ses}:identity/welcome.trustedrouter.com"
  list     = "${local.ses}:contact-list/trustedrouter-marketing"
  worker   = "serviceAccount:${google_service_account.worker.email}"
  live     = var.phase == "live"
}

variable "image" {
  type = string
  validation {
    condition     = can(regex("^us-central1-docker[.]pkg[.]dev/quill-cloud-proxy/trusted-router/tr-welcome@sha256:[0-9a-f]{64}$", var.image))
    error_message = "Pin the tested welcome image by digest."
  }
}
variable "phase" {
  type = string
  validation {
    condition     = contains(["stage", "verify", "canary", "live"], var.phase)
    error_message = "Choose an explicit handoff phase."
  }
}

resource "google_service_account" "worker" {
  account_id   = "tr-welcome-worker"
  display_name = "Welcome sequence: bounded reads and mail"
}
resource "google_service_account" "trigger" {
  account_id   = "tr-welcome-scheduler"
  display_name = "Invoke only the welcome job"
}

resource "google_storage_bucket" "ledger" {
  name                        = "tr-welcome-quill-cloud-proxy"
  location                    = "US-CENTRAL1"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  lifecycle { prevent_destroy = true }
  lifecycle_rule {
    action { type = "Delete" }
    condition {
      age            = 1
      matches_prefix = ["candidate.sqlite"]
    }
  }
}
resource "google_storage_bucket_iam_member" "ledger" {
  bucket = google_storage_bucket.ledger.name
  role   = "roles/storage.objectUser"
  member = local.worker
  condition {
    title      = "welcome_snapshot_objects_only"
    expression = "resource.name in ['projects/_/buckets/${google_storage_bucket.ledger.name}/objects/candidate.sqlite','projects/_/buckets/${google_storage_bucket.ledger.name}/objects/live.sqlite']"
  }
}

# The first migration created only the tr_welcome_reader role. Retain that
# verified role; retire only the failed local provisioner's state marker.
removed {
  from = terraform_data.views_v1
  lifecycle { destroy = false }
}

# Record the applied migration without replaying it against the shared database.
resource "terraform_data" "views_v2" {
  input = filesha256("${path.module}/welcome.sql")
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = filesha256("${path.module}/welcome.sql") == "6b359f6d2c142b4984dc8d18ced4fe75c4c5f6ac6fa4bb2590208298c7445402"
      error_message = "The welcome views are a historical snapshot. Use a separately reviewed database migration to change them."
    }
  }
}

resource "google_spanner_database_iam_member" "session" {
  instance   = "trusted-router-nam6"
  database   = "trusted-router"
  role       = "roles/spanner.fineGrainedAccessUser"
  member     = local.worker
  depends_on = [terraform_data.views_v2]
}
resource "google_spanner_database_iam_member" "views" {
  instance = "trusted-router-nam6"
  database = "trusted-router"
  role     = "roles/spanner.databaseRoleUser"
  member   = local.worker
  condition {
    title      = "tr_welcome_reader only"
    expression = "resource.type == 'spanner.googleapis.com/DatabaseRole' && resource.name.endsWith('/databaseRoles/tr_welcome_reader')"
  }
  depends_on = [terraform_data.views_v2]
}

resource "aws_iam_role" "sender" {
  name = local.role
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRoleWithWebIdentity"
      Effect    = "Allow"
      Principal = { Federated = "accounts.google.com" }
      Condition = {
        StringEquals = {
          "accounts.google.com:sub"  = google_service_account.worker.unique_id
          "accounts.google.com:aud"  = google_service_account.worker.unique_id
          "accounts.google.com:oaud" = "arn:aws:iam::330422590279:role/${local.role}"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "mail" {
  name = "tr-welcome-only"
  role = aws_iam_role.sender.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect    = "Allow"
        Action    = ["ses:GetAccount", "ses:GetSendStatistics", "ses:GetSuppressedDestination", "ses:GetMessageInsights"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = "us-east-1" } }
      },
      {
        Effect   = "Allow"
        Action   = ["ses:GetContact", "ses:GetContactList"]
        Resource = local.list
      },
      {
        Effect   = "Allow"
        Action   = ["ses:GetEmailIdentity"]
        Resource = local.identity
      },
      {
        Effect   = "Allow"
        Action   = ["ses:GetConfigurationSet", "ses:GetConfigurationSetEventDestinations"]
        Resource = local.config
      }
      ], [for permission in [
        {
          Effect   = "Allow"
          Action   = ["ses:PutConfigurationSetSendingOptions"]
          Resource = local.config
        },
        {
          Effect = "Allow"
          Action = ["ses:SendEmail"]
          # ListManagementOptions requires SendEmail on the shared unsubscribe list too.
          Resource  = [local.identity, local.config, local.list]
          Condition = { StringEquals = { "ses:FromAddress" = "joseph@welcome.trustedrouter.com" } }
        }
    ] : permission if local.live || var.phase == "canary"])
  })
}
resource "google_cloud_run_v2_job" "worker" {
  name                = local.name
  location            = local.region
  deletion_protection = true
  template {
    task_count  = 1
    parallelism = 1
    template {
      service_account = google_service_account.worker.email
      timeout         = "270s"
      max_retries     = 0
      containers {
        image = var.image
        args  = [var.phase]
        env {
          name  = "WELCOME_LIVE"
          value = local.live ? "welcome-v1" : "off"
        }
        resources { limits = { cpu = "1", memory = "1Gi" } }
      }
    }
  }
  depends_on = [google_storage_bucket_iam_member.ledger, google_spanner_database_iam_member.views,
  google_spanner_database_iam_member.session, aws_iam_role_policy.mail]
}
resource "google_cloud_run_v2_job_iam_member" "trigger" {
  location = local.region
  name     = google_cloud_run_v2_job.worker.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.trigger.email}"
}
resource "google_cloud_scheduler_job" "tick" {
  name      = local.name
  region    = local.region
  schedule  = "*/5 * * * *"
  time_zone = "Etc/UTC"
  paused    = !local.live
  retry_config { retry_count = 0 }
  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${local.project}/locations/${local.region}/jobs/${google_cloud_run_v2_job.worker.name}:run"
    oauth_token { service_account_email = google_service_account.trigger.email }
  }
  depends_on = [google_cloud_run_v2_job_iam_member.trigger]
}

# A single failed run recovers on the next tick and needs nobody. A run that keeps
# failing does not: the worker stops on purpose when a send is unresolved, and
# then stays stopped until someone reconciles the ledger. Alert on that, and on
# the job not completing at all while it is meant to be live.
data "google_monitoring_notification_channel" "ops" {
  display_name = "TrustedRouter security alerts"
}
resource "google_monitoring_alert_policy" "stuck" {
  count        = local.live ? 1 : 0
  display_name = "Welcome worker is failing or stopped"
  combiner     = "OR"
  conditions {
    display_name = "3 or more failed runs in 30 minutes"
    condition_threshold {
      filter          = "resource.type = \"cloud_run_job\" AND resource.labels.job_name = \"${local.name}\" AND metric.type = \"run.googleapis.com/job/completed_execution_count\" AND metric.labels.result = \"failed\""
      comparison      = "COMPARISON_GT"
      threshold_value = 2
      duration        = "0s"
      aggregations {
        alignment_period     = "1800s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
      trigger { count = 1 }
    }
  }
  conditions {
    display_name = "No successful run for 30 minutes"
    condition_absent {
      filter   = "resource.type = \"cloud_run_job\" AND resource.labels.job_name = \"${local.name}\" AND metric.type = \"run.googleapis.com/job/completed_execution_count\" AND metric.labels.result = \"succeeded\""
      duration = "1800s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }
  notification_channels = [data.google_monitoring_notification_channel.ops.name]
  alert_strategy { auto_close = "86400s" }
  documentation {
    mime_type = "text/markdown"
    content   = <<-EOT
      The welcome worker (`${local.name}`) has failed repeatedly or has not completed.
      No welcome email is going out.

      1. Read the last run's log line. `unresolved send or cohort mismatch` means one
         send has no recorded result; `ledger commit 429` means a ledger write was refused.
      2. Follow "Delivery safety" in `ops/welcome/README.md`: pause the scheduler,
         reconcile the pending record against SES, then resume. Do not retry blindly
         or delete the pending record.
    EOT
  }
}
