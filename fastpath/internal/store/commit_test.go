package store

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/genproto/googleapis/rpc/errdetails"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/durationpb"
	"google.golang.org/protobuf/types/known/structpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

func commitOne(t *testing.T, s *Store, r CommitRequest) CommitResult {
	t.Helper()
	got, _, err := s.Commit(context.Background(), []CommitRequest{r})
	if err != nil || len(got) != 1 {
		t.Fatalf("commit: %+v %v", got, err)
	}
	return got[0]
}

func hold(a string, estimate int64) HoldRow {
	return HoldRow{AuthorizationID: a, Estimate: estimate, Deadline: time.Date(2026, 10, 8, 0, 0, 0, 0, time.UTC)}
}

func donorsOf(t *testing.T, ref LeaseRef) []donorMoney {
	t.Helper()
	var out []donorMoney
	err := shared.Single().Query(context.Background(), spanner.Statement{
		SQL: `SELECT credit_shard, allocation, consumed FROM tr_lease_donor WHERE workspace_id = @w AND lease_id = @l
		       ORDER BY credit_shard`,
		Params: ref.params(),
	}).Do(func(row *spanner.Row) error {
		var d donorMoney
		if err := row.Columns(&d.Shard, &d.Allocation, &d.Consumed); err != nil {
			return err
		}
		out = append(out, d)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return out
}

// TestACommitBooksAndAdvancesTheVersion answers AuditorCommit's mutants
// audit-sum-not-stored, refunds-not-stored and holds-not-loaded: the audited
// sum, a refund's zero-charge winner and the open holds are all stored.
func TestACommitBooksAndAdvancesTheVersion(t *testing.T) {
	s := spikeStore(t)
	ref := grantLease(t, s, 70, 50, 40)
	got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 3, LastTick: 1, AuditOsum: 30,
		Money: []MoneyOp{Book(30, 0)}, PutHolds: []HoldRow{hold("a1", 10)},
		Winners: []Winner{{AuthorizationID: "a0", Kind: "settle", Charge: 30, RecordID: "o3"},
			{AuthorizationID: "ar", Kind: "refund", RecordID: "o2"}}})
	if got.Refused != "" || got.NewVersion != 1 || got.State != "open" || len(got.Faults) != 0 {
		t.Fatalf("the commit: %+v", got)
	}
	l := readLease(t, s, ref)
	if l.CommitVersion != 1 || l.AppliedSeq != 3 || l.LastTick != 1 || l.AuditOsum != 30 || l.Consumed != 30 || l.Allocation != 70 {
		t.Fatalf("the lease after: %+v", l)
	}
	if d := donorsOf(t, ref); !slices.Equal(d, []donorMoney{{0, 50, 30}, {1, 20, 0}}) {
		t.Fatalf("donors %v", d)
	}
	if rows := readRows(t, ref.Workspace); rows[0].usage != 30 || rows[0].reserved != 20 || rows[1].reserved != 20 {
		t.Fatalf("credit rows %+v", rows)
	}
	identityHolds(t, s, ref.Workspace)
	loaded, err := s.Load(context.Background(), ref)
	if err != nil || len(loaded.Holds) != 1 || loaded.Holds[0].AuthorizationID != "a1" || len(loaded.Packs) != 0 {
		t.Fatalf("an open lease loads holds and no winners: %+v %v", loaded, err)
	}
	packs, _, err := s.LoadWinners(context.Background(), ref)
	if err != nil || len(packs) != 1 || packs[0].CommitVersion != 1 || len(packs[0].Winners) != 2 ||
		packs[0].Winners[0].RecordID != "o3" || packs[0].Winners[1].Kind != "refund" {
		t.Fatalf("the winners: %+v %v", packs, err)
	}
}

// TestAStaleMemberIsRefused answers AuditorCommit's mutant
// commit-without-the-version: a replayed commit is refused, and writes nothing.
func TestAStaleMemberIsRefused(t *testing.T) {
	s := spikeStore(t)
	ref := grantLease(t, s, 30, 100)
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{Book(5, 0)}})
	before := readLease(t, s, ref)
	got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 2, Money: []MoneyOp{Book(5, 0)},
		AuditFault: ptr(int64(2))})
	if got.Refused != RefusedVersion || readLease(t, s, ref) != before {
		t.Fatalf("a stale commit: %+v", got)
	}
	identityHolds(t, s, ref.Workspace)
}

func ptr[T any](v T) *T { return &v }

func TestOneRefusedLeaseLeavesTheOthersToCommit(t *testing.T) {
	s := spikeStore(t)
	stale, fresh := grantLease(t, s, 30, 100), grantLease(t, s, 30, 100)
	commitOne(t, s, CommitRequest{Ref: stale, AppliedSeq: 1})
	got, _, err := s.Commit(context.Background(), []CommitRequest{
		{Ref: stale, AppliedSeq: 2, Money: []MoneyOp{Book(5, 0)}},
		{Ref: fresh, AppliedSeq: 1, Money: []MoneyOp{Book(5, 0)}},
	})
	if err != nil || got[0].Refused != RefusedVersion || got[1].Refused != "" || got[1].NewVersion != 1 {
		t.Fatalf("a batch with one stale lease: %+v %v", got, err)
	}
	if readLease(t, s, stale).Consumed != 0 || readLease(t, s, fresh).Consumed != 5 {
		t.Fatal("the batch booked the stale lease, or not the fresh one")
	}
}

// TestARaiseBetweenLoadAndCommitIsKept answers AuditorCommit's mutant
// commit-loses-a-raise: the commit books against the row as its transaction
// reads it, so an owner's raise after the member loaded the lease stays.
func TestARaiseBetweenLoadAndCommitIsKept(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 30, 100)
	loaded, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if got, err := s.ShortfallWrite(ctx, owner, ref, 5); err != nil || got.Rise != 5 {
		t.Fatalf("the owner's write: %+v %v", got, err)
	}
	got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: loaded.Lease.CommitVersion, AppliedSeq: 1,
		Money: []MoneyOp{Book(33, 8)}})
	l := readLease(t, s, ref)
	if got.Refused != "" || l.ShortfallTotal != 8 || l.Allocation != 38 || l.Consumed != 33 {
		t.Fatalf("the commit after a raise: %+v, lease %+v", got, l)
	}
	identityHolds(t, s, ref.Workspace)
}

func TestAFaultIsBookedAsUsageAndCovered(t *testing.T) {
	s := spikeStore(t)
	ref := grantLease(t, s, 10, 10, 100)
	got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{Book(15, 0)}})
	if !slices.Equal(got.Faults, []int64{5}) || readLease(t, s, ref).FaultUsage != 5 {
		t.Fatalf("a booking 5 past the allocation: %+v", got)
	}
	if rows := readRows(t, ref.Workspace); !slices.Equal(headrooms(rows), []int64{0, 95}) || slices.Contains(marks(rows), true) {
		t.Fatalf("after the fault: %v %v", headrooms(rows), marks(rows))
	}
	identityHolds(t, s, ref.Workspace)
}

func TestReturnsComeFromTheLastDonorFirst(t *testing.T) {
	s := spikeStore(t)
	ref := grantLease(t, s, 70, 50, 40)
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{Book(45, 0), Return(22)}})
	l := readLease(t, s, ref)
	if d := donorsOf(t, ref); !slices.Equal(d, []donorMoney{{0, 48, 45}, {1, 0, 0}}) || l.Allocation != 48 || l.Returned != 22 {
		t.Fatalf("after booking 45 and returning 22: donors %v, lease %+v", d, l)
	}
	if r := reserved(readRows(t, ref.Workspace)); !slices.Equal(r, []int64{3, 0}) {
		t.Fatalf("reserved %v", r)
	}
	identityHolds(t, s, ref.Workspace)
}

// TestSIsStoredOnceWithItsProgress answers AuditorCommit's mutants
// boundary-moved and a-row-decided-before-s-is-stored.
func TestSIsStoredOnceWithItsProgress(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 30, 100)
	at := time.Date(2026, 10, 7, 21, 0, 0, 0, time.UTC)
	if _, _, err := s.Commit(ctx, []CommitRequest{{Ref: ref, AppliedSeq: 4, Boundary: &Boundary{S: 4, T: at}}}); err == nil {
		t.Fatal("S is stored on an open lease")
	}
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
		t.Fatalf("drain: %v %v", ok, err)
	}
	if _, _, err := s.Commit(ctx, []CommitRequest{{Ref: ref, AppliedSeq: 5, Boundary: &Boundary{S: 4, T: at}}}); err == nil {
		t.Fatal("S is stored with other progress than its own")
	}
	// The drain log is applied only once S is durable: not before S, nor in
	// the commit that stores it.
	drained := Winner{AuthorizationID: "a9", Kind: "settle", Charge: 1, FromDrain: true, RecordID: "d1"}
	for name, r := range map[string]CommitRequest{
		"before S": {Ref: ref, AppliedSeq: 4, Winners: []Winner{drained}, Money: []MoneyOp{Book(1, 0)}},
		"beside S": {Ref: ref, AppliedSeq: 4, Boundary: &Boundary{S: 4, T: at}, Winners: []Winner{drained},
			Money: []MoneyOp{Book(1, 0)}},
	} {
		if _, _, err := s.Commit(ctx, []CommitRequest{r}); err == nil {
			t.Fatalf("a winner from the drain log is stored %s", name)
		}
	}
	if got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 4, Boundary: &Boundary{S: 4, T: at}}); got.Refused != "" ||
		got.State != "draining" {
		t.Fatalf("storing S: %+v", got)
	}
	l := readLease(t, s, ref)
	if !l.BoundarySeq.Valid || l.BoundarySeq.Int64 != 4 || !l.BoundaryPublishTime.Time.Equal(at) {
		t.Fatalf("S and T: %v %v", l.BoundarySeq, l.BoundaryPublishTime)
	}
	if got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 5, Boundary: &Boundary{S: 5, T: at}}); got.Refused != RefusedBoundary {
		t.Fatalf("another S: %+v", got)
	}
	if got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 4, Winners: []Winner{drained},
		Money: []MoneyOp{Book(1, 0)}}); got.Refused != "" {
		t.Fatalf("the drain log's winner after S: %+v", got)
	}
	// Past S no owner record is applied, whether or not the request names S.
	late := Winner{AuthorizationID: "a8", Kind: "settle", Charge: 7, RecordID: "o5"}
	before := readLease(t, s, ref)
	if got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: 2, AppliedSeq: 5, Winners: []Winner{late},
		Money: []MoneyOp{Book(7, 0)}}); got.Refused != RefusedBoundary || readLease(t, s, ref) != before {
		t.Fatalf("a record past S: %+v", got)
	}
}

// TestHoldsGoWithTheirWinners: the commit that stores a winner deletes its
// hold's row, so a member that takes the lease over loads no hold that is
// decided already.
func TestHoldsGoWithTheirWinners(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 30, 100)
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1, PutHolds: []HoldRow{hold("a1", 10), hold("a2", 5)}})
	snap := hold("a2", 5)
	snap.SnapshotSeq, snap.RunningCharge = spanner.NullInt64{Int64: 3, Valid: true}, spanner.NullInt64{Int64: 0, Valid: true}
	snap.SnapshotOwnerSeq = spanner.NullInt64{Int64: 2, Valid: true}
	commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 2, Money: []MoneyOp{Book(7, 0)},
		Winners: []Winner{{AuthorizationID: "a1", Kind: "settle", Charge: 7, RecordID: "o2"}}, PutHolds: []HoldRow{snap}})
	loaded, err := s.Load(ctx, ref)
	if err != nil || len(loaded.Holds) != 1 || loaded.Holds[0].AuthorizationID != "a2" ||
		loaded.Holds[0].RunningCharge != (spanner.NullInt64{Int64: 0, Valid: true}) {
		t.Fatalf("the holds after a1's winner: %+v %v", loaded.Holds, err)
	}
	refund := Winner{AuthorizationID: "a2", Kind: "refund", RecordID: "o3"}
	if _, _, err := s.Commit(ctx, []CommitRequest{{Ref: ref, ReadVersion: 2, AppliedSeq: 3, PutHolds: []HoldRow{hold("a2", 5)},
		Winners: []Winner{refund}}}); err == nil {
		t.Fatal("a hold is stored beside its own winner")
	}
}

// TestAnAuditFaultRevokesWithItsCommit, and the alert is the lease's first
// fault: a later commit's fault, at a later checkpoint, leaves it.
func TestAnAuditFaultRevokesWithItsCommit(t *testing.T) {
	s := spikeStore(t)
	ref := grantLease(t, s, 30, 100)
	got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 7, AuditFault: ptr(int64(7))})
	l := readLease(t, s, ref)
	if got.Refused != "" || !l.Revoked || l.AuditFaultSeq.Int64 != 7 {
		t.Fatalf("an audit fault: %+v, revoked %v, fault %v", got, l.Revoked, l.AuditFaultSeq)
	}
	got = commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: got.NewVersion, AppliedSeq: 9, AuditFault: ptr(int64(9))})
	l = readLease(t, s, ref)
	if got.Refused != "" || !l.Revoked || l.AuditFaultSeq != (spanner.NullInt64{Int64: 7, Valid: true}) {
		t.Fatalf("a second audit fault: %+v, revoked %v, fault %v", got, l.Revoked, l.AuditFaultSeq)
	}
}

// TestACheckpointIsJudgedOnTheRowAsRead: its audit counts a raise made
// since the member read the lease; one that fails is stored with its
// commit, which revokes the lease, and so is a return past what the lease
// holds, which returns nothing. The first fault stands.
func TestACheckpointIsJudgedOnTheRowAsRead(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 200, 1000)
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{Book(150, 0)}})
	if got, err := s.ShortfallWrite(ctx, owner, ref, 50); err != nil || got.Refused != "" {
		t.Fatalf("the raise: %+v %v", got, err)
	}
	got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 2, Money: []MoneyOp{Checkpoint(2, 0, 100)}})
	if got.AuditFault != nil || readLease(t, s, ref).Revoked {
		t.Fatalf("a checkpoint covered by a raise since the read: %+v", got)
	}
	got = commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: 2, AppliedSeq: 3, Money: []MoneyOp{Checkpoint(3, 101, 0)}})
	l := readLease(t, s, ref)
	if got.Refused != "" || got.AuditFault == nil || *got.AuditFault != 3 || !l.Revoked ||
		l.AuditFaultSeq != (spanner.NullInt64{Int64: 3, Valid: true}) || l.Allocation != 250 || l.AppliedSeq != 3 {
		t.Fatalf("a return past what the lease holds: %+v, the lease %+v", got, l)
	}
	got = commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: 3, AppliedSeq: 4, AuditFault: ptr(int64(4))})
	if l := readLease(t, s, ref); got.AuditFault != nil || l.AuditFaultSeq.Int64 != 3 {
		t.Fatalf("a later fault: %+v, stored %v", got, l.AuditFaultSeq)
	}
}

// TestAGapStopsTheLease answers AuditorCommit's mutant
// a-gap-from-stale-progress.
func TestAGapStopsTheLease(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 30, 100)
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1})
	if ok, _, err := s.StopForGap(ctx, ref, 0, 3); err != nil || ok {
		t.Fatalf("a gap from a stale member: %v %v", ok, err)
	}
	if ok, _, err := s.StopForGap(ctx, ref, 1, 2); err != nil || ok {
		t.Fatalf("the next record taken for a gap: %v %v", ok, err)
	}
	if _, _, err := s.StopForGap(ctx, ref, 1, 0); err == nil {
		t.Fatal("a gap at no sequence number")
	}
	if ok, _, err := s.StopForGap(ctx, ref, 1, 3); err != nil || !ok {
		t.Fatalf("the gap: %v %v", ok, err)
	}
	if got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 2}); got.Refused != RefusedGap {
		t.Fatalf("a commit after the gap: %+v", got)
	}
	if l := readLease(t, s, ref); l.CommitVersion != 1 || l.GapSeq.Int64 != 3 {
		t.Fatalf("the stopped lease: version %d, gap %v", l.CommitVersion, l.GapSeq)
	}
	if ok, _, err := s.StopForGap(ctx, ref, 1, 4); err != nil || ok {
		t.Fatalf("a second gap: %v %v", ok, err)
	}
}

// TestAClosedLeaseIsRefusedAndTheBatchCommits: a lease closed since the
// member read it is refused, its row kept or deleted by retention since, and
// the batch's other leases commit.
func TestAClosedLeaseIsRefusedAndTheBatchCommits(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	gone, kept, fresh := grantLease(t, s, 30, 100), grantLease(t, s, 30, 100), grantLease(t, s, 30, 100)
	execLease(t, gone, `DELETE FROM tr_lease WHERE workspace_id = @w AND lease_id = @l`)
	execLease(t, kept, closeIt)
	before := readLease(t, s, kept)
	got, _, err := s.Commit(ctx, []CommitRequest{
		{Ref: gone, AppliedSeq: 1, Money: []MoneyOp{Book(5, 0)}},
		{Ref: kept, AppliedSeq: 1, Money: []MoneyOp{Book(5, 0)}},
		{Ref: fresh, AppliedSeq: 1, Money: []MoneyOp{Book(5, 0)}},
	})
	if err != nil || len(got) != 3 || got[0].Refused != RefusedClosed || got[1].Refused != RefusedClosed || got[2].Refused != "" {
		t.Fatalf("a batch with a deleted and a closed lease: %+v %v", got, err)
	}
	if readLease(t, s, kept) != before || readLease(t, s, fresh).Consumed != 5 {
		t.Fatal("the closed lease changed, or the fresh one did not book")
	}
	identityHolds(t, s, fresh.Workspace)
}

// TestNoGapPastS: once S is stored, owner records past it are not applied,
// so none of them stops the lease.
func TestNoGapPastS(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 30, 100)
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
		t.Fatalf("drain: %v %v", ok, err)
	}
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 4, Boundary: &Boundary{S: 4, T: time.Now().UTC()}})
	if ok, _, err := s.StopForGap(ctx, ref, 1, 6); err != nil || ok {
		t.Fatalf("a record past S stops the lease: %v %v", ok, err)
	}
	if got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 4}); got.Refused != "" {
		t.Fatalf("a commit after a record past S: %+v", got)
	}
}

// TestACommitsMoneyNeverWraps: money whose sum passes int64's range, here
// two leases' usage on one shard, is an error, and nothing is written, so no
// usage that wrapped reads as credit.
func TestACommitsMoneyNeverWraps(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ws := seedWorkspace(t, 100)
	var refs []LeaseRef
	for range 2 {
		req := grantOf(ws, 30)
		if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
			t.Fatalf("the grant: %+v %v", got, err)
		}
		refs = append(refs, LeaseRef{ws, req.LeaseID})
	}
	rows := readRows(t, ws)
	_, _, err := s.Commit(ctx, []CommitRequest{
		{Ref: refs[0], AppliedSeq: 1, Money: []MoneyOp{Book(math.MaxInt64, 0)}},
		{Ref: refs[1], AppliedSeq: 1, Money: []MoneyOp{Book(200, 0)}},
	})
	if !errors.Is(err, errMoneyRange) {
		t.Fatalf("a commit whose usage passes int64's range: %v", err)
	}
	var local LocalError
	if !errors.As(err, &local) {
		t.Fatalf("cross-lease errMoneyRange did not match LocalError: %v", err)
	}
	if after := readRows(t, ws); !slices.Equal(after, rows) {
		t.Fatalf("the credit rows changed: %+v, then %+v", rows, after)
	}
	for _, ref := range refs {
		if l := readLease(t, s, ref); l.CommitVersion != 0 || l.Consumed != 0 || l.FaultUsage != 0 {
			t.Fatalf("lease %v changed: %+v", ref, l)
		}
	}
	identityHolds(t, s, ws)
	// Each singleton succeeds independently on its own fresh workspace row
	// (committing both sequentially onto one row overflows Spanner INT64 total_usage).
	for _, charge := range []int64{math.MaxInt64, 200} {
		solo := grantLease(t, s, 30, 100)
		dropWorkspace(t, solo.Workspace)
		got := commitOne(t, s, CommitRequest{Ref: solo, AppliedSeq: 1, Money: []MoneyOp{Book(charge, 0)}})
		if got.Refused != "" || got.NewVersion != 1 {
			t.Fatalf("solo charge %d: %+v", charge, got)
		}
	}
}

func TestADrainingLeaseLoadsItsWinners(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 30, 100)
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{Book(2, 0)},
		Winners: []Winner{{AuthorizationID: "a1", Kind: "settle", Charge: 2, RecordID: "o1"}}})
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
		t.Fatalf("drain: %v %v", ok, err)
	}
	loaded, err := s.Load(ctx, ref)
	if err != nil || len(loaded.Packs) != 1 || loaded.Packs[0].Winners[0].AuthorizationID != "a1" || loaded.Lease.State != "draining" {
		t.Fatalf("a draining lease's load: %+v %v", loaded, err)
	}
	if !strings.Contains(string(mustJSON(t, loaded.Packs[0].Winners[0])), `"a":"a1"`) {
		t.Fatal("a winner's stored form")
	}
}

