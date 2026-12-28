package edge

import (
	"cmp"
	"context"
	"math"
	"net/http"
	"net/http/httptest"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keycap"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// The pending sums of capped keys (docs/design/fast-admission-e2-soft-caps.md
// section 4.5): the sums themselves, and the decide path's use of them.

// capClock is a clock a test steps.
type capClock struct {
	mu sync.Mutex
	at time.Time
}

func (c *capClock) now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.at
}

func (c *capClock) add(d time.Duration) {
	c.mu.Lock()
	c.at = c.at.Add(d)
	c.mu.Unlock()
}

// seasonedPending are pending sums a process has kept for longer than the
// window (so it tracks every key it has room for), on a clock the test
// steps.
func seasonedPending(maxKeys int) (*capPending, *capClock) {
	clock := &capClock{at: time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)}
	p := newCapPending(CapPendingWindow, maxKeys, clock.now)
	clock.add(2 * CapPendingWindow)
	return p, clock
}

// seasonCaps gives the edge's decide path seasoned pending sums on a clock
// the test steps: the edge of a process started more than a window ago.
func seasonCaps(h *decideEdge) *capClock {
	p, clock := seasonedPending(capPendingKeys)
	h.edge.decider.capPending = p
	return clock
}

func yes(int64) bool { return true }

// pendingOf is the key's pending sum now, read through a check that charges
// nothing; ok is false when the key is not tracked.
func pendingOf(p *capPending, key string) (pending int64, ok bool) {
	_, ok = p.admit(key, 0, func(sum int64) bool {
		pending = sum
		return false
	})
	return pending, ok
}

const capBucket = CapPendingWindow / capPendingBuckets

// TestThePendingSumIsWhatTheProcessAnsweredOnTheKey: a key's sum is the
// estimates charged to it, and no other key's; the check sees the sum
// before its own charge and charges only when it admits; a charge given
// back is out of the sum.
func TestThePendingSumIsWhatTheProcessAnsweredOnTheKey(t *testing.T) {
	p, _ := seasonedPending(8)
	if got, ok := pendingOf(p, "a"); got != 0 || !ok || p.size() != 0 {
		t.Fatalf("a key never answered: %d %v, %d keys", got, ok, p.size())
	}
	var saw []int64
	see := func(pending int64) bool {
		saw = append(saw, pending)
		return true
	}
	first, ok1 := p.admit("a", 100, see)
	second, ok2 := p.admit("a", 250, see)
	if !ok1 || !ok2 || first.amount != 100 || second.amount != 250 || len(saw) != 2 || saw[0] != 0 || saw[1] != 100 {
		t.Fatalf("charges %+v %+v, the checks saw %v", first, second, saw)
	}
	if got, _ := pendingOf(p, "a"); got != 350 {
		t.Fatalf("the sum %d, want 350", got)
	}
	// Two keys do not share a sum.
	if got, ok := pendingOf(p, "b"); got != 0 || !ok {
		t.Fatalf("another key's sum %d %v", got, ok)
	}
	// A check that does not admit charges nothing, and a zero hold has
	// nothing to charge.
	if c, ok := p.admit("a", 1000, func(int64) bool { return false }); c != (capCharge{}) || !ok {
		t.Fatalf("a refused check charged %+v", c)
	}
	if c, ok := p.admit("b", 0, yes); c != (capCharge{}) || !ok || p.size() != 1 {
		t.Fatalf("a zero hold charged %+v, %d keys", c, p.size())
	}
	// A charge given back, and no charge given back.
	p.release(&first)
	p.release(&capCharge{})
	p.release(nil)
	if got, _ := pendingOf(p, "a"); got != 250 || first != (capCharge{}) {
		t.Fatalf("after the release %d, want 250; the charge given back is %+v", got, first)
	}
	// Given back a second time, it takes nothing more: the 250 left in the
	// same bucket is another request's.
	p.release(&first)
	if got, _ := pendingOf(p, "a"); got != 250 {
		t.Fatalf("after a second release of one charge %d, want 250", got)
	}
}

// TestAChargeAgesOutAfterTheWindow: an estimate counts for at least
// CapPendingWindow from its charge, wherever in a bucket it fell, and is
// gone a bucket later at the latest; a later charge keeps its own time. No
// settle takes one out sooner: nothing here ever does.
func TestAChargeAgesOutAfterTheWindow(t *testing.T) {
	for _, offset := range []time.Duration{0, time.Nanosecond, time.Second, capBucket / 2, capBucket - time.Nanosecond} {
		p, clock := seasonedPending(8)
		clock.add(offset)
		p.admit("k", 100, yes)
		clock.add(2 * time.Minute)
		p.admit("k", 7, yes)
		// One nanosecond short of the window after the first charge.
		clock.add(CapPendingWindow - 2*time.Minute - time.Nanosecond)
		if got, _ := pendingOf(p, "k"); got != 107 {
			t.Errorf("offset %v: %d at the window's end, want both charges", offset, got)
		}
		// A bucket past the window: the first is gone, the second not.
		clock.add(time.Nanosecond + capBucket)
		if got, _ := pendingOf(p, "k"); got != 7 {
			t.Errorf("offset %v: %d a bucket past the window, want the later charge alone", offset, got)
		}
		clock.add(2 * time.Minute)
		if got, _ := pendingOf(p, "k"); got != 0 {
			t.Errorf("offset %v: %d once both aged out", offset, got)
		}
	}
	// A charge given back after its bucket left the window changes nothing.
	p, clock := seasonedPending(8)
	old, _ := p.admit("k", 100, yes)
	clock.add(CapPendingWindow + capBucket)
	fresh, _ := p.admit("k", 40, yes)
	if fresh.at == old.at {
		t.Fatalf("two charges a window apart share a bucket: %+v %+v", old, fresh)
	}
	p.release(&old)
	if got, _ := pendingOf(p, "k"); got != 40 {
		t.Fatalf("after a late release %d, want 40", got)
	}
	// Sums aged out are swept: the table does not grow with keys seen once.
	clock.add(3 * CapPendingWindow)
	if pendingOf(p, "other"); p.size() != 0 {
		t.Fatalf("%d keys kept after their sums aged out", p.size())
	}
}

