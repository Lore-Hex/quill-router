locals {
  webfont_paths = [for filename in keys(jsondecode(file("${path.module}/pelikan-v1.json"))) : "/static/fonts/pelikan-v1/${filename}"]
  webfont_link  = "projects/${local.gcp_project_id}/global/backendBuckets/licensed-webfonts"
}

resource "google_storage_bucket" "webfonts" {
  name                        = "${local.gcp_project_id}-licensed-webfonts"
  location                    = "US"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  lifecycle {
    prevent_destroy = true
  }
}

# The other hosts in the shared service-surface matcher may not use this origin.
resource "google_compute_security_policy" "webfonts" {
  name = "licensed-webfont-hosts"
  type = "CLOUD_ARMOR_EDGE"
  rule {
    priority = 1000
    action   = "allow"
    match {
      expr {
        expression = "request.headers['host'].lower() == 'nytokenexchange.com' || request.headers['host'].lower() == 'nytex.com' || request.headers['host'].lower() == 'trustedrouter.com'"
      }
    }
  }
  rule {
    priority = 2147483647
    action   = "deny(403)"
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
  }
}

resource "google_compute_backend_bucket" "webfonts" {
  name                 = "licensed-webfonts"
  bucket_name          = google_storage_bucket.webfonts.name
  enable_cdn           = true
  edge_security_policy = google_compute_security_policy.webfonts.self_link
  # A private bucket's content is cached only in FORCE_CACHE_ALL
  # (cdn/docs/caching), which takes no max TTL; the fonts are immutable, a new
  # cut gets a new path, so a year, as their own Cache-Control says.
  cdn_policy {
    cache_mode       = "FORCE_CACHE_ALL"
    client_ttl       = 31536000
    default_ttl      = 31536000
    max_ttl          = 0
    negative_caching = false
  }
}

# Private bucket access uses the load balancer service agent, not a public ACL.
resource "google_storage_bucket_iam_member" "webfont_reader" {
  bucket = google_storage_bucket.webfonts.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:service-${local.gcp_project_number}@https-lb.iam.gserviceaccount.com"
}
