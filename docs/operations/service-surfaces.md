# Service-surface bulkheads

The TrustedRouter FastAPI image runs as an explicit, fail-closed process role.
Deployed `combined` mode is rejected by default. The sole temporary exception
is the guarded GCP compatibility bridge described under Integration status;
it exists only because the #714 enforcement landed before the #712 production
split and requires a second, explicit opt-in.

| Surface | Internet ownership | Background ownership | Capacity contract |
|---|---|---|---|
| `public` | Marketing, static pages, status, public catalog | None | concurrency 4, max 10, min 0, Spanner pool 1 |
| `actions` | Exact anonymous `POST /support/inquiry` and `POST /trustedos/inquiry` handlers | None | concurrency 4, max 2, min 0, 30s timeout, no shared Store |
| `control` | Login, existing-user console, account management, checkout, signed external webhooks, MCP and the authenticated browser proxy | Activation reminders | concurrency 4, max 20, warm min 1, Spanner pool 2 |
| `internal` | Gateway authorize/settle/refund, federation, drains and synthetic callbacks | Deferred settlement, synthetic monitor and remediator | concurrency 8, max 50, warm min 2, Spanner pool 8 |
| `observer` | AWS/Azure status, public catalog, and authenticated synthetic ingest | AWS: existing EventBridge rule; Azure: in-process synthetic monitor and remediator, with exactly one replica | AWS max 4; Azure max 1 while either loop is enabled |

The GCP global load balancer applies the same path contract only to the exact
managed apex, `www`, `status`, and `trust` hosts for `trustedrouter.com`,
`allyrouter.com`, and `uptimerouter.com`, plus the enumerated TrustedRouter
regional/status hosts. The transformer refuses a first-party wildcard rule:
`api*`, AWS, Azure, attested, alerting, and other operational subdomains must
remain on their existing front doors.
The public service is the first-party default. The two exact inquiry POST paths
select the low-capacity actions service, explicit account paths select the
control service, and `/internal/*` selects billing except for the enumerated
signed-webhook and browser-key control exceptions. Both unprefixed and `/v1`
API forms are tested against the actual FastAPI route inventory. This preserves
the `https://trustedrouter.com(/v1)` URL measured into attested gateway images.

The support page itself is public and cacheable. Signed-in browsers submit to
`POST /console/support/inquiry` on control, which reads the verified email from
the session's account. Guest submissions use the anonymous actions endpoint.
On both paths the submitted contact email is the reply address, not proof of identity.

Cloud Run default service URLs are not an alternate route: each service uses
`internal-and-cloud-load-balancing` ingress. The load balancer is still
Internet-facing, so internal paths continue to require the internal gateway or
federation credential and external callbacks continue to require their
provider signature. Authentication must run before request-body or Store work.

## Secrets and shared storage

The public process receives no gateway, payment, email, Sentry, or BYOK secret.
Public and control share only a dedicated attribution-cookie secret so a
campaign cookie issued on a marketing page can be consumed at signup. Reusing
the internal gateway token for that purpose is rejected at startup. The actions
process receives only the SES sender credentials and operations-chat credential
needed by its two handlers; it receives no attribution, Store, gateway,
payment, Sentry, or BYOK credential.

The rollout also sets the non-secret
`TR_GOOGLE_OAUTH_LOGIN_AVAILABLE` and
`TR_GITHUB_OAUTH_LOGIN_AVAILABLE` flags with identical values on `public` and
`control`. They let marketing pages
render the control-owned login links without copying either OAuth client secret
into the public process; a deployed public process rejects an omitted flag and
control rejects any supplied value that disagrees with its credentials.

Wallet (MetaMask) sign-in and sign-up run only on the canonical GCP site. The
`/auth/wallet/*` endpoints are registered on `control` and `combined` only, and
the GCP load balancer routes them for the public pages on the same origin. An
`observer` (the AWS and Azure planes) has no wallet endpoint, so its MetaMask
button is a link to `https://<TR_TRUSTED_DOMAIN>/?reason=signin`, which opens
the sign-in dialog there. A public process with no control service behind it
sets `TR_WALLET_LOGIN_AVAILABLE=false` for the same link (the Azure public
canary does); left unset, a public process keeps the button.
The public `/openapi.json` is a deterministic, pre-serialized build asset made
from a credential-free combined route inventory, with all `/internal/*` RPCs
and unreachable components removed. Its drift test runs the generator in an
isolated memory/test environment. The API reference therefore keeps documenting
customer control and inference routes without mounting them on the public
service or rebuilding a large schema during attack-driven cold starts.

