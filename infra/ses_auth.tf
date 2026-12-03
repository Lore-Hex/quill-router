# Account mail sends from two subdomains of its own, so the service's mail no
# longer leaves from the bare domain:
#
#   auth.trustedrouter.com     email verification codes and address-in-use
#                              notices. These are the only messages sent to
#                              addresses a stranger typed (a wallet account can
#                              attach any address), so they bounce far more
#                              than anything else; their reputation and DMARC
#                              policy are kept apart from the rest.
#   account.trustedrouter.com  the rest of the customer and form mail that the
#                              application's "default" sender profile sends.
#
# Each is built the way ses_notices.tf builds notices.trustedrouter.com: Easy
# DKIM, a custom MAIL FROM, strict DMARC, and a configuration set that requires
# TLS, suppresses bounces and complaints, sends feedback to the shared
# ses-feedback topic, and reports reputation by mail class.
#
# The auth identity, its configuration set and the configuration set's
# feedback destination were made by hand before this file and are adopted by
# the import blocks below; nothing here deletes or recreates them. Its DNS
# records were never published, so SES gave up looking for them after 72 hours
# and the identity reads DKIM and MAIL FROM FAILED. SES does not look again on
# its own once a check has failed:
#   - MAIL FROM is not imported. Terraform writes the same MAIL FROM setting
#     after the MX and SPF records exist, and setting it again is how SES
#     documents restarting that check.
#   - DKIM has no such call. After the records exist, an operator chooses
#     Retry for DKIM on the identity in the SES console; that changes no
#     setting declared here.
# The account identity is new, and SES checks it as soon as it is created.
#
# Verifying the identities does not let the application send from them: the
# send-only IAM user is authorized per identity and From address by policies
# that operators manage (docs/runbooks/ses-notices.md describes the notices
# one).

locals {
  ses_account_senders = {
    auth = {
      domain         = "auth.trustedrouter.com"
      mail_from      = "mail.auth.trustedrouter.com"
      configuration  = "trustedrouter-auth"
      sender_profile = "auth"
    }
    account = {
      domain        = "account.trustedrouter.com"
      mail_from     = "mail.account.trustedrouter.com"
      configuration = "trustedrouter-account"
      # The application's default sender profile sends from this identity and
      # tags its messages sender_profile=default.
      sender_profile = "default"
    }
  }
  ses_account_senders_dns_zone = "trustedrouter-com"
  ses_account_senders_dkim = {
    for pair in setproduct(keys(local.ses_account_senders), [0, 1, 2]) :
    "${pair[0]}-${pair[1]}" => { sender = pair[0], index = pair[1] }
  }
}

import {
  to = aws_sesv2_configuration_set.account_sender["auth"]
  id = "trustedrouter-auth"
}

import {
  to = aws_sesv2_configuration_set_event_destination.account_sender_feedback_sns["auth"]
  id = "trustedrouter-auth|ses-feedback-sns"
}

import {
  to = aws_sesv2_email_identity.account_sender["auth"]
  id = "auth.trustedrouter.com"
}

resource "aws_sesv2_configuration_set" "account_sender" {
  for_each               = local.ses_account_senders
  provider               = aws.us_east_1
  configuration_set_name = each.value.configuration

  delivery_options {
    tls_policy = "REQUIRE"
  }

  reputation_options {
    reputation_metrics_enabled = true
  }

  sending_options {
    sending_enabled = true
  }

  suppression_options {
    suppressed_reasons = ["BOUNCE", "COMPLAINT"]
  }
}

resource "aws_sesv2_configuration_set_event_destination" "account_sender_feedback_sns" {
  for_each               = local.ses_account_senders
  provider               = aws.us_east_1
  configuration_set_name = aws_sesv2_configuration_set.account_sender[each.key].configuration_set_name
  event_destination_name = "ses-feedback-sns"

  event_destination {
    enabled              = true
    matching_event_types = ["BOUNCE", "COMPLAINT"]

    sns_destination {
      topic_arn = local.ses_feedback_topic_arn
    }
  }
}

