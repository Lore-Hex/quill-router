package edge

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"

	"google.golang.org/grpc/codes"

	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwstate"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keycap"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// The decide path (docs/design/fast-admission-e2-decide.md §1, G11;
// -edge-decide, off by default): for an authorize the edge has read, the
// decide pipeline (decide.go) over what the edge holds at its arrival, and
// for a decision Admit hands out, the in-flight limit of its lookup hash,
// the front door's admit within the decide budget, the two rows' insert and
// the answer. Go answers only a 200 whose rows are ours (inserted, or read
// back and found ours) and Python's exact 503 for an insert whose outcome
// is not known; everything else passes to Python unchanged, after a refund
// of the hold if one was made and nothing of ours can have landed.
//
// Everything after the decision runs detached from the request's context:
// an enclave that hangs up neither cancels an admit whose hold would then
// be left behind nor turns a commit into Canceled. Each step has its own
// budget instead (decision 12): the admit's ends DecideBudget after the
// request's arrival, the insert's and its one read-back are the store's
// (store.InsertDeadline, store.ReadBackDeadline), and a refund runs on its
// own RefundBudget, never delaying the pass. No log line carries a body, a
// key or an envelope, and one alone carries an id: the provider-choice line
// (provider_choice.go), with the 200's generation id, which
// docs/runbooks/provider-choice.md joins to the settled generation.

// The §3 reasons the decide path names after the pipeline's.
const (
	PassInFlightKey        = "inflight.key"
	PassOwnerOff           = "owner.off"
	PassOwnerBusy          = "owner.busy"
	PassOwnerInvalid       = "owner.invalid"
	PassOwnerFailed        = "owner.failed"
	PassOwnerUnreachable   = "owner.unreachable"
	PassBudgetSpent        = "budget.spent"
	PassInsertScopeTaken   = "insert.scope_taken"
	PassInsertFailed       = "insert.failed"
	PassInsertLeaseMissing = "insert.lease_missing"
	PassInsertLeaseRetired = "insert.lease_retired"
	PassInsertAdmitFloor   = "insert.admit_floor"
)

// The budgets of decision 12. With the store's, an answer comes at most
// DecideBudget + store.InsertDeadline + store.ReadBackDeadline (3.5 s) after
// the request's arrival, and a pass is forwarded no later; a test fails if
// any of them grows (TestTheBudgetsAreTheContracts).
const (
	// DecideBudget is the deadline, from the request's arrival, of the
	// context the front door's admit gets; past it the request passes.
	DecideBudget = 1500 * time.Millisecond
	// RefundBudget bounds a refund, which runs beside the pass.
	RefundBudget = time.Second
	// WindowReadBudget bounds an enforcing windowed key's window read
	// (docs/design/fast-admission-e2-key-windows.md section 4.2), which
	// also ends with the decide budget: past either the request passes
	// (key_window.unread), so the budgets above are unchanged.
	WindowReadBudget = 300 * time.Millisecond
	// MaxCacheWait bounds DecideConfig.CacheWait, the read-through's wait
	// for a cold or stale cache entry's read (decision 2): it is spent
	// before the admit, out of the decide budget, so with it the admit
	// keeps at least 1.25 s, and a pass slow only by it stays under
	// SlowAtEdge.
	MaxCacheWait = 250 * time.Millisecond
)

// The decide path's alert kinds (the fastpath_alert label of the service's
// alert line; a policy each in infra/fastpath_alerts.tf, and a row each in
// docs/runbooks/fastpath-alerts.md). Each is raised once a period at most,
// when the period's counts are logged.
const (
	// AlertUnavailable: the period's answers included decision 1's 503, an
	// insert whose outcome is not known; the message counts them by the
	// insert's gRPC code, which tells a clock ahead of Spanner's
	// (failed_precondition, §8.4) and a Spanner incident (unavailable,
	// deadline_exceeded) from a commit whose answer was simply lost.
	AlertUnavailable = "edge_decide_unavailable"
	// AlertUnavailableSustained: unavailable answers in SustainedPeriods
	// periods with no 200 between them (a period that answered nothing
	// neither adds to the run nor ends it, so sparse traffic is seen).
	AlertUnavailableSustained = "edge_decide_unavailable_sustained"
	// AlertSlowPass: a forwarded pass spent more than SlowAtEdge at the edge
	// before it was forwarded, or Python's answer to it came more than
	// SlowInAll after its arrival (decision 12). The message's counts name
	// each pass slow at the edge's phase too (at_edge.<phase>, slowPhase).
	// A pass slow at the edge only by its body's read raises it only beside
	// another at_edge.body pass on the node within SlowBodyPeriods, and one
	// slow at the edge only by its boot read raises it only beside another
	// at_edge.boot pass on the node within SlowBootPeriods; the two do not
	// pair (decideTally's slowOwn says which passes are the edge's own).
	AlertSlowPass = "edge_decide_pass_slow"
	// AlertWindowUnread: more than WindowUnreadShare of the period's window
	// reads (at least WindowUnreadMin of them) failed or ran past their
	// deadline, so those windowed keys passed to Python (key_window.unread).
	AlertWindowUnread = "edge_decide_window_unread"
	// AlertCapUnread is AlertWindowUnread's for the reads of capped keys
	// (key_cap.unread), by the same share and least number.
	AlertCapUnread = "edge_decide_cap_unread"
)

const (
	// SustainedPeriods is how many periods (a minute each) with an
	// unavailable answer and no 200 between them make
	// AlertUnavailableSustained: more than one commit's lost answer, a cause
	// that persists.
	SustainedPeriods = 3
	// SlowAtEdge and SlowInAll are decision 12's: what a forwarded pass may
	// spend at the edge, and the enclave's 25 s an attempt.
	SlowAtEdge = time.Second
	SlowInAll  = 25 * time.Second
	// SlowBodyPeriods is how many periods, the current one included, a pass
	// slow at the edge only by its body's read looks back over for another
	// at_edge.body pass on the node. The body comes from the caller through
	// the load balancer, so its read waits on them: a lone slow read is
	// taken for their stall, with nothing on the node to act on, and is
	// counted (at_edge.body) but raises no AlertSlowPass. Two within these
	// periods are a pattern, a busy node or a path that keeps stalling, and
	// raise it. Lone ones this many periods apart or more never raise it,
	// however often they come; the decide line counts each.
	SlowBodyPeriods = 10
	// SlowBootPeriods is how many periods, the current one included, a pass
	// slow at the edge only by its boot read looks back over for another
	// at_edge.boot pass on the node. On a cache miss the boot check reads
	// the boot from Spanner for up to BootWait: a lone slow read is taken
	// for a single slow Spanner read (the pass goes to Python, as
	// boot.unread past BootWait, so nothing is admitted unchecked), with
	// nothing on the edge to act on, and is counted (at_edge.boot) but
	// raises no AlertSlowPass. Two within these periods are a pattern,
	// pointing at Spanner's read latency, and raise it. This window is
	// separate from SlowBodyPeriods because body and boot passes have
	// different causes and do not pair. Lone ones this many periods apart
	// or more never raise it, however often they come; the decide line
	// counts each.
	SlowBootPeriods = 10
	// WindowUnreadShare and WindowUnreadMin make AlertWindowUnread and
	// AlertCapUnread: ten times the rollout gates' 0.1% (key-windows section
	// 8.3, soft-caps section 6), and not for one or two slow reads in a
	// quiet minute.
	WindowUnreadShare = 0.01
	WindowUnreadMin   = 3
)

