package edge

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/Lore-Hex/quill-router/fastpath/internal/edgeheartbeat"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

const (
	heartbeatPath              = "/internal/gateway/heartbeat"
	heartbeatRefusalByHeader   = "X-TR-Heartbeat-Refusal-By"
	defaultHeartbeatAtOnce     = 256
	defaultHeartbeatReadWithin = time.Second
	defaultHeartbeatCacheSize  = 8192
	maxHeartbeatResponse       = 64 << 10
	maxHeartbeatReasons        = 64
	heartbeatsTotalPrefix      = "fastpath edge heartbeats total: metric=edge_heartbeats "
	heartbeatAnswerWait        = 30 * time.Second

	// maxHeartbeatLineQueued bounds the async diff-line journal queue, matching
	// maxSettleApartQueued so a slow journal never blocks heartbeat comparisons.
	maxHeartbeatLineQueued = maxSettleApartQueued
)

var (
	cloudTraceContextPattern = regexp.MustCompile(`^([0-9a-fA-F]{32})(?:[/;]|$)`)
	traceparentPattern       = regexp.MustCompile(`^[0-9a-fA-F]{2}-([0-9a-fA-F]{32})-`)
)

// HeartbeatConfig has the edge check and price heartbeats beside Python on
// /internal/gateway/heartbeat and compare its pre-owner verdict with Python's
// answer (docs/design/fast-admission-terminals.md, section 5.2, step 13).
// In step 13 the edge never answers a heartbeat: every request passes to
// Python unchanged. It needs the snapshot and the policy configured.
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
	arrived int64
	ends    map[string]int64
	diffs   map[string]int64
	reasons map[string]int64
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

	// Lock order for heartbeats: flushMu before mu.
	// cache.mu and lineMu are independent leaf locks never held across network or store I/O.
	flushMu     sync.Mutex
	flushedLast bool

	mu     sync.Mutex
	period heartbeatTally
	totals map[string]int64

	// ended, if set, notifies tests of each heartbeat's recorded outcome.
	ended func(number int64, authID string, seq int64, end, diffClass string)
	// beforeSlotRelease and compareDone, if set, let tests coordinate with a
	// comparison goroutine's deferred slot release and exit.
	beforeSlotRelease func()
	compareDone       func()

	// Difference error lines wait here for the journal, written in order by
	// one goroutine off the request/comparison goroutines so a slow journal
	// never blocks heartbeats or prevents last=1 totals at shutdown.
	lineMu      sync.Mutex
	lineDone    chan struct{}
	lineQueue   []string
	lineWriting bool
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
	}, nil
}

type heartbeatReq struct {
	h      *heartbeats
	number int64
	once   sync.Once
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
	r.once.Do(func() {
		if authID == "" {
			authID = "-"
		}
		r.h.recordEnd(end, diffClass)
		if r.h.ended != nil {
			r.h.ended(r.number, authID, seq, end, diffClass)
		}
	})
}

func (h *heartbeats) writeDiffLine(line string) {
	h.lineMu.Lock()
	defer h.lineMu.Unlock()
	if len(h.lineQueue) >= maxHeartbeatLineQueued {
		return
	}
	h.lineQueue = append(h.lineQueue, line)
	if !h.lineWriting {
		h.lineWriting = true
		h.lineDone = make(chan struct{})
		go h.writeLines(h.lineDone)
	}
}

func (h *heartbeats) writeLines(done chan struct{}) {
	for {
		h.lineMu.Lock()
		if len(h.lineQueue) == 0 {
			h.lineWriting = false
			close(done)
			h.lineMu.Unlock()
			return
		}
		line := h.lineQueue[0]
		h.lineQueue = h.lineQueue[1:]
		h.lineMu.Unlock()
		h.logDiffLine(line)
	}
}

