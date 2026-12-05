# A name that resolves to the gateway load balancer's address and nothing
# else, in every setting of the balancer. The control plane's receipt-key
# collector reads it to tell whether the canonical API name is the balancer's
# address alone (the setting `only`), instead of inferring that from the
# shape of the canonical name's answer (docs/design/gateway-load-balancer.md,
# step 4, "Receipt keys"). The collector derives the name from the canonical
# host: gateway_balancer_name in
# src/trusted_router/services/receipt_key_collector.py, which
# tests/test_gateway_balancer_name_terraform.py keeps equal to this one.
#
# No client connects here and no certificate names it. The address is no
# secret: the canonical name lists it under `mixed`, and whoever connects to
# it reaches a gateway. It is marked sensitive only so that the apply's log,
# which is public, still does not print it (gateway_lb_address, in
# gateway_lb.tf).
#
# The value is the address resource itself, so the record follows it if it
# ever changes, and the address cannot be destroyed (prevent_destroy).
# Deleting this record makes every collector run whose canonical name is one
# address fail (503, no heartbeat) until it is back.
resource "google_dns_record_set" "gateway_balancer_name" {
  managed_zone = "trustedrouter-com"
  name         = "_gateway-balancer.api.trustedrouter.com."
  type         = "A"
  ttl          = 300
  rrdatas      = [sensitive(google_compute_global_address.gateway.address)]
}
