# Who can reach the nodes' internal port, which takes authorizes, settles,
# refunds and an owner's answers without a credential of its own. The network's
# default-allow-internal rule lets every machine and every Cloud Run service on
# it connect to any port. Of those, the port's callers are the control plane's
# router and its settle worker (Cloud Run), the nodes themselves, and the load
# generator during a run.
#
# The rules are on the way out, at the caller: Cloud Run's traffic can be told
# apart by network tag there, and not in an ingress rule (Cloud Run, "Direct
# VPC egress"). A service's tag is set by its deploy script
# (scripts/deploy/rollout.sh, settle_drain_worker.sh, internal_surface.sh).
#
# How it is turned on, and the way back: docs/runbooks/fastpath-deploy.md,
# "Closing the internal port to everyone else".
locals {
  # The port in each node's address (fastpath_node_startup.sh.tftpl).
  fastpath_door_port       = 8080
  fastpath_door_client_tag = "tr-fastpath-client"
  # Whether the rule that refuses everyone else is on. Off, the two allow rules
  # change nothing: a network without an egress rule allows everything out.
  fastpath_door_closed = false
  fastpath_door_addresses = sort([
    for node in google_compute_instance.fastpath_node : "${node.network_interface[0].network_ip}/32"
  ])
}

resource "google_compute_firewall" "fastpath_door_services" {
  project     = local.gcp_project_id
  name        = "tr-fastpath-door-services"
  network     = "default"
  description = "The control plane's services that call the fast path nodes' internal port"
  direction   = "EGRESS"
  priority    = 900

  allow {
    protocol = "tcp"
    ports    = [tostring(local.fastpath_door_port)]
  }

  destination_ranges = local.fastpath_door_addresses
  target_tags        = [local.fastpath_door_client_tag]
}

resource "google_compute_firewall" "fastpath_door_machines" {
  project     = local.gcp_project_id
  name        = "tr-fastpath-door-machines"
  network     = "default"
  description = "The fast path nodes, which call each other's internal port, and the load generator"
  direction   = "EGRESS"
  priority    = 900

  allow {
    protocol = "tcp"
    ports    = [tostring(local.fastpath_door_port)]
  }

  destination_ranges = local.fastpath_door_addresses
  target_service_accounts = [
    google_service_account.fastpath_node.email,
    google_service_account.fastpath_loadgen.email,
  ]
}

resource "google_compute_firewall" "fastpath_door_closed" {
  project     = local.gcp_project_id
  name        = "tr-fastpath-door-closed"
  network     = "default"
  description = "Nobody else on the network connects to the fast path nodes' internal port"
  direction   = "EGRESS"
  priority    = 1000
  disabled    = !local.fastpath_door_closed

  deny {
    protocol = "tcp"
    ports    = [tostring(local.fastpath_door_port)]
  }

  destination_ranges = local.fastpath_door_addresses

  # Never on before both that let a caller through.
  depends_on = [
    google_compute_firewall.fastpath_door_services,
    google_compute_firewall.fastpath_door_machines,
  ]
}
