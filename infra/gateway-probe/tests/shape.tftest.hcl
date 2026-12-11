mock_provider "google" {}

variables {
  snapshot = {
    region  = "us-central1"
    zones   = ["us-central1-a", "us-central1-b"]
    network = "projects/quill-cloud-proxy/global/networks/mock"
    subnet  = "projects/quill-cloud-proxy/regions/us-central1/subnetworks/mock"
    members = {
      "101" = { zone = "us-central1-a", name = "quill-enclave-mig-us-aaaa", ip = "10.1.2.3" }
      "102" = { zone = "us-central1-b", name = "quill-enclave-mig-us-bbbb", ip = "10.1.2.4" }
    }
  }
}

run "isolated_probe" {
  command = apply
  assert {
    condition = (
      length(google_compute_backend_service.probe.backend) == 2 &&
      toset([for b in google_compute_backend_service.probe.backend : b.group]) == toset([for neg in google_compute_network_endpoint_group.zone : neg.self_link]) &&
      alltrue([for b in google_compute_backend_service.probe.backend : b.balancing_mode == "CONNECTION" && b.capacity_scaler == 1]) &&
      alltrue([for neg in google_compute_network_endpoint_group.zone : neg.network_endpoint_type == "GCE_VM_IP_PORT"]) &&
      length(google_compute_network_endpoint.probe) == 2
    )
    error_message = "Dark backend must use only independent zonal VM/IP/port groups."
  }
  assert {
    condition = (
      google_compute_target_tcp_proxy.probe.proxy_header == "PROXY_V1" &&
      google_compute_global_forwarding_rule.probe.port_range == "443" &&
      google_compute_backend_service.probe.protocol == "TCP" &&
      !one(google_compute_backend_service.probe.log_config).enable
    )
    error_message = "The dark TCP path must preserve PROXY protocol and not enable traffic logging."
  }
}
