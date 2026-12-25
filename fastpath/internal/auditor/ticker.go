package auditor

import (
	"cmp"
	"context"
	"errors"
	"math"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// TickStore is what the ticker reads and writes in Spanner; *store.Store has
// it.
type TickStore interface {
	ScanExpired(ctx context.Context, now time.Time, limit int) ([]store.Expired, time.Time, error)
	AuditorMarkDraining(ctx context.Context, ref store.LeaseRef, readExpiry time.Time) (bool, time.Time, error)
	ScanDraining(ctx context.Context, region string, after store.LeaseRef, limit int) ([]store.LeaseRef, error)
}

// Waiter is a publish: its acknowledgement's message ID, or its failure.
type Waiter interface {
	Wait(ctx context.Context) (string, error)
}

// LeaseLog publishes records under a lease's ordering key, and lets a key
// that a failed publish paused take records again (settlelog.Log).
type LeaseLog interface {
	Publish(lease string, data []byte) Waiter
	Resume(lease string)
}

// FromLog is the settle log's publisher as a LeaseLog.
func FromLog(l *settlelog.Log) LeaseLog { return leaseLog{l} }

type leaseLog struct{ l *settlelog.Log }

func (l leaseLog) Publish(lease string, data []byte) Waiter { return l.l.Publish(lease, data, nil) }
func (l leaseLog) Resume(lease string)                      { l.l.Resume(lease) }

// TickerConfig is a ticker's.
type TickerConfig struct {
	Store TickStore
	Log   LeaseLog
	// Region is the settle log's region: its draining leases are ticked.
	Region string
	// Every is how often the ticker drains expired leases and ticks.
	Every time.Duration
	// Limit bounds the leases one read finds, and the expired leases one
	// round marks draining.
	Limit int
	// Wait bounds how long a tick's publish is waited for.
	Wait  time.Duration
	Clock func() time.Time
	// Rank is this process's place (0 is first) for a lease among the live,
	// serving auditor members and how many such members there are; it may be
	// called with an empty lease ID when only the member count is needed.
	// Nil marks every expired lease and ticks every draining lease each
	// round.
	Rank func(leaseID string) (rank, of int)
	// Skew is the store's clock skew allowance, used with Rank so that place
	// r marks an expired lease draining once its expiry is r * 10 s past the
	// cutoff ScanExpired asks for (now minus Skew).
	Skew time.Duration

	// The tests' own: each Store call's deadline (StoreDeadline), where
	// the ticker's lines go (the standard logger) and where its calls are
	// noted under way (processCalls), each its default when zero.
	deadline time.Duration
	logf     func(format string, args ...any)
	calls    *inFlight
}

const (
	// expiredTakeOver is how long past ScanExpired's cutoff each next rank
	// waits before marking an expired lease draining.
	expiredTakeOver = 10 * time.Second
	// backupEvery is how many rounds or sweeps pass, times the place, between
	// two turns of a place after the first (turn).
	backupEvery = 10
)

// turn reports whether place rank has its turn at a lease in round n: place 0
// in every round, place r in every (r * 10)th. So a lease whose first places
// are live and stuck is still worked, by each later place more rarely.
func turn(rank int, n uint64) bool {
	return rank == 0 || n%(uint64(rank)*backupEvery) == 0
}

// Ticker drains a region's expired leases and ticks its draining ones
// (§4.8). Every Every it marks draining each open lease whose expiry plus
// the skew allowance has passed, conditional on the expiry it read, and
// publishes a tick under each draining lease of its region, carrying its
// clock's time. A member that applies a tick past a lease's fence F plus
// the skew allowance stores S; later ticks drive the drain log, reaps and
// the close (Runtime). Ticks are numbered by their time, so a later one
// sorts after an earlier one and a redelivery is skipped; two tickers may
// tick one lease, and a tick passed over changes nothing the next does not.
//
// When Rank is set, a round ticks a draining lease of rank 0 every time, and
// one of rank r every (r * 10)th (turn); an expired lease is marked draining
// by rank r once its expiry is r * 10 s past ScanExpired's cutoff.
// Because ScanExpired bounds its result without a cursor, the scan limit
// starts at Limit times the member count and doubles while a full page
// leaves fewer than Limit marks attempted, so leases belonging to others do
// not hide this process's own.
type Ticker struct {
	cfg    TickerConfig
	rounds uint64
}

// NewTicker is a ticker with its configuration.
func NewTicker(cfg TickerConfig) (*Ticker, error) {
	if cfg.Store == nil || cfg.Log == nil || cfg.Region == "" || cfg.Every <= 0 || cfg.Limit < 1 || cfg.Wait <= 0 ||
		cfg.Skew < 0 {
		return nil, errors.New("auditor: a ticker needs a store, a log, a region, an interval, a page size, " +
			"a publish wait and a non-negative skew allowance")
	}
	if cfg.Clock == nil {
		cfg.Clock = time.Now
	}
	cfg.Store = boundTickStore{s: cfg.Store, bound: bound{d: cmp.Or(cfg.deadline, StoreDeadline), j: newJournal(cfg.logf),
		calls: cmp.Or(cfg.calls, processCalls)}}
	return &Ticker{cfg: cfg}, nil
}

// Run ticks every Every until ctx ends.
func (t *Ticker) Run(ctx context.Context) error {
	tk := time.NewTicker(t.cfg.Every)
	defer tk.Stop()
	for {
		t.round(ctx)
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-tk.C:
		}
	}
}

