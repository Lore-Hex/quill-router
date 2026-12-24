package frontdoor

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"
	"sync"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// The spike's network (spike plan §2): JSON over HTTP. Each request is a
// POST of one JSON value, and each answer a 200 with one, the request's
// status in it. A node serves its front door's gateway requests under /v1/,
// its owner's part under /owner/, and its front door's relays for peers
// under /peer/.

// maxBody bounds a request's and an answer's body: a settle's full record
// is the largest.
const maxBody = 4 << 20

// DoorHeader carries the shared credential on the internal port.
const DoorHeader = "X-TR-Fastpath-Door"

var doorCredentialMessage = []byte("tr-fastpath-front-door-v1")

// DoorCredential derives the internal port's shared credential as lowercase hex
// of HMAC-SHA256 with token as the key and "tr-fastpath-front-door-v1" as the
// message. An empty token gives no credential.
func DoorCredential(token string) string {
	if token == "" {
		return ""
	}
	mac := hmac.New(sha256.New, []byte(token))
	mac.Write(doorCredentialMessage)
	return hex.EncodeToString(mac.Sum(nil))
}

// DoorAuthMode controls how the internal port checks DoorHeader.
type DoorAuthMode string

const (
	DoorAuthOff     DoorAuthMode = "off"
	DoorAuthCount   DoorAuthMode = "count"
	DoorAuthRequire DoorAuthMode = "require"
)

// DoorAuthCounts holds one route path's unauthenticated request counts for a
// period, split between absent (missing, empty, or repeated header) and wrong.
type DoorAuthCounts struct {
	Absent int64 `json:"absent"`
	Wrong  int64 `json:"wrong"`
}

// doorAuthPaths are the fixed authenticated route paths of Handler. Any other
// path is counted under "other" so a caller cannot grow the log line.
var doorAuthPaths = map[string]bool{
	"/v1/authorize":    true,
	"/v1/heartbeat":    true,
	"/v1/settle":       true,
	"/v1/refund":       true,
	"/v1/disposition":  true,
	"/peer/heartbeat":  true,
	"/peer/terminal":   true,
	"/owner/authorize": true,
	"/owner/heartbeat": true,
	"/owner/terminal":  true,
	"/owner/decided":   true,
}

func doorAuthPath(path string) string {
	if doorAuthPaths[path] {
		return path
	}
	return "other"
}

// DoorAuth checks DoorHeader in front of Handler's routes (except
// GET /owner/ping) and tallies unauthenticated requests per period.
type DoorAuth struct {
	mode     DoorAuthMode
	expected []byte

	mu     sync.Mutex
	counts map[string]DoorAuthCounts
}

// NewDoorAuth constructs a DoorAuth for mode and credential. Off (or empty)
// needs no credential; count and require refuse an empty credential.
func NewDoorAuth(mode DoorAuthMode, credential string) (*DoorAuth, error) {
	switch mode {
	case "", DoorAuthOff:
		return &DoorAuth{mode: DoorAuthOff}, nil
	case DoorAuthCount, DoorAuthRequire:
		if credential == "" {
			return nil, errors.New("frontdoor: door auth count or require needs a credential")
		}
		return &DoorAuth{mode: mode, expected: []byte(credential)}, nil
	default:
		return nil, fmt.Errorf("frontdoor: door auth mode must be off, count, or require, not %q", mode)
	}
}

// Mode returns the configured auth mode, defaulting to DoorAuthOff.
func (a *DoorAuth) Mode() DoorAuthMode {
	if a == nil || a.mode == "" {
		return DoorAuthOff
	}
	return a.mode
}

// TakeTally returns the unauthenticated counts recorded since the last call
// and resets them for the next period.
func (a *DoorAuth) TakeTally() map[string]DoorAuthCounts {
	if a == nil {
		return nil
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	out := a.counts
	a.counts = nil
	return out
}

func (a *DoorAuth) record(path string, wrong bool) {
	key := doorAuthPath(path)
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.counts == nil {
		a.counts = map[string]DoorAuthCounts{}
	}
	c := a.counts[key]
	if wrong {
		c.Wrong++
	} else {
		c.Absent++
	}
	a.counts[key] = c
}

// check verifies DoorHeader in constant time. More than one header value, or
// an empty one, counts as no credential (absent).
func (a *DoorAuth) check(h http.Header) (ok, wrong bool) {
	vals := h.Values(DoorHeader)
	if len(vals) != 1 || vals[0] == "" {
		return false, false
	}
	if len(a.expected) > 0 && subtle.ConstantTimeCompare([]byte(vals[0]), a.expected) == 1 {
		return true, false
	}
	return false, true
}

// Wrap puts the credential check in front of next for every route except
// GET /owner/ping. In off mode next is returned unchanged.
func (a *DoorAuth) Wrap(next http.Handler) http.Handler {
	if a == nil || a.mode == DoorAuthOff || a.mode == "" {
		return next
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && r.URL.Path == "/owner/ping" && r.URL.EscapedPath() == "/owner/ping" {
			next.ServeHTTP(w, r)
			return
		}
		if ok, wrong := a.check(r.Header); !ok {
			a.record(r.URL.Path, wrong)
			if a.mode == DoorAuthRequire {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusUnauthorized)
				_, _ = w.Write([]byte("{}"))
				return
			}
		}
		next.ServeHTTP(w, r)
	})
}

