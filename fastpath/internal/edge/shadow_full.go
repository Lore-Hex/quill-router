package edge

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"net/http"
	"reflect"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwstate"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keycap"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// The full-response shadow (docs/design/fast-admission-e2-decide.md §11,
// G10; -edge-decide-shadow): for each authorize the edge passes to Python,
// the decide pipeline (decide.go) runs off the request path, and once
// Python has answered, what Go would have answered is compared with what
// Python did: the whole 200 byte for byte after Python's per-request values
// (ids, timing) are put in Go's place, and, for one request in 20 and at
// most 5 a second, the two rows Python wrote against Go's would-be rows.
// Python decides; nothing computed here reaches the bytes the enclave
// receives, and the proxy never waits for it. The logs carry counts, class
// and field names and digests, and a credit read's amounts with no
// identifier beside them (the funding line): never a body, an id, a key or
// a message.

// The comparison's classes (§11). A class with a dot is counted by its
// suffix too: a reason, a status and type, or a cache.
const (
	ClassAgreeFull = "agree_full"
	ClassDifferAny = "differ"
	// FieldAffinityWarm is the one field of a differ whose Python 200 is
	// Go's decision rendered in routing_state.rank's order for an endpoint
	// a Python process remembered for the request's cache_affinity_key
	// (affinity.go): Go decides the cold order (§1 item 5), so a warm
	// session is a differ like any other, named so the watch can count the
	// differs that are warm re-ranks. Its rows are read back against Go's
	// decision in that order.
	FieldAffinityWarm = "differ.affinity_warm"
	// ClassWouldAdmit is critical: Go would have answered 200 where Python
	// refused (status.type follows).
	ClassWouldAdmit = "would_admit_python_refused"
	// ClassPythonAnsweredGoPassed: Python answered 200, Go would have
	// passed (the reason follows).
	ClassPythonAnsweredGoPassed = "python_answered_go_passed"
	// ClassGoPassed: Go would have passed and Python refused or failed too.
	ClassGoPassed = "passed"
	// ClassStale: Go would have passed for a cold or stale cache.
	ClassStale = "stale"
	// ClassPythonUnavailable: Python's own insert outcome was unknown and not
	// found (decision 1's 503), which the shadow does not reach.
	ClassPythonUnavailable = "python_unavailable"
	// ClassPythonError: Python failed (5xx but its pause 503 and its
	// unavailable 503), which is no refusal on the facts.
	ClassPythonError = "python_error"
	// ClassUnread: Python's answer was not read through (not reached, past
	// the bound or the budget, not answered within the wait).
	ClassUnread = "unread"
	// ClassWindowUnchecked: Python refused a window of a key whose windows
	// it enforces (429 key_window_limit_exceeded, or a 429 whose body was
	// not read), and Go's decision carries no window verdict to compare
	// (Decision.Windows, not read): neither an agreement nor a would-admit
	// (docs/design/fast-admission-e2-key-windows.md section 8.2).
	ClassWindowUnchecked = "window_unchecked"
	// ClassInFlightUnchecked: Python refused at its per-key in-flight gate
	// (429 rate_limited, one of inFlightMessages, read through) a request Go
	// would decide, which the decide path passed
	// at any step but its own in-flight gate (after the gate let it in:
	// owner.*, budget.spent, a window, compose.refused, insert.*; or before
	// it, when its own
	// decision passed what the shadow's admits) or did not decide: Go's
	// count held no slot for it while Python's counted it, so Go's decision
	// carries no in-flight verdict to compare (inFlightAgreed). Neither an
	// agreement nor a would-admit: counted by the decide path's pass, never
	// paged.
	ClassInFlightUnchecked = "inflight_unchecked"
	// ClassWindowRace: Go read the key's windows and would have admitted,
	// Python refused a window it read more spent (its 429 names a window
	// whose limit Go holds, with RateLimit-Remaining below what Go's rows
	// leave there), and Go's re-read of the rows at Python's own read
	// timestamp leaves exactly Python's remaining (confirmRace): Go reads and
	// sums the rows as Python does, so a settle landed between the two first
	// reads, the race Python's own instances have with each other (section
	// 8.3, at most 0.05% of compares). Counted, never paged one by one;
	// AlertWindowRace watches its rate and its repeats per key.
	ClassWindowRace = "window_race"
	// ClassStrictPythonBusy: Python answered its strict-budget-busy 503
	// (strictBusyMessage, read through) to a limitless strict key Go
	// decided: its per-process admission slot for the key was taken, a
	// harm limit on the key's counter row, which the edge does not write.
	// No refusal on the facts, so neither an agreement nor a would-admit
	// (docs/design/fast-admission-e2-strict-keys.md section 6): counted
	// apart, never paged.
	ClassStrictPythonBusy = "strict.python_busy"
	// ClassWindowRaceUnconfirmed: a race candidate no re-read settled (no
	// read timestamp from Python or one that does not parse, the limiter, a
	// failed or late re-read, a window reset since). It pages as a
	// would-admit does, since it cannot be told from a defect of Go's read.
	ClassWindowRaceUnconfirmed = "window_race_unconfirmed"
	// ClassCapUnchecked: Python refused the lifetime cap of a capped key
	// (a 402 that says key_limit_exceeded; a 402 whose body was not read
	// may be a credit refusal and keeps its class), and Go's decision
	// carries no cap verdict to compare (Decision.Cap, its rows not read: no
	// reader, or the limiter): neither an agreement nor a would-admit
	// (docs/design/fast-admission-e2-soft-caps.md section 6). With a
	// verdict, the same refusal is passed.key_cap.* when Go would have
	// passed too, and a cap race candidate when Go would have answered.
	ClassCapUnchecked = "cap_unchecked"
	// ClassCapRace: Go read the key's rows and would have admitted (ten
	// holds of room on every row), Python refused the cap, and Go's strong
	// re-read of the rows right after Python's answer shows them still the
	// cached cap's, whole, with no room for the request's hold on any row
	// nor on all together (confirmCapRace): Python's own reserve refuses
	// the request on those rows, so the room Go read was spent between its
	// read, at the hand-off, and Python's reserve. Counted, never paged;
	// each one is read (section 6).
	ClassCapRace = "cap_race"
	// ClassCapRaceUnconfirmed: a cap race candidate no re-read settled (the
	// limiter, a failed or late re-read, rows that are no longer the cached
	// cap's). It pages as a would-admit does, since it cannot be told from
	// a defect of Go's read. A re-read that still finds room for the hold is
	// the would-admit itself.
	ClassCapRaceUnconfirmed = "cap_race_unconfirmed"
)

// capRefusal is the error type of Python's 402 for a lifetime cap, and for
// a key with no tr_key_limit row (gateway.py, ErrorType.KEY_LIMIT_EXCEEDED).
const capRefusal = "key_limit_exceeded"

// WindowReadTimestampHeader is the header of Python's internal authorize
// that names the read timestamp of the snapshot its window refusal summed
// (spend_windows.key_window_read_timestamp_headers), RFC 3339 in UTC.
const WindowReadTimestampHeader = "X-TR-Key-Window-Read-Timestamp"

// windowRefusal is the error type of Python's 429 for a spend window
// (gateway.py, ErrorType.KEY_WINDOW_LIMIT_EXCEEDED).
const windowRefusal = "key_window_limit_exceeded"

// Python's 429 from its per-key in-flight gate (gateway.py authorize_gateway,
// _AUTHORIZE_ADMISSION, KeyedConcurrencyAdmission): a count of one key's
// authorizes inside one Python process, released when the authorize returns.
// Its type and its two exact messages: inFlightMessage at the edge policy's
// gateway_authorize_max_in_flight_per_key limit (authorize_gateway with
// narrowed false), and inFlightReserveMessage while a reserve of the key
// runs around its workspace queue (reserve_under_pressure in
// workspace_billing_gate.py, authorize_gateway with narrowed true and the
// limit narrowed to 2). The ingress limiter's 429 is rate_limited too, with
// another message, and is not this gate.
const (
	inFlightRefusal        = "rate_limited"
	inFlightMessage        = "Too many concurrent requests for this API key"
	inFlightReserveMessage = "Too many concurrent reserves for this API key"
	// inFlightNotDecided is ClassInFlightUnchecked's suffix for a request
	// the decide path did not decide (it is off, or the shadow runs alone).
	inFlightNotDecided = "not_decided"
)

// inFlightMessages are the exact messages of Python's per-key in-flight 429
// (inFlightAgreed).
var inFlightMessages = []string{inFlightMessage, inFlightReserveMessage}

const (
	// DefaultDecideShadowJobs bounds the requests the shadow follows at
	// once, each from its arrival to Python's answer; past it a request is
	// not followed (dropped).
	DefaultDecideShadowJobs = 512
	// DefaultRowSampleEvery and DefaultRowReadsPerSecond bound the row
	// read-backs (§11): every comparable request, at most 5 a second (the
	// limiter, not the sampling, bounds the reads Spanner serves).
	DefaultRowSampleEvery    = 1
	DefaultRowReadsPerSecond = 5
	// rowReadTimeout bounds one read-back.
	rowReadTimeout = 2 * time.Second
	// defaultShadowWait is how long a followed request waits for Python's
	// answer: past the enclave's 25 s per attempt.
	defaultShadowWait = 30 * time.Second
	// maxCriticalLogs bounds the critical lines a period logs.
	maxCriticalLogs = 20
	// rowSkew is the clock skew a row's instants may show beyond the
	// request's own latency: Python's clock and the edge's are two hosts'.
	rowSkew = time.Second
)

// AlertWouldAdmit is the alert kind (the fastpath_alert label) of a
// would_admit_python_refused comparison: the edge would have answered an
// authorize Python refused. Its alert policy is I1's or G12's.
const AlertWouldAdmit = "edge_would_admit_python_refused"

// The 503 bodies' messages (errors.py assert_workspace_billing_active;
// gateway.py's insert outcome unknown, decision 1; main.py's handler of
// strict_budget.StrictBudgetBusy).
const (
	pauseMessage       = "Workspace billing is paused"
	unavailableMessage = "Authorization unavailable; retry"
	strictBusyMessage  = "Strict budget authorization is busy; retry with backoff."
)

// KeyCache is the key and workspace cache the shadow reads and evicts
// (gwstate.Cache): a key with its workspace (Evict), a key alone (EvictKey,
// for Python's 402 of the key's own lifetime limit), or a workspace.
type KeyCache interface {
	Lookup(lookupHash string, now time.Time) gwstate.Read
	Evict(lookupHash string)
	EvictKey(lookupHash string)
	EvictWorkspace(workspace string)
}

// AuthorizationReader reads back the rows Python wrote
// (store.Store.ReadAuthorizationForCompare).
type AuthorizationReader interface {
	ReadAuthorizationForCompare(ctx context.Context, authorizationID string) (store.AuthorizationForCompare, bool, error)
}

// DecideShadowConfig turns the full-response shadow on: the cache it reads
// (and evicts on Python's 401, 402, 403 or pause 503), the decide table
// and the rows it reads, and its bounds; a zero bound is its default. It
// needs the routing snapshot and the edge policy configured.
type DecideShadowConfig struct {
	Cache   KeyCache
	Decides DecideReader
	Rows    AuthorizationReader
	// Windows reads an enforcing windowed key's tr_key_limit rows for the
	// shadow's window check (key-windows section 8.2), and again at Python's
	// read timestamp to settle a race, within ReadsPerSecond of its own; nil
	// checks none.
	Windows ShadowWindowReader
	// Caps reads a capped key's tr_key_limit rows for the shadow's cap check
	// (soft-caps section 6), and again after Python's cap refusal of a
	// request Go would admit (confirmCapRace), each within ReadsPerSecond of
	// its own, apart from the window reads'; nil checks none.
	Caps KeyCapReader
	// Credit reads a workspace's credit rows after Python refused a request
	// Go would have answered for credit, to tell a balance that ran out from
	// a debt mark Go's gate missed (confirmFunding), within ReadsPerSecond
	// of its own; nil reads none, and every such refusal pages.
	Credit ShadowCreditReader
	// Jobs bounds the requests followed at once; SampleEvery and
	// ReadsPerSecond the row read-backs; DecideEvery the decide copy's
	// refresh; Wait how long a request waits for Python's answer.
	Jobs           int
	SampleEvery    int
	ReadsPerSecond float64
	DecideEvery    time.Duration
	Wait           time.Duration
	// Mint makes the ids Go would mint (tests pin them); the shadow
	// compares under Python's.
	Mint Mint
	// Alert raises an alert of a kind (the service's alert line, labelled
	// fastpath_alert); nil logs it.
	Alert func(kind, subject, what string)
}

// cacheCounters is the cache's counts, when it keeps them (gwstate.Cache).
type cacheCounters interface{ Counters() gwstate.Counters }

type fullKey struct{}

// fullShadow follows the authorizes the edge passes on.
type fullShadow struct {
	cfg     DecideShadowConfig
	logf    func(string, ...any)
	clock   func() time.Time
	every   time.Duration
	decides *decideCopy
	jobs    chan struct{}
	wg      sync.WaitGroup

	bytes  atomic.Int64
	budget int64

	dropped, evictions, sampled atomic.Int64
	// periodEvictions are this period's, for its line.
	periodEvictions atomic.Int64

	limiter struct {
		sync.Mutex
		tokens float64
		at     time.Time
	}
	// windowLimiter bounds the window reads as limiter the row read-backs.
	windowLimiter struct {
		sync.Mutex
		tokens float64
		at     time.Time
	}
	// funding makes the credit reads (confirmFunding) at the same rate, for
	// the refusals queued in it.
	funding *fundingQueue
	// capLimiter bounds the cap checks' reads (checkCap) and capRaceLimiter
	// the re-reads that settle a cap race (confirmCapRace), each the same
	// way and apart from the window reads': a capped key's traffic takes no
	// read from a window check or a window race's confirmation, nor a cap
	// check from a cap race's.
	capLimiter, capRaceLimiter readLimiter

	mu       sync.Mutex
	tallies  map[string]*fullTally
	totals   *fullTally
	critical int
	differs  int
	// capRaceLogs bounds the cap race lines a period logs (record).
	// capRefusedKeys are the distinct lookup hashes among the comparisons
	// counted near.cap_refused since the shadow started, at most
	// maxDistinctKeys of them and never logged: the gate's floor asks that
	// Python's cap refusals were seen on several keys, not one retried
	// (soft_cap_near_refused_keys, since keysSince as distinct_keys is).
	// capRefuses is keycap.Refuses; a test replaces it.
	capRaceLogs    int
	capRefusedKeys map[string]struct{}
	capRefuses     func(limit int64, shards int, rows []keycap.Row, hold int64) keycap.Refusal
	// raceLogs bounds the race lines a period logs; races is the rolling
	// hour AlertWindowRace reads.
	raceLogs int
	// fundingLogs bounds the credit read lines a period logs;
	// fundingRaces is the rolling hour AlertFundingRace reads.
	fundingLogs  int
	races        raceWatch
	fundingRaces fundingWatch
	// cacheAt is the cache's counts at the last line, which logs the
	// period's: the cache keeps running totals.
	cacheAt gwstate.Counters
	// keys are the lookup hashes of the comparable requests (agree_full
	// and differ) since the shadow started, at most maxDistinctKeys of
	// them: distinct_keys, the widening's count of distinct API keys
	// (docs/design/fast-admission-widening.md section 8.1 item 3).
	// keysSince is when the set began, by the edge's clock: a step's gate
	// counts only its own traffic, so a reader takes the figure only from
	// a set begun at or after the step's start (distinct_keys_since).
	keys      map[string]struct{}
	keysSince time.Time
}