// The phases of a request's time at the edge, from one of its marks to the
// next (edgeMarks), that a pass slow at the edge is counted under besides
// at_edge, as at_edge.<phase>: the body's read; the boot check, whose boot
// is read from the store on a cache miss (a cold boot, or one past BootTTL)
// for up to BootWait; the decide pipeline, which reads only what the edge
// holds; and the admission after the decision (the in-flight count, a
// capped key's cap read or an enforcing windowed key's window read, the
// owner's admit and the insert, whose passed counts of the same period,
// key_cap.unread, key_window.unread, budget.spent, owner.* and insert.*, say
// which). A request the edge passes before reading its body
// whole is never counted slow, so it has no phase.
const (
	SlowPhaseBody   = "body"
	SlowPhaseBoot   = "boot"
	SlowPhaseDecide = "decide"
	SlowPhaseAdmit  = "admit"
)

// refundMoney is a refund's money fields, Python's
// _fastpath_release_after_failure's (gateway.py): they carry the
// authorization's boot, which a refund in the drain log states nowhere else.
func refundMoney(kid string) []byte {
	b, err := json.Marshal(struct {
		Boot     []byte `json:"boot"`
		Charge   int64  `json:"charge"`
		Estimate int64  `json:"estimate"`
	}{Boot: []byte(kid)})
	if err != nil {
		panic(err) // Bytes and integers always encode.
	}
	return b
}

// Inserter writes an admitted decision's two rows and reports what the
// commit, and its one read-back, prove (store.Store.InsertLeasedAuthorization).
type Inserter interface {
	InsertLeasedAuthorization(ctx context.Context, a gwauth.AuthorizationRow,
		r gwauth.ReservationRow) (store.InsertOutcome, codes.Code)
}

// DecideConfig turns the decide path on: the key and workspace cache it
// reads (and evicts on Python's 401, 402, 403 or pause 503 to a request it
// passed), the decide table it copies, and the rows it inserts. It needs the
// routing snapshot and the edge policy configured, and answers nothing
// until the node's admitter is bound (Config.Admitter).
type DecideConfig struct {
	Cache   KeyCache
	Decides DecideReader
	Rows    Inserter
	// Windows reads an enforcing windowed key's tr_key_limit rows; nil
	// passes every such key (key_window.unread).
	Windows KeyWindowReader
	// Caps reads a capped key's tr_key_limit rows for its cap check
	// (docs/design/fast-admission-e2-soft-caps.md section 4.3); nil passes
	// every such key (key_cap.unread).
	Caps KeyCapReader
	// Mint makes the ids the edge mints; nil funcs are gwauth's random
	// ones. A test pins them.
	Mint Mint
	// Alert raises an alert of a kind (the service's alert line, labelled
	// fastpath_alert); nil logs it.
	Alert func(kind, subject, what string)
	// CacheWait is the read-through (docs/design/fast-admission-e2-decide.md
	// decision 2, -edge-decide-cache-wait): how long a request whose key
	// entry, or the credit entry its facts need, is cold or stale waits for
	// the read that fills it (KeyCacheWaiter, gwstate.Cache.LookupWithin)
	// before the pipeline reads the cache, at most MaxCacheWait. The read is
	// the one the miss starts anyway, and what it found is decided on only
	// as a fresh entry is; a read slower than the wait passes the request
	// (cache.key) as before. 0, the default, waits for none: a cold or stale
	// entry passes at once. The decide shadow never waits.
	CacheWait time.Duration
}

// KeyCacheWaiter is a KeyCache that can wait a bounded time for the read
// that fills a cold or stale entry (gwstate.Cache.LookupWithin): the decide
// path's read-through (DecideConfig.CacheWait).
type KeyCacheWaiter interface {
	LookupWithin(lookupHash string, now time.Time, wait time.Duration) gwstate.Read
}

// KeyPeeker is a KeyCache that says which workspace a key it holds names
// without a read, a fill or a use of the entry (gwstate.Cache.Peek). The
// decide line's attribution of a pass (decider.attribute) asks it; with a
// cache that cannot, every pass whose workspace the pipeline did not learn
// is counted unknown.
type KeyPeeker interface {
	Peek(lookupHash string) (workspace string, held bool)
}

// decider is the decide path's state: the decide copy, the in-flight
// counts, the refunds still running and the counts it logs.
type decider struct {
	cfg      DecideConfig
	logf     func(string, ...any)
	every    time.Duration
	decides  *decideCopy
	inflight inFlightKeys
	refunds  sync.WaitGroup
	// slowAtEdge and slowInAll are SlowAtEdge and SlowInAll; a test
	// shortens them.
	slowAtEdge, slowInAll time.Duration
	ticketGrace           time.Duration
	// measure counts each pass's mix (pendingMix) beside its reason; a test
	// turns it off to hold the answers to be the same without it. lenient
	// is lenientLookupHash; a test counts its calls.
	measure bool
	lenient func(body []byte) string
	// mixes is the pass mixes handed off to be counted (handOff), by one
	// worker (countMixes), started on the first; mixPending counts those
	// handed off and not yet counted, which a test and WaitDecide wait for;
	// mixQuit ends the worker, once mixStopped turns hand-offs away.
	// mixMu holds mixStopped, and a hand-off's check of it with its count
	// in mixPending and its send, so no mix is queued once the stop has
	// begun waiting.
	mixes      chan *pendingMix
	mixPending sync.WaitGroup
	mixStart   sync.Once
	mixStop    sync.Once
	mixQuit    chan struct{}
	mixMu      sync.Mutex
	mixStopped bool
	// capPending are the estimates this process answered on each capped key
	// lately (cappending.go), which a capped key's cap check counts on top
	// of ten holds. capCheck is checkCap; a test replaces it to hand the
	// decide path a check of its own making.
	capPending *capPending
	capCheck   func(ctx context.Context, d *Decision, at, budget time.Time) (capRead, capCharge)
	// choices hands each 200's provider-choice line to its writer, capped
	// (provider_choice.go).
	choices *providerChoices

	mu sync.Mutex
	// total is the counts since the edge started, period the period's;
	// unavailableRun counts the periods with an unavailable answer since
	// the last with a 200 and none; bodySlow holds the at_edge.body counts
	// of the last SlowBodyPeriods periods, bodyAt the slot the next goes in;
	// bootSlow holds the at_edge.boot counts of the last SlowBootPeriods
	// periods, bootAt the slot the next goes in.
	total, period  decideTally
	unavailableRun int
	bodySlow       [SlowBodyPeriods]int64
	bodyAt         int
	bootSlow       [SlowBootPeriods]int64
	bootAt         int
}

// decideTally is the decide path's counts: the requests answered (of which
// read back, the 200 after a read-back), the 503s of an outcome not known
// by the insert's gRPC code, the refunds sent and failed, the requests
// passed by §3 reason, the forwarded passes slow at the edge (at_edge, and
// at_edge.<phase> by the phase each spent the most time in) or in all
// (in_all), and the window checks (windows: reads made, unread,
// latency.<bucket>, verdict.<outcome>) and the cap checks (caps, the same
// names), and every answer (answered and
// unavailable) by where its decide row's answer came from (via: own or
// wildcard, Decided.Via; logged as decided_via, docs/design/
// fast-admission-widening.md section 6.1). slowOwn, not logged, counts the
// at_edge passes the edge's own time made slow: each counted under the
// decide or admit phase, each counted under the body's whose time after the
// body's read alone was over SlowAtEdge, and each counted under the boot's
// whose time outside the boot read alone (the body's read plus what
// followed the boot check) was over SlowAtEdge.
//
// The pass mix (pendingMix) is counted each pass once, by a worker off the
// request's goroutine, handed it once the forward to Python has returned
// (handOff, countMix): floatAt counts the body.float passes by
// where their first float is (a gwauth.FloatAt name), passedEnabled the
// passes, by reason, whose key's workspace the switch copy enables, and
// passedUnknown those whose workspace is not known (decider.attribute says
// how it is known, and what it misses). A pass in neither map is of a
// workspace the copy does not enable, or of a lookup hash that names no
// key. Every key is a pass reason or a FloatAt name, never anything the
// request carried. A pass whose forward straddles a period's end has its
// reason in one line and its mix in the next. mixDropped counts the mixes
// not counted because the worker's queue was full (or the decide path had
// stopped).
//
// cacheMiss counts the requests whose key entry the pipeline's lookup found
// cold or stale, by why (gwstate's Miss* names, Read.KeyMiss), whatever the
// request then came to: with no wait each is a cache.key pass, so the map
// says why those passed. cacheWait counts the read-through's waits by what
// they came to (gwstate's Wait* names, Read.Wait), and cacheWaitTime their
// time: a filled wait's request went on to be decided where it would have
// passed cache.key.
type decideTally struct {
	answered, readBack, refunded, refundFailed, slowOwn int64
	unavailable, passed, slow, windows, via             map[string]int64
	tickets                                             map[string]int64
	floatAt, passedEnabled, passedUnknown               map[string]int64
	mixDropped                                          int64
	ticketCall, ticketWait, insertCall                  elapsedTotals
	cacheMiss, cacheWait                                map[string]int64
	cacheWaitTime                                       elapsedTotals
	// caps are the cap checks' counts (checkCap): reads made, unread,
	// latency.<bucket> and verdict.<outcome>, as windows are the window
	// checks'.
	caps map[string]int64
	// choiceDropped counts the 200s whose provider-choice line was not
	// written, by why (ProviderChoiceOverCap, ProviderChoiceQueueFull).
	choiceDropped map[string]int64
}