// TestAKeyAnsweredForLongerThanTheWindowIsStillCounted: a key that keeps a
// sum for longer than the window comes back to the slot of a bucket it
// charged before (the slots are one more than the window's buckets). That
// slot's old charge is out of the window by then, so the slot starts again
// from the new charge alone: the sum is the charges still in the window,
// neither the old charge added in nor the new one lost with it.
func TestAKeyAnsweredForLongerThanTheWindowIsStillCounted(t *testing.T) {
	p, clock := seasonedPending(8)
	slots := time.Duration(capPendingBuckets + 1)
	first, _ := p.admit("k", 100, yes) // bucket k
	clock.add(5 * capBucket)
	p.admit("k", 20, yes) // bucket k+5
	if got, _ := pendingOf(p, "k"); got != 120 {
		t.Fatalf("after two charges %d, want 120", got)
	}
	clock.add(slots*capBucket - 5*capBucket)
	third, tracked := p.admit("k", 3, yes) // bucket k+11: the first charge's slot
	if !tracked || third.amount != 3 || third.at == first.at ||
		(third.at-1)%int64(capPendingBuckets+1) != (first.at-1)%int64(capPendingBuckets+1) {
		t.Fatalf("the third charge %+v beside the first %+v: want another bucket in the same slot", third, first)
	}
	// The first has aged out; the second and the third are counted.
	if got, _ := pendingOf(p, "k"); got != 23 {
		t.Fatalf("after eleven buckets %d, want the 20 and the 3", got)
	}
	// The old charge given back now takes nothing from the slot's new one.
	p.release(&first)
	if got, _ := pendingOf(p, "k"); got != 23 {
		t.Fatalf("after the aged charge was given back %d, want 23", got)
	}
	// And the new one is given back from the reused slot.
	p.release(&third)
	if got, _ := pendingOf(p, "k"); got != 20 {
		t.Fatalf("after the third was given back %d, want 20", got)
	}
	// The key goes on: charges every bucket for three windows are each
	// counted for the window and no longer.
	p, clock = seasonedPending(8)
	for i := 0; i < 3*capPendingBuckets; i++ {
		p.admit("k", 1, yes)
		want := int64(min(i+1, capPendingBuckets+1))
		if got, _ := pendingOf(p, "k"); got != want {
			t.Fatalf("after %d charges a bucket apart %d, want %d", i+1, got, want)
		}
		clock.add(capBucket)
	}
}

// TestAKeyThePendingSumsCannotAnswerForIsNotTracked: what the process
// cannot say it never takes for zero. Until a window after it started, no
// key is tracked (the process before it may have answered on any). With the
// table full of sums still in the window, a key without one is not tracked,
// its check never run, and no sum is dropped to make room; once sums age
// out, it is. A sum that would leave int64 is not kept, and not admitted
// on.
func TestAKeyThePendingSumsCannotAnswerForIsNotTracked(t *testing.T) {
	clock := &capClock{at: time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)}
	p := newCapPending(CapPendingWindow, 8, clock.now)
	ran := false
	run := func(int64) bool {
		ran = true
		return true
	}
	for _, since := range []time.Duration{0, time.Second, CapPendingWindow - time.Nanosecond} {
		clock.mu.Lock()
		clock.at = p.began.Add(since)
		clock.mu.Unlock()
		if c, tracked := p.admit("k", 100, run); tracked || ran || c != (capCharge{}) || p.tracks("k") {
			t.Fatalf("%v after the start: tracked %v, check run %v, charge %+v", since, tracked, ran, c)
		}
	}
	clock.add(time.Nanosecond)
	if c, tracked := p.admit("k", 100, run); !tracked || !ran || c.amount != 100 || !p.tracks("k") {
		t.Fatalf("a window after the start: tracked %v, check run %v, charge %+v", tracked, ran, c)
	}

	// A full table.
	p, clock = seasonedPending(2)
	p.admit("a", 100, yes)
	clock.add(time.Minute)
	p.admit("b", 200, yes)
	ran = false
	if c, tracked := p.admit("c", 1, run); tracked || ran || c != (capCharge{}) || p.tracks("c") {
		t.Fatalf("a third key in a table of two: tracked %v, check run %v", tracked, ran)
	}
	// The keys it holds are tracked still, their sums whole.
	if a, ok := pendingOf(p, "a"); a != 100 || !ok || !p.tracks("b") {
		t.Fatalf("a held key's sum %d %v", a, ok)
	}
	// The older sum ages out: its place is the third key's.
	clock.add(CapPendingWindow - time.Minute + capBucket)
	if !p.tracks("c") {
		t.Fatal("no room once a sum aged out")
	}
	if c, tracked := p.admit("c", 5, run); !tracked || c.amount != 5 || p.size() != 2 {
		t.Fatalf("the third key after the sweep: %+v %v, %d keys", c, tracked, p.size())
	}
	if b, _ := pendingOf(p, "b"); b != 200 {
		t.Fatalf("the younger sum %d, want 200", b)
	}

	// A sum past int64.
	p, _ = seasonedPending(8)
	p.admit("k", math.MaxInt64-5, yes)
	if c, tracked := p.admit("k", 10, yes); tracked || c != (capCharge{}) {
		t.Fatalf("a charge past int64: %+v, tracked %v", c, tracked)
	}
	if got, _ := pendingOf(p, "k"); got != math.MaxInt64-5 {
		t.Fatalf("the sum after it: %d", got)
	}
	// The cap check itself passes such a need for its overflow.
	row := capRow(0, math.MaxInt64, 0)
	if v := keycap.Check(math.MaxInt64, 1, []keycap.Row{row}, 10, math.MaxInt64-5); v.Pass != keycap.PassOverflow {
		t.Fatalf("the check with that sum: %+v", v)
	}
}

