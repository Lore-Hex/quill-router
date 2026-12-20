package routingsnapshot

import (
	"bytes"
	"encoding/json"
	"fmt"
	"math"
	"math/big"
	"slices"
	"strings"
	"time"
)

// Request is what authorize's candidate pipeline reads for one request in
// the E2 cohort: the authorize body's routing fields exactly as the enclave
// sent them, before schemas.GatewayAuthorizeRequest strips or canonicalizes
// anything (Evaluate applies that schema's whitespace stripping itself), the
// workspace's BYOK presence, the token counts and the instant.
//
// Evaluate assumes the inputs authorize_candidates takes besides these are
// absent: a custom or user-provided model, a partner billing mode, an
// additional cost reservation, a video resolution or allowed providers,
// workspace BYOK policy beyond usable-key presence, and the process-local
// health re-rank. The caller's cohort predicate must pass
// any request that has one to Python (the edge's shadow, requestOf).
type Request struct {
	// HostedDecide enables exact catalog decision-only models on route decide.
	// It defaults to false; callers must opt in after their cohort checks.
	HostedDecide bool
	// Model and Models are the body's model strings as sent; Models is nil
	// when the body has no models array.
	Model  string
	Models []string
	// Provider is the body's provider object as sent (nil or null when
	// absent).
	Provider json.RawMessage
	// AllowFallbacks is the body's top-level allow_fallbacks as sent (nil or
	// null when absent): an extra field the schema keeps unvalidated, which
	// provider_route_preferences reads beside provider.allow_fallbacks.
	AllowFallbacks json.RawMessage
	// RouteType, Region and ServiceTier are nil when the body omits them.
	RouteType   *string
	Region      *string
	ServiceTier *string
	// RequestedParameters and InputModalities are nil when absent.
	RequestedParameters []string
	InputModalities     []string
	// Stream is the body's stream flag (nil when absent): the Stage D reason
	// reads it.
	Stream *bool
	// BYOKProviders are the provider slugs whose BYOK credentials the
	// workspace holds.
	BYOKProviders []string
	// EstimatedInputTokens is the body's estimated_input_tokens, nil only
	// when the body omits the field; Evaluate then applies the schema's
	// default, 1 (schemas.py GatewayAuthorizeRequest). An explicit JSON null
	// is not an omission: the schema's field is an int, which refuses None,
	// so the caller passes such a body to Python rather than set nil. It is
	// the enclave's prompt estimate, a number Go receives, not one it
	// derives from the messages. It prices the estimate and is the prompt the
	// context window must hold.
	EstimatedInputTokens *int64
	// MaxTokens, MaxCompletionTokens and MaxOutputTokens are the body's
	// fields (nil when absent). The window must also hold max_tokens, else
	// max_completion_tokens (max_output_tokens does not count); the estimate
	// prices the first of the three present, else 512 (output_estimate);
	// the reservation prices at most HoldOutputTokens of it, a stream's too.
	MaxTokens           *int64
	MaxCompletionTokens *int64
	MaxOutputTokens     *int64
	// At is the request's instant: it chooses availability, the price epoch
	// and whether the rank evidence is current.
	At time.Time
}

// HoldOutputTokens is the output tokens a credit reservation prices at most,
// Python's HOLD_OUTPUT_TOKENS in src/trusted_router/authorize_candidates.py
// (hold_output_tokens): the two must agree, or the two paths reserve
// different amounts for one request. Result.Reservation prices
// min(output_estimate, HoldOutputTokens), a stream's too; Result.ModelEstimate,
// the spend ceiling, prices the whole budget.
const HoldOutputTokens = 16_384

// Outcome says which of a Result's fields hold the answer.
type Outcome int

const (
	// PassToPython: the request is outside what Go reproduces; Python
	// decides it. Never a guess: Reason says why.
	PassToPython Outcome = iota
	// Answered: Candidates, ModelEstimate and ServiceTier are Python's.
	Answered
	// Refused: Refusal is Python's error, status, type and message.
	Refused
)

// Refusal is the HTTP error authorize raises.
type Refusal struct {
	Status  int
	Type    string
	Message string
	// Param is the error's param field, where Python's carries one.
	Param string
}

// Result is the evaluator's answer for one request.
type Result struct {
	// HostedDecide records that the exact decision-only model arm answered.
	HostedDecide bool
	Outcome      Outcome
	// Candidates are the endpoint ids in order; the first is selected.
	Candidates []string
	// ModelEstimate is the largest candidate's price at At, in microdollars,
	// of the prompt and the whole output budget: the spend ceiling, the
	// authorization row's estimated_microdollars and the 200's
	// estimated_cost. Reservation is the same price at min(budget,
	// HoldOutputTokens), a stream's too: the credit hold the owner's lease
	// takes (a stream whose hold is below its estimate passes the edge's
	// streamGate as stream.hold). Python's
	// CandidateOutcome.model_estimate and model_reservation.
	ModelEstimate int64
	Reservation   int64
	// ServiceTier is the normalized tier, "" when the request names none.
	ServiceTier string
	Refusal     *Refusal
	// Reason says why a request went to Python.
	Reason string
}

func pass(format string, args ...any) Result {
	return Result{Outcome: PassToPython, Reason: fmt.Sprintf(format, args...)}
}

func refused(status int, kind, message string) Result {
	return Result{Outcome: Refused, Refusal: &Refusal{Status: status, Type: kind, Message: message}}
}

const noRouteMessage = "No route candidates match the requested provider filters"

func noRoute() Result { return refused(400, "model_not_supported", noRouteMessage) }

// The refusals routing.provider_route_preferences makes for the two fields
// this file evaluates from the snapshot's tables, byte for byte.
const (
	minPrivacyMessage = "provider.min_privacy must be one of: open, no_store, zdr, verified, trusted " +
		"(open aliases: standard, any; verified aliases: confidential, e2e, e2ee)"
	requireParametersMessage = "provider.require_parameters must be a boolean"
)

// Route types whose candidates come from the chat resolver for a chat
// model. images, videos, audio, fetch and orchestration sub-routes have
// resolvers or parameter rules the snapshot does not carry.
var chatArmRouteTypes = map[string]bool{
	"chat.completions": true, "responses": true, "messages": true,
	"embeddings": true, "decide": true,
}

