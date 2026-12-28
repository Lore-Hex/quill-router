# A load balancer in front of the GCP gateway fleet. It was built dark, with
# its own address and no DNS name pointing at it, so the path could be proven
# against the serving fleet before anything moved onto it
# (docs/design/gateway-load-balancer.md). It is live: since 2026-12-06 the
# setting of quill-cloud-proxy's DNS reconciler is `only`, so the canonical
# API name and the names derived from it (its mirror, the plain NYTE name and
# the backup domains' copies) resolve to this balancer alone. The per-region
# names and the policy names (the confidential and trusted names) keep the
# instances' own addresses in every setting. Whether a name points here is
# not decided in this file: it is the reconciler's setting (off, mixed,
# only), and `off` is the way back (SWITCHING IT OFF, below).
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
# that group's connections to. It was set by hand on the four groups. From
# step 3 of the design note the gateway's deploy script keeps it: it gives the
# port to a new group and to a group that lacks it, and refuses to roll a
# group whose port of that name is another number.
#
# The firewall: quill-allow-public-tls already admits 443 from everywhere,
# which includes Google's proxy ranges, so client traffic needs no new rule.
# The health check's port does: see google_compute_firewall.gateway_health.
#
# THE ADDRESS IS PUBLIC
#
# Unpublished never meant unreachable: whoever connects to the address with
# an API server name reaches a gateway, as on any gateway's own public
# address, and did so while no name pointed here. Since the proxy below
# writes a PROXY line, a gateway from before the release that reads one
# closes such a connection, which is why the tooling keeps such an image out
# of the balancer (steps 2 and 3 of the design note, "The image floor").
# The line is there because, without it, the gateway counts failed sign-ins
# against Google's proxy addresses and callers here share buckets with each
# other. One thing differs from a gateway's own address: during a rollout
# the balancer can hand a caller a new instance before the rollout's gates
# have passed it. That was accepted while the setting was off, when the only
# callers were the proof's own and whoever scanned the address. With the
# setting on, as it has been since 2026-12-05, the rollout takes a region's
# backend to capacity 0 before it replaces anything there and puts it back
# after the region's gates (WHO OWNS THE BACKENDS, below).
#
# WHO OWNS THE BACKENDS
#
# This file creates the backend service with the four groups as backends.
# After that the backend set is not Terraform's: the backend service ignores
# changes to it (lifecycle, below). The gateway rollout drains a region by
# setting its backend's capacity to 0 and restores it to 1 after the region's
# gates, and an apply of this root in between must not put the capacity back.
# Capacity is one field of an element of a set, and Terraform cannot ignore
# one field of a set's element, so the whole set is ignored. What that costs:
#
#   - Editing local.gateway_groups, or a backend's balancing mode or
#     utilization here, changes nothing that is live. The `check` block at
#     the end of this file warns, on every plan, while the live backends are
#     not the groups of the map.
#   - Adding a region is an operator's
#     `gcloud compute backend-services add-backend` at capacity 0, with the
#     balancing mode and utilization of the others, and then the map edit.
#     With the reconciler's setting on, the clear at the end of the region's
#     next rollout restores its capacity; turning the setting on brings every
#     backend's capacity in line with the drains.
#   - Removing one is `gcloud compute backend-services remove-backend`, then
#     the map edit.
#
# The backend service's description carries the marker
# [gateway-rollout-owns-capacity]. The gateway tooling reads it at run time
# and refuses to turn the reconciler's setting on, or to publish the
# balancer's address, on a backend service without it: that is how it knows
# this file's lifecycle rule has been applied. The marker and the rule go
# together (tests/test_gateway_lb_terraform.py); never write one without the
# other.
#
# SWITCHING IT OFF, AND CHANGING THE GROUPS
#
# For clients the switch is the reconciler's setting in quill-cloud-proxy:
# while two or more instances attest, off publishes the instances' own
# addresses within one pass and one record lifetime, and it needs nothing
# from this root (docs/runbooks/gateway-balancer.md there). Below that
# floor, from `only` (today's setting), off alone publishes nothing, and the
# instance addresses go back by a hand publish (that runbook, "Below the
# floor, by hand"). The balancer stays up either way.
#
# To take the balancer itself out of service, remove its backends by hand
# (above); emptying local.gateway_groups no longer does that. Reverting this
# file plans deletions, which infra-apply's plan guard refuses, and that
# blocks every later apply; deleting these resources is an operator's plan
# and apply.
#
# Before a gateway group is deleted or renamed, remove its backend by hand,
# take it out of local.gateway_groups and apply: GCP refuses to delete a
# group a backend service names, and the lookup below fails every plan of
# this root for a group that is gone.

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
  project = local.gcp_project_id
  name    = "tr-gateway-lb"
  # The description predates the cutover and no longer holds: names point
  # here under `mixed` and `only`. It stays as it is because an address's
  # description cannot change in place: rewording it plans a replacement,
  # which prevent_destroy (below) and the apply's plan guard refuse.
  description  = "The gateway load balancer's address. No DNS name points here until the cutover in docs/design/gateway-load-balancer.md."
  address_type = "EXTERNAL"
  ip_version   = "IPV4"

  lifecycle {
    # Once a DNS name points here, releasing the address is an outage that
    # lasts as long as the record's cached lifetime.
    prevent_destroy = true
  }
}

