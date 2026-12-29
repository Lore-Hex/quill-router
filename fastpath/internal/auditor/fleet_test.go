package auditor

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// fakeMembers is a view of the members a test changes as it goes.
type fakeMembers struct {
	mu   sync.Mutex
	view ring.View
	// read is when the view was read; nil is now.
	read func() time.Time
}

func (m *fakeMembers) View() (ring.View, time.Time) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.read != nil {
		return m.view, m.read()
	}
	return m.view, time.Now()
}

// serving sets the view to the addresses, each live and serving as an
// owner, but for those leaving.
func (m *fakeMembers) serving(addresses []string, leaving ...string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.view = ring.View{}
	for _, a := range addresses {
		state := store.Serving
		if slices.Contains(leaving, a) {
			state = store.Leaving
		}
		m.view.Members = append(m.view.Members, store.Member{Address: a, Roles: []string{ring.OwnerRole}, State: state,
			Live: true})
	}
}

// fakeFleetStore answers the workspaces due and their checks as the test
// sets them, and notes each workspace's audit, by when its first check
// began on the test's clock.
type fakeFleetStore struct {
	mu     sync.Mutex
	clock  *fakeClock
	due    []store.FleetWorkspace
	dueErr error
	// onDue, when set, runs as the workspaces due are read, its error the read's.
	onDue    func(ctx context.Context) error
	dueSince time.Time           // what the last such read asked for
	failing  map[string]error    // a workspace's every check fails with it
	problems map[string][]string // a workspace's identity problems
	// took is how long each check takes, on the test's clock.
	took time.Duration
	// leases are a workspace's leases, and wrong the problems of the packs
	// of each, by its ID. read is the leases each winners read named, and
	// onRead, when set, runs as each begins, its error the read's.
	leases map[string][]store.LeaseBooking
	wrong  map[string]string
	read   [][]string
	onRead func(ctx context.Context, leases []string) error
	// onAudit, when set, runs as each workspace's audit begins, and onCheck
	// as each of its checks but the reads of winners does (the leases' list
	// among them, "bookings"), with the check's context: its error is the
	// check's.
	onAudit func(n int)
	onCheck func(ctx context.Context, check, workspace string) error
	audits  []string
	at      []time.Time
}

func (s *fakeFleetStore) FleetDue(ctx context.Context, since time.Time) ([]store.FleetWorkspace, error) {
	if s.onDue != nil {
		if err := s.onDue(ctx); err != nil {
			return nil, err
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.dueSince = since
	return slices.Clone(s.due), s.dueErr
}

func (s *fakeFleetStore) check(ctx context.Context, check, workspace string) error {
	s.mu.Lock()
	hook := s.onCheck
	s.mu.Unlock()
	if hook != nil {
		if err := hook(ctx, check, workspace); err != nil {
			return err
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.clock.advance(s.took)
	return s.failing[workspace]
}

func (s *fakeFleetStore) CheckIdentity(ctx context.Context, workspace string) ([]string, error) {
	s.mu.Lock()
	s.audits, s.at = append(s.audits, workspace), append(s.at, s.clock.now())
	n, hook := len(s.audits), s.onAudit
	s.mu.Unlock()
	if hook != nil {
		hook(n)
	}
	if err := s.check(ctx, "identity", workspace); err != nil {
		return nil, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.problems[workspace], nil
}

func (s *fakeFleetStore) LeaseBookings(ctx context.Context, workspace string) ([]store.LeaseBooking, error) {
	if err := s.check(ctx, "bookings", workspace); err != nil {
		return nil, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.leases[workspace]), nil
}

// CheckLeaseWinners has the leases by their IDs: a read names a set of them, each
// one of the workspace's own.
func (s *fakeFleetStore) CheckLeaseWinners(ctx context.Context, workspace string, leases []string) ([]string, error) {
	leases = slices.Sorted(slices.Values(leases))
	s.mu.Lock()
	for _, id := range leases {
		if !slices.ContainsFunc(s.leases[workspace], func(l store.LeaseBooking) bool { return l.LeaseID == id }) {
			s.mu.Unlock()
			return nil, fmt.Errorf("%q has no lease %q", workspace, id)
		}
	}
	s.read = append(s.read, slices.Clone(leases))
	hook := s.onRead
	s.mu.Unlock()
	var err error
	if hook != nil {
		err = hook(ctx, leases)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	var problems []string
	for _, l := range leases {
		if what, ok := s.wrong[l]; ok {
			problems = append(problems, what)
		}
	}
	return problems, err
}

// reads are the leases that each winners read since the last call named.
func (s *fakeFleetStore) reads() [][]string {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := s.read
	s.read = nil
	return out
}

func (s *fakeFleetStore) CheckBookedUsage(ctx context.Context, workspace string) ([]string, error) {
	return nil, s.check(ctx, "booked_usage", workspace)
}

func (s *fakeFleetStore) AuditSums(ctx context.Context, workspace string) (store.Sums, error) {
	return store.Sums{}, s.check(ctx, "sums", workspace)
}

func (s *fakeFleetStore) audited() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.audits)
}

func (s *fakeFleetStore) reset() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.audits, s.at = nil, nil
}

// fakeClock is a test's clock, which a pass's waits advance.
type fakeClock struct {
	mu sync.Mutex
	t  time.Time
}

func (c *fakeClock) now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.t
}

func (c *fakeClock) advance(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.t = c.t.Add(d)
}

// fleetFixture is a fleet audit on a fake store and view, its alerts and
// lines kept.
type fleetFixture struct {
	clock   *fakeClock
	store   *fakeFleetStore
	members *fakeMembers
	mu      sync.Mutex
	alerts  []string // kind subject: what
	lines   []string
	// at is when each of lines was written, on the test's clock.
	at []time.Time
}

func newFleetFixture() *fleetFixture {
	clock := &fakeClock{t: time.Date(2026, 11, 6, 0, 0, 0, 0, time.UTC)}
	return &fleetFixture{clock: clock, store: &fakeFleetStore{clock: clock}, members: &fakeMembers{}}
}

func (f *fleetFixture) fleet(t *testing.T, self string, changes ...func(*FleetConfig)) *Fleet {
	t.Helper()
	cfg := FleetConfig{Store: f.store, Members: f.members, Self: self, Every: time.Hour, Check: time.Minute,
		Progress: 30 * time.Minute, Within: 26 * time.Hour, Rate: 5, Deadline: 10 * time.Second, Stale: 3 * time.Hour, Clock: f.clock.now,
		Alert: func(kind, subject, what string) {
			f.mu.Lock()
			defer f.mu.Unlock()
			f.alerts = append(f.alerts, kind+" "+subject+": "+what)
		},
		sleep: func(ctx context.Context, d time.Duration) error {
			if d > 0 {
				f.clock.advance(d)
			}
			return ctx.Err()
		},
		logf: func(format string, args ...any) {
			f.mu.Lock()
			defer f.mu.Unlock()
			f.lines, f.at = append(f.lines, fmt.Sprintf(format, args...)), append(f.at, f.clock.now())
		}}
	for _, change := range changes {
		change(&cfg)
	}
	fl, err := NewFleet(cfg)
	if err != nil {
		t.Fatal(err)
	}
	return fl
}

func (f *fleetFixture) told() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.alerts)
}

// summaries are the lines that end a pass.
func (f *fleetFixture) summaries() []string {
	var out []string
	for _, l := range f.audit() {
		if strings.HasSuffix(l, " ended=true") {
			out = append(out, l)
		}
	}
	return out
}

// audit is every line the absence policy counts, a pass's start and
// progress among them, and when each was written.
func (f *fleetFixture) audit() []string {
	lines, _ := f.auditAt()
	return lines
}

func (f *fleetFixture) auditAt() ([]string, []time.Time) {
	f.mu.Lock()
	defer f.mu.Unlock()
	var out []string
	var at []time.Time
	for i, l := range f.lines {
		if strings.HasPrefix(l, "fastpath fleet audit: due=") {
			out, at = append(out, l), append(at, f.at[i])
		}
	}
	return out, at
}

// says is whether a line has each of the words, whole and in any order, so that
// "audited=0" is not found in "leased_audited=0".
func says(line, words string) bool {
	have := strings.Fields(line)
	return !slices.ContainsFunc(strings.Fields(words), func(w string) bool { return !slices.Contains(have, w) })
}

// inBubble has a test run on a clock of its own: a read's time counts on it as
// well as on the fixture's, and a runner that is held up must not end one.
func inBubble(test func(*testing.T)) func(*testing.T) {
	return func(t *testing.T) { bubble.Test(t, test) }
}

// TestTheFleetAuditsInItsOrder: leased workspaces first, then those whose
// switch changed within the window, then the rest, each by workspace while
// none has been audited; a pass that reaches Every stops and says so; the
// next begins with the least recently audited of each group, so the rest
// rotate.
func TestTheFleetAuditsInItsOrder(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		now, old := f.clock.now(), f.clock.now().Add(-30*24*time.Hour)
		f.store.due = []store.FleetWorkspace{
			{Workspace: "r-c", Enabled: true, ChangedAt: old},
			{Workspace: "r-a", Enabled: true, ChangedAt: old},
			{Workspace: "c-x", Enabled: false, ChangedAt: now.Add(-time.Hour)},
			{Workspace: "l-z", Enabled: true, ChangedAt: old, Leased: true},
			{Workspace: "r-b", Enabled: true, ChangedAt: old},
			{Workspace: "l-y", Enabled: true, ChangedAt: now.Add(-2 * time.Hour), Leased: true},
		}
		// One pass a second at five workspaces a second: five a pass.
		fl := f.fleet(t, "node-a", func(c *FleetConfig) { c.Every = time.Second })
		fl.round(context.Background())
		if got, want := f.store.audited(), []string{"l-y", "l-z", "c-x", "r-a", "r-b"}; !slices.Equal(got, want) {
			t.Fatalf("the first pass audited %v, want %v", got, want)
		}
		if got := f.summaries(); len(got) != 1 || !strings.HasPrefix(got[0],
			"fastpath fleet audit: due=6 audited=5 leased_due=2 leased_audited=2 faults=0 failed=0 stale=0 complete=false ") {
			t.Fatalf("the first pass's summary: %q", got)
		}
		// The pass ran its whole second, so the next is due at once.
		f.store.reset()
		fl.round(context.Background())
		if got, want := f.store.audited(), []string{"l-y", "l-z", "c-x", "r-c", "r-a"}; !slices.Equal(got, want) {
			t.Fatalf("the second pass audited %v, want %v", got, want)
		}
		f.store.reset()
		fl.round(context.Background())
		if got, want := f.store.audited(), []string{"l-y", "l-z", "c-x", "r-b", "r-c"}; !slices.Equal(got, want) {
			t.Fatalf("the third pass audited %v, want %v", got, want)
		}
	})
}