// maxDistinctKeys bounds the shadow's set of distinct keys: past it the
// count stays there ("at least"), five times the widening's gate of 200,
// and the set's memory stays small (a 64-byte hash each).
const maxDistinctKeys = 1000

// fullTally is one snapshot's and policy's counts: the classes, the
// fields that differ (differ.<field>, row.<column>), the row read-backs by
// outcome, the decide row's gate for the requests Go would decide and
// their classes (cohort), and the answers Python made from a read-back.
type fullTally struct {
	classes, fields, rows, decide, cohort map[string]int
	readBack                              int
	// windows are the window checks' counts (compareWindowed).
	windows map[string]int
	// streams are the requests passed as body.stream, by the Stage D
	// reason the edge reads for them (Decided.StreamStageD).
	streams map[string]int
	// strict are the classes of the requests whose decision is a limitless
	// strict key's (Decision.StrictLimitless): the gate of
	// fastpath_pilot_strict_keys counts its comparisons there
	// (docs/design/fast-admission-e2-strict-keys.md section 6).
	strict map[string]int
	// softCap are the classes of the requests whose decision is a capped
	// key's (Decision.Cap): the gate of fastpath_pilot_soft_caps counts its
	// comparisons there (docs/design/fast-admission-e2-soft-caps.md section
	// 6). caps are the cap checks' counts (compareCapped).
	softCap, caps map[string]int
	// async are the async-v1 counts (§4.4 of
	// docs/design/fast-admission-e2-g15-async.md), by the line's map name
	// (asyncCounts).
	async map[string]map[string]int
}

// The async-v1 count maps, each keyed by population first (plain,
// affinity, or for async_seen unparsed), in the line's order:
//
//   - async_seen: every followed request whose X-TR-Settlement-Mode is
//     exactly ["async-v1"], whatever it passed with;
//   - async_compared: <pop>.agree or <pop>.differ, an async-v1 request Go
//     composed whose Python 200 was read and compared, by whether its async
//     members alone matched;
//   - async_fields: <pop>.<field>, each async member that differed;
//   - async_shape: <pop>.<shape>, Go's composed shape (snapshot, or
//     false_only.<reason>);
//   - async_python_admitted: <pop>, Python's shape C (its admission on) to
//     any followed async-v1 request, whatever Go did with it; not compared.
const (
	asyncSeen           = "async_seen"
	asyncCompared       = "async_compared"
	asyncFields         = "async_fields"
	asyncShape          = "async_shape"
	asyncPythonAdmitted = "async_python_admitted"
)

var asyncCounts = []string{asyncSeen, asyncCompared, asyncFields, asyncShape, asyncPythonAdmitted}

func newFullTally() *fullTally {
	t := &fullTally{classes: map[string]int{}, fields: map[string]int{}, rows: map[string]int{}, decide: map[string]int{},
		cohort: map[string]int{}, windows: map[string]int{}, streams: map[string]int{}, strict: map[string]int{},
		softCap: map[string]int{}, caps: map[string]int{}, async: map[string]map[string]int{}}
	for _, name := range asyncCounts {
		t.async[name] = map[string]int{}
	}
	return t
}

func (t *fullTally) clone() *fullTally {
	c := &fullTally{classes: clonedCounts(t.classes), fields: clonedCounts(t.fields), rows: clonedCounts(t.rows),
		decide: clonedCounts(t.decide), cohort: clonedCounts(t.cohort), readBack: t.readBack,
		windows: clonedCounts(t.windows), streams: clonedCounts(t.streams), strict: clonedCounts(t.strict),
		softCap: clonedCounts(t.softCap), caps: clonedCounts(t.caps), async: map[string]map[string]int{}}
	for name, m := range t.async {
		c.async[name] = clonedCounts(m)
	}
	return c
}

func clonedCounts(m map[string]int) map[string]int {
	out := make(map[string]int, len(m))
	for k, v := range m {
		out[k] = v
	}
	return out
}

func newFullShadow(cfg DecideShadowConfig, logf func(string, ...any), clock func() time.Time,
	every time.Duration) (*fullShadow, error) {
	if cfg.Cache == nil || cfg.Decides == nil || cfg.Rows == nil {
		return nil, errors.New("edge: the decide shadow needs its cache, the decide table and the rows")
	}
	if cfg.Jobs <= 0 {
		cfg.Jobs = DefaultDecideShadowJobs
	}
	if cfg.SampleEvery <= 0 {
		cfg.SampleEvery = DefaultRowSampleEvery
	}
	if cfg.ReadsPerSecond <= 0 {
		cfg.ReadsPerSecond = DefaultRowReadsPerSecond
	}
	if cfg.Wait <= 0 {
		cfg.Wait = defaultShadowWait
	}
	if every <= 0 {
		every = time.Minute
	}
	sh := &fullShadow{cfg: cfg, logf: logf, clock: clock, every: every,
		decides: newDecideCopy(cfg.Decides, cfg.DecideEvery, clock, logf), jobs: make(chan struct{}, cfg.Jobs),
		budget: maxShadowBytes, tallies: map[string]*fullTally{}, totals: newFullTally(), keys: map[string]struct{}{},
		capRefusedKeys: map[string]struct{}{}, capRefuses: keycap.Refuses}
	if clock != nil {
		sh.keysSince = clock()
	} else {
		sh.keysSince = time.Now()
	}
	sh.limiter.tokens = cfg.ReadsPerSecond
	sh.windowLimiter.tokens = cfg.ReadsPerSecond
	sh.funding = newFundingQueue(cfg.Credit, cfg.ReadsPerSecond, sh.record)
	sh.capLimiter.tokens = cfg.ReadsPerSecond
	sh.capRaceLimiter.tokens = cfg.ReadsPerSecond
	return sh, nil
}

// readLimiter is a bucket of reads: at most rate tokens, refilled at rate a
// second.
type readLimiter struct {
	sync.Mutex
	tokens float64
	at     time.Time
}

// take takes one read from the bucket, refilled at rate a second up to
// rate; false when it holds none.
func (l *readLimiter) take(rate float64) bool {
	l.Lock()
	defer l.Unlock()
	return l.takeAt(rate, time.Now())
}

// takeAt is take as of now, for a caller that holds the lock or alone has
// the bucket.
func (l *readLimiter) takeAt(rate float64, now time.Time) bool {
	if !l.at.IsZero() {
		l.tokens = min(rate, l.tokens+now.Sub(l.at).Seconds()*rate)
	}
	l.at = now
	if l.tokens < 1 {
		return false
	}
	l.tokens--
	return true
}

func (sh *fullShadow) reserve(n int64) bool {
	if sh.bytes.Add(n) > sh.budget {
		sh.bytes.Add(-n)
		return false
	}
	return true
}

func (sh *fullShadow) release(n int64) {
	if n != 0 {
		sh.bytes.Add(-n)
	}
}

// pyAnswer is Python's answer as the shadow read it: its status (0 when
// none came), its bytes as JSON (decoded from gzip by follow), and, when
// they were not read through, why. latency is from the request's arrival
// to the answer's end. rateLimit are its RateLimit-Limit, -Remaining and
// -Reset headers, Python's window decision in its own words (key-windows
// section 8.2), "" where absent; windowReadAt its WindowReadTimestampHeader,
// the instant the rows behind that decision are as of; creditRead its
// CreditRefusalReadHeader, the read of the credit rows a credit refusal
// stands on. evict is what the answer says the cache holds stale, read
// from the answer as it came (answerScope), whatever the copy held.
type pyAnswer struct {
	status       int
	encoding     string
	body         []byte
	why          string
	latency      time.Duration
	rateLimit    [3]string
	windowReadAt string
	creditRead   string
	evict        evictScope
}

// fullJob is one followed request: what the pipeline reads, held at its
// arrival, and Python's answer once it is in. Its tap is whoever's finishes
// second: follow, at its end, marks the job abandoned under mu and finishes
// the tap it finds; a response that comes later is never tapped.
type fullJob struct {
	in      DecideInputs
	digest  string
	held    int64
	answer  chan pyAnswer
	arrived time.Time // the real clock's, for the latency
	// decidePass is the §3 reason the decide path passed the request with,
	// when it ran ("" when it did not): the pipeline's decision is
	// compared, but Python's in-flight refusal is the same call of a request
	// the decide path passed at its own in-flight limit, and unchecked of
	// any other (inFlightAgreed).
	decidePass string

	mu        sync.Mutex
	tap       *tap
	abandoned bool
}

// finished ends the job's tap, whatever still passes through it, and is
// what the tap held of the budget.
func (j *fullJob) finished() int64 {
	j.mu.Lock()
	t := j.tap
	j.abandoned = true
	j.mu.Unlock()
	return t.finish()
}

// isAbandoned is whether follow has given the job up.
func (j *fullJob) isAbandoned() bool {
	j.mu.Lock()
	defer j.mu.Unlock()
	return j.abandoned
}

// deliver hands the job Python's answer; only the first is kept, and it
// never waits.
func (j *fullJob) deliver(a pyAnswer) {
	select {
	case j.answer <- a:
	default:
	}
}

// beginFull follows an authorize the edge is about to pass on, when the
// decide shadow is on: the request's one clock reading, the snapshot, the
// policy and the decide copy held now, and the body the edge read (nil when
// it read none). A request it cannot follow (every job busy, or the byte
// budget spent) is counted as dropped and passes as it came.
func (e *Edge) beginFull(r *http.Request, at time.Time, body []byte, boot BootSeen) *http.Request {
	sh := e.full
	if sh == nil || r.Method != http.MethodPost || !authorizeRoutes[r.URL.Path] {
		return r
	}
	if !sh.reserve(int64(len(body))) {
		sh.dropped.Add(1)
		return r
	}
	select {
	case sh.jobs <- struct{}{}:
	default:
		sh.release(int64(len(body)))
		sh.dropped.Add(1)
		return r
	}
	job := &fullJob{held: int64(len(body)), answer: make(chan pyAnswer, 1), arrived: time.Now(), in: DecideInputs{
		Request: RequestOf(r, at, body, boot),
		Lookup:  sh.cfg.Cache.Lookup, Decide: sh.decides.view(), Enabled: enabledOf(e.Admitter()), Mint: sh.cfg.Mint,
	}}
	if p, ok := r.Context().Value(decidePassedKey{}).(decidePassed); ok {
		job.decidePass = p.reason
	}
	snapshotDigest, policyDigest := "none", "none"
	if e.poller != nil {
		if h := e.poller.snapshot(); h != nil {
			job.in.Snapshot, snapshotDigest = h.snapshot, h.claims.SHA256
		}
	}
	if e.policy != nil {
		if h := e.policy.policy(); h != nil {
			job.in.Policy, policyDigest = h.policy, h.claims.SHA256
		}
	}
	job.digest = "snapshot=" + snapshotDigest + " policy=" + policyDigest
	sh.wg.Add(1)
	go sh.follow(job)
	return r.WithContext(context.WithValue(r.Context(), fullKey{}, job))
}

// tapFull keeps a copy of Python's answer as it passes to the enclave, and
// hands it to the job once the proxy has closed it, with what the answer
// says the cache holds stale (scope, known by then: the body it reads is
// closed before the copy's); nothing is decoded on the proxy's goroutine.
// A job follow has already given up is not tapped.
func (sh *fullShadow) tapFull(resp *http.Response, job *fullJob, scope *answerScope) {
	status, encoding := resp.StatusCode, resp.Header.Get("Content-Encoding")
	rateLimit := [3]string{resp.Header.Get("RateLimit-Limit"), resp.Header.Get("RateLimit-Remaining"),
		resp.Header.Get("RateLimit-Reset")}
	windowReadAt, creditRead := resp.Header.Get(WindowReadTimestampHeader), resp.Header.Get(CreditRefusalReadHeader)
	job.mu.Lock()
	defer job.mu.Unlock()
	if job.abandoned {
		return
	}
	job.tap = &tap{rc: resp.Body, sh: sh, limit: maxShadowResponse, length: resp.ContentLength, onClose: func(t *tap) {
		raw, complete, spent := t.bytes()
		a := pyAnswer{status: status, encoding: encoding, body: raw, latency: time.Since(job.arrived),
			rateLimit: rateLimit, windowReadAt: windowReadAt, creditRead: creditRead, evict: scope.result()}
		switch {
		case spent:
			a.why, a.body = "budget", nil
		case !complete:
			a.why, a.body = "bound", nil
		}
		job.deliver(a)
	}}
	resp.Body = job.tap
}

// decode is Python's answer's bytes as JSON, gunzipped when Python
// compressed them (decision 13: Go never does), and the bytes of the
// budget the decoded copy holds: what may be decoded is reserved before a
// byte is, and what was not used given back. why says why there is none.
func (sh *fullShadow) decode(encoding string, raw []byte) (out []byte, held int64, why string) {
	switch strings.ToLower(strings.TrimSpace(encoding)) {
	case "", "identity":
		return raw, 0, ""
	case "gzip":
	default:
		return nil, 0, "encoding"
	}
	zr, err := gzip.NewReader(bytes.NewReader(raw))
	if err != nil {
		return nil, 0, "encoding"
	}
	limit := min(int64(maxShadowResponse), sh.budget-sh.bytes.Load())
	if limit <= 0 || !sh.reserve(limit) {
		return nil, 0, "budget"
	}
	out, err = io.ReadAll(io.LimitReader(zr, limit+1))
	switch {
	case err != nil:
		sh.release(limit)
		return nil, 0, "encoding"
	case int64(len(out)) > limit && limit < maxShadowResponse:
		sh.release(limit)
		return nil, 0, "budget"
	case int64(len(out)) > limit:
		sh.release(limit)
		return nil, 0, "bound"
	}
	sh.release(limit - int64(len(out)))
	return out, int64(len(out)), ""
}

