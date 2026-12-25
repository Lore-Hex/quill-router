package ring

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"runtime"
	"slices"
	"sort"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// fake is the store's membership as the store's own tests hold it
// (internal/store/membership_test.go): a join takes the address's next
// epoch, a heartbeat lands only with the row's epoch, a leaving row stays
// leaving, and a member is live while its heartbeat is younger than liveFor
// at the read, all on one clock that stands for Spanner's.
type fake struct {
	mu      sync.Mutex
	now     time.Time
	liveFor time.Duration
	rows    map[string]*store.Member
	fail    error
	// beats counts the heartbeats that landed, attempts every one tried.
	beats    map[string]int
	attempts map[string]int
}

func newFake() *fake {
	return &fake{now: time.Date(2026, 10, 8, 12, 0, 0, 0, time.UTC), liveFor: 3 * time.Second,
		rows: map[string]*store.Member{}, beats: map[string]int{}, attempts: map[string]int{}}
}

func (f *fake) Join(ctx context.Context, address string, roles []string) (int64, time.Time, error) {
	if err := ctx.Err(); err != nil {
		return 0, time.Time{}, err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.fail != nil {
		return 0, time.Time{}, f.fail
	}
	if address == "" || len(roles) == 0 {
		return 0, time.Time{}, errors.New("a member needs an address and roles")
	}
	f.now = f.now.Add(time.Millisecond)
	epoch := int64(1)
	if r, ok := f.rows[address]; ok {
		epoch = r.Epoch + 1
	}
	f.rows[address] = &store.Member{Address: address, Epoch: epoch, Roles: slices.Clone(roles), State: store.Serving,
		StartedAt: f.now, HeartbeatAt: f.now}
	return epoch, f.now, nil
}

func (f *fake) Heartbeat(ctx context.Context, address string, epoch int64, state string) (bool, time.Time, error) {
	if err := ctx.Err(); err != nil {
		return false, time.Time{}, err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.attempts[address]++
	if f.fail != nil {
		return false, time.Time{}, f.fail
	}
	if state != store.Serving && state != store.Leaving && state != store.Withdrawn {
		return false, time.Time{}, fmt.Errorf("no member state %q", state)
	}
	f.now = f.now.Add(time.Millisecond)
	r, ok := f.rows[address]
	if !ok || r.Epoch != epoch || (r.State == store.Leaving && state != store.Leaving) {
		return false, f.now, nil
	}
	r.State, r.HeartbeatAt = state, f.now
	f.beats[address]++
	return true, f.now, nil
}

func (f *fake) Members(ctx context.Context) ([]store.Member, time.Time, error) {
	if err := ctx.Err(); err != nil {
		return nil, time.Time{}, err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.fail != nil {
		return nil, time.Time{}, f.fail
	}
	var out []store.Member
	for _, r := range f.rows {
		m := *r
		m.Roles = slices.Clone(r.Roles)
		m.Live = f.now.Sub(m.HeartbeatAt) < f.liveFor
		out = append(out, m)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Address < out[j].Address })
	return out, f.now, nil
}

func (f *fake) advance(d time.Duration) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.now = f.now.Add(d)
}

func (f *fake) setFail(err error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.fail = err
}

func (f *fake) row(address string) store.Member {
	f.mu.Lock()
	defer f.mu.Unlock()
	return *f.rows[address]
}

func (f *fake) beatCount(address string) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.beats[address]
}

func (f *fake) attemptCount(address string) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.attempts[address]
}

// tick ticks a node's or a watcher's loop, which must be ready for it with
// no time passing: a loop takes a tick only once its step before has ended.
func tick(t *testing.T, ticks chan<- time.Time) {
	t.Helper()
	synctest.Wait()
	select {
	case ticks <- time.Now():
	default:
		t.Fatal("the loop took no tick")
	}
}

// atOnce receives what c has once the bubble's goroutines are at rest, with
// no time passing, so code that waits first, however briefly, fails.
func atOnce[T any](t *testing.T, c <-chan T, otherwise string) T {
	t.Helper()
	synctest.Wait()
	select {
	case v := <-c:
		return v
	default:
		t.Fatal(otherwise)
	}
	panic("unreachable")
}

const ringFrame = "github.com/Lore-Hex/quill-router/fastpath/internal/ring."

// blockedIn reports whether a goroutine is blocked for reason, as the
// runtime names the wait ("chan receive", "sync.Mutex.Lock"), with fn (such
// as "(*Watcher).Stop") the first frame of this package on its stack.
func blockedIn(fn, reason string) bool {
	buf := make([]byte, 1<<16)
	for {
		n := runtime.Stack(buf, true)
		if n < len(buf) {
			buf = buf[:n]
			break
		}
		buf = make([]byte, 2*len(buf))
	}
	for _, g := range strings.Split(string(buf), "\n\n") {
		header, frames, _ := strings.Cut(g, "\n")
		if !strings.Contains(header, " ["+reason+"]") && !strings.Contains(header, " ["+reason+",") {
			continue
		}
		for _, line := range strings.Split(frames, "\n") {
			if strings.HasPrefix(line, ringFrame) {
				if strings.HasPrefix(line, ringFrame+fn+"(") {
					return true
				}
				break
			}
		}
	}
	return false
}

