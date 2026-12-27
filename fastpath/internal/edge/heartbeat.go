package edge

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"regexp"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/edgeheartbeat"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

const (
	heartbeatPath              = "/internal/gateway/heartbeat"
	heartbeatRefusalByHeader   = "X-TR-Heartbeat-Refusal-By"
	defaultHeartbeatAtOnce     = 256
	defaultHeartbeatReadWithin = time.Second
	defaultHeartbeatCacheSize  = 8192
	// maxHeartbeatBody and heartbeatBodyReadTimeout match Python's default
	// Settings.max_request_body_bytes (4 MiB) and
	// Settings.request_body_read_timeout_seconds (30 s) in
	// src/trusted_router/config.py. Larger bodies pass to Python for 413, and
	// slower uploads return 408.
	maxHeartbeatBody         = 4 << 20
	heartbeatBodyReadTimeout = 30 * time.Second
	maxHeartbeatResponse     = 64 << 10
	maxHeartbeatReasons      = 64
	heartbeatsTotalPrefix    = "fastpath edge heartbeats total: metric=edge_heartbeats "
	heartbeatAnswerWait      = 30 * time.Second

	// maxHeartbeatLineQueued bounds the async diff-line journal queue, matching
	// maxSettleApartQueued so a slow journal never blocks heartbeat comparisons.
	maxHeartbeatLineQueued = maxSettleApartQueued

	ownerRuleStaleSeq         = "stale_seq"
	ownerRuleEndpointMismatch = "endpoint_mismatch"
	ownerRuleUsageRegression  = "usage_regression"
)

var (
	cloudTraceContextPattern = regexp.MustCompile(`^([0-9a-fA-F]{32})(?:[/;]|$)`)
	traceparentPattern       = regexp.MustCompile(`^[0-9a-fA-F]{2}-([0-9a-fA-F]{32})-`)
)

// HeartbeatConfig has the edge check and price heartbeats beside Python on
// /internal/gateway/heartbeat, compare its pre-owner verdict with Python's
// answer (step 13), and answer those that the policy names (step 14;
// docs/design/fast-admission-terminals.md, section 5.2). It needs the snapshot
// and the policy configured.
type HeartbeatConfig struct {
	Rows HeartbeatRows
	// AtOnce is how many heartbeats are checked and compared at once, 256 when 0.
	AtOnce int
	// ReadWithin is how long one authorization row read may take, 1 s when 0.
	ReadWithin time.Duration
	// CacheSize bounds the per-node open stream row cache, 8192 when 0.
	CacheSize int
	// LogDiff, when set, writes a formatted heartbeat difference line at error
	// severity (for example with journald's <3> priority prefix at byte 0).
	LogDiff func(line string)
}

// HeartbeatRows reads one authorization row by primary key (store.Store),
// either strongly or at an exact timestamp.
type HeartbeatRows interface {
	ReadSettleRow(ctx context.Context, id string) (store.SettleRow, bool, error)
	ReadSettleRowAt(ctx context.Context, id string, at time.Time) (store.SettleRow, bool, error)
}

var _ HeartbeatRows = (*store.Store)(nil)

type heartbeatTally struct {
	arrived, answered int64
	ends              map[string]int64
	diffs             map[string]int64
	reasons           map[string]int64
}

func newHeartbeatTally() heartbeatTally {
	return heartbeatTally{
		ends:    map[string]int64{},
		diffs:   map[string]int64{},
		reasons: map[string]int64{},
	}
}

type heartbeatCacheEntry struct {
	key       string
	row       *edgeheartbeat.Row
	raw       store.SettleRow
	endOfLife time.Time
	prev      *heartbeatCacheEntry
	next      *heartbeatCacheEntry
}

// heartbeatFlight coalesces concurrent cache misses for the same authorization
// into a single Spanner read on the node, canceling that read if every waiter
// disconnects before it finishes.
type heartbeatFlight struct {
	done        chan struct{}
	cancel      context.CancelFunc
	waiters     int
	canceled    bool
	invalidated bool

	// Populated by runFlight before close(done).
	row       *edgeheartbeat.Row
	raw       store.SettleRow
	found     bool
	rowStatus edgeheartbeat.RowStatus
	err       error
}

// heartbeatRowCache keeps open second-marked stream rows bounded by maxSize
// (LRU eviction) and by each stream's end_of_life, and coalesces concurrent
// misses for the same authorization id.
type heartbeatRowCache struct {
	mu      sync.Mutex
	maxSize int
	entries map[string]*heartbeatCacheEntry
	head    *heartbeatCacheEntry
	tail    *heartbeatCacheEntry
	flights map[string]*heartbeatFlight
}

func newHeartbeatRowCache(maxSize int) *heartbeatRowCache {
	return &heartbeatRowCache{
		maxSize: maxSize,
		entries: map[string]*heartbeatCacheEntry{},
		flights: map[string]*heartbeatFlight{},
	}
}

func (c *heartbeatRowCache) get(id string, now time.Time) (*edgeheartbeat.Row, store.SettleRow, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	e, ok := c.entries[id]
	if !ok {
		return nil, store.SettleRow{}, false
	}
	if !now.Before(e.endOfLife) {
		c.removeLocked(e)
		return nil, store.SettleRow{}, false
	}
	c.moveToFrontLocked(e)
	return e.row, e.raw, true
}

// lookupOrJoin checks the cache at now; on a miss it either joins an existing
// in-flight read for id or registers a new flight returned with owner=true.
func (c *heartbeatRowCache) lookupOrJoin(
	id string, now time.Time, readWithin time.Duration,
) (row *edgeheartbeat.Row, raw store.SettleRow, hit bool, flight *heartbeatFlight, flightCtx context.Context, owner bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if e, ok := c.entries[id]; ok {
		if now.Before(e.endOfLife) {
			c.moveToFrontLocked(e)
			return e.row, e.raw, true, nil, nil, false
		}
		c.removeLocked(e)
	}
	if f, exists := c.flights[id]; exists {
		f.waiters++
		return nil, store.SettleRow{}, false, f, nil, false
	}
	fctx, cancel := context.WithTimeout(context.Background(), readWithin)
	f := &heartbeatFlight{
		done:    make(chan struct{}),
		cancel:  cancel,
		waiters: 1,
	}
	c.flights[id] = f
	return nil, store.SettleRow{}, false, f, fctx, true
}

