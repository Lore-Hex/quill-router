package auditor

import (
	"context"
	"encoding/json"
	"maps"
	"slices"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// RecordWait is how long a pack's winner waits for its full record to be staged,
// from when a sweep first saw the pack, before it goes to tr_lease_quarantine and
// the pack goes on without it (docs/design/fast-admission-terminals.md, section
// 4.3). A process that starts anew counts anew, which only waits longer.
const RecordWait = 10 * time.Minute

// missing quarantines the winners of a pack whose record is still not staged,
// and has done with them: their way back is repair. It reports whether none of
// them is left, as one is whose record was staged since.
func (p *Pending) missing(ctx context.Context, ref store.LeaseRef, version int64, winners []winnerWork, work *packWork) (bool, error) {
	every := true
	for some := range slices.Chunk(winners, store.MaxRepair) {
		unstaged := make([]store.UnstagedWinner, len(some))
		for i, w := range some {
			unstaged[i] = store.UnstagedWinner{Winner: w.Winner, Digest: w.work.Digest}
		}
		kept, err := p.cfg.Store.QuarantineUnstaged(ctx, ref, version, unstaged)
		if err != nil {
			return false, err
		}
		every = every && len(kept) == len(some)
		for _, id := range kept {
			work.rows[id], work.done[id] = true, true
		}
		p.settles.add(settleTally{missing: len(kept)})
	}
	return every, nil
}

// repair finishes the winners that went to tr_lease_quarantine for want of their
// record and whose record is staged now, as their packs would have been: each
// one's outcome is published and its records are written, and then a settle's
// rows are, in the commit that takes it out of the table. One whose record does
// not match its row stays there for that, for a person. One whose lease has
// retired is taken out with nothing written: no open row names that lease, so
// the winner's was Python's to write, and is written. Any other waits, and a
// person is told of it each time.
func (p *Pending) repair(ctx context.Context) {
	waiting, after := map[string]bool{}, ""
	for ctx.Err() == nil {
		page, err := p.cfg.Store.ReadQuarantine(ctx, after, store.MaxRepair)
		if err != nil {
			p.logf("auditor: the quarantined settles cannot be read: %s", errorClass(err))
			return
		}
		byLease, refs := map[store.LeaseRef][]winnerWork{}, []store.LeaseRef{}
		for _, e := range page {
			if after = e.ID; e.Reason != store.QuarantineMissing {
				continue
			}
			waiting[e.ID] = true
			w, ok := readWork(e.Winner)
			if !ok || !w.staged() {
				p.cfg.Alert(e.ID, AlertUnreadableWork)
				continue
			}
			if byLease[e.Ref] == nil {
				refs = append(refs, e.Ref)
			}
			byLease[e.Ref] = append(byLease[e.Ref], w)
		}
		for _, ref := range refs {
			done, err := p.repairLease(ctx, ref, byLease[ref])
			if err != nil {
				p.logf("auditor: the quarantined settles of lease %s cannot be finished: %s", ref.LeaseID, errorClass(err))
			}
			for _, id := range done {
				delete(waiting, id)
			}
		}
		if err := p.clearRetired(ctx, refs, byLease, waiting); err != nil {
			p.logf("auditor: the retired leases' quarantined settles cannot be cleared: %s", errorClass(err))
		}
		if len(page) < store.MaxRepair {
			break
		}
	}
	t := settleTally{waiting: len(waiting)}
	for _, id := range slices.Sorted(maps.Keys(waiting)) {
		if !p.settles.tellOf(id + " reason=" + store.QuarantineMissing) {
			t.untold++
		}
	}
	p.settles.add(t)
	// What is known of one that is finished, or that a person took out, goes.
	maps.DeleteFunc(p.repairs.rows, func(id string, _ bool) bool { return !waiting[id] })
	maps.DeleteFunc(p.repairs.done, func(id string, _ bool) bool { return !waiting[id] })
	maps.DeleteFunc(p.repairs.refused, func(id string, _ int64) bool { return !waiting[id] })
}

// repairLease finishes those of a lease's quarantined winners whose record is
// staged, and returns their ids.
func (p *Pending) repairLease(ctx context.Context, ref store.LeaseRef, winners []winnerWork) (ids []string, err error) {
	err = p.inGroups(ctx, winners, func(group []winnerWork) error {
		found := slices.DeleteFunc(slices.Clone(group), func(w winnerWork) bool { return !w.found })
		// Recorded first: the commit that writes a settle's rows takes it out of
		// the table, and nothing comes back to it after.
		if err := p.record(ctx, ref, slices.DeleteFunc(slices.Clone(found), func(w winnerWork) bool {
			return p.repairs.done[w.AuthorizationID]
		}), p.repairs); err != nil {
			return err
		}
		if err := p.settles.write(ctx, ref, found, p.repairs); err != nil {
			return err
		}
		finished := slices.DeleteFunc(found, func(w winnerWork) bool {
			return w.Kind == "settle" && !p.repairs.rows[w.AuthorizationID]
		})
		done := make([]string, len(finished))
		for i, w := range finished {
			done[i] = w.AuthorizationID
		}
		// A reap's, whose rows are Python's, and the load generator's, which has
		// none, are taken out here.
		if err := p.cfg.Store.ClearMissing(ctx, done); err != nil {
			return err
		}
		// Their staged records go once the lease retires: their pack can be worked again.
		ids = append(ids, done...)
		p.settles.add(settleTally{repaired: len(done)})
		return nil
	})
	for _, id := range p.repairs.unbound {
		p.cfg.Alert(id, AlertNoBootBinding)
	}
	p.repairs.unbound = nil
	return ids, err
}

// clearRetired takes out the waiting winners of those leases that have retired.
func (p *Pending) clearRetired(ctx context.Context, refs []store.LeaseRef, winners map[store.LeaseRef][]winnerWork,
	waiting map[string]bool) error {
	refs = slices.DeleteFunc(slices.Clone(refs), func(ref store.LeaseRef) bool {
		return !slices.ContainsFunc(winners[ref], func(w winnerWork) bool { return waiting[w.AuthorizationID] })
	})
	retired, err := p.cfg.Store.Retired(ctx, refs)
	if err != nil {
		return err
	}
	var ids []string
	for _, ref := range refs {
		for _, w := range winners[ref] {
			if retired[ref] && waiting[w.AuthorizationID] {
				ids = append(ids, w.AuthorizationID)
			}
		}
	}
	if err := p.cfg.Store.ClearMissing(ctx, ids); err != nil {
		return err
	}
	for _, id := range ids {
		delete(waiting, id)
	}
	p.settles.add(settleTally{retired: len(ids)})
	return nil
}

// readWork reads a winner's pending work, and reports whether it can be done as
// it is.
func readWork(w store.Winner) (winnerWork, bool) {
	ww := winnerWork{Winner: w, outcome: outcomes[w.Kind]}
	err := json.Unmarshal(w.Work, &ww.work)
	return ww, err == nil && ww.work.V == 1 && ww.outcome != "" && (!ww.staged() || len(ww.work.Digest) > 0)
}
