package edgeheartbeat

import (
	"errors"
	"math/big"
	"net/http"
	"strings"

	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
)

const (
	tokensPerMillion       int64 = 1_000_000
	standardPriceMarkupBps int64 = 550
	sakanaProvider               = "sakana"
	sakanaFuguModelID            = "sakana-ai/fugu-ultra-v1.1"
	azureProvider                = "azure"
	azureClaudeOpus56            = "anthropic/claude-opus-5.6"
	azureClaudeSonnet56          = "anthropic/claude-sonnet-5.6"
)

var (
	bigTokensPerMillion = big.NewInt(tokensPerMillion)
	bigHalfMillion      = big.NewInt(tokensPerMillion / 2)
	bigTenThousand      = big.NewInt(10_000)
	bigStandardDenom    = big.NewInt(10_000 + standardPriceMarkupBps)
)

// Reason constants matching Python's pre-owner heartbeat refusal reasons.
const (
	ReasonHeartbeatsDisabled   = "heartbeats_disabled"
	ReasonUnknownAuthorization = "unknown_authorization"
	ReasonBootNotAccepted      = "boot_not_accepted"
	ReasonOutOfCohort          = "out_of_cohort"
	ReasonBadStartedAt         = "bad_started_at"
	ReasonBadUsage             = "bad_usage"
	ReasonAlreadyTerminal      = "already_terminal"
	ReasonEndpointMismatch     = "endpoint_mismatch"
	ReasonUsageExceedsCap      = "usage_exceeds_cap"
)

// PassCause names why EvaluatePreOwner cannot produce a verdict and the edge
// must pass the heartbeat through without counting a difference.
type PassCause string

const (
	PassNone          PassCause = ""
	PassBootUnread    PassCause = "boot_unread"
	PassBootUnchecked PassCause = "boot_unchecked"
	PassUsageOverflow PassCause = "usage_overflow"
)

// BootState is the edge's boot signature check outcome on the request.
type BootState int

const (
	BootAbsent BootState = iota
	BootInvalid
	BootUnread
	BootUnchecked
	BootVerified
)

// BootCheck carries the edge's boot verification result and header kid.
type BootCheck struct {
	State BootState
	Kid   string
}

// EndpointLookup reads the catalog's (provider slug, router model id) for an
// endpoint id (from the routing snapshot). Nil means no catalog lookup.
type EndpointLookup func(endpointID string) (provider, modelID string, ok bool)

// Env holds the live control-plane facts EvaluatePreOwner reads beside the row.
type Env struct {
	HeartbeatEnabled bool
	TypedRecords     bool
	Lookup           EndpointLookup
}

// Verdict is the edge's pre-owner heartbeat verdict. NeedsOpenRow is true for
// refusals that Python evaluates only after confirming the row is not settled.
type Verdict struct {
	Accepted       bool
	NeedsOpenRow   bool
	Status         int
	Reason         string
	Seq            int64
	CapMicro       int64
	RunningMicro   *big.Int
	ClampedRunning int64
}

// EndpointProviderAndModel matches catalog.endpoint_provider_and_model: look up
// the endpoint in the catalog first, else parse "<model_id>@<provider>/<tier>"
// using rpartition("@") and partition("/").
func EndpointProviderAndModel(lookup EndpointLookup, endpointID string) (provider, modelID string, ok bool) {
	if lookup != nil {
		if p, m, found := lookup(endpointID); found {
			return p, m, true
		}
	}
	at := strings.LastIndexByte(endpointID, '@')
	if at <= 0 {
		return "", "", false
	}
	modelID = endpointID[:at]
	tail := endpointID[at+1:]
	slash := strings.IndexByte(tail, '/')
	if slash <= 0 || slash+1 >= len(tail) {
		return "", "", false
	}
	provider = tail[:slash]
	return provider, modelID, true
}

