package asyncsettle

import (
	"crypto/sha1" //nolint:gosec // uuid5 is SHA-1 by definition (RFC 9562 section 5.5).
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"io"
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

	// Streaming bounds enforced on row JSON before decoding slices or maps.
	// Row writers (gwauth and Python's authorize path) write at most 65
	// payload fields (38 in gwauth), 50 tags, 6 members per pricing object,
	// 64 candidates and 64 tiers for async-v1 rows (up to 323 candidates
	// for the largest non-async routing pool in Python), and nesting depth
	// 2 in payload or 6 in pricing_snapshot.
	maxRowJSONDepth         = 16
	maxRowJSONObjectMembers = 128
	maxRowJSONArrayElements = 512
)

type rowJSONStatus int

const (
	rowJSONOK rowJSONStatus = iota
	rowJSONInvalid
	rowJSONOverLimit
)

type rowJSONFrame struct {
	isObject  bool
	count     int
	expectKey bool
}

// walkRowJSON walks raw with a streaming json.Decoder without building any
// slices or maps, refusing arrays past maxRowJSONArrayElements, objects past
// maxRowJSONObjectMembers, and nesting past maxRowJSONDepth.
func walkRowJSON(raw string) rowJSONStatus {
	d := json.NewDecoder(strings.NewReader(raw))
	d.UseNumber()
	var stack [maxRowJSONDepth]rowJSONFrame
	depth := 0
	rootDone := false
	for {
		tok, err := d.Token()
		if err == io.EOF {
			if rootDone && depth == 0 {
				return rowJSONOK
			}
			return rowJSONInvalid
		}
		if err != nil {
			return rowJSONInvalid
		}
		if rootDone {
			return rowJSONInvalid
		}
		if depth > 0 {
			if delim, ok := tok.(json.Delim); ok && (delim == '}' || delim == ']') {
				depth--
				if depth == 0 {
					rootDone = true
				}
				continue
			}
			top := &stack[depth-1]
			if top.isObject {
				if top.expectKey {
					top.count++
					if top.count > maxRowJSONObjectMembers {
						return rowJSONOverLimit
					}
					top.expectKey = false
					continue
				}
				top.expectKey = true
			} else {
				top.count++
				if top.count > maxRowJSONArrayElements {
					return rowJSONOverLimit
				}
			}
		}
		if delim, ok := tok.(json.Delim); ok {
			switch delim {
			case '{':
				if depth >= maxRowJSONDepth {
					return rowJSONOverLimit
				}
				stack[depth] = rowJSONFrame{isObject: true, expectKey: true}
				depth++
			case '[':
				if depth >= maxRowJSONDepth {
					return rowJSONOverLimit
				}
				stack[depth] = rowJSONFrame{isObject: false}
				depth++
			default:
				return rowJSONInvalid
			}
			continue
		}
		if depth == 0 {
			rootDone = true
		}
	}
}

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

// recordBuildStats counts work done while sizing and serializing full_record_v1
// so tests can verify the 2 MiB limit stops before payloads are built.
type recordBuildStats struct {
	payloadsBuilt   int
	bytesBuilt      int
	tagEntriesSized int
}

// Compose is what the lease is asked with for a marked row's settle, and the answer to
// the gateway once the lease says that it won. A settle or a row that it does not make
// exactly as the router does has a reason instead.
func Compose(s *Settle, row store.SettleRow, provider string) (*Ask, Reason) {
	return composeWithStats(s, row, provider, nil)
}

