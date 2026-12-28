# Attestation quota headroom for the GCP gateway fleet.
#
# Every gateway VM runs Confidential Space. Each attestation token a gateway
# mints (enclave-go/internal/attestation/attestation_gcp.go in
# Lore-Hex/quill-cloud-proxy) has the launcher call the Confidential
# Computing API twice: CreateChallenge, then VerifyConfidentialSpace. Tokens
# are bound to a caller's nonce and never shared, so every client that
# verifies a gateway and every attestation in a pass of the DNS reconciler
# (dns_reconciler_alerts.tf) costs one call of each. The calls count against
# this project, per region, and both quotas default to 300 a minute in each
# gateway region.
#
# The regional autoscalers (gateway_autoscalers.tf) can grow each group from
# 2 to 8 VMs, and the ceiling may rise, so the default leaves too little
# headroom. Over the quota a token request fails: a client's verification
# fails, the reconciler leaves a gateway it cannot attest out of DNS, and a
# new VM cannot pass the balancer's readiness check, which waits for its
# first attestation. This file asks for 1,200 a minute for both quotas in
# each gateway region.
#
# ON SINCE 2026-12, AFTER AN OWNER'S THREE STEPS
#
# While local.gateway_attestation_quotas_enabled below is false, this
# file declares nothing live: no preference, no secret read, and a plan of
# this root is unchanged by it. An apply with it on needs three things the
# applying identity (tr-deploy) cannot do for itself, so an owner does them
# first, then turns it on in a pull request:
#
#   1. Enable the Cloud Quotas API (cloudquotas.googleapis.com).
#   2. Let tr-deploy file quota preferences. The API needs one permission,
#      cloudquotas.quotas.update, on the project; tr-deploy's roles/viewer
#      already carries cloudquotas.quotas.get, which plans read with. No
#      predefined role carries update with less: roles/cloudquotas.admin adds
#      only that permission to what roles/viewer gives. The narrowest is a
#      custom role holding the two, bound to tr-deploy.
#   3. Store the contact address (THE CONTACT, below) in a new secret,
#      tr-quota-contact-email. Its first version is 1, the version this file
#      pins.
#
# The commands are in infra/README.md ("Gateway attestation quotas"): the
# Spanner schema review (tests/conformance/spanner_schema_source.py) reads
# this file and would take two of them for SQL.
# Then a pull request set the switch to true (and the test that pins it).
# Its post-merge apply files the eight requests, less one that was filed by
# hand and that imports.tf adopts. Turned on without the three
# steps, the apply fails, and so does every later infra apply until it is
# turned off again or the steps are done.
#
# THE CONTACT
#
# Google requires a contact address for an increase, and may write to it for
# more information before it decides. It must be a mailbox someone reads, a
# Google account and not a group, with quota update permission on this
# project (an owner has it). This repository is public, so the address lives
# in the secret tr-quota-contact-email and nowhere here. The value is
# sensitive to Terraform, so a plan in the public CI log shows it as hidden.
#
# The precondition below stops the plan, with a fixed message that never
# quotes the value, unless it is one plain address: letters, digits and
# _%+- in dot-separated parts, an apostrophe only between two of those (as
# in o'brien), at a host name, not a service account's (no mailbox) and not
# a googlegroups.com group. A prefix (user:, mailto:), a wrapping quote or
# bracket, or a list fails it. It reads only the shape: a well-formed
# address with a typo, a group on a company domain, or an account without
# the permission passes the plan, then fails at apply or sends Google's
# questions to the wrong mailbox. The owner checks the value before turning
# the switch on (infra/README.md).
#
# The plan prints the address only as hidden, but an API refusal at apply
# can quote it, and so can the plan of a preference already in state (the
# provider keeps the address there and does not mark it sensitive). So
# infra-apply.yml runs infra/tools/mask_quota_contact.py after init and
# before the plan: it masks, for the rest of the job's log, the secret
# version pinned below (while the switch is on) and the address in every
# preference in state (whatever the switch says).
#
# The version is pinned, not `latest`, so the mask and the plan read the
# same immutable value: a version added between the two cannot be sent
# unmasked. To change the address, add a version to the secret, then raise
# local.gateway_attestation_quota_contact_version to it in a pull request;
# its apply sends the new address. Disable the old version only after that
# apply: until then the plan still reads it.
#
# THE REGIONS
#
# The regions of the gateway groups (local.gateway_groups in gateway_lb.tf),
# written out here: only gateway_lb.tf may name the groups or their map, and
# gateway_autoscalers.tf only while it declares autoscalers and nothing else
# (tests/test_gateway_lb_terraform.py).
# tests/test_gateway_attestation_quotas_terraform.py reads the groups'
# regions from gateway_lb.tf and fails until a new group's region is here.
#
# GOOGLE DECIDES
#
# A preference is a request. Above a quota's default, Google may approve all
# of it, part of it or none, and may take time to decide; that happens
# outside Terraform, and the apply succeeds once the request is filed.
# `reconciling` is true while Google decides; then
# `quota_config[0].granted_value` is what was approved and
# `quota_config[0].state_detail` says why. Read them with
#
#   gcloud beta quotas preferences list --project=quill-cloud-proxy
#
# or `terraform state show` after a plan has refreshed them. The limit in
# force is Monitoring's serviceruntime.googleapis.com/quota/limit for the
# service confidentialcomputing.googleapis.com, one series per quota and
# region.
#
# Part of a request approved, or none of it: preferred_value stays 1200, and
# granted_value and reconciling are outputs, so a later plan shows no change
# and an apply sends nothing. Terraform never asks again by itself. The check
# at the end of this file warns on every plan while a decided request was
# approved below what it asked for. To ask again, change the value (or the
# justification, which Google reads) in a pull request: the apply sends the
# changed preference, and Google decides again.
#
# TAKING ONE AWAY, AND PUTTING ONE BACK
#
# The provider never deletes a preference: a planned deletion only forgets
# it, and infra-apply's plan guard refuses deletions anyway. Turning the
# switch off after the requests were filed plans eight such deletions, and
# is an operator's plan and apply, done before (or with) the pull request
# that turns it off: merged alone, its post-merge apply stops at the plan
# guard, and so does every later apply until the operator's apply is done.
# The job's log stays masked either way: the mask reads the addresses in
# state, whatever the switch says. The quotas Google approved stay.
#
# A preference Terraform has forgotten (that, or `terraform state rm`) still
# exists. Planned again, it is a creation the API refuses, because its id,
# and its quota and region, are taken. Adopt it instead, with an import block
# for each, whose id is
#
#   projects/quill-cloud-proxy/locations/global/quotaPreferences/gateway-<metric>-<region>
#
# The same holds for a preference filed by hand (the console, gcloud) for one
# of these quotas and regions before the switch is on: the API keeps one
# preference per quota and region, so the creation is refused. Look before
# turning it on (gcloud beta quotas preferences list, above); one that exists
# is imported under its own id, and this file's name for it set to match.
#
# To lower a quota, lower the value here. Without ignore_safety_checks (this
# file never sets it), the API refuses a decrease below current usage, or by
# more than its percentage limit.

