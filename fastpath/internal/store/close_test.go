package store

import (
	"bytes"
	"context"
	"math"
	"slices"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/structpb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

func TestAnAuthorizationNamesItsLease(t *testing.T) {
	lease := NewLeaseID()
	a, err := NewAuthorizationID(lease)
	if err != nil || len(lease) != 22 || len(a) > 64 || !strings.HasPrefix(a, "gwa-") {
		t.Fatalf("lease %q, authorization %q, %v", lease, a, err)
	}
	if got, err := LeaseOfAuthorization(a); err != nil || got != lease {
		t.Fatalf("the lease of %q: %q %v", a, got, err)
	}
	for _, bad := range []string{"", "gwa-", "gwa-" + lease, "xyz-" + a[4:], a + "x", "gwa-" + strings.Repeat("!", 44)} {
		if _, err := LeaseOfAuthorization(bad); err == nil {
			t.Errorf("%q is read as an authorization", bad)
		}
	}
	if _, err := NewAuthorizationID("not-a-lease"); err == nil {
		t.Error("an authorization is minted under no lease")
	}
}

// snapped is an open hold of estimate whose latest snapshot, from owner
// record seq, has the running charge given.
func snapped(a string, estimate, charge, seq int64) HoldRow {
	h := hold(a, estimate)
	h.SnapshotSeq, h.RunningCharge = spanner.NullInt64{Int64: 1, Valid: true}, spanner.NullInt64{Int64: charge, Valid: true}
	h.SnapshotOwnerSeq = spanner.NullInt64{Int64: seq, Valid: true}
	return h
}

// drained grants a lease, drains it, and stores S with a commit carrying a
// refund winner for a0 (so version 1 has a pack) and a1's hold open at a
// snapshot of 3 of 10 from owner record 2; it returns the lease and the
// version the commit left.
func drained(t *testing.T, s *Store, credits ...int64) (LeaseRef, int64) {
	t.Helper()
	ctx := context.Background()
	ref := grantLease(t, s, 30, credits...)
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
		t.Fatalf("drain: %v %v", ok, err)
	}
	got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 2, Boundary: &Boundary{S: 2, T: time.Now().UTC()},
		PutHolds: []HoldRow{snapped("a1", 10, 3, 2)},
		Winners:  []Winner{{AuthorizationID: "a0", Kind: "refund", RecordID: "o1"}}})
	if got.Refused != "" {
		t.Fatalf("storing S: %+v", got)
	}
	return ref, got.NewVersion
}

// due is a tick past the deadline of every hold the tests store, plus the
// grace.
var due = time.Date(2026, 10, 9, 0, 0, 0, 0, time.UTC)

// reapOf is a reap of a at a charge, of a hold of 10 from owner record 2,
// as drained's a1 is at a charge of 3.
func reapOf(a string, charge int64) ReapRow {
	return ReapRow{AuthorizationID: a, RecordID: "reap-" + a, Charge: charge, Estimate: 10, SnapshotOwnerSeq: 2,
		Digest: []byte("d"), Money: []byte(`{"cost":0}`)}
}

// TestAReapNeedsItsOpenHold: a reap is of a stored open hold, at the hold's
// snapshot. An authorization whose winner is stored, its hold gone with it,
// or one the lease never held has none to reap; a reap at another charge,
// estimate or snapshot is not the hold's.
func TestAReapNeedsItsOpenHold(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref, version := drained(t, s, 100)
	a2 := hold("a2", 10)
	a2.Listed = true
	a4 := hold("a4", 10)
	got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: version, AppliedSeq: 2, Money: []MoneyOp{Book(4, 0)},
		Winners:  []Winner{{AuthorizationID: "a1", Kind: "settle", Charge: 4, RecordID: "o2"}},
		PutHolds: []HoldRow{a2, snapped("a3", 10, 15, 2), a4}})
	for _, a := range []string{"a1", "a9"} {
		if r, _, err := s.Reap(ctx, ref, got.NewVersion, due, reapOf(a, 3)); err != nil || r != RefusedNoHold {
			t.Fatalf("a reap of %s, which has no open hold: %q %v", a, r, err)
		}
	}
	noDigest := reapOf("a3", 10)
	noDigest.Digest = nil
	for name, r := range map[string]ReapRow{
		"another charge": reapOf("a3", 9),
		"another estimate": {AuthorizationID: "a3", RecordID: "x", Charge: 10, Estimate: 11, SnapshotOwnerSeq: 2,
			Digest: []byte("d"), Money: []byte("{}")},
		"another snapshot": {AuthorizationID: "a3", RecordID: "x", Charge: 10, Estimate: 10, SnapshotOwnerSeq: 1,
			Digest: []byte("d"), Money: []byte("{}")},
		"a charge on no snapshot": reapOf("a2", 1),
		"an unlisted hold with no snapshot": {AuthorizationID: "a4", RecordID: "reap-a4", Estimate: 10,
			Digest: []byte("d"), Money: []byte("{}")},
		"no digest of its full record": noDigest,
	} {
		if _, _, err := s.Reap(ctx, ref, got.NewVersion, due, r); err == nil {
			t.Fatalf("a reap at %s is taken", name)
		}
	}
	// A snapshot past the estimate is capped at it; a hold with none charges nothing.
	if r, _, err := s.Reap(ctx, ref, got.NewVersion, due, reapOf("a3", 10)); err != nil || r != "" {
		t.Fatalf("a reap at the estimate: %q %v", r, err)
	}
	if r, _, err := s.Reap(ctx, ref, got.NewVersion, due, ReapRow{AuthorizationID: "a2", RecordID: "reap-a2", Estimate: 10,
		Digest: []byte("d"), Money: []byte("{}")}); err != nil || r != "" {
		t.Fatalf("a reap of a hold with no snapshot: %q %v", r, err)
	}
}

