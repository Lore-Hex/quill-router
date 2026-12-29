package auditor

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// FleetKey is the ring key whose owner runs the fleet audit
// (docs/design/fast-admission-widening.md §7): of the members that take
// leases, the one ring.View.Owner picks for it, so the audit moves with a
// node's replacement and runs on one node of the fleet. As for a shard's
// owner, correctness does not rest on it: two nodes that both think they own
// the key both audit, and an audit only reads.
const FleetKey = "fleet-audit"

// The fleet audit's alert kinds. Its messages name the check, so it gives
// each alert its kind itself, as the edge does (writeAlertOf in
// internal/service): a policy each in infra/fastpath_alerts.tf, a row each in
// docs/runbooks/fastpath-alerts.md. A kind, once a policy names it, does not
// change.
const (
	// KindFleetAuditFault is a workspace whose rows do not keep what one of
	// the checks holds them to; the subject is the workspace, the message
	// the check and its problems.
	KindFleetAuditFault = "fleet_audit_fault"
	// KindFleetAuditStale is a workspace that the audit has not audited
	// within FleetConfig.Stale: one with a lease open or draining, or one,
	// leased or not, whose checks failed at every try for as long. The other
	// way the audit goes stale, no summary line at all, is seen by Cloud
	// Monitoring, not by a node (infra/fastpath_alerts.tf).
	KindFleetAuditStale = "fleet_audit_stale"
)

// The checks, as a fault names them: fastpathctl audit's, but for its
// -funded, which no row says, and for CheckHolds, which is for a hand's look
// at one workspace. The counter reconciler's combined identity covers the
// credit rows across the fleet.
const (
	CheckIdentity    = "identity"     // store.CheckIdentity, the synchronous holds beside the leases'
	CheckWinners     = "winners"      // store.CheckWinners: one winner per authorization, the charges summed
	CheckBookedUsage = "booked_usage" // store.CheckBookedUsage: each shard's usage at least what was booked
	CheckSums        = "sums"         // store.AuditSums: the sums exact
)

// FleetSummaryLine is the line a pass writes as it begins, at least every
// FleetConfig.Progress while it runs, and once it ends, whatever it found, a
// pass with no workspace due included: ended=false on the first two, its
// counts so far and complete=false, ended=true on the last, its summary.
// The policy on the lines' absence (infra/fastpath_alerts.tf) counts every
// one by their beginning, up to the first count, so a pass that runs its
// whole hour still writes one well within the policy's window. due and
// audited are every workspace due and those whose checks all ran;
// leased_due and leased_audited, those with a lease open or draining;
// faults the fault lines written; failed the workspaces whose checks did
// not all run; stale the stale lines written; complete whether every
// workspace due was audited.
const FleetSummaryLine = "fastpath fleet audit: due=%d audited=%d leased_due=%d leased_audited=%d faults=%d " +
	"failed=%d stale=%d complete=%t took_ms=%d ended=%t"

// FleetStore is what the fleet audit reads in Spanner; *store.Store has it.
type FleetStore interface {
	FleetDue(ctx context.Context, since time.Time) ([]store.FleetWorkspace, error)
	CheckIdentity(ctx context.Context, workspace string) ([]string, error)
	LeaseBookings(ctx context.Context, workspace string) ([]store.LeaseBooking, error)
	CheckLeaseWinners(ctx context.Context, workspace string, leases []string) ([]string, error)
	CheckBookedUsage(ctx context.Context, workspace string) ([]string, error)
	AuditSums(ctx context.Context, workspace string) (store.Sums, error)
}

// FleetMembers is the fleet audit's view of the members; *ring.Watcher is
// one.
type FleetMembers interface {
	View() (ring.View, time.Time)
}

