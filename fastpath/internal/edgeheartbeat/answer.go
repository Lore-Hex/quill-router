package edgeheartbeat

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"math/big"
	"net/http"
	"slices"
	"strconv"
	"unicode"

	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

const (
	basisVersion         int64 = 1
	disabledMessage            = "Stage D heartbeats are disabled"
	badStartedAtMessage        = "started_at_ms is invalid"
	badUsageMessage            = "usage is too large"
	rejectedMessage            = "Gateway heartbeat rejected"
	serviceUnavailType         = "service_unavailable"
	badRequestType             = "bad_request"
	heartbeatRejectedTyp       = "heartbeat_rejected"

	// Security and correlation headers written by Python's HTTP middleware
	// (src/trusted_router/middleware.py) on every JSON response.
	RequestIDHeader         = "X-TrustedRouter-Request-Id"
	RefusalByHeader         = "X-TR-Heartbeat-Refusal-By"
	hstsHeaderValue         = "max-age=63072000; includeSubDomains"
	contentTypeOptionsValue = "nosniff"
	referrerPolicyValue     = "strict-origin-when-cross-origin"
	frameOptionsValue       = "SAMEORIGIN"
	maxRequestIDLen         = 64
)

var latin1Space = [256]bool{
	'\t': true, '\n': true, '\v': true, '\f': true, '\r': true,
	0x1c: true, 0x1d: true, 0x1e: true, 0x1f: true, ' ': true,
	0x85: true, 0xa0: true,
}

// EchoRequestID trims Python Latin-1 whitespace from an X-Request-Id header
// value and reports whether request_id_middleware echoes it in
// X-TrustedRouter-Request-Id instead of minting a UUID.
func EchoRequestID(raw string) (string, bool) {
	start, end := 0, len(raw)
	for start < end && latin1Space[raw[start]] {
		start++
	}
	for end > start && latin1Space[raw[end-1]] {
		end--
	}
	id := raw[start:end]
	if len(id) == 0 || len(id) > maxRequestIDLen {
		return "", false
	}
	for i := 0; i < len(id); i++ {
		b := id[i]
		if b == '-' || b == '_' {
			continue
		}
		r := rune(b)
		if !unicode.IsLetter(r) && !unicode.IsNumber(r) {
			return "", false
		}
	}
	return id, true
}

// WriteHeaders writes the response headers Python's handler and HTTP
// middleware set on a JSON heartbeat reply.
func (r Reply) WriteHeaders(hdr http.Header, requestID string) {
	hdr.Set("Content-Type", "application/json")
	hdr.Set("Content-Length", strconv.Itoa(len(r.Body)))
	hdr.Set("Strict-Transport-Security", hstsHeaderValue)
	hdr.Set("X-Content-Type-Options", contentTypeOptionsValue)
	hdr.Set("Referrer-Policy", referrerPolicyValue)
	hdr.Set("X-Frame-Options", frameOptionsValue)
	if requestID != "" {
		hdr.Set(RequestIDHeader, requestID)
	}
	if r.RetryAfter != "" {
		hdr.Set("Retry-After", r.RetryAfter)
	}
	if r.RefusalBy != "" {
		hdr.Set(RefusalByHeader, r.RefusalBy)
	}
	if r.Connection != "" {
		hdr.Set("Connection", r.Connection)
	}
}

// Reply is the HTTP status, extra headers, and JSON body that the edge writes
// when it answers a heartbeat itself, matching Python's FastAPI handler.
type Reply struct {
	Status     int
	RetryAfter string
	RefusalBy  string
	Connection string
	Body       []byte
}

