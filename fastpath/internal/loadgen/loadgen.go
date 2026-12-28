// Package loadgen plays the spike's gateways (spike plan §2, §5): each
// generation authorizes, heartbeats if it streams, echoing the deadline it
// was granted, and then settles or refunds as the enclave does (§4.5). A
// stream whose first heartbeat is not accepted sends no terminal; one that
// stops at a later heartbeat settles the usage it delivered; and a terminal
// not answered goes to a retry queue. Generations start at a set rate,
// whatever the ones before are doing, and each one's outcome is recorded, so
// a run says how many were admitted, turned away, charged, refunded, or
// lost, and how long each step took.
package loadgen

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"math/big"
	"math/bits"
	"math/rand/v2"
	"slices"
	"strconv"
	"sync"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// Gateway is a front door as a gateway calls it; frontdoor.Gateway is one.
type Gateway interface {
	Authorize(ctx context.Context, a frontdoor.AuthorizeOf) (frontdoor.Authorized, error)
	Heartbeat(ctx context.Context, hb frontdoor.HeartbeatOf) (frontdoor.HeartbeatAnswer, error)
	Settle(ctx context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, error)
	Refund(ctx context.Context, r frontdoor.RefundOf) (frontdoor.TerminalAnswer, error)
}

// Mix is the load's mix (spike plan §5): the share of generations that
// stream, how many heartbeats a stream sends, the share of terminals that
// refund, a hold's estimate, and the bill as a share of the hold, in
// thousandths, which is above a thousand for a settle that charges more
// than its hold.
type Mix struct {
	StreamShare float64  `json:"stream_share"`
	Heartbeats  []Weight `json:"heartbeats"`
	RefundShare float64  `json:"refund_share"`
	Estimates   []Weight `json:"estimates"`
	BillPermill []Weight `json:"bill_permill"`
}

// Weight is one value of a histogram and its weight.
type Weight struct {
	Value  int64   `json:"value"`
	Weight float64 `json:"weight"`
}

// MaxHeartbeats bounds a stream's heartbeats, so that its usage, ten a
// heartbeat, is a whole number however long it runs.
const MaxHeartbeats = 1 << 20

// ReadMix reads a mix as JSON, such as fastpath/testdata/load-mix.json: one
// object, every field given once and none null, and nothing after it.
func ReadMix(r io.Reader) (Mix, error) {
	data, err := io.ReadAll(io.LimitReader(r, maxMix+1))
	if err != nil {
		return Mix{}, fmt.Errorf("loadgen: the mix: %w", err)
	}
	if len(data) > maxMix {
		return Mix{}, fmt.Errorf("loadgen: the mix is past %d bytes", maxMix)
	}
	if err := onceEach(data); err != nil {
		return Mix{}, err
	}
	return readMix(bytes.NewReader(data))
}

// maxMix bounds a mix file.
const maxMix = 1 << 20

// mixNames are a mix's fields, as written: the decoder matches names
// regardless of case, so "ESTIMATES" would be a second "estimates".
var mixNames = map[string]bool{"stream_share": true, "heartbeats": true, "refund_share": true, "estimates": true,
	"bill_permill": true, "value": true, "weight": true}

// onceEach reports an object in data that names a field twice, or names one
// other than as a mix writes it: the decoder would take the second, onto
// what the first set.
func onceEach(data []byte) error {
	d := json.NewDecoder(bytes.NewReader(data))
	type object struct {
		names map[string]bool
		key   bool // the next token is a field's name
	}
	var open []*object
	for {
		tok, err := d.Token()
		if err == io.EOF {
			return nil
		}
		if err != nil {
			return fmt.Errorf("loadgen: the mix: %w", err)
		}
		var top *object
		if len(open) > 0 {
			top = open[len(open)-1]
		}
		switch tok {
		case json.Delim('{'):
			if top != nil {
				top.key = true
			}
			open = append(open, &object{names: map[string]bool{}, key: true})
			continue
		case json.Delim('['):
			if top != nil {
				top.key = true
			}
			open = append(open, nil)
			continue
		case json.Delim('}'), json.Delim(']'):
			open = open[:len(open)-1]
			continue
		}
		if top == nil {
			continue
		}
		if top.key {
			name := tok.(string)
			if !mixNames[name] {
				return fmt.Errorf("loadgen: the mix names %q, no field as a mix writes it", name)
			}
			if top.names[name] {
				return fmt.Errorf("loadgen: the mix names %q twice in one object", name)
			}
			top.names[name] = true
		}
		top.key = !top.key
	}
}