Each deployed surface also needs a distinct runtime identity and database role.
In particular, the public/actions identities cannot retain the default service
account's project-wide Secret Manager or storage grants, and the AWS/Azure
observer cannot use an administrator database principal. Provider keys and
other secrets read directly from process environment (rather than `Settings`)
must be stripped and post-verified too. The route split is not a compromise
boundary until these IAM/data-plane checks pass.

The public service still has bounded, read-oriented access to shared data:

- status pages read synthetic samples and rollups;
- public user-model pages can read published model records;
- operational status can read the dedicated ClickHouse control-reader view.

This residual dependency is intentionally capped rather than claimed away. A
public instance has one Spanner session, at most ten public instances run per
region, `/ready` is process-only, and public/observer application rate limiting
never writes a durable counter. Public instances register no account, billing,
gateway, federation, webhook, or writer-worker route. Cloud CDN and the edge
policy remain the primary anonymous-traffic controls. A future dedicated
read-replica or static status snapshot can remove the remaining shared-database
read dependency without changing the route contract.

## Global account-creation brake

`TR_NEW_SIGNUPS_ENABLED` gates creation, not authentication. Setting it to
`false` blocks plain-email signup, first-time Google/GitHub OAuth (including
delegated signup), first-time wallet accounts, and workspace invites that would
create an unknown user. Returning OAuth, wallet, session, and API-key users
continue to sign in and operate normally.

First-time wallet accounts have a second switch, `TR_WALLET_SIGNUP_ENABLED`,
which is off unless set. A wallet signature costs nothing and needs no mailbox,
so it is the cheapest account to create in bulk. With the switch off, an
unknown wallet is refused before a challenge is stored and again at verify;
wallets that already have an account still sign in. Both switches must be on
for a wallet to create an account. The GCP issuer rollout opts into wallet
registration when the wallet flag is absent and preserves an explicit brake.
New wallets receive zero starter credit. Before creating a challenge for a new
wallet, each process caps writes at 30 per minute (6 per trusted source when
available). Only a valid, unexpired signature for the issuing domain can spend
the nonce. New accounts share a fleet cap of 12 per ten-minute window, plus
three per hour per trusted source where available. Existing wallets do not
use either enrollment quota. Quota-store failures do not admit new accounts.

For `TR_NEW_SIGNUPS_ENABLED`, use the checked operator command; do not edit a
Cloud Run service by hand:

```bash
bash scripts/deploy/set_new_signups.sh disable
bash scripts/deploy/set_new_signups.sh enable
```

The command preflights every region as the signup authority (a `control`
service, or the `combined` service while `TR_ALLOW_DEPLOYED_COMBINED_SURFACE`
is on), creates a no-traffic revision, explicitly moves 100% traffic to it, and
verifies the value on the serving revision. Normal rollouts read and preserve
that live value, so deploying code cannot accidentally reopen registration.
AWS/Azure observer deployments pin signups off and do not register account
routes.

Because `gcloud run services update` builds from the service template, the
command refuses when a region's template differs from its serving revision
(a deploy is staged, running, or was rejected): promoting that template would
ship the deploy's image to 100% with no canary. It also checks every staged
revision against the serving one before moving traffic. Let the deploy finish,
or roll forward, then rerun.

It changes revisions and traffic only under the production deploy lease, so it
cannot race a rollout (which copies the live value when it starts). If a
control-plane deploy holds or is queued for the lease, the command changes
nothing and says so. Then wait for the deploy, rerun with
`TR_DEPLOY_WAIT_SECONDS=<seconds>` to queue behind it, or, in an emergency,
cancel the running deploy and any queued deploy runs (a waiting deploy takes
the lease first), recover the lease
(`gh workflow run infra-apply.yml -f operation=recover -f cloud=gcp
-f operation_id=<lease op id> -f confirmation=APPLY`), and rerun. A failure
before the first revision is created releases the lease normally; a failure
after it leaves the lease blocked for recovery, as a failed deploy does.