func composeWithStats(s *Settle, row store.SettleRow, provider string, stats *recordBuildStats) (*Ask, Reason) {
	if s == nil {
		return nil, ReasonUnrecordable
	}
	if !row.LeaseMark.Valid {
		hasMark, overLimit := payloadHasLeaseMark(row.Payload)
		if overLimit {
			return nil, ReasonRecordTooLarge
		}
		if hasMark {
			return nil, ReasonNotAsWritten
		}
		return nil, ReasonNotMarked
	}
	if !marks.HasSettles(row.LeaseMark.StringVal) {
		return nil, ReasonNotMarked
	}
	if row.Settled {
		ended, overLimit := rowHasEndedShape(row)
		if overLimit {
			return nil, ReasonRecordTooLarge
		}
		if ended {
			return nil, ReasonSettled
		}
		return nil, ReasonNotAsWritten
	}
	open, rowReason := parseOpenMarkedRow(row)
	if rowReason != ReasonNone {
		return nil, rowReason
	}
	if !matchesTicket(s, row) {
		return nil, ReasonNotTickets
	}
	if !letIn(s, open) {
		return nil, ReasonNotLetIn
	}
	if s.Activity != nil && slices.Contains(open.tags, pyjson.Member{Key: "purpose", Value: "synthetic_monitoring"}) {
		return nil, ReasonMonitors
	}
	if provider == "" || !utf8.ValidString(provider) {
		return nil, ReasonNoProviderName
	}
	if !validSettle(s) {
		return nil, ReasonUnrecordable
	}

	full, tooLarge, err := buildFullRecordV1(s, row, open, provider, stats)
	if tooLarge {
		return nil, ReasonRecordTooLarge
	}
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
func payloadHasLeaseMark(payload spanner.NullString) (bool, bool) {
	if !payload.Valid {
		return false, false
	}
	switch walkRowJSON(payload.StringVal) {
	case rowJSONOverLimit:
		return false, true
	case rowJSONInvalid:
		return false, false
	}
	tree, err := pyjson.Decode([]byte(payload.StringVal))
	if err != nil {
		return false, false
	}
	obj, ok := tree.(pyjson.Object)
	if !ok {
		return false, false
	}
	for _, m := range obj {
		if m.Key == "lease_mark" {
			return m.Value != nil, false
		}
	}
	return false, false
}

// rowHasEndedShape reports whether a row with Settled true carries the settled
// columns and payload flag that a settled marked row must have.
func rowHasEndedShape(row store.SettleRow) (bool, bool) {
	if !row.Payload.Valid || !utf8.ValidString(row.Payload.StringVal) ||
		!row.FinalizationOutcome.Valid || !row.FinalizedCostMicrodollars.Valid ||
		row.FinalizedCostMicrodollars.Int64 < 0 {
		return false, false
	}
	switch walkRowJSON(row.Payload.StringVal) {
	case rowJSONOverLimit:
		return false, true
	case rowJSONInvalid:
		return false, false
	}
	tree, err := pyjson.Decode([]byte(row.Payload.StringVal))
	if err != nil {
		return false, false
	}
	obj, ok := tree.(pyjson.Object)
	if !ok {
		return false, false
	}
	for _, m := range obj {
		if m.Key == "settled" {
			b, ok := m.Value.(bool)
			return ok && b, false
		}
	}
	return false, false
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
func parseOpenMarkedRow(row store.SettleRow) (openRow, Reason) {
	if !row.Payload.Valid || !utf8.ValidString(row.Payload.StringVal) ||
		!row.LeaseID.Valid || row.LeaseID.StringVal == "" || !utf8.ValidString(row.LeaseID.StringVal) {
		return openRow{}, ReasonNotAsWritten
	}
	if row.ZeroReapAt.Valid || row.FinalizedGenerationID.Valid ||
		row.FinalizationOutcome.Valid || row.FinalizedCostMicrodollars.Valid {
		return openRow{}, ReasonNotAsWritten
	}
	if row.UsageType != usageCredits || row.EstimatedMicrodollars < 0 {
		return openRow{}, ReasonNotAsWritten
	}
	createdUTC := row.CreatedAt.UTC()
	if createdUTC.Nanosecond()%1000 != 0 || !validPyYear(createdUTC) {
		return openRow{}, ReasonNotAsWritten
	}
	if !heartbeatColumnsValid(row) {
		return openRow{}, ReasonNotAsWritten
	}
	if !utf8.ValidString(row.AuthorizationID) || !utf8.ValidString(row.WorkspaceID) ||
		!utf8.ValidString(row.KeyHash) || !utf8.ValidString(row.ModelID) || !utf8.ValidString(row.Provider) {
		return openRow{}, ReasonNotAsWritten
	}

	switch walkRowJSON(row.Payload.StringVal) {
	case rowJSONOverLimit:
		return openRow{}, ReasonRecordTooLarge
	case rowJSONInvalid:
		return openRow{}, ReasonNotAsWritten
	}
	tree, err := pyjson.Decode([]byte(row.Payload.StringVal))
	if err != nil {
		return openRow{}, ReasonNotAsWritten
	}
	obj, ok := tree.(pyjson.Object)
	if !ok {
		return openRow{}, ReasonNotAsWritten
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
				return openRow{}, ReasonNotAsWritten
			}
			idVal = s
			requiredSeen++
		case "workspace_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			workspaceVal = s
			requiredSeen++
		case "key_hash":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			keyHashVal = s
			requiredSeen++
		case "model_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			modelVal = s
			requiredSeen++
		case "provider":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			providerVal = s
			requiredSeen++
		case "usage_type":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			usageVal = s
			requiredSeen++
		case "estimated_microdollars":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			estimatedVal = n
			requiredSeen++
		case "settled":
			b, ok := m.Value.(bool)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			settledVal = b
			requiredSeen++
		case "created_at":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			createdVal = s
			requiredSeen++
		case "app_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			out.appID = s
			requiredSeen++
		case "app_markup_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			appMarkupVal = n
			requiredSeen++
		case "app_owner_user_id", "custom_model_owner_user_id":
			if _, ok := m.Value.(string); !ok {
				return openRow{}, ReasonNotAsWritten
			}
			requiredSeen++
		case "receipt_fee_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			receiptFeeVal = n
			requiredSeen++
		case "custom_model_markup_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			customMarkupVal = n
			requiredSeen++
		case "additional_cost_reservation_microdollars":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			addCostVal = n
			requiredSeen++
		case "native_batch_eligible":
			b, ok := m.Value.(bool)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			nativeBatchVal = b
			requiredSeen++
		case "settlement":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			settlementVal = s
			requiredSeen++
		case "endpoint_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			endpointIDVal = s
			requiredSeen++
		case "candidate_model_ids":
			list, ok := parseNonEmptyStringList(m.Value)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			out.candidateModels = list
			requiredSeen++
		case "candidate_endpoint_ids":
			list, ok := parseNonEmptyStringList(m.Value)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			out.candidateEndpoints = list
			requiredSeen++
		case "heartbeat_seq":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			heartbeatSeqVal = n
			requiredSeen++
		case "pricing_snapshot":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			pricingVal = s
			requiredSeen++
		case "stage_d_boot_kid":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			out.stageDBootKid = s
			requiredSeen++
		case "stage_d_reason":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			stageDReasonVal = s
			requiredSeen++
		case "stage_d_prompt_tokens":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			stageDPromptVal = n
			requiredSeen++
		case "stage_d_max_output_tokens":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			stageDMaxOutputVal = n
			requiredSeen++
		case "fastpath_envelope":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			out.fastpathEnvelope = s
			requiredSeen++
		case "fastpath_end_of_life":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			endOfLifeText = s
			requiredSeen++
		case "lease_mark":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			leaseMarkVal = s
			requiredSeen++
		case "credit_reservation_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			creditResID, hasCreditResID = s, true
		case "invocation_nonce":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			invNonce, hasInvNonce = s, true
		case "idempotency_key":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			out.idempotencyKey, hasKey = s, true
		case "idempotency_fingerprint":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			out.idempotencyFingerprint, hasFingerprint = s, true
		case "requested_model_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			out.requestedModelID = s
		case "region":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			out.region, out.hasRegion = s, true
		case "gateway_request_id":
			s, ok := m.Value.(string)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			out.gatewayRequestID, out.hasGatewayRequestID = s, true
		case "tags":
			tags, ok := parseNonEmptyStringObject(m.Value)
			if !ok {
				return openRow{}, ReasonNotAsWritten
			}
			out.tags = tags
		case "key_reserved_microdollars", "rampart_fee_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok || n != 0 {
				return openRow{}, ReasonNotAsWritten
			}
		case "custom_model_revision", "user_provided_model_revision",
			"user_model_prompt_price_microdollars_per_m", "user_model_completion_price_microdollars_per_m":
			if _, ok := parseStrictInt64(m.Value); !ok {
				return openRow{}, ReasonNotAsWritten
			}
		case "user_model_owner_user_id", "expires_at":
			if _, ok := m.Value.(string); !ok {
				return openRow{}, ReasonNotAsWritten
			}
		default:
			// Unknown member, typed-only column, excluded admission field,
			// heartbeat field or finalization field on an open row.
			return openRow{}, ReasonNotAsWritten
		}
	}

	const expectedRequired = 30
	if requiredSeen != expectedRequired {
		return openRow{}, ReasonNotAsWritten
	}

	// Open marked rows must match json_body(row) byte for byte.
	canonical, err := pyjson.Canonical(obj)
	if err != nil || string(canonical) != row.Payload.StringVal {
		return openRow{}, ReasonNotAsWritten
	}

	// Columns must match the payload.
	if idVal != row.AuthorizationID || workspaceVal != row.WorkspaceID || keyHashVal != row.KeyHash ||
		modelVal != row.ModelID || providerVal != row.Provider || usageVal != usageCredits ||
		estimatedVal != row.EstimatedMicrodollars || settledVal ||
		createdVal != pyjson.ISOFormat(createdUTC) ||
		leaseMarkVal != row.LeaseMark.StringVal || !marks.HasSettles(leaseMarkVal) {
		return openRow{}, ReasonNotAsWritten
	}
	if !matchNullString(row.ReservationID, creditResID, hasCreditResID) ||
		!matchNullString(row.IdempotencyFingerprint, out.idempotencyFingerprint, hasFingerprint) ||
		!matchNullString(row.InvocationNonce, invNonce, hasInvNonce) ||
		!matchNullString(row.GatewayRequestID, out.gatewayRequestID, out.hasGatewayRequestID) ||
		!row.PricingSnapshot.Valid || pricingVal != row.PricingSnapshot.StringVal ||
		!row.StageDBootKid.Valid || out.stageDBootKid != row.StageDBootKid.StringVal {
		return openRow{}, ReasonNotAsWritten
	}

	// Admission invariants from _not_as_written, not_admitted_so and compare_record.go.
	reasonOK := stageDReasonVal == gwauth.StageDOK ||
		(gwauth.LeasedSnapshot(stageDReasonVal) && leaseMarkVal == marks.Settles)
	if settlementVal != "local" || nativeBatchVal ||
		appMarkupVal != 0 || receiptFeeVal != 0 || customMarkupVal != 0 || addCostVal != 0 ||
		heartbeatSeqVal != 0 || !reasonOK ||
		stageDPromptVal < 0 || stageDMaxOutputVal <= 0 ||
		out.stageDBootKid == "" || out.fastpathEnvelope == "" {
		return openRow{}, ReasonNotAsWritten
	}
	eol, ok := parseEndOfLife(endOfLifeText)
	if !ok {
		return openRow{}, ReasonNotAsWritten
	}
	out.endOfLife = eol
	if out.hasGatewayRequestID && !gatewayRequestIDForm.MatchString(out.gatewayRequestID) {
		return openRow{}, ReasonNotAsWritten
	}
	if strings.ToLower(strings.TrimFunc(out.requestedModelID, isPySpace)) == partnerLibertyModelID ||
		strings.HasPrefix(strings.TrimFunc(out.idempotencyKey, isPySpace), partnerLibertyIdempotencyPref) ||
		strings.HasPrefix(out.idempotencyKey, nativeBatchIdempotencyPref) {
		return openRow{}, ReasonNotAsWritten
	}
	if !hasKey || !admittedKey(out.idempotencyKey) || !hasFingerprint || !fingerprintForm.MatchString(out.idempotencyFingerprint) {
		return openRow{}, ReasonNotAsWritten
	}

	// Candidate endpoints, candidate models and frozen pricing snapshot must align.
	if reason := candidatesValid(row.ModelID, row.Provider, endpointIDVal, pricingVal, out.candidateEndpoints, out.candidateModels); reason != ReasonNone {
		return openRow{}, reason
	}
	return out, ReasonNone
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

