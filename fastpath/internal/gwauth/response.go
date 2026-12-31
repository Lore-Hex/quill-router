package gwauth

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"strconv"

	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
)

// inferenceLocationKeys is inference_location_metadata's literal key order
// (provider_locations.py:419-429). The snapshot body is sorted, so the
// order is Go's to restore.
var inferenceLocationKeys = [...]string{
	"advertised_regions",
	"advertised_region_scope",
	"catalog_updated_at",
	"provider_declared_locations",
	"provider_declaration_reviewed_on",
	"serving_region",
	"serving_region_status",
	"region_pinning_enforced",
	"documentation_url",
}

// inferenceLocation re-emits the snapshot's object in Python's order. An
// object with a key missing, extra or twice is not one Python's function
// wrote, so it is refused.
func inferenceLocation(snapshot pyjson.Object) (pyjson.Object, error) {
	if len(snapshot) != len(inferenceLocationKeys) {
		return nil, composeErr("inference_location has %d keys, not %d", len(snapshot), len(inferenceLocationKeys))
	}
	out := make(pyjson.Object, 0, len(inferenceLocationKeys))
	for _, key := range inferenceLocationKeys {
		found := false
		for _, m := range snapshot {
			if m.Key == key {
				if found {
					return nil, composeErr("inference_location has %q twice", key)
				}
				found = true
				out = append(out, m)
			}
		}
		if !found {
			return nil, composeErr("inference_location has no %q", key)
		}
	}
	return out, nil
}

// byokNulls is _gateway_byok_payload with no BYOK config: the cohort has
// none (decision 6).
var byokNulls = pyjson.Object{
	{Key: "byok_secret_ref", Value: nil},
	{Key: "byok_encrypted_secret", Value: nil},
	{Key: "byok_cache_key", Value: nil},
	{Key: "byok_key_hint", Value: nil},
	{Key: "byok_provider", Value: nil},
}

// providerMembers are the members the response and each route candidate
// share after upstream_model: provider, provider_name, inference_location
// and the optional wafer_zdr_required (gateway.py _gateway_candidate_payload,
// _gateway_provider_route_payload).
func providerMembers(c Candidate, location pyjson.Object) pyjson.Object {
	o := pyjson.Object{
		{Key: "provider", Value: c.Provider},
		{Key: "provider_name", Value: c.ProviderName},
		{Key: "inference_location", Value: location},
	}
	if c.WaferZDRRequired {
		o = append(o, pyjson.Member{Key: "wafer_zdr_required", Value: true})
	}
	return o
}

