package auditor

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"slices"
	"sync"
	"time"
	"unicode/utf8"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// PendingStore is what the pending work reads and writes in Spanner;
// *store.Store has it.
type PendingStore interface {
	PendingPacks(ctx context.Context, after store.PendingPack, limit int) ([]store.PendingPack, error)
	LoadWinners(ctx context.Context, ref store.LeaseRef) ([]store.Pack, time.Time, error)
	ReadStagedBatch(ctx context.Context, keys ...store.StagedKey) ([]store.StagedRecord, error)
	ReadStagedUpTo(ctx context.Context, size int, keys ...store.StagedKey) ([]store.StagedRecord, bool, error)
	WriteRecords(ctx context.Context, records []store.LeaseRecord) error
	MarkPackDone(ctx context.Context, ref store.LeaseRef, version int64) (bool, error)
	DropStaged(ctx context.Context, keys ...store.StagedKey) error
	RetiredStaged(ctx context.Context, limit int) ([]store.StagedKey, error)
}

// PendingConfig is the pending work's.
type PendingConfig struct {
	Store   PendingStore
	Records RecordLog
	// Every is how often the sweep reads the packs whose work is not done,
	// Limit packs a read; Wait bounds an outcome's publish.
	Every time.Duration
	Limit int
	Wait  time.Duration
	// Alert tells a person of a winner whose work cannot be done as it is, of one
	// recorded with no boot binding, and of a pack whose work has been pending
	// longer than Overdue (AlertPendingWorkOverdue), and again each hour that it
	// is, counted from when the sweep first saw it, since a pack carries no time of
	// its own; 0 tells no one. Clock is the sweep's; nil is the wall clock.
	Alert   func(authorization, what string)
	Overdue time.Duration
	Clock   func() time.Time
	// Workers is how many leases' packs a sweep works at once, each
	// lease's packs by one worker at a time, in the order the sweep read
	// them; 0 is DefaultPendingWorkers.
	Workers int
	// DropEvery is how often, at most, a sweep drops the staged records of
	// leases that have retired or gone (store.RetiredStaged), timed by
	// Clock and multiplied by the number of members Rank reports; 0 is
	// DefaultDropEvery.
	DropEvery time.Duration
	// Rank is this process's place (0 is first) for a lease among the live,
	// serving auditor members and how many such members there are; it may be
	// called with an empty lease ID when only the member count is needed.
	// Nil works every lease at once and drops retired staged records every
	// DropEvery.
	Rank func(leaseID string) (rank, of int)
	// TakeOver is how long past when this process first saw a lease's oldest
	// pending pack each next rank waits before working the lease's packs;
	// 0 is DefaultTakeOver.
	TakeOver time.Duration
	// Settles, unless nil, has the work write the rows of the settles whose
	// authorization is marked (settleWriter). Nil leaves every settle's to
	// Python, and is right only while no authorization is marked.
	Settles *SettleRowsConfig

	// The tests' own: each Store call's deadline (StoreDeadline), where
	// the sweep's lines go (the standard logger) and where its calls are
	// noted under way (processCalls), each its default when zero.
	deadline time.Duration
	logf     func(format string, args ...any)
	calls    *inFlight
}

// DefaultPendingWorkers is how many leases' packs a sweep works at once
// when PendingConfig.Workers is 0. A pack's work is Spanner calls and
// outcome publishes, each waited on, so one worker at a time did some
// seventy to a hundred packs a minute on 2026-11-04, while a thousand
// settles a second made three hundred. Eight on each of two members
// cleared the backlog in two minutes rather than twenty-five, but burst
// into Spanner beside the live settles: high-priority CPU went from 33% to
// 47%, and settles that failed and were tried again from 172 to 13,245
// (2026-11-04). Two, with the staged records read a pack at once, keep up
// with the settles while spreading the work out.
const DefaultPendingWorkers = 2

// DefaultDropEvery is how often, at most, the sweep drops retired leases'
// staged records when PendingConfig.DropEvery is 0. The scan for them is a
// join over every staged record, which costs more as the stage fills:
// every five seconds on two members, it took 6.5 to 9.4 Spanner
// CPU-seconds a minute at a thousand settles a second (2026-11-04). What
// it drops nothing needs, so dropping it a minute later costs only the
// rows' room.
const DefaultDropEvery = time.Minute

