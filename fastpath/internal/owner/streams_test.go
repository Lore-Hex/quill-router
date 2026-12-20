package owner

// Streams on the fast-path lease, the owner's part
// (docs/design/fast-admission-streams.md section 4.6): the echo the owner
// takes for a gateway that keeps no deadline, a running charge that may
// fall, and a stream hold's reap floor.

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"
	"unicode/utf8"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// streamFixture is an owner whose holds live an hour, with a grace of a
// minute and the reap floor given, and a lease of its that lasts three
// hours, so a stream heartbeats long after its admission.
func streamFixture(t *testing.T, floor StreamReap, recordFloor bool) (*fixture, *Lease) {
	t.Helper()
	f := newFixture(t, 1000, nil, func(c *Config) {
		c.Grace, c.StreamReap, c.RecordReapFloor = time.Minute, floor, recordFloor
	})
	l, err := f.owner.Take("lease-2", "ws-1", 1000, start.Add(3*time.Hour))
	if err != nil {
		t.Fatal(err)
	}
	return f, l
}

// fixtureSkew is newFixture's skew allowance.
const fixtureSkew = 2 * time.Second

func admitOn(t *testing.T, l *Lease, e int64, stream bool) string {
	t.Helper()
	a, err := l.Admit(Admission{Estimate: e, Stream: stream, Boot: boot})
	if err != nil {
		t.Fatalf("admitting %d: %v", e, err)
	}
	return a.Auth
}

func TestARunningChargeMayFallButNeverPassesTheHold(t *testing.T) {
	f := newFixture(t, 1000, nil)
	ctx := context.Background()
	a := f.admit(t, 500, true)
	first, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
		Basis: []byte("terms")})
	if err != nil {
		t.Fatal(err)
	}
	// A cache-read count reported after the prompt: more usage, a lower
	// charge. Accepted, and the record carries the lower charge.
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 11, Running: 19,
		Echoed: first}); err != nil {
		t.Fatalf("a falling running charge: %v", err)
	}
	recs := f.log.records(t, "lease-1")
	if got := recs[len(recs)-1].Snapshot.Running; got != 19 {
		t.Fatalf("the record's running charge %d, want 19", got)
	}
	for name, hb := range map[string]HeartbeatOf{
		"over the hold":   {GatewaySeq: 3, Hash: sum("h3"), Usage: 12, Running: 501, Echoed: first},
		"negative":        {GatewaySeq: 3, Hash: sum("h3"), Usage: 12, Running: -1, Echoed: first},
		"usage regressed": {GatewaySeq: 3, Hash: sum("h3"), Usage: 10, Running: 19, Echoed: first},
	} {
		if _, err := f.lease.Heartbeat(ctx, a, hb); !errors.Is(err, ErrRejected) {
			t.Errorf("%s: %v, want %v", name, err, ErrRejected)
		}
	}
	// At the hold exactly is taken.
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 12, Running: 500,
		Echoed: first}); err != nil {
		t.Fatalf("a running charge at the hold: %v", err)
	}
}

func TestEchoGrantedTakesTheDeadlineLastGranted(t *testing.T) {
	f := newFixture(t, 1000, nil)
	ctx := context.Background()
	a := f.admit(t, 500, true)
	// The first heartbeat has no deadline to echo; EchoGranted there asks
	// for nothing.
	first, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
		Basis: []byte("terms"), EchoGranted: true})
	if err != nil {
		t.Fatal(err)
	}
	// Neither an echo nor EchoGranted: refused, as before.
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 11, Running: 21}); !errors.Is(err, ErrRejected) {
		t.Fatalf("a later heartbeat with no echo: %v", err)
	}
	// Both: refused, there is one echo.
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 11, Running: 21,
		Echoed: first, EchoGranted: true}); !errors.Is(err, ErrRejected) {
		t.Fatalf("an echo and EchoGranted: %v", err)
	}
	f.clock.advance(10 * time.Second)
	second, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 11, Running: 21,
		EchoGranted: true})
	if err != nil || !second.Equal(start.Add(40*time.Second)) {
		t.Fatalf("EchoGranted within the deadline: %v %v", second, err)
	}
	// A replay is answered as the heartbeat it repeats.
	if again, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 11, Running: 21,
		EchoGranted: true}); err != nil || !again.Equal(second) {
		t.Fatalf("a replay of EchoGranted: %v %v", again, err)
	}
	// Acknowledged past the deadline the owner last granted: the stream's
	// gateway learned it too late, deadline_passed, as an echo of that
	// deadline would be.
	f.clock.advance(31 * time.Second)
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 12, Running: 22,
		EchoGranted: true}); !errors.Is(err, ErrDeadlinePassed) {
		t.Fatalf("EchoGranted acknowledged past the last deadline: %v, want %v", err, ErrDeadlinePassed)
	}
}

// TestAStreamHoldIsReapedNoSoonerThanItsFloor: the floor's two terms and
// its cap, each a nanosecond before and at its instant, and a hold that is
// not a stream never has one.
func TestAStreamHoldIsReapedNoSoonerThanItsFloor(t *testing.T) {
	ctx := context.Background()
	floor := StreamReap{AfterAdmission: 10 * time.Minute, AfterHeartbeat: 5 * time.Minute}
	dueAt := func(t *testing.T, l *Lease, auth string, at time.Time) {
		t.Helper()
		for _, d := range l.due(at.Add(-time.Nanosecond), time.Minute) {
			if d.Auth == auth {
				t.Fatalf("due a nanosecond before %v", at)
			}
		}
		found := false
		for _, d := range l.due(at, time.Minute) {
			found = found || d.Auth == auth
		}
		if !found {
			t.Fatalf("not due at %v", at)
		}
	}

	// The fixture's skew allowance, 2 s, joins each term; the cap does not
	// move. Admitted at start, a heartbeat at start+1m: the admission's
	// term, start+10m, is the later.
	f, l := streamFixture(t, floor, false)
	a := admitOn(t, l, 100, true)
	f.clock.advance(time.Minute)
	if _, err := l.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("a1"), Usage: 1, Running: 1,
		Basis: []byte("t")}); err != nil {
		t.Fatal(err)
	}
	dueAt(t, l, a, start.Add(10*time.Minute+fixtureSkew))

	// Heartbeats every 30 s to start+8m: the last one's term, start+13m,
	// is the later.
	f2, l2 := streamFixture(t, floor, false)
	b := admitOn(t, l2, 100, true)
	f2.clock.advance(time.Minute)
	gb, err := l2.Heartbeat(ctx, b, HeartbeatOf{GatewaySeq: 1, Hash: sum("b1"), Usage: 1, Running: 1, Basis: []byte("t")})
	if err != nil {
		t.Fatal(err)
	}
	for i := int64(2); i <= 15; i++ {
		f2.clock.advance(30 * time.Second)
		if gb, err = l2.Heartbeat(ctx, b, HeartbeatOf{GatewaySeq: i, Hash: sum(fmt.Sprintf("b%d", i)), Usage: i,
			Running: i, Echoed: gb}); err != nil {
			t.Fatalf("heartbeat %d: %v", i, err)
		}
	}
	// The last at start+8m: start+13m, after start+10m, each plus the skew.
	if now := f2.clock.Now(); !now.Equal(start.Add(8 * time.Minute)) {
		t.Fatalf("the last heartbeat at %v", now)
	}
	dueAt(t, l2, b, start.Add(13*time.Minute+fixtureSkew))

	// A heartbeat near the end of life (an hour): the floor is capped at
	// the end of life plus the grace, start+61m, before start+58m+5m+2s.
	f3, l3 := streamFixture(t, floor, false)
	c := admitOn(t, l3, 100, true)
	f3.clock.advance(58 * time.Minute)
	if _, err := l3.Heartbeat(ctx, c, HeartbeatOf{GatewaySeq: 1, Hash: sum("c1"), Usage: 1, Running: 1, Basis: []byte("t")}); err != nil {
		t.Fatal(err)
	}
	dueAt(t, l3, c, start.Add(61*time.Minute))

	// No floor: a stream's hold is due at its deadline plus the grace, as
	// before.
	f4, l4 := streamFixture(t, StreamReap{}, false)
	d := admitOn(t, l4, 100, true)
	f4.clock.advance(time.Minute)
	gd, err := l4.Heartbeat(ctx, d, HeartbeatOf{GatewaySeq: 1, Hash: sum("d1"), Usage: 1, Running: 1, Basis: []byte("t")})
	if err != nil {
		t.Fatal(err)
	}
	dueAt(t, l4, d, gd.Add(time.Minute))
}

func TestOnlyAStreamsHoldHasAReapFloor(t *testing.T) {
	floor := StreamReap{AfterAdmission: 10 * time.Minute, AfterHeartbeat: 5 * time.Minute}
	beat := start.Add(time.Minute)
	deadline := beat.Add(30 * time.Second)
	plain := &hold{stream: false, admitted: start, endOfLife: start.Add(time.Hour)}
	if got := floor.reapDeadline(plain, beat, deadline, time.Minute, fixtureSkew); !got.IsZero() {
		t.Fatalf("a hold that is not a stream has a reap deadline %v", got)
	}
	stream := &hold{stream: true, admitted: start, endOfLife: start.Add(time.Hour)}
	if got := floor.reapDeadline(stream, beat, deadline, time.Minute, 0); !got.Equal(start.Add(9 * time.Minute)) {
		t.Fatalf("a stream's reap deadline %v, want the floor less the grace, %v", got, start.Add(9*time.Minute))
	}
	// The skew allowance joins the floor, so an owner whose clock runs that
	// far ahead still reaps no sooner than the control plane's row expires.
	if got := floor.reapDeadline(stream, beat, deadline, time.Minute, fixtureSkew); !got.Equal(start.Add(9*time.Minute + fixtureSkew)) {
		t.Fatalf("a stream's reap deadline with the skew %v", got)
	}
	// It does not move the cap: a heartbeat near the end of life.
	late := start.Add(58 * time.Minute)
	if got := floor.reapDeadline(stream, late, late.Add(30*time.Second), time.Minute, fixtureSkew); !got.Equal(start.Add(time.Hour)) {
		t.Fatalf("a capped reap deadline %v, want the end of life", got)
	}
	// A floor before the deadline plus the grace changes nothing.
	short := StreamReap{AfterAdmission: time.Second, AfterHeartbeat: time.Second}
	if got := short.reapDeadline(stream, beat, deadline, time.Minute, fixtureSkew); !got.IsZero() {
		t.Fatalf("a floor before the deadline gave %v", got)
	}
}

