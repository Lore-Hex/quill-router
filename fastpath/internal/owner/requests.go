package owner

import (
	"bytes"
	"container/heap"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"time"
	"unicode/utf8"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// The answers a request can get besides its own.
var (
	// ErrNoRoom: the lease has no room for the hold and its buffer.
	ErrNoRoom = errors.New("owner: the lease has no room for the hold")
	// ErrPastCutoff: the lease is past its cutoff, or its owner let it go,
	// and no answer stands for the request. A terminal goes to the lease's
	// drain log at once (§4.5); an admission goes elsewhere.
	ErrPastCutoff = errors.New("owner: past the lease's cutoff")
	// ErrPublishing: the lease's publishes are failing, so it admits
	// nothing new until one succeeds again (§4.5).
	ErrPublishing = errors.New("owner: the lease's publishes are failing")
	// ErrRetry: the record was not acknowledged in time; the decision
	// stands, and a retry finds it. A heartbeat gets it too past the cutoff,
	// which stops its stream (§4.3).
	ErrRetry = errors.New("owner: retry")
	// ErrUnknownHold: the lease admitted no such authorization.
	ErrUnknownHold = errors.New("owner: no such hold under the lease")
	// ErrDecided: a heartbeat for a hold whose terminal is decided.
	ErrDecided = errors.New("owner: the hold has its terminal")
	// ErrStale, ErrRejected and ErrDeadlinePassed are a heartbeat's (§4.5).
	ErrStale            = errors.New("owner: a stale heartbeat")
	ErrRejected         = errors.New("owner: a heartbeat the hold cannot take")
	ErrEndpointMismatch = fmt.Errorf("%w: endpoint mismatch", ErrRejected)
	ErrUsageRegression  = fmt.Errorf("%w: usage regression", ErrRejected)
	ErrDeadlinePassed   = errors.New("owner: the heartbeat's record was acknowledged after the deadline it echoed")
	// ErrTooLarge: a record larger than the settle log carries.
	ErrTooLarge = errors.New("owner: a record past the settle log's size")
	// ErrOff: the workspace is not enabled for the fast path (the
	// production rollout's W1). No hold is made, and no lease asked for.
	ErrOff = errors.New("owner: the workspace is not enabled for the fast path")
)

// maxRecord is the largest record the owner hands over: the settle log
// carries it in one Publish call with room to spare under Pub/Sub's 10 MB
// request (§4.1); one larger would fail every publish and hold back the
// lease's records after it. maxBoot is the longest boot binding an
// admission takes, so its refund's record always fits. maxHeartbeat is the
// largest heartbeat record: it leaves room for what a hand-off record of its
// hold alone adds, the boot binding, the hold's deadline, a later snapshot's
// and the record's numbers at their longest, so every hold the owner takes a
// heartbeat for can be handed off (§4.2).
const (
	maxRecord    = 1 << 20
	maxBoot      = 1 << 10
	maxHeartbeat = maxRecord - 4<<10
)

// Admission is an authorize's: the hold's estimate e (the credit
// reservation the lease takes: routingsnapshot.Result.Reservation, at most
// HoldOutputTokens of the output budget, not the authorization row's spend
// ceiling), whether it is a stream, which heartbeats, and the boot binding
// of the enclave that asked. A heartbeat's running charge is bounded by e,
// or with Config.RecordCeiling by a stream's Ceiling (heartbeat below). Both
// front doors admit a stream only while its reservation equals its
// estimate, its ceiling (Python fastpath_frontdoor "stream.hold", the edge's
// PassStreamHold), and send no Ceiling yet, so for a leased stream the bound
// is Stage D's cap. A stream's reservation prices at most HoldOutputTokens
// of its budget, so only a stream whose budget fits that bound is leased.
type Admission struct {
	Estimate int64
	Stream   bool
	Boot     []byte
	// OpenHeartbeat: the boot declares the heartbeat at stream open, so a
	// stream with none issued by the first-heartbeat allowance is released
	// (§4.5).
	OpenHeartbeat bool
	// Ceiling is a stream's spend ceiling when it is above the hold: the
	// authorization row's estimate and Stage D's cap, where Estimate is the
	// credit reservation (docs/design/fast-admission-streams.md section 12).
	// Zero is a ceiling equal to the hold; only a stream has another. With
	// Config.RecordCeiling it bounds the hold's running charge, and so its
	// owner's reap, and its records state it; without it the bound stays
	// Estimate (section 12.4, PR 3). Room is taken for Estimate alone.
	Ceiling int64
}

func (a Admission) valid() error {
	if a.Estimate < 0 || len(a.Boot) == 0 || len(a.Boot) > maxBoot {
		return fmt.Errorf("owner: an estimate of %d with a boot binding of %d bytes", a.Estimate, len(a.Boot))
	}
	if a.Ceiling < 0 || (a.Ceiling != 0 && (!a.Stream || a.Ceiling < a.Estimate)) {
		return fmt.Errorf("owner: a ceiling of %d for a hold of %d (stream %t)", a.Ceiling, a.Estimate, a.Stream)
	}
	return nil
}

// Admitted is an admission's answer.
type Admitted struct {
	Auth      string
	Lease     string
	EndOfLife time.Time
}

// Admit holds e against the lease (§4.2, §4.4): only while it has room,
// free at least e with the new hold's own buffer counted, before its cutoff,
// and while it is neither idle nor old (TopUps.over), the clock read after
// the hold is recorded and the hold undone if either has passed. A stream's
// buffer joins the lease's at its first heartbeat, since until then it may
// never run; another hold's at once.
func (l *Lease) Admit(a Admission) (Admitted, error) {
	if err := a.valid(); err != nil {
		return Admitted{}, err
	}
	auth, err := l.o.cfg.NewAuthorization(l.id)
	if err != nil {
		return Admitted{}, err
	}
	if !record.ValidAuth(auth) {
		return Admitted{}, fmt.Errorf("owner: minted authorization %q", auth)
	}
	over := l.o.cfg.overrun(a.Estimate)
	need, ok := add(a.Estimate, over)
	if !ok {
		return Admitted{}, fmt.Errorf("owner: a hold of %d with a buffer of %d", a.Estimate, over)
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.let || l.unadopted {
		return Admitted{}, ErrPastCutoff
	}
	if l.closing {
		return Admitted{}, ErrClosing
	}
	if _, open := l.holds[auth]; open || l.decided[auth] != nil {
		return Admitted{}, fmt.Errorf("owner: minted authorization %q twice", auth)
	}
	if l.failed {
		return Admitted{}, ErrPublishing
	}
	if l.booksLocked().Free() < need {
		return Admitted{}, ErrNoRoom
	}
	h := &hold{auth: auth, estimate: a.Estimate, overrun: over, stream: a.Stream, boot: append([]byte(nil), a.Boot...),
		openHeartbeat: a.Stream && a.OpenHeartbeat, ceiling: max(a.Ceiling, a.Estimate)}
	l.held += h.estimate
	l.buffer += h.counted()
	l.holds[auth] = h
	now := l.o.cfg.Clock()
	done := l.o.cfg.TopUps.over(now, l.lastAdmit, l.takenAt)
	// The switch is asked as the hold is made, with it counted: a request
	// that stalled after the owner's first look, as in minting, makes no
	// hold once the switch is off.
	off := !l.o.cfg.Enabled(l.workspace)
	if done || off || !l.withinCutoff(now) {
		l.held -= h.estimate
		l.buffer -= h.counted()
		delete(l.holds, auth)
		if done {
			// Gone idle or old since the last renewal round looked.
			l.closing = true
		}
		switch {
		case off:
			return Admitted{}, ErrOff
		case done:
			return Admitted{}, ErrClosing
		}
		return Admitted{}, ErrPastCutoff
	}
	h.admitted, h.endOfLife = now, now.Add(l.o.cfg.HoldLife)
	heap.Push(&l.ends, h)
	l.lastAdmit = now
	return Admitted{Auth: auth, Lease: l.id, EndOfLife: h.endOfLife}, nil
}

// endHeap is a lease's open holds as a heap, the latest end of life first,
// as the wall clock reads them: a hold joins it at its admission and leaves
// at its decision in time in step with the log of their number, whatever
// the owner's clock did between admissions.
type endHeap []*hold

func (e endHeap) Len() int           { return len(e) }
func (e endHeap) Less(i, j int) bool { return e[i].endOfLife.UTC().After(e[j].endOfLife.UTC()) }
func (e endHeap) Swap(i, j int) {
	e[i], e[j] = e[j], e[i]
	e[i].endIndex, e[j].endIndex = i, j
}

func (e *endHeap) Push(x any) {
	h := x.(*hold)
	h.endIndex = len(*e)
	*e = append(*e, h)
}

func (e *endHeap) Pop() any {
	old := *e
	h := old[len(old)-1]
	old[len(old)-1] = nil
	*e = old[:len(old)-1]
	return h
}

// counted is the hold's part of the lease's buffer: a stream's from its first
// heartbeat, another's from its admission.
func (h *hold) counted() int64 {
	if h.stream && !h.heartbeat {
		return 0
	}
	return h.overrun
}

func (l *Lease) booksLocked() Books {
	return Books{Allocation: l.allocation, Held: l.held, Consumed: l.consumed, Pending: l.pending, Buffer: l.buffer,
		Shortfall: l.shortfall, NextSeq: l.nextSeq, Open: len(l.holds)}
}

// Rule names for the heartbeat rules shared with the authorization row.
const (
	RuleStaleSeq         = "stale_seq"
	RuleEndpointMismatch = "endpoint_mismatch"
	RuleUsageRegression  = "usage_regression"
)

// HeartbeatOf is a gateway's heartbeat: its sequence, from 1, and its
// snapshot's SHA-256 hash, the tokens delivered so far, the running charge
// priced from them, the deadline it echoes, which every heartbeat after the
// hold's first must, and the basis a reap of the hold needs, which the
// hold's first must bring. EchoGranted, with Echoed zero, has the owner take
// the deadline it last granted the hold as the echo
// (docs/design/fast-admission-streams.md section 4.6 item 1): a gateway that
// relays heartbeats and keeps no deadline of its own, the control plane,
// asserts by it that its answer was the last one granted; one that lost an
// answer sends the same sequence again, a replay. Counts and Endpoint, both
// or neither, are the token counts and the endpoint so far, which a reap at
// this heartbeat hands on; when both the hold and the heartbeat carry them,
// the owner enforces the row's endpoint and non-regressing count rules.
// Check judges the heartbeat by the shared rules without logging, keeping or
// changing anything; it needs no basis, and its Running is not judged.
type HeartbeatOf struct {
	GatewaySeq  int64
	Hash        []byte
	Usage       int64
	Running     int64
	Echoed      time.Time
	EchoGranted bool
	Basis       []byte
	Counts      *record.Counts
	Endpoint    string
	Check       bool
}

// HeartbeatHold is what an open hold said to a heartbeat or a check: the
// gateway's sequence it held before (0 for none), the rule that refused it
// when one of the shared rules did, and the counts and endpoint the hold
// keeps after an accepted heartbeat (omitted on a check or refusal).
type HeartbeatHold struct {
	Before   int64
	Rule     string
	Counts   *record.Counts
	Endpoint string
}

// HeartbeatResult is a heartbeat's or a check's answer: the deadline it
// grants (zero for a check), and what the open hold said when the owner
// found it and answered accepted, stale or rejected.
type HeartbeatResult struct {
	Deadline time.Time
	Hold     *HeartbeatHold
}

// Heartbeat validates a stream's heartbeat as today (§4.5), publishes the
// accepted one under the lease, and answers with the deadline it grants once
// the record is acknowledged before the cutoff. A replay, the same sequence
// and hash, is answered as the heartbeat it repeats, without a second
// publish. Until the lease's drain log is adopted, each is answered retry.
func (l *Lease) Heartbeat(ctx context.Context, auth string, hb HeartbeatOf) (time.Time, error) {
	res, err := l.HeartbeatWith(ctx, auth, hb)
	return res.Deadline, err
}

// HeartbeatWith is Heartbeat, also returning what the open hold said to the
// heartbeat or check.
func (l *Lease) HeartbeatWith(ctx context.Context, auth string, hb HeartbeatOf) (HeartbeatResult, error) {
	if !hb.Check {
		began := l.o.tally.clock()
		defer func() { l.o.tally.heartbeat(l.o.tally.clock().Sub(began)) }()
	}
	// A basis whose encoding alone passes a heartbeat record's size is
	// refused before the lease's lock, at a cost that does not grow with
	// it: encoding it under the lock would keep a hand-off waiting. The
	// record's own size is checked once it is encoded, as before. So are
	// counts without an endpoint, an endpoint without counts, and either
	// invalid, a replay's too.
	if base64.StdEncoding.EncodedLen(len(hb.Basis)) > maxHeartbeat {
		return HeartbeatResult{}, ErrRejected
	}
	if hb.Counts != nil {
		if !hb.Counts.Valid() || !record.ValidEndpoint(hb.Endpoint) {
			return HeartbeatResult{}, ErrRejected
		}
	} else if hb.Endpoint != "" {
		return HeartbeatResult{}, ErrRejected
	}
	l.mu.Lock()
	h := l.holds[auth]
	if h == nil {
		_, decided := l.decided[auth]
		l.mu.Unlock()
		if decided {
			return HeartbeatResult{}, ErrDecided
		}
		return HeartbeatResult{}, ErrUnknownHold
	}
	before := h.gatewaySeq
	if !h.stream {
		// Only a stream heartbeats; another hold keeps its end of life.
		l.mu.Unlock()
		return HeartbeatResult{Hold: &HeartbeatHold{Before: before}}, ErrRejected
	}
	if l.unadopted {
		// The drain log a renewal left to adopt may have this hold's
		// terminal, so no deadline is answered, a replay's either.
		l.mu.Unlock()
		return HeartbeatResult{}, ErrRetry
	}
	if hb.Check && (!l.withinCutoff(l.o.cfg.Clock()) || l.failed || l.handedOff) {
		// Past the cutoff or on a failed lease, what the owner holds may no
		// longer be the lease's.
		l.mu.Unlock()
		return HeartbeatResult{}, ErrRetry
	}
	// Rules shared with the authorization row, in its order, for both
	// heartbeats and checks.
	replay := false
	if h.heartbeat {
		switch {
		case hb.GatewaySeq < h.gatewaySeq, hb.GatewaySeq == h.gatewaySeq && !bytes.Equal(hb.Hash, h.hash):
			l.mu.Unlock()
			return HeartbeatResult{Hold: &HeartbeatHold{Before: before, Rule: RuleStaleSeq}}, ErrStale
		case hb.GatewaySeq == h.gatewaySeq:
			replay = true
		}
	}
	if !replay {
		if (!h.heartbeat && hb.GatewaySeq != 1) ||
			(h.heartbeat && h.endpoint != "" && hb.Endpoint != "" && hb.Endpoint != h.endpoint) {
			l.mu.Unlock()
			return HeartbeatResult{Hold: &HeartbeatHold{Before: before, Rule: RuleEndpointMismatch}}, ErrEndpointMismatch
		}
		if hb.Usage < h.usage || (h.counts != nil && hb.Counts != nil &&
			(hb.Counts.CacheCreationInputTokens < h.counts.CacheCreationInputTokens ||
				hb.Counts.CacheReadInputTokens < h.counts.CacheReadInputTokens ||
				hb.Counts.InputTokens < h.counts.InputTokens ||
				hb.Counts.OutputTokens < h.counts.OutputTokens ||
				hb.Counts.PriceTierInputTokens < h.counts.PriceTierInputTokens ||
				hb.Counts.ReasoningTokens < h.counts.ReasoningTokens)) {
			l.mu.Unlock()
			return HeartbeatResult{Hold: &HeartbeatHold{Before: before, Rule: RuleUsageRegression}}, ErrUsageRegression
		}
	}
	if hb.Check {
		l.mu.Unlock()
		return HeartbeatResult{Hold: &HeartbeatHold{Before: before}}, nil
	}
	if replay {
		// A replay is answered as the heartbeat it repeats, by the
		// deadline that one echoed.
		s, granted, echoed := h.sent, h.deadline, h.echoed
		counts, endpoint := h.counts.Clone(), h.endpoint
		l.mu.Unlock()
		d, err := l.heartbeatAnswer(ctx, s, granted, echoed)
		if err != nil {
			return HeartbeatResult{}, err
		}
		return HeartbeatResult{Deadline: d, Hold: &HeartbeatHold{Before: before, Counts: counts, Endpoint: endpoint}}, nil
	}
	echoed := hb.Echoed
	if hb.EchoGranted && h.heartbeat {
		echoed = h.deadline
	}
	// The running charge may fall while the usage does not: a cache-read
	// count reported after the prompt moves those tokens to the cheaper
	// rate, and the control plane's rule checks each count, not the charge
	// (docs/design/fast-admission-streams.md section 4.6 item 2). It never
	// passes the hold, or a stream's ceiling when its records state one: a
	// record refuses a snapshot above its estimate that carries no ceiling
	// (section 12.4, PR 3).
	if len(hb.Hash) != record.DigestSize || (!h.heartbeat && len(hb.Basis) == 0) ||
		(hb.EchoGranted && !hb.Echoed.IsZero()) || (h.heartbeat && echoed.IsZero()) ||
		hb.Running < 0 || hb.Running > l.runningBound(h) {
		l.mu.Unlock()
		return HeartbeatResult{Hold: &HeartbeatHold{Before: before}}, ErrRejected
	}
	// A stream's buffer joins the lease's at its first heartbeat.
	buffer := l.buffer
	if !h.heartbeat {
		var ok bool
		if buffer, ok = add(l.buffer, h.overrun); !ok {
			l.mu.Unlock()
			return HeartbeatResult{Hold: &HeartbeatHold{Before: before}}, ErrRejected
		}
	}
	now := l.o.cfg.Clock()
	if !l.withinCutoff(now) || l.failed {
		l.mu.Unlock()
		return HeartbeatResult{}, ErrRetry
	}
	deadline := now.Add(l.o.cfg.HeartbeatEvery)
	if deadline.After(h.endOfLife) {
		deadline = h.endOfLife
	}
	usage, err := json.Marshal(map[string]int64{"tokens": hb.Usage})
	if err != nil {
		l.mu.Unlock()
		return HeartbeatResult{}, err
	}
	reapDeadline := l.o.cfg.StreamReap.reapDeadline(h, now, deadline, l.o.cfg.Grace, l.o.cfg.Skew)
	var counts *record.Counts
	var endpoint string
	if l.o.cfg.RecordFullHeartbeat && hb.Counts != nil {
		counts, endpoint = hb.Counts.Clone(), hb.Endpoint
	}
	r := record.Record{Kind: record.Heartbeat, Auth: auth, Estimate: h.estimate,
		Snapshot: &record.Snapshot{GatewaySeq: hb.GatewaySeq, Hash: hb.Hash, Usage: usage, Running: hb.Running,
			Deadline: deadline.UTC(), Counts: counts, Endpoint: endpoint}}
	if l.o.cfg.RecordReapFloor {
		r.Snapshot.ReapDeadline = reapDeadline
	}
	r.Ceiling = l.recordCeiling(h)
	if !h.heartbeat {
		// The hold's first heartbeat record carries the reap's basis and
		// the authorization's boot binding, the owner's statement of it
		// for the hold's row and a reap of the hold. Every auditor reads
		// the field since the release before this one; one from before
		// that refused a heartbeat record carrying it (docs/runbooks/
		// fastpath-deploy.md).
		r.First, r.Basis, r.Boot = true, hb.Basis, h.boot
	}
	s, err := l.handOver(r, 0)
	switch {
	case errors.Is(err, ErrPastCutoff):
		err = ErrRetry
	case errors.Is(err, ErrTooLarge):
		err = ErrRejected
	}
	if err != nil {
		l.mu.Unlock()
		if errors.Is(err, ErrRejected) {
			return HeartbeatResult{Hold: &HeartbeatHold{Before: before}}, err
		}
		return HeartbeatResult{}, err
	}
	l.buffer = buffer
	if r.First {
		h.basis = append([]byte(nil), hb.Basis...)
	}
	h.heartbeat, h.echoed, h.gatewaySeq, h.hash, h.usage, h.running, h.deadline, h.snapSeq, h.sent = true, echoed,
		hb.GatewaySeq, append([]byte(nil), hb.Hash...), hb.Usage, hb.Running, deadline, s.seq, s
	h.reapDeadline = reapDeadline
	h.counts, h.endpoint = counts, endpoint
	l.mu.Unlock()
	d, err := l.heartbeatAnswer(ctx, s, deadline, echoed)
	if err != nil {
		return HeartbeatResult{}, err
	}
	return HeartbeatResult{Deadline: d, Hold: &HeartbeatHold{Before: before, Counts: counts.Clone(), Endpoint: endpoint}}, nil
}

// heartbeatAnswer answers a heartbeat whose record is s: the deadline it
// granted, once s is acknowledged before the cutoff and by the deadline the
// heartbeat echoed; deadline_passed if after that; else retry (§4.5). It is
// retry too while a renewal, maybe one since s was handed over, has left
// the drain log to adopt.
func (l *Lease) heartbeatAnswer(ctx context.Context, s *sent, granted, echoed time.Time) (time.Time, error) {
	acked, before, err := l.awaitAck(ctx, s)
	if err != nil {
		return time.Time{}, err
	}
	l.mu.Lock()
	unadopted := l.unadopted
	l.mu.Unlock()
	switch {
	case !acked || !before || unadopted:
		return time.Time{}, ErrRetry
	case !echoed.IsZero() && s.ackedAt.After(echoed):
		return time.Time{}, ErrDeadlinePassed
	}
	return granted, nil
}

// Outcome is a terminal's answer: the winner's kind and charge, and whether
// it is only recorded, its record acknowledged after the owner's cutoff, so
// the lease's order decides (§4.5). For a settle or a reap, Digest is the
// winning full record's SHA-256; a refund and a release have none. With
// Config.RecordFullHeartbeat a reap's also has the record sequence of the
// heartbeat it charged at, and that heartbeat's counts and endpoint if it had
// any.
type Outcome struct {
	Kind        record.Kind
	Charge      int64
	Digest      []byte
	Recorded    bool
	SnapshotSeq *int64
	Snapshot    *record.ReapSnapshot
}

// Settle decides a settle of charge for auth, its full record named by
// digest. One the record format cannot carry, a negative charge or a digest
// not SHA-256's, decides nothing.
func (l *Lease) Settle(ctx context.Context, auth string, charge int64, digest []byte) (Outcome, error) {
	return l.SettleWith(ctx, auth, charge, digest, record.SettleOrigin{})
}

// SettleWith is Settle with the settle's origin and its full record's publish
// interval, written to the settle record when Config.RecordOrigin is on. An
// invalid origin or interval is refused even while Config.RecordOrigin is off.
func (l *Lease) SettleWith(ctx context.Context, auth string, charge int64, digest []byte,
	origin record.SettleOrigin) (Outcome, error) {
	return l.SettleWithEndpoint(ctx, auth, charge, digest, origin, "")
}

// SettleWithEndpoint is SettleWith with an optional endpoint for a
// second-marked open row whose settle names an endpoint the catalog no longer
// lists. When endpoint is non-empty and the open hold's heartbeats named
// another endpoint, the settle is refused with ErrEndpointMismatch without
// deciding or changing anything.
func (l *Lease) SettleWithEndpoint(ctx context.Context, auth string, charge int64, digest []byte,
	origin record.SettleOrigin, endpoint string) (Outcome, error) {
	began := l.o.tally.clock()
	defer func() { l.o.tally.terminal(l.o.tally.clock().Sub(began)) }()
	if err := origin.Validate(); err != nil {
		return Outcome{}, fmt.Errorf("owner: %w", err)
	}
	if endpoint != "" && !utf8.ValidString(endpoint) {
		return Outcome{}, errors.New("owner: invalid settle endpoint")
	}
	return l.terminal(ctx, auth, record.Settle, charge, digest, origin, endpoint)
}

// Refund decides a refund for auth.
func (l *Lease) Refund(ctx context.Context, auth string) (Outcome, error) {
	began := l.o.tally.clock()
	defer func() { l.o.tally.terminal(l.o.tally.clock().Sub(began)) }()
	return l.terminal(ctx, auth, record.Refund, 0, nil, record.SettleOrigin{}, "")
}

// Decided is the outcome the lease decided for auth, and whether it has: as a
// terminal sent again is answered, once the decision's record is acknowledged
// before the cutoff. It has none for a hold still open, for one the lease never
// had, and while the lease's order is still to say. It decides nothing.
func (l *Lease) Decided(ctx context.Context, auth string) (Outcome, bool) {
	l.mu.Lock()
	d := l.decided[auth]
	if d == nil {
		l.mu.Unlock()
		return Outcome{}, false
	}
	s, out := d.sent, d.outcome()
	l.mu.Unlock()
	out, err := l.terminalAnswer(ctx, s, out)
	return out, err == nil && !out.Recorded
}

func (d *decision) outcome() Outcome {
	out := Outcome{Kind: d.kind, Charge: d.charge}
	if d.kind == record.Settle || d.kind == record.Reap {
		out.Digest = slices.Clone(d.digest[:])
	}
	if d.snapSeq != 0 {
		seq := d.snapSeq
		out.SnapshotSeq = &seq
		out.Snapshot = d.snap.Clone()
	}
	return out
}

// terminal decides auth's terminal under the lease's lock (decide), or
// answers a later one with the winner's outcome, published once.
func (l *Lease) terminal(ctx context.Context, auth string, kind record.Kind, charge int64, digest []byte,
	origin record.SettleOrigin, endpoint string) (Outcome, error) {
	l.mu.Lock()
	if d := l.decided[auth]; d != nil {
		s, out := d.sent, d.outcome()
		l.mu.Unlock()
		return l.terminalAnswer(ctx, s, out)
	}
	s, err := l.decide(auth, terminalOf{kind: kind, charge: charge, digest: digest, origin: origin, endpoint: endpoint})
	if err != nil {
		l.mu.Unlock()
		return Outcome{}, err
	}
	out := l.decided[auth].outcome()
	l.mu.Unlock()
	return l.terminalAnswer(ctx, s, out)
}

// terminalOf is a terminal to decide: its kind and charge, its full
// record's digest, the drain-log row it adopts, if any, and for a reap, the
// owner sequence number of the heartbeat record whose snapshot it charges.
type terminalOf struct {
	kind     record.Kind
	charge   int64
	digest   []byte
	drain    string
	snapSeq  int64
	origin   record.SettleOrigin
	endpoint string
}

// recordCeiling is the ceiling a hold's records carry: a stream's, when
// above its hold and Config.RecordCeiling is on, else none.
func (l *Lease) recordCeiling(h *hold) int64 {
	if l.o.cfg.RecordCeiling && h.ceiling > h.estimate {
		return h.ceiling
	}
	return 0
}

// runningBound is the most a hold's heartbeat may report as its running
// charge, and so the most its owner's reap charges: its ceiling when its
// records carry one, else its hold.
func (l *Lease) runningBound(h *hold) int64 {
	if c := l.recordCeiling(h); c != 0 {
		return c
	}
	return h.estimate
}

// decide decides an undecided auth's terminal, with l.mu held (§4.2,
// §4.5): the first wins. The decision moves the books once its record is
// handed over: the hold's estimate out of held, a settle's or a reap's
// charge into consumed, any overrun the lease has no room for into the
// shortfall total and the allocation, which the record carries, and what
// the hold frees into pending until the record is acknowledged.
func (l *Lease) decide(auth string, t terminalOf) (*sent, error) {
	h := l.holds[auth]
	if h == nil {
		return nil, ErrUnknownHold
	}
	if t.kind == record.Settle && t.endpoint != "" && h.endpoint != "" && h.endpoint != t.endpoint {
		return nil, ErrEndpointMismatch
	}
	if !l.withinCutoff(l.o.cfg.Clock()) {
		return nil, ErrPastCutoff
	}
	if l.unadopted && t.drain == "" {
		// The drain log a renewal left to adopt may have this hold's
		// terminal: only an adoption decides until it is adopted. A
		// direct terminal goes to the drain log too, and the lease's
		// order decides (§4.2).
		return nil, ErrPastCutoff
	}
	held, charged, freed := l.held-h.estimate, int64(0), h.estimate
	if t.kind == record.Settle || t.kind == record.Reap {
		charged, freed = t.charge, max(h.estimate-t.charge, 0)
	}
	// What is booked and held once decided. The allocation rises to it at
	// most, and the shortfall total, never above the allocation, with it; so
	// if it fits an int64, so do they.
	total, ok := add(l.consumed, charged, held)
	if !ok {
		return nil, fmt.Errorf("owner: a %s of %d the lease's books cannot hold", t.kind, t.charge)
	}
	consumed, allocation, shortfall := l.consumed+charged, l.allocation, l.shortfall
	if short := total - allocation; short > 0 {
		shortfall += short
		allocation += short
	}
	r := record.Record{Kind: t.kind, Auth: auth, Estimate: h.estimate, Charge: t.charge, Shortfall: shortfall,
		Digest: t.digest, Drain: t.drain, SnapshotSeq: t.snapSeq}
	if t.kind == record.Settle && l.o.cfg.RecordOrigin {
		r.Origin, r.PublishBegan, r.PublishAcked = t.origin.Origin, t.origin.PublishBegan, t.origin.PublishAcked
	}
	if t.kind == record.Refund || t.kind == record.Release {
		r.Boot = h.boot
	}
	if t.kind == record.Reap {
		r.Ceiling = l.recordCeiling(h)
	}
	s, err := l.handOver(r, freed)
	if err != nil {
		// Not handed over: nothing is decided.
		return nil, err
	}
	raised := shortfall > l.shortfall
	if l.shard != nil {
		l.shard.charges.add(l.o.cfg.Clock(), charged)
	}
	l.held, l.consumed, l.allocation, l.shortfall = held, consumed, allocation, shortfall
	l.buffer -= h.counted()
	if t.kind == record.Settle {
		s.hasSettleSeq, s.settleSeq = true, h.gatewaySeq
	}
	l.pending += freed
	delete(l.holds, auth)
	heap.Remove(&l.ends, h.endIndex)
	if raised {
		// The shortfall writer stores the new total in Spanner (§4.2).
		select {
		case l.shortKick <- struct{}{}:
		default:
		}
	}
	d := &decision{kind: t.kind, charge: t.charge, sent: s}
	if t.kind == record.Settle || t.kind == record.Reap {
		copy(d.digest[:], t.digest)
	}
	if t.kind == record.Reap && l.o.cfg.RecordFullHeartbeat {
		d.snapSeq = t.snapSeq
		if h.counts != nil {
			d.snap = &record.ReapSnapshot{Counts: *h.counts, Endpoint: h.endpoint, Charge: t.charge}
		}
	}
	l.decided[auth] = d
	return s, nil
}

// terminalAnswer answers a terminal decided as out, whose record is s: the
// outcome once s is acknowledged, recorded if after the cutoff (§4.5);
// past_cutoff if s is not acknowledged and the cutoff has passed, since the
// owner may never publish it, so the front door takes it to the drain log;
// else retry.
func (l *Lease) terminalAnswer(ctx context.Context, s *sent, out Outcome) (Outcome, error) {
	acked, before, err := l.awaitAck(ctx, s)
	switch {
	case err != nil:
		return Outcome{}, err
	case acked:
		out.Recorded = !before
		return out, nil
	}
	l.mu.Lock()
	past := !l.withinCutoff(l.o.cfg.Clock())
	l.mu.Unlock()
	if past {
		return Outcome{}, ErrPastCutoff
	}
	return Outcome{}, ErrRetry
}

// handOver gives a record the lease's next owner sequence number and hands
// it to the lease's key, with l.mu held: at once if every record before it
// is published since the last failure, so it follows them; else it waits for
// the flusher's republish, which sends it in its order. A record larger
// than the settle log carries is refused before it is numbered. It reads the
// cutoff again once the record is encoded, which takes time: past it,
// nothing is handed over, numbered or decided.
func (l *Lease) handOver(r record.Record, freed int64) (*sent, error) {
	r.Version, r.Lease, r.Epoch, r.Seq = record.Version, l.id, l.o.cfg.Epoch, l.nextSeq
	data, err := record.Encode(r)
	if err != nil {
		return nil, err
	}
	if len(data) > maxRecord || (r.Kind == record.Heartbeat && len(data) > maxHeartbeat) {
		return nil, fmt.Errorf("%w: %d bytes", ErrTooLarge, len(data))
	}
	if !l.withinCutoff(l.o.cfg.Clock()) || l.handedOff {
		return nil, ErrPastCutoff
	}
	l.nextSeq++
	s := &sent{seq: r.Seq, data: data, freed: freed, waiter: notSent{}, done: make(chan struct{}),
		handedAt: l.o.tally.clock()}
	if l.live == len(l.inflight) {
		s.waiter = l.o.pub.Publish(l.id, data)
		l.live++
	}
	l.inflight = append(l.inflight, s)
	l.o.tally.depth(len(l.inflight))
	select {
	case l.kick <- struct{}{}:
	default:
	}
	return s, nil
}

// awaitAck waits up to AnswerWait for a record's acknowledgement, and
// reports whether it came, and whether before the cutoff. It does not wait
// for a record the flusher holds past the cutoff, nor once the owner let the
// lease go.
func (l *Lease) awaitAck(ctx context.Context, s *sent) (acked, beforeCutoff bool, err error) {
	l.mu.Lock()
	held := !s.acked && l.failed && !l.withinCutoff(l.o.cfg.Clock())
	l.mu.Unlock()
	if !held {
		timer := time.NewTimer(l.o.cfg.AnswerWait)
		defer timer.Stop()
		select {
		case <-s.done:
		case <-timer.C:
		case <-l.stop:
		case <-ctx.Done():
			return false, false, ctx.Err()
		}
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	return s.acked, s.beforeCutoff, nil
}
