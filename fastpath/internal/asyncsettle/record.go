package asyncsettle

import (
	"crypto/sha1" //nolint:gosec // uuid5 is SHA-1 by definition (RFC 9562 section 5.5).
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"math"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"cloud.google.com/go/spanner"
	"golang.org/x/crypto/blake2b"

	"github.com/Lore-Hex/quill-router/fastpath/internal/billingv1"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// FullRecordMaxBytes is the maximum length in bytes of a version 1 full record
// (FULL_RECORD_MAX_BYTES in src/trusted_router/services/fastpath_settle.py).
const FullRecordMaxBytes = 2 << 20

const (
	usageCredits                  = "Credits"
	settleOriginAsyncV1           = "async_v1"
	defaultGatewayApp             = "TrustedRouter Gateway"
	activityOutboxShards          = 32
	benchmarkOutboxShards         = 16
	maxSettleIdentityLen          = 128
	partnerLibertyModelID         = "parasail/liberty-2.0"
	partnerLibertyIdempotencyPref = "partner:parasail-liberty-2.0:"
	nativeBatchIdempotencyPref    = "tr-native-batch:"
)

// Ask is what the edge asks the front door for a marked settle, and the 200
// body Python answers the gateway with once the lease says that settle won.
type Ask struct {
	// Settle is the front door's request (frontdoor.SettleOf), with its envelope, its
	// row, its charge, its full record, its money and the origin "async_v1".
	Settle frontdoor.SettleOf
	// Won is the body that Python answers the gateway with, status 200, when that settle won.
	Won []byte
}

var (
	endpointSuffixForm   = regexp.MustCompile(`^@[^@/]+/prepaid$`)
	gatewayRequestIDForm = regexp.MustCompile(`^rlog_[0-9a-f]{32}$`)
	fingerprintForm      = regexp.MustCompile(`^[0-9a-f]{64}$`)
	digestForm           = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

// namespaceURL is RFC 4122 NameSpace_URL (6ba7b811-9dad-11d1-80b4-00c04fd430c8),
// matching Python's uuid.NAMESPACE_URL.
var namespaceURL = [16]byte{
	0x6b, 0xa7, 0xb8, 0x11, 0x9d, 0xad, 0x11, 0xd1,
	0x80, 0xb4, 0x00, 0xc0, 0x4f, 0xd4, 0x30, 0xc8,
}

// Compose is what the lease is asked with for a marked row's settle, and the answer to
// the gateway once the lease says that it won. A settle or a row that it does not make
// exactly as the router does has a reason instead.
func Compose(s *Settle, row store.SettleRow, provider string) (*Ask, Reason) {
	if s == nil {
		return nil, ReasonUnrecordable
	}
	if !row.LeaseMark.Valid {
		if payloadHasLeaseMark(row.Payload) {
			return nil, ReasonNotAsWritten
		}
		return nil, ReasonNotMarked
	}
	if row.LeaseMark.StringVal != marks.Settles {
		return nil, ReasonNotMarked
	}
	if row.Settled {
		if rowHasEndedShape(row) {
			return nil, ReasonSettled
		}
		return nil, ReasonNotAsWritten
	}
	open, ok := parseOpenMarkedRow(row)
	if !ok {
		return nil, ReasonNotAsWritten
	}
	if !matchesTicket(s, row) {
		return nil, ReasonNotTickets
	}
	if !letIn(s, open) {
		return nil, ReasonNotLetIn
	}
	if provider == "" || !utf8.ValidString(provider) {
		return nil, ReasonNoProviderName
	}
	if !validSettle(s) {
		return nil, ReasonUnrecordable
	}

	full, err := buildFullRecordV1(s, row, open, provider)
	if err != nil {
		return nil, ReasonUnrecordable
	}
	if len(full) > FullRecordMaxBytes {
		return nil, ReasonRecordTooLarge
	}
	money, err := pyjson.Canonical(pyjson.Object{
		{Key: "charge", Value: s.Charge},
		{Key: "estimate", Value: row.EstimatedMicrodollars},
	})
	if err != nil {
		return nil, ReasonUnrecordable
	}
	won, err := buildWonBody(s, row.AuthorizationID)
	if err != nil {
		return nil, ReasonUnrecordable
	}

	scope := gwauth.ScopeOf(row.WorkspaceID, row.KeyHash, open.idempotencyKey)
	admission := marks.Admission(
		row.AuthorizationID,
		row.ReservationID.StringVal,
		scope,
		open.idempotencyFingerprint,
		row.EstimatedMicrodollars,
	)
	return &Ask{
		Settle: frontdoor.SettleOf{
			Envelope: open.fastpathEnvelope,
			Row: &frontdoor.RowOf{
				Admission: admission,
				Lease:     row.LeaseID.StringVal,
				EndOfLife: open.endOfLife,
			},
			Charge: s.Charge,
			Full:   full,
			Money:  money,
			Origin: settleOriginAsyncV1,
		},
		Won: won,
	}, ""
}

// payloadHasLeaseMark reports whether a non-null payload object carries a
// non-null lease_mark member, which disagrees with a NULL lease_mark column.
func payloadHasLeaseMark(payload spanner.NullString) bool {
	if !payload.Valid {
		return false
	}
	tree, err := pyjson.Decode([]byte(payload.StringVal))
	if err != nil {
		return false
	}
	obj, ok := tree.(pyjson.Object)
	if !ok {
		return false
	}
	for _, m := range obj {
		if m.Key == "lease_mark" {
			return m.Value != nil
		}
	}
	return false
}

// rowHasEndedShape reports whether a row with Settled true carries the settled
// columns and payload flag that a settled marked row must have.
func rowHasEndedShape(row store.SettleRow) bool {
	if !row.Payload.Valid || !utf8.ValidString(row.Payload.StringVal) ||
		!row.FinalizationOutcome.Valid || !row.FinalizedCostMicrodollars.Valid ||
		row.FinalizedCostMicrodollars.Int64 < 0 {
		return false
	}
	tree, err := pyjson.Decode([]byte(row.Payload.StringVal))
	if err != nil {
		return false
	}
	obj, ok := tree.(pyjson.Object)
	if !ok {
		return false
	}
	for _, m := range obj {
		if m.Key == "settled" {
			b, ok := m.Value.(bool)
			return ok && b
		}
	}
	return false
}

// openRow holds the validated facts read from an open marked authorization row.
type openRow struct {
	payload                pyjson.Object
	appID                  string
	requestedModelID       string
	hasRegion              bool
	region                 string
	tags                   pyjson.Object
	candidateModels        []string
	candidateEndpoints     []string
	idempotencyKey         string
	idempotencyFingerprint string
	hasGatewayRequestID    bool
	gatewayRequestID       string
	stageDBootKid          string
	fastpathEnvelope       string
	endOfLife              time.Time
}

// parseOpenMarkedRow holds an open marked row to Python's _authorization_of,
// _hold_marked_row, _not_as_written, not_admitted_so, _let_in_as_written and
// _ended_as_written, plus the auditor's admission checks in compare_record.go.
func parseOpenMarkedRow(row store.SettleRow) (openRow, bool) {
	if !row.Payload.Valid || !utf8.ValidString(row.Payload.StringVal) ||
		!row.LeaseID.Valid || row.LeaseID.StringVal == "" || !utf8.ValidString(row.LeaseID.StringVal) {
		return openRow{}, false
	}
	if row.ZeroReapAt.Valid || row.FinalizedGenerationID.Valid ||
		row.FinalizationOutcome.Valid || row.FinalizedCostMicrodollars.Valid {
		return openRow{}, false
	}
	if row.UsageType != usageCredits || row.EstimatedMicrodollars < 0 {
		return openRow{}, false
	}
	createdUTC := row.CreatedAt.UTC()
	if createdUTC.Nanosecond()%1000 != 0 || !validPyYear(createdUTC) {
		return openRow{}, false
	}
	if !heartbeatColumnsValid(row) {
		return openRow{}, false
	}
	if !utf8.ValidString(row.AuthorizationID) || !utf8.ValidString(row.WorkspaceID) ||
		!utf8.ValidString(row.KeyHash) || !utf8.ValidString(row.ModelID) || !utf8.ValidString(row.Provider) {
		return openRow{}, false
	}

	tree, err := pyjson.Decode([]byte(row.Payload.StringVal))
	if err != nil {
		return openRow{}, false
	}
	obj, ok := tree.(pyjson.Object)
	if !ok {
		return openRow{}, false
	}

	var out openRow
	out.payload = obj
	var (
		idVal, workspaceVal, keyHashVal, modelVal, providerVal, usageVal, createdVal string
		settlementVal, endpointIDVal, pricingVal, stageDReasonVal                    string
		endOfLifeText, leaseMarkVal                                                  string
		creditResID, invNonce                                                        string
		hasCreditResID, hasInvNonce, hasKey, hasFingerprint                          bool
		estimatedVal, appMarkupVal, receiptFeeVal, customMarkupVal, addCostVal       int64
		heartbeatSeqVal, stageDPromptVal, stageDMaxOutputVal                         int64
		settledVal, nativeBatchVal                                                   bool
		requiredSeen                                                                 int
	)

	// Every GatewayAuthorization field that may appear in an open marked row's
	// payload is checked here against its strict Pydantic type and json_body's
	// default-omission rule (nil, empty list, empty dict are never written).
	for _, m := range obj {
		switch m.Key {
		case "id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			idVal = s
			requiredSeen++
		case "workspace_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			workspaceVal = s
			requiredSeen++
		case "key_hash":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			keyHashVal = s
			requiredSeen++
		case "model_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			modelVal = s
			requiredSeen++
		case "provider":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			providerVal = s
			requiredSeen++
		case "usage_type":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			usageVal = s
			requiredSeen++
		case "estimated_microdollars":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, false
			}
			estimatedVal = n
			requiredSeen++
		case "settled":
			b, ok := m.Value.(bool)
			if !ok {
				return openRow{}, false
			}
			settledVal = b
			requiredSeen++
		case "created_at":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			createdVal = s
			requiredSeen++
		case "app_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			out.appID = s
			requiredSeen++
		case "app_markup_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, false
			}
			appMarkupVal = n
			requiredSeen++
		case "app_owner_user_id", "custom_model_owner_user_id":
			if _, ok := m.Value.(string); !ok {
				return openRow{}, false
			}
			requiredSeen++
		case "receipt_fee_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, false
			}
			receiptFeeVal = n
			requiredSeen++
		case "custom_model_markup_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, false
			}
			customMarkupVal = n
			requiredSeen++
		case "additional_cost_reservation_microdollars":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, false
			}
			addCostVal = n
			requiredSeen++
		case "native_batch_eligible":
			b, ok := m.Value.(bool)
			if !ok {
				return openRow{}, false
			}
			nativeBatchVal = b
			requiredSeen++
		case "settlement":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			settlementVal = s
			requiredSeen++
		case "endpoint_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			endpointIDVal = s
			requiredSeen++
		case "candidate_model_ids":
			list, ok := parseNonEmptyStringList(m.Value)
			if !ok {
				return openRow{}, false
			}
			out.candidateModels = list
			requiredSeen++
		case "candidate_endpoint_ids":
			list, ok := parseNonEmptyStringList(m.Value)
			if !ok {
				return openRow{}, false
			}
			out.candidateEndpoints = list
			requiredSeen++
		case "heartbeat_seq":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, false
			}
			heartbeatSeqVal = n
			requiredSeen++
		case "pricing_snapshot":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			pricingVal = s
			requiredSeen++
		case "stage_d_boot_kid":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			out.stageDBootKid = s
			requiredSeen++
		case "stage_d_reason":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			stageDReasonVal = s
			requiredSeen++
		case "stage_d_prompt_tokens":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, false
			}
			stageDPromptVal = n
			requiredSeen++
		case "stage_d_max_output_tokens":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, false
			}
			stageDMaxOutputVal = n
			requiredSeen++
		case "fastpath_envelope":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			out.fastpathEnvelope = s
			requiredSeen++
		case "fastpath_end_of_life":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			endOfLifeText = s
			requiredSeen++
		case "lease_mark":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			leaseMarkVal = s
			requiredSeen++
		case "credit_reservation_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			creditResID, hasCreditResID = s, true
		case "invocation_nonce":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			invNonce, hasInvNonce = s, true
		case "idempotency_key":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			out.idempotencyKey, hasKey = s, true
		case "idempotency_fingerprint":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			out.idempotencyFingerprint, hasFingerprint = s, true
		case "requested_model_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			out.requestedModelID = s
		case "region":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			out.region, out.hasRegion = s, true
		case "gateway_request_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, false
			}
			out.gatewayRequestID, out.hasGatewayRequestID = s, true
		case "tags":
			tags, ok := parseNonEmptyStringObject(m.Value)
			if !ok {
				return openRow{}, false
			}
			out.tags = tags
		case "key_reserved_microdollars", "rampart_fee_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok || n != 0 {
				return openRow{}, false
			}
		case "custom_model_revision", "user_provided_model_revision",
			"user_model_prompt_price_microdollars_per_m", "user_model_completion_price_microdollars_per_m":
			if _, ok := parseStrictInt64(m.Value); !ok {
				return openRow{}, false
			}
		case "user_model_owner_user_id", "expires_at":
			if _, ok := m.Value.(string); !ok {
				return openRow{}, false
			}
		default:
			// Unknown member, typed-only column, excluded admission field,
			// heartbeat field or finalization field on an open row.
			return openRow{}, false
		}
	}

	const expectedRequired = 30
	if requiredSeen != expectedRequired {
		return openRow{}, false
	}

	// Open marked rows must match json_body(row) byte for byte.
	canonical, err := pyjson.Canonical(obj)
	if err != nil || string(canonical) != row.Payload.StringVal {
		return openRow{}, false
	}

	// Columns must match the payload.
	if idVal != row.AuthorizationID || workspaceVal != row.WorkspaceID || keyHashVal != row.KeyHash ||
		modelVal != row.ModelID || providerVal != row.Provider || usageVal != usageCredits ||
		estimatedVal != row.EstimatedMicrodollars || settledVal ||
		createdVal != pyjson.ISOFormat(createdUTC) || leaseMarkVal != marks.Settles {
		return openRow{}, false
	}
	if !matchNullString(row.ReservationID, creditResID, hasCreditResID) ||
		!matchNullString(row.IdempotencyFingerprint, out.idempotencyFingerprint, hasFingerprint) ||
		!matchNullString(row.InvocationNonce, invNonce, hasInvNonce) ||
		!matchNullString(row.GatewayRequestID, out.gatewayRequestID, out.hasGatewayRequestID) ||
		!row.PricingSnapshot.Valid || pricingVal != row.PricingSnapshot.StringVal ||
		!row.StageDBootKid.Valid || out.stageDBootKid != row.StageDBootKid.StringVal {
		return openRow{}, false
	}

	// Admission invariants from _not_as_written, not_admitted_so and compare_record.go.
	if settlementVal != "local" || nativeBatchVal ||
		appMarkupVal != 0 || receiptFeeVal != 0 || customMarkupVal != 0 || addCostVal != 0 ||
		heartbeatSeqVal != 0 || stageDReasonVal != gwauth.StageDOK ||
		stageDPromptVal < 0 || stageDMaxOutputVal <= 0 ||
		out.stageDBootKid == "" || out.fastpathEnvelope == "" {
		return openRow{}, false
	}
	eol, ok := parseEndOfLife(endOfLifeText)
	if !ok {
		return openRow{}, false
	}
	out.endOfLife = eol
	if out.hasGatewayRequestID && !gatewayRequestIDForm.MatchString(out.gatewayRequestID) {
		return openRow{}, false
	}
	if strings.ToLower(strings.TrimFunc(out.requestedModelID, isPySpace)) == partnerLibertyModelID ||
		strings.HasPrefix(strings.TrimFunc(out.idempotencyKey, isPySpace), partnerLibertyIdempotencyPref) ||
		strings.HasPrefix(out.idempotencyKey, nativeBatchIdempotencyPref) {
		return openRow{}, false
	}
	if !hasKey || !admittedKey(out.idempotencyKey) || !hasFingerprint || !fingerprintForm.MatchString(out.idempotencyFingerprint) {
		return openRow{}, false
	}

	// Candidate endpoints, candidate models and frozen pricing snapshot must align.
	if !candidatesValid(row.ModelID, row.Provider, endpointIDVal, pricingVal, out.candidateEndpoints, out.candidateModels) {
		return openRow{}, false
	}
	return out, true
}