// DefaultTakeOver is how long each next rank waits after first seeing a
// lease's oldest pending pack before taking over its work when
// PendingConfig.TakeOver is 0.
const DefaultTakeOver = 2 * time.Minute

// Pending does the winners' pending work (§4.8, §4.9): for each pack whose
// work is not done, every winner's outcome is published to the record topic,
// and then its records are written: a settle's or a reap's generation and
// activity records from its staged full record, a refund's or a release's
// disposition record. Then the pack is marked done, and its winners' staged
// records are dropped. A pack whose work cannot be done yet, a staged record
// not there or a write that failed, waits for the next sweep, and holds up
// none after it. A staged record no pack drops, such as one a crash left
// between a mark and its drop, goes once its lease retires, at a sweep at
// most DropEvery times the member count later. Every write is idempotent on
// its authorization, and an outcome published twice is the same message, so
// members that sweep at once, or a sweep after a crash, do no harm; members
// that mark one lease's packs at once queue for the lease's locks in Spanner
// rather than abort one another (store.MarkPackDone). Packs share no winner,
// so a sweep works several leases' packs at once (Workers); a lease's own
// packs it works one at a time, in commit order, as one sweep did all of
// them. When Rank is set, every sweep still reads every page, remembers when
// it first saw each pack and tells of overdue packs as before, but works a
// lease only at rank 0 or once the oldest pack this sweep read for the lease
// was first seen by this process at least rank * TakeOver ago.
//
// Only the sweep's goroutine reads and writes firstSaw, told and dropped;
// its workers write under, each the packs of the leases that it works.
type Pending struct {
	cfg PendingConfig
	// firstSaw is when each pack whose work is not done was first seen,
	// and told when its being overdue was last told; packs done are
	// forgotten at the next sweep.
	firstSaw map[string]time.Time
	told     map[string]time.Time
	// dropped is when a sweep last began dropping retired leases' staged
	// records; zero before the first.
	dropped time.Time
	// under is, of each pack whose work is not done, the packWork that is; one
	// done by another member is forgotten with told's.
	under sync.Map
	// settles writes the marked settles' rows; nil if they are Python's.
	settles *settleWriter
	logf    func(format string, args ...any)
	j       *journal
}

// NewPending is the pending work with its configuration.
func NewPending(cfg PendingConfig) (*Pending, error) {
	if cfg.Store == nil || cfg.Records == nil || cfg.Every <= 0 || cfg.Limit < 1 || cfg.Wait <= 0 || cfg.Alert == nil ||
		cfg.Overdue < 0 || cfg.Workers < 0 || cfg.DropEvery < 0 || cfg.TakeOver < 0 {
		return nil, errors.New("auditor: pending work needs a store, the record topic, an interval, a page size, " +
			"a publish wait, someone to tell, a non-negative overdue allowance, a non-negative number of workers, " +
			"a non-negative drop interval and a non-negative take-over allowance")
	}
	if cfg.Clock == nil {
		cfg.Clock = time.Now
	}
	cfg.Workers = cmp.Or(cfg.Workers, DefaultPendingWorkers)
	cfg.DropEvery = cmp.Or(cfg.DropEvery, DefaultDropEvery)
	cfg.TakeOver = cmp.Or(cfg.TakeOver, DefaultTakeOver)
	// The workers tell from their own goroutines and the sweep from its;
	// whoever is told still hears one alert at a time, as from one sweep.
	var telling sync.Mutex
	alert := cfg.Alert
	cfg.Alert = func(subject, what string) {
		telling.Lock()
		defer telling.Unlock()
		alert(subject, what)
	}
	b := bound{d: cmp.Or(cfg.deadline, StoreDeadline), j: newJournal(cfg.logf), calls: cmp.Or(cfg.calls, processCalls)}
	cfg.Store = boundPendingStore{s: cfg.Store, bound: b}
	p := &Pending{cfg: cfg, firstSaw: map[string]time.Time{}, told: map[string]time.Time{}, logf: cfg.logf, j: b.j}
	if p.logf == nil {
		p.logf = log.Printf
	}
	if cfg.Settles != nil {
		w, err := newSettleWriter(*cfg.Settles, b, cfg.Alert, p.logf, cfg.Clock)
		if err != nil {
			return nil, err
		}
		p.settles = w
	}
	return p, nil
}

// Run sweeps every Every until ctx ends.
func (p *Pending) Run(ctx context.Context) error {
	t := time.NewTicker(p.cfg.Every)
	defer t.Stop()
	for {
		p.sweep(ctx)
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-t.C:
		}
	}
}