// TestAClockThatStepsBackLosesNoCharge: the sums' clock is time.Now, whose
// monotonic reading never steps back; a clock that did must still never
// count a charge for less than the window. Charges made before a step back
// stay in the sum after it. A charge made after it, in the slot of a later
// bucket, is added to that bucket and ages out with it: it counts for longer,
// never for less. A release after the step gives back exactly its own
// charge. And a step back to within a window of the start, or before the
// start itself, tracks no key and charges nothing, the check not run, until
// the clock is past it again, the sums kept whole.
func TestAClockThatStepsBackLosesNoCharge(t *testing.T) {
	slots := int64(capPendingBuckets + 1)
	p, clock := seasonedPending(8)
	clock.add(CapPendingWindow)
	first, _ := p.admit("k", 100, yes) // bucket 30
	clock.add(-capBucket)
	second, _ := p.admit("k", 7, yes) // bucket 29
	if got, _ := pendingOf(p, "k"); got != 107 {
		t.Fatalf("after a step back of a bucket %d, want 107", got)
	}
	// Back eleven buckets from the first charge: bucket 19, the first's slot.
	clock.add(-time.Duration(slots-1) * capBucket)
	third, tracked := p.admit("k", 5, yes)
	if !tracked || third.amount != 5 || third.at != first.at || (third.at-1)%slots != (first.at-1)%slots {
		t.Fatalf("the charge after the step %+v beside the first %+v: want it added to the first's later bucket", third,
			first)
	}
	if got, _ := pendingOf(p, "k"); got != 112 {
		t.Fatalf("after the step back %d, want every charge, 112", got)
	}
	p.release(&second)
	if got, _ := pendingOf(p, "k"); got != 105 {
		t.Fatalf("after the second was given back %d, want 105", got)
	}
	// The clock forward to the first charge's last bucket in the window: the
	// third, charged at bucket 19, is still counted, past its own window.
	clock.add(time.Duration(slots+capPendingBuckets) * capBucket) // bucket 40
	if got, _ := pendingOf(p, "k"); got != 105 {
		t.Fatalf("at the first charge's last bucket %d, want 105", got)
	}
	clock.add(capBucket)
	if got, _ := pendingOf(p, "k"); got != 0 {
		t.Fatalf("a bucket later %d, want both aged out", got)
	}

	// A step back to within a window of the start, and before the start.
	p, clock = seasonedPending(8)
	p.admit("k", 100, yes)
	ran := false
	run := func(int64) bool {
		ran = true
		return true
	}
	for _, since := range []time.Duration{CapPendingWindow / 2, -time.Hour} {
		clock.mu.Lock()
		clock.at = p.began.Add(since)
		clock.mu.Unlock()
		if c, tracked := p.admit("k", 1, run); tracked || ran || c != (capCharge{}) || p.tracks("k") || p.tracks("new") {
			t.Fatalf("%v after the start: tracked %v, check run %v, charge %+v", since, tracked, ran, c)
		}
	}
	clock.mu.Lock()
	clock.at = p.began.Add(2 * CapPendingWindow)
	clock.mu.Unlock()
	if got, ok := pendingOf(p, "k"); got != 100 || !ok || p.size() != 1 {
		t.Fatalf("the clock past the window again: %d %v, %d keys; want the sum kept, 100", got, ok, p.size())
	}
}

