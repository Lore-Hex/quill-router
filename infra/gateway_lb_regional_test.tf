# One dark test listener for each GCP gateway region, beside the gateway load
# balancer (gateway_lb.tf). Each has its own global address, a TCP listener on
# 443, a TCP proxy that writes the balancer's PROXY line, and a backend
# service that holds that one region's group and nothing else. It is the
# balancer's path, narrowed to one region, so the gateway rollout's gates can
# test a region through it before the region takes balancer traffic. Without
# it, the first region whose capacity is restored on tr-gateway-backend is the
# canary for a release on the balancer's path
# (docs/design/gateway-load-balancer.md, step 4, "Test listeners").
#
# NEVER IN DNS
#
# These addresses are never put in DNS, under any of the reconciler's
# settings: no record, alias or copy names them, and nothing in this root
# outputs them (tests/test_gateway_lb_terraform.py). They carry no customer
# traffic. The gateway tooling in quill-cloud-proxy looks them up by their
# names in GCP, so the names are fixed, with <key> the region's key in
# local.gateway_groups:
#
#   tr-gateway-test-<key>              the address, and the listener
#   tr-gateway-test-backend-<key>      the backend service
#   tr-gateway-test-tcp-proxy-<key>    the TCP proxy
#
# Dark means unpublished, not unreachable: whoever connects to one of these
# addresses with an API server name reaches that region's gateways, as on
# each gateway's own public address.
#
# AS THE BALANCER, EXCEPT FOR WHO OWNS THE CAPACITY
#
# Each backend service copies tr-gateway-backend's scheme, protocol, named
# port, health check, idle timeout, draining time, balancing mode and
# utilization, and keeps no connection log. Each proxy writes the PROXY line
# as tr-gateway-tcp-proxy does. A gateway therefore meets on this path what it
# meets on the balancer's. The tests hold the two files together.
#
# What differs is who owns the capacity. Terraform owns these backends, at
# full capacity, so there is no lifecycle rule and no
# [gateway-rollout-owns-capacity] marker here. The rollout drains and restores
# a region on tr-gateway-backend alone (the tooling names that backend
# service), and never touches these. A drained region, which is when its new
# VMs need testing, is still reachable here. The health check is the
# balancer's, so only a VM that answers /ready, one that has served an
# attestation, takes a connection here too.
#
# The draining time stays the balancer's, 0. A group waits out the longest
# draining time of the backend services that name it before it deletes any
# instance, so a longer one here would slow every gateway rollout.
#
# The firewall needs nothing new. quill-allow-public-tls admits 443 from
# everywhere, Google's proxies included, and tr-gateway-lb-health admits the
# health checkers to the liveness port; the check and its ranges are the
# balancer's.
#
# REMOVING A REGION
#
# Taking a key out of local.gateway_groups plans the deletion of that region's
# four resources here, which infra-apply's plan guard refuses: that removal is
# an operator's plan and apply, as for the region's autoscaler. These backend
# services name the groups too, and GCP refuses to delete a group a backend
# service names.

resource "google_compute_global_address" "region_test" {
  for_each = local.gateway_groups

  project      = local.gcp_project_id
  name         = "tr-gateway-test-${each.key}"
  description  = "Dark test listener for the ${each.value.region} gateways alone. Never put in DNS."
  address_type = "EXTERNAL"
  ip_version   = "IPV4"
}

resource "google_compute_backend_service" "region_test" {
  for_each = local.gateway_groups

  project               = local.gcp_project_id
  name                  = "tr-gateway-test-backend-${each.key}"
  description           = "The ${each.value.region} gateway group alone, behind its dark test listener (TCP; TLS ends in the workload)"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  protocol              = "TCP"
  port_name             = local.gateway_tls_port_name
  health_checks         = [google_compute_health_check.gateway.id]

  # As tr-gateway-backend: an idle timeout of an hour, so the gateway's own
  # timeouts are the ones a client meets, and draining 0 (above).
  timeout_sec                     = 3600
  connection_draining_timeout_sec = 0

  # This region's group, and only it, at full capacity. Terraform owns it: an
  # apply puts a capacity changed by hand back to 1.
  backend {
    group           = data.google_compute_region_instance_group.gateway[each.key].self_link
    balancing_mode  = "UTILIZATION"
    max_utilization = 0.8
    capacity_scaler = 1
  }

  # No connection logs, as on tr-gateway-backend: a line would carry the
  # caller's address. Written out, because the provider takes log_config as
  # computed.
  log_config {
    enable = false
  }
}

resource "google_compute_target_tcp_proxy" "region_test" {
  for_each = local.gateway_groups

  # As on the balancer's proxy, the provider cannot change the description in
  # place: rewording it plans a replacement, which the plan guard refuses.
  project         = local.gcp_project_id
  name            = "tr-gateway-test-tcp-proxy-${each.key}"
  description     = "TCP proxy of the ${each.value.region} gateways' dark test listener; carries TLS through untouched"
  backend_service = google_compute_backend_service.region_test[each.key].id
  # The balancer's setting, for the balancer's reasons (gateway_lb.tf): the
  # gateways require the line from Google's proxies, and the gateway deploy
  # refuses to roll while any target TCP proxy with backends does not write
  # it. Never NONE here while a release that reads lines serves.
  proxy_header = "PROXY_V1"
}

resource "google_compute_global_forwarding_rule" "region_test" {
  for_each = local.gateway_groups

  project               = local.gcp_project_id
  name                  = "tr-gateway-test-${each.key}"
  description           = "Dark test listener: TCP 443 to the ${each.value.region} gateways alone. Never put in DNS."
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_protocol           = "TCP"
  ip_address            = google_compute_global_address.region_test[each.key].id
  port_range            = tostring(local.gateway_tls_port)
  target                = google_compute_target_tcp_proxy.region_test[each.key].id
}