// Basis builds the canonical JSON reap basis that a hold's first heartbeat
// carries, matching fastpath_heartbeat.basis byte for byte.
func Basis(row *Row, selectedEndpointID string) ([]byte, error) {
	if row == nil {
		return nil, errors.New("edgeheartbeat: nil row")
	}
	var price any
	var snapSHA any
	if row.PricingSnapshot != nil {
		cand, ok := row.PricingSnapshot.ByEndpoint[selectedEndpointID]
		if !ok || cand.Raw == nil {
			return nil, errors.New("edgeheartbeat: pricing candidate raw object missing")
		}
		price = cand.Raw
		sum := sha256.Sum256([]byte(row.PricingSnapshotRaw))
		snapSHA = hex.EncodeToString(sum[:])
	}
	var promptTokens, maxOutputTokens any
	if row.StageDPromptTokens != nil {
		promptTokens = *row.StageDPromptTokens
	}
	if row.StageDMaxOutputTokens != nil {
		maxOutputTokens = *row.StageDMaxOutputTokens
	}
	doc := pyjson.Object{
		{Key: "app_markup_basis_points", Value: row.AppMarkupBasisPoints},
		{Key: "authorization_id", Value: row.AuthorizationID},
		{Key: "boot", Value: base64.StdEncoding.EncodeToString([]byte(row.StageDBootKid))},
		{Key: "endpoint_id", Value: selectedEndpointID},
		{Key: "estimate", Value: row.EstimatedMicrodollars},
		{Key: "key_hash", Value: row.KeyHash},
		{Key: "model_id", Value: row.ModelID},
		{Key: "price", Value: price},
		{Key: "pricing_snapshot_sha256", Value: snapSHA},
		{Key: "provider", Value: row.Provider},
		{Key: "receipt_fee_basis_points", Value: row.ReceiptFeeBasisPoints},
		{Key: "stage_d_max_output_tokens", Value: maxOutputTokens},
		{Key: "stage_d_prompt_tokens", Value: promptTokens},
		{Key: "v", Value: basisVersion},
		{Key: "workspace_id", Value: row.WorkspaceID},
	}
	return pyjson.Canonical(doc)
}

// OwnerHeartbeat builds the front-door heartbeat request for a pre-owner
// accepted heartbeat on a second-marked open stream, matching Python's
// fastpath_heartbeat.forward and fastpath_frontdoor._heartbeat_body.
func OwnerHeartbeat(req *Request, row *Row, verdict Verdict) (frontdoor.HeartbeatOf, error) {
	if req == nil || row == nil || !verdict.Accepted {
		return frontdoor.HeartbeatOf{}, errors.New("edgeheartbeat: heartbeat is not accepted")
	}
	if row.Admission == "" {
		return frontdoor.HeartbeatOf{}, errors.New("edgeheartbeat: row missing admission hash")
	}
	counts, fits := req.CanonicalCounts().Fit()
	if !fits {
		return frontdoor.HeartbeatOf{}, errors.New("edgeheartbeat: counts do not fit int64")
	}
	var basisBytes []byte
	if verdict.Seq == 1 {
		var err error
		basisBytes, err = Basis(row, req.SelectedEndpointID)
		if err != nil {
			return frontdoor.HeartbeatOf{}, err
		}
	}
	return frontdoor.HeartbeatOf{
		Envelope: row.FastpathEnvelope,
		Row: &frontdoor.RowOf{
			Admission: row.Admission,
			Lease:     row.LeaseID,
			EndOfLife: row.EndOfLife,
		},
		GatewaySeq:  verdict.Seq,
		Hash:        slices.Clone(req.Digest[:]),
		Usage:       counts.InputTokens + counts.OutputTokens,
		Running:     verdict.ClampedRunning,
		EchoGranted: verdict.Seq > 1,
		Basis:       basisBytes,
		Counts: &record.Counts{
			InputTokens:              counts.InputTokens,
			OutputTokens:             counts.OutputTokens,
			CacheReadInputTokens:     counts.CacheReadInputTokens,
			CacheCreationInputTokens: counts.CacheCreationInputTokens,
			PriceTierInputTokens:     counts.PriceTierInputTokens,
			ReasoningTokens:          counts.ReasoningTokens,
		},
		Endpoint: req.SelectedEndpointID,
		Tell:     true,
	}, nil
}