// TestAReapWaitsForItsDeadlinePlusGrace: a reap is taken only at a tick past
// its hold's deadline plus the grace, so a settle the hold may still have
// cannot lose to it.
func TestAReapWaitsForItsDeadlinePlusGrace(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref, version := drained(t, s, 100)
	at := hold("a1", 10).Deadline.Add(testConfig().Grace)
	if r, _, err := s.Reap(ctx, ref, version, at.Add(-time.Microsecond), reapOf("a1", 3)); err != nil || r != RefusedNotDue {
		t.Fatalf("a reap before the deadline plus the grace: %q %v", r, err)
	}
	if r, _, err := s.Reap(ctx, ref, version, at, reapOf("a1", 3)); err != nil || r != "" {
		t.Fatalf("a reap at the deadline plus the grace: %q %v", r, err)
	}
}

// TestMaxLifeAndGraceAreBounded: a close adds MaxLife and Grace to the
// expiry, and a reap Grace to a deadline, so New bounds both as it does the
// other durations, and no sum of them overflows.
func TestMaxLifeAndGraceAreBounded(t *testing.T) {
	spikeStore(t)
	for name, change := range map[string]func(*Config){
		"MaxLife past a week": func(c *Config) { c.MaxLife = MaxSetting + time.Microsecond },
		"Grace past a week":   func(c *Config) { c.Grace = MaxSetting + time.Microsecond },
		"a sum that overflows": func(c *Config) {
			c.MaxLife, c.Grace = time.Duration(math.MaxInt64/2+1), time.Duration(math.MaxInt64/2+1)
		},
	} {
		cfg := testConfig()
		change(&cfg)
		if _, err := New(shared, cfg); err == nil {
			t.Errorf("%s is taken", name)
		}
	}
	cfg := testConfig()
	cfg.MaxLife, cfg.Grace = MaxSetting, MaxSetting
	if _, err := New(shared, cfg); err != nil {
		t.Fatalf("a week each is refused: %v", err)
	}
}

// TestTheTimingsKeepTheirRatios: the publish deadline is less than the
// grace less twice the skew (§4.5), so the grace is more than twice the
// skew, and an auditor's clock that runs the skew fast reaps no hold before
// its deadline.
func TestTheTimingsKeepTheirRatios(t *testing.T) {
	spikeStore(t)
	for name, change := range map[string]func(*Config){
		"a grace less than the skew": func(c *Config) { c.Skew, c.Grace, c.PublishDeadline = 2*time.Second, time.Second, time.Microsecond },
		"a deadline at the grace less twice the skew": func(c *Config) {
			c.Skew, c.Grace, c.PublishDeadline = 2*time.Second, time.Minute, time.Minute-4*time.Second
		},
	} {
		cfg := testConfig()
		change(&cfg)
		if _, err := New(shared, cfg); err == nil {
			t.Errorf("%s is taken", name)
		}
	}
	cfg := testConfig()
	cfg.Skew, cfg.Grace, cfg.PublishDeadline = 2*time.Second, time.Minute, time.Minute-4*time.Second-time.Microsecond
	if _, err := New(shared, cfg); err != nil {
		t.Fatalf("a deadline just under the grace less twice the skew is refused: %v", err)
	}
}

// TestNoCloseWithAnUndecidedDrainRow: a front door's terminal the member
// has read, but whose winner it has not committed, holds the close back,
// though no row is past the member's read; once its winner is stored the
// lease closes.
func TestNoCloseWithAnUndecidedDrainRow(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref, version := drained(t, s, 100)
	listed := int64(2)
	got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: version, AppliedSeq: 2, HoldsListedSeq: &listed,
		Winners: []Winner{{AuthorizationID: "a1", Kind: "refund", RecordID: "o2"}}})
	appendOK(t, s, terminal(ref, "a2", "r2", 4, 4))
	_, read, err := s.ReadDrainSince(ctx, ref, time.Time{})
	if err != nil {
		t.Fatal(err)
	}
	if c, err := s.CloseLease(ctx, ref, got.NewVersion, read, time.Now()); err != nil || c.Refused != RefusedUndecided {
		t.Fatalf("a close with a read row's winner not stored: %+v %v", c, err)
	}
	won := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: got.NewVersion, AppliedSeq: 2, Money: []MoneyOp{Book(4, 0)},
		Winners: []Winner{{AuthorizationID: "a2", Kind: "settle", Charge: 4, FromDrain: true, RecordID: "r2"}}})
	if c, err := s.CloseLease(ctx, ref, won.NewVersion, read, time.Now()); err != nil || c.Refused != "" || c.Released != 26 {
		t.Fatalf("the close once the row's winner is stored: %+v %v", c, err)
	}
}