func candidatesValid(modelID, provider, endpointID, pricingSnapshot string, endpoints, models []string) Reason {
	if len(endpoints) == 0 || len(endpoints) != len(models) {
		return ReasonNotAsWritten
	}
	firstEndpoint := modelID + "@" + provider + "/prepaid"
	if endpointID != firstEndpoint || endpoints[0] != firstEndpoint || models[0] != modelID {
		return ReasonNotAsWritten
	}
	for i := range endpoints {
		at := strings.LastIndexByte(endpoints[i], '@')
		if at <= 0 || endpoints[i][:at] != models[i] || !endpointSuffixForm.MatchString(endpoints[i][at:]) {
			return ReasonNotAsWritten
		}
	}
	switch walkRowJSON(pricingSnapshot) {
	case rowJSONOverLimit:
		return ReasonRecordTooLarge
	case rowJSONInvalid:
		return ReasonNotAsWritten
	}
	frozen := gwauth.FrozenEndpoints(pricingSnapshot)
	if len(frozen) == 0 || !slices.Equal(frozen, endpoints) {
		return ReasonNotAsWritten
	}
	return ReasonNone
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
	case "chat.completions", "responses", "messages":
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

// endedWith is the row as its settle ended it, and when: finished_at in
// fastpath_settle.py, the row's time and what the settle says elapsed.
func endedWith(s *Settle, row store.SettleRow, open openRow) (openRow, string) {
	at := row.CreatedAt.UTC()
	if s.Activity != nil {
		if ended := at.Add(time.Duration(s.Activity.ElapsedMS) * time.Millisecond); ended.Year() <= 9999 {
			at = ended // Python's times end there, and it then keeps the row's own
		}
		// An authorization without a request id takes its generation's.
		if id := s.Activity.GatewayRequestID; id != nil && !open.hasGatewayRequestID {
			open.gatewayRequestID, open.hasGatewayRequestID = *id, true
			open.payload = append(slices.Clip(open.payload), pyjson.Member{Key: "gateway_request_id", Value: *id})
		}
	}
	return open, pyjson.ISOFormat(at)
}

func buildFullRecordV1(
	s *Settle, row store.SettleRow, open openRow, provider string, stats *recordBuildStats,
) ([]byte, bool, error) {
	open, ended := endedWith(s, row, open)
	generationID := s.GenerationID
	requestID := "req-" + uuid5Hyphenated(row.AuthorizationID)
	benchID := "bench-" + uuid5Hex(generationID)

	authObj := settledAuthPayloadObject(s, open, generationID)
	genObj := generationPayloadObject(s, row, open, provider, generationID, requestID, ended)
	activityObj := activityPayloadObject(s, row, open, provider, generationID, requestID, ended)
	benchmarkObj := benchmarkPayloadObject(s, row, open, provider, benchID, ended)

	// Bound the encoded record size before serializing any sub-payload or the
	// enclosing full record.
	if _, fits := fullRecordV1EncodedLen(
		s, row, open, generationID, benchID, ended,
		authObj, genObj, activityObj, benchmarkObj,
		FullRecordMaxBytes, stats,
	); !fits {
		return nil, true, nil
	}

	authPayload, err := pyjson.Canonical(authObj)
	if err != nil {
		return nil, false, err
	}
	noteBuilt(stats, len(authPayload))
	genPayload, err := pyjson.Canonical(genObj)
	if err != nil {
		return nil, false, err
	}
	noteBuilt(stats, len(genPayload))
	activityPayload, err := pyjson.Canonical(activityObj)
	if err != nil {
		return nil, false, err
	}
	noteBuilt(stats, len(activityPayload))
	benchmarkPayload, err := pyjson.Canonical(benchmarkObj)
	if err != nil {
		return nil, false, err
	}
	noteBuilt(stats, len(benchmarkPayload))

	top := fullRecordV1TopObject(
		s, row, open, generationID, benchID, ended,
		string(authPayload), string(genPayload), string(activityPayload), string(benchmarkPayload),
	)
	full, err := pyjson.Dumps(top, pyjson.Options{SortKeys: false, EnsureASCII: true})
	if err != nil {
		return nil, false, err
	}
	noteBuilt(stats, len(full))
	return full, false, nil
}

func noteBuilt(stats *recordBuildStats, n int) {
	if stats != nil {
		stats.payloadsBuilt++
		stats.bytesBuilt += n
	}
}

func fullRecordV1TopObject(
	s *Settle, row store.SettleRow, open openRow,
	generationID, benchID, ended string,
	authPayload, genPayload, activityPayload, benchmarkPayload string,
) pyjson.Object {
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
	return pyjson.Object{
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
			{Key: "payload", Value: authPayload},
			{Key: "finalization_outcome", Value: "settled"},
			{Key: "finalized_cost_microdollars", Value: s.Charge},
			{Key: "gateway_request_id", Value: gwReqID},
		}},
		{Key: "generation", Value: pyjson.Object{
			{Key: "generation_id", Value: generationID},
			{Key: "workspace_id", Value: row.WorkspaceID},
			{Key: "key_hash", Value: row.KeyHash},
			{Key: "created_at", Value: ended},
			{Key: "payload", Value: genPayload},
		}},
		{Key: "activity", Value: pyjson.Object{
			{Key: "shard", Value: outboxShard("activity:"+generationID, activityOutboxShards)},
			{Key: "event_id", Value: generationID},
			{Key: "event_kind", Value: "activity"},
			{Key: "payload", Value: activityPayload},
		}},
		{Key: "benchmark", Value: pyjson.Object{
			{Key: "shard", Value: outboxShard(benchID, benchmarkOutboxShards)},
			{Key: "event_id", Value: benchID},
			{Key: "payload", Value: benchmarkPayload},
		}},
		{Key: "key_usage", Value: keyUsage},
	}
}