// DoorAuthLine formats one period's unauthenticated request counts, or returns
// "" when there is nothing to report.
func DoorAuthLine(mode DoorAuthMode, counts map[string]DoorAuthCounts) string {
	if len(counts) == 0 {
		return ""
	}
	var b bytes.Buffer
	enc := json.NewEncoder(&b)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(counts)
	return fmt.Sprintf("fastpath.door_unauthenticated mode=%s counts=%s", mode, strings.TrimSuffix(b.String(), "\n"))
}

// HandlerWithAuth serves Handler behind auth.
func HandlerWithAuth(fd *FrontDoor, local *Local, auth *DoorAuth) http.Handler {
	return auth.Wrap(Handler(fd, local))
}

// Handler serves a node: its front door's requests and relays, if it has a
// front door, and its owner's part, if it has an owner. POST /owner/terminal
// and /owner/decided clear Digest unless fd is non-nil with Config.AnswerDigest
// on, so one switch covers both node-to-node and front-door-to-client answers.
func Handler(fd *FrontDoor, local *Local) http.Handler {
	mux := http.NewServeMux()
	if fd != nil {
		mux.HandleFunc("POST /v1/authorize", serve(func(ctx context.Context, a AuthorizeOf) (Authorized, error) {
			return fd.Authorize(ctx, a), nil
		}))
		mux.HandleFunc("POST /v1/heartbeat", serve(func(ctx context.Context, hb HeartbeatOf) (HeartbeatAnswer, error) {
			return fd.Heartbeat(ctx, hb), nil
		}))
		mux.HandleFunc("POST /v1/settle", serve(func(ctx context.Context, s SettleOf) (TerminalAnswer, error) {
			return fd.Settle(ctx, s), nil
		}))
		mux.HandleFunc("POST /v1/refund", serve(func(ctx context.Context, r RefundOf) (TerminalAnswer, error) {
			return fd.Refund(ctx, r), nil
		}))
		mux.HandleFunc("POST /v1/disposition", serve(func(ctx context.Context, d DispositionOf) (DispositionAnswer, error) {
			return fd.Disposition(ctx, d), nil
		}))
		mux.HandleFunc("POST /peer/heartbeat", serve(func(ctx context.Context, r relayHeartbeat) (HeartbeatAnswer, error) {
			return fd.RelayHeartbeat(ctx, r.Owner, r.Request)
		}))
		mux.HandleFunc("POST /peer/terminal", serve(func(ctx context.Context, r relayTerminal) (OwnerTerminalAnswer, error) {
			return fd.RelayTerminal(ctx, r.Owner, r.Request)
		}))
	}
	if local != nil {
		mux.HandleFunc("POST /owner/authorize", serve(func(_ context.Context, req OwnerAuthorize) (OwnerAdmitted, error) {
			return local.Authorize(req), nil
		}))
		mux.HandleFunc("POST /owner/heartbeat", serve(func(ctx context.Context, req OwnerHeartbeat) (HeartbeatAnswer, error) {
			return local.Heartbeat(ctx, req), nil
		}))
		told := func(ans OwnerTerminalAnswer) (OwnerTerminalAnswer, error) {
			if fd == nil || !fd.cfg.AnswerDigest {
				ans.Digest = nil
			}
			return ans, nil
		}
		mux.HandleFunc("POST /owner/terminal", serve(func(ctx context.Context, req OwnerTerminal) (OwnerTerminalAnswer, error) {
			return told(local.Terminal(ctx, req))
		}))
		mux.HandleFunc("POST /owner/decided", serve(func(ctx context.Context, req OwnerDecided) (OwnerTerminalAnswer, error) {
			return told(local.Decided(ctx, req))
		}))
		mux.HandleFunc("GET /owner/ping", func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusNoContent)
		})
	}
	return mux
}

// relayHeartbeat and relayTerminal are a peer's relay requests: the owner
// to send the request to, and the request.
type relayHeartbeat struct {
	Owner   string
	Request OwnerHeartbeat
}

type relayTerminal struct {
	Owner   string
	Request OwnerTerminal
}

const (
	outcomeSettled        = "settled"
	outcomeReapedSnapshot = "reaped_snapshot"
)

