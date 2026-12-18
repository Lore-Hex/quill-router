package auditor

import (
	"bytes"
	"crypto/sha1"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math/big"
	"slices"
	"strconv"
	"strings"
	"time"

	"cloud.google.com/go/spanner"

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

// leasedActualMicro is what Python writes to a leased settle's reservation,
// which holds no credit (typed_finalize_leased_result in
// src/trusted_router/storage_gcp.py). The charge is in the lease's consumed,
// and the credit reconciliation adds the two, so the charge here would count
// it twice.
const leasedActualMicro = 0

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
)

// shortRecords are the records with no version that are written on purpose, by
// their members: Python's short one (full_record in fastpath_settle.py), which
// a settle has while TR_FASTPATH_FULL_RECORD is off or when its full one is
// over the limit, and the load generator's (internal/loadgen), which has no
// rows of Python's at all.
var shortRecords = [][]string{
	{"boot", "kind", "authorization_id", "workspace_id", "generation_id", "model", "charge", "estimate"},
	{"boot", "charge", "request"},
}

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
		pricing_snapshot stage_d_boot_kid invocation_nonce gateway_request_id stage_d_reason stage_d_prompt_tokens
		stage_d_max_output_tokens finalization_outcome finalized_cost_microdollars finalized_usage_type
		finalized_generation_id finalized_model_id finalized_provider finalized_region finalized_input_tokens
		finalized_output_tokens finalized_reasoning_tokens finalized_cached_input_tokens fastpath_envelope
		fastpath_end_of_life zero_reap_at`)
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

// fullRecordV1 is a version 1 full record.
type fullRecordV1 struct {
	authorizationID, workspaceID, keyHash string
	reservationID                         *string
	charge                                int64
	usageType, finishedAt                 string
	authorization                         struct {
		authorizationID, outcome string
		cost                     int64
		gatewayRequestID         *string
		payload                  map[string]any
	}
	generation *fullRecordGeneration
}

type fullRecordGeneration struct {
	generationID, workspaceID, keyHash, createdAt string
	payload                                       map[string]any
}

// readRecord is what tr_lease_record has for a settle: nothing, one written
// without a version on purpose, a version 1 full record, or else what is wrong
// with it.
type readRecord struct {
	missing, short bool
	full           *fullRecordV1
	wrong          string
}

// readFullRecord reads the record of the settle whose full record has digest.
// With the digest held, the body is the one that won, byte for byte; what is
// still wrong with it is what its writer wrote.
func readFullRecord(body []byte, found bool, digest []byte) readRecord {
	if !found {
		return readRecord{missing: true}
	}
	if sum := sha256.Sum256(body); !bytes.Equal(sum[:], digest) {
		return readRecord{wrong: "record.digest"}
	}
	tree, err := pyjson.Decode(body)
	top, isObject := object(tree)
	if err != nil || !isObject {
		return readRecord{wrong: "record.body"}
	}
	if _, versioned := top["v"]; !versioned {
		for _, shape := range shortRecords {
			if hasExactly(top, shape) {
				return readRecord{short: true}
			}
		}
		return readRecord{wrong: "record.v"}
	}
	if top["v"] != json.Number("1") {
		return readRecord{wrong: "record.v"}
	}
	var full fullRecordV1
	r := recordReader{}
	r.object("record", top, recordFields)
	r.want(top["kind"] == "settle", "record.kind")
	full.authorizationID = r.text("record", top, "authorization_id")
	full.workspaceID = r.text("record", top, "workspace_id")
	full.keyHash = r.text("record", top, "key_hash")
	full.reservationID = r.textOrNull("record", top, "reservation_id")
	full.charge = r.whole("record", top, "charge")
	full.usageType = r.text("record", top, "usage_type")
	full.finishedAt = r.text("record", top, "finished_at")

	auth, _ := object(top["authorization"])
	r.object("record.authorization", auth, recordAuthorizationFields)
	full.authorization.authorizationID = r.text("record.authorization", auth, "authorization_id")
	full.authorization.outcome = r.text("record.authorization", auth, "finalization_outcome")
	full.authorization.cost = r.whole("record.authorization", auth, "finalized_cost_microdollars")
	full.authorization.gatewayRequestID = r.textOrNull("record.authorization", auth, "gateway_request_id")
	full.authorization.payload = r.payload("record.authorization", auth)

	if top["generation"] != nil {
		gen, _ := object(top["generation"])
		r.object("record.generation", gen, recordGenerationFields)
		full.generation = &fullRecordGeneration{
			generationID: r.text("record.generation", gen, "generation_id"),
			workspaceID:  r.text("record.generation", gen, "workspace_id"),
			keyHash:      r.text("record.generation", gen, "key_hash"),
			createdAt:    r.text("record.generation", gen, "created_at"),
			payload:      r.payload("record.generation", gen),
		}
	}
	if r.wrong != "" {
		return readRecord{wrong: r.wrong}
	}
	return readRecord{full: &full}
}

// recordReader reads a record's members and keeps the first that is wrong.
type recordReader struct{ wrong string }

func (r *recordReader) want(ok bool, name string) {
	if !ok && r.wrong == "" {
		r.wrong = name
	}
}

func (r *recordReader) object(name string, got map[string]any, fields []string) {
	for _, f := range fields {
		_, has := got[f]
		r.want(has, name+"."+f)
	}
	r.want(len(got) <= len(fields), name+".unlisted")
}

func (r *recordReader) text(name string, from map[string]any, field string) string {
	s, ok := from[field].(string)
	r.want(ok && s != "", name+"."+field)
	return s
}

func (r *recordReader) textOrNull(name string, from map[string]any, field string) *string {
	if from[field] == nil {
		return nil
	}
	s, ok := from[field].(string)
	r.want(ok, name+"."+field)
	return &s
}

func (r *recordReader) whole(name string, from map[string]any, field string) int64 {
	literal, ok := from[field].(json.Number)
	n, err := strconv.ParseInt(string(literal), 10, 64)
	r.want(ok && err == nil, name+"."+field)
	return n
}

func (r *recordReader) payload(name string, from map[string]any) map[string]any {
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

// times are the authorization's created_at, as its payload states it, and the
// settle's end: that plus the generation's elapsed milliseconds, as
// full_record_v1 adds them. An elapsed time past what Python's datetime holds
// leaves the authorization's own.
func (f *fullRecordV1) times() (created, finished time.Time, err error) {
	text, _ := f.authorization.payload["created_at"].(string)
	created, err = time.Parse(time.RFC3339Nano, text)
	if err != nil {
		return created, finished, err
	}
	if created = created.UTC(); created.Nanosecond()%1000 != 0 {
		return created, finished, errors.New("auditor: a time finer than a microsecond")
	}
	if f.generation == nil || f.generation.payload["elapsed_milliseconds"] == nil {
		return created, created, nil
	}
	literal, _ := f.generation.payload["elapsed_milliseconds"].(json.Number)
	elapsed, ok := new(big.Int).SetString(string(literal), 10)
	if !ok {
		return created, finished, errors.New("auditor: an elapsed time that is no whole number")
	}
	room := (time.Date(9999, 12, 31, 23, 59, 59, 999_999_000, time.UTC).UnixMicro() - created.UnixMicro()) / 1000
	if elapsed.Sign() <= 0 || elapsed.Cmp(big.NewInt(room)) > 0 {
		return created, created, nil
	}
	return created, time.UnixMicro(created.UnixMicro() + elapsed.Int64()*1000).UTC(), nil
}

// compareSettle holds a settle's full record, and the rows Python wrote, to
// what its lease's pack says won and to each other. missing names the rows that
// are not there or not settled; diffs every difference found, those that could
// be told without a missing row among them; and harmless is whether the
// generation's time alone differs, for HarmlessGenerationTime's reason.
func compareSettle(s packSettle, rec *fullRecordV1, rows *compareRows,
	open func(string) (string, store.LeaseRef, bool)) (missing []string, diffs names, harmless bool) {
	// The record by itself. The money is held to the lease's books, not only to
	// the other side: the two can agree on a charge the books do not have.
	diffs.when(rec.charge != s.charge, "record.charge")
	diffs.when(rec.workspaceID != s.lease.Workspace, "record.workspace_id")
	diffs.when(rec.authorization.authorizationID != rec.authorizationID, "record.authorization.authorization_id")
	diffs.when(rec.authorization.cost != s.charge, "record.authorization.finalized_cost_microdollars")
	for _, f := range heartbeatFields {
		_, has := rec.authorization.payload[f]
		diffs.when(has, "record.authorization.payload."+f)
	}
	created, finished, err := rec.times()
	finishedAt := pyjson.ISOFormat(finished)
	diffs.when(err != nil || rec.finishedAt != finishedAt, "record.finished_at")
	generationID := generationIDForAuthorization(rec.authorizationID)
	if g := rec.generation; g != nil {
		diffs.when(g.generationID != generationID, "record.generation.generation_id")
		diffs.when(g.workspaceID != rec.workspaceID, "record.generation.workspace_id")
		diffs.when(g.keyHash != rec.keyHash, "record.generation.key_hash")
		diffs.when(g.createdAt != rec.finishedAt, "record.generation.created_at")
		diffs.when(g.payload["created_at"] != rec.finishedAt, "record.generation.payload.created_at")
		diffs.when(!jsonEqual(g.payload["total_cost_microdollars"], json.Number(strconv.FormatInt(s.charge, 10))),
			"record.generation.payload.total_cost_microdollars")
	}

	auth, found := rows.auths[rec.authorizationID]
	if !found {
		return []string{"authorization"}, diffs, false
	}
	if !auth.Settled {
		return []string{"authorization_unsettled"}, diffs, false
	}
	diffs.when(auth.WorkspaceID != s.lease.Workspace, "authorization.workspace_id")
	diffs.when(auth.KeyHash != rec.keyHash, "authorization.key_hash")
	diffs.when(!nullStringEqual(auth.ReservationID, rec.reservationID), "authorization.reservation_id")
	diffs.when(!nullStringEqual(auth.FinalizationOutcome, &rec.authorization.outcome), "authorization.finalization_outcome")
	diffs.when(!auth.FinalizedCostMicrodollars.Valid || auth.FinalizedCostMicrodollars.Int64 != s.charge,
		"authorization.finalized_cost_microdollars")
	diffs.when(!nullStringEqual(auth.GatewayRequestID, rec.authorization.gatewayRequestID), "authorization.gateway_request_id")
	if payload, ok := decodePayload(auth.Payload.StringVal); !ok {
		diffs.add("authorization.payload")
	} else {
		// The row is this winner's only if it carries the envelope sealed for it.
		sealed, _ := payload["fastpath_envelope"].(string)
		leaseAuth, lease, ok := open(sealed)
		diffs.when(!ok || leaseAuth != s.leaseAuth || lease != s.lease, "authorization.payload.fastpath_envelope")
		comparePayloads(&diffs, "authorization.payload.", authorizationMembers, payload, rec.authorization.payload, heartbeatFields)
	}

	if auth.ReservationID.Valid {
		switch res, found := rows.reservations[auth.ReservationID.StringVal]; {
		case !found:
			missing = append(missing, "reservation")
		case !res.Settled:
			missing = append(missing, "reservation_unsettled")
		default:
			diffs.when(!nullStringEqual(res.AuthorizationID, &rec.authorizationID), "reservation.authorization_id")
			diffs.when(!nullStringEqual(res.WorkspaceID, &s.lease.Workspace), "reservation.workspace_id")
			diffs.when(!nullStringEqual(res.KeyHash, &rec.keyHash), "reservation.key_hash")
			diffs.when(!res.ActualMicro.Valid || res.ActualMicro.Int64 != leasedActualMicro, "reservation.actual_micro")
			diffs.when(!nullStringEqual(res.SettledUsageType, &rec.usageType), "reservation.settled_usage_type")
		}
	}

	gen, found := rows.generations[generationID]
	switch {
	case rec.generation == nil:
		diffs.when(found, "generation")
		return missing, diffs, false
	case !found:
		return append(missing, "generation"), diffs, false
	}
	diffs.when(gen.WorkspaceID != s.lease.Workspace, "generation.workspace_id")
	diffs.when(gen.KeyHash != rec.keyHash, "generation.key_hash")
	payload, ok := decodePayload(gen.Payload)
	if !ok {
		diffs.add("generation.payload")
		diffs.when(!gen.CreatedAt.Equal(finished) && !gen.CreatedAt.Equal(created), "generation.created_at")
		return missing, diffs, false
	}
	comparePayloads(&diffs, "generation.payload.", generationMembers, payload, rec.generation.payload, []string{"created_at"})
	stated, _ := payload["created_at"].(string)
	at, err := time.Parse(time.RFC3339Nano, stated)
	if err == nil && at.Equal(created) && gen.CreatedAt.Equal(created) {
		return missing, diffs, !created.Equal(finished)
	}
	diffs.when(!gen.CreatedAt.Equal(finished), "generation.created_at")
	diffs.when(err != nil || !at.Equal(finished), "generation.payload.created_at")
	return missing, diffs, false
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

// jsonEqual compares two values pyjson.Decode read: numbers by what they are,
// objects whatever the order of their members.
func jsonEqual(a, b any) bool {
	switch av := a.(type) {
	case json.Number:
		bv, ok := b.(json.Number)
		if !ok {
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
// matching uuid.NAMESPACE_URL in Python's generation_id_for_authorization
// (src/trusted_router/storage_models.py).
var namespaceURL = [16]byte{0x6b, 0xa7, 0xb8, 0x11, 0x9d, 0xad, 0x11, 0xd1, 0x80, 0xb4, 0x00, 0xc0, 0x4f, 0xd4, 0x30, 0xc8}

// generationIDForAuthorization is the id Python gives an authorization's
// generation.
func generationIDForAuthorization(authorizationID string) string {
	h := sha1.New()
	h.Write(namespaceURL[:])
	h.Write([]byte("trustedrouter:"))
	h.Write([]byte(authorizationID))
	sum := h.Sum(nil)[:16]
	sum[6] = (sum[6] & 0x0f) | 0x50
	sum[8] = (sum[8] & 0x3f) | 0x80
	return "gen-" + hex.EncodeToString(sum)
}
