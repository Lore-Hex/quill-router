package auditor

import (
	"context"
	"fmt"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// fakeTickStore is an in-memory TickStore matching store.Store's ScanExpired,
// AuditorMarkDraining (conditional on expiry) and ScanDraining paging.
type fakeTickStore struct {
	mu          sync.Mutex
	skew        time.Duration
	open        []store.Expired
	draining    []store.LeaseRef
	scanLimits  []int
	markCalls   []markCall
	failExpired bool
}

type markCall struct {
	by         string
	ref        store.LeaseRef
	readExpiry time.Time
	marked     bool
}

func (f *fakeTickStore) forMember(name string) TickStore {
	return memberTickStore{fakeTickStore: f, member: name}
}

type memberTickStore struct {
	*fakeTickStore
	member string
}

func (m memberTickStore) ScanExpired(_ context.Context, now time.Time, limit int) ([]store.Expired, time.Time, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.scanLimits = append(m.scanLimits, limit)
	if m.failExpired {
		return nil, time.Time{}, errInjected
	}
	cutoff := now.Add(-m.skew)
	var due []store.Expired
	for _, e := range m.open {
		if !e.Expiry.After(cutoff) {
			due = append(due, e)
		}
	}
	slices.SortStableFunc(due, func(a, b store.Expired) int {
		return a.Expiry.Compare(b.Expiry)
	})
	if len(due) > limit {
		due = due[:limit]
	}
	return due, now, nil
}

func (m memberTickStore) AuditorMarkDraining(_ context.Context, ref store.LeaseRef, readExpiry time.Time) (bool, time.Time, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	marked := false
	for i, e := range m.open {
		if e.Ref == ref && e.Expiry.Equal(readExpiry) {
			m.open = slices.Delete(m.open, i, i+1)
			m.draining = append(m.draining, ref)
			marked = true
			break
		}
	}
	m.markCalls = append(m.markCalls, markCall{by: m.member, ref: ref, readExpiry: readExpiry, marked: marked})
	return marked, time.Time{}, nil
}

func (m memberTickStore) ScanDraining(_ context.Context, _ string, after store.LeaseRef, limit int) ([]store.LeaseRef, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	sorted := slices.Clone(m.draining)
	slices.SortFunc(sorted, func(a, b store.LeaseRef) int {
		if a.Workspace != b.Workspace {
			if a.Workspace < b.Workspace {
				return -1
			}
			return 1
		}
		if a.LeaseID < b.LeaseID {
			return -1
		}
		if a.LeaseID > b.LeaseID {
			return 1
		}
		return 0
	})
	var page []store.LeaseRef
	for _, r := range sorted {
		if (r.Workspace > after.Workspace || (r.Workspace == after.Workspace && r.LeaseID > after.LeaseID)) && len(page) < limit {
			page = append(page, r)
		}
	}
	return page, nil
}

// TestTickerDrainingDivisionAndBackup checks that a ticker ticks rank-0
// draining leases every round and rank-r leases every (r * 10)th round, across
// multiple ScanDraining pages and across multiple auditors.
func TestTickerDrainingDivisionAndBackup(t *testing.T) {
	ctx := context.Background()

	t.Run("rank_cadence_and_paging", func(t *testing.T) {
		st := &fakeTickStore{}
		ranks := map[string]int{
			"l0": 0, "l1": 1, // page 1
			"l2": 2, "l3": 3, // page 2: skipped in most rounds, which must still reach page 3
			"l4": 0, "l5": 1, // page 3
		}
		for _, id := range []string{"l0", "l1", "l2", "l3", "l4", "l5"} {
			st.draining = append(st.draining, store.LeaseRef{Workspace: "ws", LeaseID: id})
		}
		log := &fakeLog{ticks: map[string][]record.Record{}}
		clock := start
		tk, err := NewTicker(TickerConfig{
			Store: st.forMember("a"), Log: log, Region: "us-central1", Every: time.Hour, Limit: 2, Wait: time.Second,
			Clock: func() time.Time { return clock },
			Rank:  func(leaseID string) (int, int) { return ranks[leaseID], 4 },
		})
		if err != nil {
			t.Fatal(err)
		}
		for round := 1; round <= 60; round++ {
			clock = clock.Add(time.Second)
			tk.round(ctx)
			for id, r := range ranks {
				want := round
				if r > 0 {
					want = round / (10 * r)
				}
				if got := len(log.ticks[id]); got != want {
					t.Fatalf("after round %d, lease %s (rank %d): %d ticks, want %d", round, id, r, got, want)
				}
			}
		}
	})

	t.Run("same_view_two_tickers_and_broken_first", func(t *testing.T) {
		st := &fakeTickStore{}
		for i := range 20 {
			st.draining = append(st.draining, store.LeaseRef{Workspace: "ws", LeaseID: fmt.Sprintf("lease-%02d", i)})
		}
		v := auditorView("a:1", "b:1")
		logA := &fakeLog{ticks: map[string][]record.Record{}}
		logB := &fakeLog{ticks: map[string][]record.Record{}}
		clock := start
		newTK := func(addr string, log *fakeLog) *Ticker {
			tk, err := NewTicker(TickerConfig{
				Store: st.forMember(addr), Log: log, Region: "us-central1", Every: time.Hour, Limit: 5, Wait: time.Second,
				Clock: func() time.Time { return clock },
				Rank:  func(leaseID string) (int, int) { return v.Rank(ring.AuditorRole, addr, leaseID) },
			})
			if err != nil {
				t.Fatal(err)
			}
			return tk
		}
		ta, tb := newTK("a:1", logA), newTK("b:1", logB)
		// Rounds 1..9: each lease is ticked only by its rank-0 ticker.
		for range 9 {
			clock = clock.Add(time.Second)
			ta.round(ctx)
			tb.round(ctx)
		}
		var aFirst, bFirst []string
		for _, ref := range st.draining {
			na, nb := len(logA.ticks[ref.LeaseID]), len(logB.ticks[ref.LeaseID])
			rA, _ := v.Rank(ring.AuditorRole, "a:1", ref.LeaseID)
			if rA == 0 {
				aFirst = append(aFirst, ref.LeaseID)
				if na != 9 || nb != 0 {
					t.Fatalf("%s (a is rank 0): a=%d b=%d, want 9 and 0", ref.LeaseID, na, nb)
				}
			} else {
				bFirst = append(bFirst, ref.LeaseID)
				if na != 0 || nb != 9 {
					t.Fatalf("%s (b is rank 0): a=%d b=%d, want 0 and 9", ref.LeaseID, na, nb)
				}
			}
		}
		if len(aFirst) == 0 || len(bFirst) == 0 {
			t.Fatalf("leases not split across tickers: a=%d b=%d", len(aFirst), len(bFirst))
		}
		// Now a's ticker breaks and stops running; b continues through round 20
		// and ticks a's leases on rounds 10 and 20 (a tenth of the rate).
		for range 11 {
			clock = clock.Add(time.Second)
			tb.round(ctx)
		}
		for _, id := range aFirst {
			if got := len(logB.ticks[id]); got != 2 {
				t.Fatalf("broken a's lease %s ticked by backup b %d times in 20 rounds, want 2", id, got)
			}
		}
		for _, id := range bFirst {
			if got := len(logB.ticks[id]); got != 20 {
				t.Fatalf("b's own lease %s ticked %d times in 20 rounds, want 20", id, got)
			}
		}
	})

	t.Run("zero_of_falls_back_to_every_round", func(t *testing.T) {
		st := &fakeTickStore{draining: []store.LeaseRef{{Workspace: "ws", LeaseID: "l0"}}}
		log := &fakeLog{ticks: map[string][]record.Record{}}
		tk, err := NewTicker(TickerConfig{
			Store: st.forMember("a"), Log: log, Region: "us-central1", Every: time.Hour, Limit: 5, Wait: time.Second,
			Clock: func() time.Time { return start },
			Rank:  func(string) (int, int) { return 0, 0 },
		})
		if err != nil {
			t.Fatal(err)
		}
		tk.round(ctx)
		if got := len(log.ticks["l0"]); got != 1 {
			t.Fatalf("of=0 ticked %d times on round 1, want 1", got)
		}
	})
}

// TestTickerExpiredDivisionAndTakeOver checks expired-lease draining division:
// rank r marks once expiry is r*10s past ScanExpired's cutoff (conditional on
// the read expiry), split views still drain at 10s, a page full of leases
// belonging to others does not hide this process's own, and negative Skew is
// refused.
func TestTickerExpiredDivisionAndTakeOver(t *testing.T) {
	ctx := context.Background()
	const skew = 2 * time.Second

	t.Run("negative_skew_refused", func(t *testing.T) {
		if _, err := NewTicker(TickerConfig{
			Store: (&fakeTickStore{}).forMember("a"), Log: leaseLogFunc(nil), Region: "us-central1", Every: time.Second, Limit: 1,
			Wait: time.Second, Skew: -time.Second,
		}); err == nil {
			t.Fatal("negative Skew was accepted")
		}
	})

	t.Run("rank_delays_past_cutoff_and_conditional_expiry", func(t *testing.T) {
		for _, tc := range []struct {
			rank int
			wait time.Duration
		}{
			{0, 0},
			{1, 10 * time.Second},
			{2, 20 * time.Second},
		} {
			ref := store.LeaseRef{Workspace: "ws", LeaseID: "lease-1"}
			st := &fakeTickStore{skew: skew, open: []store.Expired{{Ref: ref, Expiry: start}}}
			clock := start.Add(skew)
			tk, err := NewTicker(TickerConfig{
				Store: st.forMember("a"), Log: leaseLogFunc(nil), Region: "us-central1", Every: time.Hour, Limit: 10,
				Wait: time.Second, Skew: skew, Clock: func() time.Time { return clock },
				Rank: func(string) (int, int) { return tc.rank, 3 },
			})
			if err != nil {
				t.Fatal(err)
			}
			if tc.wait > 0 {
				clock = start.Add(skew + tc.wait - time.Nanosecond)
				tk.round(ctx)
				if len(st.markCalls) != 0 || len(st.open) != 1 {
					t.Fatalf("rank %d marked early at %v: calls=%+v", tc.rank, clock.Sub(start), st.markCalls)
				}
			}
			clock = start.Add(skew + tc.wait)
			tk.round(ctx)
			if len(st.markCalls) != 1 || !st.markCalls[0].marked || !st.markCalls[0].readExpiry.Equal(start) {
				t.Fatalf("rank %d at %v: calls=%+v, want 1 mark conditional on %v", tc.rank, clock.Sub(start), st.markCalls, start)
			}
		}

		// Conditional on read expiry: if the lease's expiry changed, the mark
		// still sends the expiry that was read and leaves a renewed lease open.
		ref := store.LeaseRef{Workspace: "ws", LeaseID: "renewed"}
		st := &fakeTickStore{skew: skew, open: []store.Expired{{Ref: ref, Expiry: start}}}
		renewedStore := &renewOnMark{fakeTickStore: st, newExpiry: start.Add(time.Minute)}
		clock := start.Add(skew + 10*time.Second)
		tk, err := NewTicker(TickerConfig{
			Store: renewedStore, Log: leaseLogFunc(nil), Region: "us-central1", Every: time.Hour, Limit: 10,
			Wait: time.Second, Skew: skew, Clock: func() time.Time { return clock },
			Rank: func(string) (int, int) { return 1, 2 },
		})
		if err != nil {
			t.Fatal(err)
		}
		tk.round(ctx)
		if len(st.markCalls) != 1 || st.markCalls[0].marked || !st.markCalls[0].readExpiry.Equal(start) || len(st.open) != 1 {
			t.Fatalf("renewed lease: calls=%+v open=%+v", st.markCalls, st.open)
		}
	})

	t.Run("same_view_no_duplicate_mark", func(t *testing.T) {
		st := &fakeTickStore{skew: skew}
		for i := range 20 {
			st.open = append(st.open, store.Expired{
				Ref:    store.LeaseRef{Workspace: "ws", LeaseID: fmt.Sprintf("lease-%02d", i)},
				Expiry: start,
			})
		}
		v := auditorView("a:1", "b:1")
		clock := start.Add(skew)
		newTK := func(addr string) *Ticker {
			tk, err := NewTicker(TickerConfig{
				Store: st.forMember(addr), Log: leaseLogFunc(nil), Region: "us-central1", Every: time.Hour, Limit: 20,
				Wait: time.Second, Skew: skew, Clock: func() time.Time { return clock },
				Rank: func(leaseID string) (int, int) { return v.Rank(ring.AuditorRole, addr, leaseID) },
			})
			if err != nil {
				t.Fatal(err)
			}
			return tk
		}
		newTK("a:1").round(ctx)
		newTK("b:1").round(ctx)
		if len(st.open) != 0 || len(st.markCalls) != 20 {
			t.Fatalf("open=%d markCalls=%d, want 0 and 20", len(st.open), len(st.markCalls))
		}
		by := map[string]int{}
		for _, c := range st.markCalls {
			want := "a:1"
			if r, _ := v.Rank(ring.AuditorRole, "a:1", c.ref.LeaseID); r != 0 {
				want = "b:1"
			}
			if c.by != want {
				t.Fatalf("lease %s marked by %s, want %s", c.ref.LeaseID, c.by, want)
			}
			by[c.by]++
		}
		if by["a:1"] == 0 || by["b:1"] == 0 {
			t.Fatalf("expired marks not divided: %v", by)
		}
	})

	t.Run("split_view_takeover", func(t *testing.T) {
		ref := store.LeaseRef{Workspace: "ws", LeaseID: "lease-1"}
		st := &fakeTickStore{skew: skew, open: []store.Expired{{Ref: ref, Expiry: start}}}
		clock := start.Add(skew)
		newTK := func(addr string) *Ticker {
			tk, err := NewTicker(TickerConfig{
				Store: st.forMember(addr), Log: leaseLogFunc(nil), Region: "us-central1", Every: time.Hour, Limit: 10,
				Wait: time.Second, Skew: skew, Clock: func() time.Time { return clock },
				Rank: func(string) (int, int) { return 1, 2 },
			})
			if err != nil {
				t.Fatal(err)
			}
			return tk
		}
		ta, tb := newTK("a:1"), newTK("b:1")
		ta.round(ctx)
		tb.round(ctx)
		clock = start.Add(skew + 10*time.Second - time.Nanosecond)
		ta.round(ctx)
		tb.round(ctx)
		if len(st.open) != 1 || len(st.markCalls) != 0 {
			t.Fatalf("marked before 10s takeover: open=%d calls=%+v", len(st.open), st.markCalls)
		}
		clock = start.Add(skew + 10*time.Second)
		ta.round(ctx)
		tb.round(ctx)
		if len(st.open) != 0 {
			t.Fatal("expired lease not marked at 10s takeover")
		}
	})

	t.Run("page_full_of_others_does_not_hide_own", func(t *testing.T) {
		st := &fakeTickStore{skew: skew}
		// 5 leases of others with older expiry than 3 leases of this process.
		// Limit is 2 and of is 2, so the first scan asks for 4 rows (all others),
		// then doubles to 8 rows and finds this process's own leases, stopping at
		// Limit (2) marks in the round.
		for i := range 5 {
			st.open = append(st.open, store.Expired{
				Ref:    store.LeaseRef{Workspace: "ws", LeaseID: fmt.Sprintf("other-%d", i)},
				Expiry: start,
			})
		}
		for i := range 3 {
			st.open = append(st.open, store.Expired{
				Ref:    store.LeaseRef{Workspace: "ws", LeaseID: fmt.Sprintf("mine-%d", i)},
				Expiry: start.Add(time.Millisecond),
			})
		}
		clock := start.Add(skew + time.Millisecond)
		tk, err := NewTicker(TickerConfig{
			Store: st.forMember("a"), Log: leaseLogFunc(nil), Region: "us-central1", Every: time.Hour, Limit: 2,
			Wait: time.Second, Skew: skew, Clock: func() time.Time { return clock },
			Rank: func(leaseID string) (int, int) {
				if len(leaseID) >= 4 && leaseID[:4] == "mine" {
					return 0, 2
				}
				return 1, 2
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		tk.round(ctx)
		if !slices.Equal(st.scanLimits, []int{4, 8}) {
			t.Fatalf("scan limits = %v, want [4 8]", st.scanLimits)
		}
		if len(st.markCalls) != 2 || st.markCalls[0].ref.LeaseID != "mine-0" || st.markCalls[1].ref.LeaseID != "mine-1" {
			t.Fatalf("marked %+v, want mine-0 and mine-1", st.markCalls)
		}
		// Next round marks mine-2 and leaves the 5 others untouched.
		tk.round(ctx)
		if len(st.markCalls) != 3 || st.markCalls[2].ref.LeaseID != "mine-2" || len(st.open) != 5 {
			t.Fatalf("after second round: calls=%+v open=%d", st.markCalls, len(st.open))
		}
	})
}

type renewOnMark struct {
	*fakeTickStore
	newExpiry time.Time
}

func (r *renewOnMark) ScanExpired(ctx context.Context, now time.Time, limit int) ([]store.Expired, time.Time, error) {
	return r.fakeTickStore.forMember("a").ScanExpired(ctx, now, limit)
}

func (r *renewOnMark) ScanDraining(ctx context.Context, region string, after store.LeaseRef, limit int) ([]store.LeaseRef, error) {
	return r.fakeTickStore.forMember("a").ScanDraining(ctx, region, after, limit)
}

func (r *renewOnMark) AuditorMarkDraining(ctx context.Context, ref store.LeaseRef, readExpiry time.Time) (bool, time.Time, error) {
	// Simulate the owner renewing the lease after ScanExpired read it.
	r.mu.Lock()
	for i := range r.open {
		if r.open[i].Ref == ref {
			r.open[i].Expiry = r.newExpiry
		}
	}
	r.mu.Unlock()
	return r.fakeTickStore.forMember("a").AuditorMarkDraining(ctx, ref, readExpiry)
}