// TestNoCommitAfterTheClose: the close advances the version, and a commit at
// the new version is refused and writes nothing, so nothing is booked on a
// lease whose remainder went back, or left pending in a pack of a lease
// whose row may be going.
func TestNoCommitAfterTheClose(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref, version := drained(t, s, 100)
	listed := int64(2)
	got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: version, AppliedSeq: 2, HoldsListedSeq: &listed,
		Winners: []Winner{{AuthorizationID: "a1", Kind: "refund", RecordID: "o2"}}})
	_, read, err := s.ReadDrainSince(ctx, ref, time.Time{})
	if err != nil {
		t.Fatal(err)
	}
	c, err := s.CloseLease(ctx, ref, got.NewVersion, read, time.Now())
	if err != nil || c.Refused != "" || c.Released != 30 {
		t.Fatalf("the close: %+v %v", c, err)
	}
	before := readLease(t, s, ref)
	packs, _, err := s.LoadWinners(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	late := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: c.NewVersion, AppliedSeq: 2, Money: []MoneyOp{Book(4, 10)}})
	after, _, err := s.LoadWinners(ctx, ref)
	if err != nil || late.Refused != RefusedClosed || readLease(t, s, ref) != before || len(after) != len(packs) {
		t.Fatalf("a commit after the close: %+v, %d packs then %d, %v", late, len(packs), len(after), err)
	}
	identityHolds(t, s, ref.Workspace)
}

// TestAReapIsGuardedAsEveryWriteIs answers AuditorCommit's mutants
// reap-without-the-version and a-reap-before-s-is-stored.
func TestAReapIsGuardedAsEveryWriteIs(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	open := grantLease(t, s, 30, 100)
	if r, _, err := s.Reap(ctx, open, 0, due, reapOf("a1", 3)); err != nil || r != RefusedNotDraining {
		t.Fatalf("a reap of an open lease: %q %v", r, err)
	}
	noS := grantLease(t, s, 30, 100)
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, noS); err != nil || !ok {
		t.Fatal(err)
	}
	if r, _, err := s.Reap(ctx, noS, 0, due, reapOf("a1", 3)); err != nil || r != RefusedNoBoundary {
		t.Fatalf("a reap before S is stored: %q %v", r, err)
	}
	ref, version := drained(t, s, 100)
	if r, _, err := s.Reap(ctx, ref, version-1, due, reapOf("a1", 3)); err != nil || r != RefusedVersion {
		t.Fatalf("a reap from a stale member: %q %v", r, err)
	}
	if _, _, err := s.Reap(ctx, ref, version, due, reapOf("a1", 11)); err == nil {
		t.Fatal("a reap above the hold's estimate is taken")
	}
	r, at, err := s.Reap(ctx, ref, version, due, reapOf("a1", 3))
	if err != nil || r != "" {
		t.Fatalf("the reap: %q %v", r, err)
	}
	rows, _, err := s.ReadHoldDrainRows(ctx, ref, "a1")
	if err != nil || len(rows) != 1 || rows[0].Kind != "reap" || rows[0].Charge != 3 || !rows[0].CommitTS.Equal(at) ||
		rows[0].SnapshotOwnerSeq.Int64 != 2 {
		t.Fatalf("the reap's row: %+v %v", rows, err)
	}
	if r, _, err := s.Reap(ctx, ref, version, due, reapOf("a1", 3)); err != nil || r != RefusedTerminal {
		t.Fatalf("a second reap: %q %v", r, err)
	}
	// A gap is stored only before S, and stops the lease's later writes.
	if ok, _, err := s.StopForGap(ctx, noS, 0, 9); err != nil || !ok {
		t.Fatalf("the gap: %v %v", ok, err)
	}
	if r, _, err := s.Reap(ctx, noS, 0, due, reapOf("a2", 1)); err != nil || r != RefusedGap {
		t.Fatalf("a reap of a stopped lease: %q %v", r, err)
	}
}

func TestAReapLosesToAFrontDoorsTerminal(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref, version := drained(t, s, 100)
	appendOK(t, s, terminal(ref, "a1", "r1", 4, 10))
	if r, _, err := s.Reap(ctx, ref, version, due, reapOf("a1", 3)); err != nil || r != RefusedTerminal {
		t.Fatalf("a reap after a settle: %q %v", r, err)
	}
}