func mustJSON(t *testing.T, w Winner) []byte {
	t.Helper()
	b, err := json.Marshal(w)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// TestTheOwnersWritesRaceTheAuditorsCommits: whatever order Spanner
// serializes them in, the stored total is the largest any wrote, nothing a
// commit booked is lost, and the accounting holds.
func TestTheOwnersWritesRaceTheAuditorsCommits(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 50, 200)
	done := make(chan error, 2)
	go func() {
		for total := int64(1); total <= 12; total++ {
			if _, err := s.ShortfallWrite(ctx, owner, ref, total); err != nil {
				done <- err
				return
			}
		}
		done <- nil
	}()
	go func() {
		for seq := int64(1); seq <= 8; seq++ {
			for {
				l, _, err := s.ReadLease(ctx, ref)
				if err != nil {
					done <- err
					return
				}
				got, _, err := s.Commit(ctx, []CommitRequest{{Ref: ref, ReadVersion: l.CommitVersion, AppliedSeq: seq,
					Money: []MoneyOp{Book(3, seq)}}})
				if err != nil {
					done <- err
					return
				}
				if got[0].Refused == "" {
					break
				}
			}
		}
		done <- nil
	}()
	for range 2 {
		if err := <-done; err != nil {
			t.Fatal(err)
		}
	}
	l := readLease(t, s, ref)
	if l.ShortfallTotal != 12 || l.Consumed != 24 || l.Allocation != 62 || l.CommitVersion != 8 {
		t.Fatalf("after the race: total %d, consumed %d, allocation %d, version %d", l.ShortfallTotal, l.Consumed,
			l.Allocation, l.CommitVersion)
	}
	identityHolds(t, s, ref.Workspace)
}

// TestAHandOffsChunksAreStoredUntilItEnds: a commit stores the chunks it
// applied, a load reads them back in order, and a commit that drops them
// deletes every one stored before it while keeping those it puts; a chunk
// is one of the records the commit applied.
func TestAHandOffsChunksAreStoredUntilItEnds(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 30, 100)
	listed := hold("a1", 10)
	listed.Listed, listed.Boot = true, []byte("boot-a1")
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 3, PutChunks: []Chunk{{Seq: 3, Holds: []byte("c3")},
		{Seq: 1, Holds: []byte("c1")}}, PutHolds: []HoldRow{listed}})
	loaded, err := s.Load(ctx, ref)
	if err != nil || !reflect.DeepEqual(loaded.Chunks, []Chunk{{1, []byte("c1")}, {3, []byte("c3")}}) {
		t.Fatalf("the chunks loaded: %+v %v", loaded.Chunks, err)
	}
	if len(loaded.Holds) != 1 || !loaded.Holds[0].Deadline.Equal(listed.Deadline) {
		t.Fatalf("the listed hold: %+v", loaded.Holds)
	}
	loaded.Holds[0].Deadline = listed.Deadline
	if !reflect.DeepEqual(loaded.Holds[0], listed) {
		t.Fatalf("the listed hold loads as %+v, stored as %+v", loaded.Holds[0], listed)
	}
	commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 5, DropChunks: true,
		PutChunks: []Chunk{{Seq: 5, Holds: []byte("c5")}}})
	if loaded, err = s.Load(ctx, ref); err != nil || !reflect.DeepEqual(loaded.Chunks, []Chunk{{5, []byte("c5")}}) {
		t.Fatalf("the chunks after the drop: %+v %v", loaded.Chunks, err)
	}
	for _, c := range [][]Chunk{{{Seq: 7, Holds: []byte("x")}}, {{Seq: 0, Holds: []byte("x")}},
		{{Seq: 6, Holds: nil}}, {{Seq: 6, Holds: []byte("x")}, {Seq: 6, Holds: []byte("y")}}} {
		if _, _, err := s.Commit(ctx, []CommitRequest{{Ref: ref, ReadVersion: 2, AppliedSeq: 6, PutChunks: c}}); err == nil {
			t.Errorf("chunks %+v at progress 6", c)
		}
	}
}

type fakeLease struct {
	lease  Lease
	donors []donorMoney
}

type fakeCredit struct {
	shard    int64
	credits  int64
	usage    int64
	reserved int64
	marked   bool
}

type fakeDMLCounts struct {
	leaseUpdates         int
	donorUpdates         int
	creditAggUpdates     int
	creditSquareRows     int
	creditReleaseRows    int
	creditReleaseSweeps  int
	creditReleaseUpdates int
	dmlRowBytes          int
}

type fakeTxState struct {
	leases    map[LeaseRef]*fakeLease
	credits   map[string][]*fakeCredit
	inRelease map[string]bool
	counts    fakeDMLCounts
}

type fakeCommitDB struct {
	mu                sync.Mutex
	fake              *storetest.FakeSpanner
	leases            map[LeaseRef]*fakeLease
	credits           map[string][]*fakeCredit
	members           map[string]int64
	enabled           map[string]bool
	txs               map[string]*fakeTxState
	lastCounts        fakeDMLCounts
	leaseUpdateRows   *int
	donorUpdateRows   *int64
	creditAggRows     *int
	creditReleaseRows *int64
}

func newFakeCommitDB(fake *storetest.FakeSpanner) *fakeCommitDB {
	db := &fakeCommitDB{
		fake:    fake,
		leases:  map[LeaseRef]*fakeLease{},
		credits: map[string][]*fakeCredit{},
		members: map[string]int64{},
		enabled: map[string]bool{},
		txs:     map[string]*fakeTxState{},
	}
	fake.SetHandlers(storetest.FakeHandlers{
		StreamingRead:       db.streamingRead,
		ExecuteStreamingSql: db.executeStreamingSQL,
		ExecuteSql:          db.executeSQL,
		Commit:              db.commit,
		Rollback:            db.rollback,
	})
	return db
}

func (db *fakeCommitDB) setCreditShards(ws string, shards []int64, credits int64) {
	db.mu.Lock()
	defer db.mu.Unlock()
	rows := make([]*fakeCredit, len(shards))
	for i, sh := range shards {
		rows[i] = &fakeCredit{shard: sh, credits: credits}
	}
	db.credits[ws] = rows
}

func (db *fakeCommitDB) setCreditRows(ws string, rows []fakeCredit) {
	db.mu.Lock()
	defer db.mu.Unlock()
	out := make([]*fakeCredit, len(rows))
	for i := range rows {
		cp := rows[i]
		out[i] = &cp
	}
	db.credits[ws] = out
}

func (db *fakeCommitDB) addLease(ref LeaseRef, state string, donorShards []int64, allocPerDonor, consumedPerDonor int64) *fakeLease {
	db.mu.Lock()
	defer db.mu.Unlock()
	donors := make([]donorMoney, len(donorShards))
	var totalAlloc, totalConsumed int64
	for i, sh := range donorShards {
		donors[i] = donorMoney{Shard: sh, Allocation: allocPerDonor, Consumed: consumedPerDonor}
		totalAlloc += allocPerDonor
		totalConsumed += consumedPerDonor
	}
	fl := &fakeLease{
		lease: Lease{
			Ref:        ref,
			Region:     "us-central1",
			Owner:      Owner{Node: "node-a", Epoch: 1},
			State:      state,
			Granted:    totalAlloc,
			Allocation: totalAlloc,
			Consumed:   totalConsumed,
			Expiry:     time.Date(2026, 10, 8, 12, 0, 0, 0, time.UTC),
			grantedAt:  spanner.NullTime{Time: time.Date(2026, 10, 8, 11, 0, 0, 0, time.UTC), Valid: true},
		},
		donors: donors,
	}
	db.leases[ref] = fl
	return fl
}

func (db *fakeCommitDB) snapshotLocked() *fakeTxState {
	st := &fakeTxState{
		leases:    make(map[LeaseRef]*fakeLease, len(db.leases)),
		credits:   make(map[string][]*fakeCredit, len(db.credits)),
		inRelease: map[string]bool{},
	}
	for k, v := range db.leases {
		cp := *v
		cp.donors = slices.Clone(v.donors)
		st.leases[k] = &cp
	}
	for ws, rows := range db.credits {
		cp := make([]*fakeCredit, len(rows))
		for i, r := range rows {
			rc := *r
			cp[i] = &rc
		}
		st.credits[ws] = cp
	}
	return st
}

func (db *fakeCommitDB) txForLocked(sel *sppb.TransactionSelector, meta *sppb.ResultSetMetadata) *fakeTxState {
	var id string
	if sel.GetId() != nil {
		id = string(sel.GetId())
	} else if meta.GetTransaction().GetId() != nil {
		id = string(meta.GetTransaction().GetId())
	}
	if id == "" {
		return db.snapshotLocked()
	}
	st, ok := db.txs[id]
	if !ok {
		st = db.snapshotLocked()
		db.txs[id] = st
	}
	return st
}

func nullInt64Val(v spanner.NullInt64) *structpb.Value {
	if !v.Valid {
		return storetest.NullVal()
	}
	return storetest.Int64Val(v.Int64)
}

func nullTimeVal(v spanner.NullTime) *structpb.Value {
	if !v.Valid {
		return storetest.NullVal()
	}
	return storetest.TimeVal(v.Time)
}

func nullStrVal(v spanner.NullString) *structpb.Value {
	if !v.Valid {
		return storetest.NullVal()
	}
	return storetest.StrVal(v.StringVal)
}

func leaseCol(l Lease, name string) (sppb.TypeCode, *structpb.Value) {
	switch name {
	case "region":
		return sppb.TypeCode_STRING, storetest.StrVal(l.Region)
	case "workspace_shard":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.WorkspaceShard)
	case "owner_node":
		return sppb.TypeCode_STRING, storetest.StrVal(l.Owner.Node)
	case "owner_epoch":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.Owner.Epoch)
	case "state":
		return sppb.TypeCode_STRING, storetest.StrVal(l.State)
	case "granted":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.Granted)
	case "allocation":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.Allocation)
	case "consumed":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.Consumed)
	case "shortfall_total":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.ShortfallTotal)
	case "door_raised":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.DoorRaised)
	case "returned":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.Returned)
	case "fault_usage":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.FaultUsage)
	case "expiry":
		return sppb.TypeCode_TIMESTAMP, storetest.TimeVal(l.Expiry)
	case "revoked":
		return sppb.TypeCode_BOOL, storetest.BoolVal(l.Revoked)
	case "key_status_version":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.KeyStatusVersion)
	case "commit_version":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.CommitVersion)
	case "applied_seq":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.AppliedSeq)
	case "last_tick":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.LastTick)
	case "audit_osum":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.AuditOsum)
	case "holds_listed_seq":
		return sppb.TypeCode_INT64, nullInt64Val(l.HoldsListedSeq)
	case "audit_fault_seq":
		return sppb.TypeCode_INT64, nullInt64Val(l.AuditFaultSeq)
	case "gap_seq":
		return sppb.TypeCode_INT64, nullInt64Val(l.GapSeq)
	case "fence_time":
		return sppb.TypeCode_TIMESTAMP, nullTimeVal(l.FenceTime)
	case "boundary_seq":
		return sppb.TypeCode_INT64, nullInt64Val(l.BoundarySeq)
	case "boundary_publish_time":
		return sppb.TypeCode_TIMESTAMP, nullTimeVal(l.BoundaryPublishTime)
	case "drained_by":
		return sppb.TypeCode_STRING, nullStrVal(l.DrainedBy)
	case "closed_at":
		return sppb.TypeCode_TIMESTAMP, nullTimeVal(l.ClosedAt)
	case "close_kind":
		return sppb.TypeCode_STRING, nullStrVal(l.CloseKind)
	case "granted_at":
		return sppb.TypeCode_TIMESTAMP, nullTimeVal(l.grantedAt)
	default:
		panic("unexpected lease column: " + name)
	}
}

func (db *fakeCommitDB) streamingRead(req *sppb.ReadRequest, stream sppb.Spanner_StreamingReadServer) error {
	db.mu.Lock()
	var fields []*sppb.StructType_Field
	var rows [][]*structpb.Value
	meta := db.fake.BeginMetadata(req.GetTransaction(), nil)
	st := db.txForLocked(req.GetTransaction(), meta)
	keys := req.GetKeySet().GetKeys()
	switch req.GetTable() {
	case "tr_lease":
		for _, col := range req.GetColumns() {
			tc, _ := leaseCol(Lease{}, col)
			fields = append(fields, storetest.Field(col, tc))
		}
		if len(keys) == 1 && len(keys[0].GetValues()) == 2 {
			ref := LeaseRef{Workspace: keys[0].GetValues()[0].GetStringValue(), LeaseID: keys[0].GetValues()[1].GetStringValue()}
			if fl, ok := st.leases[ref]; ok {
				vals := make([]*structpb.Value, len(req.GetColumns()))
				for i, col := range req.GetColumns() {
					_, vals[i] = leaseCol(fl.lease, col)
				}
				rows = append(rows, vals)
			}
		}
	case "tr_fastpath_member":
		fields = []*sppb.StructType_Field{
			storetest.Field("state", sppb.TypeCode_STRING),
			storetest.Field("epoch", sppb.TypeCode_INT64),
		}
		if len(keys) == 1 && len(keys[0].GetValues()) == 1 {
			if epoch, ok := db.members[keys[0].GetValues()[0].GetStringValue()]; ok {
				rows = append(rows, []*structpb.Value{storetest.StrVal(Serving), storetest.Int64Val(epoch)})
			}
		}
	case "tr_fastpath_workspace":
		fields = []*sppb.StructType_Field{storetest.Field("enabled", sppb.TypeCode_BOOL)}
		if len(keys) == 1 && len(keys[0].GetValues()) == 1 {
			if on, ok := db.enabled[keys[0].GetValues()[0].GetStringValue()]; ok {
				rows = append(rows, []*structpb.Value{storetest.BoolVal(on)})
			}
		}
	}
	meta.RowType = &sppb.StructType{Fields: fields}
	db.mu.Unlock()
	return storetest.SendRows(stream, meta, rows, nil)
}

func paramStr(req *sppb.ExecuteSqlRequest, name string) string {
	return req.GetParams().GetFields()[name].GetStringValue()
}

func paramInt64(req *sppb.ExecuteSqlRequest, name string) int64 {
	v, err := strconv.ParseInt(req.GetParams().GetFields()[name].GetStringValue(), 10, 64)
	if err != nil {
		panic(fmt.Sprintf("param %s=%q: %v", name, req.GetParams().GetFields()[name].GetStringValue(), err))
	}
	return v
}

func (db *fakeCommitDB) executeStreamingSQL(req *sppb.ExecuteSqlRequest, stream sppb.Spanner_ExecuteStreamingSqlServer) error {
	sql := strings.TrimSpace(req.GetSql())
	db.mu.Lock()
	meta := db.fake.BeginMetadata(req.GetTransaction(), nil)
	st := db.txForLocked(req.GetTransaction(), meta)
	var fields []*sppb.StructType_Field
	var rows [][]*structpb.Value
	var dmlRows *int64

	switch {
	case strings.Contains(sql, "SELECT COALESCE(@age_now, CURRENT_TIMESTAMP())"):
		fields = []*sppb.StructType_Field{storetest.Field("now", sppb.TypeCode_TIMESTAMP)}
		rows = append(rows, []*structpb.Value{storetest.TimeVal(time.Date(2026, 10, 8, 12, 0, 0, 0, time.UTC))})
	case strings.Contains(sql, "FROM tr_lease_donor"):
		withConsumed := strings.Contains(sql, "consumed")
		fields = []*sppb.StructType_Field{
			storetest.Field("credit_shard", sppb.TypeCode_INT64),
			storetest.Field("allocation", sppb.TypeCode_INT64),
		}
		if withConsumed {
			fields = append(fields, storetest.Field("consumed", sppb.TypeCode_INT64))
		}
		ref := LeaseRef{Workspace: paramStr(req, "w"), LeaseID: paramStr(req, "l")}
		if fl, ok := st.leases[ref]; ok {
			for _, d := range fl.donors {
				r := []*structpb.Value{storetest.Int64Val(d.Shard), storetest.Int64Val(d.Allocation)}
				if withConsumed {
					r = append(r, storetest.Int64Val(d.Consumed))
				}
				rows = append(rows, r)
			}
		}
	case strings.Contains(sql, "FROM tr_credit_balance"):
		fields = []*sppb.StructType_Field{
			storetest.Field("shard", sppb.TypeCode_INT64),
			storetest.Field("headroom", sppb.TypeCode_INT64),
			storetest.Field("in_debt", sppb.TypeCode_BOOL),
			storetest.Field("trust_tier", sppb.TypeCode_INT64),
			storetest.Field("latched", sppb.TypeCode_BOOL),
			storetest.ArrayField("billing_pause_causes", sppb.TypeCode_STRING),
		}
		for _, c := range st.credits[paramStr(req, "w")] {
			rows = append(rows, []*structpb.Value{
				storetest.Int64Val(c.shard),
				storetest.Int64Val(c.credits - c.usage - c.reserved),
				storetest.BoolVal(c.marked),
				storetest.Int64Val(3),
				storetest.BoolVal(false),
				storetest.ListVal(),
			})
		}
	case strings.HasPrefix(sql, "UPDATE tr_lease"):
		fields = []*sppb.StructType_Field{
			storetest.Field("state", sppb.TypeCode_STRING),
			storetest.Field("commit_version", sppb.TypeCode_INT64),
		}
		st.counts.leaseUpdates++
		n := int64(1)
		if db.leaseUpdateRows != nil {
			n = int64(*db.leaseUpdateRows)
		}
		dmlRows = &n
		ref := LeaseRef{Workspace: paramStr(req, "w"), LeaseID: paramStr(req, "l")}
		leaseCols := 25 // 13 SET + 10 default + 2 PK
		if strings.Contains(sql, "revoked = TRUE") {
			leaseCols = 26 // + revoked
		}
		if n > 0 {
			st.counts.dmlRowBytes += int(n) * leaseCols * (len(ref.Workspace) + len(ref.LeaseID))
		}
		if fl, ok := st.leases[ref]; ok && n == 1 {
			fl.lease.CommitVersion++
			rows = append(rows, []*structpb.Value{storetest.StrVal(fl.lease.State), storetest.Int64Val(fl.lease.CommitVersion)})
		}
	case strings.HasPrefix(sql, "UPDATE tr_credit_balance"):
		fields = []*sppb.StructType_Field{storetest.Field("headroom", sppb.TypeCode_INT64)}
		st.counts.creditAggUpdates++
		n := int64(1)
		if db.creditAggRows != nil {
			n = int64(*db.creditAggRows)
		}
		dmlRows = &n
		if n == 1 {
			ws := paramStr(req, "w")
			st.counts.dmlRowBytes += 12*len(ws) + 1024
			sh := paramInt64(req, "shard")
			dr, du := paramInt64(req, "r"), paramInt64(req, "u")
			if c := findCredit(st.credits[ws], sh); c != nil {
				c.reserved += dr
				c.usage += du
				rows = append(rows, []*structpb.Value{storetest.Int64Val(c.credits - c.usage - c.reserved)})
			} else {
				rows = append(rows, []*structpb.Value{storetest.Int64Val(0)})
			}
		}
	case strings.Contains(sql, "FROM tr_lease_hold") && strings.Contains(sql, "COUNT(*)"):
		fields = []*sppb.StructType_Field{
			storetest.Field("holds", sppb.TypeCode_INT64),
			storetest.Field("beyond", sppb.TypeCode_INT64),
			storetest.Field("pending", sppb.TypeCode_INT64),
		}
		rows = append(rows, []*structpb.Value{storetest.Int64Val(0), storetest.Int64Val(0), storetest.Int64Val(0)})
	case strings.Contains(sql, "FROM tr_lease_winners"):
		fields = []*sppb.StructType_Field{
			storetest.Field("commit_version", sppb.TypeCode_INT64),
			storetest.Field("pack", sppb.TypeCode_BYTES),
			storetest.Field("winner_count", sppb.TypeCode_INT64),
			storetest.Field("work_done_at", sppb.TypeCode_TIMESTAMP),
		}
	case strings.Contains(sql, "FROM tr_lease_drain"):
		fields = []*sppb.StructType_Field{storetest.Field("authorization_id", sppb.TypeCode_STRING)}
	}
	meta.RowType = &sppb.StructType{Fields: fields}
	db.mu.Unlock()
	return storetest.SendRows(stream, meta, rows, dmlRows)
}

func (db *fakeCommitDB) executeSQL(_ context.Context, req *sppb.ExecuteSqlRequest) (*sppb.ResultSet, error) {
	sql := strings.TrimSpace(req.GetSql())
	db.mu.Lock()
	meta := db.fake.BeginMetadata(req.GetTransaction(), nil)
	st := db.txForLocked(req.GetTransaction(), meta)
	n := int64(1)
	switch {
	case strings.HasPrefix(sql, "UPDATE tr_lease_donor"):
		st.counts.donorUpdates++
		if db.donorUpdateRows != nil {
			n = *db.donorUpdateRows
		}
		if n > 0 {
			ws := paramStr(req, "w")
			l := paramStr(req, "l")
			st.counts.dmlRowBytes += int(n) * (6*(len(ws)+len(l)) + 320)
		}
	case strings.Contains(sql, "SET total_credits = total_credits + @delta"):
		ws := paramStr(req, "w")
		st.counts.dmlRowBytes += 12*len(ws) + 1024
		sh := paramInt64(req, "shard")
		delta := paramInt64(req, "delta")
		if c := findCredit(st.credits[ws], sh); c != nil {
			c.credits += delta
		}
		if st.inRelease[ws] {
			st.counts.creditReleaseRows++
		} else {
			st.counts.creditSquareRows++
		}
	case strings.Contains(sql, "SET in_debt = @marked"):
		ws := paramStr(req, "w")
		marked := req.GetParams().GetFields()["marked"].GetBoolValue()
		count := paramInt64(req, "n")
		for _, c := range st.credits[ws] {
			if c.shard >= 0 && c.shard < count {
				c.marked = marked
			}
		}
		n = count
		st.counts.dmlRowBytes += int(count) * (12*len(ws) + 1024)
		if st.inRelease[ws] {
			st.counts.creditReleaseSweeps++
			st.counts.creditReleaseRows += int(count)
		} else {
			st.counts.creditSquareRows += int(count)
		}
	case strings.Contains(sql, "SET reserved = reserved - @x"):
		ws := paramStr(req, "w")
		st.inRelease[ws] = true
		sh := paramInt64(req, "shard")
		x := paramInt64(req, "x")
		if c := findCredit(st.credits[ws], sh); c != nil {
			c.reserved -= x
		}
		st.counts.creditReleaseUpdates++
		st.counts.creditReleaseRows++
		if db.creditReleaseRows != nil {
			n = *db.creditReleaseRows
		}
		if n > 0 {
			st.counts.dmlRowBytes += int(n) * (12*len(ws) + 1024)
		}
	}
	db.mu.Unlock()
	return storetest.DMLResult(n, meta), nil
}

