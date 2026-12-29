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
	settleOriginEdge        = "edge"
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
	settlesTotalPrefix      = "fastpath edge settles total: metric=edge_settles "
	settleAnswerWait        = 30 * time.Second
	settleDispositionWait   = 2 * time.Second

	// maxSettleApartQueued is how many lines of settles counted apart wait at
	// most for the journal. One past it is not written: its number among its
	// process's of its word shows the totals that it is missing.
	maxSettleApartQueued = 4096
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
	// LogDiff, when set, writes a formatted settle difference line at error
	// severity (for example with journald's <3> priority prefix at byte 0).
	LogDiff func(line string)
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
	logDiffLine     func(string)
	every           time.Duration
	process         string
	slots           chan struct{}
	inflight        sync.WaitGroup
	answerWait      time.Duration
	dispositionWait time.Duration

	// Lock order for settles: flushMu before mu, and mu before apartMu.
	// No path acquires a lock earlier in this order while holding a later one.
	flushMu     sync.Mutex
	flushedLast bool

	mu     sync.Mutex
	period settleTally
	// totals is what this process's settles came to since it started, each
	// counted as it arrives and by one word as it ends (docs/design/
	// fast-admission-terminals.md, section 8.1, "A day that counts").
	totals map[string]int64
	// heldBack counts the ends of settles the edge would have answered but
	// for their id (step 11's held-back hundredth). They stay in totals too.
	heldBack map[string]int64
	// notStreaming counts the ends of marked settles whose ticket did not
	// stream and whose route is not messages (step 17). They stay in totals
	// too, and the member is omitted from the totals line while empty. The end
	// of one that is also in heldBack is counted once more, as
	// "held_back.<word>": each step's gate reads its own hundredth.
	notStreaming map[string]int64
	// messages counts the ends of marked /v1/messages settles, streamed or not
	// (step 15), as notStreaming does. They stay in totals too, never in
	// notStreaming, and the member is omitted from the totals line while empty.
	messages map[string]int64
	pending  []pendingRecordDiff
	retrying int

	// ended, if set, is told of each settle's end, by its number: a test's.
	ended func(number int64, authID, end string)
	// beforeApart, if set, runs right between numbering an apart settle and
	// queueing its line: a test's.
	beforeApart func()

	// The lines of settles counted apart wait here for the journal, and one
	// goroutine at a time writes them in order, off the requests' own: a journal
	// that is slow to take a line never holds the answer that a request passes on
	// to its caller, which is complete only once its handler has returned.
	apartMu      sync.Mutex
	apartIdle    *sync.Cond
	apartQueue   []string
	apartWriting bool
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
	logDiffLine := cfg.LogDiff
	if logDiffLine == nil {
		logDiffLine = func(line string) { logf("<3>%s", line) }
	}
	s := &settles{
		cfg:             cfg,
		clock:           clock,
		logf:            logf,
		logDiffLine:     logDiffLine,
		every:           every,
		process:         hex.EncodeToString(proc[:]),
		slots:           make(chan struct{}, cfg.AtOnce),
		answerWait:      settleAnswerWait,
		dispositionWait: max(settleDispositionWait, cfg.ReadWithin),
		period:          newSettleTally(),
		totals:          map[string]int64{},
		heldBack:        map[string]int64{},
		notStreaming:    map[string]int64{},
		messages:        map[string]int64{},
	}
	s.apartIdle = sync.NewCond(&s.apartMu)
	return s, nil
}

// settleReq counts one request's end, the first that is said.
type settleReq struct {
	s            *settles
	number       int64
	heldBack     bool
	notStreaming bool
	messages     bool
	once         sync.Once
}

func (s *settles) beginRequest() *settleReq {
	s.inflight.Add(1)
	s.mu.Lock()
	s.period.arrived++
	s.totals["arrived"]++
	number := s.totals["arrived"]
	s.mu.Unlock()
	return &settleReq{s: s, number: number}
}

