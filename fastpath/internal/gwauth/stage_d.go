package gwauth

// Stage D for a stream the edge composes (docs/design/fast-admission-streams.md
// sections 5 and 8): the reason Python's _stage_d_eligibility_reason gives
// (gateway.py), and, for a stream it lets in ("ok"), the frozen pricing
// document Python writes into the row (stage_d.endpoint_pricing_document,
// canonical_pricing_snapshot) and answers in the 200
// (_gateway_stage_d_payload).

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"slices"
	"strings"

	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
)

// StageDOK is the reason of a stream Stage D lets in: the enclave
// heartbeats it, and the row carries its pricing snapshot.
const StageDOK = "ok"

// StageDLeasedNotStreaming is the reason of a leased request that does not
// stream and froze its candidates' prices on its row
// (stage_d.NOT_STREAMING_SNAPSHOT_REASON).
const StageDLeasedNotStreaming = "leased_not_streaming"

// StageDLeasedMessages is the reason of a leased /v1/messages request that
// froze its candidates' prices on its row (stage_d.MESSAGES_SNAPSHOT_REASON).
const StageDLeasedMessages = "leased_messages"

// LeasedSnapshot reports whether reason names a leased request whose prices
// are frozen on the row without heartbeats (stage_d.LEASED_SNAPSHOT_REASONS).
func LeasedSnapshot(reason string) bool {
	return reason == StageDLeasedNotStreaming || reason == StageDLeasedMessages
}

// The pricing document's constants (stage_d.py).
const (
	pricingDocumentVersion = int64(1)
	priceHistoryVersion    = int64(1)
	pricingRounding        = "half_up_per_million"
)

// StageDRequest is what _stage_d_eligibility_reason reads of the request,
// its candidates and the boot, past the policy's settings.
type StageDRequest struct {
	WorkspaceID           string
	BootAccepted          bool // boot_context["boot_verified"]
	BootDeclaresHeartbeat bool // the boot's declares_usage_heartbeat
	Stream                bool // body.stream is true
	// RouteType is body.route_type, nil when absent (Python's None, which
	// is not a streaming route).
	RouteType *string
	// CreditsOnly: every candidate's usage type is Credits.
	CreditsOnly bool
	// StandardPricing: no custom or user model, no partner mode, no
	// additional cost and not native batch.
	StandardPricing bool
	ServiceTier     string // normalized, "" for none
	// TypedSettlement: a typed billing store writing typed records, which
	// the edge policy's async_settle.typed_records says.
	TypedSettlement bool
}

// IsChatOrResponsesRoute reports whether routeType, stripped as Python's
// Pydantic schema strips strings, is chat.completions or responses.
func IsChatOrResponsesRoute(routeType *string) bool {
	if routeType == nil {
		return false
	}
	rt := strip(*routeType)
	return rt == "chat.completions" || rt == "responses"
}

// IsMessagesRoute reports whether routeType, stripped as Python's Pydantic
// schema strips strings, is messages.
func IsMessagesRoute(routeType *string) bool {
	if routeType == nil {
		return false
	}
	return strip(*routeType) == "messages"
}

// StageDReasonOf is _stage_d_eligibility_reason (gateway.py), in its order,
// with the policy's settings (§4's stage_d object) and the request's facts.
// The edge reaches it only with an accepted boot and, for a stream past the
// request cohort, with credits-only candidates, standard pricing and no
// service tier, so those reasons are Python's here for completeness, and a
// request that is not a stream stops at not_streaming.
func StageDReasonOf(s StageDSettings, q StageDRequest) string {
	switch {
	case !s.EligibilityEnabled:
		return "stage_d_disabled"
	case len(s.PilotWorkspaces) > 0 && !slices.Contains(s.PilotWorkspaces, q.WorkspaceID):
		return "workspace_not_pilot"
	case !s.HeartbeatEnabled:
		return "heartbeats_disabled"
	case !q.BootAccepted:
		return "boot_not_accepted"
	case s.RequireHeartbeatDeclaration && !q.BootDeclaresHeartbeat:
		return "heartbeat_undeclared"
	case !q.Stream:
		return "not_streaming"
	case !IsChatOrResponsesRoute(q.RouteType):
		return "route"
	case !q.CreditsOnly:
		return "mixed_usage_type"
	case !q.StandardPricing:
		return "pricing_kind"
	case q.ServiceTier == "priority" || q.ServiceTier == "auto":
		return "service_tier"
	case !q.TypedSettlement:
		return "settlement_backend"
	default:
		return StageDOK
	}
}

// pricingSnapshot is a stream's frozen pricing for its candidates at the
// instant's unix seconds (the price epoch the estimate was priced at): the
// canonical text Python writes into the row's pricing_snapshot, and the
// candidates the 200's candidate_prices answers, which Python reads back
// from that text, so in its sorted key order. Every candidate must hold
// billing_pricing_snapshot's promise (one entry an endpoint, integers in
// int64 and not negative, version 1, half-up rounding), which the 200's
// candidate_cost_reporting then says; an error passes the request.
func pricingSnapshot(candidates []Candidate, at int64) (string, []any, error) {
	out := make([]any, len(candidates))
	seen := make(map[string]bool, len(candidates))
	for i, c := range candidates {
		epoch, ok := epochAt(c.Epochs, at)
		if !ok {
			return "", nil, composeErr("candidate %q has no price epoch at %d", c.EndpointID, at)
		}
		p := epoch.Price
		if p.EndpointID != c.EndpointID || seen[p.EndpointID] {
			return "", nil, composeErr("candidate %q's price names %q, or names it twice", c.EndpointID, p.EndpointID)
		}
		seen[p.EndpointID] = true
		if !pricingCandidateValid(p) {
			return "", nil, composeErr("candidate %q's price breaks the snapshot's promise", c.EndpointID)
		}
		out[i] = pricingCandidate(p)
	}
	text, err := pricingText(out)
	if err != nil {
		return "", nil, composeErr("the pricing snapshot: %v", err)
	}
	return text, out, nil
}

