package auditor

import (
	"cmp"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"math"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// Store is what the runtime reads and writes in Spanner; *store.Store has
// it.
type Store interface {
	FindLease(ctx context.Context, leaseID string) (store.LeaseRef, error)
	Load(ctx context.Context, ref store.LeaseRef) (store.Loaded, error)
	ReadLease(ctx context.Context, ref store.LeaseRef) (store.Lease, time.Time, error)
	LoadWinners(ctx context.Context, ref store.LeaseRef) ([]store.Pack, time.Time, error)
	Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error)
	StopForGap(ctx context.Context, ref store.LeaseRef, readVersion, seq int64) (bool, time.Time, error)
	StopForAge(ctx context.Context, ref store.LeaseRef, readVersion int64) (bool, time.Time, error)
	ReadDrainSince(ctx context.Context, ref store.LeaseRef, cursor time.Time) ([]store.DrainRow, time.Time, error)
	Reap(ctx context.Context, ref store.LeaseRef, readVersion int64, tick time.Time, r store.ReapRow) (store.Refusal, time.Time, error)
	CloseLease(ctx context.Context, ref store.LeaseRef, readVersion int64, drainRead, now time.Time) (store.CloseResult, error)
	ScanUnretired(ctx context.Context, after store.LeaseRef, limit int) ([]store.LeaseRef, error)
	RetireLease(ctx context.Context, ref store.LeaseRef) (store.RetireResult, error)
}

// RecordLog publishes the record topic (settlelog.Records): a reap's full
// record goes there before its drain-log row.
type RecordLog interface {
	Publish(authorization, kind string, data []byte) Waiter
}

// FromRecords is the record topic's publisher as a RecordLog.
func FromRecords(r *settlelog.Records) RecordLog { return recordLog{r} }

type recordLog struct{ r *settlelog.Records }

func (r recordLog) Publish(authorization, kind string, data []byte) Waiter {
	return r.r.Publish(authorization, kind, data)
}

// Delivery is one record as the settle log delivered it: the lease whose
// ordering key it came on, its bytes, its publish time, and its
// acknowledgement.
type Delivery interface {
	Lease() string
	Data() []byte
	Published() time.Time
	Ack()
	// Leave leaves the record to the log, which delivers it again.
	Leave()
}

// Source delivers a region's settle log to the member: each lease's records
// one at a time, in the order the log stored them, the next once handle has
// returned for the one before; leases concurrently. A record not
// acknowledged when Receive returns is delivered again (assumption A1).
type Source interface {
	Receive(ctx context.Context, handle func(context.Context, Delivery)) error
}

// FromSubscription is the settle log's subscription as a Source.
func FromSubscription(s *settlelog.Subscription) Source { return subscription{s} }

type subscription struct{ s *settlelog.Subscription }

func (s subscription) Receive(ctx context.Context, handle func(context.Context, Delivery)) error {
	return s.s.Receive(ctx, func(ctx context.Context, d *settlelog.Delivery) { handle(ctx, delivered{d}) })
}

// delivered is the settle log's delivery, whose Ack and Leave are its own.
type delivered struct{ *settlelog.Delivery }

func (d delivered) Lease() string        { return d.Delivery.Lease }
func (d delivered) Data() []byte         { return d.Delivery.Data }
func (d delivered) Published() time.Time { return d.PublishTime }

// Config is a runtime's.
type Config struct {
	Store Store
	// Region is the settle log's region. A lease of another region is its
	// own auditors' alone: the runtime books none of its records, leaves each
	// in the log, and tells a person (AlertOtherRegion).
	Region string
	// Skew is the skew allowance: a tick at or past a lease's fence F plus
	// it is the fence tick (§4.8).
	Skew time.Duration
	// CommitEvery is how often Run commits what its leases applied, about
	// how long a record waits for its acknowledgement.
	CommitEvery time.Duration
	// MaxBatch bounds the leases one commit carries.
	MaxBatch int
	// Retry is how long the runtime waits to read or write again after
	// Spanner fails.
	Retry time.Duration
	// Alert tells a person what needs one: a lease stopped at a gap, an
	// audit fault, a charge past the allocation, a record no member can
	// read. It gets the lease and what happened, never a record's contents.
	// A member that reads a lease tells again what its row already holds,
	// since the member that stored it may have stopped before it told:
	// the receiver keeps one per lease and kind.
	Alert func(lease, what string)
	// ForgetAfter is how long a lease that is done stays known, so its
	// later records are acknowledged without reading it again.
	ForgetAfter time.Duration
	// Grace is the reaper's grace (the store's Config.Grace): a hold is
	// reaped at a tick past its deadline plus it (§4.8). MaxLife is a
	// hold's longest life (the store's Config.MaxLife): holds no list named
	// end by the lease's expiry plus it plus the grace.
	Grace   time.Duration
	MaxLife time.Duration
	// DrainOverdue is how long past its expiry plus MaxLife plus Grace, by
	// when every hold of a lease has had its time, a lease may still be
	// draining before a person is told (AlertDrainOverdue), once per lease
	// a member holds; 0 tells no one.
	DrainOverdue time.Duration
	// RetireOverdue is how long past its closed_at a closed lease kept from
	// retiring by an open row may wait before the retirement sweep tells of
	// it (AlertRetireOverdue) with that row's authorization id; 0 tells no
	// one. A request that its gateway left is over in the lease before its
	// row's reservation expires, so this has to outlast the difference.
	RetireOverdue time.Duration
	// Records takes the full records of the reaps the runtime makes, and
	// Wait bounds how long one's publish is waited for.
	Records RecordLog
	Wait    time.Duration
	// Clock is the member's clock, which says when it saw a drain's end
	// condition hold and when periodic sweeps are due.
	Clock func() time.Time
	// RetireEvery is how often the retirement sweep checks closed leases not
	// yet retired, RetireLimit leases a page; 0 uses DefaultRetireEvery and
	// DefaultRetireLimit. RetireClock, when set, is the retirement sweep's
	// clock (Clock otherwise); RetireTick, when set, wakes the retirement
	// sweep loop in place of a wall-clock ticker; once it is closed, the loop
	// waits for its context alone.
	RetireEvery time.Duration
	RetireLimit int
	RetireClock func() time.Time
	RetireTick  <-chan time.Time

	// The tests' own: each Store call's deadline (StoreDeadline), how long
	// a call may be under way (CommitStall), a slow round's
	// (SlowCommitRound), where the runtime's lines go (the standard logger,
	// whose standard error the node's journal keeps), and the calls under
	// way that it notes and its watchdog reads (processCalls), each its
	// default when zero.
	deadline, stall, slowRound time.Duration
	logf                       func(format string, args ...any)
	calls                      *inFlight
	maxPackBytes               int
	maxPackCellBytes           int
	maxCommitBytes             int
	maxCommitMutations         int
	afterCommit                func()
	beforeRecover              func()
	onRecoverSpawn             func()
	onLeaseLockWait            func(caller, leaseID string)
}