// follow decides the request, waits for Python's answer, compares, evicts
// what Python's refusal says is behind, and reads back the rows when
// sampled, or queues Python's credit refusal for the read that settles it;
// then gives back its job and its bytes.
func (sh *fullShadow) follow(job *fullJob) {
	defer sh.wg.Done()
	defer func() { <-sh.jobs }()
	decided := sh.safeDecide(job.in)
	// When Go had decided, which may be long after Request.At: that is the
	// request's arrival, before its body.
	decidedAt := sh.clock()
	// An enforcing windowed key's window check, at about the instant
	// Python makes its own, before its answer is awaited.
	windows := sh.checkWindows(decided, job.in.Request.At)
	// A capped key's cap check, at the hand-off too: before Python's
	// authorize has run, so what Python reserves against can be older rows
	// by as long as its authorize takes. Its read carries the key's window
	// check.
	caps := sh.checkCap(decided, job.in.Request.At)
	if caps != nil && caps.windows != nil {
		windows = caps.windows
	}
	var a pyAnswer
	wait := time.NewTimer(sh.cfg.Wait)
	select {
	case a = <-job.answer:
		wait.Stop()
	case <-wait.C:
		a = pyAnswer{why: "wait"}
	}
	// The bytes as JSON, here and not on the proxy's goroutine; a gzip's
	// decoded bytes are the budget's too.
	var decodedHeld int64
	if a.why == "" && a.status != 0 {
		var why string
		if a.body, decodedHeld, why = sh.decode(a.encoding, a.body); why != "" {
			a.why = why
		}
	}
	r := sh.safeCompareCapped(decided, a, windows, caps, job.decidePass)
	if r.race != nil {
		sh.confirmRace(decided.ForShadow(), windows, &r)
	}
	// Python's cap refusal of a request Go read room for: one more read
	// says whether the room is gone.
	sh.confirmCapRace(decided.ForShadow(), &r)
	// The eviction first: it shares its cache with the decide path and
	// waits on no read.
	sh.evict(decided, a, job.in.Request.Body)
	r.key = decided.LookupHash
	// Python's credit refusal of a request Go would have answered: the
	// workspace's rows say whether its balance ran out or a debt mark was
	// missed, those at Go's own read of its facts whether a mark was there
	// for it to see, and the read Python's refusal names whether rows that
	// cover now were short when Python read them. It is counted then: those
	// reads may wait, and neither this job nor its bytes wait for them.
	if sh.confirmFunding(job.digest, decided.ForShadow(), decidedAt, decided.Read, a.creditRead, r) == nil {
		if r.rows && sh.sample() {
			d := decided.ForShadow()
			if r.warm != nil {
				d = r.warm
			}
			sh.readRows(d, &r, a.latency)
		}
		sh.record(job.digest, r)
	}
	sh.release(job.held + decodedHeld + job.finished())
}

func (sh *fullShadow) safeDecide(in DecideInputs) (d Decided) {
	defer func() {
		if recover() != nil {
			d = Decided{Pass: "shadow.decide_failed"}
		}
	}()
	return Decide(in)
}

func (sh *fullShadow) safeCompare(d Decided, a pyAnswer, w *windowRead, decidePass string) (r fullResult) {
	return sh.safeCompareCapped(d, a, w, nil, decidePass)
}

// safeCompareCapped is safeCompare with the cap check the shadow made of a
// capped key's decision (checkCap), nil for none.
func (sh *fullShadow) safeCompareCapped(d Decided, a pyAnswer, w *windowRead, c *capRead,
	decidePass string) (r fullResult) {
	defer func() {
		if recover() != nil {
			r = fullResult{class: ClassUnread + ".compare_failed"}
		}
	}()
	strict := d.ForShadow() != nil && d.ForShadow().StrictLimitless
	softCap := d.ForShadow() != nil && d.ForShadow().Cap != nil
	if leased, ok := leasedUnleased(d, a); ok {
		r = inFlightAgreed(compareCapped(compareWindowed(d, leased, w), d, leased, c), leased, decidePass)
		// Python's own answer carried a ticket: counted as such, and its
		// async members are not the ones compared (G15 section 4.4).
		r.async.pythonAdmitted, r.async.compared, r.async.fields = true, "", nil
		r.strict, r.softCap = strict, softCap
		return r
	}
	d, unleased := messagesUnleased(d, a)
	r = inFlightAgreed(compareCapped(compareWindowed(d, a, w), d, a, c), a, decidePass)
	r.strict, r.softCap, r.unleased = strict, softCap, unleased
	return r
}

// messagesUnleased is Go's decision as it would be without a lease, and true,
// when Python answered an async-v1 /v1/messages request that Go decides under
// one with async_eligible false alone: so it answers one that its pilot did not
// lease (a capped key while fastpath_pilot_soft_caps is shadow, say, or an owner
// that was busy), since only a lease freezes such a request's prices. The rest of
// the 200 is still compared byte for byte. The answer doesn't say whether it was
// leased: a row that was says so once it is read (readRows).
func messagesUnleased(d Decided, a pyAnswer) (Decided, bool) {
	dec := d.ForShadow()
	if dec == nil || dec.Staged.Async().Shape != gwauth.AsyncSnapshot || a.status != http.StatusOK || a.why != "" ||
		pythonAsyncMembers(a.body).shape() != gwauth.AsyncFalseOnly {
		return d, false
	}
	return d.withoutLease()
}

// leasedUnleased is Python's answer as Python would have given it without
// its ticket, and true, when Go's decision is one the edge answers without
// a ticket of its own making and Python answered the request with a ticket
// (shape C). Two decisions are so:
//
//   - a leased answer (Decision.LeasedAnswer): Python's pilot did not lease
//     the request, so its answer is to an unleased authorization, while Go's
//     members are the answer to a leased one, which the edge gives only
//     under its own lease;
//   - a decision that wants a ticket (Async.WantTicket, edge tickets): the
//     edge composes the snapshot answer and splices in the ticket Python's
//     sign-only route returns, after the insert (Composed.WithTicket). The
//     shadow inserts nothing and asks for no ticket, so what it holds is the
//     answer before the splice.
//
// Either way the two answers differ only by the ticket: Python's answer
// without one is its ticketed answer with the ticket and the status URL
// taken out, async_eligible false and, when the ticket was an eligible one,
// invocation_nonce taken out too, which Python writes only beside
// async_eligible true (async_settle.snapshot_projection builds both from
// the same snapshot; gateway.py writes the nonce). So the rest of the 200,
// the reservation, the estimate, the candidates and the snapshot among
// them, is still compared byte for byte. Any other answer is a, false; so
// is a ticketed answer whose bytes are not their own pydantic encoding
// (leasedBytes), which is then compared as it came and differs on its
// shape.
func leasedUnleased(d Decided, a pyAnswer) (pyAnswer, bool) {
	dec := d.ForShadow()
	if dec == nil || !(dec.LeasedAnswer || dec.Staged.Async().WantTicket) || a.status != http.StatusOK ||
		a.why != "" || pythonAsyncMembers(a.body).shape() != asyncShapeTicket {
		return a, false
	}
	body, ok := leasedBytes(a.body)
	if !ok {
		return a, false
	}
	a.body = body
	return a, true
}

// leasedBytes is a ticketed 200 with settlement_ticket, settlement_status_url
// and settlement_activity removed, async_eligible false and, when
// async_eligible was true, invocation_nonce removed (Python's 200 carries
// it only beside async_eligible true, or on a replay, which carries no
// ticket), re-encoded as the 200 is (pyjson.DumpsPydantic); false when the
// body does not decode to an object whose data is one, or is not already
// its own encoding, so that the removal is the only change.
func leasedBytes(raw []byte) ([]byte, bool) {
	tree, err := pyjson.Decode(raw)
	if err != nil {
		return nil, false
	}
	top, ok := tree.(pyjson.Object)
	if !ok || len(top) != 1 || top[0].Key != "data" {
		return nil, false
	}
	data, ok := top[0].Value.(pyjson.Object)
	if !ok {
		return nil, false
	}
	if same, err := pyjson.DumpsPydantic(top); err != nil || !bytes.Equal(same, raw) {
		return nil, false
	}
	eligible, _ := memberOf(data, "async_eligible").(bool)
	kept := make(pyjson.Object, 0, len(data))
	for _, m := range data {
		switch m.Key {
		case "settlement_ticket", "settlement_status_url", "settlement_activity":
			continue
		case "invocation_nonce":
			if eligible {
				continue
			}
		case "async_eligible":
			m.Value = false
		}
		kept = append(kept, m)
	}
	out, err := pyjson.DumpsPydantic(pyjson.Object{{Key: "data", Value: kept}})
	if err != nil {
		return nil, false
	}
	return out, true
}

// inFlightAgreed is r, unless Python refused the request at its per-key
// in-flight gate (inFlightRefusal with one of inFlightMessages, read
// through), which the pipeline's comparison makes a would-admit. Go answered
// nothing either way.
//
// A request the decide path passed at its own per-key in-flight limit
// (inflight.key, decision 14) is passed.inflight.key: both gates count one
// key's in-flight authorizes in their own process (Python narrowing its
// limit to 2 while a reserve of the key runs around its workspace queue),
// and both declined to serve the key's request at that instant.
//
// Any other request is inflight_unchecked.<the decide path's pass>
// (inflight_unchecked.not_decided with no decide path): Go's gate holds a
// slot only while the decide path decides a request. A pass after the gate
// gives the slot back ((*Edge).decide's deferred leave) before Python's
// authorize takes Python's, and a pass before it never took one. The key's
// requests that Go passed are in Python's count and never in Go's, so Go's
// count says nothing of what Python's gate saw.
//
// Only that refusal: any other refusal (a 401, a 402, a window, the ingress
// limiter's 429, a 429 not read through) is a gate the pipeline holds or no
// gate at all, and stays what the pipeline's comparison makes it, since the
// pipeline would decide the key's next request the same way with a slot
// free.
func inFlightAgreed(r fullResult, a pyAnswer, decidePass string) fullResult {
	if r.class != ClassWouldAdmit+".429."+inFlightRefusal || !slices.Contains(inFlightMessages, errorOf(a).message) {
		return r
	}
	switch decidePass {
	case PassInFlightKey:
		r.class = ClassGoPassed + "." + PassInFlightKey
	case "":
		r.class = ClassInFlightUnchecked + "." + inFlightNotDecided
	default:
		r.class = ClassInFlightUnchecked + "." + decidePass
	}
	r.fields, r.race = nil, nil
	return r
}

// fullResult is one comparison: its class, the fields that differ, whether
// Python answered from a read-back, the decide row's gate (when Go would
// decide), whether the rows are worth reading back, Python's ids for that
// read, and, for a differ.affinity_warm, Go's decision in Python's warm
// order, whose rows that read compares; windows are the window check's
// counts (compareWindowed).
type fullResult struct {
	class    string
	fields   []string
	readBack bool
	gate     string
	decided  bool
	rows     bool
	py       pythonIDs
	rowsOf   string
	warm     *Decision
	async    asyncResult
	windows  []string
	stream   string
	race     *raceCandidate
	// funding is the credit read that settled, or failed to settle,
	// Python's credit refusal (confirmFunding); nil for any other answer.
	funding *fundingRead
	// strict: Go's decision is a limitless strict key's
	// (Decision.StrictLimitless), whose class the strict map counts too.
	strict bool
	// softCap: Go's decision is a capped key's (Decision.Cap), whose class
	// the soft_cap map counts too; caps are the cap check's counts and
	// capNote its room and need for a critical line (compareCapped).
	// capRace: Python refused the cap of a request Go's check admitted, a
	// race candidate until the re-read settles it (confirmCapRace); nil for
	// any other comparison. nearCapRefused: the comparison is one the
	// caps map counts near.cap_refused, whose key the gate's floor counts.
	softCap        bool
	caps           []string
	capNote        string
	capRace        *capRaceCandidate
	nearCapRefused bool
	// unleased: the 200 was compared as one that no lease admitted
	// (messagesUnleased), which the row must bear out.
	unleased bool
	// key is the request's lookup hash (Decided.LookupHash), for
	// distinct_keys; never logged.
	key string
}

// asyncResult is one followed request's async-v1 counts (asyncCounts): its
// population ("" for a request not exactly async-v1), Go's composed shape
// ("" when Go composed none), whether its async members were compared
// ("agree" or "differ", "" when not) and the members that differed, and
// whether Python answered shape C.
type asyncResult struct {
	pop, shape, compared string
	fields               []string
	pythonAdmitted       bool
}

// pythonIDs are Python's per-request values from its 200.
type pythonIDs struct {
	authorization, reservation string
}

// compareFull is the comparison of what Go would have answered with what
// Python answered (compareClass), with the request's async-v1 population
// and, when Go composed it, its shape. Python's async members are read
// once, from any 200 read through, and feed both the comparison and the
// ticket count: Python's shape C to an async-v1 request is
// async_python_admitted whatever Go did with it (passed before the compose
// or composed), and never compared (G15 §3.6, §4.4).
func compareFull(d Decided, a pyAnswer) fullResult {
	var py asyncMembers
	if a.status == http.StatusOK && a.why == "" {
		py = pythonAsyncMembers(a.body)
	}
	r := compareClass(d, a, py)
	r.async.pop = d.AsyncPop
	r.stream = d.StreamStageD
	if dec := d.ForShadow(); dec != nil && d.AsyncPop != "" {
		r.async.shape = asyncShapeName(dec.Staged.Async())
	}
	if d.AsyncPop != "" && py.shape() == asyncShapeTicket {
		r.async.pythonAdmitted, r.async.compared, r.async.fields = true, "", nil
	}
	return r
}

// asyncShapeName is a composed shape as async_shape counts it: snapshot,
// or false_only.<reason>.
func asyncShapeName(a gwauth.Async) string {
	if a.Shape == gwauth.AsyncFalseOnly {
		return a.Shape + "." + a.Reason
	}
	return a.Shape
}