# The gateways' health port, from Google's health checkers only. The
# listener answers /ready with 200 "ready" once the gateway has served an
# attestation (503 "starting" before that), every other path with 200 "ok",
# and 503 "draining" once the workload has been told to stop; it reads
# nothing else from the request and returns nothing else, which is why it may
# be plaintext. Nothing on the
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

# The workload's own readiness answer on its health port: 200 "ready" only
# once it has served an attestation over its TLS listener, and 503 the moment
# it is told to stop, so the balancer never hands a new VM connections before
# it can attest and stops handing a stopping one new connections while it
# finishes the ones it has.
#
# It says the workload has attested once and is accepting, and nothing more. A probe of 443
# itself could say no more than that either: a probe cannot send the server
# name the gateway's certificate selection requires, so a TLS or HTTPS check
# fails against a healthy gateway. What an instance IS (its image digest, its
# certificate binding) is established by attestation, by the client and by
# the rollout's gates, not by this check.
resource "google_compute_health_check" "gateway" {
  project             = local.gcp_project_id
  name                = "tr-gateway-liveness"
  description         = "The gateway workload's readiness answer (200 ready once it has served an attestation, 503 starting or draining), from the load balancer's probers"
  check_interval_sec  = 5
  timeout_sec         = 5
  healthy_threshold   = 2
  unhealthy_threshold = 2

  # /ready answers 200 with the body "ready" only once the gateway has served
  # an attestation over its TLS listener, and 503 while starting or draining
  # (Lore-Hex/quill-cloud-proxy#1005). A VM a group adds or replaces therefore
  # takes no balancer connection before it can attest. Requiring the body
  # keeps an older image, which answers "ok" on every path, out of the
  # balancer. The gateway tooling refuses the setting mixed or only unless the
  # check reads exactly this. The resource keeps its old name: renaming would
  # replace the check on the backend service.
  http_health_check {
    port         = local.gateway_health_port
    request_path = "/ready"
    response     = "ready"
  }

  # Health transitions of the backends (an instance going healthy or
  # unhealthy), written by Google's probers. No client connection appears
  # in them.
  log_config {
    enable = true
  }
}

