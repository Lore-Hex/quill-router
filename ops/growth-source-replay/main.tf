# Independent production source reader. No access to the marketing token, live
# checkpoint, Spanner, or write-side ClickHouse credentials.
terraform {
  required_version = ">= 1.6.0"
  backend "gcs" {
    bucket = "tr-infra-tfstate-quill-cloud-proxy"
    prefix = "growth-source-replay"
  }
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 7.0"
    }
  }
}

locals {
  project = "quill-cloud-proxy"
  region  = "us-central1"
  secrets = {
    GROWTH_PARITY_SOURCE_TOKEN = "trustedrouter-growth-parity-source"
    GROWTH_CH_PASSWORD         = "trustedrouter-growth-clickhouse-password"
  }
}

provider "google" {
  project = local.project
  region  = local.region
}

variable "image" {
  type = string
  validation {
    condition     = can(regex("^us-central1-docker[.]pkg[.]dev/quill-cloud-proxy/trusted-router/growth-sync@sha256:[0-9a-f]{64}$", var.image))
    error_message = "A release-verified immutable growth worker image is required."
  }
}

variable "enable_schedule" {
  type        = bool
  default     = false
  description = "Unpause only after a successful bounded manual source-read smoke."
}

resource "google_service_account" "reader" {
  account_id   = "tr-growth-parity-source"
  display_name = "Growth parity: read bounded source windows only"
}

resource "google_logging_log_view_iam_member" "read" {
  parent   = "projects/${local.project}"
  location = "global"
  bucket   = "tr-growth-source"
  name     = "_AllLogs"
  role     = "roles/logging.viewAccessor"
  member   = google_service_account.reader.member
}

resource "google_secret_manager_secret_iam_member" "read" {
  for_each  = local.secrets
  secret_id = each.value
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.reader.member
}

resource "google_cloud_run_v2_job" "read" {
  name     = "trusted-router-growth-source-replay"
  location = local.region
  template {
    task_count  = 1
    parallelism = 1
    template {
      service_account = google_service_account.reader.email
      timeout         = "210s"
      max_retries     = 0
      vpc_access {
        egress = "PRIVATE_RANGES_ONLY"
        network_interfaces {
          network    = "default"
          subnetwork = "default"
        }
      }
      containers {
        image   = var.image
        command = ["python"]
        args    = ["-m", "scripts.axiom_growth.source_parity"]
        resources {
          limits = { cpu = "1", memory = "1Gi" }
        }
        dynamic "env" {
          for_each = local.secrets
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = env.value
                version = "latest"
              }
            }
          }
        }
      }
    }
  }
  depends_on = [google_secret_manager_secret_iam_member.read, google_logging_log_view_iam_member.read]
}

# Separate execution surface so inspecting a new seed does not roll the
# component verifier's digest or reset the independently running component soak.
resource "google_cloud_run_v2_job" "seed" {
  name     = "trusted-router-growth-seed-inventory"
  location = local.region
  template {
    task_count  = 1
    parallelism = 1
    template {
      service_account = "tr-growth-partition-shadow@${local.project}.iam.gserviceaccount.com"
      timeout         = "210s"
      max_retries     = 0
      containers {
        image   = var.image
        command = ["python"]
        args    = ["-m", "scripts.axiom_growth.writer_seed"]
        resources {
          limits = { cpu = "1", memory = "2Gi" }
        }
        env {
          name  = "GROWTH_STATE_BUCKET"
          value = "quill-cloud-proxy-growth-sync"
        }
      }
    }
  }
}

resource "google_service_account" "trigger" {
  account_id   = "tr-growth-parity-trigger"
  display_name = "Invoke only the independent growth source reader"
}

resource "google_cloud_run_v2_job_iam_member" "invoke" {
  name     = google_cloud_run_v2_job.read.name
  location = local.region
  role     = "roles/run.invoker"
  member   = google_service_account.trigger.member
}

resource "google_cloud_scheduler_job" "replay" {
  name      = "trusted-router-growth-source-replay"
  region    = local.region
  schedule  = "3-59/5 * * * *"
  time_zone = "Etc/UTC"
  paused    = !var.enable_schedule
  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${local.project}/locations/${local.region}/jobs/${google_cloud_run_v2_job.read.name}:run"
    oauth_token {
      service_account_email = google_service_account.trigger.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
  depends_on = [google_cloud_run_v2_job_iam_member.invoke]
}