func (db *fakeCommitDB) commit(_ context.Context, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
	db.mu.Lock()
	if st, ok := db.txs[string(req.GetTransactionId())]; ok {
		db.leases = st.leases
		db.credits = st.credits
		db.lastCounts = st.counts
		delete(db.txs, string(req.GetTransactionId()))
	}
	db.mu.Unlock()
	return &sppb.CommitResponse{CommitTimestamp: timestamppb.New(time.Now().UTC())}, nil
}

func (db *fakeCommitDB) rollback(_ context.Context, req *sppb.RollbackRequest) error {
	db.mu.Lock()
	delete(db.txs, string(req.GetTransactionId()))
	db.mu.Unlock()
	return nil
}

func findCredit(rows []*fakeCredit, shard int64) *fakeCredit {
	for _, r := range rows {
		if r.shard == shard {
			return r
		}
	}
	return nil
}

func makePackWinners(t *testing.T, count, targetBytes int) []Winner {
	t.Helper()
	ws := make([]Winner, count)
	for i := range ws {
		ws[i] = Winner{
			AuthorizationID: fmt.Sprintf("a%d", i),
			Kind:            "settle",
			Charge:          0,
			RecordID:        fmt.Sprintf("r%d", i),
		}
	}
	ws[0].Work = json.RawMessage(`{"p":""}`)
	base, err := marshalPack(ws)
	if err != nil {
		t.Fatal(err)
	}
	pad := targetBytes - len(base)
	if pad < 0 {
		t.Fatalf("target %d smaller than base pack %d", targetBytes, len(base))
	}
	ws[0].Work = json.RawMessage(`{"p":"` + strings.Repeat("x", pad) + `"}`)
	got, err := marshalPack(ws)
	if err != nil || len(got) != targetBytes {
		t.Fatalf("got pack len %d, want %d (err=%v)", len(got), targetBytes, err)
	}
	return ws
}

func TestPackMarshalFormula(t *testing.T) {
	for name, ws := range map[string][]Winner{"nil": nil, "empty": {}} {
		body, err := marshalPack(ws)
		if err != nil || len(body) != 20 || string(body) != `{"v":1,"winners":[]}` {
			t.Fatalf("%s: got %q (%d) err=%v", name, body, len(body), err)
		}
	}
	reapWork := json.RawMessage(`{"v":1,"digest":"abc","money":{"charge":0,"est":1}}`)
	for _, n := range []int{1, 2, 10} {
		ws := make([]Winner, n)
		sum := 0
		for i := range ws {
			ws[i] = Winner{
				AuthorizationID: fmt.Sprintf("auth-%d", i),
				Kind:            "reap",
				Charge:          int64(i),
				FromDrain:       i%2 == 0,
				RecordID:        fmt.Sprintf("rec-%d", i),
				Work:            reapWork,
			}
			if i == n-1 {
				ws[i].Charge = math.MaxInt64
			}
			b, err := json.Marshal(ws[i])
			if err != nil {
				t.Fatal(err)
			}
			sum += len(b)
		}
		body, err := marshalPack(ws)
		if err != nil {
			t.Fatal(err)
		}
		if want := 20 + sum + (n - 1); len(body) != want {
			t.Fatalf("n=%d: len=%d, want %d", n, len(body), want)
		}
	}
}

func TestSaturatingArithmeticAndEstimatorExamples(t *testing.T) {
	for _, c := range []struct{ a, b, want int }{
		{0, 0, 0},
		{0, 42, 42},
		{42, 0, 42},
		{0, math.MaxInt, math.MaxInt},
		{math.MaxInt, 0, math.MaxInt},
		{math.MaxInt - 1, 1, math.MaxInt},
		{math.MaxInt - 1, 2, math.MaxInt},
		{math.MaxInt, 1, math.MaxInt},
		{math.MaxInt, math.MaxInt, math.MaxInt},
	} {
		if got := SatAdd(c.a, c.b); got != c.want {
			t.Errorf("SatAdd(%d, %d) = %d, want %d", c.a, c.b, got, c.want)
		}
	}
	for _, c := range []struct{ a, b, want int }{
		{0, math.MaxInt, 0},
		{math.MaxInt, 0, 0},
		{-1, 5, 0},
		{5, -1, 0},
		{-1, -1, 0},
		{3, 4, 12},
		{math.MaxInt, 1, math.MaxInt},
		{math.MaxInt, 2, math.MaxInt},
	} {
		if got := satMul(c.a, c.b); got != c.want {
			t.Errorf("satMul(%d, %d) = %d, want %d", c.a, c.b, got, c.want)
		}
	}
	for _, c := range []struct{ n, want int }{
		{0, 0},
		{-1, 0},
		{1, 4},
		{3, 4},
		{4, 8},
		{20, 28},
		{math.MaxInt, math.MaxInt},
	} {
		if got := b64Len(c.n); got != c.want {
			t.Errorf("b64Len(%d) = %d, want %d", c.n, got, c.want)
		}
	}
	if got := (LocalError{}).Error(); got != "store: local error" {
		t.Fatalf("zero LocalError.Error() = %q", got)
	}
	if (LocalError{}).Unwrap() != nil {
		t.Fatal("zero LocalError.Unwrap() != nil")
	}

	ws64 := strings.Repeat("w", 64)
	ws256 := strings.Repeat("\U0001F600", 64)
	l32 := strings.Repeat("l", 32)
	r64 := CommitRequest{Ref: LeaseRef{ws64, l32}, DropChunks: true}
	if got := r64.WriteMutations(); got != 39 {
		t.Fatalf("ws64 DropChunks mut = %d, want 39", got)
	}
	if got := r64.WriteBytes(20); got != 12_508 || r64.WriteBytes(-1) != 12_508 {
		t.Fatalf("ws64 DropChunks bytes = %d (auto %d), want 12508", got, r64.WriteBytes(-1))
	}
	r256 := CommitRequest{Ref: LeaseRef{ws256, l32}, DropChunks: true}
	if got := r256.WriteBytes(20); got != 13_276 {
		t.Fatalf("ws256 DropChunks bytes = %d, want 13276", got)
	}
	rNoDrop := CommitRequest{Ref: LeaseRef{ws64, l32}}
	if got := rNoDrop.WriteMutations(); got != 38 {
		t.Fatalf("no DropChunks mut = %d, want 38", got)
	}

	rBook := r64
	rBook.Money = []MoneyOp{Book(1, 0), Book(2, 0)}
	if got := rBook.WriteMutations() - 39; got != 2_560 {
		t.Fatalf("book mut delta = %d, want 2560", got)
	}
	if got := rBook.WriteBytes(20) - 12_508; got != 917_504 {
		t.Fatalf("book byte delta = %d, want 917504", got)
	}
	rRet1 := r64
	rRet1.Money = []MoneyOp{Return(1)}
	if got := rRet1.WriteMutations() - 39; got != 5_312 {
		t.Fatalf("first return mut delta = %d, want 5312", got)
	}
	if got := rRet1.WriteBytes(20) - 12_508; got != 1_966_080 {
		t.Fatalf("first return byte delta = %d, want 1966080", got)
	}
	rRet2 := r64
	rRet2.Money = []MoneyOp{Return(1), Return(2)}
	if got := rRet2.WriteMutations() - rRet1.WriteMutations(); got != 33 {
		t.Fatalf("second return mut delta = %d, want 33", got)
	}
	if got := rRet2.WriteBytes(20) - rRet1.WriteBytes(20); got != 12_288 {
		t.Fatalf("second return byte delta = %d, want 12288", got)
	}
	rBoth := r64
	rBoth.Money = []MoneyOp{Book(1, 0), Return(1)}
	if got := rBoth.WriteMutations() - 39; got != 384+2_176+4_928 {
		t.Fatalf("book+return mut delta = %d, want %d", got, 384+2_176+4_928)
	}

	// Verify exported per-item helpers compose identically to CommitRequest methods.
	ref := LeaseRef{ws64, l32}
	h := hold(strings.Repeat("a", 64), 10)
	h.SnapshotHash = make([]byte, 32)
	h.SnapshotUsage = make([]byte, 1077)
	h.ReapBasis = make([]byte, 100)
	h.Boot = make([]byte, 1024)
	ws := []Winner{{AuthorizationID: "w1", Kind: "settle", Charge: 5, RecordID: "r1"}}
	packBody, err := marshalPack(ws)
	if err != nil {
		t.Fatal(err)
	}
	full := CommitRequest{
		Ref:        ref,
		DropChunks: true,
		PutHolds:   []HoldRow{h},
		Winners:    ws,
		PutChunks:  []Chunk{{Seq: 1, Holds: make([]byte, 55)}},
		Money:      []MoneyOp{Book(5, 0), Return(1)},
	}
	composedBytes := satSum(
		LeaseBaseWriteBytes(ref),
		PackWriteBytes(ref, len(packBody)),
		HoldWriteBytes(ref, h.AuthorizationID, len(h.SnapshotHash), len(h.SnapshotUsage), len(h.ReapBasis), len(h.Boot)),
		HoldDeleteWriteBytes(ref, "w1"),
		DropChunksWriteBytes(ref),
		ChunkWriteBytes(ref, 55),
		MoneyWriteBytes(ref, true, 1),
	)
	if got := full.WriteBytes(-1); got != composedBytes {
		t.Fatalf("WriteBytes = %d, composed = %d", got, composedBytes)
	}
	if got := full.BufferedWriteBytes(-1); got != full.BufferedWriteBytes(len(packBody)) {
		t.Fatalf("BufferedWriteBytes(-1) = %d, want %d", got, full.BufferedWriteBytes(len(packBody)))
	}
	composedMut := LeaseBaseWriteMutations + HoldWriteMutations + HoldDeleteWriteMutations +
		DropChunksWriteMutations + ChunkWriteMutations + MoneyWriteMutations(true, 1)
	if got := full.WriteMutations(); got != composedMut {
		t.Fatalf("WriteMutations = %d, composed = %d", got, composedMut)
	}

	// Unmarshalable Winner.Work fails closed to math.MaxInt when packBytes < 0.
	bad := CommitRequest{Ref: ref, Winners: []Winner{{AuthorizationID: "a1", Kind: "refund", RecordID: "r1", Work: json.RawMessage("{")}}}
	if bad.WriteBytes(-1) != math.MaxInt || bad.BufferedWriteBytes(-1) != math.MaxInt {
		t.Fatalf("bad pack did not saturate to MaxInt: %d %d", bad.WriteBytes(-1), bad.BufferedWriteBytes(-1))
	}
	if MoneyWriteBytes(ref, true, math.MaxInt) != math.MaxInt || MoneyWriteMutations(true, math.MaxInt) != math.MaxInt {
		t.Fatal("MoneyWrite* did not saturate on MaxInt returnOps")
	}
}

func TestCommitWireSizeAndTags(t *testing.T) {
	ctx := context.Background()
	fake, client := storetest.StartFakeSpanner(t)
	db := newFakeCommitDB(fake)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	commitTS := time.Date(2026, 10, 8, 15, 30, 0, 123_456_789, time.UTC)
	fake.Configure(func(h *storetest.FakeHandlers) {
		orig := h.Commit
		h.Commit = func(ctx context.Context, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
			resp, err := orig(ctx, req)
			if err != nil {
				return nil, err
			}
			resp.CommitTimestamp = timestamppb.New(commitTS)
			return resp, nil
		}
	})

	ws64 := strings.Repeat("w", 64)
	ws256 := strings.Repeat("\U0001F600", 64)
	l32 := strings.Repeat("l", 32)
	nano := time.Date(2026, 12, 31, 23, 59, 59, 999_999_999, time.UTC)
	smallBasis := []byte("basis")
	basis782k := bytes.Repeat([]byte("b"), 782_109)
	basis1M := bytes.Repeat([]byte("m"), 1<<20)
	wrappedUsage := maxWrappedUsage(t)
	chunk1M := bytes.Repeat([]byte("c"), 1<<20)

	makeHolds := func(n int, basis, usage []byte) []HoldRow {
		out := make([]HoldRow, n)
		for i := range out {
			h := HoldRow{
				AuthorizationID: fmt.Sprintf("a-%060d", i),
				Estimate:        100,
				Deadline:        nano,
				Listed:          true,
				ReapBasis:       basis,
				SnapshotUsage:   usage,
			}
			if basis != nil || usage != nil {
				h.SnapshotSeq = spanner.NullInt64{Int64: 1, Valid: true}
				h.RunningCharge = spanner.NullInt64{Int64: 0, Valid: true}
				h.SnapshotOwnerSeq = spanner.NullInt64{Int64: 1, Valid: true}
			}
			out[i] = h
		}
		return out
	}

	runFixture := func(t *testing.T, state string, reqs []CommitRequest) {
		t.Helper()
		fake.Reset()
		db.mu.Lock()
		db.leases = map[LeaseRef]*fakeLease{}
		db.credits = map[string][]*fakeCredit{}
		db.mu.Unlock()
		for _, r := range reqs {
			fl := db.addLease(r.Ref, state, []int64{0}, math.MaxInt64/2, 0)
			fl.lease.CommitVersion = r.ReadVersion
		}
		got, ts, err := s.Commit(ctx, reqs)
		if err != nil {
			t.Fatalf("Commit failed: %v", err)
		}
		if len(got) != len(reqs) || !ts.Equal(commitTS) {
			t.Fatalf("got len=%d ts=%v, want len=%d ts=%v", len(got), ts, len(reqs), commitTS)
		}
		commits := fake.Commits()
		if len(commits) != 1 {
			t.Fatalf("expected 1 Commit RPC, got %d", len(commits))
		}
		creq := commits[0]
		if !creq.GetReturnCommitStats() {
			t.Fatal("ReturnCommitStats is false")
		}
		if tagGot := creq.GetRequestOptions().GetTransactionTag(); tagGot != "fastpath-commit-v2" {
			t.Fatalf("TransactionTag = %q, want %q", tagGot, "fastpath-commit-v2")
		}
		reads := fake.Reads()
		if len(reads) != len(reqs) {
			t.Fatalf("expected %d StreamingRead RPCs, got %d", len(reqs), len(reads))
		}
		for _, rr := range reads {
			if rr.GetTable() != "tr_lease" {
				continue
			}
			if rt := rr.GetRequestOptions().GetRequestTag(); rt != "fastpath-commit" {
				t.Fatalf("StreamingRead RequestTag = %q, want %q", rt, "fastpath-commit")
			}
			if !slices.Equal(rr.GetColumns(), commitLeaseColumns) {
				t.Fatalf("StreamingRead columns = %v, want %v", rr.GetColumns(), commitLeaseColumns)
			}
			if slices.Contains(rr.GetColumns(), "expiry") || slices.Contains(rr.GetColumns(), "revoked") {
				t.Fatalf("StreamingRead read forbidden renewal column: %v", rr.GetColumns())
			}
		}
		for _, sq := range fake.StreamingSQLs() {
			if strings.HasPrefix(strings.TrimSpace(sq.GetSql()), "UPDATE tr_lease") {
				if rt := sq.GetRequestOptions().GetRequestTag(); rt != "fastpath-commit" {
					t.Fatalf("UPDATE tr_lease RequestTag = %q, want %q", rt, "fastpath-commit")
				}
			}
		}
		var sumBuf, sumWrite int
		for _, r := range reqs {
			body, err := marshalPack(r.Winners)
			if err != nil {
				t.Fatal(err)
			}
			sumBuf = SatAdd(sumBuf, r.BufferedWriteBytes(len(body)))
			sumWrite = SatAdd(sumWrite, r.WriteBytes(len(body)))
		}
		wire := proto.Size(creq)
		if wire > sumBuf+1024 {
			t.Fatalf("proto.Size=%d > sum(BufferedWriteBytes)+1024=%d", wire, sumBuf+1024)
		}
		if sumBuf+1024 > sumWrite {
			t.Fatalf("sum(BufferedWriteBytes)+1024=%d > sum(WriteBytes)=%d", sumBuf+1024, sumWrite)
		}
	}

	t.Run("100 holds", func(t *testing.T) {
		runFixture(t, "open", []CommitRequest{{Ref: LeaseRef{ws64, l32}, AppliedSeq: 1, PutHolds: makeHolds(100, smallBasis, nil)}})
	})
	t.Run("3331 holds", func(t *testing.T) {
		runFixture(t, "open", []CommitRequest{{Ref: LeaseRef{ws64, l32}, AppliedSeq: 1, PutHolds: makeHolds(3331, smallBasis, nil)}})
	})
	t.Run("64 holds at 782109 B basis", func(t *testing.T) {
		runFixture(t, "open", []CommitRequest{{Ref: LeaseRef{ws64, l32}, AppliedSeq: 1, PutHolds: makeHolds(64, basis782k, nil)}})
	})
	t.Run("1 hold at 1 MiB basis", func(t *testing.T) {
		runFixture(t, "open", []CommitRequest{{Ref: LeaseRef{ws64, l32}, AppliedSeq: 1, PutHolds: makeHolds(1, basis1M, nil)}})
	})
	t.Run("1077 B wrapped usage", func(t *testing.T) {
		runFixture(t, "open", []CommitRequest{{Ref: LeaseRef{ws64, l32}, AppliedSeq: 1, PutHolds: makeHolds(1, smallBasis, wrappedUsage)}})
	})
	t.Run("4 MiB multi-winner pack", func(t *testing.T) {
		runFixture(t, "open", []CommitRequest{{Ref: LeaseRef{ws64, l32}, AppliedSeq: 1, Winners: makePackWinners(t, 2, MaxPackBytes)}})
	})
	t.Run("10 MiB single-winner pack", func(t *testing.T) {
		runFixture(t, "open", []CommitRequest{{Ref: LeaseRef{ws64, l32}, AppliedSeq: 1, Winners: makePackWinners(t, 1, MaxPackCellBytes)}})
	})
	t.Run("1 MiB chunk", func(t *testing.T) {
		runFixture(t, "open", []CommitRequest{{Ref: LeaseRef{ws64, l32}, AppliedSeq: 1, PutChunks: []Chunk{{Seq: 1, Holds: chunk1M}}}})
	})
	t.Run("256 B non-ASCII workspace", func(t *testing.T) {
		runFixture(t, "open", []CommitRequest{{Ref: LeaseRef{ws256, l32}, AppliedSeq: 1, PutHolds: makeHolds(2, smallBasis, wrappedUsage)}})
	})
	t.Run("DropChunks ws=64", func(t *testing.T) {
		runFixture(t, "open", []CommitRequest{{Ref: LeaseRef{ws64, l32}, AppliedSeq: 1, DropChunks: true}})
	})
	t.Run("DropChunks ws=256", func(t *testing.T) {
		runFixture(t, "open", []CommitRequest{{Ref: LeaseRef{ws256, l32}, AppliedSeq: 1, DropChunks: true}})
	})
	t.Run("MaxInt64 scalars and RFC3339Nano", func(t *testing.T) {
		maxHold := HoldRow{
			AuthorizationID:  strings.Repeat("a", 64),
			Estimate:         math.MaxInt64 - 1,
			Ceiling:          spanner.NullInt64{Int64: math.MaxInt64, Valid: true},
			Deadline:         nano,
			Listed:           true,
			SnapshotSeq:      spanner.NullInt64{Int64: math.MaxInt64, Valid: true},
			SnapshotHash:     bytes.Repeat([]byte{0xff}, 32),
			SnapshotUsage:    wrappedUsage,
			RunningCharge:    spanner.NullInt64{Int64: math.MaxInt64, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: math.MaxInt64, Valid: true},
			ReapBasis:        smallBasis,
			Boot:             bytes.Repeat([]byte{0xaa}, 1024),
		}
		listed := int64(math.MaxInt64)
		runFixture(t, "draining", []CommitRequest{{
			Ref:            LeaseRef{ws256, l32},
			ReadVersion:    math.MaxInt64 - 1,
			AppliedSeq:     math.MaxInt64,
			LastTick:       math.MaxInt64,
			AuditOsum:      math.MaxInt64,
			PutHolds:       []HoldRow{maxHold},
			Winners:        []Winner{{AuthorizationID: strings.Repeat("z", 64), Kind: "settle", Charge: math.MaxInt64, RecordID: strings.Repeat("r", 64)}},
			Boundary:       &Boundary{S: math.MaxInt64, T: nano},
			HoldsListedSeq: &listed,
			DropChunks:     true,
			PutChunks:      []Chunk{{Seq: math.MaxInt64, Holds: []byte("[]")}},
		}})
	})
	t.Run("multi-lease 64 MiB batch", func(t *testing.T) {
		reqs := make([]CommitRequest, 0, 48)
		sum := 0
		for i := range 60 {
			r := CommitRequest{
				Ref:        LeaseRef{ws64, fmt.Sprintf("lease-%026d", i)},
				AppliedSeq: 1,
				PutHolds:   makeHolds(1, basis1M, nil),
			}
			wb := r.WriteBytes(-1)
			if sum+wb > MaxCommitBytes {
				break
			}
			sum += wb
			reqs = append(reqs, r)
		}
		if len(reqs) < 40 || sum < MaxCommitBytes-2<<20 {
			t.Fatalf("unexpected multi-lease fixture: count=%d sum=%d", len(reqs), sum)
		}
		runFixture(t, "open", reqs)
	})
	fake.Reset()
}