// fullRecordV1EncodedLen computes the exact byte length of full_record_v1
// without serializing any payload, stopping as soon as the running total
// exceeds limit.
func fullRecordV1EncodedLen(
	s *Settle, row store.SettleRow, open openRow,
	generationID, benchID, ended string,
	authObj, genObj, activityObj, benchmarkObj pyjson.Object,
	limit int, stats *recordBuildStats,
) (int, bool) {
	// open.tags appears identically in authorization, generation and activity
	// payloads, so measuring it once against limit/3 stops early on wide tags.
	tagsNestedLen := 2 // "{}"
	if len(open.tags) > 0 {
		var ok bool
		tagsNestedLen, ok = encodedTagsNestedLen(open.tags, limit/3, stats)
		if !ok {
			return limit + 1, false
		}
	}

	rem := limit
	authLen, ok := encodedPayloadObjectLen(authObj, tagsNestedLen, rem)
	if !ok {
		return limit + 1, false
	}
	rem -= authLen

	genLen, ok := encodedPayloadObjectLen(genObj, tagsNestedLen, rem)
	if !ok {
		return limit + 1, false
	}
	rem -= genLen

	activityLen, ok := encodedPayloadObjectLen(activityObj, tagsNestedLen, rem)
	if !ok {
		return limit + 1, false
	}
	rem -= activityLen

	benchmarkLen, ok := encodedPayloadObjectLen(benchmarkObj, 0, rem)
	if !ok {
		return limit + 1, false
	}
	rem -= benchmarkLen

	// Empty payload strings in topShell account for each payload's outer quotes.
	topShell := fullRecordV1TopObject(s, row, open, generationID, benchID, ended, "", "", "", "")
	shellLen, ok := encodedValueLen(topShell, false, rem)
	if !ok {
		return limit + 1, false
	}
	return authLen + genLen + activityLen + benchmarkLen + shellLen, true
}

