package store

import (
	"bytes"
	"context"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/structpb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

func leaseRetireAt(t *testing.T, db *spanner.Client, ref LeaseRef) spanner.NullTime {
	t.Helper()
	row, err := db.Single().ReadRow(context.Background(), "tr_lease", ref.key(), []string{"retire_at"})
	if err != nil {
		t.Fatal(err)
	}
	var at spanner.NullTime
	if err := row.Column(0, &at); err != nil {
		t.Fatal(err)
	}
	return at
}

func insertAuthRowErr(ctx context.Context, db *spanner.Client, authID, ws string, leaseID *string, settled bool) error {
	row := map[string]any{
		"authorization_id":       authID,
		"workspace_id":           ws,
		"key_hash":               "kh",
		"model_id":               "m",
		"provider":               "p",
		"usage_type":             "Credits",
		"estimated_microdollars": int64(1),
		"settled":                settled,
		"created_at":             time.Now().UTC(),
	}
	if leaseID != nil {
		row["lease_id"] = *leaseID
	}
	_, err := db.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_gateway_authorization", row)})
	return err
}

func insertAuthRowOn(t *testing.T, db *spanner.Client, authID, ws string, leaseID *string, settled bool) {
	t.Helper()
	if err := insertAuthRowErr(context.Background(), db, authID, ws, leaseID, settled); err != nil {
		t.Fatal(err)
	}
}

func settleAuthRowOn(t *testing.T, db *spanner.Client, authID string) {
	t.Helper()
	if _, err := db.Apply(context.Background(), []*spanner.Mutation{spanner.Update("tr_gateway_authorization",
		[]string{"authorization_id", "settled"}, []any{authID, true})}); err != nil {
		t.Fatal(err)
	}
}

// ownStore makes a store on an isolated database of its own, for tests whose
// scans read every unretired closed lease in the database.
func ownStore(t *testing.T, prefix string) (*Store, *spanner.Client) {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID(prefix)[:20], nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	s, err := New(db, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	return s, db
}

// grantOn seeds an enabled workspace on db and grants one lease in it.
func grantOn(t *testing.T, s *Store, db *spanner.Client, ws string) LeaseRef {
	t.Helper()
	ctx := context.Background()
	if _, err := db.Apply(ctx, []*spanner.Mutation{
		storetest.Enabled(ws),
		storetest.Member(owner.Node, owner.Epoch),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(100), "trust_tier": int64(3),
		}),
	}); err != nil {
		t.Fatal(err)
	}
	req := GrantRequest{Workspace: ws, LeaseID: NewLeaseID(), Region: "us-central1", Owner: owner, Amount: 10}
	if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
		t.Fatalf("grant in %s: %+v %v", ws, got, err)
	}
	return LeaseRef{Workspace: ws, LeaseID: req.LeaseID}
}

// drainAndCommitOn marks ref draining and commits one pack with holds listed,
// returning the new commit version and drain read cursor.
func drainAndCommitOn(t *testing.T, s *Store, ref LeaseRef) (int64, time.Time) {
	t.Helper()
	ctx := context.Background()
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
		t.Fatalf("mark draining: %v %v", ok, err)
	}
	zero := int64(0)
	authID, err := NewAuthorizationID(ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	got, _, err := s.Commit(ctx, []CommitRequest{{
		Ref:            ref,
		Boundary:       &Boundary{S: 0, T: time.Now().UTC()},
		HoldsListedSeq: &zero,
		Winners:        []Winner{{AuthorizationID: authID, Kind: "refund", RecordID: "o1"}},
	}})
	if err != nil || len(got) != 1 || got[0].Refused != "" {
		t.Fatalf("commit S: %+v %v", got, err)
	}
	_, read, err := s.ReadDrainSince(ctx, ref, time.Time{})
	if err != nil {
		t.Fatal(err)
	}
	return got[0].NewVersion, read
}