// rankOf returns this process's place for leaseID and the member count,
// defaulting to (0, 1) when rank is nil or reports no member.
func rankOf(rank func(string) (int, int), leaseID string) (int, int) {
	if rank == nil {
		return 0, 1
	}
	r, of := rank(leaseID)
	if of <= 0 || r < 0 {
		return 0, 1
	}
	return r, of
}

// sweep does the work of every pack due to this process, then drops the
// staged records of leases that have retired, at the first sweep and then
// once DropEvery times the member count has passed since the last drop began,
// whether or not it finished: a scan that failed waits as one that did not.
// A clock that went back drops at once rather than wait for it to come round
// again.
func (p *Pending) sweep(ctx context.Context) {
	p.sweepPacks(ctx)
	if p.settles != nil {
		if line := p.settles.take().line(); line != "" {
			p.logf("%s", line)
		}
	}
	now := p.cfg.Clock()
	_, of := rankOf(p.cfg.Rank, "")
	if p.dropped.IsZero() || now.Before(p.dropped) || now.Sub(p.dropped)/p.cfg.DropEvery >= time.Duration(of) {
		p.dropped = now
		p.dropRetired(ctx)
	}
}

// sweepPacks does the work of every pack not done, a page at a time. A
// lease's packs the sweep reads together, on a page and on from the page
// before when the lease ran on from it, are one lease's work: its packs
// read once, and worked in the order the sweep read them. Workers work at
// most Workers leases at once and never one lease twice at once, while
// the sweep reads on; it returns once every one of them is done. The
// packs come in key order, so a lease's are read together.
func (p *Pending) sweepPacks(ctx context.Context) {
	var after store.PendingPack
	seen := map[string]time.Time{}
	complete := false
	var held leaseWork
	w := &leaseWorkers{slots: make(chan struct{}, p.cfg.Workers), running: map[store.LeaseRef]chan struct{}{}}
	defer func() {
		// Only a sweep that read every page says which packs are gone:
		// one that ended early, a read failed or ctx ended, keeps what it
		// knew of the packs it did not reach.
		if !complete {
			for k, t := range p.firstSaw {
				if _, ok := seen[k]; !ok {
					seen[k] = t
				}
			}
		}
		p.firstSaw = seen
		for k := range p.told {
			if _, ok := seen[k]; !ok {
				delete(p.told, k)
			}
		}
		p.under.Range(func(k, _ any) bool {
			if _, ok := seen[k.(string)]; !ok {
				p.under.Delete(k)
			}
			return true
		})
	}()
	defer w.wg.Wait()
	for ctx.Err() == nil {
		page, err := p.cfg.Store.PendingPacks(ctx, after, p.cfg.Limit)
		if err != nil {
			break
		}
		// A pack is first seen when its page is read, not when the sweep
		// began: a sweep's earlier pages can take long.
		now := p.cfg.Clock()
		for _, pp := range page {
			first := p.overdue(pp, now, seen)
			if len(held.versions) > 0 && pp.Ref != held.ref {
				if p.shouldWork(held) {
					w.start(ctx, held, p.work)
				}
				held = leaseWork{}
			}
			if len(held.versions) == 0 || first.Before(held.oldest) {
				held.oldest = first
			}
			held.ref = pp.Ref
			held.readAt = now
			held.versions = append(held.versions, pp.CommitVersion)
		}
		if len(page) < p.cfg.Limit {
			complete = ctx.Err() == nil
			break
		}
		// The page's last lease is held: the next page may carry it on.
		after = page[len(page)-1]
	}
	if len(held.versions) > 0 && p.shouldWork(held) {
		w.start(ctx, held, p.work)
	}
}

// leaseWork is a lease's packs a sweep read together, by commit version,
// in the order it read them, with the earliest time this process saw any of
// them and the clock reading when the lease's last pack was read.
type leaseWork struct {
	ref      store.LeaseRef
	versions []int64
	oldest   time.Time
	readAt   time.Time
}

// shouldWork reports whether this process should work lw: always at rank 0,
// and at rank r > 0 once lw's oldest pack was first seen at least
// r * TakeOver ago.
func (p *Pending) shouldWork(lw leaseWork) bool {
	rank, _ := rankOf(p.cfg.Rank, lw.ref.LeaseID)
	if rank == 0 {
		return true
	}
	age := lw.readAt.Sub(lw.oldest)
	return age >= 0 && age/p.cfg.TakeOver >= time.Duration(rank)
}