// FleetConfig is the fleet audit's.
type FleetConfig struct {
	Store   FleetStore
	Members FleetMembers
	// Self is the node's address, as its ring row names it.
	Self string
	// Alert tells a person of a fault or a stale workspace, the kind given.
	Alert func(kind, subject, what string)
	// Every is how often a pass begins, and bounds its length: a pass not
	// done when the next is due stops, and says so in its summary. Check is
	// how often the node asks whether it owns FleetKey, so a new owner
	// begins within Check of the ring's change.
	Every time.Duration
	Check time.Duration
	// Progress is how often, at most, a pass under way writes its line with
	// its counts so far (FleetSummaryLine): with the line at its start, the
	// lines are never further apart than Every and Check, or Progress, so
	// the absence policy's 90 minutes see only an audit that stopped.
	Progress time.Duration
	// Within is how recently a switch changed for its workspace to be due
	// though it is off, and to come second in a pass.
	Within time.Duration
	// Rate is how many workspaces a second a pass audits at most, and
	// Deadline bounds each workspace's checks together, but for the winners
	// check, each of whose reads it bounds by itself; what is left of Every
	// bounds them too. A workspace whose checks fail is not tried again
	// within the pass.
	Rate     int
	Deadline time.Duration
	// Stale is how long a workspace may go unaudited before it is told
	// (KindFleetAuditStale): one with a lease, counted from the later of its
	// last audit and when this node first saw it leased while owning the
	// key; one whose checks failed at every try since its last audit, from
	// the first of those tries.
	Stale time.Duration
	Clock func() time.Time

	// The tests' own: how a pass waits between workspaces (a timer on the
	// wall clock) and where its lines go (the standard logger), each its
	// default when nil.
	sleep func(ctx context.Context, d time.Duration) error
	logf  func(format string, args ...any)
}

// Fleet is the fleet audit (docs/design/fast-admission-widening.md §7): on
// the node that owns FleetKey, a pass every Every over every workspace the
// switch names enabled or changed within Within, read from the switch's
// table and never from the leases, each workspace's rows held to the checks
// named above, each check read-only transactions by the
// workspace's keys at low priority. Workspaces with a lease open or draining
// go first, then those whose switch changed, then the rest, each group the
// least recently tried first, so a pass that cannot reach them all
// rotates through them, a workspace whose checks keep failing among them. A
// fault is an alert naming the workspace and the check; each pass writes its
// line as it begins, as it goes and as it ends.
//
// What it remembers, the passes' times, each workspace's last try and last
// audit, when each was first seen leased, since when its checks fail, and
// which of its closed leases' winners it has checked, is the tenure's: it is forgotten when
// the node finds it no longer owns the key, so a node that owns it again
// starts afresh, as the node that took it over did. Only Run's goroutine
// reads and writes it.
type Fleet struct {
	cfg  FleetConfig
	j    *journal
	logf func(format string, args ...any)

	// began is when the tenure's last pass began; zero before its first.
	// tried is when each workspace's checks last began, which orders a
	// pass; audited when they last all ran, which the stale workspaces are
	// told from; failingSince when the first of its tries since then failed.
	began        time.Time
	tried        map[string]time.Time
	audited      map[string]time.Time
	leasedSince  map[string]time.Time
	failingSince map[string]time.Time
	// checked holds, by workspace and lease, the row of each closed lease
	// still there whose packs were read and agreed with it.
	checked map[string]map[string]store.LeaseBooking
}

// NewFleet is the fleet audit with its configuration.
func NewFleet(cfg FleetConfig) (*Fleet, error) {
	if cfg.Store == nil || cfg.Members == nil || cfg.Self == "" || cfg.Alert == nil || cfg.Every <= 0 ||
		cfg.Check <= 0 || cfg.Progress <= 0 || cfg.Within <= 0 || cfg.Rate < 1 || cfg.Deadline <= 0 || cfg.Stale <= 0 {
		return nil, errors.New("auditor: the fleet audit needs a store, the members, its own address, someone to " +
			"tell, an interval, an ownership check's interval, a progress interval, a window for changed switches, a rate, a deadline " +
			"and a stale allowance")
	}
	if cfg.Clock == nil {
		cfg.Clock = time.Now
	}
	if cfg.sleep == nil {
		cfg.sleep = sleep
	}
	j := newJournal(cfg.logf)
	return &Fleet{cfg: cfg, j: j, logf: j.logf, tried: map[string]time.Time{},
		audited: map[string]time.Time{}, leasedSince: map[string]time.Time{}, failingSince: map[string]time.Time{},
		checked: map[string]map[string]store.LeaseBooking{}}, nil
}

// Run asks every Check whether the node owns FleetKey, and while it does
// runs a pass once Every has passed since the last began, until ctx ends.
func (f *Fleet) Run(ctx context.Context) error {
	tk := time.NewTicker(f.cfg.Check)
	defer tk.Stop()
	for {
		f.round(ctx)
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-tk.C:
		}
	}
}

