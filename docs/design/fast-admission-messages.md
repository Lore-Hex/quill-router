# Fast Admission Step 15: `/v1/messages`

*Status: design (step 15 of `docs/design/fast-admission-terminals.md`, section 8).*
*Date: 2026-12-23.*
*Depends on: steps 1 to 14 of `docs/design/fast-admission-terminals.md`, and `docs/design/fast-admission-streams.md`.*

## Context

Step 15 brings `/v1/messages` onto fast-path leases, Stage D heartbeats, `async-v1` settlement tickets, and edge decisions, gated behind a capability that new gateways declare so older gateways stay on Python (`docs/design/fast-admission-terminals.md`, section 7).

Today the route is split across two paths:

- Non-streaming `/v1/messages` is already in the chat routing arm (`plan_route` in `src/trusted_router/authorize_candidates.py`, `chatArmRouteTypes` in `fastpath/internal/gwauth/cohort_request.go` and `fastpath/internal/routingsnapshot/evaluate.go`). Both Python and the edge already lease it.
- Streaming `/v1/messages` is excluded everywhere. `_stage_d_eligibility_reason` (`src/trusted_router/routes/internal/gateway.py`), `StageDReasonOf` (`fastpath/internal/gwauth/stage_d.go`), and `StageDReason` (`fastpath/internal/routingsnapshot/evaluate.go`) all return `"route"`. That keeps streaming `/v1/messages` off leases (`docs/design/fast-admission-streams.md`, section 9).
- Both streaming and non-streaming `/v1/messages` are excluded from `async-v1` tickets and settles (`exclusion` and `TerminalEnvelope` in `src/trusted_router/billing_snapshot.py`, `authorize_additions` in `src/trusted_router/services/async_settle.py`, `asyncAdditions` in `fastpath/internal/gwauth/async.go`, `RequireEligible` in `fastpath/internal/billingv1/evaluate.go`).

This design works both after step 14 (edge answering heartbeats) and while `fastpath/internal/edge/heartbeat.go` is still running step 13 comparison only, because the edge heartbeat path is route-agnostic. The gateway codebase lives in another repository not present here, so gateway behavior is stated as explicit requirements.

## 1. How a `/v1/messages` stream differs from today's leased routes

Today's leased streaming routes (`chat.completions` and `responses`) deliver a single terminal usage object at the end of an OpenAI-shaped stream. A `/v1/messages` stream uses the Anthropic Messages SSE protocol (the router's own direct handler is `messages` in `src/trusted_router/routes/inference.py`, `run_messages_stream` in `src/trusted_router/services/inference.py`, `anthropic_messages_stream` in `src/trusted_router/provider_adapters.py`, and `record_anthropic_stream_payload` in `src/trusted_router/provider_streaming.py`). Four differences matter for leases, heartbeats, tickets, and settlement.

### 1.1 Split usage, cache tokens, and 1-hour cache writes

1. **Split SSE usage.** An Anthropic stream reports prompt counts at stream open in `message_start` (`message.usage`: `input_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`, optional `cache_creation.ephemeral_1h_input_tokens`, and initial `output_tokens`). Output arrives in `content_block_delta` (`text_delta`, `thinking_delta`, `input_json_delta`) with no usage object. Near stream end, `message_delta` reports cumulative `usage.output_tokens` and usually omits `input_tokens` and cache counts. The gateway must merge `message_start` and `message_delta` without zeroing prompt or cache counts.
2. **Cache-exclusive prompt accounting.** On Anthropic, on Bedrock and Vertex for `anthropic/*` models, and on Azure for native Claude 5.6 models, `input_tokens` excludes cached tokens (`total_prompt = input_tokens + cache_read_input_tokens + cache_creation_input_tokens`). This rule is already implemented identically across Python and Go: `provider_input_excludes_cache` (`src/trusted_router/provider_contracts.py`), `normalized_delivered_prompt` (`src/trusted_router/storage_gcp_stage_d.py`), `normalized_prompt_accounting` (`src/trusted_router/services/settle_outbox_apply.py`), `Candidate.supported` (`src/trusted_router/billing_snapshot.py`), `inputExcludesCache` (`fastpath/internal/gwauth/async.go`), `Evaluate` (`fastpath/internal/billingv1/evaluate.go`), and `ProviderInputExcludesCache` and `NormalizedDeliveredPrompt` (`fastpath/internal/edgeheartbeat/verdict.go`).
3. **1-hour cache creation (`cache_creation_1h_input_tokens`).** Ephemeral 1-hour cache writes are billed at `CACHE_WRITE_1H_MULTIPLIER` (2x input rate) instead of the 1.25x 5-minute write rate (`src/trusted_router/pricing.py`, `endpoint_cost_microdollars_from_candidate` and `endpoint_cost_microdollars_from_document` in `src/trusted_router/stage_d.py`, `GatewaySettleRequest` in `src/trusted_router/schemas.py`, `_settle_gateway_authorization` in `src/trusted_router/routes/internal/gateway.py`). Neither `async-v1` (`RawUsage` in `src/trusted_router/billing_snapshot.py` and `fastpath/internal/billingv1/types.go`, pinned by `SYNC_ONLY` in `tests/test_async_settle_settle_branches.py`) nor heartbeats (`GatewayHeartbeatUsage` in `src/trusted_router/schemas.py`, `Counts` in `fastpath/internal/record/hold_usage.go`) has a 1-hour field. When `cache_creation_1h_input_tokens > 0`, the gateway must settle on the older wire, not `async-v1`. On a marked row, the older wire still prices from the row's frozen `pricing_snapshot` via `endpoint_cost_microdollars_from_document` and settles through the lease (`settle` in `src/trusted_router/services/fastpath_marked.py`). During heartbeats, 1-hour writes remain inside `cache_creation_input_tokens` at 1.25x, which only under-charges an abandoned reap and never over-charges or cuts a healthy stream early.

