package edgeheartbeat

import (
	"encoding/json"
	"errors"
	"io"
	"math"
	"regexp"
	"slices"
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

const (
	pricingDocumentVersion = int64(1)
	priceHistoryVersion    = int64(1)
	pricingRounding        = "half_up_per_million"
	usageCredits           = "Credits"

	estimatedUsageSnapshotReason = "abliterate_estimated_usage"
	speechSnapshotReason         = "speech_token_usage"
	transcriptionSnapshotReason  = "transcription_token_usage"
	fetchSnapshotReason          = "fetch_request_fee"

	partnerLibertyModelID         = "parasail/liberty-2.0"
	partnerLibertyIdempotencyPref = "partner:parasail-liberty-2.0:"
	nativeBatchIdempotencyPref    = "tr-native-batch:"

	maxRowJSONDepth         = 16
	maxRowJSONObjectMembers = 128
	maxRowJSONArrayElements = 512
)

var (
	endpointSuffixForm   = regexp.MustCompile(`^@[^@/]+/prepaid$`)
	gatewayRequestIDForm = regexp.MustCompile(`^rlog_[0-9a-f]{32}$`)
	fingerprintForm      = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

// PricingRates holds one frozen rate set from a Stage D pricing document.
type PricingRates struct {
	InputMicroPerMillion         int64
	OutputMicroPerMillion        int64
	CachedInputMicroPerMillion   int64
	CacheCreationMicroPerMillion int64
}

// PricingTier holds one prompt-size pricing tier from a Stage D pricing document.
type PricingTier struct {
	MaxPromptTokens *int64
	Rates           PricingRates
}

// PricingCandidate holds one endpoint entry from a Stage D pricing document.
type PricingCandidate struct {
	EndpointID          string
	PriceHistoryVersion int64
	HasPriceHistory     bool
	RequestFeeMicro     int64
	Rounding            string
	Rates               PricingRates
	HasRates            bool
	Tiers               []PricingTier
	HasTiers            bool
	ValidBillingValues  bool
	Raw                 pyjson.Object
}

// PricingDocument is a parsed Stage D pricing snapshot (stage_d.py).
type PricingDocument struct {
	Candidates []PricingCandidate
	ByEndpoint map[string]PricingCandidate
}

// RowStatus tells whether a Spanner authorization row is a readable
// second-marked row, not second-marked, or unreadable as written.
type RowStatus int

const (
	// RowOK: valid second-marked row (open or settled) ready for evaluation.
	RowOK RowStatus = iota
	// RowNotMarked: valid row without the second heartbeat mark ("settle,hb").
	RowNotMarked
	// RowUnreadable: row fails _hold_marked_row / _authorization_of checks.
	RowUnreadable
)

// Row holds the authorization facts needed to evaluate heartbeats on a
// second-marked stream without retaining the full JSON payload.
type Row struct {
	AuthorizationID                       string
	WorkspaceID                           string
	KeyHash                               string
	LeaseID                               string
	Admission                             string
	ModelID                               string
	Provider                              string
	UsageType                             string
	EstimatedMicrodollars                 int64
	Settled                               bool
	StageDBootKid                         string
	StageDReason                          string
	StageDPromptTokens                    *int64
	StageDMaxOutputTokens                 *int64
	EndpointID                            string
	CandidateEndpointIDs                  []string
	CandidateModelIDs                     []string
	PricingSnapshot                       *PricingDocument
	PricingSnapshotRaw                    string
	BillingSnapshotEligible               bool
	ReceiptFeeBasisPoints                 int64
	AppMarkupBasisPoints                  int64
	CustomModelMarkupBasisPoints          int64
	AdditionalCostReservationMicrodollars int64
	NativeBatchEligible                   bool
	HasCustomModel                        bool
	HasUserProvidedModel                  bool
	HasVideoPricingSnapshot               bool
	FastpathEnvelope                      string
	EndOfLife                             time.Time
	HasEndOfLife                          bool
}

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
		if err != nil || rootDone {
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

// ParsePricingDocument decodes a Stage D pricing snapshot JSON document as
// stage_d.parse_pricing_snapshot does, without retaining raw candidate objects.
func ParsePricingDocument(raw string) (*PricingDocument, error) {
	return parsePricingDocument(raw, false)
}

func parsePricingDocument(raw string, keepRaw bool) (*PricingDocument, error) {
	if raw == "" || !utf8.ValidString(raw) {
		return nil, errors.New("edgeheartbeat: empty pricing snapshot")
	}
	if walkRowJSON(raw) != rowJSONOK {
		return nil, errors.New("edgeheartbeat: pricing snapshot outside JSON bounds")
	}
	tree, err := pyjson.Decode([]byte(raw))
	if err != nil {
		return nil, err
	}
	obj, ok := tree.(pyjson.Object)
	if !ok {
		return nil, errors.New("edgeheartbeat: pricing snapshot must be an object")
	}
	var (
		hasV, hasKind, hasCands bool
		vVal                    int64
		kindVal                 string
		candsVal                []any
	)
	for _, m := range obj {
		switch m.Key {
		case "v":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, errors.New("edgeheartbeat: unsupported pricing document version")
			}
			vVal, hasV = n, true
		case "kind":
			s, ok := m.Value.(string)
			if !ok {
				return nil, errors.New("edgeheartbeat: unsupported pricing document kind")
			}
			kindVal, hasKind = s, true
		case "candidates":
			list, ok := m.Value.([]any)
			if !ok {
				return nil, errors.New("edgeheartbeat: malformed pricing document candidates")
			}
			candsVal, hasCands = list, true
		}
	}
	if !hasV || vVal != pricingDocumentVersion || !hasKind || kindVal != "endpoint" || !hasCands || len(candsVal) == 0 {
		return nil, errors.New("edgeheartbeat: unsupported Stage D pricing document")
	}
	doc := &PricingDocument{
		Candidates: make([]PricingCandidate, 0, len(candsVal)),
		ByEndpoint: make(map[string]PricingCandidate, len(candsVal)),
	}
	for _, item := range candsVal {
		cobj, ok := item.(pyjson.Object)
		if !ok {
			doc.Candidates = append(doc.Candidates, PricingCandidate{ValidBillingValues: false})
			continue
		}
		cand := parsePricingCandidate(cobj, keepRaw)
		doc.Candidates = append(doc.Candidates, cand)
		if cand.EndpointID != "" {
			if _, exists := doc.ByEndpoint[cand.EndpointID]; !exists {
				doc.ByEndpoint[cand.EndpointID] = cand
			}
		}
	}
	return doc, nil
}

func parsePricingCandidate(obj pyjson.Object, keepRaw bool) PricingCandidate {
	var cand PricingCandidate
	cand.ValidBillingValues = true
	if keepRaw {
		cand.Raw = obj
	}
	var (
		hasReqFee   bool
		hasTiersKey bool
	)
	for _, m := range obj {
		switch m.Key {
		case "endpoint_id":
			if s, ok := m.Value.(string); ok {
				cand.EndpointID = s
			} else {
				cand.ValidBillingValues = false
			}
		case "price_history_version":
			if n, ok := parseStrictInt64(m.Value); ok {
				cand.PriceHistoryVersion = n
				cand.HasPriceHistory = true
			} else {
				cand.ValidBillingValues = false
			}
		case "rounding":
			if s, ok := m.Value.(string); ok {
				cand.Rounding = s
			} else {
				cand.ValidBillingValues = false
			}
		case "request_fee_micro":
			if m.Value == nil {
				cand.RequestFeeMicro = 0
				cand.ValidBillingValues = false
			} else if n, ok := parseStrictInt64(m.Value); ok {
				cand.RequestFeeMicro = n
				hasReqFee = true
				if n < 0 {
					cand.ValidBillingValues = false
				}
			} else {
				cand.ValidBillingValues = false
			}
		case "rates":
			if r, valid, ok := parsePricingRates(m.Value); ok {
				cand.Rates = r
				cand.HasRates = true
				if !valid {
					cand.ValidBillingValues = false
				}
			} else {
				cand.ValidBillingValues = false
			}
		case "tiers":
			hasTiersKey = true
			list, ok := m.Value.([]any)
			if !ok {
				cand.ValidBillingValues = false
				continue
			}
			cand.HasTiers = true
			tiers := make([]PricingTier, 0, len(list))
			for _, titem := range list {
				tier, valid, ok := parsePricingTier(titem)
				if !ok {
					cand.ValidBillingValues = false
					cand.HasTiers = false
					break
				}
				if !valid {
					cand.ValidBillingValues = false
				}
				tiers = append(tiers, tier)
			}
			cand.Tiers = tiers
		}
	}
	if !cand.HasPriceHistory || cand.PriceHistoryVersion != priceHistoryVersion ||
		cand.Rounding != pricingRounding || !hasReqFee || !cand.HasRates || !hasTiersKey || !cand.HasTiers {
		cand.ValidBillingValues = false
	}
	return cand
}

func parsePricingRates(v any) (PricingRates, bool, bool) {
	obj, ok := v.(pyjson.Object)
	if !ok {
		return PricingRates{}, false, false
	}
	var (
		r    PricingRates
		seen uint8
	)
	const (
		bIn uint8 = 1 << iota
		bOut
		bCached
		bCreate
		allRates = bIn | bOut | bCached | bCreate
	)
	validNonNeg := true
	for _, m := range obj {
		switch m.Key {
		case "input_micro_per_million":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return PricingRates{}, false, false
			}
			r.InputMicroPerMillion = n
			if n < 0 {
				validNonNeg = false
			}
			seen |= bIn
		case "output_micro_per_million":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return PricingRates{}, false, false
			}
			r.OutputMicroPerMillion = n
			if n < 0 {
				validNonNeg = false
			}
			seen |= bOut
		case "cached_input_micro_per_million":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return PricingRates{}, false, false
			}
			r.CachedInputMicroPerMillion = n
			if n < 0 {
				validNonNeg = false
			}
			seen |= bCached
		case "cache_creation_micro_per_million":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return PricingRates{}, false, false
			}
			r.CacheCreationMicroPerMillion = n
			if n < 0 {
				validNonNeg = false
			}
			seen |= bCreate
		}
	}
	if seen != allRates {
		return PricingRates{}, false, false
	}
	return r, validNonNeg, true
}