func encodedTagsNestedLen(tags pyjson.Object, limit int, stats *recordBuildStats) (int, bool) {
	total := 2 // '{' and '}'
	if total > limit {
		return total, false
	}
	for i, m := range tags {
		if stats != nil {
			stats.tagEntriesSized++
		}
		if i > 0 {
			total++
		}
		kLen, ok := asciiStringLen(m.Key, true, limit-total)
		if !ok {
			return limit + 1, false
		}
		total += kLen + 1 // ':'
		if total > limit {
			return total, false
		}
		s, ok := m.Value.(string)
		if !ok {
			return limit + 1, false
		}
		vLen, ok := asciiStringLen(s, true, limit-total)
		if !ok {
			return limit + 1, false
		}
		total += vLen
	}
	return total, true
}

// encodedPayloadObjectLen measures an inner EnsureASCII canonical payload as
// escaped inside the outer JSON string, substituting tagsNestedLen for its
// top-level "tags" member.
func encodedPayloadObjectLen(obj pyjson.Object, tagsNestedLen int, limit int) (int, bool) {
	total := 2 // '{' and '}'
	if total > limit {
		return total, false
	}
	for i, m := range obj {
		if i > 0 {
			total++
		}
		kLen, ok := asciiStringLen(m.Key, true, limit-total)
		if !ok {
			return limit + 1, false
		}
		total += kLen + 1 // ':'
		if total > limit {
			return total, false
		}
		var vLen int
		if m.Key == "tags" {
			vLen = tagsNestedLen
			if vLen > limit-total {
				return limit + 1, false
			}
		} else {
			vLen, ok = encodedValueLen(m.Value, true, limit-total)
			if !ok {
				return limit + 1, false
			}
		}
		total += vLen
	}
	return total, true
}