func readMix(r io.Reader) (Mix, error) {
	type weight struct {
		Value  *int64   `json:"value"`
		Weight *float64 `json:"weight"`
	}
	var raw struct {
		StreamShare *float64  `json:"stream_share"`
		Heartbeats  []*weight `json:"heartbeats"`
		RefundShare *float64  `json:"refund_share"`
		Estimates   []*weight `json:"estimates"`
		BillPermill []*weight `json:"bill_permill"`
	}
	d := json.NewDecoder(r)
	d.DisallowUnknownFields()
	if err := d.Decode(&raw); err != nil {
		return Mix{}, fmt.Errorf("loadgen: the mix: %w", err)
	}
	if _, err := d.Token(); err != io.EOF {
		return Mix{}, errors.New("loadgen: the mix is one JSON object, with nothing after it")
	}
	missing := errors.New("loadgen: the mix gives every field, and none null")
	histogram := func(ws []*weight) ([]Weight, error) {
		out := make([]Weight, 0, len(ws))
		for _, w := range ws {
			if w == nil || w.Value == nil || w.Weight == nil {
				return nil, missing
			}
			out = append(out, Weight{Value: *w.Value, Weight: *w.Weight})
		}
		return out, nil
	}
	if raw.StreamShare == nil || raw.RefundShare == nil {
		return Mix{}, missing
	}
	m := Mix{StreamShare: *raw.StreamShare, RefundShare: *raw.RefundShare}
	var err error
	if m.Heartbeats, err = histogram(raw.Heartbeats); err != nil {
		return Mix{}, err
	}
	if m.Estimates, err = histogram(raw.Estimates); err != nil {
		return Mix{}, err
	}
	if m.BillPermill, err = histogram(raw.BillPermill); err != nil {
		return Mix{}, err
	}
	return m, m.valid()
}

func (m Mix) valid() error {
	share := func(x float64) bool { return x >= 0 && x <= 1 }
	if !share(m.StreamShare) || !share(m.RefundShare) || !histogram(m.Heartbeats, 1, MaxHeartbeats) ||
		!histogram(m.Estimates, 1, math.MaxInt64) || !histogram(m.BillPermill, 0, math.MaxInt64) {
		return errors.New("loadgen: a mix needs shares between 0 and 1, and histograms of finite weights, not " +
			"negative and one positive, whose heartbeats are 1 to MaxHeartbeats, estimates at least 1 and bills " +
			"at least 0")
	}
	if _, ok := mulDiv(largest(m.Estimates), largest(m.BillPermill), 1000); !ok {
		return errors.New("loadgen: the mix's largest estimate and bill make a charge past an int64")
	}
	return nil
}

// histogram reports whether ws is one: values from least to most, and
// weights finite and not negative, one of them positive.
func histogram(ws []Weight, least, most int64) bool {
	heaviest := 0.0
	for _, w := range ws {
		if w.Value < least || w.Value > most || !(w.Weight >= 0) || math.IsInf(w.Weight, 1) {
			return false
		}
		heaviest = max(heaviest, w.Weight)
	}
	return heaviest > 0
}

func largest(ws []Weight) int64 {
	var most int64
	for _, w := range ws {
		most = max(most, w.Value)
	}
	return most
}

// mulDiv is a × b / c rounded down, for a and b not negative and c
// positive, and whether it fits an int64.
func mulDiv(a, b, c int64) (int64, bool) {
	hi, lo := bits.Mul64(uint64(a), uint64(b))
	if hi >= uint64(c) {
		return 0, false
	}
	q, _ := bits.Div64(hi, lo, uint64(c))
	return int64(q), q <= math.MaxInt64
}

// histo is a histogram to draw from, its weights scaled so that the
// heaviest is 1: weights however small or large then draw in proportion.
type histo struct {
	values  []int64
	weights []float64
	total   float64
}

func newHisto(ws []Weight) histo {
	heaviest := 0.0
	for _, w := range ws {
		heaviest = max(heaviest, w.Weight)
	}
	var h histo
	for _, w := range ws {
		h.values = append(h.values, w.Value)
		h.weights = append(h.weights, w.Weight/heaviest)
		h.total += w.Weight / heaviest
	}
	return h
}

// pick draws a value.
func (h histo) pick(rng *rand.Rand) int64 {
	x := rng.Float64() * h.total
	var last int64
	for i, w := range h.weights {
		if w == 0 {
			continue
		}
		if x < w {
			return h.values[i]
		}
		x -= w
		last = h.values[i]
	}
	// Rounding can carry x past every bin: the last of any weight takes it.
	return last
}