// AcceptReply formats the 200 OK JSON answer for an accepted heartbeat in
// Python's exact key order (routes/internal/gateway.py).
func AcceptReply(seq, expiresAtMS, capMicro int64, runningMicro *big.Int) (Reply, error) {
	if runningMicro == nil {
		return Reply{}, errors.New("edgeheartbeat: nil running_micro")
	}
	// Starlette's JSONResponse writes insertion order with ensure_ascii=False.
	body, err := pyjson.Dumps(pyjson.Object{
		{Key: "accepted", Value: true},
		{Key: "seq", Value: seq},
		{Key: "expires_at_ms", Value: expiresAtMS},
		{Key: "cap_micro", Value: capMicro},
		{Key: "running_micro", Value: runningMicro},
	}, pyjson.Options{SortKeys: false, EnsureASCII: false})
	if err != nil {
		return Reply{}, err
	}
	return Reply{Status: http.StatusOK, Body: body}, nil
}

// ErrorReply formats a standard router JSON error answer in Python's exact key
// order (errors.py, error_body), optionally closing the HTTP/1 connection.
func ErrorReply(status int, message, errorType string, closeConn bool) (Reply, error) {
	body, err := pyjson.Dumps(pyjson.Object{
		{Key: "error", Value: pyjson.Object{
			{Key: "code", Value: int64(status)},
			{Key: "message", Value: message},
			{Key: "type", Value: errorType},
			{Key: "source", Value: "router"},
		}},
	}, pyjson.Options{SortKeys: false, EnsureASCII: false})
	if err != nil {
		return Reply{}, err
	}
	conn := ""
	if closeConn {
		conn = "close"
	}
	return Reply{
		Status:     status,
		Connection: conn,
		Body:       body,
	}, nil
}

// RefusalReply formats the status, headers, and JSON error body for a refused
// heartbeat in Python's exact key order (errors.py and routes/internal/gateway.py).
func RefusalReply(status int, reason, refusalBy string) (Reply, error) {
	var (
		errObj     pyjson.Object
		retryAfter string
		byHeader   string
	)
	switch {
	case status == http.StatusServiceUnavailable && reason == ReasonHeartbeatsDisabled:
		retryAfter = "1"
		errObj = pyjson.Object{
			{Key: "code", Value: int64(status)},
			{Key: "message", Value: disabledMessage},
			{Key: "type", Value: serviceUnavailType},
			{Key: "source", Value: "router"},
		}
	case status == http.StatusBadRequest && reason == ReasonBadStartedAt:
		byHeader = refusalBy
		errObj = pyjson.Object{
			{Key: "code", Value: int64(status)},
			{Key: "message", Value: badStartedAtMessage},
			{Key: "type", Value: badRequestType},
			{Key: "source", Value: "router"},
		}
	case status == http.StatusBadRequest && reason == ReasonBadUsage:
		byHeader = refusalBy
		errObj = pyjson.Object{
			{Key: "code", Value: int64(status)},
			{Key: "message", Value: badUsageMessage},
			{Key: "type", Value: badRequestType},
			{Key: "source", Value: "router"},
		}
	default:
		if reason == "" {
			return Reply{}, errors.New("edgeheartbeat: refusal requires a reason")
		}
		byHeader = refusalBy
		errObj = pyjson.Object{
			{Key: "code", Value: int64(status)},
			{Key: "message", Value: rejectedMessage},
			{Key: "type", Value: heartbeatRejectedTyp},
			{Key: "source", Value: "router"},
			{Key: "reason", Value: reason},
		}
	}
	body, err := pyjson.Dumps(pyjson.Object{
		{Key: "error", Value: errObj},
	}, pyjson.Options{SortKeys: false, EnsureASCII: false})
	if err != nil {
		return Reply{}, err
	}
	return Reply{
		Status:     status,
		RetryAfter: retryAfter,
		RefusalBy:  byHeader,
		Body:       body,
	}, nil
}
