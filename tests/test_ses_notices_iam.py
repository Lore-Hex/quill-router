"""The dedicated senders must be deployable without broad SES access."""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_notices_sender_is_exactly_scoped_and_matches_rollout() -> None:
    policy = json.loads((ROOT / "scripts/ops/policies/ses-notices-sender.json").read_text())
    assert policy["Version"] == "2012-10-17"
    assert policy["Statement"] == [{
        "Sid": "SendProductNotices",
        "Effect": "Allow",
        "Action": "ses:SendEmail",
        "Resource": [
            "arn:aws:ses:us-east-1:330422590279:identity/notices.trustedrouter.com",
            "arn:aws:ses:us-east-1:330422590279:configuration-set/trustedrouter-notices",
        ],
        "Condition": {"StringEquals": {
            "ses:FromAddress": "notices@notices.trustedrouter.com",
        }},
    }]
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()
    assert "TR_SES_NOTICES_FROM_EMAIL=notices@notices.trustedrouter.com" in rollout
    assert "TR_SES_NOTICES_CONFIGURATION_SET=trustedrouter-notices" in rollout


def test_notices_sender_runbook_preserves_the_existing_policies() -> None:
    source = (ROOT / "docs/runbooks/ses-notices.md").read_text()
    assert "--policy-name TrustedRouterSesNoticesSendOnly" in source
    assert "--user-name trustedrouter-ses-sender" in source
    assert "file://scripts/ops/policies/ses-notices-sender.json" in source
    assert "Do not replace `TrustedRouterSesSendOnly`" in source


@pytest.mark.parametrize(
    ("policy_file", "sid", "domain", "configuration_set", "address", "env_prefix"),
    [
        ("ses-auth-sender.json", "SendVerificationEmail", "auth.trustedrouter.com",
         "trustedrouter-auth", "verify@auth.trustedrouter.com", "TR_SES_AUTH"),
        ("ses-account-sender.json", "SendAccountEmail", "account.trustedrouter.com",
         "trustedrouter-account", "hello@account.trustedrouter.com", "TR_SES"),
    ],
)
def test_subdomain_senders_are_exactly_scoped_and_match_rollout(
    policy_file: str, sid: str, domain: str, configuration_set: str, address: str, env_prefix: str
) -> None:
    # Without its policy the send-only user cannot send from the identity,
    # however verified it is (the notices sender failed that way in October).
    policy = json.loads((ROOT / "scripts/ops/policies" / policy_file).read_text())
    assert policy == {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": sid,
            "Effect": "Allow",
            "Action": "ses:SendEmail",
            "Resource": [
                f"arn:aws:ses:us-east-1:330422590279:identity/{domain}",
                f"arn:aws:ses:us-east-1:330422590279:configuration-set/{configuration_set}",
            ],
            "Condition": {"StringEquals": {"ses:FromAddress": address}},
        }],
    }
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()
    assert f'"{env_prefix}_FROM_EMAIL={address}"' in rollout
    assert f'"{env_prefix}_CONFIGURATION_SET={configuration_set}"' in rollout
    runbook = (ROOT / "docs/runbooks/ses-notices.md").read_text()
    assert f"file://scripts/ops/policies/{policy_file}" in runbook
