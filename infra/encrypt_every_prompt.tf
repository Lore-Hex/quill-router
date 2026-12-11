# The public site encrypteveryprompt.org, and letsencrypt.ai which redirects to
# it: a private bucket behind a CDN backend bucket, on a load balancer of its
# own. Made by hand on 2026-11-17 and adopted here. The bucket is on its way
# from public to private, read only by the load balancer like the licensed
# fonts (webfonts.tf); see the reader binding below.
#
# The site is published by its own script, which uploads a release to the
# bucket and rewrites both URL maps to point at it (paths under
# /releases/<hash>/), and which also carries proofofgeography.com's preview
# route. So the maps' host rules and path matchers are that script's:
# Terraform ignores them here, or the next apply of anything in this directory
# would put an old release back. A hand edit to those two fields therefore does
# not show in a plan.
#
# Not here: the two domains' DNS zones, and proofofgeography.com's certificate
# and certificate map entry, which belong to that pilot.

locals {
  encrypt_every_prompt_domains = {
    apex        = "encrypteveryprompt.org"
    www         = "www.encrypteveryprompt.org"
    legacy-apex = "letsencrypt.ai"
    legacy-www  = "www.letsencrypt.ai"
  }
}

resource "google_storage_bucket" "encrypt_every_prompt" {
  name                        = "quill-encrypt-every-prompt-public"
  location                    = "US"
  uniform_bucket_level_access = true
  public_access_prevention    = "inherited"

  lifecycle {
    prevent_destroy = true
  }
}

# Every reader of the bucket's objects. Going private takes two applies, so the
# site never loses its origin: first the load balancer's service agent reads
# alongside allUsers; once that permission has propagated and the site is
# checked, a second change removes allUsers here and sets
# public_access_prevention to "enforced" above. Authoritative for this role,
# so that second change is an update, not a deletion.
resource "google_storage_bucket_iam_binding" "encrypt_every_prompt_reader" {
  bucket = google_storage_bucket.encrypt_every_prompt.name
  role   = "roles/storage.objectViewer"
  members = [
    "allUsers",
    "serviceAccount:service-${local.gcp_project_number}@https-lb.iam.gserviceaccount.com",
  ]
}

resource "google_compute_backend_bucket" "encrypt_every_prompt" {
  name        = "encrypt-every-prompt"
  bucket_name = google_storage_bucket.encrypt_every_prompt.name
  enable_cdn  = true

  custom_response_headers = [
    "X-Content-Type-Options:nosniff",
    "Referrer-Policy:strict-origin-when-cross-origin",
  ]

  # A private bucket's content is cached only in FORCE_CACHE_ALL, which ignores
  # the objects' Cache-Control (Google: cdn/docs/caching). The five minutes
  # here are what the publisher sets on every object (public,max-age=300).
  # Every object is a public page or asset.
  cdn_policy {
    cache_mode         = "FORCE_CACHE_ALL"
    client_ttl         = 300
    default_ttl        = 300
    max_ttl            = 0 # this mode takes no max TTL (cdn/docs/using-ttl-overrides); 0 clears the old one
    negative_caching   = true
    request_coalescing = true
    serve_while_stale  = 86400
  }
}

resource "google_compute_url_map" "encrypt_every_prompt_https" {
  name = "encrypt-every-prompt-https"

  default_url_redirect {
    host_redirect          = "encrypteveryprompt.org"
    https_redirect         = false
    redirect_response_code = "MOVED_PERMANENTLY_DEFAULT"
    strip_query            = false
  }

  lifecycle {
    prevent_destroy = true
    ignore_changes  = [host_rule, path_matcher]
  }
}

resource "google_compute_url_map" "encrypt_every_prompt_http" {
  name = "encrypt-every-prompt-http"

  default_url_redirect {
    host_redirect          = "encrypteveryprompt.org"
    https_redirect         = true
    redirect_response_code = "MOVED_PERMANENTLY_DEFAULT"
    strip_query            = false
  }

  lifecycle {
    prevent_destroy = true
    ignore_changes  = [host_rule, path_matcher]
  }
}

resource "google_compute_ssl_policy" "encrypt_every_prompt" {
  name            = "encrypt-every-prompt"
  profile         = "MODERN"
  min_tls_version = "TLS_1_2"
}