func heartbeatColumnsValid(row store.SettleRow) bool {
	beaten := int64(0)
	if row.HeartbeatSeq.Valid {
		beaten = row.HeartbeatSeq.Int64
	}
	if beaten < 0 {
		return false
	}
	hasBeat := beaten > 0
	if row.StartedAt.Valid != hasBeat ||
		row.HeartbeatAt.Valid != hasBeat ||
		row.HeartbeatHash.Valid != hasBeat ||
		row.SelectedEndpointID.Valid != hasBeat ||
		row.DeliveredUsage.Valid != hasBeat {
		return false
	}
	if hasBeat {
		if !validPyYear(row.StartedAt.Time.UTC()) || !validPyYear(row.HeartbeatAt.Time.UTC()) ||
			!utf8.ValidString(row.HeartbeatHash.StringVal) ||
			!utf8.ValidString(row.SelectedEndpointID.StringVal) ||
			!utf8.ValidString(row.DeliveredUsage.StringVal) {
			return false
		}
	}
	return true
}

func candidatesValid(modelID, provider, endpointID, pricingSnapshot string, endpoints, models []string) bool {
	if len(endpoints) == 0 || len(endpoints) != len(models) {
		return false
	}
	firstEndpoint := modelID + "@" + provider + "/prepaid"
	if endpointID != firstEndpoint || endpoints[0] != firstEndpoint || models[0] != modelID {
		return false
	}
	for i := range endpoints {
		at := strings.LastIndexByte(endpoints[i], '@')
		if at <= 0 || endpoints[i][:at] != models[i] || !endpointSuffixForm.MatchString(endpoints[i][at:]) {
			return false
		}
	}
	frozen := gwauth.FrozenEndpoints(pricingSnapshot)
	return len(frozen) > 0 && slices.Equal(frozen, endpoints)
}