func newDecideTally() decideTally {
	return decideTally{unavailable: map[string]int64{}, passed: map[string]int64{}, slow: map[string]int64{},
		windows: map[string]int64{}, via: map[string]int64{}, tickets: map[string]int64{},
		floatAt: map[string]int64{}, passedEnabled: map[string]int64{}, passedUnknown: map[string]int64{},
		cacheMiss: map[string]int64{}, cacheWait: map[string]int64{}, caps: map[string]int64{},
		choiceDropped: map[string]int64{}}
}

func newDecider(cfg DecideConfig, logf func(string, ...any), clock func() time.Time, every time.Duration) *decider {
	if every <= 0 {
		every = time.Minute
	}
	// capPending takes time.Now, not clock, on purpose: its window is elapsed time on the monotonic clock.
	dp := &decider{cfg: cfg, logf: logf, every: every, decides: newDecideCopy(cfg.Decides, 0, clock, logf),
		slowAtEdge: SlowAtEdge, slowInAll: SlowInAll, total: newDecideTally(), period: newDecideTally(),
		measure: true, lenient: lenientLookupHash, mixes: make(chan *pendingMix, mixQueue),
		mixQuit: make(chan struct{}), capPending: newCapPending(CapPendingWindow, capPendingKeys, time.Now),
		choices: newProviderChoices(logf)}
	dp.capCheck = dp.checkCap
	return dp
}

// lookup is the pipeline's cache lookup: the cache's LookupWithin for
// CacheWait, or with no wait its Lookup. New refuses a wait past
// MaxCacheWait, or with a cache that cannot wait.
func (dp *decider) lookup(lookupHash string, now time.Time) gwstate.Read {
	if w, ok := dp.cfg.Cache.(KeyCacheWaiter); ok && dp.cfg.CacheWait > 0 {
		return w.LookupWithin(lookupHash, now, dp.cfg.CacheWait)
	}
	return dp.cfg.Cache.Lookup(lookupHash, now)
}

// countLookup counts what the pipeline's lookup found of the key's entry
// (cacheMiss) and what its wait came to (cacheWait): nothing for a request
// not looked up, or found fresh with no wait.
func (dp *decider) countLookup(r gwstate.Read) {
	if r.KeyMiss == "" && r.Wait == "" {
		return
	}
	dp.count(func(t *decideTally) {
		if r.KeyMiss != "" {
			t.cacheMiss[r.KeyMiss]++
		}
		if r.Wait != "" {
			t.cacheWait[r.Wait]++
			t.cacheWaitTime.add(r.Waited)
		}
	})
}

// count adds to the period's counts and the totals.
func (dp *decider) count(add func(*decideTally)) {
	dp.mu.Lock()
	defer dp.mu.Unlock()
	add(&dp.total)
	add(&dp.period)
}

// edgeMarks are the instants a request's time at the edge is told apart by:
// its arrival, the end of its body's read and the end of its boot check
// (verdictOf). With the end of the decide pipeline and the pass itself they
// bound the four phases slowPhase chooses among.
type edgeMarks struct{ arrived, read, checked time.Time }

// slowPhase is the phase a pass slow at the edge is counted under: the one
// it spent the most time in, from its marks, routed (the decide pipeline's
// end) and forwarded (the pass); of phases that took the same time, the
// earlier. The longest, not the one during which the pass crossed
// SlowAtEdge: a 0.6 s body read and a 0.5 s boot read are the body's, since
// the boot read alone would not have made the pass slow.
func slowPhase(m edgeMarks, routed, forwarded time.Time) string {
	phase, longest := SlowPhaseBody, m.read.Sub(m.arrived)
	for _, p := range []struct {
		name     string
		from, to time.Time
	}{{SlowPhaseBoot, m.read, m.checked}, {SlowPhaseDecide, m.checked, routed}, {SlowPhaseAdmit, routed, forwarded}} {
		if took := p.to.Sub(p.from); took > longest {
			phase, longest = p.name, took
		}
	}
	return phase
}

// ownSlow reports a pass slow at the edge, counted under phase, as the
// edge's own (decideTally's slowOwn): the decide and admit phases always
// are; the body's is when what followed the body's read (m.read to
// forwarded) was over threshold by itself; and the boot's is when its time
// outside the boot read ((m.read - m.arrived) + (forwarded - m.checked))
// was over threshold by itself.
func ownSlow(phase string, m edgeMarks, forwarded time.Time, threshold time.Duration) bool {
	switch phase {
	case SlowPhaseBody:
		return forwarded.Sub(m.read) > threshold
	case SlowPhaseBoot:
		return m.read.Sub(m.arrived)+forwarded.Sub(m.checked) > threshold
	default:
		return true
	}
}

// decidePassed is what the proxy carries of a request the decide path
// passed: what it named, for the eviction Python's refusal makes, its
// arrival, for the time Python's answer took in all, and the §3 reason it
// passed with, for the full shadow (which compares Python's per-key
// in-flight refusal with the decide path's own inflight.key).
//
// mix is what the decide line's pass mix is made from, nil when it is not
// measured: ServeHTTP hands it to the mix worker (decider.handOff) once the
// forward to Python has returned, never before it, and evict alone touches
// it before then (resolveBeforeEvict).
type decidePassed struct {
	lookupHash, workspace string
	arrived               time.Time
	reason                string
	mix                   *pendingMix
}

type decidePassedKey struct{}

