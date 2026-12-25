package auditor

import (
	"context"
	"fmt"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

const (
	// DefaultRetireEvery is how often the auditor sweeps closed leases not yet
	// retired when Config.RetireEvery is 0 (docs/design/fast-admission-terminals.md,
	// section 4.1).
	DefaultRetireEvery = time.Minute
	// DefaultRetireLimit bounds the closed leases one ScanUnretired page reads
	// when Config.RetireLimit is 0.
	DefaultRetireLimit = 100
)

// RetireCounts counts what retirement sweeps did to the closed leases not yet
// retired that they listed.
type RetireCounts struct {
	Sweeps       int
	Listed       int
	Retired      int
	PendingPack  int
	OpenRow      int
	Skipped      int
	Failed       int
	Overdue      int
	LeftToOthers int
}

// keptLeaseSubject is the alert subject for a closed lease kept past
// DrainOverdue by an open authorization row: it names the lease and the row,
// and never a workspace.
func keptLeaseSubject(leaseID, authID string) string {
	return fmt.Sprintf("%s kept by open row %s", leaseID, authID)
}

// RetireCounts returns the cumulative counts across every retirement sweep
// this runtime has run.
func (rt *Runtime) RetireCounts() RetireCounts {
	rt.retireMu.Lock()
	defer rt.retireMu.Unlock()
	return rt.retireTotal
}

// retireNow returns the retirement sweep's clock reading: cfg.RetireClock
// when set, else cfg.Clock.
func (rt *Runtime) retireNow() time.Time {
	if rt.cfg.RetireClock != nil {
		return rt.cfg.RetireClock()
	}
	return rt.cfg.Clock()
}

// runRetire checks on each wake whether RetireEvery has passed on retireNow
// and runs the retirement sweep when it has, until ctx ends.
func (rt *Runtime) runRetire(ctx context.Context) {
	ch := rt.cfg.RetireTick
	if ch == nil {
		t := time.NewTicker(min(rt.cfg.RetireEvery, time.Second))
		defer t.Stop()
		ch = t.C
	}
	for {
		select {
		case <-ctx.Done():
			return
		case _, ok := <-ch:
			if !ok {
				// A closed RetireTick wakes the loop no more: it waits for
				// ctx alone rather than spinning on the closed channel.
				ch = nil
				continue
			}
			rt.retireIfDue(ctx)
		}
	}
}

// retireIfDue runs one retirement sweep if no sweep has run yet, if
// RetireEvery has passed on retireNow since the last sweep began, or if the
// clock moved back. It returns the sweep's counts and whether it ran.
func (rt *Runtime) retireIfDue(ctx context.Context) (RetireCounts, bool) {
	now := rt.retireNow()
	rt.retireMu.Lock()
	due := rt.retireLast.IsZero() || now.Sub(rt.retireLast) >= rt.cfg.RetireEvery || now.Before(rt.retireLast)
	if due {
		rt.retireLast = now
	}
	rt.retireMu.Unlock()
	if !due {
		return RetireCounts{}, false
	}
	counts, _ := rt.sweepRetire(ctx)
	return counts, true
}

// sweepRetire pages through closed leases not yet retired and tries to retire
// each due to this process in its own transaction. When Config.RetireRank is
// set, every sweep still lists every page, tries place 0 on each sweep and
// place r on every (r * 10)th (turn), and leaves the rest to others while
// keeping them in seen so their overdue alerts are not forgotten. Nil
// RetireRank tries every listed lease. One lease's error is counted and does not stop the
// others' turn. A closed lease still kept by an open row past its closed_at
// plus DrainOverdue raises AlertRetireOverdue once per lease, naming the lease
// and the authorization id of the row that keeps it. It returns the sweep's
// counts and whether it read every page without error or cancellation.
func (rt *Runtime) sweepRetire(ctx context.Context) (RetireCounts, bool) {
	rt.retireMu.Lock()
	rt.retireSweeps++
	sweep := rt.retireSweeps
	rt.retireMu.Unlock()
	counts := RetireCounts{Sweeps: 1}
	seen := map[string]bool{}
	var after store.LeaseRef
	complete := false
	for ctx.Err() == nil {
		page, err := rt.cfg.Store.ScanUnretired(ctx, after, rt.cfg.RetireLimit)
		if err != nil {
			break
		}
		for _, ref := range page {
			if ctx.Err() != nil {
				break
			}
			counts.Listed++
			rank, _ := rankOf(rt.cfg.RetireRank, ref.LeaseID)
			if !turn(rank, sweep) {
				counts.LeftToOthers++
				seen[ref.LeaseID] = true
				continue
			}
			got, err := rt.cfg.Store.RetireLease(ctx, ref)
			if err != nil {
				counts.Failed++
				seen[ref.LeaseID] = true
				continue
			}
			switch got.Outcome {
			case store.RetireRetired:
				counts.Retired++
			case store.RetirePendingPack:
				counts.PendingPack++
				seen[ref.LeaseID] = true
			case store.RetireOpenRow:
				counts.OpenRow++
				seen[ref.LeaseID] = true
				if rt.cfg.DrainOverdue > 0 && !got.ClosedAt.IsZero() &&
					!rt.retireNow().Before(got.ClosedAt.Add(rt.cfg.DrainOverdue)) {
					rt.retireMu.Lock()
					already := rt.retireTold[ref.LeaseID]
					if !already {
						rt.retireTold[ref.LeaseID] = true
					}
					rt.retireMu.Unlock()
					if !already {
						counts.Overdue++
						rt.cfg.Alert(keptLeaseSubject(ref.LeaseID, got.OpenAuthorizationID), AlertRetireOverdue)
					}
				}
			default:
				counts.Skipped++
			}
		}
		if len(page) < rt.cfg.RetireLimit {
			complete = ctx.Err() == nil
			break
		}
		after = page[len(page)-1]
	}
	rt.retireMu.Lock()
	if complete {
		for id := range rt.retireTold {
			if !seen[id] {
				delete(rt.retireTold, id)
			}
		}
	}
	rt.retireTotal.Sweeps += counts.Sweeps
	rt.retireTotal.Listed += counts.Listed
	rt.retireTotal.Retired += counts.Retired
	rt.retireTotal.PendingPack += counts.PendingPack
	rt.retireTotal.OpenRow += counts.OpenRow
	rt.retireTotal.Skipped += counts.Skipped
	rt.retireTotal.Failed += counts.Failed
	rt.retireTotal.Overdue += counts.Overdue
	rt.retireTotal.LeftToOthers += counts.LeftToOthers
	rt.retireMu.Unlock()
	if complete || counts.Listed > 0 {
		rt.journal.logf("auditor: retire sweep: listed=%d retired=%d pending_pack=%d open_row=%d skipped=%d failed=%d overdue=%d left_to_others=%d complete=%t",
			counts.Listed, counts.Retired, counts.PendingPack, counts.OpenRow, counts.Skipped, counts.Failed, counts.Overdue, counts.LeftToOthers, complete)
	}
	return counts, complete
}