func matchesTicket(s *Settle, row store.SettleRow) bool {
	return s.AuthorizationID != "" && s.AuthorizationID == row.AuthorizationID &&
		s.GenerationID == gwauth.GenerationID(row.AuthorizationID) &&
		s.WorkspaceID != "" && s.WorkspaceID == row.WorkspaceID &&
		s.KeyHash != "" && s.KeyHash == row.KeyHash &&
		s.ReservationID != "" && row.ReservationID.Valid && s.ReservationID == row.ReservationID.StringVal &&
		s.InvocationNonce != "" && row.InvocationNonce.Valid && s.InvocationNonce == row.InvocationNonce.StringVal
}

func letIn(s *Settle, open openRow) bool {
	if s.Endpoint == "" || s.Model == "" || s.Provider == "" {
		return false
	}
	if utf8.RuneCountInString(s.Endpoint) > maxSettleIdentityLen || utf8.RuneCountInString(s.Model) > maxSettleIdentityLen {
		return false
	}
	if s.Model == partnerLibertyModelID && s.Provider != "parasail" {
		return false
	}
	if s.Endpoint != s.Model+"@"+s.Provider+"/prepaid" {
		return false
	}
	for i := range open.candidateEndpoints {
		if open.candidateEndpoints[i] == s.Endpoint && open.candidateModels[i] == s.Model {
			return true
		}
	}
	return false
}