// TestOpenRowKeepsClosedLeaseFromRetiringUntilSettledAndPacksDone verifies:
//   - an open row keeps CloseLease from retiring a lease with no pending pack,
//     while still closing the lease and returning its remaining allocation;
//   - an open row keeps the last pack's MarkPackDone from retiring a closed
//     lease, while still marking the pack done;
//   - RetireLease retires the lease only after every pack is done and every open
//     row naming the lease has settled, and not before either.
func TestOpenRowKeepsClosedLeaseFromRetiringUntilSettledAndPacksDone(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()

	// Case A: packs done first, open row present at CloseLease.
	refA, versionA, readA := withPacks(t, s, 2)
	for v := int64(1); v <= 2; v++ {
		if ok, err := s.MarkPackDone(ctx, refA, v); err != nil || !ok {
			t.Fatalf("mark %d: %v %v", v, ok, err)
		}
	}
	authA := storetest.UniqueID("gwa")
	insertAuthRowOn(t, shared, authA, refA.Workspace, &refA.LeaseID, false)

	closedA, err := s.CloseLease(ctx, refA, versionA, readA, time.Now())
	if err != nil || closedA.Refused != "" || closedA.Released != 30 || closedA.NewVersion != versionA+1 {
		t.Fatalf("close with open row: %+v %v", closedA, err)
	}
	lA := readLease(t, s, refA)
	if lA.State != "closed" || lA.CloseKind.StringVal != "auditor" || lA.Returned != 30 {
		t.Fatalf("closed lease with open row: %+v", lA)
	}
	if at := leaseRetireAt(t, shared, refA); at.Valid {
		t.Fatalf("lease retired at close despite open row: %v", at)
	}
	res, err := s.RetireLease(ctx, refA)
	if err != nil || res.Outcome != RetireOpenRow || res.OpenAuthorizationID != authA || res.ClosedAt.IsZero() {
		t.Fatalf("sweep while open row exists: %+v %v", res, err)
	}
	if at := leaseRetireAt(t, shared, refA); at.Valid {
		t.Fatalf("lease retired by sweep despite open row: %v", at)
	}
	settleAuthRowOn(t, shared, authA)
	res, err = s.RetireLease(ctx, refA)
	if err != nil || res.Outcome != RetireRetired || res.CommitTS.IsZero() {
		t.Fatalf("sweep after row settled: %+v %v", res, err)
	}
	if at := leaseRetireAt(t, shared, refA); !at.Valid {
		t.Fatal("lease still not retired after sweep")
	}
	res, err = s.RetireLease(ctx, refA)
	if err != nil || res.Outcome != RetireNotEligible {
		t.Fatalf("sweep on already retired lease: %+v %v", res, err)
	}

	// Case B: closed with three pending packs (so the last pack has version > 2)
	// and an open row; mark every pack while the open row remains; sweep retires
	// only once all packs are done and the row has settled.
	refB, versionB, readB := withPacks(t, s, 3)
	authB := storetest.UniqueID("gwa")
	insertAuthRowOn(t, shared, authB, refB.Workspace, &refB.LeaseID, false)
	closeOf(t, s, refB, versionB, readB)

	if res, err := s.RetireLease(ctx, refB); err != nil || res.Outcome != RetirePendingPack {
		t.Fatalf("sweep with pending packs and open row: %+v %v", res, err)
	}
	if ok, err := s.MarkPackDone(ctx, refB, 1); err != nil || !ok {
		t.Fatalf("mark pack 1: %v %v", ok, err)
	}
	if ok, err := s.MarkPackDone(ctx, refB, 2); err != nil || !ok {
		t.Fatalf("mark pack 2: %v %v", ok, err)
	}
	if ok, err := s.MarkPackDone(ctx, refB, 3); err != nil || !ok {
		t.Fatalf("mark last pack (v3) with open row: %v %v", ok, err)
	}
	if pendingOf(t, refB) != 0 {
		t.Fatalf("last pack not marked done: %d pending", pendingOf(t, refB))
	}
	if at := leaseRetireAt(t, shared, refB); at.Valid {
		t.Fatalf("last pack mark retired lease despite open row: %v", at)
	}
	if res, err := s.RetireLease(ctx, refB); err != nil || res.Outcome != RetireOpenRow || res.OpenAuthorizationID != authB {
		t.Fatalf("sweep with packs done and open row remaining: %+v %v", res, err)
	}
	settleAuthRowOn(t, shared, authB)
	if res, err := s.RetireLease(ctx, refB); err != nil || res.Outcome != RetireRetired {
		t.Fatalf("sweep once packs done and row settled: %+v %v", res, err)
	}
	if at := leaseRetireAt(t, shared, refB); !at.Valid {
		t.Fatal("lease still not retired after row settled")
	}

	// Case C: open row settles first while only pack 2 (commit_version > 1) is
	// still pending; sweep must not retire until pack 2 is also done.
	refC, versionC, readC := withPacks(t, s, 2)
	authC := storetest.UniqueID("gwa")
	insertAuthRowOn(t, shared, authC, refC.Workspace, &refC.LeaseID, false)
	closeOf(t, s, refC, versionC, readC)
	if ok, err := s.MarkPackDone(ctx, refC, 1); err != nil || !ok {
		t.Fatalf("mark pack 1 on refC: %v %v", ok, err)
	}
	settleAuthRowOn(t, shared, authC)
	if res, err := s.RetireLease(ctx, refC); err != nil || res.Outcome != RetirePendingPack {
		t.Fatalf("sweep with row settled and only pack 2 pending: %+v %v", res, err)
	}
	if at := leaseRetireAt(t, shared, refC); at.Valid {
		t.Fatalf("lease retired while pack 2 pending: %v", at)
	}

	// Case D: with no open row, neither the close nor a pack's mark retires while a
	// pack is pending, and the last one's mark does.
	refD, versionD, readD := withPacks(t, s, 2)
	closeOf(t, s, refD, versionD, readD)
	for v := int64(0); v <= 2; v++ {
		if v > 0 {
			if ok, err := s.MarkPackDone(ctx, refD, v); err != nil || !ok {
				t.Fatalf("mark pack %d on refD: %v %v", v, ok, err)
			}
		}
		if at := leaseRetireAt(t, shared, refD); at.Valid != (v == 2) {
			t.Fatalf("after pack %d of 2, retired: %v", v, at)
		}
	}

	// Non-closed or nonexistent leases are not eligible for RetireLease. Give
	// the open lease an open authorization row and no pending work so that only
	// the state recheck refuses it before the open-row seek.
	openRef := grantLease(t, s, 10, 100)
	insertAuthRowOn(t, shared, storetest.UniqueID("gwa"), openRef.Workspace, &openRef.LeaseID, false)
	if res, err := s.RetireLease(ctx, openRef); err != nil || res.Outcome != RetireNotEligible {
		t.Fatalf("sweep on open lease: %+v %v", res, err)
	}
	drainingRef, _ := drained(t, s, 100)
	if res, err := s.RetireLease(ctx, drainingRef); err != nil || res.Outcome != RetireNotEligible {
		t.Fatalf("sweep on draining lease: %+v %v", res, err)
	}
	if res, err := s.RetireLease(ctx, LeaseRef{Workspace: openRef.Workspace, LeaseID: NewLeaseID()}); err != nil ||
		res.Outcome != RetireNotEligible {
		t.Fatalf("sweep on missing lease: %+v %v", res, err)
	}
}