func (c *heartbeatRowCache) finishFlight(
	id string, f *heartbeatFlight, row *edgeheartbeat.Row, raw store.SettleRow, now time.Time,
) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.flights[id] == f {
		delete(c.flights, id)
	}
	if f.canceled || f.invalidated || row == nil || row.Settled || !row.HasEndOfLife || !now.Before(row.EndOfLife) || c.maxSize <= 0 {
		return
	}
	if e, exists := c.entries[id]; exists {
		e.row = row
		e.raw = raw
		e.endOfLife = row.EndOfLife
		c.moveToFrontLocked(e)
		return
	}
	for c.tail != nil && !now.Before(c.tail.endOfLife) {
		c.removeLocked(c.tail)
	}
	for len(c.entries) >= c.maxSize && c.tail != nil {
		c.removeLocked(c.tail)
	}
	key := strings.Clone(id)
	e := &heartbeatCacheEntry{
		key:       key,
		row:       row,
		raw:       raw,
		endOfLife: row.EndOfLife,
	}
	c.entries[key] = e
	c.pushFrontLocked(e)
}

func (c *heartbeatRowCache) leaveFlight(id string, f *heartbeatFlight) {
	c.mu.Lock()
	f.waiters--
	cancelNow := false
	if f.waiters <= 0 && !f.canceled {
		f.canceled = true
		if c.flights[id] == f {
			delete(c.flights, id)
		}
		cancelNow = true
	}
	c.mu.Unlock()
	if cancelNow {
		f.cancel()
	}
}

// upgrade replaces the cached row for id with upgraded only when the entry
// still holds prev, so a concurrent invalidation or replacement is preserved.
func (c *heartbeatRowCache) upgrade(id string, prev, upgraded *edgeheartbeat.Row) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if e, ok := c.entries[id]; ok && e.row == prev {
		e.row = upgraded
	}
}

func (c *heartbeatRowCache) forget(id string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if e, ok := c.entries[id]; ok {
		c.removeLocked(e)
	}
	if f, ok := c.flights[id]; ok {
		f.invalidated = true
		delete(c.flights, id)
	}
}

func (c *heartbeatRowCache) forgetAll() {
	c.mu.Lock()
	defer c.mu.Unlock()
	clear(c.entries)
	c.head = nil
	c.tail = nil
	for id, f := range c.flights {
		f.invalidated = true
		delete(c.flights, id)
	}
}

func (c *heartbeatRowCache) sweepExpired(now time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for e := c.tail; e != nil; {
		prev := e.prev
		if !now.Before(e.endOfLife) {
			c.removeLocked(e)
		}
		e = prev
	}
}

func (c *heartbeatRowCache) len() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return len(c.entries)
}

func (c *heartbeatRowCache) pushFrontLocked(e *heartbeatCacheEntry) {
	e.prev = nil
	e.next = c.head
	if c.head != nil {
		c.head.prev = e
	} else {
		c.tail = e
	}
	c.head = e
}

func (c *heartbeatRowCache) moveToFrontLocked(e *heartbeatCacheEntry) {
	if c.head == e {
		return
	}
	c.unlinkLocked(e)
	c.pushFrontLocked(e)
}

func (c *heartbeatRowCache) unlinkLocked(e *heartbeatCacheEntry) {
	if e.prev != nil {
		e.prev.next = e.next
	} else {
		c.head = e.next
	}
	if e.next != nil {
		e.next.prev = e.prev
	} else {
		c.tail = e.prev
	}
	e.prev = nil
	e.next = nil
}

func (c *heartbeatRowCache) removeLocked(e *heartbeatCacheEntry) {
	c.unlinkLocked(e)
	delete(c.entries, e.key)
}

type heartbeats struct {
	cfg         HeartbeatConfig
	clock       func() time.Time
	logf        func(string, ...any)
	logDiffLine func(string)
	traceID     func(http.Header) string
	every       time.Duration
	process     string
	slots       chan struct{}
	inflight    sync.WaitGroup
	readWG      sync.WaitGroup
	answerWait  time.Duration
	cache       *heartbeatRowCache

	// Lock order for heartbeats: flushMu before mu, and flushMu before lineMu.
	// cache.mu and lineMu are leaf locks never held across network or store I/O.
	flushMu     sync.Mutex
	flushedLast bool

	mu     sync.Mutex
	period heartbeatTally
	totals map[string]int64
	// heldBack counts the ends of heartbeats the edge would have answered but
	// for their id (step 14's held-back hundredth). They stay in totals too.
	heldBack map[string]int64

	// ended, if set, notifies tests of each heartbeat's recorded outcome.
	ended func(number int64, authID string, seq int64, end, diffClass string)
	// beforeSlotRelease and compareDone, if set, let tests coordinate with a
	// comparison goroutine's deferred slot release and exit.
	beforeSlotRelease func()
	compareDone       func()

	// The difference lines, and at shutdown the final period and last=1 totals
	// lines queued behind them, are written in queued order by one goroutine,
	// so last=1 comes after every difference line and nothing comes after it.
	// The minute's two count lines are written by the minute worker itself
	// (flush), which has returned before the last=1 pair is queued.
	lineMu      sync.Mutex
	lineDone    chan struct{}
	finalDone   chan struct{}
	lineQueue   []heartbeatLine
	diffQueued  int
	lineWriting bool
	finalQueued bool
	// shutdownCtx is the shutdown's context, set as WaitHeartbeats begins,
	// before it waits for anything: once it has ended, the writer starts no
	// further difference line.
	shutdownCtx context.Context
}

type heartbeatLineKind uint8

const (
	heartbeatLineDiff heartbeatLineKind = iota
	heartbeatLineFinal
)

type heartbeatLine struct {
	kind heartbeatLineKind
	text string
}