// CommitStall is how long one Store call of the auditor may be under way,
// the runtime's, the ticker's, the pending work's or the stager's, before
// the member fails: Run returns ErrCommitStalled, and the service fails the
// process, whose subscription asks again at once for every record the
// member held, so the other members take its leases, and the process
// exits (service.FailStop), which systemd starts again. A call wedged anywhere holds records: in the round
// of commits, the only path that acknowledges a live lease's records; in a
// handler or a lease's read again, which hold the lease, so every round
// passes it by. With the settle log's ordering one held record holds its
// lease's key shut: a member so wedged would take keys and never let them
// go. A ticker wedged in a scan publishes no tick again, so no lease drains
// and its reservation stays held; a wedged pending sweep or stager holds up
// records and retirement.
//
// The watchdog reads the age of each call under way, wherever it was made
// (processCalls), not the length of a round or of a handler's work: a round
// of many batches, or a drain of many reaps, each call under its deadline,
// is long and healthy. Every call's child context is bounded by StoreDeadline
// (15 s), and on a read-write transaction-body failure the client also runs a
// synchronous Rollback RPC with its own 30 s timeout on a background context
// (up to about 45 s total, still under CommitStall), so only a call that does
// not heed its context or hangs past that reaches it, as on 2026-10-26, when
// one commit sat 37 minutes in a read no deadline reached.
const CommitStall = 60 * time.Second

// SlowCommitRound is how long a round of commits may take before it is
// logged.
const SlowCommitRound = 5 * time.Second

// ErrCommitStalled is Run's failure when a Store call has been under way
// past CommitStall.
var ErrCommitStalled = errors.New("auditor: a Spanner call ran past its limit, its deadline notwithstanding; " +
	"the member stops so the others take its leases")

// releaseWait bounds how long a stalled Run waits for its source to return
// once ctx has ended, so that the client library can ask again for the
// records it held: longer than the library's own shutdown timeout
// (settlelog's, 10 s), and short enough that the process still exits if
// the library hangs as well.
const releaseWait = 15 * time.Second

// Runtime is a member's work on its share of a region's settle log (§4.8):
// each lease's records applied in order to the lease's member, the leases'
// commits batched, and a record acknowledged only once a commit has made
// what it did durable (assumption A1).
type Runtime struct {
	cfg     Config
	mu      sync.Mutex
	leases  map[string]*held
	workers sync.WaitGroup // leases read again after a refused or lost commit
	// The handlers under way, which Run waits for, and whether Run is
	// stopping, when it takes no more.
	hmu      sync.Mutex
	handlers int
	stopping bool
	idle     *sync.Cond
	// calls are the Store calls under way, which the watchdog reads.
	calls   *inFlight
	journal *journal

	// The retirement sweep's state: when the last sweep began, which kept
	// leases have been paged overdue, and cumulative sweep counts.
	retireMu    sync.Mutex
	retireLast  time.Time
	retireTold  map[string]bool
	retireTotal RetireCounts

	// Retained unacknowledged delivery volume across all leases, read without
	// locking per-lease mutexes.
	pendingCount atomic.Int64
	pendingBytes atomic.Int64

	// tallyMu is strictly a leaf lock guarding per-minute commit accounting:
	// never acquire rt.mu, h.mu, or rt.hmu, and never call Store, Alert,
	// Delivery, or log while holding it.
	tallyMu        sync.Mutex
	buckets        map[time.Time]*Tally
	lastEmittedEnd time.Time
	lateTotal      int64
	inFlight       int64
	failStreak     int
}

// held is a lease at the runtime: its member, and the records handled since
// its last commit, in order. They are acknowledged once a commit lands.
// After a refused or failed write the member is read again and they are
// applied to it again, as Pub/Sub would deliver them again from the first
// not acknowledged (AuditorCommit's Reread), so the runtime never asks for
// a record again itself. A lease that is done (closed, stopped at a gap, or
// none) has its records acknowledged as they come: none is booked. One of
// another region is done too, and none of its records is acknowledged: which
// of the two regions is wrong the runtime cannot tell, and if it is its own,
// another member books them.
type held struct {
	mu         sync.Mutex
	id         string
	ref        store.LeaseRef
	lease      *Lease
	pending    []*handled
	done       bool
	elsewhere  bool
	doneAt     time.Time
	recovering bool
	// A draining lease's drain log is read past cursor, the timestamp of
	// the read before; endSince is when the member saw the drain's end
	// condition hold, from when a tick may close the lease.
	cursor, endSince time.Time
	// overdueTold is set once the member has told of the drain overdue, and
	// badRowTold once it has told of a drain-log row it cannot apply.
	overdueTold, badRowTold bool

	applied                int
	paused                 bool
	drainPaused            bool
	capacityPaused         atomic.Bool
	oversizeTold           bool
	quarantined            bool
	cellBlocked            bool
	cellBlockedTold        bool
	oldestReceivedUnixNano atomic.Int64
}

func (h *held) setPaused(owner, drain bool) {
	h.paused = owner
	h.drainPaused = drain
	h.capacityPaused.Store(owner || drain)
}

// handled is a record handled, with its delivery. A bad one no member can
// read or apply: it is never applied, so if it was an owner record, the
// one after it is a gap.
type handled struct {
	d          Delivery
	r          record.Record
	bad        bool
	receivedAt time.Time
}

// New is a runtime with its configuration.
func New(cfg Config) (*Runtime, error) {
	if cfg.Store == nil || cfg.Region == "" || cfg.Skew < 0 || cfg.CommitEvery <= 0 || cfg.MaxBatch < 1 ||
		cfg.Retry <= 0 || cfg.ForgetAfter < 0 || cfg.Grace < 0 || cfg.MaxLife <= 0 || cfg.DrainOverdue < 0 || cfg.RetireOverdue < 0 || cfg.Records == nil ||
		cfg.Wait <= 0 || cfg.RetireEvery < 0 || cfg.RetireLimit < 0 {
		return nil, errors.New("auditor: a runtime needs a store, its region, a skew allowance, a commit interval, a batch size, " +
			"a retry wait, a grace, a hold's maximum life, the record topic and a publish wait")
	}
	if cfg.Alert == nil {
		cfg.Alert = func(string, string) {}
	}
	if cfg.Clock == nil {
		cfg.Clock = time.Now
	}
	cfg.RetireEvery = cmp.Or(cfg.RetireEvery, DefaultRetireEvery)
	cfg.RetireLimit = cmp.Or(cfg.RetireLimit, DefaultRetireLimit)
	cfg.deadline = cmp.Or(cfg.deadline, StoreDeadline)
	cfg.stall = cmp.Or(cfg.stall, CommitStall)
	cfg.slowRound = cmp.Or(cfg.slowRound, SlowCommitRound)
	cfg.maxPackBytes = cmp.Or(cfg.maxPackBytes, store.MaxPackBytes)
	cfg.maxPackCellBytes = cmp.Or(cfg.maxPackCellBytes, store.MaxPackCellBytes)
	cfg.maxCommitBytes = cmp.Or(cfg.maxCommitBytes, store.MaxCommitBytes)
	cfg.maxCommitMutations = cmp.Or(cfg.maxCommitMutations, store.MaxCommitMutations)
	if cfg.maxPackBytes < 0 || cfg.maxPackBytes > store.MaxPackBytes ||
		cfg.maxPackCellBytes < 0 || cfg.maxPackCellBytes > store.MaxPackCellBytes ||
		cfg.maxPackBytes > cfg.maxPackCellBytes ||
		cfg.maxCommitBytes < 0 || cfg.maxCommitBytes > store.MaxCommitBytes ||
		cfg.maxCommitMutations < 0 || cfg.maxCommitMutations > store.MaxCommitMutations {
		return nil, errors.New("auditor: invalid commit budget bounds")
	}
	j, calls := newJournal(cfg.logf), cmp.Or(cfg.calls, processCalls)
	cfg.Store = boundStore{s: cfg.Store, bound: bound{d: cfg.deadline, j: j, calls: calls}}
	rt := &Runtime{cfg: cfg, leases: map[string]*held{}, calls: calls, journal: j,
		retireTold: map[string]bool{}, buckets: map[time.Time]*Tally{}}
	rt.idle = sync.NewCond(&rt.hmu)
	return rt, nil
}

