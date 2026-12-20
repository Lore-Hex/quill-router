package asyncsettle

import (
	"bytes"
	"crypto/ed25519"
	"crypto/sha1" //nolint:gosec // uuid5 uses SHA-1 by RFC 9562 section 5.5; this is an id, not a trust digest.
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"math"
	"regexp"
	"unicode/utf8"

	"github.com/Lore-Hex/quill-router/fastpath/internal/billingv1"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
)

const (
	ticketPurpose       = "async-settle-ticket"
	ticketTyp           = "tr-async-settle-v1"
	ticketAudience      = "router-settlement"
	maxTicketTTLSeconds = 300
	maxIntentIDLength   = 128
)

var (
	identityPattern       = regexp.MustCompile(`^[A-Za-z0-9_./:@+\-]{1,512}$`)
	nativeIdentityPattern = regexp.MustCompile(`^[A-Za-z0-9_./:@+\-]{1,64}$`)
	noncePattern          = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)
	digestPattern         = regexp.MustCompile(`^[0-9a-f]{64}$`)
	namespaceURL          = [16]byte{
		0x6b, 0xa7, 0xb8, 0x11, 0x9d, 0xad, 0x11, 0xd1,
		0x80, 0xb4, 0x00, 0xc0, 0x4f, 0xd4, 0x30, 0xc8,
	}
)

// Key is one that signs tickets, as the edge policy has it.
type Key struct{ Kid, PublicKey, Issuer, Audience string } // PublicKey is 32 bytes in unpadded base64url

// Rules are the router's own facts that a ticket is held to.
type Rules struct {
	Keys          []Key
	JournalRegion string
	Epoch         int64
	// Decide is whether tickets of the decide route are taken.
	Decide bool
}

// Reason names the check that caused Read to pass a settle on to Python.
// Empty string means Read accepted and priced the settle.
type Reason string

const (
	ReasonNone          Reason = ""
	ReasonBody          Reason = "body"
	ReasonTicketForm    Reason = "ticket_form"
	ReasonTicketSig     Reason = "ticket_signature"
	ReasonTicketClaims  Reason = "ticket_claims"
	ReasonAudience      Reason = "ticket_audience"
	ReasonRefund        Reason = "refund"
	ReasonTicketBinding Reason = "ticket_binding"
	ReasonSnapshotHash  Reason = "snapshot_hash"
	ReasonExcluded      Reason = "excluded"
	ReasonDecideOff     Reason = "decide_off"
	ReasonPrice         Reason = "price"
	ReasonUsage         Reason = "usage"
	ReasonExpired       Reason = "ticket_expired"
	ReasonEpoch         Reason = "ticket_epoch"
	ReasonJournalRegion Reason = "journal_region"
)

// ticketClaims matches TicketClaims in src/trusted_router/async_settle_ticket.py.
// Fields are in lexical JSON order so routingsnapshot.CanonicalJSON matches Python.
type ticketClaims struct {
	AsyncEligible    bool   `json:"async_eligible"`
	Aud              string `json:"aud"`
	AuthorizationID  string `json:"authorization_id"`
	BillingAuthority string `json:"billing_authority"`
	Epoch            int64  `json:"epoch"`
	Exp              int64  `json:"exp"`
	GenerationID     string `json:"generation_id"`
	Iat              int64  `json:"iat"`
	InvocationNonce  string `json:"invocation_nonce"`
	Iss              string `json:"iss"`
	JournalRegion    string `json:"journal_region"`
	KeyID            string `json:"key_id"`
	ReservationID    string `json:"reservation_id"`
	RouteType        string `json:"route_type"`
	SettleOrigin     string `json:"settle_origin"`
	SnapshotHash     string `json:"snapshot_hash"`
	SnapshotVersion  int64  `json:"snapshot_version"`
	Streamed         bool   `json:"streamed"`
	WorkspaceID      string `json:"workspace_id"`
}

type outerBody struct {
	snapshot []byte
	ticket   string
	rawUsage []byte
	observed []byte
	terminal []byte
}