// routing._ROUTE_TYPES_DESCRIBED_BY_REQUESTED_PARAMETERS, less None (a
// missing route type), which Evaluate handles: on these route types the
// body's requested_parameters describe the request being routed, so the
// capability-required ones among them filter routes.
var described = map[string]bool{"chat.completions": true, "responses": true}

// The privacy requirement provider.zdr adds (catalog_data.PRIVACY_TIER_ZERO_RETENTION;
// the schema doc: meets contains 2 exactly when an endpoint is ZDR).
const zeroRetention = 2

var openAIServiceTiers = map[string]bool{"default": true, "auto": true, "priority": true}

// printable reports whether s is printable ASCII. Go passes anything else to
// Python: Python's str.strip and str.lower and its regex \d act on Unicode
// (and strip ASCII separators 0x1c-0x1f) where Go's would not.
func printable(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] < 0x20 || s[i] > 0x7e {
			return false
		}
	}
	return true
}

// prefs is routing.RoutePreferences for the fields Go evaluates.
type prefs struct {
	order          []string
	only           map[string]bool
	ignore         map[string]bool
	allowFallbacks bool
	deny           bool // data_collection == "deny"
	sort           string
	partitionNone  bool
	usage          string // "", "Credits" or "BYOK"
	usOnly         bool
	privacy        []int64
	modalities     []string
	// requireParameters, requested and capability are routing's
	// require_parameters, requested_parameters and capability_parameters:
	// requested is the body's list stripped of blanks (a set, in body order),
	// capability its sorted capability-required members on a described route
	// type. Routing's pool_model_ids is always empty here: a request that
	// names a pool resolves to a requested_models entry, which goes to Python.
	requireParameters bool
	requested         []string
	capability        []string
	// maxPrompt and maxCompletion are provider.max_price's limits in
	// microdollars per million tokens, nil for none (max_price.go).
	maxPrompt, maxCompletion *int64
}

// Rerank is what routing_state.rank reads of a request's provider
// preferences before it promotes a remembered endpoint: ordered when
// provider.order names a provider (Python then keeps the cold order), and
// byModel unless provider.sort.partition is "none" (the remembered endpoint
// then goes to the front of the whole list, not of its model's run). ok is
// false for a provider Evaluate would pass or refuse. An empty order, as a
// list or a string, names no provider.
func (s *Snapshot) Rerank(req Request) (ordered, byModel, ok bool) {
	p, _, ok := s.parseProvider(req.Provider, req.AllowFallbacks)
	if !ok {
		return false, false, false
	}
	return len(p.order) > 0, !p.partitionNone, true
}

