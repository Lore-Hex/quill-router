# The control load balancer's URL map, adopted from the live map on
# 2026-10-19 (docs/design/fast-admission-enclave-direct.md, E1): every host
# the control plane and the token exchange sites answer on, routed to the
# public and control Cloud Run backends and the exchange sites' bucket. The
# original backend services, the backend bucket and forwarding rule are
# named by self links. The fast-path edge and direct us-central1 terminal
# backend are Terraform-owned resources referenced by their route actions.
#
# The exchange sites' rules come from sites/token-exchange/markets.json, one
# matcher for a market's domain and one for its aliases' redirects, in the
# file's order, as sites/token-exchange/deploy.py wrote them before this map
# was Terraform's. Adding a market is editing that file and merging; the
# site's publish uploads assets and certificates and routes nothing.
#
# Path matchers are a list, so their order is the live map's: the control
# plane's first, then each market's two. Host rules and paths are sets.
#
# A market with "forward_to" keeps both matchers and its hosts, but both
# 301 to that domain (path and query kept) instead of serving the bucket,
# so forwarding a market changes those two matchers and nothing else.

locals {
  exchange_markets = jsondecode(file("${path.module}/../sites/token-exchange/markets.json"))
  exchange_bucket  = "projects/${local.gcp_project_id}/global/backendBuckets/token-exchange-static"
  exchange_pages = [
    { path = "/", file = "index.html" },
    { path = "/index.html", file = "index.html" },
    { path = "/robots.txt", file = "robots.txt" },
    { path = "/sitemap.xml", file = "sitemap.xml" },
  ]
  exchange_matchers = flatten([
    for market in local.exchange_markets : concat([
      {
        name          = "exchange-${market.slug}"
        hosts         = [market.domain]
        slug          = market.slug
        redirect      = try(market.forward_to, null)
        redirect_code = "MOVED_PERMANENTLY_DEFAULT"
      },
      {
        name = "exchange-${market.slug}-aliases"
        hosts = concat(["www.${market.domain}"],
          [for alias in market.aliases : alias if !contains(try(market.temporary_aliases, []), alias)],
        [for alias in market.aliases : "www.${alias}" if !contains(try(market.temporary_aliases, []), alias)])
        slug          = market.slug
        redirect      = try(market.forward_to, market.domain)
        redirect_code = "MOVED_PERMANENTLY_DEFAULT"
      },
      ], length(try(market.temporary_aliases, [])) == 0 ? [] : [{
        name          = "exchange-${market.slug}-temporary-aliases"
        hosts         = flatten([for alias in market.temporary_aliases : [alias, "www.${alias}"]])
        slug          = market.slug
        redirect      = market.domain
        redirect_code = "FOUND"
    }])
  ])
}

import {
  to = google_compute_url_map.control
  id = "projects/quill-cloud-proxy/global/urlMaps/trusted-router-control-map"
}

