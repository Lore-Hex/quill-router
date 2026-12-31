# Cloud Armor edge policies for the global HTTPS load balancer
# (trusted-router-control-map) and the Lightning funding site.
#
# These policies predate this root. Operators created them with the gcloud
# commands in docs/operations/*-surface-split.md and the Lightning runbook, and
# tuned some rules by hand afterwards. The blocks below mirror the live
# policies exactly as read on 2026-10-03, so adopting them changes nothing.
#
# The deploy identity that applies this root (tr-deploy) can read and attach
# security policies but cannot add, edit or delete them, on purpose: a
# compromised deploy pipeline must not be able to weaken the edge. A pull
# request that changes a rule here therefore needs an owner to apply it with
# their own credentials before it merges (see "Cloud Armor policies" in
# README.md); otherwise the post-merge apply fails on the permission check.
#
# Attachments: the original control/public/internal backend services belong
# to the deploy scripts (public_surface_edge.sh, internal_surface_edge.sh).
# Their checks below verify the live attachments. The fast-path edge and
# control_terminal_c1 backends belong to this root and reference legacy_edge
# directly, including its enforced rules and trusted client-IP overwrite.
#
# Two live descriptions still say "previewed" from the rollout. Every rule is
# enforced (preview = false). They are kept verbatim so that adoption is a
# no-op; correct them in a later, owner-applied change.

import {
  to = google_compute_security_policy.legacy_edge
  id = "projects/quill-cloud-proxy/global/securityPolicies/trusted-router-legacy-edge"
}

resource "google_compute_security_policy" "legacy_edge" {
  name        = "trusted-router-legacy-edge"
  description = "TrustedRouter edge controls on the legacy combined backend; all-path per-source ceiling enforced, host and route-shape rules previewed"
  type        = "CLOUD_ARMOR"

  adaptive_protection_config {
    layer_7_ddos_defense_config {
      enable = true
    }
  }

  rule {
    action      = "deny(403)"
    priority    = 900
    description = "Reject hosts outside canonical and marketing aliases (preview on legacy backend)"
    preview     = false
    match {
      expr {
        expression = "!has(request.headers['host']) || !request.headers['host'].lower().matches('^(?:trustedrouter|allyrouter|uptimerouter)[.]com$|^(?:www|status|trust)[.](?:trustedrouter|allyrouter|uptimerouter)[.]com$|^(?:eu|status-us|status-eu)[.]trustedrouter[.]com$')"
      }
    }
  }

  rule {
    action      = "throttle"
    priority    = 1000
    description = "Browser inference proxy per-client throttle"
    preview     = false
    match {
      expr {
        expression = "request.path.startsWith('/chat-proxy/')"
      }
    }
    rate_limit_options {
      conform_action = "allow"
      exceed_action  = "deny(429)"
      enforce_on_key = "IP"
      rate_limit_threshold {
        count        = 120
        interval_sec = 60
      }
    }
  }

  rule {
    action      = "throttle"
    priority    = 1100
    description = "State-changing request per-client throttle"
    preview     = false
    match {
      expr {
        expression = "request.method != 'GET' && request.method != 'HEAD' && request.method != 'OPTIONS' && !request.path.startsWith('/internal/') && !request.path.startsWith('/v1/internal/')"
      }
    }
    rate_limit_options {
      conform_action = "allow"
      exceed_action  = "deny(429)"
      enforce_on_key = "IP"
      rate_limit_threshold {
        count        = 300
        interval_sec = 60
      }
    }
  }

  rule {
    action      = "throttle"
    priority    = 1150
    description = "Gateway plane: bounded well above legitimate ~29/min per enclave IP, so an unauthenticated flood at the enclave cannot 429 real authorization via the tighter 1200 ceiling"
    preview     = false
    match {
      expr {
        expression = "request.path.startsWith('/internal/') || request.path.startsWith('/v1/internal/')"
      }
    }
    rate_limit_options {
      conform_action = "allow"
      exceed_action  = "deny(429)"
      enforce_on_key = "IP"
      rate_limit_threshold {
        count        = 12000
        interval_sec = 60
      }
    }
  }

  rule {
    action      = "throttle"
    priority    = 1200
    description = "All-path per-source safety ceiling"
    preview     = false
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
    rate_limit_options {
      conform_action = "allow"
      exceed_action  = "deny(429)"
      enforce_on_key = "IP"
      rate_limit_threshold {
        count        = 2400
        interval_sec = 60
      }
    }
  }

  rule {
    action      = "allow"
    priority    = 2147483647
    description = "default rule"
    preview     = false
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
  }

  lifecycle {
    prevent_destroy = true
  }
}

import {
  to = google_compute_security_policy.public_edge
  id = "projects/quill-cloud-proxy/global/securityPolicies/trusted-router-public-edge"
}