// Evaluate answers one request as authorize_candidates' plan_route,
// resolve_candidates and finish_candidates would with rerank absent, or
// passes it to Python.
func (s *Snapshot) Evaluate(req Request) Result {
	at := req.At.Unix()
	if at < s.CompiledAt || at >= s.NotAfter {
		return pass("the instant is outside the snapshot's window")
	}
	// The authorize schema: estimated_input_tokens >= 0 (default 1), each
	// max_* >= 1.
	prompt := int64(1)
	if req.EstimatedInputTokens != nil {
		prompt = *req.EstimatedInputTokens
	}
	if prompt < 0 {
		return pass("negative estimated_input_tokens")
	}
	for _, v := range []*int64{req.MaxTokens, req.MaxCompletionTokens, req.MaxOutputTokens} {
		if v != nil && *v < 1 {
			return pass("a max_* token count below 1")
		}
	}
	outputTokens := int64(512)
	for _, v := range []*int64{req.MaxOutputTokens, req.MaxCompletionTokens, req.MaxTokens} {
		if v != nil {
			outputTokens = *v
		}
	}
	completionTokens := int64(0)
	for _, v := range []*int64{req.MaxCompletionTokens, req.MaxTokens} {
		if v != nil {
			completionTokens = *v
		}
	}
	if prompt > math.MaxInt64-completionTokens {
		return pass("prompt and completion tokens beyond int64")
	}
	// The authorize schema (str_strip_whitespace) strips every string field
	// and every string in a list of strings; provider values and extra fields
	// it keeps as sent. Go strips only the space: anything else Python or
	// pydantic might strip is not printable ASCII, which goes to Python.
	rawModel := req.Model
	req, ok := schemaStrip(req)
	if !ok {
		return pass("a string field that is not printable ASCII, or one the authorize schema refuses")
	}
	hostedDecide, result, ok := s.hostedDecideArm(req, rawModel)
	if !ok {
		return result
	}
	if req.RouteType != nil && !chatArmRouteTypes[*req.RouteType] {
		return pass("route type %q", *req.RouteType)
	}
	p, result, ok := s.parseProvider(req.Provider, req.AllowFallbacks)
	if !ok {
		return result
	}
	// routing._requested_parameters: the stripped names less the blanks, a
	// set; capability_parameters: those CAPABILITY_REQUIRED_PARAMETERS names,
	// on a route type the list describes.
	for _, name := range req.RequestedParameters {
		if name != "" && !slices.Contains(p.requested, name) {
			p.requested = append(p.requested, name)
		}
	}
	if req.RouteType == nil || described[*req.RouteType] {
		for _, name := range p.requested {
			if _, ok := s.Parameters.CapabilityRequired[name]; ok {
				p.capability = append(p.capability, name)
			}
		}
		slices.Sort(p.capability)
	}
	for _, m := range req.InputModalities {
		if !slices.Contains([]string{"text", "image", "audio", "video"}, m) {
			return pass("input_modalities %q", m)
		}
	}
	p.modalities = req.InputModalities
	tier := ""
	if req.ServiceTier != nil {
		tier = strings.ToLower(*req.ServiceTier)
	}

	ids, result, ok := s.requestedModelIDs(req, &p, hostedDecide)
	if !ok {
		return result
	}
	// _routing_for_body: without fallbacks, provider.order is also a ceiling.
	if !p.allowFallbacks && len(p.order) > 0 {
		ordered := map[string]bool{}
		for _, slug := range p.order {
			if len(p.only) == 0 || p.only[slug] {
				ordered[slug] = true
			}
		}
		if len(ordered) == 0 {
			return noRoute()
		}
		p.only = ordered
	}

	// Chat and hosted decide share endpoint collection, filters and ordering.
	var all []int
	seen := map[int]bool{}
	for _, id := range ids {
		m := s.models[id]
		if m == nil || (!hostedDecide && !m.SupportsChat) {
			return refused(400, "model_not_supported", "Model does not support chat completions: "+id)
		}
		for _, i := range s.endpointsByModel[id] {
			if !seen[i] && s.available(&s.Endpoints[i], at) {
				seen[i] = true
				all = append(all, i)
			}
		}
	}
	filtered := s.keep(all, p, at)
	if len(filtered) == 0 {
		// On route decide capability parameters are empty, so this returns
		// the fixed provider-filter refusal, as the decide resolver does.
		return s.noRouteError(all, p, at)
	}
	candidates, ok := s.sortCandidates(filtered, p, at, req.At.UnixMicro(), prompt, outputTokens)
	if !ok {
		return pass("headline prices whose sum exceeds int64")
	}

	// candidates_fitting_context: the model and host windows hold the prompt
	// and the completion; an unknown window (0) holds anything. When none
	// does, OpenAI's context-length error names the largest window.
	if !hostedDecide {
		needed := prompt + completionTokens
		fitting := candidates[:0:0]
		window := int64(0)
		for _, i := range candidates {
			length := s.models[s.Endpoints[i].ModelID].ContextLength
			if host := s.Endpoints[i].ContextLength; host > 0 && (length == 0 || host < length) {
				length = host
			}
			window = max(window, length)
			if length <= 0 || needed <= length {
				fitting = append(fitting, i)
			}
		}
		if len(fitting) == 0 {
			return contextLengthError(window, prompt, completionTokens)
		}
		candidates = fitting
	}

	// resolve_candidates: reachable from the request's gateway region.
	regional := candidates[:0:0]
	for _, i := range candidates {
		e := &s.Endpoints[i]
		region := s.Settings.PrimaryRegion
		if req.Region != nil && *req.Region != "" { // stripped by schemaStrip
			region = *req.Region
		} else if e.GatewayRegions.RequiresExplicitOrigin {
			region = ""
		}
		g := e.GatewayRegions
		if (g.Only == nil || slices.Contains(*g.Only, region)) && !slices.Contains(g.Deny, region) {
			regional = append(regional, i)
		}
	}

	// finish_candidates: BYOK presence, then the service tier.
	admitted := regional[:0:0]
	for _, i := range regional {
		e := &s.Endpoints[i]
		if e.UsageType != usageBYOK || slices.Contains(req.BYOKProviders, e.Provider) {
			admitted = append(admitted, i)
		}
	}
	if req.ServiceTier != nil {
		if !openAIServiceTiers[tier] {
			return refused(400, "bad_request", "service_tier must be default, auto, or priority")
		}
		openai := admitted[:0:0]
		for _, i := range admitted {
			if s.Endpoints[i].Provider == "openai" {
				openai = append(openai, i)
			}
		}
		if tier != "default" && len(openai) > 0 {
			return pass("OpenAI %s processing: its prices are not in the snapshot", tier)
		}
		if tier == "priority" && prompt > 272_000 {
			// openai_service_tiers.OPENAI_PRIORITY_MAX_PROMPT_TOKENS is not
			// in the snapshot.
			return pass("OpenAI priority prompt bound")
		}
		if len(openai) == 0 {
			return refused(400, "model_not_supported",
				fmt.Sprintf("OpenAI %s processing is unavailable for the requested model", tier))
		}
		admitted = openai
	}
	if !p.allowFallbacks && len(admitted) > 1 {
		admitted = admitted[:1]
	}
	if len(admitted) == 0 {
		return refused(400, "provider_not_supported", "No authorized route candidates are available for this workspace")
	}

	// The estimate prices the whole budget; the reservation prices at most
	// HoldOutputTokens of it. (The window check above counts max_tokens,
	// else max_completion_tokens; max_output_tokens only prices.)
	// A stream's reservation is bounded too, as Python's finish_candidates
	// has it: Stage D cuts a stream at the estimate, not the credit hold.
	usage := Usage{InputTokens: prompt, OutputTokens: outputTokens}
	reserved := Usage{InputTokens: prompt, OutputTokens: min(outputTokens, HoldOutputTokens)}
	estimate, reservation := new(big.Int), new(big.Int)
	out := Result{Outcome: Answered, ServiceTier: tier, HostedDecide: hostedDecide}
	for _, i := range admitted {
		e := &s.Endpoints[i]
		out.Candidates = append(out.Candidates, e.ID)
		price := e.priceAt(at)
		if cost := Cost(price, usage); cost.Cmp(estimate) > 0 {
			estimate = cost
		}
		if cost := Cost(price, reserved); cost.Cmp(reservation) > 0 {
			reservation = cost
		}
	}
	if !estimate.IsInt64() {
		return pass("the estimate exceeds int64")
	}
	out.ModelEstimate, out.Reservation = estimate.Int64(), reservation.Int64()
	return out
}

// hostedDecideArm admits only the spelling and route whose Python resolver
// is fully described by the snapshot. Rewritten decision ids need the
// gateway's prepare_model check, before provider parsing.
func (s *Snapshot) hostedDecideArm(req Request, rawModel string) (bool, Result, bool) {
	if !req.HostedDecide {
		return false, Result{}, true
	}
	base := req.Model
	for _, variant := range s.Aliases.VariantSuffixes {
		if strings.HasSuffix(base, variant.Suffix) {
			base = strings.TrimSuffix(base, variant.Suffix)
			break
		}
	}
	id, ok := s.resolve(base)
	m := s.models[id]
	if !ok || m == nil || m.SupportsChat || !m.SupportsDecide {
		return false, Result{}, true
	}
	if rawModel != id {
		return false, pass("hosted decide requires an exact catalog id"), false
	}
	if req.RouteType == nil || *req.RouteType != "decide" {
		return false, pass("hosted decide requires route_type decide"), false
	}
	if len(req.Models) != 0 {
		return false, pass("hosted decide with a nonempty models array"), false
	}
	return true, Result{}, true
}

// available is catalog_is_current(at) and not provider_model_retired(at).
func (s *Snapshot) available(e *Endpoint, at int64) bool {
	return (e.CatalogValidUntil == nil || at < *e.CatalogValidUntil) &&
		(e.RetiredAt == nil || at < *e.RetiredAt)
}