// SelectedEndpointIdentity matches storage_gcp_stage_d.selected_endpoint_identity:
// catalog lookup, then endpoint-id fallback, then the authorization row's own
// provider and model_id as last resort.
func SelectedEndpointIdentity(lookup EndpointLookup, rowProvider, rowModelID, endpointID string) (provider, modelID string) {
	if p, m, ok := EndpointProviderAndModel(lookup, endpointID); ok {
		return p, m
	}
	return rowProvider, rowModelID
}

// ProviderInputExcludesCache matches provider_contracts.provider_input_excludes_cache.
func ProviderInputExcludesCache(providerSlug, modelID string) bool {
	if providerSlug == "anthropic" {
		return true
	}
	if providerSlug == azureProvider && (modelID == azureClaudeOpus56 || modelID == azureClaudeSonnet56) {
		return true
	}
	return (providerSlug == "amazon-bedrock" || providerSlug == "google-vertex") &&
		strings.HasPrefix(modelID, "anthropic/")
}

// NormalizedDeliveredPrompt matches storage_gcp_stage_d.normalized_delivered_prompt:
// returns (uncached_input, total_prompt) using exact integer arithmetic.
func NormalizedDeliveredPrompt(provider, modelID string, usage IntCounts) (uncached, totalPrompt *big.Int) {
	reported := big.NewInt(usage.InputTokens)
	cached := big.NewInt(usage.CacheReadInputTokens)
	created := big.NewInt(usage.CacheCreationInputTokens)
	if cached.Sign() != 0 || created.Sign() != 0 {
		if ProviderInputExcludesCache(provider, modelID) {
			total := new(big.Int).Add(reported, cached)
			total.Add(total, created)
			return reported, total
		}
		rem := new(big.Int).Sub(reported, cached)
		rem.Sub(rem, created)
		if rem.Sign() < 0 {
			rem = big.NewInt(0)
		}
		return rem, reported
	}
	return reported, reported
}

// UsageExceedsAuthorizedTokens matches
// storage_gcp_stage_d._usage_exceeds_authorized_tokens.
func UsageExceedsAuthorizedTokens(row *Row, usage IntCounts, selectedEndpointID string, lookup EndpointLookup) bool {
	if row == nil || row.StageDPromptTokens == nil || row.StageDMaxOutputTokens == nil {
		return true
	}
	provider, modelID := SelectedEndpointIdentity(lookup, row.Provider, row.ModelID, selectedEndpointID)
	_, totalPrompt := NormalizedDeliveredPrompt(provider, modelID, usage)
	promptLimit := big.NewInt(*row.StageDPromptTokens)
	outputLimit := big.NewInt(*row.StageDMaxOutputTokens)
	authorizedPrompt := totalPrompt
	if promptLimit.Cmp(authorizedPrompt) < 0 {
		authorizedPrompt = promptLimit
	}
	used := new(big.Int).Add(authorizedPrompt, big.NewInt(usage.OutputTokens))
	budget := new(big.Int).Add(promptLimit, outputLimit)
	return used.Cmp(budget) > 0
}

func tokenCostMicrodollars(tokens, rate *big.Int) *big.Int {
	raw := new(big.Int).Mul(tokens, rate)
	if raw.Sign() <= 0 {
		return big.NewInt(0)
	}
	raw.Add(raw, bigHalfMillion)
	return raw.Quo(raw, bigTokensPerMillion)
}