// Config is a run's.
type Config struct {
	// Gateways are the front doors. Each generation starts at one, in turn,
	// and after a call to it fails moves to the next, as a gateway's load
	// balancer routes around a front door it cannot reach.
	Gateways []Gateway
	// Rate is how many generations start a second, for Duration; at most
	// MaxInFlight run at once, and one that would pass it does not start,
	// and is counted, since the generator then sets the pace, not the
	// load. Rate is at most MaxRate.
	Rate        float64
	Duration    time.Duration
	MaxInFlight int
	// Workspaces are the workspaces generations spread over, uniformly.
	Workspaces []string
	Mix        Mix
	// HeartbeatEvery is how often a stream heartbeats, on a schedule its
	// answers' latency does not move: well within the owners' heartbeat
	// deadline.
	HeartbeatEvery time.Duration
	// OpenHeartbeat: the enclave's boot declares the heartbeat at stream
	// open (§4.5), as an enclave that sends it does. Each stream's
	// authorize says so, and its first heartbeat is sent as it opens, before
	// its provider answers, each later one HeartbeatEvery after the one
	// before; without it the first is sent HeartbeatEvery in, as at a first
	// byte.
	OpenHeartbeat bool
	// EchoGranted: each heartbeat after a stream's first asks the owner to
	// take the deadline it last granted as the echo, as the control plane
	// relays them (docs/design/fast-admission-streams.md section 4.6),
	// instead of echoing the deadline itself. It needs owners and front
	// doors that take the field.
	EchoGranted bool
	// CeilingPermill, when set, gives each stream a spend ceiling of that
	// many thousandths of its hold, at least a thousand, sent beside the hold
	// when above it (docs/design/fast-admission-streams.md section 12), and
	// its heartbeats' running charge runs to that ceiling instead of the
	// hold, as a stream whose budget passes its reservation does. It needs
	// owners and front doors that take the field, and owners with
	// RecordCeiling for a running charge past the hold.
	CeilingPermill int64
	// HeartbeatWait bounds a heartbeat's attempts together, as the enclave's
	// 5 seconds do: three at most, the later two after a Retry or a call
	// that failed (§4.5).
	HeartbeatWait time.Duration
	// Boot is the boot binding every authorize, full record and refund carries.
	Boot []byte
	// Enclaves is how many enclaves the generations spread over, in turn.
	// Each has its retry queue: a terminal failed or not answered joins its
	// enclave's queue, whose one worker takes the queued terminals in turn,
	// one attempt each, as the enclave's does (§4.5).
	Enclaves int
	// RetryDelays are the queue's, as the enclave's are (§4.5: 0, 0.5, 1, 2,
	// 4 and 8 seconds): the worker waits the delay of a terminal's next
	// attempt and sends it once; one that fails joins the queue's end
	// again, and is lost once its last attempt is.
	RetryDelays []time.Duration
	// RetryQueue is how many terminals each queue holds, the enclave's
	// 1,024: one that joins a full queue drops the queue's first, which ends
	// dropped, as an outage that fills the enclave's loses settles before
	// their attempts run out (§4.8).
	RetryQueue int
	// CallWait bounds each call but a heartbeat's.
	CallWait time.Duration
	// Key, when set, opens envelopes, so each generation's record names its
	// authorization and lease.
	Key []byte
	// Seed makes the run's draws repeatable.
	Seed uint64
	// Log, when set, receives each generation's record, one JSON object a
	// line.
	Log io.Writer
}

// MaxRate bounds Config.Rate.
const MaxRate = 1e6

// heartbeatTries is how many attempts the enclave gives a heartbeat.
const heartbeatTries = 3

func (c Config) valid() error {
	if len(c.Gateways) == 0 || !(c.Rate > 0 && c.Rate <= MaxRate) || c.Duration <= 0 || c.MaxInFlight < 1 ||
		len(c.Workspaces) == 0 || c.HeartbeatEvery <= 0 || c.HeartbeatWait <= 0 || len(c.Boot) == 0 ||
		c.Enclaves < 1 || c.RetryQueue < 1 || c.CallWait <= 0 ||
		slices.ContainsFunc(c.RetryDelays, func(d time.Duration) bool { return d < 0 }) {
		return errors.New("loadgen: a run needs gateways, a rate above 0 and at most MaxRate, a duration, room " +
			"in flight, workspaces, a heartbeat interval and wait, a boot binding, enclaves, retry delays not " +
			"negative, room in the retry queue and a call wait")
	}
	if err := c.Mix.valid(); err != nil {
		return err
	}
	if c.CeilingPermill != 0 {
		if _, ok := mulDiv(largest(c.Mix.Estimates), c.CeilingPermill, 1000); c.CeilingPermill < 1000 || !ok {
			return errors.New("loadgen: a stream's ceiling is at least its hold, a thousand thousandths of it, " +
				"and the mix's largest estimate's ceiling fits an int64")
		}
	}
	return nil
}