func TestCommitStatSinkAndExecutedReturns(t *testing.T) {
	ctx := context.Background()
	fake, client := storetest.StartFakeSpanner(t)
	db := newFakeCommitDB(fake)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	var nextStats *sppb.CommitResponse_CommitStats
	var abortFirst atomic.Bool
	var failCommitErr error
	var statsMu sync.Mutex
	fake.Configure(func(h *storetest.FakeHandlers) {
		orig := h.Commit
		h.Commit = func(ctx context.Context, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
			statsMu.Lock()
			cerr := failCommitErr
			failCommitErr = nil
			statsMu.Unlock()
			if cerr != nil {
				return nil, cerr
			}
			if abortFirst.CompareAndSwap(true, false) {
				st, _ := status.New(codes.Aborted, "injected retry").WithDetails(&errdetails.RetryInfo{
					RetryDelay: durationpb.New(time.Millisecond),
				})
				return nil, st.Err()
			}
			resp, err := orig(ctx, req)
			if err != nil {
				return nil, err
			}
			statsMu.Lock()
			if nextStats != nil {
				resp.CommitStats = proto.Clone(nextStats).(*sppb.CommitResponse_CommitStats)
			}
			statsMu.Unlock()
			return resp, nil
		}
	})
	setStats := func(st *sppb.CommitResponse_CommitStats) {
		statsMu.Lock()
		nextStats = st
		statsMu.Unlock()
	}

	ws := "ws-stat"
	resetDB := func() {
		db.mu.Lock()
		db.leases = map[LeaseRef]*fakeLease{}
		db.credits = map[string][]*fakeCredit{}
		db.mu.Unlock()
		db.setCreditShards(ws, contiguousShards(MaxCreditShards), 1000)
	}

	// Synchronous invocation, CommitStats populated vs nil, and child context inheritance.
	t.Run("sync and stats presence", func(t *testing.T) {
		resetDB()
		ref := LeaseRef{ws, "l-sync"}
		db.addLease(ref, "open", []int64{0}, 100, 0)
		setStats(&sppb.CommitResponse_CommitStats{MutationCount: 42})
		var calls int
		var got CommitStat
		var returned atomic.Bool
		sctx := WithCommitStatSink(ctx, func(st CommitStat) {
			if returned.Load() {
				t.Error("sink invoked after Store.Commit returned")
			}
			calls++
			got = st
		})
		tctx, cancel := context.WithTimeout(sctx, guard)
		defer cancel()
		req := CommitRequest{Ref: ref, AppliedSeq: 1}
		if _, _, err := s.Commit(tctx, []CommitRequest{req}); err != nil {
			t.Fatal(err)
		}
		returned.Store(true)
		if calls != 1 || got.FirstLease != "l-sync" || got.Committed != 1 || got.Refused != 0 ||
			!got.StatsPresent || got.ActualMutations != 42 || got.EstBytes != req.WriteBytes(20) ||
			got.BufBytes != req.BufferedWriteBytes(20) || got.EstMutations != req.WriteMutations() {
			t.Fatalf("unexpected stat: calls=%d %+v", calls, got)
		}

		setStats(nil)
		calls = 0
		returned.Store(false)
		if _, _, err := s.Commit(sctx, []CommitRequest{{Ref: ref, ReadVersion: 1, AppliedSeq: 2}}); err != nil {
			t.Fatal(err)
		}
		returned.Store(true)
		if calls != 1 || got.StatsPresent || got.ActualMutations != 0 {
			t.Fatalf("nil CommitStats: calls=%d %+v", calls, got)
		}

		// Passing nil clears inherited sink.
		calls = 0
		if _, _, err := s.Commit(WithCommitStatSink(sctx, nil), []CommitRequest{{Ref: ref, ReadVersion: 2, AppliedSeq: 3}}); err != nil {
			t.Fatal(err)
		}
		if calls != 0 {
			t.Fatalf("nil sink override still fired %d times", calls)
		}
	})

	// Wholly refused batch still fires sink with zero sums and maxima.
	t.Run("wholly refused", func(t *testing.T) {
		resetDB()
		for _, id := range []string{"r1", "r2"} {
			fl := db.addLease(LeaseRef{ws, id}, "open", []int64{0}, 100, 0)
			fl.lease.CommitVersion = 5
		}
		setStats(&sppb.CommitResponse_CommitStats{MutationCount: 7})
		var calls int
		var got CommitStat
		sctx := WithCommitStatSink(ctx, func(st CommitStat) { calls++; got = st })
		listed := int64(1)
		reqs := []CommitRequest{
			{Ref: LeaseRef{ws, "r1"}, ReadVersion: 0, AppliedSeq: 1, HoldsListedSeq: &listed, PutHolds: []HoldRow{hold("a1", 5)},
				Winners: []Winner{{AuthorizationID: "w1", Kind: "settle", Charge: 5, RecordID: "x1"}}, Money: []MoneyOp{Return(1)}},
			{Ref: LeaseRef{ws, "r2"}, ReadVersion: 0, AppliedSeq: 1, Money: []MoneyOp{Return(1)}},
		}
		res, _, err := s.Commit(sctx, reqs)
		if err != nil || len(res) != 2 || res[0].Refused != RefusedVersion || res[1].Refused != RefusedVersion {
			t.Fatalf("wholly refused: %+v %v", res, err)
		}
		want := CommitStat{Refused: 2, StatsPresent: true, ActualMutations: 7}
		if calls != 1 || got != want {
			t.Fatalf("calls=%d got=%+v want=%+v", calls, got, want)
		}
	})

	// Mixed committed and refused leases: refused sibling excluded from all sums/maxima.
	t.Run("mixed committed and refused", func(t *testing.T) {
		resetDB()
		refused := db.addLease(LeaseRef{ws, "l-refused"}, "open", []int64{0}, 100, 0)
		refused.lease.CommitVersion = 9
		db.addLease(LeaseRef{ws, "l-a"}, "open", []int64{0}, 100, 0)
		db.addLease(LeaseRef{ws, "l-b"}, "open", []int64{0}, 100, 0)
		db.addLease(LeaseRef{ws, "l-c"}, "open", []int64{0}, 100, 0)
		setStats(&sppb.CommitResponse_CommitStats{MutationCount: 99})
		listed := int64(2)
		manyHolds := make([]HoldRow, 5)
		for i := range manyHolds {
			manyHolds[i] = hold(fmt.Sprintf("h%d", i), 1)
		}
		reqRefused := CommitRequest{Ref: LeaseRef{ws, "l-refused"}, ReadVersion: 0, AppliedSeq: 1, HoldsListedSeq: &listed,
			PutHolds: manyHolds, Winners: []Winner{{AuthorizationID: "wr", Kind: "settle", Charge: 10, RecordID: "rr"}},
			Money: []MoneyOp{Return(1), Return(1), Return(1), Return(1), Return(1), Return(1), Return(1), Return(1), Return(1), Return(1)}}
		reqA := CommitRequest{Ref: LeaseRef{ws, "l-a"}, AppliedSeq: 1, PutHolds: manyHolds, // HoldsListedSeq nil -> ignored for MaxManifestHolds
			Winners: []Winner{
				{AuthorizationID: "wa1", Kind: "refund", Charge: 0, RecordID: "ra1"},
				{AuthorizationID: "wa2", Kind: "settle", Charge: 5, RecordID: "ra2"},
			}}
		reqB := CommitRequest{Ref: LeaseRef{ws, "l-b"}, AppliedSeq: 1, HoldsListedSeq: &listed} // final checkpoint with 0 holds
		reqC := CommitRequest{Ref: LeaseRef{ws, "l-c"}, AppliedSeq: 1, HoldsListedSeq: &listed, PutHolds: manyHolds[:3],
			Winners: []Winner{
				{AuthorizationID: "wc1", Kind: "settle", Charge: 1, RecordID: "rc1"},
				{AuthorizationID: "wc2", Kind: "reap", Charge: 2, RecordID: "rc2"},
			}}
		var got CommitStat
		sctx := WithCommitStatSink(ctx, func(st CommitStat) { got = st })
		if _, _, err := s.Commit(sctx, []CommitRequest{reqRefused, reqA, reqB, reqC}); err != nil {
			t.Fatal(err)
		}
		wantEst := reqA.WriteBytes(-1) + reqB.WriteBytes(-1) + reqC.WriteBytes(-1)
		wantBuf := reqA.BufferedWriteBytes(-1) + reqB.BufferedWriteBytes(-1) + reqC.BufferedWriteBytes(-1)
		wantMut := reqA.WriteMutations() + reqB.WriteMutations() + reqC.WriteMutations()
		if got.FirstLease != "l-a" || got.Committed != 3 || got.Refused != 1 ||
			got.EstBytes != wantEst || got.BufBytes != wantBuf || got.EstMutations != wantMut ||
			got.MaxManifestHolds != 3 || got.ChargedWinners != 3 || got.ExecutedReturns != 0 {
			t.Fatalf("mixed stat: %+v", got)
		}

		// Final checkpoint with 0 holds reports MaxManifestHolds == 0.
		resetDB()
		db.addLease(LeaseRef{ws, "l-final"}, "open", []int64{0}, 10, 0)
		if _, _, err := s.Commit(sctx, []CommitRequest{{Ref: LeaseRef{ws, "l-final"}, AppliedSeq: 1, HoldsListedSeq: &listed}}); err != nil {
			t.Fatal(err)
		}
		if got.MaxManifestHolds != 0 {
			t.Fatalf("final checkpoint MaxManifestHolds = %d, want 0", got.MaxManifestHolds)
		}
	})

	// Sink does not fire on pre-tx or in-tx error.
	t.Run("no sink on error", func(t *testing.T) {
		resetDB()
		calls := 0
		sctx := WithCommitStatSink(ctx, func(CommitStat) { calls++ })
		if _, _, err := s.Commit(sctx, []CommitRequest{{Ref: LeaseRef{ws, "bad"}, Winners: makePackWinners(t, 2, MaxPackBytes+1)}}); err == nil {
			t.Fatal("expected pre-tx error")
		}
		db.addLease(LeaseRef{ws, "empty-donors"}, "open", nil, 0, 0)
		if _, _, err := s.Commit(sctx, []CommitRequest{{Ref: LeaseRef{ws, "empty-donors"}}}); err == nil {
			t.Fatal("expected in-tx error")
		}
		db.addLease(LeaseRef{ws, "rpc-fail"}, "open", []int64{0}, 10, 0)
		statsMu.Lock()
		failCommitErr = status.Error(codes.Internal, "injected commit failure")
		statsMu.Unlock()
		if _, _, err := s.Commit(sctx, []CommitRequest{{Ref: LeaseRef{ws, "rpc-fail"}}}); err == nil {
			t.Fatal("expected commit RPC error")
		}
		if calls != 0 {
			t.Fatalf("sink fired %d times on errors", calls)
		}
	})

	// Executed-return fixtures: 5 effective, 4 effective, 5 rejected checkpoints
	// (including pre-existing AuditFaultSeq), refused sibling, multi-donor (3 & 64),
	// zero returns, and reset on SDK retry.
	t.Run("executed returns", func(t *testing.T) {
		for _, want := range []int{5, 4} {
			resetDB()
			reqs := make([]CommitRequest, want)
			for i := range want {
				ref := LeaseRef{ws, fmt.Sprintf("eff-%d", i)}
				db.addLease(ref, "open", []int64{0}, 100, 0)
				op := Return(5)
				if i%2 == 1 {
					op = Checkpoint(1, 5, 0)
				}
				reqs[i] = CommitRequest{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{op}}
			}
			var got CommitStat
			if _, _, err := s.Commit(WithCommitStatSink(ctx, func(st CommitStat) { got = st }), reqs); err != nil {
				t.Fatal(err)
			}
			if got.ExecutedReturns != want {
				t.Fatalf("want=%d effective returns: got %d", want, got.ExecutedReturns)
			}
		}

		// Five rejected checkpoint returns (one with pre-existing AuditFaultSeq).
		resetDB()
		reqs := make([]CommitRequest, 5)
		wantMut := 0
		for i := range 5 {
			ref := LeaseRef{ws, fmt.Sprintf("rej-%d", i)}
			fl := db.addLease(ref, "open", []int64{0}, 10, 0)
			if i == 0 {
				fl.lease.AuditFaultSeq = spanner.NullInt64{Int64: 1, Valid: true}
			}
			reqs[i] = CommitRequest{Ref: ref, AppliedSeq: 2, Money: []MoneyOp{Checkpoint(2, 11, 0)}}
			wantMut += reqs[i].WriteMutations()
		}
		var got CommitStat
		res, _, err := s.Commit(WithCommitStatSink(ctx, func(st CommitStat) { got = st }), reqs)
		if err != nil {
			t.Fatal(err)
		}
		if res[0].AuditFault != nil || res[1].AuditFault == nil {
			t.Fatalf("fault suppression mismatch: r0=%v r1=%v", res[0].AuditFault, res[1].AuditFault)
		}
		if got.ExecutedReturns != 0 || got.EstMutations != wantMut {
			t.Fatalf("rejected checkpoints: executed=%d estMut=%d wantEstMut=%d", got.ExecutedReturns, got.EstMutations, wantMut)
		}

		// Refused sibling with 10 positive returns beside 2 accepted leases.
		resetDB()
		stale := db.addLease(LeaseRef{ws, "stale"}, "open", []int64{0}, 100, 0)
		stale.lease.CommitVersion = 3
		db.addLease(LeaseRef{ws, "ok1"}, "open", []int64{0}, 100, 0)
		db.addLease(LeaseRef{ws, "ok2"}, "open", []int64{0}, 100, 0)
		ten := make([]MoneyOp, 10)
		for i := range ten {
			ten[i] = Return(1)
		}
		if _, _, err := s.Commit(WithCommitStatSink(ctx, func(st CommitStat) { got = st }), []CommitRequest{
			{Ref: LeaseRef{ws, "stale"}, ReadVersion: 0, AppliedSeq: 1, Money: ten},
			{Ref: LeaseRef{ws, "ok1"}, AppliedSeq: 1, Money: []MoneyOp{Return(1)}},
			{Ref: LeaseRef{ws, "ok2"}, AppliedSeq: 1, Money: []MoneyOp{Checkpoint(1, 1, 0)}},
		}); err != nil {
			t.Fatal(err)
		}
		if got.ExecutedReturns != 2 || got.Refused != 1 || got.Committed != 2 {
			t.Fatalf("refused sibling: %+v", got)
		}

		// One return spanning 3 and 64 donors, plus zero-amount return/checkpoint.
		for _, n := range []int{3, MaxCreditShards} {
			resetDB()
			ref := LeaseRef{ws, fmt.Sprintf("md-%d", n)}
			db.addLease(ref, "open", contiguousShards(n), 1, 0)
			if _, _, err := s.Commit(WithCommitStatSink(ctx, func(st CommitStat) { got = st }), []CommitRequest{
				{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{Return(int64(n)), Return(0), Checkpoint(1, 0, 0)}},
			}); err != nil {
				t.Fatal(err)
			}
			if got.ExecutedReturns != 1 {
				t.Fatalf("n=%d donors: executed=%d, want 1", n, got.ExecutedReturns)
			}
		}

		// SDK retry resets executedReturns and reuses the once-marshalled pack bytes.
		resetDB()
		fake.Reset()
		ref := LeaseRef{ws, "retry"}
		db.addLease(ref, "open", []int64{0}, 100, 0)
		setStats(&sppb.CommitResponse_CommitStats{MutationCount: 50})
		abortFirst.Store(true)
		calls := 0
		if _, _, err := s.Commit(WithCommitStatSink(ctx, func(st CommitStat) { calls++; got = st }), []CommitRequest{
			{
				Ref:        ref,
				AppliedSeq: 1,
				Money:      []MoneyOp{Return(1), Checkpoint(1, 1, 0), Return(1)},
				Winners:    []Winner{{AuthorizationID: "w1", Kind: "refund", RecordID: "r1"}},
			},
		}); err != nil {
			t.Fatal(err)
		}
		if calls != 1 || got.ExecutedReturns != 3 {
			t.Fatalf("retry stat: calls=%d executed=%d, want 1 and 3", calls, got.ExecutedReturns)
		}
		commits := fake.Commits()
		if len(commits) != 2 {
			t.Fatalf("expected 2 Commit RPCs across retry, got %d", len(commits))
		}
		packOf := func(c *sppb.CommitRequest) string {
			for _, m := range c.GetMutations() {
				if ins := m.GetInsert(); ins != nil && ins.GetTable() == "tr_lease_winners" {
					return ins.GetValues()[0].GetValues()[3].GetStringValue()
				}
			}
			return ""
		}
		if p0, p1 := packOf(commits[0]), packOf(commits[1]); p0 == "" || p0 != p1 {
			t.Fatalf("pack bytes differed across retry: %q vs %q", p0, p1)
		}
	})
}