// compareClass classes the comparison. Python's status classifies whenever
// it came, its body read or not: a refusal whose body was not read is a
// refusal all the same. py are Python's async members (compareFull).
func compareClass(d Decided, a pyAnswer, py asyncMembers) fullResult {
	read := a.why == ""
	if d.ForShadow() == nil {
		reason := d.Pass
		switch {
		case strings.HasPrefix(reason, "cache."):
			return fullResult{class: ClassStale + "." + strings.TrimPrefix(reason, "cache.")}
		case a.status == http.StatusOK:
			return fullResult{class: ClassPythonAnsweredGoPassed + "." + reason}
		case a.status == 0:
			return fullResult{class: ClassUnread + "." + a.why}
		}
		return fullResult{class: ClassGoPassed + "." + reason}
	}
	r := fullResult{decided: true, gate: d.DecideGate}
	// Go's decision for an enforcing windowed key holds no verdict on its
	// windows: Python's window refusal is not one Go would have made.
	unchecked := d.ForShadow().Windows != nil && a.status == http.StatusTooManyRequests
	if !read {
		switch {
		case a.status == 0 || a.status == http.StatusOK:
			r.class = ClassUnread + "." + a.why
		case a.status >= 500:
			// A pause 503 is told from Python's others by its body alone.
			r.class = ClassPythonError + "." + strconv.Itoa(a.status) + ".unread"
		case unchecked:
			r.class = ClassWindowUnchecked + "." + strconv.Itoa(a.status) + ".unread"
		default:
			r.class = ClassWouldAdmit + "." + strconv.Itoa(a.status) + ".unread"
		}
		return r
	}
	refusal := errorOf(a)
	switch {
	case a.status == http.StatusOK:
		return compareAnswer(d.ForShadow(), a.body, py, r)
	case a.status == http.StatusConflict && refusal.kind == "conflict":
		// Another body under the key: Go's insert would have found the
		// scope taken and passed (insert.scope_taken).
		r.class = ClassGoPassed + ".insert.scope_taken"
	case a.status == http.StatusServiceUnavailable && refusal.message == unavailableMessage:
		r.class = ClassPythonUnavailable
	case a.status == http.StatusServiceUnavailable && refusal.message == strictBusyMessage &&
		d.ForShadow().StrictLimitless:
		r.class = ClassStrictPythonBusy
	case a.status >= 500 && !(a.status == http.StatusServiceUnavailable && refusal.message == pauseMessage):
		r.class = ClassPythonError + "." + strconv.Itoa(a.status)
	case unchecked && refusal.kind == windowRefusal:
		r.class = ClassWindowUnchecked + "." + strconv.Itoa(a.status) + "." + refusal.kind
	default:
		r.class = ClassWouldAdmit + "." + strconv.Itoa(a.status) + "." + refusal.kind
	}
	return r
}

// refusalOf is an error answer's type (bounded to a name) and message.
type refusalOf struct{ kind, message string }

func errorOf(a pyAnswer) refusalOf {
	out := refusalOf{kind: "other"}
	if a.status == http.StatusOK {
		return out
	}
	tree, err := pyjson.Decode(a.body)
	top, ok := tree.(pyjson.Object)
	if err != nil || !ok {
		return out
	}
	e, _ := memberOf(top, "error").(pyjson.Object)
	if kind, _ := memberOf(e, "type").(string); errorType.MatchString(kind) {
		out.kind = kind
	}
	out.message, _ = memberOf(e, "message").(string)
	return out
}

func memberOf(o pyjson.Object, key string) any {
	for _, m := range o {
		if m.Key == key {
			return m.Value
		}
	}
	return nil
}

// timingKeys are §6 item 15's, in order.
var timingKeys = []string{"total_ms", "spanner_rpcs", "key_lookup_ms", "routing_ms", "store_ms", "post_commit_ms"}

// compareAnswer is Python's 200 against Go's: Go's decision staged again
// under Python's authorization and reservation ids (the generation id
// follows by rule) and rendered with Python's timing values, byte for byte,
// as inserted or as after a read-back (sorted tags, §6). An idempotent
// replay is the scope taken (Go's insert would have passed). An async-v1
// request's async members (G15 §4.4) are compared too, apart from the
// whole: against Go's additions from the candidates the comparison used,
// Python's warm ones for a differ.affinity_warm, Go's cold ones otherwise,
// each member by its bytes; py are Python's (pythonAsyncMembers).
func compareAnswer(d *Decision, raw []byte, py asyncMembers, r fullResult) fullResult {
	tree, err := pyjson.Decode(raw)
	top, ok := tree.(pyjson.Object)
	data, isData := memberOf(top, "data").(pyjson.Object)
	if err != nil || !ok || !isData || len(top) != 1 {
		r.class, r.fields = ClassDifferAny, []string{"differ.shape"}
		r.async = compareAsync(d.Staged.Async(), py)
		return r
	}
	if replay, _ := memberOf(data, "idempotent_replay").(bool); replay {
		r.class = ClassPythonAnsweredGoPassed + ".insert.scope_taken"
		return r
	}
	r.async = compareAsync(d.Staged.Async(), py)
	r.py.authorization, _ = memberOf(data, "authorization_id").(string)
	r.py.reservation, _ = memberOf(data, "credit_reservation_id").(string)
	r.rows = r.py.authorization != ""
	timing, shaped := timingOf(memberOf(data, "timing"))
	staged, err := d.Restage(r.py.authorization, r.py.reservation, d.Input.IdempotencyKey, d.Input.At)
	if err != nil {
		// Python's ids are not ones Go would write: compared as Go's own.
		staged = d.Staged
		r.fields = append(r.fields, "differ.ids")
	}
	// The envelope is not in the 200; any will do to render it.
	composed, err := staged.Finish("shadow", d.Input.At.UTC())
	if err != nil {
		r.class, r.fields = ClassDifferAny, append(r.fields, "differ.compose")
		return r
	}
	if len(r.fields) == 0 && shaped {
		if ok, readBack := renders(composed, timing, raw); ok {
			r.class, r.readBack = ClassAgreeFull, readBack
			return r
		}
		if warm, warmStaged, ok, readBack := warmBytes(d, staged, data, raw, timing); ok {
			// Python's bytes are Go's decision with a remembered
			// endpoint promoted: Go's answer differs, for a session Go
			// cannot read (§1 item 5). Its async members are the warm
			// candidates' (G15 §4.4).
			r.class, r.fields, r.warm, r.readBack = ClassDifferAny, []string{FieldAffinityWarm}, warm, readBack
			r.async = compareAsync(warmStaged.Async(), py)
			return r
		}
	}
	goTree, _ := pyjson.Decode(composed.Render(timing, false))
	goTop, _ := goTree.(pyjson.Object)
	goData, _ := memberOf(goTop, "data").(pyjson.Object)
	r.fields = append(r.fields, differences(goData, data, shaped, asyncDifferencesOf(staged.Async(), py))...)
	if len(r.fields) == 0 {
		r.fields = []string{"differ.bytes"}
	}
	r.class = ClassDifferAny
	return r
}

// renders: raw is composed's 200 with Python's timing, as inserted, or,
// readBack, as after a read-back (tags sorted, §6).
func renders(composed gwauth.Composed, timing gwauth.Timing, raw []byte) (ok, readBack bool) {
	switch {
	case bytes.Equal(composed.Render(timing, false), raw):
		return true, false
	case bytes.Equal(composed.Render(timing, true), raw):
		return true, true
	}
	return false, false
}

// warmBytes: Python's 200 is Go's decision, under Python's ids as staged,
// rendered with Python's candidates where they are a warm re-rank of Go's
// cold order (Decision.warmOf), as inserted or, readBack, after a
// read-back; warm is that decision and restaged its staging under
// Python's ids.
func warmBytes(d *Decision, staged gwauth.Staged, data pyjson.Object, raw []byte,
	timing gwauth.Timing) (warm *Decision, restaged gwauth.Staged, ok, readBack bool) {
	warm, ok = d.warmOf(candidateIDs(memberOf(data, "route_candidates")))
	if !ok {
		return nil, gwauth.Staged{}, false, false
	}
	in := staged.Input()
	restaged, err := warm.Restage(in.AuthorizationID, in.ReservationID, in.IdempotencyKey, in.At)
	if err != nil {
		return nil, gwauth.Staged{}, false, false
	}
	composed, err := restaged.Finish("shadow", in.At.UTC())
	if err != nil {
		return nil, gwauth.Staged{}, false, false
	}
	ok, readBack = renders(composed, timing, raw)
	return warm, restaged, ok, readBack
}

// The async members' differ fields (G15 §4.4).
const (
	FieldAsyncEligible       = "differ.async_eligible"
	FieldBillingSnapshot     = "differ.billing_snapshot"
	FieldBillingSnapshotHash = "differ.billing_snapshot_hash"
	FieldAsyncShape          = "differ.async_shape"
)

// asyncMemberKeys are the members an async-v1 200 can add, in the order
// Python adds them (G15 §2.2).
var asyncMemberKeys = []string{"async_eligible", "billing_snapshot", "billing_snapshot_hash", "settlement_ticket",
	"settlement_status_url", "settlement_activity"}

// asyncShapeTicket is Python's shape C, which Go never composes.
const asyncShapeTicket = "ticket"

// asyncMembers are a 200's async members as sent: each member's bytes, by
// name (§4.4 compares the members' bytes, not their decoded values).
type asyncMembers map[string][]byte

// pythonAsyncMembers are the async members of Python's 200 body, each one's
// bytes exactly as Python sent them: nil when the body is not an object
// whose data is one.
func pythonAsyncMembers(raw []byte) asyncMembers {
	var top struct {
		Data map[string]json.RawMessage `json:"data"`
	}
	if json.Unmarshal(raw, &top) != nil || top.Data == nil {
		return nil
	}
	out := asyncMembers{}
	for _, k := range asyncMemberKeys {
		if v, ok := top.Data[k]; ok {
			out[k] = v
		}
	}
	return out
}

// shape is the shape the members are: gwauth's AsyncNone, AsyncFalseOnly
// (A) or AsyncSnapshot (B), a ticket (C), or "other".
func (m asyncMembers) shape() string {
	var present []string
	for _, k := range asyncMemberKeys {
		if _, ok := m[k]; ok {
			present = append(present, k)
		}
	}
	switch {
	case len(present) == 0:
		return gwauth.AsyncNone
	case slices.Equal(present, asyncMemberKeys[:1]):
		return gwauth.AsyncFalseOnly
	case slices.Equal(present, asyncMemberKeys[:3]):
		return gwauth.AsyncSnapshot
	case slices.Contains(present, "settlement_ticket"):
		return asyncShapeTicket
	}
	return "other"
}

// asyncDifferencesOf are the fields on which Go's composed async members,
// each encoded as the 200 renders it, and Python's differ: async_eligible,
// the shape, and, both being shape B, the snapshot's bytes, or with those
// equal the hash's (an encoder defect).
func asyncDifferencesOf(goAsync gwauth.Async, py asyncMembers) []string {
	g := asyncMembers{}
	for _, m := range goAsync.Members {
		b, err := pyjson.DumpsPydantic(m.Value)
		if err != nil {
			return []string{FieldAsyncShape} // Stage encoded them already
		}
		g[m.Key] = b
	}
	var out []string
	if !bytes.Equal(g["async_eligible"], py["async_eligible"]) {
		out = append(out, FieldAsyncEligible)
	}
	shape := g.shape()
	switch {
	case shape != py.shape():
		out = append(out, FieldAsyncShape)
	case shape != gwauth.AsyncSnapshot:
	case !bytes.Equal(g["billing_snapshot"], py["billing_snapshot"]):
		out = append(out, FieldBillingSnapshot)
	case !bytes.Equal(g["billing_snapshot_hash"], py["billing_snapshot_hash"]):
		out = append(out, FieldBillingSnapshotHash)
	}
	return out
}

// compareAsync compares Go's composed async members with Python's (nil
// when Python's 200 did not read as one): nothing for a request Go composed
// none for. A Python ticket is compareFull's to count, never compared.
func compareAsync(goAsync gwauth.Async, py asyncMembers) asyncResult {
	var out asyncResult
	if goAsync.Shape == "" || goAsync.Shape == gwauth.AsyncNone {
		return out
	}
	out.compared, out.fields = "agree", asyncDifferencesOf(goAsync, py)
	if len(out.fields) > 0 {
		out.compared = "differ"
	}
	return out
}

// candidateIDs are the endpoint ids of a 200's route_candidates, in order.
func candidateIDs(v any) []string {
	l, _ := v.([]any)
	var out []string
	for _, c := range l {
		o, _ := c.(pyjson.Object)
		id, _ := memberOf(o, "endpoint_id").(string)
		out = append(out, id)
	}
	return out
}

// timingOf is Python's data.timing: its values when it has §6's six keys
// in order, each a non-negative integer (shaped); else zeros.
func timingOf(v any) (gwauth.Timing, bool) {
	o, ok := v.(pyjson.Object)
	if !ok || len(o) != len(timingKeys) {
		return gwauth.Timing{}, false
	}
	values := make([]int64, len(o))
	for i, m := range o {
		n, isNumber := m.Value.(interface{ String() string })
		if m.Key != timingKeys[i] || !isNumber {
			return gwauth.Timing{}, false
		}
		x, err := strconv.ParseInt(n.String(), 10, 64)
		if err != nil || x < 0 {
			return gwauth.Timing{}, false
		}
		values[i] = x
	}
	return gwauth.Timing{TotalMS: values[0], SpannerRPCs: values[1], KeyLookupMS: values[2], RoutingMS: values[3],
		StoreMS: values[4], PostCommitMS: values[5]}, true
}

// differences are the fields of data on which Go's and Python's differ
// (§11): each top-level member by name, the estimate's float twin apart
// from its microdollars, the candidates' order, each candidate member by
// name, the timing's shape, and the members' order. The async members are
// compared by their bytes (asyncDifferencesOf), and async is what that
// found.
func differences(goData, pyData pyjson.Object, timingShaped bool, async []string) []string {
	var out []string
	add := func(f string) {
		if !slices.Contains(out, "differ."+f) {
			out = append(out, "differ."+f)
		}
	}
	keys := func(o pyjson.Object) []string {
		k := make([]string, len(o))
		for i, m := range o {
			k[i] = m.Key
		}
		return k
	}
	goKeys, pyKeys := keys(goData), keys(pyData)
	for _, k := range union(goKeys, pyKeys) {
		if slices.Contains(asyncMemberKeys, k) {
			continue // by their bytes: async
		}
		g, p := memberOf(goData, k), memberOf(pyData, k)
		switch k {
		case "timing":
			if !timingShaped {
				add("timing")
			}
			continue
		case "estimated_cost":
			if !reflect.DeepEqual(g, p) && reflect.DeepEqual(memberOf(goData, "estimated_cost_microdollars"),
				memberOf(pyData, "estimated_cost_microdollars")) {
				add("estimate_float")
			}
			continue
		case "estimated_cost_microdollars":
			if !reflect.DeepEqual(g, p) {
				add("estimate")
			}
			continue
		case "route_candidates":
			if !reflect.DeepEqual(g, p) {
				candidateDifferences(g, p, add)
			}
			continue
		}
		if !slices.Contains(goKeys, k) || !slices.Contains(pyKeys, k) || !reflect.DeepEqual(g, p) {
			add(k)
		}
	}
	for _, f := range async {
		add(strings.TrimPrefix(f, "differ."))
	}
	if len(out) == 0 && !slices.Equal(goKeys, pyKeys) {
		add("key_order")
	}
	return out
}