// ceiling is a stream's spend ceiling for a hold of estimate
// (Config.CeilingPermill): above the hold, or zero for none.
func (c Config) ceiling(estimate int64) int64 {
	if c.CeilingPermill == 0 {
		return 0
	}
	if e, _ := mulDiv(estimate, c.CeilingPermill, 1000); e > estimate {
		return e
	}
	return 0
}

// Generation is one generation's record.
type Generation struct {
	N         int64  `json:"n"`
	Request   string `json:"request"`
	Workspace string `json:"workspace"`
	// Auth and Lease are the envelope's, when Config.Key opens it.
	Auth  string `json:"auth,omitempty"`
	Lease string `json:"lease,omitempty"`
	// Authorized is the authorize's status, "error" for a call that
	// failed, or "cancelled" for one the run's end kept from being made.
	Authorized string `json:"authorized"`
	Stream     bool   `json:"stream"`
	// OpenHeartbeat is whether its authorize declared the stream-open
	// heartbeat (Config.OpenHeartbeat), which only a stream does.
	OpenHeartbeat bool `json:"open_heartbeat,omitempty"`
	// Ceiling is the spend ceiling its authorize sent beside the hold
	// (Config.CeilingPermill), which only a stream has.
	Ceiling    int64  `json:"ceiling,omitempty"`
	Heartbeats []Beat `json:"heartbeats,omitempty"`
	// Streamed is how a stream ended: "complete"; "stopped" at a heartbeat
	// after the first that was not accepted, which settles what was
	// delivered; "refused" at a first heartbeat not accepted, which sends
	// no terminal (§4.5); or "cancelled" with the run.
	Streamed string `json:"streamed,omitempty"`
	// Terminal is the settle or refund sent, if one was.
	Terminal *TerminalDone `json:"terminal,omitempty"`
	Started  time.Time     `json:"started"`
}

// Beat is one heartbeat: each attempt's answer, or "error" for a call that
// failed.
type Beat struct {
	Seq   int64    `json:"seq"`
	Tries []string `json:"tries"`
}

// TerminalDone is a generation's terminal: what it sent, each attempt's
// answer ("error" for a call that failed), and the answer that ended it,
// with the winner or disposition it named; "lost" once the retry queue spent
// its attempts, "dropped" once a full queue dropped it, "cancelled" with the
// run.
type TerminalDone struct {
	Kind      record.Kind `json:"kind"`
	Charge    int64       `json:"charge"`
	Tries     []string    `json:"tries"`
	Status    string      `json:"status"`
	Won       record.Kind `json:"won,omitempty"`
	WonFor    int64       `json:"won_for,omitempty"`
	Outcome   string      `json:"outcome,omitempty"`
	Cost      int64       `json:"cost,omitempty"`
	CostKnown bool        `json:"cost_known,omitempty"`
}

// Report is a run's: generations started and not, each step's outcomes,
// and each call's latencies by kind.
type Report struct {
	Started    int64             `json:"started"`
	NotStarted int64             `json:"not_started"`
	Outcomes   map[string]int64  `json:"outcomes"`
	Latencies  map[string]Spread `json:"latencies"`
	// Cancelled: the run's context ended before the run did, so it started
	// fewer generations than its rate and duration make, or cut some short.
	Cancelled bool `json:"cancelled,omitempty"`
}

// Spread is a set of latencies' count and percentiles.
type Spread struct {
	N   int           `json:"n"`
	P50 time.Duration `json:"p50"`
	P90 time.Duration `json:"p90"`
	P99 time.Duration `json:"p99"`
	Max time.Duration `json:"max"`
}

