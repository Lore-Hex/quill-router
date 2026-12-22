package edge

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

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

	// maxHeartbeatApartQueued bounds the journal queue for apart lines so a
	// slow journal never blocks heartbeat pass-throughs.
	maxHeartbeatApartQueued = 4096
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

// HeartbeatRows reads one authorization row by primary key (store.Store).
type HeartbeatRows interface {
	ReadSettleRow(ctx context.Context, id string) (store.SettleRow, bool, error)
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
	endOfLife time.Time
	prev      *heartbeatCacheEntry
	next      *heartbeatCacheEntry
}

type heartbeatReadGuard struct {
	invalidated bool
}

// heartbeatRowCache keeps open second-marked stream rows bounded by maxSize
// (LRU eviction) and by each stream's end_of_life.
type heartbeatRowCache struct {
	mu       sync.Mutex
	maxSize  int
	entries  map[string]*heartbeatCacheEntry
	head     *heartbeatCacheEntry
	tail     *heartbeatCacheEntry
	inFlight map[string][]*heartbeatReadGuard
}

func newHeartbeatRowCache(maxSize int) *heartbeatRowCache {
	return &heartbeatRowCache{
		maxSize:  maxSize,
		entries:  map[string]*heartbeatCacheEntry{},
		inFlight: map[string][]*heartbeatReadGuard{},
	}
}

func (c *heartbeatRowCache) get(id string, now time.Time) (*edgeheartbeat.Row, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	e, ok := c.entries[id]
	if !ok {
		return nil, false
	}
	if !now.Before(e.endOfLife) {
		c.removeLocked(e)
		return nil, false
	}
	c.moveToFrontLocked(e)
	return e.row, true
}

func (c *heartbeatRowCache) beginRead(id string) *heartbeatReadGuard {
	c.mu.Lock()
	defer c.mu.Unlock()
	g := &heartbeatReadGuard{}
	c.inFlight[id] = append(c.inFlight[id], g)
	return g
}

func (c *heartbeatRowCache) finishRead(id string, g *heartbeatReadGuard, row *edgeheartbeat.Row, now time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	guards := c.inFlight[id]
	if idx := slices.Index(guards, g); idx >= 0 {
		guards = slices.Delete(guards, idx, idx+1)
		if len(guards) == 0 {
			delete(c.inFlight, id)
		} else {
			c.inFlight[id] = guards
		}
	}
	if g.invalidated || row == nil || row.Settled || !row.HasEndOfLife || !now.Before(row.EndOfLife) || c.maxSize <= 0 {
		return
	}
	if e, exists := c.entries[id]; exists {
		e.row = row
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
		endOfLife: row.EndOfLife,
	}
	c.entries[key] = e
	c.pushFrontLocked(e)
}