// finish counts what the request came to. One that was neither compared nor out
// of the comparison's scope has a line of its own too, with its number among its
// process's of that word, so that a line that is lost is seen by the totals.
func (r *settleReq) finish(authID, end string) {
	r.once.Do(func() {
		if authID == "" {
			authID = "-"
		}
		r.s.recordEnd(authID, end, r.heldBack, r.notStreaming, r.messages)
		if r.s.ended != nil {
			r.s.ended(r.number, authID, end)
		}
	})
}

// writeApart queues a settle's own line for the journal and returns at once.
func (s *settles) writeApart(line string) {
	s.apartMu.Lock()
	defer s.apartMu.Unlock()
	if len(s.apartQueue) >= maxSettleApartQueued {
		return
	}
	s.apartQueue = append(s.apartQueue, line)
	if !s.apartWriting {
		s.apartWriting = true
		go s.writeAparts()
	}
}

// writeAparts writes the queued lines in order until none is left.
func (s *settles) writeAparts() {
	for {
		s.apartMu.Lock()
		if len(s.apartQueue) == 0 {
			s.apartWriting = false
			s.apartIdle.Broadcast()
			s.apartMu.Unlock()
			return
		}
		line := s.apartQueue[0]
		s.apartQueue = s.apartQueue[1:]
		s.apartMu.Unlock()
		s.logf("%s", line)
	}
}

// waitAparts returns once every line queued so far has been written.
func (s *settles) waitAparts() {
	s.apartMu.Lock()
	defer s.apartMu.Unlock()
	for s.apartWriting {
		s.apartIdle.Wait()
	}
}

func settleApart(word string) bool {
	head, _, _ := strings.Cut(word, ".")
	switch head {
	case "undecided", "unanswered", "lost", "expired", "no_verdict", "gap", "failed":
		return true
	}
	return false
}

func (s *settles) countWire(wire string, noRules bool) {
	s.mu.Lock()
	s.period.wires[wire]++
	if noRules {
		s.period.wires[wireNoRules]++
	}
	s.mu.Unlock()
}

// recordEnd counts an end and, when it is counted apart, queues its apart line
// while holding mu (lock order: mu before apartMu) so no other finish takes a
// number between numbering and queueing. Lines enter apartQueue in their
// numbers' order, and a full queue leaves out the highest number.
func (s *settles) recordEnd(authID, end string, heldBack, notStreaming, messages bool) {
	head, rest, hasDot := strings.Cut(end, ".")
	s.mu.Lock()
	defer s.mu.Unlock()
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
	word := end
	if _, exists := s.totals[word]; hasDot && !exists && len(s.totals) >= maxSettleReasons {
		word = head + ".other"
	}
	s.totals[word]++
	number := s.totals[word]
	if heldBack {
		s.heldBack[word]++
	}
	for _, subset := range []struct {
		in     bool
		counts map[string]int64
	}{{notStreaming, s.notStreaming}, {messages, s.messages}} {
		if !subset.in {
			continue
		}
		subset.counts[word]++
		if heldBack {
			subset.counts["held_back."+word]++
		}
	}
	if settleApart(word) {
		if s.beforeApart != nil {
			s.beforeApart()
		}
		s.writeApart(fmt.Sprintf("fastpath.settle_apart process=%s end=%s number=%d authorization_id=%s",
			s.process, word, number, authID))
	}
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

// settleSlot shares one slot across the forward to Python and the comparison
// so buffered request bytes stay bounded by AtOnce until both users finish.
type settleSlot struct {
	s    *settles
	left atomic.Int32
}

func (s *settles) acquireSlot() *settleSlot {
	if !s.acquire() {
		return nil
	}
	sl := &settleSlot{s: s}
	sl.left.Store(1)
	return sl
}

func (sl *settleSlot) add() {
	sl.left.Add(1)
}

func (sl *settleSlot) release() {
	if sl != nil && sl.left.Add(-1) == 0 {
		sl.s.release()
	}
}

// run logs the period's counts and then retries pending record diffs each
// flush, until ctx ends. WaitSettles runs the final retries and writes the
// last totals after run returns.
func (s *settles) run(ctx context.Context) {
	ticker := time.NewTicker(s.every)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if ctx.Err() != nil {
				return
			}
			s.flush(false)
			s.retryPendingDiffs(ctx, false)
		}
	}
}

