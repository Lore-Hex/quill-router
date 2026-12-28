# Routing controls and strict budget admission

## Compatibility

OpenRouter documents `provider.preferred_max_latency` (seconds) and
`preferred_min_throughput` (tokens/second). Both accept a number, meaning p50,
or an object with p50/p75/p90/p99 cutoffs. These are preferences, not timeouts.
TR uses recent successful streaming settlements with provider-reported token
counts; unknown routes remain eligible fallback candidates. Explicit provider
order and hard privacy/provider filters take precedence.

Source: https://openrouter.ai/docs/guides/routing/provider-selection

## Cache affinity

Successful explicit sessions can prefer their last successful endpoint. Implicit
text sessions activate only after a discounted provider cache hit. Idle expiry
is ten minutes. The enclave hashes the opening messages using a private,
ephemeral HMAC secret and a tenant key identifier. Only an opaque digest crosses
the enclave boundary. The secret is not derivable from control-plane metadata.
Digests are excluded from serialized authorization, settlement outbox and
activity records. Existing user-supplied session metadata remains governed by
the existing attribution contract.

The cache is best-effort, scoped to enclave and control-plane instances, tenant,
requested model and gateway region. Cross-instance requests may miss it. It is
not a distributed state or content store.
Successful fallback refreshes the selected route. Failure does not refresh TTL.
Explicit provider order disables affinity. A cached route cannot resurrect an
endpoint excluded by privacy, region, capabilities or provider filters.

Per-process limits: 10,000 session hints; 1,024 endpoint/region performance
entries with at most 128 samples each, covering five minutes. No database reads
or writes are added for these hints. Eviction and restart restore normal routing.

Source: https://openrouter.ai/docs/guides/best-practices/prompt-caching

## Strict spending

`budget_strict` is an immutable creation-time API-key flag, default false.
Strict keys use one key counter and include outstanding estimates in each
enforced UTC window. GCP performs a single
conditional counter update in the same credit reservation transaction, as that
transaction's last call, and the update returns the row it wrote; a refusal
reads the row to name the window. PostgreSQL uses a conditional update with transaction
retries. Existing settlement and refund paths release each recorded key hold.
In-flight holds continue to count across window resets.

This is strict estimated-cost admission, not an absolute guarantee about final
provider usage. Alert-only budgets remain alert-only. It can be much slower
than ordinary admission. Per process, at most 16 keys may authorize strictly
at once, one authorization per key. A brief collision retries admission for at
most one second (`STRICT_ADMISSION_WAIT_SECONDS`), with at most two waiting callers per key and 16 waiting
callers per process. Excess callers fail immediately with retryable 503; a
caller still blocked at the deadline also receives 503. Admission waiting
consumes the original five-second database work budget and never retries a
transaction that has started. Other request
work and pool acquisition remain covered by existing request/storage bounds.
Generation itself does not retain an admission slot. Window exhaustion returns
429 and UTC reset headers. API clients should back off with jitter on 503.