var (
	heartbeatOfKnownKeys    = []string{"Envelope", "Row", "GatewaySeq", "Hash", "Usage", "Running", "Echoed", "EchoGranted", "Basis", "Counts", "Endpoint", "Tell", "Check"}
	ownerHeartbeatKnownKeys = []string{"Lease", "Auth", "GatewaySeq", "Hash", "Usage", "Running", "Echoed", "EchoGranted", "Basis", "Counts", "Endpoint", "Tell", "Check"}
	heartbeatNoNullKeys     = []string{"Echoed", "EchoGranted", "Counts", "Endpoint", "Tell", "Check"}
	relayHeartbeatKeys      = []string{"Owner", "Request"}
	ownerTerminalKnownKeys  = []string{"Lease", "Auth", "Kind", "Charge", "Digest", "Origin", "PublishBegan", "PublishAcked", "Endpoint"}
	ownerTerminalNoNullKeys = []string{"Lease", "Auth", "Kind", "Charge", "Origin", "PublishBegan", "PublishAcked", "Endpoint"}
	ownerTerminalAnswerKeys = []string{"Status", "Kind", "Charge", "SnapshotSeq", "Snapshot", "Digest"}
	terminalAnswerKeys      = []string{"Status", "Kind", "Charge", "Outcome", "Cost", "CostKnown", "SnapshotSeq", "Snapshot", "Digest"}
	dispositionAnswerKeys   = []string{"Status", "Outcome", "Cost", "CostKnown", "SnapshotSeq", "Snapshot", "Digest"}
)