### 1.2 Stop reasons

`message_delta.delta.stop_reason` carries Anthropic values (`end_turn`, `max_tokens`, `stop_sequence`, `tool_use`, `pause_turn`, `refusal`). The older settle wire stores `finish_reason` verbatim (`GatewaySettleRequest` in `src/trusted_router/schemas.py`, `Generation.from_settle_body` in `src/trusted_router/storage_models.py`). The `async-v1` wire carries no `finish_reason` (`TerminalEnvelope` in `src/trusted_router/billing_snapshot.py` and `fastpath/internal/billingv1/types.go`, `intent` in `src/trusted_router/services/async_settle_handler.py`, `Compose` in `fastpath/internal/asyncsettle/record.go`) and records `"stop"`. Heartbeats carry no stop reason. The gateway must treat every normal Anthropic `stop_reason` as a settled completion (`terminal_kind: "settle"`), never as a refund.

### 1.3 Errors mid-stream

- **Before response headers or seq 1 heartbeat.** An upstream 4xx/5xx or transport failure before the first client byte fails over to the next candidate or refunds with zero charge (`refund_gateway` in `src/trusted_router/routes/internal/gateway.py`). If the `preHeader` seq 1 heartbeat fails after the response head, the gateway aborts without settling so the hold releases uncharged at end of life (`docs/design/fast-admission-streams.md`, sections 3.2 and 6.5).
- **Mid-stream SSE `error` event or disconnect.** After HTTP 200 and `message_start`, an `event: error` (for example `overloaded_error` or `api_error`) or upstream disconnect stops the stream. The gateway sends no further heartbeats. If any tokens were delivered (including `message_start` prompt counts or partial output), it settles on the older wire so `finish_reason`, `error_type`, or `usage_estimated` are recorded; it never sends `async-v1` for estimated usage. If the gateway crashes before settling, the lease reaps at the last accepted heartbeat snapshot (`reaped_snapshot`).

### 1.4 Heartbeats, monotonicity, parameters, and native model IDs

- **Heartbeating.** Streaming `/v1/messages` is heartbeated on `/internal/gateway/heartbeat` under the same Stage D contract as `chat.completions` and `responses` (`docs/design/fast-admission-streams.md`): seq 1 before the first client byte (`preHeader`), cadence heartbeats every 10 seconds or 256 output tokens, and local enforcement of the `stage_d` cap with cache-exclusive prompt normalization and prompt overrun (`prompt_overrun_microdollars` and `stage_d_ceiling_microdollars` in `src/trusted_router/storage_gcp_stage_d.py`; `PromptOverrunMicrodollars` and `StageDCeilingMicrodollars` in `fastpath/internal/edgeheartbeat/verdict.go`).
- **Monotonicity across heartbeats.** Both `heartbeat_gateway_atomic` (`src/trusted_router/storage_gcp_stage_d.py`) and `Lease.HeartbeatWith` (`fastpath/internal/owner/requests.go`) reject any decrease in total `Usage` or in any of the six `Counts` fields (`usage_regression`), while allowing `Running` to decrease. Because `message_delta` omits prompt and cache counts, the gateway must carry `message_start` prompt and cache counts forward on every later heartbeat, keep intermediate output estimates non-decreasing until `message_delta`, and never let a later heartbeat drop any count below an earlier one. The final settle is not bound by heartbeat monotonicity and always reports the provider's authoritative merged usage.
- **Messages parameters.** `_ANTHROPIC_MESSAGES_PARAM_FIELDS` (`src/trusted_router/adapter.py`) lists `stop_sequences`, `thinking`, `metadata`, `top_p`, `tools`, `tool_choice`, and `top_k`. Today `ORDINARY_PARAMETERS` (`src/trusted_router/services/async_settle.py`) and `ordinaryParameters` (`fastpath/internal/gwauth/async.go`) omit `stop_sequences`, `thinking`, and `metadata`, which would drop `/v1/messages` requests to `async_eligible: false`. None of those parameters changes token pricing. Both sets add `stop_sequences`, `thinking`, and `metadata`. `_ROUTE_TYPES_DESCRIBED_BY_REQUESTED_PARAMETERS` (`src/trusted_router/routing.py`) and `described` (`fastpath/internal/routingsnapshot/evaluate.go`) stay unchanged so routing filter behavior does not shift.
- **Native Anthropic model IDs.** Authorize accepts native Anthropic IDs (such as `claude-sonnet-5-5`) on `route_type: "messages"` (`native_model_id_targets` in `src/trusted_router/routing.py`). The Go routing snapshot evaluator passes any alias target to Python (`AliasTargets` in `fastpath/internal/routingsnapshot/evaluate.go`, pinned by `fastpath/internal/routingsnapshot/native_ids_test.go`). Catalog IDs (`anthropic/claude-sonnet-5.5`) are decided by the edge; native IDs pass authorize to Python, where Python's pilot still leases, marks, and tickets them, and the edge still handles their settles and heartbeats.