## Deployment and failure behavior

The initial split is ordered to avoid a compatibility outage:

1. Deploy public, actions, and billing companions successfully in every intended region.
2. Create and attach their independent NEGs/backends and capacity policies.
3. Import the tested four-service URL map while the old combined control
   revision can still serve every control path.
4. Deploy the new control-only revision and use the existing staged traffic
   workflow.

The URL map is never changed after a partial companion deployment. Public CDN
is enabled only on the public backend; actions, authenticated control, and
billing have independent non-CDN backends and autoscaling budgets. Exhausting
the anonymous rendering or form-submission budget therefore does not consume
their protected Cloud Run concurrency or instance quota. Spanner remains a
shared managed dependency, so sustained anonymous read pressure can still
compete below the isolated pools; monitor session count, aborts, latency, and
processing-unit saturation during an event.

The AWS App Runner and Azure Container Apps deployments use `observer`, not a
second account or billing authority. They retain synthetic ownership needed by
their status hosts but cannot expose signup, console, home-gateway settlement,
or federation-money routes. Their gateway authorize/settle dependency remains
the measured GCP same-host endpoint until gateway images and attestation pins
are deliberately changed together.

## Integration status

This change supplies the fail-closed application roles, four-backend URL-map
transformer, route-totality tests, signup operator switch, and regional
observer configuration. The production `scripts/deploy/rollout.sh` cutover is
intentionally a separate integration patch: it must deploy the `-public`,
`-actions`, and `-billing` companions in every region, apply the independent
capacity and secret allowlists above, preserve the serving control revision's
signup flag, and invoke `service_surface_url_map.py` before moving the legacy
service to `control`. Until that reviewed rollout patch lands, the helper must
not be imported manually against the production URL map. The same patch must
create and verify the four least-privilege runtime identities; an
environment-only secret allowlist is insufficient.

Because #714's enforcement landed before #712's production topology, the
legacy service would otherwise refuse to start before the companion services
and URL map exist. Until the full cutover in #712 lands, the guarded GCP
workflow therefore explicitly sets
`TR_SERVICE_SURFACE=combined` together with the temporary
`TR_ALLOW_DEPLOYED_COMBINED_SURFACE=true` bridge. The application and rollout
both reject deployed combined mode without that second opt-in. The bridge
requires either `TR_RATE_LIMIT_CLIENT_IP_MODE=ingress_edge_header` with the
limiter on, which production uses since #3903 because its edge overwrites the
client address, or `TR_RATE_LIMIT_ENABLED=false`: without that address #714's
process limiter would collapse all Internet traffic into one bucket. Its existing synthetic and
Sentry callers continue using the legacy internal gateway token only on this
explicit bridge; split `internal` and `observer` services remain restricted to
their dedicated observer token. The bridge also preserves the legacy
session-aware `/bedrock-group-buy` page and its form return URLs; split
`public` remains anonymous/cache-safe and split `control` owns the private
`/bedrock-group-buy/manage` page. The public form limiters use the
client address that the edge writes, and only on the bridge fall back to the
pre-#714 socket-client identity when that address is missing; split `actions` continues to require the edge-overwritten identity contract.
Remove the flag, rate-limit exception, legacy credential, form-identity and
group-buy selections, and workflow wiring when #712 installs the split edge
identity, services, and callers together. This is not an alternative
production topology.

The one-shot trust Cloud Run Jobs (`scripts/deploy/trust_reconciler.sh`,
`trust_tier_job.sh`, and `trust_backfill_job.sh`) also declare an explicit
`TR_SERVICE_SURFACE=control` with `TR_ENVIRONMENT=worker`. They are `worker`
CLIs and mount no HTTP routes; `control` is the narrow role compatible with
their existing Sentry and account-ledger storage bindings without granting
either an internal gateway or observer credential. Worker validation skips the
interactive control service's Stripe, attribution-cookie, and OAuth
requirements. The regional-quota and spend-lease reconciler jobs that used the
same role were removed with those pilots in 2026-09.