// TestOpenLeaseCannotBeRetired checks that neither RetireLease nor MarkPackDone
// sets retire_at on an open lease even when no pending pack or open
// authorization row remains.
func TestOpenLeaseCannotBeRetired(t *testing.T) {
	t.Run("RetireLease", func(t *testing.T) {
		s := spikeStore(t)
		ctx := context.Background()
		ref := grantLease(t, s, 10, 100)
		res, err := s.RetireLease(ctx, ref)
		if err != nil {
			t.Fatal(err)
		}
		if at := leaseRetireAt(t, shared, ref); at.Valid {
			t.Fatalf("open lease was retired by RetireLease: retire_at=%v", at.Time)
		}
		if res.Outcome != RetireNotEligible {
			t.Fatalf("RetireLease on open lease: %+v, want not_eligible", res)
		}
	})

	t.Run("MarkPackDone", func(t *testing.T) {
		s := spikeStore(t)
		ctx := context.Background()
		ref := grantLease(t, s, 10, 100)
		got := commitOne(t, s, CommitRequest{
			Ref:        ref,
			AppliedSeq: 1,
			Winners:    []Winner{{AuthorizationID: "a1", Kind: "refund", RecordID: "o1"}},
		})
		if got.Refused != "" {
			t.Fatalf("commit open pack: %+v", got)
		}
		ok, err := s.MarkPackDone(ctx, ref, got.NewVersion)
		if err != nil || !ok {
			t.Fatalf("MarkPackDone on open lease: ok=%v err=%v", ok, err)
		}
		if at := leaseRetireAt(t, shared, ref); at.Valid {
			t.Fatalf("open lease was retired by MarkPackDone: retire_at=%v", at.Time)
		}
	})
}

// TestNullLeaseAndSettledRowsKeepNothing verifies that rows with NULL lease_id,
// settled rows naming the lease, and open rows naming another lease never keep
// a lease from retiring via CloseLease, MarkPackDone, or RetireLease.
func TestNullLeaseAndSettledRowsKeepNothing(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	otherLease := NewLeaseID()

	seedNoise := func(ref LeaseRef) {
		insertAuthRowOn(t, shared, storetest.UniqueID("gwa"), ref.Workspace, nil, false)
		insertAuthRowOn(t, shared, storetest.UniqueID("gwa"), ref.Workspace, &ref.LeaseID, true)
		insertAuthRowOn(t, shared, storetest.UniqueID("gwa"), ref.Workspace, &otherLease, false)
	}

	// Path 1: CloseLease with no pending packs.
	ref1, v1, read1 := withPacks(t, s, 2)
	for v := int64(1); v <= 2; v++ {
		if ok, err := s.MarkPackDone(ctx, ref1, v); err != nil || !ok {
			t.Fatalf("mark %d: %v %v", v, ok, err)
		}
	}
	seedNoise(ref1)
	closeOf(t, s, ref1, v1, read1)
	if at := leaseRetireAt(t, shared, ref1); !at.Valid {
		t.Fatal("CloseLease did not retire lease with only NULL, settled, and other-lease rows")
	}

	// Path 2: MarkPackDone on last pack of a closed lease.
	ref2, v2, read2 := withPacks(t, s, 2)
	if ok, err := s.MarkPackDone(ctx, ref2, 1); err != nil || !ok {
		t.Fatalf("mark 1: %v %v", ok, err)
	}
	seedNoise(ref2)
	closeOf(t, s, ref2, v2, read2)
	if ok, err := s.MarkPackDone(ctx, ref2, 2); err != nil || !ok {
		t.Fatalf("mark last pack: %v %v", ok, err)
	}
	if at := leaseRetireAt(t, shared, ref2); !at.Valid {
		t.Fatal("MarkPackDone did not retire lease with only NULL, settled, and other-lease rows")
	}

	// Path 3: RetireLease after a real open row has settled alongside noise rows.
	ref3, v3, read3 := withPacks(t, s, 2)
	keeper := storetest.UniqueID("gwa")
	insertAuthRowOn(t, shared, keeper, ref3.Workspace, &ref3.LeaseID, false)
	seedNoise(ref3)
	closeOf(t, s, ref3, v3, read3)
	for v := int64(1); v <= 2; v++ {
		if ok, err := s.MarkPackDone(ctx, ref3, v); err != nil || !ok {
			t.Fatalf("mark %d: %v %v", v, ok, err)
		}
	}
	if at := leaseRetireAt(t, shared, ref3); at.Valid {
		t.Fatal("lease retired while keeper was open")
	}
	settleAuthRowOn(t, shared, keeper)
	if res, err := s.RetireLease(ctx, ref3); err != nil || res.Outcome != RetireRetired {
		t.Fatalf("RetireLease with only NULL, settled, and other-lease rows: %+v %v", res, err)
	}
	if at := leaseRetireAt(t, shared, ref3); !at.Valid {
		t.Fatal("RetireLease did not set retire_at")
	}
}