func parsePricingTier(v any) (PricingTier, bool, bool) {
	obj, ok := v.(pyjson.Object)
	if !ok {
		return PricingTier{}, false, false
	}
	var (
		t          PricingTier
		hasMax     bool
		hasRates   bool
		validValue = true
	)
	for _, m := range obj {
		switch m.Key {
		case "max_prompt_tokens":
			hasMax = true
			if m.Value == nil {
				t.MaxPromptTokens = nil
			} else if n, ok := parseStrictInt64(m.Value); ok {
				cp := n
				t.MaxPromptTokens = &cp
				if n < 0 {
					validValue = false
				}
			} else {
				return PricingTier{}, false, false
			}
		case "rates":
			r, valid, ok := parsePricingRates(m.Value)
			if !ok {
				return PricingTier{}, false, false
			}
			t.Rates = r
			hasRates = true
			if !valid {
				validValue = false
			}
		}
	}
	if !hasMax || !hasRates {
		return PricingTier{}, false, false
	}
	return t, validValue, true
}

// BillingPricingSnapshotEligible reports whether stage_d.billing_pricing_snapshot
// returns a non-None document for row.
func BillingPricingSnapshotEligible(row *Row) bool {
	if row == nil || row.PricingSnapshot == nil {
		return false
	}
	switch row.StageDReason {
	case gwauth.StageDOK, gwauth.StageDLeasedNotStreaming, gwauth.StageDLeasedMessages,
		estimatedUsageSnapshotReason, speechSnapshotReason, transcriptionSnapshotReason, fetchSnapshotReason:
	default:
		return false
	}
	if row.UsageType != usageCredits ||
		row.HasCustomModel ||
		row.HasUserProvidedModel ||
		row.NativeBatchEligible ||
		row.HasVideoPricingSnapshot ||
		row.AdditionalCostReservationMicrodollars != 0 ||
		row.ReceiptFeeBasisPoints != 0 ||
		(row.AppMarkupBasisPoints != 0 && row.StageDReason != fetchSnapshotReason) ||
		row.CustomModelMarkupBasisPoints != 0 {
		return false
	}
	if row.StageDReason != gwauth.StageDOK && !gwauth.LeasedSnapshot(row.StageDReason) {
		// Non-ok snapshot reasons (fetch, transcription, speech, abliterate) are
		// never marked streams; preserve exact route guards if called directly.
		if !nonOKSnapshotReasonAllowed(row) {
			return false
		}
	}
	endpoints := make(map[string]struct{}, len(row.CandidateEndpointIDs)+1)
	for _, ep := range row.CandidateEndpointIDs {
		endpoints[ep] = struct{}{}
	}
	if row.EndpointID != "" {
		endpoints[row.EndpointID] = struct{}{}
	}
	cands := row.PricingSnapshot.Candidates
	if len(endpoints) == 0 || len(cands) != len(endpoints) {
		return false
	}
	seen := make(map[string]struct{}, len(cands))
	for _, c := range cands {
		if !c.ValidBillingValues {
			return false
		}
		if _, ok := endpoints[c.EndpointID]; !ok {
			return false
		}
		seen[c.EndpointID] = struct{}{}
	}
	return len(seen) == len(endpoints)
}