func owners(n int) []store.Member {
	var out []store.Member
	for i := range n {
		out = append(out, store.Member{Address: fmt.Sprintf("10.0.0.%d:8443", i+1), Roles: []string{OwnerRole},
			State: store.Serving, Live: true})
	}
	return out
}

func keys(n int) []string {
	var out []string
	for i := range n {
		out = append(out, ShardKey(fmt.Sprintf("ws-%d", i/16), int64(i%16)))
	}
	return out
}

// TestScoreIsFixed: every process scores alike. A change to Score moves
// almost every shard at once, across a fleet running two versions.
func TestScoreIsFixed(t *testing.T) {
	for _, c := range []struct {
		address, key string
		want         uint64
	}{
		{"10.0.0.1:8443", "ws-1/0", 0x9dd26672c688f7cd},
		{"10.0.0.2:8443", "ws-1/0", 0x73ce448d7cb73001},
	} {
		if got := Score(c.address, c.key); got != c.want {
			t.Errorf("Score(%q, %q) = %#x, want %#x", c.address, c.key, got, c.want)
		}
	}
	if ShardKey("ws-1", 0) != "ws-1/0" {
		t.Errorf("ShardKey is %q", ShardKey("ws-1", 0))
	}
}

// TestOwnerIsTheHighestScoreAmongServingOwners: only live, serving members
// with the owner role take leases, and of them the highest score wins.
func TestOwnerIsTheHighestScoreAmongServingOwners(t *testing.T) {
	members := owners(4)
	members[0].Live = false
	members[1].State = store.Leaving
	members[2].Roles = []string{"frontdoor"}
	members = append(members, store.Member{Address: "10.0.0.9:8443", Roles: []string{"frontdoor", OwnerRole},
		State: store.Withdrawn, Live: true})
	v := View{Members: members}
	if got := v.Owners(); len(got) != 1 || got[0].Address != members[3].Address {
		t.Fatalf("the owners are %+v", got)
	}
	for _, k := range keys(50) {
		if m, ok := v.Owner(k); !ok || m.Address != members[3].Address {
			t.Fatalf("%s's owner is %+v %v", k, m, ok)
		}
	}
	all := View{Members: owners(5)}
	for _, k := range keys(200) {
		m, ok := all.Owner(k)
		if !ok {
			t.Fatalf("%s has no owner", k)
		}
		for _, other := range all.Members {
			if s := Score(other.Address, k); s > Score(m.Address, k) {
				t.Fatalf("%s goes to %s, and %s scores higher", k, m.Address, other.Address)
			}
		}
	}
	if _, ok := (View{Members: members[:3]}).Owner("ws/0"); ok {
		t.Fatal("a view with no serving owner names one")
	}
}

// TestAMemberGoingOrComingMovesOnlyItsShards: rendezvous hashing's point.
// When a member goes, only the shards it owned move; when one comes, shards
// move only to it.
func TestAMemberGoingOrComingMovesOnlyItsShards(t *testing.T) {
	ten := View{Members: owners(10)}
	nine := View{Members: slices.Delete(slices.Clone(ten.Members), 4, 5)}
	gone := ten.Members[4].Address
	moved := 0
	for _, k := range keys(10000) {
		before, _ := ten.Owner(k)
		after, _ := nine.Owner(k)
		switch {
		case before.Address == gone:
			moved++
		case before.Address != after.Address:
			t.Fatalf("%s moved from %s to %s, and %s went", k, before.Address, after.Address, gone)
		}
		back, _ := ten.Owner(k)
		if back.Address != before.Address {
			t.Fatalf("%s's owner is not stable", k)
		}
	}
	if moved < 800 || moved > 1200 {
		t.Fatalf("%d of 10,000 shards were the gone member's", moved)
	}
}

// TestShardsSpreadEvenly: each of ten owners gets about a tenth.
func TestShardsSpreadEvenly(t *testing.T) {
	v := View{Members: owners(10)}
	count := map[string]int{}
	for _, k := range keys(10000) {
		m, _ := v.Owner(k)
		count[m.Address]++
	}
	for _, m := range v.Members {
		if n := count[m.Address]; n < 800 || n > 1200 {
			t.Errorf("%s owns %d of 10,000 shards", m.Address, n)
		}
	}
}

func TestANodeJoinsAndHeartbeats(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFake()
		ctx := context.Background()
		n, err := Start(ctx, f, "a:1", []string{OwnerRole}, time.Millisecond)
		if err != nil || n.Epoch() != 1 || n.State() != store.Serving {
			t.Fatalf("the start: %+v %v", n, err)
		}
		time.Sleep(2 * time.Millisecond)
		synctest.Wait()
		if got := f.beatCount("a:1"); got != 2 {
			t.Fatalf("%d heartbeats after two intervals, want 2", got)
		}
		n.Stop()
		stopped := f.beatCount("a:1")
		time.Sleep(10 * time.Millisecond)
		synctest.Wait()
		if f.beatCount("a:1") != stopped {
			t.Fatal("a stopped node heartbeats")
		}
		if _, err := Start(ctx, f, "a:1", nil, 0); err == nil {
			t.Fatal("a node starts with no heartbeat interval")
		}
	})
}

