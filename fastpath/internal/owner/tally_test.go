package owner

import (
	"context"
	"errors"
	"fmt"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// tallyFixture is newFixture with an answer wait no test reaches, so a
// held acknowledgement is answered whatever the wall clock does, and the
// tally timing by the fixture's clock, read without moving it.
func tallyFixture(t *testing.T) *fixture {
	t.Helper()
	f := newFixture(t, 1000, nil, func(c *Config) { c.AnswerWait = time.Minute })
	f.owner.tally.now = func() time.Time {
		f.clock.mu.Lock()
		defer f.clock.mu.Unlock()
		return f.clock.now
	}
	return f
}

// TestTheTallySaysWhereATerminalWaited: a settle and a refund whose records
// both await their acknowledgement a second and a half count two slow
// acknowledgements, two slow terminals and two records awaited at once;
// taking the tally starts the next.
func TestTheTallySaysWhereATerminalWaited(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := tallyFixture(t)
		ctx := context.Background()
		settled, refunded := f.admit(t, 400, false), f.admit(t, 300, false)
		_ = f.owner.TakeTally()
		f.log.hold()
		done := make(chan error, 2)
		go func() {
			_, err := f.lease.Settle(ctx, settled, 250, sum("d1"))
			done <- err
		}()
		synctest.Wait()
		if len(f.log.records(t, "lease-1")) != 1 {
			t.Fatal("the settle's record did not happen")
		}
		go func() {
			_, err := f.lease.Refund(ctx, refunded)
			done <- err
		}()
		synctest.Wait()
		if len(f.log.records(t, "lease-1")) != 2 {
			t.Fatal("the refund's record did not happen")
		}
		f.clock.advance(1500 * time.Millisecond)
		f.log.letGo()
		synctest.Wait()
		for range 2 {
			select {
			case err := <-done:
				if err != nil {
					t.Fatal(err)
				}
			default:
				t.Fatal("a terminal did not return after acknowledgement")
			}
		}
		got := f.owner.TakeTally()
		want := Tally{Acks: 2, AcksSlow: 2, AckTotal: 3 * time.Second, AckMax: 1500 * time.Millisecond, DepthMax: 2,
			Terminals: 2, TerminalsSlow: 2, TerminalMax: 1500 * time.Millisecond, SettleSeq0: 1}
		if got != want {
			t.Fatalf("the tally: %+v, want %+v", got, want)
		}
		if next := f.owner.TakeTally(); next != (Tally{}) {
			t.Fatalf("the next tally: %+v", next)
		}
	})
}

// TestTheTallySaysWhereAHeartbeatWaited: a heartbeat whose record awaits its
// acknowledgement past a second is a slow heartbeat, and the next, answered
// at once, is not.
func TestTheTallySaysWhereAHeartbeatWaited(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := tallyFixture(t)
		ctx := context.Background()
		a := f.admit(t, 500, true)
		_ = f.owner.TakeTally()
		f.log.hold()
		type answer struct {
			deadline time.Time
			err      error
		}
		first := make(chan answer, 1)
		go func() {
			d, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
				Basis: []byte("terms")})
			first <- answer{d, err}
		}()
		synctest.Wait()
		if len(f.log.records(t, "lease-1")) != 1 {
			t.Fatal("the heartbeat's record did not happen")
		}
		f.clock.advance(1200 * time.Millisecond)
		f.log.letGo()
		synctest.Wait()
		var got answer
		select {
		case got = <-first:
		default:
			t.Fatal("the heartbeat did not return after acknowledgement")
		}
		if got.err != nil {
			t.Fatal(got.err)
		}
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 11, Running: 21,
			Echoed: got.deadline}); err != nil {
			t.Fatal(err)
		}
		tl := f.owner.TakeTally()
		if tl.Heartbeats != 2 || tl.HeartbeatsSlow != 1 || tl.HeartbeatMax != 1200*time.Millisecond || tl.Terminals != 0 {
			t.Fatalf("the tally: %+v", tl)
		}
	})
}