// EndpointCostMicrodollarsFromCandidate matches
// stage_d.endpoint_cost_microdollars_from_candidate for delivered heartbeat
// usage (cache_creation_1h_tokens is 0).
func EndpointCostMicrodollarsFromCandidate(
	c PricingCandidate,
	inputTokens, outputTokens, cacheReadTokens, cacheCreationTokens, priceTierInputTokens *big.Int,
) (*big.Int, error) {
	if c.Rounding != pricingRounding {
		return nil, errors.New("unsupported Stage D pricing rounding")
	}
	totalPrompt := new(big.Int).Add(inputTokens, cacheReadTokens)
	totalPrompt.Add(totalPrompt, cacheCreationTokens)
	tierPrompt := totalPrompt
	if priceTierInputTokens != nil && priceTierInputTokens.Sign() > 0 && priceTierInputTokens.Cmp(totalPrompt) <= 0 {
		tierPrompt = priceTierInputTokens
	}
	var rates PricingRates
	hasRates := false
	if c.HasTiers && len(c.Tiers) > 0 {
		for _, tier := range c.Tiers {
			if tier.MaxPromptTokens == nil || tierPrompt.Cmp(big.NewInt(*tier.MaxPromptTokens)) <= 0 {
				rates = tier.Rates
				hasRates = true
				break
			}
		}
		if !hasRates {
			rates = c.Tiers[len(c.Tiers)-1].Rates
			hasRates = true
		}
	} else if c.HasRates {
		rates = c.Rates
		hasRates = true
	}
	if !hasRates {
		return nil, errors.New("malformed Stage D pricing rates")
	}

	reqFee := big.NewInt(c.RequestFeeMicro)
	inRate := big.NewInt(rates.InputMicroPerMillion)
	outRate := big.NewInt(rates.OutputMicroPerMillion)
	cachedRate := big.NewInt(rates.CachedInputMicroPerMillion)
	createRate := big.NewInt(rates.CacheCreationMicroPerMillion)

	cost := new(big.Int).Set(reqFee)
	cost.Add(cost, tokenCostMicrodollars(inputTokens, inRate))
	cost.Add(cost, tokenCostMicrodollars(outputTokens, outRate))
	cost.Add(cost, tokenCostMicrodollars(cacheReadTokens, cachedRate))
	cost.Add(cost, tokenCostMicrodollars(cacheCreationTokens, createRate))

	positive := reqFee.Sign() > 0 ||
		(inputTokens.Sign() > 0 && inRate.Sign() > 0) ||
		(outputTokens.Sign() > 0 && outRate.Sign() > 0) ||
		(cacheReadTokens.Sign() > 0 && cachedRate.Sign() > 0) ||
		(cacheCreationTokens.Sign() > 0 && createRate.Sign() > 0)
	if !positive {
		return big.NewInt(0), nil
	}
	if cost.Cmp(bigOne) < 0 {
		return big.NewInt(1), nil
	}
	return cost, nil
}

// SignedReceiptPriceMicrodollars matches pricing.signed_receipt_price_microdollars.
func SignedReceiptPriceMicrodollars(standardPrice *big.Int, totalFeeBps int64) (*big.Int, error) {
	if standardPrice == nil || standardPrice.Sign() < 0 {
		return nil, errors.New("standard price must be non-negative")
	}
	if totalFeeBps < standardPriceMarkupBps {
		return nil, errors.New("total fee cannot be below the standard fee")
	}
	if standardPrice.Sign() == 0 {
		return big.NewInt(0), nil
	}
	feeFactor := new(big.Int).Add(bigTenThousand, big.NewInt(totalFeeBps))
	num := new(big.Int).Mul(standardPrice, feeFactor)
	num.Add(num, new(big.Int).Sub(bigStandardDenom, bigOne))
	return num.Quo(num, bigStandardDenom), nil
}

// AppMarkupMicrodollars matches app_markup_billing.app_markup_microdollars.
func AppMarkupMicrodollars(baseCost *big.Int, markupBps int64) *big.Int {
	if baseCost == nil || markupBps <= 0 {
		return big.NewInt(0)
	}
	num := new(big.Int).Mul(baseCost, big.NewInt(markupBps))
	return num.Quo(num, bigTenThousand)
}