// decide runs the decide path over a request the edge read, its marks the
// instants of its arrival, its body's read and its boot check. It reports
// whether it answered; when it did not, the request passes to Python and
// passed is what the proxy carries of it.
func (e *Edge) decide(w http.ResponseWriter, r *http.Request, at time.Time, marks edgeMarks, body []byte,
	seen BootSeen) (answered bool, passed decidePassed) {
	dp := e.decider
	arrived := marks.arrived
	// One admitter for the request: its switch copy is the pipeline's
	// not_enabled gate, and it admits what the pipeline decides.
	admitter := e.cfg.Admitter.Load()
	in := DecideInputs{Request: RequestOf(r, at, body, seen), Lookup: dp.lookup, Decide: dp.decides.view(),
		Enabled: enabledOf(admitter), Mint: dp.cfg.Mint}
	if e.poller != nil {
		if h := e.poller.snapshot(); h != nil {
			in.Snapshot = h.snapshot
		}
	}
	if e.policy != nil {
		if h := e.policy.policy(); h != nil {
			in.Policy = h.policy
		}
	}
	decided := Decide(in)
	routed := time.Now()
	dp.countLookup(decided.Read)
	passed = decidePassed{lookupHash: decided.LookupHash, workspace: decided.Workspace, arrived: arrived}
	pass := func(reason string) (bool, decidePassed) {
		dp.pass(reason)
		passed.reason = reason
		if dp.measure {
			// Only what the pipeline already holds is copied here; the
			// attribution's reads are the mix worker's (handOff).
			passed.mix = pendingMixOf(reason, decided, body, in.Enabled)
		}
		// Counted at_edge, the total the alert and the rollout gate read,
		// and under the phase it spent the most time in (slowPhase), so
		// that a minute's slow pass with no owner, insert or budget reason
		// beside it still says where its time went.
		if forwarded := time.Now(); forwarded.Sub(arrived) > dp.slowAtEdge {
			phase := slowPhase(marks, routed, forwarded)
			own := ownSlow(phase, marks, forwarded, dp.slowAtEdge)
			dp.count(func(t *decideTally) {
				t.slow["at_edge"]++
				t.slow["at_edge."+phase]++
				if own {
					t.slowOwn++
				}
			})
		}
		return false, passed
	}
	d, ok := decided.Admit()
	if !ok {
		return pass(decided.Pass)
	}
	if !dp.inflight.enter(d.LookupHash, in.Policy.GatewayAuthorizeMaxInFlightPerKey) {
		return pass(PassInFlightKey)
	}
	defer dp.inflight.leave(d.LookupHash)
	if admitter == nil {
		return pass(PassOwnerUnreachable)
	}
	budget := arrived.Add(DecideBudget)
	if !time.Now().Before(budget) {
		// Nothing is asked on a budget already spent.
		return pass(PassBudgetSpent)
	}
	detached := context.WithoutCancel(r.Context())
	// The Spanner calls the 200 counts: the insert, its read-back, and a
	// capped key's cap read or an enforcing windowed key's window read.
	var rpcs int64
	// A capped key's estimate in the process's pending sum (cappending.go),
	// and whether it stays there: decided by the insert's outcome below,
	// never by how this function ends.
	var charge capCharge
	capKept := false
	if d.Cap != nil {
		// A key with a lifetime cap is admitted only on its cap check
		// (docs/design/fast-admission-e2-soft-caps.md sections 4.3 to 4.5):
		// one read of its tr_key_limit rows within the decide budget, at
		// most WindowReadBudget; ten of the request's holds, and what this
		// process answered on the key lately on top, must fit the room on
		// every row, and its enforcing windows, if it has any, are checked
		// on the same rows. The gate is the check's admit, never its reason:
		// a check that does not admit passes, with key_cap.unread when it
		// names none. Nothing has been admitted, so nothing is refunded, and
		// nothing is written to the key's rows, now or on an admit.
		var c capRead
		c, charge = dp.capCheck(detached, d, at, budget)
		// The estimate is in the process's pending sum for the key from the
		// check on. It is given back when the request passes with no row of
		// ours written: Python then holds it on the key's row. Once the
		// insert may have written the row it stays, whatever follows (the
		// 200, the 503 of an outcome not known, or a failure after the
		// insert), since Python will settle that row with no key hold.
		defer func() {
			if !capKept {
				dp.capPending.release(&charge)
			}
		}()
		rpcs++
		if !c.admits() {
			return pass(c.pass())
		}
	} else if d.Windows != nil {
		// Admitted only on its window check (key-windows section 4.2): one
		// read of its tr_key_limit rows within the decide budget, at most
		// WindowReadBudget, evaluated at the request's instant. Anything but
		// an admit passes; nothing has been admitted, so nothing is refunded.
		v := dp.checkWindows(detached, d, at, budget)
		rpcs++
		if !v.Admit() {
			return pass(v.Pass)
		}
	}
	// The async ticket is asked for only now, once the key's checks have
	// admitted: a request they pass is Python's, and its ticket would be
	// discarded. It still runs beside the owner's admit and the insert.
	call := e.startTicket(detached, d)
	durable := false
	if call != nil {
		defer func() {
			call.cancel()
			if !durable {
				dp.count(func(t *decideTally) { t.tickets["discarded"]++ })
			}
		}()
	}
	admitCtx, cancel := context.WithDeadline(detached, budget)
	// The lease holds the reservation, as Python's _fastpath_admission asks
	// for it, a stream's as a stream, with its Ceiling when it has one; the
	// rows and the 200 keep the estimate.
	got := admitter.Authorize(admitCtx, frontdoor.AuthorizeOf{Workspace: d.Workspace, Request: d.Input.AuthorizationID,
		Estimate: d.Reservation, Stream: d.Stream, Boot: []byte(d.Kid), Ceiling: d.Ceiling, Admission: d.Input.Admission()})
	spent := admitCtx.Err() != nil
	cancel()
	switch {
	case got.Status != frontdoor.Admitted && spent:
		return pass(PassBudgetSpent)
	case got.Status != frontdoor.Admitted:
		return pass(ownerPass(got.Status))
	case got.Envelope == "":
		// Admitted with nothing to settle against, or to refund with.
		return pass(PassOwnerInvalid)
	case got.Lease == "":
		// Admitted without a lease id: refund the hold and pass to Python.
		dp.refund(admitter, got.Envelope, d.Kid)
		return pass(PassOwnerInvalid)
	}
	composed, err := d.Finish(got.Envelope, got.EndOfLife)
	if err != nil {
		dp.refund(admitter, got.Envelope, d.Kid)
		return pass(PassCompose)
	}
	composed.Authorization.LeaseID = got.Lease
	insertStarted := time.Now()
	// From here the row may exist, so a capped key's charge stays, also if
	// the insert does not return; it is given back only on the insert's own
	// word that no row of ours was written (the scope taken, or failed).
	capKept = true
	outcome, code := dp.cfg.Rows.InsertLeasedAuthorization(detached, composed.Authorization, composed.Reservation)
	capKept = outcome == store.Inserted || outcome == store.Landed || outcome == store.Unknown
	committed := time.Now()
	dp.count(func(t *decideTally) { t.insertCall.add(committed.Sub(insertStarted)) })
	if outcome == store.Inserted || outcome == store.Landed {
		durable = true
		if call == nil {
			// Why this answer goes out with no ticket asked for (step 1
			// of docs/design/fast-admission-terminals.md): a settle with
			// none comes on the older wire, which Go will not answer.
			why := unaskedTicket(d)
			dp.count(func(t *decideTally) { t.tickets[why]++ })
		}
		if ticket := dp.awaitTicket(call, committed, budget); ticket != nil {
			if ticketed, err := composed.WithTicket(*ticket); err == nil {
				composed = ticketed
				dp.count(func(t *decideTally) { t.tickets["spliced"]++ })
			} else {
				// A ticket the answer cannot carry (an eligible one for a
				// body with no nonce, or an answer with no one place for
				// it): the answer goes out as composed, without it.
				dp.count(func(t *decideTally) { t.tickets["unspliced"]++ })
			}
		}
	}
	timing := func(n int64) gwauth.Timing {
		now := time.Now()
		return gwauth.Timing{TotalMS: now.Sub(arrived).Milliseconds(), SpannerRPCs: n,
			RoutingMS: routed.Sub(arrived).Milliseconds(), StoreMS: committed.Sub(routed).Milliseconds(),
			PostCommitMS: now.Sub(committed).Milliseconds()}
	}
	switch outcome {
	case store.Inserted:
		// One keyed tr_lease read and one commit in the insert transaction.
		dp.count(func(t *decideTally) { t.answered++; t.via[decided.Via]++ })
		writeAnswer(w, http.StatusOK, composed.Render(timing(rpcs+2), false))
		dp.recordProviderChoice(d, composed.GenerationID)
		return true, passed
	case store.Landed:
		// The commit's answer was lost or AlreadyExists, and the row read
		// back is ours: Python's bytes after a read-back (§6).
		dp.count(func(t *decideTally) { t.answered++; t.readBack++; t.via[decided.Via]++ })
		writeAnswer(w, http.StatusOK, composed.Render(timing(rpcs+3), true))
		dp.recordProviderChoice(d, composed.GenerationID)
		return true, passed
	case store.Unknown:
		// The commit may have applied: never refunded. Python's 503, the
		// hold kept; the enclave's retry finds the row through Python's
		// replay, or inserts. Counted by the insert's code.
		dp.count(func(t *decideTally) { t.unavailable[codeName(code)]++; t.via[decided.Via]++ })
		writeAnswer(w, gwauth.UnavailableStatus, gwauth.Unavailable(timing(rpcs+3)))
		return true, passed
	case store.ScopeTaken:
		dp.refund(admitter, got.Envelope, d.Kid)
		return pass(PassInsertScopeTaken)
	case store.LeaseMissing:
		dp.refund(admitter, got.Envelope, d.Kid)
		return pass(PassInsertLeaseMissing)
	case store.LeaseRetired:
		dp.refund(admitter, got.Envelope, d.Kid)
		return pass(PassInsertLeaseRetired)
	case store.AdmitFloor:
		dp.refund(admitter, got.Envelope, d.Kid)
		return pass(PassInsertAdmitFloor)
	}
	dp.refund(admitter, got.Envelope, d.Kid)
	return pass(PassInsertFailed)
}