// Read checks and prices a settle's body as the router does (parse, verify, price and
// verify_ticket in async_settle_handler.py). A body that it does not take has a reason
// and no Settle.
func Read(body []byte, rules Rules, now int64) (*Settle, Reason) {
	outer, ok := parseOuter(body)
	if !ok {
		return nil, ReasonBody
	}
	snapshot, err := billingv1.ParseSnapshot(outer.snapshot)
	if err != nil {
		return nil, ReasonBody
	}
	terminal, err := billingv1.ParseEnvelope(outer.terminal)
	if err != nil {
		return nil, ReasonBody
	}
	// Python's TerminalEnvelope refuses a streamed decide in parse_envelope,
	// before ticket checks run; billingv1.ParseEnvelope does not check this.
	if terminal.RouteType == "decide" && terminal.Streamed {
		return nil, ReasonBody
	}
	rawUsage, err := billingv1.ParseRawUsage(outer.rawUsage)
	if err != nil {
		return nil, ReasonBody
	}
	observed, err := billingv1.ParseEligibility(outer.observed)
	if err != nil {
		return nil, ReasonBody
	}

	trusted := make([]routingsnapshot.TrustedKey, len(rules.Keys))
	for i, k := range rules.Keys {
		pub, decErr := routingsnapshot.DecodeBase64URL(k.PublicKey)
		if decErr != nil || len(pub) != ed25519.PublicKeySize {
			pub = nil
		}
		trusted[i] = routingsnapshot.TrustedKey{
			Kid:       k.Kid,
			Purpose:   ticketPurpose,
			PublicKey: pub,
			Iss:       k.Issuer,
			Aud:       k.Audience,
		}
	}
	payload, key, err := routingsnapshot.VerifyDetachedJWS(outer.ticket, trusted, ticketTyp, ticketPurpose)
	if err != nil {
		var refusal *routingsnapshot.VerifyError
		if errors.As(err, &refusal) &&
			(refusal.Reason == "key" || refusal.Reason == "purpose" || refusal.Reason == "signature") {
			return nil, ReasonTicketSig
		}
		return nil, ReasonTicketForm
	}

	var claims ticketClaims
	if err := routingsnapshot.DecodeExact(payload, &claims); err != nil || !validTicketClaims(claims) {
		return nil, ReasonTicketClaims
	}
	if !bytes.Equal(payload, routingsnapshot.CanonicalJSON(claims)) || claims.Iss != key.Iss {
		return nil, ReasonTicketClaims
	}
	if claims.Aud != key.Aud || claims.Aud != ticketAudience {
		return nil, ReasonAudience
	}
	if claims.Iat > now || claims.Exp <= claims.Iat || claims.Exp-claims.Iat > maxTicketTTLSeconds ||
		claims.Epoch < 1 || claims.GenerationID != generationIDForAuthorization(claims.AuthorizationID) {
		return nil, ReasonTicketClaims
	}

	// Matches verify(value, runtime, "settle", now): check terminal_kind before
	// field bindings, and refuse refunds because the edge settles only.
	if terminal.TerminalKind != "settle" {
		return nil, ReasonRefund
	}
	if !matchesBindings(claims, terminal, observed) {
		return nil, ReasonTicketBinding
	}

	snapshotHash, err := billingv1.CanonicalHash(snapshot)
	if err != nil || snapshotHash != claims.SnapshotHash {
		return nil, ReasonSnapshotHash
	}

	if err := billingv1.RequireEligible(observed); err != nil {
		return nil, ReasonExcluded
	}
	if claims.RouteType == "decide" && !rules.Decide {
		return nil, ReasonDecideOff
	}

	result, err := billingv1.Evaluate(snapshot, terminal.SelectedEndpoint, rawUsage, observed)
	if err != nil {
		return nil, classifyEvaluateError(err, snapshot, terminal.SelectedEndpoint, rawUsage)
	}
	if result.ChargeMicro != terminal.ChargeMicro {
		return nil, ReasonPrice
	}
	if result.Usage != terminal.Usage {
		return nil, ReasonUsage
	}

	candidate, found := selectedCandidate(snapshot, terminal.SelectedEndpoint)
	if !found || len(candidate.EndpointID) > maxIntentIDLength || len(candidate.ModelID) > maxIntentIDLength {
		return nil, ReasonBody
	}

	if now >= claims.Exp {
		return nil, ReasonExpired
	}
	if claims.Epoch != rules.Epoch {
		return nil, ReasonEpoch
	}
	if claims.JournalRegion != rules.JournalRegion {
		return nil, ReasonJournalRegion
	}

	payloadHash, err := billingv1.CanonicalHash(terminal)
	if err != nil {
		return nil, ReasonBody
	}

	return &Settle{
		AuthorizationID: claims.AuthorizationID,
		GenerationID:    claims.GenerationID,
		WorkspaceID:     claims.WorkspaceID,
		KeyHash:         claims.KeyID,
		ReservationID:   claims.ReservationID,
		InvocationNonce: claims.InvocationNonce,
		Endpoint:        candidate.EndpointID,
		Model:           candidate.ModelID,
		Provider:        candidate.Provider,
		RouteType:       claims.RouteType,
		Streamed:        claims.Streamed,
		Usage:           result.Usage,
		Charge:          result.ChargeMicro,
		PayloadHash:     payloadHash,
		Expires:         claims.Exp,
	}, ReasonNone
}