resource "aws_sesv2_configuration_set_event_destination" "account_sender_reputation" {
  for_each               = local.ses_account_senders
  provider               = aws.us_east_1
  configuration_set_name = aws_sesv2_configuration_set.account_sender[each.key].configuration_set_name
  event_destination_name = "reputation-by-mail-class"

  event_destination {
    enabled              = true
    matching_event_types = ["BOUNCE", "COMPLAINT", "DELIVERY", "REJECT", "SEND"]

    cloud_watch_destination {
      dimension_configuration {
        dimension_name          = "mail_class"
        dimension_value_source  = "MESSAGE_TAG"
        default_dimension_value = "unknown"
      }

      dimension_configuration {
        dimension_name          = "sender_profile"
        dimension_value_source  = "MESSAGE_TAG"
        default_dimension_value = each.value.sender_profile
      }
    }
  }
}

resource "aws_sesv2_email_identity" "account_sender" {
  for_each               = local.ses_account_senders
  provider               = aws.us_east_1
  email_identity         = each.value.domain
  configuration_set_name = aws_sesv2_configuration_set.account_sender[each.key].configuration_set_name
}

# Creating this resource writes the setting (PutEmailIdentityMailFromAttributes)
# without reading it first, so for the auth identity, which already holds this
# exact setting, it restarts the failed MAIL FROM check (see the top of this
# file). It waits for the records SES looks for.
resource "aws_sesv2_email_identity_mail_from_attributes" "account_sender" {
  for_each               = local.ses_account_senders
  provider               = aws.us_east_1
  email_identity         = aws_sesv2_email_identity.account_sender[each.key].email_identity
  mail_from_domain       = each.value.mail_from
  behavior_on_mx_failure = "REJECT_MESSAGE"

  depends_on = [
    google_dns_record_set.account_sender_mail_from_mx,
    google_dns_record_set.account_sender_mail_from_spf,
  ]
}

# The target zone is written out, as in ses_notices.tf. It must equal the
# SigningHostedZone SES reports for the identity (dkim.amazonses.com for the
# auth and notices identities); check the account identity's after it exists.
resource "google_dns_record_set" "account_sender_dkim" {
  for_each     = local.ses_account_senders_dkim
  managed_zone = local.ses_account_senders_dns_zone
  name         = "${aws_sesv2_email_identity.account_sender[each.value.sender].dkim_signing_attributes[0].tokens[each.value.index]}._domainkey.${local.ses_account_senders[each.value.sender].domain}."
  type         = "CNAME"
  ttl          = 300
  rrdatas      = ["${aws_sesv2_email_identity.account_sender[each.value.sender].dkim_signing_attributes[0].tokens[each.value.index]}.dkim.amazonses.com."]
}

resource "google_dns_record_set" "account_sender_mail_from_mx" {
  for_each     = local.ses_account_senders
  managed_zone = local.ses_account_senders_dns_zone
  name         = "${each.value.mail_from}."
  type         = "MX"
  ttl          = 300
  rrdatas      = ["10 feedback-smtp.us-east-1.amazonses.com."]
}

resource "google_dns_record_set" "account_sender_mail_from_spf" {
  for_each     = local.ses_account_senders
  managed_zone = local.ses_account_senders_dns_zone
  name         = "${each.value.mail_from}."
  type         = "TXT"
  ttl          = 300
  rrdatas      = ["\"v=spf1 include:amazonses.com ~all\""]
}

resource "google_dns_record_set" "account_sender_dmarc" {
  for_each     = local.ses_account_senders
  managed_zone = local.ses_account_senders_dns_zone
  name         = "_dmarc.${each.value.domain}."
  type         = "TXT"
  ttl          = 300
  rrdatas      = ["\"v=DMARC1; p=quarantine; adkim=s; aspf=r; pct=100\""]
}