func (h *heartbeats) lineDoneCh() <-chan struct{} {
	h.lineMu.Lock()
	defer h.lineMu.Unlock()
	if !h.lineWriting {
		return nil
	}
	return h.lineDone
}

func (h *heartbeats) waitLines(ctx context.Context) {
	done := h.lineDoneCh()
	if done == nil {
		return
	}
	select {
	case <-done:
	case <-ctx.Done():
	}
}

func (h *heartbeats) recordEnd(end, diffClass string) {
	head, rest, hasDot := strings.Cut(end, ".")
	h.mu.Lock()
	defer h.mu.Unlock()
	h.period.ends[head]++
	if diffClass != "" {
		if _, exists := h.period.diffs[diffClass]; !exists && len(h.period.diffs) >= maxHeartbeatReasons {
			h.period.diffs["other"]++
		} else {
			h.period.diffs[diffClass]++
		}
	}
	if hasDot {
		if _, exists := h.period.reasons[rest]; !exists && len(h.period.reasons) >= maxHeartbeatReasons {
			h.period.reasons["other"]++
		} else {
			h.period.reasons[rest]++
		}
	}
	word := end
	if _, exists := h.totals[word]; hasDot && !exists && len(h.totals) >= maxHeartbeatReasons {
		word = head + ".other"
	}
	h.totals[word]++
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
// every in-flight row read to unwind, then writes the final period and last=1
// totals and drains queued difference lines under ctx so a wedged output sink
// cannot block shutdown past the bound.
// Called at shutdown after handlers and Run have returned, before the store closes.
func (e *Edge) WaitHeartbeats(ctx context.Context) {
	if h := e.heartbeats; h != nil {
		if ctx == nil {
			ctx = context.Background()
		}
		h.inflight.Wait()
		h.readWG.Wait()
		flushDone := h.flushAsync(true)
		h.waitLines(ctx)
		if flushDone != nil {
			select {
			case <-flushDone:
			case <-ctx.Done():
			}
		}
	}
}

func (h *heartbeats) snapshotFlush(last bool) (periodLine, totalLine string, ok bool) {
	h.flushMu.Lock()
	defer h.flushMu.Unlock()
	if h.flushedLast {
		return "", "", false
	}
	h.mu.Lock()
	p := h.period
	h.period = newHeartbeatTally()
	at := h.clock().UnixMilli()
	totals := jsonOf(h.totals)
	h.mu.Unlock()
	ended := 0
	if last {
		ended = 1
		h.flushedLast = true
	}
	periodLine = fmt.Sprintf("fastpath edge heartbeats: arrived=%d ends=%s diffs=%s reasons=%s",
		p.arrived, jsonOf(p.ends), jsonOf(p.diffs), jsonOf(p.reasons))
	totalLine = fmt.Sprintf(heartbeatsTotalPrefix+"process=%s last=%d at_ms=%d totals=%s held_back={}",
		h.process, ended, at, totals)
	return periodLine, totalLine, true
}

func (h *heartbeats) flush(last bool) {
	periodLine, totalLine, ok := h.snapshotFlush(last)
	if !ok {
		return
	}
	h.logf("%s", periodLine)
	h.logf("%s", totalLine)
}

func (h *heartbeats) flushAsync(last bool) <-chan struct{} {
	periodLine, totalLine, ok := h.snapshotFlush(last)
	if !ok {
		return nil
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		h.logf("%s", periodLine)
		h.logf("%s", totalLine)
	}()
	return done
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
// unchanged. When it returns true, it never buffers the request ahead of
// passing it on: the body streams to Python through settleBodyTap while the
// edge copies a bounded slice for comparison.
func (e *Edge) handleHeartbeat(w http.ResponseWriter, r *http.Request) bool {
	h := e.heartbeats
	at := e.cfg.Clock()
	hp := e.heldPolicy()
	var pol *routingsnapshot.EdgePolicy
	if hp != nil && hp.freshAt(at) {
		pol = hp.policy
	}
	_, hasRules := pol.HeartbeatRules()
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
		e.proxy.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), verdictKey{}, proxyVerdict)))
		return true
	}

	if !fastapiParsesJSON(r.Header) {
		defer req.finish("-", 0, "passed.content_type", "")
		e.proxy.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), verdictKey{}, proxyVerdict)))
		return true
	}

	slot = h.acquireSlot()
	if slot == nil {
		defer req.finish("-", 0, "failed.busy", "")
		busy := &heartbeatBusy{}
		ctx := context.WithValue(r.Context(), verdictKey{}, proxyVerdict)
		ctx = context.WithValue(ctx, heartbeatBusyKey{}, busy)
		out := r.Clone(ctx)
		if r.Body != nil && r.Body != http.NoBody {
			scanner := newBusyAuthIDScanner(r.Body)
			busy.scanner = scanner
			out.Body = scanner
		}
		e.proxy.ServeHTTP(w, out)
		if busy.status.Load() != http.StatusOK {
			if id := busy.authID(); id != "" {
				h.cache.forget(id)
			}
		}
		return true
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
		e.proxy.ServeHTTP(w, out)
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
	e.proxy.ServeHTTP(w, out)
	return true
}

