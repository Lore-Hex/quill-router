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
# THE REGIONS
#
# The regions of the gateway groups (local.gateway_groups in gateway_lb.tf),
# written out here because only gateway_lb.tf may name the groups or their
# map (tests/test_gateway_lb_terraform.py).
# tests/test_gateway_attestation_quotas_terraform.py holds this list to the
# groups' regions: a group added in a new region fails it until the region is
# added here.
#
# WHAT THE APPLY NEEDS
#
# Before the first apply of this file, a project owner:
#
#   1. enables the Cloud Quotas API, which the applying identity cannot do:
#        gcloud services enable cloudquotas.googleapis.com \
#          --project=quill-cloud-proxy
#   2. grants the applying identity (tr-deploy) roles/cloudquotas.admin on
#      the project. Its roles/viewer reads quotas but cannot change them
#      (cloudquotas.quotas.update), and no reliability IAM script grants it.
#
# Without both, the apply fails on these resources after applying everything
# else.
#
# GOOGLE DECIDES
#
# A preference is a request. Above a quota's default, Google may approve all of
# it, part of it or none, and may take time to decide; that happens outside
# Terraform, and the apply succeeds once the request is filed.
# `reconciling` is true while Google decides; then `quota_config[0].granted_value`
# is what was granted and `quota_config[0].state_detail` says why. Read them
# with `terraform state show`, or:
#
#   gcloud beta quotas preferences list --project=quill-cloud-proxy
#
# The limit in force is also Monitoring's
# serviceruntime.googleapis.com/quota/limit for the service
# confidentialcomputing.googleapis.com, one series per quota and region.
#
# Google requires a contact address for an increase, and it may not be a
# group. It is the applying identity's own address, which holds the quota
# update permission the API requires of it.
#
# TAKING ONE AWAY
#
# The provider never deletes a preference: a planned deletion only forgets
# it, and infra-apply's plan guard refuses deletions anyway. To lower a quota,
# lower the value here; the API refuses a decrease below current usage.

locals {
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

  gateway_attestation_quotas = merge([
    for metric, quota_id in local.gateway_attestation_quota_ids : {
      for region in local.gateway_attestation_regions :
      "${metric}-${region}" => { quota_id = quota_id, region = region }
    }
  ]...)
}

resource "google_cloud_quotas_quota_preference" "gateway_attestation" {
  for_each = local.gateway_attestation_quotas

  parent        = "projects/${local.gcp_project_id}"
  name          = "gateway-${each.key}"
  service       = "confidentialcomputing.googleapis.com"
  quota_id      = each.value.quota_id
  dimensions    = { region = each.value.region }
  contact_email = "tr-deploy@${local.gcp_project_id}.iam.gserviceaccount.com"
  justification = "Confidential Space gateways in ${each.value.region} call CreateChallenge and VerifyConfidentialSpace once for every attestation token they mint, for clients that verify them and for health probes. The regional autoscaler grows the group from 2 to 8 VMs, and more later, which would pass the default of 300 per minute."

  quota_config {
    preferred_value = local.gateway_attestation_quota_value
  }
}