// Run receives the settle log until ctx ends or src fails, committing what
// it applied every CommitEvery. Its handlers work under ctx, and it returns
// only once each has ended, though src returned first: what it has not
// acknowledged then, src delivers again.
//
// watch fails the member when a single Store call (including any synchronous
// rollback) runs past CommitStall, not when a multi-batch round does: Run ends
// ctx, at which src asks again for every record it holds, and returns
// ErrCommitStalled once src has returned, or after releaseWait if it has not,
// without waiting for the stalled call or for the handlers it holds up. The
// process then exits, which nothing wedged in it can stop.
func (rt *Runtime) Run(ctx context.Context, src Source) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	stalled, watching := make(chan struct{}), make(chan struct{})
	defer close(watching)
	go rt.watch(cancel, stalled, watching)
	committed := make(chan struct{})
	go func() {
		defer close(committed)
		t := time.NewTicker(rt.cfg.CommitEvery)
		defer t.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-t.C:
				rt.round(ctx)
			}
		}
	}()
	rt.retireMu.Lock()
	if rt.retireLast.IsZero() {
		rt.retireLast = rt.retireNow()
	}
	rt.retireMu.Unlock()
	retired := make(chan struct{})
	go func() {
		defer close(retired)
		rt.runRetire(ctx)
	}()
	received := make(chan error, 1)
	go func() {
		received <- src.Receive(ctx, func(_ context.Context, d Delivery) {
			if !rt.enter() {
				return
			}
			defer rt.exit()
			rt.handle(ctx, d)
		})
	}()
	var err error
	select {
	case err = <-received:
	case <-stalled:
		select {
		case <-received:
		case <-time.After(releaseWait):
		}
		return ErrCommitStalled
	}
	cancel()
	ended := make(chan struct{})
	go func() {
		defer close(ended)
		rt.hmu.Lock()
		rt.stopping = true
		for rt.handlers > 0 {
			rt.idle.Wait()
		}
		rt.hmu.Unlock()
		<-committed
		<-retired
		rt.workers.Wait()
	}()
	select {
	case <-ended:
		return err
	case <-stalled:
		return ErrCommitStalled
	}
}

// round is one round of commits, timed: a slow one is logged.
func (rt *Runtime) round(ctx context.Context) {
	began := rt.cfg.Clock()
	commits := rt.commitAll(ctx)
	now := rt.cfg.Clock()
	took := now.Sub(began)
	rt.recordRound(minuteEnd(now), max(0, took.Milliseconds()))
	if took > rt.cfg.slowRound {
		rt.journal.printf("slow round", "auditor: a round of commits took %v (%d commits; slow past %v)",
			took.Round(time.Millisecond), commits, rt.cfg.slowRound)
	}
}

// watch fails the member once a Store call has been under way past its
// limit (CommitStall), wherever it was made: it logs why, closes stalled
// and ends Run's context. It returns then, or once done is closed.
func (rt *Runtime) watch(cancel context.CancelFunc, stalled chan<- struct{}, done <-chan struct{}) {
	t := time.NewTicker(max(rt.cfg.stall/4, time.Millisecond))
	defer t.Stop()
	for {
		select {
		case <-done:
			return
		case <-t.C:
		}
		op, began, ok := rt.calls.oldest()
		if !ok {
			continue
		}
		if under := time.Since(began); under > rt.cfg.stall {
			rt.journal.logf("auditor: a spanner %s has been under way %v, past %v: the member stops so that the "+
				"others take its leases", op, under.Round(time.Millisecond), rt.cfg.stall)
			close(stalled)
			cancel()
			return
		}
	}
}

// enter admits a handler, unless Run is stopping.
func (rt *Runtime) enter() bool {
	rt.hmu.Lock()
	defer rt.hmu.Unlock()
	if rt.stopping {
		return false
	}
	rt.handlers++
	return true
}

func (rt *Runtime) exit() {
	rt.hmu.Lock()
	defer rt.hmu.Unlock()
	if rt.handlers--; rt.handlers == 0 {
		rt.idle.Broadcast()
	}
}

// handle takes a lease's next record: it is applied to the lease's member,
// read first if the runtime has none, and kept until a commit lands.
func (rt *Runtime) handle(ctx context.Context, d Delivery) {
	receivedAt := rt.cfg.Clock()
	h := rt.held(d.Lease())
	if rt.cfg.onLeaseLockWait == nil {
		h.mu.Lock()
	} else if !h.mu.TryLock() {
		rt.cfg.onLeaseLockWait("handle", h.id)
		h.mu.Lock()
	}
	defer h.mu.Unlock()
	if h.done {
		h.release(d)
		return
	}
	r, err := record.Decode(d.Data())
	x := &handled{d: d, r: r, bad: err != nil, receivedAt: receivedAt}
	if x.bad {
		rt.cfg.Alert(h.id, AlertUnreadableRecord)
	}
	h.pending = append(h.pending, x)
	rt.pendingCount.Add(1)
	rt.pendingBytes.Add(int64(len(d.Data())))
	if len(h.pending) == 1 {
		h.oldestReceivedUnixNano.Store(receivedAt.UnixNano())
	}
	if h.paused {
		return
	}
	rt.replay(ctx, h, h.applied)
	if !h.paused && !x.bad && x.r.Kind == record.Tick && h.lease != nil && !h.done {
		rt.drain(ctx, h, x.r.TickAt)
	}
}

func (rt *Runtime) held(id string) *held {
	rt.mu.Lock()
	defer rt.mu.Unlock()
	h := rt.leases[id]
	if h == nil {
		h = &held{id: id}
		rt.leases[id] = h
	}
	return h
}