// round is one of Run's checks: a pass if the node owns the key and one is
// due; the tenure forgotten if it does not.
func (f *Fleet) round(ctx context.Context) {
	if !f.owns() {
		f.forget()
		return
	}
	if now := f.cfg.Clock(); f.began.IsZero() || now.Sub(f.began) >= f.cfg.Every {
		f.pass(ctx, now)
	}
}

// forget ends the tenure: the next pass begins at once, remembering nothing.
func (f *Fleet) forget() {
	f.began = time.Time{}
	clear(f.tried)
	clear(f.audited)
	clear(f.leasedSince)
	clear(f.failingSince)
	clear(f.checked)
}

// owns says whether the node owns FleetKey in its latest view of the
// members: a node leaving, or not live, owns nothing.
func (f *Fleet) owns() bool {
	view, _ := f.cfg.Members.View()
	owner, ok := view.Owner(FleetKey)
	return ok && owner.Address == f.cfg.Self
}

// fleetGroup is a workspace's place in a pass: leased first, then a switch
// changed within the window, then the rest.
func fleetGroup(w store.FleetWorkspace, changedSince time.Time) int {
	switch {
	case w.Leased:
		return 0
	case !w.ChangedAt.Before(changedSince):
		return 1
	}
	return 2
}

// fleetOrder is the order a pass audits the workspaces due: by group, then
// the least recently tried first (one never tried before any), then by
// workspace. A try counts whether or not the checks all ran, so a
// workspace whose checks keep failing takes its turn in the rotation and
// does not go first in every pass.
func fleetOrder(due []store.FleetWorkspace, tried map[string]time.Time, changedSince time.Time) []store.FleetWorkspace {
	out := slices.Clone(due)
	slices.SortStableFunc(out, func(a, b store.FleetWorkspace) int {
		return cmp.Or(cmp.Compare(fleetGroup(a, changedSince), fleetGroup(b, changedSince)),
			tried[a.Workspace].Compare(tried[b.Workspace]), strings.Compare(a.Workspace, b.Workspace))
	})
	return out
}

// errKeyMoved is a check that stopped because the node no longer owns
// FleetKey, and errTimeUp one that did because the time it had was over.
var (
	errKeyMoved = errors.New("auditor: the fleet audit's key moved")
	errTimeUp   = errors.New("auditor: the fleet audit's time for a check was up")
)

// until is when a read that begins now must have ended: a Deadline from now,
// or with the pass that began then, if that is sooner.
func (f *Fleet) until(began time.Time) time.Time {
	end, deadline := began.Add(f.cfg.Every), f.cfg.Clock().Add(f.cfg.Deadline)
	if deadline.Before(end) {
		return deadline
	}
	return end
}

// up says whether the time that ends then is over.
func (f *Fleet) up(end time.Time) bool { return !f.cfg.Clock().Before(end) }

// read runs a read that must have ended by then, and none once it is over. The
// time left counts from before Clock is read: a node that is held up on the way
// to the read has less of it, and never more.
func (f *Fleet) read(ctx context.Context, end time.Time, read func(context.Context) error) error {
	from := time.Now()
	ctx, cancel := context.WithDeadline(ctx, from.Add(end.Sub(f.cfg.Clock())))
	defer cancel()
	if ctx.Err() != nil {
		return errTimeUp
	}
	return read(ctx)
}

