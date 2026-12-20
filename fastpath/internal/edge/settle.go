package edge

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/asyncsettle"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

const (
	settlePath              = "/internal/gateway/settle"
	settlementModeHeader    = "X-TR-Settlement-Mode"
	wireAsyncV1             = "async_v1"
	wireSync                = "sync"
	wireOlder               = "older"
	wireOther               = "other"
	wireNoRules             = "no_rules"
	defaultSettleAtOnce     = 256
	defaultSettleReadWithin = time.Second
	maxSettleResponse       = 64 << 10
	maxPendingRecordDiffs   = 16
	maxRecordDiffTries      = 5
	maxDiffMembers          = 8
	maxSettleReasons        = 64
	settleAnswerWait        = 30 * time.Second
	settleDispositionWait   = 2 * time.Second
)

// SettleConfig has the edge work out each async-v1 settle beside Python and compare
// the two, and answer those that the policy has it answer (docs/design/
// fast-admission-terminals.md, section 5.1). It needs the snapshot and the policy.
type SettleConfig struct {
	Rows    SettleRows
	Records SettleRecords
	// AtOnce is how many settles are worked out at once, 256 when 0.
	AtOnce int
	// ReadWithin is how long the read of a settle's row may take, a second when 0.
	ReadWithin time.Duration
}

// SettleRows reads the row of a settle's authorization (store.Store).
type SettleRows interface {
	ReadSettleRow(ctx context.Context, id string) (store.SettleRow, bool, error)
}

// SettleRecords reads the record that a lease was settled with (store.Store).
type SettleRecords interface {
	ReadStaged(ctx context.Context, authorization string, digest []byte) (store.StagedRecord, bool, error)
	ReadLeaseRecords(ctx context.Context, authIDs []string) (map[string]store.LeaseRecord, error)
}

var (
	_ SettleRows    = (*store.Store)(nil)
	_ SettleRecords = (*store.Store)(nil)
)

type settleTally struct {
	arrived, answered int64
	wires             map[string]int64
	ends              map[string]int64
	reasons           map[string]int64
}

func newSettleTally() settleTally {
	return settleTally{
		wires:   map[string]int64{},
		ends:    map[string]int64{},
		reasons: map[string]int64{},
	}
}

type settles struct {
	cfg             SettleConfig
	clock           func() time.Time
	logf            func(string, ...any)
	every           time.Duration
	process         string
	seq             atomic.Uint64
	slots           chan struct{}
	inflight        sync.WaitGroup
	answerWait      time.Duration
	dispositionWait time.Duration

	mu       sync.Mutex
	period   settleTally
	pending  []pendingRecordDiff
	retrying int
}

func newSettles(cfg SettleConfig, clock func() time.Time, logf func(string, ...any),
	every time.Duration) (*settles, error) {
	if cfg.AtOnce < 0 {
		return nil, fmt.Errorf("edge: settles AtOnce %d must not be negative", cfg.AtOnce)
	}
	if cfg.AtOnce == 0 {
		cfg.AtOnce = defaultSettleAtOnce
	}
	if cfg.ReadWithin < 0 {
		return nil, fmt.Errorf("edge: settles ReadWithin %v must not be negative", cfg.ReadWithin)
	}
	if cfg.ReadWithin == 0 {
		cfg.ReadWithin = defaultSettleReadWithin
	}
	if every <= 0 {
		every = time.Minute
	}
	var proc [8]byte
	if _, err := rand.Read(proc[:]); err != nil {
		return nil, err
	}
	return &settles{
		cfg:             cfg,
		clock:           clock,
		logf:            logf,
		every:           every,
		process:         hex.EncodeToString(proc[:]),
		slots:           make(chan struct{}, cfg.AtOnce),
		answerWait:      settleAnswerWait,
		dispositionWait: max(settleDispositionWait, cfg.ReadWithin),
		period:          newSettleTally(),
	}, nil
}