func TestCommitPreTxCeilingsAndDuplicates(t *testing.T) {
	ctx := context.Background()
	fake, client := storetest.StartFakeSpanner(t)
	newFakeCommitDB(fake) // empty DB: entering tx yields RefusedClosed cleanly
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	ws := "ws-ceil"
	basis1M := bytes.Repeat([]byte("m"), 1<<20)
	tinyHolds := func(n int) []HoldRow {
		out := make([]HoldRow, n)
		for i := range out {
			out[i] = hold(fmt.Sprintf("a%d", i), 1)
		}
		return out
	}
	bigHolds := func(n int) []HoldRow {
		out := make([]HoldRow, n)
		for i := range out {
			out[i] = HoldRow{
				AuthorizationID:  fmt.Sprintf("b%d", i),
				Estimate:         1,
				SnapshotSeq:      spanner.NullInt64{Int64: 1, Valid: true},
				RunningCharge:    spanner.NullInt64{Int64: 0, Valid: true},
				SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true},
				ReapBasis:        basis1M,
			}
		}
		return out
	}
	winners := func(n int) []Winner {
		out := make([]Winner, n)
		for i := range out {
			out[i] = Winner{AuthorizationID: fmt.Sprintf("w%d", i), Kind: "refund", RecordID: fmt.Sprintf("r%d", i)}
		}
		return out
	}

	expectPreTxErr := func(name string, reqs []CommitRequest, sentinel error) {
		t.Helper()
		fake.Reset()
		_, _, err := s.Commit(ctx, reqs)
		assertLocalSentinel(t, name, err, sentinel)
		if n := fake.RPCCount(); n != 0 {
			t.Errorf("%s: expected 0 RPCs before tx, got %d", name, n)
		}
	}
	expectEntersTx := func(name string, reqs []CommitRequest) {
		t.Helper()
		fake.Reset()
		res, _, err := s.Commit(ctx, reqs)
		if err != nil {
			t.Fatalf("%s: unexpected error entering tx: %v", name, err)
		}
		if len(res) != len(reqs) || fake.RPCCount() == 0 {
			t.Fatalf("%s: expected tx RPCs, got res=%d rpcs=%d", name, len(res), fake.RPCCount())
		}
	}

	expectEntersTx("2 winners at MaxPackBytes", []CommitRequest{{Ref: LeaseRef{ws, "l1"}, Winners: makePackWinners(t, 2, MaxPackBytes)}})
	expectPreTxErr("2 winners past MaxPackBytes", []CommitRequest{{Ref: LeaseRef{ws, "l1"}, Winners: makePackWinners(t, 2, MaxPackBytes+1)}}, errPackTooLarge)
	expectEntersTx("1 winner at MaxPackBytes+1", []CommitRequest{{Ref: LeaseRef{ws, "l1"}, Winners: makePackWinners(t, 1, MaxPackBytes+1)}})
	expectEntersTx("1 winner at MaxPackCellBytes", []CommitRequest{{Ref: LeaseRef{ws, "l1"}, Winners: makePackWinners(t, 1, MaxPackCellBytes)}})
	expectPreTxErr("1 winner past MaxPackCellBytes", []CommitRequest{{Ref: LeaseRef{ws, "l1"}, Winners: makePackWinners(t, 1, MaxPackCellBytes+1)}}, errPackTooLarge)
	expectPreTxErr("2 winners past MaxPackCellBytes", []CommitRequest{{Ref: LeaseRef{ws, "l1"}, Winners: makePackWinners(t, 2, MaxPackCellBytes+1)}}, errPackTooLarge)

	// Multi-lease byte ceiling (> MaxCommitBytes, mutations <= MaxCommitMutations).
	rBig1 := CommitRequest{Ref: LeaseRef{ws, "b1"}, PutHolds: bigHolds(26)}
	rBig2 := CommitRequest{Ref: LeaseRef{ws, "b2"}, PutHolds: bigHolds(26)}
	if rBig1.WriteBytes(-1)+rBig2.WriteBytes(-1) <= MaxCommitBytes || rBig1.WriteMutations()+rBig2.WriteMutations() > MaxCommitMutations {
		t.Fatalf("bad big-batch fixture: bytes=%d mut=%d", rBig1.WriteBytes(-1)+rBig2.WriteBytes(-1), rBig1.WriteMutations()+rBig2.WriteMutations())
	}
	expectPreTxErr("2 leases past MaxCommitBytes", []CommitRequest{rBig1, rBig2}, errCommitTooLarge)

	// Multi-lease mutation ceiling exact boundary: MaxCommitMutations vs +1.
	rM1 := CommitRequest{Ref: LeaseRef{ws, "m1"}, PutHolds: tinyHolds(1664)} // 38 + 29952 = 29990
	rM2 := CommitRequest{Ref: LeaseRef{ws, "m2"}, PutHolds: tinyHolds(1664)} // 29990; sum = 59980
	rem := MaxCommitMutations - (rM1.WriteMutations() + rM2.WriteMutations())
	rM2Exact := rM2
	rM2Exact.Winners = winners(rem)
	if rM1.WriteMutations()+rM2Exact.WriteMutations() != MaxCommitMutations {
		t.Fatalf("bad exact-mut fixture: %d", rM1.WriteMutations()+rM2Exact.WriteMutations())
	}
	expectEntersTx("2 leases at exact MaxCommitMutations", []CommitRequest{rM1, rM2Exact})
	rM2Over := rM2
	rM2Over.Winners = winners(rem + 1)
	expectPreTxErr("2 leases at MaxCommitMutations+1", []CommitRequest{rM1, rM2Over}, errCommitTooLarge)

	// Duplicate LeaseRef.
	expectPreTxErr("duplicate LeaseRef", []CommitRequest{{Ref: LeaseRef{ws, "dup"}}, {Ref: LeaseRef{ws, "dup"}}}, errDuplicateCommitLease)

	// Solo lease past MaxCommitBytes (bytes only) or MaxCommitMutations (mutations only) is allowed through.
	soloBytes := CommitRequest{Ref: LeaseRef{ws, "solo-b"}, PutHolds: bigHolds(52)}
	if soloBytes.WriteBytes(-1) <= MaxCommitBytes || soloBytes.WriteMutations() > MaxCommitMutations {
		t.Fatalf("bad solo-bytes fixture: bytes=%d mut=%d", soloBytes.WriteBytes(-1), soloBytes.WriteMutations())
	}
	expectEntersTx("solo past MaxCommitBytes", []CommitRequest{soloBytes})
	soloMut := CommitRequest{Ref: LeaseRef{ws, "solo-m"}, PutHolds: tinyHolds(3400)}
	if soloMut.WriteMutations() <= MaxCommitMutations || soloMut.WriteBytes(-1) > MaxCommitBytes {
		t.Fatalf("bad solo-mut fixture: bytes=%d mut=%d", soloMut.WriteBytes(-1), soloMut.WriteMutations())
	}
	expectEntersTx("solo past MaxCommitMutations", []CommitRequest{soloMut})

	// Unmarshalable Winner.Work and Check && Book combinations rejected before tx.
	expectPreTxErr("invalid Winner.Work JSON", []CommitRequest{{Ref: LeaseRef{ws, "badw"},
		Winners: []Winner{{AuthorizationID: "a1", Kind: "refund", RecordID: "r1", Work: json.RawMessage("{")}}}}, errInvalidCommit)
	for i, op := range []MoneyOp{
		{Check: true, Book: true},
		{Check: true, Book: true, Seq: 1, Amount: 64},
		{Check: true, Book: true, Charge: 10, ShortfallTotal: 5},
		{Check: true, Book: true, Seq: -1, Amount: -1, Charge: -1, ShortfallTotal: -1, OpenSum: -1},
	} {
		expectPreTxErr(fmt.Sprintf("Check&&Book #%d", i), []CommitRequest{{Ref: LeaseRef{ws, "cb"}, Money: []MoneyOp{op}}}, errInvalidCommit)
	}
}

func TestCommitLocalAndNonLocalErrors(t *testing.T) {
	ctx := context.Background()
	fake, client := storetest.StartFakeSpanner(t)
	db := newFakeCommitDB(fake)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	ws := "ws-err"
	reset := func() {
		db.mu.Lock()
		db.leases = map[LeaseRef]*fakeLease{}
		db.credits = map[string][]*fakeCredit{}
		db.leaseUpdateRows = nil
		db.donorUpdateRows = nil
		db.creditAggRows = nil
		db.creditReleaseRows = nil
		db.mu.Unlock()
	}

	// 1. errInvalidCommit (validate branches + bad pack JSON).
	for name, req := range map[string]CommitRequest{
		"empty lease":       {},
		"negative version":  {Ref: LeaseRef{ws, "l"}, ReadVersion: -1},
		"boundary mismatch": {Ref: LeaseRef{ws, "l"}, AppliedSeq: 2, Boundary: &Boundary{S: 1}},
		"check and book":    {Ref: LeaseRef{ws, "l"}, Money: []MoneyOp{{Check: true, Book: true, Seq: 1, Amount: 1}}},
		"bad winner":        {Ref: LeaseRef{ws, "l"}, Winners: []Winner{{AuthorizationID: "a1", Kind: "settle", Charge: -1, RecordID: "r1"}}},
		"bad winner kind":   {Ref: LeaseRef{ws, "l"}, Winners: []Winner{{AuthorizationID: "a1", Kind: "bogus", RecordID: "r1"}}},
		"bad hold":          {Ref: LeaseRef{ws, "l"}, PutHolds: []HoldRow{{AuthorizationID: "a1", Estimate: -1}}},
		"bad chunk":         {Ref: LeaseRef{ws, "l"}, AppliedSeq: 1, PutChunks: []Chunk{{Seq: 2, Holds: []byte("[]")}}},
		"bad pack json":     {Ref: LeaseRef{ws, "l"}, Winners: []Winner{{AuthorizationID: "a1", Kind: "refund", RecordID: "r1", Work: json.RawMessage("{")}}},
	} {
		_, _, err := s.Commit(ctx, []CommitRequest{req})
		assertLocalSentinel(t, "errInvalidCommit/"+name, err, errInvalidCommit)
	}

	// 2. errDuplicateCommitLease.
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "d"}}, {Ref: LeaseRef{ws, "d"}}})
	assertLocalSentinel(t, "errDuplicateCommitLease", err, errDuplicateCommitLease)

	// 3. errPackTooLarge.
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "p"}, Winners: makePackWinners(t, 2, MaxPackBytes+1)}})
	assertLocalSentinel(t, "errPackTooLarge", err, errPackTooLarge)

	// 4. errCommitTooLarge.
	holds := make([]HoldRow, 2000)
	for i := range holds {
		holds[i] = hold(fmt.Sprintf("h%d", i), 1)
	}
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "c1"}, PutHolds: holds}, {Ref: LeaseRef{ws, "c2"}, PutHolds: holds}})
	assertLocalSentinel(t, "errCommitTooLarge", err, errCommitTooLarge)

	// 5. errCommitState.
	reset()
	db.addLease(LeaseRef{ws, "open"}, "open", []int64{0}, 10, 0)
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "open"}, AppliedSeq: 1, Boundary: &Boundary{S: 1, T: time.Now().UTC()}}})
	assertLocalSentinel(t, "errCommitState/open-boundary", err, errCommitState)
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "open"}, AppliedSeq: 1,
		Winners: []Winner{{AuthorizationID: "a1", Kind: "refund", FromDrain: true, RecordID: "r1"}}}})
	assertLocalSentinel(t, "errCommitState/drain-before-S", err, errCommitState)

	// 6. errCommitMoney via Store.Commit.
	reset()
	db.addLease(LeaseRef{ws, "nodonor"}, "open", nil, 0, 0)
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "nodonor"}}})
	assertLocalSentinel(t, "errCommitMoney/nodonor", err, errCommitMoney)
	db.addLease(LeaseRef{ws, "overret"}, "open", []int64{0}, 10, 0)
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "overret"}, Money: []MoneyOp{Return(11)}}})
	assertLocalSentinel(t, "errCommitMoney/overret", err, errCommitMoney)

	// 7. errMoneyRange via Store.Commit (cross-lease Usage and Reserved overflow).
	reset()
	db.addLease(LeaseRef{ws, "u1"}, "open", []int64{0}, 10, 0)
	db.addLease(LeaseRef{ws, "u2"}, "open", []int64{0}, 10, 0)
	_, _, err = s.Commit(ctx, []CommitRequest{
		{Ref: LeaseRef{ws, "u1"}, Money: []MoneyOp{Book(math.MaxInt64, 0)}},
		{Ref: LeaseRef{ws, "u2"}, Money: []MoneyOp{Book(1, 0)}},
	})
	assertLocalSentinel(t, "errMoneyRange/cross-usage", err, errMoneyRange)
	reset()
	db.addLease(LeaseRef{ws, "r1"}, "open", []int64{0}, 10, 0)
	db.addLease(LeaseRef{ws, "r2"}, "open", []int64{0}, 10, 0)
	_, _, err = s.Commit(ctx, []CommitRequest{
		{Ref: LeaseRef{ws, "r1"}, Money: []MoneyOp{Book(0, math.MaxInt64-10)}},
		{Ref: LeaseRef{ws, "r2"}, Money: []MoneyOp{Book(0, 20)}},
	})
	assertLocalSentinel(t, "errMoneyRange/cross-reserved", err, errMoneyRange)

	// 8. LocalError-wrapped errTooManyCreditShards from readLeaseMoney.
	reset()
	db.addLease(LeaseRef{ws, "badshard"}, "open", []int64{MaxCreditShards}, 10, 0)
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "badshard"}}})
	assertLocalSentinel(t, "errTooManyCreditShards/readLeaseMoney", err, errTooManyCreditShards)
	if st, ok := status.FromError(err); ok && st != nil {
		t.Fatalf("in-tx LocalError unexpectedly carries gRPC status %v", st.Code())
	}

	// Non-local errors must NOT match LocalError.
	// store/close.go:90 stays bare errMoneyRange.
	reset()
	fl := db.addLease(LeaseRef{ws, "close-ovf"}, "draining", nil, 0, 0)
	fl.lease.BoundarySeq = spanner.NullInt64{Int64: 1, Valid: true}
	fl.lease.HoldsListedSeq = spanner.NullInt64{Int64: 1, Valid: true}
	fl.lease.Expiry = time.Now().UTC().Add(-time.Hour)
	fl.donors = []donorMoney{{Shard: 0, Allocation: math.MaxInt64}, {Shard: 1, Allocation: 1}}
	_, err = s.CloseLease(ctx, LeaseRef{ws, "close-ovf"}, 0, time.Time{}, time.Now().UTC())
	assertNonLocalSentinel(t, "close.go:90 errMoneyRange", err, errMoneyRange)

	// ErrCreditRowsIncomplete during Commit release.
	reset()
	db.addLease(LeaseRef{ws, "inc"}, "open", []int64{0}, 10, 0)
	db.setCreditShards(ws, []int64{0, 2}, 100)
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "inc"}, Money: []MoneyOp{Return(1)}}})
	assertNonLocalSentinel(t, "ErrCreditRowsIncomplete", err, ErrCreditRowsIncomplete)

	// Bare errTooManyCreditShards from readCreditRows during Commit release.
	reset()
	db.addLease(LeaseRef{ws, "many"}, "open", []int64{0}, 10, 0)
	db.setCreditShards(ws, contiguousShards(MaxCreditShards+1), 100)
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "many"}, Money: []MoneyOp{Return(1)}}})
	assertNonLocalSentinel(t, "readCreditRows errTooManyCreditShards", err, errTooManyCreditShards)

	// ErrCreditRowsChanged in settleCreditRows (rows != 1) and release (n != 1).
	reset()
	zeroInt := 0
	db.creditAggRows = &zeroInt
	db.addLease(LeaseRef{ws, "chg-agg"}, "open", []int64{0}, 10, 0)
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "chg-agg"}, Money: []MoneyOp{Book(1, 0)}}})
	assertNonLocalSentinel(t, "ErrCreditRowsChanged/agg", err, ErrCreditRowsChanged)

	reset()
	zeroInt64 := int64(0)
	db.creditReleaseRows = &zeroInt64
	db.addLease(LeaseRef{ws, "chg-rel"}, "open", []int64{0}, 10, 0)
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "chg-rel"}, Money: []MoneyOp{Return(1)}}})
	assertNonLocalSentinel(t, "ErrCreditRowsChanged/release", err, ErrCreditRowsChanged)

	// writeLeaseCommit rows != 1 and n != 1.
	assertNoLocalErr := func(name string, err error) {
		t.Helper()
		if err == nil {
			t.Fatalf("%s: got nil error", name)
		}
		var local LocalError
		if errors.As(err, &local) {
			t.Fatalf("%s: %v unexpectedly wrapped in LocalError", name, err)
		}
	}
	reset()
	db.leaseUpdateRows = &zeroInt
	db.addLease(LeaseRef{ws, "lr0"}, "open", []int64{0}, 10, 0)
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "lr0"}}})
	assertNoLocalErr("writeLeaseCommit rows!=1", err)

	reset()
	db.donorUpdateRows = &zeroInt64
	db.addLease(LeaseRef{ws, "dr0"}, "open", []int64{0}, 10, 0)
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: LeaseRef{ws, "dr0"}, Money: []MoneyOp{Book(1, 0)}}})
	assertNoLocalErr("writeLeaseCommit donor n!=1", err)
}

func TestCommitEstimatorAgainstCountedDML(t *testing.T) {
	ctx := context.Background()
	fake, client := storetest.StartFakeSpanner(t)
	db := newFakeCommitDB(fake)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	ws256 := strings.Repeat("\U0001F600", 64)
	l32 := strings.Repeat("l", 32)

	check := func(t *testing.T, setup func() ([]CommitRequest, int, int)) {
		t.Helper()
		fake.Reset()
		db.mu.Lock()
		db.leases = map[LeaseRef]*fakeLease{}
		db.credits = map[string][]*fakeCredit{}
		db.lastCounts = fakeDMLCounts{}
		db.mu.Unlock()
		reqs, wantReleases, totalReturnOps := setup()
		if _, _, err := s.Commit(ctx, reqs); err != nil {
			t.Fatalf("Commit failed: %v", err)
		}
		db.mu.Lock()
		c := db.lastCounts
		db.mu.Unlock()
		if c.creditReleaseUpdates != wantReleases {
			t.Fatalf("release updates = %d, want %d", c.creditReleaseUpdates, wantReleases)
		}
		if totalReturnOps == 0 && c.creditReleaseUpdates != 0 {
			t.Fatalf("returnOps=0 yet %d releases", c.creditReleaseUpdates)
		}
		if totalReturnOps >= 1 && len(reqs) == 1 && c.creditReleaseUpdates > totalReturnOps+MaxCreditShards-1 {
			t.Fatalf("R=%d > returnOps+63=%d", c.creditReleaseUpdates, totalReturnOps+MaxCreditShards-1)
		}
		if c.creditReleaseRows > 3*c.creditReleaseUpdates+256 {
			t.Fatalf("releaseRows=%d > 3*R+256=%d", c.creditReleaseRows, 3*c.creditReleaseUpdates+256)
		}
		if c.creditReleaseSweeps > 2 {
			t.Fatalf("releaseSweeps=%d > 2", c.creditReleaseSweeps)
		}
		var estBuf, estBytes, estMut, bufMut, winnerIndexBytes int
		for _, r := range reqs {
			body, err := marshalPack(r.Winners)
			if err != nil {
				t.Fatal(err)
			}
			estBuf = SatAdd(estBuf, r.BufferedWriteBytes(len(body)))
			estBytes = SatAdd(estBytes, r.WriteBytes(len(body)))
			estMut = SatAdd(estMut, r.WriteMutations())
			if len(r.Winners) > 0 {
				winnerIndexBytes += len(r.Ref.Workspace) + len(r.Ref.LeaseID) + 128
				bufMut += 12
			}
			bufMut += len(r.PutHolds)*HoldWriteMutations + len(r.Winners)*HoldDeleteWriteMutations + len(r.PutChunks)*ChunkWriteMutations
			if r.DropChunks {
				bufMut++
			}
		}
		actualMut := bufMut + c.leaseUpdates*26 + c.donorUpdates*6 + c.creditAggUpdates*12 +
			c.creditSquareRows*11 + c.creditReleaseRows*11
		if actualMut > estMut {
			t.Fatalf("actualMut=%d > estMut=%d (counts=%+v)", actualMut, estMut, c)
		}
		wire := proto.Size(fake.Commits()[0])
		if wire > estBuf+1024 || estBuf+1024 > estBytes {
			t.Fatalf("wire=%d estBuf=%d estBytes=%d", wire, estBuf, estBytes)
		}
		var dmlProtoBytes, dmlRPCs int
		for _, req := range append(fake.StreamingSQLs(), fake.SQLs()...) {
			sql := strings.TrimSpace(req.GetSql())
			if strings.HasPrefix(sql, "UPDATE tr_lease") || strings.HasPrefix(sql, "UPDATE tr_credit_balance") {
				dmlRPCs++
				dmlProtoBytes += proto.Size(req)
			}
		}
		if dmlRPCs == 0 || dmlProtoBytes == 0 || c.dmlRowBytes == 0 {
			t.Fatalf("expected captured DML writes: rpcs=%d protoBytes=%d rowBytes=%d", dmlRPCs, dmlProtoBytes, c.dmlRowBytes)
		}
		if wire+dmlProtoBytes > estBytes {
			t.Fatalf("wire(%d) + dmlProtoBytes(%d) = %d > estBytes(%d)", wire, dmlProtoBytes, wire+dmlProtoBytes, estBytes)
		}
		if wire+winnerIndexBytes+c.dmlRowBytes > estBytes {
			t.Fatalf("wire(%d) + winnerIndex(%d) + dmlRowBytes(%d) = %d > estBytes(%d)",
				wire, winnerIndexBytes, c.dmlRowBytes, wire+winnerIndexBytes+c.dmlRowBytes, estBytes)
		}
		if c.creditReleaseSweeps > 0 && c.dmlRowBytes <= dmlProtoBytes {
			t.Fatalf("multi-row sweep dmlRowBytes(%d) did not exceed dmlProtoBytes(%d)", c.dmlRowBytes, dmlProtoBytes)
		}
	}

	t.Run("no-money 256 B workspace", func(t *testing.T) {
		check(t, func() ([]CommitRequest, int, int) {
			ref := LeaseRef{ws256, l32}
			db.addLease(ref, "open", []int64{0}, 50, 0)
			return []CommitRequest{{Ref: ref, AppliedSeq: 1}}, 0, 0
		})
	})

	t.Run("256 B workspace book and return", func(t *testing.T) {
		check(t, func() ([]CommitRequest, int, int) {
			db.setCreditRows(ws256, []fakeCredit{{shard: 0, credits: 100, reserved: 50}})
			ref := LeaseRef{ws256, l32}
			db.addLease(ref, "open", []int64{0}, 50, 0)
			return []CommitRequest{{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{Book(20, 0), Return(10)}}}, 1, 1
		})
	})

	t.Run("64-donor drain all and clear debt", func(t *testing.T) {
		check(t, func() ([]CommitRequest, int, int) {
			rows := make([]fakeCredit, MaxCreditShards)
			for i := range rows {
				// Shard 0 starts slightly negative; releasing 10 per shard (640 total) crosses >= 0.
				rows[i] = fakeCredit{shard: int64(i), credits: 10, reserved: 10, marked: true}
			}
			rows[0].usage = 50
			db.setCreditRows(ws256, rows)
			ref := LeaseRef{ws256, l32}
			db.addLease(ref, "open", contiguousShards(MaxCreditShards), 10, 0)
			return []CommitRequest{{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{Return(640)}}}, MaxCreditShards, 1
		})
	})

	t.Run("one-lease repeated-return accounting regression", func(t *testing.T) {
		check(t, func() ([]CommitRequest, int, int) {
			rows := make([]fakeCredit, MaxCreditShards)
			for i := range rows {
				rows[i] = fakeCredit{shard: int64(i), credits: 20, reserved: 20, marked: true}
			}
			rows[0].usage = 300
			rows[1].usage = 200
			db.setCreditRows(ws256, rows)
			ref := LeaseRef{ws256, l32}
			db.addLease(ref, "open", contiguousShards(MaxCreditShards), 20, 0)
			// 10 positive returns totaling 1280 across 64 donors, gradually repaying debt and clearing the mark.
			ops := make([]MoneyOp, 10)
			for i := range ops {
				if i%2 == 0 {
					ops[i] = Return(128)
				} else {
					ops[i] = Checkpoint(int64(i+1), 128, 0)
				}
			}
			return []CommitRequest{{Ref: ref, AppliedSeq: 10, Money: ops}}, 72, 10
		})
	})

	t.Run("booking triggers mark then releases clear it", func(t *testing.T) {
		check(t, func() ([]CommitRequest, int, int) {
			rows := make([]fakeCredit, 4)
			for i := range rows {
				rows[i] = fakeCredit{shard: int64(i), credits: 100, reserved: 100, marked: false}
			}
			db.setCreditRows(ws256, rows)
			ref := LeaseRef{ws256, l32}
			db.addLease(ref, "open", contiguousShards(4), 100, 0)
			// Shortfall rise of 20 on shard 0 makes headroom [-20, 0, 0, 0], triggering mark;
			// subsequent returns of 10, 10, 10 repay and clear the mark (2 sweeps during commit).
			ops := []MoneyOp{Book(0, 20), Return(10), Return(10), Return(10)}
			return []CommitRequest{{Ref: ref, AppliedSeq: 4, Money: ops}}, 3, 3
		})
	})

	t.Run("a commit with winners stores its pack", func(t *testing.T) {
		check(t, func() ([]CommitRequest, int, int) {
			db.setCreditRows(ws256, []fakeCredit{{shard: 0, credits: 100, reserved: 50}})
			ref := LeaseRef{ws256, l32}
			db.addLease(ref, "open", []int64{0}, 50, 0)
			winners := make([]Winner, 3)
			for i := range winners {
				winners[i] = Winner{AuthorizationID: fmt.Sprintf("%064d", i), Kind: "refund", RecordID: fmt.Sprintf("o%d", i+1)}
			}
			return []CommitRequest{{Ref: ref, AppliedSeq: 3, Winners: winners}}, 0, 0
		})
		var packs int
		for _, m := range fake.Commits()[0].GetMutations() {
			if ins := m.GetInsert(); ins != nil && ins.GetTable() == "tr_lease_winners" {
				packs++
			}
		}
		if packs != 1 {
			t.Fatalf("%d packs in the commit, want 1", packs)
		}
	})

	t.Run("multi-lease shared 64-shard workspace", func(t *testing.T) {
		check(t, func() ([]CommitRequest, int, int) {
			rows := make([]fakeCredit, MaxCreditShards)
			for i := range rows {
				rows[i] = fakeCredit{shard: int64(i), credits: 40, reserved: 40, marked: true}
			}
			rows[0].usage = 250
			db.setCreditRows(ws256, rows)
			rBook := LeaseRef{ws256, "lease-book-000000000000000000001"}
			rRet := LeaseRef{ws256, "lease-ret-0000000000000000000002"}
			db.addLease(rBook, "open", contiguousShards(MaxCreditShards), 20, 0)
			db.addLease(rRet, "open", contiguousShards(MaxCreditShards), 20, 0)
			retOps := make([]MoneyOp, 10)
			for i := range retOps {
				retOps[i] = Return(128)
			}
			return []CommitRequest{
				{Ref: rBook, AppliedSeq: 1, Money: []MoneyOp{Book(64*20+50, 0)}},
				{Ref: rRet, AppliedSeq: 10, Money: retOps},
			}, 72, 10
		})
	})
}