// pass reads the workspaces due and audits them in fleetOrder, at most Rate
// a second, until they are done, Every has passed since it began, or the
// node no longer owns the key; then it tells of the stale workspaces, unless
// the key moved, which ends the tenure, and writes its summary. It writes its
// line with its counts so far as it begins and at least every Progress as it
// goes. A read of the workspaces due that fails writes no line, and is tried
// again at the next round.
func (f *Fleet) pass(ctx context.Context, began time.Time) {
	since := began.Add(-f.cfg.Within)
	dctx, cancel := context.WithTimeout(ctx, f.cfg.Deadline)
	due, err := f.cfg.Store.FleetDue(dctx, since)
	cancel()
	if err != nil {
		if ctx.Err() == nil {
			f.j.printf("fleet due", "auditor: fleet audit: reading the workspaces due failed: %s", errorClass(err))
		}
		return
	}
	f.began = began
	leased, named := map[string]bool{}, map[string]bool{}
	for _, w := range due {
		named[w.Workspace] = true
		if !w.Leased {
			continue
		}
		leased[w.Workspace] = true
		if _, ok := f.leasedSince[w.Workspace]; !ok {
			f.leasedSince[w.Workspace] = began
		}
	}
	maps.DeleteFunc(f.leasedSince, func(w string, _ time.Time) bool { return !leased[w] })
	maps.DeleteFunc(f.failingSince, func(w string, _ time.Time) bool { return !named[w] })
	maps.DeleteFunc(f.checked, func(w string, _ map[string]store.LeaseBooking) bool { return !named[w] })
	var audited, leasedAudited, faults, failed, stale int
	line := func(ended bool) time.Time {
		now := f.cfg.Clock()
		f.logf(FleetSummaryLine, len(due), audited, len(leased), leasedAudited, faults, failed, stale,
			ended && audited == len(due), now.Sub(began).Milliseconds(), ended)
		return now
	}
	wrote := line(false)
	moved := false
	// goOn is asked before each workspace and before each read of its
	// leases' winners: whether the pass still has its key and its time. It writes the
	// line that is due.
	goOn := func() error {
		if !f.owns() {
			moved = true
			return errKeyMoved
		}
		if f.up(began.Add(f.cfg.Every)) {
			return errTimeUp
		}
		if f.cfg.Clock().Sub(wrote) >= f.cfg.Progress {
			wrote = line(false)
		}
		return nil
	}
	interval := time.Second / time.Duration(f.cfg.Rate)
	var last time.Time
	for _, w := range fleetOrder(due, f.tried, since) {
		// Each workspace's checks begin at least 1/Rate after the last's
		// began, however long those took.
		if !last.IsZero() && f.cfg.sleep(ctx, last.Add(interval).Sub(f.cfg.Clock())) != nil {
			break
		}
		if ctx.Err() != nil || goOn() != nil {
			break
		}
		last = f.cfg.Clock()
		f.tried[w.Workspace] = last
		found, ok := f.audit(ctx, w.Workspace, began, goOn)
		faults += found
		if moved {
			break
		}
		if !ok {
			failed++
			if _, failing := f.failingSince[w.Workspace]; !failing {
				f.failingSince[w.Workspace] = last
			}
			continue
		}
		delete(f.failingSince, w.Workspace)
		f.audited[w.Workspace] = f.cfg.Clock()
		audited++
		if w.Leased {
			leasedAudited++
		}
	}
	// The key may have moved during the last workspace's checks.
	moved = moved || !f.owns()
	if !moved && ctx.Err() == nil {
		now := f.cfg.Clock()
		for _, w := range slices.Sorted(maps.Keys(named)) {
			what := "the fleet audit has not audited the workspace, which has a lease open or draining, for %v"
			from, ok := f.leasedSince[w]
			if at := f.audited[w]; at.After(from) {
				from = at
			}
			if !ok || now.Sub(from) < f.cfg.Stale {
				what = "the fleet audit's checks of the workspace have not all run at any try for %v"
				from, ok = f.failingSince[w]
			}
			if d := now.Sub(from); ok && d >= f.cfg.Stale {
				f.cfg.Alert(KindFleetAuditStale, w, fmt.Sprintf(what, d.Round(time.Minute)))
				stale++
			}
		}
	}
	line(true)
	if moved {
		f.forget()
	}
}

// winnersLeases is how many leases the winners check reads the packs of at a
// time. A lease admits for an hour at most, so its packs are little more than
// an hour's of its share of the workspace's commits.
const winnersLeases = 20