type heartbeatBusyKey struct{}

type heartbeatBusy struct {
	scanner *busyAuthIDScanner
	status  atomic.Int32
}

func (b *heartbeatBusy) authID() string {
	if b == nil || b.scanner == nil {
		return ""
	}
	return b.scanner.authID()
}

// observeBusyStatus inspects Python's response status on the busy path without
// reading or buffering the response body. Any non-accept status drops the
// authorization's row from the cache.
func (h *heartbeats) observeBusyStatus(status int, b *heartbeatBusy) {
	if b == nil {
		return
	}
	b.status.Store(int32(status))
	if status != http.StatusOK {
		if id := b.authID(); id != "" {
			h.cache.forget(id)
		}
	}
}

const (
	busyMaxKeyBytes   = 256
	busyMaxValueBytes = 2048
	busyMaxIDRunes    = 128
)

type busyScanState uint8

const (
	busyScanStart busyScanState = iota
	busyScanExpectKey
	busyScanKey
	busyScanAfterKey
	busyScanBeforeVal
	busyScanAuthVal
	busyScanSkipString
	busyScanSkipPrim
	busyScanSkipNested
	busyScanAfterVal
	busyScanDone
)

// busyAuthIDScanner streams r.Body through to the proxy untouched while
// extracting the top-level JSON "authorization_id" string in O(1) memory,
// without buffering the request body.
type busyAuthIDScanner struct {
	rc io.ReadCloser

	mu        sync.Mutex
	foundID   string
	state     busyScanState
	depth     int
	inStr     bool
	escaped   bool
	isAuthKey bool
	keyOver   bool
	keyBuf    []byte
	valBuf    []byte
}

func newBusyAuthIDScanner(rc io.ReadCloser) *busyAuthIDScanner {
	return &busyAuthIDScanner{rc: rc}
}

func (s *busyAuthIDScanner) Read(p []byte) (int, error) {
	n, err := s.rc.Read(p)
	if n > 0 {
		s.feed(p[:n])
	}
	return n, err
}

func (s *busyAuthIDScanner) Close() error {
	return s.rc.Close()
}

func (s *busyAuthIDScanner) authID() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.foundID
}

func isJSONSpace(b byte) bool {
	return b == ' ' || b == '\t' || b == '\r' || b == '\n'
}