func candidateDifferences(g, p any, add func(string)) {
	gl, _ := g.([]any)
	pl, _ := p.([]any)
	if !slices.Equal(candidateIDs(g), candidateIDs(p)) {
		add("candidates")
		return
	}
	for i := range gl {
		go1, _ := gl[i].(pyjson.Object)
		py1, _ := pl[i].(pyjson.Object)
		var gk, pk []string
		for _, m := range go1 {
			gk = append(gk, m.Key)
		}
		for _, m := range py1 {
			pk = append(pk, m.Key)
		}
		for _, k := range union(gk, pk) {
			if !slices.Contains(gk, k) || !slices.Contains(pk, k) || !reflect.DeepEqual(memberOf(go1, k), memberOf(py1, k)) {
				add("route_candidates." + k)
			}
		}
		if !slices.Equal(gk, pk) && slices.Equal(sortedCopy(gk), sortedCopy(pk)) {
			add("route_candidates.key_order")
		}
	}
}

func union(a, b []string) []string {
	out := slices.Clone(a)
	for _, k := range b {
		if !slices.Contains(out, k) {
			out = append(out, k)
		}
	}
	return out
}

func sortedCopy(s []string) []string {
	c := slices.Clone(s)
	sort.Strings(c)
	return c
}

// evict drops what the cache holds of a request Python refused (401, 402
// or 403) or whose workspace it paused (its pause 503), as the answer says
// (a.evict: answerScope's one reading of the answer as Python sent it, which
// the decide path evicts by too, whatever the shadow's copy held): the
// lookup hash the request named, cached or not (read from the body
// leniently when the request did not parse), alone, or with its workspace
// when the cache said which.
func (sh *fullShadow) evict(d Decided, a pyAnswer, body []byte) {
	if a.evict == evictNone {
		return
	}
	lookup := d.LookupHash
	if lookup == "" {
		lookup = lenientLookupHash(body)
	}
	if a.evict == evictKey {
		if lookup != "" {
			sh.cfg.Cache.EvictKey(lookup)
			sh.evictions.Add(1)
			sh.periodEvictions.Add(1)
		}
		return
	}
	if lookup != "" {
		sh.cfg.Cache.Evict(lookup)
		sh.evictions.Add(1)
		sh.periodEvictions.Add(1)
	}
	if d.Workspace != "" {
		sh.cfg.Cache.EvictWorkspace(d.Workspace)
		sh.evictions.Add(1)
		sh.periodEvictions.Add(1)
	}
}

// lenientLookupHash is the body's api_key_lookup_hash for an eviction when
// the strict parse passed the request: any top-level string of it,
// stripped, printable ASCII, at most 256 bytes; "" otherwise. An eviction
// of a hash the cache does not hold is harmless.
func lenientLookupHash(body []byte) string {
	var b struct {
		Lookup *string `json:"api_key_lookup_hash"`
	}
	if json.Unmarshal(body, &b) != nil || b.Lookup == nil {
		return ""
	}
	s := strings.TrimSpace(*b.Lookup)
	if s == "" || len(s) > 256 || !printableASCII(s) {
		return ""
	}
	return s
}

// sample is one comparable request in SampleEvery, within ReadsPerSecond
// (a bucket of that many tokens refilled at that rate).
func (sh *fullShadow) sample() bool {
	if sh.sampled.Add(1)%int64(sh.cfg.SampleEvery) != 0 {
		return false
	}
	l := &sh.limiter
	l.Lock()
	defer l.Unlock()
	now := time.Now()
	if !l.at.IsZero() {
		l.tokens = min(sh.cfg.ReadsPerSecond, l.tokens+now.Sub(l.at).Seconds()*sh.cfg.ReadsPerSecond)
	}
	l.at = now
	if l.tokens < 1 {
		return false
	}
	l.tokens--
	return true
}

// readRows reads back the rows Python wrote for its authorization and
// compares every column with the rows Go would have written for the same
// decision, staged under Python's ids, instant, envelope and end of life
// (and its minted idempotency key, when the request presented none).
func (sh *fullShadow) readRows(d *Decision, r *fullResult, latency time.Duration) {
	ctx, cancel := context.WithTimeout(context.Background(), rowReadTimeout)
	stored, found, err := sh.cfg.Rows.ReadAuthorizationForCompare(ctx, r.py.authorization)
	cancel()
	switch {
	case err != nil:
		r.rowsOf = "read_failed"
		return
	case !found:
		r.rowsOf = "missing"
		return
	}
	r.rowsOf, r.fields = compareRows(d, stored, r.fields, latency)
	if r.unleased && r.rowsOf != "python_not_leased" && stored.Authorization.LeaseID.Valid {
		// Leased after all: its answer owed the snapshot that its lease froze.
		r.rowsOf, r.fields = rowsDiffer(rowMoved(stored.Authorization)), append(r.fields, FieldAsyncShape)
	}
}

// rowsDiffer is the rows tally's word for a difference, of a row that Python's
// settle, refund or heartbeat reached first or of one as the authorize left it.
func rowsDiffer(moved bool) string {
	if moved {
		return "moved_on_differ"
	}
	return "differ"
}

// mintedKeyForm is str(uuid4()), the form of a key Go mints (and Python).
var mintedKeyForm = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)

// compareRows is Python's rows against Go's: the outcome for the rows
// tally, and the fields with any row.<column> appended. Python's values put
// in Go's place are checked as far as Go can: its created_at within the
// request's arrival and its answer (latency) and rowSkew, its minted
// idempotency key of the form Go mints. A row Python's settle or heartbeat
// reached first is compared on the columns those leave alone (moved_on).
func compareRows(d *Decision, stored store.AuthorizationForCompare, fields []string,
	latency time.Duration) (string, []string) {
	a := stored.Authorization
	moved := rowMoved(a)
	payloadTree, err := pyjson.Decode([]byte(a.Payload.StringVal))
	payload, ok := payloadTree.(pyjson.Object)
	if !a.Payload.Valid || err != nil || !ok {
		if !moved {
			return "differ", append(fields, "row.payload")
		}
		payload = nil
	}
	envelope, leased := memberOf(payload, "fastpath_envelope").(string)
	if !leased && !moved {
		// Python took today's path, not the pilot's lease (its owner was
		// busy, say): its rows are not the cohort's. Only a lease marks one.
		if a.LeaseMark.Valid {
			return "differ", append(fields, "row.lease_mark")
		}
		return "python_not_leased", fields
	}
	before := len(fields)
	arrival := d.Input.At
	if a.CreatedAt.Before(arrival.Add(-rowSkew)) || a.CreatedAt.After(arrival.Add(latency+rowSkew)) {
		fields = append(fields, "row.created_at_skew")
	}
	key, scopeKnown := d.Input.IdempotencyKey, true
	if !d.Identity.Presented {
		minted, _ := memberOf(payload, "idempotency_key").(string)
		switch {
		case minted == "" && moved:
			// A settle that rewrote the payload took Python's minted key
			// with it: the scope is not Go's to remake.
			scopeKnown = false
		case !mintedKeyForm.MatchString(minted):
			fields = append(fields, "row.idempotency_key_form")
			key = minted
		default:
			key = minted
		}
	}
	eol := a.CreatedAt
	if text, isText := memberOf(payload, "fastpath_end_of_life").(string); isText {
		if eol, err = time.Parse(time.RFC3339Nano, text); err != nil {
			return "differ", append(fields, "row.payload.fastpath_end_of_life")
		}
	} else if !moved {
		return "differ", append(fields, "row.payload.fastpath_end_of_life")
	}
	staged, err := d.Restage(a.AuthorizationID, a.ReservationID.StringVal, key, a.CreatedAt)
	if err != nil {
		return "differ", append(fields, "row.ids")
	}
	composed, err := staged.Finish(envelope, eol)
	if err != nil {
		return "differ", append(fields, "row.payload.fastpath_end_of_life")
	}
	fields = append(fields, authorizationDifferences(composed.Authorization, a, payload, moved)...)
	if !scopeKnown && stored.Reservation != nil {
		composed.Reservation.IdempotencyScope = stored.Reservation.IdempotencyScope.StringVal
	}
	exactExpiry := marks.HasHeartbeats(composed.Authorization.LeaseMark)
	fields = append(fields, reservationDifferences(composed.Reservation, stored.Reservation, latency, moved, exactExpiry)...)
	switch {
	case len(fields) > before:
		return rowsDiffer(moved), fields
	case moved:
		return "moved_on", fields
	}
	return "agree", fields
}

// rowMoved: Python's settle, refund or heartbeat reached the row before the
// shadow read it. A heartbeat_seq of 0 is authorize's own, written on every
// row with a pricing snapshot (a stream Stage D lets in, storage_gcp.py),
// so it is not one (docs/design/fast-admission-streams.md section 8.4): only
// a heartbeat's seq, from 1, or its instant is.
func rowMoved(a store.StoredAuthorization) bool {
	return a.Settled || a.TerminalAt.Valid || a.StartedAt.Valid || (a.HeartbeatSeq.Valid && a.HeartbeatSeq.Int64 != 0) ||
		a.HeartbeatAt.Valid || a.FinalizationOutcome.Valid
}

func nullString(s *string) any {
	if s == nil {
		return nil
	}
	return *s
}

func nullInt64(n *int64) any {
	if n == nil {
		return nil
	}
	return *n
}

func ns(v interface{ IsNull() bool }, value any) any {
	if v.IsNull() {
		return nil
	}
	return value
}

// authorizationDifferences: every column of tr_gateway_authorization (the
// 13 typed columns included, which Python reads before the payload's copy
// of each, so a typed column Go would leave NULL that Python fills, or the
// reverse, is caught only here), and the payload member by member.
// With moved (Python's settle or heartbeat reached the row first) only the
// columns those leave alone are compared, and not the payload.
func authorizationDifferences(g gwauth.AuthorizationRow, p store.StoredAuthorization, pyPayload pyjson.Object,
	moved bool) []string {
	var out []string
	// Only a lease marks a row. One that moved on before it was read may have
	// been admitted without, its payload no longer saying so (compareRows).
	mark := nullString(&g.LeaseMark)
	if g.LeaseMark == "" || !p.LeaseID.Valid {
		mark = nil
	}
	// Nor has a request that does not stream its prices frozen without a lease,
	// as a stream's are (docs/design/fast-admission-not-streaming.md).
	snapshot := nullString(g.PricingSnapshot)
	if !p.LeaseID.Valid && frozenByLease(g) {
		snapshot = nil
	}
	cols := []struct {
		name     string
		go_, py_ any
	}{
		{"authorization_id", g.AuthorizationID, p.AuthorizationID},
		{"workspace_id", g.WorkspaceID, p.WorkspaceID},
		{"key_hash", g.KeyHash, p.KeyHash},
		{"reservation_id", g.ReservationID, ns(p.ReservationID, p.ReservationID.StringVal)},
		{"model_id", g.ModelID, p.ModelID},
		{"provider", g.Provider, p.Provider},
		{"usage_type", g.UsageType, p.UsageType},
		{"estimated_microdollars", g.EstimatedMicrodollars, p.EstimatedMicrodollars},
		{"settled", false, p.Settled},
		{"created_at", g.CreatedAt.UnixMicro(), p.CreatedAt.UnixMicro()},
		{"terminal_at", nil, ns(p.TerminalAt, p.TerminalAt.Time)},
		{"idempotency_fingerprint", g.IdempotencyFingerprint, ns(p.IdempotencyFingerprint, p.IdempotencyFingerprint.StringVal)},
		{"finalization_outcome", nil, ns(p.FinalizationOutcome, p.FinalizationOutcome.StringVal)},
		{"finalized_cost_microdollars", nil, ns(p.FinalizedCostMicrodollars, p.FinalizedCostMicrodollars.Int64)},
		{"started_at", nil, ns(p.StartedAt, p.StartedAt.Time)},
		{"heartbeat_seq", nullInt64(g.HeartbeatSeq), ns(p.HeartbeatSeq, p.HeartbeatSeq.Int64)},
		{"heartbeat_at", nil, ns(p.HeartbeatAt, p.HeartbeatAt.Time)},
		{"heartbeat_hash", nil, ns(p.HeartbeatHash, p.HeartbeatHash.StringVal)},
		{"selected_endpoint_id", nil, ns(p.SelectedEndpointID, p.SelectedEndpointID.StringVal)},
		{"delivered_usage", nil, ns(p.DeliveredUsage, p.DeliveredUsage.StringVal)},
		{"pricing_snapshot", snapshot, ns(p.PricingSnapshot, p.PricingSnapshot.StringVal)},
		{"stage_d_boot_kid", g.StageDBootKid, ns(p.StageDBootKid, p.StageDBootKid.StringVal)},
		{"invocation_nonce", nullString(g.InvocationNonce), ns(p.InvocationNonce, p.InvocationNonce.StringVal)},
		{"gateway_request_id", nullString(g.GatewayRequestID), ns(p.GatewayRequestID, p.GatewayRequestID.StringVal)},
		{"lease_mark", mark, ns(p.LeaseMark, p.LeaseMark.StringVal)},
	}
	for _, c := range cols {
		if moved && !settleStable[c.name] {
			continue
		}
		if c.go_ != c.py_ {
			out = append(out, "row."+c.name)
		}
	}
	if !moved && g.Payload != p.Payload.StringVal {
		goTree, _ := pyjson.Decode([]byte(g.Payload))
		goPayload, _ := goTree.(pyjson.Object)
		var keys []string
		for _, m := range goPayload {
			keys = append(keys, m.Key)
		}
		for _, m := range pyPayload {
			keys = append(keys, m.Key)
		}
		named := false
		for _, k := range union(keys, nil) {
			if !reflect.DeepEqual(memberOf(goPayload, k), memberOf(pyPayload, k)) {
				f := "row.payload." + k
				if !slices.Contains(out, f) {
					out = append(out, f)
					named = true
				}
			}
		}
		if !named {
			out = append(out, "row.payload")
		}
	}
	return out
}