// TestTheReapFloorIsRecordedOnlyWhenAsked: an owner that applies the floor
// to its own reaps writes records an auditor from before the field reads,
// byte for byte as before, until RecordReapFloor; then each stream
// heartbeat's record and its hold in a hand-off carry it.
func TestTheReapFloorIsRecordedOnlyWhenAsked(t *testing.T) {
	ctx := context.Background()
	floor := StreamReap{AfterAdmission: 10 * time.Minute, AfterHeartbeat: 5 * time.Minute}
	for _, recordFloor := range []bool{false, true} {
		f, l := streamFixture(t, floor, recordFloor)
		a := admitOn(t, l, 100, true)
		if _, err := l.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("r1"), Usage: 1, Running: 1,
			Basis: []byte("t")}); err != nil {
			t.Fatal(err)
		}
		f.log.mu.Lock()
		raw := f.log.stored["lease-2"][0]
		f.log.mu.Unlock()
		has := bytes.Contains(raw, []byte(`"reap_deadline"`))
		if has != recordFloor {
			t.Fatalf("RecordReapFloor %v: the record %s", recordFloor, raw)
		}
		r, err := record.Decode(raw)
		if err != nil {
			t.Fatal(err)
		}
		want := time.Time{}
		if recordFloor {
			want = start.Add(9*time.Minute + fixtureSkew)
		}
		if !r.Snapshot.ReapDeadline.Equal(want) {
			t.Fatalf("RecordReapFloor %v: the reap deadline %v, want %v", recordFloor, r.Snapshot.ReapDeadline, want)
		}
		// The owner's own reap waits for the floor either way.
		if d := l.due(start.Add(10*time.Minute+fixtureSkew-time.Nanosecond), time.Minute); len(d) != 0 {
			t.Fatalf("RecordReapFloor %v: due before the floor", recordFloor)
		}
		if _, err := l.handoff(ctx); err != nil {
			t.Fatal(err)
		}
		var holds []record.HeldHold
		for _, r := range f.log.records(t, "lease-2") {
			if r.Kind == record.Handoff {
				holds = append(holds, r.Holds...)
			}
		}
		if len(holds) != 1 || holds[0].Snapshot == nil || !holds[0].Snapshot.ReapDeadline.Equal(want) {
			t.Fatalf("RecordReapFloor %v: the handed-off hold %+v", recordFloor, holds)
		}
	}
}

// TestOnlyAStreamsRecordsCarryTheFloor (increment 2b): with the floor
// recorded, a stream heartbeat's record and its hold in a hand-off carry the
// reap deadline, which an auditor reads as the deadline a reap waits for
// (record.Snapshot.ReapAfter); a hold that is not a stream, and a stream
// whose floor is not after its deadline plus the grace, carry none, so their
// records are byte for byte what an owner without the floor writes.
func TestOnlyAStreamsRecordsCarryTheFloor(t *testing.T) {
	ctx := context.Background()
	floor := StreamReap{AfterAdmission: 10 * time.Minute, AfterHeartbeat: 5 * time.Minute}
	encodedHolds := func(t *testing.T, f *fixture) [][]byte {
		t.Helper()
		f.log.mu.Lock()
		defer f.log.mu.Unlock()
		return append([][]byte(nil), f.log.stored["lease-2"]...)
	}
	run := func(t *testing.T, floor StreamReap, record bool) [][]byte {
		t.Helper()
		f, l := streamFixture(t, floor, record)
		s := admitOn(t, l, 100, true)
		admitOn(t, l, 50, false)
		if _, err := l.Heartbeat(ctx, s, HeartbeatOf{GatewaySeq: 1, Hash: sum("s1"), Usage: 1, Running: 1,
			Basis: []byte("t")}); err != nil {
			t.Fatal(err)
		}
		if _, err := l.handoff(ctx); err != nil {
			t.Fatal(err)
		}
		return encodedHolds(t, f)
	}
	with := run(t, floor, true)
	var stream, plain int
	for _, raw := range with {
		r, err := record.Decode(raw)
		if err != nil {
			t.Fatal(err)
		}
		switch r.Kind {
		case record.Heartbeat:
			if got := r.Snapshot.ReapAfter(); !got.Equal(start.Add(9*time.Minute + fixtureSkew)) {
				t.Fatalf("the heartbeat record's reap deadline %v", got)
			}
			stream++
		case record.Handoff:
			for _, h := range r.Holds {
				switch {
				case h.Estimate == 100 && h.Snapshot != nil && h.Snapshot.ReapAfter().Equal(start.Add(9*time.Minute+fixtureSkew)):
					stream++
				case h.Estimate == 50 && h.Snapshot == nil:
					plain++
				default:
					t.Fatalf("a handed-off hold %+v (snapshot %+v)", h, h.Snapshot)
				}
			}
		}
	}
	if stream != 2 || plain != 1 {
		t.Fatalf("records with the floor: %d of the stream, %d of the plain hold", stream, plain)
	}
	// A floor that is never after the deadline plus the grace: the records
	// are those of an owner that records no floor.
	short := StreamReap{AfterAdmission: time.Second, AfterHeartbeat: time.Second}
	recorded, unrecorded := run(t, short, true), run(t, short, false)
	if len(recorded) != len(unrecorded) {
		t.Fatalf("%d records, %d without the floor", len(recorded), len(unrecorded))
	}
	for i := range recorded {
		if !bytes.Equal(recorded[i], unrecorded[i]) {
			t.Fatalf("record %d differs:\n%s\n%s", i, recorded[i], unrecorded[i])
		}
	}
}

// TestAStreamsCeilingIsKeptAndRaisesNothingYet: a stream admitted with a
// spend ceiling above its hold (docs/design/fast-admission-streams.md
// section 12) takes room for the hold alone, and its hold keeps the
// ceiling; its heartbeats are still bounded by the hold, and its records are
// byte for byte those of the same stream admitted without one. A ceiling
// below the hold, a negative one, or one on a hold that is not a stream is
// refused, by the lease and by the owner alike.
func TestAStreamsCeilingIsKeptAndRaisesNothingYet(t *testing.T) {
	ctx := context.Background()
	run := func(t *testing.T, ceiling int64) [][]byte {
		t.Helper()
		f := newFixture(t, 1000, nil)
		got, err := f.lease.Admit(Admission{Estimate: 500, Stream: true, Boot: boot, Ceiling: ceiling})
		if err != nil {
			t.Fatalf("a ceiling of %d: %v", ceiling, err)
		}
		a := got.Auth
		f.lease.mu.Lock()
		kept := f.lease.holds[a].ceiling
		f.lease.mu.Unlock()
		if want := max(ceiling, 500); kept != want {
			t.Fatalf("a ceiling of %d kept as %d, want %d", ceiling, kept, want)
		}
		if b := f.lease.Books(); b.Held != 500 || b.Free() != 500 {
			t.Fatalf("a ceiling of %d: %+v, want the hold's 500 held and 500 free", ceiling, b)
		}
		first, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
			Basis: []byte("terms")})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 11, Running: 501,
			Echoed: first}); !errors.Is(err, ErrRejected) {
			t.Fatalf("a ceiling of %d: a running charge past the hold: %v, want %v", ceiling, err, ErrRejected)
		}
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 11, Running: 500,
			Echoed: first}); err != nil {
			t.Fatalf("a ceiling of %d: a running charge at the hold: %v", ceiling, err)
		}
		f.log.mu.Lock()
		defer f.log.mu.Unlock()
		return append([][]byte(nil), f.log.stored["lease-1"]...)
	}
	without := run(t, 0)
	// 5000 passes the lease's allocation of 1000: room is taken for the
	// hold alone.
	for _, ceiling := range []int64{500, 800, 5000} {
		with := run(t, ceiling)
		if len(with) != len(without) || len(with) != 2 {
			t.Fatalf("a ceiling of %d: %d records, %d without one", ceiling, len(with), len(without))
		}
		for i := range with {
			if !bytes.Equal(with[i], without[i]) {
				t.Fatalf("a ceiling of %d: record %d differs:\n%s\n%s", ceiling, i, with[i], without[i])
			}
		}
	}

	f := newFixture(t, 1000, nil)
	for name, a := range map[string]Admission{
		"below the hold": {Estimate: 500, Stream: true, Boot: boot, Ceiling: 499},
		"negative":       {Estimate: 500, Stream: true, Boot: boot, Ceiling: -1},
		"not a stream":   {Estimate: 500, Boot: boot, Ceiling: 800},
	} {
		if _, err := f.lease.Admit(a); err == nil || errors.Is(err, ErrNoRoom) {
			t.Errorf("%s: the lease answered %v", name, err)
		}
		if _, err := f.owner.Admit(ShardKey{Workspace: "ws-1", Region: "r", Shard: 0}, a); err == nil ||
			errors.Is(err, ErrNoRoom) {
			t.Errorf("%s: the owner answered %v", name, err)
		}
	}
	if b := f.lease.Books(); b.Held != 0 || b.Open != 0 {
		t.Fatalf("refused admissions left %+v", b)
	}
}

// TestRecordCeilingWritesAStreamsCeiling (docs/design/fast-admission-streams.md
// section 12.4, PR 2): with RecordCeiling on, a stream admitted with a
// ceiling above its hold has its ceiling on its heartbeat records, its hold
// in a hand-off and its reap record, each of which an auditor reads as the
// bound on the running charge; a stream without one, and every record with
// RecordCeiling off, carries none. A heartbeat past the bound its records
// state, the ceiling with RecordCeiling on and the hold with it off, is
// refused (PR 3).
func TestRecordCeilingWritesAStreamsCeiling(t *testing.T) {
	ctx := context.Background()
	ceilings := func(rs []record.Record) map[string]int64 {
		out := map[string]int64{}
		for _, r := range rs {
			switch r.Kind {
			case record.Heartbeat, record.Reap:
				out[string(r.Kind)+" "+r.Auth] = r.Ceiling
			case record.Handoff:
				for _, h := range r.Holds {
					out["held "+h.Auth] = h.Ceiling
				}
			}
		}
		return out
	}
	for _, on := range []bool{true, false} {
		// A heartbeat and a reap.
		f, _, _ := adoptFixture(t, func(c *Config) { c.RecordCeiling = on })
		got, err := f.lease.Admit(Admission{Estimate: 500, Stream: true, Boot: boot, Ceiling: 800})
		if err != nil {
			t.Fatal(err)
		}
		ceiled, plain := got.Auth, f.admit(t, 100, true)
		var granted time.Time
		for _, a := range []string{ceiled, plain} {
			if granted, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10,
				Running: 90, Basis: []byte("terms")}); err != nil {
				t.Fatal(err)
			}
		}
		past := int64(501)
		if on {
			past = 801
		}
		if _, err := f.lease.Heartbeat(ctx, ceiled, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 11,
			Running: past, Echoed: granted}); !errors.Is(err, ErrRejected) {
			t.Fatalf("RecordCeiling %v: a running charge of %d: %v, want %v", on, past, err, ErrRejected)
		}
		f.clock.advance(granted.Add(time.Minute).Sub(start))
		renewAndReap(t, f)
		want := map[string]int64{"hb " + ceiled: 0, "hb " + plain: 0, "reap " + ceiled: 0, "reap " + plain: 0}
		if on {
			want["hb "+ceiled], want["reap "+ceiled] = 800, 800
		}
		if got := ceilings(f.log.records(t, "lease-1")); fmt.Sprint(got) != fmt.Sprint(want) {
			t.Fatalf("RecordCeiling %v: the ceilings recorded %v, want %v", on, got, want)
		}

		// A hand-off.
		g := newFixture(t, 1000, nil, func(c *Config) { c.Grace, c.RecordCeiling = time.Minute, on })
		l, err := g.owner.Take("lease-2", "ws-1", 1000, start.Add(3*time.Hour))
		if err != nil {
			t.Fatal(err)
		}
		got, err = l.Admit(Admission{Estimate: 500, Stream: true, Boot: boot, Ceiling: 800})
		if err != nil {
			t.Fatal(err)
		}
		ceiled, plain = got.Auth, admitOn(t, l, 100, true)
		if _, err := l.Heartbeat(ctx, ceiled, HeartbeatOf{GatewaySeq: 1, Hash: sum("s1"), Usage: 1, Running: 1,
			Basis: []byte("t")}); err != nil {
			t.Fatal(err)
		}
		if _, err := l.handoff(ctx); err != nil {
			t.Fatal(err)
		}
		want = map[string]int64{"hb " + ceiled: 0, "held " + ceiled: 0, "held " + plain: 0}
		if on {
			want["hb "+ceiled], want["held "+ceiled] = 800, 800
		}
		if got := ceilings(g.log.records(t, "lease-2")); fmt.Sprint(got) != fmt.Sprint(want) {
			t.Fatalf("RecordCeiling %v: the hand-off's ceilings %v, want %v", on, got, want)
		}
	}
}