## 2. The capability

### 2.1 Gateway requirements

The gateway declares one new boot capability at `POST /internal/gateway/boots` (`gateway_boot_register` and `_register_gateway_boot_sync` in `src/trusted_router/routes/internal/gateway.py`):

- `capabilities.messages_heartbeat: true`, sent only when `capabilities.usage_heartbeat: true` is also enabled.

Declaring `messages_heartbeat: true` commits the gateway to five behaviors:

1. Heartbeat every streaming `/v1/messages` authorization whose response has `stage_d.eligible: true`, sending seq 1 before the first client byte (`preHeader`), cadence heartbeats, monotone merged `message_start` and `message_delta` counts, and cache-exclusive cap checks with prompt overrun.
2. Accept `route_type: "messages"` (streaming and non-streaming) in the gateway's `billingv1` evaluator and `TerminalEnvelope` builder, and settle via `async-v1` when an authorization carries a live ticket and ordinary usage.
3. Fall back to the older settle wire whenever `cache_creation_1h_input_tokens > 0`, usage is estimated, or mid-stream error metadata (`error_type` or non-ordinary `finish_reason`) must be persisted.
4. Map every normal Anthropic `stop_reason` to a settle, never a refund.
5. Gate the declaration behind a gateway configuration flag so disabling the flag or rolling back the gateway release withdraws `messages_heartbeat` on boot registration.

### 2.2 Where the router and edge store and read it

- `src/trusted_router/schemas.py` (`GatewayBootCapabilities`): add `messages_heartbeat: StrictBool = False`. Existing `extra="ignore"` already lets older routers ignore it until upgraded.
- `src/trusted_router/storage_models.py` (`GatewayBoot`): add `declares_messages_heartbeat: bool = False`. `decode_auth_record` defaults absent fields on older stored boots to `False`.
- `src/trusted_router/routes/internal/gateway.py` (`_register_gateway_boot_sync`): set `declares_messages_heartbeat=bool(body.capabilities is not None and body.capabilities.messages_heartbeat)`.
- `src/trusted_router/storage.py`, `src/trusted_router/storage_gcp.py`, and `src/trusted_router/storage_postgres.py` (`observe_gateway_boot` in each): replace `declares_messages_heartbeat=record.declares_messages_heartbeat` on re-registration (never merge with `or`), so withdrawing the capability takes effect immediately, matching `test_gateway_boot_declarations_follow_the_latest_registration` (`tests/conformance/test_gateway_boot_semantics.py`).
- `src/trusted_router/routes/internal/gateway.py` (`_authorize_gateway_sync_impl`): set `boot_context["messages_heartbeat_declared"] = bool(boot is not None and boot.declares_messages_heartbeat)` and pass it to `_stage_d_eligibility_reason`, `_fastpath_admission`, and `_gateway_authorize_response`. `_gateway_authorize_response` passes `messages_declared=bool(boot_context["boot_verified"] and boot_context.get("messages_heartbeat_declared", False))` into `authorize_additions`, so an unverified or missing boot header never triggers `messages` snapshots or tickets.
- `fastpath/internal/store/boot.go` (`BootRecord`, `bootBody`, `parseBoot`, `ReadBoot`): add `DeclaresMessagesHeartbeat bool` (`json:"declares_messages_heartbeat"`). An absent JSON field decodes as `false`.
- `fastpath/internal/service/service.go` (`storeBoots.Boot`) and `fastpath/internal/edge/edge.go` (`Boot`): copy `DeclaresMessagesHeartbeat` from `store.BootRecord` onto `edge.Boot`.

### 2.3 How an old gateway stays wholly on Python