func encodedValueLen(v any, nested bool, limit int) (int, bool) {
	if limit < 0 {
		return limit + 1, false
	}
	switch v := v.(type) {
	case nil:
		return 4, 4 <= limit
	case bool:
		if v {
			return 4, 4 <= limit
		}
		return 5, 5 <= limit
	case int64:
		var buf [20]byte
		n := len(strconv.AppendInt(buf[:0], v, 10))
		return n, n <= limit
	case float64:
		n := len(pyjson.FormatFloat(v))
		return n, n <= limit
	case json.Number:
		n := len(string(v))
		return n, n <= limit
	case string:
		return asciiStringLen(v, nested, limit)
	case []string:
		total := 2
		if total > limit {
			return total, false
		}
		for i, item := range v {
			if i > 0 {
				total++
			}
			n, ok := asciiStringLen(item, nested, limit-total)
			if !ok {
				return limit + 1, false
			}
			total += n
		}
		return total, true
	case []any:
		total := 2
		if total > limit {
			return total, false
		}
		for i, item := range v {
			if i > 0 {
				total++
			}
			n, ok := encodedValueLen(item, nested, limit-total)
			if !ok {
				return limit + 1, false
			}
			total += n
		}
		return total, true
	case pyjson.Object:
		total := 2
		if total > limit {
			return total, false
		}
		for i, m := range v {
			if i > 0 {
				total++
			}
			kLen, ok := asciiStringLen(m.Key, nested, limit-total)
			if !ok {
				return limit + 1, false
			}
			total += kLen + 1
			if total > limit {
				return total, false
			}
			vLen, ok := encodedValueLen(m.Value, nested, limit-total)
			if !ok {
				return limit + 1, false
			}
			total += vLen
		}
		return total, true
	default:
		return limit + 1, false
	}
}

// asciiStringLen computes the exact byte length of s encoded with
// pyjson.Options{EnsureASCII: true}. When nested is true, it adds the extra
// backslashes produced when that ASCII JSON text is itself JSON-encoded as a
// string value inside the outer record.
func asciiStringLen(s string, nested bool, limit int) (int, bool) {
	quotes := 2
	if nested {
		quotes = 4
	}
	// Every valid UTF-8 byte expands to at least one byte in EnsureASCII JSON.
	if len(s)+quotes > limit {
		return limit + 1, false
	}
	n := quotes
	for _, r := range s {
		switch r {
		case '"', '\\':
			if nested {
				n += 4
			} else {
				n += 2
			}
		case '\b', '\f', '\n', '\r', '\t':
			if nested {
				n += 3
			} else {
				n += 2
			}
		default:
			switch {
			case r < 0x20:
				if nested {
					n += 7
				} else {
					n += 6
				}
			case r > 0xffff:
				if nested {
					n += 14
				} else {
					n += 12
				}
			case r >= 0x7f:
				if nested {
					n += 7
				} else {
					n += 6
				}
			default:
				n++
			}
		}
		if n > limit {
			return n, false
		}
	}
	return n, true
}

func settledAuthPayloadObject(s *Settle, open openRow, generationID string) pyjson.Object {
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
	return out
}

// said is what a settle says of its request in the rows made of it, each as the
// row holds it: nil where it says nothing.
type said struct {
	app, finishReason                   string
	speed                               float64
	elapsed, firstToken                 any
	user, sessionID, referer, requestID any
	categories                          []any
	client                              map[string]any
}