// TestCloseRefusesWhatTheDesignRefuses answers the mutants
// close-without-reading-drain, close-before-the-boundary,
// a-partial-hand-off-counts and close-while-a-listed-hold-is-open.
func TestCloseRefusesWhatTheDesignRefuses(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	future := time.Now().Add(24 * time.Hour)
	ref, version := drained(t, s, 100)
	close := func(v int64, read, now time.Time) Refusal {
		t.Helper()
		got, err := s.CloseLease(ctx, ref, v, read, now)
		if err != nil {
			t.Fatal(err)
		}
		return got.Refused
	}
	if r := close(version, future, future); r != RefusedHoldsOpen {
		t.Fatalf("a close with a hold open: %q", r)
	}
	commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: version, AppliedSeq: 2, Money: []MoneyOp{Book(4, 0)},
		Winners: []Winner{{AuthorizationID: "a1", Kind: "settle", Charge: 4, RecordID: "o3"}}})
	version++
	if r := close(version-1, future, future); r != RefusedVersion {
		t.Fatalf("a close from a stale member: %q", r)
	}
	if r := close(version, future, time.Now()); r != RefusedTooSoon {
		t.Fatalf("a close before the holds can have ended: %q", r)
	}
	_, read, err := s.ReadDrainSince(ctx, ref, time.Time{})
	if err != nil {
		t.Fatal(err)
	}
	appendOK(t, s, terminal(ref, "a2", "r2", 1, 10))
	if r := close(version, read, future); r != RefusedRowsBeyond {
		t.Fatalf("a close with a row past its read: %q", r)
	}
	open := grantLease(t, s, 30, 100)
	if got, err := s.CloseLease(ctx, open, 0, future, future); err != nil || got.Refused != RefusedNotDraining {
		t.Fatalf("a close of an open lease: %+v %v", got, err)
	}
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, open); err != nil || !ok {
		t.Fatalf("drain: %v %v", ok, err)
	}
	if got, err := s.CloseLease(ctx, open, 0, future, future); err != nil || got.Refused != RefusedNoBoundary {
		t.Fatalf("a close before S is stored: %+v %v", got, err)
	}
}

// TestCloseReleasesWhatTheLeaseHolds answers the mutant close-keeps-the-remainder.
func TestCloseReleasesWhatTheLeaseHolds(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref, version := drained(t, s, 100)
	listed := int64(2)
	got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: version, AppliedSeq: 2, HoldsListedSeq: &listed,
		Money: []MoneyOp{Book(4, 0)}, Winners: []Winner{{AuthorizationID: "a1", Kind: "settle", Charge: 4, RecordID: "o3"}},
	})
	_, read, err := s.ReadDrainSince(ctx, ref, time.Time{})
	if err != nil {
		t.Fatal(err)
	}
	closed, err := s.CloseLease(ctx, ref, got.NewVersion, read, time.Now())
	if err != nil || closed.Refused != "" || closed.Released != 26 || closed.NewVersion != got.NewVersion+1 {
		t.Fatalf("the close: %+v %v", closed, err)
	}
	l := readLease(t, s, ref)
	if l.State != "closed" || l.CloseKind.StringVal != "auditor" || l.Allocation != 4 || l.Returned != 26 {
		t.Fatalf("the closed lease: %+v", l)
	}
	if r := reserved(readRows(t, ref.Workspace)); !slices.Equal(r, []int64{0}) {
		t.Fatalf("reserved after the close: %v", r)
	}
	identityHolds(t, s, ref.Workspace)
	if a, err := s.Append(ctx, terminal(ref, "a5", "r5", 1, 10)); err != nil || a.Refused != RefusedClosed {
		t.Fatalf("an append after the close: %+v %v", a, err)
	}
	if w, err := s.ShortfallWrite(ctx, owner, ref, 99); err != nil || w.Refused != RefusedClosed {
		t.Fatalf("a shortfall write after the close: %+v %v", w, err)
	}
}

// TestTheLeaseGoesOnceClosedWithNoWorkPending: the lease's row may go only
// once it is closed and no pack's work is pending, in either order, and its
// packs only with it, so a pack whose work is done stays while another's is
// pending.
func TestTheLeaseGoesOnceClosedWithNoWorkPending(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	retiring := func(ref LeaseRef) bool {
		t.Helper()
		var retire spanner.NullTime
		row, err := shared.Single().ReadRow(ctx, "tr_lease", ref.key(), []string{"retire_at"})
		if err == nil {
			err = row.Column(0, &retire)
		}
		if err != nil {
			t.Fatal(err)
		}
		return retire.Valid
	}
	mark := func(ref LeaseRef, v int64) {
		t.Helper()
		if ok, err := s.MarkPackDone(ctx, ref, v); err != nil || !ok {
			t.Fatalf("mark %d: %v %v", v, ok, err)
		}
	}
	listed := int64(2)
	for _, doneFirst := range []bool{true, false} {
		ref, version := drained(t, s, 100)
		got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: version, AppliedSeq: 2, HoldsListedSeq: &listed,
			Winners: []Winner{{AuthorizationID: "a1", Kind: "refund", RecordID: "o3"}}})
		if doneFirst {
			mark(ref, 1)
			mark(ref, 2)
			if retiring(ref) {
				t.Fatal("an open lease's row may go")
			}
		}
		_, read, _ := s.ReadDrainSince(ctx, ref, time.Time{})
		if c, err := s.CloseLease(ctx, ref, got.NewVersion, read, time.Now()); err != nil || c.Refused != "" {
			t.Fatalf("close: %+v %v", c, err)
		}
		if !doneFirst {
			mark(ref, 1)
			if retiring(ref) {
				t.Fatal("the row may go while a pack's work is pending")
			}
			mark(ref, 2)
		}
		if !retiring(ref) {
			t.Fatalf("done first %v: a closed lease with no work pending is kept", doneFirst)
		}
		if ok, err := s.MarkPackDone(ctx, ref, 1); err != nil || ok {
			t.Fatalf("a pack marked twice: %v %v", ok, err)
		}
	}
}