// work does a lease's packs' work: it reads the lease's packs once, and
// does each one's in turn, a pack whose work cannot be done holding up
// none after it.
func (p *Pending) work(ctx context.Context, lw leaseWork) {
	packs, _, err := p.cfg.Store.LoadWinners(ctx, lw.ref)
	if err != nil {
		return
	}
	for _, v := range lw.versions {
		for _, pack := range packs {
			if pack.CommitVersion == v {
				_, _ = p.Do(ctx, lw.ref, pack)
			}
		}
	}
}

// leaseWorkers are a sweep's workers: slots bounds how many work at once,
// and running is each lease's latest work, closed once it is done. Only
// the sweep's goroutine starts work.
type leaseWorkers struct {
	slots   chan struct{}
	running map[store.LeaseRef]chan struct{}
	wg      sync.WaitGroup
}

// start has a worker do a lease's work once that lease's work before it
// is done and a worker is free, and starts none once ctx has ended.
func (w *leaseWorkers) start(ctx context.Context, lw leaseWork, work func(context.Context, leaseWork)) {
	if before, ok := w.running[lw.ref]; ok {
		select {
		case <-before:
		case <-ctx.Done():
			return
		}
	}
	select {
	case w.slots <- struct{}{}:
	case <-ctx.Done():
		return
	}
	done := make(chan struct{})
	w.running[lw.ref] = done
	w.wg.Add(1)
	go func() {
		defer w.wg.Done()
		defer func() { <-w.slots }()
		defer close(done)
		work(ctx, lw)
	}()
}

// packKey names a pack.
func packKey(ref store.LeaseRef, version int64) string {
	return fmt.Sprintf("%s/%s@%d", ref.Workspace, ref.LeaseID, version)
}

// overdueAgain is how long after a pack's being overdue was told it is told again.
const overdueAgain = time.Hour

// overdue records when a pack was first seen, returns that time, and tells of
// a pack pending longer than Overdue, and again each overdueAgain while it is:
// a settle whose record never comes keeps its pack there until a person has
// found it.
func (p *Pending) overdue(pp store.PendingPack, now time.Time, seen map[string]time.Time) time.Time {
	key := packKey(pp.Ref, pp.CommitVersion)
	first, ok := p.firstSaw[key]
	if !ok {
		first = now
	}
	seen[key] = first
	told, again := p.told[key]
	if p.cfg.Overdue > 0 && now.Sub(first) > p.cfg.Overdue && (!again || now.Sub(told) >= overdueAgain) {
		p.told[key] = now
		p.cfg.Alert(key, AlertPendingWorkOverdue)
	}
	return first
}

// dropRetired drops the staged records of leases that have retired or gone
// (store.RetiredStaged), a commit's worth at a time.
func (p *Pending) dropRetired(ctx context.Context) {
	for ctx.Err() == nil {
		keys, err := p.cfg.Store.RetiredStaged(ctx, stagedBatch)
		if err != nil || p.cfg.Store.DropStaged(ctx, keys...) != nil || len(keys) < stagedBatch {
			return
		}
	}
}

// outcomes are the outcomes of the winners' kinds, as answers name them.
var outcomes = map[string]string{"settle": "settled", "refund": "refunded", "reap": "reaped_snapshot",
	"release": "released"}

// OutcomeRecord is a winner's outcome as the record topic carries it
// (§4.9): the authorization, the outcome, the cost, the boot binding, and
// the digest of the winning terminal's full record, which picks it among
// the archived ones.
type OutcomeRecord struct {
	V       int    `json:"v"`
	Auth    string `json:"a"`
	Outcome string `json:"outcome"`
	Cost    int64  `json:"cost"`
	Boot    []byte `json:"boot,omitempty"`
	Digest  []byte `json:"digest,omitempty"`
}

// DispositionRecord is a refund's or a release's record (§4.9): the
// authorization, its outcome and its boot binding, which a boot-signed
// lookup checks.
type DispositionRecord struct {
	V       int    `json:"v"`
	Auth    string `json:"a"`
	Outcome string `json:"outcome"`
	Boot    []byte `json:"boot,omitempty"`
}