func (e *Endpoint) epochAt(at int64) *Epoch {
	current := &e.Epochs[0]
	for i := range e.Epochs {
		if e.Epochs[i].StartsAt <= at {
			current = &e.Epochs[i]
		}
	}
	return current
}

func (e *Endpoint) priceAt(at int64) Price { return e.epochAt(at).Price }

// routerCanonical is model_aliases.canonical_router_model_id over the
// snapshot's rewrite tables. ok is false for a spelling the snapshot does
// not carry the rewrite of.
func (s *Snapshot) routerCanonical(id string) (string, bool) {
	if publisher, _, found := strings.Cut(id, "/"); found &&
		(publisher == "system1models" || publisher == "system1models-eu") {
		// canonical_router_model_id rewrites these to decisionmodelsio;
		// snapshot v1's router_prefix_rewrites does not carry that rule.
		return "", false
	}
	for _, r := range s.Aliases.RouterPrefixRewrites {
		if strings.HasPrefix(id, r.Prefix) {
			id = r.Replacement + id[len(r.Prefix):]
		}
	}
	base, variant, found := strings.Cut(id, ":")
	if rewritten, ok := s.Aliases.RouterBaseRewrites[base]; ok {
		if found {
			return rewritten + ":" + variant, true
		}
		return rewritten, true
	}
	return id, true
}

// resolve is routing.resolve_model_alias. ok is false where the result is
// not a plain model Go may evaluate (an alias target is a routing pool).
func (s *Snapshot) resolve(id string) (string, bool) {
	id, ok := s.routerCanonical(id)
	if !ok {
		return "", false
	}
	if _, ok := s.Aliases.AliasTargets[id]; ok {
		return "", false
	}
	if s.models[id] != nil {
		return id, true
	}
	for _, candidate := range []string{id, datedSuffix.ReplaceAllString(id, "")} {
		if s.models[candidate] != nil {
			return candidate, true
		}
		if s.models[s.Aliases.BareVendorPrefix+candidate] != nil {
			return s.Aliases.BareVendorPrefix + candidate, true
		}
	}
	return id, true
}

// requestedModelIDs is routing._requested_model_ids for catalog models,
// excluding meta models, pools and privacy aliases: the canonical ids in
// order, and the variant suffix's sort. hostedDecide is
// true only after hostedDecideArm admitted the exact primary model.
func (s *Snapshot) requestedModelIDs(req Request, p *prefs, hostedDecide bool) ([]string, Result, bool) {
	var ids []string
	sortOverride := ""
	take := func(raw string) (Result, bool) {
		if !printable(raw) {
			return pass("a model string that is not printable ASCII"), false
		}
		raw = strings.Trim(raw, " ")
		if raw == "" {
			return pass("an empty model string"), false
		}
		stripped := raw
		for _, v := range s.Aliases.VariantSuffixes {
			if strings.HasSuffix(raw, v.Suffix) {
				stripped = raw[:len(raw)-len(v.Suffix)]
				sortOverride = v.Value
				break
			}
		}
		id, ok := s.resolve(stripped)
		if !ok {
			return pass("model %q resolves through a rule or alias outside the cohort", raw), false
		}
		if s.requested[id] {
			return pass("requested model %q (meta model, pool or alias)", id), false
		}
		if _, chain := s.DecisionChains[id]; chain {
			return pass("decision chain %q", id), false
		}
		if strings.HasPrefix(id, "trustedrouter/") && s.models[id] == nil {
			// The router's own namespace holds its pools and meta models; a
			// snapshot that does not list one is not evidence it is unknown.
			return pass("router model %q", id), false
		}
		ids = append(ids, id)
		return Result{}, true
	}

	if !printable(req.Model) {
		return nil, pass("a model string that is not printable ASCII"), false
	}
	route, ok := s.routerCanonical(req.Model)
	if !ok {
		return nil, pass("model %q needs a rewrite the snapshot does not carry", req.Model), false
	}
	// plan_route dispatches on the requested model before any suffix or
	// alias: an embeddings-only or decision-only model takes another arm.
	if m := s.models[route]; m != nil && !m.SupportsChat && (m.SupportsEmbeddings || m.SupportsDecide) {
		if !hostedDecide {
			return nil, pass("model %q is served by the embeddings or decide resolver", route), false
		}
	}
	if _, chain := s.DecisionChains[route]; chain {
		return nil, pass("decision chain %q", route), false
	}
	if r, ok := take(route); !ok {
		return nil, r, false
	}
	// With fallbacks off and a model named, models is ignored altogether.
	if p.allowFallbacks {
		for _, raw := range req.Models {
			if !printable(raw) {
				return nil, pass("a model string that is not printable ASCII"), false
			}
			canonical, ok := s.routerCanonical(raw)
			if !ok {
				return nil, pass("model %q needs a rewrite the snapshot does not carry", raw), false
			}
			if r, ok := take(canonical); !ok {
				return nil, r, false
			}
		}
	}
	if sortOverride != "" {
		p.sort = sortOverride
	}
	return ids, Result{}, true
}