// settleReq writes a request's comparison_ended line and counts its end once.
type settleReq struct {
	s       *settles
	num     uint64
	arrived time.Time
	once    sync.Once
}

func (s *settles) beginRequest(at time.Time) *settleReq {
	s.inflight.Add(1)
	s.mu.Lock()
	s.period.arrived++
	s.mu.Unlock()
	num := s.seq.Add(1)
	s.logf("fastpath.comparison_arrived of=settle process=%s number=%d", s.process, num)
	return &settleReq{s: s, num: num, arrived: at}
}

func (r *settleReq) finish(authID, end string) {
	r.once.Do(func() {
		if authID == "" {
			authID = "-"
		}
		r.s.recordEnd(end)
		r.s.logf("fastpath.comparison_ended of=settle process=%s number=%d arrived_ms=%d authorization_id=%s end=%s",
			r.s.process, r.num, r.arrived.UnixMilli(), authID, end)
	})
}

func (s *settles) countWire(wire string, noRules bool) {
	s.mu.Lock()
	s.period.wires[wire]++
	if noRules {
		s.period.wires[wireNoRules]++
	}
	s.mu.Unlock()
}

func (s *settles) recordEnd(end string) {
	head, rest, hasDot := strings.Cut(end, ".")
	s.mu.Lock()
	s.period.ends[head]++
	if hasDot {
		if _, exists := s.period.reasons[rest]; !exists && len(s.period.reasons) >= maxSettleReasons {
			s.period.reasons["other"]++
		} else {
			s.period.reasons[rest]++
		}
	}
	if end == "answered" {
		s.period.answered++
	}
	s.mu.Unlock()
}

func (s *settles) acquire() bool {
	select {
	case s.slots <- struct{}{}:
		return true
	default:
		return false
	}
}

func (s *settles) release() { <-s.slots }

// run retries pending record diffs and logs the period's counts each flush,
// until ctx ends. WaitSettles writes the last ones.
func (s *settles) run(ctx context.Context) {
	ticker := time.NewTicker(s.every)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			s.retryPendingDiffs(false)
			s.flush()
		}
	}
}

// WaitSettles waits for every settle that arrived to have its last line, then
// writes the differences that still waited for a record and the period's last
// counts. It is called at shutdown, as WaitDecideShadow is: once the edge's
// handlers have returned, so that none can begin another settle, and before the
// store's client closes.
func (e *Edge) WaitSettles() {
	if s := e.settles; s != nil {
		s.inflight.Wait()
		s.retryPendingDiffs(true)
		s.flush()
	}
}

func (s *settles) flush() {
	s.mu.Lock()
	p := s.period
	s.period = newSettleTally()
	s.mu.Unlock()
	s.logf("fastpath edge settles: arrived=%d answered=%d wires=%s ends=%s reasons=%s",
		p.arrived, p.answered, jsonOf(p.wires), jsonOf(p.ends), jsonOf(p.reasons))
}

func settleWire(h http.Header) string {
	if listedAsHopByHop(h, settlementModeHeader) {
		return wireOlder
	}
	modes := h.Values(settlementModeHeader)
	switch {
	case len(modes) == 0:
		return wireOlder
	case len(modes) == 1 && modes[0] == "async-v1":
		return wireAsyncV1
	case len(modes) == 1 && modes[0] == "sync":
		return wireSync
	default:
		return wireOther
	}
}

func settleRulesOf(rules *routingsnapshot.EdgeSettles) asyncsettle.Rules {
	keys := make([]asyncsettle.Key, len(rules.Keys))
	for i, k := range rules.Keys {
		keys[i] = asyncsettle.Key{
			Kid:       k.Kid,
			PublicKey: k.PublicKey,
			Issuer:    k.Iss,
			Audience:  k.Aud,
		}
	}
	return asyncsettle.Rules{
		Keys:          keys,
		JournalRegion: rules.JournalRegion,
		Epoch:         rules.Epoch,
		Decide:        rules.DecideRoute != nil && *rules.DecideRoute,
	}
}