resource "google_compute_url_map" "control" {
  depends_on      = [google_compute_backend_bucket.webfonts, google_storage_bucket_iam_member.webfont_reader]
  name            = "trusted-router-control-map"
  default_service = "projects/${local.gcp_project_id}/global/backendServices/trusted-router-public-backend"

  host_rule {
    hosts = [
      "allyrouter.com", "eu.trustedrouter.com", "status-eu.trustedrouter.com", "status-us.trustedrouter.com",
      "status.allyrouter.com", "status.trustedrouter.com", "status.uptimerouter.com", "trust.allyrouter.com",
      "trust.trustedrouter.com", "trust.uptimerouter.com", "trustedrouter.com", "uptimerouter.com",
      "www.allyrouter.com", "www.trustedrouter.com", "www.uptimerouter.com",
    ]
    path_matcher = "trusted-router-service-surfaces"
  }

  dynamic "host_rule" {
    for_each = local.exchange_matchers
    content {
      hosts        = host_rule.value.hosts
      path_matcher = host_rule.value.name
    }
  }

  path_matcher {
    name            = "trusted-router-service-surfaces"
    default_service = "projects/${local.gcp_project_id}/global/backendServices/trusted-router-public-backend"

    path_rule {
      paths = [
        "/analytics/events", "/notify/texml", "/v1/health", "/v1/ready", "/v1/coverage/openrouter",
        "/v1/analytics/events", "/v1/embeddings/models", "/v1/rerank/models", "/images/models", "/images/models/*",
        "/v1/images/models", "/v1/images/models/*", "/v1/models", "/v1/models/count", "/v1/models/picker",
        "/v1/models/*", "/v1/notify/texml", "/v1/endpoints/zdr", "/v1/regions", "/v1/providers",
      ]
      service = "projects/${local.gcp_project_id}/global/backendServices/trusted-router-public-backend"
    }
    path_rule {
      paths   = ["/support/inquiry", "/trustedos/inquiry", "/token-exchange/brief", "/token-exchange/events", "/token-exchange/reserve/checkout", "/token-exchange/reserve/quote"]
      service = "projects/${local.gcp_project_id}/global/backendServices/trusted-router-control-backend"
    }
    path_rule {
      paths = [
        "/token-exchange/reservations", "/trust/control-plane.json",
        "/v1", "/v1/*", "/models/user", "/v1/models/user", "/bedrock-group-buy", "/bedrock-group-buy/*",
        "/google_oauth_callback", "/github_oauth_callback", "/console", "/console/*", "/provider", "/provider/*",
        "/mcp", "/chat-proxy", "/chat-proxy/*", "/auth", "/auth/*", "/byok", "/byok/*", "/credits", "/credits/*",
        "/billing", "/billing/*", "/broadcast", "/broadcast/*", "/pool/orders", "/custom-models", "/custom-models/*",
        "/user-models", "/user-models/*", "/earnings", "/earnings/*", "/key", "/keys", "/keys/*", "/activity", "/requests", "/requests/*", "/generation", "/generation/*",
        "/client-events", "/workspaces", "/workspaces/*", "/organization", "/organization/*", "/chat/completions",
        "/messages", "/embeddings", "/responses", "/audio", "/audio/*", "/rerank", "/videos", "/videos/*",
        "/private", "/private/*", "/guardrails", "/guardrails/*", "/analytics", "/analytics/*",
        "/classifications", "/classifications/*", "/datasets", "/datasets/*", "/files", "/files/*", "/images",
        "/images/*", "/model", "/model/*", "/observability", "/observability/*", "/presets", "/presets/*",
        "/scim", "/scim/*", "/signup", "/notify", "/notify/*", "/internal/stripe/webhook",
        "/internal/paypal/webhook", "/internal/adyen/webhook", "/internal/veriff/webhook",
        "/internal/ses/notifications", "/internal/chat/issue-browser-key", "/v1/internal/stripe/webhook",
        "/v1/internal/paypal/webhook", "/v1/internal/adyen/webhook", "/v1/internal/veriff/webhook",
        "/v1/internal/ses/notifications", "/v1/internal/chat/issue-browser-key",
      ]
      service = "projects/${local.gcp_project_id}/global/backendServices/trusted-router-control-backend"
    }
    path_rule {
      paths   = ["/internal", "/internal/*", "/v1/internal", "/v1/internal/*"]
      service = "projects/${local.gcp_project_id}/global/backendServices/trusted-router-control-backend"
    }
    # Enabled exact terminal paths beat both internal/* and gateway/* surface
    # cutovers. Disabled emits nothing, preserving their existing semantics.
    # Unversioned /internal/gateway/settle and /internal/gateway/heartbeat each
    # have their own weighted rule below.
    # Disposition remains regional; see control-terminals-us-central1.md.
    dynamic "path_rule" {
      for_each = local.terminal_c1_route_enabled ? [1] : []
      content {
        paths = [
          "/internal/gateway/refund",
          "/v1/internal/gateway/settle", "/v1/internal/gateway/heartbeat", "/v1/internal/gateway/refund",
        ]
        service = google_compute_backend_service.control_terminal_c1.id
      }
    }
    # The enclave's authorize (docs/design/fast-admission-enclave-direct.md,
    # E1): a share of it through the fast path's edge, which checks the boot
    # signature and passes the call to Python unchanged with its verdict;
    # Python still decides, and compares the verdict on this route only.
    # Authorize alone: the enclave makes up to three attempts (two retries)
    # within 28 s, and the split picks a backend per attempt without failing
    # over, so all three reaching the edge backend is the share cubed; the
    # request fails only if each also lands on a node that is unhealthy in
    # the seconds before the health check takes it out of the backend. The
    # terminals (settle, refund, heartbeat,
    # disposition) are not all retried, and the maintenance drains run
    # longer than the edge backend's own 8 s timeout, which they would get
    # without a route timeout. The split is global: the share is of every
    # region's authorize, all of it served by the us-central1 edge and
    # Python, so raising it sends that share of Europe's and Asia's
    # authorizes across (docs/runbooks/fastpath-deploy.md, "Raising the
    # edge route weight"). Its weight at 0 is the way back.
    path_rule {
      paths = ["/internal/gateway/authorize"]
      route_action {
        # Billing has a 20 s work budget and up to 2 s rollback cleanup.
        # Keep this explicit: the mixed backend route returned 504 at 8 s
        # even at zero fast-path weight, causing overlapping retries.
        # Finish before the enclave's 25 s response-header deadline.
        timeout {
          seconds = 24
        }
        weighted_backend_services {
          backend_service = "projects/${local.gcp_project_id}/global/backendServices/trusted-router-control-backend"
          weight          = 100 - local.fastpath_edge_route_weight
        }
        weighted_backend_services {
          backend_service = google_compute_backend_service.fastpath_edge.id
          weight          = local.fastpath_edge_route_weight
        }
      }
    }

    # Keep every existing path_rule at its state index; Terraform models these
    # as a list even though the LB selects the most specific matching path.
    path_rule {
      paths   = local.webfont_paths
      service = local.webfont_link
    }

    # Unversioned /internal/gateway/settle (docs/design/fast-admission-terminals.md,
    # section 5.1, step 10): weighted between control_terminal_c1 and the fast-path
    # edge, never the multi-region backend authorize falls back to, because only
    # some regions accept async-v1. While terminal_c1_route_enabled is false, no
    # rule for settles is emitted. Appended after webfonts so every existing
    # path_rule stays at its state index; Terraform plan shows 0 to add, 1 to
    # change, 0 to destroy on google_compute_url_map.control (removing
    # /internal/gateway/settle from rule 4 and adding this rule at index 7).
    dynamic "path_rule" {
      for_each = local.terminal_c1_route_enabled ? [1] : []
      content {
        paths = ["/internal/gateway/settle"]
        route_action {
          # Older-wire settle has a 20 s Spanner budget
          # (_BILLING_PATH_SPANNER_BUDGET_SECONDS in routes/internal/gateway.py)
          # plus 2 s rollback cleanup (_ROLLBACK_FLOOR_SECONDS in
          # storage_gcp_io.py), and the enclave waits 25 s for response headers
          # (ResponseHeaderTimeout). Keep this explicit so the edge backend's
          # 8 s default cannot cut a slow settle short even at weight 0.
          timeout {
            seconds = 24
          }
          weighted_backend_services {
            backend_service = google_compute_backend_service.control_terminal_c1.id
            weight          = 100 - local.fastpath_edge_settle_weight
          }
          weighted_backend_services {
            backend_service = google_compute_backend_service.fastpath_edge.id
            weight          = local.fastpath_edge_settle_weight
          }
        }
      }
    }

    # Unversioned /internal/gateway/heartbeat (docs/design/fast-admission-terminals.md,
    # section 5.2, step 13): weighted between control_terminal_c1 and the fast-path
    # edge, never the multi-region control backend. While terminal_c1_route_enabled
    # is false, no rule for heartbeats is emitted. Appended after the settle rule so
    # every existing path_rule stays at its state index; Terraform plan removes
    # /internal/gateway/heartbeat from rule 4 and adds this rule at index 8.
    dynamic "path_rule" {
      for_each = local.terminal_c1_route_enabled ? [1] : []
      content {
        paths = ["/internal/gateway/heartbeat"]
        route_action {
          # Python's heartbeat handler has a 20 s Spanner budget
          # (_BILLING_PATH_SPANNER_BUDGET_SECONDS in routes/internal/gateway.py)
          # plus 2 s rollback cleanup (_ROLLBACK_FLOOR_SECONDS in
          # storage_gcp_io.py) and a 1.5 s front-door timeout
          # (fastpath_front_door_timeout_seconds in config.py), totaling 23.5 s.
          # The gateway's default per-heartbeat context is 5 s (fast-admission-
          # streams.md section 3.2), while its shared transport waits 25 s for
          # response headers (ResponseHeaderTimeout) and edge nodes drain for
          # 25 s (defaultStopping in fastpath/internal/service/service.go).
          # Today's infra gives neither heartbeat path a dedicated route timeout
          # (control_terminal_c1 is a serverless NEG backend, where timeout_sec
          # does not apply and the API default is left unset in
          # infra/control_terminal_backend.tf); splitting only the unversioned
          # path the gateway posts to sets 24 s explicitly so the edge backend's
          # 8 s default cannot cut a slow Python heartbeat short even at weight 0.
          timeout {
            seconds = 24
          }
          weighted_backend_services {
            backend_service = google_compute_backend_service.control_terminal_c1.id
            weight          = 100 - local.fastpath_edge_heartbeat_weight
          }
          weighted_backend_services {
            backend_service = google_compute_backend_service.fastpath_edge.id
            weight          = local.fastpath_edge_heartbeat_weight
          }
        }
      }
    }
  }

  dynamic "path_matcher" {
    for_each = local.exchange_matchers
    content {
      name            = path_matcher.value.name
      default_service = path_matcher.value.redirect == null ? local.exchange_bucket : null

      # Only NYTE, not the shared bucket or the router. Start with one day,
      # without subdomains or preload. Leave script and checkout origins
      # report-only until the market's inline code has been migrated.
      dynamic "header_action" {
        for_each = path_matcher.value.slug == "new-york" ? [1] : []
        content {
          response_headers_to_add {
            header_name  = "Strict-Transport-Security"
            header_value = "max-age=86400"
            replace      = true
          }
          response_headers_to_add {
            header_name  = "Content-Security-Policy"
            header_value = "base-uri 'self'; object-src 'none'; frame-ancestors 'none'"
            replace      = true
          }
          response_headers_to_add {
            header_name  = "Content-Security-Policy-Report-Only"
            header_value = "default-src 'self'; script-src 'self'; connect-src 'self' https://trustedrouter.com https://api.trustedrouter.com; img-src 'self' data: https:; form-action 'self' https://trustedrouter.com https://checkout.stripe.com"
            replace      = true
          }
        }
      }

      # Use a matcher-level error policy, not the shared bucket's website fallback.
      dynamic "default_custom_error_response_policy" {
        for_each = path_matcher.value.name == "exchange-new-york" && path_matcher.value.redirect == null ? [1] : []
        content {
          # The public app's relay of new-york/404.html
          # (src/trusted_router/routes/token_exchange_not_found.py): Google
          # takes custom error content from a bucket only if it is publicly
          # readable, and the sites' bucket is going private.
          error_service = google_compute_backend_service.token_exchange_not_found.id
          error_response_rule {
            match_response_codes   = ["404"]
            path                   = "/token-exchange/new-york-not-found"
            override_response_code = 404
          }
        }
      }

      dynamic "default_url_redirect" {
        for_each = path_matcher.value.redirect == null ? [] : [path_matcher.value.redirect]
        content {
          host_redirect          = default_url_redirect.value
          https_redirect         = true
          redirect_response_code = path_matcher.value.redirect_code
          strip_query            = false
        }
      }

      dynamic "path_rule" {
        for_each = path_matcher.value.redirect == null ? local.exchange_pages : []
        content {
          paths   = [path_rule.value.path]
          service = local.exchange_bucket
          route_action {
            url_rewrite {
              path_prefix_rewrite = "/${path_matcher.value.slug}/${path_rule.value.file}"
            }
          }
        }
      }

      dynamic "path_rule" {
        for_each = path_matcher.value.name == "exchange-new-york" ? [1] : []
        content {
          paths   = local.webfont_paths
          service = local.webfont_link
        }
      }
    }
  }

  lifecycle {
    # Every host the company answers on routes through this map: a plan
    # that would delete or replace it fails.
    prevent_destroy = true
  }
}