Local saturation logs `billing.authorize_strict_budget_busy` with the workspace
and request IDs, and `billing.strict_budget_busy` at the HTTP boundary. These
are distinct from `billing.authorize_storage_unavailable` and
`storage.unavailable`: a busy local admission slot is not a database outage or
proof of an exhausted budget. Since 2026-11-17 the authorize route also writes
one INFO line per such 503, `billing.strict_budget_busy` from
`trusted_router.routes.internal.gateway`, with the request's trace. That line
is the 503's mark: the authorize-503 alert and the deploy gate set a marked
503 aside, and "TR Gateway: strict budget busy" pages on more than two in ten
minutes or more than five in an hour (docs/spanner-reliability.md, "Strict
budget busy").

There is no schema migration. Never reshard a strict key: validation rejects it.
Keep the flag immutable so in-flight requests cannot cross accounting modes.

A strict key with no limit cannot gain one (since 2026-11-24). A patch that
would set the lifetime limit or any window limit on a strict key whose four
limit fields (`limit_microdollars`, `limit_daily_microdollars`,
`limit_weekly_microdollars`, `limit_monthly_microdollars`) are all unset raises
`StrictKeyFirstLimit` (`storage_key_patch.apply_key_patch`, the one patch
semantics every backend applies inside its write transaction or under its lock),
answered 400 `bad_request` by `PATCH /v1/keys/{hash}`, as a change to
`budget_strict` itself is, and a console error. Creating a strict key with
limits, and changing or removing a strict key's existing limits, stay allowed;
removing the last one makes the key limitless for good. So a strict key's limit
fields, and their `tr_key_limit` mirrors (`limit_micro`, `<w>_limit_micro`,
written from the entity in the same transaction), never go from all unset to any
set. A limitless strict key is one Python's strict reserve can never refuse for
its budget; this rule is what lets the Go fast path edge decide such a key
without a key hold, since no limit can later appear that would need the holds
it admitted counted (fast-admission-and-batched-settlement.md §4.6 otherwise
needs the key-status fence for a limit added under a lease).

The mirror holds the rule on its own, whatever writes the entity. Every write
of `tr_key_limit`'s limit columns goes through one guarded function per backend
(`storage_gcp_key_limit_mirror.write_key_limit_rows` on Spanner,
`PostgresStore._write_key_limit_caps_tx` on Postgres), which in the writing
transaction reads the key's rows and refuses (`StrictKeyFirstLimit`) to take a
strict key's rows from every limit unset to any set, or to put a limit on rows
a deleted key left behind (Spanner keeps them). Key creation writes new rows
only (an insert on Spanner, a row created with its limits on Postgres). Two
operator tools hold to it as well: the key reshard
(`storage_gcp_key_shard_admin`) refuses a strict key before writing anything,
and the orphan-write replay (`scripts/deploy/replay_orphan_writes.py`) writes a
key's records only into a target that holds no trace of the key (no api_key
entity, no `tr_key_limit` row, no lookup or workspace-index record), so it can
never bring back a deleted key or its credential. The writer inventory
`tests/test_key_limit_writer_inventory.py` looks for the places that name
`tr_key_limit` (in any case, quoting or string construction, or through a
constant or variable) or write a table it cannot resolve, in Python, shell,
SQL, Terraform, YAML, the fast path's Go, and the JSON statement fixtures the
code executes (the fast path's switch statements). It fails on any one not reviewed
and listed, and holds the writers of the limit columns to the two guarded
functions and the documented exceptions, each pinned by a test and by a
fingerprint of its reviewed source.

What the scan covers is an enumerated list. Each form is pinned by tests in
that file; the scanner's docstring names the cases, and a test checks that
each named case exists:

1. direct SQL in a scope, its columns read by a small grammar;
2. SQL built from literal parts, in a small plain subset rendered exactly:
   str literals and names bound to them, conditional expressions of them,
   `+`, f-string and `format`/`%` fields that are exactly `{}`, `{name}`,
   `{0}`, `%s` or `%(name)s` (no spec, no conversion), and `join`,
   `replace`, the strip family, `removeprefix`/`removesuffix` and
   `upper`/`lower` with arguments known in full. Everything else is a part
   not known holding the known text it may contain (a value, an element, a
   receiver, a separator), the known text around it kept; a `%` or
   `format` field's end is looked for only up to a part not known; a str
   method never removes or changes a part not known, and keeps as written
   the known text whose result depends on one; past the bound on renderings
   one rendering keeps every known segment and every word that runs across
   the pieces; and a statement run with a part not known whose known text
   has a write verb is dynamic SQL in any scope;
3. names, and containers made in the same function, holding the SQL; a name
   bound by unpacking a tuple or list display is bound to its element, and
   one bound by any other unpacking or a match capture holds the text of
   what it is taken from; a function's chain on a name it declares global
   is a binding of the module name;
4. augmented assignment: each binding followed by the pieces that may run
   after it, in the order they run, an assignment ending the chain before
   it for the pieces after it in its own block (a piece in a branch, loop,
   try or with may be absent, and a loop's pieces repeat in body order,
   twice, then a part not known);
5. helpers of the same module, when the callee is the helper by every
   binding;
6. executors by name and through settled aliases, and `getattr` with a
   literal name;
7. Spanner mutation calls and mutation objects;
8. batch DML;
9. shell, SQL, YAML and Go text, and JSON statement fixtures (a `.json`
   file holding `"sql"` or mutation `"op"` entries, as the fast path's
   switch statements do);
10. the backstop: a scope holding the table, a limit column and a write;
11. a value naming the table leaving its scope by another route (returned,
    stored, raised, given to a callee not known to be builtin, read through
    a namespace or frame);
12. builtin names, `getattr`, plain decorators and namespace readers, read
    from their bindings;
13. reviewed exceptions, pinned by behaviour and fingerprint;
14. this repository as it is.

The scan is a regression guard for these forms and for code shaped like
this repository's. It fails closed where it sees a value meet something it
cannot resolve, but it makes no promise about other Python constructs:
those are code review's job. What it does not model is listed in the
scanner's docstring and left to code review: user-defined special-method
adapters it does not see meet the text, namespaces and frames reached from
another module, callees taken for executors by their names, code outside
the scan, SQL whose table or limit column arrives from another module
or from data at run time, a statement whose known text has no write
verb made into a write by a part not known, SQL assembled across more
than one loop repetition, statements whose words form only through
interactions between parts not known and known text beyond the listed
cases, a read of a name before later appends to it, appends to a value
from another scope (a global in a class body or before a function binds
it, a nonlocal), and statements read from data files other than `.sql`
files and JSON statement fixtures. The string
renderer's remaining corners are listed rather than modelled: each review
round from 15 on found another, and none found a missed code shape this
repository uses.

The native GoogleSQL checks are `tests/conformance/test_strict_budget_native.py`,
which CI's spanner-emulator job runs against the Spanner emulator on the
production schema. Each test creates and drops its own database. They test each
UTC window, concurrent reservations and BYOK exclusion using the exact
production DML. Locally:
`SPANNER_EMULATOR_HOST=127.0.0.1:9010 TR_CONFORMANCE_EMULATOR_SCHEMA=1 uv run pytest -q tests/conformance/test_strict_budget_native.py`.

## Precision evidence

Reviewed per-endpoint weight formats live in `data/provider_precision.json`,
separate from automated pricing refreshes. Exact provider, canonical model and
upstream ID must match. The catalog and model pages expose the primary
quantization, mixed-weight details, KV-cache dtype, pinned model revision,
published serving-code sources and review date. Unknown routes remain unknown.
All reads are cached local lookups, with no inference-path network calls.

These are published configuration snapshots, not per-request proofs of model
weights or precision. `runtime_verified` is false. A verified workload/TLS
identity alone does not establish weight identity. `provider.quantizations`
filtering remains an explicit 501; this change supplies metadata only.

To update evidence, inspect the serving code and its pinned weight config at
the linked revisions. Quantization configs (including nested text configs)
take precedence over a default BF16 dtype; KV-cache flags describe cache only.
Check mixed quantization groups and exclusions. Chutes sources are mutable;
record the reviewed source SHA-256 and exact weight revision. Refresh the
review date only after inspection, never from the price-ingest job.

## Release and rollback

Deploy control-plane support before the enclave wire changes. Default keys
continue to use their existing paths. Monitor authorization 503s, database
contention and key-window 429s separately from upstream provider failures.
Routing hints can be lost without affecting authorization correctness.

After strict keys exist, do not roll back to a release that ignores the flag:
it would lose their admission guarantee. Disable affected keys using existing
key controls if strict admission must be stopped, and use a forward fix. Do not
convert them to approximate mode or reshard them while requests are in flight.