// frozenByLease is whether the row's prices are frozen because a lease admits
// it, and not because it streams: its payload has that as the reason.
func frozenByLease(g gwauth.AuthorizationRow) bool {
	tree, _ := pyjson.Decode([]byte(g.Payload))
	payload, _ := tree.(pyjson.Object)
	reason, _ := memberOf(payload, "stage_d_reason").(string)
	return gwauth.LeasedSnapshot(reason)
}

// settleStable are the columns of either row that settle, refund and
// heartbeat leave as the authorize wrote them: a stream's frozen
// pricing_snapshot among them (docs/design/fast-admission-streams.md
// section 8.4), so a stream's row a heartbeat moved still compares it.
var settleStable = map[string]bool{
	"authorization_id": true, "workspace_id": true, "key_hash": true, "reservation_id": true, "model_id": true,
	"provider": true, "usage_type": true, "estimated_microdollars": true, "created_at": true,
	"idempotency_fingerprint": true, "stage_d_boot_kid": true, "invocation_nonce": true, "pricing_snapshot": true,
	"lease_mark": true,
	"ws_shard":   true, "credit_shard": true, "key_shard": true, "hold_usage_type": true, "idempotency_scope": true,
}

// reservationDifferences: every stored column of tr_reservation (Spanner computes
// open_shard and open_expires_at from settled, reservation_id and expires_at); for a
// second-marked row (exactExpiry), expires_at must match Go's exactly because both sides
// derive it from the same end_of_life timestamp; for other rows, Python's is
// at least Go's (Python reads its clock again for it, §5) and at most the
// request's latency and rowSkew later. created_at is the commit's timestamp on
// either path (§5), which no reading of Go's names: it is compared as present,
// not by value.
func reservationDifferences(g gwauth.ReservationRow, p *store.StoredReservation, latency time.Duration,
	moved, exactExpiry bool) []string {
	if p == nil {
		return []string{"row.reservation.missing"}
	}
	var out []string
	cols := []struct {
		name     string
		go_, py_ any
	}{
		{"reservation_id", g.ReservationID, p.ReservationID},
		{"workspace_id", g.WorkspaceID, ns(p.WorkspaceID, p.WorkspaceID.StringVal)},
		{"key_hash", g.KeyHash, ns(p.KeyHash, p.KeyHash.StringVal)},
		{"ws_shard", int64(0), ns(p.WsShard, p.WsShard.Int64)},
		{"credit_shard", int64(0), p.CreditShard},
		{"key_shard", int64(0), ns(p.KeyShard, p.KeyShard.Int64)},
		{"credit_reserved_micro", int64(0), ns(p.CreditReservedMicro, p.CreditReservedMicro.Int64)},
		{"key_reserved_micro", int64(0), ns(p.KeyReservedMicro, p.KeyReservedMicro.Int64)},
		{"actual_micro", nil, ns(p.ActualMicro, p.ActualMicro.Int64)},
		{"hold_usage_type", g.HoldUsageType, ns(p.HoldUsageType, p.HoldUsageType.StringVal)},
		{"settled_usage_type", nil, ns(p.SettledUsageType, p.SettledUsageType.StringVal)},
		{"authorization_id", g.AuthorizationID, ns(p.AuthorizationID, p.AuthorizationID.StringVal)},
		{"settled", false, p.Settled},
		{"idempotency_scope", g.IdempotencyScope, ns(p.IdempotencyScope, p.IdempotencyScope.StringVal)},
		{"idempotency_fingerprint", g.IdempotencyFingerprint, ns(p.IdempotencyFingerprint, p.IdempotencyFingerprint.StringVal)},
		{"created_at", true, p.CreatedAt.Valid},
		{"terminal_at", nil, ns(p.TerminalAt, p.TerminalAt.Time)},
	}
	for _, c := range cols {
		if moved && !settleStable[c.name] {
			continue
		}
		if c.go_ != c.py_ {
			out = append(out, "row.reservation."+c.name)
		}
	}
	if exactExpiry {
		if !p.ExpiresAt.Valid || !p.ExpiresAt.Time.Equal(g.ExpiresAt) {
			out = append(out, "row.reservation.expires_at")
		}
	} else if !p.ExpiresAt.Valid || p.ExpiresAt.Time.Before(g.ExpiresAt) ||
		p.ExpiresAt.Time.After(g.ExpiresAt.Add(latency+rowSkew)) {
		out = append(out, "row.reservation.expires_at")
	}
	return out
}

// record counts a comparison, in its snapshot's and policy's tally and the
// running totals, and logs a critical one at once.
func (sh *fullShadow) record(digest string, r fullResult) {
	sh.mu.Lock()
	defer sh.mu.Unlock()
	t := sh.tallies[digest]
	if t == nil {
		t = newFullTally()
		sh.tallies[digest] = t
	}
	if comparable := r.class == ClassAgreeFull || r.class == ClassDifferAny; comparable && r.key != "" &&
		len(sh.keys) < maxDistinctKeys {
		sh.keys[r.key] = struct{}{}
	}
	for _, tally := range []*fullTally{t, sh.totals} {
		tally.classes[r.class]++
		for _, f := range r.fields {
			boundedTo(tally.fields, f, maxShadowReasons*4)
		}
		if r.rowsOf != "" {
			tally.rows[r.rowsOf]++
		}
		if r.decided {
			gate := r.gate
			if gate == "" {
				gate = "on"
			}
			tally.decide[gate]++
			boundedTo(tally.cohort, r.class, maxShadowReasons*4)
		}
		if r.readBack {
			tally.readBack++
		}
		for _, w := range r.windows {
			tally.windows[w]++
		}
		for _, c := range r.caps {
			tally.caps[c]++
		}
		if r.softCap {
			boundedTo(tally.softCap, r.class, maxShadowReasons*4)
		}
		if r.stream != "" {
			tally.streams[r.stream]++
		}
		if r.strict {
			boundedTo(tally.strict, r.class, maxShadowReasons*4)
		}
		if a := r.async; a.pop != "" {
			tally.async[asyncSeen][a.pop]++
			if a.shape != "" {
				tally.async[asyncShape][a.pop+"."+a.shape]++
			}
			if a.compared != "" {
				tally.async[asyncCompared][a.pop+"."+a.compared]++
			}
			for _, f := range a.fields {
				tally.async[asyncFields][a.pop+"."+f]++
			}
			if a.pythonAdmitted {
				tally.async[asyncPythonAdmitted][a.pop]++
			}
		}
	}
	if sh.races.count(r, time.Now()) && sh.raceLogs < maxDifferLogs {
		sh.raceLogs++
		c := r.race
		sh.logf("fastpath edge decide shadow window race: class=%s key=%s window=%s go=%d reread=%d python=%d gap=%d %s",
			r.class, c.keyHashPrefix, c.window, c.first, c.reread, c.python, c.first-c.python, digest)
	}
	if r.nearCapRefused && r.key != "" && len(sh.capRefusedKeys) < maxDistinctKeys {
		sh.capRefusedKeys[r.key] = struct{}{}
	}
	// One line a cap race candidate, whatever the re-read made of it, so a
	// confirmed race, which pages nobody, can be read (section 6).
	if c := r.capRace; c != nil && sh.capRaceLogs < maxDifferLogs {
		sh.capRaceLogs++
		sh.logf("fastpath edge decide shadow cap race: class=%s key=%s hold=%d room=%d need=%d%s %s", r.class,
			c.keyHashPrefix, c.hold, c.room, c.need, c.note(), digest)
	}
	sh.fundingRaces.count(r)
	if f := r.funding; f != nil && sh.fundingLogs < maxDifferLogs {
		sh.fundingLogs++
		sh.logf("fastpath edge decide shadow funding: class=%s %s %s", r.class, f.line(), digest)
	}
	pages := strings.HasPrefix(r.class, ClassWouldAdmit+".") || strings.HasPrefix(r.class, ClassWindowRaceUnconfirmed+".") ||
		strings.HasPrefix(r.class, ClassCapRaceUnconfirmed+".")
	if pages && sh.critical < maxCriticalLogs {
		sh.critical++
		note := windowNote(r.windows) + r.capNote + r.funding.note()
		if sh.cfg.Alert != nil {
			sh.cfg.Alert(AlertWouldAdmit, digest, "the edge would have answered an authorize Python refused: "+r.class+note)
		} else {
			sh.logf("fastpath edge decide shadow CRITICAL: class=%s%s %s", r.class, note, digest)
		}
	}
	if len(r.fields) > 0 && sh.differs < maxDifferLogs {
		sh.differs++
		sh.logf("fastpath edge decide shadow differs: class=%s fields=%s rows=%s %s", r.class, strings.Join(r.fields, ","),
			orNone(r.rowsOf), digest)
	}
}

// run logs the counts each period and refreshes the decide copy, until ctx
// ends. It never waits for the requests followed: handlers may still begin
// following when ctx ends (a server shutting down serves its in-flight
// requests); WaitDecideShadow, once they have returned, waits and logs the
// last counts.
func (sh *fullShadow) run(ctx context.Context) {
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		sh.decides.run(ctx)
	}()
	ticker := time.NewTicker(sh.every)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			wg.Wait()
			return
		case <-ticker.C:
			sh.flush()
		}
	}
}

// flush logs and resets the period's counts: one INFO line a snapshot and
// policy, and one for the requests not followed.
func (sh *fullShadow) flush() {
	sh.mu.Lock()
	defer sh.mu.Unlock()
	digests := make([]string, 0, len(sh.tallies))
	for d := range sh.tallies {
		digests = append(digests, d)
	}
	sort.Strings(digests)
	for _, d := range digests {
		t := sh.tallies[d]
		would := 0
		for c, n := range t.classes {
			if strings.HasPrefix(c, ClassWouldAdmit+".") {
				would += n
			}
		}
		line := "fastpath edge decide shadow: %s agree_full=%d differ=%d would_admit_python_refused=%d read_back=%d " +
			"classes=%s fields=%s rows=%s decide=%s cohort=%s windows=%s"
		args := []any{d, t.classes[ClassAgreeFull], t.classes[ClassDifferAny], would, t.readBack, jsonOf(t.classes),
			jsonOf(t.fields), jsonOf(t.rows), jsonOf(t.decide), jsonOf(t.cohort), jsonOf(t.windows)}
		for _, name := range asyncCounts {
			line += " " + name + "=%s"
			args = append(args, jsonOf(t.async[name]))
		}
		line += " streams=%s strict=%s soft_cap=%s caps=%s"
		args = append(args, jsonOf(t.streams), jsonOf(t.strict), jsonOf(t.softCap), jsonOf(t.caps))
		sh.logf(line, args...)
	}
	// Every count of the line is the period's, the cache's too: its own
	// are totals, so the line logs what they grew by since the last. The
	// one exception is distinct_keys, the node's distinct keys among its
	// comparable requests since the shadow started, a number only and
	// bounded (maxDistinctKeys): a key seen in two periods is one key, so
	// a reader takes a node's largest figure, never a sum
	// (fastpathwatch's edge report). distinct_keys_since is when the set
	// began, in unix seconds floored (an integer, as the line's reader
	// takes every plain count): the figure counts traffic from then, so a
	// reader takes it only from a set begun at or after its span's start.
	line := "fastpath edge decide shadow: dropped=%d evictions=%d distinct_keys=%d distinct_keys_since=%d"
	args := []any{sh.dropped.Swap(0), sh.periodEvictions.Swap(0), len(sh.keys), sh.keysSince.Unix()}
	if c, ok := sh.cfg.Cache.(cacheCounters); ok {
		n, was := c.Counters(), sh.cacheAt
		sh.cacheAt = n
		line += " cache_unrefreshed=%d cache_dropped=%d cache_read_failures=%d cache_read_timeouts=%d"
		args = append(args, n.Unrefreshed-was.Unrefreshed, n.Dropped-was.Dropped, n.ReadFailures-was.ReadFailures,
			n.ReadTimeouts-was.ReadTimeouts)
	}
	// As distinct_keys, the node's figure since distinct_keys_since, never a
	// period's to sum: the distinct keys among the near.cap_refused
	// comparisons (the soft caps' gate, section 6).
	line += " soft_cap_near_refused_keys=%d"
	args = append(args, len(sh.capRefusedKeys))
	sh.logf(line, args...)
	sh.raceAlerts(time.Now())
	sh.fundingRaceAlerts(time.Now())
	sh.tallies, sh.critical, sh.differs, sh.raceLogs, sh.fundingLogs = map[string]*fullTally{}, 0, 0, 0, 0
	sh.capRaceLogs = 0
}

// DecideShadowCounts are the full-response shadow's counts since the edge
// started: by class, by field, by row read-back outcome, by the decide
// row's gate and, of the requests Go would decide, by class (Cohort), and
// the answers Python made from a read-back, the requests not followed
// (dropped) and the cache evictions Python's refusals made. Async are the
// async-v1 counts by the line's map name (async_seen, async_compared,
// async_fields, async_shape, async_python_admitted), Windows the window
// checks' (compareWindowed).
type DecideShadowCounts struct {
	Classes, Fields, Rows, Decide, Cohort, Windows map[string]int
	// Streams are the requests passed as body.stream by the Stage D reason
	// the edge reads for them (Decided.StreamStageD).
	Streams map[string]int
	// Strict are the classes of the limitless strict keys' decisions (the
	// line's strict map).
	Strict map[string]int
	// SoftCap are the classes of the capped keys' decisions (the line's
	// soft_cap map), Caps their cap checks' counts (its caps map).
	SoftCap, Caps map[string]int
	// SoftCapNearRefusedKeys is soft_cap_near_refused_keys: the distinct
	// lookup hashes among the near.cap_refused comparisons, at most
	// maxDistinctKeys, counted since DistinctKeysSince.
	SoftCapNearRefusedKeys int
	Async                  map[string]map[string]int
	ReadBack               int
	Dropped, Evictions     int64
	// DistinctKeys is distinct_keys: the distinct lookup hashes among the
	// comparable requests (agree_full and differ), at most maxDistinctKeys,
	// counted since DistinctKeysSince (distinct_keys_since).
	DistinctKeys      int
	DistinctKeysSince time.Time
}