An older gateway omits `messages_heartbeat` at boot registration, so `declares_messages_heartbeat` is `False` in Spanner, Python, and Go.

- **Streaming `/v1/messages`:** When `route_type == "messages"` and `declares_messages_heartbeat` is false, `_stage_d_eligibility_reason` (`src/trusted_router/routes/internal/gateway.py`) and `StageDReasonOf` (`fastpath/internal/gwauth/stage_d.go`) return `"route"`, even if `stage_d_require_heartbeat_declaration` is false. Python writes no `pricing_snapshot` and answers `stage_d: {"eligible": false, "reason": "route"}`, byte-identical to today. `pilot_stream_reason` (`src/trusted_router/services/fastpath_frontdoor.py`) returns `"stream.stage_d:route"` (`pilot_reason` returns `"stream"`), so Python reserves synchronously with no lease. On the edge, `streamGate` (`fastpath/internal/edge/decide.go`) returns `PassStreamStageD + "route"` and passes the authorize to Python. As a belt-and-suspenders guard, `pilot_stream_reason` and `streamGate` also require both `declares_usage_heartbeat` and `declares_messages_heartbeat` unconditionally for `route_type == "messages"`.
- **`async-v1` tickets and snapshots:** `authorize_additions` (`src/trusted_router/services/async_settle.py`) and `asyncAdditions` (`fastpath/internal/gwauth/async.go`) require the router switch (`async_settle_messages_route`), a verified boot, and `declares_messages_heartbeat` when `route_type == "messages"`. An older gateway receives shape A (`{"async_eligible": false}`) with no snapshot and no ticket on both streaming and non-streaming `/v1/messages`. Its non-streaming `/v1/messages` traffic keeps today's exact leased behavior without tickets.

## 3. What the router, the owner, and the edge each learn

### 3.1 The owner, auditor, and edge heartbeat evaluator (no code changes)

- **Owner (`fastpath/internal/owner/requests.go`, `fastpath/internal/record/hold_usage.go`):** `Admission`, `Lease.HeartbeatWith`, `Lease.SettleWithEndpoint`, and `Counts` do not inspect `route_type`. Monotonicity, ceiling enforcement, snapshot reaping, and settle accounting already work identically for `/v1/messages`.
- **Auditor (`fastpath/internal/auditor/settlerows.go`, `fastpath/internal/auditor/compare_record.go`):** `route_type` is carried through as an opaque string on the generation and benchmark payloads. No code changes are needed.
- **Edge heartbeats (`fastpath/internal/edgeheartbeat/parse.go`, `row.go`, `verdict.go`, `fastpath/internal/edge/heartbeat.go`, `fastpath/internal/edge/heartbeat_compare.go`):** `ParseRequest`, `ParseRow`, `EvaluatePreOwner`, `EvaluatePure`, `ProviderInputExcludesCache`, `NormalizedDeliveredPrompt`, `DeliveredUsageChargeMicrodollars`, `PromptOverrunMicrodollars`, `StageDCeilingMicrodollars`, `ClampedRunningMicro`, `handleHeartbeat`, and `compare` never branch on `route_type`. They already implement Anthropic and reseller cache-exclusive pricing and prompt overrun. Only vectors and tests are added.

### 3.2 The router (Python)

- **Switches (`src/trusted_router/config.py`, `scripts/deploy/rollout.sh`):** Add three boolean settings, all defaulting to `False`:
  - `stage_d_messages_enabled` (`TR_STAGE_D_MESSAGES_ENABLED`): lets declaring gateways' `/v1/messages` streams enter Stage D and Python's lease cohort.
  - `async_settle_messages_route` (`TR_ASYNC_SETTLE_MESSAGES_ROUTE`): enables `async-v1` snapshots, tickets, and fresh settles for `"messages"`.
  - `fastpath_edge_messages_streams` (`TR_FASTPATH_EDGE_MESSAGES_STREAMS`): lets the Go edge answer `/v1/messages` streaming authorizes instead of shadow-comparing and passing them.
- **Edge policy (`src/trusted_router/edge_policy.py`, `src/trusted_router/services/edge_policy_publisher.py`):** Add four optional true-only fields (absent when off, `false` and `null` refused, so dormant canonical bytes stay identical to today):
  - Top-level `stage_d_messages_enabled` on `EdgePolicyV1`, published in `settings_facts` when `settings.stage_d_messages_enabled` is true. Keeping this top-level avoids changing `EdgeStageD` and the hourly routing snapshot's `StageDSetting`.
  - Top-level `fastpath_edge_messages_streams` on `EdgePolicyV1`, published in `settings_facts` only when `settings.fastpath_edge_messages_streams`, `settings.stage_d_messages_enabled`, and `edge_streams_on(settings)` are all true.
  - `messages_route` on `EdgeAsyncSettle` (published in `settings_facts`) and on `EdgeSettles` (published in `edge_settles`), mirroring `decide_route` whenever `settings.async_settle_messages_route` is true.