// TestTheFleetAuditKeepsItsRate: each workspace's checks begin a fifth of
// a second after the last's began, at five a second, however long the
// checks take, so twelve workspaces take over two seconds.
func TestTheFleetAuditKeepsItsRate(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		for _, took := range []time.Duration{0, 30 * time.Millisecond} {
			f := newFleetFixture()
			f.members.serving([]string{"node-a"})
			f.store.took = took
			for i := range 12 {
				f.store.due = append(f.store.due, store.FleetWorkspace{Workspace: fmt.Sprintf("w-%02d", i), Enabled: true})
			}
			began := f.clock.now()
			f.fleet(t, "node-a").round(context.Background())
			f.store.mu.Lock()
			at := slices.Clone(f.store.at)
			f.store.mu.Unlock()
			if len(at) != 12 || !at[0].Equal(began) {
				t.Fatalf("checks taking %v: %d audits, the first at %v", took, len(at), at)
			}
			for i := 1; i < len(at); i++ {
				if gap := at[i].Sub(at[i-1]); gap != 200*time.Millisecond {
					t.Fatalf("checks taking %v: audit %d began %v after the last", took, i, gap)
				}
			}
			if spent := at[11].Sub(began); spent < 2200*time.Millisecond {
				t.Fatalf("checks taking %v: twelve workspaces in %v", took, spent)
			}
		}
	})
}

// TestTheFleetAuditRunsOnTheKeysOwnerAlone: of two nodes, the one the ring
// picks for FleetKey audits and the other does not; when the owner leaves,
// the other begins at its next round, and the one that left audits nothing
// more; and an owner that loses the key in a pass stops it after the
// workspace under way, telling of no stale workspace, its summary saying
// it was not complete.
func TestTheFleetAuditRunsOnTheKeysOwnerAlone(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		nodes := []string{"10.0.0.1:8080", "10.0.0.2:8080"}
		f := newFleetFixture()
		f.members.serving(nodes)
		view, _ := f.members.View()
		owner, ok := view.Owner(FleetKey)
		if !ok {
			t.Fatal("no owner")
		}
		first, second := owner.Address, nodes[0]
		if second == first {
			second = nodes[1]
		}
		for i := range 4 {
			f.store.due = append(f.store.due, store.FleetWorkspace{Workspace: fmt.Sprintf("w-%d", i), Enabled: true,
				Leased: true})
		}
		a, b := f.fleet(t, first), f.fleet(t, second)
		a.round(ctx)
		b.round(ctx)
		if got := f.store.audited(); len(got) != 4 || len(f.summaries()) != 1 {
			t.Fatalf("with %s the owner: audits %v, summaries %q", first, got, f.summaries())
		}
		// Once a pass a tenure's Every: a round sooner runs none.
		f.clock.advance(59 * time.Minute)
		a.round(ctx)
		b.round(ctx)
		if got := f.store.audited(); len(got) != 4 || len(f.summaries()) != 1 {
			t.Fatalf("a round within Every: audits %v, summaries %q", got, f.summaries())
		}
		// The owner leaves: the other takes the key at its next round, at once
		// though Every has not passed, and the one that left audits nothing.
		f.store.reset()
		f.members.serving(nodes, first)
		f.clock.advance(time.Hour)
		a.round(ctx)
		if got := f.store.audited(); len(got) != 0 {
			t.Fatalf("the node that left audited %v", got)
		}
		b.round(ctx)
		if got := f.store.audited(); len(got) != 4 || len(f.summaries()) != 2 {
			t.Fatalf("the new owner: audits %v, summaries %q", got, f.summaries())
		}
		// The key moves back in the new owner's next pass, after its second
		// workspace's checks began: it stops there.
		f.store.reset()
		f.store.onAudit = func(n int) {
			if n == 2 {
				f.members.serving(nodes)
			}
		}
		f.clock.advance(time.Hour)
		b.round(ctx)
		f.store.onAudit = nil
		if got := f.store.audited(); len(got) != 2 {
			t.Fatalf("a pass whose key moved audited %v", got)
		}
		sums := f.summaries()
		if len(sums) != 3 || !says(sums[2], "due=4 audited=2 complete=false") {
			t.Fatalf("the moved pass's summary: %q", sums)
		}
		// The first owner takes it again, afresh: a pass at once. It loses it
		// a minute later and takes it back a minute after that, and passes at
		// once again, though Every has not passed since its last: what it
		// remembers is its tenure's.
		f.store.reset()
		a.round(ctx)
		if got := f.store.audited(); len(got) != 4 {
			t.Fatalf("the key's owner again audited %v", got)
		}
		f.members.serving(nodes, first)
		f.clock.advance(time.Minute)
		a.round(ctx)
		f.members.serving(nodes)
		f.clock.advance(time.Minute)
		f.store.reset()
		a.round(ctx)
		if got := f.store.audited(); len(got) != 4 {
			t.Fatalf("the key taken back within Every: audited %v", got)
		}
		if got := f.told(); len(got) != 0 {
			t.Fatalf("alerts %q", got)
		}
	})
}

// TestAStaleLeasedWorkspaceIsTold: a leased workspace whose checks keep
// failing is told once three hours have passed since it was first seen
// leased, and at each pass after while it stays so; a workspace audited, or
// one whose lease ends, is not; and a node that takes the key over, or
// takes it back, counts from its own tenure's first sight.
func TestAStaleLeasedWorkspaceIsTold(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFleetFixture()
		f.members.serving([]string{"node-a", "node-b"})
		view, _ := f.members.View()
		owner, _ := view.Owner(FleetKey)
		other := "node-a"
		if other == owner.Address {
			other = "node-b"
		}
		f.store.due = []store.FleetWorkspace{{Workspace: "broken", Enabled: true, Leased: true},
			{Workspace: "fine", Enabled: true, Leased: true}, {Workspace: "idle", Enabled: true}}
		f.store.failing = map[string]error{"broken": errors.New("unavailable")}
		fl := f.fleet(t, owner.Address)
		for hour := range 3 {
			fl.round(ctx)
			if got := f.told(); len(got) != 0 {
				t.Fatalf("hour %d: told %q", hour, got)
			}
			f.clock.advance(time.Hour)
		}
		fl.round(ctx)
		got := f.told()
		if len(got) != 1 || !strings.HasPrefix(got[0], "fleet_audit_stale broken: the fleet audit has not audited the "+
			"workspace, which has a lease open or draining, for 3h0m0s") {
			t.Fatalf("at three hours: told %q", got)
		}
		sums := f.summaries()
		if !says(sums[len(sums)-1], "due=3 audited=2 leased_due=2 leased_audited=1 faults=0 failed=1 stale=1") {
			t.Fatalf("the stale pass's summary: %q", sums[len(sums)-1])
		}
		// Audited again: no longer stale.
		f.store.failing = nil
		f.clock.advance(time.Hour)
		fl.round(ctx)
		if got := f.told(); len(got) != 1 {
			t.Fatalf("an audited workspace was told stale: %q", got)
		}
		// Failing again, it counts from that audit; its lease ending forgets it.
		f.store.failing = map[string]error{"broken": errors.New("unavailable")}
		for range 2 {
			f.clock.advance(time.Hour)
			fl.round(ctx)
		}
		f.store.due[0].Leased, f.store.failing = false, nil
		f.clock.advance(time.Hour)
		fl.round(ctx)
		if got := f.told(); len(got) != 1 {
			t.Fatalf("a workspace whose lease ended was told stale: %q", got)
		}
		f.store.failing = map[string]error{"broken": errors.New("unavailable")}
		// Leased again and failing: the key moves to the other node two hours
		// after this one first sees it so, and back an hour later. Each counts
		// from its own tenure's first sight: the other is not told at its
		// first pass, nor this one on taking the key back, three hours after
		// it first saw it; it is told three hours into its new tenure.
		f.store.due[0].Leased = true
		for range 3 {
			f.clock.advance(time.Hour)
			fl.round(ctx)
		}
		f.members.serving([]string{"node-a", "node-b"}, owner.Address)
		fl.round(ctx)
		next := f.fleet(t, other)
		f.clock.advance(time.Hour)
		next.round(ctx)
		f.members.serving([]string{"node-a", "node-b"})
		next.round(ctx)
		for hour := range 3 {
			f.clock.advance(time.Hour)
			fl.round(ctx)
			if got := f.told(); len(got) != 1 {
				t.Fatalf("hour %d of the tenure taken back: told %q", hour, got)
			}
		}
		f.clock.advance(time.Hour)
		fl.round(ctx)
		if got := f.told(); len(got) != 2 || !strings.HasPrefix(got[1], "fleet_audit_stale broken: ") {
			t.Fatalf("three hours into the tenure taken back: told %q", got)
		}
	})
}

// TestEveryStaleWorkspaceIsTold: a pass that finds several workspaces stale, as
// when no read of any is answered, tells each of them, one that has a lease and
// one that has none, one that was turned off since, once the allowance configured
// is over and not before; a read of the workspaces due that fails on the way
// takes nothing from the hours they have.
func TestEveryStaleWorkspaceIsTold(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "w-idle", Enabled: true}, {Workspace: "w-leased", Enabled: true, Leased: true},
			{Workspace: "w-more", ChangedAt: f.clock.now()}, {Workspace: "w-sound", Enabled: true, Leased: true}}
		no := errors.New("unavailable")
		f.store.failing = map[string]error{"w-idle": no, "w-leased": no, "w-more": no}
		fl := f.fleet(t, "node-a", func(c *FleetConfig) { c.Stale = 2 * time.Hour })
		const failing = "the fleet audit's checks of the workspace have not all run at any try for "
		for pass, stale := range []int{0, 0, 3, 3} {
			before := len(f.told())
			if pass > 0 {
				f.store.dueErr = no
				fl.round(context.Background())
				f.store.dueErr = nil
			}
			fl.round(context.Background())
			told, hours := slices.Sorted(slices.Values(f.told()[before:])), fmt.Sprintf("%dh0m0s", pass)
			if want := []string{"fleet_audit_stale w-idle: " + failing + hours, "fleet_audit_stale w-leased: the fleet audit has not " +
				"audited the workspace, which has a lease open or draining, for " + hours, "fleet_audit_stale w-more: " + failing + hours}[:stale]; !slices.Equal(told, want) {
				t.Fatalf("pass %d: told %q, want %q", pass+1, told, want)
			}
			if sums := f.summaries(); len(sums) != pass+1 || !says(sums[pass], fmt.Sprintf(
				"due=4 audited=1 leased_due=2 leased_audited=1 faults=0 failed=3 stale=%d complete=false", stale)) {
				t.Fatalf("pass %d: summaries %q", pass+1, sums)
			}
			f.clock.advance(time.Hour)
		}
	})
}