// parseProvider is routing.provider_route_preferences for the provider
// fields and spellings the routing cases cover. Any other field or spelling
// passes to Python, which owns request parsing until the snapshot carries
// its tables. The refusals it makes, in Python's field and item order: the
// router-name refusal, the allow_fallbacks refusals, a min_privacy spelling
// the snapshot's table lacks, and a require_parameters that is not a
// boolean (a null is one: Python reads the key's None). provider.max_price
// is read after them, as Python reads it; a limit Go does not read passes
// (max_price.go), never refused here.
func (s *Snapshot) parseProvider(raw, topLevelAllowFallbacks json.RawMessage) (prefs, Result, bool) {
	p := prefs{allowFallbacks: true}
	fields := map[string]json.RawMessage{}
	if !isJSONNull(raw) {
		if err := json.Unmarshal(raw, &fields); err != nil || fields == nil {
			return p, pass("provider is not an object"), false
		}
	}
	isNull := func(name string) bool {
		v, present := fields[name]
		return !present || isJSONNull(v)
	}
	str := func(name string) (string, bool) {
		var v string
		if err := json.Unmarshal(fields[name], &v); err != nil || !printable(v) {
			return "", false
		}
		return v, true
	}
	handled := map[string]bool{
		"order": true, "only": true, "ignore": true, "allow_fallbacks": true,
		"data_collection": true, "sort": true, "usage": true, "jurisdiction": true,
		"zdr": true, "require_parameters": true, "min_privacy": true, "max_price": true,
		"preferred_max_latency": true, "preferred_min_throughput": true,
	}
	for name := range fields {
		if !handled[name] {
			return p, pass("provider.%s", name), false
		}
	}
	// Present and not null, these need tables the snapshot does not carry.
	for _, name := range []string{"preferred_max_latency", "preferred_min_throughput"} {
		if !isNull(name) {
			return p, pass("provider.%s", name), false
		}
	}

	var routerRefusal *Result
	lists := map[string][]string{}
	for _, field := range []string{"order", "only", "ignore"} {
		if routerRefusal != nil {
			break
		}
		if isNull(field) {
			continue
		}
		// routing._string_list: the whole list is validated (every item a
		// non-blank string) before any item is looked up, so a bad item
		// after a router name is refused as a bad item. Go passes it.
		var items []string
		if text, ok := str(field); ok {
			for _, item := range strings.Split(text, ",") {
				if item = strings.Trim(item, " "); item != "" {
					items = append(items, item)
				}
			}
		} else {
			var raws []json.RawMessage
			if err := json.Unmarshal(fields[field], &raws); err != nil || raws == nil {
				return p, pass("provider.%s is not a list or a string", field), false
			}
			for _, rawItem := range raws {
				var item string
				if isJSONNull(rawItem) || json.Unmarshal(rawItem, &item) != nil ||
					!printable(item) || strings.Trim(item, " ") == "" {
					return p, pass("provider.%s has an item that is not a provider name", field), false
				}
				items = append(items, item)
			}
		}
		var out []string
		for _, item := range items {
			rawSlug := strings.NewReplacer("_", "-", " ", "-").Replace(strings.ToLower(strings.Trim(item, " ")))
			slugs, group := s.Aliases.ProviderGroupAliases[rawSlug]
			if !group {
				slug := rawSlug
				if alias, ok := s.Aliases.ProviderAliases[slug]; ok {
					slug = alias
				}
				slugs = []string{slug}
			}
			if slices.ContainsFunc(slugs, func(slug string) bool { return slices.Contains(s.Aliases.RouterProviderSlugs, slug) }) {
				r := refused(400, "bad_request", fmt.Sprintf(
					"Routing filters cannot contain router name '%s'. Use model='trustedrouter/zdr' "+
						"or another TrustedRouter alias, and omit the router from provider filters.", item))
				routerRefusal = &r
				break
			}
			for _, slug := range slugs {
				if s.providers[slug] == nil {
					// Python refuses a slug its process does not know; a slug
					// the snapshot does not list is not proof of that.
					return p, pass("provider %q is not in the snapshot", slug), false
				}
				if !slices.Contains(out, slug) {
					out = append(out, slug)
				}
			}
		}
		lists[field] = out
	}
	// The top-level and nested allow_fallbacks: each a boolean when present,
	// and equal when both are. These refusals follow the lists' in Python.
	var top, nested *bool
	var fallbackRefusal *Result
	for _, f := range []struct {
		raw    json.RawMessage
		into   **bool
		reason string
	}{
		{topLevelAllowFallbacks, &top, "allow_fallbacks must be a boolean"},
		{fields["allow_fallbacks"], &nested, "provider.allow_fallbacks must be a boolean"},
	} {
		if fallbackRefusal != nil || isJSONNull(f.raw) {
			continue
		}
		var v bool
		if err := json.Unmarshal(f.raw, &v); err != nil {
			r := refused(400, "bad_request", f.reason)
			fallbackRefusal = &r
			continue
		}
		*f.into = &v
	}
	if fallbackRefusal == nil && top != nil && nested != nil && *top != *nested {
		r := refused(400, "bad_request", "allow_fallbacks conflicts with provider.allow_fallbacks")
		fallbackRefusal = &r
	}
	if top != nil {
		p.allowFallbacks = *top
	} else if nested != nil {
		p.allowFallbacks = *nested
	}
	if !isNull("data_collection") {
		v, ok := str("data_collection")
		switch v = strings.ToLower(strings.Trim(v, " ")); {
		case ok && v == "deny":
			p.deny = true
		case ok && v == "allow":
		default:
			return p, pass("provider.data_collection spelling"), false
		}
	}
	if !isNull("sort") {
		by, partition := "", "model"
		if v, ok := str("sort"); ok {
			by = v
		} else {
			var object map[string]*string
			if err := json.Unmarshal(fields["sort"], &object); err != nil || object == nil {
				return p, pass("provider.sort shape"), false
			}
			for _, key := range []string{"sort", "strategy", "by"} {
				if v := object[key]; v != nil && *v != "" {
					by = *v
					break
				}
			}
			if v := object["partition"]; v != nil {
				// Python: any non-null partition must be "model" or "none".
				partition = strings.ToLower(strings.Trim(*v, " "))
			}
			for _, v := range object {
				if v != nil && !printable(*v) {
					return p, pass("provider.sort is not printable ASCII"), false
				}
			}
		}
		by = strings.ToLower(strings.Trim(by, " "))
		if !slices.Contains([]string{"", "price", "latency", "throughput"}, by) ||
			!slices.Contains([]string{"model", "none"}, partition) {
			return p, pass("provider.sort spelling"), false
		}
		p.sort, p.partitionNone = by, partition == "none"
	}
	if !isNull("usage") {
		v, ok := str("usage")
		switch v = strings.ToLower(strings.Trim(v, " ")); {
		case ok && v == "byok":
			p.usage = usageBYOK
		case ok && v == "credits":
			p.usage = usageCredits
		default:
			return p, pass("provider.usage spelling"), false
		}
	}
	if !isNull("jurisdiction") {
		v, ok := str("jurisdiction")
		if !ok || strings.ToLower(strings.Trim(v, " ")) != "us" {
			return p, pass("provider.jurisdiction spelling"), false
		}
		p.usOnly = true
	}
	// min_privacy: str(value).strip().lower() looked up in PRIVACY_TIER_ALIASES,
	// else a 400. A number, boolean, list or object is the refusal unless the
	// table has a spelling its str could be (spelledByNonString); then it goes
	// to Python. A string outside printable ASCII, where Python's strip and
	// lower act on Unicode, goes to Python.
	var minPrivacyRefusal *Result
	if !isNull("min_privacy") {
		var v string
		if err := json.Unmarshal(fields["min_privacy"], &v); err != nil {
			if spelledByNonString(s.Aliases.PrivacyTiers) {
				return p, pass("provider.min_privacy is not a string"), false
			}
			r := refused(400, "bad_request", minPrivacyMessage)
			minPrivacyRefusal = &r
		} else if !printable(v) {
			return p, pass("provider.min_privacy is not printable ASCII"), false
		} else if requirement, ok := s.Aliases.PrivacyTiers[strings.ToLower(strings.Trim(v, " "))]; !ok {
			r := refused(400, "bad_request", minPrivacyMessage)
			minPrivacyRefusal = &r
		} else if requirement != 0 {
			p.privacy = append(p.privacy, requirement)
		}
	}
	if !isNull("zdr") {
		var zdr bool
		if err := json.Unmarshal(fields["zdr"], &zdr); err != nil {
			return p, pass("provider.zdr is not a boolean"), false
		}
		if zdr && !slices.Contains(p.privacy, zeroRetention) {
			p.privacy = append(p.privacy, zeroRetention)
		}
	}
	// require_parameters: raw.get("require_parameters", False) must be a
	// boolean, so a present null is refused too.
	var requireRefusal *Result
	if v, present := fields["require_parameters"]; present {
		if err := json.Unmarshal(v, &p.requireParameters); err != nil || isJSONNull(v) {
			r := refused(400, "bad_request", requireParametersMessage)
			requireRefusal = &r
		}
	}
	if routerRefusal != nil {
		return p, *routerRefusal, false
	}
	if fallbackRefusal != nil {
		return p, *fallbackRefusal, false
	}
	if minPrivacyRefusal != nil {
		return p, *minPrivacyRefusal, false
	}
	if requireRefusal != nil {
		return p, *requireRefusal, false
	}
	// provider.max_price, which Python reads after every refusal above
	// (routing.provider_route_preferences). A limit Go does not read passes
	// with its reason (max_price.go); Python refuses some of those itself.
	var maxPriceReason string
	if p.maxPrompt, p.maxCompletion, maxPriceReason = maxTokenPrices(fields["max_price"]); maxPriceReason != "" {
		return p, pass("%s", maxPriceReason), false
	}
	p.order = lists["order"]
	p.only = set(lists["only"])
	p.ignore = set(lists["ignore"])
	return p, Result{}, true
}