func nonOKSnapshotReasonAllowed(row *Row) bool {
	switch row.StageDReason {
	case fetchSnapshotReason:
		if row.Provider != "deepseek" || row.ModelID != "deepseek/fetch" {
			return false
		}
		for _, m := range row.CandidateModelIDs {
			if m != "deepseek/fetch" {
				return false
			}
		}
		return true
	case transcriptionSnapshotReason:
		if !((row.Provider == "tinfoil" && row.ModelID == "mistralai/voxtral-small-24b") ||
			(row.Provider == "google-ai-studio" && row.ModelID == "google/gemini-3.5-transcribe")) {
			return false
		}
		wantEp := row.ModelID + "@" + row.Provider + "/prepaid"
		for _, m := range row.CandidateModelIDs {
			if m != row.ModelID {
				return false
			}
		}
		for _, ep := range row.CandidateEndpointIDs {
			if ep != wantEp {
				return false
			}
		}
		return true
	case speechSnapshotReason:
		if row.Provider != "google-ai-studio" || !isSpeechSnapshotModel(row.ModelID) {
			return false
		}
		for _, m := range row.CandidateModelIDs {
			if !isSpeechSnapshotModel(m) {
				return false
			}
		}
		return true
	case estimatedUsageSnapshotReason:
		if row.Provider != "abliterate" || !isEstimatedUsageSnapshotModel(row.ModelID) {
			return false
		}
		for _, m := range row.CandidateModelIDs {
			if !isEstimatedUsageSnapshotModel(m) {
				return false
			}
		}
		return true
	default:
		return false
	}
}

func isSpeechSnapshotModel(model string) bool {
	switch model {
	case "google/gemini-2.5-flash-tts",
		"google/gemini-2.5-pro-tts",
		"google/gemini-3.1-flash-tts-preview",
		"google/gemini-3.8-flash-tts",
		"google/gemini-3.8-flash-lite-tts":
		return true
	}
	return false
}

func isEstimatedUsageSnapshotModel(model string) bool {
	switch model {
	case "abliterate/abliterate-0.3-fast",
		"abliterate/abliterate-0.3-balanced",
		"abliterate/abliterate-0.3-clever":
		return true
	}
	return false
}

// ParseRow validates a Spanner tr_gateway_authorization row as Python's
// read_gateway_authorization does, returning RowNotMarked for rows without the
// second heartbeat mark ("settle,hb"), RowUnreadable for damaged rows Python
// rejects with AuthorizationDataError (503), and (*Row, RowOK) for valid open
// or settled second-marked rows. It retains neither raw pricing objects nor
// the admission hash used only when answering heartbeats.
func ParseRow(row store.SettleRow) (*Row, RowStatus) {
	return parseRow(row, false)
}

// ParseRowForAnswer is ParseRow for the heartbeat answering path: on valid
// open second-marked rows it also retains each pricing candidate's raw object
// for the first heartbeat's reap basis and computes the admission hash for the
// owner ask.
func ParseRowForAnswer(row store.SettleRow) (*Row, RowStatus) {
	return parseRow(row, true)
}