// TestANodeThatLeavesWaitsForNoRead: whichever read of the audit is under way
// when the node stops is ended with it, no other begins, and nothing is told or
// logged but the pass's lines, whose last counts the workspace whose checks
// were cut short among the failed, as it was not audited.
func TestANodeThatLeavesWaitsForNoRead(t *testing.T) {
	order := []string{"due", "identity", "booked_usage", "sums", "bookings", "winners"}
	for i, last := range order {
		t.Run(last, inBubble(func(t *testing.T) {
			f := newFleetFixture()
			f.members.serving([]string{"node-a"})
			f.store.due = []store.FleetWorkspace{{Workspace: "v", Enabled: true}, {Workspace: "w", Enabled: true}}
			f.store.leases = map[string][]store.LeaseBooking{"v": bookings("closed", 2*winnersLeases)}
			ctx, stop := context.WithCancel(context.Background())
			defer stop()
			var asked []string
			var ended error
			read := func(ctx context.Context, name string) error {
				asked = append(asked, name)
				if name != last {
					return nil
				}
				stop()
				<-ctx.Done()
				ended = ctx.Err()
				return ended
			}
			f.store.onDue = func(ctx context.Context) error { return read(ctx, "due") }
			f.store.onCheck = func(ctx context.Context, check, _ string) error { return read(ctx, check) }
			f.store.onRead = func(ctx context.Context, _ []string) error { return read(ctx, "winners") }
			f.fleet(t, "node-a").round(ctx)
			if !slices.Equal(asked, order[:i+1]) || !errors.Is(ended, context.Canceled) {
				t.Errorf("asked for %q, the last ended by %v, want %q and its being stopped", asked, ended, order[:i+1])
			}
			if len(f.told()) != 0 || len(f.lines) != len(f.audit()) {
				t.Errorf("told %q and logged %q", f.told(), f.lines)
			}
			if sums := f.summaries(); i == 0 && len(sums) != 0 || i > 0 && (len(sums) != 1 ||
				!says(sums[0], "due=2 audited=0 leased_due=0 leased_audited=0 faults=0 failed=1 stale=0 complete=false")) {
				t.Errorf("summaries %q", sums)
			}
		}))
	}
}

// TestANodeStoppedAsItReadsTheWorkspacesAuditsNone: it writes that none was
// audited, and calls that no failure.
func TestANodeStoppedAsItReadsTheWorkspacesAuditsNone(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
		ctx, stop := context.WithCancel(context.Background())
		f.store.onDue = func(context.Context) error { stop(); return nil }
		f.fleet(t, "node-a").round(ctx)
		if sums := f.summaries(); len(f.store.audited()) != 0 || len(f.told()) != 0 || len(sums) != 1 ||
			!says(sums[0], "due=1 audited=0 faults=0 failed=0 stale=0 complete=false") {
			t.Errorf("audited %q, told %q, summaries %q", f.store.audited(), f.told(), sums)
		}
	})
}

// TestTheAuditGoesByItsConfiguration, each of whose times differs here from what
// a node is given.
func TestTheAuditGoesByItsConfiguration(t *testing.T) {
	const s, m, h = time.Second, time.Minute, time.Hour
	ctx := context.Background()
	fixture := func(due ...store.FleetWorkspace) *fleetFixture {
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = due
		return f
	}
	one, two := store.FleetWorkspace{Workspace: "a", Enabled: true}, store.FleetWorkspace{Workspace: "b", Enabled: true}
	t.Run("Within", inBubble(func(t *testing.T) {
		f := fixture(one, two)
		began := f.clock.now()
		f.store.due[0].ChangedAt, f.store.due[1].ChangedAt = began.Add(-6*h), began.Add(-5*h)
		f.fleet(t, "node-a", func(c *FleetConfig) { c.Within = 5 * h }).round(ctx)
		if got := f.store.audited(); !slices.Equal(got, []string{"b", "a"}) || !f.store.dueSince.Equal(began.Add(-5*h)) {
			t.Errorf("audited %q of those since %v", got, f.store.dueSince)
		}
	}))
	t.Run("Rate", inBubble(func(t *testing.T) {
		f := fixture(one, two)
		f.fleet(t, "node-a", func(c *FleetConfig) { c.Rate = 2 }).round(ctx)
		if at := f.store.at; len(at) != 2 || at[1].Sub(at[0]) != s/2 {
			t.Errorf("audited at %v, want half a second between", at)
		}
	}))
	t.Run("Progress", inBubble(func(t *testing.T) {
		leased := one
		leased.Leased = true
		f := fixture(leased, two)
		f.store.problems = map[string][]string{"a": {"p0"}}
		f.store.took = 2 * m // each of a workspace's four checks but the winners'
		f.fleet(t, "node-a", func(c *FleetConfig) { c.Progress, c.Deadline = 8*m, h }).round(ctx)
		lines, at := f.auditAt()
		if len(at) != 3 || at[1].Sub(at[0]) != 8*m || at[2].Sub(at[0]) != 16*m {
			t.Fatalf("wrote its lines at %v, want one between after eight minutes", at)
		}
		if !says(lines[1], "due=2 audited=1 leased_due=1 leased_audited=1 faults=1 failed=0 stale=0 complete=false ended=false") {
			t.Errorf("the line between: %q", lines[1])
		}
	}))
	t.Run("Check", inBubble(func(t *testing.T) {
		f := fixture(one)
		stopped, stop := context.WithTimeout(ctx, 20*m)
		defer stop()
		began := time.Now()
		var passes []time.Duration
		f.store.onDue = func(context.Context) error { passes = append(passes, time.Since(began)); return nil }
		err := f.fleet(t, "node-a", func(c *FleetConfig) { c.Clock, c.Every, c.Check = time.Now, 10*m, 7*m }).Run(stopped)
		if want := []time.Duration{0, 14 * m}; !errors.Is(err, context.DeadlineExceeded) || !slices.Equal(passes, want) {
			t.Errorf("passes at %v, and %v; want them at %v", passes, err, want)
		}
	}))
	t.Run("Deadline", inBubble(func(t *testing.T) {
		f := fixture(one)
		f.store.onDue = func(ctx context.Context) error { return answersIn(ctx, -1) }
		began := time.Now()
		f.fleet(t, "node-a", func(c *FleetConfig) { c.Deadline = 7 * s }).round(ctx)
		if took := time.Since(began); took != 7*s || len(f.lines) != 1 || !strings.HasSuffix(f.lines[0], " DeadlineExceeded") {
			t.Errorf("the read of the workspaces due took %v, logged %q", took, f.lines)
		}
	}))
}

// TestAFaultIsNotAnAuditThatDidNotRun: a leased workspace whose checks all run
// and find a fault is told of the fault at every pass, and never as one that
// has not been audited.
func TestAFaultIsNotAnAuditThatDidNotRun(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true, Leased: true}}
		f.store.problems = map[string][]string{"w": {"p1"}}
		fl := f.fleet(t, "node-a")
		var want []string
		for pass := range 6 {
			fl.round(context.Background())
			want = append(want, "fleet_audit_fault w: the fleet audit's identity check: p1")
			if got := f.told(); !slices.Equal(got, want) {
				t.Fatalf("pass %d: told %q, want %q", pass+1, got, want)
			}
			if sums := f.summaries(); len(sums) != pass+1 || !says(sums[pass],
				"due=1 audited=1 leased_due=1 leased_audited=1 faults=1 failed=0 stale=0 complete=true") {
				t.Fatalf("pass %d: summaries %q", pass+1, sums)
			}
			f.clock.advance(time.Hour)
		}
	})
}

// TestAPassThatIsStoppedTellsNoStaleness: a node that is leaving stops its pass,
// which says nothing of a workspace it could not audit; the next pass that is not
// stopped does.
func TestAPassThatIsStoppedTellsNoStaleness(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true, Leased: true}}
		f.store.failing = map[string]error{"w": errors.New("unavailable")}
		fl := f.fleet(t, "node-a")
		for range 3 {
			fl.round(context.Background())
			f.clock.advance(time.Hour)
		}
		stopped, stop := context.WithCancel(context.Background())
		f.store.onAudit = func(int) { stop() }
		fl.round(stopped)
		if got := f.told(); len(got) != 0 || stopped.Err() == nil {
			t.Fatalf("a stopped pass: told %q, stopped %v", got, stopped.Err())
		}
		f.store.onAudit = nil
		f.clock.advance(time.Hour)
		fl.round(context.Background())
		if got := f.told(); len(got) != 1 || !strings.HasPrefix(got[0], "fleet_audit_stale w: ") {
			t.Fatalf("the next pass: told %q", got)
		}
	})
}

// onlyFails makes one check of workspace w fail at each pass, with a lease whose
// winners are read and agree when it is not the list of leases that fails.
func onlyFails(failing string) func(*fleetFixture, int) {
	return func(f *fleetFixture, _ int) {
		f.store.failing = nil
		f.store.leases = map[string][]store.LeaseBooking{"w": bookings("closed", 1)}
		f.store.onCheck = func(_ context.Context, check, _ string) error {
			if check == failing {
				return errors.New("unavailable")
			}
			return nil
		}
	}
}