- **Admission and Stage D (`src/trusted_router/routes/internal/gateway.py`, `src/trusted_router/services/fastpath_frontdoor.py`):**
  - `_stage_d_eligibility_reason`: accept `messages_enabled: bool = False` and `messages_heartbeat_declared: bool = False`; allow `route_type == "messages"` when both are true, else return `"route"`.
  - `_authorize_gateway_sync_impl`: pass `settings.stage_d_messages_enabled` and `boot_context["messages_heartbeat_declared"]` into `_stage_d_eligibility_reason`, pass `messages_heartbeat_declared` into `_fastpath_admission` (for `route_type == "messages"`, require `heartbeat_declared and messages_heartbeat_declared`), and pass it into `_gateway_authorize_response`.
  - `pilot_stream_reason` and `pilot_reason` (`fastpath_frontdoor.py`): unchanged signature when `_authorize_gateway_sync_impl` passes `heartbeat_declared=(boot_heartbeat and (route_type != "messages" or boot_messages_heartbeat))`.
- **Tickets, snapshots, settles, and counts:**
  - `src/trusted_router/billing_snapshot.py`: extend `exclusion` (with `allow_messages: bool = True`) and `TerminalEnvelope.route_type` literal to accept `"messages"` (streaming and non-streaming). In `src/trusted_router/services/async_settle_shadow_cohort_runtime.py` (`map_requested_facts`), pass `allow_messages=False` so retained shadow cohorts are unaffected.
  - `src/trusted_router/async_settle_ticket.py` (`TicketClaims`) and `src/trusted_router/routes/internal/fastpath_async_ticket.py` (`EdgeTicketRequest`): add `"messages"` to the `route_type` literal.
  - `src/trusted_router/services/async_settle.py`: in `authorize_additions`, accept `messages_declared: bool = False` and allow `body.route_type == "messages"` when `settings.async_settle_messages_route` and `messages_declared` are both true; in `edge_ticket`, refuse `body.route_type == "messages"` with reason `"messages_route_off"` when `not settings.async_settle_messages_route`; add `"stop_sequences"`, `"thinking"`, and `"metadata"` to `ORDINARY_PARAMETERS`.
  - `src/trusted_router/services/async_settle_handler.py` (`_handle`): mirror the `decide` switch gate by setting `excluded = "unsupported_route"` on non-synchronous fresh accepts when `claims.route_type == "messages"` and `not settings.async_settle_messages_route`, while duplicates and `sync` fallback still reconcile existing intents.
  - `src/trusted_router/services/shape_counts.py`: add `"messages"` to `ASYNC_ROUTES` (`ROUTES` already includes `"messages"`).
- **Heartbeats and older-wire settles:** `_heartbeat_gateway_sync`, `_settle_gateway_authorization` (`gateway.py`), `evaluate_heartbeat_pure`, `heartbeat_gateway_atomic` (`storage_gcp_stage_d.py`), `apply_frozen_settle` (`services/settle_outbox_apply.py`), and `settle` (`services/fastpath_marked.py`) already handle `"messages"` with no changes.

### 3.3 The edge (Go)

- **Edge policy (`fastpath/internal/routingsnapshot/edgepolicy.go`):** Add optional true-only `StageDMessagesEnabled` and `FastpathEdgeMessagesStreams` to `EdgePolicy`, and optional true-only `MessagesRoute` to `AsyncSettle` and `EdgeSettles`. Validate absent-when-off in `EdgePolicy.validate`, `AsyncSettle.validate`, and `EdgeSettles.validate`, with accessors matching `EdgeStreams` and `SupportsDecide`. `StageDSetting` in `fastpath/internal/routingsnapshot/snapshot.go` stays unchanged.
- **Authorize, Stage D, and shadow:**
  - `fastpath/internal/gwauth/staged.go` (`StageDSettings`): add `MessagesEnabled bool`.
  - `fastpath/internal/gwauth/stage_d.go` (`StageDRequest`, `StageDReasonOf`): add `BootDeclaresMessagesHeartbeat bool`; allow `"messages"` when `s.MessagesEnabled && q.BootDeclaresMessagesHeartbeat`, else return `"route"`.
  - `fastpath/internal/gwauth/async.go` (`AsyncRequest`, `asyncAdditions`, `ordinaryParameters`): add `BootDeclaresMessagesHeartbeat bool` to `AsyncRequest`; allow `"messages"` in `asyncAdditions` when `in.Policy.MessagesRoute` is true and `r.BootDeclaresMessagesHeartbeat` is true; add `"stop_sequences"`, `"thinking"`, and `"metadata"` to `ordinaryParameters`.
  - `fastpath/internal/edge/decide.go` (`Decide`, `streamGate`, `streamStageD`): wire `StageDMessagesEnabled` and `Boot.DeclaresMessagesHeartbeat` into `StageDReasonOf`, `streamGate`, `streamStageD`, and `AsyncRequest`. In `Decide`, add a decision gate right beside `PassHostedDecideOff` and `darkStream` for streaming `route_type == "messages"` when `FastpathEdgeMessagesStreams` is absent: undeclared boots still stop at `streamGate` (`stream.stage_d:route`), native Anthropic IDs still report `evaluate.pass`, and eligible catalog-ID `/v1/messages` streams compose `out.shadowOnly` for `fastpath/internal/edge/shadow_full.go` while passing the authorize to Python until the edge switch turns on. `ticketRequestOf` (`fastpath/internal/edge/ticket.go`) already forwards `RouteType` and `Streamed` and needs no change.
  - `fastpath/internal/routingsnapshot/evaluate.go` (`StageDInputs`, `StageDReason`) and `fastpath/internal/edge/shadow.go` (`stageDOf`): add `MessagesEnabled bool` to `StageDInputs`, allow `"messages"` in `StageDReason` when true, and vary `&in.MessagesEnabled` as unknown in `stageDOf` so the routing-snapshot shadow never reports false `differ` when Python accepts a declaring gateway's stream.