// TestLeavingIsForGood: a leaving node keeps leaving; withdrawn and serving
// go back and forth.
func TestLeavingIsForGood(t *testing.T) {
	f := newFake()
	ctx := context.Background()
	n, err := Start(ctx, f, "a:1", []string{OwnerRole}, time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	defer n.Stop()
	for _, state := range []string{store.Withdrawn, store.Serving, store.Leaving} {
		if err := n.SetState(ctx, state); err != nil || n.State() != state || f.row("a:1").State != state {
			t.Fatalf("to %s: node %s, row %s, %v", state, n.State(), f.row("a:1").State, err)
		}
	}
	for _, state := range []string{store.Serving, store.Withdrawn} {
		if err := n.SetState(ctx, state); err == nil || errors.Is(err, ErrLost) || n.State() != store.Leaving ||
			f.row("a:1").State != store.Leaving {
			t.Fatalf("a leaving node becomes %s: %v", state, err)
		}
	}
	// The node refused the change itself, so it is not lost, and leaving
	// still lands.
	select {
	case <-n.Lost():
		t.Fatal("a refused state change lost the node")
	default:
	}
	if err := n.SetState(ctx, store.Leaving); err != nil {
		t.Fatalf("leaving again: %v", err)
	}
}

// TestANodeStartedElsewhereIsLost: once its address joins again, the old
// process's heartbeat is refused, and it stops: its loop ends, and it writes
// no heartbeat after.
func TestANodeStartedElsewhereIsLost(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFake()
		ctx := context.Background()
		ticks := make(chan time.Time)
		old, err := start(ctx, f, "a:1", []string{OwnerRole}, time.Hour, ticks)
		if err != nil {
			t.Fatal(err)
		}
		defer old.Stop()
		if epoch, _, err := f.Join(ctx, "a:1", []string{OwnerRole}); err != nil || epoch != 2 {
			t.Fatalf("the restart: %d %v", epoch, err)
		}
		tick(t, ticks) // a heartbeat, which the row refuses
		atOnce(t, old.Lost(), "the old process is not lost")
		atOnce(t, old.done, "a lost node's loop goes on")
		select {
		case ticks <- time.Now():
			t.Fatal("a lost node's loop took a tick")
		case <-time.After(time.Minute): // nor is there a later try
		}
		if err := old.SetState(ctx, store.Withdrawn); !errors.Is(err, ErrLost) {
			t.Fatalf("a lost node's state change: %v", err)
		}
		time.Sleep(time.Minute)
		synctest.Wait()
		if got := f.attemptCount("a:1"); got != 1 {
			t.Fatalf("a lost node tried %d heartbeats, want the refused one alone", got)
		}
		if f.row("a:1").Epoch != 2 || f.row("a:1").State != store.Serving {
			t.Fatalf("the old process wrote the new one's row: %+v", f.row("a:1"))
		}
	})
}

// TestAFailedHeartbeatIsTriedAgain: a heartbeat that fails is not a loss;
// the next tick tries again, and lands once the store is back.
func TestAFailedHeartbeatIsTriedAgain(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFake()
		ctx := context.Background()
		ticks := make(chan time.Time)
		n, err := start(ctx, f, "a:1", []string{OwnerRole}, time.Hour, ticks)
		if err != nil {
			t.Fatal(err)
		}
		defer n.Stop()
		f.setFail(errors.New("unavailable"))
		for tried := 1; tried <= 2; tried++ {
			tick(t, ticks)
			synctest.Wait()
			if f.attemptCount("a:1") != tried || f.beatCount("a:1") != 0 {
				t.Fatalf("%d heartbeats tried, want %d, and %d landed while they fail",
					f.attemptCount("a:1"), tried, f.beatCount("a:1"))
			}
		}
		f.setFail(nil)
		tick(t, ticks)
		synctest.Wait()
		if f.beatCount("a:1") != 1 {
			t.Fatalf("%d heartbeats landed after the failure, want 1", f.beatCount("a:1"))
		}
		tick(t, ticks) // and the loop goes on
		synctest.Wait()
		if f.beatCount("a:1") != 2 {
			t.Fatalf("%d heartbeats landed in two ticks, want 2", f.beatCount("a:1"))
		}
		select {
		case <-n.Lost():
			t.Fatal("failed heartbeats lost the node")
		default:
		}
	})
}