// Run runs the load until Duration has passed and every generation started
// has ended, or ctx ends, and reports it.
func Run(ctx context.Context, cfg Config) (Report, error) {
	if err := cfg.valid(); err != nil {
		return Report{}, err
	}
	r := newRun(cfg)
	workers, stop := r.startEnclaves(ctx)
	defer func() {
		stop()
		workers.Wait()
	}()
	// Each wake starts every generation due by then, so the rate holds
	// however late the wakes come.
	rate := exactly(cfg.Rate)
	t := time.NewTicker(time.Millisecond)
	defer t.Stop()
	began := time.Now()
	var all sync.WaitGroup
	inFlight := make(chan struct{}, cfg.MaxInFlight)
	start := func(n int64) {
		select {
		case inFlight <- struct{}{}:
			all.Add(1)
			go func() {
				defer all.Done()
				defer func() { <-inFlight }()
				r.generation(ctx, n)
			}()
		default:
			r.mu.Lock()
			r.notStarted++
			r.mu.Unlock()
		}
	}
	var n int64
	for ctx.Err() == nil {
		elapsed := min(time.Since(began), cfg.Duration)
		n = startDue(ctx, n, dueBy(rate, elapsed), start)
		if elapsed == cfg.Duration {
			break
		}
		select {
		case <-ctx.Done():
		case <-t.C:
		}
	}
	all.Wait()
	rep := r.report()
	rep.Cancelled = ctx.Err() != nil
	return rep, r.logErr
}

// newRun is a run of cfg, its enclaves not yet started.
func newRun(cfg Config) *run {
	return &run{cfg: cfg, outcomes: map[string]int64{}, latencies: map[string][]time.Duration{},
		streams: newHisto(cfg.Mix.Heartbeats), estimates: newHisto(cfg.Mix.Estimates),
		bills: newHisto(cfg.Mix.BillPermill)}
}

// startDue starts the generations after the n-th through the due-th, a batch
// due at once, and returns the last it started: it stops when ctx ends.
func startDue(ctx context.Context, n, due int64, start func(n int64)) int64 {
	for n < due && ctx.Err() == nil {
		n++
		start(n)
	}
	return n
}

// exactly is a rate as the decimal it was written in: the shortest decimal
// that reads back as the float, so 100.1 is 1001/10, not the float's binary
// value just below it.
func exactly(rate float64) *big.Rat {
	r, _ := new(big.Rat).SetString(strconv.FormatFloat(rate, 'g', -1, 64))
	return r
}

// dueBy is how many generations are due elapsed into the run: the whole
// part of rate × elapsed, worked exactly, so that none due is rounded away.
func dueBy(rate *big.Rat, elapsed time.Duration) int64 {
	x := new(big.Rat).Mul(rate, big.NewRat(int64(elapsed), int64(time.Second)))
	return new(big.Int).Quo(x.Num(), x.Denom()).Int64()
}

type run struct {
	cfg                       Config
	streams, estimates, bills histo
	enclaves                  []*enclave

	mu         sync.Mutex
	started    int64
	notStarted int64
	outcomes   map[string]int64
	latencies  map[string][]time.Duration
	logErr     error
}

// played is one generation's calls: the gateway it calls now, which a call
// that fails moves on, and its enclave.
type played struct {
	r       *run
	door    int
	enclave *enclave
}

func (p *played) gateway() Gateway { return p.r.cfg.Gateways[p.door] }

// failed moves the generation to the next gateway.
func (p *played) failed() { p.door = (p.door + 1) % len(p.r.cfg.Gateways) }

