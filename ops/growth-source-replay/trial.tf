# Opt-in trial only. No staging of marketing data or new writer is enabled by
# a normal source-verifier deployment. Changing a live seed requires review.
variable "trial_seed_generation" {
  type    = string
  default = ""
  validation {
    condition     = var.trial_seed_generation == "" || can(regex("^[1-9][0-9]{9,19}$", var.trial_seed_generation))
    error_message = "Use the original immutable checkpoint generation."
  }
}
variable "trial_schedule" {
  type    = bool
  default = false
}
locals {
  trial       = var.trial_seed_generation == "" ? {} : { private = true }
  trial_store = "quill-cloud-proxy-growth-writer-parity"
  trial_obj   = "projects/_/buckets/${local.trial_store}/objects/"
}
resource "google_storage_bucket" "trial" {
  for_each                    = local.trial
  name                        = local.trial_store
  location                    = "US-CENTRAL1"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  soft_delete_policy {
    retention_duration_seconds = 0
  }
  lifecycle_rule {
    action {
      type = "Delete"
    }
    condition {
      age = 2
    }
  }
  lifecycle {
    prevent_destroy = true
  }
}
resource "google_storage_bucket_iam_member" "trial_seed_reader" {
  for_each = local.trial
  bucket   = google_storage_bucket.trial[each.key].name
  role     = "roles/storage.objectViewer"
  member   = google_service_account.reader.member
  condition {
    title      = "ReadOneImmutableSeed"
    expression = "resource.name == '${local.trial_obj}seed/${var.trial_seed_generation}.json.gz'"
  }
}
resource "google_storage_bucket_iam_member" "trial_data" {
  for_each = var.trial_seed_generation == "" ? toset([]) : toset(["objectViewer", "objectCreator"])
  bucket   = google_storage_bucket.trial["private"].name
  role     = "roles/storage.${each.key}"
  member   = google_service_account.reader.member
  condition {
    title      = "PrivateTrialContentOnly"
    expression = "resource.name.startsWith('${local.trial_obj}trial-v1/')"
  }
}
resource "google_storage_bucket_iam_member" "trial_pointer" {
  for_each = local.trial
  bucket   = google_storage_bucket.trial[each.key].name
  role     = "roles/storage.objectUser"
  member   = google_service_account.reader.member
  condition {
    title      = "ReplaceOnlyTrialManifest"
    expression = "resource.name == '${local.trial_obj}trial-v1/manifest-${var.trial_seed_generation}'"
  }
}
resource "google_cloud_run_v2_job" "trial" {
  for_each = local.trial
  name     = "trusted-router-growth-writer-trial"
  location = local.region
  template {
    task_count  = 1
    parallelism = 1
    template {
      service_account = google_service_account.reader.email
      timeout         = "540s"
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
        args    = ["-m", "scripts.axiom_growth.writer_trial"]
        resources {
          limits = { cpu = "2", memory = "8Gi" }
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
        dynamic "env" {
          for_each = { GROWTH_SEED_GENERATION = var.trial_seed_generation, GROWTH_BILLING_OWNERS_ENABLED = "true", GROWTH_GATEWAY_ATTEMPTS_ENABLED = "true" }
          content {
            name  = env.key
            value = env.value
          }
        }
      }
    }
  }
  depends_on = [google_secret_manager_secret_iam_member.read, google_logging_log_view_iam_member.read, google_storage_bucket_iam_member.trial_data, google_storage_bucket_iam_member.trial_pointer, google_storage_bucket_iam_member.trial_seed_reader]
}
resource "google_cloud_run_v2_job_iam_member" "trial_invoke" {
  for_each = local.trial
  name     = google_cloud_run_v2_job.trial[each.key].name
  location = local.region
  role     = "roles/run.invoker"
  member   = google_service_account.trigger.member
}
resource "google_cloud_scheduler_job" "trial" {
  for_each  = local.trial
  name      = "trusted-router-growth-writer-trial"
  region    = local.region
  schedule  = "4-59/5 * * * *"
  time_zone = "Etc/UTC"
  paused    = !var.trial_schedule
  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${local.project}/locations/${local.region}/jobs/${google_cloud_run_v2_job.trial[each.key].name}:run"
    oauth_token {
      service_account_email = google_service_account.trigger.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
  depends_on = [google_cloud_run_v2_job_iam_member.trial_invoke]
}