func parseRow(row store.SettleRow, forAnswer bool) (*Row, RowStatus) {
	if !row.LeaseMark.Valid || !marks.HasHeartbeats(row.LeaseMark.StringVal) {
		if nonSecondMarkedRowUnreadable(row) {
			return nil, RowUnreadable
		}
		return nil, RowNotMarked
	}
	if !row.Payload.Valid || !utf8.ValidString(row.Payload.StringVal) ||
		!row.LeaseID.Valid || row.LeaseID.StringVal == "" || !utf8.ValidString(row.LeaseID.StringVal) {
		return nil, RowUnreadable
	}
	if row.UsageType != usageCredits || row.EstimatedMicrodollars < 0 {
		return nil, RowUnreadable
	}
	createdUTC := row.CreatedAt.UTC()
	if createdUTC.Nanosecond()%1000 != 0 || !validPyYear(createdUTC) {
		return nil, RowUnreadable
	}
	if !heartbeatColumnsValid(row) {
		return nil, RowUnreadable
	}
	if !utf8.ValidString(row.AuthorizationID) || !utf8.ValidString(row.WorkspaceID) ||
		!utf8.ValidString(row.KeyHash) || !utf8.ValidString(row.ModelID) || !utf8.ValidString(row.Provider) {
		return nil, RowUnreadable
	}
	if walkRowJSON(row.Payload.StringVal) != rowJSONOK {
		return nil, RowUnreadable
	}
	tree, err := pyjson.Decode([]byte(row.Payload.StringVal))
	if err != nil {
		return nil, RowUnreadable
	}
	obj, ok := tree.(pyjson.Object)
	if !ok {
		return nil, RowUnreadable
	}
	if row.Settled {
		return parseSettledSecondMarkedRow(row, obj, createdUTC)
	}
	return parseOpenSecondMarkedRow(row, obj, createdUTC, forAnswer)
}

func nonSecondMarkedRowUnreadable(row store.SettleRow) bool {
	if !row.Payload.Valid {
		// A row with lease_mark set (e.g. "settle") or lease_id set requires a payload.
		return row.LeaseMark.Valid || row.LeaseID.Valid
	}
	if !utf8.ValidString(row.Payload.StringVal) || walkRowJSON(row.Payload.StringVal) != rowJSONOK {
		return true
	}
	tree, err := pyjson.Decode([]byte(row.Payload.StringVal))
	if err != nil {
		return true
	}
	obj, ok := tree.(pyjson.Object)
	if !ok {
		return true
	}
	var (
		hasLeaseMark, hasEnvelope                 bool
		leaseMarkVal, envelopeVal                 string
		idVal, wsVal, keyVal, resVal              string
		hasID, hasWS, hasKey, hasRes, resIsNonNil bool
	)
	for _, m := range obj {
		switch m.Key {
		case "lease_mark":
			if m.Value != nil {
				s, ok := m.Value.(string)
				if !ok {
					return true
				}
				leaseMarkVal, hasLeaseMark = s, true
			}
		case "fastpath_envelope":
			if s, ok := m.Value.(string); ok && s != "" {
				envelopeVal, hasEnvelope = s, true
			}
		case "id":
			if s, ok := m.Value.(string); ok {
				idVal, hasID = s, true
			}
		case "workspace_id":
			if s, ok := m.Value.(string); ok {
				wsVal, hasWS = s, true
			}
		case "key_hash":
			if s, ok := m.Value.(string); ok {
				keyVal, hasKey = s, true
			}
		case "credit_reservation_id":
			if m.Value != nil {
				resIsNonNil = true
				if s, ok := m.Value.(string); ok {
					resVal, hasRes = s, true
				}
			}
		}
	}
	if row.LeaseID.Valid && (!hasEnvelope || envelopeVal == "") {
		return true
	}
	if !hasID || idVal != row.AuthorizationID || !hasWS || wsVal != row.WorkspaceID || !hasKey || keyVal != row.KeyHash {
		return true
	}
	if row.ReservationID.Valid {
		if !hasRes || resVal != row.ReservationID.StringVal {
			return true
		}
	} else if resIsNonNil {
		return true
	}
	if !row.LeaseMark.Valid {
		return hasLeaseMark
	}
	return !hasLeaseMark || leaseMarkVal != row.LeaseMark.StringVal
}

