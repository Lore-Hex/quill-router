package auditor

import (
	"bytes"
	"crypto/sha1"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math/big"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// HarmlessGenerationTime is the one difference between a version 1 full record
// and Python's rows that is counted apart. Python's Generation.from_settle_body
// (src/trusted_router/storage_models.py) gives a generation its
// authorization's created_at, in its column and its payload, where the record
// has the settle's end (full_record_v1 in
// src/trusted_router/services/fastpath_settle.py). It is no part of the charge,
// the usage or retention (terminal_at).
const HarmlessGenerationTime = "generation_created_at"

// heartbeatFields are the members of an authorization's payload that Python's
// settled UPDATE copies from the row's own live columns as it commits
// (_AUTHORIZATION_HEARTBEAT_FIELDS and _SETTLED_PAYLOAD_SQL in
// src/trusted_router/storage_gcp_request_records.py). The settle does not know
// them and its record never carries them, so there is nothing to compare: the
// row's are passed over, and one in a record is a difference.
var heartbeatFields = []string{
	"heartbeat_seq", "heartbeat_at", "heartbeat_hash", "started_at", "selected_endpoint_id", "delivered_usage",
}

// settledFields are the members of an authorization's payload that its settle
// writes (GatewayAuthorization.record_finalization in
// src/trusted_router/storage_models.py), but for settled itself. The rest are
// as it was admitted, so a row that is not settled has those to compare.
var settledFields = []string{
	"finalization_outcome", "finalized_cost_microdollars", "finalized_usage_type", "finalized_generation_id",
	"finalized_model_id", "finalized_provider", "finalized_region", "finalized_input_tokens", "finalized_output_tokens",
	"finalized_reasoning_tokens", "finalized_cached_input_tokens", "gateway_request_id",
}

// leasedMicro is what Python writes for a leased request's reservation, for
// what it holds and for what its settle came to (_authorize_gateway_leased and
// typed_finalize_leased_result in src/trusted_router/storage_gcp.py). The lease
// holds the credit and the charge is in its consumed, and the credit
// reconciliation adds the two, so an amount here would count it twice.
const leasedMicro = 0

// The members of a version 1 full record, every one of them always there
// (full_record_v1).
var (
	recordFields = []string{
		"v", "boot", "kind", "authorization_id", "workspace_id", "key_hash", "reservation_id", "charge", "estimate",
		"usage_type", "finished_at", "authorization", "generation", "activity", "benchmark", "key_usage",
	}
	recordAuthorizationFields = []string{
		"authorization_id", "payload", "finalization_outcome", "finalized_cost_microdollars", "gateway_request_id",
	}
	recordGenerationFields = []string{"generation_id", "workspace_id", "key_hash", "created_at", "payload"}
	recordActivityFields   = []string{"shard", "event_id", "event_kind", "payload"}
	recordBenchmarkFields  = []string{"shard", "event_id", "payload"}
	recordKeyUsageFields   = []string{"key_hash", "amount", "book_to_byok"}
)

// The records with no version that are written on purpose, by their members:
// Python's short one (full_record in fastpath_settle.py), which a settle has
// while TR_FASTPATH_FULL_RECORD is off or when its full one is over the limit,
// and the load generator's (internal/loadgen), which has no rows of Python's
// at all.
var (
	shortRecordFields = []string{"boot", "kind", "authorization_id", "workspace_id", "generation_id", "model", "charge", "estimate"}
	loadRecordFields  = []string{"boot", "charge", "request"}
)

// syntheticApp is the name Python gives the app of the monitor's requests
// (SYNTHETIC_APP_NAME in src/trusted_router/storage_models.py).
const syntheticApp = "TrustedRouter Synthetic"

// generationRequired are the members that Python cannot read a generation's
// payload without: the fields of Generation that have no default. The
// authorization's are each held to a fact that is always there.
var generationRequired = strings.Fields(`id request_id workspace_id key_hash model provider_name app tokens_prompt
	tokens_completion total_cost_microdollars usage_type speed_tokens_per_second finish_reason status streamed`)

// The members Python gives each payload (GatewayAuthorization and Generation in
// src/trusted_router/storage_models.py), which a difference may name. Any other
// is "unlisted": a name comes from the rows, and only these are known to be
// no one's data. A member missing here is still compared.
var (
	authorizationMembers = members(`id workspace_id key_hash model_id provider usage_type estimated_microdollars
		credit_reservation_id key_reserved_microdollars settled created_at requested_model_id candidate_model_ids region
		endpoint_id candidate_endpoint_ids idempotency_key tags idempotency_fingerprint app_id app_markup_basis_points
		app_owner_user_id receipt_fee_basis_points rampart_fee_basis_points custom_model_id custom_model_revision
		custom_model_markup_basis_points custom_model_owner_user_id user_provided_model_id user_provided_model_revision
		user_model_prompt_price_microdollars_per_m user_model_completion_price_microdollars_per_m
		user_model_owner_user_id additional_cost_reservation_microdollars native_batch_eligible video_pricing_snapshot
		settlement expires_at started_at heartbeat_seq heartbeat_at heartbeat_hash selected_endpoint_id delivered_usage
		pricing_snapshot candidate_tariffs stage_d_boot_kid invocation_nonce gateway_request_id stage_d_reason stage_d_prompt_tokens
		stage_d_max_output_tokens finalization_outcome finalized_cost_microdollars finalized_usage_type
		finalized_generation_id finalized_model_id finalized_provider finalized_region finalized_input_tokens
		finalized_output_tokens finalized_reasoning_tokens finalized_cached_input_tokens fastpath_envelope
		fastpath_end_of_life lease_mark zero_reap_at`)
	generationMembers = members(`id request_id workspace_id key_hash model provider_name app tokens_prompt
		tokens_completion total_cost_microdollars usage_type speed_tokens_per_second finish_reason status streamed app_id
		rampart_byok_reference_microdollars app_markup_microdollars custom_model_markup_microdollars usage_estimated
		settled_from cached_input_tokens reasoning_tokens tool_calls created_at provider elapsed_milliseconds
		first_token_milliseconds ttfb_milliseconds region user session_id http_referer app_categories tags
		gateway_request_id synthetic client_source client_sdk client_sdk_version client_lang client_runtime client_os
		client_arch client_timeout_ms client_attempt client_prev_outcome client_prev_error_class client_prev_host
		client_prev_elapsed_ms client_since_first_ms client_stream client_failover_used operator_cost_microdollars
		custom_model_id route_type video_input_mode video_duration_seconds video_resolution video_aspect_ratio
		video_generate_audio requested_model`)
)

func members(list string) map[string]bool {
	set := map[string]bool{}
	for _, name := range strings.Fields(list) {
		set[name] = true
	}
	return set
}

// names are the differences found in a settle, each once, in the order found.
type names struct {
	list []string
	seen map[string]bool
}

func (n *names) add(name string) {
	if n.seen[name] {
		return
	}
	if n.seen == nil {
		n.seen = map[string]bool{}
	}
	n.seen[name] = true
	n.list = append(n.list, name)
}

func (n *names) when(differs bool, name string) {
	if differs {
		n.add(name)
	}
}

// twice names each member of from that is not the fact it states. A number is
// an integer in both, which Python and Go each write in one way.
func (n *names) twice(prefix string, from map[string]any, facts []twice) {
	for _, f := range facts {
		same := jsonEqual(from[f.member], f.want)
		if want, isNumber := f.want.(json.Number); isNumber {
			same = from[f.member] == want
		}
		n.when(!same, prefix+f.member)
	}
}

// fullRecordV1 is a version 1 full record.
type fullRecordV1 struct {
	boot string
	// ids are the authorization's, as the record's three places for it state it:
	// one, unless they differ.
	ids                                   []string
	authorizationID, workspaceID, keyHash string
	reservationID                         *string
	charge, estimate                      int64
	usageType, finishedAt                 string
	// Nil when the record has none, which is a difference for the first three.
	// The two events' shards and what is in their payloads are held by the golden
	// vectors alone: their rows are gone in seconds.
	authorization                 *fullRecordAuthorization
	generation                    *fullRecordGeneration
	activity, benchmark, keyUsage map[string]any
	// The payloads of the first two, nil where they cannot be read.
	admission, product map[string]any
}

type fullRecordAuthorization struct {
	authorizationID, outcome string
	payload                  string
	cost                     int64
	gatewayRequestID         *string
}

type fullRecordGeneration struct {
	generationID, workspaceID, keyHash, createdAt, payload string
}

// readRecord is what tr_lease_record has for a settle: nothing, one written
// without a version on purpose, a version 1 full record, or one that cannot be
// read; and what is wrong with it or with its row, which a winner's unreadable
// work is beside a missing record too.
type readRecord struct {
	missing, short bool
	// load is whether a short one is the load generator's, and shortID the
	// authorization's id that one of Python's states.
	load    bool
	shortID string
	full    *fullRecordV1
	diffs   names
}

// ids are the authorization's, as the record states it: none in the load
// generator's, or in one that cannot be read.
func (r *readRecord) ids() []string {
	if r.full != nil {
		return r.full.ids
	}
	if r.shortID != "" {
		return []string{r.shortID}
	}
	return nil
}

// readFullRecord reads the record of a settle. With the winner's digest held,
// the body is the one that won, byte for byte; what is still wrong with it is
// what its writer wrote: every member that is missing or of the wrong kind is
// named, whatever else is wrong. The row's own columns are another writer's, the
// node's, and what a repeated terminal is answered from once the pack is gone
// (store.WrittenDisposition), so they are held to the pack too. A wrong one
// keeps nothing from being compared: whether what it misstates reached Python's
// rows is the next question. Neither does a wrong member of a version 1 body,
// unless it has no authorization's id at all, which says whose rows to read.
func readFullRecord(row store.LeaseRecord, found bool, s packSettle) (read readRecord) {
	diffs := &read.diffs
	diffs.when(s.misread, "winner.work")
	if s.digest == nil {
		read.missing = !found
		return read
	}
	if !found {
		read.missing = true
		return read
	}
	diffs.when(row.Ref.Workspace != s.lease.Workspace, "lease_record.workspace_id")
	diffs.when(row.Ref.LeaseID != s.lease.LeaseID, "lease_record.lease_id")
	diffs.when(row.Outcome != "settled", "lease_record.outcome")
	diffs.when(row.Cost != spanner.NullInt64{Int64: s.charge, Valid: true}, "lease_record.cost")
	diffs.when(!bytes.Equal(row.WinnerDigest, s.digest), "lease_record.winner_digest")
	if sum := sha256.Sum256(row.Body); !bytes.Equal(sum[:], s.digest) {
		diffs.add("record.digest")
		return read
	}
	diffs.when(!bytes.Equal(row.BootBinding, bootOf(row.Body)), "lease_record.boot_binding")
	tree, err := pyjson.Decode(row.Body)
	top, isObject := object(tree)
	if err != nil || !isObject {
		diffs.add("record.body")
		return read
	}
	if _, versioned := top["v"]; !versioned {
		read.shortID = readShortRecord(top, s, diffs)
		read.short = len(diffs.list) == 0
		read.load = read.short && top["kind"] == nil
		return read
	}
	if top["v"] != json.Number("1") {
		diffs.add("record.v")
		return read
	}
	var full fullRecordV1
	r := recordReader{diffs}
	r.object("record", top, recordFields)
	r.want(top["kind"] == "settle", "record.kind")
	// The fast path admits no request without its boot's id.
	full.boot = r.text("record", top, "boot")
	full.authorizationID = r.text("record", top, "authorization_id")
	full.workspaceID = r.text("record", top, "workspace_id")
	full.keyHash = r.text("record", top, "key_hash")
	full.reservationID = r.textOrNull("record", top, "reservation_id")
	full.charge = r.whole("record", top, "charge")
	full.estimate = r.whole("record", top, "estimate")
	r.want(full.estimate >= 0, "record.estimate")
	// A lease lets in only what every candidate of is paid for in credits
	// (_authorize_gateway in gateway.py, snap.CreditsOnly in edge/decide.go). A
	// settle by its model alone can still come to be of the customer's own provider
	// key, where the catalog of the day has that model by no other
	// (default_endpoint_for_model). It charges nothing (fastpath_settle.charge_for).
	full.usageType = r.text("record", top, "usage_type")
	r.want(full.usageType == credits || full.usageType == ownKey && s.charge == 0, "record.usage_type")
	full.finishedAt = r.text("record", top, "finished_at")
	// A full record is sent with its origin, and its winner keeps that where it
	// keeps when the record was published.
	r.want(s.origin.PublishBegan.IsZero() || s.origin.Origin != "", "winner.origin")

	ids := []string{full.authorizationID}
	if auth := r.needed("record.authorization", top["authorization"], recordAuthorizationFields); auth != nil {
		full.authorization = &fullRecordAuthorization{
			authorizationID:  r.text("record.authorization", auth, "authorization_id"),
			outcome:          r.text("record.authorization", auth, "finalization_outcome"),
			cost:             r.whole("record.authorization", auth, "finalized_cost_microdollars"),
			gatewayRequestID: r.textOrNull("record.authorization", auth, "gateway_request_id"),
		}
		full.admission = r.payload("record.authorization", auth)
		full.authorization.payload, _ = auth["payload"].(string)
		ids = append(ids, full.authorization.authorizationID)
	}
	// Every settle has a generation and its activity event, one that charges
	// nothing too: both that Python builds a settle from make one (gateway.py and
	// settle_outbox_apply.py).
	if gen := r.needed("record.generation", top["generation"], recordGenerationFields); gen != nil {
		full.generation = &fullRecordGeneration{
			generationID: r.text("record.generation", gen, "generation_id"),
			workspaceID:  r.text("record.generation", gen, "workspace_id"),
			keyHash:      r.text("record.generation", gen, "key_hash"),
			createdAt:    r.text("record.generation", gen, "created_at"),
		}
		full.product = r.payload("record.generation", gen)
		full.generation.payload, _ = gen["payload"].(string)
	}
	if full.activity = r.needed("record.activity", top["activity"], recordActivityFields); full.activity != nil {
		r.event("record.activity", full.activity)
		r.text("record.activity", full.activity, "event_kind")
	}
	if full.benchmark = r.objectOrNull("record.benchmark", top["benchmark"], recordBenchmarkFields); full.benchmark != nil {
		r.event("record.benchmark", full.benchmark)
	}
	if full.keyUsage = r.objectOrNull("record.key_usage", top["key_usage"], recordKeyUsageFields); full.keyUsage != nil {
		r.text("record.key_usage", full.keyUsage, "key_hash")
		r.whole("record.key_usage", full.keyUsage, "amount")
		_, isBool := full.keyUsage["book_to_byok"].(bool)
		r.want(isBool, "record.key_usage.book_to_byok")
	}
	stated, _ := full.admission["id"].(string)
	for _, id := range append(ids, stated) {
		if id != "" && !slices.Contains(full.ids, id) {
			full.ids = append(full.ids, id)
		}
	}
	if len(full.ids) > 0 {
		read.full = &full
	}
	return read
}

// authorizationForm is an authorization's id ("gwa-" and more), no longer than its
// column. What a short record states is named only in this form: no row has been
// read that would show that it is an id and nothing else.
var authorizationForm = regexp.MustCompile(`^gwa-[0-9A-Za-z-]{1,60}$`)

// readShortRecord names what is wrong with a record that has no version. It is
// one of the two that are written on purpose only if each member is what its
// writer writes there, and what the lease knows of the settle agrees. It returns
// the authorization's id that Python's states.
func readShortRecord(top map[string]any, s packSettle, diffs *names) (id string) {
	r := recordReader{diffs}
	switch {
	case hasExactly(top, shortRecordFields):
		r.want(top["kind"] == "settle", "record.kind")
		id = r.text("record", top, "authorization_id")
		r.want(r.text("record", top, "workspace_id") == s.lease.Workspace, "record.workspace_id")
		r.want(top["generation_id"] == generationIDForAuthorization(id), "record.generation_id")
		r.text("record", top, "model")
		// What the lease held is no more than the request may use. Work that
		// cannot be read, which is told of by itself, says nothing was.
		r.want(r.whole("record", top, "estimate") >= max(s.estimate, 0), "record.estimate")
		// Python sends this one without an origin (forward_terminal).
		r.want(s.origin.Origin == "", "winner.origin")
	case hasExactly(top, loadRecordFields):
		r.text("record", top, "request")
		// It settles as the control plane's synchronous route does
		// (internal/loadgen), by a node that keeps origins or one from before.
		r.want(s.origin.Origin == "" || s.origin.Origin == "sync", "winner.origin")
	default:
		diffs.add("record.v")
		return ""
	}
	// A boot that bootOf cannot read is no boot to it.
	boot := r.text("record", top, "boot")
	binding, err := base64.StdEncoding.DecodeString(boot)
	r.want(err == nil && base64.StdEncoding.EncodeToString(binding) == boot, "record.boot")
	r.want(r.whole("record", top, "charge") == s.charge, "record.charge")
	return id
}

// recordReader reads a record's members and names each that is wrong.
type recordReader struct{ diffs *names }

func (r recordReader) want(ok bool, name string) { r.diffs.when(!ok, name) }

func (r recordReader) object(name string, got map[string]any, fields []string) {
	for _, f := range fields {
		_, has := got[f]
		r.want(has, name+"."+f)
	}
	for f := range got {
		r.want(slices.Contains(fields, f), name+".unlisted")
	}
}

func (r recordReader) objectOrNull(name string, v any, fields []string) map[string]any {
	if v == nil {
		return nil
	}
	got, ok := object(v)
	if !ok {
		r.want(false, name)
		return nil
	}
	r.object(name, got, fields)
	return got
}

// needed is objectOrNull of an object that is always there.
func (r recordReader) needed(name string, v any, fields []string) map[string]any {
	r.want(v != nil, name)
	return r.objectOrNull(name, v, fields)
}

func (r recordReader) event(name string, got map[string]any) {
	r.whole(name, got, "shard")
	r.text(name, got, "event_id")
	r.payload(name, got)
}

func (r recordReader) text(name string, from map[string]any, field string) string {
	s, _ := from[field].(string)
	r.want(s != "", name+"."+field)
	return s
}

func (r recordReader) textOrNull(name string, from map[string]any, field string) *string {
	if from[field] == nil {
		return nil
	}
	s, ok := from[field].(string)
	r.want(ok, name+"."+field)
	return &s
}

func (r recordReader) whole(name string, from map[string]any, field string) int64 {
	literal, ok := from[field].(json.Number)
	n, err := strconv.ParseInt(string(literal), 10, 64)
	r.want(ok && err == nil, name+"."+field)
	return n
}

func (r recordReader) payload(name string, from map[string]any) map[string]any {
	s, _ := from["payload"].(string)
	payload, ok := decodePayload(s)
	r.want(ok, name+".payload")
	return payload
}

// object is a decoded object's members by name. pyjson.Decode refuses a name
// given twice.
func object(v any) (map[string]any, bool) {
	list, ok := v.(pyjson.Object)
	if !ok {
		return nil, false
	}
	out := make(map[string]any, len(list))
	for _, m := range list {
		out[m.Key] = m.Value
	}
	return out, true
}

func hasExactly(got map[string]any, fields []string) bool {
	return len(got) == len(fields) && !slices.ContainsFunc(fields, func(f string) bool { _, has := got[f]; return !has })
}

func decodePayload(s string) (map[string]any, bool) {
	tree, err := pyjson.Decode([]byte(s))
	if err != nil {
		return nil, false
	}
	return object(tree)
}

// createdIn is the created_at that an authorization's payload states, and whether
// that is as Python writes a time.
func createdIn(payload map[string]any) (time.Time, bool) {
	text, _ := payload["created_at"].(string)
	at, err := time.Parse(time.RFC3339Nano, text)
	return at, err == nil && pyjson.ISOFormat(at) == text
}

// endOf is the settle's end, as full_record_v1 works it out: the authorization's
// created_at and its generation's elapsed milliseconds, or created_at alone
// where that is past what Python's datetime holds.
func endOf(generation map[string]any, created time.Time) (time.Time, bool) {
	if generation["elapsed_milliseconds"] == nil {
		return created, true
	}
	literal, _ := generation["elapsed_milliseconds"].(json.Number)
	elapsed, ok := new(big.Int).SetString(string(literal), 10)
	if !ok {
		return created, false
	}
	room := (time.Date(9999, 12, 31, 23, 59, 59, 999_999_000, time.UTC).UnixMicro() - created.UnixMicro()) / 1000
	if elapsed.Sign() <= 0 || elapsed.Cmp(big.NewInt(room)) > 0 {
		return created, true
	}
	return time.UnixMicro(created.UnixMicro() + elapsed.Int64()*1000).UTC(), true
}

// twice is a fact a record states in two places, or one that the lease or the
// authorization's id gives.
type twice struct {
	member string
	want   any
}

// orNull is the JSON value of a string that may not be there.
func orNull(s *string) any {
	if s == nil {
		return nil
	}
	return *s
}

// given is whether a member is there, as text that is not empty.
func given(v any) bool {
	s, _ := v.(string)
	return s != ""
}

// or is Python's or, of two members that are text or not there.
func or(a, b any) any {
	if a == nil || a == "" {
		return b
	}
	return a
}

func number(n int64) json.Number { return json.Number(strconv.FormatInt(n, 10)) }

// isWhole is whether a number is written as Python and Go each write an integer.
func isWhole(v any) bool {
	n, _ := v.(json.Number)
	whole, ok := new(big.Int).SetString(string(n), 10)
	return ok && whole.String() == string(n)
}

// count is a generation's count as the authorization is finalized with it
// (GatewayAuthorization._record_generation_facts): never under nought.
func count(v any) any {
	if n, ok := v.(json.Number); ok && strings.HasPrefix(string(n), "-") {
		return number(0)
	}
	return v
}

// settleCompare is one settle's comparison. What it finds is in missing, the
// rows that are not there or not settled; diffs, every difference, those that
// can be told without a missing row or of one not settled among them; and
// harmless, whether the generation's time alone differs, for
// HarmlessGenerationTime's reason.
type settleCompare struct {
	s    packSettle
	rec  *fullRecordV1
	rows *compareRows
	open func(string) (SealedHold, bool)

	// id is the authorization's, of those the record states (authorizationOf),
	// and generationID the one it makes.
	id, generationID string
	// created is the authorization's, by its column, which Python reads it
	// from; finished the settle's end by that and the generation. Each is zero
	// where nothing that can be read says when it was.
	created, finished time.Time
	// admission and product are the payloads of the authorization and of the
	// generation that the rest is held to: the record's, or where that cannot
	// be read the row's own. So is requestID, the authorization's
	// gateway_request_id.
	admission, product map[string]any
	requestID          any

	missing names
	// diffs begins with what was wrong with the record and its own row.
	diffs    names
	harmless bool
}

// outlive makes a difference of a record that what defers it cannot get through,
// and stops nothing: a record can hold anything, and the process has leases of its
// own.
func (c *settleCompare) outlive() {
	if recover() != nil {
		c.diffs.add("comparison")
	}
}

// authorizationOf is the authorization that a record is of. Where it states
// more ids than one, that is the one whose row carries the envelope sealed for
// the winner, so that a wrong copy hides neither the rows nor what is in them.
func (c *settleCompare) authorizationOf() (id string) {
	defer c.outlive()
	id = c.rec.ids[0]
	if len(c.rec.ids) > 1 {
		for _, stated := range c.rec.ids {
			payload, _ := decodePayload(c.rows.auths[stated].Payload.StringVal)
			if _, sealed := c.hold(payload); sealed {
				return stated
			}
		}
	}
	return id
}

// hold is what the envelope of an authorization's payload was sealed with, and
// whether that was for this winner.
func (c *settleCompare) hold(payload map[string]any) (SealedHold, bool) {
	sealed, _ := payload["fastpath_envelope"].(string)
	hold, opened := c.open(sealed)
	return hold, opened && hold.Auth == c.s.leaseAuth && hold.Lease == c.s.lease
}

// admittedWith is what the authorization says it was admitted with, as its
// envelope is sealed with it.
func (c *settleCompare) admittedWith() string {
	rec, auth := c.rec, c.admission
	key, _ := auth["idempotency_key"].(string)
	fingerprint, _ := auth["idempotency_fingerprint"].(string)
	reservation, _ := auth["credit_reservation_id"].(string)
	return marks.Admission(c.id, reservation, gwauth.ScopeOf(c.s.lease.Workspace, rec.keyHash, key), fingerprint, rec.estimate)
}

// compare holds a settle's full record to what its lease's pack says won and to
// itself, and Python's rows to the record. A payload of the record that cannot
// be read hides nothing of the row's: that one is held to the same facts in its
// place.
func (c *settleCompare) compare() {
	defer c.outlive()
	c.generationID = generationIDForAuthorization(c.id)
	auth, found := c.rows.auths[c.id]
	row, _ := decodePayload(auth.Payload.StringVal)
	gen, made := c.rows.generations[c.generationID]
	outcome, readable := decodePayload(gen.Payload)

	c.admission, c.product = c.rec.admission, c.rec.product
	if c.admission == nil {
		c.admission = row
	}
	if c.product == nil {
		c.product = outcome
	}
	c.requestID = c.admission["gateway_request_id"]
	if c.rec.authorization != nil {
		c.requestID = orNull(c.rec.authorization.gatewayRequestID)
	}
	created, stated := createdIn(c.admission)
	if found {
		created = auth.CreatedAt.UTC().Truncate(time.Microsecond)
		stated = c.admission["created_at"] == pyjson.ISOFormat(created)
	}
	c.created = created
	c.diffs.when(c.rec.admission != nil && !stated, "record.authorization.payload.created_at")

	c.record()
	if c.rec.product != nil {
		c.holdProduct("record.generation.payload.")
	}
	if c.rec.admission != nil {
		c.holdAdmission("record.authorization.payload.", true)
	}
	c.events()
	if found {
		if c.rec.admission == nil && row != nil {
			c.holdAdmission("authorization.payload.", auth.Settled)
		}
		c.authorization(auth, row)
		for _, id := range reservationsNamed(auth, row) {
			c.reservation(id)
		}
	} else {
		c.missing.add("authorization")
	}
	if !made {
		c.missing.add("generation")
		return
	}
	if c.rec.product == nil && readable {
		c.holdProduct("generation.payload.")
	}
	c.generation(gen, outcome, readable)
}

// reservationsNamed are the reservations that an authorization's row names, in
// its column and in its payload: one, unless the two differ. The payload's is
// the one Python settles (read_gateway_authorization in
// src/trusted_router/storage_gcp_request_records.py).
func reservationsNamed(row store.CompareAuthRow, payload map[string]any) []string {
	var ids []string
	if row.ReservationID.Valid {
		ids = append(ids, row.ReservationID.StringVal)
	}
	if id, named := payload["credit_reservation_id"].(string); named && !slices.Contains(ids, id) {
		ids = append(ids, id)
	}
	return ids
}

// fingerprintForm is how both that fingerprint a request write it
// (_gateway_authorize_fingerprint in gateway.py, gwauth.IdentityOf).
var fingerprintForm = regexp.MustCompile(`^[0-9a-f]{64}$`)

// requestID is whether a gateway's request id is there as the gateway writes it,
// or not at all: the recovery that looks a request up by it refuses any other
// (_GATEWAY_REQUEST_ID_RE in client_context.py).
func requestID(v any) bool {
	id, _ := v.(string)
	return v == nil || requestIDForm.MatchString(id)
}

var requestIDForm = regexp.MustCompile(`^rlog_[0-9a-f]{32}$`)

// admittedKey is whether an idempotency key is as both that admit a request
// with one write it: stripped, and no longer than they take
// (_gateway_idempotency_key in gateway.py, gwauth.IdentityOf).
func admittedKey(v any) bool {
	key, _ := v.(string)
	// What Python strips: \x1c to \x1f are space to it, and not to Go.
	space := func(r rune) bool { return unicode.IsSpace(r) || '\x1c' <= r && r <= '\x1f' }
	return key != "" && strings.TrimFunc(key, space) == key && utf8.RuneCountInString(key) <= 256
}

// record holds the record, but for its payloads and events, to the lease and to
// itself. One writer makes every copy of a fact, so two that agree prove
// nothing that the lease or the authorization's id can: each copy is held to
// those by itself.
func (c *settleCompare) record() {
	s, rec, diffs := c.s, c.rec, &c.diffs
	diffs.when(rec.charge != s.charge, "record.charge")
	diffs.when(rec.authorizationID != c.id, "record.authorization_id")
	// Every leased authorization is admitted with a reservation, which keeps
	// its idempotency key.
	diffs.when(rec.reservationID == nil, "record.reservation_id")
	diffs.when(rec.workspaceID != s.lease.Workspace, "record.workspace_id")
	diffs.when(c.frozen() && rec.usageType != credits, "record.usage_type")
	if auth := rec.authorization; auth != nil {
		diffs.when(auth.authorizationID != c.id, "record.authorization.authorization_id")
		diffs.when(auth.outcome != "settled", "record.authorization.finalization_outcome")
		diffs.when(auth.cost != s.charge, "record.authorization.finalized_cost_microdollars")
	}
	diffs.when(!requestID(c.requestID), "record.authorization.gateway_request_id")
	if kid, has := c.admission["stage_d_boot_kid"].(string); has {
		diffs.when(rec.boot != base64.StdEncoding.EncodeToString([]byte(kid)), "record.boot")
	}
	if g := rec.generation; g != nil {
		diffs.when(g.generationID != c.generationID, "record.generation.generation_id")
		diffs.when(g.workspaceID != s.lease.Workspace, "record.generation.workspace_id")
		diffs.when(g.keyHash != rec.keyHash, "record.generation.key_hash")
		diffs.when(g.createdAt != rec.finishedAt, "record.generation.created_at")
	}
	// What the generation says is all there is to hold the settle's end to.
	if c.product != nil && !c.created.IsZero() {
		finished, ok := endOf(c.product, c.created)
		c.finished = finished
		diffs.when(!ok || rec.finishedAt != pyjson.ISOFormat(finished), "record.finished_at")
	}
}

// events holds the record's two events and its key's usage to the same.
func (c *settleCompare) events() {
	s, rec, diffs := c.s, c.rec, &c.diffs
	// Each generation is measured but one whose app is the monitor's name
	// (SpannerGenerations.benchmark_sample), which from_settle_body gives any
	// settle that says it is synthetic.
	diffs.when(c.product != nil && (rec.benchmark == nil) != (c.product["app"] == syntheticApp), "record.benchmark")
	// A generation has one activity event, named for it.
	if rec.activity != nil {
		diffs.twice("record.activity.", rec.activity, []twice{{"event_id", c.generationID}, {"event_kind", "activity"}})
	}
	if rec.benchmark != nil {
		diffs.twice("record.benchmark.", rec.benchmark, []twice{{"event_id", "bench-" + uuidOf(c.generationID)}})
	}
	// The key's usage is the charge, when there is one.
	diffs.when((rec.keyUsage == nil) != (s.charge == 0), "record.key_usage")
	if rec.keyUsage != nil {
		diffs.twice("record.key_usage.", rec.keyUsage, []twice{
			{"key_hash", rec.keyHash}, {"amount", number(s.charge)}, {"book_to_byok", false},
		})
	}
}

// holdAdmission holds an authorization's payload to what the lease, the rest of
// the record and the generation say of it. One that is not settled has only what
// it was admitted with.
func (c *settleCompare) holdAdmission(prefix string, settled bool) {
	s, rec, diffs, auth := c.s, c.rec, &c.diffs, c.admission
	// It is this winner's only with the envelope sealed for it. The hold's end
	// is beside the envelope too, for Python, which cannot open one and goes by
	// that to tell of a hold that should have ended
	// (fastpath_settle._end_of_life).
	if hold, sealed := c.hold(auth); sealed {
		// Work that cannot be read is told of by itself.
		diffs.when(!s.misread && s.estimate != hold.Estimate, "winner.est")
		// The estimate is of all that the request may use, and the hold of as
		// much of that as is held for.
		diffs.when(rec.estimate < hold.Estimate, prefix+"estimated_microdollars")
		// Stage D lets a lease's every stream in, and nothing else
		// (pilot_stream_reason, _stage_d_eligibility_reason), with the tokens that
		// its heartbeats are held to (_usage_exceeds_authorized_tokens).
		diffs.when((auth["stage_d_reason"] == gwauth.StageDOK) != hold.Stream, prefix+"stage_d_reason")
		for _, f := range []string{"stage_d_prompt_tokens", "stage_d_max_output_tokens"} {
			diffs.when(hold.Stream && (!isWhole(auth[f]) || count(auth[f]) != auth[f]), prefix+f)
		}
		diffs.when(hold.Stream && auth["stage_d_max_output_tokens"] == number(0), prefix+"stage_d_max_output_tokens")
		diffs.when(!endsAt(auth["fastpath_end_of_life"], hold.EndOfLife), prefix+"fastpath_end_of_life")
		// A settle of a marked row is asked of its lease only if the row is as
		// it was admitted, so its envelope always says how that was.
		diffs.when((hold.Admission != "" || c.rows.auths[c.id].LeaseMark.Valid) && hold.Admission != c.admittedWith(), prefix+"fastpath_envelope")
	} else {
		diffs.add(prefix + "fastpath_envelope")
	}
	// Whose the records are is written with the row in both places.
	if row, found := c.rows.auths[c.id]; found {
		var mark any
		if row.LeaseMark.Valid {
			mark = row.LeaseMark.StringVal
		}
		diffs.when(auth["lease_mark"] != mark, prefix+"lease_mark")
	}
	c.holdCandidates(prefix)
	diffs.when(!given(auth["stage_d_boot_kid"]), prefix+"stage_d_boot_kid")
	// The authorize gives each request a key if its caller did not, and a retry
	// is refused unless its fingerprint is the one admitted with the key. It
	// makes every copy of the two, so the rows would agree on one left out, or
	// on something else in its place.
	diffs.when(!admittedKey(auth["idempotency_key"]), prefix+"idempotency_key")
	fingerprint, _ := auth["idempotency_fingerprint"].(string)
	diffs.when(!fingerprintForm.MatchString(fingerprint), prefix+"idempotency_fingerprint")
	diffs.twice(prefix, auth, []twice{
		{"id", c.id}, {"workspace_id", s.lease.Workspace}, {"key_hash", rec.keyHash},
		{"credit_reservation_id", orNull(rec.reservationID)}, {"estimated_microdollars", number(rec.estimate)},
		{"usage_type", credits},
	})
	holdNoOneElse(diffs, prefix, auth, admittedAtNone)
	// A signed receipt costs one fee (_authorize_gateway), in the charge.
	if fee := auth["receipt_fee_basis_points"]; fee != number(receiptFee) {
		holdNoOneElse(diffs, prefix, auth, []string{"receipt_fee_basis_points"})
	}
	diffs.when(or(auth["settlement"], "local") != "local", prefix+"settlement")
	diffs.when(auth["native_batch_eligible"] != nil && auth["native_batch_eligible"] != false, prefix+"native_batch_eligible")
	for _, f := range []string{"custom_model_id", "user_provided_model_id"} {
		// Python tells them by whether they are there: one that is empty too is
		// another's model to it.
		diffs.when(auth[f] != nil, prefix+f)
	}
	if !settled {
		return
	}
	if rec.admission != nil {
		for _, f := range heartbeatFields {
			_, has := auth[f]
			diffs.when(has, prefix+f)
		}
	}
	diffs.twice(prefix, auth, []twice{
		{"settled", true}, {"finalization_outcome", "settled"}, {"finalized_cost_microdollars", number(s.charge)},
		{"finalized_usage_type", c.rec.usageType}, {"gateway_request_id", c.requestID},
		{"finalized_generation_id", c.generationID},
	})
	if g := c.product; g != nil {
		// One admitted without a request id takes its generation's.
		diffs.when(g["gateway_request_id"] != nil && auth["gateway_request_id"] == nil, prefix+"gateway_request_id")
		diffs.twice(prefix, auth, []twice{
			{"finalized_model_id", g["model"]}, {"finalized_region", g["region"]},
			{"finalized_provider", g["provider"]},
			{"finalized_input_tokens", count(g["tokens_prompt"])},
			{"finalized_output_tokens", count(g["tokens_completion"])},
			{"finalized_reasoning_tokens", count(g["reasoning_tokens"])},
			{"finalized_cached_input_tokens", count(g["cached_input_tokens"])},
		})
		// Served by one of its candidates' models, and one with frozen prices at
		// one of its endpoints, since it has prices for no other. Anything else
		// that is settled by its model alone can be served where the catalog of the
		// day has that model, once the endpoint it was let in to is gone
		// (_select_authorized_endpoint). A generation that does not say which model
		// is told of by itself.
		if given(g["model"]) {
			models, _ := auth["candidate_model_ids"].([]any)
			endpoints, _ := auth["candidate_endpoint_ids"].([]any)
			diffs.when(!slices.Contains(models, g["model"]), prefix+"candidate_model_ids")
			// By the two as they were let in together: a model's name can have an @.
			at, served := endpointOf(g["model"], g["provider"]), false
			for i := range min(len(endpoints), len(models)) {
				served = served || endpoints[i] == at && models[i] == g["model"]
			}
			diffs.when(c.frozen() && !served, prefix+"candidate_endpoint_ids")
		}
	}
}

// A lease admits no request whose settle owes anyone but the customer: one with
// an app's or a model's markup, one that another plane settles, or one priced by
// more than its tokens (pilot_reason in fastpath_frontdoor.py, and
// standard_endpoint_pricing in gateway.py). The finalize of a leased request
// pays no one for that reason (typed_finalize_leased_result), and gives back no
// hold on the key's limit. Every copy of what the authorize froze is made from
// one, so each would agree that a markup was charged, and no row say that it was
// not paid.
var (
	admittedAtNone = []string{"key_reserved_microdollars", "app_markup_basis_points", "custom_model_markup_basis_points",
		"rampart_fee_basis_points", "additional_cost_reservation_microdollars"}
	chargedAtNone = []string{"app_markup_microdollars", "custom_model_markup_microdollars"}
)

// holdNoOneElse holds each of some amounts to none: nought, or not there. Null is
// neither to Python, which takes one that is not there for its default.
func holdNoOneElse(diffs *names, prefix string, payload map[string]any, amounts []string) {
	for _, f := range amounts {
		amount, has := payload[f]
		diffs.when(has && amount != number(0), prefix+f)
	}
}

// credits is how every request that a lease lets in is paid for, and ownKey how
// one on the customer's own provider key is.
const (
	credits = "Credits"
	ownKey  = "BYOK"
)

// frozen is whether a settle is billed by the prices frozen when it was let in: a
// stream's, and a leased request's that does not stream (step 17) or is of
// /v1/messages (step 15), unless it has a receipt's fee, which they do not price
// (billing_pricing_snapshot in stage_d.py). At OpenAI's priority tier it is billed
// by the code's own rates all the same (openai_service_tiers.py), though only at an
// endpoint it was let in to.
func (c *settleCompare) frozen() bool {
	reason, _ := c.admission["stage_d_reason"].(string)
	return (reason == gwauth.StageDOK || gwauth.LeasedSnapshot(reason)) &&
		c.admission["receipt_fee_basis_points"] != number(receiptFee)
}

// receiptFee is what a signed receipt costs, in basis points
// (SIGNED_RECEIPT_TOTAL_FEE_BASIS_POINTS in pricing.py).
const receiptFee = 1200

// endpointOf is the endpoint of a model at a provider that is paid for in
// credits. Every one in the catalog is so named (catalog.py).
func endpointOf(model, provider any) any {
	return fmt.Sprintf("%v@%v/prepaid", model, provider)
}

// holdCandidates holds an authorization's candidates to each other. Both that
// admit a request write its model, provider and endpoint from the first of them,
// and their models and their endpoints side by side (the authorize in gateway.py,
// payloadMembers in gwauth), and a settle that names less than its endpoint is
// served by the one that these say (_select_authorized_endpoint).
//
// A stream has its prices frozen for each of them, as both write them to the
// byte, whether or not they come to bill it, and so has a leased request that does
// not stream, once step 17 covers its workspace, and one of /v1/messages, once step
// 15 does. No other is marked
// (fastpath_marks.lease_mark), so the prices of anything else are held
// to Python's row alone: how Python prices its own routes is not compared here.
func (c *settleCompare) holdCandidates(prefix string) {
	diffs, auth := &c.diffs, c.admission
	endpoints, _ := auth["candidate_endpoint_ids"].([]any)
	models, _ := auth["candidate_model_ids"].([]any)
	diffs.when(auth["endpoint_id"] != endpointOf(auth["model_id"], auth["provider"]) ||
		len(endpoints) > 0 && endpoints[0] != auth["endpoint_id"], prefix+"endpoint_id")
	model, _ := auth["model_id"].(string)
	diffs.when(len(models) == 0 || models[0] != model, prefix+"candidate_model_ids")
	ids := make([]string, len(endpoints))
	named := len(endpoints) == len(models)
	for i := range endpoints {
		ids[i], _ = endpoints[i].(string)
		at := strings.LastIndexByte(ids[i], '@')
		named = named && at > 0 && ids[i][:at] == models[i] && endpointForm.MatchString(ids[i][at:])
	}
	diffs.when(!named, prefix+"candidate_endpoint_ids")

	if reason, _ := auth["stage_d_reason"].(string); reason == gwauth.StageDOK || gwauth.LeasedSnapshot(reason) {
		prices, _ := auth["pricing_snapshot"].(string)
		diffs.when(!slices.Equal(gwauth.FrozenEndpoints(prices), ids), prefix+"pricing_snapshot")
		// One that is empty too keeps Python from billing by the frozen prices.
		diffs.when(auth["video_pricing_snapshot"] != nil, prefix+"video_pricing_snapshot")
	}
}

// endpointForm is an endpoint's id from its model on: a provider, paid for in
// credits.
var endpointForm = regexp.MustCompile(`^@[^@/]+/prepaid$`)

// holdProduct holds a generation's payload to what the lease, the rest of the
// record and the authorization say of it.
func (c *settleCompare) holdProduct(prefix string) {
	s, rec, diffs, g := c.s, c.rec, &c.diffs, c.product
	diffs.twice(prefix, g, []twice{
		{"id", c.generationID}, {"workspace_id", s.lease.Workspace}, {"key_hash", rec.keyHash},
		{"total_cost_microdollars", number(s.charge)}, {"usage_type", rec.usageType},
		// Python says a request is the monitor's by this app's name or by its
		// metadata, and gives it the name (resolve_synthetic).
		{"synthetic", g["app"] == syntheticApp},
	})
	if rec.product != nil {
		// A row's can be the authorization's (HarmlessGenerationTime).
		diffs.twice(prefix, g, []twice{{"created_at", rec.finishedAt}})
	}
	if auth := c.admission; auth != nil {
		// Generation.from_settle_body takes these from it.
		diffs.twice(prefix, g, []twice{
			{"requested_model", or(auth["requested_model_id"], "")}, {"app_id", or(auth["app_id"], "")},
			{"region", auth["region"]}, {"tags", or(auth["tags"], pyjson.Object{})},
		})
	}
	holdNoOneElse(diffs, prefix, g, chargedAtNone)
	diffs.when(or(g["custom_model_id"], nil) != nil, prefix+"custom_model_id")
	diffs.when(!requestID(g["gateway_request_id"]), prefix+"gateway_request_id")
	// The authorization's are held to these, which an integer alone fits. The
	// settle route takes none below nought, but for the older names of a cached
	// count (GatewaySettleRequest).
	for _, m := range []string{"tokens_prompt", "tokens_completion", "reasoning_tokens"} {
		diffs.when(!isWhole(g[m]) || count(g[m]) != g[m], prefix+m)
	}
	diffs.when(!isWhole(g["cached_input_tokens"]), prefix+"cached_input_tokens")
	for _, m := range generationRequired {
		diffs.when(g[m] == nil, prefix+m)
	}
	// Each that builds a settle's generation names who served it (_frozen_provider
	// in settle_outbox_apply.py, and the routes), and Python takes one that does
	// not to be the first candidate's (_record_generation_facts).
	for _, m := range []string{"model", "provider"} {
		diffs.when(!given(g[m]), prefix+m)
	}
}

// endsAt is whether text is the end that an envelope was sealed with, as either
// side writes it: to the microsecond, and in the time zone of the node that gave
// it, where the envelope's is UTC (gwauth.EndOfLifeText).
func endsAt(text any, end time.Time) bool {
	s, _ := text.(string)
	at, err := time.Parse(time.RFC3339Nano, s)
	return err == nil && gwauth.EndOfLifeText(at) == s && at.Equal(end.Truncate(time.Microsecond))
}

// authorization holds the authorization's row to the record. A row that is not
// settled has only what the authorize wrote.
func (c *settleCompare) authorization(auth store.CompareAuthRow, payload map[string]any) {
	s, rec, diffs := c.s, c.rec, &c.diffs
	c.missing.when(!auth.Settled, "authorization_unsettled")
	diffs.when(auth.WorkspaceID != s.lease.Workspace, "authorization.workspace_id")
	// Both that write it write it to the microsecond, which is all Python reads.
	diffs.when(auth.CreatedAt.Nanosecond()%1000 != 0, "authorization.created_at")
	diffs.when(auth.KeyHash != rec.keyHash, "authorization.key_hash")
	diffs.when(!nullStringEqual(auth.ReservationID, rec.reservationID), "authorization.reservation_id")
	// The lease Python checked as it admitted the request, which it takes apart
	// from the envelope.
	diffs.when(!nullStringEqual(auth.LeaseID, &s.lease.LeaseID), "authorization.lease_id")
	diffs.when(auth.EstimatedMicrodollars != rec.estimate, "authorization.estimated_microdollars")
	// Both that write the row write these columns from its payload, and no settle
	// changes them. A settle that won was not reaped.
	admitted := c.admission
	always := func(s string) spanner.NullString { return spanner.NullString{StringVal: s, Valid: true} }
	for _, column := range []struct {
		name  string
		value spanner.NullString
	}{
		{"model_id", always(auth.ModelID)}, {"provider", always(auth.Provider)}, {"usage_type", always(auth.UsageType)},
		{"idempotency_fingerprint", auth.IdempotencyFingerprint}, {"pricing_snapshot", auth.PricingSnapshot},
		{"stage_d_boot_kid", auth.StageDBootKid}, {"invocation_nonce", auth.InvocationNonce},
	} {
		diffs.when(admitted != nil && columnValue(column.value) != admitted[column.name], "authorization."+column.name)
	}
	diffs.when(auth.ZeroReapAt.Valid, "authorization.zero_reap_at")
	// Only the settle of a row that was reaped at nothing fills it.
	diffs.when(auth.FinalizedGenerationID.Valid, "authorization.finalized_generation_id")
	passed := append([]string{"created_at"}, heartbeatFields...)
	if auth.Settled {
		diffs.when(auth.FinalizationOutcome.StringVal != "settled", "authorization.finalization_outcome")
		diffs.when(!auth.FinalizedCostMicrodollars.Valid || auth.FinalizedCostMicrodollars.Int64 != s.charge,
			"authorization.finalized_cost_microdollars")
		diffs.when(columnValue(auth.GatewayRequestID) != c.requestID, "authorization.gateway_request_id")
	} else {
		// What its settle is to write is not there yet, or is what the record
		// has: a request id that the authorize was given stays. Of a marked row only
		// that is there: the writer alone ends one, all of it at once.
		marked := auth.LeaseMark.Valid
		diffs.when(auth.FinalizationOutcome.Valid && (marked || auth.FinalizationOutcome.StringVal != "settled"),
			"authorization.finalization_outcome")
		diffs.when(auth.FinalizedCostMicrodollars.Valid && (marked || auth.FinalizedCostMicrodollars.Int64 != s.charge),
			"authorization.finalized_cost_microdollars")
		diffs.when(auth.GatewayRequestID.Valid && columnValue(auth.GatewayRequestID) != c.requestID, "authorization.gateway_request_id")
		for _, f := range settledFields {
			diffs.when(payload[f] != nil && (marked && f != "gateway_request_id" || !jsonEqual(payload[f], admitted[f])),
				"authorization.payload."+f)
		}
		passed = append(append(passed, "settled"), settledFields...)
	}
	if payload == nil {
		diffs.add("authorization.payload")
		return
	}
	diffs.when(payload["created_at"] != pyjson.ISOFormat(c.created), "authorization.payload.created_at")
	comparePayloads(diffs, "authorization.payload.", authorizationMembers, payload, admitted, passed)
}

// reservation holds a reservation that the authorization's row names to the
// record. The authorize writes it beside the authorization, not from it, and a
// retry of the request is answered from it: found by the scope of its
// idempotency key, and refused if its fingerprint is another
// (read_reservation_by_idempotency). The lease has the money, so it holds none
// and settles for none.
func (c *settleCompare) reservation(id string) {
	s, rec, diffs := c.s, c.rec, &c.diffs
	res, found := c.rows.reservations[id]
	if !found {
		c.missing.add("reservation")
		return
	}
	diffs.when(!nullStringEqual(res.AuthorizationID, &c.id), "reservation.authorization_id")
	diffs.when(!nullStringEqual(res.WorkspaceID, &s.lease.Workspace), "reservation.workspace_id")
	diffs.when(!nullStringEqual(res.KeyHash, &rec.keyHash), "reservation.key_hash")
	if admitted := c.admission; admitted != nil {
		var scope, fingerprint *string
		if key, keyed := admitted["idempotency_key"].(string); keyed {
			of := gwauth.ScopeOf(s.lease.Workspace, rec.keyHash, key)
			scope = &of
		}
		if f, has := admitted["idempotency_fingerprint"].(string); has {
			fingerprint = &f
		}
		diffs.when(!nullStringEqual(res.IdempotencyScope, scope), "reservation.idempotency_scope")
		diffs.when(!nullStringEqual(res.IdempotencyFingerprint, fingerprint), "reservation.idempotency_fingerprint")
		diffs.when(res.HoldUsageType.StringVal != admitted["usage_type"], "reservation.hold_usage_type")
	}
	none := spanner.NullInt64{Int64: leasedMicro, Valid: true}
	diffs.when(res.CreditReservedMicro != none, "reservation.credit_reserved_micro")
	diffs.when(res.KeyReservedMicro != none, "reservation.key_reserved_micro")
	c.missing.when(!res.Settled, "reservation_unsettled")
	// One that is not settled has these two empty, or as the settle writes them.
	diffs.when((res.Settled || res.ActualMicro.Valid) && res.ActualMicro != none, "reservation.actual_micro")
	diffs.when((res.Settled || res.SettledUsageType.Valid) && res.SettledUsageType != spanner.NullString{StringVal: rec.usageType, Valid: true},
		"reservation.settled_usage_type")
}

// generation holds the generation's row to the record.
func (c *settleCompare) generation(gen store.CompareGenerationRow, payload map[string]any, readable bool) {
	diffs := &c.diffs
	diffs.when(gen.WorkspaceID != c.s.lease.Workspace, "generation.workspace_id")
	diffs.when(gen.KeyHash != c.rec.keyHash, "generation.key_hash")
	if !readable {
		diffs.add("generation.payload")
		diffs.when(c.product != nil && !gen.CreatedAt.Equal(c.finished) && !gen.CreatedAt.Equal(c.created), "generation.created_at")
		return
	}
	comparePayloads(diffs, "generation.payload.", generationMembers, payload, c.product, []string{"created_at"})
	if c.created.IsZero() {
		return
	}
	if gen.CreatedAt.Equal(c.created) && payload["created_at"] == pyjson.ISOFormat(c.created) {
		c.harmless = !c.created.Equal(c.finished)
		return
	}
	diffs.when(!gen.CreatedAt.Equal(c.finished), "generation.created_at")
	diffs.when(payload["created_at"] != pyjson.ISOFormat(c.finished), "generation.payload.created_at")
}

// comparePayloads names each member that differs between a row's payload and
// the record's, but for those in apart, which the caller compares.
func comparePayloads(diffs *names, prefix string, listed map[string]bool, row, rec map[string]any, apart []string) {
	var differ []string
	for k, v := range row {
		if want, has := rec[k]; !has || !jsonEqual(v, want) {
			differ = append(differ, k)
		}
	}
	for k := range rec {
		if _, has := row[k]; !has {
			differ = append(differ, k)
		}
	}
	slices.Sort(differ)
	for _, k := range differ {
		switch {
		case slices.Contains(apart, k):
		case listed[k]:
			diffs.add(prefix + k)
		default:
			diffs.add(prefix + "unlisted")
		}
	}
}

// columnValue is a column as the JSON value it stands for.
func columnValue(col spanner.NullString) any {
	if !col.Valid {
		return nil
	}
	return col.StringVal
}

func nullStringEqual(col spanner.NullString, want *string) bool {
	if want == nil {
		return !col.Valid
	}
	return col.Valid && col.StringVal == *want
}

func safeRatExponent(s string) bool {
	i := strings.IndexAny(s, "eE")
	if i < 0 {
		return true
	}
	exp, err := strconv.Atoi(s[i+1:])
	return err == nil && exp >= -10000 && exp <= 10000
}

// isInteger is whether Python reads a number as an integer, as it does -0.
func isInteger(n json.Number) bool { return !strings.ContainsAny(string(n), ".eE") }

// jsonEqual compares two values pyjson.Decode read: numbers by what they are,
// an integer only with another, since Python reads 7.0 as a float, and objects
// whatever the order of their members.
func jsonEqual(a, b any) bool {
	switch av := a.(type) {
	case json.Number:
		bv, ok := b.(json.Number)
		if !ok {
			return false
		}
		if isInteger(av) != isInteger(bv) {
			return false
		}
		if av == bv {
			return true
		}
		sa, sb := string(av), string(bv)
		if !safeRatExponent(sa) || !safeRatExponent(sb) {
			return false
		}
		ra, okA := new(big.Rat).SetString(sa)
		rb, okB := new(big.Rat).SetString(sb)
		return okA && okB && ra.Cmp(rb) == 0
	case []any:
		bv, ok := b.([]any)
		return ok && slices.EqualFunc(av, bv, jsonEqual)
	case pyjson.Object:
		am, _ := object(av)
		bm, ok := object(b)
		if !ok || len(am) != len(bm) {
			return false
		}
		for k, v := range am {
			if other, has := bm[k]; !has || !jsonEqual(v, other) {
				return false
			}
		}
		return true
	default: // nil, a bool or a string
		switch b.(type) {
		case []any, pyjson.Object:
			return false
		}
		return a == b
	}
}

// namespaceURL is RFC 4122 NameSpace_URL (6ba7b811-9dad-11d1-80b4-00c04fd430c8),
// matching Python's uuid.NAMESPACE_URL.
var namespaceURL = [16]byte{0x6b, 0xa7, 0xb8, 0x11, 0x9d, 0xad, 0x11, 0xd1, 0x80, 0xb4, 0x00, 0xc0, 0x4f, 0xd4, 0x30, 0xc8}

// uuidOf is Python's uuid.uuid5(uuid.NAMESPACE_URL, name).hex.
func uuidOf(name string) string {
	h := sha1.New()
	h.Write(namespaceURL[:])
	h.Write([]byte(name))
	sum := h.Sum(nil)[:16]
	sum[6] = (sum[6] & 0x0f) | 0x50
	sum[8] = (sum[8] & 0x3f) | 0x80
	return hex.EncodeToString(sum)
}

// generationIDForAuthorization is the id Python gives an authorization's
// generation.
func generationIDForAuthorization(authorizationID string) string {
	return "gen-" + uuidOf("trustedrouter:"+authorizationID)
}