// passedUnread counts an authorize the edge passes before reading its body
// whole (no boot header, or one past its bound) under the boot's §3 reason,
// as Decide would name it.
func (e *Edge) passedUnread(r *http.Request, seen BootSeen) {
	if e.decider != nil && r.Method == http.MethodPost && authorizeRoutes[r.URL.Path] {
		reason := bootPass(seen)
		e.decider.pass(reason)
		if e.decider.measure {
			// No body was read, so there is no lookup hash and nothing to
			// read: counted unknown, by the worker as any other.
			e.decider.handOff(&pendingMix{reason: reason})
		}
	}
}

// lenientMaxBody bounds the body the pass mix decodes leniently for its
// lookup hash (decider.attribute): a larger one is counted unknown rather
// than decoded, and is never held for the worker. mixQueue bounds the mixes
// waiting for the worker, each holding at most such a body: past it a mix
// is dropped and counted (mix_dropped).
const (
	lenientMaxBody = 64 << 10
	mixQueue       = 256
)

// pendingMix is what a pass's mix is made from, copied from what the
// pipeline already holds when the request passes (pendingMixOf) and counted
// by the mix worker once Python has the request (decider.handOff): its
// reason, where its first float is (body.float only), the workspace when the
// pipeline learned it (known), else the lookup hash its strict parse read
// ("" when the parse did not get that far), its body only when neither is
// known and it is under lenientMaxBody (else nil, so a queued mix holds no
// large buffer), and the switch copy the pipeline read.
type pendingMix struct {
	reason, floatAt string
	workspace       string
	known           bool
	lookupHash      string
	body            []byte
	enabled         func(string) bool
}

// pendingMixOf copies a pass's mix from the pipeline's answer: no read, no
// lock and no decode, so nothing is added before the forward. The lookup
// hash is the pipeline's (Decided.LookupHash), or for a cohort reason the
// strict parse's, which the pipeline keeps for this alone
// (Decided.parsedLookupHash): the eviction the proxy carries is unchanged.
func pendingMixOf(reason string, decided Decided, body []byte, enabled func(string) bool) *pendingMix {
	m := &pendingMix{reason: reason, enabled: enabled, lookupHash: decided.LookupHash}
	if reason == gwauth.ReasonFloat {
		m.floatAt = decided.FloatAt
	}
	if m.lookupHash == "" {
		m.lookupHash = decided.parsedLookupHash
	}
	switch {
	case decided.Workspace != "":
		m.workspace, m.known = decided.Workspace, true
	case decided.Read.Key != gwstate.Cold:
		// The pipeline looked the key up and the cache held an entry (a
		// stale one, or one naming no key).
		m.known = true
		if decided.Read.Found {
			m.workspace = decided.Read.Facts.Key.WorkspaceID
		}
	}
	if !m.known && m.lookupHash == "" && len(body) < lenientMaxBody {
		m.body = body
	}
	return m
}

// handOff gives a pass's mix to the mix worker, never waiting: with the
// queue full, or the decide path stopped, the mix is dropped and counted
// (mix_dropped). nil hands nothing. The worker is started on the first, one
// for the decide path, so a request's goroutine, and the connection it
// serves, never wait on the attribution's reads.
func (dp *decider) handOff(m *pendingMix) {
	if m == nil {
		return
	}
	queued := false
	// The lock is held over a send that never waits.
	dp.mixMu.Lock()
	if !dp.mixStopped {
		dp.mixStart.Do(func() { go dp.countMixes() })
		dp.mixPending.Add(1)
		select {
		case dp.mixes <- m:
			queued = true
		default:
			dp.mixPending.Done()
		}
	}
	dp.mixMu.Unlock()
	if !queued {
		dp.count(func(t *decideTally) { t.mixDropped++ })
	}
}

// countMixes is the mix worker: it counts each mix handed off, in turn,
// until the decide path stops (stopMixes).
func (dp *decider) countMixes() {
	for {
		select {
		case m := <-dp.mixes:
			dp.countMix(m)
			dp.mixPending.Done()
		case <-dp.mixQuit:
			return
		}
	}
}

// stopMixes turns hand-offs away, waits until every mix handed off before
// is counted, then ends the worker (at shutdown, once the edge's handlers
// have returned). A hand-off after the stop is dropped and counted.
func (dp *decider) stopMixes() {
	dp.mixMu.Lock()
	dp.mixStopped = true
	dp.mixMu.Unlock()
	dp.mixPending.Wait()
	dp.mixStop.Do(func() { close(dp.mixQuit) })
}

// resolveBeforeEvict reads, for a pass Python refused, what the cache holds
// of the key the eviction is about to remove, into the pass's mix when the
// pipeline did not learn its workspace: the worker, later, would find it
// gone and count the pass unknown. It is the refusal's path, already rare:
// it takes the cache's lock once for its Peek, and Evict takes it again
// just after, in a hold of its own. The mix has not been handed off yet.
func (dp *decider) resolveBeforeEvict(p decidePassed) {
	m := p.mix
	if m == nil || m.known {
		return
	}
	hash := p.lookupHash
	if hash == "" {
		hash = m.lookupHash
	}
	if peek, ok := dp.cfg.Cache.(KeyPeeker); ok && hash != "" {
		m.workspace, m.known = peek.Peek(hash)
	}
}

// attribution is whether a pass's key belongs to a workspace the switch
// copy enables.
type attribution uint8

const (
	attributedUnknown attribution = iota
	attributedEnabled
	attributedNotEnabled
)

// countMix counts a pass's mix (decideTally's floatAt, passedEnabled and
// passedUnknown); nil counts nothing. The mix worker calls it, so the
// attribution's reads (a lenient decode, the cache's lock) are never on a
// request's goroutine.
func (dp *decider) countMix(m *pendingMix) {
	if m == nil {
		return
	}
	in := dp.attribute(m)
	dp.count(func(t *decideTally) {
		if m.floatAt != "" {
			t.floatAt[m.floatAt]++
		}
		switch in {
		case attributedEnabled:
			t.passedEnabled[m.reason]++
		case attributedUnknown:
			t.passedUnknown[m.reason]++
		}
	})
}