// DeliveredUsageChargeMicrodollars matches
// storage_gcp_stage_d.delivered_usage_charge_microdollars.
func DeliveredUsageChargeMicrodollars(
	row *Row, provider, modelID, endpointID string, usage IntCounts,
) (*big.Int, error) {
	if row == nil || row.PricingSnapshot == nil {
		return nil, errors.New("missing pricing snapshot")
	}
	if row.BillingSnapshotEligible {
		if provider != sakanaProvider || modelID != sakanaFuguModelID {
			usage.PriceTierInputTokens = 0
		}
	}
	cand, ok := row.PricingSnapshot.ByEndpoint[endpointID]
	if !ok {
		return nil, errors.New("selected endpoint is absent from the Stage D pricing document")
	}
	uncached, _ := NormalizedDeliveredPrompt(provider, modelID, usage)
	var priceTier *big.Int
	if usage.PriceTierInputTokens != 0 {
		priceTier = big.NewInt(usage.PriceTierInputTokens)
	}
	charge, err := EndpointCostMicrodollarsFromCandidate(
		cand,
		uncached,
		big.NewInt(usage.OutputTokens),
		big.NewInt(usage.CacheReadInputTokens),
		big.NewInt(usage.CacheCreationInputTokens),
		priceTier,
	)
	if err != nil {
		return nil, err
	}
	if row.ReceiptFeeBasisPoints > 0 {
		charge, err = SignedReceiptPriceMicrodollars(charge, row.ReceiptFeeBasisPoints)
		if err != nil {
			return nil, err
		}
	}
	if row.AppMarkupBasisPoints > 0 {
		charge = new(big.Int).Add(charge, AppMarkupMicrodollars(charge, row.AppMarkupBasisPoints))
	}
	return charge, nil
}

// PromptOverrunMicrodollars matches
// storage_gcp_stage_d.prompt_overrun_microdollars.
func PromptOverrunMicrodollars(
	row *Row, provider, modelID, endpointID string, usage IntCounts,
) (*big.Int, error) {
	if row == nil || row.StageDPromptTokens == nil {
		return big.NewInt(0), nil
	}
	deliveredPrompt := usage
	deliveredPrompt.OutputTokens = 0
	deliveredPrompt.ReasoningTokens = 0
	authorizedPrompt := IntCounts{
		InputTokens: *row.StageDPromptTokens,
	}
	delivered, err := DeliveredUsageChargeMicrodollars(row, provider, modelID, endpointID, deliveredPrompt)
	if err != nil {
		return nil, err
	}
	authorized, err := DeliveredUsageChargeMicrodollars(row, provider, modelID, endpointID, authorizedPrompt)
	if err != nil {
		return nil, err
	}
	diff := new(big.Int).Sub(delivered, authorized)
	if diff.Sign() < 0 {
		return big.NewInt(0), nil
	}
	return diff, nil
}

// StageDCeilingMicrodollars matches
// storage_gcp_stage_d.stage_d_ceiling_microdollars.
func StageDCeilingMicrodollars(
	row *Row, provider, modelID, endpointID string, usage IntCounts,
) (*big.Int, error) {
	overrun, err := PromptOverrunMicrodollars(row, provider, modelID, endpointID, usage)
	if err != nil {
		return nil, err
	}
	return new(big.Int).Add(big.NewInt(row.EstimatedMicrodollars), overrun), nil
}

// ClampedRunningMicro returns min(runningMicro, capMicro), matching the clamped
// running total Python passes to the lease owner (gateway.py).
func ClampedRunningMicro(runningMicro *big.Int, capMicro int64) int64 {
	capBig := big.NewInt(capMicro)
	if runningMicro.Cmp(capBig) < 0 {
		return runningMicro.Int64()
	}
	return capMicro
}