// TestAWatcherSeesAMemberGo: once a member's heartbeat is older than the
// liveness window at a read, its shards go to the others.
func TestAWatcherSeesAMemberGo(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFake()
		ctx := context.Background()
		a, err := Start(ctx, f, "a:1", []string{OwnerRole}, time.Millisecond)
		if err != nil {
			t.Fatal(err)
		}
		defer a.Stop()
		b, err := Start(ctx, f, "b:1", []string{OwnerRole}, time.Millisecond)
		if err != nil {
			t.Fatal(err)
		}
		w, err := Watch(ctx, f, time.Millisecond)
		if err != nil {
			t.Fatal(err)
		}
		defer w.Stop()
		v, _ := w.View()
		if len(v.Owners()) != 2 {
			t.Fatalf("both owners not in initial view: %+v", v.Owners())
		}
		var bKey string
		for _, k := range keys(100) {
			if m, _ := v.Owner(k); m.Address == "b:1" {
				bKey = k
				break
			}
		}
		if bKey == "" {
			t.Fatal("b owns none of 100 shards")
		}
		b.Stop()
		f.advance(4 * time.Second)
		// Two intervals: by the second, a has refreshed after the advance even
		// if the watcher ran ahead of a on the first tick.
		time.Sleep(2 * time.Millisecond)
		synctest.Wait()
		v, _ = w.View()
		if m, ok := v.Owner(bKey); !ok || m.Address != "a:1" {
			t.Fatalf("b's shard %s owner is %+v %v, want a:1", bKey, m, ok)
		}
	})
}

// gated is the fake whose reads each wait for the test to let them go, and
// report when they begin and end, so a test knows exactly which read made a
// view.
type gated struct {
	*fake
	next     chan struct{}
	began    chan struct{}
	finished chan error
	waiting  bool // a read has begun that the test has not let go
	// When the test sets them, a read cancelled under way closes cancelled,
	// is held until release is closed, and then closes returned.
	cancelled, release, returned chan struct{}
}

func newGated(f *fake) *gated {
	return &gated{fake: f, next: make(chan struct{}), began: make(chan struct{}, 100), finished: make(chan error, 100)}
}

func (g *gated) Members(ctx context.Context) ([]store.Member, time.Time, error) {
	select {
	case g.began <- struct{}{}:
	case <-ctx.Done():
		return nil, time.Time{}, ctx.Err()
	}
	select {
	case <-g.next:
	case <-ctx.Done():
		if g.cancelled != nil {
			close(g.cancelled)
			<-g.release
		}
		select {
		case g.finished <- ctx.Err():
		default:
		}
		if g.returned != nil {
			close(g.returned)
		}
		return nil, time.Time{}, ctx.Err()
	}
	members, at, err := g.fake.Members(ctx)
	g.finished <- err
	return members, at, err
}

// begun requires that a read has begun, with no time passing.
func (g *gated) begun(t *testing.T) {
	t.Helper()
	if !g.waiting {
		atOnce(t, g.began, "no read began")
		g.waiting = true
	}
}

// read lets the read under way go and waits for it to end, then ticks the
// watcher, which takes the tick only once it has applied that read's result,
// and begins its next read. So when read returns, the view is the one the
// read made, or kept, and the next read is under way, held.
func (g *gated) read(t *testing.T, ticks chan<- time.Time) error {
	t.Helper()
	g.begun(t)
	g.waiting = false
	synctest.Wait()
	select {
	case g.next <- struct{}{}:
	default:
		t.Fatal("the read under way ended unanswered")
	}
	err := atOnce(t, g.finished, "the read did not end")
	time.Sleep(time.Second) // Fake: each read begins at a time of its own.
	tick(t, ticks)
	g.begun(t)
	return err
}

// TestAWatcherKeepsItsLastView: a read that fails leaves the view, and its
// time, exactly as the last successful read left them; and the view a
// caller gets is its own copy.
func TestAWatcherKeepsItsLastView(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFake()
		ctx := context.Background()
		if _, _, err := f.Join(ctx, "a:1", []string{OwnerRole}); err != nil {
			t.Fatal(err)
		}
		g := newGated(f)
		ticks := make(chan time.Time)
		watched := make(chan *Watcher, 1)
		go func() {
			w, err := watch(ctx, g, time.Hour, ticks)
			if err != nil {
				t.Error(err)
			}
			watched <- w
		}()
		if err := g.read(t, ticks); err != nil {
			t.Fatal(err)
		}
		w := <-watched
		defer w.Stop() // which ends the read under way
		// The baseline: one more successful read, built apart from anything the
		// watcher returned.
		if err := g.read(t, ticks); err != nil {
			t.Fatal(err)
		}
		members, readAt, err := f.Members(ctx)
		if err != nil {
			t.Fatal(err)
		}
		want := View{Members: members, ReadAt: readAt}
		v, at := w.View()
		if !reflect.DeepEqual(v, want) {
			t.Fatalf("the view after a read: %+v, want %+v", v, want)
		}
		f.setFail(errors.New("unavailable"))
		for range 3 {
			if err := g.read(t, ticks); err == nil {
				t.Fatal("a read succeeded while reads fail")
			}
			got, gotAt := w.View()
			if !reflect.DeepEqual(got, want) || !gotAt.Equal(at) {
				t.Fatalf("a failed read changed the view: %+v at %v, then %+v at %v", want, at, got, gotAt)
			}
		}
		v.Members[0].Roles[0], v.Members[0].Live = "frontdoor", false
		if again, _ := w.View(); !reflect.DeepEqual(again, want) {
			t.Fatalf("a caller's change reached the watcher's view: %+v", again)
		}
		// Reads still fail, so a new watch has no first read.
		if _, err := Watch(ctx, f, time.Millisecond); err == nil {
			t.Fatal("a watch starts with no first read")
		}
	})
}

