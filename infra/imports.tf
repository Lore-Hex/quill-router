# Every resource in this root predates Terraform. These declarative imports
# make the initial apply an adoption; they must not be removed before that
# state has been written successfully.

import {
  to = aws_iam_role.tr_router_github_deploy
  id = "tr-router-github-deploy"
}

import {
  to = aws_iam_role_policy_attachment.tr_router_github_deploy_power_user
  id = "tr-router-github-deploy/arn:aws:iam::aws:policy/PowerUserAccess"
}

import {
  to = aws_iam_role_policy.tr_eu_role_writes
  id = "tr-router-github-deploy:tr-eu-role-writes"
}

import {
  to = aws_cloudwatch_event_rule.tr_eu_synthetic_1min
  id = "tr-eu-synthetic-1min"
}

import {
  to = aws_cloudwatch_event_target.tr_eu_synthetic
  id = "tr-eu-synthetic-1min/synthetic"
}

import {
  to = aws_sqs_queue.tr_eu_synthetic_dlq
  id = "https://sqs.eu-west-3.amazonaws.com/330422590279/tr-eu-synthetic-dlq"
}

import {
  to = aws_sqs_queue_policy.tr_eu_synthetic_dlq
  id = "https://sqs.eu-west-3.amazonaws.com/330422590279/tr-eu-synthetic-dlq"
}

import {
  to = aws_iam_role_policy.tr_eu_synthetic_dlq_send
  id = "tr-eu-eventbridge-invoke-par:tr-eu-synthetic-dlq-send"
}

import {
  to = aws_sns_topic.tr_eu_synthetic_alarms
  id = "arn:aws:sns:eu-west-3:330422590279:tr-eu-synthetic-alarms"
}

import {
  to = aws_cloudwatch_metric_alarm.tr_eu_synthetic_failed_invocations
  id = "tr-eu-synthetic-failed-invocations"
}

import {
  to = aws_cloudwatch_metric_alarm.tr_eu_synthetic_dlq_messages_visible
  id = "tr-eu-synthetic-dlq-messages-visible"
}

import {
  to = google_iam_workload_identity_pool_provider.github
  id = "projects/quill-cloud-proxy/locations/global/workloadIdentityPools/github-actions/providers/github"
}

# --- CIS security alarms and their alert route (clickops -> Terraform, 2026-08-30) ---
# These predate this configuration. Values in aws_security_alarms.tf mirror the live
# settings exactly so `terraform plan` reports "No changes" after import.

import {
  to = aws_sns_topic.tr_security_alarms
  id = "arn:aws:sns:us-east-1:330422590279:tr-security-alarms"
}

import {
  to = aws_cloudwatch_metric_alarm.cis_root_account_usage
  id = "CIS-RootAccountUsage"
}

import {
  to = aws_cloudwatch_metric_alarm.cis_unauthorized_api_calls
  id = "CIS-UnauthorizedAPICalls"
}

# Log metric filter import ids are "<log-group-name>:<filter-name>".
import {
  to = aws_cloudwatch_log_metric_filter.root_account_usage
  id = "/aws/cloudtrail/quill:RootAccountUsage"
}

import {
  to = aws_cloudwatch_log_metric_filter.unauthorized_api_calls
  id = "/aws/cloudtrail/quill:UnauthorizedAPICalls"
}

# Created with the AWS CLI on 2026-11-16 for the enclave bundle signer; adopted so the
# release exception in aws_security_alarms.tf is reviewed code.
import {
  to = aws_cloudwatch_log_metric_filter.enclave_bundle_signer_use
  id = "/aws/cloudtrail/quill:quill-enclave-bundle-signer-use"
}

import {
  to = aws_cloudwatch_metric_alarm.enclave_bundle_signer_use
  id = "TR-EnclaveBundleSignerUse"
}

# Created outside Terraform on 2026-08-02 and 2026-08-20; adopted to pin their
# GitHub OIDC trust (infra/aws_github_oidc_roles.tf).
import {
  to = aws_iam_role.trustedrouter_github_route53_sync
  id = "trustedrouter-github-route53-sync"
}

import {
  to = aws_iam_role.trustedrouter_github_trust_publisher
  id = "trustedrouter-github-trust-publisher"
}

# Created by the operator on 2026-11-19 with version 1 (the observer's GitHub
# token); adopted without recreating it (infra/price_refresh_observer.tf).
import {
  to = google_secret_manager_secret.price_refresh_dispatch_token
  id = "projects/quill-cloud-proxy/secrets/trustedrouter-price-refresh-dispatch-token"
}

# Created by the operator with gcloud, with the first version of the private
# reader list, before the change that reads it merged; adopted without
# recreating it (infra/confidential_secret_readers.tf).
import {
  to = google_secret_manager_secret.confidential_secret_readers
  id = "projects/quill-cloud-proxy/secrets/tr-confidential-secret-readers"
}

# Created by the operator with gcloud and initial versions before the change
# that references them merged; adopted without recreating them
# (infra/deploy_address_secrets.tf).
import {
  to = google_secret_manager_secret.operator_identities
  id = "projects/quill-cloud-proxy/secrets/trustedrouter-operator-identities"
}

import {
  to = google_secret_manager_secret.retirement_notices_preview_email
  id = "projects/quill-cloud-proxy/secrets/trustedrouter-retirement-notices-preview-email"
}

import {
  to = google_secret_manager_secret.partner_inquiry_email
  id = "projects/quill-cloud-proxy/secrets/trustedrouter-partner-inquiry-email"
}

# Filed by hand on 2026-12-25, to see whether Google takes such a request, under
# the name that gateway_attestation_quotas.tf has for it. With that file's switch
# off there is nothing to import to, and a plan would fail.
import {
  for_each = local.gateway_attestation_quotas_enabled ? toset(["create_challenge-us-west1"]) : toset([])

  to = google_cloud_quotas_quota_preference.gateway_attestation[each.key]
  id = "projects/quill-cloud-proxy/locations/global/quotaPreferences/gateway-${each.key}"
}