// EvaluatePure matches storage_gcp_stage_d.evaluate_heartbeat_pure in exact
// check order.
func EvaluatePure(
	row *Row, seq *big.Int, selectedEndpointID string, usage IntCounts, stream bool, lookup EndpointLookup,
) Verdict {
	if row.Settled {
		return Verdict{Status: http.StatusConflict, Reason: ReasonAlreadyTerminal}
	}
	if row.PricingSnapshot == nil || row.StageDReason == gwauth.StageDLeasedNotStreaming || !stream {
		return Verdict{Status: http.StatusConflict, Reason: ReasonOutOfCohort, NeedsOpenRow: true}
	}
	if seq == nil || seq.Cmp(bigOne) < 0 || seq.Cmp(bigMaxInt64) > 0 {
		return Verdict{Status: http.StatusConflict, Reason: ReasonEndpointMismatch, NeedsOpenRow: true}
	}
	if UsageExceedsAuthorizedTokens(row, usage, selectedEndpointID, lookup) {
		return Verdict{Status: http.StatusConflict, Reason: ReasonUsageExceedsCap, NeedsOpenRow: true}
	}
	provider, modelID := SelectedEndpointIdentity(lookup, row.Provider, row.ModelID, selectedEndpointID)
	runningMicro, err := DeliveredUsageChargeMicrodollars(row, provider, modelID, selectedEndpointID, usage)
	if err != nil {
		return Verdict{Status: http.StatusConflict, Reason: ReasonEndpointMismatch, NeedsOpenRow: true}
	}
	ceilingMicro, err := StageDCeilingMicrodollars(row, provider, modelID, selectedEndpointID, usage)
	if err != nil {
		return Verdict{Status: http.StatusConflict, Reason: ReasonEndpointMismatch, NeedsOpenRow: true}
	}
	if runningMicro.Cmp(ceilingMicro) > 0 {
		return Verdict{Status: http.StatusConflict, Reason: ReasonUsageExceedsCap, NeedsOpenRow: true}
	}
	capMicro := row.EstimatedMicrodollars
	return Verdict{
		Accepted:       true,
		Status:         http.StatusOK,
		Seq:            seq.Int64(),
		CapMicro:       capMicro,
		RunningMicro:   runningMicro,
		ClampedRunning: ClampedRunningMicro(runningMicro, capMicro),
	}
}

// EvaluatePreOwner runs Python's full pre-owner heartbeat check chain in exact
// order (gateway.py heartbeat_gateway + _heartbeat_gateway_sync +
// evaluate_heartbeat_pure):
//  1. stage_d_heartbeat_enabled kill switch (503 heartbeats_disabled)
//  2. authorization exists (404 unknown_authorization)
//  3. boot header check (401 boot_not_accepted, or pass when unread/unchecked)
//  4. typed billing store check (409 out_of_cohort)
//  5. started_at_ms timestamp range check (400 bad_started_at)
//  6. leased counts_fit check (400 bad_usage)
//  7. evaluate_heartbeat_pure (settled, cohort/stream, seq range, token budget,
//     pricing snapshot & fee layers, prompt overrun ceiling, clamped total)
func EvaluatePreOwner(req *Request, row *Row, rowFound bool, boot BootCheck, env Env) (Verdict, PassCause) {
	if !env.HeartbeatEnabled {
		return Verdict{Status: http.StatusServiceUnavailable, Reason: ReasonHeartbeatsDisabled}, PassNone
	}
	if !rowFound || row == nil {
		return Verdict{Status: http.StatusNotFound, Reason: ReasonUnknownAuthorization}, PassNone
	}
	switch boot.State {
	case BootUnchecked:
		return Verdict{}, PassBootUnchecked
	case BootAbsent:
		return Verdict{Status: http.StatusUnauthorized, Reason: ReasonBootNotAccepted}, PassNone
	default:
		// Python checks stage_d_boot_kid equality before reading the boot row.
		if row.StageDBootKid == "" || boot.Kid != row.StageDBootKid {
			return Verdict{Status: http.StatusUnauthorized, Reason: ReasonBootNotAccepted}, PassNone
		}
		if boot.State == BootUnread {
			return Verdict{}, PassBootUnread
		}
		if boot.State != BootVerified {
			return Verdict{Status: http.StatusUnauthorized, Reason: ReasonBootNotAccepted}, PassNone
		}
	}
	if !env.TypedRecords {
		return Verdict{Status: http.StatusConflict, Reason: ReasonOutOfCohort}, PassNone
	}
	if !req.StartedAtValid() {
		return Verdict{Status: http.StatusBadRequest, Reason: ReasonBadStartedAt}, PassNone
	}
	counts, fits := req.CanonicalCounts().Fit()
	if !fits {
		if row.FastpathEnvelope != "" {
			return Verdict{Status: http.StatusBadRequest, Reason: ReasonBadUsage}, PassNone
		}
		return Verdict{}, PassUsageOverflow
	}
	return EvaluatePure(row, req.Seq, req.SelectedEndpointID, counts, req.Stream, env.Lookup), PassNone
}