// TestAStreamRunsToItsCeiling (docs/design/fast-admission-streams.md section
// 12.4, PR 3): with RecordCeiling on, a stream held at r = 500 with a
// ceiling e = 800 has a running charge between r and e taken, and at e, each
// recorded with the ceiling beside the hold, while the lease holds r alone;
// one above e is refused, and records nothing.
func TestAStreamRunsToItsCeiling(t *testing.T) {
	ctx := context.Background()
	f, _, _ := adoptFixture(t, func(c *Config) { c.RecordCeiling = true })
	got, err := f.lease.Admit(Admission{Estimate: 500, Stream: true, Boot: boot, Ceiling: 800})
	if err != nil {
		t.Fatal(err)
	}
	a := got.Auth
	granted, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 90,
		Basis: []byte("terms")})
	if err != nil {
		t.Fatal(err)
	}
	for i, running := range []int64{650, 800} {
		seq := int64(i + 2)
		if granted, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: seq, Hash: sum(fmt.Sprint("h", seq)),
			Usage: 10 * seq, Running: running, Echoed: granted}); err != nil {
			t.Fatalf("a running charge of %d against a hold of 500 and a ceiling of 800: %v", running, err)
		}
	}
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 4, Hash: sum("h4"), Usage: 40, Running: 801,
		Echoed: granted}); !errors.Is(err, ErrRejected) {
		t.Fatalf("a running charge past the ceiling: %v, want %v", err, ErrRejected)
	}
	if b := f.lease.Books(); b.Held != 500 || b.Free() != 500 {
		t.Fatalf("a stream run past its hold: %+v, want the hold's 500 held and 500 free", b)
	}
	var running []int64
	for _, r := range f.log.records(t, "lease-1") {
		if r.Kind != record.Heartbeat {
			continue
		}
		if r.Auth != a || r.Estimate != 500 || r.Ceiling != 800 {
			t.Fatalf("a heartbeat record %+v, want the hold of 500 and the ceiling of 800", r)
		}
		running = append(running, r.Snapshot.Running)
	}
	if fmt.Sprint(running) != "[90 650 800]" {
		t.Fatalf("the running charges recorded %v, want [90 650 800]", running)
	}
	// A hand-off carries the hold at its last snapshot, past the hold, with
	// the ceiling that bounds it.
	if _, err := f.lease.handoff(ctx); err != nil {
		t.Fatal(err)
	}
	var held []record.HeldHold
	for _, r := range f.log.records(t, "lease-1") {
		if r.Kind == record.Handoff {
			held = append(held, r.Holds...)
		}
	}
	if len(held) != 1 || held[0].Auth != a || held[0].Estimate != 500 || held[0].Ceiling != 800 ||
		held[0].Snapshot == nil || held[0].Snapshot.Running != 800 {
		t.Fatalf("the hand-off's holds %+v, want the stream at 800 with its ceiling of 800", held)
	}
}

// TestASettlePastTheHoldOfACeilingedStream (section 12.4, PR 3): with
// RecordCeiling on, a stream held at 500 with a ceiling of 800, heartbeated
// past its hold, settles 650 and wins. Its settle record carries no ceiling,
// which only a heartbeat or a reap may, and the settle frees nothing of the
// hold, before its record is acknowledged or after: the 150 past the hold
// comes from the lease's free room.
func TestASettlePastTheHoldOfACeilingedStream(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFixture(t, 1000, nil, func(c *Config) { c.RecordCeiling = true })
		got, err := f.lease.Admit(Admission{Estimate: 500, Stream: true, Boot: boot, Ceiling: 800})
		if err != nil {
			t.Fatal(err)
		}
		a := got.Auth
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 60, Running: 600,
			Basis: []byte("terms")}); err != nil {
			t.Fatal(err)
		}
		f.log.hold()
		done := make(chan Outcome, 1)
		go func() {
			out, err := f.lease.Settle(ctx, a, 650, sum("d1"))
			if err != nil {
				t.Error(err)
			}
			done <- out
		}()
		synctest.Wait()
		if len(f.log.records(t, "lease-1")) != 2 {
			t.Fatal("the settle's record did not happen")
		}
		if b := f.lease.Books(); b.Held != 0 || b.Consumed != 650 || b.Pending != 0 || b.Free() != 350 ||
			b.Shortfall != 0 {
			f.log.letGo()
			<-done
			t.Fatalf("the books before the settle's acknowledgement %+v, want 650 consumed, nothing pending and "+
				"350 free", b)
		}
		f.log.letGo()
		synctest.Wait()
		select {
		case out := <-done:
			if !reflect.DeepEqual(out, Outcome{Kind: record.Settle, Charge: 650, Digest: sum("d1")}) {
				t.Fatalf("the settle: %+v", out)
			}
		default:
			t.Fatal("the settle did not return after acknowledgement")
		}
		if b := f.lease.Books(); b.Pending != 0 || b.Free() != 350 {
			t.Fatalf("the books once acknowledged %+v", b)
		}
		r := lastTerminal(t, f)
		if r.Kind != record.Settle || r.Auth != a || r.Charge != 650 || r.Estimate != 500 || r.Ceiling != 0 ||
			r.Shortfall != 0 {
			t.Fatalf("the settle record %+v, want a charge of 650 against a hold of 500 and no ceiling", r)
		}
	})
}

// TestAnOwnersReapPastTheHoldRaisesTheShortfallByTheLack (section 12.4, PR
// 3): a stream held at 500 with a ceiling of 800, last heartbeated at 750, is
// reaped by its owner at 750, its reap record and its full record stating
// the ceiling. The 250 past the hold comes first from the lease's free room;
// what that lacks, and only that, joins the shortfall total and the
// allocation, which the shortfall writer stores: 150 with 100 free, nothing
// with 500 free. The reap frees nothing of the hold, before its record is
// acknowledged or after: 0 free with 100 free before, 250 with 500.
func TestAnOwnersReapPastTheHoldRaisesTheShortfallByTheLack(t *testing.T) {
	ctx := context.Background()
	for _, c := range []struct {
		other     int64 // another hold on the lease, never heartbeated
		shortfall int64
		free      int64 // the lease's free room once reaped
	}{{400, 150, 0}, {0, 0, 250}} {
		bubble.Test(t, func(t *testing.T) {
			f, sp, rec := adoptFixture(t, func(c *Config) { c.RecordCeiling = true })
			got, err := f.lease.Admit(Admission{Estimate: 500, Stream: true, Boot: boot, Ceiling: 800})
			if err != nil {
				t.Fatal(err)
			}
			a := got.Auth
			if c.other > 0 {
				f.admit(t, c.other, false)
			}
			granted, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 75,
				Running: 750, Basis: []byte("terms")})
			if err != nil {
				t.Fatal(err)
			}
			f.clock.advance(granted.Add(time.Minute).Sub(start))
			renew(t, f)
			// The reap's record waits for its acknowledgement.
			f.log.hold()
			if err := f.owner.Reap(ctx); err != nil {
				t.Fatal(err)
			}
			if b := f.lease.Books(); b.Pending != 0 || b.Free() != c.free {
				f.log.letGo()
				t.Fatalf("another hold of %d: the books before the reap's acknowledgement %+v, want nothing pending "+
					"and %d free", c.other, b, c.free)
			}
			f.log.letGo()
			r := lastTerminal(t, f)
			if r.Kind != record.Reap || r.Auth != a || r.Charge != 750 || r.Estimate != 500 || r.Ceiling != 800 ||
				r.Shortfall != c.shortfall {
				t.Fatalf("another hold of %d: the reap record %+v, want a charge of 750 at a ceiling of 800 and a "+
					"shortfall of %d", c.other, r, c.shortfall)
			}
			synctest.Wait()
			b := f.lease.Books()
			if b.Pending != 0 || b.Free() != c.free {
				t.Fatalf("another hold of %d: the reap's acknowledgement did not settle books %+v", c.other, b)
			}
			if b.Shortfall != c.shortfall || b.Allocation != 1000+c.shortfall || b.Consumed != 750 || b.Held != c.other {
				t.Fatalf("another hold of %d: the books after the reap %+v", c.other, b)
			}
			if c.shortfall > 0 {
				_, _, landed, _ := sp.state()
				if len(landed) == 0 || landed[len(landed)-1] != c.shortfall {
					t.Fatalf("another hold of %d: the shortfall's write did not land: %v", c.other, landed)
				}
			}
			_, data := rec.published()
			var full dueReap
			if len(data) != 1 || json.Unmarshal(data[0], &full) != nil || full.Charge != 750 || full.Estimate != 500 ||
				full.Ceiling != 800 || !bytes.Equal(sum(string(data[0])), r.Digest) {
				t.Fatalf("another hold of %d: the reap's full records %q", c.other, data)
			}
		})
	}
}