// DecideShadowCounts are the counts now; zero with the shadow off.
func (e *Edge) DecideShadowCounts() DecideShadowCounts {
	if e.full == nil {
		return DecideShadowCounts{}
	}
	sh := e.full
	sh.mu.Lock()
	t := sh.totals.clone()
	keys, capRefusedKeys := len(sh.keys), len(sh.capRefusedKeys)
	sh.mu.Unlock()
	return DecideShadowCounts{Classes: t.classes, Fields: t.fields, Rows: t.rows, Decide: t.decide, Cohort: t.cohort,
		Windows: t.windows, Streams: t.streams, Strict: t.strict, SoftCap: t.softCap, Caps: t.caps,
		Async: t.async, ReadBack: t.readBack, Dropped: sh.dropped.Load(), Evictions: sh.evictions.Load(),
		DistinctKeys: keys, DistinctKeysSince: sh.keysSince, SoftCapNearRefusedKeys: capRefusedKeys}
}

// DecideShadowOn reports the full-response shadow configured.
func (e *Edge) DecideShadowOn() bool { return e.full != nil }

// WaitDecideShadow waits for every request the full-response shadow
// follows to be compared (at shutdown, after the edge's handlers have
// returned, so no read the shadow makes outlives the store's client).
//
// It is called only once no handler can begin following a request: the
// WaitGroup it waits on is the handlers' to add to. A credit refusal that
// still waits for a read then waits no longer, and pages (fundingQueue). It
// then logs the period's last counts.
func (e *Edge) WaitDecideShadow() {
	if e.full != nil {
		e.full.wg.Wait()
		e.full.funding.stop()
		e.full.flush()
	}
}

// checkWindows is the shadow's window check of a decision for an enforcing
// windowed key (section 8.2 item 1): the decide path's read and evaluation,
// off the request path, within ReadsPerSecond of its own. nil when the
// decision needs none, no reader is configured, or the limiter refuses
// (the comparison is then window_unchecked, as before the read).
func (sh *fullShadow) checkWindows(d Decided, at time.Time) *windowRead {
	dec := d.ForShadow()
	// A capped key's windows are checked on its cap read (checkCap).
	if dec == nil || dec.Windows == nil || dec.Cap != nil || sh.cfg.Windows == nil || !sh.windowSample() {
		return nil
	}
	w := readWindows(context.Background(), sh.cfg.Windows, dec, at, time.Now().Add(WindowReadBudget))
	return &w
}

// checkCap is the shadow's cap check of a decision for a capped key
// (docs/design/fast-admission-e2-soft-caps.md section 6): the decide path's
// read and evaluation with nothing pending (readCap; the shadow answers
// nothing, so it keeps no pending sum), off the request path, within
// ReadsPerSecond of its own (capLimiter). nil when the decision needs none,
// no reader is configured, or the limiter refuses (a cap refusal of
// Python's is then cap_unchecked).
func (sh *fullShadow) checkCap(d Decided, at time.Time) *capRead {
	dec := d.ForShadow()
	if dec == nil || dec.Cap == nil || sh.cfg.Caps == nil || !sh.capLimiter.take(sh.cfg.ReadsPerSecond) {
		return nil
	}
	c := readCap(context.Background(), sh.cfg.Caps, dec, at, time.Now().Add(WindowReadBudget))
	return &c
}

// compareCapped is r, the comparison so far (compareWindowed's), with the
// cap check's verdict for a capped key's decision (section 6); r itself for
// any other decision. The cap comes before the windows, as in the decide
// path.
//
// Go would admit (ten holds of room on every row): Python's 200 is compared
// as any, and its refusal is what the comparison made it. For a 402 of the
// cap that is a cap race candidate, unconfirmed (and so paging) until the
// re-read settles it (confirmCapRace): with that much room Python's own
// reserve accepts the request on whichever row it tries, so its refusal is
// a defect of Go's read or arithmetic, or the room spent between Go's read
// and Python's reserve. Go would pass (any key_cap.* reason): Python's 200
// is python_answered_go_passed by that reason (benign: near the cap Python
// answers, with its own hold), its refusal passed by it. No verdict (c nil):
// Python's refusal that says it is the cap's is cap_unchecked; a 402 whose
// body was not read may be a credit refusal, and keeps its class.
//
// The counts add the read, its latency and the verdict, and the two the
// gate's floors read (section 6). admit.answered is a check that admits
// (the cap, and the key's windows where it has them) whose request reached
// Python's own cap check and was answered by it: a 200 Python authorized
// afresh (compared, agree_full or differ), or a 402 that names the cap. A
// 5xx, a 429, a credit refusal, a 200 not read and an idempotent replay did
// not reach that check, and say nothing of it. near.cap_refused is a check
// that passed as key_cap.near, and no other reason, where Python answered
// the cap's 402 (Python's cap refusals seen on checked requests); the keys
// of those are counted too (record's capRefusedKeys).
func compareCapped(r fullResult, d Decided, a pyAnswer, c *capRead) fullResult {
	dec := d.ForShadow()
	if dec == nil || dec.Cap == nil {
		return r
	}
	capRefused := a.status == http.StatusPaymentRequired && a.why == "" && errorOf(a).kind == capRefusal
	if c == nil {
		r.caps = []string{"read.none"}
		if r.class == ClassWouldAdmit+".402."+capRefusal {
			r.class = ClassCapUnchecked + strings.TrimPrefix(r.class, ClassWouldAdmit)
		}
		return r
	}
	v := c.verdict
	r.caps = []string{"read.made", windowLatency(c.took), capOutcome(v)}
	authorized := a.status == http.StatusOK && (r.class == ClassAgreeFull || r.class == ClassDifferAny)
	switch {
	case c.admits() && (authorized || capRefused):
		r.caps = append(r.caps, "admit.answered")
	case v.Pass == keycap.PassNear && capRefused:
		r.caps = append(r.caps, "near.cap_refused")
		r.nearCapRefused = true
	}
	if v.Decided {
		r.capNote = " caps=" + strings.Join(r.caps, ",") + " room=" + strconv.FormatInt(v.Room, 10) + " need=" +
			strconv.FormatInt(v.Need, 10)
	}
	refused := false
	for _, class := range []string{ClassWouldAdmit, ClassWindowUnchecked, ClassWindowRaceUnconfirmed,
		ClassGoPassed + ".key_window"} {
		refused = refused || strings.HasPrefix(r.class, class+".")
	}
	switch {
	case v.Admit() && r.class == ClassWouldAdmit+".402."+capRefusal:
		// Unconfirmed until the re-read settles it (confirmCapRace).
		prefix := dec.KeyHash
		if len(prefix) > keyHashPrefixLen {
			prefix = prefix[:keyHashPrefixLen]
		}
		r.class = ClassCapRaceUnconfirmed + strings.TrimPrefix(r.class, ClassWouldAdmit)
		r.capRace = &capRaceCandidate{keyHashPrefix: prefix, hold: dec.Estimate, room: v.Room, need: v.Need}
	case v.Admit():
	case refused:
		r.class, r.race = ClassGoPassed+"."+v.Pass, nil
	case a.status == http.StatusOK:
		r = fullResult{class: ClassPythonAnsweredGoPassed + "." + v.Pass, decided: true, gate: r.gate, async: r.async,
			windows: r.windows, stream: r.stream, caps: r.caps}
	}
	return r
}

// capRaceCandidate is Python's cap refusal of a request Go read ten holds
// of room for, as the shadow's line and its page tell it: the key hash's
// first characters (as a window race's line carries them, enough to tell
// one key's repeats, not the hash), the request's hold, the room and the
// need of Go's first read, and what the re-read made of it
// (confirmCapRace): the outcome, why, and, when the re-read's rows were the
// cap's, whole and current (reread), their largest room and the rooms
// together.
type capRaceCandidate struct {
	keyHashPrefix string
	hold          int64
	room, need    int64
	outcome, why  string
	reread        bool
	most, pooled  int64
}

// How a re-read settles a cap race candidate. The confirmed case is a value
// of its own, never what an empty or unknown reason comes to.
const (
	capRaceConfirmed   = "confirmed"
	capRaceRefuted     = "refuted"
	capRaceUnconfirmed = "unconfirmed"
)

// capRaceRows names, by keycap.Refuses' reason, why rows that were read
// settle nothing: they are not the cached cap's, whole and current.
var capRaceRows = map[string]string{keycap.PassRows: "rows", keycap.PassConfigDrift: "drift",
	keycap.PassOverflow: "overflow"}

// capRaceOutcome is what a re-read's rows make of a cap race candidate, by
// keycap.Refuses' reading of them. Confirmed only when the reading says
// Python's reserve refuses the hold on rows it measured; refuted only when
// it says those rows still hold the hold. Anything else is unconfirmed, a
// reason this does not list included (other): no reading comes to
// confirmed for want of a name.
func capRaceOutcome(got keycap.Refusal) (outcome, why string) {
	switch {
	case got.Refuses && got.Measured && got.Why == "":
		return capRaceConfirmed, "no_room"
	case !got.Refuses && got.Measured && got.Why == keycap.RefusesRoom:
		return capRaceRefuted, "room"
	}
	why, listed := capRaceRows[got.Why]
	if !listed {
		why = "other"
	}
	return capRaceUnconfirmed, why
}

// note is what the candidate's line and its page say of the re-read: how it
// settled the candidate and why, and the re-read's largest row room and
// pooled room, or none where its rows gave no rooms.
func (c *capRaceCandidate) note() string {
	most, pooled := "none", "none"
	if c.reread {
		most, pooled = strconv.FormatInt(c.most, 10), strconv.FormatInt(c.pooled, 10)
	}
	settled := "unsettled"
	if c.outcome != "" {
		settled = c.outcome + "." + c.why
	}
	return " reread_most=" + most + " reread_pooled=" + pooled + " why=" + settled
}

// confirmCapRace settles a cap race candidate (compareCapped), after
// Python's answer, with one strong read more of the key's rows, right away,
// within ReadsPerSecond of its own (capRaceLimiter) and WindowReadBudget.
// Go's first read, at the hand-off, found ten holds of room on every row;
// Python then refused the cap. The race is confirmed (ClassCapRace,
// counted, never paged) only when the rows read now are still exactly the
// cached shards, their limits still add up to the cached cap, and Python's
// own predicate fails on them for this request's hold however it is tried:
// no row has the room, nor have all together (keycap.Refuses), so the room
// Go read is gone, spent between its read and Python's reserve. Rows that
// still hold the hold refute it: Python refused what the rows take, the
// critical would-admit. No re-read (no reader, the limiter, a failed or
// late read), rows that are not the cached cap's whole and current
// (shards, drift, an overflow) and any reading this does not know leave it
// unconfirmed (ClassCapRaceUnconfirmed), which pages as a would-admit
// does: it cannot be told from a defect of Go's read.
//
// The candidate carries what the re-read found (its outcome, why, and the
// rooms it measured) for its line (record) and, appended to capNote here,
// for its page.
func (sh *fullShadow) confirmCapRace(dec *Decision, r *fullResult) {
	c := r.capRace
	if c == nil || dec == nil || dec.Cap == nil {
		return
	}
	suffix := strings.TrimPrefix(r.class, ClassCapRaceUnconfirmed)
	c.outcome, c.why = capRaceUnconfirmed, "limiter"
	if sh.cfg.Caps != nil && sh.capRaceLimiter.take(sh.cfg.ReadsPerSecond) {
		ctx, cancel := context.WithTimeout(context.Background(), WindowReadBudget)
		rows, err := sh.cfg.Caps.ReadKeyCap(ctx, dec.KeyHash)
		cancel()
		if err != nil {
			c.why = "unread"
		} else {
			got := sh.capRefuses(dec.Cap.Limit, dec.Cap.Shards, rows, dec.Estimate)
			c.reread, c.most, c.pooled = got.Measured, got.Most, got.Pooled
			c.outcome, c.why = capRaceOutcome(got)
		}
	}
	switch c.outcome {
	case capRaceConfirmed:
		r.class = ClassCapRace + suffix
		r.caps = append(r.caps, "race.confirmed")
	case capRaceRefuted:
		r.class = ClassWouldAdmit + suffix
		r.caps = append(r.caps, "race.refuted")
	default:
		r.caps = append(r.caps, "race.unconfirmed."+c.why)
	}
	r.capNote += c.note()
}

// windowSample is one window read within ReadsPerSecond (a bucket of that
// many tokens refilled at that rate), apart from the row read-backs'.
func (sh *fullShadow) windowSample() bool {
	l := &sh.windowLimiter
	l.Lock()
	defer l.Unlock()
	now := time.Now()
	if !l.at.IsZero() {
		l.tokens = min(sh.cfg.ReadsPerSecond, l.tokens+now.Sub(l.at).Seconds()*sh.cfg.ReadsPerSecond)
	}
	l.at = now
	if l.tokens < 1 {
		return false
	}
	l.tokens--
	return true
}

// compareWindowed is compareFull with the window check's verdict, when the
// shadow made one (section 8.2 item 3). Go would admit: Python's 200 is
// compared as any, and its window refusal, no longer window_unchecked, is
// window_race when Python's evidence shows a settle between the two reads
// (windowRace), else the critical would-admit. Go would pass (any
// key_window.* reason): Python's 200 is python_answered_go_passed by that
// reason (benign), its refusal passed by it. Either way the counts add the
// read, its latency, the verdict and how Python's RateLimit-* headers
// compare with Go's limit, remaining and reset (windowFields).
func compareWindowed(d Decided, a pyAnswer, w *windowRead) fullResult {
	r := compareFull(d, a)
	if w == nil {
		if dec := d.ForShadow(); dec != nil && dec.Windows != nil {
			r.windows = []string{"read.none"}
		}
		return r
	}
	v := w.verdict
	r.windows = append([]string{"read.made", windowLatency(w.took), windowOutcome(v)}, windowFields(v, a)...)
	unchecked := strings.HasPrefix(r.class, ClassWindowUnchecked+".")
	switch {
	case v.Admit() && unchecked:
		class := ClassWouldAdmit
		if r.race = windowRace(d.ForShadow(), w, a); r.race != nil {
			// Unconfirmed until the re-read settles it (confirmRace).
			class, r.race.unconfirmed = ClassWindowRaceUnconfirmed, "unchecked"
		}
		r.class = class + strings.TrimPrefix(r.class, ClassWindowUnchecked)
	case v.Admit():
	case unchecked || strings.HasPrefix(r.class, ClassWouldAdmit+"."):
		r.class = ClassGoPassed + "." + v.Pass
	case a.status == http.StatusOK:
		r = fullResult{class: ClassPythonAnsweredGoPassed + "." + v.Pass, decided: true, gate: r.gate,
			async: r.async, windows: r.windows}
	}
	return r
}