resource "google_compute_security_policy" "public_edge" {
  name        = "trusted-router-public-edge"
  description = "T1 public website edge"
  type        = "CLOUD_ARMOR"

  adaptive_protection_config {
    layer_7_ddos_defense_config {
      enable = true
    }
  }

  rule {
    action      = "deny(403)"
    priority    = 900
    description = "Reject non-canonical hosts"
    preview     = false
    match {
      expr {
        expression = "!has(request.headers['host']) || !request.headers['host'].lower().matches('^(?:trustedrouter|allyrouter|uptimerouter)[.]com$|^(?:www|status|trust)[.](?:trustedrouter|allyrouter|uptimerouter)[.]com$|^(?:eu|status-us|status-eu)[.]trustedrouter[.]com$')"
      }
    }
  }

  rule {
    action      = "throttle"
    priority    = 1200
    description = "T1 per-source ceiling"
    preview     = false
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
    rate_limit_options {
      conform_action = "allow"
      exceed_action  = "deny(429)"
      enforce_on_key = "IP"
      rate_limit_threshold {
        count        = 2400
        interval_sec = 60
      }
    }
  }

  rule {
    action      = "allow"
    priority    = 2147483647
    description = "default rule"
    preview     = false
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
  }

  lifecycle {
    prevent_destroy = true
  }
}

import {
  to = google_compute_security_policy.internal_edge
  id = "projects/quill-cloud-proxy/global/securityPolicies/trusted-router-internal-edge"
}

# New York Token Exchange's 404, relayed by the public app
# (google_compute_backend_service.token_exchange_not_found in
# token_exchange_static.tf). The load balancer fetches it for a missing URL on
# New York's host, so the public edge's host rule, which admits only
# TrustedRouter's hosts, would refuse it. This policy admits that one host and
# keeps a per-source ceiling, so New York's 404s cannot reach the public app
# faster than the public site itself is allowed to.
resource "google_compute_security_policy" "token_exchange_not_found" {
  name        = "token-exchange-not-found-edge"
  description = "New York Token Exchange 404 relay: its host only, per-source ceiling"
  type        = "CLOUD_ARMOR"

  adaptive_protection_config {
    layer_7_ddos_defense_config {
      enable = true
    }
  }

  rule {
    action      = "deny(403)"
    priority    = 900
    description = "Reject any host but New York Token Exchange's"
    preview     = false
    match {
      expr {
        expression = "!has(request.headers['host']) || (request.headers['host'].lower() != 'nytokenexchange.com' && request.headers['host'].lower() != 'nytex.com')"
      }
    }
  }

  rule {
    action      = "throttle"
    priority    = 1200
    description = "Per-source ceiling, as the public website's"
    preview     = false
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
    rate_limit_options {
      conform_action = "allow"
      exceed_action  = "deny(429)"
      enforce_on_key = "IP"
      rate_limit_threshold {
        count        = 2400
        interval_sec = 60
      }
    }
  }

  rule {
    action      = "allow"
    priority    = 2147483647
    description = "default rule"
    preview     = false
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_compute_security_policy" "internal_edge" {
  name        = "trusted-router-internal-edge"
  description = "Internal machine-to-machine plane edge"
  type        = "CLOUD_ARMOR"

  adaptive_protection_config {
    layer_7_ddos_defense_config {
      enable = true
    }
  }

  rule {
    action      = "throttle"
    priority    = 1200
    description = "Per-source ceiling, headroom above the measured ~30/min per gateway IP"
    preview     = false
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
    rate_limit_options {
      conform_action = "allow"
      exceed_action  = "deny(429)"
      enforce_on_key = "IP"
      rate_limit_threshold {
        count        = 6000
        interval_sec = 60
      }
    }
  }

  rule {
    action      = "allow"
    priority    = 2147483647
    description = "default rule"
    preview     = false
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
  }

  lifecycle {
    prevent_destroy = true
  }
}

check "control_backend_uses_legacy_edge" {
  data "google_compute_backend_service" "control" {
    name = "trusted-router-control-backend"
  }

  assert {
    condition     = endswith(coalesce(data.google_compute_backend_service.control.security_policy, "-"), "/securityPolicies/${google_compute_security_policy.legacy_edge.name}")
    error_message = "trusted-router-control-backend no longer uses the trusted-router-legacy-edge Cloud Armor policy."
  }
}

check "public_backend_uses_public_edge" {
  data "google_compute_backend_service" "public" {
    name = "trusted-router-public-backend"
  }

  assert {
    condition     = endswith(coalesce(data.google_compute_backend_service.public.security_policy, "-"), "/securityPolicies/${google_compute_security_policy.public_edge.name}")
    error_message = "trusted-router-public-backend no longer uses the trusted-router-public-edge Cloud Armor policy."
  }
}

# The direct terminal backend is Terraform-owned; checking the resource avoids
# a data-source read before its first creation. Compared by the policy's name,
# as the two checks above are: the configuration sets the policy's id
# (projects/.../securityPolicies/<name>), but once refreshed the attribute
# holds the API's self link (https://www.googleapis.com/compute/v1/projects/...),
# so comparing it to the id warned on every plan and apply for the same policy.
check "terminal_backend_uses_legacy_edge" {
  assert {
    condition     = endswith(coalesce(google_compute_backend_service.control_terminal_c1.security_policy, "-"), "/securityPolicies/${google_compute_security_policy.legacy_edge.name}")
    error_message = "The terminal backend must use the control backend's legacy edge policy."
  }
}