// TestRetireLeaseRechecksInsideTransaction verifies deterministically, using
// channels and hooks with no sleeping, that a lease listed as retirable whose
// open row commits before the retiring transaction commits is not retired.
func TestRetireLeaseRechecksInsideTransaction(t *testing.T) {
	ctx := context.Background()

	t.Run("row written between listing and retiring transaction", func(t *testing.T) {
		s, db := ownStore(t, "recheck1")
		ref := grantOn(t, s, db, storetest.UniqueID("ws"))
		v, read := drainAndCommitOn(t, s, ref)
		// Keep lease unretired at close via a temporary open row, mark its pack
		// done, then settle the row so the lease is closed, unretired, and
		// retirable when ScanUnretired runs.
		tmpAuth := storetest.UniqueID("gwa")
		insertAuthRowOn(t, db, tmpAuth, ref.Workspace, &ref.LeaseID, false)
		if c, err := s.CloseLease(ctx, ref, v, read, time.Now()); err != nil || c.Refused != "" {
			t.Fatalf("close: %+v %v", c, err)
		}
		if ok, err := s.MarkPackDone(ctx, ref, v); err != nil || !ok {
			t.Fatalf("mark pack: %v %v", ok, err)
		}
		settleAuthRowOn(t, db, tmpAuth)

		listed := make(chan LeaseRef, 1)
		rowWritten := make(chan error, 1)
		errCh := make(chan error, 1)
		var res RetireResult

		var wg sync.WaitGroup
		wg.Add(2)
		go func() {
			defer wg.Done()
			refs, err := s.ScanUnretired(ctx, LeaseRef{}, 10)
			if err != nil {
				errCh <- err
				close(listed)
				return
			}
			if len(refs) != 1 || refs[0] != ref {
				errCh <- status.Errorf(codes.Internal, "listed %+v, want [%+v]", refs, ref)
				close(listed)
				return
			}
			listed <- refs[0]
			if err := <-rowWritten; err != nil {
				errCh <- err
				return
			}
			res, err = s.RetireLease(ctx, refs[0])
			errCh <- err
		}()
		go func() {
			defer wg.Done()
			target, ok := <-listed
			if !ok {
				return
			}
			var err error
			defer func() {
				rowWritten <- err
				close(rowWritten)
			}()
			lateAuth := storetest.UniqueID("gwa")
			err = insertAuthRowErr(ctx, db, lateAuth, target.Workspace, &target.LeaseID, false)
		}()
		wg.Wait()
		if err := <-errCh; err != nil {
			t.Fatal(err)
		}
		if res.Outcome != RetireOpenRow || res.OpenAuthorizationID == "" {
			t.Fatalf("retire result after late row write: %+v", res)
		}
		if at := leaseRetireAt(t, db, ref); at.Valid {
			t.Fatalf("lease retired despite row written before retiring transaction: %v", at)
		}
	})

	t.Run("aborted attempt retries and sees newly committed row", func(t *testing.T) {
		s, db := ownStore(t, "recheck2")
		ref := grantOn(t, s, db, storetest.UniqueID("ws"))
		v, read := drainAndCommitOn(t, s, ref)
		tmpAuth := storetest.UniqueID("gwa")
		insertAuthRowOn(t, db, tmpAuth, ref.Workspace, &ref.LeaseID, false)
		if c, err := s.CloseLease(ctx, ref, v, read, time.Now()); err != nil || c.Refused != "" {
			t.Fatalf("close: %+v %v", c, err)
		}
		if ok, err := s.MarkPackDone(ctx, ref, v); err != nil || !ok {
			t.Fatalf("mark pack: %v %v", ok, err)
		}
		settleAuthRowOn(t, db, tmpAuth)

		lateAuth := storetest.UniqueID("gwa")
		retiring, rollBack := rollBackStore(t, db)
		var attempts atomic.Int32
		writeRow := make(chan bool, 1)
		wroteRow := make(chan error, 1)
		var writerWG sync.WaitGroup

		writerWG.Add(1)
		go func() {
			defer writerWG.Done()
			if !<-writeRow {
				return
			}
			var err error
			defer func() {
				wroteRow <- err
				close(wroteRow)
			}()
			err = insertAuthRowErr(ctx, db, lateAuth, ref.Workspace, &ref.LeaseID, false)
		}()

		retiring.retireChecked = func() error {
			// On the first attempt, after the open-row seek saw nothing, abort
			// before writing retire_at as Spanner does on a serializable conflict.
			if attempts.Load() == 1 {
				if err := rollBack(); err != nil {
					return err
				}
				return status.Error(codes.Aborted, "simulated conflict before retire_at write")
			}
			return nil
		}
		retiring.retireAttempt = func() error {
			if attempts.Add(1) == 2 {
				// Before attempt 2 starts reading, let the competing insert commit.
				writeRow <- true
				if err := <-wroteRow; err != nil {
					return err
				}
			}
			return nil
		}

		res, err := retiring.RetireLease(ctx, ref)
		close(writeRow)
		writerWG.Wait()
		if err != nil {
			t.Fatal(err)
		}
		if attempts.Load() != 2 || res.Outcome != RetireOpenRow || res.OpenAuthorizationID != lateAuth {
			t.Fatalf("attempts=%d result=%+v, want 2 attempts and RetireOpenRow(%s)", attempts.Load(), res, lateAuth)
		}
		if at := leaseRetireAt(t, db, ref); at.Valid {
			t.Fatalf("lease retired after competing row committed before retry: %v", at)
		}
	})
}

// leasedInsertWithRetireCheck exercises the retire_at half of the section 4.1
// writers' rule: inside one read-write transaction, it reads tr_lease.retire_at
// (and admit_floor, which it does not enforce here because these fixtures carry
// no floor) and inserts the open authorization row naming the lease only if the
// lease is present and not yet retired.
func leasedInsertWithRetireCheck(ctx context.Context, db *spanner.Client, ref LeaseRef, authID string) (bool, error) {
	inserted := false
	_, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		inserted = false
		row, err := txn.ReadRow(ctx, "tr_lease", ref.key(), []string{"retire_at", "admit_floor"})
		if spanner.ErrCode(err) == codes.NotFound {
			return nil
		}
		if err != nil {
			return err
		}
		var retireAt, admitFloor spanner.NullTime
		if err := row.Columns(&retireAt, &admitFloor); err != nil {
			return err
		}
		if retireAt.Valid {
			return nil
		}
		inserted = true
		return txn.BufferWrite([]*spanner.Mutation{spanner.InsertMap("tr_gateway_authorization", map[string]any{
			"authorization_id":       authID,
			"workspace_id":           ref.Workspace,
			"key_hash":               "kh",
			"model_id":               "m",
			"provider":               "p",
			"usage_type":             "Credits",
			"estimated_microdollars": int64(1),
			"settled":                false,
			"created_at":             time.Now().UTC(),
			"lease_id":               ref.LeaseID,
		})})
	})
	return inserted, err
}