// TestRecordCeilingOffWritesTheRecordsOfPR1 (section 12.4, PR 3): with
// RecordCeiling off, a stream admitted with a ceiling writes byte for byte
// the heartbeat, reap, full reap and hand-off records it writes admitted
// without one, as PR 1's owner did, and a running charge past its hold is
// refused. With RecordCeiling on, as the service's defaults now have it, a
// stream with no ceiling writes those same bytes too, so no record changes
// until a gateway sends a ceiling (PR 4).
func TestRecordCeilingOffWritesTheRecordsOfPR1(t *testing.T) {
	ctx := context.Background()
	run := func(on bool, ceiling int64) []byte {
		t.Helper()
		f, _, rec := adoptFixture(t, func(c *Config) { c.RecordCeiling = on })
		got, err := f.lease.Admit(Admission{Estimate: 500, Stream: true, Boot: boot, Ceiling: ceiling})
		if err != nil {
			t.Fatal(err)
		}
		a := got.Auth
		granted, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10,
			Running: 90, Basis: []byte("terms")})
		if err != nil {
			t.Fatal(err)
		}
		if granted, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 50,
			Running: 500, Echoed: granted}); err != nil {
			t.Fatal(err)
		}
		_, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 51, Running: 501,
			Echoed: granted})
		if past := errors.Is(err, ErrRejected); past != (!on || ceiling == 0) {
			t.Fatalf("RecordCeiling %v, a ceiling of %d: a running charge past the hold: %v", on, ceiling, err)
		}
		f.clock.advance(granted.Add(time.Minute).Sub(start))
		renewAndReap(t, f)

		g := newFixture(t, 1000, nil, func(c *Config) { c.Grace, c.RecordCeiling = time.Minute, on })
		l, err := g.owner.Take("lease-2", "ws-1", 1000, start.Add(3*time.Hour))
		if err != nil {
			t.Fatal(err)
		}
		got, err = l.Admit(Admission{Estimate: 500, Stream: true, Boot: boot, Ceiling: ceiling})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := l.Heartbeat(ctx, got.Auth, HeartbeatOf{GatewaySeq: 1, Hash: sum("s1"), Usage: 1, Running: 1,
			Basis: []byte("t")}); err != nil {
			t.Fatal(err)
		}
		admitOn(t, l, 100, true)
		if _, err := l.handoff(ctx); err != nil {
			t.Fatal(err)
		}
		_, full := rec.published()
		handedOff := slices.ContainsFunc(g.log.records(t, "lease-2"), func(r record.Record) bool {
			return r.Kind == record.Handoff && len(r.Holds) == 2
		})
		if r := lastTerminal(t, f); r.Kind != record.Reap || len(full) != 1 || !handedOff {
			t.Fatalf("RecordCeiling %v, a ceiling of %d: the reap %+v, %d full records, a hand-off %v", on,
				ceiling, r, len(full), handedOff)
		}
		f.log.mu.Lock()
		g.log.mu.Lock()
		defer f.log.mu.Unlock()
		defer g.log.mu.Unlock()
		var all [][]byte
		for _, rs := range [][][]byte{f.log.stored["lease-1"], full, g.log.stored["lease-2"]} {
			all = append(all, rs...)
			all = append(all, []byte("--"))
		}
		return bytes.Join(all, []byte("\n"))
	}
	pr1 := run(false, 0)
	for _, c := range []struct {
		on      bool
		ceiling int64
	}{{false, 800}, {true, 0}} {
		if got := run(c.on, c.ceiling); !bytes.Equal(got, pr1) {
			t.Fatalf("RecordCeiling %v, a ceiling of %d: the records\n%s\nwant\n%s", c.on, c.ceiling, got, pr1)
		}
	}
	// The comparison sees a ceiling where one is stated.
	if bytes.Equal(run(true, 800), pr1) {
		t.Fatal("RecordCeiling on with a ceiling of 800 wrote the records of a stream without one")
	}
}

type ownerBaseline struct {
	Version int                    `json:"version"`
	Source  string                 `json:"source"`
	Cases   map[string]baselineRun `json:"cases"`
}

type baselineRun struct {
	ReapLog     []string          `json:"reap_log"`
	FullRecords []string          `json:"full_records"`
	HandoffLog  []string          `json:"handoff_log"`
	Deadlines   map[string]string `json:"deadlines"`
	Outcomes    map[string]string `json:"outcomes"`
}

func holdPair(l *Lease, auth string) (*record.Counts, string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	h := l.holds[auth]
	if h == nil {
		return nil, ""
	}
	return h.counts.Clone(), h.endpoint
}

func checkPair(t *testing.T, label string, gotC *record.Counts, gotE string, wantC *record.Counts, wantE string) {
	t.Helper()
	if (gotC == nil) != (wantC == nil) || (gotC != nil && *gotC != *wantC) || gotE != wantE {
		t.Fatalf("%s: got (%+v, %q), want (%+v, %q)", label, gotC, gotE, wantC, wantE)
	}
}

func assertReapOutcome(t *testing.T, label string, out Outcome, err error, wantCharge int64, wantRecorded bool,
	wantSeq *int64, wantSnap *record.ReapSnapshot) {
	t.Helper()
	if err != nil {
		t.Fatalf("%s: unexpected err %v", label, err)
	}
	if out.Kind != record.Reap || out.Charge != wantCharge || out.Recorded != wantRecorded {
		t.Fatalf("%s: got outcome %+v, want kind=reap charge=%d recorded=%v", label, out, wantCharge, wantRecorded)
	}
	if (out.SnapshotSeq == nil) != (wantSeq == nil) || (wantSeq != nil && *out.SnapshotSeq != *wantSeq) {
		t.Fatalf("%s: got SnapshotSeq=%v, want %v", label, out.SnapshotSeq, wantSeq)
	}
	if (out.Snapshot == nil) != (wantSnap == nil) || (wantSnap != nil && *out.Snapshot != *wantSnap) {
		t.Fatalf("%s: got Snapshot=%+v, want %+v", label, out.Snapshot, wantSnap)
	}
}

func ptrInt64(v int64) *int64 { return &v }

func invalidHeartbeatPairs() []struct {
	name     string
	counts   *record.Counts
	endpoint string
} {
	zero := func() *record.Counts { return &record.Counts{} }
	return []struct {
		name     string
		counts   *record.Counts
		endpoint string
	}{
		{"endpoint_513_with_counts", zero(), strings.Repeat("a", record.MaxEndpointBytes+1)},
		{"endpoint_513_without_counts", nil, strings.Repeat("a", record.MaxEndpointBytes+1)},
		{"counts_without_endpoint", zero(), ""},
		{"endpoint_without_counts", nil, "ep-1"},
		{"neg_cache_creation", &record.Counts{CacheCreationInputTokens: -1}, "ep-1"},
		{"neg_cache_read", &record.Counts{CacheReadInputTokens: -1}, "ep-1"},
		{"neg_input", &record.Counts{InputTokens: -1}, "ep-1"},
		{"neg_output", &record.Counts{OutputTokens: -1}, "ep-1"},
		{"neg_price_tier", &record.Counts{PriceTierInputTokens: -1}, "ep-1"},
		{"neg_reasoning", &record.Counts{ReasoningTokens: -1}, "ep-1"},
		{"endpoint_invalid_utf8", zero(), "ep-\xff"},
		{"endpoint_leading_space", zero(), " ep-1"},
		{"endpoint_trailing_space", zero(), "ep-1 "},
		{"endpoint_blank", zero(), "   "},
		{"endpoint_leading_u2028", zero(), "\u2028ep"},
		{"endpoint_trailing_u2029", zero(), "ep\u2029"},
		{"endpoint_129_runes", zero(), strings.Repeat("a", record.MaxEndpoint+1)},
	}
}