// responseData is _gateway_authorize_response's data for the cohort
// (gateway.py, §6), every member in insertion order, but timing, which
// the timing decorator appends last.
//
// The async-v1 additions (async.go) go between stage_d and tags, where
// _gateway_authorize_response splices **async_additions (G15 §2.1).
func responseData(in ComposeInput, generationID string, tags []ComposeTag, async Async,
	stream *streamPricing) (pyjson.Object, error) {
	locations := make([]pyjson.Object, len(in.Candidates))
	for i, c := range in.Candidates {
		loc, err := inferenceLocation(c.InferenceLocation)
		if err != nil {
			return nil, err
		}
		locations[i] = loc
	}
	first := in.Candidates[0]

	d := pyjson.Object{
		{Key: "authorization_id", Value: in.AuthorizationID},
		{Key: "generation_id", Value: generationID},
		{Key: "workspace_id", Value: in.WorkspaceID},
		{Key: "api_key_hash", Value: in.KeyHash},
	}
	for _, candidate := range in.Candidates {
		if in.OpenAISafety && candidate.Provider == "openai" {
			subject := "user\x00" + in.KeyOwnerID
			if in.KeyOwnerID == "" {
				subject = "workspace\x00" + in.WorkspaceID
			}
			digest := sha256.Sum256([]byte("trustedrouter/openai-safety/v1\x00" + subject))
			d = append(d, pyjson.Member{Key: "openai_safety_identifier", Value: hex.EncodeToString(digest[:])})
			break
		}
	}
	d = append(d, pyjson.Member{Key: "model", Value: first.Model},
		pyjson.Member{Key: "upstream_model", Value: first.UpstreamModel},
		pyjson.Member{Key: "endpoint_id", Value: first.EndpointID})
	d = append(d, providerMembers(first, locations[0])...)
	d = append(d,
		pyjson.Member{Key: "requested_model", Value: in.RequestedModel},
		pyjson.Member{Key: "response_model", Value: nil},
		pyjson.Member{Key: "hide_public_metadata", Value: false},
		pyjson.Member{Key: "usage_type", Value: usageCredits},
		pyjson.Member{Key: "limit_usage_type", Value: usageCredits},
		// money_pair: float(m) / 1_000_000, whose float the 200 writes
		// in pydantic-core's format (DumpsPydantic).
		pyjson.Member{Key: "estimated_cost", Value: float64(in.Estimate) / 1_000_000},
		pyjson.Member{Key: "estimated_cost_microdollars", Value: in.Estimate},
		pyjson.Member{Key: "credit_reservation_id", Value: in.ReservationID},
	)
	d = append(d, byokNulls...)
	regions := make([]any, len(in.Regions))
	for i, r := range in.Regions {
		var controlPlane any
		if r.ControlPlaneURL != nil {
			controlPlane = *r.ControlPlaneURL
		}
		regions[i] = pyjson.Object{
			{Key: "id", Value: r.ID},
			{Key: "name", Value: r.Name},
			{Key: "primary", Value: r.Primary},
			{Key: "enabled", Value: r.Enabled},
			{Key: "api_base_url", Value: r.APIBaseURL},
			{Key: "control_plane_url", Value: controlPlane},
		}
	}
	d = append(d,
		pyjson.Member{Key: "content_storage_enabled", Value: false},
		pyjson.Member{Key: "region", Value: in.Region},
		pyjson.Member{Key: "regions", Value: regions},
		pyjson.Member{Key: "broadcast_destinations", Value: []any{}},
		pyjson.Member{Key: "idempotent_replay", Value: false},
		pyjson.Member{Key: "additional_cost_reservation_microdollars", Value: int64(0)},
		pyjson.Member{Key: "receipt_fee_basis_points", Value: int64(0)},
		// billing_pricing_snapshot is None for a row with no pricing
		// snapshot, and a document for a stream's, whose promise
		// pricingSnapshot held.
		pyjson.Member{Key: "candidate_cost_reporting", Value: stream != nil},
		pyjson.Member{Key: "request_metadata_version", Value: int64(1)},
		pyjson.Member{Key: "native_batch_eligible", Value: false},
	)
	if stream != nil {
		// _gateway_stage_d_payload for a row whose reason is ok: the
		// snapshot's candidates and the estimate, the stream's cap.
		d = append(d,
			pyjson.Member{Key: "stage_d", Value: pyjson.Object{
				{Key: "eligible", Value: true},
				{Key: "reason", Value: StageDOK},
			}},
			pyjson.Member{Key: "candidate_prices", Value: stream.candidates},
			pyjson.Member{Key: "cap_micro", Value: in.Estimate},
		)
	} else {
		d = append(d, pyjson.Member{Key: "stage_d", Value: pyjson.Object{
			{Key: "eligible", Value: false},
			{Key: "reason", Value: in.StageDReason},
		}})
	}
	d = append(d, async.Members...)
	d = append(d,
		pyjson.Member{Key: "tags", Value: tagsObject(tags)},
		pyjson.Member{Key: "custom_model", Value: nil},
	)
	candidates := make([]any, len(in.Candidates))
	for i, c := range in.Candidates {
		o := pyjson.Object{
			{Key: "endpoint_id", Value: c.EndpointID},
			{Key: "model", Value: c.Model},
			{Key: "upstream_model", Value: c.UpstreamModel},
		}
		o = append(o, providerMembers(c, locations[i])...)
		o = append(o, pyjson.Member{Key: "usage_type", Value: usageCredits})
		o = append(o, byokNulls...)
		o = append(o, pyjson.Member{Key: "region", Value: in.Region})
		candidates[i] = o
	}
	d = append(d, pyjson.Member{Key: "route_candidates", Value: candidates})
	return d, nil
}

// renderHead writes {"data": data} with DumpsPydantic, the 200's encoder
// (decision 13), and cuts the closing "}}" so Render can append timing as
// data's last member. Any DumpsPydantic error is Stage's: the caller
// passes.
func renderHead(data pyjson.Object) ([]byte, error) {
	b, err := pyjson.DumpsPydantic(pyjson.Object{{Key: "data", Value: data}})
	if err != nil {
		return nil, composeErr("the 200 body: %v", err)
	}
	head, ok := bytes.CutSuffix(b, []byte("}}"))
	if !ok {
		return nil, composeErr("the 200 body does not end with data's close")
	}
	return head, nil
}

// Render is the 200's bytes: the body Stage encoded, then data.timing in
// §6's key order, appended last as the timing decorator appends it. After
// a read-back (an Unknown insert that landed, or Landed) Python answers
// from the row it read, whose tags decode from the sorted payload, so
// readBack writes tags sorted; every other byte is the same.
func (c Composed) Render(t Timing, readBack bool) []byte {
	head := c.inserted
	if readBack {
		head = c.readBack
	}
	out := make([]byte, 0, len(head)+160)
	out = append(out, head...)
	out = append(out, `,"timing":`...)
	out = appendTiming(out, t)
	return append(out, "}}"...)
}

// The 503 for an insert whose outcome is unknown and that a read-back did
// not find (decision 1): api_error's body as Starlette's JSONResponse
// writes it (json.dumps, ensure_ascii off, compact), extended by the
// timing decorator with a top-level data.timing beside error.
const (
	UnavailableStatus     = 503
	UnavailableRetryAfter = "1"
)

// unavailableError is api_error(503, "Authorization unavailable; retry",
// "service_unavailable")'s error object (gateway.py:1794-1807).
var unavailableError = pyjson.Object{
	{Key: "code", Value: int64(503)},
	{Key: "message", Value: "Authorization unavailable; retry"},
	{Key: "type", Value: "service_unavailable"},
	{Key: "source", Value: "router"},
}