// TestRetireOrdersAgainstInsertReadingRetireAt verifies both serializable
// orders between a leased insert that reads tr_lease.retire_at first and each
// retiring path (CloseLease, MarkPackDone, RetireLease), driven deterministically
// with channels, and verifies by RPC trace that each retiring transaction runs
// its keyed index seek on tr_gateway_authorization_by_lease before updating
// tr_lease.retire_at.
func TestRetireOrdersAgainstInsertReadingRetireAt(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()

	type retirePath struct {
		name  string
		setup func(t *testing.T) (LeaseRef, func() error)
	}
	paths := []retirePath{
		{
			name: "CloseLease",
			setup: func(t *testing.T) (LeaseRef, func() error) {
				ref, v, read := withPacks(t, s, 2)
				for pv := int64(1); pv <= 2; pv++ {
					if ok, err := s.MarkPackDone(ctx, ref, pv); err != nil || !ok {
						t.Fatalf("mark pack %d: %v %v", pv, ok, err)
					}
				}
				return ref, func() error {
					c, err := s.CloseLease(ctx, ref, v, read, time.Now())
					if err != nil {
						return err
					}
					if c.Refused != "" {
						return status.Errorf(codes.FailedPrecondition, "refused: %s", c.Refused)
					}
					return nil
				}
			},
		},
		{
			name: "MarkPackDone",
			setup: func(t *testing.T) (LeaseRef, func() error) {
				ref, v, read := withPacks(t, s, 2)
				if ok, err := s.MarkPackDone(ctx, ref, 1); err != nil || !ok {
					t.Fatalf("mark pack 1: %v %v", ok, err)
				}
				closeOf(t, s, ref, v, read)
				return ref, func() error {
					ok, err := s.MarkPackDone(ctx, ref, 2)
					if err != nil {
						return err
					}
					if !ok {
						return status.Error(codes.FailedPrecondition, "pack not marked")
					}
					return nil
				}
			},
		},
		{
			name: "RetireLease",
			setup: func(t *testing.T) (LeaseRef, func() error) {
				ref, v, read := withPacks(t, s, 2)
				tmp := storetest.UniqueID("gwa")
				insertAuthRowOn(t, shared, tmp, ref.Workspace, &ref.LeaseID, false)
				closeOf(t, s, ref, v, read)
				for pv := int64(1); pv <= 2; pv++ {
					if ok, err := s.MarkPackDone(ctx, ref, pv); err != nil || !ok {
						t.Fatalf("mark pack %d: %v %v", pv, ok, err)
					}
				}
				settleAuthRowOn(t, shared, tmp)
				return ref, func() error {
					_, err := s.RetireLease(ctx, ref)
					return err
				}
			},
		},
	}

	for _, p := range paths {
		t.Run(p.name+"/insert before retirement", func(t *testing.T) {
			ref, retire := p.setup(t)
			authID := storetest.UniqueID("gwa")
			insertDone := make(chan struct{})
			var inserted bool
			var insertErr, retireErr error
			var wg sync.WaitGroup
			wg.Add(2)
			go func() {
				defer wg.Done()
				inserted, insertErr = leasedInsertWithRetireCheck(ctx, shared, ref, authID)
				close(insertDone)
			}()
			go func() {
				defer wg.Done()
				<-insertDone
				retireErr = retire()
			}()
			wg.Wait()
			if insertErr != nil || retireErr != nil {
				t.Fatalf("insertErr=%v retireErr=%v", insertErr, retireErr)
			}
			if !inserted {
				t.Fatal("insert before retirement did not insert row")
			}
			if at := leaseRetireAt(t, shared, ref); at.Valid {
				t.Fatalf("lease retired after insert committed: %v", at)
			}
		})

		t.Run(p.name+"/retirement before insert", func(t *testing.T) {
			ref, retire := p.setup(t)
			authID := storetest.UniqueID("gwa")
			retireDone := make(chan struct{})
			var inserted bool
			var insertErr, retireErr error
			var wg sync.WaitGroup
			wg.Add(2)
			go func() {
				defer wg.Done()
				retireErr = retire()
				close(retireDone)
			}()
			go func() {
				defer wg.Done()
				<-retireDone
				inserted, insertErr = leasedInsertWithRetireCheck(ctx, shared, ref, authID)
			}()
			wg.Wait()
			if insertErr != nil || retireErr != nil {
				t.Fatalf("insertErr=%v retireErr=%v", insertErr, retireErr)
			}
			if inserted {
				t.Fatal("insert after retirement inserted a row under a retired lease")
			}
			if at := leaseRetireAt(t, shared, ref); !at.Valid {
				t.Fatal("lease was not retired")
			}
			// Confirm no open row was written for this lease.
			var found bool
			if err := shared.Single().ReadWithOptions(ctx, "tr_gateway_authorization",
				spanner.Key{ref.LeaseID, false}.AsPrefix(), []string{"authorization_id"},
				&spanner.ReadOptions{Index: authByLeaseIndex, Limit: 1}).Do(func(*spanner.Row) error {
				found = true
				return nil
			}); err != nil || found {
				t.Fatalf("open row after rejected insert: found=%v err=%v", found, err)
			}
		})
	}

	// Verify by RPC trace that CloseLease, MarkPackDone, and RetireLease each
	// run the keyed index read on tr_gateway_authorization_by_lease with
	// limit 1 and prefix (leaseID, false) inside the same read-write
	// transaction (matching transaction id) before updating tr_lease.retire_at,
	// and that RetireLease stops at its early state and retire_at checks.
	t.Run("seek precedes retire_at write in every retiring transaction", func(t *testing.T) {
		type rpcEvent struct {
			kind   string
			index  string
			limit  int64
			sql    string
			tag    string
			txn    *spannerpb.TransactionSelector
			keySet *spannerpb.KeySet
		}
		var mu sync.Mutex
		var events []rpcEvent
		note := func(m any) {
			mu.Lock()
			defer mu.Unlock()
			switch r := m.(type) {
			case *spannerpb.ReadRequest:
				events = append(events, rpcEvent{
					kind:   "read:" + r.GetTable(),
					index:  r.GetIndex(),
					limit:  r.GetLimit(),
					tag:    r.GetRequestOptions().GetRequestTag(),
					txn:    proto.Clone(r.GetTransaction()).(*spannerpb.TransactionSelector),
					keySet: proto.Clone(r.GetKeySet()).(*spannerpb.KeySet),
				})
			case *spannerpb.ExecuteSqlRequest:
				events = append(events, rpcEvent{
					kind: "sql",
					sql:  strings.Join(strings.Fields(r.GetSql()), " "),
					tag:  r.GetRequestOptions().GetRequestTag(),
					txn:  proto.Clone(r.GetTransaction()).(*spannerpb.TransactionSelector),
				})
			}
		}
		take := func() []rpcEvent {
			mu.Lock()
			defer mu.Unlock()
			out := events
			events = nil
			return out
		}
		client, err := emulator.Client(ctx, "spike",
			option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(func(ctx context.Context, method string, req, reply any,
				cc *grpc.ClientConn, invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
				note(req)
				return invoker(ctx, method, req, reply, cc, opts...)
			})),
			option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(func(ctx context.Context, desc *grpc.StreamDesc,
				cc *grpc.ClientConn, method string, streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
				st, err := streamer(ctx, desc, cc, method, opts...)
				if err != nil {
					return st, err
				}
				return &rpcStream{ClientStream: st, note: note}, nil
			})))
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(client.Close)
		rs, err := New(client, testConfig())
		if err != nil {
			t.Fatal(err)
		}

		assertSeekBeforeRetire := func(name, wantTag, wantLeaseID string, evs []rpcEvent) {
			t.Helper()
			seekIdx, writeIdx := -1, -1
			for i, e := range evs {
				if e.tag != wantTag {
					continue
				}
				if e.kind == "read:tr_gateway_authorization" && e.index == authByLeaseIndex && e.limit == 1 {
					seekIdx = i
				}
				if e.kind == "sql" && strings.Contains(e.sql, "UPDATE tr_lease") && strings.Contains(e.sql, "retire_at") {
					writeIdx = i
				}
			}
			if seekIdx < 0 || writeIdx < 0 || seekIdx >= writeIdx {
				t.Fatalf("%s: seekIdx=%d writeIdx=%d in %+v", name, seekIdx, writeIdx, evs)
			}
			seek, write := evs[seekIdx], evs[writeIdx]
			if seek.txn.GetSingleUse() != nil || seek.txn.GetBegin() != nil || len(seek.txn.GetId()) == 0 {
				t.Fatalf("%s: seek transaction selector = %v, want existing transaction id", name, seek.txn)
			}
			if write.txn.GetSingleUse() != nil || write.txn.GetBegin() != nil || len(write.txn.GetId()) == 0 {
				t.Fatalf("%s: retire_at write transaction selector = %v, want existing transaction id", name, write.txn)
			}
			if !bytes.Equal(seek.txn.GetId(), write.txn.GetId()) {
				t.Fatalf("%s: seek txn id %x != retire_at write txn id %x", name, seek.txn.GetId(), write.txn.GetId())
			}
			wantKeySet := &spannerpb.KeySet{
				Ranges: []*spannerpb.KeyRange{{
					StartKeyType: &spannerpb.KeyRange_StartClosed{
						StartClosed: &structpb.ListValue{Values: []*structpb.Value{
							structpb.NewStringValue(wantLeaseID),
							structpb.NewBoolValue(false),
						}},
					},
					EndKeyType: &spannerpb.KeyRange_EndClosed{
						EndClosed: &structpb.ListValue{Values: []*structpb.Value{
							structpb.NewStringValue(wantLeaseID),
							structpb.NewBoolValue(false),
						}},
					},
				}},
			}
			if !proto.Equal(seek.keySet, wantKeySet) {
				t.Fatalf("%s: seek keySet = %v, want prefix (%q, false)", name, seek.keySet, wantLeaseID)
			}
		}

		assertEarlyNotEligible := func(name, wantTag string, evs []rpcEvent) {
			t.Helper()
			var matched []rpcEvent
			for _, e := range evs {
				if e.tag == wantTag {
					matched = append(matched, e)
				}
			}
			if len(matched) != 1 || matched[0].kind != "read:tr_lease" {
				t.Fatalf("%s: expected only initial tr_lease read before early return, got %+v", name, matched)
			}
		}

		// CloseLease
		ref1, v1, read1 := withPacks(t, rs, 2)
		for pv := int64(1); pv <= 2; pv++ {
			if ok, err := rs.MarkPackDone(ctx, ref1, pv); err != nil || !ok {
				t.Fatalf("mark %d: %v %v", pv, ok, err)
			}
		}
		take()
		if c, err := rs.CloseLease(ctx, ref1, v1, read1, time.Now()); err != nil || c.Refused != "" {
			t.Fatalf("close: %+v %v", c, err)
		}
		assertSeekBeforeRetire("CloseLease", tag("close"), ref1.LeaseID, take())

		// MarkPackDone
		ref2, v2, read2 := withPacks(t, rs, 2)
		if ok, err := rs.MarkPackDone(ctx, ref2, 1); err != nil || !ok {
			t.Fatalf("mark 1: %v %v", ok, err)
		}
		closeOf(t, rs, ref2, v2, read2)
		take()
		if ok, err := rs.MarkPackDone(ctx, ref2, 2); err != nil || !ok {
			t.Fatalf("mark 2: %v %v", ok, err)
		}
		assertSeekBeforeRetire("MarkPackDone", tag("mark-pack-done"), ref2.LeaseID, take())

		// RetireLease
		ref3, v3, read3 := withPacks(t, rs, 2)
		tmp := storetest.UniqueID("gwa")
		insertAuthRowOn(t, shared, tmp, ref3.Workspace, &ref3.LeaseID, false)
		closeOf(t, rs, ref3, v3, read3)
		for pv := int64(1); pv <= 2; pv++ {
			if ok, err := rs.MarkPackDone(ctx, ref3, pv); err != nil || !ok {
				t.Fatalf("mark %d: %v %v", pv, ok, err)
			}
		}
		settleAuthRowOn(t, shared, tmp)
		take()
		if res, err := rs.RetireLease(ctx, ref3); err != nil || res.Outcome != RetireRetired {
			t.Fatalf("retire: %+v %v", res, err)
		}
		assertSeekBeforeRetire("RetireLease", tag("retire"), ref3.LeaseID, take())

		// RetireLease on an already-retired lease returns at the early
		// retireAt.Valid check without querying packs, open rows, or updating.
		take()
		if res, err := rs.RetireLease(ctx, ref3); err != nil || res.Outcome != RetireNotEligible {
			t.Fatalf("retire already-retired lease: %+v %v", res, err)
		}
		assertEarlyNotEligible("RetireLease(already retired)", tag("retire"), take())

		// RetireLease on an open lease with no pending work returns at the
		// early state != "closed" check without running further queries or DML.
		openRef := grantLease(t, rs, 10, 100)
		take()
		if res, err := rs.RetireLease(ctx, openRef); err != nil || res.Outcome != RetireNotEligible {
			t.Fatalf("retire open lease: %+v %v", res, err)
		}
		assertEarlyNotEligible("RetireLease(open, no pending work)", tag("retire"), take())
	})
}