// TestAMixedBurstOnACappedKeyStaysWithinTheBound (section 4.5): requests of
// one key with estimates of two sizes, interleaved, checked at once through
// the decide path's cap check, all read the same room, which holds neither
// size's requests all together. The pending sum takes
// them one at a time: in the order it took them, each admitted check saw
// exactly the estimates admitted before it, and found ten of its own holds
// and those on top in the room. So the estimates admitted, the last one
// included, never pass the room less nine of the last one's holds, whatever
// order the sizes came in; every other check is busy.
func TestAMixedBurstOnACappedKeyStaysWithinTheBound(t *testing.T) {
	const limit = int64(10_000_000)
	const small, large = int64(2_640), int64(52_800)
	const room = 15 * large
	// Four small requests to each large one: the small ones' estimates alone
	// pass the room.
	const smalls, larges = 400, 100
	bubble.Test(t, func(t *testing.T) {
		h, c, caps := softCapDecideEdge(t, map[string]any{"limit_microdollars": limit}, routingsnapshot.SoftCapsEnforce,
			func(context.Context) ([]keycap.Row, error) { return []keycap.Row{capRow(0, limit, limit-room)}, nil })
		in, _ := caseInputs(t, authorizeGoldens(t), withSoftCapsMode(c, routingsnapshot.SoftCapsEnforce))
		d, ok := Decide(in).Admit()
		if !ok || d.Cap == nil {
			t.Fatalf("the case must decide a capped key: %+v", d)
		}
		type checked struct {
			hold   int64
			read   capRead
			charge capCharge
		}
		results := make([]checked, smalls+larges)
		start := make(chan struct{})
		var wg sync.WaitGroup
		for i := range results {
			dec := *d
			dec.Estimate = small
			if i%5 == 4 {
				dec.Estimate = large
			}
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-start
				read, charge := h.edge.decider.checkCap(context.Background(), &dec, c.at(), time.Now().Add(DecideBudget))
				results[i] = checked{hold: dec.Estimate, read: read, charge: charge}
			}()
		}
		close(start)
		wg.Wait()
		var admitted []checked
		sizes := map[int64]int{}
		for _, r := range results {
			switch {
			case r.read.admits():
				admitted = append(admitted, r)
				sizes[r.hold]++
			case r.read.pass() != keycap.PassBusy || r.charge != (capCharge{}):
				t.Errorf("a check of %d neither admitted nor busy: %q, charge %+v", r.hold, r.read.pass(), r.charge)
			}
		}
		if len(admitted) == 0 || len(admitted) == len(results) || len(caps.seen()) != len(results) {
			t.Fatalf("%d of %d admitted on %d reads: not a burst past the room", len(admitted), len(results),
				len(caps.seen()))
		}
		slices.SortFunc(admitted, func(a, b checked) int { return cmp.Compare(a.read.verdict.Pending, b.read.verdict.Pending) })
		var sum int64
		for i, r := range admitted {
			if r.read.verdict.Pending != sum {
				t.Fatalf("admitted check %d (of %d) saw %d pending, want the %d admitted before it", i, r.hold,
					r.read.verdict.Pending, sum)
			}
			if r.charge.amount != r.hold || r.charge.key != c.Facts.Key.Hash {
				t.Fatalf("admitted check %d (of %d) charged %+v", i, r.hold, r.charge)
			}
			sum += r.hold
			if sum > room-9*r.hold {
				t.Fatalf("after admitted check %d (of %d) the estimates admitted are %d, past the room %d less nine of "+
					"its holds", i, r.hold, sum, room)
			}
		}
		if got, _ := pendingOf(h.edge.decider.capPending, c.Facts.Key.Hash); got != sum {
			t.Fatalf("the key's pending sum %d, want the %d admitted", got, sum)
		}
		t.Logf("admitted %d of %d small and %d of %d large: %d of the room %d", sizes[small], smalls, sizes[large], larges,
			sum, room)
	})
}

// burstOf sends n of the case's requests through the edge, at once when
// parallel, and returns how many it answered 200.
func burstOf(t *testing.T, h *decideEdge, c authorizeCase, n int, parallel bool) int {
	t.Helper()
	recs := make([]*httptest.ResponseRecorder, n)
	var wg sync.WaitGroup
	for i := range recs {
		recs[i] = httptest.NewRecorder()
		if !parallel {
			h.edge.ServeHTTP(recs[i], request(c, context.Background()))
			continue
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			h.edge.ServeHTTP(recs[i], request(c, context.Background()))
		}()
	}
	wg.Wait()
	h.edge.decider.refunds.Wait()
	h.edge.decider.mixPending.Wait()
	answered := 0
	for i, rec := range recs {
		switch rec.Code {
		case http.StatusOK:
			answered++
		case http.StatusTeapot:
		default:
			t.Fatalf("request %d: %d %s", i, rec.Code, rec.Body.Bytes())
		}
	}
	return answered
}