# The marker in brackets in the description is read by the gateway tooling
# (WHO OWNS THE BACKENDS, above). It says this resource ignores its backend
# set, so it stays exactly as long as the lifecycle block below does.
resource "google_compute_backend_service" "gateway" {
  project               = local.gcp_project_id
  name                  = "tr-gateway-backend"
  description           = "The GCP gateway fleet behind the gateway load balancer (TCP; TLS ends in the workload) [gateway-rollout-owns-capacity]"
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

  # Zero, on purpose. Once a group is a backend, the group waits this long
  # before it deletes ANY instance it removes, the old instances of a gateway
  # rollout included, whether or not a connection is open. The rollout's
  # waits (deploy-enclave-gcp.yml and tools/roll-secondary-region.sh in
  # quill-cloud-proxy) are budgeted for today's deletions: the rollout job's
  # modelled worst case is 354.5 of its 355 minutes, and ten minutes more per
  # replaced instance takes it to 434.5. Until scale-in (step 5 of the design
  # note) nothing needs this: every instance a rollout deletes is in a region
  # whose backend is already at capacity 0. The note has the plan for raising
  # it, and what has to be proven first.
  connection_draining_timeout_sec = 0

  # What the backend service is created with. Ignored afterwards (lifecycle,
  # below): the live set is the rollout's and the operator's.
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

  # No connection logs. A connection log line of this backend service
  # carries the caller's address, and the decision for the cutover (step 4
  # of the design note) is privacy first: none are written, sampled or not,
  # from before the first customer connection arrives. Nothing read them:
  # the alerts on the balancer (gateway_balancer_alerts.tf) read the DNS
  # reconciler's own lines, and no log metric, sink or exclusion in this
  # root names this balancer (tests/test_gateway_lb_terraform.py).
  #
  # Written out, not left out: the provider takes log_config as computed, so
  # deleting the block would plan nothing and leave logging as it is live.
  # The health check's logs (above) are its own and carry no caller.
  log_config {
    enable = false
  }

  lifecycle {
    # The backend set, and nothing else. See WHO OWNS THE BACKENDS at the top
    # of this file before widening or removing this: without it, an apply
    # during a gateway rollout sends balancer traffic to a region the rollout
    # has drained, onto instances no gate has passed.
    ignore_changes = [backend]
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
  # only this path saw while it was unpublished; the tooling now keeps such
  # an image out of the balancer (THE ADDRESS IS PUBLIC, at the top of this
  # file). Never back to NONE while a release that reads lines serves: a
  # caller could then name any address. That release brings a deploy check
  # with it (Lore-Hex/quill-cloud-proxy#977): before it rolls, it reads this
  # project's live target TCP proxies and refuses unless each one that has
  # backends is set to PROXY_V1.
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

# The live backends against local.gateway_groups. Terraform no longer corrects
# a difference (WHO OWNS THE BACKENDS, above), so this says there is one: a
# backend added or removed by hand without the map edit, or the reverse. A
# failed check is a warning on the plan and the apply, not an error. It reads
# the resource as refreshed, which with the backend set ignored is the live
# set, and compares group paths, not whole URLs.
#
# The try() keeps it a warning. regex() raises when a group is not a regional
# instance group (a zonal group, a network endpoint group: whatever someone
# added by hand), and an error in a condition fails the plan of this whole
# root, which blocks every apply. With try(), such a group is compared as its
# whole URL: it matches nothing in the map, the condition is false, and the
# plan warns.
check "gateway_backends_are_the_gateway_groups" {
  assert {
    condition = (
      toset([for backend in google_compute_backend_service.gateway.backend : try(regex("regions/[^/]+/instanceGroups/[^/]+$", backend.group), backend.group)])
      == toset([for group in values(local.gateway_groups) : "regions/${group.region}/instanceGroups/${group.name}"])
    )
    error_message = "The gateway load balancer's live backends are not the groups of local.gateway_groups (infra/gateway_lb.tf). Terraform ignores the backend set: bring the two together by hand, as that file's header says."
  }
}

output "gateway_lb_address" {
  description = "The gateway load balancer's address (the canonical API names resolve to it under the reconciler's setting `only`, live since 2026-12-06)."
  value       = google_compute_global_address.gateway.address
  # Kept out of the apply's log, which is public. The address is no secret
  # (the API names resolve to it, and anyone who connects to it reaches a
  # gateway), but this repository's logs, docs and tests do not carry it.
  # Read it with `terraform output -raw`.
  sensitive = true
}