func parseOpenSecondMarkedRow(row store.SettleRow, obj pyjson.Object, createdUTC time.Time, forAnswer bool) (*Row, RowStatus) {
	if row.ZeroReapAt.Valid || row.FinalizedGenerationID.Valid ||
		row.FinalizationOutcome.Valid || row.FinalizedCostMicrodollars.Valid {
		return nil, RowUnreadable
	}
	var (
		idVal, workspaceVal, keyHashVal, modelVal, providerVal, usageVal, createdVal string
		settlementVal, endpointIDVal, pricingVal, stageDReasonVal                    string
		endOfLifeText, leaseMarkVal, bootKidVal, envelopeVal                         string
		creditResID, invNonce, idempotencyKey, idempotencyFingerprint                string
		requestedModelID, gatewayRequestID                                           string
		hasCreditResID, hasInvNonce, hasKey, hasFingerprint, hasGatewayRequestID     bool
		candidateModels, candidateEndpoints                                          []string
		estimatedVal, appMarkupVal, receiptFeeVal, customMarkupVal, addCostVal       int64
		heartbeatSeqVal, stageDPromptVal, stageDMaxOutputVal                         int64
		settledVal, nativeBatchVal                                                   bool
		requiredSeen                                                                 int
	)
	for _, m := range obj {
		switch m.Key {
		case "id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			idVal = s
			requiredSeen++
		case "workspace_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			workspaceVal = s
			requiredSeen++
		case "key_hash":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			keyHashVal = s
			requiredSeen++
		case "model_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			modelVal = s
			requiredSeen++
		case "provider":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			providerVal = s
			requiredSeen++
		case "usage_type":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			usageVal = s
			requiredSeen++
		case "estimated_microdollars":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			estimatedVal = n
			requiredSeen++
		case "settled":
			b, ok := m.Value.(bool)
			if !ok {
				return nil, RowUnreadable
			}
			settledVal = b
			requiredSeen++
		case "created_at":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			createdVal = s
			requiredSeen++
		case "app_id", "app_owner_user_id", "custom_model_owner_user_id":
			if _, ok := m.Value.(string); !ok {
				return nil, RowUnreadable
			}
			requiredSeen++
		case "app_markup_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			appMarkupVal = n
			requiredSeen++
		case "receipt_fee_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			receiptFeeVal = n
			requiredSeen++
		case "custom_model_markup_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			customMarkupVal = n
			requiredSeen++
		case "additional_cost_reservation_microdollars":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			addCostVal = n
			requiredSeen++
		case "native_batch_eligible":
			b, ok := m.Value.(bool)
			if !ok {
				return nil, RowUnreadable
			}
			nativeBatchVal = b
			requiredSeen++
		case "settlement":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			settlementVal = s
			requiredSeen++
		case "endpoint_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			endpointIDVal = s
			requiredSeen++
		case "candidate_model_ids":
			list, ok := parseNonEmptyStringList(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			candidateModels = list
			requiredSeen++
		case "candidate_endpoint_ids":
			list, ok := parseNonEmptyStringList(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			candidateEndpoints = list
			requiredSeen++
		case "heartbeat_seq":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			heartbeatSeqVal = n
			requiredSeen++
		case "pricing_snapshot":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			pricingVal = s
			requiredSeen++
		case "stage_d_boot_kid":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			bootKidVal = s
			requiredSeen++
		case "stage_d_reason":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			stageDReasonVal = s
			requiredSeen++
		case "stage_d_prompt_tokens":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			stageDPromptVal = n
			requiredSeen++
		case "stage_d_max_output_tokens":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			stageDMaxOutputVal = n
			requiredSeen++
		case "fastpath_envelope":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			envelopeVal = s
			requiredSeen++
		case "fastpath_end_of_life":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			endOfLifeText = s
			requiredSeen++
		case "lease_mark":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			leaseMarkVal = s
			requiredSeen++
		case "credit_reservation_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			creditResID, hasCreditResID = s, true
		case "invocation_nonce":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			invNonce, hasInvNonce = s, true
		case "idempotency_key":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			idempotencyKey, hasKey = s, true
		case "idempotency_fingerprint":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			idempotencyFingerprint, hasFingerprint = s, true
		case "requested_model_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			requestedModelID = s
		case "region":
			if _, ok := m.Value.(string); !ok {
				return nil, RowUnreadable
			}
		case "gateway_request_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			gatewayRequestID, hasGatewayRequestID = s, true
		case "tags":
			if !isNonEmptyStringObject(m.Value) {
				return nil, RowUnreadable
			}
		case "key_reserved_microdollars", "rampart_fee_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok || n != 0 {
				return nil, RowUnreadable
			}
		case "custom_model_revision", "user_provided_model_revision",
			"user_model_prompt_price_microdollars_per_m", "user_model_completion_price_microdollars_per_m":
			if _, ok := parseStrictInt64(m.Value); !ok {
				return nil, RowUnreadable
			}
		case "user_model_owner_user_id", "expires_at":
			if _, ok := m.Value.(string); !ok {
				return nil, RowUnreadable
			}
		default:
			return nil, RowUnreadable
		}
	}

	const expectedRequired = 30
	if requiredSeen != expectedRequired {
		return nil, RowUnreadable
	}
	canonical, err := pyjson.Canonical(obj)
	if err != nil || string(canonical) != row.Payload.StringVal {
		return nil, RowUnreadable
	}
	if idVal != row.AuthorizationID || workspaceVal != row.WorkspaceID || keyHashVal != row.KeyHash ||
		modelVal != row.ModelID || providerVal != row.Provider || usageVal != usageCredits ||
		estimatedVal != row.EstimatedMicrodollars || settledVal ||
		createdVal != pyjson.ISOFormat(createdUTC) ||
		leaseMarkVal != row.LeaseMark.StringVal || !marks.HasHeartbeats(leaseMarkVal) {
		return nil, RowUnreadable
	}
	if !matchNullString(row.ReservationID, creditResID, hasCreditResID) ||
		!matchNullString(row.IdempotencyFingerprint, idempotencyFingerprint, hasFingerprint) ||
		!matchNullString(row.InvocationNonce, invNonce, hasInvNonce) ||
		!matchNullString(row.GatewayRequestID, gatewayRequestID, hasGatewayRequestID) ||
		!row.PricingSnapshot.Valid || pricingVal != row.PricingSnapshot.StringVal ||
		!row.StageDBootKid.Valid || bootKidVal != row.StageDBootKid.StringVal {
		return nil, RowUnreadable
	}
	if settlementVal != "local" || nativeBatchVal ||
		appMarkupVal != 0 || receiptFeeVal != 0 || customMarkupVal != 0 || addCostVal != 0 ||
		heartbeatSeqVal != 0 || stageDReasonVal != gwauth.StageDOK ||
		stageDPromptVal < 0 || stageDMaxOutputVal <= 0 ||
		bootKidVal == "" || envelopeVal == "" {
		return nil, RowUnreadable
	}
	eol, ok := parseEndOfLife(endOfLifeText)
	if !ok {
		return nil, RowUnreadable
	}
	if hasGatewayRequestID && !gatewayRequestIDForm.MatchString(gatewayRequestID) {
		return nil, RowUnreadable
	}
	if strings.ToLower(strings.TrimFunc(requestedModelID, isPySpace)) == partnerLibertyModelID ||
		strings.HasPrefix(strings.TrimFunc(idempotencyKey, isPySpace), partnerLibertyIdempotencyPref) ||
		strings.HasPrefix(idempotencyKey, nativeBatchIdempotencyPref) {
		return nil, RowUnreadable
	}
	if !hasKey || !admittedKey(idempotencyKey) || !hasFingerprint || !fingerprintForm.MatchString(idempotencyFingerprint) {
		return nil, RowUnreadable
	}
	if !candidatesValid(row.ModelID, row.Provider, endpointIDVal, pricingVal, candidateEndpoints, candidateModels) {
		return nil, RowUnreadable
	}
	doc, err := parsePricingDocument(pricingVal, forAnswer)
	if err != nil {
		return nil, RowUnreadable
	}
	promptLimit := stageDPromptVal
	outputLimit := stageDMaxOutputVal
	var admission string
	if forAnswer {
		scope := gwauth.ScopeOf(row.WorkspaceID, row.KeyHash, idempotencyKey)
		admission = marks.Admission(
			row.AuthorizationID,
			row.ReservationID.StringVal,
			scope,
			idempotencyFingerprint,
			row.EstimatedMicrodollars,
		)
	}
	out := &Row{
		AuthorizationID:       row.AuthorizationID,
		WorkspaceID:           row.WorkspaceID,
		KeyHash:               row.KeyHash,
		LeaseID:               row.LeaseID.StringVal,
		Admission:             admission,
		ModelID:               row.ModelID,
		Provider:              row.Provider,
		UsageType:             row.UsageType,
		EstimatedMicrodollars: row.EstimatedMicrodollars,
		Settled:               false,
		StageDBootKid:         bootKidVal,
		StageDReason:          stageDReasonVal,
		StageDPromptTokens:    &promptLimit,
		StageDMaxOutputTokens: &outputLimit,
		EndpointID:            endpointIDVal,
		CandidateEndpointIDs:  candidateEndpoints,
		CandidateModelIDs:     candidateModels,
		PricingSnapshot:       doc,
		PricingSnapshotRaw:    pricingVal,
		FastpathEnvelope:      envelopeVal,
		EndOfLife:             eol.UTC(),
		HasEndOfLife:          true,
	}
	out.BillingSnapshotEligible = BillingPricingSnapshotEligible(out)
	if !out.BillingSnapshotEligible {
		return nil, RowUnreadable
	}
	return out, RowOK
}

// parseSettledSecondMarkedRow validates a settled second-marked row against
// _hold_marked_row's settled invariants (_not_as_written, _ended_as_written,
// and not_admitted_so). A settled row is never cached, and Python still checks
// boot auth, typed store, started_at_ms, and counts_fit before refusing
// already_terminal.
func parseSettledSecondMarkedRow(row store.SettleRow, obj pyjson.Object, createdUTC time.Time) (*Row, RowStatus) {
	if !row.FinalizationOutcome.Valid || !row.FinalizedCostMicrodollars.Valid || row.FinalizedCostMicrodollars.Int64 < 0 {
		return nil, RowUnreadable
	}
	reapedAtNothing := row.ZeroReapAt.Valid
	beaten := int64(0)
	if row.HeartbeatSeq.Valid {
		beaten = row.HeartbeatSeq.Int64
	}
	var (
		idVal, workspaceVal, keyHashVal, modelVal, providerVal, usageVal, createdVal string
		settlementVal, endpointIDVal, pricingVal, stageDReasonVal                    string
		endOfLifeText, leaseMarkVal, bootKidVal, envelopeVal                         string
		creditResID, invNonce, idempotencyKey, idempotencyFingerprint                string
		requestedModelID, gatewayRequestID, regionVal                                string
		finOutcomeVal, finGenIDVal, finUsageVal, finRegionVal                        string
		finModelVal, finProviderVal                                                  string
		hbStartedAtVal, hbAtVal, hbHashVal, hbEndpointVal, hbUsageVal                string
		hasCreditResID, hasInvNonce, hasFingerprint, hasGatewayRequestID             bool
		hasRegion, hasFinGenID, hasFinRegion                                         bool
		hasHBStartedAt, hasHBAt, hasHBHash, hasHBEndpoint, hasHBUsage                bool
		finCostVal, finInVal, finOutVal, finReasonVal, finCachedVal                  int64
		candidateModels, candidateEndpoints                                          []string
		estimatedVal, appMarkupVal, receiptFeeVal, customMarkupVal, addCostVal       int64
		heartbeatSeqVal, stageDPromptVal, stageDMaxOutputVal                         int64
		settledVal, nativeBatchVal                                                   bool
		requiredSeen, finalizedRequiredSeen                                          int
	)
	for _, m := range obj {
		switch m.Key {
		case "id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			idVal = s
			requiredSeen++
		case "workspace_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			workspaceVal = s
			requiredSeen++
		case "key_hash":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			keyHashVal = s
			requiredSeen++
		case "model_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			modelVal = s
			requiredSeen++
		case "provider":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			providerVal = s
			requiredSeen++
		case "usage_type":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			usageVal = s
			requiredSeen++
		case "estimated_microdollars":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			estimatedVal = n
			requiredSeen++
		case "settled":
			b, ok := m.Value.(bool)
			if !ok {
				return nil, RowUnreadable
			}
			settledVal = b
			requiredSeen++
		case "created_at":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			createdVal = s
			requiredSeen++
		case "app_id", "app_owner_user_id", "custom_model_owner_user_id":
			if _, ok := m.Value.(string); !ok {
				return nil, RowUnreadable
			}
			requiredSeen++
		case "app_markup_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			appMarkupVal = n
			requiredSeen++
		case "receipt_fee_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			receiptFeeVal = n
			requiredSeen++
		case "custom_model_markup_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			customMarkupVal = n
			requiredSeen++
		case "additional_cost_reservation_microdollars":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			addCostVal = n
			requiredSeen++
		case "native_batch_eligible":
			b, ok := m.Value.(bool)
			if !ok {
				return nil, RowUnreadable
			}
			nativeBatchVal = b
			requiredSeen++
		case "settlement":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			settlementVal = s
			requiredSeen++
		case "endpoint_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			endpointIDVal = s
			requiredSeen++
		case "candidate_model_ids":
			list, ok := parseNonEmptyStringList(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			candidateModels = list
			requiredSeen++
		case "candidate_endpoint_ids":
			list, ok := parseNonEmptyStringList(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			candidateEndpoints = list
			requiredSeen++
		case "heartbeat_seq":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			heartbeatSeqVal = n
			requiredSeen++
		case "pricing_snapshot":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			pricingVal = s
			requiredSeen++
		case "stage_d_boot_kid":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			bootKidVal = s
			requiredSeen++
		case "stage_d_reason":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			stageDReasonVal = s
			requiredSeen++
		case "stage_d_prompt_tokens":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			stageDPromptVal = n
			requiredSeen++
		case "stage_d_max_output_tokens":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			stageDMaxOutputVal = n
			requiredSeen++
		case "fastpath_envelope":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			envelopeVal = s
			requiredSeen++
		case "fastpath_end_of_life":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			endOfLifeText = s
			requiredSeen++
		case "lease_mark":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			leaseMarkVal = s
			requiredSeen++
		case "finalization_outcome":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			finOutcomeVal = s
			finalizedRequiredSeen++
		case "finalized_cost_microdollars":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			finCostVal = n
			finalizedRequiredSeen++
		case "finalized_usage_type":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			finUsageVal = s
			finalizedRequiredSeen++
		case "finalized_model_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			finModelVal = s
			finalizedRequiredSeen++
		case "finalized_provider":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			finProviderVal = s
			finalizedRequiredSeen++
		case "finalized_input_tokens":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			finInVal = n
			finalizedRequiredSeen++
		case "finalized_output_tokens":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			finOutVal = n
			finalizedRequiredSeen++
		case "finalized_reasoning_tokens":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			finReasonVal = n
			finalizedRequiredSeen++
		case "finalized_cached_input_tokens":
			n, ok := parseStrictInt64(m.Value)
			if !ok {
				return nil, RowUnreadable
			}
			finCachedVal = n
			finalizedRequiredSeen++
		case "finalized_generation_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			finGenIDVal, hasFinGenID = s, true
		case "finalized_region":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			finRegionVal, hasFinRegion = s, true
		case "started_at":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			hbStartedAtVal, hasHBStartedAt = s, true
		case "heartbeat_at":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			hbAtVal, hasHBAt = s, true
		case "heartbeat_hash":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			hbHashVal, hasHBHash = s, true
		case "selected_endpoint_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			hbEndpointVal, hasHBEndpoint = s, true
		case "delivered_usage":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			hbUsageVal, hasHBUsage = s, true
		case "credit_reservation_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			creditResID, hasCreditResID = s, true
		case "invocation_nonce":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			invNonce, hasInvNonce = s, true
		case "idempotency_key":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			idempotencyKey = s
		case "idempotency_fingerprint":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			idempotencyFingerprint, hasFingerprint = s, true
		case "requested_model_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			requestedModelID = s
		case "region":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			regionVal, hasRegion = s, true
		case "gateway_request_id":
			s, ok := m.Value.(string)
			if !ok {
				return nil, RowUnreadable
			}
			gatewayRequestID, hasGatewayRequestID = s, true
		case "tags":
			if !isNonEmptyStringObject(m.Value) {
				return nil, RowUnreadable
			}
		case "key_reserved_microdollars", "rampart_fee_basis_points":
			n, ok := parseStrictInt64(m.Value)
			if !ok || n != 0 {
				return nil, RowUnreadable
			}
		case "custom_model_revision", "user_provided_model_revision",
			"user_model_prompt_price_microdollars_per_m", "user_model_completion_price_microdollars_per_m":
			if _, ok := parseStrictInt64(m.Value); !ok {
				return nil, RowUnreadable
			}
		case "user_model_owner_user_id", "expires_at":
			if _, ok := m.Value.(string); !ok {
				return nil, RowUnreadable
			}
		default:
			return nil, RowUnreadable
		}
	}

	const expectedRequired = 30
	const expectedFinalizedRequired = 9
	if requiredSeen != expectedRequired || finalizedRequiredSeen != expectedFinalizedRequired {
		return nil, RowUnreadable
	}
	if !settledVal ||
		idVal != row.AuthorizationID || workspaceVal != row.WorkspaceID || keyHashVal != row.KeyHash ||
		modelVal != row.ModelID || providerVal != row.Provider || usageVal != usageCredits ||
		estimatedVal != row.EstimatedMicrodollars ||
		createdVal != pyjson.ISOFormat(createdUTC) ||
		leaseMarkVal != row.LeaseMark.StringVal || !marks.HasHeartbeats(leaseMarkVal) ||
		finOutcomeVal != row.FinalizationOutcome.StringVal ||
		finCostVal != row.FinalizedCostMicrodollars.Int64 {
		return nil, RowUnreadable
	}
	// Compare the settled payload's heartbeat facts against the typed columns by value,
	// matching storage_gcp_request_records._not_as_written.
	if heartbeatSeqVal != beaten {
		return nil, RowUnreadable
	}
	if beaten == 0 {
		if hasHBStartedAt || hasHBAt || hasHBHash || hasHBEndpoint || hasHBUsage {
			return nil, RowUnreadable
		}
	} else {
		if !hasHBStartedAt || !hasHBAt || !hasHBHash || !hasHBEndpoint || !hasHBUsage ||
			hbStartedAtVal != pyjson.ISOFormat(row.StartedAt.Time.UTC()) ||
			hbAtVal != pyjson.ISOFormat(row.HeartbeatAt.Time.UTC()) ||
			hbHashVal != row.HeartbeatHash.StringVal ||
			hbEndpointVal != row.SelectedEndpointID.StringVal ||
			hbUsageVal != row.DeliveredUsage.StringVal {
			return nil, RowUnreadable
		}
	}
	if reapedAtNothing {
		if !matchNullString(row.FinalizedGenerationID, finGenIDVal, hasFinGenID) {
			return nil, RowUnreadable
		}
	} else if row.FinalizedGenerationID.Valid {
		return nil, RowUnreadable
	}
	if !matchNullString(row.ReservationID, creditResID, hasCreditResID) ||
		!matchNullString(row.IdempotencyFingerprint, idempotencyFingerprint, hasFingerprint) ||
		!matchNullString(row.InvocationNonce, invNonce, hasInvNonce) ||
		!matchNullString(row.GatewayRequestID, gatewayRequestID, hasGatewayRequestID) ||
		!row.PricingSnapshot.Valid || pricingVal != row.PricingSnapshot.StringVal ||
		!row.StageDBootKid.Valid || bootKidVal != row.StageDBootKid.StringVal {
		return nil, RowUnreadable
	}
	if settlementVal != "local" || nativeBatchVal ||
		appMarkupVal != 0 || receiptFeeVal != 0 || customMarkupVal != 0 || addCostVal != 0 ||
		stageDReasonVal != gwauth.StageDOK ||
		stageDPromptVal < 0 || stageDMaxOutputVal <= 0 ||
		bootKidVal == "" || envelopeVal == "" {
		return nil, RowUnreadable
	}
	eol, ok := parseEndOfLife(endOfLifeText)
	if !ok {
		return nil, RowUnreadable
	}
	if hasGatewayRequestID && !gatewayRequestIDForm.MatchString(gatewayRequestID) {
		return nil, RowUnreadable
	}
	if strings.ToLower(strings.TrimFunc(requestedModelID, isPySpace)) == partnerLibertyModelID ||
		strings.HasPrefix(strings.TrimFunc(idempotencyKey, isPySpace), partnerLibertyIdempotencyPref) ||
		strings.HasPrefix(idempotencyKey, nativeBatchIdempotencyPref) {
		return nil, RowUnreadable
	}
	if !candidatesValid(row.ModelID, row.Provider, endpointIDVal, pricingVal, candidateEndpoints, candidateModels) {
		return nil, RowUnreadable
	}
	// _ended_as_written invariants.
	if finUsageVal != usageCredits || hasFinRegion != hasRegion || finRegionVal != regionVal {
		return nil, RowUnreadable
	}
	if !hasFinGenID {
		if finOutcomeVal != "refunded" || finCostVal != 0 ||
			finModelVal != row.ModelID || finProviderVal != row.Provider ||
			finInVal != 0 || finOutVal != 0 || finReasonVal != 0 || finCachedVal != 0 {
			return nil, RowUnreadable
		}
	} else {
		if finGenIDVal != gwauth.GenerationID(row.AuthorizationID) ||
			!letInAt(candidateEndpoints, candidateModels, finModelVal, finProviderVal) ||
			finInVal < 0 || finOutVal < 0 || finReasonVal < 0 || finCachedVal < 0 {
			return nil, RowUnreadable
		}
		if reapedAtNothing {
			if finOutcomeVal != "refunded" || finCostVal != 0 {
				return nil, RowUnreadable
			}
		} else if finOutcomeVal != "settled" && finOutcomeVal != "reaped_snapshot" {
			return nil, RowUnreadable
		}
	}

	doc, err := ParsePricingDocument(pricingVal)
	if err != nil {
		return nil, RowUnreadable
	}
	promptLimit := stageDPromptVal
	outputLimit := stageDMaxOutputVal
	out := &Row{
		AuthorizationID:       row.AuthorizationID,
		WorkspaceID:           row.WorkspaceID,
		KeyHash:               row.KeyHash,
		LeaseID:               row.LeaseID.StringVal,
		ModelID:               row.ModelID,
		Provider:              row.Provider,
		UsageType:             row.UsageType,
		EstimatedMicrodollars: row.EstimatedMicrodollars,
		Settled:               true,
		StageDBootKid:         bootKidVal,
		StageDReason:          stageDReasonVal,
		StageDPromptTokens:    &promptLimit,
		StageDMaxOutputTokens: &outputLimit,
		EndpointID:            endpointIDVal,
		CandidateEndpointIDs:  candidateEndpoints,
		CandidateModelIDs:     candidateModels,
		PricingSnapshot:       doc,
		PricingSnapshotRaw:    pricingVal,
		FastpathEnvelope:      envelopeVal,
		EndOfLife:             eol.UTC(),
		HasEndOfLife:          true,
	}
	out.BillingSnapshotEligible = BillingPricingSnapshotEligible(out)
	if !out.BillingSnapshotEligible {
		return nil, RowUnreadable
	}
	return out, RowOK
}

func letInAt(endpoints, models []string, model, provider string) bool {
	want := model + "@" + provider + "/prepaid"
	for i := 0; i < len(endpoints) && i < len(models); i++ {
		if endpoints[i] == want && models[i] == model {
			return true
		}
	}
	return false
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
	if walkRowJSON(pricingSnapshot) != rowJSONOK {
		return false
	}
	frozen := gwauth.FrozenEndpoints(pricingSnapshot)
	return len(frozen) > 0 && slices.Equal(frozen, endpoints)
}

func parseStrictInt64(v any) (int64, bool) {
	bi, ok := parseStrictBigInt(v)
	if !ok || !bi.IsInt64() {
		return 0, false
	}
	n := bi.Int64()
	if n == math.MinInt64 {
		// Still valid int64; return as is.
		return n, true
	}
	return n, true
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

func isNonEmptyStringObject(v any) bool {
	obj, ok := v.(pyjson.Object)
	if !ok || len(obj) == 0 {
		return false
	}
	for _, m := range obj {
		if _, ok := m.Value.(string); !ok {
			return false
		}
	}
	return true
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

func isPySpace(r rune) bool {
	return unicode.IsSpace(r) || ('\x1c' <= r && r <= '\x1f')
}

func admittedKey(key string) bool {
	return key != "" && strings.TrimFunc(key, isPySpace) == key && utf8.RuneCountInString(key) <= 256
}