// TestStopCancelsAReadUnderWay: Stop ends a read the store has not answered,
// well before the read's own deadline, an interval, and returns with it,
// whether that is at once or an hour later.
func TestStopCancelsAReadUnderWay(t *testing.T) {
	t.Run("at once", func(t *testing.T) { stopCancelsAReadUnderWay(t, time.Hour, 0) })
	t.Run("an hour later", func(t *testing.T) { stopCancelsAReadUnderWay(t, time.Second, time.Hour) })
}

func stopCancelsAReadUnderWay(t *testing.T, interval, held time.Duration) {
	bubble.Test(t, func(t *testing.T) {
		f := newFake()
		ctx := context.Background()
		g := newGated(f)
		ticks := make(chan time.Time)
		watched := make(chan *Watcher, 1)
		go func() {
			w, err := watch(ctx, g, interval, ticks)
			if err != nil {
				t.Error(err)
			}
			watched <- w
		}()
		// The first read, and then the next, under way and held; once
		// cancelled, it is held until the test releases it.
		if err := g.read(t, ticks); err != nil {
			t.Fatal(err)
		}
		g.cancelled, g.release, g.returned = make(chan struct{}), make(chan struct{}), make(chan struct{})
		w := <-watched
		stopped := make(chan struct{})
		go func() {
			w.Stop()
			close(stopped)
		}()
		atOnce(t, g.cancelled, "Stop did not cancel the read under way at once")
		// However long the read is held, Stop waits for it.
		time.Sleep(held)
		synctest.Wait()
		select {
		case <-stopped:
			t.Fatal("Stop returned before the read under way did")
		default:
		}
		close(g.release)
		atOnce(t, stopped, "Stop did not return once the read did")
		select {
		case <-g.returned:
		default:
			t.Fatal("Stop returned before the read under way did")
		}
		select {
		case err := <-g.finished:
			if !errors.Is(err, context.Canceled) {
				t.Fatalf("the read under way ended with %v", err)
			}
		default:
			t.Fatal("the read under way did not end")
		}
	})
}

// TestALoopsCallEndsAtAnInterval: a heartbeat, and a read of the members,
// that the store never answers ends at an interval, and the next tick tries
// again.
func TestALoopsCallEndsAtAnInterval(t *testing.T) {
	const interval = 10 * time.Millisecond
	// second ticks the loop into the call, and again once it is ready, which
	// must be at the interval and no sooner, and make the call again. calls
	// counts the calls begun.
	second := func(t *testing.T, ticks chan<- time.Time, calls func() int) {
		t.Helper()
		before := calls()
		tick(t, ticks)
		time.Sleep(interval - 1)
		synctest.Wait()
		select {
		case ticks <- time.Now():
			t.Fatal("the loop's call ended before an interval")
		default:
		}
		time.Sleep(1)
		tick(t, ticks)
		synctest.Wait()
		if n := calls() - before; n != 2 {
			t.Fatalf("%d calls began on two ticks", n)
		}
	}
	t.Run("heartbeat", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			b, ticks := &blocking{fake: newFake()}, make(chan time.Time)
			n, err := start(context.Background(), b, "a:1", []string{OwnerRole}, interval, ticks)
			if err != nil {
				t.Fatal(err)
			}
			defer n.Stop()
			b.mu.Lock()
			b.block, b.entered = make(chan struct{}), make(chan struct{}, 10)
			b.mu.Unlock()
			second(t, ticks, func() int { return len(b.entered) })
		})
	})
	t.Run("read", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			g, ticks := newGated(newFake()), make(chan time.Time)
			g.next = make(chan struct{}, 1)
			g.next <- struct{}{} // the first read is answered, no other
			w, err := watch(context.Background(), g, interval, ticks)
			if err != nil {
				t.Fatal(err)
			}
			defer w.Stop()
			second(t, ticks, func() int { return len(g.began) })
		})
	})
}

// slowMembers is the fake whose reads take a while, counted.
type slowMembers struct {
	*fake
	mu      sync.Mutex
	reads   int
	took    time.Duration
	entered time.Time // when the first read reached the store
}

func (s *slowMembers) Members(ctx context.Context) ([]store.Member, time.Time, error) {
	s.mu.Lock()
	s.reads++
	if s.entered.IsZero() {
		s.entered = time.Now()
	}
	took := s.took
	s.mu.Unlock()
	select {
	case <-time.After(took):
	case <-ctx.Done():
		return nil, time.Time{}, ctx.Err()
	}
	return s.fake.Members(ctx)
}

func (s *slowMembers) count() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.reads
}