// winners is the winners check of a workspace: every lease still there held
// to its packs, winnersLeases at a time, those not closed first. The packs of
// a closed lease are read once, since nothing is booked on it again, and it
// is read again only when its row is not the one checked, or when the read it
// was part of found a problem, so a fault is told at every pass while it
// lasts. So a pass reads what the workspace booked since the last one, and
// not the seven days that its leases are kept. Each read of winners begins
// only while goOn says so, and each read has a Deadline of its own: a workspace
// whose leases a pass did not get through within its hour is not audited, and
// the next pass goes on from there. The problems found before a read that
// failed are returned with its error.
func (f *Fleet) winners(ctx context.Context, workspace string, began time.Time, goOn func() error) ([]string, error) {
	var leases []store.LeaseBooking
	if err := f.read(ctx, f.until(began), func(ctx context.Context) (err error) {
		leases, err = f.cfg.Store.LeaseBookings(ctx, workspace)
		return err
	}); err != nil {
		return nil, err
	}
	before, checked := f.checked[workspace], map[string]store.LeaseBooking{}
	f.checked[workspace] = checked
	var live, closed []store.LeaseBooking
	for _, l := range leases {
		switch {
		case !l.Closed:
			live = append(live, l)
		case before[l.LeaseID] == l:
			checked[l.LeaseID] = l
		default:
			closed = append(closed, l)
		}
	}
	var problems []string
	for batch := range slices.Chunk(append(live, closed...), winnersLeases) {
		if err := goOn(); err != nil {
			return problems, err
		}
		ids := make([]string, len(batch))
		for i, l := range batch {
			ids[i] = l.LeaseID
		}
		var found []string
		if err := f.read(ctx, f.until(began), func(ctx context.Context) (err error) {
			found, err = f.cfg.Store.CheckLeaseWinners(ctx, workspace, ids)
			return err
		}); err != nil {
			return append(problems, found...), err
		}
		problems = append(problems, found...)
		for _, l := range batch {
			if l.Closed && len(found) == 0 {
				checked[l.LeaseID] = l
			}
		}
	}
	// The last read may have ended with the hour and still have its answer.
	if f.up(began.Add(f.cfg.Every)) {
		return problems, errTimeUp
	}
	return problems, nil
}

// audit runs a workspace's checks, the winners check by winners and the
// others under one Deadline, each one read-only transaction, and tells of
// each check whose rows break it. It returns the faults told and whether
// every check ran: a check that fails is logged by its class alone, as the
// auditor's other lines are, and not run again within the pass; of the checks
// whose time is up before they are done, only the first is logged, and only
// when none before it failed. A check the store refuses on what the rows hold
// (credit rows that are not shards 0 to n-1, sums past int64) is a fault.
func (f *Fleet) audit(ctx context.Context, workspace string, began time.Time, goOn func() error) (faults int, ok bool) {
	end := f.until(began)
	by := func(check func(context.Context, string) ([]string, error)) func() ([]string, error) {
		return func() (problems []string, err error) {
			err = f.read(ctx, end, func(ctx context.Context) (err error) {
				problems, err = check(ctx, workspace)
				return err
			})
			return problems, err
		}
	}
	ok = true
	checks := []struct {
		name string
		run  func() ([]string, error)
	}{
		{CheckIdentity, by(f.cfg.Store.CheckIdentity)},
		{CheckBookedUsage, by(f.cfg.Store.CheckBookedUsage)},
		{CheckSums, by(func(ctx context.Context, w string) ([]string, error) {
			_, err := f.cfg.Store.AuditSums(ctx, w)
			return nil, err
		})},
		// The last, since it may take many Deadlines: the others have theirs
		// whatever it needs.
		{CheckWinners, func() ([]string, error) { return f.winners(ctx, workspace, began, goOn) }},
	}
	for _, c := range checks {
		problems, err := c.run()
		if errors.Is(err, store.ErrCreditRowsIncomplete) || errors.Is(err, store.ErrSumsPastInt64) {
			problems, err = []string{err.Error()}, nil
		}
		switch {
		case err == nil || ctx.Err() != nil || errors.Is(err, errKeyMoved):
		case !errors.Is(err, errTimeUp):
			f.j.printf("fleet "+c.name, "auditor: fleet audit: the %s check of a workspace failed: %s", c.name,
				errorClass(err))
		case ok:
			f.j.printf("fleet "+c.name, "auditor: fleet audit: the time was up before the %s check of a workspace was done",
				c.name)
		}
		ok = ok && err == nil
		if len(problems) > 0 {
			f.cfg.Alert(KindFleetAuditFault, workspace, faultMessage(c.name, problems))
			faults++
		}
	}
	return faults, ok
}

// faultMessage is a fault's message: the check and its first problems, the
// rest counted, so one line stays readable however many leases broke it.
func faultMessage(check string, problems []string) string {
	const shown = 3
	msg := fmt.Sprintf("the fleet audit's %s check: %s", check, strings.Join(problems[:min(len(problems), shown)], "; "))
	if len(problems) > shown {
		msg += fmt.Sprintf(" (and %d more)", len(problems)-shown)
	}
	return msg
}

// sleep waits d, or until ctx ends.
func sleep(ctx context.Context, d time.Duration) error {
	if d <= 0 {
		return ctx.Err()
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-t.C:
		return nil
	}
}