// pendingWork holds only the fields of Work that Pending needs, omitting
// optional snapshot fields so a malformed snapshot cannot block a pack, a
// later pack, or the lease's close.
type pendingWork struct {
	V      int    `json:"v"`
	Digest []byte `json:"digest,omitempty"`
	Boot   []byte `json:"boot,omitempty"`
	Money  []byte `json:"money,omitempty"`
}

// winnerWork is a winner with its work read, its staged full record's body,
// whether that was found, the origins it was staged with, and its boot binding.
type winnerWork struct {
	store.Winner
	work    pendingWork
	outcome string
	body    []byte
	origins []string
	found   bool
	boot    []byte
}

// staged: a settle's and a reap's records come from a staged full record.
func (w winnerWork) staged() bool { return w.Kind == "settle" || w.Kind == "reap" }

// recordBatch bounds one write of a pack's records, its bodies' bytes and
// its rows, well within a Spanner commit's limits.
var recordBatch = struct {
	bytes int
	rows  int
}{16 << 20, 1000}

// stagedBatch bounds the staged records one drop removes.
var stagedBatch = store.MaxDropStaged

// readBatch bounds the staged records one read of a pack's takes.
var readBatch = store.MaxReadStaged

// readStaged reads the staged full records of a pack's settles and reaps,
// readBatch at a time, each by its winner's authorization and digest
// (§4.9), and gives each winner its record's body and, when its work
// carries no boot binding, the one its record states, or its money fields
// when it has no record. It reports whether every one is staged, and reads no
// more once one is not.
func (p *Pending) readStaged(ctx context.Context, winners []winnerWork) (bool, error) {
	keys, take := stagedKeys(winners)
	for len(keys) > 0 {
		n := min(len(keys), readBatch)
		records, err := p.cfg.Store.ReadStagedBatch(ctx, keys[:n]...)
		if err != nil {
			return false, err
		}
		if take(records); len(records) < n {
			return false, nil
		}
		keys = keys[n:]
	}
	return true, nil
}

// stagedKeys are the keys of the winners' staged records, and take, which gives
// each winner its own of the records read.
func stagedKeys(winners []winnerWork) (keys []store.StagedKey, take func([]store.StagedRecord)) {
	type key struct{ auth, digest string }
	at := map[key][]int{}
	for i := range winners {
		w := &winners[i]
		w.boot = w.work.Boot
		if !w.staged() {
			if len(w.boot) == 0 {
				// A drain-log refund of a hold the auditor never saw: only
				// its money fields state the boot.
				w.boot = bootOf(w.work.Money)
			}
			continue
		}
		k := key{w.AuthorizationID, string(w.work.Digest)}
		if _, ok := at[k]; !ok {
			keys = append(keys, store.StagedKey{AuthorizationID: w.AuthorizationID, Digest: w.work.Digest})
		}
		at[k] = append(at[k], i)
	}
	return keys, func(records []store.StagedRecord) {
		for _, r := range records {
			for _, i := range at[key{r.AuthorizationID, string(r.Digest)}] {
				w := &winners[i]
				w.body, w.origins, w.found = r.Body, r.Origins, true
				if len(w.work.Boot) == 0 {
					w.boot = bootOf(r.Body)
				}
			}
		}
	}
}

// leaseRecordOf is a winner's record as the work writes it to tr_lease_record.
func leaseRecordOf(ref store.LeaseRef, w winnerWork, kind string) store.LeaseRecord {
	return store.LeaseRecord{AuthorizationID: w.AuthorizationID, Kind: kind, Ref: ref, Outcome: w.outcome,
		Cost: spanner.NullInt64{Int64: w.Charge, Valid: true}, WinnerDigest: w.work.Digest, BootBinding: w.boot, Body: w.body}
}

// bootOf is the boot binding a full record or a refund's money fields state
// (§4.9): a gateway's, an owner's reap's and an auditor's reap's record, and
// the control plane's and the edge's refunds, each carry it, as "boot".
func bootOf(body []byte) []byte {
	var full struct {
		Boot []byte `json:"boot"`
	}
	if json.Unmarshal(body, &full) != nil || len(full.Boot) == 0 {
		return nil
	}
	return full.Boot
}