// TestRecordFullHeartbeatDefaultAndDarkModeBaseline checks that
// Config.RecordFullHeartbeat defaults to false, and that with the switch off
// every settle-log record, hand-off, manifest, dueReap full record, deadline,
// and Outcome matches bytes captured before the switch existed (even when callers
// supply valid counts and endpoint, and without storing an unlogged pair on
// the hold). With the switch on and no pair supplied, log and full-record bytes
// stay unchanged while reap Outcomes carry SnapshotSeq with nil Snapshot; with
// a pair supplied, records and Outcomes differ and carry the snapshot.
func TestRecordFullHeartbeatDefaultAndDarkModeBaseline(t *testing.T) {
	if (Config{}).RecordFullHeartbeat {
		t.Fatal("Config.RecordFullHeartbeat defaulted to true, want false")
	}
	rawBaseline, err := os.ReadFile(filepath.Join("testdata", "baseline_owner_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var baseline ownerBaseline
	if err := json.Unmarshal(rawBaseline, &baseline); err != nil {
		t.Fatal(err)
	}
	if len(baseline.Cases) != 2 {
		t.Fatalf("baseline has %d cases, want 2", len(baseline.Cases))
	}

	type baseOutcome struct {
		Kind     string `json:"kind"`
		Charge   int64  `json:"charge"`
		Recorded bool   `json:"recorded"`
	}
	type runResult struct {
		run      baselineRun
		outcomes map[string]Outcome
	}
	toStrings := func(bs [][]byte) []string {
		out := make([]string, len(bs))
		for i, b := range bs {
			if !utf8.Valid(b) {
				t.Fatalf("non-UTF-8 record %x", b)
			}
			out[i] = string(b)
		}
		return out
	}
	c1 := record.Counts{CacheCreationInputTokens: 1, CacheReadInputTokens: 2, InputTokens: 3, OutputTokens: 4,
		PriceTierInputTokens: 5, ReasoningTokens: 6}
	c2 := record.Counts{CacheCreationInputTokens: 1, CacheReadInputTokens: 2, InputTokens: 10, OutputTokens: 20,
		PriceTierInputTokens: 5, ReasoningTokens: 6}
	cZero := record.Counts{}

	runCase := func(recordFull, supplyPair, floor, ceilingOn bool, ceiling, running2 int64) runResult {
		t.Helper()
		ctx := context.Background()
		var sr StreamReap
		if floor {
			sr = StreamReap{AfterAdmission: 2 * time.Minute, AfterHeartbeat: 90 * time.Second}
		}
		f, sp, rec := adoptFixture(t, func(c *Config) {
			c.RecordFullHeartbeat = recordFull
			c.RecordReapFloor = floor
			c.RecordCeiling = ceilingOn
			c.StreamReap = sr
		})
		sp.expiry = start.Add(2 * time.Hour)
		admitStream := func(l *Lease) string {
			got, err := l.Admit(Admission{Estimate: 100, Stream: true, Boot: boot, Ceiling: ceiling})
			if err != nil {
				t.Fatal(err)
			}
			return got.Auth
		}
		withPair := func(hb HeartbeatOf, c *record.Counts, ep string) HeartbeatOf {
			if supplyPair && c != nil {
				hb.Counts = c.Clone()
				hb.Endpoint = ep
			}
			return hb
		}
		checkHoldClearedWhenOff := func(l *Lease, auth, step string) {
			if !recordFull {
				gc, ge := holdPair(l, auth)
				checkPair(t, step+" dark hold", gc, ge, nil, "")
			}
		}
		deadlines := map[string]string{}
		outcomes := map[string]string{}
		rawOutcomes := map[string]Outcome{}
		recOut := func(name string, o Outcome, err error) {
			t.Helper()
			if err != nil {
				t.Fatalf("%s: %v", name, err)
			}
			rawOutcomes[name] = o
			b, err := json.Marshal(baseOutcome{Kind: string(o.Kind), Charge: o.Charge, Recorded: o.Recorded})
			if err != nil {
				t.Fatal(err)
			}
			outcomes[name] = string(b)
		}

		a1 := admitStream(f.lease)
		d1, err := f.lease.Heartbeat(ctx, a1, withPair(HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20, Basis: []byte("terms")}, &c1, "ep-1"))
		if err != nil {
			t.Fatal(err)
		}
		checkHoldClearedWhenOff(f.lease, a1, "a1_hb1")
		deadlines["a1_hb1"] = d1.UTC().Format(time.RFC3339Nano)
		d1r, err := f.lease.Heartbeat(ctx, a1, withPair(HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20}, &c1, "ep-1"))
		if err != nil {
			t.Fatal(err)
		}
		checkHoldClearedWhenOff(f.lease, a1, "a1_hb1_replay")
		deadlines["a1_hb1_replay"] = d1r.UTC().Format(time.RFC3339Nano)
		f.clock.advance(5 * time.Second)
		d2, err := f.lease.Heartbeat(ctx, a1, withPair(HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 30, Running: running2, Echoed: d1}, &c2, "ep-1"))
		if err != nil {
			t.Fatal(err)
		}
		checkHoldClearedWhenOff(f.lease, a1, "a1_hb2")
		deadlines["a1_hb2"] = d2.UTC().Format(time.RFC3339Nano)
		d2r, err := f.lease.Heartbeat(ctx, a1, withPair(HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 30, Running: running2, Echoed: d1}, &c2, "ep-1"))
		if err != nil {
			t.Fatal(err)
		}
		checkHoldClearedWhenOff(f.lease, a1, "a1_hb2_replay")
		deadlines["a1_hb2_replay"] = d2r.UTC().Format(time.RFC3339Nano)

		a2 := admitStream(f.lease)
		if _, err := f.lease.Heartbeat(ctx, a2, withPair(HeartbeatOf{GatewaySeq: 1, Hash: sum("s1"), Usage: 5, Running: 15, Basis: []byte("terms-2")}, &c1, "ep-s")); err != nil {
			t.Fatal(err)
		}
		checkHoldClearedWhenOff(f.lease, a2, "a2_hb1")
		out, err := f.lease.Settle(ctx, a2, 25, sum("d2"))
		recOut("a2_settle", out, err)
		out, err = f.lease.Settle(ctx, a2, 99, sum("d2x"))
		recOut("a2_settle_replay", out, err)

		a3 := admitStream(f.lease)
		if _, err := f.lease.Heartbeat(ctx, a3, withPair(HeartbeatOf{GatewaySeq: 1, Hash: sum("r1"), Usage: 7, Running: 12, Basis: []byte("terms-3")}, &c1, "ep-r")); err != nil {
			t.Fatal(err)
		}
		checkHoldClearedWhenOff(f.lease, a3, "a3_hb1")
		out, err = f.lease.Refund(ctx, a3)
		recOut("a3_refund", out, err)
		out, err = f.lease.Refund(ctx, a3)
		recOut("a3_refund_replay", out, err)

		a4 := admitStream(f.lease)
		if _, err := f.lease.Heartbeat(ctx, a4, withPair(HeartbeatOf{GatewaySeq: 1, Hash: sum("z1"), Usage: 0, Running: 0, Basis: []byte("terms-4")}, &cZero, "ep-zero")); err != nil {
			t.Fatal(err)
		}
		checkHoldClearedWhenOff(f.lease, a4, "a4_hb1")

		f.clock.advance(5 * time.Minute)
		renewAndReap(t, f)

		out, err = f.lease.Settle(ctx, a1, 100, sum("late1"))
		recOut("a1_reap_settle", out, err)
		out, err = f.lease.Refund(ctx, a1)
		recOut("a1_reap_refund", out, err)
		out, err = f.lease.Settle(ctx, a4, 100, sum("late4"))
		recOut("a4_reap_settle", out, err)
		out, err = f.lease.Refund(ctx, a4)
		recOut("a4_reap_refund", out, err)

		a5 := admitStream(f.lease)
		if _, err := f.lease.Heartbeat(ctx, a5, withPair(HeartbeatOf{GatewaySeq: 1, Hash: sum("rec1"), Usage: 4, Running: 8, Basis: []byte("terms-5")}, &c1, "ep-rec")); err != nil {
			t.Fatal(err)
		}
		checkHoldClearedWhenOff(f.lease, a5, "a5_hb1")
		f.clock.advance(5 * time.Minute)
		due := f.lease.due(f.clock.Now(), time.Minute)
		if len(due) != 1 || due[0].Auth != a5 {
			t.Fatalf("unexpected due holds: %+v", due)
		}
		fullBytes, err := json.Marshal(due[0])
		if err != nil {
			t.Fatal(err)
		}
		dig := sha256.Sum256(fullBytes)
		f.log.mu.Lock()
		beforeRec := len(f.log.stored["lease-1"])
		f.log.mu.Unlock()
		f.log.hold()
		if err := f.lease.reap(due[0], dig[:]); err != nil {
			t.Fatal(err)
		}
		f.log.mu.Lock()
		stored := len(f.log.stored["lease-1"])
		f.log.mu.Unlock()
		if stored != beforeRec+1 {
			t.Fatalf("reap record not stored: got %d, want %d", stored, beforeRec+1)
		}
		f.clock.advance(2 * time.Hour)
		f.log.letGo()
		out, err = f.lease.Settle(ctx, a5, 1, sum("late5"))
		recOut("a5_recorded_reap_settle", out, err)

		g := newFixture(t, 1000, nil, func(c *Config) {
			c.Grace = time.Minute
			c.RecordFullHeartbeat = recordFull
			c.RecordReapFloor = floor
			c.RecordCeiling = ceilingOn
			c.StreamReap = sr
		})
		l, err := g.owner.Take("lease-2", "ws-1", 1000, start.Add(3*time.Hour))
		if err != nil {
			t.Fatal(err)
		}
		b1 := admitStream(l)
		bd1, err := l.Heartbeat(ctx, b1, withPair(HeartbeatOf{GatewaySeq: 1, Hash: sum("bh1"), Usage: 1, Running: 2, Basis: []byte("bt1")}, &c1, "ep-b1"))
		if err != nil {
			t.Fatal(err)
		}
		checkHoldClearedWhenOff(l, b1, "b1_hb1")
		if _, err := l.Heartbeat(ctx, b1, withPair(HeartbeatOf{GatewaySeq: 2, Hash: sum("bh2"), Usage: 9, Running: running2, Echoed: bd1}, &c2, "ep-b1")); err != nil {
			t.Fatal(err)
		}
		checkHoldClearedWhenOff(l, b1, "b1_hb2")
		admitStream(l)
		admitOn(t, l, 100, false)
		if _, err := l.handoff(ctx); err != nil {
			t.Fatal(err)
		}

		_, full := rec.published()
		full = append(full, fullBytes)
		f.log.mu.Lock()
		reapLog := toStrings(f.log.stored["lease-1"])
		f.log.mu.Unlock()
		g.log.mu.Lock()
		handoffLog := toStrings(g.log.stored["lease-2"])
		g.log.mu.Unlock()
		return runResult{
			run: baselineRun{
				ReapLog:     reapLog,
				FullRecords: toStrings(full),
				HandoffLog:  handoffLog,
				Deadlines:   deadlines,
				Outcomes:    outcomes,
			},
			outcomes: rawOutcomes,
		}
	}

	assertEqualRun := func(t *testing.T, label string, got, want baselineRun) {
		t.Helper()
		gb, _ := json.Marshal(got)
		wb, _ := json.Marshal(want)
		if !bytes.Equal(gb, wb) {
			t.Fatalf("%s mismatch:\ngot:  %s\nwant: %s", label, gb, wb)
		}
	}

	specs := []struct {
		name      string
		floor     bool
		ceilingOn bool
		ceiling   int64
		running2  int64
	}{
		{"plain", false, false, 0, 60},
		{"floor_and_ceiling", true, true, 200, 150},
	}
	for _, sp := range specs {
		want, ok := baseline.Cases[sp.name]
		if !ok {
			t.Fatalf("missing baseline case %q", sp.name)
		}
		t.Run(sp.name, func(t *testing.T) {
			for _, supply := range []bool{false, true} {
				res := runCase(false, supply, sp.floor, sp.ceilingOn, sp.ceiling, sp.running2)
				label := fmt.Sprintf("off/supply=%v", supply)
				assertEqualRun(t, label, res.run, want)
				for name, o := range res.outcomes {
					if o.SnapshotSeq != nil || o.Snapshot != nil {
						t.Fatalf("%s outcome %s leaked snapshot fields: %+v", label, name, o)
					}
				}
			}

			// Switch on, legacy inputs (no pair): log, handoff, full records and
			// base fields match baseline; reap outcomes expose SnapshotSeq with nil Snapshot.
			legacyOn := runCase(true, false, sp.floor, sp.ceilingOn, sp.ceiling, sp.running2)
			assertEqualRun(t, "on/legacy", legacyOn.run, want)
			assertReapOutcome(t, "on/legacy a1_reap_settle", legacyOn.outcomes["a1_reap_settle"], nil, sp.running2, false, ptrInt64(2), nil)
			assertReapOutcome(t, "on/legacy a1_reap_refund", legacyOn.outcomes["a1_reap_refund"], nil, sp.running2, false, ptrInt64(2), nil)
			assertReapOutcome(t, "on/legacy a4_reap_settle", legacyOn.outcomes["a4_reap_settle"], nil, 0, false, ptrInt64(7), nil)
			assertReapOutcome(t, "on/legacy a4_reap_refund", legacyOn.outcomes["a4_reap_refund"], nil, 0, false, ptrInt64(7), nil)
			assertReapOutcome(t, "on/legacy a5_recorded_reap_settle", legacyOn.outcomes["a5_recorded_reap_settle"], nil, 8, true, ptrInt64(11), nil)
			for _, nonReap := range []string{"a2_settle", "a2_settle_replay", "a3_refund", "a3_refund_replay"} {
				if o := legacyOn.outcomes[nonReap]; o.SnapshotSeq != nil || o.Snapshot != nil {
					t.Fatalf("on/legacy %s unexpected snapshot: %+v", nonReap, o)
				}
			}

			// Positive control: switch on with paired inputs changes records and
			// fills Snapshot on reap Outcomes (including all-zero counts) and dueReap.
			fullOn := runCase(true, true, sp.floor, sp.ceilingOn, sp.ceiling, sp.running2)
			if slices.Equal(fullOn.run.ReapLog, want.ReapLog) ||
				slices.Equal(fullOn.run.FullRecords, want.FullRecords) ||
				slices.Equal(fullOn.run.HandoffLog, want.HandoffLog) {
				t.Fatal("positive control: switch on with pair matched baseline bytes")
			}
			for i, fr := range fullOn.run.FullRecords {
				var fields map[string]json.RawMessage
				if err := json.Unmarshal([]byte(fr), &fields); err != nil {
					t.Fatalf("full record %d: %v", i, err)
				}
				if _, hasV := fields["v"]; hasV {
					t.Fatalf("full record %d unexpectedly has v field: %s", i, fr)
				}
				if _, hasC := fields["counts"]; !hasC {
					t.Fatalf("full record %d missing counts: %s", i, fr)
				}
				if _, hasE := fields["endpoint"]; !hasE {
					t.Fatalf("full record %d missing endpoint: %s", i, fr)
				}
			}
			// All-zero counts on a4 must emit all 6 zero keys.
			var zFields map[string]json.RawMessage
			if err := json.Unmarshal([]byte(fullOn.run.FullRecords[1]), &zFields); err != nil {
				t.Fatal(err)
			}
			var zCounts map[string]int64
			if err := json.Unmarshal(zFields["counts"], &zCounts); err != nil || len(zCounts) != 6 {
				t.Fatalf("zero-count full record counts = %s (err=%v), want 6 keys", zFields["counts"], err)
			}
			assertReapOutcome(t, "on/full a1_reap_settle", fullOn.outcomes["a1_reap_settle"], nil, sp.running2, false,
				ptrInt64(2), &record.ReapSnapshot{Counts: c2, Endpoint: "ep-1", Charge: sp.running2})
			assertReapOutcome(t, "on/full a1_reap_refund", fullOn.outcomes["a1_reap_refund"], nil, sp.running2, false,
				ptrInt64(2), &record.ReapSnapshot{Counts: c2, Endpoint: "ep-1", Charge: sp.running2})
			assertReapOutcome(t, "on/full a4_reap_settle", fullOn.outcomes["a4_reap_settle"], nil, 0, false,
				ptrInt64(7), &record.ReapSnapshot{Counts: cZero, Endpoint: "ep-zero", Charge: 0})
			assertReapOutcome(t, "on/full a4_reap_refund", fullOn.outcomes["a4_reap_refund"], nil, 0, false,
				ptrInt64(7), &record.ReapSnapshot{Counts: cZero, Endpoint: "ep-zero", Charge: 0})
			assertReapOutcome(t, "on/full a5_recorded_reap_settle", fullOn.outcomes["a5_recorded_reap_settle"], nil, 8, true,
				ptrInt64(11), &record.ReapSnapshot{Counts: c1, Endpoint: "ep-rec", Charge: 8})
			for _, nonReap := range []string{"a2_settle", "a2_settle_replay", "a3_refund", "a3_refund_replay"} {
				if o := fullOn.outcomes[nonReap]; o.SnapshotSeq != nil || o.Snapshot != nil {
					t.Fatalf("on/full %s unexpected snapshot: %+v", nonReap, o)
				}
			}
		})
	}
}