// TestAWorkspaceWhoseChecksKeepFailingIsTold: a workspace whose checks fail at
// every try for three hours is told, and at each pass after, though it has no
// lease, or has one at some passes and none at others; one pass whose checks
// all ran, its leaving the workspaces due, or the key's leaving the node each
// begins its hours again; and a workspace that is told as leased is told once.
func TestAWorkspaceWhoseChecksKeepFailingIsTold(t *testing.T) {
	ctx := context.Background()
	unavailable := map[string]error{"w": errors.New("unavailable")}
	const failing = "fleet_audit_stale w: the fleet audit's checks of the workspace have not all run at any try for "
	const leased = "fleet_audit_stale w: the fleet audit has not audited the workspace, which has a lease open or draining, for "
	for _, tc := range []struct {
		name string
		// leased is whether the workspace has a lease, by pass.
		leased func(pass int) bool
		// between changes the fixture before the pass numbered, of eight an
		// hour apart, the first numbered 0.
		between func(f *fleetFixture, pass int)
		want    []string
	}{
		{"never leased", func(int) bool { return false }, nil,
			[]string{failing + "3h0m0s", failing + "4h0m0s", failing + "5h0m0s", failing + "6h0m0s", failing + "7h0m0s"}},
		{"leased now and then", func(pass int) bool { return pass%2 == 0 }, nil,
			[]string{failing + "3h0m0s", failing + "4h0m0s", failing + "5h0m0s", failing + "6h0m0s", failing + "7h0m0s"}},
		{"leased from the third pass", func(pass int) bool { return pass >= 2 }, nil,
			[]string{failing + "3h0m0s", failing + "4h0m0s", leased + "3h0m0s", leased + "4h0m0s", leased + "5h0m0s"}},
		{"audited once", func(int) bool { return false }, func(f *fleetFixture, pass int) {
			f.store.failing = unavailable
			if pass == 2 {
				f.store.failing = nil
			}
		}, []string{failing + "3h0m0s", failing + "4h0m0s"}},
		{"not due once", func(int) bool { return false }, func(f *fleetFixture, pass int) {
			f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
			if pass == 2 {
				f.store.due = nil
			}
		}, []string{failing + "3h0m0s", failing + "4h0m0s"}},
		// Tried first a fifth of a second into its pass, after another one, it
		// is that much short of three hours at the pass three hours later.
		{"just short of three hours", func(int) bool { return false }, func(f *fleetFixture, pass int) {
			f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
			switch pass {
			case 0:
				f.store.due = append(f.store.due, store.FleetWorkspace{Workspace: "a", Enabled: true})
			case 1: // an hour after the first pass began, not ended
				f.clock.advance(-time.Second / 5)
			}
		}, []string{failing + "4h0m0s", failing + "5h0m0s", failing + "6h0m0s", failing + "7h0m0s"}},
		{"only the identity check", func(int) bool { return false }, onlyFails("identity"),
			[]string{failing + "3h0m0s", failing + "4h0m0s", failing + "5h0m0s", failing + "6h0m0s", failing + "7h0m0s"}},
		{"only the booked usage check", func(int) bool { return false }, onlyFails("booked_usage"),
			[]string{failing + "3h0m0s", failing + "4h0m0s", failing + "5h0m0s", failing + "6h0m0s", failing + "7h0m0s"}},
		{"only the sums check", func(int) bool { return false }, onlyFails("sums"),
			[]string{failing + "3h0m0s", failing + "4h0m0s", failing + "5h0m0s", failing + "6h0m0s", failing + "7h0m0s"}},
		{"only the list of leases", func(int) bool { return false }, onlyFails("bookings"),
			[]string{failing + "3h0m0s", failing + "4h0m0s", failing + "5h0m0s", failing + "6h0m0s", failing + "7h0m0s"}},
		// No check fails by itself: the first has the time of the two beside it,
		// ten seconds of each pass, told in whole minutes.
		{"the identity check takes the Deadline", func(int) bool { return false }, func(f *fleetFixture, _ int) {
			f.store.failing = nil
			f.store.leases = map[string][]store.LeaseBooking{"w": bookings("closed", 1)}
			f.store.onCheck = func(_ context.Context, check, _ string) error {
				if check == "identity" {
					f.clock.advance(10 * time.Second)
				}
				return nil
			}
		}, []string{failing + "3h1m0s", failing + "4h1m0s", failing + "5h1m0s", failing + "6h1m0s", failing + "7h1m0s"}},
		// Its winners check alone fails, each time after a read that was good,
		// from the first pass to the fifth; the first also reads closed leases
		// that it needs not read again.
		{"the winners after a good read", func(pass int) bool { return pass%2 == 0 }, func(f *fleetFixture, pass int) {
			f.store.failing = nil
			live := bookings("live", 20)
			for i := range live {
				live[i].Closed = false
			}
			f.store.leases = map[string][]store.LeaseBooking{"w": append(live, bookings("closed", 21)...)}
			f.store.onRead = func(_ context.Context, leases []string) error {
				if pass < 5 && leases[0] == "closed-20" {
					return context.DeadlineExceeded
				}
				return nil
			}
		}, []string{failing + "3h0m0s", failing + "4h0m0s"}},
		// The hour of each pass but the fifth is over before its leases are
		// read, a third of an hour each time, and the next begins an hour later.
		{"the winners take more than the hour", func(pass int) bool { return pass%2 == 0 }, func(f *fleetFixture, pass int) {
			f.store.failing, f.store.leases = nil, nil
			if pass != 4 {
				live := bookings("live", 100)
				for i := range live {
					live[i].Closed = false
				}
				f.store.leases = map[string][]store.LeaseBooking{"w": live}
			}
			f.store.onRead = func(context.Context, []string) error {
				f.clock.advance(20 * time.Minute)
				return nil
			}
		}, []string{failing + "3h0m0s", failing + "5h0m0s", failing + "7h0m0s", failing + "3h0m0s", failing + "5h0m0s"}},
		// The hours count from the first try, ten minutes into its pass,
		// and not from that pass's beginning.
		{"first tried late in a pass", func(int) bool { return false }, func(f *fleetFixture, pass int) {
			f.store.due = []store.FleetWorkspace{{Workspace: "a-slow", Enabled: true}, {Workspace: "w", Enabled: true}}
			f.store.onCheck = func(_ context.Context, check, workspace string) error {
				if pass == 0 && check == "identity" && workspace == "a-slow" {
					f.clock.advance(10 * time.Minute)
				}
				return nil
			}
		}, []string{failing + "3h0m0s", failing + "4h0m0s", failing + "5h0m0s", failing + "6h0m0s", failing + "7h0m0s"}},
		// And from when that try began, though it took ten minutes to fail.
		{"slow to fail at first", func(int) bool { return false }, func(f *fleetFixture, pass int) {
			f.store.onCheck = func(_ context.Context, check, _ string) error {
				if pass == 0 && check == "identity" {
					f.clock.advance(10 * time.Minute)
				}
				return nil
			}
		}, []string{failing + "3h10m0s", failing + "4h10m0s", failing + "5h10m0s", failing + "6h10m0s", failing + "7h10m0s"}},
		// The hours of one leased all along count from the end of its last
		// audit, which took ten minutes, whatever has failed since.
		{"audited slowly once", func(int) bool { return true }, func(f *fleetFixture, pass int) {
			f.store.failing = unavailable
			if pass == 0 {
				f.store.failing = nil
			}
			f.store.leases = map[string][]store.LeaseBooking{"w": bookings("closed", 1)}
			f.store.onRead = func(context.Context, []string) error {
				f.clock.advance(10 * time.Minute)
				return nil
			}
		}, []string{leased + "3h0m0s", leased + "4h0m0s", leased + "5h0m0s", leased + "6h0m0s", leased + "7h0m0s"}},
		// The fifth pass spends its hour on another workspace, never tried
		// before, and does not come to this one, which is told all the same.
		{"its turn not reached once", func(int) bool { return false }, func(f *fleetFixture, pass int) {
			f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
			if pass == 4 {
				f.store.due = append(f.store.due, store.FleetWorkspace{Workspace: "z-new", Enabled: true})
			}
			f.store.onCheck = func(_ context.Context, _, workspace string) error {
				if workspace == "z-new" {
					f.clock.advance(time.Hour)
				}
				return nil
			}
		}, []string{failing + "3h0m0s", failing + "5h0m0s", failing + "6h0m0s", failing + "7h0m0s", failing + "8h0m0s"}},
		{"the key away once", func(int) bool { return false }, func(f *fleetFixture, pass int) {
			f.members.serving([]string{"node-a"})
			if pass == 2 {
				f.members.serving([]string{"node-a"}, "node-a")
			}
		}, []string{failing + "3h0m0s", failing + "4h0m0s"}},
	} {
		t.Run(tc.name, inBubble(func(t *testing.T) {
			f := newFleetFixture()
			f.members.serving([]string{"node-a"})
			f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
			f.store.failing = unavailable
			fl := f.fleet(t, "node-a")
			for pass := range 8 {
				if tc.between != nil {
					tc.between(f, pass)
				}
				if len(f.store.due) > 0 {
					f.store.due[0].Leased = tc.leased(pass)
				}
				before, passes := len(f.told()), len(f.summaries())
				fl.round(ctx)
				told := fmt.Sprintf("stale=%d", len(f.told())-before)
				if sums := f.summaries(); len(sums) > passes && !says(sums[len(sums)-1], told) {
					t.Errorf("pass %d: summary %q, want %s", pass, sums[len(sums)-1], told)
				}
				f.clock.advance(time.Hour)
			}
			if got := f.told(); !slices.Equal(got, tc.want) {
				t.Fatalf("told %q, want %q", got, tc.want)
			}
		}))
	}
}

// TestAFaultNeitherHidesNorEndsAFailure: a workspace that has a fault, told at
// each pass that finds it, and a check that fails is told for both. A pass whose
// checks all ran ends the hours of the failure though it found the fault, and
// the next failure begins them again.
func TestAFaultNeitherHidesNorEndsAFailure(t *testing.T) {
	for _, tc := range []struct {
		name string
		put  func(*fakeFleetStore)
	}{
		{"of its identity", func(s *fakeFleetStore) { s.problems = map[string][]string{"w": {"a problem"}} }},
		{"of a lease's packs", func(s *fakeFleetStore) { s.wrong = map[string]string{"closed-00": "its packs charge less"} }},
	} {
		t.Run(tc.name, inBubble(func(t *testing.T) {
			f := newFleetFixture()
			f.members.serving([]string{"node-a"})
			f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
			tc.put(f.store)
			fl := f.fleet(t, "node-a")
			for pass, stale := range []bool{false, false, false, true, false, false, false, false, true, true} {
				onlyFails(map[bool]string{false: "sums"}[pass == 4])(f, pass)
				before := len(f.told())
				fl.round(context.Background())
				want, counts := []string{"fleet_audit_fault w: "}, "audited=0 faults=1 failed=1 stale=0 complete=false"
				if pass == 4 {
					counts = "audited=1 faults=1 failed=0 stale=0 complete=true"
				}
				if stale {
					want, counts = append(want, "fleet_audit_stale w: "), "audited=0 faults=1 failed=1 stale=1 complete=false"
				}
				if got := f.told()[before:]; !slices.EqualFunc(got, want, strings.HasPrefix) {
					t.Errorf("pass %d told %q, want %q", pass, got, want)
				}
				if sums := f.summaries(); len(sums) != pass+1 || !says(sums[pass], counts) {
					t.Errorf("pass %d: summaries %q, want %s last", pass, sums, counts)
				}
				f.clock.advance(time.Hour)
			}
		}))
	}
}

// TestAKeyThatMovesDuringAPassEndsTheTenure: a pass that sees its key gone, before
// the first workspace, at a later one, before the first read of one's winners, between two, or only once
// the last workspace's checks are done, tells of nothing stale and forgets what it
// remembered, though the key is back before the next round: that round makes
// a pass at once, which reads every lease again and counts the hours that
// checks fail from its own first try. Before a read it stops there, its
// workspace not audited.
func TestAKeyThatMovesDuringAPassEndsTheTenure(t *testing.T) {
	ctx := context.Background()
	for _, tc := range []struct {
		name string
		// at is what the third pass is doing when the key leaves: the check
		// and the workspace, or the first lease of a read of winners.
		check, workspace, lease string
		summary                 string
		reads                   int
	}{
		{"while it reads which are due", "due", "", "", "due=3 audited=0 leased_due=2 leased_audited=0 faults=0 failed=0 stale=0 complete=false", 0},
		{"before a workspace", "sums", "a", "", "due=3 audited=2 leased_due=1 leased_audited=1 faults=0 failed=0 stale=0 complete=false", 2},
		{"before the first read", "bookings", "m", "", "due=3 audited=0 leased_due=1 leased_audited=0 faults=0 failed=0 stale=0 complete=false", 0},
		{"between two reads", "", "", "live-00", "due=3 audited=0 leased_due=1 leased_audited=0 faults=0 failed=0 stale=0 complete=false", 1},
		{"during the last workspace", "bookings", "z", "", "due=3 audited=2 leased_due=1 leased_audited=1 faults=0 failed=1 stale=0 complete=false", 2},
	} {
		t.Run(tc.name, inBubble(func(t *testing.T) {
			f := newFleetFixture()
			f.members.serving([]string{"node-a"})
			old := f.clock.now().Add(-30 * 24 * time.Hour)
			f.store.due = []store.FleetWorkspace{{Workspace: "a", Enabled: true, ChangedAt: f.clock.now()},
				{Workspace: "m", Enabled: true, ChangedAt: old}, {Workspace: "z", Enabled: true, ChangedAt: old}}
			leases := bookings("live", 21)
			for i := range leases {
				leases[i].Closed = false
			}
			f.store.leases = map[string][]store.LeaseBooking{"m": append(leases, bookings("closed", 3)...)}
			f.store.failing = map[string]error{"z": errors.New("unavailable")}
			fl := f.fleet(t, "node-a")
			hour := func() {
				f.clock.advance(time.Hour)
				fl.round(ctx)
			}
			hour()
			hour()
			hour()
			f.store.reads()
			// "z" has failed for two hours, and the next pass would tell it.
			leave := func() { f.members.serving([]string{"node-a"}, "node-a") }
			f.store.onCheck = func(_ context.Context, check, workspace string) error {
				if check == tc.check && workspace == tc.workspace {
					leave()
				}
				return nil
			}
			f.store.onDue = func(ctx context.Context) error { return f.store.onCheck(ctx, "due", "") }
			f.store.onRead = func(_ context.Context, leases []string) error {
				if leases[0] == tc.lease {
					leave()
				}
				return nil
			}
			f.mu.Lock()
			f.lines = nil
			f.at = nil
			f.mu.Unlock()
			f.store.due[1].Leased = true
			// The first in order is then one without winners to read, before
			// which the key is asked for too.
			f.store.due[0].Leased = tc.check == "due"
			hour()
			f.store.onDue, f.store.onCheck, f.store.onRead = nil, nil, nil
			sums := f.summaries()
			if len(sums) != 1 || !says(sums[0], tc.summary) {
				t.Fatalf("summaries %q, want %q", sums, tc.summary)
			}
			if got := f.store.reads(); len(got) != tc.reads {
				t.Fatalf("read %q, want %d", got, tc.reads)
			}
			// Back before the next round.
			f.members.serving([]string{"node-a"})
			f.clock.advance(time.Minute)
			fl.round(ctx)
			if got := f.store.reads(); len(got) != 2 || len(got[0]) != 20 || len(got[1]) != 4 {
				t.Fatalf("the new tenure's first pass read %q, want all the leases", got)
			}
			hour()
			hour()
			if got := f.told(); len(got) != 0 {
				t.Fatalf("two hours into the new tenure: told %q", got)
			}
			hour()
			if got := f.told(); len(got) != 1 || !strings.HasPrefix(got[0], "fleet_audit_stale z: ") {
				t.Fatalf("three hours into the new tenure: told %q", got)
			}
		}))
	}
}