func (s *busyAuthIDScanner) feed(p []byte) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.state == busyScanDone {
		return
	}
	for _, b := range p {
		switch s.state {
		case busyScanStart:
			if isJSONSpace(b) {
				continue
			}
			if b == '{' {
				s.depth = 1
				s.state = busyScanExpectKey
			} else {
				s.state = busyScanDone
				return
			}
		case busyScanExpectKey:
			if isJSONSpace(b) {
				continue
			}
			if b == '"' {
				s.keyBuf = append(s.keyBuf[:0], '"')
				s.keyOver = false
				s.escaped = false
				s.state = busyScanKey
			} else {
				s.state = busyScanDone
				return
			}
		case busyScanKey:
			if !s.keyOver {
				if len(s.keyBuf) < busyMaxKeyBytes {
					s.keyBuf = append(s.keyBuf, b)
				} else {
					s.keyOver = true
				}
			}
			if s.escaped {
				s.escaped = false
				continue
			}
			if b == '\\' {
				s.escaped = true
				continue
			}
			if b == '"' {
				s.isAuthKey = false
				if !s.keyOver {
					if string(s.keyBuf) == `"authorization_id"` {
						s.isAuthKey = true
					} else if bytes.IndexByte(s.keyBuf, '\\') >= 0 {
						var k string
						if json.Unmarshal(s.keyBuf, &k) == nil && k == "authorization_id" {
							s.isAuthKey = true
						}
					}
				}
				s.state = busyScanAfterKey
			}
		case busyScanAfterKey:
			if isJSONSpace(b) {
				continue
			}
			if b == ':' {
				s.state = busyScanBeforeVal
			} else {
				s.state = busyScanDone
				return
			}
		case busyScanBeforeVal:
			if isJSONSpace(b) {
				continue
			}
			switch b {
			case '"':
				s.escaped = false
				if s.isAuthKey {
					s.valBuf = append(s.valBuf[:0], '"')
					s.state = busyScanAuthVal
				} else {
					s.state = busyScanSkipString
				}
			case '{', '[':
				s.depth = 2
				s.inStr = false
				s.escaped = false
				s.state = busyScanSkipNested
			case '}', ',':
				s.state = busyScanDone
				return
			default:
				s.state = busyScanSkipPrim
			}
		case busyScanAuthVal:
			if len(s.valBuf) >= busyMaxValueBytes {
				s.valBuf = nil
				s.state = busyScanDone
				return
			}
			s.valBuf = append(s.valBuf, b)
			if s.escaped {
				s.escaped = false
				continue
			}
			if b == '\\' {
				s.escaped = true
				continue
			}
			if b == '"' {
				var raw string
				if json.Unmarshal(s.valBuf, &raw) == nil {
					trimmed := strings.TrimFunc(raw, unicode.IsSpace)
					if trimmed != "" && utf8.RuneCountInString(trimmed) <= busyMaxIDRunes {
						s.foundID = trimmed
					}
				}
				s.valBuf = nil
				s.keyBuf = nil
				s.state = busyScanDone
				return
			}
		case busyScanSkipString:
			if s.escaped {
				s.escaped = false
				continue
			}
			if b == '\\' {
				s.escaped = true
				continue
			}
			if b == '"' {
				s.state = busyScanAfterVal
			}
		case busyScanSkipPrim:
			if b == ',' {
				s.state = busyScanExpectKey
			} else if b == '}' {
				s.state = busyScanDone
				return
			} else if isJSONSpace(b) {
				s.state = busyScanAfterVal
			}
		case busyScanSkipNested:
			if s.inStr {
				if s.escaped {
					s.escaped = false
					continue
				}
				if b == '\\' {
					s.escaped = true
					continue
				}
				if b == '"' {
					s.inStr = false
				}
				continue
			}
			switch b {
			case '"':
				s.inStr = true
			case '{', '[':
				s.depth++
			case '}', ']':
				s.depth--
				if s.depth == 1 {
					s.state = busyScanAfterVal
				}
			}
		case busyScanAfterVal:
			if isJSONSpace(b) {
				continue
			}
			if b == ',' {
				s.state = busyScanExpectKey
			} else {
				s.state = busyScanDone
				return
			}
		case busyScanDone:
			return
		}
	}
}