// replay applies the lease's records from pending[from] on to its member, in
// order, reading the member first if the runtime has none, and then from
// the first. At a gap it stops the lease, once what the member applied
// before it is committed (AuditorCommit's Gap); after another member's
// write it reads the lease again and applies its records again. It returns
// once every record is applied, the lease is done, or ctx has ended, when
// the member is dropped so that no commit covers a record not applied.
func (rt *Runtime) replay(ctx context.Context, h *held, from int) {
	for !h.done {
		if h.lease == nil {
			if !rt.load(ctx, h) {
				return
			}
			from = 0
		}
		gap := -1
		for i := from; i < len(h.pending) && gap < 0; i++ {
			x := h.pending[i]
			if x.bad {
				continue
			}
			out, ok := rt.apply(ctx, h, x)
			if !ok {
				if !h.done {
					rt.dropLease(h)
				}
				return
			}
			if out == Full {
				h.applied = i
				h.setPaused(true, h.drainPaused)
				return
			}
			if out == Gap {
				gap = i
				h.applied = i
			}
		}
		if gap < 0 {
			h.applied = len(h.pending)
			return
		}
		if rt.stopAtGap(ctx, h, gap) {
			return
		}
		rt.dropLease(h)
		if !rt.wait(ctx) {
			return
		}
	}
}

// apply applies one record, reading first what the member lacks (Behind).
// It reports false if the lease turned out done, or ctx ended, first.
func (rt *Runtime) apply(ctx context.Context, h *held, x *handled) (Outcome, bool) {
	for {
		out, err := h.lease.Apply(x.r, x.d.Published())
		switch {
		case errors.Is(err, ErrWinnerTooLarge):
			rt.markCellBlocked(h)
			return Full, true
		case err != nil:
			x.bad = true
			rt.cfg.Alert(h.id, AlertUnappliableRecord)
			return Skipped, true
		case out != Behind:
			return out, true
		}
		lease, _, err := rt.cfg.Store.ReadLease(ctx, h.ref)
		if err == nil {
			// The row may hold what another member stored since this one
			// read the lease: it is told, and a lease closed or stopped at
			// a gap is done, as a load that reads it so finds.
			rt.told(h, lease)
			if lease.State == "closed" || lease.GapSeq.Valid {
				rt.finish(h)
				return 0, false
			}
		}
		switch {
		case errors.Is(err, store.ErrNoLease):
			rt.cfg.Alert(h.id, AlertNoSuchLease)
			rt.finish(h)
			return 0, false
		case err != nil:
		case x.r.Kind == record.Tick && !lease.FenceTime.Valid:
			// A tick for a lease still open, which none is sent: it
			// changes nothing.
			return Skipped, true
		case x.r.Kind == record.Tick:
			err = h.lease.Drained(lease)
		default:
			var packs []store.Pack
			if packs, _, err = rt.cfg.Store.LoadWinners(ctx, h.ref); err == nil {
				err = h.lease.LoadWinners(lease, packs)
			}
		}
		if err != nil && !rt.wait(ctx) {
			return 0, false
		}
	}
}

// load reads the lease's member: the row's key from the lease's ID, then the
// lease as a member keeps it. A lease closed, stopped at a gap, of another
// region, or none is done. It reports false if the lease is done or ctx ended first.
func (rt *Runtime) load(ctx context.Context, h *held) bool {
	for {
		loaded, err := rt.read(ctx, h)
		switch {
		case errors.Is(err, store.ErrNoLease):
			rt.cfg.Alert(h.id, AlertNoSuchLease)
			rt.finish(h)
			return false
		case err == nil && loaded.Lease.Region != rt.cfg.Region:
			// The node that granted it or this one has a wrong region.
			rt.cfg.Alert(h.id, AlertOtherRegion)
			h.elsewhere = true
			rt.finish(h)
			return false
		case err == nil && (loaded.Lease.State == "closed" || loaded.Lease.GapSeq.Valid):
			rt.told(h, loaded.Lease)
			rt.finish(h)
			return false
		case err == nil:
			var l *Lease
			if l, err = Load(h.ref, loaded, rt.cfg.Skew); err == nil {
				if err = l.setMaxPackBytes(rt.cfg.maxPackBytes); err == nil {
					err = l.setMaxPackCellBytes(rt.cfg.maxPackCellBytes)
				}
				if err == nil {
					err = l.setMaxCommitBytes(rt.cfg.maxCommitBytes)
				}
				if err == nil {
					err = l.setMaxCommitMutations(rt.cfg.maxCommitMutations)
				}
			}
			if err == nil {
				h.lease = l
				// A member read again reads the drain log from the first
				// row, and sees the end afresh: what the one dropped
				// applied of it was never committed.
				h.cursor, h.endSince = time.Time{}, time.Time{}
				h.applied = 0
				h.cellBlocked = false
				h.setPaused(false, false)
				rt.told(h, loaded.Lease)
				return true
			}
		}
		if !rt.wait(ctx) {
			return false
		}
	}
}

func (rt *Runtime) read(ctx context.Context, h *held) (store.Loaded, error) {
	if h.ref.Workspace == "" {
		ref, err := rt.cfg.Store.FindLease(ctx, h.id)
		if err != nil {
			return store.Loaded{}, err
		}
		h.ref = ref
	}
	return rt.cfg.Store.Load(ctx, h.ref)
}

// drain does a draining lease's work at a tick published at at, once S is
// stored (§4.8): it applies the drain log's rows committed since its last
// read, in order, after every owner record up to S; reaps each open hold
// whose deadline plus the grace the tick has passed; and closes the lease
// at a tick published once the drain's end condition held, the skew
// allowance after the member saw it hold. Each step a Spanner failure stops
// is tried at the next tick; a write another member's refused drops the
// member, which the next record reads again.
func (rt *Runtime) drain(ctx context.Context, h *held, at time.Time) {
	l := h.lease
	if !l.draining {
		return
	}
	// Still draining once every hold has had its time, and the allowance
	// past that: a person is told, once, before anything the tick may not
	// get to, the boundary's commit included, whose failing may be what
	// keeps the drain from moving.
	if rt.cfg.DrainOverdue > 0 && !h.overdueTold &&
		!at.Before(l.expiry.Add(rt.cfg.MaxLife+rt.cfg.Grace+rt.cfg.DrainOverdue)) {
		h.overdueTold = true
		rt.cfg.Alert(h.id, AlertDrainOverdue)
	}
	if !l.sStored {
		return
	}
	if h.drainPaused {
		return
	}
	if !l.winnersLoaded {
		lease, _, err := rt.cfg.Store.ReadLease(ctx, h.ref)
		if err != nil {
			return
		}
		packs, _, err := rt.cfg.Store.LoadWinners(ctx, h.ref)
		if err != nil || l.LoadWinners(lease, packs) != nil {
			return
		}
	}
	rows, read, err := rt.cfg.Store.ReadDrainSince(ctx, h.ref, h.cursor)
	if err != nil {
		return
	}
	for _, row := range rows {
		if err := l.ApplyRow(row); err != nil {
			switch {
			case errors.Is(err, ErrWinnerTooLarge):
				rt.markCellBlocked(h)
				h.setPaused(h.paused, true)
			case errors.Is(err, ErrPackFull):
				h.setPaused(h.paused, true)
			default:
				// The rows before it stay applied. None after it is, so the
				// first terminal of an authorization still wins, once the row
				// or its hold is put right. Told once a lease, not through the
				// journal's limit, which would drop a second lease's line.
				if !h.badRowTold {
					h.badRowTold = true
					rt.journal.logf("auditor: the drain of lease %s stops at a row it cannot apply: %v", h.id, err)
					rt.cfg.Alert(h.id, AlertUnappliableRecord)
				}
			}
			return
		}
	}
	h.cursor = read
	for _, hold := range l.openHolds() {
		if at.Before(hold.Deadline.Add(rt.cfg.Grace)) {
			continue
		}
		if !rt.reap(ctx, h, hold, at) {
			return
		}
	}
	rt.closeAt(ctx, h, at)
}