func (e *Edge) snapshot() *routingsnapshot.Snapshot {
	if e.poller == nil {
		return nil
	}
	if h := e.poller.snapshot(); h != nil {
		return h.snapshot
	}
	return nil
}

// handleSettle handles a POST to /internal/gateway/settle with the internal
// token when Config.Settles is set. It returns false when the request is
// outside the async-v1 comparison and answering path so ServeHTTP passes it
// unchanged.
func (e *Edge) handleSettle(w http.ResponseWriter, r *http.Request) bool {
	s := e.settles
	wire := settleWire(r.Header)
	// Read the policy, snapshot and admitter once for the request.
	pol, _ := e.Policy()
	edgeRules, hasRules := pol.SettleRules()
	s.countWire(wire, wire == wireAsyncV1 && !hasRules)
	hasBoot := len(r.Header.Values(BootHeader)) > 0 && !listedAsHopByHop(r.Header, BootHeader)
	if wire != wireAsyncV1 || !hasRules || hasBoot {
		return false
	}

	at := e.cfg.Clock()
	snap := e.snapshot()
	admitter := e.Admitter()
	req := s.beginRequest(at)
	handedOff := false
	defer func() {
		if !handedOff {
			req.finish("-", "failed.panic")
			s.inflight.Done()
		}
	}()

	body, err := io.ReadAll(io.LimitReader(r.Body, maxBody+1))
	if err != nil {
		req.finish("-", "failed.body")
		answer(w, http.StatusBadRequest, "The request body could not be read", "bad_request")
		return true
	}
	if len(body) > maxBody {
		req.finish("-", "failed.body")
		ctx := context.WithValue(r.Context(), verdictKey{}, Absent)
		out := r.Clone(ctx)
		out.Body = io.NopCloser(io.MultiReader(bytes.NewReader(body), r.Body))
		e.proxy.ServeHTTP(w, out)
		return true
	}
	if !s.acquire() {
		req.finish("-", "failed.busy")
		e.forwardSettle(w, r, body, nil)
		return true
	}

	rules := settleRulesOf(edgeRules)
	if edgeRules.AnswerWorkspaces != nil || edgeRules.AnswerPercent != nil {
		parsed, readReason, panicked := safeSettleRead(body, rules, at.Unix())
		if panicked {
			s.release()
			req.finish("-", "failed.panic")
			e.forwardSettle(w, r, body, nil)
			return true
		}
		if parsed != nil && pol.AnswersSettles(parsed.WorkspaceID) &&
			!marks.HeldBack(parsed.AuthorizationID, marks.StepAnswers) {
			won, end := s.answer(r.Context(), parsed, pol, snap, admitter)
			s.release()
			if won != nil {
				writeAnswer(w, http.StatusOK, won)
				req.finish(parsed.AuthorizationID, "answered")
				return true
			}
			req.finish(parsed.AuthorizationID, end)
			e.forwardSettle(w, r, body, nil)
			return true
		}
		job := &settleJob{
			body:       body,
			at:         at,
			pol:        pol,
			rules:      rules,
			snap:       snap,
			admitter:   admitter,
			req:        req,
			preRead:    true,
			settle:     parsed,
			readReason: readReason,
			answer:     make(chan settleAnswer, 1),
		}
		handedOff = true
		go s.compare(job)
		e.forwardSettle(w, r, body, job)
		return true
	}

	job := &settleJob{
		body:     body,
		at:       at,
		pol:      pol,
		rules:    rules,
		snap:     snap,
		admitter: admitter,
		req:      req,
		answer:   make(chan settleAnswer, 1),
	}
	handedOff = true
	go s.compare(job)
	e.forwardSettle(w, r, body, job)
	return true
}