// TestABurstOnACappedKeyIsAnsweredOnlyToTheRoom (section 4.5): the edge
// writes nothing to the key's rows, so every request of a burst reads the
// same room. Each one it answers is charged to the process's pending sum
// for the key, and the next must find ten of its holds and that sum in the
// room. Of fifty requests against room for exactly ten holds, one is
// answered; against room for twenty, eleven: what the process has answered
// and not seen settle never passes the room it read, less nine holds. The
// rest pass as key_cap.busy, for Python to answer with its own hold. In
// turn or all at once, the count is the same. Once Python's settles book
// the answered ones, the key reads under ten holds and passes as near.
func TestABurstOnACappedKeyIsAnsweredOnlyToTheRoom(t *testing.T) {
	const limit = int64(10_000_000)
	const hold = int64(2640) // the base case's estimate
	const burst = 50
	for _, v := range []struct {
		name     string
		holds    int64 // the room, in holds
		parallel bool
		answered int
	}{
		{"room for ten, in turn", 10, false, 1},
		{"room for ten, at once", 10, true, 1},
		{"room for twenty, in turn", 20, false, 11},
		{"room for twenty, at once", 20, true, 11},
		{"room for nineteen and a bit, at once", 19, true, 10},
		{"room for fifty-nine, at once", 59, true, 50},
		{"room for fifty-eight, at once", 58, true, 49},
	} {
		room := v.holds * hold
		if v.holds == 19 {
			room += hold - 1
		}
		bubble.Test(t, func(t *testing.T) {
			var mu sync.Mutex
			usage := limit - room
			h, c, caps := softCapDecideEdge(t, map[string]any{"limit_microdollars": limit}, routingsnapshot.SoftCapsEnforce,
				func(context.Context) ([]keycap.Row, error) {
					mu.Lock()
					defer mu.Unlock()
					return []keycap.Row{capRow(0, limit, usage)}, nil
				})
			// Each request is one authorization, with ids of its own, and the
			// key's in-flight limit is out of the way: the cap check alone
			// decides.
			h.edge.decider.cfg.Mint = Mint{}
			h.policy.GatewayAuthorizeMaxInFlightPerKey = burst
			if v.parallel {
				// Avoid ReverseProxy's time.AfterFunc(-1): concurrent due timers in a bubble crash go1.26 -race.
				h.edge.proxy.FlushInterval = 0
			}
			answered := burstOf(t, h, c, burst, v.parallel)
			admits, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if answered != v.answered || len(admits) != v.answered || len(h.rows.inserted()) != v.answered ||
				counts.Passed[keycap.PassBusy] != int64(burst-v.answered) || len(caps.seen()) != burst {
				t.Errorf("%s: %d answered, %d admits, %d inserts, %d reads, passed %v; want %d answered", v.name, answered,
					len(admits), len(h.rows.inserted()), len(caps.seen()), counts.Passed, v.answered)
				return
			}
			if counts.Caps["verdict.admit"] != int64(v.answered) ||
				counts.Caps["verdict."+keycap.PassBusy] != int64(burst-v.answered) {
				t.Errorf("%s: cap counts %v", v.name, counts.Caps)
			}
			// The bound: the estimates answered, all still unsettled, are at
			// most the room read, less nine of the last one's holds.
			if held := int64(answered) * hold; held > room-9*hold {
				t.Errorf("%s: answered %d of estimates against room %d", v.name, held, room)
			}
			// Python's settles book them (no hold to release); the next request
			// reads the key under ten holds, and is Python's.
			mu.Lock()
			usage += int64(answered) * hold
			mu.Unlock()
			if rec := h.send(t, c); rec.Code != http.StatusTeapot || h.edge.DecideCounts().Passed[keycap.PassNear] != 1 {
				t.Errorf("%s: after the settles: %d, passed %v", v.name, rec.Code, h.edge.DecideCounts().Passed)
			}
		})
	}
}

// TestAnswersAgeOutOfACappedKeysPendingSum (section 4.5): an answered
// request stays in the key's pending sum for CapPendingWindow whether or
// not it has settled, then leaves it. Here nothing settles (the rows never
// change): the second request is busy until the first has aged out, and is
// then answered, which is the term's limit the design states: a request
// still running past the window is no longer counted.
func TestAnswersAgeOutOfACappedKeysPendingSum(t *testing.T) {
	const limit = int64(10_000_000)
	const hold = int64(2640)
	bubble.Test(t, func(t *testing.T) {
		h, c, _ := softCapDecideEdge(t, map[string]any{"limit_microdollars": limit}, routingsnapshot.SoftCapsEnforce,
			func(context.Context) ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, limit, limit-10*hold)}, nil
			})
		h.edge.decider.cfg.Mint = Mint{}
		clock := seasonCaps(h)
		if rec := h.send(t, c); rec.Code != http.StatusOK {
			t.Fatalf("the first request: %d, passed %v", rec.Code, h.edge.DecideCounts().Passed)
		}
		for _, later := range []time.Duration{0, time.Minute, CapPendingWindow - time.Minute - time.Nanosecond} {
			clock.add(later)
			if rec := h.send(t, c); rec.Code != http.StatusTeapot {
				t.Fatalf("answered %v into the window: %d", later, rec.Code)
			}
		}
		if got := h.edge.DecideCounts().Passed[keycap.PassBusy]; got != 3 {
			t.Fatalf("passed %v, want three busy", h.edge.DecideCounts().Passed)
		}
		clock.add(time.Nanosecond + capBucket)
		if rec := h.send(t, c); rec.Code != http.StatusOK {
			t.Fatalf("a bucket past the window: %d, passed %v", rec.Code, h.edge.DecideCounts().Passed)
		}
	})
}

