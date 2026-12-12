# The Token Exchange market sites' static origin: a bucket behind the CDN
# backend bucket token-exchange-static, on the control load balancer
# (control_lb_url_map.tf routes the markets' hosts to it by name). Made by
# sites/token-exchange/deploy.py on 2026-09-20 and adopted here unchanged.
#
# Public on purpose, read and list: the objects are the sites' pages, and the
# bucket is also the error service for New York's branded 404
# (control_lb_url_map.tf, default_custom_error_response_policy). Google serves
# custom error responses only from publicly readable buckets
# (load-balancing/docs/https/custom-error-response, Limitations). To make it
# private like the licensed fonts (webfonts.tf) and encrypteveryprompt.org,
# first serve that 404 from somewhere else, such as a backend service; then
# add the load balancer's service agent to the readers, apply, and only then
# remove allUsers and enforce public_access_prevention. Before going private,
# also note that the backend's cache mode must become FORCE_CACHE_ALL, which
# caches error responses whatever their Cache-Control says, and that this
# backend's cache keys are shared by every market's host.
#
# deploy.py uploads the pages and checks routing; it no longer makes either
# resource or changes who reads the bucket, and stops if one is missing.

resource "google_storage_bucket" "token_exchange_static" {
  name                        = "quill-token-exchange-public"
  location                    = "US"
  uniform_bucket_level_access = true
  public_access_prevention    = "inherited"

  lifecycle {
    prevent_destroy = true
  }
}

# Every reader of the bucket's objects, in one authoritative binding, so a
# later change to the list is an update and not a deletion.
resource "google_storage_bucket_iam_binding" "token_exchange_static_reader" {
  bucket  = google_storage_bucket.token_exchange_static.name
  role    = "roles/storage.objectViewer"
  members = ["allUsers"]
}

resource "google_compute_backend_bucket" "token_exchange_static" {
  name             = "token-exchange-static"
  bucket_name      = google_storage_bucket.token_exchange_static.name
  enable_cdn       = true
  compression_mode = "AUTOMATIC"

  custom_response_headers = [
    "X-Content-Type-Options:nosniff",
    "X-Frame-Options:DENY",
    "Referrer-Policy:strict-origin-when-cross-origin",
  ]

  cdn_policy {
    cache_mode         = "CACHE_ALL_STATIC"
    client_ttl         = 3600
    default_ttl        = 3600
    max_ttl            = 86400
    negative_caching   = true
    request_coalescing = true
    serve_while_stale  = 86400
  }

  lifecycle {
    prevent_destroy = true
  }
}

import {
  to = google_storage_bucket.token_exchange_static
  id = "quill-cloud-proxy/quill-token-exchange-public"
}

import {
  to = google_storage_bucket_iam_binding.token_exchange_static_reader
  id = "b/quill-token-exchange-public roles/storage.objectViewer"
}

import {
  to = google_compute_backend_bucket.token_exchange_static
  id = "projects/quill-cloud-proxy/global/backendBuckets/token-exchange-static"
}