// attribute says whether a pass's key belongs to a workspace the switch copy
// (enabled, the copy the pipeline's not_enabled gate read) enables, with no
// read of the store: the pipeline's word when it learned the workspace (a
// key found fresh, so every pass at or after the key's facts, or a stale
// entry it held), else what the cache holds now for the lookup hash the
// body names, read without a fill or a use (KeyPeeker). The lookup hash is
// the strict parse's when it got that far, else a lenient read of the
// body's top-level member (lenientLookupHash, as the shadow reads it for an
// eviction), only for a body under lenientMaxBody (pendingMixOf keeps no
// other).
//
// Its blind spot, counted unknown: a key the node's cache does not hold. The
// cache holds a key only once one of its requests went past the boot, the
// body and the policy's gates before the key (pilot on, some workspace
// covered, the region, async-v1's) and was looked up, until the size bound
// displaces it or Python's refusal evicts it. So a workspace whose every
// request fails a body or boot gate is never cached and counts unknown; so
// does a request whose body was not read (passedUnread), is lenientMaxBody
// or more and did not parse, or does not read as JSON with a string
// api_key_lookup_hash (body.unparseable, non_finite, a key named only by
// api_key_hash), and every pass while no front door is bound (no switch
// copy), and a pass whose lookup hash only the lenient read finds that
// Python refuses, when the decide shadow's eviction of the key comes before
// the worker's read (resolveBeforeEvict reads only a lookup hash the parse
// found). Counted not enabled where it may not be: a key held names the
// workspace of its last read, of any age, and the switch copy can lag the
// switch, so a key moved or a workspace switched within that time is
// counted as before; Peek returns a lookup hash's negative entry (no key)
// past the 5 s Lookup would hold it, so such a pass is not enabled rather
// than unknown; and a switch copy older than three of its intervals
// enables no workspace (service's workspaceSwitch.Enabled), which the edge
// cannot tell from a copy that enables none, so while the switch cannot be
// read passed_enabled falls to 0 and passed_unknown does not rise.
func (dp *decider) attribute(m *pendingMix) attribution {
	if m.enabled == nil {
		return attributedUnknown
	}
	workspace, known := m.workspace, m.known
	if !known {
		peek, ok := dp.cfg.Cache.(KeyPeeker)
		hash := m.lookupHash
		if ok && hash == "" && m.body != nil {
			hash = dp.lenient(m.body)
		}
		if ok && hash != "" {
			workspace, known = peek.Peek(hash)
		}
	}
	switch {
	case !known:
		return attributedUnknown
	case workspace != "" && m.enabled(workspace):
		return attributedEnabled
	}
	return attributedNotEnabled
}

// ownerPass is a front door's answer but Admitted as its §3 reason.
func ownerPass(s frontdoor.Status) string {
	switch s {
	case frontdoor.Off:
		return PassOwnerOff
	case frontdoor.Busy:
		return PassOwnerBusy
	case frontdoor.Invalid:
		return PassOwnerInvalid
	}
	return PassOwnerFailed
}

// writeAnswer writes a JSON body as Python's are written: identity
// encoded, with its length, and decision 1's Retry-After on the 503.
func writeAnswer(w http.ResponseWriter, status int, body []byte) {
	h := w.Header()
	h.Set("Content-Type", "application/json")
	h.Set("Content-Length", strconv.Itoa(len(body)))
	if status == gwauth.UnavailableStatus {
		h.Set("Retry-After", gwauth.UnavailableRetryAfter)
	}
	w.WriteHeader(status)
	_, _ = w.Write(body)
}

// refund gives back a hold nothing of ours can have landed under, beside
// the pass and within RefundBudget. A refund that is not sent ends with the
// lease, as Python's does.
func (dp *decider) refund(a Admitter, envelope, kid string) {
	dp.refunds.Add(1)
	go func() {
		defer dp.refunds.Done()
		ctx, cancel := context.WithTimeout(context.Background(), RefundBudget)
		defer cancel()
		got := a.Refund(ctx, frontdoor.RefundOf{Envelope: envelope, Money: refundMoney(kid)})
		switch got.Status {
		case frontdoor.Won, frontdoor.Recorded, frontdoor.Settled:
			dp.count(func(t *decideTally) { t.refunded++ })
		default:
			dp.count(func(t *decideTally) { t.refundFailed++ })
		}
	}()
}

// checkWindows is the decide path's window check of an enforcing windowed
// key's decision (readWindows), within the decide budget, counted.
func (dp *decider) checkWindows(ctx context.Context, d *Decision, at, budget time.Time) keywindow.Verdict {
	w := readWindows(ctx, dp.cfg.Windows, d, at, budget)
	dp.count(func(t *decideTally) {
		if w.made {
			t.windows["reads"]++
			t.windows[windowLatency(w.took)]++
		}
		if w.verdict.Pass == keywindow.PassUnread {
			t.windows["unread"]++
		}
		t.windows[windowOutcome(w.verdict)]++
	})
	return w.verdict
}

// checkCap is the decide path's cap check of a capped key's decision,
// within the decide budget, counted: the read and its latency and the cap's
// verdict under caps, and, for a key with enforcing windows too, the
// windows' verdict under windows as checkWindows counts one (the read
// itself counted once, under caps).
//
// A key the process cannot say what it answered on lately (capPending.tracks)
// is passed before any read (key_cap.untracked). Else the rows are read and
// checked with nothing pending (readCap), and a check that admits, cap and
// windows, is put to the key's pending sum: the room must hold ten holds
// and the sum (key_cap.busy when it does not), and the estimate is charged
// to the sum in the same hold of its lock. The charge is the caller's to
// give back if the edge does not answer.
func (dp *decider) checkCap(ctx context.Context, d *Decision, at, budget time.Time) (capRead, capCharge) {
	var c capRead
	var charge capCharge
	if dp.cfg.Caps != nil && !dp.capPending.tracks(d.KeyHash) {
		c.verdict = keycap.Verdict{Pass: keycap.PassUntracked}
	} else if c = readCap(ctx, dp.cfg.Caps, d, at, budget); c.admits() {
		var tracked bool
		charge, tracked = dp.capPending.admit(d.KeyHash, d.Estimate, func(pending int64) bool {
			c.verdict = keycap.Check(d.Cap.Limit, d.Cap.Shards, c.rows, d.Estimate, pending)
			return c.verdict.Admit()
		})
		if !tracked {
			c.verdict = keycap.Verdict{Pass: keycap.PassUntracked}
		}
	}
	dp.count(func(t *decideTally) {
		if c.made {
			t.caps["reads"]++
			t.caps[windowLatency(c.took)]++
		}
		if c.verdict.Pass == keycap.PassUnread {
			t.caps["unread"]++
		}
		t.caps[capOutcome(c.verdict)]++
		if c.windows != nil && c.verdict.Admit() {
			t.windows[windowOutcome(c.windows.verdict)]++
		}
	})
	return c, charge
}

func (dp *decider) pass(reason string) {
	dp.count(func(t *decideTally) { t.passed[reason]++ })
}

// answeredUpstream counts a pass whose answer from Python, or the proxy's
// failure to reach it, came more than SlowInAll after the request arrived.
func (dp *decider) answeredUpstream(p decidePassed) {
	if time.Since(p.arrived) > dp.slowInAll {
		dp.count(func(t *decideTally) { t.slow["in_all"]++ })
	}
}

// codeName is a gRPC code as the vectors and the counts name it:
// FailedPrecondition is failed_precondition.
func codeName(c codes.Code) string {
	var b strings.Builder
	afterLower := false
	for _, r := range c.String() {
		if unicode.IsUpper(r) && afterLower {
			b.WriteByte('_')
		}
		afterLower = unicode.IsLower(r)
		b.WriteRune(unicode.ToLower(r))
	}
	return b.String()
}

// evictScope is what Python's answer to a forwarded request says the
// cache holds stale (answerScope): nothing, the key alone, or the key and
// its workspace.
type evictScope uint8

const (
	evictNone evictScope = iota
	evictKey
	evictAll
)

// maxRefusalHead bounds what an answerScope keeps of an answer's body: a
// body longer than this is not read.
const maxRefusalHead = 4 << 10