// TestAKeyThatMovesIsNoFailure: a workspace whose reads stop because the key
// moved has no failed check in the journal.
func TestAKeyThatMovesIsNoFailure(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
		f.store.leases = map[string][]store.LeaseBooking{"w": bookings("closed", 21)}
		f.store.onRead = func(context.Context, []string) error {
			f.members.serving([]string{"node-a"}, "node-a")
			return nil
		}
		f.fleet(t, "node-a").round(context.Background())
		if got := f.store.reads(); len(got) != 1 {
			t.Fatalf("read %q, want one read", got)
		}
		if lines := f.audit(); len(lines) != 2 || len(f.lines) != 2 || !says(lines[1], "audited=0 failed=0") {
			t.Fatalf("logged %q, want the pass's first and last lines alone", f.lines)
		}
	})
}

// bookings are n closed leases named by prefix and their number, the first of
// which booked nothing.
func bookings(prefix string, n int) []store.LeaseBooking {
	out := make([]store.LeaseBooking, n)
	for i := range out {
		out[i] = store.LeaseBooking{LeaseID: fmt.Sprintf("%s-%02d", prefix, i), Closed: true, Version: 5, Consumed: int64(7 * i)}
	}
	return out
}

// sameReads says whether the reads named the leases wanted, read by read,
// whatever the order within each.
func sameReads(got, want [][]string) bool {
	return slices.EqualFunc(got, want, func(got, want []string) bool {
		return slices.Equal(slices.Sorted(slices.Values(got)), slices.Sorted(slices.Values(want)))
	})
}

// ids are the leases' IDs.
func ids(leases []store.LeaseBooking) []string {
	out := make([]string, len(leases))
	for i, l := range leases {
		out[i] = l.LeaseID
	}
	return out
}

// TestAClosedLeasesWinnersAreReadOnce: a pass reads the packs of every lease
// there, twenty leases a read, those not closed first; the next reads those
// not closed again, one closed since, and a closed one whose row is not the
// one it checked, whichever column differs, and no other; and a node that
// takes the key back, or a workspace that is due again, reads them all.
func TestAClosedLeasesWinnersAreReadOnce(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}, {Workspace: "v", Enabled: true}}
		closed := bookings("closed", 24)
		live := []store.LeaseBooking{{LeaseID: "live-a", Version: 3, Consumed: 2}, {LeaseID: "live-b", Version: 1}}
		// The other workspace has a lease of the same ID, which is another's.
		f.store.leases = map[string][]store.LeaseBooking{"w": append(slices.Clone(closed), live...), "v": closed[:1]}
		fl := f.fleet(t, "node-a")
		pass := func(what string, want ...[]string) {
			t.Helper()
			f.clock.advance(time.Hour)
			fl.round(ctx)
			if got := f.store.reads(); !sameReads(got, want) {
				t.Fatalf("%s: read %q, want %q", what, got, want)
			}
			sums := f.summaries()
			if last := sums[len(sums)-1]; !says(last, "faults=0 failed=0") {
				t.Fatalf("%s: summary %q", what, last)
			}
		}
		all := append(ids(live), ids(closed)...)
		pass("the first pass", []string{"closed-00"}, all[:20], all[20:])
		pass("nothing changed", []string{"live-a", "live-b"})
		// One of the live ones closes, a lease is granted, and the oldest goes.
		grown := append(slices.Clone(closed[1:]), store.LeaseBooking{LeaseID: "live-a", Closed: true, Version: 4, Consumed: 2},
			live[1], store.LeaseBooking{LeaseID: "live-c", Version: 1})
		f.store.leases["w"] = grown
		pass("one closed", []string{"live-b", "live-c", "live-a"})
		// What is kept is the closed ones there, not the one that went.
		if got, want := slices.Sorted(maps.Keys(fl.checked["w"])), slices.Sorted(slices.Values(append(ids(closed[1:]), "live-a"))); !slices.Equal(got, want) {
			t.Fatalf("remembers %q, want %q", got, want)
		}
		pass("and is read once", []string{"live-b", "live-c"})
		// A list that can't be read leaves what was checked as it was.
		f.store.onCheck = func(_ context.Context, check, workspace string) error {
			if check == "bookings" && workspace == "w" {
				return errors.New("unavailable")
			}
			return nil
		}
		f.clock.advance(time.Hour)
		fl.round(ctx)
		if got := f.store.reads(); len(got) != 0 {
			t.Fatalf("without the list: read %q", got)
		}
		f.store.onCheck = nil
		pass("the list back", []string{"live-b", "live-c"})
		// So does a read of the workspaces due that fails.
		f.store.dueErr = errors.New("unavailable")
		f.clock.advance(time.Hour)
		fl.round(ctx)
		f.store.dueErr = nil
		pass("the workspaces due read again", []string{"live-b", "live-c"})
		for what, change := range map[string]func(*store.LeaseBooking){
			"the version": func(l *store.LeaseBooking) { l.Version++ },
			"consumed":    func(l *store.LeaseBooking) { l.Consumed++ },
			"fault usage": func(l *store.LeaseBooking) { l.FaultUsage++ },
		} {
			changed := slices.Clone(grown)
			change(&changed[3])
			f.store.leases["w"] = changed
			pass(what+" changed", []string{"live-b", "live-c", changed[3].LeaseID})
			pass(what+" as it was checked", []string{"live-b", "live-c"})
			f.store.leases["w"] = grown
			pass(what+" back", []string{"live-b", "live-c", changed[3].LeaseID})
		}
		// Not due for a pass: forgotten. The key away for a round: all are.
		every := append([]string{"live-b", "live-c"}, ids(grown[:len(grown)-2])...)
		both := f.store.due
		f.store.due = both[1:]
		pass("w not due")
		f.store.due = both
		pass("w due again", every[:20], every[20:])
		f.members.serving([]string{"node-a"}, "node-a")
		fl.round(ctx)
		f.members.serving([]string{"node-a"})
		pass("the key taken back", []string{"closed-00"}, every[:20], every[20:])
	})
}

// TestAWinnersFaultIsToldAtEveryPass: a closed lease whose packs do not agree
// with its row is a fault at every pass while they do not, and so are the
// problems found before a read that failed, the first three by their text and
// the rest by their number; once they agree, it is read once more and no longer
// told. The leases of a read that finds none are read once,
// whatever an earlier read of the pass found.
func TestAWinnersFaultIsToldAtEveryPass(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
		closed := bookings("closed", 65)
		f.store.leases = map[string][]store.LeaseBooking{"w": closed}
		// Three of one read, and one of another.
		f.store.wrong = map[string]string{"closed-21": "p21", "closed-22": "p22", "closed-39": "p39", "closed-64": "p64"}
		const four = "p21; p22; p39 (and 1 more)"
		// As the store does, a read that fails gives what it found before.
		fl := f.fleet(t, "node-a")
		const fault = "fleet_audit_fault w: the fleet audit's winners check: "
		var want []string
		pass := func(what, told, counts string, reads ...[]string) {
			t.Helper()
			if told != "" {
				want = append(want, fault+told)
			}
			f.clock.advance(time.Hour)
			fl.round(ctx)
			if got := f.told(); !slices.Equal(got, want) {
				t.Fatalf("%s: told %q, want %q", what, got, want)
			}
			if got := f.store.reads(); !sameReads(got, reads) {
				t.Fatalf("%s: read %q, want %q", what, got, reads)
			}
			sums := f.summaries()
			if last := sums[len(sums)-1]; !says(last, counts) {
				t.Fatalf("%s: summary %q, want %q", what, last, counts)
			}
		}
		all := ids(closed)
		pass("the first pass", four, "audited=1 leased_due=0 leased_audited=0 faults=1 failed=0",
			all[:20], all[20:40], all[40:60], all[60:])
		pass("the second", four, "audited=1 leased_due=0 leased_audited=0 faults=1 failed=0 ", all[20:40], all[60:])
		// The second read fails: the first's problem is told all the same, and
		// what the second had found.
		f.store.onRead = func(_ context.Context, leases []string) error {
			if leases[0] == "closed-60" {
				return errors.New("unavailable")
			}
			return nil
		}
		pass("a read that fails", four, "audited=0 leased_due=0 leased_audited=0 faults=1 failed=1 ", all[20:40], all[60:])
		// So is it when the read that fails had found nothing.
		f.store.wrong = map[string]string{"closed-21": "p21"}
		pass("a read that fails and finds nothing", "p21", "audited=0 leased_due=0 leased_audited=0 faults=1 failed=1 ", all[20:40], all[60:])
		// And a problem that only the read that fails had found, before any other.
		f.store.onRead = func(_ context.Context, leases []string) error {
			if leases[0] == "closed-20" {
				return errors.New("unavailable")
			}
			return nil
		}
		pass("the first read fails with what it found", "p21", "audited=0 leased_due=0 leased_audited=0 faults=1 failed=1 ", all[20:40])
		f.store.onRead, f.store.wrong = nil, nil
		pass("mended", "", "audited=1 leased_due=0 leased_audited=0 faults=0 failed=0 ", all[20:40], all[60:])
		pass("and read once", "", "audited=1 leased_due=0 leased_audited=0 faults=0 failed=0 ")
	})
}