func validSettle(s *Settle) bool {
	if s.Charge < 0 || !digestForm.MatchString(s.PayloadHash) {
		return false
	}
	switch s.RouteType {
	case "chat.completions", "responses":
	case "decide":
		if s.Streamed {
			return false
		}
	default:
		return false
	}
	return validUsage(s.Usage)
}

func validUsage(u billingv1.NormalizedUsage) bool {
	if u.UncachedInputTokens < 0 || u.TotalPromptTokens < 0 || u.OutputTokens < 0 ||
		u.CacheReadTokens < 0 || u.CacheCreationTokens < 0 || u.ReasoningTokens < 0 {
		return false
	}
	if u.ReasoningTokens > u.OutputTokens {
		return false
	}
	if u.CacheReadTokens > math.MaxInt64-u.UncachedInputTokens {
		return false
	}
	sum := u.UncachedInputTokens + u.CacheReadTokens
	if u.CacheCreationTokens > math.MaxInt64-sum {
		return false
	}
	return sum+u.CacheCreationTokens == u.TotalPromptTokens
}

func buildFullRecordV1(s *Settle, row store.SettleRow, open openRow, provider string) ([]byte, error) {
	ended := pyjson.ISOFormat(row.CreatedAt.UTC())
	generationID := s.GenerationID
	requestID := "req-" + uuid5Hyphenated(row.AuthorizationID)
	benchID := "bench-" + uuid5Hex(generationID)

	authPayload, err := buildSettledAuthPayload(s, open, generationID)
	if err != nil {
		return nil, err
	}
	genPayload, err := buildGenerationPayload(s, row, open, provider, generationID, requestID, ended)
	if err != nil {
		return nil, err
	}
	activityPayload, err := buildActivityPayload(s, row, open, provider, generationID, requestID, ended)
	if err != nil {
		return nil, err
	}
	benchmarkPayload, err := buildBenchmarkPayload(s, row, open, provider, benchID, ended)
	if err != nil {
		return nil, err
	}

	var gwReqID any
	if open.hasGatewayRequestID {
		gwReqID = open.gatewayRequestID
	}
	var keyUsage any
	if s.Charge > 0 {
		keyUsage = pyjson.Object{
			{Key: "key_hash", Value: row.KeyHash},
			{Key: "amount", Value: s.Charge},
			{Key: "book_to_byok", Value: false},
		}
	}

	// Insertion order matches full_record_v1 in fastpath_settle.py.
	top := pyjson.Object{
		{Key: "v", Value: int64(1)},
		{Key: "boot", Value: base64.StdEncoding.EncodeToString([]byte(open.stageDBootKid))},
		{Key: "kind", Value: "settle"},
		{Key: "authorization_id", Value: row.AuthorizationID},
		{Key: "workspace_id", Value: row.WorkspaceID},
		{Key: "key_hash", Value: row.KeyHash},
		{Key: "reservation_id", Value: row.ReservationID.StringVal},
		{Key: "charge", Value: s.Charge},
		{Key: "estimate", Value: row.EstimatedMicrodollars},
		{Key: "usage_type", Value: usageCredits},
		{Key: "finished_at", Value: ended},
		{Key: "authorization", Value: pyjson.Object{
			{Key: "authorization_id", Value: row.AuthorizationID},
			{Key: "payload", Value: string(authPayload)},
			{Key: "finalization_outcome", Value: "settled"},
			{Key: "finalized_cost_microdollars", Value: s.Charge},
			{Key: "gateway_request_id", Value: gwReqID},
		}},
		{Key: "generation", Value: pyjson.Object{
			{Key: "generation_id", Value: generationID},
			{Key: "workspace_id", Value: row.WorkspaceID},
			{Key: "key_hash", Value: row.KeyHash},
			{Key: "created_at", Value: ended},
			{Key: "payload", Value: string(genPayload)},
		}},
		{Key: "activity", Value: pyjson.Object{
			{Key: "shard", Value: outboxShard("activity:"+generationID, activityOutboxShards)},
			{Key: "event_id", Value: generationID},
			{Key: "event_kind", Value: "activity"},
			{Key: "payload", Value: string(activityPayload)},
		}},
		{Key: "benchmark", Value: pyjson.Object{
			{Key: "shard", Value: outboxShard(benchID, benchmarkOutboxShards)},
			{Key: "event_id", Value: benchID},
			{Key: "payload", Value: string(benchmarkPayload)},
		}},
		{Key: "key_usage", Value: keyUsage},
	}
	return pyjson.Dumps(top, pyjson.Options{SortKeys: false, EnsureASCII: true})
}