// answerScope is what Python's answer says the cache holds stale: a 401 or
// a 403 the key and its workspace, by the status alone; a 402 the key alone
// when it is Python's refusal for the key's own lifetime limit
// (capRefusal), and the key and its workspace for any other (a credit
// refusal, or one whose body is not read); a 503 the key and its workspace
// when it is Python's pause, nothing otherwise; any other status nothing.
// The cap check reads the key's rows strongly on every request, so the cap
// refusal says nothing stale of the workspace, and a capped key retrying at
// its cap would otherwise drop its workspace's other keys and credit entry
// on every retry. A body is read only unencoded and of at most
// maxRefusalHead bytes, whole: one longer, one declaring more, an encoded
// one, or one that failed or was closed before its end is not read.
//
// It is read once per answer, from the answer as Python sent it, and both
// the decide path (decider.evict) and the decide shadow (fullShadow.evict)
// evict by it: they share one cache, so neither may read the same answer
// differently from the other (by what the shadow's copy held, its encoding,
// or its length). Nothing is read ahead: the body passes to the enclave
// unchanged as it comes (scopeReader), its bytes, its end and its failures
// alike, and the scope is known when it ends (with a declared length, in
// the read that brings its last bytes, before they are passed on), fails,
// passes maxRefusalHead bytes, or is closed.
type answerScope struct {
	mu     sync.Mutex
	status int
	length int64 // the declared length, -1 when none
	seen   int64
	head   []byte
	over   bool
	done   bool
	scope  evictScope
	onDone func(evictScope)
}

// readAnswerScope starts reading what resp says the cache holds stale
// (answerScope). A status that says it alone, and a 402 or 503 whose body
// is not to be read (encoded, or declaring more than maxRefusalHead bytes),
// is known at once and resp.Body is left as it is; otherwise resp.Body is
// watched as it passes. onDone, when not nil, is called once with the
// scope once it is known, on the goroutine that reads or closes the body.
func readAnswerScope(resp *http.Response, onDone func(evictScope)) *answerScope {
	s := &answerScope{status: resp.StatusCode, length: resp.ContentLength, onDone: onDone}
	switch resp.StatusCode {
	case http.StatusPaymentRequired, http.StatusServiceUnavailable:
		if resp.Body == nil || resp.Body == http.NoBody || resp.Header.Get("Content-Encoding") != "" ||
			resp.ContentLength > maxRefusalHead {
			s.end()
			return s
		}
		resp.Body = &scopeReader{rc: resp.Body, s: s}
	default:
		s.end()
	}
	return s
}

// result is the scope; evictNone until it is known, which it is once the
// body the proxy passed on has ended or been closed.
func (s *answerScope) result() evictScope {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.scope
}

// saw takes what one read of the body gave: its bytes b, and err. The
// scope is known, in the same hold of mu, once the body has ended, failed,
// or passed maxRefusalHead bytes: past them it is not read, as a body
// declaring more is not, whatever is still to come.
func (s *answerScope) saw(b []byte, err error) {
	s.mu.Lock()
	if s.done {
		s.mu.Unlock()
		return
	}
	s.seen += int64(len(b))
	if len(s.head)+len(b) > maxRefusalHead {
		s.over, s.head = true, nil
	} else {
		s.head = append(s.head, b...)
	}
	var scope evictScope
	var onDone func(evictScope)
	switch {
	case s.over:
		scope, onDone = s.finishLocked(false)
	case err == io.EOF || (err == nil && s.length >= 0 && s.seen == s.length):
		scope, onDone = s.finishLocked(true)
	case err != nil:
		scope, onDone = s.finishLocked(false)
	}
	s.mu.Unlock()
	if onDone != nil {
		onDone(scope)
	}
}

// end makes the scope known, the body taken as not read whole, and calls
// onDone; only the first end or finish counts. readAnswerScope ends so a
// status known at once and a body not watched, and Close a body closed.
func (s *answerScope) end() {
	s.mu.Lock()
	if s.done {
		s.mu.Unlock()
		return
	}
	scope, onDone := s.finishLocked(false)
	s.mu.Unlock()
	if onDone != nil {
		onDone(scope)
	}
}

// finishLocked makes the scope known, from the body read whole or not, and
// returns it with the onDone to call once mu is released. The caller holds
// mu, and the scope is not yet known.
func (s *answerScope) finishLocked(whole bool) (evictScope, func(evictScope)) {
	s.done = true
	read := whole && !s.over && (s.length < 0 || s.seen == s.length)
	switch s.status {
	case http.StatusUnauthorized, http.StatusForbidden:
		s.scope = evictAll
	case http.StatusPaymentRequired:
		s.scope = evictAll
		if read && errorOf(pyAnswer{status: s.status, body: s.head}).kind == capRefusal {
			s.scope = evictKey
		}
	case http.StatusServiceUnavailable:
		if read && errorOf(pyAnswer{status: s.status, body: s.head}).message == pauseMessage {
			s.scope = evictAll
		}
	}
	s.head = nil
	return s.scope, s.onDone
}

// scopeReader passes an answer's body on unchanged, each read as it comes,
// showing it to its answerScope; closed before its end, the body is not
// read.
type scopeReader struct {
	rc io.ReadCloser
	s  *answerScope
}

func (r *scopeReader) Read(p []byte) (int, error) {
	n, err := r.rc.Read(p)
	r.s.saw(p[:n], err)
	return n, err
}

// Close ends the scope before it closes the body, so a read the close
// cuts short, whatever it answers, cannot make the body whole.
func (r *scopeReader) Close() error {
	r.s.end()
	return r.rc.Close()
}

// evict drops what the cache holds of a request the decide path passed, as
// Python's answer to it says (answerScope): the lookup hash the request
// named, alone (EvictKey) or with its workspace.
func (dp *decider) evict(scope evictScope, p decidePassed) {
	if scope == evictNone {
		return
	}
	dp.resolveBeforeEvict(p)
	if scope == evictKey {
		if p.lookupHash != "" {
			dp.cfg.Cache.EvictKey(p.lookupHash)
		}
		return
	}
	if p.lookupHash != "" {
		dp.cfg.Cache.Evict(p.lookupHash)
	}
	if p.workspace != "" {
		dp.cfg.Cache.EvictWorkspace(p.workspace)
	}
}

// DecideCounts are the decide path's counts since the edge started: the
// requests it answered (of which read back, the 200 after a read-back), the
// 503s of an outcome not known (and by the insert's gRPC code), the refunds
// sent and failed, the requests it passed by §3 reason, the forwarded
// passes slow at the edge (at_edge, and at_edge.<phase> by slowPhase) or in
// all (in_all), its window checks (decideTally's windows), and its answers
// by where the decide row's answer came from (DecidedVia: own or wildcard);
// and the pass mix (decideTally's): the body.float passes by where their
// first float is (FloatAt), the passes of a workspace the switch copy
// enables (PassedEnabled) and those whose workspace is not known
// (PassedUnknown, EnabledUnknown in all), each by reason, and the mixes
// dropped uncounted (MixDropped); and the lookups that found the key's entry
// cold or stale by why (CacheMiss) and the read-through's waits by what they
// came to (CacheWait), decideTally's cacheMiss and cacheWait.
type DecideCounts struct {
	Answered, ReadBack, Unavailable, Refunded, RefundFailed int64
	UnavailableByCode, Passed, Slow, Windows, DecidedVia    map[string]int64
	Tickets                                                 map[string]int64
	FloatAt, PassedEnabled, PassedUnknown                   map[string]int64
	EnabledUnknown, MixDropped                              int64
	CacheMiss, CacheWait                                    map[string]int64
	// Caps are the cap checks' counts (decideTally's caps).
	Caps map[string]int64
	// ProviderChoiceDropped are the 200s whose provider-choice line was
	// not written, by why (decideTally's choiceDropped).
	ProviderChoiceDropped map[string]int64
}