func (c *heartbeatRowCache) forget(id string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if e, ok := c.entries[id]; ok {
		c.removeLocked(e)
	}
	for _, g := range c.inFlight[id] {
		g.invalidated = true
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
	every       time.Duration
	process     string
	slots       chan struct{}
	inflight    sync.WaitGroup
	answerWait  time.Duration
	cache       *heartbeatRowCache

	// Lock order for heartbeats: flushMu before mu, and mu before apartMu.
	// cache.mu is an independent leaf lock never held across network or store I/O.
	flushMu     sync.Mutex
	flushedLast bool

	mu     sync.Mutex
	period heartbeatTally
	totals map[string]int64

	// ended, if set, notifies tests of each heartbeat's recorded outcome.
	ended func(number int64, authID string, seq int64, end, diffClass string)

	apartMu      sync.Mutex
	apartIdle    *sync.Cond
	apartQueue   []string
	apartWriting bool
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
	h := &heartbeats{
		cfg:         cfg,
		clock:       clock,
		logf:        logf,
		logDiffLine: logDiffLine,
		every:       every,
		process:     hex.EncodeToString(proc[:]),
		slots:       make(chan struct{}, cfg.AtOnce),
		answerWait:  heartbeatAnswerWait,
		cache:       newHeartbeatRowCache(cfg.CacheSize),
		period:      newHeartbeatTally(),
		totals:      map[string]int64{},
	}
	h.apartIdle = sync.NewCond(&h.apartMu)
	return h, nil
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

func (r *heartbeatReq) finish(authID string, seq int64, end, diffClass, traceID string) {
	r.once.Do(func() {
		if authID == "" {
			authID = "-"
		}
		if traceID == "" {
			traceID = "-"
		}
		r.h.recordEnd(authID, seq, end, diffClass, traceID)
		if r.h.ended != nil {
			r.h.ended(r.number, authID, seq, end, diffClass)
		}
	})
}

func (h *heartbeats) writeApart(line string) {
	h.apartMu.Lock()
	defer h.apartMu.Unlock()
	if len(h.apartQueue) >= maxHeartbeatApartQueued {
		return
	}
	h.apartQueue = append(h.apartQueue, line)
	if !h.apartWriting {
		h.apartWriting = true
		go h.writeAparts()
	}
}

func (h *heartbeats) writeAparts() {
	for {
		h.apartMu.Lock()
		if len(h.apartQueue) == 0 {
			h.apartWriting = false
			h.apartIdle.Broadcast()
			h.apartMu.Unlock()
			return
		}
		line := h.apartQueue[0]
		h.apartQueue = h.apartQueue[1:]
		h.apartMu.Unlock()
		h.logf("%s", line)
	}
}

func (h *heartbeats) waitAparts() {
	h.apartMu.Lock()
	defer h.apartMu.Unlock()
	for h.apartWriting {
		h.apartIdle.Wait()
	}
}

func heartbeatApart(word string) bool {
	head, _, _ := strings.Cut(word, ".")
	switch head {
	case "owner_refused", "owner_retry", "unanswered", "gap", "failed":
		return true
	}
	return false
}

func (h *heartbeats) recordEnd(authID string, seq int64, end, diffClass, traceID string) {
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
	number := h.totals[word]
	if heartbeatApart(word) {
		h.writeApart(fmt.Sprintf(
			"fastpath.heartbeat_apart process=%s end=%s number=%d authorization_id=%s seq=%d trace=%s",
			h.process, word, number, authID, seq, traceID,
		))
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

// WaitHeartbeats waits for every heartbeat comparison that arrived to end,
// drains apart lines, and writes the final period and last=1 totals lines.
// Called at shutdown after handlers and Run have returned, before the store closes.
func (e *Edge) WaitHeartbeats() {
	if h := e.heartbeats; h != nil {
		h.inflight.Wait()
		h.waitAparts()
		h.flush(true)
	}
}

func (h *heartbeats) flush(last bool) {
	h.flushMu.Lock()
	defer h.flushMu.Unlock()
	if h.flushedLast {
		return
	}
	h.mu.Lock()
	p := h.period
	h.period = newHeartbeatTally()
	at := h.clock().UnixMilli()
	totals := jsonOf(h.totals)
	h.mu.Unlock()
	h.logf("fastpath edge heartbeats: arrived=%d ends=%s diffs=%s reasons=%s",
		p.arrived, jsonOf(p.ends), jsonOf(p.diffs), jsonOf(p.reasons))
	ended := 0
	if last {
		ended = 1
		h.flushedLast = true
	}
	h.logf(heartbeatsTotalPrefix+"process=%s last=%d at_ms=%d totals=%s held_back={}",
		h.process, ended, at, totals)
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

// handleHeartbeat handles POST /internal/gateway/heartbeat with the internal
// token when Config.Heartbeats is set. It returns false when the policy has no
// fastpath_edge_heartbeats member or when the node is busy so ServeHTTP passes
// the request unchanged on its standard proxy path. When it returns true, it
// still always forwards the request to Python unchanged and only compares.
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
		req.finish("-", 0, "passed.no_rules", "", cloudTraceID(r.Header))
		h.inflight.Done()
		return false
	}

	traceID := cloudTraceID(r.Header)
	slot := h.acquireSlot()
	if slot == nil {
		req := h.beginRequest()
		req.finish("-", 0, "failed.busy", "", traceID)
		h.inflight.Done()
		return false
	}

	if r.ContentLength > maxBody {
		slot.release()
		req := h.beginRequest()
		req.finish("-", 0, "failed.body", "", traceID)
		h.inflight.Done()
		return false
	}

	req := h.beginRequest()
	handedOff := false
	defer func() {
		if !handedOff {
			req.finish("-", 0, "failed.panic", "", traceID)
		}
		if slot != nil {
			slot.release()
		}
		if !handedOff {
			h.inflight.Done()
		}
	}()

	headers := r.Header.Values(BootHeader)
	hasBoot := len(headers) > 0 && !listedAsHopByHop(r.Header, BootHeader)

	body, err := io.ReadAll(io.LimitReader(r.Body, maxBody+1))
	if err != nil {
		req.finish("-", 0, "failed.body", "", traceID)
		answer(w, http.StatusBadRequest, "The request body could not be read", "bad_request")
		return true
	}
	if len(body) > maxBody {
		verdict := Absent
		if hasBoot {
			verdict = Unchecked
		}
		defer req.finish("-", 0, "failed.body", "", traceID)
		ctx := context.WithValue(r.Context(), verdictKey{}, verdict)
		out := r.Clone(ctx)
		out.Body = io.NopCloser(io.MultiReader(bytes.NewReader(body), r.Body))
		e.proxy.ServeHTTP(w, out)
		return true
	}

	path := r.URL.Path
	if path == "" {
		path = "/"
	}
	seen := BootSeen{Verdict: Absent}
	if hasBoot {
		if printableASCII(path) {
			seen = e.verdictOf(r.Context(), headers, r.Method, path, body)
		} else {
			seen = BootSeen{Verdict: Unchecked}
		}
	}

	hs := e.heldSnapshot()
	job := &heartbeatJob{
		body:     body,
		at:       at,
		policy:   hp,
		pol:      pol,
		snapshot: hs,
		seen:     seen,
		traceID:  traceID,
		req:      req,
		slot:     slot,
		answer:   make(chan heartbeatAnswer, 1),
	}
	slot.add()
	handedOff = true
	go h.compare(job)
	e.forwardHeartbeat(w, r, body, seen.Verdict, job)
	return true
}

func (e *Edge) forwardHeartbeat(w http.ResponseWriter, r *http.Request, body []byte, verdict Verdict, job *heartbeatJob) {
	ctx := context.WithValue(r.Context(), verdictKey{}, verdict)
	if job != nil {
		ctx = context.WithValue(ctx, heartbeatJobKey{}, job)
		defer job.deliver(heartbeatAnswer{missing: true})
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