func buildSettledAuthPayload(s *Settle, open openRow, generationID string) ([]byte, error) {
	out := make(pyjson.Object, 0, len(open.payload)+11)
	for _, m := range open.payload {
		// gateway_authorization_settled_statement excludes heartbeat fields;
		// settled is replaced with true.
		switch m.Key {
		case "heartbeat_seq", "heartbeat_at", "heartbeat_hash", "started_at", "selected_endpoint_id", "delivered_usage":
			continue
		case "settled":
			out = append(out, pyjson.Member{Key: "settled", Value: true})
		default:
			out = append(out, m)
		}
	}
	out = append(out,
		pyjson.Member{Key: "finalization_outcome", Value: "settled"},
		pyjson.Member{Key: "finalized_cost_microdollars", Value: s.Charge},
		pyjson.Member{Key: "finalized_usage_type", Value: usageCredits},
		pyjson.Member{Key: "finalized_generation_id", Value: generationID},
		pyjson.Member{Key: "finalized_model_id", Value: s.Model},
		pyjson.Member{Key: "finalized_provider", Value: s.Provider},
		pyjson.Member{Key: "finalized_input_tokens", Value: s.Usage.TotalPromptTokens},
		pyjson.Member{Key: "finalized_output_tokens", Value: s.Usage.OutputTokens},
		pyjson.Member{Key: "finalized_reasoning_tokens", Value: s.Usage.ReasoningTokens},
		pyjson.Member{Key: "finalized_cached_input_tokens", Value: s.Usage.CacheReadTokens},
	)
	if open.hasRegion {
		out = append(out, pyjson.Member{Key: "finalized_region", Value: open.region})
	}
	return pyjson.Canonical(out)
}