type rpcStream struct {
	grpc.ClientStream
	note     func(any)
	noteRecv func(any)
}

func (s *rpcStream) SendMsg(m any) error {
	s.note(m)
	return s.ClientStream.SendMsg(m)
}

func (s *rpcStream) RecvMsg(m any) error {
	err := s.ClientStream.RecvMsg(m)
	if err == nil && s.noteRecv != nil {
		s.noteRecv(m)
	}
	return err
}

// TestScanUnretiredUsesIndexIsBoundedAndFollowsState verifies that
// ScanUnretired uses tr_lease_by_retirement, is bounded per call, pages in key
// order, and lists a lease only while it is closed and not retired.
func TestScanUnretiredUsesIndexIsBoundedAndFollowsState(t *testing.T) {
	if !strings.Contains(scanUnretiredSQL, "FORCE_INDEX=tr_lease_by_retirement") ||
		!strings.Contains(scanUnretiredSQL, "state = 'closed' AND retire_at IS NULL") ||
		!strings.Contains(scanUnretiredSQL, "LIMIT @limit") {
		t.Fatalf("scanUnretiredSQL = %q", scanUnretiredSQL)
	}
	s, db := ownStore(t, "scanunret")
	ctx := context.Background()
	if _, err := s.ScanUnretired(ctx, LeaseRef{}, 0); err == nil {
		t.Fatal("ScanUnretired with limit 0 did not fail")
	}

	// Open and draining leases are not listed.
	openRef := grantOn(t, s, db, "ws-a-open")
	drainingRef := grantOn(t, s, db, "ws-b-draining")
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, drainingRef); err != nil || !ok {
		t.Fatalf("mark draining: %v %v", ok, err)
	}
	if got, err := s.ScanUnretired(ctx, LeaseRef{}, 10); err != nil || len(got) != 0 {
		t.Fatalf("open %v and draining %v listed as unretired closed: %+v %v", openRef, drainingRef, got, err)
	}

	// Create three closed unretired leases (kept by open rows) across
	// workspaces and verify bounded paging in (workspace_id, lease_id) order.
	var want []LeaseRef
	keepers := map[LeaseRef]string{}
	for _, ws := range []string{"ws-c1", "ws-c2", "ws-c3"} {
		ref := grantOn(t, s, db, ws)
		v, read := drainAndCommitOn(t, s, ref)
		authID := storetest.UniqueID("gwa")
		insertAuthRowOn(t, db, authID, ws, &ref.LeaseID, false)
		if c, err := s.CloseLease(ctx, ref, v, read, time.Now()); err != nil || c.Refused != "" {
			t.Fatalf("close %s: %+v %v", ws, c, err)
		}
		if ok, err := s.MarkPackDone(ctx, ref, v); err != nil || !ok {
			t.Fatalf("mark %s: %v %v", ws, ok, err)
		}
		want = append(want, ref)
		keepers[ref] = authID
	}

	page1, err := s.ScanUnretired(ctx, LeaseRef{}, 2)
	if err != nil || len(page1) != 2 {
		t.Fatalf("page 1 (limit 2): %+v %v", page1, err)
	}
	page2, err := s.ScanUnretired(ctx, page1[len(page1)-1], 2)
	if err != nil || len(page2) != 1 {
		t.Fatalf("page 2 (limit 2): %+v %v", page2, err)
	}
	page3, err := s.ScanUnretired(ctx, page2[len(page2)-1], 2)
	if err != nil || len(page3) != 0 {
		t.Fatalf("page 3: %+v %v", page3, err)
	}
	got := append(page1, page2...)
	if !slices.Equal(got, want) {
		t.Fatalf("paged unretired leases %+v, want %+v", got, want)
	}

	// Once a lease retires, it leaves the listing immediately.
	settleAuthRowOn(t, db, keepers[want[1]])
	if res, err := s.RetireLease(ctx, want[1]); err != nil || res.Outcome != RetireRetired {
		t.Fatalf("retire middle lease: %+v %v", res, err)
	}
	after, err := s.ScanUnretired(ctx, LeaseRef{}, 10)
	if err != nil || !slices.Equal(after, []LeaseRef{want[0], want[2]}) {
		t.Fatalf("after retiring %v: got %+v %v", want[1], after, err)
	}
}