// indebted grants 20 from shards holding 10, 10 and 15, so the lease's
// donors are shards 0 and 1, then puts shard 2 at -15 with every row marked,
// drains the lease and stores S, with the holds listed.
func indebted(t *testing.T, s *Store) (LeaseRef, int64) {
	t.Helper()
	ctx := context.Background()
	ref := grantLease(t, s, 20, 10, 10, 15)
	setRow(t, ref.Workspace, 2, map[string]any{"total_usage": int64(30)})
	setRows(t, ref.Workspace, map[string]any{"in_debt": true})
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
		t.Fatalf("drain: %v %v", ok, err)
	}
	listed := int64(2)
	got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 2, Boundary: &Boundary{S: 2, T: time.Now().UTC()},
		HoldsListedSeq: &listed})
	if got.Refused != "" {
		t.Fatalf("storing S: %+v", got)
	}
	if h := headrooms(readRows(t, ref.Workspace)); !slices.Equal(h, []int64{0, 0, -15}) {
		t.Fatalf("headroom before: %v", h)
	}
	identityHolds(t, s, ref.Workspace)
	return ref, got.NewVersion
}

// TestCloseUsesTheSameDonorOrderAsReturn: a close returns the remainder as a
// commit's return does, from the last donor first (§4.2), so a workspace in
// debt is repaid the same way by either.
func TestCloseUsesTheSameDonorOrderAsReturn(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	closed, version := indebted(t, s)
	_, read, err := s.ReadDrainSince(ctx, closed, time.Time{})
	if err != nil {
		t.Fatal(err)
	}
	if c, err := s.CloseLease(ctx, closed, version, read, time.Now()); err != nil || c.Refused != "" || c.Released != 20 {
		t.Fatalf("the close: %+v %v", c, err)
	}
	returned, version := indebted(t, s)
	if got := commitOne(t, s, CommitRequest{Ref: returned, ReadVersion: version, AppliedSeq: 2,
		Money: []MoneyOp{Return(20)}}); got.Refused != "" {
		t.Fatalf("the return: %+v", got)
	}
	for _, ref := range []LeaseRef{closed, returned} {
		rows := readRows(t, ref.Workspace)
		if h := headrooms(rows); !slices.Equal(h, []int64{5, 0, 0}) || rows[0].marked {
			t.Fatalf("after %v: headroom %v, rows %+v", ref, h, rows)
		}
		identityHolds(t, s, ref.Workspace)
	}
}