func newHeartbeats(cfg HeartbeatConfig, clock func() time.Time, logf func(string, ...any),
	every time.Duration) (*heartbeats, error) {
	if cfg.AtOnce < 0 {
		return nil, fmt.Errorf("edge: heartbeats AtOnce %d must not be negative", cfg.AtOnce)
	}
	if cfg.AtOnce == 0 {
		cfg.AtOnce = defaultHeartbeatAtOnce
	}
	if cfg.ReadWithin < 0 {
		return nil, fmt.Errorf("edge: heartbeats ReadWithin %v must not be negative", cfg.ReadWithin)
	}
	if cfg.ReadWithin == 0 {
		cfg.ReadWithin = defaultHeartbeatReadWithin
	}
	if cfg.CacheSize < 0 {
		return nil, fmt.Errorf("edge: heartbeats CacheSize %d must not be negative", cfg.CacheSize)
	}
	if cfg.CacheSize == 0 {
		cfg.CacheSize = defaultHeartbeatCacheSize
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
	return &heartbeats{
		cfg:         cfg,
		clock:       clock,
		logf:        logf,
		logDiffLine: logDiffLine,
		traceID:     cloudTraceID,
		every:       every,
		process:     hex.EncodeToString(proc[:]),
		slots:       make(chan struct{}, cfg.AtOnce),
		answerWait:  heartbeatAnswerWait,
		cache:       newHeartbeatRowCache(cfg.CacheSize),
		period:      newHeartbeatTally(),
		totals:      map[string]int64{},
		heldBack:    map[string]int64{},
	}, nil
}

type heartbeatReq struct {
	h        *heartbeats
	number   int64
	heldBack bool
	once     sync.Once
}

func (h *heartbeats) beginRequest() *heartbeatReq {
	h.inflight.Add(1)
	h.mu.Lock()
	h.period.arrived++
	h.totals["arrived"]++
	number := h.totals["arrived"]
	h.mu.Unlock()
	return &heartbeatReq{h: h, number: number}
}

func (r *heartbeatReq) finish(authID string, seq int64, end, diffClass string) {
	r.finishWithReason(authID, seq, end, diffClass, "")
}

func (r *heartbeatReq) finishWithReason(authID string, seq int64, end, diffClass, extraReason string) {
	r.once.Do(func() {
		if authID == "" {
			authID = "-"
		}
		r.h.recordEnd(end, diffClass, extraReason, r.heldBack)
		if r.h.ended != nil {
			r.h.ended(r.number, authID, seq, end, diffClass)
		}
	})
}

func (h *heartbeats) startWriterLocked() {
	if !h.lineWriting {
		h.lineWriting = true
		h.lineDone = make(chan struct{})
		go h.writeLines(h.lineDone)
	}
}

func (h *heartbeats) writeDiffLine(line string) {
	h.lineMu.Lock()
	defer h.lineMu.Unlock()
	if h.finalQueued || h.diffQueued >= maxHeartbeatLineQueued {
		return
	}
	h.lineQueue = append(h.lineQueue, heartbeatLine{kind: heartbeatLineDiff, text: line})
	h.diffQueued++
	h.startWriterLocked()
}

func (h *heartbeats) writeLines(done chan struct{}) {
	for {
		h.lineMu.Lock()
		// The writer itself reads the shutdown's context before it takes each
		// difference line, so none is started once it has ended.
		for len(h.lineQueue) > 0 && h.lineQueue[0].kind == heartbeatLineDiff &&
			h.shutdownCtx != nil && h.shutdownCtx.Err() != nil {
			h.lineQueue[0] = heartbeatLine{}
			h.lineQueue = h.lineQueue[1:]
			h.diffQueued--
		}
		if len(h.lineQueue) == 0 {
			h.lineQueue = nil
			h.lineWriting = false
			close(done)
			h.lineMu.Unlock()
			return
		}
		item := h.lineQueue[0]
		h.lineQueue[0] = heartbeatLine{}
		h.lineQueue = h.lineQueue[1:]
		if item.kind == heartbeatLineDiff {
			h.diffQueued--
		}
		h.lineMu.Unlock()
		if item.kind == heartbeatLineDiff {
			h.logDiffLine(item.text)
		} else {
			h.logf("%s", item.text)
		}
	}
}

func (h *heartbeats) waitLines(ctx context.Context) {
	h.lineMu.Lock()
	var done <-chan struct{}
	if h.lineWriting {
		done = h.lineDone
	}
	h.lineMu.Unlock()
	if done == nil {
		return
	}
	select {
	case <-done:
	case <-ctx.Done():
	}
}

func (h *heartbeats) recordEnd(end, diffClass, extraReason string, heldBack bool) {
	head, rest, hasDot := strings.Cut(end, ".")
	h.mu.Lock()
	defer h.mu.Unlock()
	h.period.ends[head]++
	if head == "answered" {
		h.period.answered++
	}
	if diffClass != "" {
		if _, exists := h.period.diffs[diffClass]; !exists && len(h.period.diffs) >= maxHeartbeatReasons {
			h.period.diffs["other"]++
		} else {
			h.period.diffs[diffClass]++
		}
	}
	addReason := func(reason string) {
		if _, exists := h.period.reasons[reason]; !exists && len(h.period.reasons) >= maxHeartbeatReasons {
			h.period.reasons["other"]++
		} else {
			h.period.reasons[reason]++
		}
	}
	if hasDot {
		addReason(rest)
	}
	if extraReason != "" {
		addReason(extraReason)
	}
	word := end
	if _, exists := h.totals[word]; hasDot && !exists && len(h.totals) >= maxHeartbeatReasons {
		word = head + ".other"
	}
	h.totals[word]++
	if heldBack {
		h.heldBack[word]++
	}
}

func (h *heartbeats) acquireSlot() *heartbeatSlot {
	select {
	case h.slots <- struct{}{}:
		sl := &heartbeatSlot{h: h}
		sl.left.Store(1)
		return sl
	default:
		return nil
	}
}

type heartbeatSlot struct {
	h    *heartbeats
	left atomic.Int32
}

func (sl *heartbeatSlot) add() { sl.left.Add(1) }

func (sl *heartbeatSlot) release() {
	if sl != nil && sl.left.Add(-1) == 0 {
		<-sl.h.slots
	}
}

func (h *heartbeats) run(ctx context.Context) {
	ticker := time.NewTicker(h.every)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if ctx.Err() != nil {
				return
			}
			h.cache.sweepExpired(h.clock())
			h.flush(false)
		}
	}
}

// WaitHeartbeats waits for every heartbeat comparison that arrived to end and
// every in-flight row read to unwind, then queues the final period and last=1
// totals lines behind everything already queued on the one line writer and
// waits for the writer to write them. Once ctx has ended, whenever that is, the
// writer starts no further difference line (their counts are already in the
// totals) and writes the final two next. The wait for them has no other
// bound, as the settles' final lines written just before have none
// (WaitSettles): a sink that never returns holds the process until the unit's
// stop timeout ends it (TimeoutStopSec in infra/fastpath_node_startup.sh.tftpl).
// Called at shutdown after handlers and Run have returned, before the store closes.
func (e *Edge) WaitHeartbeats(ctx context.Context) {
	if h := e.heartbeats; h != nil {
		if ctx == nil {
			ctx = context.Background()
		}
		h.lineMu.Lock()
		if h.shutdownCtx == nil {
			h.shutdownCtx = ctx
		}
		h.lineMu.Unlock()
		h.inflight.Wait()
		h.readWG.Wait()
		if done := h.enqueueFinal(ctx); done != nil {
			<-done
		}
	}
}

