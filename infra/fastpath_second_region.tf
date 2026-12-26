# What the fast path's second region needs before its first node
# (docs/design/fast-admission-regions.md, section 5): topics, subscriptions,
# archives and a release bucket of its own, each like the first region's in
# infra/fastpath.tf, whose comments give the reasons. Nothing publishes or
# reads here yet. The names are the ones that the code gives a region
# (settlelog.Names and settlelog.Archive), and a node of either region runs as
# the one account.
locals {
  fastpath_second_region = "us-east4"
}

resource "google_pubsub_topic" "fastpath_second" {
  for_each = {
    "settle-log" = "604800s"
    "records"    = "2678400s"
  }

  project                    = local.gcp_project_id
  name                       = "${each.key}-${local.fastpath_second_region}"
  message_retention_duration = each.value

  message_storage_policy {
    allowed_persistence_regions = [local.fastpath_second_region]
  }
}

resource "google_pubsub_subscription" "fastpath_second" {
  for_each = {
    "auditor" = { topic = "settle-log", ordered = true }
    "stager"  = { topic = "records", ordered = false }
  }

  project                    = local.gcp_project_id
  name                       = "${each.key}-${local.fastpath_second_region}"
  topic                      = google_pubsub_topic.fastpath_second[each.value.topic].id
  enable_message_ordering    = each.value.ordered
  ack_deadline_seconds       = 10
  message_retention_duration = "2678400s"

  expiration_policy {
    ttl = ""
  }
}

resource "google_storage_bucket" "fastpath_second_archive" {
  for_each = google_pubsub_topic.fastpath_second

  project = local.gcp_project_id
  # Shorter than the first region's: Cloud Storage takes 63 characters.
  name                        = "tr-fp-${each.value.name}-${local.gcp_project_id}"
  location                    = upper(local.fastpath_second_region)
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  dynamic "retention_policy" {
    for_each = each.key == "settle-log" ? [1] : []
    content {
      retention_period = 35 * 24 * 60 * 60
    }
  }

  lifecycle {
    prevent_destroy = true
  }
}

# Pub/Sub's service agent adds files and sees that the bucket is there, the two
# roles that Google's docs ask for. It can delete no file and change no bucket.
resource "google_storage_bucket_iam_member" "fastpath_second_archive_writer" {
  for_each = google_storage_bucket.fastpath_second_archive

  bucket = each.value.name
  role   = "roles/storage.objectCreator"
  member = local.fastpath_pubsub_agent
}

resource "google_storage_bucket_iam_member" "fastpath_second_archive_bucket_reader" {
  for_each = google_storage_bucket.fastpath_second_archive

  bucket = each.value.name
  role   = "roles/storage.legacyBucketReader"
  member = local.fastpath_pubsub_agent
}

resource "google_storage_bucket_iam_member" "fastpath_second_settle_log_archive_reader" {
  bucket = google_storage_bucket.fastpath_second_archive["settle-log"].name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:tr-ops-local@${local.gcp_project_id}.iam.gserviceaccount.com"
}

resource "google_pubsub_subscription" "fastpath_second_archive" {
  for_each = google_pubsub_topic.fastpath_second

  project                    = local.gcp_project_id
  name                       = "${each.key}-archive-${local.fastpath_second_region}"
  topic                      = each.value.id
  ack_deadline_seconds       = 60
  message_retention_duration = "2678400s"

  expiration_policy {
    ttl = ""
  }

  cloud_storage_config {
    bucket          = google_storage_bucket.fastpath_second_archive[each.key].name
    filename_prefix = "${each.key}/"
    max_duration    = "60s"
    max_bytes       = 100000000

    avro_config {
      write_metadata = true
    }
  }

  depends_on = [
    google_storage_bucket_iam_member.fastpath_second_archive_writer,
    google_storage_bucket_iam_member.fastpath_second_archive_bucket_reader,
  ]
}

resource "google_pubsub_topic_iam_member" "fastpath_second_publisher" {
  for_each = google_pubsub_topic.fastpath_second

  project = local.gcp_project_id
  topic   = each.value.name
  role    = "roles/pubsub.publisher"
  member  = google_service_account.fastpath_node.member
}

resource "google_pubsub_subscription_iam_member" "fastpath_second_subscriber" {
  for_each = google_pubsub_subscription.fastpath_second

  project      = local.gcp_project_id
  subscription = each.value.name
  role         = "roles/pubsub.subscriber"
  member       = google_service_account.fastpath_node.member
}

resource "google_pubsub_subscription_iam_member" "fastpath_second_subscription_viewer" {
  for_each = google_pubsub_subscription.fastpath_second

  project      = local.gcp_project_id
  subscription = each.value.name
  role         = "roles/pubsub.viewer"
  member       = google_service_account.fastpath_node.member
}

# The releases, so that a node of this region starts without the first one.
# The release job does not write it yet.
resource "google_storage_bucket" "fastpath_second_releases" {
  project                     = local.gcp_project_id
  name                        = "tr-fp-releases-${local.fastpath_second_region}-${local.gcp_project_id}"
  location                    = upper(local.fastpath_second_region)
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      with_state                 = "ARCHIVED"
      days_since_noncurrent_time = 365
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_storage_bucket_iam_member" "fastpath_second_releases_writer" {
  bucket = google_storage_bucket.fastpath_second_releases.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:tr-deploy@${local.gcp_project_id}.iam.gserviceaccount.com"
}

resource "google_storage_bucket_iam_member" "fastpath_second_releases_reader" {
  bucket = google_storage_bucket.fastpath_second_releases.name
  role   = "roles/storage.objectViewer"
  member = google_service_account.fastpath_node.member
}
