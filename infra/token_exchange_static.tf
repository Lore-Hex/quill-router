# The Token Exchange market sites' static origin: a bucket behind the CDN
# backend bucket token-exchange-static, on the control load balancer
# (control_lb_url_map.tf routes the markets' hosts to it by name). Made by
# sites/token-exchange/deploy.py on 2026-09-20 and adopted here unchanged.
#
# Going private, like the licensed fonts (webfonts.tf) and
# encrypteveryprompt.org, in three applies, so no market loses its origin or
# New York its branded 404:
# 1. (done) The load balancer's service agent and the public app's service
#    account read alongside allUsers, and the backend caches in
#    FORCE_CACHE_ALL, the only mode in which Cloud CDN caches a private
#    bucket's content.
# 2. (done) New York's 404 comes from the public app, which relays this bucket's
#    new-york/404.html (src/trusted_router/routes/token_exchange_not_found.py):
#    Google takes custom error content from a bucket only if it is publicly
#    readable (load-balancing/docs/https/custom-error-response, Limitations).
#    First the relay's backend service (below), then, in a [nyte-404-only]
#    release, New York's error policy points at it (done).
# 3. (done) allUsers goes and public_access_prevention is enforced. The
#    bucket keeps its name; only the load balancer and the public app read it.
#
# deploy.py uploads the pages and checks routing; it no longer makes either
# resource or changes who reads the bucket, and stops if one is missing.

resource "google_storage_bucket" "token_exchange_static" {
  name                        = "quill-token-exchange-public"
  location                    = "US"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  lifecycle {
    prevent_destroy = true
  }
}

# Every reader of the bucket's objects, in one authoritative binding, so a
# later change to the list is an update and not a deletion.
resource "google_storage_bucket_iam_binding" "token_exchange_static_reader" {
  bucket = google_storage_bucket.token_exchange_static.name
  role   = "roles/storage.objectViewer"
  members = [
    "serviceAccount:service-${local.gcp_project_number}@https-lb.iam.gserviceaccount.com",
    # Reads new-york/404.html for New York's 404 (step 2 above).
    "serviceAccount:tr-public@${local.gcp_project_id}.iam.gserviceaccount.com",
  ]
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

  # Every object is a public page or asset; five minutes is what the
  # publisher sets on them (public,max-age=300). This mode takes no max TTL
  # (cdn/docs/using-ttl-overrides); 0 clears the old one.
  #
  # A 404 is never cached. The custom error that replaces New York's 404 is
  # cached, under the missing URL, as long as this backend caches the 404
  # (load-balancing/docs/https/custom-error-response, with Cloud CDN), and
  # this backend's cache keys are shared by every market's host: a cached
  # 404 would show New York's page on the other markets. A negative caching
  # policy caches only the codes it lists, and in this mode a listed code
  # for its TTL whatever the origin says (cdn/docs/using-negative-caching);
  # 404 is left out.
  cdn_policy {
    cache_mode         = "FORCE_CACHE_ALL"
    client_ttl         = 300
    default_ttl        = 300
    max_ttl            = 0
    negative_caching   = true
    request_coalescing = true
    serve_while_stale  = 86400

    negative_caching_policy {
      code = 405
      ttl  = 60
    }
    negative_caching_policy {
      code = 410
      ttl  = 120
    }
    negative_caching_policy {
      code = 501
      ttl  = 60
    }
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

# The public app's New York 404 relay, as a backend service the URL map uses
# only as New York's error service (control_lb_url_map.tf): no route sends a
# visitor's request here. Its backends are the public app's serverless NEGs,
# which scripts/deploy/public_surface_edge.sh creates if missing and never
# deletes; this resource references them and never changes them, as
# control_terminal_backend.tf references the control NEG. Not
# trusted-router-public-backend itself: that backend's Cloud Armor policy
# admits only TrustedRouter's hosts, and the load balancer fetches New York's
# error page with New York's host. The regions are the public app's
# (TR_CONTROL_PLANE_REGIONS in scripts/deploy/_lib.sh).
locals {
  public_app_regions = ["us-central1", "us-east4", "europe-west4", "southamerica-east1"]
}

resource "google_compute_backend_service" "token_exchange_not_found" {
  project               = local.gcp_project_id
  name                  = "token-exchange-not-found"
  description           = "New York Token Exchange's 404, relayed by the public app"
  protocol              = "HTTP"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  security_policy       = google_compute_security_policy.token_exchange_not_found.id
  custom_request_headers = [
    "X-TrustedRouter-Client-IP:{client_ip_address}",
  ]
  # The relay answers no-store; nothing here is for the CDN. The API takes a
  # compression mode only with CDN on, so none is set.
  enable_cdn = false
  # timeout_sec does not apply to serverless NEGs; leave the API default.
  # A serverless NEG backend does not drain; the public backend reports 0.
  connection_draining_timeout_sec = 0

  dynamic "backend" {
    for_each = local.public_app_regions
    content {
      group = "projects/${local.gcp_project_id}/regions/${backend.value}/networkEndpointGroups/trusted-router-public-neg"
    }
  }

  log_config {
    enable        = true
    sample_rate   = 0.1
    optional_mode = "EXCLUDE_ALL_OPTIONAL"
  }
}