locals {
  # The switch. False: nothing here is live. See TAKING ONE AWAY above before
  # setting it false.
  gateway_attestation_quotas_enabled = true

  gateway_attestation_regions = ["europe-west4", "us-central1", "us-east4", "us-west1"]

  # Each quota's metric (the quota_metric label of Monitoring's quota
  # series, after the service's name), which goes into the preference's id,
  # and the quota it raises. Keep SQL verbs out of this file as whole words,
  # comments included: tests/conformance/spanner_schema_source.py reviews
  # every .tf file here for them.
  gateway_attestation_quota_ids = {
    "create_challenge"          = "CreateChallengePerRegionPerProject"
    "verify_confidential_space" = "VerifyConfidentialSpacePerRegionPerProject"
  }

  # Requests a minute, per region, for each quota.
  gateway_attestation_quota_value = 1200

  # The version of tr-quota-contact-email the requests send, pinned so the
  # apply job's mask reads the same one (THE CONTACT, above).
  gateway_attestation_quota_contact_version = 1

  gateway_attestation_quotas = local.gateway_attestation_quotas_enabled ? merge([
    for metric, quota_id in local.gateway_attestation_quota_ids : {
      for region in local.gateway_attestation_regions :
      "${metric}-${region}" => { quota_id = quota_id, region = region }
    }
  ]...) : {}

  # Null while the switch is off: nothing reads it then.
  gateway_attestation_quota_contact = one(data.google_secret_manager_secret_version.gateway_attestation_quota_contact[*].secret_data)
}