// TestAFailedPublishIsCountedOnce: a publish refused past the lease's
// cutoff is one failure, however often the flusher waits on it again
// before a renewal lets it republish, and the republish is acknowledged,
// its wait counted from the record's first hand-over.
func TestAFailedPublishIsCountedOnce(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := tallyFixture(t)
		ctx := context.Background()
		a := f.admit(t, 10, false)
		_ = f.owner.TakeTally()
		f.log.hold()
		refunded := make(chan struct{})
		go func() {
			defer close(refunded)
			_, _ = f.lease.Refund(ctx, a)
		}()
		synctest.Wait()
		if len(f.log.records(t, "lease-1")) != 1 {
			t.Fatal("the refund's record did not happen")
		}
		f.clock.advance(58 * time.Second) // past the cutoff: no republish until a renewal
		f.log.letGoFailing(errors.New("refused"))
		synctest.Wait()
		f.lease.mu.Lock()
		failed := f.lease.failed
		f.lease.mu.Unlock()
		if !failed {
			t.Fatal("the failure did not happen")
		}
		for range 3 {
			// The flusher waits on the failed publish again at each kick.
			f.lease.kick <- struct{}{}
			synctest.Wait()
		}
		f.lease.Renewed(start.Add(5 * time.Minute))
		time.Sleep(firstBackoff)
		synctest.Wait()
		f.lease.mu.Lock()
		inflight := len(f.lease.inflight)
		f.lease.mu.Unlock()
		if inflight != 0 {
			t.Fatal("the republish's acknowledgement did not happen")
		}
		select {
		case <-refunded:
		default:
			t.Fatal("the refund did not return after republish")
		}
		// The republished record waited from its first hand-over.
		if tl := f.owner.TakeTally(); tl.PublishFailures != 1 || tl.Acks != 1 || tl.AckMax != 58*time.Second {
			t.Fatalf("the tally: %+v", tl)
		}
	})
}

// TestEachRefusedPublishIsCounted: a record refused twice within the
// cutoff, republished after each, is two failures, then one
// acknowledgement.
func TestEachRefusedPublishIsCounted(t *testing.T) {
	f := tallyFixture(t)
	ctx := context.Background()
	a := f.admit(t, 10, false)
	_ = f.owner.TakeTally()
	f.log.fail("lease-1", 2)
	if _, err := f.lease.Refund(ctx, a); err != nil {
		t.Fatal(err)
	}
	if tl := f.owner.TakeTally(); tl.PublishFailures != 2 || tl.Acks != 1 {
		t.Fatalf("the tally: %+v", tl)
	}
}

// TestTallySettleSeqClasses verifies that each gateway heartbeat sequence
// boundary maps to the expected settle sequence class.
func TestTallySettleSeqClasses(t *testing.T) {
	cases := []struct {
		seq  int64
		want Tally
	}{
		{seq: -5, want: Tally{SettleSeq0: 1}},
		{seq: -1, want: Tally{SettleSeq0: 1}},
		{seq: 0, want: Tally{SettleSeq0: 1}},
		{seq: 1, want: Tally{SettleSeq1: 1}},
		{seq: 2, want: Tally{SettleSeq2To9: 1}},
		{seq: 9, want: Tally{SettleSeq2To9: 1}},
		{seq: 10, want: Tally{SettleSeq10Plus: 1}},
		{seq: 1_000_000, want: Tally{SettleSeq10Plus: 1}},
	}
	for _, tc := range cases {
		var tl tally
		tl.settleSeq(tc.seq)
		if tl.t != tc.want {
			t.Fatalf("settleSeq(%d) = %+v, want %+v", tc.seq, tl.t, tc.want)
		}
	}
}