// Counts without an endpoint, an endpoint without counts, or either invalid is
// refused before the lease's lock and before a replay is recognized, whatever
// RecordFullHeartbeat is. A valid replay keeps what was first logged.
func TestInvalidCountsAreRefusedBeforeTheLock(t *testing.T) {
	ctx := context.Background()
	c1 := record.Counts{InputTokens: 10, OutputTokens: 20}
	c2 := record.Counts{InputTokens: 5, OutputTokens: 99, ReasoningTokens: 7}
	badCases := invalidHeartbeatPairs()

	for _, recordFull := range []bool{false, true} {
		t.Run(fmt.Sprintf("recordFull=%v", recordFull), func(t *testing.T) {
			f := newFixture(t, 1000, nil, func(c *Config) {
				c.RecordFullHeartbeat, c.AnswerWait = recordFull, time.Minute // no answer here waits for it
			})
			fullAuth := f.admit(t, 100, true)
			fullDeadline, err := f.lease.Heartbeat(ctx, fullAuth, HeartbeatOf{
				GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20, Basis: []byte("terms"),
				Counts: c1.Clone(), Endpoint: "ep-1",
			})
			if err != nil {
				t.Fatal(err)
			}
			legacyAuth := f.admit(t, 100, true)
			legacyDeadline, err := f.lease.Heartbeat(ctx, legacyAuth, HeartbeatOf{
				GatewaySeq: 1, Hash: sum("l1"), Usage: 10, Running: 20, Basis: []byte("terms"),
			})
			if err != nil {
				t.Fatal(err)
			}
			decidedAuth := f.admit(t, 100, true)
			if _, err := f.lease.Refund(ctx, decidedAuth); err != nil {
				t.Fatal(err)
			}
			wantRecs := len(f.log.records(t, "lease-1"))

			// Pre-lock: every bad case must return ErrRejected while l.mu is held.
			f.lease.mu.Lock()
			locked := true
			defer func() {
				if locked {
					f.lease.mu.Unlock()
				}
			}()
			for _, tc := range badCases {
				done := make(chan error, 1)
				go func() {
					_, err := f.lease.Heartbeat(ctx, fullAuth, HeartbeatOf{
						GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
						Counts: tc.counts.Clone(), Endpoint: tc.endpoint,
					})
					done <- err
				}()
				select {
				case err := <-done:
					if !errors.Is(err, ErrRejected) {
						t.Fatalf("pre-lock %s: got %v, want ErrRejected", tc.name, err)
					}
				case <-time.After(time.Minute): // only if it waits for the lock held here
					t.Fatalf("pre-lock %s blocked waiting for l.mu", tc.name)
				}
			}
			locked = false
			f.lease.mu.Unlock()

			// Pre-replay and pre-lookup with l.mu unlocked.
			for _, tc := range badCases {
				for _, target := range []struct {
					label string
					auth  string
					seq   int64
					hash  []byte
				}{
					{"full_replay", fullAuth, 1, sum("h1")},
					{"legacy_replay", legacyAuth, 1, sum("l1")},
					{"stale_hash", fullAuth, 1, sum("other")},
					{"unknown_hold", "gwa-lease-1-missing", 1, sum("x")},
					{"decided_hold", decidedAuth, 1, sum("x")},
				} {
					_, err := f.lease.Heartbeat(ctx, target.auth, HeartbeatOf{
						GatewaySeq: target.seq, Hash: target.hash, Usage: 10, Running: 20,
						Counts: tc.counts.Clone(), Endpoint: tc.endpoint,
					})
					if !errors.Is(err, ErrRejected) {
						t.Fatalf("%s/%s: got %v, want ErrRejected", target.label, tc.name, err)
					}
				}
			}

			// Valid replays preserve the originally logged pair and deadline.
			wantFullC, wantFullE := (*record.Counts)(nil), ""
			if recordFull {
				wantFullC, wantFullE = &c1, "ep-1"
			}
			f.clock.advance(5 * time.Second)
			for _, rp := range []struct {
				name string
				c    *record.Counts
				ep   string
			}{
				{"same_pair", c1.Clone(), "ep-1"},
				{"different_valid_pair", c2.Clone(), "ep-2"},
				{"nil_pair", nil, ""},
			} {
				d, err := f.lease.Heartbeat(ctx, fullAuth, HeartbeatOf{
					GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20, Counts: rp.c, Endpoint: rp.ep,
				})
				if err != nil || !d.Equal(fullDeadline) {
					t.Fatalf("full replay %s: got (%v, %v), want (%v, nil)", rp.name, d, err, fullDeadline)
				}
				gc, ge := holdPair(f.lease, fullAuth)
				checkPair(t, "full replay "+rp.name, gc, ge, wantFullC, wantFullE)
			}
			for _, rp := range []struct {
				name string
				c    *record.Counts
				ep   string
			}{
				{"nil_pair", nil, ""},
				{"valid_pair", c2.Clone(), "ep-2"},
			} {
				d, err := f.lease.Heartbeat(ctx, legacyAuth, HeartbeatOf{
					GatewaySeq: 1, Hash: sum("l1"), Usage: 10, Running: 20, Counts: rp.c, Endpoint: rp.ep,
				})
				if err != nil || !d.Equal(legacyDeadline) {
					t.Fatalf("legacy replay %s: got (%v, %v), want (%v, nil)", rp.name, d, err, legacyDeadline)
				}
				gc, ge := holdPair(f.lease, legacyAuth)
				checkPair(t, "legacy replay "+rp.name, gc, ge, nil, "")
			}
			if got := len(f.log.records(t, "lease-1")); got != wantRecs {
				t.Fatalf("replays/rejections published records: got %d, want %d", got, wantRecs)
			}
		})
	}

	// Valid boundary endpoints, MaxInt64/zero counts, and non-step-9 deltas.
	f := newFixture(t, 10000, nil, func(c *Config) { c.RecordFullHeartbeat = true })
	maxC := record.Counts{
		CacheCreationInputTokens: math.MaxInt64,
		CacheReadInputTokens:     math.MaxInt64,
		InputTokens:              math.MaxInt64,
		OutputTokens:             math.MaxInt64,
		PriceTierInputTokens:     math.MaxInt64,
		ReasoningTokens:          math.MaxInt64,
	}
	validCases := []struct {
		name string
		c    record.Counts
		ep   string
	}{
		{"all_zero", record.Counts{}, "e"},
		{"all_max", maxC, strings.Repeat("a", record.MaxEndpoint)},
		{"utf8_4b_128", c1, strings.Repeat("\U0001F600", record.MaxEndpoint)},
		{"lt_128", c1, strings.Repeat("<", record.MaxEndpoint)},
		{"ctrl_128", c1, strings.Repeat("\x1c", record.MaxEndpoint)},
		{"interior_cc", c1, "a\x00b\nb\tb"},
		{"trailing_x1c", c1, "a\x1c"},
		{"genuine_fffd", c1, "a\uFFFDb"},
		{"interior_u2028_u2029", c1, "a\u2028\u2029b"},
	}
	for i, tc := range validCases {
		a := f.admit(t, 100, true)
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
			GatewaySeq: 1, Hash: sum(fmt.Sprintf("v-%d", i)), Usage: 1, Running: 1,
			Basis: []byte("terms"), Counts: tc.c.Clone(), Endpoint: tc.ep,
		}); err != nil {
			t.Fatalf("valid case %s rejected: %v", tc.name, err)
		}
		gc, ge := holdPair(f.lease, a)
		checkPair(t, "valid "+tc.name, gc, ge, &tc.c, tc.ep)
	}
	// A changed endpoint and a lower count are refused, while usage need not
	// equal the counts' sum.
	a := f.admit(t, 100, true)
	d1, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("m1"), Usage: 100, Running: 10, Basis: []byte("terms"),
		Counts: c1.Clone(), Endpoint: "ep-1",
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("m2"), Usage: 100, Running: 10, Echoed: d1,
		Counts: c2.Clone(), Endpoint: "ep-2",
	}); !errors.Is(err, ErrEndpointMismatch) {
		t.Fatalf("a heartbeat with another endpoint: got %v, want ErrEndpointMismatch", err)
	}
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("m2"), Usage: 100, Running: 10, Echoed: d1,
		Counts: c2.Clone(), Endpoint: "ep-1",
	}); !errors.Is(err, ErrUsageRegression) {
		t.Fatalf("a heartbeat with a lower count: got %v, want ErrUsageRegression", err)
	}
	cUp := record.Counts{InputTokens: 10, OutputTokens: 99, ReasoningTokens: 7}
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("m2"), Usage: 100, Running: 10, Echoed: d1,
		Counts: cUp.Clone(), Endpoint: "ep-1",
	}); err != nil {
		t.Fatalf("a heartbeat whose usage is not the counts' sum: %v", err)
	}
}

