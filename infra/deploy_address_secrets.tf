# Operator and inbox addresses passed to Cloud Run at runtime:
#   - TR_OPERATOR_IDENTITIES               -> trustedrouter-operator-identities
#   - TR_RETIREMENT_NOTICES_PREVIEW_EMAIL  -> trustedrouter-retirement-notices-preview-email
#   - TR_PARTNER_INQUIRY_EMAIL             -> trustedrouter-partner-inquiry-email
#
# Keeping these values in Secret Manager and binding them by reference in
# scripts/deploy/rollout.sh, scripts/deploy/synthetic.sh and
# scripts/deploy/internal_surface.sh keeps the addresses out of this public
# repository and ensures no deploy step holds or prints a value.
#
# The operator creates each secret and adds version 1 by hand (with `printf '%s'`
# so no trailing newline is stored) before the change that references them
# merges. Later versions are added by hand when an address changes, so no value
# is in this file or in Terraform state. Only the containers are managed here.
#
#   printf '%s' 'ops@example.com' | gcloud secrets versions add \
#     trustedrouter-operator-identities --project=quill-cloud-proxy --data-file=-
#
# No IAM resource is declared here: the combined service and its synthetic jobs
# run as runtime accounts (scripts/deploy/_lib.sh: CONTROL_RUN_SERVICE_ACCOUNT
# and RUN_SERVICE_ACCOUNT) that already read every secret in the project and are
# allowed readers in infra/secret_reader_alert.tf. The internal surface's
# account (tr-internal) cannot read these secrets; that surface is not deployed
# today, and its first deploy needs roles/secretmanager.secretAccessor on
# trustedrouter-operator-identities for that account
# (scripts/deploy/internal_surface.sh checks for that binding and prints the
# command before deploying).
#
# Adopted by the imports in infra/imports.tf.
resource "google_secret_manager_secret" "operator_identities" {
  project   = local.gcp_project_id
  secret_id = "trustedrouter-operator-identities"

  # As created (automatic). Changing replication would replace the secret and
  # destroy its versions.
  replication {
    auto {}
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_secret_manager_secret" "retirement_notices_preview_email" {
  project   = local.gcp_project_id
  secret_id = "trustedrouter-retirement-notices-preview-email"

  # As created (automatic). Changing replication would replace the secret and
  # destroy its versions.
  replication {
    auto {}
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_secret_manager_secret" "partner_inquiry_email" {
  project   = local.gcp_project_id
  secret_id = "trustedrouter-partner-inquiry-email"

  # As created (automatic). Changing replication would replace the secret and
  # destroy its versions.
  replication {
    auto {}
  }

  lifecycle {
    prevent_destroy = true
  }
}