// snapshot takes the period's counts, which start again, and the totals, which
// are whole in every line, under the lock that a count takes, and makes their
// two lines. Called with flushMu held.
func (h *heartbeats) snapshot(ended int) (periodLine, totalLine string) {
	h.mu.Lock()
	p := h.period
	h.period = newHeartbeatTally()
	at := h.clock().UnixMilli()
	totals := jsonOf(h.totals)
	heldBack := jsonOf(h.heldBack)
	h.mu.Unlock()
	periodLine = fmt.Sprintf("fastpath edge heartbeats: arrived=%d answered=%d ends=%s diffs=%s reasons=%s",
		p.arrived, p.answered, jsonOf(p.ends), jsonOf(p.diffs), jsonOf(p.reasons))
	totalLine = fmt.Sprintf(heartbeatsTotalPrefix+"process=%s last=%d at_ms=%d totals=%s held_back=%s",
		h.process, ended, at, totals, heldBack)
	return periodLine, totalLine
}

// enqueueFinal queues the final period and last=1 totals lines once, behind
// every line already queued, and returns the channel that closes once the
// writer has written them. No line is queued after them. Once the shutdown's
// context (WaitHeartbeats's, or else ctx) has ended, the writer skips the
// difference lines still queued.
func (h *heartbeats) enqueueFinal(ctx context.Context) <-chan struct{} {
	h.flushMu.Lock()
	defer h.flushMu.Unlock()
	if h.flushedLast {
		h.lineMu.Lock()
		done := h.finalDone
		h.lineMu.Unlock()
		return done
	}
	h.flushedLast = true
	periodLine, totalLine := h.snapshot(1)
	h.lineMu.Lock()
	defer h.lineMu.Unlock()
	h.finalQueued = true
	if h.shutdownCtx == nil {
		h.shutdownCtx = ctx
	}
	h.lineQueue = append(h.lineQueue,
		heartbeatLine{kind: heartbeatLineFinal, text: periodLine},
		heartbeatLine{kind: heartbeatLineFinal, text: totalLine},
	)
	h.startWriterLocked()
	h.finalDone = h.lineDone
	return h.lineDone
}

// flush writes the period's counts and the totals. The minute's flush writes
// them from the minute worker itself, as the settles' does, so a slow journal
// holds that worker and no periodic lines pile up; once the last=1 pair is
// queued it writes nothing. flush(true) queues the final pair (enqueueFinal).
func (h *heartbeats) flush(last bool) {
	if last {
		h.enqueueFinal(context.Background())
		return
	}
	h.flushMu.Lock()
	defer h.flushMu.Unlock()
	if h.flushedLast {
		return
	}
	periodLine, totalLine := h.snapshot(0)
	h.logf("%s", periodLine)
	h.logf("%s", totalLine)
}

// cloudTraceID extracts the 32-hex lowercase Cloud Trace id as Python's
// routes/internal/_shared.py cloud_trace_id does, ignoring headers listed as
// hop-by-hop in Connection, or returns "-" when absent or invalid.
func cloudTraceID(h http.Header) string {
	for _, spec := range []struct {
		header  string
		pattern *regexp.Regexp
	}{
		{"X-Cloud-Trace-Context", cloudTraceContextPattern},
		{"Traceparent", traceparentPattern},
	} {
		raw := trimPythonSpace(forPython(h, spec.header))
		if raw == "" {
			continue
		}
		m := spec.pattern.FindStringSubmatch(raw)
		if len(m) == 2 && strings.Trim(m[1], "0") != "" {
			return strings.ToLower(m[1])
		}
	}
	return "-"
}

func asciiLower(s string) string {
	b := []byte(s)
	for i, c := range b {
		if 'A' <= c && c <= 'Z' {
			b[i] = c + ('a' - 'A')
		}
	}
	return string(b)
}

// fastapiParsesJSON matches FastAPI 0.163.1's request body media-type check
// (fastapi/routing.py get_request_handler with default strict_content_type=True
// and stdlib email.message.Message.get_content_type): Content-Type as seen by
// Python (first value, honoring Connection hop-by-hop removal) must be
// non-empty, and after taking the substring before the first ';', stripping
// Python Latin-1 whitespace, and lowercasing ASCII, must have exactly one '/',
// maintype "application", and subtype "json" or ending in "+json".
func fastapiParsesJSON(h http.Header) bool {
	ct := forPython(h, "Content-Type")
	if ct == "" {
		return false
	}
	head, _, _ := strings.Cut(ct, ";")
	ctype := asciiLower(trimPythonSpace(head))
	if strings.Count(ctype, "/") != 1 {
		return false
	}
	maintype, subtype, _ := strings.Cut(ctype, "/")
	return maintype == "application" && (subtype == "json" || strings.HasSuffix(subtype, "+json"))
}