// TestAViewsTimeCountsItsRead and the watcher reads nothing after Stop.
func TestAViewsTimeCountsItsReadAndNoReadFollowsStop(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		sm := &slowMembers{fake: newFake(), took: 30 * time.Millisecond}
		ctx := context.Background()
		began := time.Now()
		w, err := Watch(ctx, sm, 10*time.Millisecond)
		if err != nil {
			t.Fatal(err)
		}
		if got := time.Since(began); got != sm.took {
			t.Fatalf("Watch took %v, want %v", got, sm.took)
		}
		sm.mu.Lock()
		entered := sm.entered
		sm.mu.Unlock()
		if _, at := w.View(); !at.Equal(began) || !entered.Equal(began) {
			t.Fatalf("a read that reached the store %v after Watch began, and took %v, is dated %v after",
				entered.Sub(began), sm.took, at.Sub(began))
		}
		time.Sleep(50 * time.Millisecond)
		w.Stop()
		stopped := sm.count()
		time.Sleep(60 * time.Millisecond)
		synctest.Wait()
		if sm.count() != stopped {
			t.Fatalf("%d reads after Stop", sm.count()-stopped)
		}
	})
}

// TestNoStateIsMeantThatIsNone: a state the store does not know is refused
// before the node means it, so its heartbeats go on.
func TestNoStateIsMeantThatIsNone(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFake()
		ctx := context.Background()
		n, err := Start(ctx, f, "a:1", []string{OwnerRole}, time.Millisecond)
		if err != nil {
			t.Fatal(err)
		}
		defer n.Stop()
		if err := n.SetState(ctx, "gone"); err == nil {
			t.Fatal("a node means a state there is not")
		}
		before := f.beatCount("a:1")
		time.Sleep(3 * time.Millisecond)
		synctest.Wait()
		if got := f.beatCount("a:1") - before; got != 3 {
			t.Fatalf("%d heartbeats after the refusal, want 3", got)
		}
		if f.row("a:1").State != store.Serving {
			t.Fatalf("the row says %s", f.row("a:1").State)
		}
	})
}

// blocking is the fake whose heartbeats block until released, or fail
// after landing, as a write that timed out may have.
type blocking struct {
	*fake
	mu      sync.Mutex
	block   chan struct{}
	entered chan struct{}
	landErr error
	// When the test sets them, a write cancelled under way closes
	// cancelled, is held until release is closed, and then closes returned.
	cancelled, release, returned chan struct{}
}

func (b *blocking) Heartbeat(ctx context.Context, address string, epoch int64, state string) (bool, time.Time, error) {
	b.mu.Lock()
	block, entered, landErr := b.block, b.entered, b.landErr
	cancelled, release, returned := b.cancelled, b.release, b.returned
	b.mu.Unlock()
	if block != nil {
		if entered != nil {
			select {
			case entered <- struct{}{}:
			default:
			}
		}
		select {
		case <-block:
		case <-ctx.Done():
			if cancelled != nil {
				close(cancelled)
				<-release
				close(returned)
			}
			return false, time.Time{}, ctx.Err()
		}
	}
	written, at, err := b.fake.Heartbeat(ctx, address, epoch, state)
	if err == nil && landErr != nil {
		return false, time.Time{}, landErr
	}
	return written, at, err
}

// TestALeaveThatTimedOutStaysMeant: a leaving heartbeat that landed but
// answered with an error is not followed by a serving one, which the row
// would refuse, losing the node; the node keeps saying it is leaving.
func TestALeaveThatTimedOutStaysMeant(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		b := &blocking{fake: newFake()}
		ctx := context.Background()
		slow, err := Start(ctx, b, "b:1", []string{OwnerRole}, time.Hour)
		if err != nil {
			t.Fatal(err)
		}
		defer slow.Stop()
		b.mu.Lock()
		b.landErr = context.DeadlineExceeded
		b.mu.Unlock()
		if err := slow.SetState(ctx, store.Leaving); !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("the leave: %v", err)
		}
		b.mu.Lock()
		b.landErr = nil
		b.mu.Unlock()
		// Before any heartbeat confirms the leave, serving or withdrawing again
		// is refused by the node itself, and loses nothing.
		for _, state := range []string{store.Serving, store.Withdrawn} {
			if err := slow.SetState(ctx, state); err == nil || errors.Is(err, ErrLost) {
				t.Fatalf("%s right after a leave that timed out: %v", state, err)
			}
		}
		select {
		case <-slow.Lost():
			t.Fatal("the unconfirmed leave lost the node")
		default:
		}
		n, err := Start(ctx, b, "a:1", []string{OwnerRole}, time.Millisecond)
		if err != nil {
			t.Fatal(err)
		}
		defer n.Stop()
		b.mu.Lock()
		b.landErr = context.DeadlineExceeded
		b.mu.Unlock()
		if err := n.SetState(ctx, store.Leaving); !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("the leave: %v", err)
		}
		b.mu.Lock()
		b.landErr = nil
		b.mu.Unlock()
		before := b.beatCount("a:1")
		time.Sleep(3 * time.Millisecond)
		synctest.Wait()
		if got := b.beatCount("a:1") - before; got != 3 {
			t.Fatalf("%d heartbeats after the leave, want 3", got)
		}
		select {
		case <-n.Lost():
			t.Fatal("a leave that timed out lost the node")
		default:
		}
		if b.row("a:1").State != store.Leaving || n.State() != store.Leaving {
			t.Fatalf("the row says %s and the node %s", b.row("a:1").State, n.State())
		}
		if err := n.SetState(ctx, store.Serving); err == nil {
			t.Fatal("a node that meant to leave serves again")
		}
	})
}

