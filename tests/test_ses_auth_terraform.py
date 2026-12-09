"""Account mail senders off the bare domain (infra/ses_auth.tf).

auth.trustedrouter.com (verification codes, address-in-use notices) and
account.trustedrouter.com (the rest of the default profile's mail) are built
the way ses_notices.tf builds notices.trustedrouter.com. The auth identity and
configuration set existed before the file and must be adopted by import, never
recreated: the apply workflow refuses a plan that deletes or replaces.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TF = (ROOT / "infra/ses_auth.tf").read_text()
NOTICES = (ROOT / "infra/ses_notices.tf").read_text()

SENDERS = {
    "auth": ("auth.trustedrouter.com", "mail.auth.trustedrouter.com", "trustedrouter-auth", "auth"),
    "account": ("account.trustedrouter.com", "mail.account.trustedrouter.com", "trustedrouter-account", "default"),
}


def _code(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _resource(text: str, kind: str, name: str) -> str:
    match = re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}$', _code(text), re.M | re.S)
    assert match, f"{kind}.{name} not found"
    return match.group(1)


def _settings(body: str) -> list[str]:
    """The block's lines without its name, iteration, provider or references."""
    skip = ("for_each", "provider", "configuration_set_name", "default_dimension_value")
    return [line.strip() for line in body.splitlines() if line.strip() and not line.strip().startswith(skip)]


def test_both_senders_are_declared_with_their_own_configuration_set() -> None:
    declared = {
        name: (fields["domain"], fields["mail_from"], fields["configuration"], fields["sender_profile"])
        for name, block in re.findall(r"^    (\w+) = \{\n(.*?)^    \}$", _code(TF), re.M | re.S)
        for fields in [dict(re.findall(r'^\s+(\w+)\s*=\s*"([^"]+)"$', block, re.M))]
    }
    assert declared == SENDERS
    identity = _resource(TF, "aws_sesv2_email_identity", "account_sender")
    assert "configuration_set_name = aws_sesv2_configuration_set.account_sender[each.key].configuration_set_name" in identity


def test_the_hand_made_auth_objects_are_imported_and_nothing_else() -> None:
    imports = re.findall(r'^import \{\n  to = (\S+)\n  id = "([^"]+)"\n\}$', TF, re.M)
    assert imports == [
        ('aws_sesv2_configuration_set.account_sender["auth"]', "trustedrouter-auth"),
        ('aws_sesv2_configuration_set_event_destination.account_sender_feedback_sns["auth"]', "trustedrouter-auth|ses-feedback-sns"),
        ('aws_sesv2_email_identity.account_sender["auth"]', "auth.trustedrouter.com"),
    ]
    assert TF.count("import {") == len(imports)


def test_mail_from_is_written_after_its_records_so_the_failed_check_restarts() -> None:
    # SES stopped checking the auth identity's MAIL FROM in August. Writing the
    # setting again restarts the check; it must happen once SES can find the
    # records, so the resource is created (not imported) and waits for them.
    mail_from = _resource(TF, "aws_sesv2_email_identity_mail_from_attributes", "account_sender")
    assert 'behavior_on_mx_failure = "REJECT_MESSAGE"' in mail_from
    depends = re.search(r"depends_on = \[(.*?)\]", mail_from, re.S)
    assert depends
    assert sorted(re.findall(r"google_dns_record_set\.\w+", depends.group(1))) == [
        "google_dns_record_set.account_sender_mail_from_mx",
        "google_dns_record_set.account_sender_mail_from_spf",
    ]


def test_configuration_sets_and_records_match_the_notices_sender() -> None:
    pairs = [
        ("aws_sesv2_configuration_set", "notices", "account_sender"),
        ("aws_sesv2_configuration_set_event_destination", "notices_feedback_sns", "account_sender_feedback_sns"),
        ("aws_sesv2_configuration_set_event_destination", "notices_reputation", "account_sender_reputation"),
    ]
    for kind, notices, ours in pairs:
        assert _settings(_resource(TF, kind, ours)) == _settings(_resource(NOTICES, kind, notices)), kind
    reputation = _resource(TF, "aws_sesv2_configuration_set_event_destination", "account_sender_reputation")
    assert "default_dimension_value = each.value.sender_profile" in reputation
    for record in ("dmarc", "mail_from_mx", "mail_from_spf"):
        ours = _resource(TF, "google_dns_record_set", f"account_sender_{record}")
        theirs = _resource(NOTICES, "google_dns_record_set", f"notices_{record}")
        assert re.findall(r"^\s+(?:type|ttl|rrdatas)\s*=.*$", ours, re.M) == re.findall(
            r"^\s+(?:type|ttl|rrdatas)\s*=.*$", theirs, re.M
        ), record
    assert 'ses_account_senders_dns_zone = "trustedrouter-com"' in TF
    assert 'notices_dns_zone       = "trustedrouter-com"' in NOTICES


