# The custody check of a gateway release (quill-cloud-proxy,
# docs/runbooks/gcp-tls-cache-cutover.md, "Standing authorization") runs one
# short-lived VM that takes no inbound traffic. The check used to make a deny
# rule for each run and delete it afterwards, so every gateway release changed
# the project's firewall twice and paged "CIS: VPC firewall rule changes" once,
# for a change that nobody had to look at.
#
# This is that rule, made once. A check's VM carries the tag, and the check
# reads this rule before it starts the VM and again after it has deleted it:
# it makes and deletes no rule. Priority 0 comes before every allow rule of
# the network, default-allow-internal and the IAP range among them, so
# nothing reaches a tagged VM, from the Internet or from inside the network.
# No other machine carries the tag: a serving machine that was given it would
# be cut off.
locals {
  tls_custody_network_tag = "tr-tls-custody"
}

resource "google_compute_firewall" "tls_custody_isolation" {
  project     = local.gcp_project_id
  name        = "tr-tls-custody-deny-ingress"
  network     = "default"
  description = "No inbound traffic reaches the VM of a TLS custody check"
  direction   = "INGRESS"
  priority    = 0

  deny {
    protocol = "all"
  }

  source_ranges = ["0.0.0.0/0"]
  target_tags   = [local.tls_custody_network_tag]
}