// reapRecord is the full record of a reap the auditor makes (§4.9), version
// 1: the hold's latest snapshot and the basis its first heartbeat brought,
// from which the request records are written if the reap wins.
type reapRecord struct {
	V          int            `json:"v"`
	Lease      string         `json:"lease"`
	Auth       string         `json:"a"`
	Estimate   int64          `json:"est"`
	Ceiling    int64          `json:"ceil,omitempty"`
	Charge     int64          `json:"charge"`
	At         time.Time      `json:"at"`
	GatewaySeq int64          `json:"gseq,omitempty"`
	Hash       []byte         `json:"hash,omitempty"`
	Usage      []byte         `json:"usage,omitempty"`
	OwnerSeq   int64          `json:"snap,omitempty"`
	Basis      []byte         `json:"basis,omitempty"`
	Boot       []byte         `json:"boot,omitempty"`
	Counts     *record.Counts `json:"counts,omitempty"`
	Endpoint   string         `json:"endpoint,omitempty"`
}

// reapMoney is a reap row's money fields.
type reapMoney struct {
	Charge   int64 `json:"charge"`
	Estimate int64 `json:"est"`
	Ceiling  int64 `json:"ceil,omitempty"`
}

// reap reaps an open hold at a tick published at at (§4.8): at its latest
// accepted snapshot's running charge, capped at its ceiling when its row has
// one (a stream's spend ceiling, docs/design/fast-admission-streams.md
// section 12), else at its estimate, which is the lease's hold (the credit
// reservation, at most HoldOutputTokens of the output budget). The owner
// accepts no heartbeat whose running charge passes the bound its record
// states, so an abandoned stream is charged its last accepted snapshot, and
// store.Reap raises the lease by what that passes the hold. Its full record
// goes to the record topic first, then its row to the drain log, which the
// member applies as the hold's winner at a later tick unless a terminal was
// there first. It reports false if the member was dropped to be read again.
func (rt *Runtime) reap(ctx context.Context, h *held, hold store.HoldRow, at time.Time) bool {
	if !snapshotIsWhole(hold) || (!hold.SnapshotOwnerSeq.Valid && !hold.Listed) {
		rt.journal.printf("reap invalid hold", "auditor: refusing reap of lease %s: the hold has part of a snapshot, or none and is not listed", h.id)
		return true
	}
	usage, counts, endpoint, err := record.DecodeHoldUsage(hold.SnapshotUsage)
	if err != nil {
		rt.journal.printf("reap invalid usage", "auditor: omitting undecodable snapshot usage on reap of lease %s", h.id)
		usage, counts, endpoint = nil, nil, ""
	}
	bound, ceiling := hold.Estimate, int64(0)
	if hold.Ceiling.Valid {
		bound, ceiling = hold.Ceiling.Int64, hold.Ceiling.Int64
	}
	var charge int64
	if hold.RunningCharge.Valid {
		charge = min(hold.RunningCharge.Int64, bound)
	}
	full := encoded(reapRecord{V: 1, Lease: h.ref.LeaseID, Auth: hold.AuthorizationID, Estimate: hold.Estimate,
		Ceiling: ceiling, Charge: charge, At: at, GatewaySeq: hold.SnapshotSeq.Int64, Hash: hold.SnapshotHash,
		Usage: usage, OwnerSeq: hold.SnapshotOwnerSeq.Int64, Basis: hold.ReapBasis, Boot: hold.Boot,
		Counts: counts, Endpoint: endpoint})
	wctx, cancel := context.WithTimeout(ctx, rt.cfg.Wait)
	_, err = rt.cfg.Records.Publish(hold.AuthorizationID, settlelog.FullRecord, full).Wait(wctx)
	cancel()
	if err != nil {
		return true
	}
	digest := sha256.Sum256(full)
	refused, _, err := rt.cfg.Store.Reap(ctx, h.ref, h.lease.version, at, store.ReapRow{
		AuthorizationID: hold.AuthorizationID, RecordID: "reap-" + hold.AuthorizationID, Charge: charge,
		Estimate: hold.Estimate, Ceiling: ceiling, SnapshotOwnerSeq: hold.SnapshotOwnerSeq.Int64, Digest: digest[:],
		Money: encoded(reapMoney{Charge: charge, Estimate: hold.Estimate, Ceiling: ceiling})})
	if err == nil && (refused == store.RefusedVersion || refused == store.RefusedGap) {
		rt.dropLease(h)
		return false
	}
	return true
}

// closeAt closes a draining lease at a tick published at at (§4.8): once
// every record and drain-log row it read is applied and committed, and no
// hold the member knows is open, at a tick published the skew allowance
// after it first saw that hold, so everything published before the tick,
// which it has applied, came after the end. The close itself refuses rows
// past the member's read, and holds the lease never listed until their
// time has run out.
func (rt *Runtime) closeAt(ctx context.Context, h *held, at time.Time) {
	l := h.lease
	now := rt.cfg.Clock()
	if len(l.holds) > 0 || l.Dirty() || (!l.listed && now.Before(l.expiry.Add(rt.cfg.MaxLife+rt.cfg.Grace))) {
		// Not the end: a hold the member knows is open, or holds no list
		// named, which end only by the expiry plus their maximum life
		// plus the grace (§4.8).
		h.endSince = time.Time{}
		return
	}
	if h.endSince.IsZero() {
		h.endSince = now
		return
	}
	if at.Before(h.endSince.Add(rt.cfg.Skew)) {
		return
	}
	got, err := rt.cfg.Store.CloseLease(ctx, h.ref, l.version, h.cursor, at)
	switch {
	case err == nil && got.Refused == "":
		rt.finish(h)
	case err != nil, got.Refused == store.RefusedVersion, got.Refused == store.RefusedGap, got.Refused == store.RefusedClosed:
		// Its outcome unknown, or another member wrote the lease or
		// closed it: the member is read again, by the next round of
		// commits, and a lease found closed is done.
		rt.dropLease(h)
	}
}