// A heartbeat's counts and endpoint replace the last one's, and one without
// them clears them: on the hold, in its record, its reap, a hand-off and the
// reap's Outcome. A refused heartbeat changes nothing, and a settle's or a
// refund's Outcome has none.
func TestAHeartbeatReplacesOrClearsTheCounts(t *testing.T) {
	ctx := context.Background()
	c1 := record.Counts{InputTokens: 1, OutputTokens: 2}
	c2 := record.Counts{InputTokens: 3, OutputTokens: 4, ReasoningTokens: 5}
	cZero := record.Counts{}

	type transition struct {
		name     string
		hb1C     *record.Counts
		hb1E     string
		hb2C     *record.Counts
		hb2E     string
		wantC    *record.Counts
		wantE    string
		wantKeys bool
	}
	for _, tr := range []transition{
		{"r1_to_r2", nil, "", &c2, "ep-2", &c2, "ep-2", true},
		{"r2_to_r2", &c1, "ep-1", &c2, "ep-1", &c2, "ep-1", true},
		{"r1_to_zero", nil, "", &cZero, "ep-0", &cZero, "ep-0", true},
		{"zero_to_zero", &cZero, "ep-0", &cZero, "ep-0", &cZero, "ep-0", true},
		{"r2_to_r1_clear", &c1, "ep-1", nil, "", nil, "", false},
	} {
		t.Run(tr.name, func(t *testing.T) {
			// Reap path (hold, log record, dueReap, Outcome).
			f, sp, rec := adoptFixture(t, func(c *Config) { c.RecordFullHeartbeat = true })
			sp.expiry = start.Add(2 * time.Hour)
			a := f.admit(t, 100, true)
			d1, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
				GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20, Basis: []byte("terms"),
				Counts: tr.hb1C.Clone(), Endpoint: tr.hb1E,
			})
			if err != nil {
				t.Fatal(err)
			}
			d2, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
				GatewaySeq: 2, Hash: sum("h2"), Usage: 20, Running: 30, Echoed: d1,
				Counts: tr.hb2C.Clone(), Endpoint: tr.hb2E,
			})
			if err != nil {
				t.Fatal(err)
			}
			gc, ge := holdPair(f.lease, a)
			checkPair(t, "hold", gc, ge, tr.wantC, tr.wantE)

			f.log.mu.Lock()
			rawHB2 := slices.Clone(f.log.stored["lease-1"][1])
			f.log.mu.Unlock()
			hb2Rec, err := record.Decode(rawHB2)
			if err != nil {
				t.Fatal(err)
			}
			checkPair(t, "hb2 record", hb2Rec.Snapshot.Counts, hb2Rec.Snapshot.Endpoint, tr.wantC, tr.wantE)
			if bytes.Contains(rawHB2, []byte(`"counts"`)) != tr.wantKeys ||
				bytes.Contains(rawHB2, []byte(`"endpoint"`)) != tr.wantKeys {
				t.Fatalf("hb2 raw key presence mismatch (want %v): %s", tr.wantKeys, rawHB2)
			}

			f.clock.advance(d2.Add(time.Minute).Sub(start))
			renewAndReap(t, f)
			_, fulls := rec.published()
			if len(fulls) != 1 {
				t.Fatalf("got %d full records, want 1", len(fulls))
			}
			var full dueReap
			if err := json.Unmarshal(fulls[0], &full); err != nil {
				t.Fatal(err)
			}
			checkPair(t, "dueReap", full.Counts, full.Endpoint, tr.wantC, tr.wantE)
			if bytes.Contains(fulls[0], []byte(`"counts"`)) != tr.wantKeys ||
				bytes.Contains(fulls[0], []byte(`"endpoint"`)) != tr.wantKeys {
				t.Fatalf("dueReap raw key presence mismatch (want %v): %s", tr.wantKeys, fulls[0])
			}
			var wantSnap *record.ReapSnapshot
			if tr.wantC != nil {
				wantSnap = &record.ReapSnapshot{Counts: *tr.wantC, Endpoint: tr.wantE, Charge: 30}
			}
			out, err := f.lease.Settle(ctx, a, 99, sum("late"))
			assertReapOutcome(t, "settle after reap", out, err, 30, false, ptrInt64(hb2Rec.Seq), wantSnap)

			// Hand-off path.
			g := newFixture(t, 1000, nil, func(c *Config) { c.RecordFullHeartbeat = true })
			b := g.admit(t, 100, true)
			gd1, err := g.lease.Heartbeat(ctx, b, HeartbeatOf{
				GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20, Basis: []byte("terms"),
				Counts: tr.hb1C.Clone(), Endpoint: tr.hb1E,
			})
			if err != nil {
				t.Fatal(err)
			}
			if _, err := g.lease.Heartbeat(ctx, b, HeartbeatOf{
				GatewaySeq: 2, Hash: sum("h2"), Usage: 20, Running: 30, Echoed: gd1,
				Counts: tr.hb2C.Clone(), Endpoint: tr.hb2E,
			}); err != nil {
				t.Fatal(err)
			}
			if _, err := g.lease.handoff(ctx); err != nil {
				t.Fatal(err)
			}
			chunks, _ := handoffRecords(t, g)
			if len(chunks) != 1 || len(chunks[0].Holds) != 1 {
				t.Fatalf("unexpected chunks: %+v", chunks)
			}
			hs := chunks[0].Holds[0].Snapshot
			checkPair(t, "handoff snapshot", hs.Counts, hs.Endpoint, tr.wantC, tr.wantE)
			rawChunk, err := record.Encode(chunks[0])
			if err != nil {
				t.Fatal(err)
			}
			if bytes.Contains(rawChunk, []byte(`"counts"`)) != tr.wantKeys ||
				bytes.Contains(rawChunk, []byte(`"endpoint"`)) != tr.wantKeys {
				t.Fatalf("handoff raw key presence mismatch (want %v): %s", tr.wantKeys, rawChunk)
			}
		})
	}

	// A heartbeat refused before its record is handed over changes nothing,
	// whether the one before it had counts or not.
	for _, startFull := range []bool{true, false} {
		t.Run(fmt.Sprintf("failures_startFull=%v", startFull), func(t *testing.T) {
			f := newFixture(t, 1000, nil, func(c *Config) { c.RecordFullHeartbeat = true })
			a := f.admit(t, 100, true)
			var initC *record.Counts
			var initE string
			if startFull {
				initC, initE = &c1, "ep-1"
			}
			d0, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
				GatewaySeq: 1, Hash: sum("h1"), Usage: 5, Running: 10, Basis: []byte("terms"),
				Counts: initC.Clone(), Endpoint: initE,
			})
			if err != nil {
				t.Fatal(err)
			}
			d1, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
				GatewaySeq: 2, Hash: sum("h2"), Usage: 10, Running: 20, Echoed: d0,
				Counts: initC.Clone(), Endpoint: initE,
			})
			if err != nil {
				t.Fatal(err)
			}
			var altC *record.Counts
			var altE string
			if !startFull {
				altC, altE = &c2, "ep-2"
			}
			assertIntact := func(label string, gotErr, wantErr error) {
				t.Helper()
				if !errors.Is(gotErr, wantErr) {
					t.Fatalf("%s: got %v, want %v", label, gotErr, wantErr)
				}
				gc, ge := holdPair(f.lease, a)
				checkPair(t, label, gc, ge, initC, initE)
				f.lease.mu.Lock()
				seq := f.lease.holds[a].gatewaySeq
				f.lease.mu.Unlock()
				if seq != 2 {
					t.Fatalf("%s: gatewaySeq became %d, want 2", label, seq)
				}
			}

			_, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("old"), Usage: 10, Running: 20, Counts: altC.Clone(), Endpoint: altE})
			assertIntact("stale_lower_seq", err, ErrStale)
			_, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("diff"), Usage: 10, Running: 20, Counts: altC.Clone(), Endpoint: altE})
			assertIntact("stale_diff_hash", err, ErrStale)
			_, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 10, Running: 20, Echoed: d1, Counts: &c2})
			assertIntact("prelock_unpaired", err, ErrRejected)
			_, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 10, Running: 20, Echoed: d1, Basis: make([]byte, maxRecord)})
			assertIntact("prelock_huge_basis", err, ErrRejected)
			_, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 9, Running: 20, Echoed: d1, Counts: altC.Clone(), Endpoint: altE})
			assertIntact("regressed_usage", err, ErrRejected)
			_, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 10, Running: -1, Echoed: d1, Counts: altC.Clone(), Endpoint: altE})
			assertIntact("neg_running", err, ErrRejected)
			_, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 10, Running: 101, Echoed: d1, Counts: altC.Clone(), Endpoint: altE})
			assertIntact("over_bound", err, ErrRejected)
			_, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 10, Running: 20, Counts: altC.Clone(), Endpoint: altE})
			assertIntact("missing_echo", err, ErrRejected)
			_, err = f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 10, Running: 20, Echoed: d1, EchoGranted: true, Counts: altC.Clone(), Endpoint: altE})
			assertIntact("echo_and_echo_granted", err, ErrRejected)

			validNext := HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 11, Running: 21, Echoed: d1, Counts: altC.Clone(), Endpoint: altE}

			f.lease.mu.Lock()
			f.lease.unadopted = true
			f.lease.mu.Unlock()
			_, err = f.lease.Heartbeat(ctx, a, validNext)
			assertIntact("unadopted", err, ErrRetry)
			f.lease.mu.Lock()
			f.lease.unadopted = false
			f.lease.failed = true
			f.lease.mu.Unlock()
			_, err = f.lease.Heartbeat(ctx, a, validNext)
			assertIntact("failed_pub", err, ErrRetry)
			f.lease.mu.Lock()
			f.lease.failed = false
			f.lease.handedOff = true
			f.lease.mu.Unlock()
			_, err = f.lease.Heartbeat(ctx, a, validNext)
			assertIntact("handed_off_in_handOver", err, ErrRetry)
			f.lease.mu.Lock()
			f.lease.handedOff = false
			f.lease.mu.Unlock()

			// Cutoff crosses between line 316 and handOver's recheck.
			f.clock.advance(57 * time.Second) // expiry is +60s, skew 2s, cutoff +58s
			f.clock.stepping(2 * time.Second) // first read +57s (within), second +59s (past)
			beforeSeq := f.lease.Books().NextSeq
			_, err = f.lease.Heartbeat(ctx, a, validNext)
			f.clock.stepping(0)
			assertIntact("cutoff_in_handOver", err, ErrRetry)
			if got := f.lease.Books().NextSeq; got != beforeSeq {
				t.Fatalf("cutoff_in_handOver consumed seq: %d -> %d", beforeSeq, got)
			}

			// Past cutoff before handOver (clock is now +61s).
			_, err = f.lease.Heartbeat(ctx, a, validNext)
			assertIntact("past_cutoff", err, ErrRetry)
		})
	}

	// A first heartbeat whose basis fits but whose record does not is refused at
	// the hand-over, and leaves the hold with no heartbeat and no counts.
	f := newFixture(t, 1000, nil, func(c *Config) { c.RecordFullHeartbeat = true })
	a := f.admit(t, 100, true)
	justUnderBase64 := (maxHeartbeat / 4) * 3
	beforeSeq := f.lease.Books().NextSeq
	_, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("big"), Usage: 1, Running: 1,
		Basis: bytes.Repeat([]byte{'b'}, justUnderBase64), Counts: c1.Clone(), Endpoint: "ep-1",
	})
	if !errors.Is(err, ErrRejected) {
		t.Fatalf("oversized encoded HB1: got %v, want ErrRejected", err)
	}
	f.lease.mu.Lock()
	h := f.lease.holds[a]
	hbFlag, hc, he, nextSeq := h.heartbeat, h.counts, h.endpoint, f.lease.nextSeq
	f.lease.mu.Unlock()
	if hbFlag || hc != nil || he != "" || nextSeq != beforeSeq {
		t.Fatalf("oversized HB1 mutated state: heartbeat=%v counts=%+v ep=%q nextSeq=%d (want %d)", hbFlag, hc, he, nextSeq, beforeSeq)
	}

	// Non-reap Settle and Refund on a full-heartbeated stream leave decision.snap nil.
	sAuth := f.admit(t, 100, true)
	if _, err := f.lease.Heartbeat(ctx, sAuth, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("sh1"), Usage: 1, Running: 1, Basis: []byte("t"),
		Counts: c1.Clone(), Endpoint: "ep-s",
	}); err != nil {
		t.Fatal(err)
	}
	if out, err := f.lease.Settle(ctx, sAuth, 1, sum("sd")); err != nil || out.SnapshotSeq != nil || out.Snapshot != nil {
		t.Fatalf("settle on full stream: %+v %v", out, err)
	}
	if out, err := f.lease.Settle(ctx, sAuth, 2, sum("sd2")); err != nil || out.SnapshotSeq != nil || out.Snapshot != nil {
		t.Fatalf("settle replay on full stream: %+v %v", out, err)
	}
	rAuth := f.admit(t, 100, true)
	if _, err := f.lease.Heartbeat(ctx, rAuth, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("rh1"), Usage: 1, Running: 1, Basis: []byte("t"),
		Counts: c1.Clone(), Endpoint: "ep-r",
	}); err != nil {
		t.Fatal(err)
	}
	if out, err := f.lease.Refund(ctx, rAuth); err != nil || out.SnapshotSeq != nil || out.Snapshot != nil {
		t.Fatalf("refund on full stream: %+v %v", out, err)
	}
	f.lease.mu.Lock()
	sd, rd := f.lease.decided[sAuth], f.lease.decided[rAuth]
	f.lease.mu.Unlock()
	if sd.snapSeq != 0 || sd.snap != nil || rd.snapSeq != 0 || rd.snap != nil {
		t.Fatalf("non-reap decision retained snapshot: settle=%+v refund=%+v", sd, rd)
	}
}