// tariffDigits is how much of a price's digest a row keeps (TARIFF_DIGITS in
// stage_d.py).
const tariffDigits = 12

// candidateTariffs is what a row that froze no prices has in their place: a
// fingerprint of each candidate's at the instant's unix seconds, one after the
// other (stage_d.tariffs). A release that no longer sells one tells by it whether
// the price that it knows is still this request's (stage_d.was_sold_at).
func candidateTariffs(candidates []Candidate, at int64) (string, error) {
	var out strings.Builder
	for _, c := range candidates {
		epoch, ok := epochAt(c.Epochs, at)
		if !ok {
			return "", composeErr("candidate %q has no price epoch at %d", c.EndpointID, at)
		}
		if epoch.Price.EndpointID != c.EndpointID {
			return "", composeErr("candidate %q's price names %q", c.EndpointID, epoch.Price.EndpointID)
		}
		text, err := pyjson.Canonical(pricingCandidate(epoch.Price))
		if err != nil {
			return "", composeErr("candidate %q's price: %v", c.EndpointID, err)
		}
		sum := sha256.Sum256(text)
		out.WriteString(hex.EncodeToString(sum[:])[:tariffDigits])
	}
	return out.String(), nil
}

// pricingText is the canonical text of candidates' frozen prices.
func pricingText(candidates []any) (string, error) {
	canonical, err := pyjson.Canonical(pyjson.Object{
		{Key: "candidates", Value: candidates},
		{Key: "kind", Value: "endpoint"},
		{Key: "v", Value: pricingDocumentVersion},
	})
	return string(canonical), err
}

// FrozenEndpoints are the endpoints that a row's pricing_snapshot has prices
// for, in its order. It has none unless the text is, to the byte, what both that
// admit a stream write. That is more than Python's settle asks of it
// (billing_pricing_snapshot in stage_d.py), which reads other spellings of the
// same prices too.
func FrozenEndpoints(snapshot string) []string {
	var document struct {
		Candidates []routingsnapshot.Price `json:"candidates"`
	}
	if json.Unmarshal([]byte(snapshot), &document) != nil {
		return nil
	}
	var endpoints []string
	var prices []any
	for _, p := range document.Candidates {
		if !pricingCandidateValid(p) || slices.Contains(endpoints, p.EndpointID) {
			return nil
		}
		endpoints, prices = append(endpoints, p.EndpointID), append(prices, pricingCandidate(p))
	}
	if text, err := pricingText(prices); err != nil || text != snapshot {
		return nil
	}
	return endpoints
}

// pricingCandidateValid is billing_pricing_snapshot's check of one
// candidate (stage_d.py): version and rounding, and every bound, fee and
// rate an integer from 0 to 2^63-1 (Go's int64 holds no more).
func pricingCandidateValid(p routingsnapshot.Price) bool {
	if p.PriceHistoryVersion != priceHistoryVersion || p.Rounding != pricingRounding || p.RequestFeeMicro < 0 ||
		!ratesValid(p.Rates) {
		return false
	}
	for _, t := range p.Tiers {
		if (t.MaxPromptTokens != nil && *t.MaxPromptTokens < 0) || !ratesValid(t.Rates) {
			return false
		}
	}
	return true
}

// pricingCandidate is endpoint_pricing_candidate's dict as
// parse_pricing_snapshot reads it back from the canonical text: its keys
// sorted.
func pricingCandidate(p routingsnapshot.Price) pyjson.Object {
	tiers := make([]any, len(p.Tiers))
	for i, t := range p.Tiers {
		var bound any
		if t.MaxPromptTokens != nil {
			bound = *t.MaxPromptTokens
		}
		tiers[i] = pyjson.Object{{Key: "max_prompt_tokens", Value: bound}, {Key: "rates", Value: sortedRates(t.Rates)}}
	}
	return pyjson.Object{
		{Key: "endpoint_id", Value: p.EndpointID},
		{Key: "price_history_version", Value: p.PriceHistoryVersion},
		{Key: "rates", Value: sortedRates(p.Rates)},
		{Key: "request_fee_micro", Value: p.RequestFeeMicro},
		{Key: "rounding", Value: p.Rounding},
		{Key: "tiers", Value: tiers},
	}
}

// sortedRates is Rates with its keys sorted.
func sortedRates(r routingsnapshot.Rates) pyjson.Object {
	return pyjson.Object{
		{Key: "cache_creation_micro_per_million", Value: r.CacheCreationMicroPerMillion},
		{Key: "cached_input_micro_per_million", Value: r.CachedInputMicroPerMillion},
		{Key: "input_micro_per_million", Value: r.InputMicroPerMillion},
		{Key: "output_micro_per_million", Value: r.OutputMicroPerMillion},
	}
}
