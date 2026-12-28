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
# The rules name the subnets that nodes are in, or will be, and not their
# addresses, so that a new node is covered before it starts. Nothing else there
# takes calls on the port: another service of the network that is to do so
# takes another port, or has a rule of its own.
locals {
  # The port in each node's address (fastpath_node_startup.sh.tftpl).
  fastpath_door_port       = 8080
  fastpath_door_client_tag = "tr-fastpath-client"
  # The default network's subnet in us-central1, where each node is, and in
  # us-east4, where the second region's will be.
  fastpath_door_ranges = [for region in [local.fastpath_region, local.fastpath_second_region] : local.flow_log_subnets[region]]
  # Whether the rule that refuses everyone else is on. Off, the two allow rules
  # change nothing: a network without an egress rule allows everything out.
  # docs/runbooks/fastpath-deploy.md, "The nodes' internal port", has what must
  # hold while it is on, how to see that it works, and the way back.
  fastpath_door_closed = true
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

  destination_ranges = local.fastpath_door_ranges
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

  destination_ranges = local.fastpath_door_ranges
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

  destination_ranges = local.fastpath_door_ranges

  # Never on before both that let a caller through.
  depends_on = [
    google_compute_firewall.fastpath_door_services,
    google_compute_firewall.fastpath_door_machines,
  ]
}
