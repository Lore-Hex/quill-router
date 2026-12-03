# A load balancer in front of the GCP gateway fleet, built dark: it has its
# own address, and no DNS name points at it. Clients still reach the gateways
# through the per-instance A records quill-cloud-proxy's reconciler publishes.
# This file exists so the path can be proven against the serving fleet before
# anything is moved onto it (docs/design/gateway-load-balancer.md).
#
# WHY A PROXY AND NOT A PASSTHROUGH BALANCER
#
# The gateways are Confidential Space VMs on the hardened image. A passthrough
# Network Load Balancer delivers packets still addressed to the balancer's own
# address, and a VM accepts those only once Google's guest agent has installed
# a local route for that address. The hardened image disables the guest agent
# (google/go-tpm-tools, launcher/image/preload.sh,
# configure_systemd_units_for_hardened), so every probe and every client
# packet is dropped in the guest. That is what the 2026-06 passthrough trials
# saw as "the health check never passes on an enclave, on any port". The debug
# image keeps the agent, which is consistent with the one group that passed
# then: it predated the fleet's move to the hardened image.
#
# A proxy Network Load Balancer ends the client's TCP connection at Google's
# edge and opens its own to the instance's primary internal address, as do its
# health checks. The guest sees an ordinary connection to its own address,
# which is what it already serves. The proxy carries TCP only: TLS still ends
# inside the measured workload, the certificate a client sees is still the one
# the attestation binds, and nothing here holds a key.
#
# WHAT THE BACKENDS ARE
#
# The four regional managed instance groups quill-cloud-proxy's deploy tooling
# creates and rolls (tools/gcp-enclave-migs.txt there). They are looked up, not
# managed: the measured release and the groups' size stay with that tooling.
# A group must carry the named port below: it is the port the balancer sends
# that group's connections to. It was set by hand on the four groups, and
# nothing in the deploy tooling changes it; step 3 of the design note makes
# that tooling assert it.
#
# The firewall: quill-allow-public-tls already admits 443 from everywhere,
# which includes Google's proxy ranges, so client traffic needs no new rule.
# The health check's port does: see google_compute_firewall.gateway_health.
#
# THE ADDRESS IS PUBLIC
#
# Dark means unpublished, not unreachable. Whoever connects to the address
# with an API server name reaches a gateway, as they do today on any
# gateway's own public address. Since the proxy below writes a PROXY line, a
# gateway from before the release that reads one closes such a connection, so
# the path serves no one until that release (step 2 of the design note).
# The line is there because, without it, the gateway counts failed sign-ins
# against Google's proxy addresses and callers here share buckets with each
# other. One thing still differs from a gateway's own address once the path
# serves again: during a rollout the balancer can hand a caller a new
# instance before the rollout's gates have passed it. That is accepted for
# the dark stage and is why no name may point here before steps 2 and 3 are
# done.
#
# SWITCHING IT OFF, AND CHANGING THE GROUPS
#
# Through CI, the switch is local.gateway_groups: emptied (`= {}`), the
# backend service keeps no backend (an in-place update), nothing is probed and
# nothing is served. tests/test_gateway_lb_terraform.py accepts the empty map
# as that state. Reverting this file instead plans deletions, which infra-apply's
# plan guard refuses, and that blocks every later apply; deleting these
# resources is an operator's plan and apply. A hand-removed backend comes back
# on the next apply.
#
# Before a gateway group is deleted or renamed, take it out of
# local.gateway_groups and apply: GCP refuses to delete a group a backend
# service names, and the lookup below fails every plan of this root for a
# group that is gone.

locals {
  gateway_tls_port      = 443
  gateway_tls_port_name = "tls"
  # The gateway's plaintext liveness listener (QUILL_HEALTH_PORT in the
  # measured image, which also EXPOSEs it).
  gateway_health_port = 8081
  # The network tag every gateway template carries (deploy-gcp-mig.sh).
  gateway_network_tag = "quill-enclave"

  # Keyed as the deploy tooling's short region names.
  gateway_groups = {
    us      = { name = "quill-enclave-mig-us", region = "us-central1" }
    uswest1 = { name = "quill-enclave-mig-uswest1", region = "us-west1" }
    useast4 = { name = "quill-enclave-mig-useast4", region = "us-east4" }
    eu      = { name = "quill-enclave-mig-eu", region = "europe-west4" }
  }
}

# Fails the plan, instead of creating a backend that names nothing, if a group
# has been renamed or removed.
data "google_compute_region_instance_group" "gateway" {
  for_each = local.gateway_groups

  project = local.gcp_project_id
  name    = each.value.name
  region  = each.value.region
}

resource "google_compute_global_address" "gateway" {
  project      = local.gcp_project_id
  name         = "tr-gateway-lb"
  description  = "The gateway load balancer's address. No DNS name points here until the cutover in docs/design/gateway-load-balancer.md."
  address_type = "EXTERNAL"
  ip_version   = "IPV4"

  lifecycle {
    # Once a DNS name points here, releasing the address is an outage that
    # lasts as long as the record's cached lifetime.
    prevent_destroy = true
  }
}

