# The gift issuer must be able to reproduce an outstanding code. Keep all
# versions out of state, pin the version in the control release, and guard
# against accidental removal of the keyring during infrastructure changes.
resource "google_secret_manager_secret" "gift_card_keyring" {
  project   = local.gcp_project_id
  secret_id = "trustedrouter-gift-card-keyring"

  replication {
    auto {}
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_secret_manager_secret_iam_binding" "gift_card_keyring_reader" {
  project   = local.gcp_project_id
  secret_id = google_secret_manager_secret.gift_card_keyring.secret_id
  role      = "roles/secretmanager.secretAccessor"
  members   = ["serviceAccount:trusted-router-control-run@${local.gcp_project_id}.iam.gserviceaccount.com"]
}
