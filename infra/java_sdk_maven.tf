# The Maven repository of the Java SDK. GitHub Pages serves it from
# Lore-Hex/trusted-router-java, which has the domain in its Pages settings;
# see RELEASING.md there. If that site ever goes away, remove this record with
# it: a name that points at GitHub Pages and has no site can be claimed by
# another GitHub account.
resource "google_dns_record_set" "java_sdk_maven" {
  managed_zone = "trustedrouter-com"
  name         = "maven.trustedrouter.com."
  type         = "CNAME"
  ttl          = 300
  rrdatas      = ["lore-hex.github.io."]
}