// generation plays one gateway request through.
func (r *run) generation(ctx context.Context, n int64) {
	rng := rand.New(rand.NewPCG(r.cfg.Seed, uint64(n)))
	cfg := r.cfg
	p := &played{r: r, door: int(n % int64(len(cfg.Gateways))), enclave: r.enclaves[n%int64(len(r.enclaves))]}
	g := Generation{N: n, Workspace: cfg.Workspaces[rng.IntN(len(cfg.Workspaces))],
		Stream: rng.Float64() < cfg.Mix.StreamShare, Started: time.Now().UTC()}
	sum := sha256.Sum256([]byte(fmt.Sprintf("%d/%d", cfg.Seed, n)))
	g.Request = hex.EncodeToString(sum[:8])
	estimate := r.estimates.pick(rng)
	r.count("generation")
	defer r.record(&g)
	if ctx.Err() != nil {
		// The run ended after this generation started and before it
		// called its gateway: it calls nothing.
		g.Authorized = "cancelled"
		r.count("authorize cancelled")
		return
	}

	actx, cancel := context.WithTimeout(ctx, cfg.CallWait)
	began := time.Now()
	g.OpenHeartbeat = g.Stream && cfg.OpenHeartbeat
	if g.Stream {
		g.Ceiling = cfg.ceiling(estimate)
	}
	got, err := p.gateway().Authorize(actx, frontdoor.AuthorizeOf{Workspace: g.Workspace, Request: g.Request,
		Estimate: estimate, Stream: g.Stream, Boot: cfg.Boot, OpenHeartbeat: g.OpenHeartbeat, Ceiling: g.Ceiling})
	cancel()
	if err != nil {
		g.Authorized = "error"
		r.count("authorize error")
		return
	}
	took := time.Since(began)
	r.latency("authorize", took)
	g.Authorized = string(got.Status)
	r.count("authorize " + g.Authorized)
	if got.Status != frontdoor.Admitted {
		return
	}
	// The admitted authorizes' latency apart from the refusals', which
	// answer before any lease is weighed: the number the budget is held to.
	r.latency("authorize admitted", took)
	if len(cfg.Key) > 0 {
		if e, err := frontdoor.Open(cfg.Key, got.Envelope); err == nil {
			g.Auth, g.Lease = e.Auth, e.Lease
		}
	}
	// The bill: a share of the hold, at times more than it. The mix keeps
	// it within an int64.
	bill, _ := mulDiv(estimate, r.bills.pick(rng), 1000)
	kind, charge := record.Settle, bill
	if rng.Float64() < cfg.Mix.RefundShare {
		kind, charge = record.Refund, 0
	}
	if g.Stream {
		var delivered int64
		g.Streamed, delivered = p.stream(ctx, &g, got.Envelope, estimate, max(g.Ceiling, estimate), bill,
			r.streams.pick(rng))
		r.count("stream " + g.Streamed)
		switch g.Streamed {
		case "refused", "cancelled":
			return
		case "stopped":
			// A stream cut short settles the usage it delivered, not a
			// refund.
			kind, charge = record.Settle, delivered
		}
	}
	if ctx.Err() != nil {
		r.count("generation cancelled")
		return
	}
	g.Terminal = p.terminal(ctx, got.Envelope, kind, charge, g.Request)
}

// stream heartbeats beats times, the seq-th HeartbeatEvery × seq after the
// stream began, or HeartbeatEvery × (seq-1) with the stream-open heartbeat
// declared, each with its sequence, a hash of its snapshot, the usage and
// running charge so far within bound, the stream's ceiling or else its hold,
// and the deadline the last one granted; the first carries the reap's
// basis. A declared stream's first heartbeat, sent as it opens, before its
// provider answers, reports nothing delivered, and its later ones deliver
// the bill. It reports how the stream ended, and the charge it delivered: at
// a heartbeat not accepted, what that heartbeat reports, past the bound if
// the bill is.
func (p *played) stream(ctx context.Context, g *Generation, envelope string, estimate, bound, bill,
	beats int64) (string, int64) {
	cfg := p.r.cfg
	began := time.Now()
	var echoed time.Time
	// first is the first heartbeat's place in the schedule, and paying how
	// many heartbeats deliver the bill, each after the one before.
	first, paying := int64(1), beats
	if cfg.OpenHeartbeat {
		first, paying = 0, beats-1
	}
	for seq := int64(1); seq <= beats; seq++ {
		wait := time.NewTimer(time.Until(began.Add(time.Duration(seq-1+first) * cfg.HeartbeatEvery)))
		select {
		case <-ctx.Done():
			wait.Stop()
			return "cancelled", 0
		case <-wait.C:
		}
		// The timer and the run's end can come together: a heartbeat
		// starts only while the run lasts.
		if ctx.Err() != nil {
			return "cancelled", 0
		}
		paid := seq - (beats - paying)
		var delivered int64
		if paid > 0 {
			delivered, _ = mulDiv(bill, paid, paying)
		}
		snapshot := sha256.Sum256([]byte(g.Request + "/" + strconv.FormatInt(seq, 10)))
		hb := frontdoor.HeartbeatOf{Envelope: envelope, GatewaySeq: seq, Hash: snapshot[:], Usage: 10 * paid,
			Running: min(delivered, bound), Echoed: echoed}
		if cfg.EchoGranted && seq > 1 {
			// The owner takes the deadline it last granted as the echo.
			hb.Echoed, hb.EchoGranted = time.Time{}, true
		}
		if seq == 1 {
			// The reap's basis: what a reap of the hold needs to build its
			// full record without the request's own, the request's terms
			// and the boot binding (§4.9).
			hb.Basis, _ = json.Marshal(map[string]any{"request": g.Request, "model": "spike", "prices": "fixed",
				"estimate": estimate, "boot": p.r.cfg.Boot})
		}
		deadline, accepted := p.heartbeat(ctx, g, hb)
		switch {
		case accepted:
			echoed = deadline
		case ctx.Err() != nil:
			return "cancelled", 0
		case seq == 1:
			return "refused", 0
		default:
			return "stopped", delivered
		}
	}
	return "complete", 0
}