// saidOf is Generation.from_settle_body's reading of it. A settle without an
// activity says no time, so its speed is 0.0.
func saidOf(s *Settle) said {
	out := said{app: defaultGatewayApp, finishReason: "stop", categories: []any{}}
	a := s.Activity
	if a == nil {
		return out
	}
	out.app, out.finishReason, out.elapsed, out.client = a.App, a.FinishReason, a.ElapsedMS, a.Client
	out.speed = float64(s.Usage.OutputTokens) / (float64(a.ElapsedMS) / 1000)
	if a.FirstTokenMS != nil {
		out.firstToken = *a.FirstTokenMS
	}
	for _, member := range []struct {
		to   *any
		from *string
	}{{&out.user, a.User}, {&out.sessionID, a.SessionID}, {&out.referer, a.HTTPReferer}, {&out.requestID, a.GatewayRequestID}} {
		if member.from != nil {
			*member.to = *member.from
		}
	}
	for _, category := range a.AppCategories {
		out.categories = append(out.categories, category)
	}
	return out
}

func generationPayloadObject(s *Settle, row store.SettleRow, open openRow, provider, generationID, requestID, ended string) pyjson.Object {
	var region any
	if open.hasRegion {
		region = open.region
	}
	tags := open.tags
	if tags == nil {
		tags = pyjson.Object{}
	}
	said := saidOf(s)
	// Matches generation_record_body(Generation) in storage_gcp_generation_records.py:
	// every field but tool_calls and null rampart_byok_reference_microdollars.
	return pyjson.Object{
		{Key: "id", Value: generationID},
		{Key: "request_id", Value: requestID},
		{Key: "workspace_id", Value: row.WorkspaceID},
		{Key: "key_hash", Value: row.KeyHash},
		{Key: "model", Value: s.Model},
		{Key: "requested_model", Value: open.requestedModelID},
		{Key: "provider_name", Value: provider},
		{Key: "app", Value: said.app},
		{Key: "app_id", Value: open.appID},
		{Key: "app_markup_microdollars", Value: int64(0)},
		{Key: "custom_model_markup_microdollars", Value: int64(0)},
		{Key: "tokens_prompt", Value: s.Usage.TotalPromptTokens},
		{Key: "tokens_completion", Value: s.Usage.OutputTokens},
		{Key: "total_cost_microdollars", Value: s.Charge},
		{Key: "usage_type", Value: usageCredits},
		{Key: "speed_tokens_per_second", Value: said.speed},
		{Key: "finish_reason", Value: said.finishReason},
		{Key: "status", Value: "success"},
		{Key: "streamed", Value: s.Streamed},
		{Key: "usage_estimated", Value: false},
		{Key: "settled_from", Value: nil},
		{Key: "cached_input_tokens", Value: s.Usage.CacheReadTokens},
		{Key: "reasoning_tokens", Value: s.Usage.ReasoningTokens},
		{Key: "created_at", Value: ended},
		{Key: "provider", Value: s.Provider},
		{Key: "elapsed_milliseconds", Value: said.elapsed},
		{Key: "first_token_milliseconds", Value: said.firstToken},
		{Key: "ttfb_milliseconds", Value: nil},
		{Key: "region", Value: region},
		{Key: "user", Value: said.user},
		{Key: "session_id", Value: said.sessionID},
		{Key: "http_referer", Value: said.referer},
		{Key: "app_categories", Value: said.categories},
		{Key: "tags", Value: tags},
		{Key: "gateway_request_id", Value: said.requestID},
		{Key: "synthetic", Value: false},
		{Key: "client_source", Value: said.client["source"]},
		{Key: "client_sdk", Value: said.client["sdk"]},
		{Key: "client_sdk_version", Value: said.client["sdk_version"]},
		{Key: "client_lang", Value: said.client["lang"]},
		{Key: "client_runtime", Value: said.client["runtime"]},
		{Key: "client_os", Value: said.client["os"]},
		{Key: "client_arch", Value: said.client["arch"]},
		{Key: "client_timeout_ms", Value: said.client["timeout_ms"]},
		{Key: "client_attempt", Value: said.client["attempt"]},
		{Key: "client_prev_outcome", Value: said.client["prev_outcome"]},
		{Key: "client_prev_error_class", Value: said.client["prev_error_class"]},
		{Key: "client_prev_host", Value: said.client["prev_host"]},
		{Key: "client_prev_elapsed_ms", Value: said.client["prev_elapsed_ms"]},
		{Key: "client_since_first_ms", Value: said.client["since_first_ms"]},
		{Key: "client_stream", Value: said.client["stream"]},
		{Key: "client_failover_used", Value: said.client["failover_used"]},
		{Key: "operator_cost_microdollars", Value: nil},
		{Key: "custom_model_id", Value: nil},
		{Key: "route_type", Value: s.RouteType},
		{Key: "video_input_mode", Value: nil},
		{Key: "video_duration_seconds", Value: nil},
		{Key: "video_resolution", Value: nil},
		{Key: "video_aspect_ratio", Value: nil},
		{Key: "video_generate_audio", Value: nil},
	}
}