// TestOwnerSettleSeqCounts verifies that the owner counts every winning
// settle (direct and adopted from the drain log) by its hold's last gateway
// heartbeat sequence, counts no losing settle or other terminal, and resets
// the counters in TakeTally.
func TestOwnerSettleSeqCounts(t *testing.T) {
	f, sp, _ := adoptFixture(t)
	ctx := context.Background()
	beatTo := func(auth string, n int64) {
		t.Helper()
		var echoed time.Time
		for seq := int64(1); seq <= n; seq++ {
			hb := HeartbeatOf{
				GatewaySeq: seq,
				Hash:       sum(fmt.Sprintf("%s-%d", auth, seq)),
				Usage:      seq * 10,
				Running:    seq,
				Echoed:     echoed,
			}
			if seq == 1 {
				hb.Basis = []byte("terms")
			}
			d, err := f.lease.Heartbeat(ctx, auth, hb)
			if err != nil {
				t.Fatalf("heartbeat %s seq %d: %v", auth, seq, err)
			}
			echoed = d
		}
	}

	_ = f.owner.TakeTally()

	// Direct settles covering every sequence class.
	s0 := f.admit(t, 20, true)
	nonStream := f.admit(t, 20, false)
	s1 := f.admit(t, 20, true)
	s2 := f.admit(t, 20, true)
	s9 := f.admit(t, 20, true)
	s10 := f.admit(t, 20, true)
	s12 := f.admit(t, 20, true)
	beatTo(s1, 1)
	beatTo(s2, 2)
	beatTo(s9, 9)
	beatTo(s10, 10)
	beatTo(s12, 12)
	for i, auth := range []string{s0, nonStream, s1, s2, s9, s10, s12} {
		out, err := f.lease.Settle(ctx, auth, 5, sum(fmt.Sprintf("direct-%d", i)))
		if err != nil || out.Kind != record.Settle {
			t.Fatalf("settle %s: %+v %v", auth, out, err)
		}
	}

	// Adopted drain-log settles at seq 0 and seq 3.
	adopted0 := f.admit(t, 20, true)
	adopted3 := f.admit(t, 20, true)
	beatTo(adopted3, 3)
	sp.appendRow("lease-1", store.DrainRow{
		AuthorizationID: adopted0, RecordID: "d-adopt-0", Kind: "settle",
		Charge: 5, Estimate: 20, Digest: sum("adopt-0"),
	}, start.Add(time.Second))
	sp.appendRow("lease-1", store.DrainRow{
		AuthorizationID: adopted3, RecordID: "d-adopt-3", Kind: "settle",
		Charge: 5, Estimate: 20, Digest: sum("adopt-3"),
	}, start.Add(2*time.Second))

	// Losing settles and non-settles must not be counted.
	if out, err := f.lease.Settle(ctx, s10, 5, sum("dup-direct")); err != nil || out.Kind != record.Settle {
		t.Fatalf("duplicate settle: %+v %v", out, err)
	}
	sp.appendRow("lease-1", store.DrainRow{
		AuthorizationID: s1, RecordID: "d-dup-s1", Kind: "settle",
		Charge: 5, Estimate: 20, Digest: sum("dup-drain"),
	}, start.Add(3*time.Second))

	refundedDirect := f.admit(t, 20, true)
	beatTo(refundedDirect, 2)
	if out, err := f.lease.Refund(ctx, refundedDirect); err != nil || out.Kind != record.Refund {
		t.Fatalf("refund direct: %+v %v", out, err)
	}
	if out, err := f.lease.Settle(ctx, refundedDirect, 5, sum("lose-after-refund")); err != nil || out.Kind != record.Refund {
		t.Fatalf("settle after refund: %+v %v", out, err)
	}

	refundedDrain := f.admit(t, 20, true)
	beatTo(refundedDrain, 1)
	if out, err := f.lease.Refund(ctx, refundedDrain); err != nil || out.Kind != record.Refund {
		t.Fatalf("refund drain: %+v %v", out, err)
	}
	sp.appendRow("lease-1", store.DrainRow{
		AuthorizationID: refundedDrain, RecordID: "d-lose-refund", Kind: "settle",
		Charge: 5, Estimate: 20, Digest: sum("lose-drain"),
	}, start.Add(4*time.Second))

	// A hold that fails settle validation counts nothing.
	badSettle := f.admit(t, 20, true)
	if _, err := f.lease.Settle(ctx, badSettle, -1, sum("bad")); err == nil {
		t.Fatal("negative settle succeeded")
	}

	// Renew adopts the pending drain-log rows and moves expiry to start + 10m.
	renew(t, f)
	for _, adopted := range []string{adopted0, adopted3} {
		if out, ok := f.lease.Decided(ctx, adopted); !ok || out.Kind != record.Settle {
			t.Fatalf("adopted settle %s not acknowledged: %+v ok=%v", adopted, out, ok)
		}
	}

	// Reap a heartbeated stream hold; reaps must not be counted as settles.
	reaped := f.admit(t, 20, true)
	beatTo(reaped, 1)
	f.clock.advance(2 * time.Minute)
	if err := f.owner.Reap(ctx); err != nil {
		t.Fatalf("reap: %v", err)
	}
	if out, ok := f.lease.Decided(ctx, reaped); !ok || out.Kind != record.Reap {
		t.Fatalf("reaped hold outcome: %+v %v", out, ok)
	}

	// A settle past the cutoff fails and counts nothing.
	f.clock.advance(9 * time.Minute)
	if _, err := f.lease.Settle(ctx, badSettle, 5, sum("past-cutoff")); !errors.Is(err, ErrPastCutoff) {
		t.Fatalf("past-cutoff settle err = %v, want ErrPastCutoff", err)
	}

	got := f.owner.TakeTally()
	if got.SettleSeq0 != 3 || got.SettleSeq1 != 1 || got.SettleSeq2To9 != 3 || got.SettleSeq10Plus != 2 {
		t.Fatalf("settle seq counts = (%d, %d, %d, %d), want (3, 1, 3, 2)",
			got.SettleSeq0, got.SettleSeq1, got.SettleSeq2To9, got.SettleSeq10Plus)
	}

	next := f.owner.TakeTally()
	if next.SettleSeq0 != 0 || next.SettleSeq1 != 0 || next.SettleSeq2To9 != 0 || next.SettleSeq10Plus != 0 {
		t.Fatalf("next TakeTally did not reset settle seq counts: %+v", next)
	}
}