// TestACappedKeyThatIsNotTrackedIsPassedUnread (section 4.5): a process
// that cannot say what it answered on a key lately passes the key's
// requests (key_cap.untracked) before any read of its rows, never checking
// against a sum of zero: for a window after it starts, and for a key its
// table has no room for.
func TestACappedKeyThatIsNotTrackedIsPassedUnread(t *testing.T) {
	const limit = int64(10_000_000)
	fresh := func(context.Context) ([]keycap.Row, error) { return []keycap.Row{capRow(0, limit, 0)}, nil }
	bubble.Test(t, func(t *testing.T) {
		passedUntracked := func(name string, h *decideEdge, c authorizeCase, caps *fakeCaps) {
			t.Helper()
			rec := h.send(t, c)
			admits, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if rec.Code != http.StatusTeapot || len(admits) != 0 || len(caps.seen()) != 0 ||
				counts.Passed[keycap.PassUntracked] != 1 || counts.Caps["verdict."+keycap.PassUntracked] != 1 ||
				counts.Caps["reads"] != 0 {
				t.Fatalf("%s: %d, %d admits, %d reads, passed %v, caps %v", name, rec.Code, len(admits), len(caps.seen()),
					counts.Passed, counts.Caps)
			}
		}
		// A process just started, its edge as New makes it: its pending sums
		// are a moment old, of the window's length and the table's bound.
		before := time.Now()
		h, c, caps := freshCapDecideEdge(t, map[string]any{"limit_microdollars": limit}, routingsnapshot.SoftCapsEnforce, fresh)
		if p := h.edge.decider.capPending; p == nil || p.window != CapPendingWindow || p.maxKeys != capPendingKeys ||
			!p.began.Equal(before) {
			t.Fatalf("the pending sums New makes: %+v", p)
		}
		passedUntracked("just started", h, c, caps)
		// A window later the same process answers.
		clock := &capClock{at: time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)}
		h, c, caps = softCapDecideEdge(t, map[string]any{"limit_microdollars": limit}, routingsnapshot.SoftCapsEnforce, fresh)
		h.edge.decider.capPending = newCapPending(CapPendingWindow, capPendingKeys, clock.now)
		clock.add(CapPendingWindow - time.Nanosecond)
		passedUntracked("a nanosecond short of the window", h, c, caps)
		clock.add(time.Nanosecond)
		if rec := h.send(t, c); rec.Code != http.StatusOK || len(caps.seen()) != 1 {
			t.Fatalf("a window after the start: %d, %d reads, passed %v", rec.Code, len(caps.seen()),
				h.edge.DecideCounts().Passed)
		}
		// A table with no room for the key.
		h, c, caps = softCapDecideEdge(t, map[string]any{"limit_microdollars": limit}, routingsnapshot.SoftCapsEnforce, fresh)
		full, clock := seasonedPending(1)
		full.admit("another key", 1, yes)
		h.edge.decider.capPending = full
		passedUntracked("the table full", h, c, caps)
		// The other key's sum ages out, and the key is answered.
		clock.add(CapPendingWindow + capBucket)
		if rec := h.send(t, c); rec.Code != http.StatusOK {
			t.Fatalf("once the table has room: %d, passed %v", rec.Code, h.edge.DecideCounts().Passed)
		}
		// The table fills while the key's rows are read (another key's request
		// takes its last place): the key was tracked before the read and is not
		// after it, and is passed all the same, though its rows have the room.
		last, _ := seasonedPending(1)
		h, c, caps = softCapDecideEdge(t, map[string]any{"limit_microdollars": limit}, routingsnapshot.SoftCapsEnforce,
			func(context.Context) ([]keycap.Row, error) {
				last.admit("another key", 1, yes)
				return []keycap.Row{capRow(0, limit, 0)}, nil
			})
		h.edge.decider.capPending = last
		rec := h.send(t, c)
		admits, _, _ := h.admitter.seen()
		counts := h.edge.DecideCounts()
		if rec.Code != http.StatusTeapot || len(admits) != 0 || len(caps.seen()) != 1 ||
			counts.Passed[keycap.PassUntracked] != 1 || counts.Caps["verdict."+keycap.PassUntracked] != 1 {
			t.Fatalf("the table filled during the read: %d, %d admits, %d reads, passed %v, caps %v", rec.Code, len(admits),
				len(caps.seen()), counts.Passed, counts.Caps)
		}
	})
}

// TestTwoCappedKeysDoNotShareAPendingSum: what the process answered on
// another key, however much, is not on this key's sum: its request with
// room for exactly ten holds is answered.
func TestTwoCappedKeysDoNotShareAPendingSum(t *testing.T) {
	const limit = int64(10_000_000)
	const hold = int64(2640)
	bubble.Test(t, func(t *testing.T) {
		h, c, _ := softCapDecideEdge(t, map[string]any{"limit_microdollars": limit}, routingsnapshot.SoftCapsEnforce,
			func(context.Context) ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, limit, limit-10*hold)}, nil
			})
		h.edge.decider.cfg.Mint = Mint{}
		h.edge.decider.capPending.admit("another key's hash", limit, yes)
		if rec := h.send(t, c); rec.Code != http.StatusOK {
			t.Fatalf("with another key's answers pending: %d, passed %v", rec.Code, h.edge.DecideCounts().Passed)
		}
		// This key's own answer is on its sum: the next is busy.
		if rec := h.send(t, c); rec.Code != http.StatusTeapot || h.edge.DecideCounts().Passed[keycap.PassBusy] != 1 {
			t.Fatalf("the key's second request: %d, passed %v", rec.Code, h.edge.DecideCounts().Passed)
		}
		if got, _ := pendingOf(h.edge.decider.capPending, c.Facts.Key.Hash); got != hold {
			t.Fatalf("the key's sum %d, want its one estimate %d", got, hold)
		}
	})
}