func buildGenerationPayload(s *Settle, row store.SettleRow, open openRow, provider, generationID, requestID, ended string) ([]byte, error) {
	var region any
	if open.hasRegion {
		region = open.region
	}
	tags := open.tags
	if tags == nil {
		tags = pyjson.Object{}
	}
	// Matches generation_record_body(Generation) in storage_gcp_generation_records.py:
	// every field but tool_calls and null rampart_byok_reference_microdollars.
	return pyjson.Canonical(pyjson.Object{
		{Key: "id", Value: generationID},
		{Key: "request_id", Value: requestID},
		{Key: "workspace_id", Value: row.WorkspaceID},
		{Key: "key_hash", Value: row.KeyHash},
		{Key: "model", Value: s.Model},
		{Key: "requested_model", Value: open.requestedModelID},
		{Key: "provider_name", Value: provider},
		{Key: "app", Value: defaultGatewayApp},
		{Key: "app_id", Value: open.appID},
		{Key: "app_markup_microdollars", Value: int64(0)},
		{Key: "custom_model_markup_microdollars", Value: int64(0)},
		{Key: "tokens_prompt", Value: s.Usage.TotalPromptTokens},
		{Key: "tokens_completion", Value: s.Usage.OutputTokens},
		{Key: "total_cost_microdollars", Value: s.Charge},
		{Key: "usage_type", Value: usageCredits},
		// async-v1 carries no elapsed duration, so speed is 0.0 (a float).
		{Key: "speed_tokens_per_second", Value: float64(0)},
		{Key: "finish_reason", Value: "stop"},
		{Key: "status", Value: "success"},
		{Key: "streamed", Value: s.Streamed},
		{Key: "usage_estimated", Value: false},
		{Key: "settled_from", Value: nil},
		{Key: "cached_input_tokens", Value: s.Usage.CacheReadTokens},
		{Key: "reasoning_tokens", Value: s.Usage.ReasoningTokens},
		{Key: "created_at", Value: ended},
		{Key: "provider", Value: s.Provider},
		{Key: "elapsed_milliseconds", Value: nil},
		{Key: "first_token_milliseconds", Value: nil},
		{Key: "ttfb_milliseconds", Value: nil},
		{Key: "region", Value: region},
		{Key: "user", Value: nil},
		{Key: "session_id", Value: nil},
		{Key: "http_referer", Value: nil},
		{Key: "app_categories", Value: []any{}},
		{Key: "tags", Value: tags},
		{Key: "gateway_request_id", Value: nil},
		{Key: "synthetic", Value: false},
		{Key: "client_source", Value: nil},
		{Key: "client_sdk", Value: nil},
		{Key: "client_sdk_version", Value: nil},
		{Key: "client_lang", Value: nil},
		{Key: "client_runtime", Value: nil},
		{Key: "client_os", Value: nil},
		{Key: "client_arch", Value: nil},
		{Key: "client_timeout_ms", Value: nil},
		{Key: "client_attempt", Value: nil},
		{Key: "client_prev_outcome", Value: nil},
		{Key: "client_prev_error_class", Value: nil},
		{Key: "client_prev_host", Value: nil},
		{Key: "client_prev_elapsed_ms", Value: nil},
		{Key: "client_since_first_ms", Value: nil},
		{Key: "client_stream", Value: nil},
		{Key: "client_failover_used", Value: nil},
		{Key: "operator_cost_microdollars", Value: nil},
		{Key: "custom_model_id", Value: nil},
		{Key: "route_type", Value: s.RouteType},
		{Key: "video_input_mode", Value: nil},
		{Key: "video_duration_seconds", Value: nil},
		{Key: "video_resolution", Value: nil},
		{Key: "video_aspect_ratio", Value: nil},
		{Key: "video_generate_audio", Value: nil},
	})
}