// TestStopEndsAWriteUnderWay: a state change stuck in its write does not
// hold Stop, and once Stop has begun the node writes nothing more.
func TestStopEndsAWriteUnderWay(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		b := &blocking{fake: newFake()}
		ctx := context.Background()
		ticks := make(chan time.Time)
		n, err := start(ctx, b, "a:1", []string{OwnerRole}, time.Hour, ticks)
		if err != nil {
			t.Fatal(err)
		}
		// The loop runs: it took a tick, and its heartbeat reached the store.
		tick(t, ticks)
		synctest.Wait()
		if got := b.attemptCount("a:1"); got != 1 {
			t.Fatalf("the loop tried %d heartbeats, want 1", got)
		}
		b.mu.Lock()
		b.block, b.entered = make(chan struct{}), make(chan struct{}, 1)
		b.cancelled, b.release, b.returned = make(chan struct{}), make(chan struct{}), make(chan struct{})
		b.mu.Unlock()
		// A test that fails lets the write go, so Stop can end.
		letGo := sync.OnceFunc(func() { close(b.release) })
		t.Cleanup(letGo)
		result := make(chan error, 1)
		go func() { result <- n.SetState(context.Background(), store.Withdrawn) }()
		atOnce(t, b.entered, "the write did not begin")
		stopped := make(chan struct{})
		began := time.Now()
		go func() {
			n.Stop()
			close(stopped)
		}()
		// Stop cancels the write first, then waits at the node's lock, so from
		// here the clock stands still until the write is let go: a Stop that
		// waits before it cancels never gets there, or gets there late.
		<-b.cancelled
		<-n.done
		if took := time.Since(began); took != 0 {
			t.Fatalf("Stop cancelled the write and ended the loop after %v, want at once", took)
		}
		// The write is held until Stop is seen waiting for the state change
		// that made it, at the node's lock.
		for !blockedIn("(*Node).Stop", "sync.Mutex.Lock") {
			select {
			case <-stopped:
				t.Fatal("(*Node).Stop returned, and it was never seen waiting (sync.Mutex.Lock)")
			default:
			}
			runtime.Gosched()
		}
		letGo()
		atOnce(t, stopped, "Stop did not return once the write did")
		select {
		case <-b.returned:
		default:
			t.Fatal("Stop returned before the write under way did")
		}
		if err := <-result; !errors.Is(err, context.Canceled) {
			t.Fatalf("the stuck write ended with %v", err)
		}
		b.mu.Lock()
		b.block, b.cancelled = nil, nil
		b.mu.Unlock()
		if err := n.SetState(ctx, store.Serving); !errors.Is(err, ErrStopped) {
			t.Fatalf("a stopped node's state change: %v", err)
		}
		select {
		case ticks <- time.Now():
			t.Fatal("a stopped node's loop took a tick")
		case <-time.After(time.Minute): // nor is there a later try
		}
		if got := b.attemptCount("a:1"); got != 1 {
			t.Fatalf("a stopped node tried %d heartbeats, want the one before it stopped alone", got)
		}
		if _, err := Start(ctx, b, "", []string{OwnerRole}, time.Second); err == nil {
			t.Fatal("a node starts with no address")
		}
	})
}

// TestTheFakeRefusesCancelledCalls: as the store's calls end with their
// context, the fake's do, and change nothing.
func TestTheFakeRefusesCancelledCalls(t *testing.T) {
	f := newFake()
	ctx, cancel := context.WithCancel(context.Background())
	if _, _, err := f.Join(context.Background(), "a:1", []string{OwnerRole}); err != nil {
		t.Fatal(err)
	}
	cancel()
	if _, _, err := f.Join(ctx, "b:1", []string{OwnerRole}); err == nil {
		t.Error("a cancelled join")
	}
	if _, _, err := f.Heartbeat(ctx, "a:1", 1, store.Leaving); err == nil || f.row("a:1").State != store.Serving {
		t.Error("a cancelled heartbeat")
	}
	if _, _, err := f.Members(ctx); err == nil {
		t.Error("a cancelled read")
	}
}