// TestTheWinnersCheckGoesOnWhereItStopped: a read that fails ends the
// workspace's check for the pass, logged by its class, the workspace not
// audited; the pass goes on to the next workspace, and the next pass reads
// what was not read, not what was.
func TestTheWinnersCheckGoesOnWhereItStopped(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}, {Workspace: "x", Enabled: true}}
		closed := bookings("closed", 60)
		f.store.leases = map[string][]store.LeaseBooking{"w": closed, "x": bookings("other", 1)}
		refused := "closed-20"
		f.store.onRead = func(_ context.Context, leases []string) error {
			if leases[0] == refused {
				return context.DeadlineExceeded
			}
			return nil
		}
		fl := f.fleet(t, "node-a")
		fl.round(ctx)
		all := ids(closed)
		if got, want := f.store.reads(), [][]string{all[:20], all[20:40], {"other-00"}}; !sameReads(got, want) {
			t.Fatalf("read %q, want %q", got, want)
		}
		if sums := f.summaries(); !says(sums[0], "due=2 audited=1 leased_due=0 leased_audited=0 faults=0 failed=1") {
			t.Fatalf("summary %q", sums)
		}
		f.mu.Lock()
		logged := slices.Clone(f.lines)
		f.mu.Unlock()
		if !slices.Contains(logged, "auditor: fleet audit: the winners check of a workspace failed: DeadlineExceeded") {
			t.Fatalf("logged %q", logged)
		}
		refused = ""
		f.clock.advance(time.Hour)
		fl.round(ctx)
		if got, want := f.store.reads(), [][]string{all[20:40], all[40:]}; !sameReads(got, want) {
			t.Fatalf("the next pass read %q, want %q", got, want)
		}
		if sums := f.summaries(); !says(sums[1], "due=2 audited=2 leased_due=0 leased_audited=0 faults=0 failed=0") {
			t.Fatalf("summary %q", sums)
		}
	})
}

// TestTheWinnersReadsEndWithTheirPass: a workspace whose reads take longer
// than the pass's hour is not audited, and each pass goes on where the last
// stopped until all its leases are read. A read begins only within the hour.
func TestTheWinnersReadsEndWithTheirPass(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
		closed := bookings("closed", 100)
		f.store.leases = map[string][]store.LeaseBooking{"w": closed}
		f.store.onRead = func(context.Context, []string) error {
			f.clock.advance(20 * time.Minute)
			return nil
		}
		fl := f.fleet(t, "node-a")
		all := ids(closed)
		fl.round(ctx)
		if got, want := f.store.reads(), [][]string{all[:20], all[20:40], all[40:60]}; !sameReads(got, want) {
			t.Fatalf("the first pass read %q, want %q", got, want)
		}
		fl.round(ctx)
		if got, want := f.store.reads(), [][]string{all[60:80], all[80:]}; !sameReads(got, want) {
			t.Fatalf("the second pass read %q, want %q", got, want)
		}
		sums := f.summaries()
		if len(sums) != 2 || !says(sums[0], "audited=0 failed=1") || !says(sums[1], "audited=1 failed=0") {
			t.Fatalf("summaries %q", sums)
		}
	})
}

// answersIn answers a check that takes took, or never ends when it is negative,
// under the check's context.
func answersIn(ctx context.Context, took time.Duration) error {
	var done <-chan time.Time
	if took >= 0 {
		done = time.After(took)
	}
	select {
	case <-done:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// TestTheChecksHaveTheirDeadlines: the checks beside the winners' share one
// Deadline, whichever of them hangs, and the winners' reads have theirs all
// the same; the list of the leases has its own; and what is left of the
// pass's hour, counted from the pass's beginning and not from a workspace's,
// ends any of them sooner. A workspace one of whose checks was ended is not
// audited, and the journal has one line of it, for that check.
func TestTheChecksHaveTheirDeadlines(t *testing.T) {
	const s = time.Second
	for _, tc := range []struct {
		name string
		// every is the pass's length, and took what each check takes, by its
		// workspace and name, 0 when it is not here and never when -1.
		every time.Duration
		took  map[string]time.Duration
		want  time.Duration
		reads int
		sum   string
		// ended is the check that the journal names, none when all are done.
		ended string
		// deadline is the configured one, ten seconds when it is not here.
		deadline time.Duration
	}{
		{"all in time", time.Hour, map[string]time.Duration{"a identity": 4 * s, "a booked_usage": 3 * s, "a sums": 2 * s,
			"a bookings": 9 * s, "a winners": 9 * s}, 27 * s, 1, "audited=2 leased_due=0 leased_audited=0 faults=0 failed=0 complete=true", "", 0},
		{"the first hangs", time.Hour, map[string]time.Duration{"a identity": -1, "a winners": 9 * s}, 19 * s, 1,
			"audited=1 leased_due=0 leased_audited=0 faults=0 failed=1 complete=false", CheckIdentity, 0},
		{"with another Deadline", time.Hour, map[string]time.Duration{"a identity": -1, "a bookings": 6 * s, "a winners": 6 * s},
			19 * s, 1, "audited=1 leased_due=0 leased_audited=0 faults=0 failed=1 complete=false", CheckIdentity, 7 * s},
		{"the second hangs", time.Hour, map[string]time.Duration{"a identity": 4 * s, "a booked_usage": -1, "a winners": 9 * s},
			19 * s, 1, "audited=1 leased_due=0 leased_audited=0 faults=0 failed=1 complete=false", CheckBookedUsage, 0},
		{"the last of the three hangs", time.Hour, map[string]time.Duration{"a identity": 4 * s, "a booked_usage": 3 * s,
			"a sums": -1, "a winners": 9 * s}, 19 * s, 1, "audited=1 leased_due=0 leased_audited=0 faults=0 failed=1 complete=false", CheckSums, 0},
		{"the list hangs", time.Hour, map[string]time.Duration{"a identity": 9 * s, "a bookings": -1}, 19 * s, 0,
			"audited=1 leased_due=0 leased_audited=0 faults=0 failed=1 complete=false", CheckWinners, 0},
		{"the list hangs with another Deadline", time.Hour, map[string]time.Duration{"a bookings": -1}, 7 * s, 0,
			"audited=1 leased_due=0 leased_audited=0 faults=0 failed=1 complete=false", CheckWinners, 7 * s},
		{"a read of the winners hangs", time.Hour, map[string]time.Duration{"a bookings": 9 * s, "a winners": -1}, 19 * s, 1,
			"audited=1 leased_due=0 leased_audited=0 faults=0 failed=1 complete=false", CheckWinners, 0},
		{"a read of the winners hangs with another Deadline", time.Hour, map[string]time.Duration{"a bookings": 6 * s, "a winners": -1},
			13 * s, 1, "audited=1 leased_due=0 leased_audited=0 faults=0 failed=1 complete=false", CheckWinners, 7 * s},
		{"the pass ends in the three", 12 * s, map[string]time.Duration{"a winners": 8 * s, "b identity": -1}, 12 * s, 1,
			"audited=1 leased_due=0 leased_audited=0 faults=0 failed=1 complete=false", CheckIdentity, 0},
		{"the pass ends in the list", 12 * s, map[string]time.Duration{"a winners": 8 * s, "b bookings": -1}, 12 * s, 1,
			"audited=1 leased_due=0 leased_audited=0 faults=0 failed=1 complete=false", CheckWinners, 0},
		{"the pass ends in a read", 12 * s, map[string]time.Duration{"a sums": 8 * s, "a winners": 9 * s}, 12 * s, 1,
			"audited=0 leased_due=0 leased_audited=0 faults=0 failed=1 complete=false", CheckWinners, 0},
		{"a read ends just before the pass", 12 * s, map[string]time.Duration{"a sums": 4 * s, "a winners": 8*s - 1}, 12*s - 1, 1,
			"audited=2 leased_due=0 leased_audited=0 faults=0 failed=0 complete=true", "", 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				f := newFleetFixture()
				f.members.serving([]string{"node-a"})
				f.store.due = []store.FleetWorkspace{{Workspace: "a", Enabled: true}, {Workspace: "b", Enabled: true}}
				f.store.leases = map[string][]store.LeaseBooking{"a": bookings("closed", 1)}
				f.store.onCheck = func(ctx context.Context, check, workspace string) error {
					return answersIn(ctx, tc.took[workspace+" "+check])
				}
				f.store.onRead = func(ctx context.Context, _ []string) error { return answersIn(ctx, tc.took["a winners"]) }
				fl := f.fleet(t, "node-a", func(c *FleetConfig) {
					c.Clock, c.Every, c.Deadline = time.Now, tc.every, cmp.Or(tc.deadline, 10*s)
					c.sleep = func(context.Context, time.Duration) error { return nil }
				})
				began := time.Now()
				fl.round(context.Background())
				if took := time.Since(began); took != tc.want {
					t.Errorf("the pass took %v, want %v", took, tc.want)
				}
				if got := f.store.reads(); len(got) != tc.reads {
					t.Errorf("read %q, want %d", got, tc.reads)
				}
				if sums := f.summaries(); len(sums) != 1 || !says(sums[0], tc.sum) {
					t.Errorf("summary %q, want %q", sums, tc.sum)
				}
				// The checks whose time that one took say nothing.
				lines := slices.DeleteFunc(slices.Clone(f.lines), func(l string) bool {
					return strings.HasPrefix(l, "fastpath fleet audit: ")
				})
				if tc.ended == "" && len(lines) != 0 || tc.ended != "" && (len(lines) != 1 ||
					!strings.Contains(lines[0], tc.ended+" check") || !strings.HasSuffix(lines[0], " DeadlineExceeded")) {
					t.Errorf("logged %q, want one line of the %s check", lines, tc.ended)
				}
			})
		})
	}
}

