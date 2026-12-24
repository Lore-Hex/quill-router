# Start with aggregate authentication reports, not failure samples containing
# message content. Check alignment for every sender before any enforcement.
resource "google_dns_record_set" "nyte_dmarc" {
  for_each = {
    "nytex.com"           = "exchange-nytex-com"
    "nytokenexchange.com" = "exchange-nytokenexchange-com"
  }
  managed_zone = each.value
  name         = "_dmarc.${each.key}."
  type         = "TXT"
  ttl          = 300
  rrdatas      = ["\"v=DMARC1; p=none; rua=mailto:postmaster@${each.key}\""]
}