func TestReapGuardsOffline(t *testing.T) {
	ctx := context.Background()
	fake, client := storetest.StartFakeSpanner(t)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	ref := LeaseRef{Workspace: "ws-reap", LeaseID: "lease-reap"}
	holdDeadline := time.Date(2026, 10, 8, 0, 0, 0, 0, time.UTC)

	type fakeHold struct {
		present  bool
		notFound bool
		estimate int64
		listed   bool
		running  spanner.NullInt64
		ownerSeq spanner.NullInt64
		snapSeq  spanner.NullInt64
		hasHash  bool
		hasUsage bool
		hasBasis bool
	}
	var cur fakeHold
	var insertedSeq string
	var sawHoldSQL string

	fake.SetHandlers(storetest.FakeHandlers{
		StreamingRead: func(req *sppb.ReadRequest, stream sppb.Spanner_StreamingReadServer) error {
			if req.GetTable() != "tr_lease" {
				t.Errorf("unexpected StreamingRead on table %q", req.GetTable())
			}
			fields := []*sppb.StructType_Field{
				storetest.Field("commit_version", sppb.TypeCode_INT64),
				storetest.Field("state", sppb.TypeCode_STRING),
				storetest.Field("gap_seq", sppb.TypeCode_INT64),
				storetest.Field("boundary_seq", sppb.TypeCode_INT64),
			}
			rows := [][]*structpb.Value{{
				storetest.Int64Val(1), storetest.StrVal("draining"), storetest.NullVal(), storetest.Int64Val(2),
			}}
			return storetest.SendRows(stream, fake.BeginMetadata(req.GetTransaction(), fields), rows, nil)
		},
		ExecuteStreamingSql: func(req *sppb.ExecuteSqlRequest, stream sppb.Spanner_ExecuteStreamingSqlServer) error {
			sql := req.GetSql()
			meta := fake.BeginMetadata(req.GetTransaction(), nil)
			if strings.Contains(sql, "FROM tr_lease_drain") {
				meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
					storetest.Field("record_id", sppb.TypeCode_STRING),
				}}
				return storetest.SendRows(stream, meta, nil, nil)
			}
			if !strings.Contains(sql, "FROM tr_lease_hold") {
				t.Fatalf("unexpected streaming SQL: %s", sql)
			}
			sawHoldSQL = sql
			if got := req.GetRequestOptions().GetRequestTag(); got != "fastpath-reap" {
				t.Errorf("hold SELECT request tag = %q, want fastpath-reap", got)
			}
			if cur.notFound {
				return status.Error(codes.NotFound, "Table not found: tr_lease_hold (injected)")
			}
			meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
				storetest.Field("estimate", sppb.TypeCode_INT64),
				storetest.Field("ceiling", sppb.TypeCode_INT64),
				storetest.Field("deadline", sppb.TypeCode_TIMESTAMP),
				storetest.Field("listed", sppb.TypeCode_BOOL),
				storetest.Field("running_charge", sppb.TypeCode_INT64),
				storetest.Field("snapshot_owner_seq", sppb.TypeCode_INT64),
				storetest.Field("snapshot_seq", sppb.TypeCode_INT64),
				storetest.Field("has_hash", sppb.TypeCode_BOOL),
				storetest.Field("has_usage", sppb.TypeCode_BOOL),
				storetest.Field("has_basis", sppb.TypeCode_BOOL),
			}}
			var rows [][]*structpb.Value
			if cur.present {
				rows = append(rows, []*structpb.Value{
					storetest.Int64Val(cur.estimate), storetest.NullVal(), storetest.TimeVal(holdDeadline),
					storetest.BoolVal(cur.listed), nullInt64Val(cur.running), nullInt64Val(cur.ownerSeq),
					nullInt64Val(cur.snapSeq), storetest.BoolVal(cur.hasHash), storetest.BoolVal(cur.hasUsage),
					storetest.BoolVal(cur.hasBasis),
				})
			}
			return storetest.SendRows(stream, meta, rows, nil)
		},
		ExecuteSql: func(_ context.Context, req *sppb.ExecuteSqlRequest) (*sppb.ResultSet, error) {
			if strings.Contains(req.GetSql(), "INSERT INTO tr_lease_drain") {
				insertedSeq = req.GetParams().GetFields()["seq"].GetStringValue()
			}
			return storetest.DMLResult(1, fake.BeginMetadata(req.GetTransaction(), nil)), nil
		},
	})

	// Negative SnapshotOwnerSeq is rejected before any RPC.
	fake.Reset()
	neg := reapOf("a1", 0)
	neg.SnapshotOwnerSeq = -1
	if _, _, err := s.Reap(ctx, ref, 1, due, neg); err == nil || fake.RPCCount() != 0 {
		t.Fatalf("negative seq: err=%v rpcs=%d", err, fake.RPCCount())
	}

	// Empty iterator on PK SELECT returns RefusedNoHold.
	cur = fakeHold{present: false}
	if r, _, err := s.Reap(ctx, ref, 1, due, reapOf("a1", 3)); err != nil || r != RefusedNoHold {
		t.Fatalf("empty iterator: refused=%q err=%v", r, err)
	}
	// Verify SQL projects listed and IS NOT NULL, not raw payload columns, with full PK predicate.
	norm := strings.Join(strings.Fields(sawHoldSQL), " ")
	for _, want := range []string{
		"listed",
		"snapshot_hash IS NOT NULL",
		"snapshot_usage IS NOT NULL",
		"reap_basis IS NOT NULL",
		"WHERE workspace_id = @w AND lease_id = @l AND authorization_id = @a",
	} {
		if !strings.Contains(norm, want) {
			t.Fatalf("hold SQL missing %q: %s", want, norm)
		}
	}
	stripped := strings.NewReplacer(
		"snapshot_hash IS NOT NULL", "",
		"snapshot_usage IS NOT NULL", "",
		"reap_basis IS NOT NULL", "",
	).Replace(norm)
	for _, forbidden := range []string{"snapshot_hash", "snapshot_usage", "reap_basis"} {
		if strings.Contains(stripped, forbidden) {
			t.Fatalf("hold SQL fetches raw payload column %q: %s", forbidden, norm)
		}
	}

	// Non-row NotFound propagates instead of returning RefusedNoHold.
	cur = fakeHold{notFound: true}
	if r, _, err := s.Reap(ctx, ref, 1, due, reapOf("a1", 3)); spanner.ErrCode(err) != codes.NotFound || r != "" {
		t.Fatalf("non-row NotFound: refused=%q err=%v", r, err)
	}

	zeroRow := ReapRow{AuthorizationID: "a1", RecordID: "reap-a1", Estimate: 10, Digest: []byte("d"), Money: []byte("{}")}
	cases := []struct {
		name    string
		hold    fakeHold
		req     ReapRow
		wantOK  bool
		wantSeq string
	}{
		{
			name:    "listed zero reap without evidence",
			hold:    fakeHold{present: true, estimate: 10, listed: true},
			req:     zeroRow,
			wantOK:  true,
			wantSeq: "0",
		},
		{
			name:   "unlisted zero reap rejected",
			hold:   fakeHold{present: true, estimate: 10, listed: false},
			req:    zeroRow,
			wantOK: false,
		},
		{
			name: "zero reap with snapshot_seq evidence",
			hold: fakeHold{present: true, estimate: 10, listed: true, snapSeq: spanner.NullInt64{Int64: 1, Valid: true}},
			req:  zeroRow,
		},
		{
			name: "zero reap with running_charge evidence",
			hold: fakeHold{present: true, estimate: 10, listed: true, running: spanner.NullInt64{Int64: 0, Valid: true}},
			req:  zeroRow,
		},
		{
			name: "zero reap with snapshot_hash evidence",
			hold: fakeHold{present: true, estimate: 10, listed: true, hasHash: true},
			req:  zeroRow,
		},
		{
			name: "zero reap with snapshot_usage evidence",
			hold: fakeHold{present: true, estimate: 10, listed: true, hasUsage: true},
			req:  zeroRow,
		},
		{
			name: "zero reap with reap_basis evidence",
			hold: fakeHold{present: true, estimate: 10, listed: true, hasBasis: true},
			req:  zeroRow,
		},
		{
			name: "zero reap with nonzero request seq",
			hold: fakeHold{present: true, estimate: 10, listed: true},
			req:  ReapRow{AuthorizationID: "a1", RecordID: "reap-a1", Estimate: 10, SnapshotOwnerSeq: 1, Digest: []byte("d"), Money: []byte("{}")},
		},
		{
			name: "zero reap with nonzero charge",
			hold: fakeHold{present: true, estimate: 10, listed: true},
			req:  ReapRow{AuthorizationID: "a1", RecordID: "reap-a1", Charge: 1, Estimate: 10, Digest: []byte("d"), Money: []byte("{}")},
		},
		{
			name: "hold owner seq zero rejected",
			hold: fakeHold{present: true, estimate: 10, listed: true, ownerSeq: spanner.NullInt64{Int64: 0, Valid: true},
				snapSeq: spanner.NullInt64{Int64: 1, Valid: true}, running: spanner.NullInt64{Int64: 0, Valid: true}},
			req: zeroRow,
		},
		{
			name: "hold owner seq negative rejected",
			hold: fakeHold{present: true, estimate: 10, listed: true, ownerSeq: spanner.NullInt64{Int64: -1, Valid: true},
				snapSeq: spanner.NullInt64{Int64: 1, Valid: true}, running: spanner.NullInt64{Int64: 0, Valid: true}},
			req: zeroRow,
		},
		{
			name: "hold owner seq without snapSeq rejected",
			hold: fakeHold{present: true, estimate: 10, ownerSeq: spanner.NullInt64{Int64: 2, Valid: true},
				running: spanner.NullInt64{Int64: 3, Valid: true}},
			req: reapOf("a1", 3),
		},
		{
			name: "hold owner seq without running_charge rejected",
			hold: fakeHold{present: true, estimate: 10, ownerSeq: spanner.NullInt64{Int64: 2, Valid: true},
				snapSeq: spanner.NullInt64{Int64: 1, Valid: true}},
			req: reapOf("a1", 0),
		},
		{
			name: "hold owner seq mismatch rejected",
			hold: fakeHold{present: true, estimate: 10, ownerSeq: spanner.NullInt64{Int64: 3, Valid: true},
				snapSeq: spanner.NullInt64{Int64: 1, Valid: true}, running: spanner.NullInt64{Int64: 3, Valid: true}},
			req: reapOf("a1", 3),
		},
		{
			name: "unlisted snapshot hold accepted",
			hold: fakeHold{present: true, estimate: 10, listed: false, ownerSeq: spanner.NullInt64{Int64: 2, Valid: true},
				snapSeq: spanner.NullInt64{Int64: 1, Valid: true}, running: spanner.NullInt64{Int64: 3, Valid: true}},
			req:     reapOf("a1", 3),
			wantOK:  true,
			wantSeq: "2",
		},
		{
			name: "zero-cost snapshot hold accepted",
			hold: fakeHold{present: true, estimate: 10, listed: false, ownerSeq: spanner.NullInt64{Int64: 2, Valid: true},
				snapSeq: spanner.NullInt64{Int64: 1, Valid: true}, running: spanner.NullInt64{Int64: 0, Valid: true}},
			req:     reapOf("a1", 0),
			wantOK:  true,
			wantSeq: "2",
		},
	}
	for _, tc := range cases {
		cur = tc.hold
		insertedSeq = ""
		r, _, err := s.Reap(ctx, ref, 1, due, tc.req)
		if tc.wantOK {
			if err != nil || r != "" || insertedSeq != tc.wantSeq {
				t.Errorf("%s: refused=%q err=%v insertedSeq=%q, want ok seq=%q", tc.name, r, err, insertedSeq, tc.wantSeq)
			}
		} else if err == nil {
			t.Errorf("%s: got refused=%q err=nil, want error", tc.name, r)
		}
	}
}