func buildActivityPayload(s *Settle, row store.SettleRow, open openRow, provider, generationID, requestID, ended string) ([]byte, error) {
	var region any
	if open.hasRegion {
		region = open.region
	}
	var appID any
	if open.appID != "" {
		appID = open.appID
	}
	tags := open.tags
	if tags == nil {
		tags = pyjson.Object{}
	}
	return pyjson.Canonical(pyjson.Object{
		{Key: "generation_id", Value: generationID},
		{Key: "request_id", Value: requestID},
		{Key: "tenant_id", Value: analyticsSurrogate("workspace", row.WorkspaceID)},
		{Key: "workspace_id", Value: row.WorkspaceID},
		{Key: "key_id", Value: analyticsSurrogate("api-key", row.KeyHash)},
		{Key: "model", Value: s.Model},
		{Key: "requested_model", Value: open.requestedModelID},
		{Key: "provider", Value: s.Provider},
		{Key: "provider_name", Value: provider},
		{Key: "app", Value: defaultGatewayApp},
		{Key: "app_id", Value: appID},
		{Key: "tokens_prompt", Value: s.Usage.TotalPromptTokens},
		{Key: "tokens_completion", Value: s.Usage.OutputTokens},
		{Key: "cached_input_tokens", Value: s.Usage.CacheReadTokens},
		{Key: "reasoning_tokens", Value: s.Usage.ReasoningTokens},
		{Key: "total_cost_microdollars", Value: s.Charge},
		{Key: "app_markup_microdollars", Value: int64(0)},
		{Key: "custom_model_markup_microdollars", Value: int64(0)},
		{Key: "usage_type", Value: usageCredits},
		{Key: "speed_tokens_per_second", Value: float64(0)},
		{Key: "finish_reason", Value: "stop"},
		{Key: "status", Value: "success"},
		{Key: "streamed", Value: s.Streamed},
		{Key: "usage_estimated", Value: false},
		{Key: "elapsed_milliseconds", Value: nil},
		{Key: "first_token_milliseconds", Value: nil},
		{Key: "ttfb_milliseconds", Value: nil},
		{Key: "region", Value: region},
		{Key: "user", Value: nil},
		{Key: "session_id", Value: nil},
		{Key: "http_referer", Value: nil},
		{Key: "app_categories", Value: []any{}},
		{Key: "tags", Value: tags},
		{Key: "gateway_request_id", Value: nil},
		{Key: "synthetic", Value: false},
		{Key: "client_source", Value: nil},
		{Key: "client_sdk", Value: nil},
		{Key: "client_sdk_version", Value: nil},
		{Key: "client_lang", Value: nil},
		{Key: "client_runtime", Value: nil},
		{Key: "client_os", Value: nil},
		{Key: "client_arch", Value: nil},
		{Key: "client_timeout_ms", Value: nil},
		{Key: "client_attempt", Value: nil},
		{Key: "client_prev_outcome", Value: nil},
		{Key: "client_prev_error_class", Value: nil},
		{Key: "client_prev_host", Value: nil},
		{Key: "client_prev_elapsed_ms", Value: nil},
		{Key: "client_since_first_ms", Value: nil},
		{Key: "client_stream", Value: nil},
		{Key: "client_failover_used", Value: nil},
		{Key: "created_at", Value: ended},
	})
}

func buildBenchmarkPayload(s *Settle, row store.SettleRow, open openRow, provider, benchID, ended string) ([]byte, error) {
	// json_body(ProviderBenchmarkSample) omits every field whose value is None
	// with a None default (including speed_tokens_per_second when elapsed is None).
	obj := pyjson.Object{
		{Key: "id", Value: benchID},
		{Key: "model", Value: s.Model},
		{Key: "provider", Value: s.Provider},
		{Key: "provider_name", Value: provider},
		{Key: "status", Value: "success"},
		{Key: "usage_type", Value: usageCredits},
		{Key: "streamed", Value: s.Streamed},
		{Key: "workspace_id", Value: row.WorkspaceID},
		{Key: "input_tokens", Value: s.Usage.TotalPromptTokens},
		{Key: "output_tokens", Value: s.Usage.OutputTokens},
		{Key: "total_cost_microdollars", Value: s.Charge},
		{Key: "finish_reason", Value: "stop"},
		{Key: "source", Value: "organic"},
		{Key: "app", Value: defaultGatewayApp},
		{Key: "route_type", Value: s.RouteType},
		{Key: "created_at", Value: ended},
	}
	if open.hasRegion {
		obj = append(obj, pyjson.Member{Key: "region", Value: open.region})
	}
	return pyjson.Canonical(obj)
}