// Do does a pack's work, and reports whether the pack is done. A settle's or
// a reap's staged full record is read first, for its records and its boot
// binding, which a refund's or a release's work carries itself: the pack's
// in as few reads as readBatch allows. A winner with no boot binding has its
// records written without one, which no boot matches: none will state one
// later, and waiting would hold up the pack's other winners and keep the
// lease from retiring for good. Then every outcome is published, so a record
// written can be rebuilt from the topic's
// export once the pack is gone; once every one is acknowledged the records
// are written, in batches; once every one is written the pack is marked
// done; and then its winners' staged records are dropped, in batches too.
// A drop that fails leaves the pack done, and its records to go once the
// lease retires.
//
// With Settles, all of that is done winner by winner, as each one's record is
// staged (workEach), after its rows are written (settleWriter); the pack is
// marked done once every one's is. A winner whose work cannot be read, or whose
// record is late, then holds up the pack and no other winner.
func (p *Pending) Do(ctx context.Context, ref store.LeaseRef, pack store.Pack) (bool, error) {
	if pack.WorkDoneAt.Valid {
		return true, nil
	}
	winners := make([]winnerWork, 0, len(pack.Winners))
	var unread []string
	var unreadable error
	for _, w := range pack.Winners {
		ww := winnerWork{Winner: w, outcome: outcomes[w.Kind]}
		if err := json.Unmarshal(w.Work, &ww.work); err != nil || ww.work.V != 1 || ww.outcome == "" ||
			(ww.staged() && len(ww.work.Digest) == 0) || p.settles != nil && !named(ww) {
			unreadable = errors.New("auditor: a winner's pending work cannot be read")
			if p.settles == nil {
				p.cfg.Alert(w.AuthorizationID, AlertUnreadableWork)
				return false, unreadable
			}
			unread = append(unread, w.AuthorizationID)
			continue
		}
		winners = append(winners, ww)
	}
	key := packKey(ref, pack.CommitVersion)
	kept, _ := p.under.LoadOrStore(key, newPackWork())
	work := kept.(*packWork)
	if p.settles != nil {
		if now := p.cfg.Clock(); len(unread) > 0 && (work.unread.IsZero() || now.Sub(work.unread) >= overdueAgain) {
			// One a pack, since a sweep comes back to it every few seconds.
			work.unread = now
			p.cfg.Alert(fmt.Sprintf("%s pack=%s winners=%d", clipped(unread[0]), key, len(unread)), AlertUnreadableWork)
		}
		every, err := p.workEach(ctx, ref, winners, work)
		if err = cmp.Or(err, unreadable); err != nil || !every {
			return false, err
		}
	} else {
		if every, err := p.readStaged(ctx, winners); err != nil || !every {
			// Not staged yet: the record topic's consumer is behind.
			return false, err
		}
		if err := p.record(ctx, ref, winners, work); err != nil {
			return false, err
		}
	}
	if _, err := p.cfg.Store.MarkPackDone(ctx, ref, pack.CommitVersion); err != nil {
		return false, err
	}
	p.under.Delete(key)
	drop, _ := stagedKeys(winners)
	for len(drop) > 0 {
		n := min(len(drop), stagedBatch)
		if p.cfg.Store.DropStaged(ctx, drop[:n]...) != nil {
			break
		}
		drop = drop[n:]
	}
	return true, nil
}

// named is whether a winner has an id that a row can have, and the work of one with
// a staged record one digest, of the one size there is. Nothing can be read or
// written by another, and one that was asked for would hold up the whole group's.
func named(w winnerWork) bool {
	digest, _, _, _ := store.SettleWork(w.Work)
	return utf8.RuneCountInString(w.AuthorizationID) <= maxKeyLength && (digest != nil || !w.staged())
}

// packWork is what is done of a pack whose work is not, by the winner's
// authorization, the lease's id.
type packWork struct {
	// rows are the settles whose rows the settle writer has finished with, and
	// done the winners whose every record is written; with no settle writer, only
	// those that were told of then.
	rows, done map[string]bool
	// failed are the winners that are worked by themselves since a write that they
	// were in failed, or a read was refused, and tries how many those were, each as
	// often as it was in one.
	failed map[string]failedTry
	tries  int
	// most is how many are read at a time: half as many as were in a read of several
	// that failed, and twice as many again after each group that some rows or records
	// were finished of. So one whose read always fails is found, though others that
	// wait for their records are read before it each time. After a read of one alone
	// that failed, a refused one or a failed write of rows, and at the end of a sweep,
	// it is as many as ever.
	most int
	// unread is when its winners whose work cannot be read were last told of.
	unread time.Time
}

// failedTry is what is kept of one: that it was the turn-th of its pack's, and when a
// line last named it, once it was refused by itself.
type failedTry struct {
	turn  int
	named time.Time
}