// TestAPassedRequestGivesItsEstimateBack: the estimate is charged at the
// check and stays only when the edge answers. A request the edge passes
// after the check (the owner refuses, the insert's scope is taken, the
// insert fails) is Python's to hold, so its estimate is given back and the
// next request, with room for exactly ten holds, is answered. A 200 and the
// 503 of an insert whose outcome is not known keep it: the next is busy.
func TestAPassedRequestGivesItsEstimateBack(t *testing.T) {
	const limit = int64(10_000_000)
	const hold = int64(2640)
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			name   string
			status frontdoor.Status
			insert store.InsertOutcome
			code   int
			pass   string
			kept   bool
		}{
			{"answered", frontdoor.Admitted, store.Inserted, http.StatusOK, "", true},
			{"answered after a read-back", frontdoor.Admitted, store.Landed, http.StatusOK, "", true},
			{"the insert's outcome not known", frontdoor.Admitted, store.Unknown, http.StatusServiceUnavailable, "", true},
			{"the owner busy", frontdoor.Busy, store.Inserted, http.StatusTeapot, PassOwnerBusy, false},
			{"the insert's scope taken", frontdoor.Admitted, store.ScopeTaken, http.StatusTeapot, PassInsertScopeTaken, false},
			{"the insert failed", frontdoor.Admitted, store.Failed, http.StatusTeapot, PassInsertFailed, false},
		} {
			h, c, _ := softCapDecideEdge(t, map[string]any{"limit_microdollars": limit}, routingsnapshot.SoftCapsEnforce,
				func(context.Context) ([]keycap.Row, error) {
					return []keycap.Row{capRow(0, limit, limit-10*hold)}, nil
				})
			h.edge.decider.cfg.Mint = Mint{}
			admitted := h.admitter.authorize
			h.admitter.authorize = func(ctx context.Context, a frontdoor.AuthorizeOf) frontdoor.Authorized {
				if v.status != frontdoor.Admitted {
					return frontdoor.Authorized{Status: v.status}
				}
				return admitted(ctx, a)
			}
			h.rows.insert = func(context.Context) store.InsertOutcome { return v.insert }
			rec := h.send(t, c)
			if rec.Code != v.code || (v.pass != "" && h.edge.DecideCounts().Passed[v.pass] != 1) {
				t.Errorf("%s: %d, passed %v", v.name, rec.Code, h.edge.DecideCounts().Passed)
				continue
			}
			sum, _ := pendingOf(h.edge.decider.capPending, c.Facts.Key.Hash)
			if want := map[bool]int64{true: hold, false: 0}[v.kept]; sum != want {
				t.Errorf("%s: the key's pending sum %d, want %d", v.name, sum, want)
			}
			// The next request, with the owner and the insert answering.
			h.admitter.authorize = admitted
			h.rows.insert = func(context.Context) store.InsertOutcome { return store.Inserted }
			rec = h.send(t, c)
			if v.kept && (rec.Code != http.StatusTeapot || h.edge.DecideCounts().Passed[keycap.PassBusy] != 1) {
				t.Errorf("%s: the next request: %d, passed %v; want busy", v.name, rec.Code, h.edge.DecideCounts().Passed)
			}
			if !v.kept && rec.Code != http.StatusOK {
				t.Errorf("%s: the next request: %d, passed %v; want answered", v.name, rec.Code,
					h.edge.DecideCounts().Passed)
			}
		}
	})
}

// failingWriter is a response writer that fails as the answer is written.
type failingWriter struct{ header http.Header }

func (w *failingWriter) Header() http.Header       { return w.header }
func (w *failingWriter) Write([]byte) (int, error) { panic("synthetic failure writing the answer") }
func (w *failingWriter) WriteHeader(int)           { panic("synthetic failure writing the answer") }

