"""Isolated SES stream for the TrustedRouter onboarding experiment."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import boto3
from botocore.config import Config
from bs4 import BeautifulSoup, Comment

BASE = Path(__file__).resolve().parent
DOMAIN = "welcome.trustedrouter.com"
FROM = f"Joseph Perla <joseph@{DOMAIN}>"
REPLY = "replies@trustedrouter.com"
# Staff previews are opt-in and never use a customer address as a fallback.
TEST_TO = os.environ.get("WELCOME_PREVIEW_TO", "").strip().lower()
if TEST_TO and not re.fullmatch(r"[a-z0-9][a-z0-9._+-]*@nytex\.com", TEST_TO):
    raise ValueError("WELCOME_PREVIEW_TO must be one internal address")
CONFIG = "trustedrouter-welcome"
LIST = "trustedrouter-marketing"
EXPERIMENT = "welcome-v1"
# SES answers about one call of a kind a second and refuses what is over that. The
# client makes one attempt for each call (connect), so a refused one has done
# nothing, and is asked again, a send too. Any other failure may have come after
# SES did as asked: that is never asked again.
RETRY_REFUSED = (1, 2, 4)
UNSUB = "{{amazonSESUnsubscribeUrl}}"
POSTAL = "Lore Hex Corp, 1111 Brickell Ave, FL 10, Miami, FL 33131"
FILES = {
    1: ("email-1-welcome.html", "Welcome to TrustedRouter", 2),
    2: ("email-2-the-question.html", "What are you using TrustedRouter for?", 0),
    3: ("email-3-where-your-prompts-go.html", "Where your prompts go", 1),
    4: ("email-4-after-first-purchase.html", "Thanks for adding credit", 1),
}


class NotSent(RuntimeError):
    """SES refused the email every time it was asked: none has gone out."""


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def campaign(step, test):
    return f"{EXPERIMENT}-{'test' if test else 'treatment'}-{step}"


def render(source, step, *, test):
    """No remote content, unreviewed links or template directives in outgoing mail."""
    _, subject, link_count = FILES[step]
    doc = BeautifulSoup(source, "html.parser")
    for comment in doc.find_all(string=lambda t: isinstance(t, Comment)):
        comment.extract()
    require(doc.title and doc.title.get_text(strip=True) == subject, "subject mismatch")
    for tag in doc.find_all():
        require(
            tag.name
            in {
                "html",
                "head",
                "meta",
                "title",
                "style",
                "body",
                "table",
                "tbody",
                "tr",
                "td",
                "p",
                "a",
                "strong",
                "b",
                "em",
                "i",
                "br",
                "span",
                "div",
                "code",
                "pre",
                "ol",
                "ul",
                "li",
                "hr",
            },
            "unreviewed markup",
        )
        require(
            not any(
                k.startswith("on")
                or k in ("src", "srcset", "background", "http-equiv", "action")
                or (k == "href" and tag.name != "a")
                for k in tag.attrs
            ),
            "unsafe attribute",
        )
    require(
        not any(t in str(doc).lower() for t in ("url(", "@import", "javascript:", "data:", "{{")),
        "unreviewed resource or directive",
    )
    links = doc.find_all("a")
    require(
        len(links) == link_count + 1 and links[-1].get("href") == "{unsubscribe_url}",
        "footer/links",
    )
    require(str(doc).count("{postal_address}") == 1, "missing postal address")
    cid = campaign(step, test)
    for index, link in enumerate(links[:-1], 1):
        url = urlsplit(link["href"])
        require(
            url.scheme == "https"
            and url.netloc in {"trustedrouter.com", "youtu.be", "www.youtube.com"}
            and not link.has_attr("ses:no-track"),
            "unapproved destination",
        )
        params = [
            (k, v)
            for k, v in parse_qsl(url.query, keep_blank_values=True)
            if not k.lower().startswith("utm_")
        ]
        params.extend(
            [
                ("utm_source", "trustedrouter"),
                ("utm_medium", "email"),
                ("utm_campaign", cid),
                ("utm_content", f"link-{index}"),
            ]
        )
        link["href"] = urlunsplit(url._replace(query=urlencode(params)))
    opt = links[-1]
    opt["ses:no-track"] = ""
    opt["href"] = UNSUB
    opt.string = "Unsubscribe from all TrustedRouter marketing emails"
    opt.insert_before("We measure email opens and link clicks. ")
    html = str(doc).replace("{postal_address}", POSTAL)
    for link in links:
        link.replace_with(link.get_text(" ", strip=True) + " <" + link["href"] + ">")
    plain = "\n\n".join(
        paragraph.get_text(" ", strip=True) for paragraph in doc.body.find_all(["p", "pre", "li"])
    )
    plain = plain.replace("{postal_address}", POSTAL)
    for body in (html, plain):
        require(
            body.count(UNSUB) == 1
            and POSTAL in body
            and "{unsubscribe_url}" not in body
            and "{first_name}" not in body
            and "PHIL:" not in body,
            "unresolved footer",
        )
    tags = {
        "acquisition_source": "ses",
        "acquisition_medium": "email",
        "acquisition_campaign": cid,
        "sender_profile": "welcome",
        "mail_class": "marketing",
        "step": str(step),
        "phase": "test" if test else "treatment",
    }
    return {
        "FromEmailAddress": FROM,
        "ReplyToAddresses": [REPLY],
        "ConfigurationSetName": CONFIG,
        "ListManagementOptions": {"ContactListName": LIST},
        "EmailTags": [{"Name": k, "Value": v} for k, v in tags.items()],
        "Content": {
            "Simple": {
                "Subject": {"Charset": "UTF-8", "Data": ("[TEST] " if test else "") + subject},
                "Body": {
                    "Html": {"Charset": "UTF-8", "Data": html},
                    "Text": {"Charset": "UTF-8", "Data": plain},
                },
            }
        },
    }


def messages(test):
    return {
        n: render((BASE / "templates" / filename).read_text(), n, test=test)
        for n, (filename, _, _) in FILES.items()
    }


def connect(aws=None):
    aws = aws or boto3.Session(region_name="us-east-1")
    require(
        aws.client("sts").get_caller_identity()["Account"] == "330422590279", "wrong AWS account"
    )
    # No blind retries on a timeout after the server may have received a send.
    return aws.client(
        "sesv2",
        config=Config(retries={"total_max_attempts": 1}, connect_timeout=5, read_timeout=12),
    )


def preflight(ses):
    account = ses.get_account()
    require(
        account["SendingEnabled"]
        and account["ProductionAccessEnabled"]
        and account["EnforcementStatus"] == "HEALTHY",
        "SES health hold",
    )
    require(account["VdmAttributes"]["VdmEnabled"] == "ENABLED", "VDM not enabled")
    identity = ses.get_email_identity(EmailIdentity=DOMAIN)
    mail = identity["MailFromAttributes"]
    require(
        identity["ConfigurationSetName"] == CONFIG
        and identity["VerifiedForSendingStatus"]
        and identity["DkimAttributes"]["Status"] == "SUCCESS"
        and identity["DkimAttributes"]["SigningEnabled"]
        and mail["MailFromDomain"] == "mail." + DOMAIN
        and mail["MailFromDomainStatus"] == "SUCCESS"
        and mail["BehaviorOnMxFailure"] == "REJECT_MESSAGE",
        "identity or authentication drift",
    )
    cfg = ses.get_configuration_set(ConfigurationSetName=CONFIG)
    require(not cfg["SendingOptions"]["SendingEnabled"], "unexpected open sending window")
    require(
        cfg["DeliveryOptions"]["TlsPolicy"] == "REQUIRE"
        and cfg["VdmOptions"]["DashboardOptions"]["EngagementMetrics"] == "ENABLED"
        and set(cfg["SuppressionOptions"]["SuppressedReasons"]) == {"BOUNCE", "COMPLAINT"},
        "unsafe configuration",
    )
    destinations = ses.get_configuration_set_event_destinations(ConfigurationSetName=CONFIG)[
        "EventDestinations"
    ]
    require(
        any(
            d["Enabled"]
            and {
                "SEND",
                "DELIVERY",
                "OPEN",
                "CLICK",
                "SUBSCRIPTION",
                "BOUNCE",
                "COMPLAINT",
                "REJECT",
            }
            <= set(d["MatchingEventTypes"])
            and any(
                dim["DimensionName"] == "acquisition_campaign"
                for dim in d.get("CloudWatchDestination", {}).get("DimensionConfigurations", [])
            )
            for d in destinations
        ),
        "campaign metrics unavailable",
    )
    require(
        any(
            d["Enabled"]
            and d.get("SnsDestination", {}).get("TopicArn")
            == "arn:aws:sns:us-east-1:330422590279:ses-feedback"
            and {"BOUNCE", "COMPLAINT"} <= set(d["MatchingEventTypes"])
            for d in destinations
        ),
        "feedback unavailable",
    )
    ses.get_contact_list(ContactListName=LIST)


def ask(ses, call, **what):
    for backoff in RETRY_REFUSED:
        try:
            return call(**what)
        except ses.exceptions.TooManyRequestsException:
            time.sleep(backoff)
    return call(**what)


def eligible(ses, address, *, allow_new=False):
    try:
        ask(ses, ses.get_suppressed_destination, EmailAddress=address)
        return False
    except ses.exceptions.NotFoundException:
        pass
    try:
        entry = ask(ses, ses.get_contact, ContactListName=LIST, EmailAddress=address)
    except ses.exceptions.NotFoundException:
        return allow_new
    return not entry.get("UnsubscribeAll") and not any(
        item["SubscriptionStatus"] == "OPT_OUT" for item in entry.get("TopicPreferences") or []
    )


def deliver(ses, address, message):
    require(
        message["FromEmailAddress"] == FROM
        and message["ConfigurationSetName"] == CONFIG
        and message["ReplyToAddresses"] == [REPLY]
        and message["ListManagementOptions"] == {"ContactListName": LIST},
        "sender/list mismatch",
    )
    # The sender is normally paused. Only one worker may hold the lock.
    switch = ses.put_configuration_set_sending_options
    try:
        try:
            ask(ses, switch, ConfigurationSetName=CONFIG, SendingEnabled=True)
            return ask(ses, ses.send_email, Destination={"ToAddresses": [address]}, **message)[
                "MessageId"
            ]
        except ses.exceptions.TooManyRequestsException:
            raise NotSent("SES refused the email") from None
    finally:
        # A refusal here says nothing of the email, which may be out: it is no NotSent.
        ask(ses, switch, ConfigurationSetName=CONFIG, SendingEnabled=False)
        require(
            not ask(ses, ses.get_configuration_set, ConfigurationSetName=CONFIG)["SendingOptions"][
                "SendingEnabled"
            ],
            "CRITICAL: check welcome sender pause",
        )