// WaitSettles waits for every settle that arrived to have its end, then writes the
// differences that still waited for a record (bounded by ctx), the period's last
// counts and the totals, with last=1 to say that nothing comes after them. It is
// called at shutdown, as WaitDecideShadow is: once the edge's handlers and Run
// have returned, so that none can begin another settle or flush, and before the
// store's client closes.
func (e *Edge) WaitSettles(ctx context.Context) {
	if s := e.settles; s != nil {
		s.inflight.Wait()
		s.waitAparts()
		s.retryPendingDiffs(ctx, true)
		s.flush(true)
	}
}

// flush writes the period's counts, which start again, and the totals, which are
// whole in every line: the next has what a lost one had. After last=1 is written,
// no further line is written.
func (s *settles) flush(last bool) {
	s.flushMu.Lock()
	defer s.flushMu.Unlock()
	if s.flushedLast {
		return
	}
	// The time, totals, held-back and not-streaming counts are taken under
	// the lock that a count takes: none comes between them, so a line has
	// exactly what was counted by its time.
	s.mu.Lock()
	p := s.period
	s.period = newSettleTally()
	at := s.clock().UnixMilli()
	totals := jsonOf(s.totals)
	heldBack := jsonOf(s.heldBack)
	notStreaming := ""
	if len(s.notStreaming) > 0 {
		notStreaming = " not_streaming=" + jsonOf(s.notStreaming)
	}
	messages := ""
	if len(s.messages) > 0 {
		messages = " messages=" + jsonOf(s.messages)
	}
	s.mu.Unlock()
	s.logf("fastpath edge settles: arrived=%d answered=%d wires=%s ends=%s reasons=%s",
		p.arrived, p.answered, jsonOf(p.wires), jsonOf(p.ends), jsonOf(p.reasons))
	ended := 0
	if last {
		ended = 1
		s.flushedLast = true
	}
	s.logf(settlesTotalPrefix+"process=%s last=%d at_ms=%d totals=%s held_back=%s%s%s",
		s.process, ended, at, totals, heldBack, notStreaming, messages)
}