func TestReapGuardsEmulator(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref, version := drained(t, s, 100)
	insertHold := func(auth string, cols map[string]any) {
		t.Helper()
		m := map[string]any{
			"workspace_id":     ref.Workspace,
			"lease_id":         ref.LeaseID,
			"authorization_id": auth,
			"estimate":         int64(10),
			"deadline":         hold(auth, 10).Deadline,
			"listed":           true,
		}
		for k, v := range cols {
			m[k] = v
		}
		if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_lease_hold", m)}); err != nil {
			t.Fatalf("insert hold %s: %v", auth, err)
		}
	}
	zeroReap := func(auth string) ReapRow {
		return ReapRow{AuthorizationID: auth, RecordID: "reap-" + auth, Estimate: 10, Digest: []byte("d"), Money: []byte("{}")}
	}

	// Missing hold returns RefusedNoHold.
	if r, _, err := s.Reap(ctx, ref, version, due, zeroReap("missing")); err != nil || r != RefusedNoHold {
		t.Fatalf("missing hold: %q %v", r, err)
	}
	// Negative SnapshotOwnerSeq rejected.
	neg := zeroReap("a1")
	neg.SnapshotOwnerSeq = -1
	if _, _, err := s.Reap(ctx, ref, version, due, neg); err == nil {
		t.Fatal("negative SnapshotOwnerSeq accepted")
	}

	// Listed zero-reap hold with boot_binding is accepted and writes explicit 0.
	insertHold("ok-boot", map[string]any{"boot_binding": []byte("boot")})
	if r, _, err := s.Reap(ctx, ref, version, due, zeroReap("ok-boot")); err != nil || r != "" {
		t.Fatalf("listed boot zero reap: %q %v", r, err)
	}
	rows, _, err := s.ReadHoldDrainRows(ctx, ref, "ok-boot")
	if err != nil || len(rows) != 1 || !rows[0].SnapshotOwnerSeq.Valid || rows[0].SnapshotOwnerSeq.Int64 != 0 {
		t.Fatalf("zero reap drain row: %+v %v", rows, err)
	}

	// Unlisted hold with valid zero-cost snapshot is accepted.
	insertHold("ok-unlisted-snap", map[string]any{
		"listed": false, "snapshot_seq": int64(1), "running_charge": int64(0), "snapshot_owner_seq": int64(2),
	})
	if r, _, err := s.Reap(ctx, ref, version, due, reapOf("ok-unlisted-snap", 0)); err != nil || r != "" {
		t.Fatalf("unlisted snapshot zero-cost reap: %q %v", r, err)
	}

	// Malformed rows that must be rejected (including present-but-empty []byte{}).
	badHolds := map[string]map[string]any{
		"unlisted":       {"listed": false},
		"snap-no-owner":  {"snapshot_seq": int64(1), "running_charge": int64(0)},
		"empty-hash":     {"snapshot_hash": []byte{}},
		"empty-usage":    {"snapshot_usage": []byte{}},
		"empty-basis":    {"reap_basis": []byte{}},
		"nonempty-hash":  {"snapshot_hash": bytes.Repeat([]byte{1}, 32)},
		"nonempty-usage": {"snapshot_usage": []byte(`{"tokens":0}`)},
		"nonempty-basis": {"reap_basis": []byte("b")},
		"owner-seq-zero": {"snapshot_seq": int64(1), "running_charge": int64(0), "snapshot_owner_seq": int64(0)},
		"owner-seq-neg":  {"snapshot_seq": int64(1), "running_charge": int64(0), "snapshot_owner_seq": int64(-1)},
	}
	for name, cols := range badHolds {
		insertHold(name, cols)
		if r, _, err := s.Reap(ctx, ref, version, due, zeroReap(name)); err == nil {
			t.Errorf("bad hold %q accepted: refused=%q", name, r)
		}
	}
}

