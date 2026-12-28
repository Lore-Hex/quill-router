# The way out for the second region's nodes. They have no external address, as
# the first region's have none (google_compute_instance.fastpath_node), and what
# they install and call is outside the network. The first region's gateway
# (tr-nat) is older than this configuration and isn't in it. This one is like it,
# but for the one subnet that the nodes are in. It gives a way out and none in.
resource "google_compute_router" "fastpath_second" {
  project = local.gcp_project_id
  name    = "tr-nat-router-${local.fastpath_second_region}"
  region  = local.fastpath_second_region
  network = "default"
}

resource "google_compute_router_nat" "fastpath_second" {
  project                            = local.gcp_project_id
  name                               = "tr-nat-${local.fastpath_second_region}"
  router                             = google_compute_router.fastpath_second.name
  region                             = google_compute_router.fastpath_second.region
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "LIST_OF_SUBNETWORKS"

  subnetwork {
    name                    = google_compute_subnetwork.default[local.fastpath_second_region].self_link
    source_ip_ranges_to_nat = ["ALL_IP_RANGES"]
  }
}
