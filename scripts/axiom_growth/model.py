"""Pure, replay-safe growth projections shared by the scheduled exporter."""
from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import json
import re
from collections import defaultdict
from collections.abc import Mapping
from uuid import UUID


def domain(value: object) -> str:
    """Accept a DNS hostname only, never a URL, email, port, or IP address."""
    if not isinstance(value, str) or not value or len(value) > 253:
        return ""
    try:
        host = value.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return ""
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
           for part in host.split(".")):
        return ""
    if "." not in host or host.endswith((".local", ".internal", ".localhost", ".invalid", ".test")):
        return ""
    try:
        ipaddress.ip_address(host)
        return ""
    except ValueError:
        return host


DATASET = "trustedrouter-marketing"
SOURCE_DATASET = "trusted-router-logs"
EDGE_REGION = "eu-central-1.aws.edge.axiom.co"
ACQUISITION_SERVICE_FILTER = (
    '(resource.labels.service_name="trusted-router-public" OR '
    'resource.labels.service_name="trusted-router-control" OR '
    'resource.labels.service_name="trusted-router")'
)
BROWSER_EVENTS = frozenset(
    f"acquisition.{name}" for name in (
        "models.search_used", "models.search_zero_results", "models.popular_pick_clicked",
        "models.filter_changed", "models.sort_changed", "models.model_clicked",
        "models.provider_clicked", "models.comparison_expanded",
        "landing_viewed", "landing_engaged", "sign_in_opened",
        "signin_mode_switched", "signup_mode_switched", "page.clicked",
        "onboarding_call_started", "onboarding_call_succeeded", "onboarding_call_failed",
        "experiment_exposed",
        "social_rewards_exposed", "social_reward_clicked",
        "console_api_keys_viewed", "social_rewards_invitation_viewed", "social_rewards_opened",
        "home.catalog_filter", "home.alias_copied", "home.migration_tab",
        "home.base_url_copied", "home.hero_agent_prompt_copied", "home.agent_prompt_copied",
        "home.code_copied", "home.faq_opened", "home.catalog_row_clicked",
        "home.token_exchange_clicked", "home.newest_model_opened", "home.newest_models_scrolled",
        "exchange.landing_viewed", "exchange.landing_engaged",
        "nyte.cta_clicked", "nyte.video_played", "nyte.form_submitted", "nyte.outbound_clicked",
        "nyte.resale_listed", "nyte.resale_withdrawn",
        "nyte.reserve_checkout_started", "nyte.reserve_checkout_succeeded",
        "nyte.buy_step_1_viewed", "nyte.buy_step_2_viewed", "nyte.buy_step_3_viewed", "nyte.buy_step_4_viewed", "nyte.buy_completed",
        "home.cta_clicked.hero", "home.cta_clicked.migration", "home.cta_clicked.closing",
        # Server-confirmed exchange downloads use the same Cloud Logging source.
        # Never accept these as browser-submitted conversion claims.
        "enterprise_brief_delivered", "enterprise_security_pack_delivered",
        # The Stripe webhook's record of a paid /buy reservation: the money truth for the exchange funnel.
        "reserved_tokens_recorded",
    )
)
CONVERSION_EVENTS = frozenset(
    f"acquisition.{name}" for name in (
        "signup_completed", "api_key_created", "first_successful_api_call",
        "free_credit_exhausted", "checkout_started", "payment_method_saved",
        "credit_purchase_completed", "retained_api_usage_7d",
        "social_reward_claimed",
    )
)
DIMENSIONS = (
    "utm_source", "utm_medium", "utm_campaign", "creative_id",
    "experiment_id", "experiment_cell_id", "landing_path",
)
ATTEMPT_FIELDS = ("attempt_id", "flow", "http_status", "elapsed_ms", "failure_reason", "finish_reason")
IDENTITY_FIELDS = ("account_fingerprint", "workspace_fingerprint", "marketing_workspace_fingerprint")
FIRST_FIELDS = ("first_utm_source", "first_utm_medium", "first_utm_campaign", "first_creative_id",
                "first_experiment_id", "first_experiment_cell_id", "first_landing_path")
EVIDENCE_FIELDS = ("customer_domain", "customer_domain_verified", "customer_domain_basis",
                   "domain_observed_at", "first_referrer_domain", "first_purchase_at",
                   "identity_link_status", "payment_method", "first_touch_basis")