// TestNoReadBeginsOnceItsTimeIsUp: a check, the list of a workspace's leases or
// a read of their winners that ends with the pass's hour is the last one, though
// it has its answer, and the workspace is not audited: its problems are told and
// the leases found to agree are not read again, but one that fails goes on
// failing. One nanosecond before the hour it is audited. The three checks beside
// the winners' end so with their Deadline too, and the winners are then checked
// all the same. The journal has one line of it, for the check that was not done.
func TestNoReadBeginsOnceItsTimeIsUp(t *testing.T) {
	order := []string{"identity", "booked_usage", "sums", "bookings", "winners"}
	for _, tc := range []struct {
		last string
		took time.Duration
		asks int // of order
		ok   bool
		line string // the check that the journal names
		// lease is the workspace's one: "agrees", "wrong" when its packs do
		// not, "remembered" when it was read by an earlier pass, or "none".
		lease string
	}{
		{"identity", time.Hour, 1, false, CheckBookedUsage, "agrees"},
		{"booked_usage", time.Hour, 2, false, CheckSums, "agrees"},
		{"sums", time.Hour, 3, false, CheckWinners, "agrees"},
		{"bookings", time.Hour, 4, false, CheckWinners, "agrees"},
		{"bookings", time.Hour, 4, false, CheckWinners, "remembered"},
		{"bookings", time.Hour, 4, false, CheckWinners, "none"},
		{"winners", time.Hour, 5, false, CheckWinners, "agrees"},
		{"winners", time.Hour, 5, false, CheckWinners, "wrong"},
		{"winners", time.Hour - 1, 5, true, "", "agrees"},
		{"bookings", time.Hour - 1, 4, true, "", "remembered"},
		{"bookings", time.Hour - 1, 4, true, "", "none"},
	} {
		t.Run(fmt.Sprint(tc.last, tc.took, tc.lease), inBubble(func(t *testing.T) {
			f := newFleetFixture()
			f.members.serving([]string{"node-a"})
			f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
			f.store.leases = map[string][]store.LeaseBooking{"w": bookings("closed", 1)}
			f.store.problems = map[string][]string{"w": {"a problem"}}
			told := []string{"fleet_audit_fault w: ", "fleet_audit_stale w: "}
			if tc.lease == "none" {
				f.store.leases = nil
			}
			if tc.lease == "wrong" {
				f.store.wrong = map[string]string{"closed-00": "its packs charge less"}
				told = slices.Insert(told, 1, "fleet_audit_fault w: ")
			}
			var asked []string
			ask := func(check string) {
				asked = append(asked, check)
				if check == tc.last {
					f.clock.advance(tc.took)
				}
			}
			f.store.onCheck = func(_ context.Context, check, _ string) error { ask(check); return nil }
			f.store.onRead = func(context.Context, []string) error { ask("winners"); return nil }
			fl := f.fleet(t, "node-a")
			fl.failingSince["w"] = f.clock.now().Add(-2 * time.Hour)
			if tc.lease == "remembered" {
				fl.checked["w"] = map[string]store.LeaseBooking{"closed-00": f.store.leases["w"][0]}
			}
			fl.round(context.Background())
			if !slices.Equal(asked, order[:tc.asks]) {
				t.Errorf("asked %q, want %q", asked, order[:tc.asks])
			}
			counts := "audited=0 failed=1 complete=false"
			if tc.ok {
				counts, told = "audited=1 failed=0 complete=true", told[:1]
			}
			if sums := f.summaries(); len(sums) != 1 || !says(sums[0], counts) {
				t.Errorf("summary %q, want %s", sums, counts)
			}
			if got := f.told(); !slices.EqualFunc(got, told, strings.HasPrefix) {
				t.Errorf("told %q, want %q", got, told)
			}
			var lines []string
			for _, l := range f.lines {
				if !strings.HasPrefix(l, "fastpath fleet audit: ") {
					lines = append(lines, l)
				}
			}
			if tc.line == "" && len(lines) != 0 || tc.line != "" && (len(lines) != 1 || !strings.Contains(lines[0], tc.line+" check")) {
				t.Errorf("logged %q, want one line of the %s check", lines, tc.line)
			}
			asked = nil
			f.store.onCheck, f.store.onRead = nil, nil
			f.store.reads()
			f.clock.advance(time.Hour)
			fl.round(context.Background())
			again := 1
			if tc.lease == "none" || tc.lease == "remembered" || tc.asks == 5 && tc.lease == "agrees" {
				again = 0
			}
			if got := len(f.store.reads()); got != again {
				t.Errorf("%d reads of winners in the next pass, want %d", got, again)
			}
		}))
	}

	// The Deadline of the three, which leaves the pass its hour.
	bubble.Test(t, func(t *testing.T) {
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
		f.store.leases = map[string][]store.LeaseBooking{"w": bookings("closed", 1)}
		var asked []string
		f.store.onCheck = func(_ context.Context, check, _ string) error {
			if asked = append(asked, check); check == "identity" {
				f.clock.advance(10 * time.Second)
			}
			return nil
		}
		f.fleet(t, "node-a").round(context.Background())
		if got := f.store.reads(); !slices.Equal(asked, []string{"identity", "bookings"}) || len(got) != 1 {
			t.Errorf("the Deadline over with the identity check: asked %q and read %q", asked, got)
		}
		if sums := f.summaries(); len(sums) != 1 || !says(sums[0], "audited=0 failed=1 stale=0 complete=false") {
			t.Errorf("the Deadline over with the identity check: summary %q", sums)
		}
	})
}

// TestAReadHasNoMoreThanWhatIsLeft: a node held up on its way to a read, after
// it looked at the clock, gives the read what is left until its end and not what
// was left when it looked; and once the end has come, the read does not begin.
func TestAReadHasNoMoreThanWhatIsLeft(t *testing.T) {
	const left = 10 * time.Second
	for _, held := range []time.Duration{0, 4 * time.Second, left - 1, left, left + time.Second} {
		bubble.Test(t, func(t *testing.T) {
			f := newFleetFixture()
			fl := f.fleet(t, "node-a", func(c *FleetConfig) {
				c.Clock = func() time.Time {
					now := time.Now()
					time.Sleep(held)
					return now
				}
			})
			end := time.Now().Add(left)
			var until []time.Time
			err := fl.read(context.Background(), end, func(ctx context.Context) error {
				at, _ := ctx.Deadline()
				until = append(until, at)
				return nil
			})
			if held < left && (err != nil || len(until) != 1 || !until[0].Equal(end)) {
				t.Errorf("held up %v: the reads end at %v, want one that ends at %v (%v)", held, until, end, err)
			}
			if held >= left && (!errors.Is(err, errTimeUp) || len(until) != 0) {
				t.Errorf("held up %v: %d reads and %v, want none", held, len(until), err)
			}
		})
	}
}

// TestAFaultIsToldThoughItsPassStops: the problems of the leases read are told
// when the pass's hour ends, or its key leaves, before the next read.
func TestAFaultIsToldThoughItsPassStops(t *testing.T) {
	for name, stop := range map[string]func(f *fleetFixture){
		"the hour ends":  func(f *fleetFixture) { f.clock.advance(time.Hour) },
		"the key leaves": func(f *fleetFixture) { f.members.serving([]string{"node-a"}, "node-a") },
	} {
		t.Run(name, inBubble(func(t *testing.T) {
			f := newFleetFixture()
			f.members.serving([]string{"node-a"})
			f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
			f.store.leases = map[string][]store.LeaseBooking{"w": bookings("closed", 21)}
			f.store.wrong = map[string]string{"closed-03": "p3"}
			f.store.onRead = func(context.Context, []string) error { stop(f); return nil }
			f.fleet(t, "node-a").round(context.Background())
			if got := f.store.reads(); len(got) != 1 {
				t.Fatalf("read %q, want one read", got)
			}
			if got := f.told(); !slices.Equal(got, []string{"fleet_audit_fault w: the fleet audit's winners check: p3"}) {
				t.Errorf("told %q, want the problem found", got)
			}
			if sums := f.summaries(); len(sums) != 1 || !says(sums[0], "audited=0 faults=1") {
				t.Errorf("summary %q", sums)
			}
		}))
	}
}

// TestALeasedWorkspaceWhoseTurnNeverComesIsTold: a workspace leased all along
// that no pass reaches, since each spends its hour on one never tried before,
// is told once it has been leased for three hours, though no check of it failed.
func TestALeasedWorkspaceWhoseTurnNeverComesIsTold(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.onCheck = func(_ context.Context, check, workspace string) error {
			if workspace == "w" {
				t.Errorf("the %s check of the workspace that no pass reaches", check)
			}
			f.clock.advance(time.Hour)
			return nil
		}
		fl := f.fleet(t, "node-a")
		var ages []string
		for pass := range 4 {
			f.store.due = []store.FleetWorkspace{{Workspace: fmt.Sprint("new-", pass), Leased: true, Enabled: true},
				{Workspace: "w", Leased: true, Enabled: true}}
			fl.round(context.Background())
			for _, told := range f.told()[len(ages):] {
				if !strings.HasPrefix(told, "fleet_audit_stale w: ") {
					t.Fatalf("after pass %d told %q", pass, told)
				}
				ages = append(ages, fmt.Sprint(pass, " ", told[strings.LastIndex(told, " ")+1:]))
			}
		}
		if want := []string{"2 3h0m0s", "3 4h0m0s"}; !slices.Equal(ages, want) {
			t.Errorf("told at %q, want %q", ages, want)
		}
	})
}

// TestALongWorkspaceWritesItsPassesLines: a workspace whose reads take most of
// an hour does not keep its pass from writing its line every half an hour,
// before it is done.
func TestALongWorkspaceWritesItsPassesLines(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
		f.store.leases = map[string][]store.LeaseBooking{"w": bookings("closed", 90)}
		f.store.onRead = func(context.Context, []string) error {
			f.clock.advance(9 * time.Minute)
			return nil
		}
		began := f.clock.now()
		f.fleet(t, "node-a").round(context.Background())
		lines, at := f.auditAt()
		if len(lines) != 3 || at[1].Sub(began) != 36*time.Minute || at[2].Sub(began) != 45*time.Minute ||
			!strings.HasSuffix(lines[1], " complete=false took_ms=2160000 ended=false") {
			t.Fatalf("lines %q at %v", lines, at)
		}
	})
}

// TestEachWinnersReadHasItsOwnDeadline: reads of seven seconds each, five of
// them, all run under a Deadline of ten, though they take 35 together, and so
// do the other checks beside them; a read that never answers is ended at the
// Deadline, and what the pass read before it is not read again.
func TestEachWinnersReadHasItsOwnDeadline(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "w", Enabled: true}}
		closed := bookings("closed", 100)
		f.store.leases = map[string][]store.LeaseBooking{"w": closed}
		hang := ""
		f.store.onRead = func(ctx context.Context, leases []string) error {
			if leases[0] == hang {
				return answersIn(ctx, -1)
			}
			return answersIn(ctx, 7*time.Second)
		}
		fl := f.fleet(t, "node-a", func(c *FleetConfig) { c.Clock, c.sleep = time.Now, nil })
		began := time.Now()
		fl.round(ctx)
		if took := time.Since(began); took != 35*time.Second || len(f.store.reads()) != 5 {
			t.Fatalf("five reads of seven seconds took %v", took)
		}
		if sums := f.summaries(); !says(sums[0], "audited=1 failed=0") {
			t.Fatalf("summary %q", sums)
		}
		// 24 leases closed since, in two reads; the second hangs.
		more := bookings("later", 24)
		f.store.leases["w"] = append(closed, more...)
		hang = "later-20"
		time.Sleep(time.Hour)
		began = time.Now()
		fl.round(ctx)
		if took := time.Since(began); took != 17*time.Second {
			t.Fatalf("a read of seven seconds and one that hangs took %v", took)
		}
		if sums := f.summaries(); !says(sums[1], "audited=0 failed=1") {
			t.Fatalf("summary %q", sums)
		}
		f.store.reads()
		hang = ""
		time.Sleep(time.Hour)
		fl.round(ctx)
		if got, want := f.store.reads(), [][]string{ids(more[20:])}; !sameReads(got, want) {
			t.Fatalf("after the read that hung: read %q, want %q", got, want)
		}
	})
}