// decodeStrictStruct decodes one valid UTF-8 JSON object into dst, rejecting
// duplicate keys, wrong-case aliases (including Unicode EqualFold matches) of
// knownKeys, JSON null on noNullKeys, and unknown fields. It returns the raw
// field map so callers retain exact field presence and raw tokens.
func decodeStrictStruct[T any](data []byte, dst *T, knownKeys, noNullKeys []string) (map[string]json.RawMessage, error) {
	fields, err := record.DecodeStrictObject(data)
	if err != nil {
		return nil, err
	}
	for k, raw := range fields {
		for _, want := range knownKeys {
			if k == want {
				if slices.Contains(noNullKeys, k) && bytes.Equal(bytes.Trim(raw, " \t\r\n"), []byte("null")) {
					return nil, fmt.Errorf("frontdoor: JSON field %q cannot be null", k)
				}
				break
			}
			if strings.EqualFold(k, want) {
				return nil, fmt.Errorf("frontdoor: JSON field %q has wrong case", k)
			}
		}
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(dst); err != nil {
		return nil, fmt.Errorf("frontdoor: %w", err)
	}
	return fields, nil
}

// checkHeartbeatFields requires a heartbeat's numbers to be there, as plain
// non-negative integers: one left out or null would be a running charge of 0.
// It requires
// Counts and Endpoint to appear together and checks the raw Endpoint string
// token via record.DecodeStrictEndpoint. Counts itself is validated by
// (*record.Counts).UnmarshalJSON during struct decode, because null Counts is
// already rejected by heartbeatNoNullKeys.
func checkHeartbeatFields(fields map[string]json.RawMessage) error {
	for _, k := range []string{"GatewaySeq", "Usage", "Running"} {
		if _, err := record.ParseStrictUint63(fields[k]); err != nil {
			return fmt.Errorf("frontdoor: JSON field %q: %w", k, err)
		}
	}
	_, hasCounts := fields["Counts"]
	rawEndpoint, hasEndpoint := fields["Endpoint"]
	if hasCounts != hasEndpoint {
		return errors.New("frontdoor: counts and endpoint must be paired")
	}
	if hasEndpoint {
		if _, err := record.DecodeStrictEndpoint(rawEndpoint); err != nil {
			return err
		}
	}
	return nil
}

func checkStrictUint63Fields(fields map[string]json.RawMessage, keys ...string) error {
	for _, k := range keys {
		if raw, ok := fields[k]; ok {
			if _, err := record.ParseStrictUint63(raw); err != nil {
				return fmt.Errorf("frontdoor: JSON field %q: %w", k, err)
			}
		}
	}
	return nil
}

func checkDigestField(fields map[string]json.RawMessage, digest []byte) error {
	raw, ok := fields["Digest"]
	if !ok {
		return nil
	}
	s, err := record.DecodeStrictString(raw)
	if err != nil || len(digest) != record.DigestSize || base64.StdEncoding.EncodeToString(digest) != s {
		return errors.New("frontdoor: digest must be 32 bytes in standard padded base64")
	}
	return nil
}

// UnmarshalJSON decodes HeartbeatOf strictly while allowing Basis and Hash to
// be JSON null on subsequent heartbeats.
func (h *HeartbeatOf) UnmarshalJSON(data []byte) error {
	type wireHeartbeatOf HeartbeatOf
	var w wireHeartbeatOf
	fields, err := decodeStrictStruct(data, &w, heartbeatOfKnownKeys, heartbeatNoNullKeys)
	if err != nil {
		return err
	}
	if err := checkHeartbeatFields(fields); err != nil {
		return err
	}
	*h = HeartbeatOf(w)
	return nil
}

// UnmarshalJSON decodes OwnerHeartbeat strictly while allowing Basis and Hash
// to be JSON null on subsequent heartbeats.
func (h *OwnerHeartbeat) UnmarshalJSON(data []byte) error {
	type wireOwnerHeartbeat OwnerHeartbeat
	var w wireOwnerHeartbeat
	fields, err := decodeStrictStruct(data, &w, ownerHeartbeatKnownKeys, heartbeatNoNullKeys)
	if err != nil {
		return err
	}
	if err := checkHeartbeatFields(fields); err != nil {
		return err
	}
	*h = OwnerHeartbeat(w)
	return nil
}

// UnmarshalJSON decodes relayHeartbeat strictly, rejecting duplicate,
// case-aliased or null Owner and Request fields before delegating Request to
// OwnerHeartbeat.UnmarshalJSON.
func (r *relayHeartbeat) UnmarshalJSON(data []byte) error {
	type wireRelayHeartbeat relayHeartbeat
	var w wireRelayHeartbeat
	fields, err := decodeStrictStruct(data, &w, relayHeartbeatKeys, relayHeartbeatKeys)
	if err != nil {
		return err
	}
	if len(fields) != len(relayHeartbeatKeys) {
		return errors.New("frontdoor: a relayed heartbeat with no owner or no request")
	}
	*r = relayHeartbeat(w)
	return nil
}

// UnmarshalJSON decodes OwnerTerminal strictly while allowing Digest to be
// JSON null (as refunds serialize it). Origin, PublishBegan and PublishAcked
// are accepted only on a settle, with a valid origin when present, paired
// non-zero UTC times when either is present, and PublishAcked not before
// PublishBegan.
func (t *OwnerTerminal) UnmarshalJSON(data []byte) error {
	type wireOwnerTerminal OwnerTerminal
	var w wireOwnerTerminal
	fields, err := decodeStrictStruct(data, &w, ownerTerminalKnownKeys, ownerTerminalNoNullKeys)
	if err != nil {
		return err
	}
	rawOrigin, hasOrigin := fields["Origin"]
	_, hasBegan := fields["PublishBegan"]
	_, hasAcked := fields["PublishAcked"]
	if hasOrigin || hasBegan || hasAcked {
		if w.Kind != record.Settle {
			return errors.New("frontdoor: only a settle carries an origin or publish interval")
		}
		if hasOrigin {
			if _, err := record.DecodeStrictString(rawOrigin); err != nil {
				return err
			}
			if !record.ValidOrigin(w.Origin) {
				return errors.New("frontdoor: invalid settle origin")
			}
		}
		if hasBegan != hasAcked {
			return errors.New("frontdoor: publish interval needs both PublishBegan and PublishAcked")
		}
		if hasBegan {
			if w.PublishBegan.IsZero() || w.PublishAcked.IsZero() {
				return errors.New("frontdoor: publish interval times must be non-zero")
			}
			origin := record.SettleOrigin{Origin: w.Origin, PublishBegan: w.PublishBegan, PublishAcked: w.PublishAcked}
			if err := origin.Validate(); err != nil {
				return fmt.Errorf("frontdoor: %w", err)
			}
		}
	}
	if rawEndpoint, hasEndpoint := fields["Endpoint"]; hasEndpoint {
		if w.Kind != record.Settle {
			return errors.New("frontdoor: only a settle carries an endpoint")
		}
		s, err := record.DecodeStrictString(rawEndpoint)
		if err != nil {
			return err
		}
		if s == "" {
			return errors.New("frontdoor: empty settle endpoint")
		}
	}
	*t = OwnerTerminal(w)
	return nil
}

// UnmarshalJSON decodes OwnerTerminalAnswer strictly, preserving Charge
// presence for won-reap validation.
func (a *OwnerTerminalAnswer) UnmarshalJSON(data []byte) error {
	type wireOwnerTerminalAnswer OwnerTerminalAnswer
	var w wireOwnerTerminalAnswer
	fields, err := decodeStrictStruct(data, &w, ownerTerminalAnswerKeys, ownerTerminalAnswerKeys)
	if err != nil {
		return err
	}
	if err := checkStrictUint63Fields(fields, "SnapshotSeq", "Charge"); err != nil {
		return err
	}
	if err := checkDigestField(fields, w.Digest); err != nil {
		return err
	}
	out := OwnerTerminalAnswer(w)
	_, chargePresent := fields["Charge"]
	if err := validateOwnerTerminalContext(out, chargePresent); err != nil {
		return err
	}
	*a = out
	return nil
}

// UnmarshalJSON decodes TerminalAnswer strictly, preserving Charge and Cost
// presence for reap-snapshot validation.
func (a *TerminalAnswer) UnmarshalJSON(data []byte) error {
	type wireTerminalAnswer TerminalAnswer
	var w wireTerminalAnswer
	fields, err := decodeStrictStruct(data, &w, terminalAnswerKeys, terminalAnswerKeys)
	if err != nil {
		return err
	}
	if err := checkStrictUint63Fields(fields, "SnapshotSeq", "Charge", "Cost"); err != nil {
		return err
	}
	if err := checkDigestField(fields, w.Digest); err != nil {
		return err
	}
	out := TerminalAnswer(w)
	_, chargePresent := fields["Charge"]
	_, costPresent := fields["Cost"]
	if err := validateTerminalContext(out, chargePresent, costPresent); err != nil {
		return err
	}
	*a = out
	return nil
}

// UnmarshalJSON decodes DispositionAnswer strictly. Omitted zero Cost remains
// allowed when CostKnown is true because DispositionAnswer omits zero Cost on
// the wire.
func (a *DispositionAnswer) UnmarshalJSON(data []byte) error {
	type wireDispositionAnswer DispositionAnswer
	var w wireDispositionAnswer
	fields, err := decodeStrictStruct(data, &w, dispositionAnswerKeys, dispositionAnswerKeys)
	if err != nil {
		return err
	}
	if err := checkStrictUint63Fields(fields, "SnapshotSeq", "Cost"); err != nil {
		return err
	}
	if err := checkDigestField(fields, w.Digest); err != nil {
		return err
	}
	out := DispositionAnswer(w)
	if err := validateDispositionContext(out); err != nil {
		return err
	}
	*a = out
	return nil
}

// Validate reports whether a satisfies the owner answer, reap-snapshot and
// digest rules.
func (a OwnerTerminalAnswer) Validate() error {
	if a.Charge < 0 || (a.SnapshotSeq != nil && *a.SnapshotSeq < 0) {
		return errors.New("frontdoor: negative charge or snapshot sequence")
	}
	if err := validateSnapshotValue(a.Snapshot); err != nil {
		return err
	}
	return validateOwnerTerminalContext(a, true)
}

// Validate reports whether a satisfies the answer and reap-snapshot rules.
// FrontDoor calls it before returning a TerminalAnswer.
func (a TerminalAnswer) Validate() error {
	if a.Charge < 0 || a.Cost < 0 || (a.SnapshotSeq != nil && *a.SnapshotSeq < 0) {
		return errors.New("frontdoor: negative charge, cost or snapshot sequence")
	}
	if err := validateSnapshotValue(a.Snapshot); err != nil {
		return err
	}
	return validateTerminalContext(a, true, true)
}

// Validate reports whether a satisfies the answer and reap-snapshot rules.
// FrontDoor calls it before returning a DispositionAnswer.
func (a DispositionAnswer) Validate() error {
	if a.Cost < 0 || (a.SnapshotSeq != nil && *a.SnapshotSeq < 0) {
		return errors.New("frontdoor: negative cost or snapshot sequence")
	}
	if err := validateSnapshotValue(a.Snapshot); err != nil {
		return err
	}
	return validateDispositionContext(a)
}

// validateSnapshotValue checks fields on an in-process ReapSnapshot that was
// not decoded via UnmarshalJSON. Snapshot.Charge is checked against the outer
// non-negative Charge or Cost in the reap context validators below.
func validateSnapshotValue(s *record.ReapSnapshot) error {
	if s == nil {
		return nil
	}
	if !s.Counts.Valid() || !record.ValidEndpoint(s.Endpoint) {
		return errors.New("frontdoor: invalid reap snapshot")
	}
	return nil
}

func validateDigest(digest []byte, allowed bool) error {
	if digest == nil {
		return nil
	}
	if !allowed {
		return errors.New("frontdoor: answer cannot carry a digest")
	}
	if len(digest) != record.DigestSize {
		return fmt.Errorf("frontdoor: digest is %d bytes, want %d", len(digest), record.DigestSize)
	}
	return nil
}

// validateUncharged refuses an end that charges nothing and tells an amount.
func validateUncharged(kind record.Kind, outcome string, amount int64) error {
	if amount != 0 && (kind == record.Refund || kind == record.Release || outcome == dispositions[record.Refund] ||
		outcome == dispositions[record.Release]) {
		return errors.New("frontdoor: an end that is not charged tells an amount")
	}
	return nil
}

func validateOwnerTerminalContext(a OwnerTerminalAnswer, chargePresent bool) error {
	if a.Status == "" {
		return errors.New("frontdoor: missing answer status")
	}
	if a.Status == Won && !chargePresent {
		return errors.New("frontdoor: won answer requires charge")
	}
	if (a.Kind != "" || a.Charge != 0) && a.Status != Won {
		return errors.New("frontdoor: an answer's status has no such fields")
	}
	if err := validateUncharged(a.Kind, "", a.Charge); err != nil {
		return err
	}
	if err := validateDigest(a.Digest, a.Status == Won && (a.Kind == record.Settle || a.Kind == record.Reap)); err != nil {
		return err
	}
	if a.Kind == record.Reap {
		return validateWonReap(a.Status, a.Charge, a.SnapshotSeq, a.Snapshot)
	}
	if a.SnapshotSeq != nil || a.Snapshot != nil {
		return errors.New("frontdoor: non-reap answer cannot carry snapshot fields")
	}
	return nil
}

func validateTerminalContext(a TerminalAnswer, chargePresent, costPresent bool) error {
	if a.Status == "" {
		return errors.New("frontdoor: missing answer status")
	}
	if (a.Status == Won && !chargePresent) || (a.CostKnown && !costPresent) {
		return errors.New("frontdoor: won answer requires charge, and a known cost its cost")
	}
	if ((a.Kind != "" || a.Charge != 0) && a.Status != Won) ||
		((a.Outcome != "" || a.CostKnown || a.Cost != 0) && a.Status != Settled) {
		return errors.New("frontdoor: an answer's status has no such fields")
	}
	// One of the two is nothing, by the status.
	if err := validateUncharged(a.Kind, a.Outcome, a.Charge+a.Cost); err != nil {
		return err
	}
	if err := validateDigest(a.Digest, (a.Status == Won && (a.Kind == record.Settle || a.Kind == record.Reap)) ||
		(a.Status == Settled && (a.Outcome == outcomeSettled || a.Outcome == outcomeReapedSnapshot))); err != nil {
		return err
	}
	if a.Kind == record.Reap {
		return validateWonReap(a.Status, a.Charge, a.SnapshotSeq, a.Snapshot)
	}
	if a.Outcome == outcomeReapedSnapshot {
		return validateSettledReap(a.Cost, a.CostKnown, a.SnapshotSeq, a.Snapshot)
	}
	if a.SnapshotSeq != nil || a.Snapshot != nil {
		return errors.New("frontdoor: non-reap answer cannot carry snapshot fields")
	}
	return nil
}

func validateDispositionContext(a DispositionAnswer) error {
	if a.Status == "" {
		return errors.New("frontdoor: missing answer status")
	}
	if a.Status == Won {
		return errors.New("frontdoor: disposition status cannot be won")
	}
	if err := validateDigest(a.Digest, a.Status == Settled && (a.Outcome == outcomeSettled || a.Outcome == outcomeReapedSnapshot)); err != nil {
		return err
	}
	if a.Status != Settled {
		if a.Outcome != "" || a.CostKnown || a.Cost != 0 || a.SnapshotSeq != nil || a.Snapshot != nil {
			return errors.New("frontdoor: non-settled disposition cannot carry outcome, cost or snapshot fields")
		}
		return nil
	}
	if err := validateUncharged("", a.Outcome, a.Cost); err != nil {
		return err
	}
	if a.Outcome == outcomeReapedSnapshot {
		return validateSettledReap(a.Cost, a.CostKnown, a.SnapshotSeq, a.Snapshot)
	}
	if a.SnapshotSeq != nil || a.Snapshot != nil {
		return errors.New("frontdoor: non-reap answer cannot carry snapshot fields")
	}
	return nil
}

func validateWonReap(status Status, charge int64, seq *int64, snap *record.ReapSnapshot) error {
	if status != Won {
		return errors.New("frontdoor: reap kind requires won status")
	}
	if seq == nil {
		if snap != nil {
			return errors.New("frontdoor: snapshot requires snapshot sequence")
		}
		return nil
	}
	if *seq == 0 {
		return errors.New("frontdoor: won reap snapshot sequence must be positive")
	}
	if snap != nil && snap.Charge != charge {
		return errors.New("frontdoor: snapshot charge must match won reap charge")
	}
	return nil
}

func validateSettledReap(cost int64, costKnown bool, seq *int64, snap *record.ReapSnapshot) error {
	if !costKnown && cost != 0 {
		return errors.New("frontdoor: settled reap with unknown cost cannot carry nonzero cost")
	}
	if seq == nil {
		if snap != nil {
			return errors.New("frontdoor: snapshot requires snapshot sequence")
		}
		return nil
	}
	if *seq == 0 {
		if snap != nil {
			return errors.New("frontdoor: zero reap cannot carry snapshot")
		}
		if !costKnown || cost != 0 {
			return errors.New("frontdoor: zero reap requires known zero cost")
		}
		return nil
	}
	if snap != nil && (!costKnown || snap.Charge != cost) {
		return errors.New("frontdoor: snapshot requires known matching cost")
	}
	return nil
}

// serve reads a request's one JSON value (readOne) and answers f's answer:
// 400 for a body that is not one, and 502 for f's error, an owner a relay
// did not reach. A request whose caller has gone by then starts nothing.
func serve[Req, Ans any](f func(context.Context, Req) (Ans, error)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		var req Req
		// MaxBytesReader tells the server too: past the bound it answers
		// at once and closes the connection, reading no more of the body.
		if err := readOne(http.MaxBytesReader(w, r.Body, maxBody), &req); err != nil {
			http.Error(w, "frontdoor: a request that is not one JSON value of its kind", http.StatusBadRequest)
			return
		}
		if r.Context().Err() != nil {
			return
		}
		ans, err := f(r.Context(), req)
		if err != nil {
			http.Error(w, "frontdoor: the owner was not reached", http.StatusBadGateway)
			return
		}
		body, err := json.Marshal(ans)
		if err != nil {
			http.Error(w, "frontdoor: an answer that is not JSON", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(body)
	}
}

// readOne reads a body whole into v: one JSON object of v's type, with no
// field the type lacks, and nothing after it but space. A body that is not
// that, one past maxBody, or one whose read fails, as one cut short does,
// is an error.
func readOne(r io.Reader, v any) error {
	body, err := io.ReadAll(io.LimitReader(r, maxBody+1))
	if err != nil {
		return err
	}
	if len(body) > maxBody {
		return fmt.Errorf("frontdoor: a body past %d bytes", maxBody)
	}
	if trimmed := bytes.TrimLeft(body, " \t\r\n"); len(trimmed) == 0 || trimmed[0] != '{' {
		return errors.New("frontdoor: a body that is not a JSON object")
	}
	d := json.NewDecoder(bytes.NewReader(body))
	d.DisallowUnknownFields()
	if err := d.Decode(v); err != nil {
		return err
	}
	if _, err := d.Token(); !errors.Is(err, io.EOF) {
		return errors.New("frontdoor: a body with more than one JSON value")
	}
	if c, ok := v.(interface{ checkBody([]byte) error }); ok {
		return c.checkBody(body)
	}
	return nil
}

// checkBody refuses a settle body whose Endpoint is not a strict JSON string.
// The decoder turns invalid UTF-8 and an unpaired surrogate into U+FFFD, which
// FrontDoor.settle would then take as valid UTF-8, so once the body has
// decoded its raw tokens are read here: every occurrence, in order, of each key
// that the decoder takes for Endpoint, in any case. A null one is allowed, as
// the decoder allows it.
func (s *SettleOf) checkBody(body []byte) error {
	d := json.NewDecoder(bytes.NewReader(body))
	if _, err := d.Token(); err != nil {
		return err
	}
	for d.More() {
		k, err := d.Token()
		if err != nil {
			return err
		}
		var raw json.RawMessage
		if err := d.Decode(&raw); err != nil {
			return err
		}
		key, _ := k.(string)
		if !strings.EqualFold(key, "Endpoint") || bytes.Equal(bytes.TrimSpace(raw), []byte("null")) {
			continue
		}
		if _, err := record.DecodeStrictString(raw); err != nil {
			return fmt.Errorf("frontdoor: settle endpoint: %w", err)
		}
	}
	return nil
}

// noRedirect is c following no redirect, so that an answer is the
// addressed node's own; c is left as it is.
func noRedirect(c *http.Client) *http.Client {
	nc := *c
	nc.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	return &nc
}

// HTTPOwners reaches other nodes' owners over the network, at their
// addresses, host and port. An answer that does not come, or is not a 200
// with one JSON value (readOne) from the node addressed, is an owner not
// reached.
type HTTPOwners struct {
	Client *http.Client
	// Scheme is http or https.
	Scheme string
	// Credential, when non-empty, is sent in DoorHeader on every request.
	Credential string
}

// Authorize sends an authorize to the owner at address.
func (h HTTPOwners) Authorize(ctx context.Context, address string, req OwnerAuthorize) (OwnerAdmitted, error) {
	var a OwnerAdmitted
	return a, post(ctx, h.Client, h.Scheme, address, "/owner/authorize", h.Credential, req, &a)
}

// Heartbeat sends a heartbeat to the owner at address.
func (h HTTPOwners) Heartbeat(ctx context.Context, address string, req OwnerHeartbeat) (HeartbeatAnswer, error) {
	var a HeartbeatAnswer
	return a, post(ctx, h.Client, h.Scheme, address, "/owner/heartbeat", h.Credential, req, &a)
}

// Terminal sends a terminal to the owner at address.
func (h HTTPOwners) Terminal(ctx context.Context, address string, req OwnerTerminal) (OwnerTerminalAnswer, error) {
	var a OwnerTerminalAnswer
	return a, post(ctx, h.Client, h.Scheme, address, "/owner/terminal", h.Credential, req, &a)
}

// Decided asks the owner at address.
func (h HTTPOwners) Decided(ctx context.Context, address string, req OwnerDecided) (OwnerTerminalAnswer, error) {
	var a OwnerTerminalAnswer
	return a, post(ctx, h.Client, h.Scheme, address, "/owner/decided", h.Credential, req, &a)
}

// Ping reaches the owner at address.
func (h HTTPOwners) Ping(ctx context.Context, address string) error {
	r, err := http.NewRequestWithContext(ctx, http.MethodGet, h.Scheme+"://"+address+"/owner/ping", nil)
	if err != nil {
		return err
	}
	if h.Credential != "" {
		r.Header.Set(DoorHeader, h.Credential)
	}
	resp, err := noRedirect(h.Client).Do(r)
	if err != nil {
		return fmt.Errorf("%w: %w", ErrUnreachable, err)
	}
	defer resp.Body.Close()
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, maxBody))
	if resp.StatusCode != http.StatusNoContent {
		return fmt.Errorf("%w: %s", ErrUnreachable, resp.Status)
	}
	if err := ctx.Err(); err != nil {
		// The ping ended as its answer came: no answer, as for any call.
		return fmt.Errorf("%w: %w", ErrUnreachable, err)
	}
	return nil
}