func (e *Edge) forwardSettle(w http.ResponseWriter, r *http.Request, body []byte, job *settleJob) {
	ctx := context.WithValue(r.Context(), verdictKey{}, Absent)
	if job != nil {
		ctx = context.WithValue(ctx, settleJobKey{}, job)
		defer job.deliver(settleAnswer{missing: true})
	}
	out := r.Clone(ctx)
	if len(body) == 0 && r.ContentLength == 0 {
		out.Body = http.NoBody
	} else {
		out.Body = io.NopCloser(bytes.NewReader(body))
	}
	if r.ContentLength >= 0 {
		out.ContentLength = int64(len(body))
	}
	e.proxy.ServeHTTP(w, out)
}

func safeSettleRead(body []byte, rules asyncsettle.Rules, now int64) (parsed *asyncsettle.Settle, reason asyncsettle.Reason, panicked bool) {
	defer func() {
		if recover() != nil {
			parsed, reason, panicked = nil, asyncsettle.ReasonNone, true
		}
	}()
	parsed, reason = asyncsettle.Read(body, rules, now)
	return parsed, reason, false
}

// prepare runs the steps after Read: policy workspace check, row read within
// ReadWithin, provider display name from the request's snapshot, Compose, and
// admitter presence.
func (s *settles) prepare(ctx context.Context, parsed *asyncsettle.Settle, pol *routingsnapshot.EdgePolicy,
	snap *routingsnapshot.Snapshot, admitter Admitter) (ask *asyncsettle.Ask, reason string, failed string) {
	if !pol.AsyncSettle.TakesSettles(parsed.WorkspaceID) {
		return nil, "not_taken", ""
	}
	rowCtx, cancel := context.WithTimeout(ctx, s.cfg.ReadWithin)
	row, found, err := s.cfg.Rows.ReadSettleRow(rowCtx, parsed.AuthorizationID)
	cancel()
	if err != nil {
		return nil, "", "row_unread"
	}
	if !found {
		return nil, "no_row", ""
	}
	if snap == nil {
		return nil, "", "no_snapshot"
	}
	provider := ""
	if ep, ok := snap.Endpoint(parsed.Endpoint); ok {
		provider = ep.ProviderName
	}
	ask, why := asyncsettle.Compose(parsed, row, provider)
	if why != asyncsettle.ReasonNone {
		return nil, string(why), ""
	}
	if admitter == nil {
		return nil, "", "no_admitter"
	}
	return ask, "", ""
}

// answer works out a settle on the request path and asks the lease owner.
// A non-nil won slice means the edge answers 200 with won.
func (s *settles) answer(ctx context.Context, parsed *asyncsettle.Settle, pol *routingsnapshot.EdgePolicy,
	snap *routingsnapshot.Snapshot, admitter Admitter) (won []byte, end string) {
	defer func() {
		if recover() != nil {
			won, end = nil, "failed.panic"
		}
	}()
	ask, reason, failed := s.prepare(ctx, parsed, pol, snap, admitter)
	if failed != "" {
		return nil, "failed." + failed
	}
	if reason != "" {
		return nil, "passed." + reason
	}
	ans, cause := admitter.SettleByOwner(ctx, ask.Settle)
	wantDigest := sha256.Sum256(ask.Settle.Full)
	if ans.Status == frontdoor.Won && ans.Kind == record.Settle && ans.Charge == ask.Settle.Charge &&
		len(ans.Digest) == sha256.Size && bytes.Equal(ans.Digest, wantDigest[:]) {
		return ask.Won, "answered"
	}
	why := cleanReasonToken(cause)
	if why == "" {
		why = cleanReasonToken(string(ans.Status))
	}
	if why == "" {
		why = "unknown"
	}
	return nil, "asked." + why
}

func cleanReasonToken(s string) string {
	s = strings.ToLower(strings.TrimSpace(s))
	if s == "" {
		return ""
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-') {
			return "other"
		}
	}
	return s
}