// unavailableHead is the 503 body up to data.timing's value. json.dumps
// writes the error object as Dumps does, and with these values it cannot
// fail; it is encoded once, when the package loads, so a request never
// can.
var unavailableHead = func() []byte {
	b, err := pyjson.Dumps(pyjson.Object{{Key: "error", Value: unavailableError}}, pyjson.Options{})
	if err != nil {
		panic("gwauth: the 503 body: " + err.Error())
	}
	return append(b[:len(b)-1:len(b)-1], `,"data":{"timing":`...) // reopen the top-level object
}()

// Unavailable is decision 1's 503 body, timing in the top-level data.
func Unavailable(t Timing) []byte {
	out := make([]byte, 0, len(unavailableHead)+160)
	out = append(out, unavailableHead...)
	out = appendTiming(out, t)
	return append(out, "}}"...)
}

// appendTiming writes GatewayTiming.snapshot's six integers in its order
// (gateway_timing.py:54-60). Integers are the same bytes under json.dumps
// and pydantic-core.
func appendTiming(dst []byte, t Timing) []byte {
	for i, m := range [...]struct {
		key string
		v   int64
	}{
		{"total_ms", t.TotalMS},
		{"spanner_rpcs", t.SpannerRPCs},
		{"key_lookup_ms", t.KeyLookupMS},
		{"routing_ms", t.RoutingMS},
		{"store_ms", t.StoreMS},
		{"post_commit_ms", t.PostCommitMS},
	} {
		if i == 0 {
			dst = append(dst, '{')
		} else {
			dst = append(dst, ',')
		}
		dst = append(dst, '"')
		dst = append(dst, m.key...)
		dst = append(dst, `":`...)
		dst = strconv.AppendInt(dst, m.v, 10)
	}
	return append(dst, '}')
}

// Ticket is Python's sign-only answer. The edge validates its syntax and
// status URL; the enclave verifies the signature.
type Ticket struct {
	Eligible         bool
	SettlementTicket string
	StatusURL        string
	// Activity says that the settle may have an activity
	// (docs/design/async-settle-activity.md).
	Activity bool
}

// replayThenCost is where the 200 writes invocation_nonce when it has one:
// after idempotent_replay and before the additional cost reservation, both
// constants of every answer the edge composes (responseData).
const replayThenCost = `"idempotent_replay":false,"additional_cost_reservation_microdollars":`

// WithTicket changes only the response heads. The stored rows are unchanged.
// Callers use it only after Inserted or Landed proves durability.
//
// An eligible ticket's 200 is Python's (gateway.py, authorize_gateway's
// response): async_eligible true, the ticket and the status URL after the
// snapshot's hash, and invocation_nonce after idempotent_replay, which
// Python writes when async_eligible is true. The enclave binds async
// settlement only when that member is the ticket's own invocation_nonce
// claim (async_settlement.go, bindAsyncAuthorization), so without it an
// eligible ticket settles synchronously. A ticket Python signed for an
// answer that is not eligible leaves the member out, as Python does. An
// eligible ticket for a body that sent no nonce is refused: Python signs
// none, and the enclave would bind nothing to it.
func (c Composed) WithTicket(ticket Ticket) (Composed, error) {
	if c.async.Shape != AsyncSnapshot {
		return c, composeErr("a ticket needs a billing snapshot")
	}
	before, err := pyjson.DumpsPydantic(c.async.Members)
	if err != nil {
		return c, err
	}
	members := append(pyjson.Object(nil), c.async.Members...)
	members[0].Value = ticket.Eligible
	members = append(members, pyjson.Member{Key: "settlement_ticket", Value: ticket.SettlementTicket},
		pyjson.Member{Key: "settlement_status_url", Value: ticket.StatusURL})
	if ticket.Activity {
		members = append(members, pyjson.Member{Key: "settlement_activity", Value: true})
	}
	after, err := pyjson.DumpsPydantic(members)
	if err != nil {
		return c, err
	}
	before, after = before[1:len(before)-1], after[1:len(after)-1]
	if bytes.Count(c.inserted, before) != 1 || bytes.Count(c.readBack, before) != 1 {
		return c, composeErr("the response has no unique async snapshot")
	}
	inserted := bytes.Replace(c.inserted, before, after, 1)
	readBack := bytes.Replace(c.readBack, before, after, 1)
	if ticket.Eligible {
		if c.nonce == nil {
			return c, composeErr("an eligible ticket needs the request's invocation nonce")
		}
		nonce, err := pyjson.DumpsPydantic(*c.nonce)
		if err != nil {
			return c, err
		}
		at := []byte(replayThenCost)
		if bytes.Count(inserted, at) != 1 || bytes.Count(readBack, at) != 1 {
			return c, composeErr("the response has no unique place for the invocation nonce")
		}
		with := append(append([]byte(`"idempotent_replay":false,"invocation_nonce":`), nonce...),
			`,"additional_cost_reservation_microdollars":`...)
		inserted = bytes.Replace(inserted, at, with, 1)
		readBack = bytes.Replace(readBack, at, with, 1)
	}
	c.inserted, c.readBack = inserted, readBack
	return c, nil
}