// HTTPPeers reaches other nodes' front doors over the network, to relay a
// request to an owner.
type HTTPPeers struct {
	Client *http.Client
	Scheme string
	// Credential, when non-empty, is sent in DoorHeader on every request.
	Credential string
}

// Heartbeat has the front door at peer send a heartbeat to its owner.
func (h HTTPPeers) Heartbeat(ctx context.Context, peer, owner string, req OwnerHeartbeat) (HeartbeatAnswer, error) {
	var a HeartbeatAnswer
	return a, post(ctx, h.Client, h.Scheme, peer, "/peer/heartbeat", h.Credential, relayHeartbeat{Owner: owner, Request: req}, &a)
}

// Terminal has the front door at peer send a terminal to its owner.
func (h HTTPPeers) Terminal(ctx context.Context, peer, owner string, req OwnerTerminal) (OwnerTerminalAnswer, error) {
	var a OwnerTerminalAnswer
	return a, post(ctx, h.Client, h.Scheme, peer, "/peer/terminal", h.Credential, relayTerminal{Owner: owner, Request: req}, &a)
}

// Gateway is a gateway's client of a front door, at its base URL: what
// the spike's load generator plays (spike plan §2).
type Gateway struct {
	Client *http.Client
	Base   string
	// Credential, when non-empty, is sent in DoorHeader on every request.
	Credential string
}