func activityPayloadObject(s *Settle, row store.SettleRow, open openRow, provider, generationID, requestID, ended string) pyjson.Object {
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
	said := saidOf(s)
	return pyjson.Object{
		{Key: "generation_id", Value: generationID},
		{Key: "request_id", Value: requestID},
		{Key: "tenant_id", Value: analyticsSurrogate("workspace", row.WorkspaceID)},
		{Key: "workspace_id", Value: row.WorkspaceID},
		{Key: "key_id", Value: analyticsSurrogate("api-key", row.KeyHash)},
		{Key: "model", Value: s.Model},
		{Key: "requested_model", Value: open.requestedModelID},
		{Key: "provider", Value: s.Provider},
		{Key: "provider_name", Value: provider},
		{Key: "app", Value: said.app},
		{Key: "app_id", Value: appID},
		{Key: "tokens_prompt", Value: s.Usage.TotalPromptTokens},
		{Key: "tokens_completion", Value: s.Usage.OutputTokens},
		{Key: "cached_input_tokens", Value: s.Usage.CacheReadTokens},
		{Key: "reasoning_tokens", Value: s.Usage.ReasoningTokens},
		{Key: "total_cost_microdollars", Value: s.Charge},
		{Key: "app_markup_microdollars", Value: int64(0)},
		{Key: "custom_model_markup_microdollars", Value: int64(0)},
		{Key: "usage_type", Value: usageCredits},
		{Key: "speed_tokens_per_second", Value: said.speed},
		{Key: "finish_reason", Value: said.finishReason},
		{Key: "status", Value: "success"},
		{Key: "streamed", Value: s.Streamed},
		{Key: "usage_estimated", Value: false},
		{Key: "elapsed_milliseconds", Value: said.elapsed},
		{Key: "first_token_milliseconds", Value: said.firstToken},
		{Key: "ttfb_milliseconds", Value: nil},
		{Key: "region", Value: region},
		{Key: "user", Value: said.user},
		{Key: "session_id", Value: said.sessionID},
		{Key: "http_referer", Value: said.referer},
		{Key: "app_categories", Value: said.categories},
		{Key: "tags", Value: tags},
		{Key: "gateway_request_id", Value: said.requestID},
		{Key: "synthetic", Value: false},
		{Key: "client_source", Value: said.client["source"]},
		{Key: "client_sdk", Value: said.client["sdk"]},
		{Key: "client_sdk_version", Value: said.client["sdk_version"]},
		{Key: "client_lang", Value: said.client["lang"]},
		{Key: "client_runtime", Value: said.client["runtime"]},
		{Key: "client_os", Value: said.client["os"]},
		{Key: "client_arch", Value: said.client["arch"]},
		{Key: "client_timeout_ms", Value: said.client["timeout_ms"]},
		{Key: "client_attempt", Value: said.client["attempt"]},
		{Key: "client_prev_outcome", Value: said.client["prev_outcome"]},
		{Key: "client_prev_error_class", Value: said.client["prev_error_class"]},
		{Key: "client_prev_host", Value: said.client["prev_host"]},
		{Key: "client_prev_elapsed_ms", Value: said.client["prev_elapsed_ms"]},
		{Key: "client_since_first_ms", Value: said.client["since_first_ms"]},
		{Key: "client_stream", Value: said.client["stream"]},
		{Key: "client_failover_used", Value: said.client["failover_used"]},
		{Key: "created_at", Value: ended},
	}
}

func benchmarkPayloadObject(s *Settle, row store.SettleRow, open openRow, provider, benchID, ended string) pyjson.Object {
	// json_body(ProviderBenchmarkSample) omits every field whose value is None
	// with a None default (including speed_tokens_per_second when elapsed is None).
	said := saidOf(s)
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
		{Key: "finish_reason", Value: said.finishReason},
		{Key: "source", Value: "organic"},
		{Key: "app", Value: said.app},
		{Key: "route_type", Value: s.RouteType},
		{Key: "created_at", Value: ended},
	}
	if open.hasRegion {
		obj = append(obj, pyjson.Member{Key: "region", Value: open.region})
	}
	if s.Activity != nil {
		obj = append(obj,
			pyjson.Member{Key: "speed_tokens_per_second", Value: said.speed},
			pyjson.Member{Key: "elapsed_milliseconds", Value: said.elapsed})
		if said.firstToken != nil {
			obj = append(obj, pyjson.Member{Key: "first_token_milliseconds", Value: said.firstToken})
		}
	}
	return obj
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

// parseEndOfLife matches _is_end_of_life in storage_gcp_request_records.py.
// Python's datetime.fromisoformat requires a UTC offset strictly under 24 hours
// in either direction, while Go's time.Parse accepts offsets of 24 hours or more.
func parseEndOfLife(text string) (time.Time, bool) {
	at, err := time.Parse(time.RFC3339Nano, text)
	if err != nil || !validPyYear(at) || gwauth.EndOfLifeText(at) != text {
		return time.Time{}, false
	}
	const daySeconds = 24 * 60 * 60
	_, offset := at.Zone()
	if offset <= -daySeconds || offset >= daySeconds {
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