// handleHeartbeat handles POST /internal/gateway/heartbeat with the internal
// token when Config.Heartbeats is set. It returns false when the policy has no
// fastpath_edge_heartbeats member so ServeHTTP takes the pre-step-13 path
// unchanged. When no answer controls are active or no admitter is bound, it
// never buffers the request ahead of passing it on: the body streams to Python
// through settleBodyTap while the edge copies a bounded slice for comparison.
// When answer controls are active and an admitter is bound, it reads the body
// and answers second-marked heartbeats whose workspace AnswersHeartbeats names
// (outside step 14's held-back hundredth), passing everything else to Python.
func (e *Edge) handleHeartbeat(w http.ResponseWriter, r *http.Request, pass *passTrace) bool {
	h := e.heartbeats
	at := e.cfg.Clock()
	hp := e.heldPolicy()
	var pol *routingsnapshot.EdgePolicy
	if hp != nil && hp.freshAt(at) {
		pol = hp.policy
	}
	hbRules, hasRules := pol.HeartbeatRules()
	if !hasRules {
		req := h.beginRequest()
		req.finish("-", 0, "passed.no_rules", "")
		h.inflight.Done()
		return false
	}

	hasBoot := len(r.Header.Values(BootHeader)) > 0 && !listedAsHopByHop(r.Header, BootHeader)
	proxyVerdict := Absent
	if hasBoot {
		proxyVerdict = Unchecked
	}

	req := h.beginRequest()
	handedOff := false
	var slot *heartbeatSlot
	defer func() {
		if !handedOff {
			req.finish("-", 0, "failed.panic", "")
		}
		if slot != nil {
			slot.release()
		}
		if !handedOff {
			h.inflight.Done()
		}
	}()

	if r.ContentLength > maxBody {
		defer req.finish("-", 0, "failed.body", "")
		e.forward(w, r.WithContext(context.WithValue(r.Context(), verdictKey{}, proxyVerdict)), pass)
		return true
	}

	if !fastapiParsesJSON(r.Header) {
		defer req.finish("-", 0, "passed.content_type", "")
		e.forward(w, r.WithContext(context.WithValue(r.Context(), verdictKey{}, proxyVerdict)), pass)
		return true
	}

	slot = h.acquireSlot()
	if slot == nil {
		defer req.finish("-", 0, "failed.busy", "")
		busy := &heartbeatBusy{}
		ctx := context.WithValue(r.Context(), verdictKey{}, proxyVerdict)
		ctx = context.WithValue(ctx, heartbeatBusyKey{}, busy)
		e.forward(w, r.WithContext(ctx), pass)
		if !busy.observed.Load() {
			h.cache.forgetAll()
		}
		return true
	}

	if hbRules.AnswerWorkspaces != nil || hbRules.AnswerPercent != nil {
		if admitter := e.Admitter(); admitter != nil {
			return e.handleHeartbeatAnswer(w, r, pass, hp, pol, admitter, hasBoot, proxyVerdict, req, &slot, &handedOff)
		}
	}

	var bootHeaders []string
	if hasBoot {
		bootHeaders = slices.Clone(r.Header.Values(BootHeader))
	}
	path := r.URL.Path
	if path == "" {
		path = "/"
	}
	// Propagate client disconnect cancellation while proxying, but detach on
	// clean ServeHTTP return so net/http.Server's post-handler context cancel
	// does not abort a comparison that already received Python's response.
	jobCtx, cancelJob := context.WithCancel(context.WithoutCancel(r.Context()))
	stopReqCancel := context.AfterFunc(r.Context(), cancelJob)

	hs := e.heldSnapshot()
	job := &heartbeatJob{
		ctx:         jobCtx,
		cancel:      cancelJob,
		arrivedAt:   at,
		edge:        e,
		method:      r.Method,
		path:        path,
		hasBoot:     hasBoot,
		bootHeaders: bootHeaders,
		policy:      hp,
		pol:         pol,
		snapshot:    hs,
		traceID:     h.traceID(r.Header),
		req:         req,
		slot:        slot,
		answer:      make(chan heartbeatAnswer, 1),
	}

	ctx := context.WithValue(r.Context(), verdictKey{}, proxyVerdict)
	ctx = context.WithValue(ctx, heartbeatJobKey{}, job)
	out := r.Clone(ctx)

	if r.ContentLength == 0 || r.Body == nil || r.Body == http.NoBody {
		slot.add()
		handedOff = true
		go h.compare(job)
		defer func() {
			if r.Context().Err() != nil || !stopReqCancel() {
				cancelJob()
			}
			job.deliver(heartbeatAnswer{missing: true})
		}()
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
			go h.compare(job)
		},
	}
	out.Body = tap
	defer func() {
		if r.Context().Err() != nil || !stopReqCancel() {
			cancelJob()
		}
		job.deliver(heartbeatAnswer{missing: true})
		started, over, failed := tap.finishProxy()
		if started {
			handedOff = true
			return
		}
		cancelJob()
		job.abandon()
		if over || failed {
			req.finish("-", 0, "failed.body", "")
		} else {
			req.finish("-", 0, "unanswered", "")
		}
	}()
	e.forward(w, out, pass)
	return true
}

type heartbeatBusyKey struct{}

// heartbeatBusy is a heartbeat passed to Python with no comparison slot free.
// The edge reads nothing of its body. Python's status alone is observed.
type heartbeatBusy struct {
	observed atomic.Bool
}

// observeBusyStatus takes Python's status for a heartbeat on the busy path,
// without reading or buffering the response body. Any answer that is not an
// accept drops every cached row and invalidates every read in progress: the
// edge did not read which authorization the heartbeat names, and the cache
// only saves reads, which the comparison slots bound.
func (h *heartbeats) observeBusyStatus(status int, b *heartbeatBusy) {
	if b == nil {
		return
	}
	b.observed.Store(true)
	if status != http.StatusOK {
		h.cache.forgetAll()
	}
}

func safeHeartbeatParse(body []byte) (parsed *edgeheartbeat.Request, panicked bool) {
	defer func() {
		if recover() != nil {
			parsed, panicked = nil, true
		}
	}()
	req, err := edgeheartbeat.ParseRequest(body)
	if err != nil {
		return nil, false
	}
	return req, false
}

func heartbeatRequestID(h http.Header) string {
	if id, ok := edgeheartbeat.EchoRequestID(forPython(h, "X-Request-Id")); ok {
		return id
	}
	var b [16]byte
	_, _ = rand.Read(b[:])
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	return hex.EncodeToString(b[:])
}

func writeHeartbeatAnswer(w http.ResponseWriter, reqHeader http.Header, rep edgeheartbeat.Reply) bool {
	rep.WriteHeaders(w.Header(), heartbeatRequestID(reqHeader))
	w.WriteHeader(rep.Status)
	n, err := w.Write(rep.Body)
	if err != nil || n < len(rep.Body) {
		return false
	}
	if err := http.NewResponseController(w).Flush(); err != nil && !errors.Is(err, http.ErrNotSupported) {
		return false
	}
	return true
}

// readHeartbeatBody reads up to limit+1 bytes of r.Body within timeout,
// matching Python's total upload deadline on RequestBodyLimitMiddleware.
func readHeartbeatBody(w http.ResponseWriter, r *http.Request, limit int64, timeout time.Duration) (body []byte, timedOut bool, err error) {
	if r.Body == nil || r.Body == http.NoBody {
		return nil, false, nil
	}
	deadline := time.Now().Add(timeout)
	rc := http.NewResponseController(w)
	if dlErr := rc.SetReadDeadline(deadline); dlErr == nil {
		body, err = io.ReadAll(io.LimitReader(r.Body, limit+1))
		if err != nil {
			var netErr net.Error
			if errors.Is(err, os.ErrDeadlineExceeded) || (errors.As(err, &netErr) && netErr.Timeout()) {
				return nil, true, err
			}
			_ = rc.SetReadDeadline(time.Time{})
			return nil, false, err
		}
		_ = rc.SetReadDeadline(time.Time{})
		return body, false, nil
	}
	// Fall back to closing r.Body on timeout when w does not support SetReadDeadline.
	var (
		mu      sync.Mutex
		done    bool
		expired bool
	)
	timer := time.AfterFunc(timeout, func() {
		mu.Lock()
		if !done {
			expired = true
			_ = r.Body.Close()
		}
		mu.Unlock()
	})
	body, err = io.ReadAll(io.LimitReader(r.Body, limit+1))
	mu.Lock()
	done = true
	wasExpired := expired
	mu.Unlock()
	timer.Stop()
	if wasExpired {
		if err == nil {
			err = os.ErrDeadlineExceeded
		}
		return nil, true, err
	}
	if err != nil {
		return nil, false, err
	}
	return body, false, nil
}