// windowRefused reads the window of Python's 429 from its message
// (spend_windows.spend_window_limit_error_message), "" for another.
var windowRefused = regexp.MustCompile(`^API key (daily|weekly|monthly) spend limit exceeded; `)

// windowFields compares Go's window decision (when it computed Python's)
// with Python's, read from its 200's or 429's RateLimit-* headers and, on a
// 429, its message's window: window.agree, or window.differ.limit,
// window.differ.remaining.<size of the difference>, window.differ.reset
// (window.reset_1s for one second, the two clocks), window.differ.window;
// window.python_none when Python's answer carries no decision. Where the
// two read the same limit and remaining, window.same_inputs.agree or
// .disagree says whether the verdicts agree (section 8.3: one disagreement
// is a parity bug).
func windowFields(v keywindow.Verdict, a pyAnswer) []string {
	if !v.Decided || (a.status != http.StatusOK && a.status != http.StatusTooManyRequests) {
		return nil
	}
	var py [3]int64
	for i, h := range a.rateLimit {
		n, err := strconv.ParseInt(h, 10, 64)
		if err != nil || len(h) > 20 {
			return []string{"window.python_none"}
		}
		py[i] = n
	}
	var out []string
	if py[0] != v.Limit {
		out = append(out, "window.differ.limit")
	}
	if d := py[1] - v.Remaining; d != 0 {
		size := "gt_1000000"
		switch {
		case -1000 <= d && d <= 1000:
			size = "le_1000"
		case -1_000_000 <= d && d <= 1_000_000:
			size = "le_1000000"
		}
		out = append(out, "window.differ.remaining."+size)
	}
	switch d := py[2] - v.ResetSeconds; {
	case d == 1 || d == -1:
		out = append(out, "window.reset_1s")
	case d != 0:
		out = append(out, "window.differ.reset")
	}
	if a.status == http.StatusTooManyRequests {
		if m := windowRefused.FindStringSubmatch(errorOf(a).message); m == nil || m[1] != string(v.Window) {
			out = append(out, "window.differ.window")
		}
	}
	if py[0] == v.Limit && py[1] == v.Remaining {
		if (a.status == http.StatusOK) == v.Allowed {
			out = append(out, "window.same_inputs.agree")
		} else {
			out = append(out, "window.same_inputs.disagree")
		}
	}
	if len(out) == 0 || (len(out) == 1 && out[0] == "window.same_inputs.agree") {
		out = append(out, "window.agree")
	}
	return out
}

// windowNote is the window counts a critical line adds, "" for none.
func windowNote(windows []string) string {
	if len(windows) == 0 {
		return ""
	}
	return " windows=" + strings.Join(windows, ",")
}

// raceCandidate is Python's window refusal of a request Go read and would
// admit, whose own evidence says Python's read saw more spent than Go's
// (windowRace): the window, Go's remaining there from its first read,
// Python's (RateLimit-Remaining), Go's from the re-read at Python's read
// timestamp that confirms or refutes it (confirmRace; -1 before), that
// timestamp (pythonReadAt, from WindowReadTimestampHeader) or why there is
// none (readAtWhy), why it stayed unconfirmed, and the key hash's first
// characters, for the line that traces it.
type raceCandidate struct {
	window          keywindow.Window
	first, python   int64
	reread          int64
	pythonReadAt    time.Time
	readAtWhy       string
	unconfirmed     string
	keyHashPrefix   string
	refuted, landed bool
}

// readAtForm is the one form Python writes its WindowReadTimestampHeader in
// (spend_windows.key_window_read_timestamp_headers): UTC, exactly nine
// fractional digits, a Z.
var readAtForm = regexp.MustCompile(`^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{9}Z$`)

// pythonReadAt parses Python's WindowReadTimestampHeader: the instant, or
// why there is none (read_at_none when absent, read_at_malformed for
// anything but exactly the form Python writes, or an instant that is not
// one).
func pythonReadAt(h string) (time.Time, string) {
	if h == "" {
		return time.Time{}, "read_at_none"
	}
	if !readAtForm.MatchString(h) {
		return time.Time{}, "read_at_malformed"
	}
	at, err := time.Parse(time.RFC3339Nano, h)
	if err != nil || at.IsZero() {
		return time.Time{}, "read_at_malformed"
	}
	return at.UTC(), ""
}

// keyHashPrefixLen is how much of a key's hash a race's line carries: enough
// to tell one key's repeats, not the hash.
const keyHashPrefixLen = 8

// windowRace is Python's window refusal of a request Go read and would admit
// as a race candidate, or nil: the 429's message names a window Go holds a
// limit for, its RateLimit-Limit is that limit, and its RateLimit-Remaining
// is below the remaining Go's rows leave in that window at the request's
// instant. That alone proves nothing (a refusal of what Go admits always has
// Python's remaining below Go's, a Go defect too), so the candidate pages
// until a re-read confirms it (confirmRace).
func windowRace(dec *Decision, w *windowRead, a pyAnswer) *raceCandidate {
	m := windowRefused.FindStringSubmatch(errorOf(a).message)
	if m == nil || dec == nil || dec.Windows == nil {
		return nil
	}
	window := keywindow.Window(m[1])
	limit := dec.Windows.Limits.Get(window)
	if limit == nil {
		return nil
	}
	pyLimit, err1 := strconv.ParseInt(a.rateLimit[0], 10, 64)
	pyRemaining, err2 := strconv.ParseInt(a.rateLimit[1], 10, 64)
	if err1 != nil || err2 != nil || pyLimit != *limit {
		return nil
	}
	ours, ok := windowRemaining(dec, window, w.rows, w.at)
	if !ok || pyRemaining >= ours {
		return nil
	}
	prefix := dec.KeyHash
	if len(prefix) > keyHashPrefixLen {
		prefix = prefix[:keyHashPrefixLen]
	}
	readAt, why := pythonReadAt(a.windowReadAt)
	return &raceCandidate{window: window, first: ours, python: pyRemaining, reread: -1, pythonReadAt: readAt,
		readAtWhy: why, keyHashPrefix: prefix}
}

// windowRemaining is what rows leave in one window of the decision's key at
// at: Evaluate over that window's limit alone (the other windows' mirrors
// make it a drift pass, which changes no figure). ok is false when the rows
// do not give it (not exactly the key's shards, an overflow).
func windowRemaining(dec *Decision, window keywindow.Window, rows []keywindow.Row, at time.Time) (int64, bool) {
	limit := dec.Windows.Limits.Get(window)
	if limit == nil {
		return 0, false
	}
	var one keywindow.Limits
	switch window {
	case keywindow.Daily:
		one.Daily = limit
	case keywindow.Weekly:
		one.Weekly = limit
	default:
		one.Monthly = limit
	}
	v := keywindow.Evaluate(one, dec.Windows.Shards, rows, dec.Estimate, at)
	return v.Remaining, v.Decided && v.Window == window
}

// confirmRace settles a race candidate, after Python's answer, with one more
// read of the key's rows at exactly Python's read timestamp (its
// WindowReadTimestampHeader; within the window limiter, at most
// WindowReadBudget), evaluated in the candidate's window at the request's
// instant. Those are the rows Python summed, so a Go that reads and sums
// them as Python does leaves exactly Python's remaining there: equal
// confirms the race (ClassWindowRace, counted, never paged), since Go's
// first read then saw less spent only because a settle landed between it and
// Python's. Any other remaining is Go's own reading or arithmetic differing
// from Python's on the same rows: a defect, the critical would-admit. A
// strong re-read could not tell the two apart on a busy key, where settles
// landing after Python's read can hide a small, persistent undercount. No
// timestamp from Python (absent, or not one), no re-read (the limiter, a
// failed or late read, a timestamp past the version retention, rows that do
// not give the window) or a window that has reset since (Python's read or
// now past the window's end) leaves it unconfirmed
// (ClassWindowRaceUnconfirmed), which pages as a would-admit does: it
// cannot be told from a defect.
func (sh *fullShadow) confirmRace(dec *Decision, w *windowRead, r *fullResult) {
	c := r.race
	if c == nil {
		return
	}
	suffix := strings.TrimPrefix(r.class, ClassWindowRaceUnconfirmed)
	switch {
	case c.readAtWhy != "":
		c.unconfirmed = c.readAtWhy
	case sh.cfg.Windows == nil || !sh.windowSample():
		c.unconfirmed = "limiter"
	default:
		again := readWindowsAt(context.Background(), sh.cfg.Windows, dec, w.at, c.pythonReadAt,
			time.Now().Add(WindowReadBudget))
		rem, ok := windowRemaining(dec, c.window, again.rows, w.at)
		resets := keywindow.ResetsAt(c.window, w.at)
		switch {
		case again.verdict.Pass == keywindow.PassUnread:
			c.unconfirmed = "unread"
		case !sh.clock().Before(resets) || !c.pythonReadAt.Before(resets):
			c.unconfirmed = "reset"
		case !ok:
			c.unconfirmed = "rows"
		default:
			c.reread = rem
			c.landed = rem == c.python
			c.refuted = !c.landed
		}
	}
	switch {
	case c.landed:
		r.class = ClassWindowRace + suffix
		r.windows = append(r.windows, "race.confirmed")
	case c.refuted:
		r.class = ClassWouldAdmit + suffix
		r.windows = append(r.windows, "race.refuted")
	default:
		r.windows = append(r.windows, "race.unconfirmed."+c.unconfirmed)
	}
}

// AlertWindowRace is the alert kind of window races past what a race
// explains (section 8.3): over the last hour, confirmed races
// (ClassWindowRace) above RaceRateShare of the window reads the shadow made
// (at least RaceRateMin of them), or one key raced more than RaceKeyRepeats
// times. Not the critical page each would-admit is: each race was confirmed
// by a re-read, so this is a rate to explain (a hot key, a settle path
// slower than usual), not a refusal Go would have missed.
const AlertWindowRace = "edge_window_race"

// The rolling hour of AlertWindowRace.
const (
	RaceRateShare  = 0.0005
	RaceRateMin    = 3
	RaceKeyRepeats = 3
	raceWindow     = time.Hour
	// maxRaceKeys bounds the total race observations retained across all keys
	// in the hour for per-key repeat counts; while full, later races still
	// count toward the aggregate rate, but their per-key observations are
	// dropped.
	maxRaceKeys = 10_000
)

// raceWatch is the rolling hour AlertWindowRace reads: each past period's
// window reads and confirmed races, this period's, each confirmed race's
// key-hash prefix, time and period ordinal, and whether the hour's condition
// (and its rate condition) held at the previous close. Held under the
// shadow's mu.
type raceWatch struct {
	periods      []racePeriod
	reads, races int
	keys         []raceKey
	period       uint64
	alerting     bool
	rateAlerting bool
}

type racePeriod struct {
	at           time.Time
	reads, races int
}

type raceKey struct {
	at     time.Time
	key    string
	period uint64
}

func periodCount(n int) string {
	if n == 1 {
		return "1 period"
	}
	return fmt.Sprintf("%d periods", n)
}

// count adds a comparison at at: a window read made, a confirmed race. It reports
// whether the comparison was a race candidate at all (confirmed, refuted or
// unconfirmed), which the race line traces.
func (w *raceWatch) count(r fullResult, at time.Time) bool {
	if slices.Contains(r.windows, "read.made") {
		w.reads++
	}
	if r.race == nil {
		return false
	}
	if strings.HasPrefix(r.class, ClassWindowRace+".") {
		w.races++
		if len(w.keys) < maxRaceKeys {
			w.keys = append(w.keys, raceKey{at: at, key: r.race.keyHashPrefix, period: w.period})
		}
	}
	return true
}

// raceAlerts closes the period at now and raises AlertWindowRace for the hour
// to now (its race rate, and each key past its repeats) when the hour's
// condition holds and either it did not hold at the previous close or this
// period added a race that counts toward the rate or toward a key's repeats.
func (sh *fullShadow) raceAlerts(now time.Time) {
	w := &sh.races
	closed := w.period
	w.period++
	added := w.races
	w.periods = append(w.periods, racePeriod{now, w.reads, w.races})
	w.reads, w.races = 0, 0
	since := now.Add(-raceWindow)
	for len(w.periods) > 0 && !w.periods[0].at.After(since) {
		w.periods = w.periods[1:]
	}
	for len(w.keys) > 0 && !w.keys[0].at.After(since) {
		w.keys = w.keys[1:]
	}
	reads, races, withRaces := 0, 0, 0
	for _, p := range w.periods {
		reads, races = reads+p.reads, races+p.races
		if p.races > 0 {
			withRaces++
		}
	}
	var what []string
	rateHolds := races >= RaceRateMin && float64(races) > RaceRateShare*float64(reads)
	if rateHolds {
		what = append(what, fmt.Sprintf("%d window races of %d window reads in the last hour, above %.2f%% (races in %s)",
			races, reads, RaceRateShare*100, periodCount(withRaces)))
	}
	perKey := map[string]int{}
	keyPeriods := map[string]int{}
	lastPeriod := map[string]uint64{}
	addedKey := map[string]bool{}
	for _, k := range w.keys {
		perKey[k.key]++
		if last, seen := lastPeriod[k.key]; !seen || last != k.period {
			lastPeriod[k.key] = k.period
			keyPeriods[k.key]++
		}
		if k.period == closed {
			addedKey[k.key] = true
		}
	}
	repeatAdded := false
	for _, key := range slices.Sorted(maps.Keys(perKey)) {
		if perKey[key] > RaceKeyRepeats {
			what = append(what, fmt.Sprintf("key %s raced %d times in the last hour (in %s)", key, perKey[key],
				periodCount(keyPeriods[key])))
			if addedKey[key] {
				repeatAdded = true
			}
		}
	}
	holds := len(what) > 0
	was, wasRate := w.alerting, w.rateAlerting
	w.alerting, w.rateAlerting = holds, rateHolds
	if !holds || (was && !(rateHolds && (!wasRate || added > 0)) && !repeatAdded) {
		return
	}
	message := "the edge's window checks raced Python's past what a race explains: " + strings.Join(what, "; ")
	if sh.cfg.Alert != nil {
		sh.cfg.Alert(AlertWindowRace, "edge decide shadow", message)
		return
	}
	sh.logf("fastpath edge decide shadow ALERT %s: %s", AlertWindowRace, message)
}