# The gateways' liveness port, from Google's health checkers only. The
# listener answers every path with 200 "ok", or 503 "draining" once the
# workload has been told to stop; it reads nothing from the request and
# returns nothing else, which is why it may be plaintext. Nothing on the
# Internet can reach it: this rule admits only the checker ranges
# (local.google_lb_ranges, fastpath_edge_backend.tf), which cannot be sourced
# from outside Google. Inside the network, default-allow-internal already
# admitted the port.
resource "google_compute_firewall" "gateway_health" {
  project     = local.gcp_project_id
  name        = "tr-gateway-lb-health"
  network     = "default"
  description = "The gateways' liveness port, from Google's load balancer health checker ranges only"
  direction   = "INGRESS"

  allow {
    protocol = "tcp"
    ports    = [tostring(local.gateway_health_port)]
  }

  source_ranges = local.google_lb_ranges
  target_tags   = [local.gateway_network_tag]
}

# The workload's own answer on its liveness port: it starts answering after
# its start has finished, just before it accepts on 443, and turns to 503 the
# moment it is told to stop, so the balancer stops handing it new connections
# while it finishes the ones it has.
#
# It says the workload is up and accepting, and nothing more. A probe of 443
# itself could say no more than that either: a probe cannot send the server
# name the gateway's certificate selection requires, so a TLS or HTTPS check
# fails against a healthy gateway. What an instance IS (its image digest, its
# certificate binding) is established by attestation, by the client and by
# the rollout's gates, not by this check.
resource "google_compute_health_check" "gateway" {
  project             = local.gcp_project_id
  name                = "tr-gateway-liveness"
  description         = "The gateway workload's liveness answer (200 serving, 503 draining), from the load balancer's probers"
  check_interval_sec  = 5
  timeout_sec         = 5
  healthy_threshold   = 2
  unhealthy_threshold = 2

  http_health_check {
    port         = local.gateway_health_port
    request_path = "/"
  }

  log_config {
    enable = true
  }
}

resource "google_compute_backend_service" "gateway" {
  project               = local.gcp_project_id
  name                  = "tr-gateway-backend"
  description           = "The GCP gateway fleet behind the gateway load balancer (TCP; TLS ends in the workload)"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  protocol              = "TCP"
  port_name             = local.gateway_tls_port_name
  health_checks         = [google_compute_health_check.gateway.id]

  # For a TCP proxy this is an idle timeout, not a request deadline: a
  # connection with no bytes either way for this long is closed. An hour, so
  # the gateway's own timeouts stay the ones a client meets: a request waiting
  # on a slow model, or a pooled connection between requests, is not cut here
  # first.
  timeout_sec = 3600

  # Zero while the balancer is dark, on purpose. Once a group is a backend,
  # the group waits this long before it deletes ANY instance it removes, the
  # old instances of a gateway rollout included, whether or not a connection
  # is open. The rollout's waits (deploy-enclave-gcp.yml and
  # tools/roll-secondary-region.sh in quill-cloud-proxy) are budgeted for
  # today's deletions; ten minutes more per replaced instance would run them
  # past their timeouts and into a rollback. Raising this is step 3 of the
  # design note and ships with those budgets.
  connection_draining_timeout_sec = 0

  dynamic "backend" {
    for_each = data.google_compute_region_instance_group.gateway
    content {
      group = backend.value.self_link
      # A region takes connections until its instances' CPU passes this
      # share; past it, new connections spill to the next nearest region
      # instead of piling onto a saturated one.
      balancing_mode  = "UTILIZATION"
      max_utilization = 0.8
    }
  }

  # Every connection is logged while the balancer is dark, when the only
  # connections are the proof's own and whoever scans the address. A log line
  # carries the caller's address. Whether to keep, sample or stop these once
  # customers' connections arrive is a decision of the cutover (step 4), for
  # privacy first and cost second.
  log_config {
    enable      = true
    sample_rate = 1.0
  }
}

resource "google_compute_target_tcp_proxy" "gateway" {
  # The provider cannot change the description below in place: rewording it
  # plans a replacement of the proxy, which the apply's plan guard refuses.
  project         = local.gcp_project_id
  name            = "tr-gateway-tcp-proxy"
  description     = "TCP proxy of the gateway load balancer; carries TLS through untouched"
  backend_service = google_compute_backend_service.gateway.id
  # The balancer writes a PROXY protocol v1 line ahead of the ClientHello, so
  # a gateway can limit failed sign-ins by the caller's address instead of one
  # of Google's proxy addresses, which every caller here would share. The
  # order is fixed (docs/design/gateway-load-balancer.md, step 2): this is on
  # BEFORE the first gateway release that reads a line serves, so a gateway
  # never takes a caller's own first bytes for the balancer's. A gateway from
  # before that release reads the line as a bad TLS record and closes, which
  # only this unpublished path sees. Never back to NONE while a release that
  # reads lines serves: a caller could then name any address. That release
  # brings a deploy check with it (Lore-Hex/quill-cloud-proxy#977): before it
  # rolls, it reads this project's live target TCP proxies and refuses unless
  # each one that has backends is set to PROXY_V1.
  proxy_header = "PROXY_V1"
}

resource "google_compute_global_forwarding_rule" "gateway_tls" {
  project               = local.gcp_project_id
  name                  = "tr-gateway-tls"
  description           = "The gateway load balancer's listener: TCP 443 to the gateway fleet"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_protocol           = "TCP"
  ip_address            = google_compute_global_address.gateway.id
  port_range            = tostring(local.gateway_tls_port)
  target                = google_compute_target_tcp_proxy.gateway.id
}

output "gateway_lb_address" {
  description = "The gateway load balancer's address (dark until the cutover)."
  value       = google_compute_global_address.gateway.address
  # Kept out of the apply's log, which is public. The address is no secret
  # (anyone who connects to it reaches a gateway), but nothing should
  # advertise it before the cutover. Read it with `terraform output -raw`.
  sensitive = true
}