// told tells what a lease's row holds that a person needs: a write that
// stored it may have lost its answer, or its member stopped, before telling.
func (rt *Runtime) told(h *held, l store.Lease) {
	if l.GapSeq.Valid {
		rt.cfg.Alert(h.id, AlertGap)
	}
	if l.AuditFaultSeq.Valid {
		rt.cfg.Alert(h.id, AlertAuditFault)
	}
	if l.FaultUsage > 0 {
		rt.cfg.Alert(h.id, AlertFaultUsage)
	}
}

func (rt *Runtime) dropLease(h *held) {
	h.lease = nil
	h.applied = 0
	h.cellBlocked = false
	h.setPaused(false, false)
}

func (rt *Runtime) quarantine(h *held, code string) {
	if !h.quarantined {
		h.quarantined = true
		rt.cfg.Alert(fmt.Sprintf("lease=%s code=%s", h.id, code), AlertLeaseQuarantined)
	}
}

func (rt *Runtime) markCellBlocked(h *held) {
	h.cellBlocked = true
	h.quarantined = true
	if !h.cellBlockedTold {
		h.cellBlockedTold = true
		rt.cfg.Alert(fmt.Sprintf("lease=%s code=pack_cell_limit", h.id), AlertLeaseQuarantined)
	}
}

func (rt *Runtime) alertOversize(h *held) {
	if !h.oversizeTold {
		h.oversizeTold = true
		rt.cfg.Alert(h.id, AlertCommitTooLarge)
	}
}

func (rt *Runtime) commitSucceeded(h *held, got store.CommitResult, n int) {
	h.oversizeTold = false
	if !h.cellBlocked {
		h.setPaused(false, false)
		h.quarantined = false
		h.cellBlockedTold = false
	}
	rt.landed(h, got, n)
}

func isCommitRefusal(r store.Refusal) bool {
	switch r {
	case store.RefusedVersion, store.RefusedClosed, store.RefusedGap, store.RefusedBoundary, store.RefusedTooOld:
		return true
	default:
		return false
	}
}

type ageStop struct {
	h       *held
	version int64
}

type commitOutcome struct {
	skipped   bool
	err       error
	committed int
	refused   int
	malformed int
}

// runCommit is the single entry point for Store.Commit (primary batches, solo
// fallbacks, and stopAtGap). Every call increments inFlight before checking
// ctx.Err and publishes one finished attemptRecord while decrementing inFlight
// atomically under tallyMu.
func (rt *Runtime) runCommit(ctx context.Context, batch []*held, reqs []store.CommitRequest,
	ackCount func(*held) int) commitOutcome {
	rt.beginAttempt()
	if ctx.Err() != nil {
		rt.recordAttempt(minuteEnd(rt.cfg.Clock()), attemptRecord{attempts: 1, skipped: 1})
		return commitOutcome{skipped: true, err: ctx.Err()}
	}
	var (
		statMu     sync.Mutex
		stat       store.CommitStat
		statsCalls int64
	)
	sctx := store.WithCommitStatSink(ctx, func(st store.CommitStat) {
		statMu.Lock()
		if statsCalls == 0 {
			stat = st
		}
		statsCalls++
		statMu.Unlock()
	})
	began := rt.cfg.Clock()
	results, commitTs, err := rt.cfg.Store.Commit(sctx, reqs)
	elapsedMs := max(0, rt.cfg.Clock().Sub(began).Milliseconds())
	if rt.cfg.afterCommit != nil {
		rt.cfg.afterCommit()
	}
	if err != nil {
		rt.recordAttempt(minuteEnd(rt.cfg.Clock()), attemptRecord{
			attempts:     1,
			failures:     1,
			failureClass: errorClass(err),
			nonLocal:     ctx.Err() == nil && !isRequestLocalCommitErr(err),
			batchLen:     len(reqs),
			elapsedMs:    elapsedMs,
		})
		return commitOutcome{err: err}
	}
	committed, refused, malformed, drainSeq, tooOld := rt.acceptCommitResults(batch, reqs, results, commitTs, ackCount)
	statMu.Lock()
	gotStat, gotCalls := stat, statsCalls
	statMu.Unlock()
	if gotCalls >= 1 && gotStat.StatsPresent && gotStat.ActualMutations > int64(gotStat.EstMutations) {
		rt.cfg.Alert(fmt.Sprintf("lease=%s committed=%d estimated=%d actual=%d",
			gotStat.FirstLease, gotStat.Committed, gotStat.EstMutations, gotStat.ActualMutations),
			AlertCommitMutationUnderestimate)
	}
	rec := attemptRecord{
		attempts:        1,
		batchLen:        len(reqs),
		elapsedMs:       elapsedMs,
		acceptedEntries: int64(len(reqs)),
		committedLeases: int64(committed),
		refusals:        int64(refused),
		malformed:       int64(malformed),
		drainSettleSeq:  drainSeq,
	}
	if malformed == 0 {
		rec.successes = 1
		rec.statsCallbacks = gotCalls
		if gotCalls == 0 {
			rec.statsMissingCallbacks = 1
		} else if gotCalls == 1 {
			if !gotStat.StatsPresent {
				rec.statsNil = 1
			} else {
				rec.actualMut = gotStat.ActualMutations
				if gotStat.ActualMutations > int64(gotStat.EstMutations) {
					rec.underestimates = 1
				}
			}
			rec.estBytes = int64(gotStat.EstBytes)
			rec.estMut = int64(gotStat.EstMutations)
			if gotStat.MaxManifestHolds >= canaryManifestHolds {
				rec.shapeManifest100 = 1
			}
			if gotStat.ChargedWinners >= 1 {
				rec.shapeChargedAccounting = 1
			}
			if gotStat.ExecutedReturns >= canaryReturnHeavyOps {
				rec.shapeReturnHeavy = 1
			}
		}
	} else {
		rec.failures = 1
		rec.failureClass = "malformed"
		rec.nonLocal = ctx.Err() == nil
	}
	targetEnd := minuteEnd(rt.cfg.Clock())
	if !commitTs.IsZero() {
		targetEnd = minuteEnd(commitTs)
	}
	rt.recordAttempt(targetEnd, rec)
	for _, stop := range tooOld {
		rt.stopForAge(ctx, stop.h, stop.version)
	}
	return commitOutcome{committed: committed, refused: refused, malformed: malformed}
}