func settlesAnsweredByEdge(parsed *asyncsettle.Settle, pol *routingsnapshot.EdgePolicy) bool {
	if parsed.RouteType == "messages" {
		return pol.AnswersMessagesSettles()
	}
	return parsed.Streamed || pol.AnswersNotStreamingSettles()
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

func (e *Edge) heldPolicy() *heldPolicy {
	if e.policy == nil {
		return nil
	}
	return e.policy.policy()
}

func (e *Edge) heldSnapshot() *held {
	if e.poller == nil {
		return nil
	}
	return e.poller.snapshot()
}

func (h *heldPolicy) freshAt(at time.Time) bool {
	if h == nil {
		return false
	}
	now := at.Unix()
	return now+policySkew >= h.claims.IssuedAt && now < h.claims.NotAfter
}

func (h *held) freshAt(at time.Time) bool {
	if h == nil {
		return false
	}
	now := at.Unix()
	return now >= h.claims.CompiledAt && now < h.claims.NotAfter
}

// handleSettle handles a POST to /internal/gateway/settle with the internal
// token when Config.Settles is set. It returns false when the request is
// outside the async-v1 comparison and answering path so ServeHTTP passes it
// unchanged.
func (e *Edge) handleSettle(w http.ResponseWriter, r *http.Request, pass *passTrace) bool {
	s := e.settles
	wire := settleWire(r.Header)
	// Read the policy, snapshot and admitter once for the request.
	hp := e.heldPolicy()
	var pol *routingsnapshot.EdgePolicy
	if hp != nil {
		pol = hp.policy
	}
	edgeRules, hasRules := pol.SettleRules()
	s.countWire(wire, wire == wireAsyncV1 && !hasRules)
	hasBoot := len(r.Header.Values(BootHeader)) > 0 && !listedAsHopByHop(r.Header, BootHeader)
	if wire != wireAsyncV1 || hasBoot {
		return false
	}
	if !hasRules {
		req := s.beginRequest()
		req.finish("-", "passed.no_rules")
		s.inflight.Done()
		return false
	}

	hs := e.heldSnapshot()
	admitter := e.Admitter()
	req := s.beginRequest()
	handedOff := false
	var slot *settleSlot
	defer func() {
		if !handedOff {
			req.finish("-", "failed.panic")
		}
		if slot != nil {
			slot.release()
		}
		if !handedOff {
			s.inflight.Done()
		}
	}()

	// Ask for a comparison slot before reading or tapping the body so a busy
	// node passes the request to Python unbuffered and logs failed.busy only
	// afterwards.
	slot = s.acquireSlot()
	if slot == nil {
		defer req.finish("-", "failed.busy")
		e.forward(w, r.WithContext(context.WithValue(r.Context(), verdictKey{}, Absent)), pass)
		return true
	}

	// A request whose declared Content-Length is already over maxBody is never
	// buffered and holds no slot while streaming to Python.
	if r.ContentLength > maxBody {
		slot.release()
		slot = nil
		defer req.finish("-", "failed.body")
		e.forward(w, r.WithContext(context.WithValue(r.Context(), verdictKey{}, Absent)), pass)
		return true
	}

	rules := settleRulesOf(edgeRules)
	if edgeRules.AnswerWorkspaces != nil || edgeRules.AnswerPercent != nil {
		body, err := io.ReadAll(io.LimitReader(r.Body, maxBody+1))
		if err != nil {
			req.finish("-", "failed.body")
			answer(w, http.StatusBadRequest, "The request body could not be read", "bad_request")
			return true
		}
		if len(body) > maxBody {
			defer req.finish("-", "failed.body")
			ctx := context.WithValue(r.Context(), verdictKey{}, Absent)
			out := r.Clone(ctx)
			out.Body = io.NopCloser(io.MultiReader(bytes.NewReader(body), r.Body))
			e.forward(w, out, pass)
			return true
		}
		// Read the clock after the full body has arrived so a ticket, policy or
		// snapshot that expired in transit counts as expired.
		at := e.cfg.Clock()
		if !hp.freshAt(at) {
			defer req.finish("-", "passed.no_rules")
			e.forwardSettle(w, r, body, nil, pass)
			return true
		}
		var snap *routingsnapshot.Snapshot
		if hs.freshAt(at) {
			snap = hs.snapshot
		}
		parsed, readReason, panicked := safeSettleRead(body, rules, at.Unix())
		if panicked {
			defer req.finish("-", "failed.panic")
			e.forwardSettle(w, r, body, nil, pass)
			return true
		}
		// The edge answers streams of chat/responses for covered workspaces,
		// non-streaming settles of those routes when
		// fastpath_edge_settle_not_streaming is also on (step 17), and
		// messages settles (streamed or not) only when
		// fastpath_edge_settle_messages is also on (step 15). Without the
		// route's flag, those settles pass to Python and are compared where
		// marked. The hundredth is held back by its id alone, before its row
		// is read, so it has unmarked settles too, which end passed.not_marked.
		if parsed != nil && pol.AnswersSettles(parsed.WorkspaceID) {
			held := marks.HeldBack(parsed.AuthorizationID, marks.StepAnswers)
			req.heldBack = held
			if !held && settlesAnsweredByEdge(parsed, pol) {
				won, end, marked := s.answer(r.Context(), parsed, pol, snap, admitter)
				if marked {
					if parsed.RouteType == "messages" {
						req.messages = true
					} else if !parsed.Streamed {
						req.notStreaming = true
					}
				}
				if won != nil {
					slot.release()
					slot = nil
					writeAnswer(w, http.StatusOK, won)
					req.finish(parsed.AuthorizationID, "answered")
					return true
				}
				defer req.finish(parsed.AuthorizationID, end)
				e.forwardSettle(w, r, body, nil, pass)
				return true
			}
		}
		job := &settleJob{
			at:         at,
			policy:     hp,
			pol:        pol,
			rules:      rules,
			snapshot:   hs,
			admitter:   admitter,
			req:        req,
			slot:       slot,
			preRead:    true,
			settle:     parsed,
			readReason: readReason,
			answer:     make(chan settleAnswer, 1),
		}
		slot.add()
		handedOff = true
		go s.compare(job)
		e.forwardSettle(w, r, body, job, pass)
		return true
	}

	// Comparison-only path: start the forward at once and copy the body as the
	// proxy reads it up to maxBody, starting comparison once the body ends.
	job := &settleJob{
		policy:   hp,
		pol:      pol,
		rules:    rules,
		snapshot: hs,
		admitter: admitter,
		req:      req,
		slot:     slot,
		answer:   make(chan settleAnswer, 1),
	}
	ctx := context.WithValue(r.Context(), verdictKey{}, Absent)
	ctx = context.WithValue(ctx, settleJobKey{}, job)
	out := r.Clone(ctx)
	if r.ContentLength == 0 || r.Body == nil || r.Body == http.NoBody {
		job.at = e.cfg.Clock()
		slot.add()
		handedOff = true
		go s.compare(job)
		defer job.deliver(settleAnswer{missing: true})
		e.forward(w, out, pass)
		return true
	}
	tap := &settleBodyTap{
		rc:     r.Body,
		limit:  maxBody,
		length: r.ContentLength,
		slot:   slot,
		onDrop: job.abandon,
		onBody: func(body []byte) {
			job.body = body
			job.at = e.cfg.Clock()
			go s.compare(job)
		},
	}
	out.Body = tap
	defer func() {
		job.deliver(settleAnswer{missing: true})
		started, over, failed := tap.finishProxy()
		if started {
			handedOff = true
			return
		}
		job.abandon()
		if over || failed {
			req.finish("-", "failed.body")
		} else {
			req.finish("-", "unanswered")
		}
	}()
	e.forward(w, out, pass)
	return true
}

func (e *Edge) forwardSettle(w http.ResponseWriter, r *http.Request, body []byte, job *settleJob, pass *passTrace) {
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
	e.forward(w, out, pass)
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
// admitter presence. It says in marked, as soon as the row is read, whether the
// row carries a settle mark: its caller knows then also if a later step panics.
func (s *settles) prepare(ctx context.Context, parsed *asyncsettle.Settle, pol *routingsnapshot.EdgePolicy,
	snap *routingsnapshot.Snapshot, admitter Admitter, marked *bool) (ask *asyncsettle.Ask, reason string, failed string) {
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
	*marked = row.LeaseMark.Valid && marks.HasSettles(row.LeaseMark.StringVal)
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
	snap *routingsnapshot.Snapshot, admitter Admitter) (won []byte, end string, marked bool) {
	defer func() {
		if recover() != nil {
			won, end = nil, "failed.panic" // marked, if its row was read to say so
		}
	}()
	ask, reason, failed := s.prepare(ctx, parsed, pol, snap, admitter, &marked)
	if failed == "row_unread" && ctx.Err() != nil {
		// The caller left while the row was read, which is no fault of the
		// read. A compared settle whose caller leaves ends so too.
		return nil, "unanswered", marked
	}
	if failed != "" {
		return nil, "failed." + failed, marked
	}
	if reason != "" {
		return nil, "passed." + reason, marked
	}
	settle := ask.Settle
	// Who sent the settle, and not who answers it: should this reply be lost,
	// Python answers the retry with the edge's win. "answered" counts answers.
	settle.Origin = settleOriginEdge
	ans, cause := admitter.SettleByOwner(ctx, settle)
	wantDigest := sha256.Sum256(settle.Full)
	if ans.Status == frontdoor.Won && ans.Kind == record.Settle && ans.Charge == settle.Charge &&
		len(ans.Digest) == sha256.Size && bytes.Equal(ans.Digest, wantDigest[:]) {
		return ask.Won, "answered", marked
	}
	why := cleanReasonToken(cause)
	if why == "" {
		why = cleanReasonToken(string(ans.Status))
	}
	if why == "" {
		why = "unknown"
	}
	return nil, "asked." + why, marked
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