// Authorize sends an authorize.
func (g Gateway) Authorize(ctx context.Context, a AuthorizeOf) (Authorized, error) {
	var ans Authorized
	return ans, postURL(ctx, g.Client, g.Base+"/v1/authorize", g.Credential, a, &ans)
}

// Heartbeat sends a heartbeat.
func (g Gateway) Heartbeat(ctx context.Context, hb HeartbeatOf) (HeartbeatAnswer, error) {
	var ans HeartbeatAnswer
	return ans, postURL(ctx, g.Client, g.Base+"/v1/heartbeat", g.Credential, hb, &ans)
}

// Settle sends a settle.
func (g Gateway) Settle(ctx context.Context, s SettleOf) (TerminalAnswer, error) {
	var ans TerminalAnswer
	return ans, postURL(ctx, g.Client, g.Base+"/v1/settle", g.Credential, s, &ans)
}

// Refund sends a refund.
func (g Gateway) Refund(ctx context.Context, r RefundOf) (TerminalAnswer, error) {
	var ans TerminalAnswer
	return ans, postURL(ctx, g.Client, g.Base+"/v1/refund", g.Credential, r, &ans)
}

// Disposition asks for an authorization's disposition by its envelope.
func (g Gateway) Disposition(ctx context.Context, d DispositionOf) (DispositionAnswer, error) {
	var ans DispositionAnswer
	return ans, postURL(ctx, g.Client, g.Base+"/v1/disposition", g.Credential, d, &ans)
}