// TestEveryPassWritesItsSummary: a pass with nothing due writes its lines,
// its start and its summary, complete, so the line's absence means no pass ran, not that nothing was
// due; a read of the workspaces due that fails writes none and is tried at
// the next round, not an Every later.
func TestEveryPassWritesItsSummary(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.dueErr = errors.New("unavailable")
		fl := f.fleet(t, "node-a")
		fl.round(ctx)
		if got := f.audit(); len(got) != 0 {
			t.Fatalf("a failed read wrote %q", got)
		}
		f.mu.Lock()
		logged := slices.Clone(f.lines)
		f.mu.Unlock()
		if len(logged) != 1 || logged[0] != "auditor: fleet audit: reading the workspaces due failed: other" {
			t.Fatalf("a failed read logged %q", logged)
		}
		f.store.dueErr = nil
		f.clock.advance(time.Minute)
		fl.round(ctx)
		got := f.audit()
		if want := []string{
			"fastpath fleet audit: due=0 audited=0 leased_due=0 leased_audited=0 faults=0 failed=0 stale=0 " +
				"complete=false took_ms=0 ended=false",
			"fastpath fleet audit: due=0 audited=0 leased_due=0 leased_audited=0 faults=0 failed=0 stale=0 " +
				"complete=true took_ms=0 ended=true",
		}; !slices.Equal(got, want) {
			t.Fatalf("a pass with nothing due: %q, want %q", got, want)
		}
		// A node that does not own the key writes nothing.
		f.fleet(t, "node-b").round(ctx)
		if got := f.audit(); len(got) != 2 {
			t.Fatalf("a node not the owner wrote %q", got)
		}
	})
}

// TestTheLinesNeverGoQuietForAPass: back to back, a pass with nothing due
// and then one that runs its whole hour, every workspace's checks taking
// their full ten seconds, the rounds a minute apart as Run's: the lines the
// absence policy counts are never 90 minutes apart, nor further apart than
// Every and Check, though the two summaries are two hours apart: the long
// pass writes a line as it begins and another half an hour in.
func TestTheLinesNeverGoQuietForAPass(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.took = 2500 * time.Millisecond // four checks: the ten seconds
		fl := f.fleet(t, "node-a")
		start := f.clock.now()
		fl.round(ctx)
		for i := range 1000 {
			f.store.due = append(f.store.due, store.FleetWorkspace{Workspace: fmt.Sprintf("w-%04d", i), Enabled: true})
		}
		for f.clock.now().Sub(start) < 4*time.Hour {
			f.clock.advance(time.Minute)
			fl.round(ctx)
		}
		lines, at := f.auditAt()
		sums := f.summaries()
		if len(sums) < 3 || !says(sums[0], "due=0") || !says(sums[1], "complete=false took_ms=3600000") {
			t.Fatalf("not a short pass and then an hour-long one: %q", sums)
		}
		// The hour-long pass wrote its counts as it went, half an hour in.
		progressed := false
		for _, l := range lines {
			var took int64
			if i := strings.Index(l, " took_ms="); i >= 0 && strings.HasSuffix(l, " ended=false") {
				_, _ = fmt.Sscanf(l[i:], " took_ms=%d", &took)
			}
			progressed = progressed || (took >= (30*time.Minute).Milliseconds() && took < time.Hour.Milliseconds())
		}
		if !progressed {
			t.Fatalf("no line as the hour-long pass went: %q", lines)
		}
		var widest time.Duration
		for i := 1; i < len(at); i++ {
			widest = max(widest, at[i].Sub(at[i-1]))
		}
		if widest >= 90*time.Minute || widest > time.Hour+time.Minute {
			t.Fatalf("the lines were %v apart at widest: %q at %v", widest, lines, at)
		}
		if end := f.clock.now(); end.Sub(at[len(at)-1]) >= 90*time.Minute {
			t.Fatalf("no line since %v", at[len(at)-1])
		}
	})
}

// TestAFailingWorkspaceTakesItsTurn: a workspace whose checks keep failing
// is never audited, but it was tried, so the rotation passes it by until
// the others have had their turn, rather than putting it first in every
// pass; and the tries are the tenure's.
func TestAFailingWorkspaceTakesItsTurn(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "l", Enabled: true, Leased: true},
			{Workspace: "r-a", Enabled: true}, {Workspace: "r-b", Enabled: true}, {Workspace: "r-c", Enabled: true},
			{Workspace: "r-d", Enabled: true}}
		f.store.failing = map[string]error{"r-a": errors.New("unavailable")}
		// Three a pass.
		fl := f.fleet(t, "node-a", func(c *FleetConfig) { c.Every = 600 * time.Millisecond })
		for i, want := range [][]string{{"l", "r-a", "r-b"}, {"l", "r-c", "r-d"}, {"l", "r-a", "r-b"}} {
			f.store.reset()
			fl.round(ctx)
			if got := f.store.audited(); !slices.Equal(got, want) {
				t.Fatalf("pass %d audited %v, want %v", i+1, got, want)
			}
		}
		// The key lost and taken back: the tries are forgotten with the
		// tenure, so the order starts afresh.
		f.members.serving([]string{"node-a"}, "node-a")
		fl.round(ctx)
		f.members.serving([]string{"node-a"})
		f.store.reset()
		fl.round(ctx)
		if got, want := f.store.audited(), []string{"l", "r-a", "r-b"}; !slices.Equal(got, want) {
			t.Fatalf("the key taken back: audited %v, want %v", got, want)
		}
	})
}

// TestAFaultNamesTheWorkspaceAndTheCheck: a check's problems are a fault of
// the workspace naming the check, its first three problems and how many
// more; a store's refusal on what the rows hold is a fault, any other
// failure is not.
func TestAFaultNamesTheWorkspaceAndTheCheck(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFleetFixture()
		f.members.serving([]string{"node-a"})
		f.store.due = []store.FleetWorkspace{{Workspace: "many", Enabled: true}, {Workspace: "rows", Enabled: true},
			{Workspace: "past", Enabled: true}, {Workspace: "down", Enabled: true}}
		f.store.problems = map[string][]string{"many": {"p1", "p2", "p3", "p4", "p5"}}
		f.store.failing = map[string]error{"rows": fmt.Errorf("reading: %w", store.ErrCreditRowsIncomplete),
			"past": fmt.Errorf("adding: %w", store.ErrSumsPastInt64), "down": errors.New("unavailable")}
		f.fleet(t, "node-a").round(context.Background())
		got := f.told()
		want := []string{
			"fleet_audit_fault many: the fleet audit's identity check: p1; p2; p3 (and 2 more)",
		}
		for _, refused := range []struct{ workspace, what string }{
			{"past", "adding: " + store.ErrSumsPastInt64.Error()},
			{"rows", "reading: " + store.ErrCreditRowsIncomplete.Error()},
		} {
			for _, check := range []string{"identity", "booked_usage", "sums", "winners"} {
				want = append(want, "fleet_audit_fault "+refused.workspace+": the fleet audit's "+check+" check: "+
					refused.what)
			}
		}
		if !slices.Equal(got, want) {
			t.Fatalf("told %q, want %q", got, want)
		}
		if sums := f.summaries(); len(sums) != 1 || !says(sums[0], "due=4 audited=3 faults=9 failed=1") {
			t.Fatalf("summary %q", sums)
		}
	})
}

// TestTheFleetAuditFindsSeededFaults, on the emulator: of four workspaces
// with a lease and a booking, one whose credit row reserves more than its
// lease holds, one whose lease decides an authorization twice and one
// whose usage is below what its lease booked each raise their own check's
// fault, and the one whose rows keep them raises none.
func TestTheFleetAuditFindsSeededFaults(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID("fleet")[:20], nil)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	s, err := store.New(db, store.Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000,
		RequiredTier: 3})
	if err != nil {
		t.Fatal(err)
	}
	exec := func(sql string, params map[string]any) {
		t.Helper()
		if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{SQL: sql, Params: params})
			return err
		}); err != nil {
			t.Fatal(err)
		}
	}
	// booked is a workspace with a lease of 30 and one settle of 10 booked
	// with its winner; twice books the same winner again.
	booked := func(twice bool) string {
		t.Helper()
		ws := storetest.UniqueID("ws")
		if _, err := db.Apply(ctx, []*spanner.Mutation{storetest.Enabled(ws), storetest.Member(grantee.Node, grantee.Epoch),
			spanner.InsertMap("tr_credit_balance", map[string]any{"workspace_id": ws, "shard": int64(0),
				"total_credits": int64(100_000), "trust_tier": int64(3)})}); err != nil {
			t.Fatal(err)
		}
		ref := store.LeaseRef{Workspace: ws, LeaseID: store.NewLeaseID()}
		got, err := s.Grant(ctx, store.GrantRequest{Workspace: ws, LeaseID: ref.LeaseID, Region: "us-central1",
			Owner: grantee, Amount: 30, KeyStatusVersion: 7})
		if err != nil || got.Refused != "" {
			t.Fatalf("the grant: %+v %v", got, err)
		}
		version := int64(0)
		for seq := int64(1); seq <= 1 || (twice && seq <= 2); seq++ {
			results, _, err := s.Commit(ctx, []store.CommitRequest{{Ref: ref, ReadVersion: version, AppliedSeq: seq,
				Money:   []store.MoneyOp{store.Book(10, 0)},
				Winners: []store.Winner{{AuthorizationID: "auth-1", Kind: "settle", Charge: 10, RecordID: "rec-1"}}}})
			if err != nil || len(results) != 1 || results[0].Refused != "" {
				t.Fatalf("the commit at %d: %+v %v", version, results, err)
			}
			version = results[0].NewVersion
		}
		return ws
	}
	clean, identity, winners, usage := booked(false), booked(false), booked(true), booked(false)
	exec(`UPDATE tr_credit_balance SET reserved = reserved + 5 WHERE workspace_id = @w`, map[string]any{"w": identity})
	exec(`UPDATE tr_credit_balance SET total_usage = 0 WHERE workspace_id = @w`, map[string]any{"w": usage})

	f := newFleetFixture()
	f.members.serving([]string{"node-a"})
	// The time is the emulator's to take: guard only ends a test that hangs.
	fl := f.fleet(t, "node-a", func(c *FleetConfig) { c.Store, c.Clock, c.sleep, c.Deadline = s, time.Now, nil, guard })
	fl.round(ctx)
	byWorkspace := map[string][]string{}
	for _, alert := range f.told() {
		kind, rest, _ := strings.Cut(alert, " ")
		ws, what, _ := strings.Cut(rest, ": ")
		if kind != KindFleetAuditFault {
			t.Fatalf("an alert of kind %q: %q", kind, alert)
		}
		byWorkspace[ws] = append(byWorkspace[ws], what)
	}
	want := map[string]string{
		identity: "the fleet audit's identity check: shard 0 reserves 25; its live leases' donors hold 20",
		winners:  "the fleet audit's winners check: lease ",
		usage:    "the fleet audit's booked_usage check: shard 0 books 0 of usage, below the 10",
	}
	if len(byWorkspace) != len(want) {
		t.Fatalf("faults %v, want one each for %v", byWorkspace, slices.Collect(maps.Keys(want)))
	}
	for ws, prefix := range want {
		if got := byWorkspace[ws]; len(got) != 1 || !strings.HasPrefix(got[0], prefix) {
			t.Errorf("%s: faults %q, want one beginning %q", ws, got, prefix)
		}
	}
	if got := byWorkspace[winners]; len(got) == 1 && !strings.Contains(got[0], "decides authorization auth-1 twice") {
		t.Errorf("the duplicate winner's fault: %q", got)
	}
	if _, ok := byWorkspace[clean]; ok {
		t.Errorf("the clean workspace: %q", byWorkspace[clean])
	}
	if sums := f.summaries(); len(sums) != 1 || !strings.HasPrefix(sums[0],
		"fastpath fleet audit: due=4 audited=4 leased_due=4 leased_audited=4 faults=3 failed=0 stale=0 complete=true ") {
		t.Fatalf("summary %q", sums)
	}
}