CLICK_FIELDS = ("click_section", "click_kind", "click_element", "destination_path")
CLICK_SECTIONS = frozenset({"site_menu", "header", "body", "footer"})
CLICK_KINDS = frozenset({"sign_in", "sign_in_returning", "link", "outside_link", "same_page", "copy", "expand", "button"})
CLICK_ELEMENTS = frozenset({"hero", "quickstart", "closing", "provider_sort", "provider_details", "code_tab", "model_bar"})
CATALOG_FIELDS = ("catalog_model_id", "catalog_provider_id", "catalog_pick", "catalog_filter", "catalog_sort")
FIELDS = (*CATALOG_FIELDS, *CLICK_FIELDS, "event", "anonymous_fingerprint", "amount_microdollars", "referer_host", "signup_path", "site_domain", "requester_domain", "website_client_ip",
          "market", "exchange_market", "exchange_visitor_fingerprint", "page_path", "cta", "position", "form", "destination_host", "unit", "underlying_kind", "grade", "device_category", "reward_placement", "reward_action", "observation_id",
          *DIMENSIONS, *ATTEMPT_FIELDS, *IDENTITY_FIELDS, *FIRST_FIELDS, *EVIDENCE_FIELDS)
MAX_ROWS = 20_000
PAGE_SIZE = 1000
LABEL_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_. /:-]{0,119}\Z")
SECRET_RE = re.compile(
    r"(?i)(?:sk[-_]|xaat-|xapt-|bearer|password|secret|token|authorization|"
    r"\b\d{1,3}(?:\.\d{1,3}){3}\b|https?://)"
)
# The Token Exchange sites. The worker image carries only this module, so the list lives here;
# tests pin it to src/trusted_router/data/token_exchange_markets.json and sites/token-exchange/markets.json.
EXCHANGE_MARKETS_BY_DOMAIN = {
    "thetokenexchange.com": "global", "nytokenexchange.com": "new-york",
    "nytex.com": "new-york",
    "chicagotokenexchange.com": "chicago", "sftokenexchange.com": "san-francisco",
    "texastokenexchange.com": "texas", "usatokenexchange.com": "united-states",
    "eutokenexchange.com": "europe", "londontoken.exchange": "london",
    "dubaitokenexchange.com": "dubai", "riyadhtokenexchange.com": "riyadh",
    "hktokenexchange.com": "hong-kong", "shanghaitokenexchange.com": "shanghai",
    "tokyotokenexchange.com": "tokyo",
}
EXCHANGE_DOMAINS = frozenset(EXCHANGE_MARKETS_BY_DOMAIN)
EXCHANGE_MARKETS = frozenset(EXCHANGE_MARKETS_BY_DOMAIN.values())
_EXCHANGE_LABELS = EXCHANGE_DOMAINS | frozenset("www." + d for d in EXCHANGE_DOMAINS)
# Our public campaign and product names contain "token"; strip them before the secret test.
_PUBLIC_TOKEN_PHRASES = re.compile(r"token-?exchange")
# Exchange pages are static files we publish: one short slug per page is the whole vocabulary.
EXCHANGE_PATH_RE = re.compile(r"/(?:[a-z0-9][a-z0-9-]{0,39})?\Z")
EXCHANGE_SERVER_EVENTS = frozenset((
    "acquisition.enterprise_brief_delivered", "acquisition.enterprise_security_pack_delivered",
    "acquisition.reserved_tokens_recorded",
))


def timestamp(value: object) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        # Axiom CLI emits integer nanoseconds; never use float for these IDs.
        seconds, nanos = divmod(value, 1_000_000_000)
        if not 946684800 <= seconds <= 4102444800:
            raise ValueError("Event timestamp outside supported range")
        date = dt.datetime.fromtimestamp(seconds, dt.UTC)
        return date.strftime("%Y-%m-%dT%H:%M:%S") + f".{nanos:09d}Z"
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("Missing or invalid event timestamp")
    try:
        date = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Invalid event timestamp") from None
    if date.tzinfo is None:
        raise ValueError("Event timestamp requires a timezone")
    return date.astimezone(dt.UTC).isoformat()


def safe_label(value: object) -> str:
    if not isinstance(value, str) or not value:
        return ""
    if not LABEL_RE.fullmatch(value):
        return "(redacted)"
    # Our exchange domains and campaign names contain "token" but are public, not credentials.
    lowered = value.lower()
    if lowered in _EXCHANGE_LABELS:
        return value
    if SECRET_RE.search(_PUBLIC_TOKEN_PHRASES.sub("", lowered)):
        return "(redacted)"
    return value