func (rt *Runtime) acceptCommitResults(batch []*held, reqs []store.CommitRequest, results []store.CommitResult,
	commitTs time.Time, ackCount func(*held) int) (committed, refused, malformed int, drainSeq drainSeqCounts, tooOld []ageStop) {
	if len(results) != len(reqs) || commitTs.IsZero() {
		for _, h := range batch {
			rt.dropLease(h)
		}
		return 0, 0, len(reqs), drainSeqCounts{}, nil
	}
	for i, h := range batch {
		res := results[i]
		req := reqs[i]
		if res.Ref != req.Ref {
			rt.dropLease(h)
			malformed++
			continue
		}
		if res.Refused != "" {
			rt.dropLease(h)
			if isCommitRefusal(res.Refused) && res.NewVersion == 0 && res.State == "" &&
				len(res.Faults) == 0 && res.AuditFault == nil {
				refused++
				if res.Refused == store.RefusedTooOld {
					tooOld = append(tooOld, ageStop{h: h, version: req.ReadVersion})
				}
			} else {
				malformed++
			}
			continue
		}
		mustBeDraining := req.Boundary != nil || h.lease.draining ||
			slices.ContainsFunc(req.Winners, func(w store.Winner) bool { return w.FromDrain })
		stateOK := res.State == "draining" || (!mustBeDraining && res.State == "open")
		versionOK := req.ReadVersion < math.MaxInt64 && res.NewVersion == req.ReadVersion+1
		staged := h.lease.drainSettleSeq
		if !stateOK || !versionOK || h.lease.Committed(res) != nil {
			rt.dropLease(h)
			malformed++
			continue
		}
		drainSeq.add(staged)
		rt.commitSucceeded(h, res, ackCount(h))
		committed++
	}
	return committed, refused, malformed, drainSeq, tooOld
}

// stopForAge stops a lease whose commit was refused for age: it stores a gap at
// the number after the last one applied, raises AlertGap, and finishes the
// lease, so its deliveries are acknowledged only after the gap is stored. As
// after a hole, the refill does not go by what a member held: it applies the
// archive's records from there to the fence tick, once the archive has all that
// was published before it. If StopForAge stops nothing or fails, nothing is
// acknowledged: the lease was already dropped with h.pending left intact, and
// the caller reloads it as after a refused version.
func (rt *Runtime) stopForAge(ctx context.Context, h *held, readVersion int64) {
	if ctx.Err() != nil {
		return
	}
	stopped, _, err := rt.cfg.Store.StopForAge(ctx, h.ref, readVersion)
	if err != nil || !stopped {
		return
	}
	rt.cfg.Alert(h.id, AlertGap)
	rt.finish(h)
}

func (rt *Runtime) claimRecovery(ctx context.Context, h *held) bool {
	if ctx.Err() != nil || h.done || h.recovering || len(h.pending) == 0 || (h.lease != nil && h.paused) {
		return false
	}
	h.recovering = true
	return true
}

// commitBudget tracks the saturated byte and mutation totals accumulated for
// one commit batch and is shared with Lease.preflight.
type commitBudget struct {
	bytes     int
	mutations int
}

func (b commitBudget) wouldExceed(addBytes, addMutations, maxBytes, maxMutations int) bool {
	return store.SatAdd(b.bytes, addBytes) > maxBytes ||
		store.SatAdd(b.mutations, addMutations) > maxMutations
}

func (b *commitBudget) add(addBytes, addMutations int) {
	b.bytes = store.SatAdd(b.bytes, addBytes)
	b.mutations = store.SatAdd(b.mutations, addMutations)
}

func (rt *Runtime) releaseBatch(ctx context.Context, batch *[]*held, reqs *[]store.CommitRequest,
	budget *commitBudget) {
	var again []*held
	for _, h := range *batch {
		if rt.claimRecovery(ctx, h) {
			again = append(again, h)
		}
		h.mu.Unlock()
	}
	*batch, *reqs, *budget = (*batch)[:0], (*reqs)[:0], commitBudget{}
	if len(again) > 0 && rt.cfg.beforeRecover != nil {
		rt.cfg.beforeRecover()
	}
	for _, h := range again {
		rt.recover(ctx, h)
	}
}

func (rt *Runtime) flushBatch(ctx context.Context, batch *[]*held, reqs *[]store.CommitRequest,
	budget *commitBudget) int {
	var invoked int
	if len(*batch) > 0 {
		invoked = rt.commit(ctx, *batch, *reqs)
	}
	rt.releaseBatch(ctx, batch, reqs, budget)
	return invoked
}

// stopAtGap stops the lease at the gap before pending[i] (AuditorCommit's
// Gap): what the member applied before the gap is committed first, and the
// lease is stopped at the version it read, so nothing after the gap is
// booked. A lease in which the auditor first sees a hole goes on being stopped
// by StopForGap at the record after the hole, old or not. It reports false if
// the lease must be read again: another member wrote it meanwhile, or a
// write's outcome is unknown.
func (rt *Runtime) stopAtGap(ctx context.Context, h *held, i int) bool {
	if h.lease.Dirty() {
		req := h.lease.Request()
		if ctx.Err() == nil && (req.WriteBytes(h.lease.packBytes()) > rt.cfg.maxCommitBytes ||
			req.WriteMutations() > rt.cfg.maxCommitMutations) {
			rt.alertOversize(h)
		}
		out := rt.runCommit(ctx, []*held{h}, []store.CommitRequest{req}, func(*held) int { return i })
		if out.skipped {
			return false
		}
		if out.err != nil {
			if ctx.Err() == nil && isRequestLocalCommitErr(out.err) {
				rt.quarantine(h, errorClass(out.err))
			}
			return false
		}
		if h.done {
			return true
		}
		if out.committed != 1 {
			return false
		}
		i = 0
	}
	if ctx.Err() != nil {
		return false
	}
	stopped, _, err := rt.cfg.Store.StopForGap(ctx, h.ref, h.lease.version, h.pending[i].r.Seq)
	if err != nil || !stopped {
		return false
	}
	rt.cfg.Alert(h.id, AlertGap)
	rt.finish(h)
	return true
}

// finish marks a lease done: none of its records is booked, so each is
// acknowledged, those kept and those to come, unless it is another region's.
func (rt *Runtime) finish(h *held) {
	h.done, h.lease, h.doneAt = true, nil, time.Now()
	h.applied = 0
	h.cellBlocked = false
	h.setPaused(false, false)
	h.oversizeTold = false
	h.quarantined = false
	h.cellBlockedTold = false
	rt.ack(h, len(h.pending))
}

// release acknowledges a record, or leaves one of another region's lease to
// the log.
func (h *held) release(d Delivery) {
	if h.elsewhere {
		d.Leave()
		return
	}
	d.Ack()
}

// ack acknowledges the first n records kept, and keeps them no more. Another
// region's lease has them left to the log.
func (rt *Runtime) ack(h *held, n int) {
	if n <= 0 {
		return
	}
	var removedBytes int64
	for _, x := range h.pending[:n] {
		removedBytes += int64(len(x.d.Data()))
		h.release(x.d)
	}
	h.pending = slices.Delete(h.pending, 0, n)
	h.applied = max(0, h.applied-n)
	rt.pendingCount.Add(-int64(n))
	rt.pendingBytes.Add(-removedBytes)
	if len(h.pending) > 0 {
		h.oldestReceivedUnixNano.Store(h.pending[0].receivedAt.UnixNano())
	} else {
		h.oldestReceivedUnixNano.Store(0)
	}
}

// landed acknowledges what a commit made durable, the first n records
// kept, and alerts on what it stored that needs a person: the audit fault
// it stored, the member's or a checkpoint's, and a charge past the
// allocation.
func (rt *Runtime) landed(h *held, got store.CommitResult, n int) {
	if got.AuditFault != nil {
		rt.cfg.Alert(h.id, AlertAuditFault)
	}
	if len(got.Faults) > 0 {
		rt.cfg.Alert(h.id, AlertFaultUsage)
	}
	rt.ack(h, n)
}