- **Settle and price:**
  - `fastpath/internal/billingv1/types.go` (`TerminalEnvelope`): add `messages` to the `route_type` literal tag.
  - `fastpath/internal/billingv1/evaluate.go` (`RequireEligible`): allow `c.RouteType == "messages"` (streaming and non-streaming).
  - `fastpath/internal/asyncsettle/reason.go`: add `ReasonMessagesOff` (`"messages_off"`).
  - `fastpath/internal/asyncsettle/price.go` (`Rules`, `Read`, `validTicketClaims`): add `Messages bool` to `Rules`; allow `"messages"` in `validTicketClaims`; return `ReasonMessagesOff` in `Read` when `claims.RouteType == "messages" && !rules.Messages`.
  - `fastpath/internal/asyncsettle/record.go` (`validSettle`): allow `"messages"` (streaming and non-streaming).
  - `fastpath/internal/edge/settle.go` (`settleRulesOf`): set `Messages: rules.MessagesRoute != nil && *rules.MessagesRoute`.

### 3.4 Vectors, corpus, and tests pinning Go and Python

| Area | Vector / fixture files | Tests pinning Go against Python |
|---|---|---|
| Boot capability | `src/trusted_router/storage_models.py` | `tests/test_gateway_boot.py`, `tests/conformance/test_gateway_boot_semantics.py` (`test_gateway_boot_declarations_follow_the_latest_registration`), `fastpath/internal/store/boot_test.go` |
| Edge policy | `scripts/fastpath/edge_policy_vectors.py` -> `fastpath/testdata/edge_policy_streams_v1.json`, `edge_policy_settles_v1.json`, `edge_policy_v1.body.json` | `fastpath/internal/routingsnapshot/edgepolicy_test.go` (optional fields absent when off, `false`/`null` refused) |
| Authorize, Stage D, `async-v1` | `scripts/fastpath/authorize_vectors.py` -> `fastpath/testdata/authorize_cases_v1.json`, `authorize_async_cases_v1.json` | `tests/test_fastpath_authorize_vectors.py`, `tests/test_stage_d_authorize.py`, `tests/test_fastpath_streams_cohort.py`, `fastpath/internal/gwauth/stage_d_test.go`, `async_test.go`, `compose_test.go`, `fastpath/internal/edge/decide_test.go`, `streams_test.go`, `fastpath/internal/routingsnapshot/native_ids_test.go` |
| `billingv1` and pricing | `tests/fixtures/async_settlement/billing_v1.json` | `tests/test_billing_snapshot.py`, `tests/test_async_settle_settle_branches.py` (add `"messages"` to `ASYNC_ROUTES`, keep `SYNC_ONLY` for `cache_creation_1h`), `tests/test_resold_claude_cache_accounting.py`, `fastpath/internal/billingv1/fixture_test.go` |
| Edge settle and full record | `scripts/fastpath/async_settle_vectors.py` -> `fastpath/testdata/async_settle_bodies_v1.json`; `scripts/fastpath/edge_settle_vectors.py` -> `fastpath/testdata/edge_settles_v1.json` | `tests/test_fastpath_async_settle_vectors.py`, `tests/test_fastpath_edge_settle_vectors.py`, `fastpath/internal/asyncsettle/price_test.go`, `record_test.go`, `fastpath/internal/edge/settle_test.go` |
| Heartbeats and whole streams | `scripts/fastpath/edge_heartbeat_vectors.py` -> `fastpath/testdata/edge_heartbeats_v1.json` | `tests/test_fastpath_edge_heartbeat_vectors.py`, `tests/test_stage_d_heartbeat.py`, `tests/test_stage_d_pricing.py`, `fastpath/internal/edgeheartbeat/vectors_test.go`, `fastpath/internal/edge/heartbeat_test.go`, `fastpath/internal/owner/streams_test.go`, `fastpath/internal/service/service_test.go` |
| Terminal corpus | `tests/terminal_corpus/async_v1_cases.py`, `async_v1_answers.jsonl`, `older.py`, `observed.py` | `tests/test_terminal_corpus_async_v1_cases.py`, `tests/test_terminal_corpus_async_v1_answers.py`, `tests/test_terminal_corpus_older.py`, `tests/test_terminal_corpus_observed.py` |