// TestALeaseWithNoWinnersRetiresAtCloseAndAnswersReleased: a lease whose
// commits had no winner stores no pack, so its close sets retire_at, and
// Disposition for an authorization of it that no pack names answers released,
// from closed.
func TestALeaseWithNoWinnersRetiresAtCloseAndAnswersReleased(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	req := grantOf(seedWorkspace(t, 100), 30)
	req.LeaseID = NewLeaseID()
	if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
		t.Fatalf("grant: %+v %v", got, err)
	}
	ref := LeaseRef{req.Workspace, req.LeaseID}
	if got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1, LastTick: 1}); got.Refused != "" || got.NewVersion != 1 {
		t.Fatalf("open commit without winners: %+v", got)
	}
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
		t.Fatalf("drain: %v %v", ok, err)
	}
	listed := int64(1)
	if got := commitOne(t, s, CommitRequest{
		Ref:            ref,
		ReadVersion:    1,
		AppliedSeq:     1,
		Boundary:       &Boundary{S: 1, T: time.Now().UTC()},
		HoldsListedSeq: &listed,
	}); got.Refused != "" || got.NewVersion != 2 {
		t.Fatalf("boundary commit without winners: %+v", got)
	}
	if n := pendingOf(t, ref); n != 0 {
		t.Errorf("%d packs pending after winnerless commits, want 0", n)
	}
	_, read, err := s.ReadDrainSince(ctx, ref, time.Time{})
	if err != nil {
		t.Fatal(err)
	}
	closed, err := s.CloseLease(ctx, ref, 2, read, readLease(t, s, ref).Expiry)
	if err != nil || closed.Refused != "" || closed.Released != 30 || closed.NewVersion != 3 {
		t.Fatalf("close: %+v %v", closed, err)
	}
	var closedAt, retireAt spanner.NullTime
	row, err := shared.Single().ReadRow(ctx, "tr_lease", ref.key(), []string{"closed_at", "retire_at"})
	if err == nil {
		err = row.Columns(&closedAt, &retireAt)
	}
	if err != nil {
		t.Fatal(err)
	}
	if !closedAt.Valid || !retireAt.Valid || !retireAt.Time.Equal(closedAt.Time) || retireAt.Time.After(closed.CommitTS) {
		t.Errorf("closed_at=%v retire_at=%v commit=%v, want retire_at set by close", closedAt, retireAt, closed.CommitTS)
	}
	auth, err := NewAuthorizationID(ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	got, err := s.Disposition(ctx, auth)
	if err != nil || got.Outcome != "released" || got.From != "closed" ||
		got.Cost != (spanner.NullInt64{Int64: 0, Valid: true}) {
		t.Fatalf("disposition for unnamed authorization of closed lease: %+v %v", got, err)
	}
}