// TestWorkspaceStatusCountsKeptLeaseUntilSwept verifies WorkspaceStatus,
// WorkspaceStatus.Done, and WorkspaceKeptLeases before and after the
// retirement sweep retires a lease kept by an open row.
func TestWorkspaceStatusCountsKeptLeaseUntilSwept(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	if _, err := shared.Apply(ctx, []*spanner.Mutation{
		storetest.Enabled(ws),
		storetest.Member(owner.Node, owner.Epoch),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(100), "trust_tier": int64(3),
		}),
	}); err != nil {
		t.Fatal(err)
	}

	makeKept := func() (LeaseRef, string) {
		req := GrantRequest{Workspace: ws, LeaseID: NewLeaseID(), Region: "us-central1", Owner: owner, Amount: 10}
		if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
			t.Fatalf("grant: %+v %v", got, err)
		}
		ref := LeaseRef{Workspace: ws, LeaseID: req.LeaseID}
		v, read := drainAndCommitOn(t, s, ref)
		authID := storetest.UniqueID("gwa")
		insertAuthRowOn(t, shared, authID, ws, &ref.LeaseID, false)
		if c, err := s.CloseLease(ctx, ref, v, read, time.Now()); err != nil || c.Refused != "" {
			t.Fatalf("close: %+v %v", c, err)
		}
		if ok, err := s.MarkPackDone(ctx, ref, v); err != nil || !ok {
			t.Fatalf("mark: %v %v", ok, err)
		}
		return ref, authID
	}

	ref1, auth1 := makeKept()
	ref2, auth2 := makeKept()

	// ClosedUnretired must be counted even while the workspace is still enabled.
	stEnabled, err := s.WorkspaceStatus(ctx, ws)
	if err != nil {
		t.Fatal(err)
	}
	doneEnabled, whyEnabled := stEnabled.Done()
	if doneEnabled || !stEnabled.Enabled || stEnabled.Closed != 2 || stEnabled.ClosedUnretired != 2 ||
		!slices.Equal(whyEnabled, []string{"it is enabled", "2 closed leases are not retired"}) {
		t.Fatalf("status while enabled with kept leases: %+v done=%v why=%q", stEnabled, doneEnabled, whyEnabled)
	}

	if _, _, err := s.SetWorkspace(ctx, ws, false, Reason{Kind: HoldOperator}); err != nil {
		t.Fatal(err)
	}

	st, err := s.WorkspaceStatus(ctx, ws)
	if err != nil {
		t.Fatal(err)
	}
	preSweepReadTS := st.ReadTS
	done, why := st.Done()
	if done || st.Closed != 2 || st.ClosedUnretired != 2 || !slices.Equal(why, []string{"2 closed leases are not retired"}) {
		t.Fatalf("status with kept leases: %+v done=%v why=%q", st, done, why)
	}
	// WorkspaceKeptLeases respects its limit and reports more.
	one, more, err := s.WorkspaceKeptLeases(ctx, ws, 1)
	if err != nil || len(one) != 1 || !more {
		t.Fatalf("kept leases (limit 1): %+v more=%v err=%v", one, more, err)
	}
	all, more, err := s.WorkspaceKeptLeases(ctx, ws, 10)
	if err != nil || more || len(all) != 2 {
		t.Fatalf("kept leases (limit 10): %+v more=%v err=%v", all, more, err)
	}
	wantKept := map[string]string{ref1.LeaseID: auth1, ref2.LeaseID: auth2}
	for _, k := range all {
		if wantKept[k.LeaseID] != k.OpenAuthorizationID {
			t.Fatalf("kept lease %+v, want open row %q", k, wantKept[k.LeaseID])
		}
	}

	// Settle both rows and retire both leases via the sweep path.
	for _, pair := range []struct {
		ref  LeaseRef
		auth string
	}{{ref1, auth1}, {ref2, auth2}} {
		settleAuthRowOn(t, shared, pair.auth)
		if res, err := s.RetireLease(ctx, pair.ref); err != nil || res.Outcome != RetireRetired {
			t.Fatalf("retire %v: %+v %v", pair.ref, res, err)
		}
	}

	st, err = s.WorkspaceStatus(ctx, ws)
	if err != nil {
		t.Fatal(err)
	}
	done, why = st.Done()
	if !done || len(why) != 0 || st.Closed != 2 || st.ClosedUnretired != 0 {
		t.Fatalf("status after sweep: %+v done=%v why=%q", st, done, why)
	}
	after, more, err := s.WorkspaceKeptLeases(ctx, ws, 10)
	if err != nil || more || len(after) != 0 {
		t.Fatalf("kept leases after sweep: %+v more=%v err=%v", after, more, err)
	}
	// Reading at the earlier WorkspaceStatus.ReadTS still agrees with the
	// pre-sweep count and open rows, even after both rows settled and retired.
	atBefore, more, err := s.WorkspaceKeptLeasesAt(ctx, ws, 10, preSweepReadTS)
	if err != nil || more || len(atBefore) != 2 {
		t.Fatalf("kept leases at pre-sweep ReadTS: %+v more=%v err=%v", atBefore, more, err)
	}
	for _, k := range atBefore {
		if wantKept[k.LeaseID] != k.OpenAuthorizationID {
			t.Fatalf("kept lease at pre-sweep ReadTS %+v, want open row %q", k, wantKept[k.LeaseID])
		}
	}
}