Whole-stream tests in `fastpath/internal/service/service_test.go` and `fastpath/internal/owner/streams_test.go` pin five `/v1/messages` scenarios end to end: (a) normal stream with `message_start` cache-exclusive tokens plus `message_delta` output; (b) cache-exclusive prompt overrun above the estimate; (c) mid-stream SSE error settled on the older wire; (d) abandoned stream reaped at its last heartbeat snapshot; and (e) `cache_creation_1h_input_tokens > 0` settled on the older wire from frozen `pricing_snapshot`.

## 4. Increments, switches, way back, and section 8.1 gates

Every increment merges switched off and deploys to every serving process before the next turns on. Go readers always deploy and pin on every fastpath node before Python can publish any new edge policy member because `ParseEdgePolicy` (`fastpath/internal/routingsnapshot/edgepolicy.go`) rejects unknown members.

| # | Increment | Deploy order | Switch | Way back |
|---|---|---|---|---|
| 1 | Boot capability `messages_heartbeat` storage and reads (section 2.2) | Router, then Go nodes | None (passive storage; nothing gates on it yet) | Revert; unknown capability fields are ignored by `GatewayBootCapabilities` and `parseBoot` |
| 2 | Go edge readers for policy, Stage D, `billingv1`, `asyncsettle`, and shadow (section 3.3) | Go on every node, pinned before increment 3 turns on | Absent edge policy fields | Revert Go pin while increment 3 switches stay off |
| 3 | Python switches, edge policy publisher, Stage D, `async-v1`, vectors, and corpus (sections 3.2 and 3.4) | Router, all three switches `false` in `scripts/deploy/rollout.sh` | `TR_STAGE_D_MESSAGES_ENABLED`, `TR_ASYNC_SETTLE_MESSAGES_ROUTE`, `TR_FASTPATH_EDGE_MESSAGES_STREAMS` (all `false`) | Keep switches off; never revert below increments 2 and 3 while any leased `/v1/messages` stream or `"messages"` ticket is open |
| 4 | Gateway release implementing section 2.1 behind a gateway flag (external repository) | Gateway rollout with flag off, verified on excluded probe workspace (`src/trusted_router/fastpath_enabler.py` excludes probe and monitor workspaces from leases and marks) | Gateway `messages_heartbeat` flag | Disable gateway flag or roll back gateway release; boot registration withdraws `messages_heartbeat`, keeping its `/v1/messages` streams on Python |
| 5a | Router leases and tickets `/v1/messages`; Go edge compares in full shadow | Turn on `TR_STAGE_D_MESSAGES_ENABLED=true` and `TR_ASYNC_SETTLE_MESSAGES_ROUTE=true` (keep `TR_FASTPATH_EDGE_MESSAGES_STREAMS=false`), then enable gateway flag on canary gateways, then fleet | `TR_STAGE_D_MESSAGES_ENABLED`, `TR_ASYNC_SETTLE_MESSAGES_ROUTE`, gateway flag | Turn off gateway flag (per-gateway) or flip the two router switches `false` (in-flight leased streams finish cleanly on their lease) |
| 5b | Go edge answers `/v1/messages` streaming authorizes | After gate below passes, turn on `TR_FASTPATH_EDGE_MESSAGES_STREAMS=true` | `TR_FASTPATH_EDGE_MESSAGES_STREAMS` | Set `TR_FASTPATH_EDGE_MESSAGES_STREAMS=false`; edge stops answering within 60 s policy TTL |

### Joining the gates of `docs/design/fast-admission-terminals.md`, section 8.1