// round drains the expired leases due to this process, then ticks the
// region's draining leases due to this process, a page at a time. What fails
// is tried at the next round.
func (t *Ticker) round(ctx context.Context) {
	t.rounds++
	t.drainExpired(ctx)
	var after store.LeaseRef
	for ctx.Err() == nil {
		refs, err := t.cfg.Store.ScanDraining(ctx, t.cfg.Region, after, t.cfg.Limit)
		if err != nil {
			return
		}
		var due []store.LeaseRef
		for _, ref := range refs {
			rank, _ := rankOf(t.cfg.Rank, ref.LeaseID)
			if turn(rank, t.rounds) {
				due = append(due, ref)
			}
		}
		if len(due) > 0 {
			t.tick(ctx, due)
		}
		if len(refs) < t.cfg.Limit {
			return
		}
		after = refs[len(refs)-1]
	}
}

// drainExpired scans expired open leases and marks draining those due to this
// process, conditional on the expiry read. Because ScanExpired has no cursor,
// it starts at Limit times the member count and doubles the limit while a full
// page leaves fewer than Limit marks attempted, so leases belonging to others
// cannot hide this process's own.
func (t *Ticker) drainExpired(ctx context.Context) {
	now := t.cfg.Clock()
	_, of := rankOf(t.cfg.Rank, "")
	limit := t.cfg.Limit
	if of > 1 {
		if limit > math.MaxInt/of {
			limit = math.MaxInt
		} else {
			limit *= of
		}
	}
	seen := map[store.LeaseRef]bool{}
	tried := 0
	for ctx.Err() == nil {
		expired, _, err := t.cfg.Store.ScanExpired(ctx, now, limit)
		if err != nil {
			return
		}
		for _, e := range expired {
			if ctx.Err() != nil {
				return
			}
			if seen[e.Ref] {
				continue
			}
			seen[e.Ref] = true
			if !t.shouldMark(now, e) {
				continue
			}
			_, _, _ = t.cfg.Store.AuditorMarkDraining(ctx, e.Ref, e.Expiry)
			tried++
			if tried >= t.cfg.Limit {
				return
			}
		}
		if len(expired) < limit || limit > math.MaxInt/2 {
			return
		}
		limit *= 2
	}
}

// shouldMark reports whether this process should mark e draining at now:
// always at rank 0, and at rank r > 0 once e.Expiry is at least r * 10 s past
// ScanExpired's cutoff (now - Skew).
func (t *Ticker) shouldMark(now time.Time, e store.Expired) bool {
	rank, _ := rankOf(t.cfg.Rank, e.Ref.LeaseID)
	if rank == 0 {
		return true
	}
	past := now.Add(-t.cfg.Skew).Sub(e.Expiry)
	return past >= 0 && past/expiredTakeOver >= time.Duration(rank)
}

// tick publishes a tick under each lease, and waits for them; a lease whose
// tick failed has its key resumed, for the next.
func (t *Ticker) tick(ctx context.Context, refs []store.LeaseRef) {
	waits := make([]Waiter, len(refs))
	for i, ref := range refs {
		at := t.cfg.Clock().UTC().Truncate(time.Microsecond)
		data, err := record.Encode(record.Record{Version: record.Version, Lease: ref.LeaseID, Kind: record.Tick,
			TickNumber: at.UnixMicro(), TickAt: at})
		if err != nil {
			continue
		}
		waits[i] = t.cfg.Log.Publish(ref.LeaseID, data)
	}
	for i, w := range waits {
		if w == nil {
			continue
		}
		wctx, cancel := context.WithTimeout(ctx, t.cfg.Wait)
		if _, err := w.Wait(wctx); err != nil {
			t.cfg.Log.Resume(refs[i].LeaseID)
		}
		cancel()
	}
}