// TestAChargeIsKeptOnceTheRowMayExist: whether a capped key's estimate
// stays in the pending sum follows the insert, not how the request's
// handler ends. A handler that fails after its insert landed (here, writing
// the answer) leaves a row Python will settle with no key hold, so the
// charge stays; so does one that fails inside the insert, whose row may
// exist. One that fails before the insert wrote nothing, and gives it back.
func TestAChargeIsKeptOnceTheRowMayExist(t *testing.T) {
	const limit = int64(10_000_000)
	const hold = int64(2640)
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			name    string
			arrange func(h *decideEdge) http.ResponseWriter
			rows    int
			kept    bool
		}{
			{"the answer's write fails after the insert landed", func(*decideEdge) http.ResponseWriter {
				return &failingWriter{header: http.Header{}}
			}, 1, true},
			{"the insert itself fails midway", func(h *decideEdge) http.ResponseWriter {
				h.rows.insert = func(context.Context) store.InsertOutcome { panic("synthetic failure in the insert") }
				return httptest.NewRecorder()
			}, 1, true},
			{"the owner fails before any insert", func(h *decideEdge) http.ResponseWriter {
				h.admitter.authorize = func(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
					panic("synthetic failure asking the owner")
				}
				return httptest.NewRecorder()
			}, 0, false},
		} {
			h, c, _ := softCapDecideEdge(t, map[string]any{"limit_microdollars": limit}, routingsnapshot.SoftCapsEnforce,
				func(context.Context) ([]keycap.Row, error) {
					return []keycap.Row{capRow(0, limit, limit-10*hold)}, nil
				})
			h.edge.decider.cfg.Mint = Mint{}
			w := v.arrange(h)
			failed := func() (failed any) {
				defer func() { failed = recover() }()
				h.edge.ServeHTTP(w, request(c, context.Background()))
				return nil
			}()
			h.edge.decider.refunds.Wait()
			h.edge.decider.mixPending.Wait()
			if failed == nil {
				t.Fatalf("%s: the handler did not fail", v.name)
			}
			if got := len(h.rows.inserted()); got != v.rows {
				t.Fatalf("%s: %d inserts, want %d", v.name, got, v.rows)
			}
			sum, _ := pendingOf(h.edge.decider.capPending, c.Facts.Key.Hash)
			if want := map[bool]int64{true: hold, false: 0}[v.kept]; sum != want {
				t.Errorf("%s: the key's pending sum %d, want %d", v.name, sum, want)
			}
		}
	})
}

// TestACapCheckThatDoesNotAdmitIsPassedWhateverItsReason: the decide path's
// gate is the check's admit, not its reason. A check that names no reason
// and does not admit (a verdict nobody computed; a cap that admits beside a
// window verdict nobody computed) passes the request, as key_cap.unread,
// the owner never asked. No such check is made today; the gate does not
// depend on that.
func TestACapCheckThatDoesNotAdmitIsPassedWhateverItsReason(t *testing.T) {
	admit := keycap.Verdict{Decided: true, Room: 1_000_000, Need: 26_400}
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			name string
			c    capRead
			pass string // "" is answered
		}{
			{"a verdict nobody computed", capRead{made: true}, keycap.PassUnread},
			{"no check at all", capRead{}, keycap.PassUnread},
			{"a room computed and no reason, not admitted", capRead{made: true,
				verdict: keycap.Verdict{Room: 1_000_000, Need: 26_400}}, keycap.PassUnread},
			{"the cap admits, a window verdict nobody computed", capRead{made: true, verdict: admit,
				windows: &windowRead{made: true}}, keycap.PassUnread},
			{"the cap admits, a window verdict decided with no reason", capRead{made: true, verdict: admit,
				windows: &windowRead{made: true, verdict: keywindow.Verdict{Decided: true}}}, keycap.PassUnread},
			{"a reason is kept", capRead{made: true, verdict: keycap.Verdict{Decided: true, Pass: keycap.PassNear}},
				keycap.PassNear},
			{"the windows' reason is kept", capRead{made: true, verdict: admit,
				windows: &windowRead{made: true, verdict: keywindow.Verdict{Decided: true, Pass: keywindow.PassExceeded}}},
				keywindow.PassExceeded},
			// The controls: checks that admit are answered.
			{"the cap admits", capRead{made: true, verdict: admit}, ""},
			{"the cap and the windows admit", capRead{made: true, verdict: admit,
				windows: &windowRead{made: true, verdict: keywindow.Verdict{Decided: true, Allowed: true}}}, ""},
		} {
			if got := v.c.pass(); got != v.pass || v.c.admits() != (v.pass == "") {
				t.Errorf("%s: pass %q admits %v, want %q", v.name, got, v.c.admits(), v.pass)
			}
			h, c, caps := softCapDecideEdge(t, map[string]any{"limit_microdollars": 10_000_000},
				routingsnapshot.SoftCapsEnforce, func(context.Context) ([]keycap.Row, error) {
					return []keycap.Row{capRow(0, 10_000_000, 0)}, nil
				})
			h.edge.decider.capCheck = func(context.Context, *Decision, time.Time, time.Time) (capRead, capCharge) {
				return v.c, capCharge{}
			}
			rec := h.send(t, c)
			admits, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if len(caps.seen()) != 0 {
				t.Errorf("%s: the replaced check read the rows", v.name)
			}
			if v.pass == "" {
				if rec.Code != http.StatusOK || len(admits) != 1 {
					t.Errorf("%s: %d, %d admits, passed %v; want answered", v.name, rec.Code, len(admits), counts.Passed)
				}
				continue
			}
			if rec.Code != http.StatusTeapot || len(admits) != 0 || len(h.rows.inserted()) != 0 || counts.Passed[v.pass] != 1 ||
				counts.Answered != 0 {
				t.Errorf("%s: %d, %d admits, %d inserts, passed %v; want %q", v.name, rec.Code, len(admits),
					len(h.rows.inserted()), counts.Passed, v.pass)
			}
		}
	})
}