- **Before increment 5a starts:** Run the full synthetic match on the gated commits (corpus, calendar, faults, and model guards), including the new `/v1/messages` cases in `tests/terminal_corpus/async_v1_cases.py`, `fastpath/testdata/`, and `fastpath/internal/service/service_test.go`.
- **Gate between increment 5a and increment 5b (match plus a day that counts):** While increment 5a runs, Python leases and marks declaring gateways' `/v1/messages` streams under the existing mark shares, issues `"messages"` tickets, and exercises steps 8, 11, 12, and 14 (and their 1% held-back references) on real `/v1/messages` traffic, while `shadow_full.go` compares Go's composed authorize decisions byte-for-byte against Python's. The gate requires one 24-hour day that counts closed off with `scripts/fastpath/comparison_day.py` and `scripts/fastpath/close_off.py`:
  1. At least 1,000 `/v1/messages` streams (and their settles and heartbeats) compared across the 24 hours.
  2. Zero unexplained differences across auditor record comparison, edge authorize full shadow (`shadow_full.go`), edge settle comparison, owner heartbeat rules comparison, and edge heartbeat comparison.
  3. Zero uncovered `/v1/messages` shape signatures in `tests/terminal_corpus/observed.py` across the day's `shape_counts` lines (extending the 7-day baseline before cut-over).
  4. No section 4.6 alert paged and no latency bound exceeded.
- **After increment 5b turns on:** Hold one 24-hour day that counts with `TR_FASTPATH_EDGE_MESSAGES_STREAMS=true` under the same scripts and the existing 1% held-back references before calling step 15 complete.
- **Rollback floor:** Never revert router or Go code below increments 2 and 3 until no leased `/v1/messages` stream and no `"messages"` `async-v1` ticket can remain open (hold life of 2 hours 20 minutes plus grace and drain overdue allowance). Never revert past marked-row readers while marked rows exist (`docs/design/fast-admission-terminals.md`, section 4.1).

## 5. What stays out and open questions

### 5.1 What stays out

- **`cache_creation_1h_input_tokens` on `async-v1` and heartbeats.** Stays on the older settle wire priced from frozen `pricing_snapshot`; heartbeats price 1-hour writes inside `cache_creation_input_tokens` at 1.25x.
- **Native Anthropic model ID resolution on the Go edge.** `fastpath/internal/routingsnapshot/evaluate.go` continues passing `native_model_id_targets` to Python, where Python's leased pilot already admits, marks, and tickets them.
- **`stream_open_heartbeat` for `/v1/messages`.** Unchanged from `docs/design/fast-admission-streams.md`, section 9.
- **Other routes and exclusions.** The direct router `/v1/messages` handler (`src/trusted_router/routes/inference.py`, `src/trusted_router/provider_streaming.py`), AWS and Azure planes, strict-cap, BYOK, markup, and receipt-fee exclusions, and Stage C (no row) stay out of step 15.

### 5.2 Decisions

1. **Non-streaming `/v1/messages` on `async-v1`:** Should `async_settle_messages_route` enable `async-v1` tickets for both streaming and non-streaming `/v1/messages`, or streaming only?
   - *Decided:* Both, gated on `async_settle_messages_route` and `messages_heartbeat`. Non-streaming `/v1/messages` is already leased and `billing_snapshot.py` has no streaming restriction, so treating both alike avoids a split rule.
2. **1-hour cache writes (`cache_creation_1h_input_tokens`):** Should step 15 keep `billingv1`, `GatewayHeartbeatUsage`, and `record.Counts` unchanged and fall back to the older wire when `cache_creation_1h_input_tokens > 0`, or bump them to v2 now?
   - *Decided:* Keep v1 and fall back to the older wire. Marked rows still settle through the lease using frozen `pricing_snapshot` with no catalog lookup, and step 15 avoids a cross-repo schema bump.
3. **Messages `requested_parameters` (`stop_sequences`, `thinking`, `metadata`):** Should the router and edge add those names to `ORDINARY_PARAMETERS` and `ordinaryParameters`, or require the gateway to normalize them to `stop` and `reasoning`?
   - *Decided:* Add `stop_sequences`, `thinking`, and `metadata` to both `ORDINARY_PARAMETERS` and `ordinaryParameters` (and let the gateway normalize `thinking` to `reasoning` and `stop_sequences` to `stop`), so neither spelling drops `/v1/messages` tickets, while keeping `_ROUTE_TYPES_DESCRIBED_BY_REQUESTED_PARAMETERS` unchanged.
4. **Native Anthropic model IDs on the Go edge:** Should step 15 teach `fastpath/internal/routingsnapshot/evaluate.go` to resolve `native_model_id_targets`, or leave them passing to Python's leased pilot?
   - *Decided:* Leave them passing to Python's leased pilot in step 15 and measure the native-ID share on `/v1/messages` first. Python's pilot already leases, marks, and tickets them, and the edge still handles their settles and heartbeats without churning the routing snapshot format.
5. **Minimum volume for the counted day:** Should the gate between increments 5a and 5b require the full 1,000 `/v1/messages` streams in 24 hours from section 8.1, or allow a lower count if `/v1/messages` volume is lower?
   - *Decided:* Keep the 1,000-stream floor from section 8.1. If a single canary gateway does not reach 1,000 `/v1/messages` streams in 24 hours, enable `messages_heartbeat` across enough gateways in increment 5a to reach 1,000 before turning on `TR_FASTPATH_EDGE_MESSAGES_STREAMS`.