// spelledByNonString reports whether a spelling in tiers could be
// str(value).strip().lower() for a JSON value that is not a string: Python's
// "true" or "false", a number's digits (an int, a float's repr, "inf" or
// "nan"), or a list's or object's brackets. None has no spelling: a null
// min_privacy is absent.
func spelledByNonString(tiers map[string]int64) bool {
	for spelling := range tiers {
		switch {
		case spelling == "true" || spelling == "false" || spelling == "inf" || spelling == "nan":
			return true
		case spelling != "" && strings.ContainsRune("0123456789-[{", rune(spelling[0])):
			return true
		}
	}
	return false
}

func isJSONNull(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	return len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null"))
}

// schemaStrip applies schemas.GatewayAuthorizeRequest to the routing fields:
// str_strip_whitespace on every str and list[str] field, min_length=1 on
// model and service_tier, max_length=20 on service_tier. ok is false for a
// string that is not printable ASCII (where Python's or pydantic's notion of
// whitespace could differ from Go's) or that the schema refuses.
func schemaStrip(req Request) (Request, bool) {
	strip := func(v string) (string, bool) {
		return strings.Trim(v, " "), printable(v)
	}
	ok := true
	field := func(v *string) *string {
		if v == nil {
			return nil
		}
		out, good := strip(*v)
		ok = ok && good
		return &out
	}
	list := func(values []string) []string {
		if values == nil {
			return nil
		}
		out := make([]string, len(values))
		for i, v := range values {
			var good bool
			out[i], good = strip(v)
			ok = ok && good
		}
		return out
	}
	var good bool
	req.Model, good = strip(req.Model)
	ok = ok && good && req.Model != ""
	req.Models = list(req.Models)
	req.RouteType = field(req.RouteType)
	req.Region = field(req.Region)
	req.ServiceTier = field(req.ServiceTier)
	req.RequestedParameters = list(req.RequestedParameters)
	if req.ServiceTier != nil && (*req.ServiceTier == "" || len(*req.ServiceTier) > 20) {
		ok = false
	}
	return req, ok
}

// contextLengthError is routing.context_length_error.
func contextLengthError(window, prompt, completion int64) Result {
	message := fmt.Sprintf("This model's maximum context length is %d tokens. However, your "+
		"messages resulted in %d tokens. Please reduce the length of the messages.", window, prompt)
	if completion != 0 {
		message = fmt.Sprintf("This model's maximum context length is %d tokens. However, you "+
			"requested %d tokens (%d in the messages, %d in the completion). Please reduce the "+
			"length of the messages or completion.", window, prompt+completion, prompt, completion)
	}
	r := refused(400, "context_length_exceeded", message)
	r.Refusal.Param = "messages"
	return r
}

func set(values []string) map[string]bool {
	out := make(map[string]bool, len(values))
	for _, v := range values {
		out[v] = true
	}
	return out
}

// keep is routing._filter_candidates_soft_data_collection over
// _apply_endpoint_provider_filters: data_collection=deny is relaxed when it
// is the request's only privacy preference and nothing survives it.
func (s *Snapshot) keep(candidates []int, p prefs, at int64) []int {
	filtered := s.filter(candidates, p, at)
	if len(filtered) == 0 && p.deny && len(p.privacy) == 0 {
		relaxed := p
		relaxed.deny = false
		filtered = s.filter(candidates, relaxed, at)
	}
	return filtered
}