func (e *Edge) forwardHeartbeatBody(w http.ResponseWriter, r *http.Request, ctx context.Context, body []byte, pass *passTrace) {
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

// passObservedHeartbeat drops any cached row for authID before forwarding body
// to Python and observes Python's reply so a row reloaded concurrently is also
// evicted on a terminal, missing, retryable, or failed outcome.
func (e *Edge) passObservedHeartbeat(
	w http.ResponseWriter,
	r *http.Request,
	body []byte,
	pass *passTrace,
	req *heartbeatReq,
	authID string,
	seq int64,
	verdict Verdict,
	diffClass string,
	end string,
) bool {
	h := e.heartbeats
	h.cache.forget(authID)
	defer req.finish(authID, seq, end, diffClass)
	obsJob := &heartbeatJob{answer: make(chan heartbeatAnswer, 1)}
	defer func() {
		obsJob.deliver(heartbeatAnswer{missing: true})
		h.forgetRowFromAnswer(<-obsJob.answer, authID)
	}()
	ctx := context.WithValue(r.Context(), verdictKey{}, verdict)
	ctx = context.WithValue(ctx, heartbeatJobKey{}, obsJob)
	e.forwardHeartbeatBody(w, r, ctx, body, pass)
	return true
}

func (e *Edge) compareBufferedHeartbeat(
	w http.ResponseWriter,
	r *http.Request,
	pass *passTrace,
	at time.Time,
	body []byte,
	hasBoot bool,
	bootHeaders []string,
	path string,
	proxyVerdict Verdict,
	hp *heldPolicy,
	pol *routingsnapshot.EdgePolicy,
	hs *held,
	req *heartbeatReq,
	slot *heartbeatSlot,
	handedOff *bool,
	preParsed *edgeheartbeat.Request,
	preRowLoaded bool,
	preRow *edgeheartbeat.Row,
	preRawRow store.SettleRow,
	preRowFound bool,
	preRowStatus edgeheartbeat.RowStatus,
	preRowFromCache bool,
	preRowErr error,
	preRowCanceled bool,
) {
	h := e.heartbeats
	jobCtx, cancelJob := context.WithCancel(context.WithoutCancel(r.Context()))
	stopReqCancel := context.AfterFunc(r.Context(), cancelJob)
	job := &heartbeatJob{
		ctx:             jobCtx,
		cancel:          cancelJob,
		arrivedAt:       at,
		edge:            e,
		method:          r.Method,
		path:            path,
		hasBoot:         hasBoot,
		bootHeaders:     bootHeaders,
		body:            body,
		preParsed:       preParsed,
		preRowLoaded:    preRowLoaded,
		preRow:          preRow,
		preRawRow:       preRawRow,
		preRowFound:     preRowFound,
		preRowStatus:    preRowStatus,
		preRowFromCache: preRowFromCache,
		preRowErr:       preRowErr,
		preRowCanceled:  preRowCanceled,
		policy:          hp,
		pol:             pol,
		snapshot:        hs,
		traceID:         h.traceID(r.Header),
		req:             req,
		slot:            slot,
		answer:          make(chan heartbeatAnswer, 1),
	}
	slot.add()
	*handedOff = true
	go h.compare(job)
	defer func() {
		if r.Context().Err() != nil || !stopReqCancel() {
			cancelJob()
		}
		job.deliver(heartbeatAnswer{missing: true})
	}()
	ctx := context.WithValue(r.Context(), verdictKey{}, proxyVerdict)
	ctx = context.WithValue(ctx, heartbeatJobKey{}, job)
	var busy *heartbeatBusy
	if preParsed == nil {
		// The edge could not identify the authorization, so drop cached rows on
		// any non-accept or unobserved response as the busy path does.
		busy = &heartbeatBusy{}
		ctx = context.WithValue(ctx, heartbeatBusyKey{}, busy)
	}
	e.forwardHeartbeatBody(w, r, ctx, body, pass)
	if busy != nil && !busy.observed.Load() {
		h.cache.forgetAll()
	}
}

func (e *Edge) handleHeartbeatAnswer(
	w http.ResponseWriter,
	r *http.Request,
	pass *passTrace,
	hp *heldPolicy,
	pol *routingsnapshot.EdgePolicy,
	admitter Admitter,
	hasBoot bool,
	proxyVerdict Verdict,
	req *heartbeatReq,
	slot **heartbeatSlot,
	handedOff *bool,
) bool {
	h := e.heartbeats
	if r.ContentLength > maxHeartbeatBody {
		(*slot).release()
		*slot = nil
		defer req.finish("-", 0, "failed.body", "")
		busy := &heartbeatBusy{}
		ctx := context.WithValue(r.Context(), verdictKey{}, proxyVerdict)
		ctx = context.WithValue(ctx, heartbeatBusyKey{}, busy)
		e.forward(w, r.WithContext(ctx), pass)
		if !busy.observed.Load() {
			h.cache.forgetAll()
		}
		return true
	}
	body, timedOut, err := readHeartbeatBody(w, r, maxHeartbeatBody, heartbeatBodyReadTimeout)
	if timedOut || err != nil {
		(*slot).release()
		*slot = nil
		if timedOut {
			if rep, rerr := edgeheartbeat.ErrorReply(
				http.StatusRequestTimeout, "Request body timed out", heartbeatBadRequestType, true,
			); rerr == nil {
				writeHeartbeatAnswer(w, r.Header, rep)
			}
			req.finish("-", 0, "failed.body", "")
			return true
		}
		if rep, rerr := edgeheartbeat.ErrorReply(
			http.StatusBadRequest, "The request body could not be read", heartbeatBadRequestType, false,
		); rerr == nil {
			writeHeartbeatAnswer(w, r.Header, rep)
		}
		req.finish("-", 0, "failed.body", "")
		return true
	}
	if len(body) > maxHeartbeatBody {
		(*slot).release()
		*slot = nil
		defer req.finish("-", 0, "failed.body", "")
		busy := &heartbeatBusy{}
		ctx := context.WithValue(r.Context(), verdictKey{}, proxyVerdict)
		ctx = context.WithValue(ctx, heartbeatBusyKey{}, busy)
		out := r.Clone(ctx)
		out.Body = io.NopCloser(io.MultiReader(bytes.NewReader(body), r.Body))
		e.forward(w, out, pass)
		if !busy.observed.Load() {
			h.cache.forgetAll()
		}
		return true
	}
	// Read the clock after the full body arrives so a policy or snapshot that
	// expired in transit counts as expired.
	at := e.cfg.Clock()
	hs := e.heldSnapshot()

	var bootHeaders []string
	if hasBoot {
		bootHeaders = slices.Clone(r.Header.Values(BootHeader))
	}
	path := r.URL.Path
	if path == "" {
		path = "/"
	}

	parsed, panicked := safeHeartbeatParse(body)
	if panicked {
		defer req.finish("-", 0, "failed.panic", "")
		busy := &heartbeatBusy{}
		ctx := context.WithValue(r.Context(), verdictKey{}, proxyVerdict)
		ctx = context.WithValue(ctx, heartbeatBusyKey{}, busy)
		e.forwardHeartbeatBody(w, r, ctx, body, pass)
		if !busy.observed.Load() {
			h.cache.forgetAll()
		}
		return true
	}
	if parsed == nil {
		e.compareBufferedHeartbeat(
			w, r, pass, at, body, hasBoot, bootHeaders, path, proxyVerdict,
			hp, pol, hs, req, *slot, handedOff,
			nil, false, nil, store.SettleRow{}, false, 0, false, nil, false,
		)
		return true
	}

	authID := parsed.AuthorizationID
	var seq int64
	if parsed.Seq.IsInt64() {
		seq = parsed.Seq.Int64()
	}
	if !hp.freshAt(at) || pol.AsyncSettle == nil {
		return e.passObservedHeartbeat(w, r, body, pass, req, authID, seq, proxyVerdict, "", "passed.no_rules")
	}

	row, rawRow, found, rowStatus, fromCache, readErr := h.loadRow(r.Context(), authID, pol.AnswersHeartbeats)
	if !hp.freshAt(e.cfg.Clock()) {
		return e.passObservedHeartbeat(w, r, body, pass, req, authID, seq, proxyVerdict, "", "passed.no_rules")
	}
	if found && rowStatus == edgeheartbeat.RowOK && row.Settled {
		h.cache.forget(authID)
	}
	eligible := readErr == nil && found && rowStatus == edgeheartbeat.RowOK && !row.Settled && pol.AnswersHeartbeats(row.WorkspaceID)
	if eligible && !marks.HeldBack(authID, marks.StepHeartbeatAnswers) {
		if row.Admission == "" {
			upgraded, st := edgeheartbeat.ParseRowForAnswer(rawRow)
			if st != edgeheartbeat.RowOK || upgraded == nil {
				return e.passObservedHeartbeat(w, r, body, pass, req, authID, seq, proxyVerdict, "", "passed.row_unreadable")
			}
			h.cache.upgrade(authID, row, upgraded)
			row = upgraded
		}
		reply, answered, seenVerdict, end, diffClass := h.answer(
			r.Context(), e, r.Method, path, body, hasBoot, bootHeaders, h.traceID(r.Header), parsed, row, fromCache, hp, pol, hs, admitter,
		)
		if answered {
			if reply.Status >= http.StatusInternalServerError {
				h.cache.forget(authID)
			}
			(*slot).release()
			*slot = nil
			if !writeHeartbeatAnswer(w, r.Header, reply) {
				h.cache.forget(authID)
				req.finish(authID, seq, "unwritten", "")
				return true
			}
			req.finish(authID, seq, end, "")
			return true
		}
		return e.passObservedHeartbeat(w, r, body, pass, req, authID, seq, seenVerdict, diffClass, end)
	}
	if eligible {
		req.heldBack = true
	}
	preCanceled := readErr != nil && r.Context().Err() != nil
	e.compareBufferedHeartbeat(
		w, r, pass, at, body, hasBoot, bootHeaders, path, proxyVerdict,
		hp, pol, hs, req, *slot, handedOff,
		parsed, true, row, rawRow, found, rowStatus, fromCache, readErr, preCanceled,
	)
	return true
}

// mayAnswerHeartbeat reports whether the policy installed at now still permits
// answering a heartbeat for workspaceID under the switches that produced the
// verdict.
func (e *Edge) mayAnswerHeartbeat(now time.Time, workspaceID string, heartbeatEnabled, typedRecords bool) bool {
	cur := e.heldPolicy()
	return cur.freshAt(now) &&
		cur.policy.AnswersHeartbeats(workspaceID) &&
		cur.policy.StageD.HeartbeatEnabled == heartbeatEnabled &&
		cur.policy.AsyncSettle != nil &&
		cur.policy.AsyncSettle.TypedRecords == typedRecords
}

// answer evaluates a second-marked heartbeat on the request path and asks the
// lease owner when pre-owner checks accept. answered is true when the edge
// writes reply directly to the caller; otherwise the caller forgets the cached
// row and forwards the request to Python with seenVerdict.
func (h *heartbeats) answer(
	ctx context.Context,
	e *Edge,
	method string,
	path string,
	body []byte,
	hasBoot bool,
	bootHeaders []string,
	traceID string,
	parsed *edgeheartbeat.Request,
	row *edgeheartbeat.Row,
	fromCache bool,
	hp *heldPolicy,
	pol *routingsnapshot.EdgePolicy,
	hs *held,
	admitter Admitter,
) (reply edgeheartbeat.Reply, answered bool, seenVerdict Verdict, end, diffClass string) {
	seenVerdict = Absent
	if hasBoot {
		seenVerdict = Unchecked
	}
	defer func() {
		if recover() != nil {
			reply, answered, end, diffClass = edgeheartbeat.Reply{}, false, "failed.panic", ""
		}
	}()

	if !pol.StageD.HeartbeatEnabled {
		if !e.mayAnswerHeartbeat(e.cfg.Clock(), row.WorkspaceID, false, pol.AsyncSettle.TypedRecords) {
			return edgeheartbeat.Reply{}, false, seenVerdict, "passed.no_rules", ""
		}
		rep, err := edgeheartbeat.RefusalReply(http.StatusServiceUnavailable, edgeheartbeat.ReasonHeartbeatsDisabled, "")
		if err != nil {
			return edgeheartbeat.Reply{}, false, seenVerdict, "failed.panic", ""
		}
		return rep, true, seenVerdict, "answered." + edgeheartbeat.ReasonHeartbeatsDisabled, ""
	}

	seen := BootSeen{Verdict: Absent}
	if hasBoot {
		if printableASCII(path) {
			seen = e.verdictOf(ctx, bootHeaders, method, path, body)
		} else {
			seen = BootSeen{Verdict: Unchecked}
		}
	}
	seenVerdict = seen.Verdict

	now := e.cfg.Clock()
	if !hp.freshAt(now) {
		return edgeheartbeat.Reply{}, false, seenVerdict, "passed.no_rules", ""
	}
	// A missing boot may be a cached negative lookup from before registration;
	// Python reads the boot table afresh, so never answer 401 locally.
	if hasBoot && seen.Verdict == Invalid && seen.Kid != "" && !seen.Found {
		return edgeheartbeat.Reply{}, false, seenVerdict, "passed.boot_missing", ""
	}

	var snap *routingsnapshot.Snapshot
	if hs.freshAt(now) {
		snap = hs.snapshot
	}
	if snap == nil {
		return edgeheartbeat.Reply{}, false, seenVerdict, "passed.no_snapshot", ""
	}

	lookup := func(endpointID string) (string, string, bool) {
		ep, ok := snap.Endpoint(endpointID)
		if !ok {
			return "", "", false
		}
		return ep.Provider, ep.ModelID, true
	}
	env := edgeheartbeat.Env{
		HeartbeatEnabled: pol.StageD.HeartbeatEnabled,
		TypedRecords:     pol.AsyncSettle.TypedRecords,
		Lookup:           lookup,
	}
	verdict, passCause := edgeheartbeat.EvaluatePreOwner(parsed, row, true, bootCheckOf(seen), env)
	if passCause != edgeheartbeat.PassNone {
		return edgeheartbeat.Reply{}, false, seenVerdict, "passed." + string(passCause), ""
	}
	if !verdict.Accepted {
		if fromCache && verdict.NeedsOpenRow {
			return edgeheartbeat.Reply{}, false, seenVerdict, "passed.cached_refusal", ""
		}
		now = e.cfg.Clock()
		if !e.mayAnswerHeartbeat(now, row.WorkspaceID, env.HeartbeatEnabled, env.TypedRecords) {
			return edgeheartbeat.Reply{}, false, seenVerdict, "passed.no_rules", ""
		}
		rep, err := edgeheartbeat.RefusalReply(verdict.Status, verdict.Reason, "python")
		if err != nil {
			return edgeheartbeat.Reply{}, false, seenVerdict, "failed.panic", ""
		}
		return rep, true, seenVerdict, "answered." + verdict.Reason, ""
	}

	hbReq, err := edgeheartbeat.OwnerHeartbeat(parsed, row, verdict)
	if err != nil {
		return edgeheartbeat.Reply{}, false, seenVerdict, "failed.panic", ""
	}
	now = e.cfg.Clock()
	// Check the policy installed now so a withdrawal of answering permission or
	// a switch change takes effect before the edge asks the owner.
	if !e.mayAnswerHeartbeat(now, row.WorkspaceID, env.HeartbeatEnabled, env.TypedRecords) {
		return edgeheartbeat.Reply{}, false, seenVerdict, "passed.no_rules", ""
	}
	ans := admitter.Heartbeat(ctx, hbReq)
	// Apply Python's owner-hold consistency checks (gateway.py and
	// fastpath_frontdoor._read_hold) so any answer Python would discard or log
	// as a divergence passes to Python instead of being answered locally.
	switch ans.Status {
	case frontdoor.Accepted:
		minBefore := int64(1)
		if verdict.Seq == 1 {
			minBefore = 0
		}
		if ans.Deadline.IsZero() ||
			ans.Hold == nil ||
			ans.Hold.Rule != "" ||
			ans.Hold.Before < minBefore ||
			ans.Hold.Before > verdict.Seq ||
			ans.Hold.Counts == nil ||
			hbReq.Counts == nil ||
			*ans.Hold.Counts != *hbReq.Counts ||
			ans.Hold.Endpoint != hbReq.Endpoint {
			h.logOwnerDiff(parsed.AuthorizationID, verdict.Seq, verdict, ans, traceID)
			return edgeheartbeat.Reply{}, false, seenVerdict, "asked.accepted", hbDiffOwnerAccepted
		}
		rep, err := edgeheartbeat.AcceptReply(verdict.Seq, ans.Deadline.UnixMilli(), verdict.CapMicro, verdict.RunningMicro)
		if err != nil {
			return edgeheartbeat.Reply{}, false, seenVerdict, "failed.panic", ""
		}
		if ans.Hold.Before == verdict.Seq {
			return rep, true, seenVerdict, "answered.replay", ""
		}
		return rep, true, seenVerdict, "answered.accepted", ""
	case frontdoor.Stale:
		if ans.Hold == nil ||
			ans.Hold.Counts != nil ||
			ans.Hold.Endpoint != "" ||
			ans.Hold.Rule != ownerRuleStaleSeq ||
			ans.Hold.Before < max(int64(1), verdict.Seq) {
			h.logOwnerDiff(parsed.AuthorizationID, verdict.Seq, verdict, ans, traceID)
			return edgeheartbeat.Reply{}, false, seenVerdict, "asked.stale", hbDiffOwnerStale
		}
		rep, err := edgeheartbeat.RefusalReply(http.StatusConflict, ownerRuleStaleSeq, "owner")
		if err != nil {
			return edgeheartbeat.Reply{}, false, seenVerdict, "failed.panic", ""
		}
		return rep, true, seenVerdict, "answered.owner_" + ownerRuleStaleSeq, ""
	case frontdoor.Rejected:
		validEndpointMismatch := ans.Hold != nil &&
			ans.Hold.Rule == ownerRuleEndpointMismatch &&
			verdict.Seq > 1 &&
			ans.Hold.Before >= 0 &&
			ans.Hold.Before < verdict.Seq
		validUsageRegression := ans.Hold != nil &&
			ans.Hold.Rule == ownerRuleUsageRegression &&
			ans.Hold.Before >= 1 &&
			ans.Hold.Before < verdict.Seq
		if ans.Hold == nil ||
			ans.Hold.Counts != nil ||
			ans.Hold.Endpoint != "" ||
			(!validEndpointMismatch && !validUsageRegression) {
			h.logOwnerDiff(parsed.AuthorizationID, verdict.Seq, verdict, ans, traceID)
			return edgeheartbeat.Reply{}, false, seenVerdict, "asked.rejected", hbDiffOwnerRejected
		}
		rep, err := edgeheartbeat.RefusalReply(http.StatusConflict, ans.Hold.Rule, "owner")
		if err != nil {
			return edgeheartbeat.Reply{}, false, seenVerdict, "failed.panic", ""
		}
		return rep, true, seenVerdict, "answered.owner_" + ans.Hold.Rule, ""
	case frontdoor.Invalid:
		h.logOwnerDiff(parsed.AuthorizationID, verdict.Seq, verdict, ans, traceID)
		return edgeheartbeat.Reply{}, false, seenVerdict, "asked.invalid", hbDiffOwnerInvalid
	default:
		// One that the list does not name yet is counted, by the word that the
		// readers of the counts have for it.
		why := "unknown"
		if slices.Contains(frontdoor.HeartbeatStatuses, ans.Status) {
			why = string(ans.Status)
		}
		return edgeheartbeat.Reply{}, false, seenVerdict, "asked." + why, ""
	}
}