// TestRankOrdersServingMembersWithRoleAndAgreesWithOwner: Rank counts only
// live, serving members with the role, orders them by descending Score with
// the lower address first on a tie, puts any other address after the last,
// and agrees with Owner at place 0 for OwnerRole.
func TestRankOrdersServingMembersWithRoleAndAgreesWithOwner(t *testing.T) {
	if AuditorRole != "auditor" {
		t.Fatalf("AuditorRole = %q, want auditor", AuditorRole)
	}
	if r, of := (View{}).Rank(AuditorRole, "a:1", "lease-1"); r != 0 || of != 0 {
		t.Fatalf("empty view: got (%d, %d), want (0, 0)", r, of)
	}
	members := []store.Member{
		{Address: "dead:1", Roles: []string{OwnerRole, AuditorRole}, State: store.Serving, Live: false},
		{Address: "leaving:1", Roles: []string{OwnerRole, AuditorRole}, State: store.Leaving, Live: true},
		{Address: "withdrawn:1", Roles: []string{OwnerRole, AuditorRole}, State: store.Withdrawn, Live: true},
		{Address: "owner-only:1", Roles: []string{OwnerRole}, State: store.Serving, Live: true},
		{Address: "auditor-1:1", Roles: []string{AuditorRole}, State: store.Serving, Live: true},
		{Address: "both-1:1", Roles: []string{OwnerRole, AuditorRole}, State: store.Serving, Live: true},
		{Address: "both-2:1", Roles: []string{OwnerRole, AuditorRole}, State: store.Serving, Live: true},
		{Address: "auditor-2:1", Roles: []string{AuditorRole}, State: store.Serving, Live: true},
	}
	v := View{Members: members}
	auditors := []string{"auditor-1:1", "both-1:1", "both-2:1", "auditor-2:1"}
	excluded := []string{"dead:1", "leaving:1", "withdrawn:1", "owner-only:1", "absent:1"}

	for _, k := range keys(200) {
		ordered := slices.Clone(auditors)
		slices.SortFunc(ordered, func(a, b string) int {
			sa, sb := Score(a, k), Score(b, k)
			if sa != sb {
				if sa > sb {
					return -1
				}
				return 1
			}
			return strings.Compare(a, b)
		})
		for want, addr := range ordered {
			if r, of := v.Rank(AuditorRole, addr, k); r != want || of != len(auditors) {
				t.Fatalf("key %s, %s: got (%d, %d), want (%d, %d)", k, addr, r, of, want, len(auditors))
			}
		}
		for _, addr := range excluded {
			if r, of := v.Rank(AuditorRole, addr, k); r != len(auditors) || of != len(auditors) {
				t.Fatalf("key %s, excluded %s: got (%d, %d), want (%d, %d)", k, addr, r, of, len(auditors), len(auditors))
			}
		}
		owner, ok := v.Owner(k)
		if !ok {
			t.Fatalf("key %s has no owner", k)
		}
		if r, of := v.Rank(OwnerRole, owner.Address, k); r != 0 || of != 3 {
			t.Fatalf("key %s: Owner is %s, Rank got (%d, %d), want (0, 3)", k, owner.Address, r, of)
		}
		for _, m := range v.Owners() {
			r, of := v.Rank(OwnerRole, m.Address, k)
			if of != 3 || (r == 0) != (m.Address == owner.Address) {
				t.Fatalf("key %s, %s: Rank (%d, %d), Owner %s", k, m.Address, r, of, owner.Address)
			}
		}
	}

	// No eligible member for the role returns (0, 0).
	noAuditors := View{Members: members[:4]}
	if r, of := noAuditors.Rank(AuditorRole, "leaving:1", "lease-1"); r != 0 || of != 0 {
		t.Fatalf("no serving auditors: got (%d, %d), want (0, 0)", r, of)
	}
	noOwners := View{Members: []store.Member{
		{Address: "auditor-1:1", Roles: []string{AuditorRole}, State: store.Serving, Live: true},
	}}
	if _, ok := noOwners.Owner("ws/0"); ok {
		t.Fatal("view with no owners named one")
	}
	if r, of := noOwners.Rank(OwnerRole, "auditor-1:1", "ws/0"); r != 0 || of != 0 {
		t.Fatalf("no serving owners: got (%d, %d), want (0, 0)", r, of)
	}
}

// TestRankBreaksScoreTiesByLowerAddress: when members have the same score for
// a key, the lower address comes first.
func TestRankBreaksScoreTiesByLowerAddress(t *testing.T) {
	saved := score
	defer func() { score = saved }()
	score = func(address, _ string) uint64 {
		if address == "high:1" {
			return 200
		}
		return 100
	}
	v := View{Members: []store.Member{
		{Address: "c:1", Roles: []string{AuditorRole}, State: store.Serving, Live: true},
		{Address: "a:1", Roles: []string{AuditorRole}, State: store.Serving, Live: true},
		{Address: "high:1", Roles: []string{AuditorRole}, State: store.Serving, Live: true},
		{Address: "b:1", Roles: []string{AuditorRole}, State: store.Serving, Live: true},
	}}
	for addr, want := range map[string]int{"high:1": 0, "a:1": 1, "b:1": 2, "c:1": 3, "other:1": 4} {
		if r, of := v.Rank(AuditorRole, addr, "lease-1"); r != want || of != 4 {
			t.Fatalf("%s: got (%d, %d), want (%d, 4)", addr, r, of, want)
		}
	}
}