func newPackWork() *packWork {
	return &packWork{rows: map[string]bool{}, done: map[string]bool{}, failed: map[string]failedTry{}, most: store.MaxSettleWinners}
}

// needsRows is whether a winner is a settle whose rows are not finished with.
func (w *packWork) needsRows(of winnerWork) bool {
	return of.Kind == "settle" && !w.rows[of.AuthorizationID]
}

// fail has some winners worked by themselves, after all the others.
func (w *packWork) fail(winners []winnerWork) {
	for _, of := range winners {
		w.tries++
		w.failed[of.AuthorizationID] = failedTry{turn: w.tries, named: w.failed[of.AuthorizationID].named}
	}
}

// waits is how many of some winners are settles that failed has, and whose rows are not
// finished with.
func (w *packWork) waits(winners []winnerWork) (n int) {
	for _, each := range winners {
		if w.failed[each.AuthorizationID].turn > 0 && w.needsRows(each) {
			n++
		}
	}
	return n
}

// groupBytes bounds the records of a group of winners that are worked together, but
// for one that is longer by itself.
var groupBytes = store.MaxSettleBytes

// maxRefused bounds the groups of a pack's winners that Spanner refuses in one sweep.
// Those that it takes have no bound, since each finishes a settle.
const maxRefused = 16

// workEach does the work of each winner whose record is staged, and reports whether
// every one's is done. It works them in groups, each no more than one write of
// settles' rows takes, so a pack of long records is never held whole; and it reads no
// record again of a winner that is done, so one that is late costs only its own read
// each sweep.
//
// A settle that was in a write that failed is from then on worked by itself, and so is
// a winner that was in a read that was refused: after all the others, the one that has
// waited longest for its turn first. So one whose rows Spanner does not take, or does
// not give, holds up no other for long: the others of its group are written in the same
// sweep or in one of the next, and it waits in its pack, as one whose record is late
// does, and is tried again, since nothing says that it is the settle and not the tables.
// A failure that says nothing of what was written or read ends the sweep: the next most
// likely has the same. After a read that failed so fewer are read at a time, down to
// one by itself, which then waits for its turn too, and the others are read together
// again.
//
// A failure to publish the outcomes or write the records of a group is the pack's, and
// is returned; the later groups' rows, which are a customer's, are written all the
// same, and nothing is read for any other's sake.
func (p *Pending) workEach(ctx context.Context, ref store.LeaseRef, winners []winnerWork, work *packWork) (bool, error) {
	queue := slices.DeleteFunc(slices.Clone(winners), func(w winnerWork) bool { return work.done[w.AuthorizationID] })
	slices.SortStableFunc(queue, func(a, b winnerWork) int {
		return cmp.Compare(work.failed[a.AuthorizationID].turn, work.failed[b.AuthorizationID].turn)
	})
	alone := func(w winnerWork) bool { return work.failed[w.AuthorizationID].turn > 0 }
	defer func() { p.settles.add(settleTally{refused: work.waits(winners)}) }()
	var unrecorded error
	for refusals := 0; len(queue) > 0 && refusals < maxRefused; {
		// Those that are worked by themselves are last.
		n := 1
		for n < min(len(queue), work.most) && !alone(queue[n]) {
			n++
		}
		group := slices.Clone(queue[:n])
		next, err := p.readGroup(ctx, &group)
		queue = queue[n-len(next):]
		copy(queue, next)
		finished := len(work.rows) + len(work.done)
		var batch []*wonSettle
		if err == nil {
			batch, err = p.settles.read(ctx, ref, group, work)
		}
		failed, sent := group, err == nil
		if sent {
			if err = p.settles.send(ctx, ref, batch, work); err != nil {
				failed = slices.DeleteFunc(slices.Clone(group), func(w winnerWork) bool { return !w.found || !work.needsRows(w) })
			}
		}
		if err != nil {
			if ctx.Err() != nil {
				return false, err
			}
			if sent || refused(err) || n == 1 {
				work.fail(failed)
				work.most = store.MaxSettleWinners
			} else {
				work.most = n / 2
			}
			if !refused(err) {
				return false, err
			}
			if refusals++; len(failed) > 1 {
				for _, w := range failed {
					// What has its rows is not read again only for records that are not written.
					if unrecorded != nil && !work.needsRows(w) {
						continue
					}
					// It is read again, so its record is not kept until then.
					w.body, w.origins, w.found = nil, nil, false
					queue = append(queue, w)
				}
			} else {
				p.settles.refusal(failed[0], batch, work, err)
			}
			if !sent {
				continue
			}
		}
		if unrecorded == nil {
			unrecorded = p.record(ctx, ref, slices.DeleteFunc(group, func(w winnerWork) bool {
				return w.staged() && !w.found || work.needsRows(w)
			}), work)
			if unrecorded != nil {
				queue = slices.DeleteFunc(queue, func(w winnerWork) bool { return !work.needsRows(w) })
			}
		}
		if len(work.rows)+len(work.done) > finished {
			work.most = min(2*work.most, store.MaxSettleWinners)
		}
	}
	work.most = store.MaxSettleWinners
	return !slices.ContainsFunc(winners, func(w winnerWork) bool { return !work.done[w.AuthorizationID] }), unrecorded
}