func post(ctx context.Context, c *http.Client, scheme, address, path, credential string, req, ans any) error {
	return postURL(ctx, c, scheme+"://"+address+path, credential, req, ans)
}

// postURL posts req's JSON and reads the answer's into ans. Anything but a
// 200 with one JSON value (readOne), from the URL itself, is ErrUnreachable.
func postURL(ctx context.Context, c *http.Client, url, credential string, req, ans any) error {
	body, err := json.Marshal(req)
	if err != nil {
		return err
	}
	r, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return err
	}
	r.Header.Set("Content-Type", "application/json")
	if credential != "" {
		r.Header.Set(DoorHeader, credential)
	}
	resp, err := noRedirect(c).Do(r)
	if err != nil {
		return fmt.Errorf("%w: %w", ErrUnreachable, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, maxBody))
		return fmt.Errorf("%w: %s", ErrUnreachable, resp.Status)
	}
	if err := readOne(resp.Body, ans); err != nil {
		return fmt.Errorf("%w: an answer that is not one JSON value of its kind: %w", ErrUnreachable, err)
	}
	if err := ctx.Err(); err != nil {
		// The call ended as its answer came: as any call that ends, it is
		// no answer.
		return fmt.Errorf("%w: %w", ErrUnreachable, err)
	}
	return nil
}