// noRouteError is routing._no_route_error: the 400 for a request no
// candidate route survives. When the provider filters alone keep a route,
// the capability-required parameters emptied the list, and the error names
// them: those no route takes on their own, else all of them together.
func (s *Snapshot) noRouteError(candidates []int, p prefs, at int64) Result {
	kept := func(capability []string) bool {
		q := p
		q.capability = capability
		return len(s.keep(candidates, q, at)) > 0
	}
	if len(p.capability) == 0 || !kept(nil) {
		return noRoute()
	}
	var unsupported []string
	for _, name := range p.capability {
		if !kept([]string{name}) {
			unsupported = append(unsupported, name)
		}
	}
	var message string
	if len(unsupported) > 0 {
		plural := ""
		if len(unsupported) > 1 {
			plural = "s"
		}
		message = fmt.Sprintf("No route for the requested model supports the parameter%s: %s",
			plural, strings.Join(unsupported, ", "))
	} else {
		unsupported = p.capability
		message = "No route for the requested model supports these parameters together: " +
			strings.Join(unsupported, ", ")
	}
	r := refused(400, "model_not_supported", message)
	r.Refusal.Param = unsupported[0]
	return r
}

// filter is routing._apply_endpoint_provider_filters for the preferences
// Go evaluates. declared caches each model's route declarations for one
// call, as Python's declared_by_model does.
func (s *Snapshot) filter(candidates []int, p prefs, at int64) []int {
	var out []int
	declared := map[string][]string{}
	for _, i := range candidates {
		e := &s.Endpoints[i]
		if len(p.only) > 0 && !p.only[e.Provider] {
			continue
		}
		if p.ignore[e.Provider] {
			continue
		}
		if hq := s.providers[e.Provider].HeadquartersCountry; p.usOnly && (hq == nil || *hq != "US") {
			continue
		}
		if p.deny && e.Privacy.StoresContent {
			continue
		}
		if slices.ContainsFunc(p.privacy, func(r int64) bool { return !slices.Contains(e.Privacy.Meets, r) }) {
			continue
		}
		if p.usage != "" && e.UsageType != p.usage {
			continue
		}
		if slices.ContainsFunc(p.modalities, func(m string) bool { return !slices.Contains(e.InputModalities, m) }) {
			continue
		}
		if p.requireParameters && !s.supportsRequested(e, p.requested) {
			continue
		}
		// _endpoint_matches_parameter_and_price_filters: provider.max_price
		// against the headline prices at the instant.
		if p.overMaxPrice(e.epochAt(at).Headline) {
			continue
		}
		if !s.takesCapability(e, p, declared, at) {
			continue
		}
		out = append(out, i)
	}
	return out
}

// supportsRequested is routing._endpoint_supports_requested_parameters:
// every requested name, or one of its aliases, is among the route's
// declarations.
func (s *Snapshot) supportsRequested(e *Endpoint, requested []string) bool {
	for _, name := range requested {
		alternatives, ok := s.Parameters.Aliases[name]
		if !ok {
			alternatives = []string{name}
		}
		if !intersects(alternatives, e.SupportedParameters) {
			return false
		}
	}
	return true
}

// takesCapability is routing._takes_capability_parameters: whether a route
// may serve every capability-required parameter the request sends. A route
// that declares one takes it. A route that does not is refused only on the
// catalog's evidence: another route of the same model declares it, for a
// capability whose route declarations are kept per host (route_declared).
// Otherwise silence is a gap, not a refusal. Python's other refusal, a
// model routing chose from a pool that neither it nor its routes declare,
// needs pool_model_ids, which is empty for every request Go evaluates. The
// model's routes are endpoints_for_model's: those available at the instant.
func (s *Snapshot) takesCapability(e *Endpoint, p prefs, declared map[string][]string, at int64) bool {
	for _, name := range p.capability {
		accepted := s.Parameters.CapabilityRequired[name]
		if intersects(accepted, e.SupportedParameters) {
			continue
		}
		if _, ok := declared[e.ModelID]; !ok {
			var union []string
			for _, i := range s.endpointsByModel[e.ModelID] {
				if s.available(&s.Endpoints[i], at) {
					union = append(union, s.Endpoints[i].SupportedParameters...)
				}
			}
			declared[e.ModelID] = union
		}
		if intersects(accepted, declared[e.ModelID]) &&
			slices.ContainsFunc(s.Parameters.RouteDeclared, func(c []string) bool { return slices.Equal(c, accepted) }) {
			return false
		}
	}
	return true
}

func intersects(a, b []string) bool {
	return slices.ContainsFunc(a, func(v string) bool { return slices.Contains(b, v) })
}

// rank is provider_ranking.measured_provider_rank at nowUS (microseconds).
func (s *Snapshot) rank(provider, sort string, nowUS int64) int64 {
	r := s.Ranking
	if nowUS < r.MeasuredFromUS || nowUS > r.MeasuredThroughUS {
		return r.UnknownRank
	}
	table := r.Default
	switch sort {
	case "latency":
		table = r.Latency
	case "throughput":
		table = r.Throughput
	}
	if v, ok := table[provider]; ok {
		return v
	}
	return r.UnknownRank
}