// parseOuter splits the request body into its five required top-level members
// in one pass, refusing invalid UTF-8, lone surrogate escapes, duplicate outer
// keys, missing or extra keys, trailing tokens and a non-string
// settlement_ticket. encoding/json already refuses a leading UTF-8 BOM, raw
// NUL bytes and non-JSON whitespace. Each inner JSON object is parsed once by
// billingv1, which refuses nesting past depth 64 (and encoding/json refuses
// depth past 10000); Python's json.loads accepts deeper nesting up to its
// recursion limit, but no valid settle body exceeds depth 7 and no gateway
// sends one.
func parseOuter(body []byte) (outerBody, bool) {
	if len(body) == 0 || !utf8.Valid(body) {
		return outerBody{}, false
	}
	if hasLoneSurrogate(body) {
		return outerBody{}, false
	}

	const (
		bitSnapshot uint8 = 1 << iota
		bitTicket
		bitRawUsage
		bitObserved
		bitTerminal
		allOuter = bitSnapshot | bitTicket | bitRawUsage | bitObserved | bitTerminal
	)

	d := json.NewDecoder(bytes.NewReader(body))
	tok, err := d.Token()
	if err != nil || tok != json.Delim('{') {
		return outerBody{}, false
	}
	var (
		out       outerBody
		rawTicket []byte
		seen      uint8
	)
	for d.More() {
		keyTok, err := d.Token()
		if err != nil {
			return outerBody{}, false
		}
		key, ok := keyTok.(string)
		if !ok {
			return outerBody{}, false
		}
		var raw json.RawMessage
		switch key {
		case "billing_snapshot":
			if seen&bitSnapshot != 0 || d.Decode(&raw) != nil {
				return outerBody{}, false
			}
			seen |= bitSnapshot
			out.snapshot = raw
		case "settlement_ticket":
			if seen&bitTicket != 0 || d.Decode(&raw) != nil {
				return outerBody{}, false
			}
			seen |= bitTicket
			rawTicket = raw
		case "raw_usage":
			if seen&bitRawUsage != 0 || d.Decode(&raw) != nil {
				return outerBody{}, false
			}
			seen |= bitRawUsage
			out.rawUsage = raw
		case "observed":
			if seen&bitObserved != 0 || d.Decode(&raw) != nil {
				return outerBody{}, false
			}
			seen |= bitObserved
			out.observed = raw
		case "terminal":
			if seen&bitTerminal != 0 || d.Decode(&raw) != nil {
				return outerBody{}, false
			}
			seen |= bitTerminal
			out.terminal = raw
		default:
			return outerBody{}, false
		}
	}
	endTok, err := d.Token()
	if err != nil || endTok != json.Delim('}') {
		return outerBody{}, false
	}
	if _, err := d.Token(); err != io.EOF {
		return outerBody{}, false
	}
	if seen != allOuter {
		return outerBody{}, false
	}
	trimmed := bytes.TrimSpace(rawTicket)
	if len(trimmed) < 2 || trimmed[0] != '"' {
		return outerBody{}, false
	}
	if err := json.Unmarshal(trimmed, &out.ticket); err != nil {
		return outerBody{}, false
	}
	return out, true
}

func hasLoneSurrogate(raw []byte) bool {
	if bytes.IndexByte(raw, '\\') < 0 {
		return false
	}
	inString := false
	pendingHigh := false
	for i := 0; i < len(raw); i++ {
		c := raw[i]
		if !inString {
			if c == '"' {
				inString = true
			}
			continue
		}
		switch c {
		case '"':
			if pendingHigh {
				return true
			}
			inString = false
		case '\\':
			if i+1 >= len(raw) {
				return true
			}
			if raw[i+1] != 'u' {
				if pendingHigh {
					return true
				}
				i++
				continue
			}
			if i+5 >= len(raw) {
				return true
			}
			code, ok := parseHex4(raw[i+2 : i+6])
			if !ok {
				return true
			}
			i += 5
			switch {
			case code >= 0xd800 && code <= 0xdbff:
				if pendingHigh {
					return true
				}
				pendingHigh = true
			case code >= 0xdc00 && code <= 0xdfff:
				if !pendingHigh {
					return true
				}
				pendingHigh = false
			default:
				if pendingHigh {
					return true
				}
			}
		default:
			if pendingHigh {
				return true
			}
		}
	}
	return pendingHigh
}

