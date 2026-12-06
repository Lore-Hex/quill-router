# Data-read audit records for Cloud KMS.
#
# Using a key (Decrypt, Encrypt) is a DATA_READ operation, and the project
# recorded ADMIN_READ only, so a key's use left no record of who made it.
# These keys open the gateways' sealed state, so a use by a stolen credential
# must name its caller, the key and the calling address, as a secret's read
# does (infra/secret_manager_audit.tf).
#
# No account is exempt, the gateways included: a stolen workload token is
# exactly the caller these records exist to name. Key uses are few, on the
# order of 0.1 GB of records a day.
#
# infra-apply runs as tr-deploy, which cannot write the project IAM policy, so
# an operator creates this resource with a targeted apply
# (terraform apply -target=google_project_iam_audit_config.kms_data_read)
# before the change merges; infra-apply then plans no change. The resource is
# authoritative for this one service only: the allServices ADMIN_READ config
# and any other service's config are not touched.
#
# A test that turns this on and off around a run must leave it on. The daily
# baseline check (scripts/deploy/gcp_security_baseline_check.sh) reports it as
# drift while it is off.

resource "google_project_iam_audit_config" "kms_data_read" {
  project = local.gcp_project_id
  service = "cloudkms.googleapis.com"

  audit_log_config {
    log_type = "DATA_READ"
  }
}
