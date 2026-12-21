# Direct Cloud Run terminal billing beside the Spanner leader. Unlike the
# script-managed multi-region control backend, this fixed topology belongs
# beside the Terraform-owned URL map. rollout.sh owns the NEG and
# Cloud Run service; this resource only references their existing us-central1
# NEG and never changes its membership. See docs/runbooks/control-terminals-us-central1.md.
locals {
  terminal_c1_route_enabled = true
}

resource "google_compute_backend_service" "control_terminal_c1" {
  project               = local.gcp_project_id
  name                  = "trusted-router-control-terminal-c1-backend"
  description           = "Direct us-central1 Cloud Run for gateway terminal billing"
  protocol              = "HTTP"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  security_policy       = google_compute_security_policy.legacy_edge.id
  custom_request_headers = [
    "X-TrustedRouter-Client-IP:{client_ip_address}",
  ]
  # timeout_sec does not apply to serverless NEGs; leave the API default.
  # port_name is optional/computed and is deliberately not configured.
  # Authenticated billing reads must never be cached (exception to control).
  # The API takes a compression mode only with CDN on, so this backend sets
  # none (a second exception; the apply of 2026-11-04 00:04Z was refused
  # with one).
  enable_cdn = false
  # The live control backend reports drainingTimeoutSec 0; Terraform's
  # default is 300, which a serverless NEG backend does not use.
  connection_draining_timeout_sec = 0

  backend {
    group = "projects/${local.gcp_project_id}/regions/us-central1/networkEndpointGroups/trusted-router-control-neg"
  }

  # Log every request so balancer-generated failures on /internal/gateway/settle
  # (such as a 504 at the 24 s route timeout) are never sampled out. Routine fast
  # successes are sampled down to 10% in infra/logging_sampling.tf
  # (sample_control_terminal_c1_lb_request_successes), matching the edge backend.
  log_config {
    enable        = true
    sample_rate   = 1.0
    optional_mode = "EXCLUDE_ALL_OPTIONAL"
  }
}