// commitAll commits what the leases applied, bounded by MaxBatch,
// maxCommitBytes, and maxCommitMutations, isolating oversized or quarantined
// leases solo, and acknowledges the applied records of a lease with nothing to
// commit. A lease whose handler holds it without being capacity-paused waits
// for the next round. It returns how many non-skipped Store.Commit invocations
// it made.
func (rt *Runtime) commitAll(ctx context.Context) (commits int) {
	rt.mu.Lock()
	hs := make([]*held, 0, len(rt.leases))
	for _, h := range rt.leases {
		hs = append(hs, h)
	}
	rt.mu.Unlock()
	slices.SortFunc(hs, func(a, b *held) int { return strings.Compare(a.id, b.id) })
	var (
		batch  []*held
		reqs   []store.CommitRequest
		budget commitBudget
	)
	for _, h := range hs {
		if ctx.Err() != nil {
			break
		}
		if !h.mu.TryLock() {
			if !h.capacityPaused.Load() {
				continue
			}
			if rt.cfg.onLeaseLockWait != nil {
				rt.cfg.onLeaseLockWait("commitAll", h.id)
			}
			h.mu.Lock()
			if ctx.Err() != nil {
				h.mu.Unlock()
				break
			}
		}
		switch {
		case h.lease != nil && h.lease.Dirty():
			req := h.lease.Request()
			reqBytes := req.WriteBytes(h.lease.packBytes())
			reqMut := req.WriteMutations()
			oversize := reqBytes > rt.cfg.maxCommitBytes || reqMut > rt.cfg.maxCommitMutations
			solo := oversize || h.quarantined
			if len(batch) > 0 && (solo ||
				budget.wouldExceed(reqBytes, reqMut, rt.cfg.maxCommitBytes, rt.cfg.maxCommitMutations)) {
				commits += rt.flushBatch(ctx, &batch, &reqs, &budget)
				if ctx.Err() != nil {
					h.mu.Unlock()
					return commits
				}
			}
			batch = append(batch, h)
			reqs = append(reqs, req)
			budget.add(reqBytes, reqMut)
			if oversize {
				rt.alertOversize(h)
			}
			if solo || len(batch) == rt.cfg.MaxBatch {
				commits += rt.flushBatch(ctx, &batch, &reqs, &budget)
			}
			continue
		case h.lease != nil:
			rt.ack(h, h.applied)
			if rt.claimRecovery(ctx, h) {
				h.mu.Unlock()
				if rt.cfg.beforeRecover != nil {
					rt.cfg.beforeRecover()
				}
				rt.recover(ctx, h)
				continue
			}
		case !h.done && len(h.pending) > 0 && rt.claimRecovery(ctx, h):
			// A member dropped outside a commit, as by a close another
			// member's write refused: no record may come that reads it
			// again, so the round does.
			h.mu.Unlock()
			if rt.cfg.beforeRecover != nil {
				rt.cfg.beforeRecover()
			}
			rt.recover(ctx, h)
			continue
		case h.done && len(h.pending) == 0 && time.Since(h.doneAt) >= rt.cfg.ForgetAfter:
			rt.forget(h)
		}
		h.mu.Unlock()
	}
	commits += rt.flushBatch(ctx, &batch, &reqs, &budget)
	return commits
}

// commit commits a batch of leases in one transaction, falling back to solo
// commits only when a multi-lease batch fails with a request-local or
// allow-listed error while ctx is still live. It returns the number of
// non-skipped Store.Commit invocations.
func (rt *Runtime) commit(ctx context.Context, batch []*held, reqs []store.CommitRequest) int {
	ackApplied := func(h *held) int { return h.applied }
	out := rt.runCommit(ctx, batch, reqs, ackApplied)
	if out.skipped {
		for _, h := range batch {
			rt.dropLease(h)
		}
		return 0
	}
	invoked := 1
	if out.err == nil {
		return invoked
	}
	if ctx.Err() != nil || !isRequestLocalCommitErr(out.err) {
		for _, h := range batch {
			rt.dropLease(h)
		}
		return invoked
	}
	if len(batch) == 1 {
		rt.quarantine(batch[0], errorClass(out.err))
		rt.dropLease(batch[0])
		return invoked
	}
	for i, h := range batch {
		sout := rt.runCommit(ctx, batch[i:i+1], reqs[i:i+1], ackApplied)
		if sout.skipped {
			for _, bh := range batch[i:] {
				rt.dropLease(bh)
			}
			return invoked
		}
		invoked++
		if sout.err == nil {
			continue
		}
		if ctx.Err() == nil && isRequestLocalCommitErr(sout.err) {
			rt.quarantine(h, errorClass(sout.err))
		}
		rt.dropLease(h)
	}
	return invoked
}

// recover reads a lease that lost its member again (or resumes an unpaused
// lease with pending suffix deliveries), claimed for it (recovering), in a
// goroutine of its own: a lease whose reads keep failing, or whose handler
// holds it, holds up only its own records, and never the round that started it.
func (rt *Runtime) recover(ctx context.Context, h *held) {
	if ctx.Err() != nil {
		h.mu.Lock()
		h.recovering = false
		h.mu.Unlock()
		return
	}
	rt.workers.Add(1)
	if rt.cfg.onRecoverSpawn != nil {
		rt.cfg.onRecoverSpawn()
	}
	go func() {
		defer rt.workers.Done()
		h.mu.Lock()
		defer h.mu.Unlock()
		h.recovering = false
		wasNil := h.lease == nil
		if ctx.Err() != nil || h.done || len(h.pending) == 0 || (!wasNil && h.paused) {
			return
		}
		from := h.applied
		if wasNil {
			from = 0
		}
		rt.replay(ctx, h, from)
		if !wasNil && !h.paused && !h.drainPaused && h.lease != nil && !h.done {
			var latestTickAt time.Time
			var hasTick bool
			for _, x := range h.pending[min(from, h.applied):h.applied] {
				if !x.bad && x.r.Kind == record.Tick && (!hasTick || x.r.TickAt.After(latestTickAt)) {
					latestTickAt = x.r.TickAt
					hasTick = true
				}
			}
			if hasTick {
				rt.drain(ctx, h, latestTickAt)
			}
		}
	}()
}

// forget drops a lease that is done and has nothing kept: a record of it
// that comes later reads it again, and finds it done.
func (rt *Runtime) forget(h *held) {
	rt.mu.Lock()
	defer rt.mu.Unlock()
	if rt.leases[h.id] == h {
		delete(rt.leases, h.id)
	}
}

// wait waits before Spanner is tried again, and reports false if ctx ended.
func (rt *Runtime) wait(ctx context.Context) bool {
	t := time.NewTimer(rt.cfg.Retry)
	defer t.Stop()
	select {
	case <-t.C:
		return true
	case <-ctx.Done():
		return false
	}
}