// Once a heartbeat's record is handed over, the hold keeps its counts and
// endpoint, or their absence, though its answer fails. A replay publishes
// nothing more, and a reap charges at that heartbeat. The waits run out on
// synctest's clock.
func TestAHeartbeatWithNoAnswerKeepsItsCounts(t *testing.T) {
	ctx := context.Background()
	c1 := record.Counts{InputTokens: 1, OutputTokens: 1}
	c2 := record.Counts{InputTokens: 2, OutputTokens: 3}

	bubble := func(name string, f func(*testing.T)) {
		t.Run(name, func(t *testing.T) { bubble.Test(t, f) })
	}

	bubble("no acknowledgement", func(t *testing.T) {
		for _, clear := range []bool{false, true} {
			f := newFixture(t, 1000, nil, func(c *Config) { c.RecordFullHeartbeat = true })
			a := f.admit(t, 100, true)
			d1, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
				GatewaySeq: 1, Hash: sum("h1"), Usage: 1, Running: 1, Basis: []byte("terms"),
				Counts: c1.Clone(), Endpoint: "ep-1",
			})
			if err != nil {
				t.Fatal(err)
			}
			hb2 := HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 2, Running: 2, Echoed: d1}
			var wantC *record.Counts
			var wantE string
			if !clear {
				hb2.Counts, hb2.Endpoint = c2.Clone(), "ep-1"
				wantC, wantE = &c2, "ep-1"
			}
			f.log.hold()
			if _, err := f.lease.Heartbeat(ctx, a, hb2); !errors.Is(err, ErrRetry) {
				t.Fatalf("clear=%v first HB2: got %v, want ErrRetry", clear, err)
			}
			gc, ge := holdPair(f.lease, a)
			checkPair(t, fmt.Sprintf("clear=%v after first", clear), gc, ge, wantC, wantE)
			if _, err := f.lease.Heartbeat(ctx, a, hb2); !errors.Is(err, ErrRetry) {
				t.Fatalf("clear=%v replay HB2: got %v, want ErrRetry", clear, err)
			}
			if n := len(f.log.records(t, "lease-1")); n != 2 {
				t.Fatalf("clear=%v published %d records, want 2", clear, n)
			}
			gc, ge = holdPair(f.lease, a)
			checkPair(t, fmt.Sprintf("clear=%v after replay", clear), gc, ge, wantC, wantE)
			f.log.letGo()
		}
	})

	bubble("acknowledged later", func(t *testing.T) {
		f, sp, rec := adoptFixture(t, func(c *Config) { c.RecordFullHeartbeat = true })
		sp.expiry = start.Add(2 * time.Hour)
		a := f.admit(t, 100, true)
		d1, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
			GatewaySeq: 1, Hash: sum("h1"), Usage: 1, Running: 10, Basis: []byte("terms"),
			Counts: c1.Clone(), Endpoint: "ep-1",
		})
		if err != nil {
			t.Fatal(err)
		}
		f.clock.advance(5 * time.Second)
		wantD2 := start.Add(35 * time.Second)
		hb2 := HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 2, Running: 25, Echoed: d1, Counts: c2.Clone(), Endpoint: "ep-1"}
		f.log.hold()
		if _, err := f.lease.Heartbeat(ctx, a, hb2); !errors.Is(err, ErrRetry) {
			t.Fatalf("first HB2 timeout: got %v, want ErrRetry", err)
		}
		gc, ge := holdPair(f.lease, a)
		checkPair(t, "hold before ack", gc, ge, &c2, "ep-1")
		f.lease.mu.Lock()
		s := f.lease.holds[a].sent
		f.lease.mu.Unlock()

		f.clock.advance(10 * time.Second) // +15s: before d1 (+30s) and cutoff (+58s)
		f.log.letGo()
		<-s.done

		for _, rp := range []HeartbeatOf{hb2, {GatewaySeq: 2, Hash: sum("h2"), Usage: 2, Running: 25, Echoed: d1}} {
			gotD, err := f.lease.Heartbeat(ctx, a, rp)
			if err != nil || !gotD.Equal(wantD2) {
				t.Fatalf("replay: got (%v, %v), want (%v, nil)", gotD, err, wantD2)
			}
		}
		if n := len(f.log.records(t, "lease-1")); n != 2 {
			t.Fatalf("replay published again: %d records, want 2", n)
		}
		gc, ge = holdPair(f.lease, a)
		checkPair(t, "hold after replay", gc, ge, &c2, "ep-1")

		// The reap charges at the second heartbeat.
		f.clock.advance(5 * time.Minute)
		renewAndReap(t, f)
		_, fulls := rec.published()
		if len(fulls) != 1 {
			t.Fatalf("full records: %d, want 1", len(fulls))
		}
		var full dueReap
		if err := json.Unmarshal(fulls[0], &full); err != nil {
			t.Fatal(err)
		}
		checkPair(t, "dueReap", full.Counts, full.Endpoint, &c2, "ep-1")
		out, err := f.lease.Settle(ctx, a, 99, sum("late"))
		assertReapOutcome(t, "outcome", out, err, 25, false, ptrInt64(2),
			&record.ReapSnapshot{Counts: c2, Endpoint: "ep-1", Charge: 25})
	})
}

// TestAFirstHeartbeatAnswersOnlyOnceAcknowledged checks that a stream's first
// heartbeat is refused while its record awaits acknowledgement, and returns its
// granted deadline once acknowledged before the cutoff.
func TestAFirstHeartbeatAnswersOnlyOnceAcknowledged(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFixture(t, 1000, nil)
		a := f.admit(t, 100, true)
		hb1 := HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 1, Running: 1, Basis: []byte("terms")}
		wantDeadline := start.Add(30 * time.Second)

		f.log.hold()
		letGo := sync.OnceFunc(f.log.letGo)
		defer letGo()

		if d, err := f.lease.Heartbeat(ctx, a, hb1); !errors.Is(err, ErrRetry) {
			t.Fatalf("unacknowledged first heartbeat answered (%v, %v), want ErrRetry", d, err)
		}
		if d, err := f.lease.Heartbeat(ctx, a, hb1); !errors.Is(err, ErrRetry) {
			t.Fatalf("unacknowledged first heartbeat replay answered (%v, %v), want ErrRetry", d, err)
		}
		if n := len(f.log.records(t, "lease-1")); n != 1 {
			t.Fatalf("published %d records for first heartbeat and replay, want 1", n)
		}
		f.lease.mu.Lock()
		s := f.lease.holds[a].sent
		f.lease.mu.Unlock()

		letGo()
		<-s.done
		synctest.Wait()

		if d, err := f.lease.Heartbeat(ctx, a, hb1); err != nil || !d.Equal(wantDeadline) {
			t.Fatalf("acknowledged first heartbeat replay answered (%v, %v), want (%v, nil)", d, err, wantDeadline)
		}
	})
}

// The lease shares neither the counts a caller gave it nor those an Outcome
// returns.
func TestHeartbeatSnapshotCloning(t *testing.T) {
	ctx := context.Background()
	f, sp, _ := adoptFixture(t, func(c *Config) { c.RecordFullHeartbeat = true })
	sp.expiry = start.Add(2 * time.Hour)
	a := f.admit(t, 100, true)

	in := &record.Counts{InputTokens: 11, OutputTokens: 22}
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("h1"), Usage: 33, Running: 44, Basis: []byte("terms"),
		Counts: in, Endpoint: "ep-1",
	}); err != nil {
		t.Fatal(err)
	}
	in.InputTokens = 999
	f.lease.mu.Lock()
	hPtr := f.lease.holds[a].counts
	hVal := *hPtr
	f.lease.mu.Unlock()
	if hPtr == in || hVal.InputTokens != 11 {
		t.Fatalf("Heartbeat aliased caller Counts: same=%v val=%+v", hPtr == in, hVal)
	}

	f.clock.advance(5 * time.Minute)
	renewAndReap(t, f)

	out1, err := f.lease.Settle(ctx, a, 1, sum("l1"))
	if err != nil || out1.SnapshotSeq == nil || out1.Snapshot == nil {
		t.Fatalf("out1: %+v %v", out1, err)
	}
	*out1.SnapshotSeq = 777
	out1.Snapshot.Counts.InputTokens = 666
	out1.Snapshot.Endpoint = "mutated"
	out1.Snapshot.Charge = 555

	out2, err := f.lease.Refund(ctx, a)
	assertReapOutcome(t, "out2 after mutating out1", out2, err, 44, false, ptrInt64(1),
		&record.ReapSnapshot{Counts: record.Counts{InputTokens: 11, OutputTokens: 22}, Endpoint: "ep-1", Charge: 44})
	f.lease.mu.Lock()
	dSnap := f.lease.decided[a].snap
	f.lease.mu.Unlock()
	if out1.SnapshotSeq == out2.SnapshotSeq || out1.Snapshot == out2.Snapshot || out2.Snapshot == dSnap {
		t.Fatal("terminal() returned aliased SnapshotSeq or Snapshot pointers")
	}

	var wg sync.WaitGroup
	for range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			o, err := f.lease.Refund(ctx, a)
			if err != nil || o.SnapshotSeq == nil || *o.SnapshotSeq != 1 || o.Snapshot == nil || o.Snapshot.Counts.InputTokens != 11 {
				t.Errorf("concurrent refund: %+v %v", o, err)
				return
			}
			*o.SnapshotSeq = -1
			o.Snapshot.Counts.InputTokens = -1
		}()
	}
	wg.Wait()
}