// readGroup reads the staged records of a group, and takes out of it the winners that
// the read ended before, which are the next group's.
func (p *Pending) readGroup(ctx context.Context, group *[]winnerWork) (next []winnerWork, err error) {
	keys, take := stagedKeys(*group)
	records, more, err := p.cfg.Store.ReadStagedUpTo(ctx, groupBytes, keys...)
	if err != nil {
		return nil, err
	}
	take(records)
	if more {
		*group = slices.DeleteFunc(*group, func(w winnerWork) bool {
			if w.staged() && !w.found {
				next = append(next, w)
				return true
			}
			return false
		})
	}
	return next, nil
}

// record publishes the winners' outcomes, and once every one is acknowledged
// writes their records.
func (p *Pending) record(ctx context.Context, ref store.LeaseRef, winners []winnerWork, work *packWork) error {
	waits := make([]Waiter, len(winners))
	for i, w := range winners {
		waits[i] = p.cfg.Records.Publish(w.AuthorizationID, settlelog.Outcome, encoded(OutcomeRecord{V: 1,
			Auth: w.AuthorizationID, Outcome: w.outcome, Cost: w.Charge, Boot: w.boot, Digest: w.work.Digest}))
	}
	for _, wait := range waits {
		wctx, cancel := context.WithTimeout(ctx, p.cfg.Wait)
		_, err := wait.Wait(wctx)
		cancel()
		if err != nil && p.settles != nil && ctx.Err() == nil {
			p.j.printf("publish outcomes", "auditor: publishing a pack's outcomes failed: %s", errorClass(err))
		}
		if err != nil {
			return err
		}
	}
	var records []store.LeaseRecord
	ends := make([]int, len(winners))
	for i, w := range winners {
		if w.staged() {
			records = append(records, leaseRecordOf(ref, w, "generation"), leaseRecordOf(ref, w, "activity"))
		} else {
			records = append(records, store.LeaseRecord{AuthorizationID: w.AuthorizationID, Kind: "disposition",
				Ref: ref, Outcome: w.outcome, Cost: spanner.NullInt64{Int64: w.Charge, Valid: true}, BootBinding: w.boot,
				Body: encoded(DispositionRecord{V: 1, Auth: w.AuthorizationID, Outcome: w.outcome, Boot: w.boot})})
		}
		ends[i] = len(records)
	}
	for wrote, next := 0, 0; wrote < len(records); {
		n, size := wrote, 0
		for n < len(records) && n-wrote < recordBatch.rows && (n == wrote || size+len(records[n].Body) <= recordBatch.bytes) {
			size += len(records[n].Body)
			n++
		}
		if err := p.cfg.Store.WriteRecords(ctx, records[wrote:n]); err != nil {
			return err
		}
		// With no settle writer the pack's are all written again until every one is.
		for wrote = n; next < len(winners) && ends[next] <= wrote && (p.settles != nil || wrote == len(records)); next++ {
			p.recorded(winners[next], work)
		}
	}
	return nil
}

// recorded has a winner whose records are written done, and tells of one with no boot
// binding, once: a sweep comes back to a pack that is not done. With no settle writer
// only who was told of then is kept.
func (p *Pending) recorded(w winnerWork, work *packWork) {
	untold := len(w.boot) == 0 && !work.done[w.AuthorizationID]
	if untold {
		p.cfg.Alert(w.AuthorizationID, AlertNoBootBinding)
	}
	if untold || p.settles != nil {
		work.done[w.AuthorizationID] = true
	}
}
