"""Every vendor the control plane can send customers' data to is disclosed, or says why not.

/legal/subprocessors is built from SYSTEM_SUBPROCESSORS and the provider
catalog. Telnyx, Twilio and Veriff carried customers' data from August 2026
without being listed, because nothing tied an integration to the list. These
tests make each new vendor credential, each hard-coded vendor host in the
service layer, and each deploy that switches on an off-by-default vendor a
decision about disclosure.
"""

import re
from pathlib import Path

from trusted_router.config import Settings
from trusted_router.content.legal import SYSTEM_SUBPROCESSORS, subprocessor_packet

ROOT = Path(__file__).resolve().parents[1]
PUBLISHED = {row["name"] for row in SYSTEM_SUBPROCESSORS}

CREDENTIAL = re.compile(
    r"(_api_key|_api_keys|_secret|_secret_key|_secret_access_key|_access_key|_access_key_id"
    r"|_auth_token|_account_sid|_api_key_sid|_api_key_secret|_dsn|_token|_tokens|_password"
    r"|_client_secret|_webhook_secret|_hmac_key|_signing_key|_private_key|_key_id"
    r"|_credential|_credentials|_credentials_json)$"
)

# Credentials of vendors that process customers' data, by published entry.
LISTED = {
    "adyen_api_key": "Adyen",
    "adyen_hmac_key": "Adyen",
    "aws_access_key_id": "Amazon Web Services SES/SNS",
    "aws_secret_access_key": "Amazon Web Services SES/SNS",
    "paypal_client_secret": "PayPal",
    "sentry_dsn": "Sentry",
    "stripe_secret_key": "Stripe",
    "stripe_webhook_secret": "Stripe",
    "telnyx_api_key": "Telnyx",
    "turnstile_secret_key": "Cloudflare Turnstile",
    "twenty_api_key": "Twenty",
    "twilio_account_sid": "Twilio",
    "twilio_api_key_secret": "Twilio",
    "twilio_api_key_sid": "Twilio",
    "twilio_auth_token": "Twilio",
    "veriff_api_key": "Veriff",
    "veriff_shared_secret_key": "Veriff",
}

OURS = "TrustedRouter's own service or data store, on the listed clouds"
SIGN_IN = "A sign-in provider the person chooses; it sends TrustedRouter their identity"
OFF = "Off in production; list Routable before enabling it (see OFF_UNTIL_LISTED)"
NOT_A_SUBPROCESSOR = {
    "attribution_cookie_secret": OURS,
    "clickhouse_password": OURS,
    "federation_credit_inbound_token": OURS,
    "federation_credit_peer_token": OURS,
    "federation_home_token": OURS,
    "federation_peer_token": OURS,
    "federation_settlement_home_token": OURS,
    "federation_settlement_inbound_tokens": OURS,
    "gift_card_secret": OURS,
    "github_alias_credentials_json": SIGN_IN,
    "github_client_secret": SIGN_IN,
    "google_alias_credentials_json": SIGN_IN,
    "google_client_secret": SIGN_IN,
    "internal_gateway_token": OURS,
    "managed_key_funding_token": OURS,
    "observer_internal_token": OURS,
    "operational_analytics_clickhouse_password": OURS,
    "operational_analytics_clickhouse_write_password": OURS,
    "operator_token": OURS,
    "postgres_dsn": OURS,
    "provider_analytics_clickhouse_password": OURS,
    "routable_api_token": OFF,
    "routable_webhook_secret": OFF,
    "stage_d_probe_api_key": OURS,
    "synthetic_monitor_api_key": OURS,
}

# Vendor hosts written into the service layer, by published entry or reason.
HOSTS = {
    "api.telnyx.com": "Telnyx",
    "api.twenty.com": "Twenty",
    "api.twilio.com": "Twilio",
    "challenges.cloudflare.com": "Cloudflare Turnstile",
    "checkout-test.adyen.com": "Adyen",
    "checkout.stripe.com": "Stripe",
    "confidentialcomputing.googleapis.com": "Google Cloud Platform",
    "www.googleapis.com": "Google Cloud Platform",
    "github.com": "GitHub",
}
HOSTS_NOT_A_SUBPROCESSOR = {
    "trustedrouter.com": OURS,
    "nytokenexchange.com": OURS,
    # Broadcast: a workspace's own destination, with its own keys; disclosed as
    # customer-directed in subprocessor_packet().
    "us.i.posthog.com": "Customer-directed broadcast destination",
    # Retired; scripts/deploy/google_data_manager.sh keeps it off.
    "datamanager.googleapis.com": "Retired uploader, kept off (see OFF_UNTIL_LISTED)",
}

# Vendors whose integration exists but is off in production. A deploy script
# that switches one on must come with its published entry.
OFF_UNTIL_LISTED = {
    "TR_ROUTABLE_ENABLED": "Routable",
    "TR_TWENTY_ENTERPRISE_ENABLED": "Twenty",
    "TR_GOOGLE_DATA_MANAGER_ENABLED": "Google Ads Data Manager",
}


def test_every_credential_setting_is_classified() -> None:
    credentials = {name for name in Settings.model_fields if CREDENTIAL.search(name)}
    assert not LISTED.keys() & NOT_A_SUBPROCESSOR.keys()
    assert credentials == LISTED.keys() | NOT_A_SUBPROCESSOR.keys()


def test_every_listed_vendor_is_published() -> None:
    assert set(LISTED.values()) | set(HOSTS.values()) <= PUBLISHED


def test_every_vendor_host_in_the_service_layer_is_classified() -> None:
    found = set()
    for path in (ROOT / "src/trusted_router/services").glob("*.py"):
        found |= set(re.findall(r"https://([a-z0-9.-]+\.[a-z]{2,})", path.read_text()))
    assert not HOSTS.keys() & HOSTS_NOT_A_SUBPROCESSOR.keys()
    assert found == HOSTS.keys() | HOSTS_NOT_A_SUBPROCESSOR.keys()


def test_no_deploy_switches_on_an_unlisted_vendor() -> None:
    scripts = "\n".join(path.read_text() for path in (ROOT / "scripts/deploy").glob("*.sh"))
    for flag, vendor in OFF_UNTIL_LISTED.items():
        assert flag in scripts, flag
        switched_on = re.search(rf"{flag}=[\"']?(?:true|1|yes|y|on|t)\b", scripts, re.IGNORECASE)
        assert not switched_on or vendor in PUBLISHED, flag
        setting = flag.removeprefix("TR_").lower()
        assert Settings.model_fields[setting].default is False, setting


def test_the_new_entries_say_what_they_receive() -> None:
    rows = {row["name"]: row for row in SYSTEM_SUBPROCESSORS}
    assert "default voice carrier" in rows["Telnyx"]["purpose"]
    assert "default SMS carrier" in rows["Twilio"]["purpose"]
    for carrier in ("Telnyx", "Twilio"):
        access = rows[carrier]["data_access"]
        assert "submitted for verification" in access
        assert "prompts or outputs" in access
    assert "/v1/notify" in rows["Amazon Web Services SES/SNS"]["data_access"]
    assert "stay with Veriff" in rows["Veriff"]["data_access"]
    assert "callback URL" in rows["Veriff"]["data_access"]
    for received in ("email address", "which document", "reads its addresses and tags"):
        assert received in rows["Twenty"]["data_access"]
    assert "PostHog" in subprocessor_packet()["customer_directed_destinations"]