// sortCandidates is routing._sort_endpoint_candidates: by (model rank unless
// the sort partition is none, provider order rank, sort rank, catalog index).
func (s *Snapshot) sortCandidates(candidates []int, p prefs, at, nowUS, prompt, output int64) ([]int, bool) {
	orderRank := map[string]int{}
	for i, provider := range p.order {
		if _, ok := orderRank[provider]; !ok {
			orderRank[provider] = i
		}
	}
	modelRank := map[string]int{}
	directLabModels := map[string]bool{}
	// Keep a last-resort operator's BYOK twin behind the prepaid route
	// for this model only. BYOK-only and ordinary commercial floors differ.
	const lastResortRank = 4000
	lastResortPairs := map[[2]string]bool{}
	for _, i := range candidates {
		e := &s.Endpoints[i]
		if e.UsageType == usageCredits && s.Ranking.PrepaidMinRank[e.Provider] == lastResortRank {
			lastResortPairs[[2]string{e.ModelID, e.Provider}] = true
		}
		if (e.Provider == "anthropic" || e.Provider == "openai") && strings.HasPrefix(e.ModelID, e.Provider+"/") {
			directLabModels[e.ModelID] = true
		}
		if _, ok := modelRank[s.Endpoints[i].ModelID]; !ok {
			modelRank[s.Endpoints[i].ModelID] = len(modelRank)
		}
	}
	type key struct {
		model, order, health, sort, privacy, independentHost, uncertain, index int64
	}
	keys := make(map[int]key, len(candidates))
	for index, i := range candidates {
		e := &s.Endpoints[i]
		workload := s.workloadRanks(e.ModelID, prompt, output, nowUS)
		k := key{order: int64(len(p.order)), index: int64(index)}
		if !p.partitionNone {
			k.model = int64(modelRank[e.ModelID])
		}
		if r, ok := orderRank[e.Provider]; ok {
			k.order = int64(r)
		}
		switch p.sort {
		case "price":
			h := e.epochAt(at).Headline
			if h.Prompt < 0 || h.Completion < 0 || h.Prompt > math.MaxInt64-h.Completion {
				return nil, false
			}
			k.sort = h.Prompt + h.Completion
		case "latency", "throughput":
			if model := s.models[e.ModelID]; model != nil && !model.SupportsChat {
				k.sort = s.rank(e.Provider, p.sort, nowUS)
				break
			}
			if s.rank(e.Provider, p.sort, nowUS) >= 1000 {
				k.health = 1
			}
			k.sort = 1000
			if rank, exists := workload[p.sort][e.Provider]; exists {
				k.sort = rank
			}
		default:
			k.sort = s.rank(e.Provider, "", nowUS)
			if e.UsageType == usageCredits || lastResortPairs[[2]string{e.ModelID, e.Provider}] {
				if floor, ok := s.Ranking.PrepaidMinRank[e.Provider]; ok && floor > k.sort {
					k.sort = floor
				}
			}
			if len(modelRank) == 1 {
				if v, ok := s.Ranking.ModelProviderPreference[e.ModelID][e.Provider]; ok {
					k.sort = v
				}
			}
			if model := s.models[e.ModelID]; model != nil && !model.SupportsChat {
				break
			}
			if k.sort < 0 || k.sort >= 1000 {
				k.health = k.sort
			}
			band, measured := workload["default"][e.Provider]
			k.sort = band
			if !slices.Contains(e.Privacy.Meets, int64(2)) {
				k.privacy = 1
			}
			if directLabModels[e.ModelID] && !(k.privacy == 0 && (e.Provider == "amazon-bedrock" || e.Provider == "google-vertex")) {
				k.independentHost = 1
			}
			if !measured {
				k.uncertain = 1
			}
		}
		keys[i] = k
	}
	out := slices.Clone(candidates)
	slices.SortStableFunc(out, func(a, b int) int {
		ka, kb := keys[a], keys[b]
		for _, d := range [][2]int64{{ka.model, kb.model}, {ka.order, kb.order}, {ka.health, kb.health}, {ka.sort, kb.sort}, {ka.privacy, kb.privacy}, {ka.independentHost, kb.independentHost}, {ka.uncertain, kb.uncertain}} {
			if d[0] != d[1] {
				if d[0] < d[1] {
					return -1
				}
				return 1
			}
		}
		if ka.index < kb.index {
			return -1
		}
		if ka.index > kb.index {
			return 1
		}
		return 0
	})
	return out, true
}

func workloadBucket(tokens int64, limits []int64) int {
	for i, limit := range limits {
		if tokens <= limit {
			return i
		}
	}
	return len(limits)
}

func (s *Snapshot) workloadRanks(model string, input, output, nowUS int64) map[string]map[string]int64 {
	r := s.Ranking.ModelWorkload
	if r.Version != 1 || nowUS < r.MeasuredFromUS || nowUS > r.MeasuredThroughUS {
		return nil
	}
	key := fmt.Sprintf("%s|%d|%d", model, workloadBucket(input, []int64{4096, 32768, 131072}), workloadBucket(output, []int64{256, 2048, 8192}))
	return r.Workloads[key]
}

// StageDInputs are what a request brings to the Stage D decision beyond its
// candidates (the routing cases' stage_d_inputs). Pilot is true when the
// workspace is in the pilot list or the list is empty.
type StageDInputs struct {
	EligibilityEnabled          bool
	Pilot                       bool
	HeartbeatEnabled            bool
	BootAccepted                bool
	HeartbeatDeclared           bool
	RequireHeartbeatDeclaration bool
	StandardEndpointPricing     bool
	SettlementBackend           bool
}

// FullySponsored mirrors gateway._fully_sponsored_stream. Check the whole
// tariff, not a rounded estimate; paid streams still require cap enforcement.
func (s *Snapshot) FullySponsored(req Request, r Result) bool {
	const id = "stealth/eliza-quark@stealth/prepaid"
	if len(r.Candidates) != 1 || r.Candidates[0] != id {
		return false
	}
	e := &s.Endpoints[s.endpointIndex[id]]
	if e.Provider != "stealth" || e.ModelID != "stealth/eliza-quark" || e.UsageType != usageCredits {
		return false
	}
	p := e.priceAt(req.At.Unix())
	return p.RequestFeeMicro == 0 && p.Rates == (Rates{}) && len(p.Tiers) > 0 &&
		!slices.ContainsFunc(p.Tiers, func(t Tier) bool { return t.Rates != (Rates{}) })
}

// StageDReason is gateway._stage_d_eligibility_reason for req and r, the
// Result Evaluate gave for it. It reads req through the same schemaStrip as
// Evaluate, so the route type it compares is the one the candidates were
// chosen for. ok is false unless r answered req.
func (s *Snapshot) StageDReason(in StageDInputs, req Request, r Result) (reason string, ok bool) {
	req, ok = schemaStrip(req)
	if !ok || r.Outcome != Answered {
		return "", false
	}
	stream, routeType := req.Stream, req.RouteType
	switch {
	case !in.EligibilityEnabled:
		return "stage_d_disabled", true
	case !in.Pilot:
		return "workspace_not_pilot", true
	case !in.HeartbeatEnabled:
		return "heartbeats_disabled", true
	case !in.BootAccepted:
		return "boot_not_accepted", true
	case in.RequireHeartbeatDeclaration && !in.HeartbeatDeclared:
		return "heartbeat_undeclared", true
	case stream == nil || !*stream:
		return "not_streaming", true
	case routeType == nil || (*routeType != "chat.completions" && *routeType != "responses"):
		return "route", true
	}
	for _, id := range r.Candidates {
		if s.Endpoints[s.endpointIndex[id]].UsageType != usageCredits {
			return "mixed_usage_type", true
		}
	}
	switch {
	case !in.StandardEndpointPricing || s.FullySponsored(req, r):
		return "pricing_kind", true
	case r.ServiceTier == "priority" || r.ServiceTier == "auto":
		return "service_tier", true
	case !in.SettlementBackend:
		return "settlement_backend", true
	}
	return "ok", true
}