// heartbeat sends one heartbeat as the enclave does: up to three attempts
// within HeartbeatWait, the later two after a Retry or a call that failed.
// It reports the deadline granted, and whether the heartbeat was accepted.
func (p *played) heartbeat(ctx context.Context, g *Generation, hb frontdoor.HeartbeatOf) (time.Time, bool) {
	r := p.r
	beat := Beat{Seq: hb.GatewaySeq}
	defer func() { g.Heartbeats = append(g.Heartbeats, beat) }()
	hctx, cancel := context.WithTimeout(ctx, r.cfg.HeartbeatWait)
	defer cancel()
	for range heartbeatTries {
		began := time.Now()
		got, err := p.gateway().Heartbeat(hctx, hb)
		status := "error"
		if err == nil {
			status = string(got.Status)
			r.latency("heartbeat", time.Since(began))
		} else {
			p.failed()
		}
		beat.Tries = append(beat.Tries, status)
		r.count("heartbeat " + status)
		switch {
		case err == nil && got.Status == frontdoor.Accepted:
			return got.Deadline, true
		case err == nil && got.Status != frontdoor.Retry, hctx.Err() != nil:
			return time.Time{}, false
		}
	}
	return time.Time{}, false
}

// terminal sends the generation's settle or refund, as the enclave does:
// once, and if that fails or is not answered, through its enclave's retry
// queue (§4.5), whose outcome it waits for.
func (p *played) terminal(ctx context.Context, envelope string, kind record.Kind, charge int64,
	request string) *TerminalDone {
	full, _ := json.Marshal(map[string]any{"request": request, "boot": p.r.cfg.Boot, "charge": charge})
	t := &queued{p: p, envelope: envelope, full: full, done: &TerminalDone{Kind: kind, Charge: charge},
		served: make(chan struct{})}
	switch {
	case p.attempt(ctx, t):
	case ctx.Err() != nil:
		t.end("cancelled")
	case len(p.r.cfg.RetryDelays) == 0:
		t.end("lost")
	default:
		p.enclave.queue(t)
		<-t.served
	}
	return t.done
}

// queued is a terminal in a retry queue, served once its outcome is set.
type queued struct {
	p        *played
	envelope string
	full     []byte
	done     *TerminalDone
	tries    int // the queue's attempts so far
	served   chan struct{}
}

// end ends the terminal with a status no answer gave: lost, dropped or
// cancelled.
func (t *queued) end(status string) {
	t.done.Status = status
	t.p.r.count(string(t.done.Kind) + " " + status)
	close(t.served)
}

// attempt sends the terminal once, through the generation's gateway, which
// a call that fails moves on, and reports whether it was answered: a Failed
// answer or a call that fails is not.
func (p *played) attempt(ctx context.Context, t *queued) bool {
	r, done := p.r, t.done
	tctx, cancel := context.WithTimeout(ctx, r.cfg.CallWait)
	defer cancel()
	began := time.Now()
	var got frontdoor.TerminalAnswer
	var err error
	// The boot, as the control plane's refunds state it.
	money, _ := json.Marshal(map[string]any{"boot": r.cfg.Boot})
	if done.Kind == record.Settle {
		got, err = p.gateway().Settle(tctx, frontdoor.SettleOf{Envelope: t.envelope, Charge: done.Charge, Full: t.full,
			Money: money, Origin: "sync"})
	} else {
		got, err = p.gateway().Refund(tctx, frontdoor.RefundOf{Envelope: t.envelope, Money: money})
	}
	status := "error"
	if err == nil {
		status = string(got.Status)
		r.latency(string(done.Kind), time.Since(began))
	} else {
		p.failed()
	}
	done.Tries = append(done.Tries, status)
	r.count(string(done.Kind) + " attempt " + status)
	if err != nil || got.Status == frontdoor.Failed {
		return false
	}
	done.Status, done.Won, done.WonFor = status, got.Kind, got.Charge
	done.Outcome, done.Cost, done.CostKnown = got.Outcome, got.Cost, got.CostKnown
	r.count(string(done.Kind) + " " + status)
	return true
}