func maxWrappedUsage(t testing.TB) []byte {
	t.Helper()
	counts := &record.Counts{
		CacheCreationInputTokens: math.MaxInt64,
		CacheReadInputTokens:     math.MaxInt64,
		InputTokens:              math.MaxInt64,
		OutputTokens:             math.MaxInt64,
		PriceTierInputTokens:     math.MaxInt64,
		ReasoningTokens:          math.MaxInt64,
	}
	raw, err := record.EncodeHoldUsage(&record.Snapshot{
		Usage:    fmt.Appendf(nil, `{"tokens":%d}`, int64(math.MaxInt64)),
		Counts:   counts,
		Endpoint: strings.Repeat("\x1c", record.MaxEndpoint),
	})
	if err != nil || len(raw) != record.MaxWrappedUsageBytes {
		t.Fatalf("maxWrappedUsage: len=%d err=%v, want %d", len(raw), err, record.MaxWrappedUsageBytes)
	}
	return raw
}

func TestCommitValidateSharedHoldUsageFixture(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "testdata", "hold_usage_cases_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Version int `json:"version"`
		Cases   []struct {
			Name         string  `json:"name"`
			RawHex       *string `json:"raw_hex"`
			AcceptStored bool    `json:"accept_stored"`
			AcceptCommit bool    `json:"accept_commit"`
			Reason       string  `json:"reason"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(data, &doc); err != nil {
		t.Fatal(err)
	}
	if doc.Version != 1 || len(doc.Cases) == 0 {
		t.Fatalf("unexpected fixture version=%d len=%d", doc.Version, len(doc.Cases))
	}

	ref := LeaseRef{Workspace: "ws-fix", LeaseID: "lease-fix"}
	var sawWrapperAccepted, sawEmptyNonNilRejected bool
	for _, tc := range doc.Cases {
		var raw []byte
		if tc.RawHex != nil {
			if *tc.RawHex == "" {
				raw = []byte{}
			} else {
				raw, err = hex.DecodeString(*tc.RawHex)
				if err != nil {
					t.Fatalf("%s: decode hex: %v", tc.Name, err)
				}
			}
		}
		h := hold("a1", 10)
		h.SnapshotUsage = raw
		if raw != nil {
			h.SnapshotSeq = spanner.NullInt64{Int64: 1, Valid: true}
			h.RunningCharge = spanner.NullInt64{Int64: 0, Valid: true}
			h.SnapshotOwnerSeq = spanner.NullInt64{Int64: 2, Valid: true}
		}
		err := (CommitRequest{Ref: ref, PutHolds: []HoldRow{h}}).validate()
		if tc.AcceptCommit {
			if err != nil {
				t.Errorf("%s: got %v, want nil (%s)", tc.Name, err, tc.Reason)
			}
			if len(raw) >= 2 && raw[0] == record.HoldUsageMagic && raw[1] == record.HoldUsageVersion {
				sawWrapperAccepted = true
			}
		} else {
			assertLocalSentinel(t, tc.Name, err, errInvalidCommit)
			if raw != nil && len(raw) == 0 && tc.AcceptStored {
				sawEmptyNonNilRejected = true
			}
		}

		// Without SnapshotOwnerSeq, only nil (SQL NULL) may pass.
		orphan := hold("a1", 10)
		orphan.SnapshotUsage = raw
		oerr := (CommitRequest{Ref: ref, PutHolds: []HoldRow{orphan}}).validate()
		if raw == nil {
			if oerr != nil {
				t.Errorf("%s (no seq): got %v, want nil", tc.Name, oerr)
			}
		} else {
			assertLocalSentinel(t, tc.Name+"/orphan", oerr, errInvalidCommit)
		}
	}
	if !sawWrapperAccepted {
		t.Fatal("fixture did not cover an accepted canonical 0x01 0x01 wrapper")
	}
	if !sawEmptyNonNilRejected {
		t.Fatal("fixture did not cover empty non-nil rejection")
	}

	// Nil SnapshotUsage is also accepted beside valid snapshot sequence columns.
	hNilWithSeq := snapped("a1", 10, 0, 2)
	if err := (CommitRequest{Ref: ref, PutHolds: []HoldRow{hNilWithSeq}}).validate(); err != nil {
		t.Fatalf("nil SnapshotUsage with valid seq: %v", err)
	}
}

func TestCommitValidateHoldSnapshotGuardsAndWinnerKind(t *testing.T) {
	ctx := context.Background()
	fake, client := storetest.StartFakeSpanner(t)
	db := newFakeCommitDB(fake)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	ref := LeaseRef{Workspace: "ws-val", LeaseID: "lease-val"}
	neighbor := LeaseRef{Workspace: "ws-val", LeaseID: "lease-ok"}

	if len(holdColumns) != 14 || HoldWriteMutations != 18 {
		t.Fatalf("holdColumns=%d HoldWriteMutations=%d, want 14 and 18", len(holdColumns), HoldWriteMutations)
	}

	wrapped := maxWrappedUsage(t)
	validSnap := func() HoldRow {
		h := snapped("a1", 10, 0, 2)
		h.SnapshotHash = bytes.Repeat([]byte{0xab}, 32)
		h.SnapshotUsage = []byte(`{"tokens":5}`)
		h.ReapBasis = []byte("basis")
		return h
	}
	withWrapped := validSnap()
	withWrapped.SnapshotUsage = wrapped
	unlistedBoot := hold("a2", 10)
	unlistedBoot.Boot = []byte("boot")
	for name, req := range map[string]CommitRequest{
		"legacy snapshot":  {Ref: ref, PutHolds: []HoldRow{validSnap()}},
		"wrapped snapshot": {Ref: ref, PutHolds: []HoldRow{withWrapped}},
		"unlisted boot":    {Ref: ref, PutHolds: []HoldRow{unlistedBoot}},
		"all valid winners": {Ref: ref, Winners: []Winner{
			{AuthorizationID: "w1", Kind: "settle", Charge: 1, RecordID: "o1"},
			{AuthorizationID: "w2", Kind: "refund", Charge: 0, RecordID: "o2"},
			{AuthorizationID: "w3", Kind: "reap", Charge: 2, RecordID: "o3"},
			{AuthorizationID: "w4", Kind: "release", Charge: 0, RecordID: "o4"},
		}},
	} {
		if err := req.validate(); err != nil {
			t.Errorf("valid case %q rejected: %v", name, err)
		}
	}

	mutateSnap := func(fn func(*HoldRow)) CommitRequest {
		h := validSnap()
		fn(&h)
		return CommitRequest{Ref: ref, PutHolds: []HoldRow{h}}
	}
	mutatePlain := func(fn func(*HoldRow)) CommitRequest {
		h := hold("a1", 10)
		fn(&h)
		return CommitRequest{Ref: ref, PutHolds: []HoldRow{h}}
	}
	for name, bad := range map[string]CommitRequest{
		"missing owner seq": mutateSnap(func(h *HoldRow) { h.SnapshotOwnerSeq = spanner.NullInt64{} }),
		"missing owner seq, no bytes": mutateSnap(func(h *HoldRow) {
			h.SnapshotOwnerSeq, h.SnapshotHash, h.SnapshotUsage, h.ReapBasis = spanner.NullInt64{}, nil, nil, nil
		}),
		"owner seq without snap seq": mutatePlain(func(h *HoldRow) { h.SnapshotOwnerSeq = spanner.NullInt64{Int64: 1, Valid: true} }),
		"one hold put twice":         {Ref: ref, PutHolds: []HoldRow{validSnap(), validSnap()}},
		"missing snap seq":           mutateSnap(func(h *HoldRow) { h.SnapshotSeq = spanner.NullInt64{} }),
		"missing running charge":     mutateSnap(func(h *HoldRow) { h.RunningCharge = spanner.NullInt64{} }),
		"owner seq zero":             mutateSnap(func(h *HoldRow) { h.SnapshotOwnerSeq.Int64 = 0 }),
		"owner seq negative":         mutateSnap(func(h *HoldRow) { h.SnapshotOwnerSeq.Int64 = -1 }),
		"orphan hash":                mutatePlain(func(h *HoldRow) { h.SnapshotHash = []byte("h") }),
		"orphan empty hash":          mutatePlain(func(h *HoldRow) { h.SnapshotHash = []byte{} }),
		"orphan usage":               mutatePlain(func(h *HoldRow) { h.SnapshotUsage = []byte("{}") }),
		"orphan empty usage":         mutatePlain(func(h *HoldRow) { h.SnapshotUsage = []byte{} }),
		"orphan basis":               mutatePlain(func(h *HoldRow) { h.ReapBasis = []byte("b") }),
		"orphan empty basis":         mutatePlain(func(h *HoldRow) { h.ReapBasis = []byte{} }),
		"empty hash with seq":        mutateSnap(func(h *HoldRow) { h.SnapshotHash = []byte{} }),
		"empty usage with seq":       mutateSnap(func(h *HoldRow) { h.SnapshotUsage = []byte{} }),
		"empty basis with seq":       mutateSnap(func(h *HoldRow) { h.ReapBasis = []byte{} }),
		"bad usage prefix":           mutateSnap(func(h *HoldRow) { h.SnapshotUsage = []byte("u") }),
		"bad winner kind empty":      {Ref: ref, Winners: []Winner{{AuthorizationID: "w", Kind: "", RecordID: "r"}}},
		"bad winner kind unknown":    {Ref: ref, Winners: []Winner{{AuthorizationID: "w", Kind: "unknown", RecordID: "r"}}},
		"bad winner kind Settle":     {Ref: ref, Winners: []Winner{{AuthorizationID: "w", Kind: "Settle", RecordID: "r"}}},
		"bad winner kind fold":       {Ref: ref, Winners: []Winner{{AuthorizationID: "w", Kind: "\u017fettle", RecordID: "r"}}},
	} {
		fake.Reset()
		_, _, err := s.Commit(ctx, []CommitRequest{bad, {Ref: neighbor, AppliedSeq: 1}})
		assertLocalSentinel(t, name, err, errInvalidCommit)
		if n := fake.RPCCount(); n != 0 {
			t.Errorf("%s: issued %d RPCs before rejecting", name, n)
		}
	}

	// Verify wrapped commit emits 14 supplied columns per hold and stays within WriteBytes.
	fake.Reset()
	db.addLease(ref, "open", []int64{0}, 1000, 0)
	holds := make([]HoldRow, 10)
	for i := range holds {
		h := withWrapped
		h.AuthorizationID = fmt.Sprintf("w-%d", i)
		holds[i] = h
	}
	req := CommitRequest{Ref: ref, AppliedSeq: 2, PutHolds: holds}
	if _, _, err := s.Commit(ctx, []CommitRequest{req}); err != nil {
		t.Fatalf("wrapped commit failed: %v", err)
	}
	commits := fake.Commits()
	if len(commits) != 1 {
		t.Fatalf("got %d commits, want 1", len(commits))
	}
	holdMuts := 0
	for _, m := range commits[0].GetMutations() {
		if w := m.GetInsertOrUpdate(); w != nil && w.GetTable() == "tr_lease_hold" {
			holdMuts++
			if len(w.GetColumns()) != 14 {
				t.Fatalf("tr_lease_hold mutation supplied %d columns, want 14", len(w.GetColumns()))
			}
		}
	}
	if holdMuts != len(holds) {
		t.Fatalf("got %d tr_lease_hold mutations, want %d", holdMuts, len(holds))
	}
	if wire, budget := proto.Size(commits[0]), req.WriteBytes(-1); wire > budget {
		t.Fatalf("wire %d > WriteBytes %d", wire, budget)
	}
}

func TestCommitWrappedHoldUsageEmulator(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 30, 100)
	wrapped := maxWrappedUsage(t)
	h := snapped("a1", 10, 4, 2)
	h.SnapshotHash = bytes.Repeat([]byte{0x11}, 32)
	h.SnapshotUsage = wrapped
	h.ReapBasis = []byte("terms")
	got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 2, PutHolds: []HoldRow{h}})
	if got.Refused != "" {
		t.Fatalf("commit wrapped: %+v", got)
	}
	loaded, err := s.Load(ctx, ref)
	if err != nil || len(loaded.Holds) != 1 || !bytes.Equal(loaded.Holds[0].SnapshotUsage, wrapped) {
		t.Fatalf("load wrapped: %+v %v", loaded.Holds, err)
	}
	// Replace wrapped back to legacy and verify.
	h.SnapshotUsage = []byte(`{"tokens":9}`)
	h.SnapshotOwnerSeq = spanner.NullInt64{Int64: 3, Valid: true}
	got = commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: got.NewVersion, AppliedSeq: 3, PutHolds: []HoldRow{h}})
	if got.Refused != "" {
		t.Fatalf("commit legacy: %+v", got)
	}
	loaded, err = s.Load(ctx, ref)
	if err != nil || len(loaded.Holds) != 1 || string(loaded.Holds[0].SnapshotUsage) != `{"tokens":9}` {
		t.Fatalf("load legacy: %+v %v", loaded.Holds, err)
	}
	// Invalid usage or missing SnapshotOwnerSeq is rejected as LocalError and leaves the row untouched.
	bad := h
	bad.SnapshotUsage = []byte{0x01, 0x02}
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: ref, ReadVersion: got.NewVersion, AppliedSeq: 4, PutHolds: []HoldRow{bad}}})
	assertLocalSentinel(t, "emulator bad usage", err, errInvalidCommit)
	noSeq := h
	noSeq.SnapshotOwnerSeq = spanner.NullInt64{}
	_, _, err = s.Commit(ctx, []CommitRequest{{Ref: ref, ReadVersion: got.NewVersion, AppliedSeq: 4, PutHolds: []HoldRow{noSeq}}})
	assertLocalSentinel(t, "emulator missing owner seq", err, errInvalidCommit)
	loaded, err = s.Load(ctx, ref)
	if err != nil || len(loaded.Holds) != 1 || string(loaded.Holds[0].SnapshotUsage) != `{"tokens":9}` {
		t.Fatalf("row changed after rejected commit: %+v %v", loaded.Holds, err)
	}
}

// TestACommitWithNoWinnerStoresNoPack: a commit without winners advances the
// lease's version and applied sequence, inserts no row into tr_lease_winners,
// and leaves PendingPacks and WorkspaceStatus counting none.
func TestACommitWithNoWinnerStoresNoPack(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 30, 100)
	got := commitOne(t, s, CommitRequest{
		Ref:        ref,
		AppliedSeq: 3,
		LastTick:   2,
		PutHolds:   []HoldRow{hold("a1", 10)},
	})
	if got.Refused != "" || got.NewVersion != 1 || got.State != "open" {
		t.Fatalf("commit without winners: %+v", got)
	}
	l := readLease(t, s, ref)
	if l.CommitVersion != 1 || l.AppliedSeq != 3 || l.LastTick != 2 {
		t.Errorf("lease after commit: %+v", l)
	}
	var rows int64
	err := shared.Single().Query(ctx, spanner.Statement{
		SQL:    `SELECT COUNT(*) FROM tr_lease_winners WHERE workspace_id = @w AND lease_id = @l`,
		Params: ref.params(),
	}).Do(func(r *spanner.Row) error { return r.Column(0, &rows) })
	if err != nil || rows != 0 {
		t.Errorf("tr_lease_winners rows = %d, err = %v, want 0", rows, err)
	}
	packs, _, err := s.LoadWinners(ctx, ref)
	if err != nil || len(packs) != 0 {
		t.Errorf("LoadWinners = %+v %v, want none", packs, err)
	}
	page, err := s.PendingPacks(ctx, PendingPack{Ref: LeaseRef{Workspace: ref.Workspace}}, 10)
	if err != nil {
		t.Fatalf("PendingPacks: %v", err)
	}
	for _, p := range page {
		if p.Ref.Workspace == ref.Workspace {
			t.Errorf("PendingPacks listed %+v for a lease with no winners", p)
		}
	}
	st, err := s.WorkspaceStatus(ctx, ref.Workspace)
	if err != nil || st.PendingPacks != 0 {
		t.Errorf("WorkspaceStatus = %+v %v, want PendingPacks 0", st, err)
	}
}

// TestABatchStoresAPackOnlyForTheLeaseWithAWinner: one commit of two leases,
// one with a winner and one without, advances both leases and inserts a pack
// only for the first, at its new version.
func TestABatchStoresAPackOnlyForTheLeaseWithAWinner(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	withWinner := grantLease(t, s, 30, 100)
	withoutWinner := grantLease(t, s, 30, 100)
	// Advance withWinner once without winners so its batch commit lands at
	// version 2 rather than 1.
	if pre := commitOne(t, s, CommitRequest{Ref: withWinner, AppliedSeq: 1}); pre.Refused != "" || pre.NewVersion != 1 {
		t.Fatalf("preliminary commit: %+v", pre)
	}
	winner := Winner{AuthorizationID: "a1", Kind: "refund", RecordID: "o2"}
	got, _, err := s.Commit(ctx, []CommitRequest{
		{Ref: withWinner, ReadVersion: 1, AppliedSeq: 2, Winners: []Winner{winner}},
		{Ref: withoutWinner, ReadVersion: 0, AppliedSeq: 1},
	})
	if err != nil || len(got) != 2 || got[0].Refused != "" || got[0].NewVersion != 2 ||
		got[1].Refused != "" || got[1].NewVersion != 1 {
		t.Fatalf("batch commit: %+v %v", got, err)
	}
	if l := readLease(t, s, withWinner); l.CommitVersion != 2 || l.AppliedSeq != 2 {
		t.Fatalf("first lease after batch: %+v", l)
	}
	if l := readLease(t, s, withoutWinner); l.CommitVersion != 1 || l.AppliedSeq != 1 {
		t.Fatalf("second lease after batch: %+v", l)
	}
	packs1, _, err := s.LoadWinners(ctx, withWinner)
	if err != nil || len(packs1) != 1 || packs1[0].CommitVersion != 2 || !reflect.DeepEqual(packs1[0].Winners, []Winner{winner}) {
		t.Errorf("first lease packs = %+v %v, want one pack at version 2", packs1, err)
	}
	packs2, _, err := s.LoadWinners(ctx, withoutWinner)
	if err != nil || len(packs2) != 0 {
		t.Errorf("second lease packs = %+v %v, want none", packs2, err)
	}
	var rows int64
	err = shared.Single().Query(ctx, spanner.Statement{
		SQL:    `SELECT COUNT(*) FROM tr_lease_winners WHERE workspace_id = @w AND lease_id = @l`,
		Params: withoutWinner.params(),
	}).Do(func(r *spanner.Row) error { return r.Column(0, &rows) })
	if err != nil || rows != 0 {
		t.Errorf("second lease tr_lease_winners rows = %d, err = %v, want 0", rows, err)
	}
}

func TestRefillCommitValidateAndSQLGuards(t *testing.T) {
	ref := LeaseRef{Workspace: "ws", LeaseID: "l1"}
	for _, bad := range []int64{0, -1} {
		err := (CommitRequest{Ref: ref, Gap: ptr(bad)}).validate()
		assertLocalSentinel(t, fmt.Sprintf("gap=%d", bad), err, errInvalidCommit)
	}
	if err := (CommitRequest{Ref: ref, Gap: ptr(int64(1))}).validate(); err != nil {
		t.Fatalf("valid gap 1 rejected: %v", err)
	}

	cutoff := spanner.NullTime{Time: time.Date(2026, 10, 1, 0, 0, 0, 0, time.UTC), Valid: true}
	ordinary := commitLeaseStatement(CommitRequest{Ref: ref, ReadVersion: 2, AppliedSeq: 3}, leaseMoney{}, cutoff)
	if _, hasGap := ordinary.Params["gap"]; hasGap {
		t.Fatalf("ordinary commit set gap param: %v", ordinary.Params)
	}
	for _, want := range []string{"state != 'closed'", "gap_seq IS NULL",
		"(boundary_seq IS NULL OR boundary_seq = @applied)",
		"(boundary_seq IS NOT NULL OR (granted_at IS NOT NULL AND granted_at > @cutoff))"} {
		if !strings.Contains(ordinary.SQL, want) {
			t.Fatalf("ordinary commit SQL missing %q: %s", want, ordinary.SQL)
		}
	}
	if strings.Contains(ordinary.SQL, "gap_seq = NULL") || strings.Contains(ordinary.SQL, "gap_seq = @gap") {
		t.Fatalf("ordinary commit SQL mentions refill gap clauses: %s", ordinary.SQL)
	}

	mid := commitLeaseStatement(CommitRequest{Ref: ref, ReadVersion: 2, AppliedSeq: 3, Gap: ptr(int64(5))}, leaseMoney{}, spanner.NullTime{})
	if mid.Params["gap"] != int64(5) {
		t.Fatalf("mid refill commit gap param: %v", mid.Params["gap"])
	}
	for _, want := range []string{"commit_version = @read", "state = 'draining'", "gap_seq = @gap", "boundary_seq IS NULL"} {
		if !strings.Contains(mid.SQL, want) {
			t.Fatalf("mid refill commit SQL missing %q: %s", want, mid.SQL)
		}
	}
	if strings.Contains(mid.SQL, "gap_seq = NULL") {
		t.Fatalf("mid refill commit without Boundary clears gap_seq: %s", mid.SQL)
	}

	at := time.Date(2026, 10, 8, 12, 0, 0, 0, time.UTC)
	final := commitLeaseStatement(CommitRequest{Ref: ref, ReadVersion: 2, AppliedSeq: 5, Gap: ptr(int64(5)),
		Boundary: &Boundary{S: 5, T: at}}, leaseMoney{}, spanner.NullTime{})
	for _, want := range []string{"gap_seq = NULL", "commit_version = @read", "state = 'draining'", "gap_seq = @gap", "boundary_seq IS NULL"} {
		if !strings.Contains(final.SQL, want) {
			t.Fatalf("final refill commit SQL missing %q: %s", want, final.SQL)
		}
	}
}

func TestRefillCommitGuardsByItself(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	at := time.Date(2026, 10, 8, 12, 0, 0, 0, time.UTC)
	gap := int64(5)

	makeStoppedDraining := func() LeaseRef {
		t.Helper()
		ref := grantLease(t, s, 100, 200)
		if got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1}); got.Refused != "" || got.NewVersion != 1 {
			t.Fatalf("seed commit: %+v", got)
		}
		if ok, _, err := s.StopForGap(ctx, ref, 1, gap); err != nil || !ok {
			t.Fatalf("StopForGap: %v %v", ok, err)
		}
		if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
			t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
		}
		return ref
	}

	cases := []struct {
		name    string
		setup   func() (LeaseRef, CommitRequest)
		wantRef Refusal
	}{
		{
			name: "another gap",
			setup: func() (LeaseRef, CommitRequest) {
				ref := makeStoppedDraining()
				return ref, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 2, Gap: ptr(int64(4)),
					Money: []MoneyOp{Book(10, 0)}}
			},
			wantRef: RefusedGap,
		},
		{
			name: "another gap with boundary",
			setup: func() (LeaseRef, CommitRequest) {
				ref := makeStoppedDraining()
				return ref, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 5, LastTick: 9, Gap: ptr(int64(4)),
					Boundary: &Boundary{S: 5, T: at}, Money: []MoneyOp{Book(10, 0)}}
			},
			wantRef: RefusedGap,
		},
		{
			name: "no gap",
			setup: func() (LeaseRef, CommitRequest) {
				ref := grantLease(t, s, 100, 200)
				commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1})
				if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
					t.Fatalf("drain: %v %v", ok, err)
				}
				return ref, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 2, Gap: ptr(gap),
					Money: []MoneyOp{Book(10, 0)}}
			},
			wantRef: RefusedGap,
		},
		{
			name: "open lease",
			setup: func() (LeaseRef, CommitRequest) {
				ref := grantLease(t, s, 100, 200)
				commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1})
				if ok, _, err := s.StopForGap(ctx, ref, 1, gap); err != nil || !ok {
					t.Fatalf("StopForGap: %v %v", ok, err)
				}
				return ref, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 2, Gap: ptr(gap),
					Money: []MoneyOp{Book(10, 0)}}
			},
			wantRef: RefusedNotDraining,
		},
		{
			name: "lease with S stored",
			setup: func() (LeaseRef, CommitRequest) {
				ref := makeStoppedDraining()
				execLease(t, ref, `UPDATE tr_lease SET boundary_seq = 1, boundary_publish_time = CURRENT_TIMESTAMP()
				                    WHERE workspace_id = @w AND lease_id = @l`)
				// Even when AppliedSeq matches stored S, a refill commit is refused.
				return ref, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 1, Gap: ptr(gap),
					Money: []MoneyOp{Book(10, 0)}}
			},
			wantRef: RefusedBoundary,
		},
		{
			name: "closed lease with gap",
			setup: func() (LeaseRef, CommitRequest) {
				ref := makeStoppedDraining()
				execLease(t, ref, `UPDATE tr_lease SET state = 'closed', closed_at = CURRENT_TIMESTAMP(), close_kind = 'auditor'
				                    WHERE workspace_id = @w AND lease_id = @l`)
				return ref, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 2, Gap: ptr(gap),
					Money: []MoneyOp{Book(10, 0)}}
			},
			wantRef: RefusedClosed,
		},
		{
			name: "closed lease without gap",
			setup: func() (LeaseRef, CommitRequest) {
				ref := grantLease(t, s, 100, 200)
				commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1})
				execLease(t, ref, closeIt)
				return ref, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 2, Gap: ptr(gap),
					Money: []MoneyOp{Book(10, 0)}}
			},
			wantRef: RefusedClosed,
		},
		{
			name: "another version",
			setup: func() (LeaseRef, CommitRequest) {
				ref := makeStoppedDraining()
				return ref, CommitRequest{Ref: ref, ReadVersion: 0, AppliedSeq: 2, Gap: ptr(gap),
					Boundary: &Boundary{S: 2, T: at}, Money: []MoneyOp{Book(10, 0)}}
			},
			wantRef: RefusedVersion,
		},
		{
			name: "another version without boundary",
			setup: func() (LeaseRef, CommitRequest) {
				ref := makeStoppedDraining()
				return ref, CommitRequest{Ref: ref, ReadVersion: 0, AppliedSeq: 2, Gap: ptr(gap),
					Money: []MoneyOp{Book(10, 0)}}
			},
			wantRef: RefusedVersion,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ref, req := tc.setup()
			beforeLease := readLease(t, s, ref)
			beforeCredits := readRows(t, ref.Workspace)
			got := commitOne(t, s, req)
			if got.Refused != tc.wantRef {
				t.Fatalf("got refusal %q, want %q", got.Refused, tc.wantRef)
			}
			if afterLease := readLease(t, s, ref); afterLease != beforeLease {
				t.Fatalf("lease changed on refusal: before %+v, after %+v", beforeLease, afterLease)
			}
			if afterCredits := readRows(t, ref.Workspace); !slices.Equal(afterCredits, beforeCredits) {
				t.Fatalf("credit rows changed on refusal: before %+v, after %+v", beforeCredits, afterCredits)
			}
		})
	}
}

func TestRefillCommitLeavesAndClearsGap(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 100, 200)
	h1 := snapped("h1", 20, 10, 1)
	if got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1, PutHolds: []HoldRow{h1}}); got.Refused != "" {
		t.Fatalf("seed commit: %+v", got)
	}
	gap := int64(5)
	if ok, _, err := s.StopForGap(ctx, ref, 1, gap); err != nil || !ok {
		t.Fatalf("StopForGap: %v %v", ok, err)
	}
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
		t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
	}

	// Commit with Gap and no Boundary advances progress and leaves gap_seq set.
	mid := commitOne(t, s, CommitRequest{
		Ref: ref, ReadVersion: 1, AppliedSeq: 3, Gap: ptr(gap),
		Money:   []MoneyOp{Book(15, 0)},
		Winners: []Winner{{AuthorizationID: "a2", Kind: "settle", Charge: 15, RecordID: "o2"}},
	})
	if mid.Refused != "" || mid.NewVersion != 2 || mid.State != "draining" {
		t.Fatalf("mid refill commit: %+v", mid)
	}
	afterMid := readLease(t, s, ref)
	if afterMid.CommitVersion != 2 || afterMid.AppliedSeq != 3 || afterMid.Consumed != 15 ||
		!afterMid.GapSeq.Valid || afterMid.GapSeq.Int64 != gap || afterMid.BoundarySeq.Valid {
		t.Fatalf("lease after mid refill commit: %+v", afterMid)
	}
	identityHolds(t, s, ref.Workspace)

	// Ordinary commit, StopForGap, Reap, and CloseLease remain refused while gap_seq stands.
	if got := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: 2, AppliedSeq: 4}); got.Refused != RefusedGap {
		t.Fatalf("ordinary commit while gap stands: %+v", got)
	}
	if ok, _, err := s.StopForGap(ctx, ref, 2, 6); err != nil || ok {
		t.Fatalf("StopForGap while gap stands: ok=%v err=%v", ok, err)
	}
	reapAt := h1.Deadline.Add(testConfig().Grace + time.Second)
	reapRefusal, _, err := s.Reap(ctx, ref, 2, reapAt, ReapRow{
		AuthorizationID: "h1", RecordID: "reap-h1", Charge: 10, Estimate: 20,
		SnapshotOwnerSeq: 1, Digest: bytes.Repeat([]byte{0xab}, 32), Money: []byte(`{"charge":10}`),
	})
	if err != nil || reapRefusal != RefusedGap {
		t.Fatalf("Reap while gap stands: refused=%q err=%v", reapRefusal, err)
	}
	closeRes, err := s.CloseLease(ctx, ref, 2, time.Time{}, afterMid.Expiry.Add(testConfig().MaxLife+testConfig().Grace+time.Second))
	if err != nil || closeRes.Refused != RefusedGap {
		t.Fatalf("CloseLease while gap stands: %+v err=%v", closeRes, err)
	}

	// Commit with Gap and Boundary stores S and T and clears gap_seq atomically.
	at := time.Date(2026, 10, 8, 12, 30, 0, 0, time.UTC)
	final := commitOne(t, s, CommitRequest{
		Ref: ref, ReadVersion: 2, AppliedSeq: 5, LastTick: 9, Gap: ptr(gap),
		Boundary:       &Boundary{S: 5, T: at},
		HoldsListedSeq: ptr(int64(5)),
		AuditFault:     ptr(int64(4)),
		Money:          []MoneyOp{Book(25, 0)},
		Winners:        []Winner{{AuthorizationID: "a5", Kind: "settle", Charge: 25, RecordID: "o5"}},
	})
	if final.Refused != "" || final.NewVersion != 3 || final.State != "draining" ||
		final.AuditFault == nil || *final.AuditFault != 4 {
		t.Fatalf("final refill commit: %+v", final)
	}
	afterFinal := readLease(t, s, ref)
	if afterFinal.CommitVersion != 3 || afterFinal.AppliedSeq != 5 || afterFinal.LastTick != 9 ||
		afterFinal.Consumed != 40 || afterFinal.GapSeq.Valid ||
		!afterFinal.BoundarySeq.Valid || afterFinal.BoundarySeq.Int64 != 5 ||
		!afterFinal.BoundaryPublishTime.Valid || !afterFinal.BoundaryPublishTime.Time.Equal(at) ||
		!afterFinal.Revoked || afterFinal.AuditFaultSeq != (spanner.NullInt64{Int64: 4, Valid: true}) ||
		afterFinal.HoldsListedSeq != (spanner.NullInt64{Int64: 5, Valid: true}) {
		t.Fatalf("lease after final refill commit: %+v", afterFinal)
	}
	identityHolds(t, s, ref.Workspace)

	// An ordinary commit is taken after the gap is cleared.
	ordinary := commitOne(t, s, CommitRequest{
		Ref: ref, ReadVersion: 3, AppliedSeq: 5, LastTick: 10,
	})
	if ordinary.Refused != "" || ordinary.NewVersion != 4 {
		t.Fatalf("ordinary commit after gap cleared: %+v", ordinary)
	}
	// A later refill commit naming the old gap is refused.
	late := commitOne(t, s, CommitRequest{
		Ref: ref, ReadVersion: 4, AppliedSeq: 5, Gap: ptr(gap),
	})
	if late.Refused != RefusedGap {
		t.Fatalf("late refill commit after gap cleared: %+v", late)
	}

	t.Run("final refill overrun books fault usage", func(t *testing.T) {
		overRef := grantLease(t, s, 100, 200)
		if got := commitOne(t, s, CommitRequest{Ref: overRef, AppliedSeq: 1}); got.Refused != "" {
			t.Fatalf("seed commit: %+v", got)
		}
		if ok, _, err := s.StopForGap(ctx, overRef, 1, gap); err != nil || !ok {
			t.Fatalf("StopForGap: %v %v", ok, err)
		}
		if ok, _, err := s.OwnerMarkDraining(ctx, owner, overRef); err != nil || !ok {
			t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
		}
		beforeRows := readRows(t, overRef.Workspace)
		got := commitOne(t, s, CommitRequest{
			Ref: overRef, ReadVersion: 1, AppliedSeq: 5, LastTick: 9, Gap: ptr(gap),
			Boundary: &Boundary{S: 5, T: at},
			Money:    []MoneyOp{Book(130, 0)},
			Winners:  []Winner{{AuthorizationID: "a5", Kind: "settle", Charge: 130, RecordID: "o5"}},
		})
		if got.Refused != "" || got.NewVersion != 2 || got.State != "draining" || !slices.Equal(got.Faults, []int64{30}) {
			t.Fatalf("overrun final refill commit: %+v", got)
		}
		l := readLease(t, s, overRef)
		if l.Consumed != 100 || l.FaultUsage != 30 || l.GapSeq.Valid ||
			!l.BoundarySeq.Valid || l.BoundarySeq.Int64 != 5 {
			t.Fatalf("lease after overrun refill: %+v", l)
		}
		afterRows := readRows(t, overRef.Workspace)
		if len(afterRows) != 1 || afterRows[0].usage-beforeRows[0].usage != 130 {
			t.Fatalf("credit rows after overrun refill: before %+v, after %+v", beforeRows, afterRows)
		}
		identityHolds(t, s, overRef.Workspace)
	})
}

func TestTwoRefillsAtSameVersionOneWinsOneRefused(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 100, 200)
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1})
	gap := int64(4)
	if ok, _, err := s.StopForGap(ctx, ref, 1, gap); err != nil || !ok {
		t.Fatalf("StopForGap: %v %v", ok, err)
	}
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
		t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
	}

	start := make(chan struct{})
	type outcome struct {
		res CommitResult
		err error
	}
	ch := make(chan outcome, 2)
	at := time.Date(2026, 10, 8, 13, 0, 0, 0, time.UTC)
	for i := range 2 {
		go func(i int) {
			<-start
			res, _, err := s.Commit(ctx, []CommitRequest{{
				Ref: ref, ReadVersion: 1, AppliedSeq: 4, LastTick: 10, Gap: ptr(gap),
				Boundary: &Boundary{S: 4, T: at},
				Money:    []MoneyOp{Book(10, 0)},
				Winners:  []Winner{{AuthorizationID: fmt.Sprintf("a-%d", i), Kind: "settle", Charge: 10, RecordID: "o4"}},
			}})
			if err != nil {
				ch <- outcome{err: err}
				return
			}
			ch <- outcome{res: res[0]}
		}(i)
	}
	close(start)

	var won, refused int
	for range 2 {
		o := <-ch
		if o.err != nil {
			t.Fatalf("refill commit error: %v", o.err)
		}
		switch o.res.Refused {
		case "":
			won++
			if o.res.NewVersion != 2 {
				t.Fatalf("winner version %d, want 2", o.res.NewVersion)
			}
		case RefusedVersion:
			refused++
		default:
			t.Fatalf("unexpected refusal: %+v", o.res)
		}
	}
	if won != 1 || refused != 1 {
		t.Fatalf("two refills at same version: won=%d refused=%d, want 1 and 1", won, refused)
	}
	after := readLease(t, s, ref)
	if after.CommitVersion != 2 || after.Consumed != 10 || after.GapSeq.Valid || !after.BoundarySeq.Valid || after.BoundarySeq.Int64 != 4 {
		t.Fatalf("lease after racing refills: %+v", after)
	}
	identityHolds(t, s, ref.Workspace)
}

func TestTwoPartialRefillsAtSameVersionOneWinsOneRefused(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 100, 200)
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1})
	gap := int64(5)
	if ok, _, err := s.StopForGap(ctx, ref, 1, gap); err != nil || !ok {
		t.Fatalf("StopForGap: %v %v", ok, err)
	}
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
		t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
	}

	start := make(chan struct{})
	type outcome struct {
		res CommitResult
		err error
	}
	ch := make(chan outcome, 2)
	for i := range 2 {
		go func(i int) {
			<-start
			res, _, err := s.Commit(ctx, []CommitRequest{{
				Ref: ref, ReadVersion: 1, AppliedSeq: 3, Gap: ptr(gap),
				Money:   []MoneyOp{Book(10, 0)},
				Winners: []Winner{{AuthorizationID: fmt.Sprintf("a-%d", i), Kind: "settle", Charge: 10, RecordID: "o3"}},
			}})
			if err != nil {
				ch <- outcome{err: err}
				return
			}
			ch <- outcome{res: res[0]}
		}(i)
	}
	close(start)

	var won, refused int
	for range 2 {
		o := <-ch
		if o.err != nil {
			t.Fatalf("partial refill commit error: %v", o.err)
		}
		switch o.res.Refused {
		case "":
			won++
			if o.res.NewVersion != 2 || o.res.State != "draining" {
				t.Fatalf("winner result %+v, want version 2 draining", o.res)
			}
		case RefusedVersion:
			refused++
		default:
			t.Fatalf("unexpected refusal: %+v", o.res)
		}
	}
	if won != 1 || refused != 1 {
		t.Fatalf("two partial refills at same version: won=%d refused=%d, want 1 and 1", won, refused)
	}
	after := readLease(t, s, ref)
	if after.CommitVersion != 2 || after.AppliedSeq != 3 || after.Consumed != 10 ||
		!after.GapSeq.Valid || after.GapSeq.Int64 != gap || after.BoundarySeq.Valid {
		t.Fatalf("lease after racing partial refills: %+v", after)
	}
	packs, _, err := s.LoadWinners(ctx, ref)
	if err != nil || len(packs) != 1 || packs[0].CommitVersion != 2 || len(packs[0].Winners) != 1 {
		t.Fatalf("winners after racing partial refills: %+v %v, want 1 pack with 1 winner", packs, err)
	}
	identityHolds(t, s, ref.Workspace)
	if problems, err := s.CheckWinners(ctx, ref.Workspace); err != nil || len(problems) > 0 {
		t.Fatalf("CheckWinners: %v %v", problems, err)
	}
}

func TestCommitRefusesTooOldLeaseWithoutBoundary(t *testing.T) {
	if MaxLeaseAge != 25*24*time.Hour {
		t.Fatalf("MaxLeaseAge = %v, want 25 days", MaxLeaseAge)
	}
	s := spikeStore(t)
	ctx := context.Background()

	fixedNow := time.Date(2026, 11, 20, 12, 0, 0, 0, time.UTC)
	s.ageNow = func() time.Time { return fixedNow }

	// One microsecond under MaxLeaseAge commits.
	under := grantLease(t, s, 30, 100)
	setGrantedAt(t, under, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge + time.Microsecond), Valid: true})
	got := commitOne(t, s, CommitRequest{Ref: under, AppliedSeq: 1, Money: []MoneyOp{Book(5, 0)}})
	if got.Refused != "" || got.NewVersion != 1 || readLease(t, s, under).Consumed != 5 {
		t.Fatalf("one microsecond under MaxLeaseAge did not commit: %+v", got)
	}
	identityHolds(t, s, under.Workspace)

	// At MaxLeaseAge, ordinary commit without boundary is refused and writes nothing.
	atAge := grantLease(t, s, 30, 100)
	setGrantedAt(t, atAge, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge), Valid: true})
	beforeAtAge, err := everyRow(atAge)
	if err != nil {
		t.Fatal(err)
	}
	got = commitOne(t, s, CommitRequest{Ref: atAge, AppliedSeq: 1, Money: []MoneyOp{Book(5, 0)}})
	if got.Refused != RefusedTooOld || got.NewVersion != 0 || got.State != "" || len(got.Faults) != 0 || got.AuditFault != nil {
		t.Fatalf("at MaxLeaseAge commit result = %+v, want RefusedTooOld", got)
	}
	if after, err := everyRow(atAge); err != nil || after != beforeAtAge {
		t.Fatalf("refused commit at MaxLeaseAge changed rows: %v", err)
	}

	// NULL granted_at is treated as too old and writes nothing.
	nullGranted := grantLease(t, s, 30, 100)
	setGrantedAt(t, nullGranted, spanner.NullTime{})
	beforeNull, err := everyRow(nullGranted)
	if err != nil {
		t.Fatal(err)
	}
	got = commitOne(t, s, CommitRequest{Ref: nullGranted, AppliedSeq: 1, Money: []MoneyOp{Book(5, 0)}})
	if got.Refused != RefusedTooOld || got.NewVersion != 0 || got.State != "" {
		t.Fatalf("NULL granted_at commit result = %+v, want RefusedTooOld", got)
	}
	if after, err := everyRow(nullGranted); err != nil || after != beforeNull {
		t.Fatalf("refused commit for NULL granted_at changed rows: %v", err)
	}

	// Batch with too old, NULL, and young leases refuses only the old ones and commits the young one.
	young := grantLease(t, s, 30, 100)
	setGrantedAt(t, young, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge + time.Microsecond), Valid: true})
	batch, _, err := s.Commit(ctx, []CommitRequest{
		{Ref: atAge, AppliedSeq: 1, Money: []MoneyOp{Book(7, 0)}},
		{Ref: young, AppliedSeq: 1, Money: []MoneyOp{Book(9, 0)}},
		{Ref: nullGranted, AppliedSeq: 1, Money: []MoneyOp{Book(11, 0)}},
	})
	if err != nil || len(batch) != 3 {
		t.Fatalf("batch commit: %+v %v", batch, err)
	}
	if batch[0].Refused != RefusedTooOld || batch[1].Refused != "" || batch[1].NewVersion != 1 || batch[2].Refused != RefusedTooOld {
		t.Fatalf("batch commit results = %+v", batch)
	}
	if after, err := everyRow(atAge); err != nil || after != beforeAtAge {
		t.Fatalf("too old lease in batch changed rows: %v", err)
	}
	if after, err := everyRow(nullGranted); err != nil || after != beforeNull {
		t.Fatalf("NULL lease in batch changed rows: %v", err)
	}
	if readLease(t, s, young).Consumed != 9 {
		t.Fatalf("young lease in batch did not book: %+v", readLease(t, s, young))
	}
	identityHolds(t, s, young.Workspace)

	// Refusal precedence: version, closed, gap, and boundary each answer before RefusedTooOld.
	precedence := []struct {
		name  string
		setup func() (LeaseRef, CommitRequest)
		want  Refusal
	}{
		{
			name: "version before too old",
			setup: func() (LeaseRef, CommitRequest) {
				ref := grantLease(t, s, 30, 100)
				setGrantedAt(t, ref, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge - time.Hour), Valid: true})
				return ref, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 1}
			},
			want: RefusedVersion,
		},
		{
			name: "closed before too old",
			setup: func() (LeaseRef, CommitRequest) {
				ref := grantLease(t, s, 30, 100)
				execLease(t, ref, closeIt)
				setGrantedAt(t, ref, spanner.NullTime{})
				return ref, CommitRequest{Ref: ref, ReadVersion: 0, AppliedSeq: 1}
			},
			want: RefusedClosed,
		},
		{
			name: "gap before too old",
			setup: func() (LeaseRef, CommitRequest) {
				ref := grantLease(t, s, 30, 100)
				if ok, _, err := s.StopForGap(ctx, ref, 0, 2); err != nil || !ok {
					t.Fatalf("StopForGap: %v %v", ok, err)
				}
				setGrantedAt(t, ref, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge - time.Hour), Valid: true})
				return ref, CommitRequest{Ref: ref, ReadVersion: 0, AppliedSeq: 1}
			},
			want: RefusedGap,
		},
		{
			name: "boundary before too old",
			setup: func() (LeaseRef, CommitRequest) {
				ref := grantLease(t, s, 30, 100)
				if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
					t.Fatalf("drain: %v %v", ok, err)
				}
				if got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 2,
					Boundary: &Boundary{S: 2, T: fixedNow}}); got.Refused != "" {
					t.Fatalf("seed boundary: %+v", got)
				}
				setGrantedAt(t, ref, spanner.NullTime{})
				return ref, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 3}
			},
			want: RefusedBoundary,
		},
	}
	for _, tc := range precedence {
		t.Run(tc.name, func(t *testing.T) {
			ref, req := tc.setup()
			before, err := everyRow(ref)
			if err != nil {
				t.Fatal(err)
			}
			got := commitOne(t, s, req)
			if got.Refused != tc.want {
				t.Fatalf("refusal = %q, want %q", got.Refused, tc.want)
			}
			if after, err := everyRow(ref); err != nil || after != before {
				t.Fatalf("refused commit changed rows: %v", err)
			}
		})
	}

	// A too old lease with a boundary still commits at that boundary, both aged and NULL.
	for name, g := range map[string]spanner.NullTime{
		"aged": {Time: fixedNow.Add(-MaxLeaseAge - 24*time.Hour), Valid: true},
		"null": {},
	} {
		t.Run("with_boundary_"+name, func(t *testing.T) {
			ref := grantLease(t, s, 30, 100)
			if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
				t.Fatalf("drain: %v %v", ok, err)
			}
			if got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 2,
				Boundary: &Boundary{S: 2, T: fixedNow}}); got.Refused != "" {
				t.Fatalf("seed boundary: %+v", got)
			}
			setGrantedAt(t, ref, g)
			got := commitOne(t, s, CommitRequest{
				Ref: ref, ReadVersion: 1, AppliedSeq: 2,
				Money:   []MoneyOp{Book(6, 0)},
				Winners: []Winner{{AuthorizationID: "a-drain", Kind: "settle", Charge: 6, FromDrain: true, RecordID: "d1"}},
			})
			if got.Refused != "" || got.NewVersion != 2 || readLease(t, s, ref).Consumed != 6 {
				t.Fatalf("too old lease with boundary did not commit: %+v", got)
			}
			identityHolds(t, s, ref.Workspace)
		})
	}

	// A refill commit (Gap set) of a too old or NULL lease goes through.
	for name, g := range map[string]spanner.NullTime{
		"aged": {Time: fixedNow.Add(-MaxLeaseAge - 24*time.Hour), Valid: true},
		"null": {},
	} {
		t.Run("refill_"+name, func(t *testing.T) {
			ref := grantLease(t, s, 50, 100)
			if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
				t.Fatalf("drain: %v %v", ok, err)
			}
			setGrantedAt(t, ref, g)
			if ok, _, err := s.StopForAge(ctx, ref, 0, 0); err != nil || !ok {
				t.Fatalf("StopForAge: %v %v", ok, err)
			}
			gap := int64(1)
			mid := commitOne(t, s, CommitRequest{
				Ref: ref, ReadVersion: 0, AppliedSeq: 1, Gap: ptr(gap),
				Money:   []MoneyOp{Book(12, 0)},
				Winners: []Winner{{AuthorizationID: "a1", Kind: "settle", Charge: 12, RecordID: "o1"}},
			})
			if mid.Refused != "" || mid.NewVersion != 1 {
				t.Fatalf("mid refill commit on too old lease: %+v", mid)
			}
			final := commitOne(t, s, CommitRequest{
				Ref: ref, ReadVersion: 1, AppliedSeq: 2, LastTick: 7, Gap: ptr(gap),
				Boundary: &Boundary{S: 2, T: fixedNow},
				Money:    []MoneyOp{Book(8, 0)},
				Winners:  []Winner{{AuthorizationID: "a2", Kind: "settle", Charge: 8, RecordID: "o2"}},
			})
			if final.Refused != "" || final.NewVersion != 2 {
				t.Fatalf("final refill commit on too old lease: %+v", final)
			}
			after := readLease(t, s, ref)
			if after.GapSeq.Valid || !after.BoundarySeq.Valid || after.BoundarySeq.Int64 != 2 || after.Consumed != 20 {
				t.Fatalf("lease after refill on too old lease: %+v", after)
			}
			identityHolds(t, s, ref.Workspace)
		})
	}

	// Real Spanner CURRENT_TIMESTAMP() without the test clock hook.
	s.ageNow = nil
	now := spannerNow(t)
	realYoung := grantLease(t, s, 30, 100)
	setGrantedAt(t, realYoung, spanner.NullTime{Time: now.Add(-MaxLeaseAge + time.Hour), Valid: true})
	if got := commitOne(t, s, CommitRequest{Ref: realYoung, AppliedSeq: 1}); got.Refused != "" {
		t.Fatalf("24-day-old lease refused on Spanner clock: %+v", got)
	}
	realOld := grantLease(t, s, 30, 100)
	setGrantedAt(t, realOld, spanner.NullTime{Time: now.Add(-MaxLeaseAge - time.Hour), Valid: true})
	if got := commitOne(t, s, CommitRequest{Ref: realOld, AppliedSeq: 1}); got.Refused != RefusedTooOld {
		t.Fatalf("26-day-old lease on Spanner clock = %+v, want RefusedTooOld", got)
	}
}

func TestStopForAgeGuardsAndBehavior(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()

	fixedNow := time.Date(2026, 11, 20, 12, 0, 0, 0, time.UTC)
	s.ageNow = func() time.Time { return fixedNow }

	// Stops a lease at MaxLeaseAge with applied_seq == 0 at gap_seq = 1 without advancing version.
	atZero := grantLease(t, s, 30, 100)
	setGrantedAt(t, atZero, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge), Valid: true})
	if ok, ts, err := s.StopForAge(ctx, atZero, 0, 0); err != nil || !ok || ts.IsZero() {
		t.Fatalf("StopForAge at applied_seq 0: ok=%v ts=%v err=%v", ok, ts, err)
	}
	if l := readLease(t, s, atZero); l.CommitVersion != 0 || l.AppliedSeq != 0 || l.GapSeq != (spanner.NullInt64{Int64: 1, Valid: true}) {
		t.Fatalf("lease after StopForAge at 0: %+v", l)
	}

	// Stops a draining lease at MaxLeaseAge with applied_seq == 4 at gap_seq = 5.
	atFour := grantLease(t, s, 30, 100)
	if got := commitOne(t, s, CommitRequest{Ref: atFour, AppliedSeq: 4}); got.Refused != "" || got.NewVersion != 1 {
		t.Fatalf("seed commit: %+v", got)
	}
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, atFour); err != nil || !ok {
		t.Fatalf("drain: %v %v", ok, err)
	}
	setGrantedAt(t, atFour, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge), Valid: true})
	if ok, ts, err := s.StopForAge(ctx, atFour, 1, 0); err != nil || !ok || ts.IsZero() {
		t.Fatalf("StopForAge at applied_seq 4: ok=%v ts=%v err=%v", ok, ts, err)
	}
	if l := readLease(t, s, atFour); l.CommitVersion != 1 || l.AppliedSeq != 4 || l.GapSeq != (spanner.NullInt64{Int64: 5, Valid: true}) {
		t.Fatalf("lease after StopForAge at 4: %+v", l)
	}

	// Stops a lease with NULL granted_at.
	nullGranted := grantLease(t, s, 30, 100)
	if got := commitOne(t, s, CommitRequest{Ref: nullGranted, AppliedSeq: 2}); got.Refused != "" {
		t.Fatalf("seed commit: %+v", got)
	}
	setGrantedAt(t, nullGranted, spanner.NullTime{})
	if ok, _, err := s.StopForAge(ctx, nullGranted, 1, 0); err != nil || !ok {
		t.Fatalf("StopForAge for NULL granted_at: ok=%v err=%v", ok, err)
	}
	if l := readLease(t, s, nullGranted); l.CommitVersion != 1 || l.GapSeq != (spanner.NullInt64{Int64: 3, Valid: true}) {
		t.Fatalf("lease after StopForAge for NULL: %+v", l)
	}

	// Refuses for each guard by itself, leaving every row unchanged.
	refusals := []struct {
		name  string
		setup func() (LeaseRef, int64)
	}{
		{
			name: "another version",
			setup: func() (LeaseRef, int64) {
				ref := grantLease(t, s, 30, 100)
				commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1})
				setGrantedAt(t, ref, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge), Valid: true})
				return ref, 0
			},
		},
		{
			name: "existing gap",
			setup: func() (LeaseRef, int64) {
				ref := grantLease(t, s, 30, 100)
				if ok, _, err := s.StopForGap(ctx, ref, 0, 3); err != nil || !ok {
					t.Fatalf("StopForGap: %v %v", ok, err)
				}
				setGrantedAt(t, ref, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge), Valid: true})
				return ref, 0
			},
		},
		{
			name: "stored boundary",
			setup: func() (LeaseRef, int64) {
				ref := grantLease(t, s, 30, 100)
				if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
					t.Fatalf("drain: %v %v", ok, err)
				}
				commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 2, Boundary: &Boundary{S: 2, T: fixedNow}})
				setGrantedAt(t, ref, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge), Valid: true})
				return ref, 1
			},
		},
		{
			name: "closed lease without boundary",
			setup: func() (LeaseRef, int64) {
				ref := grantLease(t, s, 30, 100)
				execLease(t, ref, closeIt)
				setGrantedAt(t, ref, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge), Valid: true})
				return ref, 0
			},
		},
		{
			name: "young lease one microsecond under age",
			setup: func() (LeaseRef, int64) {
				ref := grantLease(t, s, 30, 100)
				setGrantedAt(t, ref, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge + time.Microsecond), Valid: true})
				return ref, 0
			},
		},
	}
	for _, tc := range refusals {
		t.Run(tc.name, func(t *testing.T) {
			ref, ver := tc.setup()
			before, err := everyRow(ref)
			if err != nil {
				t.Fatal(err)
			}
			if ok, _, err := s.StopForAge(ctx, ref, ver, 0); err != nil || ok {
				t.Fatalf("StopForAge(%s): ok=%v err=%v, want false nil", tc.name, ok, err)
			}
			if after, err := everyRow(ref); err != nil || after != before {
				t.Fatalf("refused StopForAge(%s) changed rows: %v", tc.name, err)
			}
		})
	}

	// Real Spanner CURRENT_TIMESTAMP() without the test clock hook.
	s.ageNow = nil
	now := spannerNow(t)
	realYoung := grantLease(t, s, 30, 100)
	setGrantedAt(t, realYoung, spanner.NullTime{Time: now.Add(-MaxLeaseAge + time.Hour), Valid: true})
	if ok, _, err := s.StopForAge(ctx, realYoung, 0, 0); err != nil || ok {
		t.Fatalf("StopForAge on 24-day-old lease: ok=%v err=%v", ok, err)
	}
	realOld := grantLease(t, s, 30, 100)
	setGrantedAt(t, realOld, spanner.NullTime{Time: now.Add(-MaxLeaseAge - time.Hour), Valid: true})
	if ok, _, err := s.StopForAge(ctx, realOld, 0, 0); err != nil || !ok {
		t.Fatalf("StopForAge on 26-day-old lease: ok=%v err=%v", ok, err)
	}
	if l := readLease(t, s, realOld); l.GapSeq != (spanner.NullInt64{Int64: 1, Valid: true}) {
		t.Fatalf("26-day-old lease gap = %v, want 1", l.GapSeq)
	}
}

func TestStopForAgeSeenAndRetry(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()

	fixedNow := time.Date(2026, 11, 20, 12, 0, 0, 0, time.UTC)
	s.ageNow = func() time.Time { return fixedNow }

	// Negative seen is refused with an error before any write.
	negRef := grantLease(t, s, 30, 100)
	setGrantedAt(t, negRef, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge), Valid: true})
	beforeNeg, err := everyRow(negRef)
	if err != nil {
		t.Fatal(err)
	}
	if ok, ts, err := s.StopForAge(ctx, negRef, 0, -1); err == nil || ok || !ts.IsZero() {
		t.Fatalf("StopForAge negative seen: ok=%v ts=%v err=%v, want error", ok, ts, err)
	}
	if after, err := everyRow(negRef); err != nil || after != beforeNeg {
		t.Fatalf("negative seen StopForAge changed rows: %v", err)
	}

	// Stops draining leases at applied_seq == 4 with seen below, at, and above applied_seq + 1.
	for _, tc := range []struct {
		name    string
		seen    int64
		wantGap int64
	}{
		{"seen zero below applied+1", 0, 5},
		{"seen positive below applied+1", 3, 5},
		{"seen at applied+1", 5, 5},
		{"seen above applied+1", 8, 8},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ref := grantLease(t, s, 30, 100)
			if got := commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 4}); got.Refused != "" || got.NewVersion != 1 {
				t.Fatalf("seed commit: %+v", got)
			}
			if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
				t.Fatalf("drain: %v %v", ok, err)
			}
			setGrantedAt(t, ref, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge), Valid: true})
			if ok, ts, err := s.StopForAge(ctx, ref, 1, tc.seen); err != nil || !ok || ts.IsZero() {
				t.Fatalf("StopForAge(%s): ok=%v ts=%v err=%v", tc.name, ok, ts, err)
			}
			if l := readLease(t, s, ref); l.CommitVersion != 1 || l.AppliedSeq != 4 ||
				l.GapSeq != (spanner.NullInt64{Int64: tc.wantGap, Valid: true}) {
				t.Fatalf("lease after StopForAge(%s): %+v, want gap %d", tc.name, l, tc.wantGap)
			}
		})
	}

	// An aborted first attempt of StopForAge reads ageNow again on retry.
	t.Run("aborted attempt rereads ageNow", func(t *testing.T) {
		ref := grantLease(t, s, 30, 100)
		setGrantedAt(t, ref, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge + time.Microsecond), Valid: true})
		var nowMicro atomic.Int64
		nowMicro.Store(fixedNow.UnixMicro())
		var ageReads atomic.Int32
		rs, commits := abortedOnce(t, func(context.Context) {
			nowMicro.Store(fixedNow.Add(time.Microsecond).UnixMicro())
		})
		rs.ageNow = func() time.Time {
			ageReads.Add(1)
			return time.UnixMicro(nowMicro.Load()).UTC()
		}
		ok, ts, err := rs.StopForAge(ctx, ref, 0, 3)
		if err != nil || !ok || ts.IsZero() {
			t.Fatalf("StopForAge after aborted young attempt: ok=%v ts=%v err=%v", ok, ts, err)
		}
		if commits.Load() < 2 || ageReads.Load() < 2 {
			t.Fatalf("StopForAge retry counts: commits=%d ageReads=%d, want at least 2 each",
				commits.Load(), ageReads.Load())
		}
		if l := readLease(t, s, ref); l.GapSeq != (spanner.NullInt64{Int64: 3, Valid: true}) || l.CommitVersion != 0 {
			t.Fatalf("lease after StopForAge retry: %+v", l)
		}
	})
}

func TestCommitAbortedAttemptRefusesWhenRetryReachesMaxLeaseAge(t *testing.T) {
	base := spikeStore(t)
	ctx := context.Background()

	fixedNow := time.Date(2026, 11, 20, 12, 0, 0, 0, time.UTC)
	ref := grantLease(t, base, 30, 100)
	setGrantedAt(t, ref, spanner.NullTime{Time: fixedNow.Add(-MaxLeaseAge + time.Microsecond), Valid: true})
	before, err := everyRow(ref)
	if err != nil {
		t.Fatal(err)
	}

	var nowMicro atomic.Int64
	nowMicro.Store(fixedNow.UnixMicro())
	var ageReads atomic.Int32
	s, commits := abortedOnce(t, func(context.Context) {
		nowMicro.Store(fixedNow.Add(time.Microsecond).UnixMicro())
	})
	s.ageNow = func() time.Time {
		ageReads.Add(1)
		return time.UnixMicro(nowMicro.Load()).UTC()
	}

	got, _, err := s.Commit(ctx, []CommitRequest{{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{Book(5, 0)}}})
	if err != nil || len(got) != 1 {
		t.Fatalf("Commit: %+v %v", got, err)
	}
	if commits.Load() < 2 || ageReads.Load() < 2 {
		t.Fatalf("Commit retry counts: commits=%d ageReads=%d, want at least 2 each",
			commits.Load(), ageReads.Load())
	}
	if got[0].Refused != RefusedTooOld || got[0].NewVersion != 0 || got[0].State != "" ||
		len(got[0].Faults) != 0 || got[0].AuditFault != nil {
		t.Fatalf("Commit after crossing MaxLeaseAge = %+v, want RefusedTooOld", got[0])
	}
	if after, err := everyRow(ref); err != nil || after != before {
		t.Fatalf("refused retry commit changed rows: %v", err)
	}
}