// TestMarkClosedPackReturnsFalseWhenSeekFails verifies that if the open-row
// seek inside markClosedPack fails, MarkPackDone rolls back the mark and
// returns marked=false alongside the error.
func TestMarkClosedPackReturnsFalseWhenSeekFails(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	var failSeek atomic.Bool
	client, err := emulator.Client(ctx, "spike",
		option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(func(ctx context.Context, desc *grpc.StreamDesc,
			cc *grpc.ClientConn, method string, streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
			st, err := streamer(ctx, desc, cc, method, opts...)
			if err != nil {
				return st, err
			}
			return &failAuthReadStream{ClientStream: st, fail: &failSeek}, nil
		})))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}

	ref, v, read := withPacks(t, s, 2)
	if ok, err := s.MarkPackDone(ctx, ref, 1); err != nil || !ok {
		t.Fatalf("mark 1: %v %v", ok, err)
	}
	closeOf(t, s, ref, v, read)

	failSeek.Store(true)
	marked, err := s.MarkPackDone(ctx, ref, 2)
	if err == nil || marked {
		t.Fatalf("MarkPackDone with failing seek: marked=%v err=%v, want marked=false and non-nil error", marked, err)
	}
	if pending := pendingOf(t, ref); pending != 1 {
		t.Fatalf("pack was not rolled back after seek error: %d pending, want 1", pending)
	}
	if at := leaseRetireAt(t, shared, ref); at.Valid {
		t.Fatalf("lease retired despite seek error: %v", at)
	}
}

type failAuthReadStream struct {
	grpc.ClientStream
	fail   *atomic.Bool
	failed bool
}

func (s *failAuthReadStream) SendMsg(m any) error {
	if s.fail.Load() {
		if r, ok := m.(*spannerpb.ReadRequest); ok && r.GetTable() == "tr_gateway_authorization" {
			s.failed = true
			return status.Error(codes.PermissionDenied, "injected auth index read failure")
		}
	}
	return s.ClientStream.SendMsg(m)
}

func (s *failAuthReadStream) RecvMsg(m any) error {
	if s.failed {
		return status.Error(codes.PermissionDenied, "injected auth index read failure")
	}
	return s.ClientStream.RecvMsg(m)
}