data "google_secret_manager_secret_version" "gateway_attestation_quota_contact" {
  count = local.gateway_attestation_quotas_enabled ? 1 : 0

  project = local.gcp_project_id
  secret  = "tr-quota-contact-email"
  version = local.gateway_attestation_quota_contact_version
}

resource "google_cloud_quotas_quota_preference" "gateway_attestation" {
  for_each = local.gateway_attestation_quotas

  parent        = "projects/${local.gcp_project_id}"
  name          = "gateway-${each.key}"
  service       = "confidentialcomputing.googleapis.com"
  quota_id      = each.value.quota_id
  dimensions    = { region = each.value.region }
  contact_email = trimspace(local.gateway_attestation_quota_contact)
  justification = "Confidential Space gateways in ${each.value.region} call CreateChallenge and VerifyConfidentialSpace once for every attestation token they mint, for clients that verify them and for health probes. The regional autoscaler grows the group from 2 to 8 VMs, and more later, which would pass the default of 300 per minute."

  quota_config {
    preferred_value = local.gateway_attestation_quota_value
  }

  lifecycle {
    # Fixed message, never the value: the apply log is public.
    precondition {
      condition = (
        can(regex("^[A-Za-z0-9_%+-]+('[A-Za-z0-9_%+-]+)*(\\.[A-Za-z0-9_%+-]+('[A-Za-z0-9_%+-]+)*)*@([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\\.)+[A-Za-z]{2,}$", trimspace(local.gateway_attestation_quota_contact)))
        && !endswith(lower(trimspace(local.gateway_attestation_quota_contact)), "gserviceaccount.com")
        && !endswith(lower(trimspace(local.gateway_attestation_quota_contact)), "@googlegroups.com")
      )
      error_message = "The secret tr-quota-contact-email must hold one plain mailbox address, not a group's or a service account's (infra/gateway_attestation_quotas.tf, THE CONTACT)."
    }
  }
}

# A warning, never an error: a check block cannot fail the plan. A request
# Google is still deciding passes; a decided one passes only when what was
# approved is at least what was asked for, so a denial that leaves
# granted_value empty, or anything else unreadable, warns. try() turns an
# unreadable value into that false instead of an error. HCL's || evaluates
# both sides, so the reconciling test is a conditional, which reads the
# granted value only once Google has decided. Before the first apply the
# result is unknown, which a check reports as such. No preference (the switch
# off) passes.
check "gateway_attestation_quotas_approved_in_full" {
  assert {
    condition = alltrue([
      for preference in google_cloud_quotas_quota_preference.gateway_attestation :
      try(preference.reconciling == true, false) ? true : try(tonumber(preference.quota_config[0].granted_value) >= tonumber(preference.quota_config[0].preferred_value), false)
    ])
    error_message = "Google approved less attestation quota than infra/gateway_attestation_quotas.tf asks for in at least one region (see GOOGLE DECIDES there): gcloud beta quotas preferences list --project=quill-cloud-proxy shows which."
  }
}