// DecideCounts are the counts now; zero with the decide path off.
func (e *Edge) DecideCounts() DecideCounts {
	dp := e.decider
	if dp == nil {
		return DecideCounts{}
	}
	dp.mu.Lock()
	defer dp.mu.Unlock()
	t := dp.total
	return DecideCounts{Answered: t.answered, ReadBack: t.readBack, Unavailable: sum(t.unavailable),
		Refunded: t.refunded, RefundFailed: t.refundFailed, UnavailableByCode: maps.Clone(t.unavailable),
		Passed: maps.Clone(t.passed), Slow: maps.Clone(t.slow), Windows: maps.Clone(t.windows),
		DecidedVia: maps.Clone(t.via), Tickets: maps.Clone(t.tickets), FloatAt: maps.Clone(t.floatAt),
		PassedEnabled: maps.Clone(t.passedEnabled), PassedUnknown: maps.Clone(t.passedUnknown),
		EnabledUnknown: sum(t.passedUnknown), MixDropped: t.mixDropped, CacheMiss: maps.Clone(t.cacheMiss),
		CacheWait: maps.Clone(t.cacheWait), Caps: maps.Clone(t.caps), ProviderChoiceDropped: maps.Clone(t.choiceDropped)}
}

func sum(m map[string]int64) int64 {
	var n int64
	for _, v := range m {
		n += v
	}
	return n
}

// DecideOn reports the decide path configured.
func (e *Edge) DecideOn() bool { return e.decider != nil }

// run refreshes the decide copy and logs the counts each period, until ctx
// ends.
func (dp *decider) run(ctx context.Context) {
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		dp.decides.run(ctx)
	}()
	ticker := time.NewTicker(dp.every)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			wg.Wait()
			return
		case <-ticker.C:
			dp.flush()
		}
	}
}

// flush logs the period's counts and resets them, each a count of the
// period alone, so that the lines of a span add up to its counts
// (fastpathwatch edge); then raises the period's alerts.
func (dp *decider) flush() {
	dp.mu.Lock()
	p := dp.period
	dp.period = newDecideTally()
	unavailable := sum(p.unavailable)
	switch {
	case unavailable > 0:
		dp.unavailableRun++
	case p.answered > 0:
		// Only an answer ends the run: a period that answered nothing
		// says nothing of whether the fault is gone.
		dp.unavailableRun = 0
	}
	run := dp.unavailableRun
	body := p.slow["at_edge."+SlowPhaseBody]
	dp.bodySlow[dp.bodyAt] = body
	dp.bodyAt = (dp.bodyAt + 1) % SlowBodyPeriods
	bodyRecent := int64(0)
	for _, n := range dp.bodySlow {
		bodyRecent += n
	}
	boot := p.slow["at_edge."+SlowPhaseBoot]
	dp.bootSlow[dp.bootAt] = boot
	dp.bootAt = (dp.bootAt + 1) % SlowBootPeriods
	bootRecent := int64(0)
	for _, n := range dp.bootSlow {
		bootRecent += n
	}
	dp.mu.Unlock()
	// The pass mix goes after every field a reader of the line before it
	// knew, the cache's counts after it, the cap checks' after those, and
	// the provider-choice lines' drops last.
	dp.logf("fastpath edge decide: answered=%d read_back=%d unavailable=%d refunded=%d refund_failed=%d "+
		"unavailable_by_code=%s passed=%s slow=%s windows=%s decided_via=%s tickets=%s "+
		"ticket_call_ms_sum=%d ticket_call_ms_max=%d ticket_wait_ms_sum=%d ticket_wait_ms_max=%d "+
		"insert_call_ms_sum=%d insert_call_ms_max=%d float_at=%s passed_enabled=%s passed_unknown=%s "+
		"enabled_unknown=%d mix_dropped=%d cache_miss=%s cache_wait=%s cache_wait_ms_sum=%d cache_wait_ms_max=%d "+
		"caps=%s provider_choice_dropped=%s",
		p.answered, p.readBack, unavailable,
		p.refunded, p.refundFailed, jsonOf(p.unavailable), jsonOf(p.passed), jsonOf(p.slow), jsonOf(p.windows),
		jsonOf(p.via), jsonOf(p.tickets), p.ticketCall.sum, p.ticketCall.max, p.ticketWait.sum, p.ticketWait.max,
		p.insertCall.sum, p.insertCall.max, jsonOf(p.floatAt), jsonOf(p.passedEnabled), jsonOf(p.passedUnknown),
		sum(p.passedUnknown), p.mixDropped, jsonOf(p.cacheMiss), jsonOf(p.cacheWait), p.cacheWaitTime.sum,
		p.cacheWaitTime.max, jsonOf(p.caps), jsonOf(p.choiceDropped))
	if unavailable > 0 {
		dp.alert(AlertUnavailable, fmt.Sprintf("the edge answered %d authorizes unavailable, their insert's "+
			"outcome not known; by the insert's gRPC code: %s", unavailable, jsonOf(p.unavailable)))
	}
	if unavailable > 0 && run >= SustainedPeriods {
		dp.alert(AlertUnavailableSustained, fmt.Sprintf("the edge has answered authorizes unavailable in %d periods "+
			"with no 200 between them; this period's by the insert's gRPC code: %s", run, jsonOf(p.unavailable)))
	}
	// A pass slow in all, or by the edge's own time, alerts at once; one
	// slow only by its body's read alerts beside another within
	// SlowBodyPeriods, and one slow only by its boot read alerts beside
	// another within SlowBootPeriods, separately (their comments say why).
	if p.slow["in_all"] > 0 || p.slowOwn > 0 || (body > 0 && bodyRecent > 1) || (boot > 0 && bootRecent > 1) {
		dp.alert(AlertSlowPass, fmt.Sprintf("forwarded passes over %v at the edge (at_edge) or over %v in all "+
			"(in_all): %s; each at_edge pass is counted again under the phase it spent the most time in "+
			"(at_edge.body, at_edge.boot, at_edge.decide or at_edge.admit); at_edge.body in the last %d "+
			"periods: %d; at_edge.boot in the last %d periods: %d", dp.slowAtEdge, dp.slowInAll, jsonOf(p.slow),
			SlowBodyPeriods, bodyRecent, SlowBootPeriods, bootRecent))
	}
	for _, checks := range []struct {
		alert, of string
		counts    map[string]int64
	}{{AlertWindowUnread, "window", p.windows}, {AlertCapUnread, "cap", p.caps}} {
		// With no reader a check is unread without a read.
		unread := checks.counts["unread"]
		made := max(checks.counts["reads"], unread)
		if unread >= WindowUnreadMin && float64(unread) > WindowUnreadShare*float64(made) {
			dp.alert(checks.alert, fmt.Sprintf("%d of %d %s checks passed unread (key_%[3]s.unread): their "+
				"read failed or ran past its deadline; the %[3]s counts: %[4]s", unread, made, checks.of, jsonOf(checks.counts)))
		}
	}
}

// alert raises one of the decide path's alerts, its subject the decide
// path's: the counts name no request.
func (dp *decider) alert(kind, what string) {
	if dp.cfg.Alert != nil {
		dp.cfg.Alert(kind, "edge decide", what)
		return
	}
	dp.logf("fastpath edge decide ALERT %s: %s", kind, what)
}

// WaitDecide waits for the decide path's refunds still running (at
// shutdown, once the edge's handlers have returned, so no refund outlives
// the front door or the store's client) and the pass mixes still to count,
// ends the mix worker, writes the provider-choice lines still queued and
// ends their writer, then logs the last counts. The store's own inserts are
// waited for apart (store.Store.WaitLeasedInserts).
func (e *Edge) WaitDecide() {
	if e.decider != nil {
		e.decider.refunds.Wait()
		e.decider.stopMixes()
		e.decider.choices.stop()
		e.decider.flush()
	}
}