def _field(body: str, name: str) -> str:
    values = re.findall(rf"^\s+{name}\s*=\s*(.+)$", body, re.M)
    assert len(values) == 1, name
    return values[0]


def _render(expression: str, sender: str, index: int | None = None) -> str:
    """Evaluate a record's name or target for one instance.

    Knows only the interpolations these records may use; any other one fails.
    A DKIM token renders as "<sender>-token<N>", N being the token it names.
    """
    domain, mail_from, _, _ = SENDERS[sender]
    fields = {"domain": domain, "mail_from": mail_from}

    def substitute(match: re.Match[str]) -> str:
        inner = match.group(1)
        own = re.fullmatch(r"(?:each\.value|local\.ses_account_senders\[each\.value\.sender\])\.(domain|mail_from)", inner)
        if own:
            return fields[own.group(1)]
        token = re.fullmatch(
            r"aws_sesv2_email_identity\.account_sender\[each\.value\.sender\]"
            r"\.dkim_signing_attributes\[0\]\.tokens\[(each\.value\.index|\d+)\]",
            inner,
        )
        if token:
            number = index if token.group(1) == "each.value.index" else int(token.group(1))
            return f"{sender}-token{number}"
        raise AssertionError(f"unexpected interpolation: {inner}")

    return re.sub(r"\$\{([^}]*)\}", substitute, expression)


def _string(value: str) -> str:
    assert value.startswith('"') and value.endswith('"'), value
    return value[1:-1]


def test_every_record_is_named_for_its_own_sender() -> None:
    for record, expected in (
        ("mail_from_mx", lambda domain, mail_from: f"{mail_from}."),
        ("mail_from_spf", lambda domain, mail_from: f"{mail_from}."),
        ("dmarc", lambda domain, mail_from: f"_dmarc.{domain}."),
    ):
        body = _resource(TF, "google_dns_record_set", f"account_sender_{record}")
        assert _field(body, "for_each") == "local.ses_account_senders", record
        for sender, (domain, mail_from, _, _) in SENDERS.items():
            assert _render(_string(_field(body, "name")), sender) == expected(domain, mail_from), (record, sender)


def test_each_dkim_record_publishes_its_own_token() -> None:
    # One record per sender and token index 0, 1 and 2, each named
    # <token N>._domainkey.<domain> and pointing at <token N>.dkim.amazonses.com.
    assert re.search(
        r"ses_account_senders_dkim = \{\n"
        r"\s+for pair in setproduct\(keys\(local\.ses_account_senders\), \[0, 1, 2\]\) :\n"
        r'\s+"\$\{pair\[0\]\}-\$\{pair\[1\]\}" => \{ sender = pair\[0\], index = pair\[1\] \}\n',
        TF,
    )
    body = _resource(TF, "google_dns_record_set", "account_sender_dkim")
    assert _field(body, "for_each") == "local.ses_account_senders_dkim"
    rrdatas = re.fullmatch(r'\["([^"]+)"\]', _field(body, "rrdatas"))
    assert rrdatas
    for sender, (domain, _, _, _) in SENDERS.items():
        for index in (0, 1, 2):
            token = f"{sender}-token{index}"
            assert _render(_string(_field(body, "name")), sender, index) == f"{token}._domainkey.{domain}."
            assert _render(rrdatas.group(1), sender, index) == f"{token}.dkim.amazonses.com."


def test_dkim_records_match_the_notices_dkim_records() -> None:
    ours = _resource(TF, "google_dns_record_set", "account_sender_dkim")
    theirs = _resource(NOTICES, "google_dns_record_set", "notices_dkim")
    for name in ("type", "ttl"):
        assert _field(ours, name) == _field(theirs, name), name
    assert _field(ours, "type") == '"CNAME"'
    # The target zone is hard-coded, as it is for notices: it must be the
    # SigningHostedZone SES reports for the identity (dkim.amazonses.com).
    target = r"\.dkim\.amazonses\.com\.\"\]$"
    assert re.search(target, _field(ours, "rrdatas"))
    assert re.search(target, _field(theirs, "rrdatas"))
    assert re.sub(r"\$\{[^}]*\}", "TOKEN", _field(ours, "rrdatas")) == re.sub(
        r"\$\{[^}]*\}", "TOKEN", _field(theirs, "rrdatas")
    )
    assert re.sub(r"\$\{[^}]*\}", "X", _field(ours, "name")) == re.sub(r"\$\{[^}]*\}", "X", _field(theirs, "name"))