// TestOwnerSettleSeqCountedOnlyOnPublishAck verifies inside bubble.Test that
// a settle whose publication fails through the cutoff is never counted in the
// owner's settle sequence tally, while one that fails transiently and succeeds
// on republish is counted once.
func TestOwnerSettleSeqCountedOnlyOnPublishAck(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFixture(t, 1000, nil, func(c *Config) { c.AnswerWait = 200 * time.Millisecond })
		beatTo := func(auth string, n int64) {
			t.Helper()
			var echoed time.Time
			for seq := int64(1); seq <= n; seq++ {
				hb := HeartbeatOf{
					GatewaySeq: seq, Hash: sum(fmt.Sprintf("%s-%d", auth, seq)),
					Usage: seq * 10, Running: seq, Echoed: echoed,
				}
				if seq == 1 {
					hb.Basis = []byte("terms")
				}
				d, err := f.lease.Heartbeat(ctx, auth, hb)
				if err != nil {
					t.Fatalf("heartbeat %s seq %d: %v", auth, seq, err)
				}
				echoed = d
			}
		}

		// 1. Transient failure before cutoff, then republish succeeds: counted once.
		repub := f.admit(t, 20, true)
		beatTo(repub, 10)
		_ = f.owner.TakeTally()
		f.log.fail("lease-1", 1)
		out, err := f.lease.Settle(ctx, repub, 5, sum("repub-10"))
		if err != nil || out.Kind != record.Settle {
			t.Fatalf("republished settle: %+v %v", out, err)
		}
		if tl := f.owner.TakeTally(); tl.SettleSeq10Plus != 1 || tl.SettleSeq0 != 0 || tl.SettleSeq1 != 0 || tl.SettleSeq2To9 != 0 {
			t.Fatalf("republished settle tally = %+v, want SettleSeq10Plus=1", tl)
		}

		// 2. Publish held and failed through cutoff: not counted by owner.
		dropped := f.admit(t, 20, true)
		beatTo(dropped, 10)
		_ = f.owner.TakeTally()
		f.log.hold()
		done := make(chan error, 1)
		go func() {
			_, err := f.lease.Settle(ctx, dropped, 5, sum("dropped-10"))
			done <- err
		}()
		synctest.Wait()
		if tl := f.owner.TakeTally(); tl.SettleSeq10Plus != 0 {
			t.Fatalf("unacked settle already counted: %+v", tl)
		}
		f.clock.advance(time.Minute)
		f.log.letGoFailing(errors.New("publish failed"))
		if err := <-done; !errors.Is(err, ErrPastCutoff) {
			t.Fatalf("failed-through-cutoff settle err = %v, want ErrPastCutoff", err)
		}
		if tl := f.owner.TakeTally(); tl.SettleSeq0 != 0 || tl.SettleSeq1 != 0 || tl.SettleSeq2To9 != 0 || tl.SettleSeq10Plus != 0 {
			t.Fatalf("failed-through-cutoff settle was counted by owner: %+v", tl)
		}
	})
}