func buildWonBody(s *Settle, authorizationID string) ([]byte, error) {
	sid := authorizationID + ".settle"
	// Starlette's JSONResponse writes insertion order with ensure_ascii=False.
	return pyjson.Dumps(pyjson.Object{
		{Key: "data", Value: pyjson.Object{
			{Key: "acceptance", Value: pyjson.Object{
				{Key: "status", Value: "duplicate"},
				{Key: "payload_hash", Value: s.PayloadHash},
				{Key: "settlement_status", Value: "settled"},
			}},
			{Key: "trusted_router_settlement", Value: pyjson.Object{
				{Key: "v", Value: int64(1)},
				{Key: "settlement_id", Value: sid},
				{Key: "settlement_status", Value: "settled"},
				{Key: "cost_microdollars", Value: s.Charge},
				{Key: "status_url", Value: "/v1/settlements/" + quoteNoSafe(sid)},
				{Key: "poll_after_ms", Value: nil},
			}},
		}},
	}, pyjson.Options{SortKeys: false, EnsureASCII: false})
}

func parseStrictInt64(v any) (int64, bool) {
	n, ok := v.(json.Number)
	if !ok {
		return 0, false
	}
	text := string(n)
	if strings.ContainsAny(text, ".eE") {
		return 0, false
	}
	parsed, err := strconv.ParseInt(text, 10, 64)
	if err != nil || strconv.FormatInt(parsed, 10) != text {
		return 0, false
	}
	return parsed, true
}

func parseNonEmptyStringList(v any) ([]string, bool) {
	items, ok := v.([]any)
	if !ok || len(items) == 0 {
		return nil, false
	}
	out := make([]string, len(items))
	for i, item := range items {
		s, ok := item.(string)
		if !ok {
			return nil, false
		}
		out[i] = s
	}
	return out, true
}

func parseNonEmptyStringObject(v any) (pyjson.Object, bool) {
	obj, ok := v.(pyjson.Object)
	if !ok || len(obj) == 0 {
		return nil, false
	}
	for _, m := range obj {
		if _, ok := m.Value.(string); !ok {
			return nil, false
		}
	}
	return obj, true
}

func matchNullString(col spanner.NullString, val string, present bool) bool {
	if !col.Valid {
		return !present
	}
	return present && col.StringVal == val
}

func validPyYear(t time.Time) bool {
	y := t.Year()
	return y >= 1 && y <= 9999
}

// parseEndOfLife matches _is_end_of_life in storage_gcp_request_records.py and
// endsAt in auditor/compare_record.go.
func parseEndOfLife(text string) (time.Time, bool) {
	at, err := time.Parse(time.RFC3339Nano, text)
	if err != nil || !validPyYear(at) || gwauth.EndOfLifeText(at) != text {
		return time.Time{}, false
	}
	return at, true
}

// isPySpace matches Python's str.isspace, which includes ASCII separators 0x1c..0x1f.
func isPySpace(r rune) bool {
	return unicode.IsSpace(r) || ('\x1c' <= r && r <= '\x1f')
}

// admittedKey matches admittedKey in auditor/compare_record.go.
func admittedKey(key string) bool {
	return key != "" && strings.TrimFunc(key, isPySpace) == key && utf8.RuneCountInString(key) <= 256
}

func analyticsSurrogate(namespace, value string) string {
	sum := sha256.Sum256([]byte("trustedrouter:" + namespace + ":" + value))
	return hex.EncodeToString(sum[:])
}

func outboxShard(key string, shards uint64) int64 {
	h, _ := blake2b.New(8, nil)
	_, _ = h.Write([]byte(key))
	return int64(binary.BigEndian.Uint64(h.Sum(nil)) % shards)
}

func uuid5(name string) [16]byte {
	h := sha1.New() //nolint:gosec // see import comment.
	h.Write(namespaceURL[:])
	h.Write([]byte(name))
	var u [16]byte
	copy(u[:], h.Sum(nil))
	u[6] = (u[6] & 0x0f) | 0x50
	u[8] = (u[8] & 0x3f) | 0x80
	return u
}

func uuid5Hex(name string) string {
	u := uuid5(name)
	return hex.EncodeToString(u[:])
}

func uuid5Hyphenated(name string) string {
	s := uuid5Hex(name)
	return s[0:8] + "-" + s[8:12] + "-" + s[12:16] + "-" + s[16:20] + "-" + s[20:32]
}

// quoteNoSafe matches Python's urllib.parse.quote(s, safe=""): only RFC 3986
// unreserved ASCII bytes stay literal, and every other byte is %XX uppercase hex.
func quoteNoSafe(s string) string {
	const upperHex = "0123456789ABCDEF"
	var b strings.Builder
	b.Grow(len(s))
	for i := 0; i < len(s); i++ {
		c := s[i]
		if (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
			c == '-' || c == '.' || c == '_' || c == '~' {
			b.WriteByte(c)
		} else {
			b.WriteByte('%')
			b.WriteByte(upperHex[c>>4])
			b.WriteByte(upperHex[c&0x0f])
		}
	}
	return b.String()
}