def project_event(
    row: Mapping[str, object], *, source: str,
    enrichment: Mapping[str, Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """Create a fresh allowlisted object; no raw log/body fields cross the boundary."""
    allowed = BROWSER_EVENTS if source in {"cloud_logging", "axiom_browser_archive"} else CONVERSION_EVENTS
    if source not in {"cloud_logging", "axiom", "axiom_browser_archive"} or row.get("event") not in allowed:
        raise ValueError("Unexpected marketing event/source")
    fingerprint = row.get("anonymous_fingerprint")
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
        raise ValueError("Missing or invalid pseudonymous visitor fingerprint")
    event = str(row["event"])
    exchange = event.startswith(("acquisition.exchange.", "acquisition.nyte.")) or event in EXCHANGE_SERVER_EVENTS
    output: dict[str, object] = {
        "_time": timestamp(row.get("_time")),
        "event": event,
        "anonymous_fingerprint": fingerprint,
        "source": source,
        "schema_version": 5,
        "record_type": "observed_event",
        "referrer_domain": domain(row.get("referer_host")),
    }
    matched = {**row, **(enrichment or {}).get(fingerprint, {})}
    ip = row.get("website_client_ip")
    if (isinstance(ip, str) and 0 < len(ip) <= 45 and "%" not in ip
            and (event in BROWSER_EVENTS or event in {"acquisition.signup_completed", "acquisition.api_key_created"})
            and event != "acquisition.reserved_tokens_recorded"):
        try:
            peer = ipaddress.ip_address(ip)
        except ValueError:
            pass
        else:
            if peer.is_global and not peer.is_multicast:
                output["website_client_ip"] = peer.compressed
    output["customer_domain"] = domain(matched.get("customer_domain"))
    output["first_referrer_domain"] = domain(matched.get("first_referrer_domain"))
    output["customer_domain_verified"] = matched.get("customer_domain_verified") is True
    basis = matched.get("customer_domain_basis")
    output["customer_domain_basis"] = basis if basis in {
        "current_workspace_owner_email", "current_account_email", "verified_oauth_email",
        "verified_account_email", "unverified_account_email", "ambiguous_visitor_multiple_owners",
    } else "not_linked"
    output["domain_observed_at"] = timestamp(matched["domain_observed_at"]) if matched.get("domain_observed_at") else ""
    for field in DIMENSIONS:
        value = row.get(field)
        if field == "landing_path":
            # Dynamic paths can contain account IDs, e-mails, or secrets.
            output[field] = safe_landing(value, exchange=exchange)
        else:
            output[field] = safe_label(value)
    for field in IDENTITY_FIELDS:
        if HASH.fullmatch(str(row.get(field, ""))):
            output[field] = row[field]
    for field in FIRST_FIELDS:
        output[field] = safe_landing(row.get(field)) if field.endswith("path") else safe_label(row.get(field))
    if row.get("signup_path"):
        # The page a sign-up started on; present on signup_completed rows only.
        output["signup_path"] = safe_path(row["signup_path"])
    if event in PAGE_SCOPED_EVENTS:
        output["page_path"] = safe_path(row.get("page_path"))
    if row.get("device_category") in DEVICE_CATEGORIES:
        output["device_category"] = row["device_category"]
    if event == "acquisition.page.clicked":
        output["click_section"] = row["click_section"] if row.get("click_section") in CLICK_SECTIONS else "(unknown)"
        output["click_kind"] = row["click_kind"] if row.get("click_kind") in CLICK_KINDS else "(unknown)"
        if row.get("click_element") in CLICK_ELEMENTS:
            output["click_element"] = row["click_element"]
        if row.get("destination_path"):
            output["destination_path"] = safe_path(row["destination_path"])
        if row.get("destination_host"):
            output["destination_host"] = domain(row["destination_host"])
    if event.startswith("acquisition.models."):
        output["page_path"] = "/models"
        for field in CATALOG_FIELDS:
            if row.get(field):
                output[field] = safe_label(row[field])
    output['utm_source'] = canonical_source(output['utm_source'], output['referrer_domain'])
    if exchange:
        if event in {"acquisition.enterprise_brief_delivered", "acquisition.enterprise_security_pack_delivered"}:
            if requester := domain(row.get("requester_domain")):
                output["requester_domain"] = requester
        output["site_domain"] = domain(row.get("site_domain"))
        output["page_path"] = safe_path(row.get("page_path"), exchange=True)
        market = row.get("market") if row.get("market") in EXCHANGE_MARKETS else EXCHANGE_MARKETS_BY_DOMAIN.get(str(output["site_domain"]), "")
        output["market"] = market
        output["exchange_market"] = market
    if event.startswith("acquisition.nyte."):
        for field in ("cta", "position", "form", "unit", "underlying_kind", "grade"):
            output[field] = safe_label(row.get(field))
        output["destination_host"] = domain(row.get("destination_host"))
    # A visitor who arrived from an exchange site carries its market and a hashed exchange visitor ID
    # on trustedrouter.com events, so sign-ups, first calls and purchases join back to exchange visits.
    if row.get("exchange_market") in EXCHANGE_MARKETS:
        output["exchange_market"] = row["exchange_market"]
    if HASH.fullmatch(str(row.get("exchange_visitor_fingerprint") or "")):
        output["exchange_visitor_fingerprint"] = row["exchange_visitor_fingerprint"]
    if row.get('first_utm_source'):
        output['first_utm_source'] = canonical_source(row['first_utm_source'], output['first_referrer_domain'])
    output['identity_link_status'] = (
        row.get('identity_link_status') if row.get('identity_link_status') in {'linked', 'orphaned', 'ambiguous'}
        else ('linked' if output.get('account_fingerprint') else 'orphaned'))
    if row.get('first_touch_basis') in {'stored_cookie', 'missing_pre_auth_touch'}:
        output['first_touch_basis'] = row['first_touch_basis']
    if row.get('first_purchase_at'):
        output['first_purchase_at'] = timestamp(row['first_purchase_at'])
    payment_method = row.get('payment_method')
    if payment_method in {'stripe', 'stripe_card', 'stripe_ach', 'paypal', 'usdc', 'stablecoin', 'adyen', 'stripe_auto_refill'}:
        output['payment_method'] = payment_method
        output['purchase_path'] = 'auto_refill' if payment_method == 'stripe_auto_refill' else (
            'stablecoin_api' if payment_method in {'usdc', 'stablecoin'} else 'checkout')
    if event in {"acquisition.credit_purchase_completed", "acquisition.reserved_tokens_recorded"}:
        amount = row.get("amount_microdollars")
        # The server leaves a credit purchase's amount out when the provider's
        # charge does not confirm it: the purchase still counts, the sum does not.
        if amount is not None or event != "acquisition.credit_purchase_completed":
            if type(amount) is not int or not 0 < amount < 10**15:
                raise ValueError("Purchase amount must be positive integer microdollars")
            output["amount_microdollars"] = amount
    identity = [source, output["_time"], event, fingerprint, output.get("amount_microdollars")]
    if event.startswith("acquisition.onboarding_call_"):
        attempt = row.get("attempt_id")
        if not isinstance(attempt, str):
            raise ValueError("Missing onboarding attempt ID")
        parsed = UUID(attempt)
        if str(parsed) != attempt or parsed.version != 4 or row.get("flow") != "welcome_test":
            raise ValueError("Invalid onboarding attempt metadata")
        output.update(attempt_id=attempt, flow="welcome_test")
        if event != "acquisition.onboarding_call_started":
            for field, maximum in (("http_status", 599), ("elapsed_ms", 120_000)):
                value = row.get(field)
                if type(value) is not int or not 0 <= value <= maximum:
                    raise ValueError("Invalid onboarding outcome number")
                output[field] = value
            if 0 < output["http_status"] < 100:
                raise ValueError("Invalid onboarding HTTP status")
            if event == "acquisition.onboarding_call_succeeded":
                if not 200 <= output["http_status"] < 300 or row.get("failure_reason"):
                    raise ValueError("Invalid onboarding success")
            else:
                reason = row.get("failure_reason")
                if reason not in {
                    "http_error", "empty_output", "output_budget_exhausted", "invalid_response",
                    "network_error", "timeout", "client_error", "missing_key",
                }:
                    raise ValueError("Invalid onboarding failure reason")
                output["failure_reason"] = reason
            finish = row.get("finish_reason")
            if finish in {"stop", "length", "content_filter", "tool_calls", "unknown"}:
                output["finish_reason"] = finish
        # Replayed delivery of one attempt event must not inflate attempts.
        identity = [source, event, fingerprint, attempt]
    if event in {"acquisition.console_api_keys_viewed", "acquisition.social_rewards_invitation_viewed",
                 "acquisition.social_rewards_opened", "acquisition.social_reward_clicked",
                 "acquisition.social_reward_claimed"}:
        if event == "acquisition.console_api_keys_viewed":
            output["page_path"] = "/console/api-keys"
        if row.get("reward_placement") in {"api_key_setup", "first_request_success", "credits", "console_fallback"}:
            output["reward_placement"] = row["reward_placement"]
        if row.get("reward_action") in {"github", "x_trustedrouter", "x_founder", "linkedin", "youtube"}:
            output["reward_action"] = row["reward_action"]
        if row.get("observation_id"):
            observation = str(UUID(str(row["observation_id"])))
            output["observation_id"] = observation
            identity = [source, event, fingerprint, observation]
    output["event_id"] = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return output


DEVICE_CATEGORIES = frozenset({"desktop", "mobile", "tablet", "unknown"})
PAGE_SCOPED_EVENTS = frozenset(f"acquisition.{name}" for name in (
    "landing_viewed", "landing_engaged", "sign_in_opened", "signin_mode_switched", "signup_mode_switched",
    "page.clicked",
))
HASH = re.compile(r'[a-f0-9]{64}\Z')


def rows(result):
    output = []
    for table in result.get('tables', []):
        names = [x['name'] for x in table['fields']]
        output.extend(dict(zip(names, values, strict=True)) for values in zip(*table['columns'], strict=True))
    return output


def stamp(value):
    return timestamp(value)


def date(value):
    return dt.datetime.fromisoformat(stamp(value).replace('Z', '+00:00'))


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def safe_landing(value, exchange=False):
    # Apps link straight to these two, so as landings they keep their own names.
    return value if value in ('/console', '/console/api-keys') else safe_path(value, exchange)


def safe_path(value, exchange=False):
    if not isinstance(value, str) or not value:
        return '(unknown)'
    if value in {'(unknown)', '(unclassified)', '(account flow)'}:
        return value
    # Keep a small vocabulary, never user-chosen slugs, IDs or query parameters.
    if not value.startswith('/') or value.startswith('//') or len(value) > 4096:
        return '(unclassified)'
    path = value.split('?', 1)[0].split('#', 1)[0].lower().rstrip('/') or '/'
    if exchange and EXCHANGE_PATH_RE.fullmatch(path):
        # Exchange pages are static files we publish; a new page counts under its own slug.
        return path
    if path in PUBLIC_LANDINGS:
        return path
    if path.startswith('/compare/models/'):
        # Model-vs-model pages; /compare/* below is then competitor pages only.
        return '/compare/models/*'
    for family in ('/openrouter-alternative/lp/', '/openrouter-alternative/test/'):
        if path.startswith(family):
            return family + '*'
    for family in ('apps', 'models', 'providers', 'provider', 'blog', 'notes', 'docs', 'legal', 'compare', 'benchmarks', 'rankings'):
        if path.startswith('/' + family + '/'):
            return '/' + family + '/*'
    if path in {'/auth', '/console'} or path.startswith(('/auth/', '/console/')) or path.endswith('_oauth_callback'):
        return '(account flow)'
    return '(unclassified)'


# Every public page is our own fixed slug, so exact paths keep cardinality bounded.
# A test fails when a new page route is missing here.
PUBLIC_LANDINGS = frozenset(('/' + p) for p in (
    'manage-reservation',
    'confidential', 'trusted-cowork', 'suppliers', 'index', 'badge', 'buy', 'neocloud-accelerator',
    '', 'pricing', 'models', 'providers', 'leaderboard', 'blog', 'docs', 'trust', 'status',
    'choose', 'marketplace', 'providers/marketplace', 'support', 'vibe-coders', 'agents', 'quickstart',
    'compare', 'compare/models', 'eu', 'token-exchange', 'green-tokens',
    'provider-failover', 'openai-compatible-api', 'migrate', 'chat',
    'openrouter-alternative/experiment', 'openrouter-alternative/quickstart',
    'private-llm-api/quickstart', 'kimi-k3-api', 'glm-5-2-api', 'deepseek-v4-api',
    'notes', 'status/history', 'benchmarks', 'rankings', 'leaderboard/video', 'leaderboard/ultrafast', 'api/reference', 'fusion', 'synth',
    'about', 'contact', 'careers', 'media-kit', 'resources', 'customers/robot-robot-human', 'apps', 'for-developers',
    'security', 'trustedos', 'encrypted-ai', 'who-can-see-your-data', 'confidential-cowork', 'fleet', 'sms',
    'encrypted-ai/models', 'app-rankings', 'app-rankings/models', 'gift-cards',
    'legal', 'privacy', 'terms', 'llm-gateway-pricing', 'model-precision', 'performance-routing', 'prompt-caching',
    'spend-controls', 'new-york-token-exchange', 'token-exchange/savings', 'token-exchange/security',
    'bedrock-group-buy', 'bedrock-group-buy/manage', 'sign-in-as-startx', 'sign-in-as-vc', 'sign-in-as-ycombinator',
    # Search guides (templates/public/seo_*.html), one name each.
    'abliterated-deepseek', 'anonymous-llm-api', 'best-llm-for-coding', 'claude-vs-chatgpt',
    'coding-agent-api-keys', 'gemini-vs-claude', 'gpt-vs-gemini', 'aws-bedrock-alternative', 'azure-openai-alternative',
    'best-llm-router', 'china-ai-models', 'chinese-ai-models-us-hosted', 'claude-api-privacy',
    'cline-api-provider', 'confidential-computing-llm', 'deepseek-api-privacy', 'eu-ai-act-llm-compliance',
    'eu-ai-models', 'free-llm-api', 'gdpr-compliant-llm-api', 'gemini-flash-alternative', 'glm-5-api',
    'gpt-oss-120b-api', 'groq-alternative', 'hipaa-llm-api', 'kimi-k2-api', 'latest-model-apis',
    'litellm-alternative', 'llm-api-for-financial-services', 'llm-api-for-law-firms', 'llm-data-residency',
    'llm-document-processing', 'llm-failover', 'llm-provider-latency-benchmarks', 'llm-zero-data-retention',
    'digitalocean-vs-openrouter',
    'ultra-low-latency-llm-api',
    'minimax-m3-api', 'no-log-llm-api', 'openai-compatible-llm-api', 'openrouter-alternative',
    'portkey-alternative', 'private-llm-api', 'sign-in-with-trustedrouter', 'sillytavern-api',
    'verify-ai-model', 'llm-model-substitution', 'confidential-inference-verification',
    'multi-cloud-llm-api', 'bedrock-throttling-quota-guide',
    'tinfoil-alternative', 'uncensored-ai-models', 'us-ai-models', 'vertex-ai-alternative', 'x402-llm-api',
))


def canonical_source(value, referrer=''):
    if isinstance(value, str) and value in {'(unknown)', '(unattributed)', '(redacted)'}:
        return value
    label = safe_label(value).strip().lower()
    if '.' in label and not domain(label):
        return '(redacted)'
    host = domain(label) or domain(referrer)
    aliases = {
        'google': ('google.com', 'google.co.uk', 'google.com.hk', 'google.de', 'google.fr', 'google.ca', 'google.co.in', 'google.com.au'),
        'bing': ('bing.com',), 'yahoo': ('yahoo.com', 'yahoo.co.jp'),
        'duckduckgo': ('duckduckgo.com',), 'brave': ('search.brave.com',),
        'yandex': ('yandex.ru', 'yandex.com'), 'kagi': ('kagi.com',),
        'chatgpt': ('chatgpt.com', 'chat.openai.com'), 'perplexity': ('perplexity.ai',),
        'claude': ('claude.ai',), 'gemini': ('gemini.google.com',), 'github': ('github.com',),
        'reddit': ('reddit.com',), 'hackernews': ('news.ycombinator.com',),
        'youtube': ('youtube.com', 'youtu.be'), 'linkedin': ('linkedin.com',),
        'x': ('x.com', 'twitter.com', 't.co'), 'producthunt': ('producthunt.com',),
    }
    # Explicit campaign sources outrank referrer; only canonicalize host-shaped sources.
    if label and label not in {'direct', '(unknown)', '(direct)'} and not domain(label):
        return {'twitter': 'x', 'hn': 'hackernews'}.get(label, label)
    for source, hosts in reversed(list(aliases.items())):
        if any(host == h or host.endswith('.' + h) for h in hosts):
            return source
    return domain(label) or ('direct' if label in {'direct', '(direct)'} else label or host or '(unknown)')


def build_journeys(events, daily, end):
    unique = {r['event_id']: r for r in sorted(events, key=lambda r:str(r.get('exported_at') or ''))}
    visitors = defaultdict(list)
    for row in unique.values():
        anon = row.get('anonymous_fingerprint')
        if isinstance(anon, str) and HASH.fullmatch(anon):
            visitors[anon].append(row)
    # Map a workspace only where evidence gives exactly one visitor. This
    # avoids assigning a team's entire token usage to an arbitrary person.
    links = defaultdict(set)
    accounts_by_anon = defaultdict(set)
    for anon, group in visitors.items():
        for row in group:
            account = row.get('account_fingerprint')
            if isinstance(account, str) and HASH.fullmatch(account):
                accounts_by_anon[anon].add(account)
            for field in ('workspace_fingerprint', 'marketing_workspace_fingerprint'):
                if row.get(field):
                    links[row[field]].add(anon)
    usage_by_anon = defaultdict(list)
    identities = {}
    for item in daily:
        pair = item.get('workspace_fingerprint'), item.get('marketing_workspace_fingerprint')
        # Every model/provider/day for this pair sees the same evidence in this
        # cycle. Cache the decision, not the potentially large visitor set.
        if pair not in identities:
            candidates = set(links.get(pair[0], ()))
            candidates.update(links.get(pair[1], ()))
            accounts = {account for a in candidates for account in accounts_by_anon[a]}
            account = next(iter(accounts)) if len(accounts) == 1 and all(accounts_by_anon[a] for a in candidates) else ''
            anon = next(iter(candidates)) if len(candidates) == 1 and len(accounts) <= 1 else ''
            status = 'linked' if account else ('ambiguous' if len(candidates) > 1 or len(accounts) > 1 else 'orphaned')
            identities[pair] = account, anon, status
        item['account_fingerprint'], item['anonymous_fingerprint'], item['identity_link_status'] = identities[pair]
        if item['anonymous_fingerprint']:
            usage_by_anon[item['anonymous_fingerprint']].append(item)
    result = []
    for anon, group in visitors.items():
        group.sort(key=lambda r:date(r['_time']))
        observed = [r for r in group if r['event'].startswith('acquisition.')]
        if not observed:
            continue
        first = observed[0]
        stages = {}
        for short in ('landing_engaged','sign_in_opened','signup_completed','api_key_created','first_call_started','first_call_failed','first_successful_api_call','checkout_started','payment_method_saved','credit_purchase_completed','retained_api_usage_7d','experiment_exposed'):
            matches = [r for r in observed if r['event'] == 'acquisition.'+short]
            stages[short+'_at'] = stamp(matches[0]['_time']) if matches else None
        signup = next((r for r in observed if r['event']=='acquisition.signup_completed'), None)
        acquisition = signup or first
        spend = [r for r in observed if r['event']=='acquisition.credit_purchase_completed']
        # First-touch values on signup were frozen before OAuth. Historical
        # enrichment is evidence, not a second observed conversion.
        touch_basis = acquisition.get('first_touch_basis') or (
            'stored_first_touch' if acquisition.get('first_utm_source') else 'first_retained_event')
        # The earliest event we kept may be a later visit, so it may only fill
        # gaps in the first touch when it is that touch. A stored cookie has no
        # gaps: a direct visit really has no referrer or campaign. Older rows
        # stored the source, medium and campaign, but not always the referrer or ad.
        referrer = domain(acquisition.get('first_referrer_domain'))
        fallback = first
        if touch_basis == 'stored_cookie':
            fallback = {}
        elif touch_basis == 'stored_first_touch':
            stored = (canonical_source(acquisition['first_utm_source'], referrer),
                      acquisition.get('first_utm_medium') or '', acquisition.get('first_utm_campaign') or '')
            kept = (canonical_source(first.get('utm_source'), first.get('referrer_domain')),
                    first.get('utm_medium') or '', first.get('utm_campaign') or '')
            # Different hidden labels read the same, so they never show a match.
            if stored != kept or '(redacted)' in stored:
                fallback = {}
        if not referrer and touch_basis != 'stored_cookie':
            referrer = next(
                (domain(r.get('first_referrer_domain')) for r in group if domain(r.get('first_referrer_domain'))),
                domain(fallback.get('referrer_domain')))
        evidence = next((r for r in reversed(group) if domain(r.get('customer_domain'))), {})
        purchase_times = [stamp(r['first_purchase_at']) for r in group if r.get('first_purchase_at')]
        purchase_times.extend(stamp(r['_time']) for r in spend)
        first_source = canonical_source(acquisition.get('first_utm_source') or fallback.get('utm_source'), referrer)
        if touch_basis == 'missing_pre_auth_touch':
            first_source = '(unknown)'
        first_path = acquisition.get('first_landing_path')
        if first_path in (None, '', '(other)', '(unknown)', '(unclassified)', '(account flow)'):
            first_path = fallback.get('landing_path') or first_path
        item = {
            '_time':stamp(first['_time']), 'event':'growth.journey', 'event_id':digest('journey:'+anon),
            'record_type':'journey_snapshot', 'schema_version':5, 'anonymous_fingerprint':anon,
            'first_observed_at':stamp(first['_time']), 'last_observed_at':stamp(observed[-1]['_time']),
            'utm_source':canonical_source(acquisition.get('utm_source'), acquisition.get('referrer_domain')),
            'utm_medium':acquisition.get('utm_medium') or '(unknown)',
            'utm_campaign':acquisition.get('utm_campaign') or '',
            'creative_id':acquisition.get('creative_id') or '',
            'landing_path':safe_landing(acquisition.get('landing_path')),
            'first_source':first_source,
            'first_utm_source':first_source,
            'first_utm_medium':acquisition.get('first_utm_medium') or fallback.get('utm_medium') or '',
            'first_utm_campaign':acquisition.get('first_utm_campaign') or fallback.get('utm_campaign') or '',
            'first_creative_id':acquisition.get('first_creative_id') or fallback.get('creative_id') or '',
            'experiment_id':acquisition.get('first_experiment_id') or next((r.get('experiment_id') for r in observed if r.get('experiment_id')), ''),
            'experiment_cell_id':acquisition.get('first_experiment_cell_id') or next((r.get('experiment_cell_id') for r in observed if r.get('experiment_cell_id')), ''),
            'first_medium':acquisition.get('first_utm_medium') or fallback.get('utm_medium') or '(unknown)',
            'first_landing_path':safe_landing(first_path),
            'first_touch_basis':touch_basis,
            'last_source':canonical_source(observed[-1].get('utm_source'), observed[-1].get('referrer_domain')),
            'last_tagged_landing':safe_landing(observed[-1].get('landing_path')),
            'referrer_domain':domain(acquisition.get('referrer_domain')),
            'first_referrer_domain':referrer, 'first_referrer_host':referrer,
            'exchange_market':next((r['exchange_market'] for r in (acquisition, *observed) if r.get('exchange_market')), ''),
            'exchange_visitor_fingerprint':next((r['exchange_visitor_fingerprint'] for r in (acquisition, *observed) if r.get('exchange_visitor_fingerprint')), ''),
            'customer_domain':domain(evidence.get('customer_domain')),
            'customer_domain_verified':evidence.get('customer_domain_verified') is True,
            'customer_domain_basis':evidence.get('customer_domain_basis') or 'not_linked',
            'first_purchase_at':min(purchase_times, key=date) if purchase_times else None,
            'purchase_count':len(spend),
            'purchase_microdollars':sum(int(r.get('amount_microdollars') or 0) for r in spend),
            'linked_usage_days':len({r['_time'] for r in usage_by_anon[anon]}),
            'linked_usage_calls':sum(r['successful_calls'] for r in usage_by_anon[anon]),
            'linked_input_tokens':sum(r['input_tokens'] for r in usage_by_anon[anon]),
            'linked_output_tokens':sum(r['output_tokens'] for r in usage_by_anon[anon]),
            'observed_through':end.isoformat(), **stages,
        }
        for field in ('workspace_fingerprint','marketing_workspace_fingerprint','account_fingerprint'):
            values = {r[field] for r in group if r.get(field)}
            item[field] = next(iter(values)) if len(values)==1 else ''
        item['identity_link_status'] = 'linked' if item['account_fingerprint'] else ('ambiguous' if len(accounts_by_anon[anon])>1 else 'orphaned')
        if item['identity_link_status'] == 'ambiguous':
            item.update(customer_domain='', customer_domain_verified=False,
                        customer_domain_basis='ambiguous_visitor_multiple_owners')
        result.append(item)
    by_anon = {r['anonymous_fingerprint']:r for r in result}
    for item in daily:
        linked = by_anon.get(item['anonymous_fingerprint'], {})
        for field in ('utm_source','utm_medium','utm_campaign','landing_path','creative_id','experiment_id','experiment_cell_id'):
            item[field] = linked.get(field) or '(unattributed)'
    return result


def with_verified_domains(events, journeys, candidates):
    """Project account domains without writing inferred evidence back into the checkpoint."""
    by_account = defaultdict(set)
    for row in events:
        account = row.get('account_fingerprint')
        if (isinstance(account, str) and HASH.fullmatch(account)
                and row.get('customer_domain_verified') is True
                and row.get('customer_domain_basis') in {
                    'verified_oauth_email', 'verified_account_email', 'current_account_email'}
                and (host := domain(row.get('customer_domain')))):
            by_account[account].add(host)
    by_visitor = {j['anonymous_fingerprint']: j['account_fingerprint'] for j in journeys
                  if j.get('identity_link_status') == 'linked' and j.get('account_fingerprint')}
    for row in candidates:
        account = row.get('account_fingerprint') or by_visitor.get(row.get('anonymous_fingerprint'))
        domains = by_account.get(account)
        if domains and len(domains) == 1 and row.get('identity_link_status') != 'ambiguous':
            yield {**row, 'verified_account_domain': next(iter(domains))}
        else:
            yield row


def link_billing_accounts(daily, owners, journeys):
    """Current commercial ownership is separate from historical caller identity."""
    directory = {}
    for row in owners:
        workspace, account = row.get('workspace_fingerprint', ''), row.get('billing_account_fingerprint', '')
        if not HASH.fullmatch(workspace) or not HASH.fullmatch(account):
            raise ValueError('Invalid billing identity projection')
        if workspace in directory and directory[workspace] != row:
            raise ValueError('Conflicting billing ownership snapshot')
        directory[workspace] = row
    sources = defaultdict(set)
    for j in journeys:
        if j.get('account_fingerprint'):
            sources[j['account_fingerprint']].add(j.get('first_source') or '(unknown)')
    for row in daily:
        owner = directory.get(row.get('workspace_fingerprint'), {})
        account = owner.get('billing_account_fingerprint', '')
        source = sources.get(account, set())
        row.update(billing_account_fingerprint=account,
                   billing_identity_basis='current_workspace_owner' if account else 'unresolved',
                   billing_owner_observed_at=owner.get('billing_owner_observed_at'),
                   billing_source=next(iter(source)) if len(source) == 1 else '(unattributed)')