resource "google_certificate_manager_dns_authorization" "encrypt_every_prompt" {
  for_each = local.encrypt_every_prompt_domains

  name   = "encrypt-every-prompt-${each.key}"
  domain = each.value
  type   = "PER_PROJECT_RECORD"

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_certificate_manager_certificate" "encrypt_every_prompt" {
  name = "encrypt-every-prompt-v1"

  managed {
    domains = [
      for key in ["apex", "www", "legacy-apex", "legacy-www"] : local.encrypt_every_prompt_domains[key]
    ]
    dns_authorizations = [
      for key in ["apex", "www", "legacy-apex", "legacy-www"] :
      google_certificate_manager_dns_authorization.encrypt_every_prompt[key].id
    ]
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_certificate_manager_certificate_map" "encrypt_every_prompt" {
  name = "encrypt-every-prompt"

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_certificate_manager_certificate_map_entry" "encrypt_every_prompt" {
  for_each = local.encrypt_every_prompt_domains

  name         = each.key
  map          = google_certificate_manager_certificate_map.encrypt_every_prompt.name
  hostname     = each.value
  certificates = [google_certificate_manager_certificate.encrypt_every_prompt.id]

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_compute_target_https_proxy" "encrypt_every_prompt" {
  name       = "encrypt-every-prompt"
  url_map    = google_compute_url_map.encrypt_every_prompt_https.id
  ssl_policy = google_compute_ssl_policy.encrypt_every_prompt.id
  # Spelled as the live proxy has it. The provider compares this as text, so
  # the usual //certificatemanager.googleapis.com/ form plans a change forever.
  certificate_map = "https://certificatemanager.googleapis.com/v1/${google_certificate_manager_certificate_map.encrypt_every_prompt.id}"
  tls_early_data  = "DISABLED"
}

resource "google_compute_target_http_proxy" "encrypt_every_prompt" {
  name    = "encrypt-every-prompt"
  url_map = google_compute_url_map.encrypt_every_prompt_http.id
}

# Both domains' A records hold this address.
resource "google_compute_global_address" "encrypt_every_prompt" {
  name         = "encrypt-every-prompt"
  address_type = "EXTERNAL"
  ip_version   = "IPV4"

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_compute_global_forwarding_rule" "encrypt_every_prompt_https" {
  name                  = "encrypt-every-prompt-https"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_address            = google_compute_global_address.encrypt_every_prompt.address
  ip_protocol           = "TCP"
  port_range            = "443-443"
  target                = google_compute_target_https_proxy.encrypt_every_prompt.id

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_compute_global_forwarding_rule" "encrypt_every_prompt_http" {
  name                  = "encrypt-every-prompt-http"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_address            = google_compute_global_address.encrypt_every_prompt.address
  ip_protocol           = "TCP"
  port_range            = "80-80"
  target                = google_compute_target_http_proxy.encrypt_every_prompt.id

  lifecycle {
    prevent_destroy = true
  }
}

import {
  to = google_storage_bucket.encrypt_every_prompt
  id = "quill-cloud-proxy/quill-encrypt-every-prompt-public"
}

import {
  to = google_storage_bucket_iam_binding.encrypt_every_prompt_reader
  id = "b/quill-encrypt-every-prompt-public roles/storage.objectViewer"
}

import {
  to = google_compute_backend_bucket.encrypt_every_prompt
  id = "projects/quill-cloud-proxy/global/backendBuckets/encrypt-every-prompt"
}

import {
  to = google_compute_url_map.encrypt_every_prompt_https
  id = "projects/quill-cloud-proxy/global/urlMaps/encrypt-every-prompt-https"
}

import {
  to = google_compute_url_map.encrypt_every_prompt_http
  id = "projects/quill-cloud-proxy/global/urlMaps/encrypt-every-prompt-http"
}

import {
  to = google_compute_ssl_policy.encrypt_every_prompt
  id = "projects/quill-cloud-proxy/global/sslPolicies/encrypt-every-prompt"
}

import {
  for_each = local.encrypt_every_prompt_domains
  to       = google_certificate_manager_dns_authorization.encrypt_every_prompt[each.key]
  id       = "projects/quill-cloud-proxy/locations/global/dnsAuthorizations/encrypt-every-prompt-${each.key}"
}

import {
  to = google_certificate_manager_certificate.encrypt_every_prompt
  id = "projects/quill-cloud-proxy/locations/global/certificates/encrypt-every-prompt-v1"
}

import {
  to = google_certificate_manager_certificate_map.encrypt_every_prompt
  id = "projects/quill-cloud-proxy/locations/global/certificateMaps/encrypt-every-prompt"
}

import {
  for_each = local.encrypt_every_prompt_domains
  to       = google_certificate_manager_certificate_map_entry.encrypt_every_prompt[each.key]
  id       = "projects/quill-cloud-proxy/locations/global/certificateMaps/encrypt-every-prompt/certificateMapEntries/${each.key}"
}

import {
  to = google_compute_target_https_proxy.encrypt_every_prompt
  id = "projects/quill-cloud-proxy/global/targetHttpsProxies/encrypt-every-prompt"
}

import {
  to = google_compute_target_http_proxy.encrypt_every_prompt
  id = "projects/quill-cloud-proxy/global/targetHttpProxies/encrypt-every-prompt"
}

import {
  to = google_compute_global_address.encrypt_every_prompt
  id = "projects/quill-cloud-proxy/global/addresses/encrypt-every-prompt"
}

import {
  to = google_compute_global_forwarding_rule.encrypt_every_prompt_https
  id = "projects/quill-cloud-proxy/global/forwardingRules/encrypt-every-prompt-https"
}

import {
  to = google_compute_global_forwarding_rule.encrypt_every_prompt_http
  id = "projects/quill-cloud-proxy/global/forwardingRules/encrypt-every-prompt-http"
}
