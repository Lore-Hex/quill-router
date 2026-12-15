# Isolated operator root, one state per region. Never included in infra-apply.
terraform {
  required_version = ">= 1.9.0"
  backend "gcs" {}
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "= 7.46.1"
    }
  }
}

variable "snapshot" {
  description = "Fresh stable MIG membership from membership.py; not attestation evidence."
  type = object({
    region  = string
    zones   = set(string)
    network = string
    subnet  = string
    members = map(object({ name = string, zone = string, ip = string }))
  })
  validation {
    condition = (
      contains(["us-central1", "us-east4", "us-west1", "europe-west4"], var.snapshot.region) &&
      length(var.snapshot.zones) > 0 && length(var.snapshot.members) >= 2 &&
      alltrue([for z in var.snapshot.zones : can(regex("^${var.snapshot.region}-[a-z]$", z))]) &&
      alltrue([for id, m in var.snapshot.members : can(regex("^[0-9]+$", id)) && contains(var.snapshot.zones, m.zone)]) &&
      length(distinct([for m in values(var.snapshot.members) : m.ip])) == length(var.snapshot.members)
    )
    error_message = "A complete, nonempty snapshot of one supported gateway region is required."
  }
}

locals {
  project = "quill-cloud-proxy"
  key     = { us-central1 = "us", us-east4 = "useast4", us-west1 = "uswest1", europe-west4 = "eu" }[var.snapshot.region]
  name    = "tr-gateway-probe-${local.key}"
  members = { for id, m in var.snapshot.members : "${m.zone}/${m.name}" => merge(m, { id = id }) }
}

resource "google_compute_network_endpoint_group" "zone" {
  for_each              = var.snapshot.zones
  project               = local.project
  zone                  = each.key
  name                  = local.name
  network               = var.snapshot.network
  subnetwork            = var.snapshot.subnet
  network_endpoint_type = "GCE_VM_IP_PORT"
  default_port          = 443
}

resource "terraform_data" "vm" {
  for_each         = local.members
  triggers_replace = each.value.id
}

# An instance recreated under the same name and IP is still a new VM.
resource "google_compute_network_endpoint" "probe" {
  for_each               = local.members
  project                = local.project
  zone                   = each.value.zone
  network_endpoint_group = google_compute_network_endpoint_group.zone[each.value.zone].name
  instance               = each.value.name
  ip_address             = each.value.ip
  port                   = 443
  lifecycle {
    replace_triggered_by = [terraform_data.vm[each.key]]
  }
}

resource "google_compute_backend_service" "probe" {
  project                         = local.project
  name                            = local.name
  load_balancing_scheme           = "EXTERNAL_MANAGED"
  protocol                        = "TCP"
  health_checks                   = ["projects/${local.project}/global/healthChecks/tr-gateway-liveness"]
  timeout_sec                     = 3600
  connection_draining_timeout_sec = 0
  dynamic "backend" {
    for_each = google_compute_network_endpoint_group.zone
    content {
      group                        = backend.value.self_link
      balancing_mode               = "CONNECTION"
      max_connections_per_endpoint = 100
      capacity_scaler              = 1
    }
  }
  log_config { enable = false }
}

resource "google_compute_target_tcp_proxy" "probe" {
  project         = local.project
  name            = local.name
  backend_service = google_compute_backend_service.probe.id
  proxy_header    = "PROXY_V1"
}

resource "google_compute_global_address" "probe" {
  project      = local.project
  name         = local.name
  address_type = "EXTERNAL"
  ip_version   = "IPV4"
}

resource "google_compute_global_forwarding_rule" "probe" {
  project               = local.project
  name                  = local.name
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_protocol           = "TCP"
  ip_address            = google_compute_global_address.probe.id
  port_range            = "443"
  target                = google_compute_target_tcp_proxy.probe.id
}