func parseHex4(b []byte) (uint16, bool) {
	var v uint16
	for _, c := range b {
		var d uint16
		switch {
		case c >= '0' && c <= '9':
			d = uint16(c - '0')
		case c >= 'a' && c <= 'f':
			d = uint16(c - 'a' + 10)
		case c >= 'A' && c <= 'F':
			d = uint16(c - 'A' + 10)
		default:
			return 0, false
		}
		v = v<<4 | d
	}
	return v, true
}

func validTicketClaims(c ticketClaims) bool {
	if !nativeIdentityPattern.MatchString(c.AuthorizationID) ||
		!identityPattern.MatchString(c.GenerationID) ||
		!nativeIdentityPattern.MatchString(c.WorkspaceID) ||
		!nativeIdentityPattern.MatchString(c.KeyID) ||
		!noncePattern.MatchString(c.InvocationNonce) ||
		c.BillingAuthority != "local" ||
		!identityPattern.MatchString(c.JournalRegion) ||
		c.Epoch < 0 ||
		c.SnapshotVersion != 1 ||
		!digestPattern.MatchString(c.SnapshotHash) ||
		!nativeIdentityPattern.MatchString(c.ReservationID) ||
		c.SettleOrigin != "typed" ||
		!identityPattern.MatchString(c.Iss) ||
		!identityPattern.MatchString(c.Aud) ||
		c.Iat < 0 || c.Exp < 0 {
		return false
	}
	switch c.RouteType {
	case "chat.completions", "responses":
		return true
	case "decide":
		return !c.Streamed
	default:
		return false
	}
}

func matchesBindings(c ticketClaims, t billingv1.TerminalEnvelope, o billingv1.Eligibility) bool {
	return t.AuthorizationID == c.AuthorizationID &&
		t.BillingAuthority == c.BillingAuthority &&
		t.Epoch == c.Epoch &&
		t.GenerationID == c.GenerationID &&
		t.InvocationNonce == c.InvocationNonce &&
		t.JournalRegion == c.JournalRegion &&
		t.KeyID == c.KeyID &&
		t.RouteType == c.RouteType &&
		t.SnapshotHash == c.SnapshotHash &&
		t.SnapshotVersion == c.SnapshotVersion &&
		t.Streamed == c.Streamed &&
		t.WorkspaceID == c.WorkspaceID &&
		o.RouteType == c.RouteType &&
		o.Streamed == c.Streamed
}

func classifyEvaluateError(err error, s billingv1.Snapshot, endpoint string, raw billingv1.RawUsage) Reason {
	var typed *billingv1.Error
	if errors.As(err, &typed) {
		switch typed.Code {
		case "malformed_usage":
			return ReasonUsage
		case "arithmetic_overflow":
			if usageOverflows(s, endpoint, raw) {
				return ReasonUsage
			}
			return ReasonPrice
		}
	}
	return ReasonPrice
}

func usageOverflows(s billingv1.Snapshot, endpoint string, raw billingv1.RawUsage) bool {
	if raw.CacheReadTokens > math.MaxInt64-raw.CacheCreationTokens {
		return true
	}
	cached := raw.CacheReadTokens + raw.CacheCreationTokens
	c, ok := selectedCandidate(s, endpoint)
	return ok && c.PromptConvention == "excludes_cache" && raw.InputTokens > math.MaxInt64-cached
}

func selectedCandidate(s billingv1.Snapshot, endpoint string) (billingv1.Candidate, bool) {
	for _, c := range s.Candidates() {
		if c.EndpointID == endpoint {
			return c, true
		}
	}
	return billingv1.Candidate{}, false
}

// generationIDForAuthorization matches storage_models.generation_id_for_authorization:
// "gen-" + uuid5(NAMESPACE_URL, "trustedrouter:" + authorizationID).hex.
func generationIDForAuthorization(authorizationID string) string {
	h := sha1.New() //nolint:gosec // see import comment.
	h.Write(namespaceURL[:])
	h.Write([]byte("trustedrouter:" + authorizationID))
	var u [16]byte
	copy(u[:], h.Sum(nil))
	u[6] = u[6]&0x0f | 0x50
	u[8] = u[8]&0x3f | 0x80
	return "gen-" + hex.EncodeToString(u[:])
}