// enclave is one enclave's retry queue and its one worker, as the
// enclave's settlementRetries are (quill-cloud-proxy
// cmd/enclave/settlement_retry.go): the worker takes the queue's first
// terminal, waits the delay of its next attempt and sends it once, and one
// that fails joins the queue's end again until its attempts are spent. A
// terminal that joins a full queue drops the queue's first, which ends
// dropped.
type enclave struct {
	mu    sync.Mutex
	jobs  []*queued
	room  int
	wake  chan struct{}
	ended bool
}

// startEnclaves starts each enclave's worker; stop ends them, and the
// group is done once every worker has returned. A worker ends with ctx,
// each terminal it had not served then cancelled.
func (r *run) startEnclaves(ctx context.Context) (*sync.WaitGroup, func()) {
	var workers sync.WaitGroup
	stopped := make(chan struct{})
	for range r.cfg.Enclaves {
		e := &enclave{room: r.cfg.RetryQueue, wake: make(chan struct{}, 1)}
		r.enclaves = append(r.enclaves, e)
		workers.Add(1)
		go func() {
			defer workers.Done()
			e.work(ctx, stopped, r.cfg.RetryDelays)
		}()
	}
	return &workers, sync.OnceFunc(func() { close(stopped) })
}

func (e *enclave) queue(t *queued) {
	e.mu.Lock()
	if e.ended {
		e.mu.Unlock()
		t.end("cancelled")
		return
	}
	var dropped *queued
	if len(e.jobs) == e.room {
		dropped, e.jobs = e.jobs[0], e.jobs[1:]
	}
	e.jobs = append(e.jobs, t)
	e.mu.Unlock()
	if dropped != nil {
		dropped.end("dropped")
	}
	select {
	case e.wake <- struct{}{}:
	default:
	}
}

// work serves the queue's terminals in turn, one attempt each, until
// stopped or ctx ends.
func (e *enclave) work(ctx context.Context, stopped <-chan struct{}, delays []time.Duration) {
	defer func() {
		e.mu.Lock()
		e.ended = true
		left := e.jobs
		e.jobs = nil
		e.mu.Unlock()
		for _, t := range left {
			t.end("cancelled")
		}
	}()
	for {
		e.mu.Lock()
		var t *queued
		if len(e.jobs) > 0 {
			t, e.jobs = e.jobs[0], e.jobs[1:]
		}
		e.mu.Unlock()
		if t == nil {
			select {
			case <-e.wake:
				continue
			case <-stopped:
				return
			case <-ctx.Done():
				return
			}
		}
		e.serve(ctx, t, delays)
	}
}

// serve sends t once, after the delay of its next attempt; if that fails, t
// joins the queue's end again, or with its attempts spent is lost.
func (e *enclave) serve(ctx context.Context, t *queued, delays []time.Duration) {
	wait := time.NewTimer(delays[t.tries])
	select {
	case <-ctx.Done():
		wait.Stop()
	case <-wait.C:
	}
	if ctx.Err() != nil {
		t.end("cancelled")
		return
	}
	t.tries++
	switch {
	case t.p.attempt(ctx, t):
		close(t.served)
	case ctx.Err() != nil:
		t.end("cancelled")
	case t.tries == len(delays):
		t.end("lost")
	default:
		e.queue(t)
	}
}

func (r *run) count(what string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.outcomes[what]++
}

func (r *run) latency(what string, d time.Duration) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.latencies[what] = append(r.latencies[what], d)
}

// record ends a generation: counted, and logged if the run logs.
func (r *run) record(g *Generation) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.started++
	if r.cfg.Log == nil || r.logErr != nil {
		return
	}
	line, err := json.Marshal(g)
	if err == nil {
		_, err = r.cfg.Log.Write(append(line, '\n'))
	}
	r.logErr = err
}

func (r *run) report() Report {
	r.mu.Lock()
	defer r.mu.Unlock()
	rep := Report{Started: r.started, NotStarted: r.notStarted, Outcomes: map[string]int64{},
		Latencies: map[string]Spread{}}
	for k, v := range r.outcomes {
		rep.Outcomes[k] = v
	}
	for k, ds := range r.latencies {
		rep.Latencies[k] = spread(ds)
	}
	return rep
}

// spread is the latencies' count and percentiles, nearest rank.
func spread(ds []time.Duration) Spread {
	if len(ds) == 0 {
		return Spread{}
	}
	s := slices.Clone(ds)
	slices.Sort(s)
	at := func(p float64) time.Duration {
		i := int(p*float64(len(s))+0.999999) - 1
		return s[min(max(i, 0), len(s)-1)]
	}
	return Spread{N: len(s), P50: at(0.50), P90: at(0.90), P99: at(0.99), Max: s[len(s)-1]}
}
