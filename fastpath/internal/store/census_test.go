package store

import (
	"bytes"
	"context"
	"errors"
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

	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

func leaseAdmitFloor(t *testing.T, db *spanner.Client, ref LeaseRef) spanner.NullTime {
	t.Helper()
	row, err := db.Single().ReadRow(context.Background(), "tr_lease", ref.key(), []string{"admit_floor"})
	if err != nil {
		t.Fatal(err)
	}
	var at spanner.NullTime
	if err := row.Column(0, &at); err != nil {
		t.Fatal(err)
	}
	return at
}

func seedLeaseState(t *testing.T, db *spanner.Client, ws, leaseID, state string, retireAt, admitFloor *time.Time) {
	t.Helper()
	now := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	row := map[string]any{
		"workspace_id":       ws,
		"lease_id":           leaseID,
		"region":             "us-central1",
		"workspace_shard":    int64(0),
		"owner_node":         "node-1",
		"owner_epoch":        int64(1),
		"state":              state,
		"granted":            int64(100),
		"allocation":         int64(100),
		"expiry":             now.Add(time.Hour),
		"key_status_version": int64(1),
	}
	if state == "draining" || state == "closed" {
		row["expiry"] = now
		row["fence_time"] = now
		row["drained_by"] = "auditor"
	}
	if state == "closed" {
		row["closed_at"] = now
		row["close_kind"] = "auditor"
	}
	if retireAt != nil {
		row["retire_at"] = *retireAt
	}
	if admitFloor != nil {
		row["admit_floor"] = *admitFloor
	}
	if _, err := db.Apply(context.Background(), []*spanner.Mutation{spanner.InsertMap("tr_lease", row)}); err != nil {
		t.Fatal(err)
	}
}

func insertAuthAt(t *testing.T, db *spanner.Client, authID, ws string, leaseID *string, settled bool, createdAt time.Time) {
	t.Helper()
	row := map[string]any{
		"authorization_id":       authID,
		"workspace_id":           ws,
		"key_hash":               "kh",
		"model_id":               "m",
		"provider":               "p",
		"usage_type":             "Credits",
		"estimated_microdollars": int64(1),
		"settled":                settled,
		"created_at":             createdAt,
	}
	if leaseID != nil {
		row["lease_id"] = *leaseID
	}
	if _, err := db.Apply(context.Background(), []*spanner.Mutation{spanner.InsertMap("tr_gateway_authorization", row)}); err != nil {
		t.Fatal(err)
	}
}

func TestLeaseCensusRefusesEarlierThanOneHour(t *testing.T) {
	s, db := ownStore(t, "cenref")
	ctx := context.Background()
	ws := "ws-ref"
	lease := NewLeaseID()
	seedLeaseState(t, db, ws, lease, "open", nil, nil)

	// Anchor in the past relative to wall clock, with injected now 1ns short of 1h.
	anchor := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	got, err := s.LeaseCensus(ctx, LeaseCensusOptions{
		T:     anchor,
		Now:   anchor.Add(time.Hour - time.Nanosecond),
		Apply: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	if !got.Refused || got.FloorsRaised != 0 || got.LeasesListed != 0 || !got.Cutoff.Equal(anchor.Add(time.Minute)) {
		t.Fatalf("expected refusal before 1h: %+v", got)
	}
	if f := leaseAdmitFloor(t, db, LeaseRef{Workspace: ws, LeaseID: lease}); f.Valid {
		t.Fatalf("refused census raised floor: %v", f)
	}

	// Spanner read timestamp guard: even with a skewed future caller clock, a T
	// whose T+1h is still after Spanner's read timestamp is refused.
	recentT := time.Now().UTC().Add(-10 * time.Minute)
	gotSkew, err := s.LeaseCensus(ctx, LeaseCensusOptions{
		T:     recentT,
		Now:   recentT.Add(2 * time.Hour),
		Apply: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	if !gotSkew.Refused || gotSkew.FloorsRaised != 0 || gotSkew.ReadAt.IsZero() {
		t.Fatalf("expected refusal from Spanner read timestamp: %+v", gotSkew)
	}
	if f := leaseAdmitFloor(t, db, LeaseRef{Workspace: ws, LeaseID: lease}); f.Valid {
		t.Fatalf("skew-refused census raised floor: %v", f)
	}

	// Exactly one hour after anchor is allowed.
	okRes, err := s.LeaseCensus(ctx, LeaseCensusOptions{
		T:     anchor,
		Now:   anchor.Add(time.Hour),
		Apply: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	if okRes.Refused || okRes.FloorsRaised != 1 || len(okRes.FoundLeaseIDs) != 0 {
		t.Fatalf("at exact 1h boundary: %+v", okRes)
	}
	if _, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: anchor.Add(time.Hour), TxnTimeout: -time.Second}); err == nil {
		t.Fatal("negative txn timeout was accepted")
	}
}

func TestLeaseCensusFloorsStatesCutoffAndDryRun(t *testing.T) {
	s, db := ownStore(t, "cenflr")
	ctx := context.Background()
	anchor := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	cutoff := anchor.Add(time.Minute)
	now := anchor.Add(2 * time.Hour)
	lower := cutoff.Add(-time.Second)
	higher := cutoff.Add(5 * time.Minute)
	retiredAt := anchor.Add(-time.Hour)

	openNil := NewLeaseID()
	drainLow := NewLeaseID()
	closedEq := NewLeaseID()
	openHigh := NewLeaseID()
	closedRet := NewLeaseID()

	seedLeaseState(t, db, "ws-1", openNil, "open", nil, nil)
	seedLeaseState(t, db, "ws-2", drainLow, "draining", nil, &lower)
	seedLeaseState(t, db, "ws-3", closedEq, "closed", nil, &cutoff)
	seedLeaseState(t, db, "ws-4", openHigh, "open", nil, &higher)
	seedLeaseState(t, db, "ws-5", closedRet, "closed", &retiredAt, nil)

	// Open row strictly before cutoff under drainLow -> fails and lists drainLow.
	insertAuthAt(t, db, "a-before", "ws-2", &drainLow, false, cutoff.Add(-time.Microsecond))
	// Open row exactly at cutoff under openNil -> passes.
	insertAuthAt(t, db, "a-at", "ws-1", &openNil, false, cutoff)
	// Open row after cutoff under closedEq -> passes.
	insertAuthAt(t, db, "a-after", "ws-3", &closedEq, false, cutoff.Add(time.Microsecond))
	// Settled row before cutoff under openHigh -> passes.
	insertAuthAt(t, db, "a-settled", "ws-4", &openHigh, true, cutoff.Add(-time.Hour))

	// Dry run raises nothing, reports 2 floors that would rise, and lists drainLow.
	dry, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: false, PageSize: 1})
	if err != nil {
		t.Fatal(err)
	}
	if dry.Applied || dry.Refused || dry.LeasesListed != 4 || dry.LeasesChecked != 4 || dry.LeasesSkippedRetired != 0 ||
		dry.FloorsRaised != 0 || dry.WouldRaiseFloors != 2 || dry.FloorsAlreadyAtOrAbove != 2 ||
		!slices.Equal(dry.FoundLeaseIDs, []string{drainLow}) {
		t.Fatalf("dry run: %+v", dry)
	}
	if f := leaseAdmitFloor(t, db, LeaseRef{Workspace: "ws-1", LeaseID: openNil}); f.Valid {
		t.Fatalf("dry run raised openNil floor: %v", f)
	}
	if f := leaseAdmitFloor(t, db, LeaseRef{Workspace: "ws-2", LeaseID: drainLow}); !f.Valid || !f.Time.Equal(lower) {
		t.Fatalf("dry run changed drainLow floor: %v", f)
	}

	// Apply raises openNil and drainLow to cutoff, keeps closedEq at cutoff, never lowers openHigh, ignores closedRet.
	res, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true, PageSize: 1})
	if err != nil {
		t.Fatal(err)
	}
	if !res.Applied || res.LeasesListed != 4 || res.LeasesChecked != 4 ||
		res.FloorsRaised != 2 || res.WouldRaiseFloors != 0 || res.FloorsAlreadyAtOrAbove != 2 ||
		!slices.Equal(res.FoundLeaseIDs, []string{drainLow}) {
		t.Fatalf("apply: %+v", res)
	}
	if f := leaseAdmitFloor(t, db, LeaseRef{Workspace: "ws-1", LeaseID: openNil}); !f.Valid || !f.Time.Equal(cutoff) {
		t.Fatalf("openNil floor = %v, want %v", f, cutoff)
	}
	if f := leaseAdmitFloor(t, db, LeaseRef{Workspace: "ws-2", LeaseID: drainLow}); !f.Valid || !f.Time.Equal(cutoff) {
		t.Fatalf("drainLow floor = %v, want %v", f, cutoff)
	}
	if f := leaseAdmitFloor(t, db, LeaseRef{Workspace: "ws-3", LeaseID: closedEq}); !f.Valid || !f.Time.Equal(cutoff) {
		t.Fatalf("closedEq floor = %v, want %v", f, cutoff)
	}
	if f := leaseAdmitFloor(t, db, LeaseRef{Workspace: "ws-4", LeaseID: openHigh}); !f.Valid || !f.Time.Equal(higher) {
		t.Fatalf("openHigh floor was lowered: %v, want %v", f, higher)
	}
	if f := leaseAdmitFloor(t, db, LeaseRef{Workspace: "ws-5", LeaseID: closedRet}); f.Valid {
		t.Fatalf("already-retired lease got a floor: %v", f)
	}

	// Before settling a-before, re-running with the floor already at cutoff
	// raises 0 floors and must still seek and report drainLow.
	stillOpen, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true})
	if err != nil {
		t.Fatal(err)
	}
	if stillOpen.FloorsRaised != 0 || stillOpen.FloorsAlreadyAtOrAbove != 4 || !slices.Equal(stillOpen.FoundLeaseIDs, []string{drainLow}) {
		t.Fatalf("repeat census while pre-cutoff row still open: %+v", stillOpen)
	}

	// Once the pre-cutoff row settles, re-running passes and raises 0 floors.
	settleAuthRowOn(t, db, "a-before")
	pass, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true})
	if err != nil {
		t.Fatal(err)
	}
	if pass.FloorsRaised != 0 || pass.FloorsAlreadyAtOrAbove != 4 || len(pass.FoundLeaseIDs) != 0 {
		t.Fatalf("after settling pre-cutoff row: %+v", pass)
	}
}

func TestLeaseCensusSameWorkspacePaginationTie(t *testing.T) {
	s, db := ownStore(t, "centie")
	ctx := context.Background()
	ws := "ws-tie"
	anchor := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	cutoff := anchor.Add(time.Minute)
	now := anchor.Add(2 * time.Hour)
	retiredAt := anchor.Add(-time.Hour)

	var wantFound []string
	var wantAll []LeaseRef
	for _, state := range []string{"open", "draining", "closed"} {
		ids := []string{NewLeaseID(), NewLeaseID(), NewLeaseID()}
		slices.Sort(ids)
		for _, id := range ids {
			seedLeaseState(t, db, ws, id, state, nil, nil)
			wantAll = append(wantAll, LeaseRef{Workspace: ws, LeaseID: id})
		}
		insertAuthAt(t, db, "a-"+state+"-at", ws, &ids[0], false, cutoff)
		insertAuthAt(t, db, "a-"+state+"-old", ws, &ids[2], false, cutoff.Add(-time.Microsecond))
		wantFound = append(wantFound, ids[2])
	}
	seedLeaseState(t, db, ws, NewLeaseID(), "closed", &retiredAt, nil)
	slices.Sort(wantFound)

	for _, ps := range []int{1, 2} {
		refs, _, err := s.ListUnretiredLeases(ctx, ps)
		if err != nil {
			t.Fatalf("pageSize=%d: %v", ps, err)
		}
		if !slices.Equal(refs, wantAll) {
			t.Fatalf("pageSize=%d: got %v, want %v", ps, refs, wantAll)
		}
	}

	res, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true, PageSize: 1})
	if err != nil {
		t.Fatal(err)
	}
	if res.LeasesListed != 9 || res.LeasesChecked != 9 || res.FloorsRaised != 9 || !slices.Equal(res.FoundLeaseIDs, wantFound) {
		t.Fatalf("same-workspace paginated census: %+v, want found=%v", res, wantFound)
	}
}

func TestLeaseCensusSeeksWhenFloorAlreadyMeetsCutoff(t *testing.T) {
	s, db := ownStore(t, "cenflreq")
	ctx := context.Background()
	anchor := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	cutoff := anchor.Add(time.Minute)
	higher := cutoff.Add(5 * time.Minute)
	now := anchor.Add(2 * time.Hour)

	lEq, lHigh := NewLeaseID(), NewLeaseID()
	seedLeaseState(t, db, "ws-eq", lEq, "open", nil, &cutoff)
	seedLeaseState(t, db, "ws-high", lHigh, "open", nil, &higher)
	insertAuthAt(t, db, "a-eq-old", "ws-eq", &lEq, false, cutoff.Add(-time.Microsecond))
	insertAuthAt(t, db, "a-high-old", "ws-high", &lHigh, false, cutoff.Add(-time.Microsecond))
	wantFound := []string{lEq, lHigh}
	slices.Sort(wantFound)

	dry, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: false})
	if err != nil {
		t.Fatal(err)
	}
	if dry.WouldRaiseFloors != 0 || dry.FloorsRaised != 0 || dry.FloorsAlreadyAtOrAbove != 2 || !slices.Equal(dry.FoundLeaseIDs, wantFound) {
		t.Fatalf("dry run skipped seek when floor met cutoff: %+v", dry)
	}

	res, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true})
	if err != nil {
		t.Fatal(err)
	}
	if res.FloorsRaised != 0 || res.FloorsAlreadyAtOrAbove != 2 || !slices.Equal(res.FoundLeaseIDs, wantFound) {
		t.Fatalf("apply skipped seek when floor met cutoff: %+v", res)
	}
	if f := leaseAdmitFloor(t, db, LeaseRef{Workspace: "ws-high", LeaseID: lHigh}); !f.Valid || !f.Time.Equal(higher) {
		t.Fatalf("lHigh floor changed: %v, want %v", f, higher)
	}

	settleAuthRowOn(t, db, "a-eq-old")
	settleAuthRowOn(t, db, "a-high-old")
	pass, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true})
	if err != nil {
		t.Fatal(err)
	}
	if len(pass.FoundLeaseIDs) != 0 {
		t.Fatalf("after settling pre-cutoff rows: %+v", pass)
	}
}

func TestLeaseCensusLeaseGrantedAfterListing(t *testing.T) {
	s, db := ownStore(t, "cengrant")
	ctx := context.Background()
	ws := "ws-grant"
	anchor := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	cutoff := anchor.Add(time.Minute)
	now := anchor.Add(2 * time.Hour)

	ref1 := grantOn(t, s, db, ws)
	var ref2 LeaseRef
	var once sync.Once
	s.censusBeforeLease = func(LeaseRef) {
		once.Do(func() {
			req := GrantRequest{Workspace: ws, LeaseID: NewLeaseID(), Region: "us-central1", Owner: owner, Amount: 10}
			got, err := s.Grant(ctx, req)
			if err != nil || got.Refused != "" {
				t.Errorf("post-list grant: %+v %v", got, err)
				return
			}
			ref2 = LeaseRef{Workspace: ws, LeaseID: req.LeaseID}
			insertAuthAt(t, db, "a-post-list", ws, &ref2.LeaseID, false, cutoff.Add(-time.Second))
		})
	}
	t.Cleanup(func() { s.censusBeforeLease = nil })

	// Pass 1 skips the lease granted after enumeration (it receives no floor from pass 1).
	res1, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true})
	if err != nil {
		t.Fatal(err)
	}
	if ref2.LeaseID == "" {
		t.Fatal("post-list grant did not run")
	}
	if res1.LeasesListed != 1 || res1.LeasesChecked != 1 || res1.FloorsRaised != 1 || len(res1.FoundLeaseIDs) != 0 {
		t.Fatalf("pass 1: %+v", res1)
	}
	if f := leaseAdmitFloor(t, db, ref1); !f.Valid || !f.Time.Equal(cutoff) {
		t.Fatalf("ref1 floor = %v, want %v", f, cutoff)
	}
	if f := leaseAdmitFloor(t, db, ref2); f.Valid {
		t.Fatalf("post-list lease ref2 got floor during pass 1: %v", f)
	}

	// Pass 2 lists both leases, floors ref2, and finds its row.
	res2, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true})
	if err != nil {
		t.Fatal(err)
	}
	if res2.LeasesListed != 2 || res2.LeasesChecked != 2 || res2.FloorsRaised != 1 || res2.FloorsAlreadyAtOrAbove != 1 ||
		!slices.Equal(res2.FoundLeaseIDs, []string{ref2.LeaseID}) {
		t.Fatalf("pass 2: %+v", res2)
	}
	if f := leaseAdmitFloor(t, db, ref2); !f.Valid || !f.Time.Equal(cutoff) {
		t.Fatalf("ref2 floor after pass 2 = %v, want %v", f, cutoff)
	}
}

func TestLeaseCensusSkipsLeaseRetiredBetweenListAndTransaction(t *testing.T) {
	s, db := ownStore(t, "censkip")
	ctx := context.Background()
	ws := "ws-skip"
	ref := grantOn(t, s, db, ws)
	v, read := drainAndCommitOn(t, s, ref)
	tmp := storetest.UniqueID("gwa")
	insertAuthAt(t, db, tmp, ws, &ref.LeaseID, false, time.Date(2026, 10, 19, 9, 0, 0, 0, time.UTC))
	if c, err := s.CloseLease(ctx, ref, v, read, time.Now()); err != nil || c.Refused != "" {
		t.Fatalf("close: %+v %v", c, err)
	}
	if ok, err := s.MarkPackDone(ctx, ref, v); err != nil || !ok {
		t.Fatalf("mark pack: %v %v", ok, err)
	}
	settleAuthRowOn(t, db, tmp)

	hookRan := false
	s.censusBeforeLease = func(r LeaseRef) {
		hookRan = true
		rctx, cancel := context.WithTimeout(ctx, 10*time.Second)
		defer cancel()
		rr, err := s.RetireLease(rctx, r)
		if err != nil {
			t.Errorf("retire between list and census txn: %v", err)
		} else if rr.Outcome != RetireRetired {
			t.Errorf("expected RetireRetired, got %+v", rr)
		}
	}
	t.Cleanup(func() { s.censusBeforeLease = nil })

	anchor := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	res, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: anchor.Add(2 * time.Hour), Apply: true})
	if err != nil {
		t.Fatal(err)
	}
	if !hookRan {
		t.Fatal("censusBeforeLease hook did not run")
	}
	if res.LeasesListed != 1 || res.LeasesSkippedRetired != 1 || res.LeasesChecked != 0 || res.FloorsRaised != 0 || len(res.FoundLeaseIDs) != 0 {
		t.Fatalf("expected skipped retired lease: %+v", res)
	}
	if f := leaseAdmitFloor(t, db, ref); f.Valid {
		t.Fatalf("retired lease got a floor: %v", f)
	}
}

func censusInsertRows(ws, leaseID string, createdAt time.Time) (gwauth.AuthorizationRow, gwauth.ReservationRow) {
	aid := storetest.UniqueID("gwa")
	rid := storetest.UniqueID("res")
	scope := ws + "#kh#" + storetest.UniqueID("idem")
	return gwauth.AuthorizationRow{
			AuthorizationID: aid, WorkspaceID: ws, KeyHash: "kh", ReservationID: rid,
			ModelID: "m", Provider: "p", UsageType: "Credits", EstimatedMicrodollars: 10,
			CreatedAt: createdAt, Payload: `{"id":"` + aid + `","workspace_id":"` + ws + `","credit_reservation_id":"` + rid + `"}`,
			IdempotencyFingerprint: "fp", StageDBootKid: "kid", LeaseID: leaseID,
		}, gwauth.ReservationRow{
			ReservationID: rid, WorkspaceID: ws, KeyHash: "kh", HoldUsageType: "Credits",
			AuthorizationID: aid, IdempotencyScope: scope, IdempotencyFingerprint: "fp",
			ExpiresAt: createdAt.Add(time.Hour),
		}
}

func TestLeaseCensusOrdersAgainstInsertLeasedAuthorization(t *testing.T) {
	anchor := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	cutoff := anchor.Add(time.Minute)
	now := anchor.Add(2 * time.Hour)
	oldCreated := cutoff.Add(-time.Second)

	t.Run("insert before census is found", func(t *testing.T) {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		s, db := ownStore(t, "cenord1")
		t.Cleanup(s.WaitLeasedInserts)
		ws := "ws-ord1"
		lease := NewLeaseID()
		seedLeaseState(t, db, ws, lease, "open", nil, nil)
		a, r := censusInsertRows(ws, lease, oldCreated)

		insertDone := make(chan struct{})
		var outcome InsertOutcome
		var res LeaseCensusResult
		var censusErr error
		var wg sync.WaitGroup
		wg.Add(2)
		go func() {
			defer wg.Done()
			outcome, _ = s.InsertLeasedAuthorization(ctx, a, r)
			close(insertDone)
		}()
		go func() {
			defer wg.Done()
			<-insertDone
			res, censusErr = s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true})
		}()
		wg.Wait()
		if outcome != Inserted || censusErr != nil {
			t.Fatalf("outcome=%v censusErr=%v", outcome, censusErr)
		}
		if !slices.Equal(res.FoundLeaseIDs, []string{lease}) || res.FloorsRaised != 1 {
			t.Fatalf("census after insert: %+v", res)
		}
	})

	t.Run("census before insert blocks older row", func(t *testing.T) {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		s, db := ownStore(t, "cenord2")
		t.Cleanup(s.WaitLeasedInserts)
		ws := "ws-ord2"
		lease := NewLeaseID()
		seedLeaseState(t, db, ws, lease, "open", nil, nil)
		a, r := censusInsertRows(ws, lease, oldCreated)

		censusDone := make(chan struct{})
		var outcome InsertOutcome
		var res LeaseCensusResult
		var censusErr error
		var wg sync.WaitGroup
		wg.Add(2)
		go func() {
			defer wg.Done()
			res, censusErr = s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true})
			close(censusDone)
		}()
		go func() {
			defer wg.Done()
			<-censusDone
			outcome, _ = s.InsertLeasedAuthorization(ctx, a, r)
		}()
		wg.Wait()
		if censusErr != nil || len(res.FoundLeaseIDs) != 0 || res.FloorsRaised != 1 {
			t.Fatalf("census before insert: %+v %v", res, censusErr)
		}
		if outcome != AdmitFloor {
			t.Fatalf("insert after census: %v, want AdmitFloor", outcome)
		}
		if _, err := db.Single().ReadRow(ctx, "tr_gateway_authorization", spanner.Key{a.AuthorizationID}, []string{"authorization_id"}); !errors.Is(err, spanner.ErrRowNotFound) {
			t.Fatalf("refused insert wrote authorization row: %v", err)
		}
		if _, err := db.Single().ReadRow(ctx, "tr_reservation", spanner.Key{r.ReservationID}, []string{"reservation_id"}); !errors.Is(err, spanner.ErrRowNotFound) {
			t.Fatalf("refused insert wrote reservation row: %v", err)
		}
		// An insert at the raised cutoff still succeeds.
		aEq, rEq := censusInsertRows(ws, lease, cutoff)
		if outEq, _ := s.InsertLeasedAuthorization(ctx, aEq, rEq); outEq != Inserted {
			t.Fatalf("insert at cutoff: %v, want Inserted", outEq)
		}
	})

	t.Run("aborted census retries and sees newly committed insert", func(t *testing.T) {
		if emulator == nil {
			t.Skip(skipped)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		dbName := storetest.UniqueID("cenord3")[:20]
		rawDB, err := emulator.Database(ctx, dbName, nil)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(rawDB.Close)
		insertStore, err := New(rawDB, testConfig())
		if err != nil {
			t.Fatal(err)
		}
		// Registered after rawDB.Close so LIFO cleanup waits before closing rawDB.
		t.Cleanup(insertStore.WaitLeasedInserts)
		if err := insertStore.WarmSession(); err != nil {
			t.Fatal(err)
		}

		ws := "ws-ord3"
		lease := NewLeaseID()
		seedLeaseState(t, rawDB, ws, lease, "open", nil, nil)
		a, r := censusInsertRows(ws, lease, oldCreated)

		type insertResult struct {
			out  InsertOutcome
			code codes.Code
		}
		var attempts, commitCalls atomic.Int32
		var sawSeek1, insertRan atomic.Bool
		var rollbackErr error
		var gotInsert insertResult
		doInsert := make(chan struct{}, 1)
		inserted := make(chan insertResult, 1)
		var wg sync.WaitGroup
		wg.Add(1)
		go func() {
			defer wg.Done()
			select {
			case _, ok := <-doInsert:
				if !ok {
					return
				}
			case <-ctx.Done():
				return
			}
			insertRan.Store(true)
			out, code := insertStore.InsertLeasedAuthorization(ctx, a, r)
			inserted <- insertResult{out: out, code: code}
		}()

		client, err := emulator.Client(ctx, dbName,
			option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(func(fctx context.Context, method string,
				req, reply any, cc *grpc.ClientConn, invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
				if method == commitMethod && commitCalls.Add(1) == 1 {
					// Roll back attempt 1's transaction on the emulator before
					// calling InsertLeasedAuthorization and returning a synthetic
					// Aborted: Spanner v1.88 skips Rollback on Aborted, and the
					// emulator allows only one active read-write transaction per
					// database at a time, so leaving attempt 1 open can starve
					// InsertLeasedAuthorization past its 1.5s InsertDeadline.
					if cr, ok := req.(*spannerpb.CommitRequest); ok && len(cr.GetTransactionId()) > 0 {
						_, rollbackErr = spannerpb.NewSpannerClient(cc).Rollback(ctx, &spannerpb.RollbackRequest{
							Session:       cr.GetSession(),
							TransactionId: cr.GetTransactionId(),
						})
					} else {
						rollbackErr = errors.New("attempt 1 CommitRequest missing transaction id")
					}
					if rollbackErr != nil {
						return rollbackErr
					}
					doInsert <- struct{}{}
					select {
					case gotInsert = <-inserted:
					case <-fctx.Done():
						return status.FromContextError(fctx.Err()).Err()
					case <-ctx.Done():
						return status.Error(codes.DeadlineExceeded, "competing insert wait timed out")
					}
					return status.Error(codes.Aborted, "simulated conflict before commit")
				}
				return invoker(fctx, method, req, reply, cc, opts...)
			})))
		if err != nil {
			close(doInsert)
			wg.Wait()
			t.Fatal(err)
		}
		t.Cleanup(client.Close)
		s, err := New(client, testConfig())
		if err != nil {
			close(doInsert)
			wg.Wait()
			t.Fatal(err)
		}
		s.censusAttempt = func(LeaseRef) error {
			attempts.Add(1)
			return nil
		}
		s.censusAfterSeek = func(LeaseRef) error {
			if attempts.Load() == 1 {
				sawSeek1.Store(true)
			}
			return nil
		}
		t.Cleanup(func() {
			s.censusAttempt = nil
			s.censusAfterSeek = nil
		})

		res, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true})
		close(doInsert)
		wg.Wait()
		if rollbackErr != nil {
			t.Fatalf("rollback attempt 1: %v", rollbackErr)
		}
		if !sawSeek1.Load() || !insertRan.Load() {
			t.Fatalf("sawSeek1=%v insertRan=%v commitCalls=%d err=%v", sawSeek1.Load(), insertRan.Load(), commitCalls.Load(), err)
		}
		if gotInsert.out != Inserted {
			t.Fatalf("competing insert: outcome=%v code=%v (census err=%v)", gotInsert.out, gotInsert.code, err)
		}
		if err != nil {
			t.Fatal(err)
		}
		if attempts.Load() != 2 || commitCalls.Load() != 2 || !slices.Equal(res.FoundLeaseIDs, []string{lease}) || res.FloorsRaised != 1 {
			t.Fatalf("attempts=%d commitCalls=%d res=%+v", attempts.Load(), commitCalls.Load(), res)
		}
	})
}

func TestLeaseCensusScansPastNewerOpenRows(t *testing.T) {
	s, db := ownStore(t, "censcan")
	ctx := context.Background()
	anchor := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	cutoff := anchor.Add(time.Minute)
	now := anchor.Add(2 * time.Hour)

	ws := "ws-scan"
	lease := NewLeaseID()
	seedLeaseState(t, db, ws, lease, "open", nil, nil)

	// In tr_gateway_authorization_by_lease, entries for (lease_id, false) sort
	// by the base primary key authorization_id ascending. Place rows after and
	// at the cutoff first, the pre-cutoff row later, and another post-cutoff
	// row after it so the scan must continue past earlier keys and stop early.
	insertAuthAt(t, db, "a-1", ws, &lease, false, cutoff.Add(10*time.Minute))
	insertAuthAt(t, db, "a-2", ws, &lease, false, cutoff)
	insertAuthAt(t, db, "a-3", ws, &lease, false, cutoff.Add(-time.Microsecond))
	insertAuthAt(t, db, "a-4", ws, &lease, false, cutoff.Add(20*time.Minute))

	dry, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: false})
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(dry.FoundLeaseIDs, []string{lease}) {
		t.Fatalf("dry run missed later pre-cutoff row: %+v", dry)
	}

	res, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true})
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(res.FoundLeaseIDs, []string{lease}) || res.FloorsRaised != 1 {
		t.Fatalf("apply missed later pre-cutoff row: %+v", res)
	}
	if f := leaseAdmitFloor(t, db, LeaseRef{Workspace: ws, LeaseID: lease}); !f.Valid || !f.Time.Equal(cutoff) {
		t.Fatalf("floor = %v, want %v", f, cutoff)
	}

	settleAuthRowOn(t, db, "a-3")
	pass, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: anchor, Now: now, Apply: true})
	if err != nil {
		t.Fatal(err)
	}
	if len(pass.FoundLeaseIDs) != 0 {
		t.Fatalf("after settling pre-cutoff row: %+v", pass)
	}
}

func TestLeaseCensusTransactionShape(t *testing.T) {
	type rpcEvent struct {
		kind     string
		index    string
		columns  []string
		limit    int64
		sql      string
		tag      string
		txnTag   string
		priority spannerpb.RequestOptions_Priority
		txn      *spannerpb.TransactionSelector
		keySet   *spannerpb.KeySet
		hasDL    bool
		dl       time.Time
		at       time.Time
	}
	var mu sync.Mutex
	var events []rpcEvent
	note := func(ictx context.Context, m any) {
		dl, hasDL := ictx.Deadline()
		now := time.Now()
		mu.Lock()
		defer mu.Unlock()
		switch r := m.(type) {
		case *spannerpb.CommitRequest:
			events = append(events, rpcEvent{
				kind:     "commit",
				txnTag:   r.GetRequestOptions().GetTransactionTag(),
				priority: r.GetRequestOptions().GetPriority(),
				hasDL:    hasDL,
				dl:       dl,
				at:       now,
			})
		case *spannerpb.ReadRequest:
			events = append(events, rpcEvent{
				kind:     "read:" + r.GetTable(),
				index:    r.GetIndex(),
				columns:  slices.Clone(r.GetColumns()),
				limit:    r.GetLimit(),
				tag:      r.GetRequestOptions().GetRequestTag(),
				priority: r.GetRequestOptions().GetPriority(),
				txn:      proto.Clone(r.GetTransaction()).(*spannerpb.TransactionSelector),
				keySet:   proto.Clone(r.GetKeySet()).(*spannerpb.KeySet),
				hasDL:    hasDL,
				dl:       dl,
				at:       now,
			})
		case *spannerpb.ExecuteSqlRequest:
			events = append(events, rpcEvent{
				kind:     "sql",
				sql:      strings.Join(strings.Fields(r.GetSql()), " "),
				tag:      r.GetRequestOptions().GetRequestTag(),
				priority: r.GetRequestOptions().GetPriority(),
				txn:      proto.Clone(r.GetTransaction()).(*spannerpb.TransactionSelector),
				hasDL:    hasDL,
				dl:       dl,
				at:       now,
			})
		}
	}
	take := func() []rpcEvent {
		mu.Lock()
		out := events
		events = nil
		mu.Unlock()
		return out
	}
	s, rawDB, _ := interceptedStore(t, "centrace",
		func(ictx context.Context, _ string, req any, invoke func() error) error {
			note(ictx, req)
			return invoke()
		},
		func(ictx context.Context, _ string, msg any) error {
			note(ictx, msg)
			return nil
		})

	ws := "ws-tr"
	lease1, lease2 := NewLeaseID(), NewLeaseID()
	seedLeaseState(t, rawDB, ws, lease1, "open", nil, nil)
	seedLeaseState(t, rawDB, ws, lease2, "open", nil, nil)
	anchor := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)

	makePrefix := func(lease string) *spannerpb.KeySet {
		return &spannerpb.KeySet{
			Ranges: []*spannerpb.KeyRange{{
				StartKeyType: &spannerpb.KeyRange_StartClosed{
					StartClosed: &structpb.ListValue{Values: []*structpb.Value{
						structpb.NewStringValue(lease),
						structpb.NewBoolValue(false),
					}},
				},
				EndKeyType: &spannerpb.KeyRange_EndClosed{
					EndClosed: &structpb.ListValue{Values: []*structpb.Value{
						structpb.NewStringValue(lease),
						structpb.NewBoolValue(false),
					}},
				},
			}},
		}
	}
	wantKeySets := map[string]*spannerpb.KeySet{lease1: makePrefix(lease1), lease2: makePrefix(lease2)}
	assertSeekRead := func(name string, seek rpcEvent) string {
		t.Helper()
		if seek.index != authByLeaseIndex {
			t.Fatalf("%s: seek index = %q, want %q", name, seek.index, authByLeaseIndex)
		}
		if !slices.Equal(seek.columns, []string{"created_at", "authorization_id"}) {
			t.Fatalf("%s: seek columns = %q, want [created_at authorization_id]", name, seek.columns)
		}
		if seek.limit != 0 {
			t.Fatalf("%s: seek limit = %d, want 0", name, seek.limit)
		}
		if seek.priority != spannerpb.RequestOptions_PRIORITY_LOW {
			t.Fatalf("%s: seek priority = %v, want PRIORITY_LOW", name, seek.priority)
		}
		if seek.txn.GetSingleUse() != nil || seek.txn.GetBegin() != nil || len(seek.txn.GetId()) == 0 {
			t.Fatalf("%s: seek transaction selector = %v, want existing transaction id", name, seek.txn)
		}
		for id, ks := range wantKeySets {
			if proto.Equal(seek.keySet, ks) {
				return id
			}
		}
		t.Fatalf("%s: seek keySet = %v, did not match %q or %q", name, seek.keySet, lease1, lease2)
		return ""
	}

	parentCtx, cancel := context.WithTimeout(context.Background(), 10*time.Minute)
	defer cancel()
	parentDL, _ := parentCtx.Deadline()
	checkDL := func(label string, e rpcEvent) {
		t.Helper()
		if !e.hasDL || !e.dl.Before(parentDL.Add(-5*time.Minute)) || e.dl.Sub(e.at) > DefaultTxnTimeout+time.Second {
			t.Fatalf("%s deadline not bounded by DefaultTxnTimeout inside parent: hasDL=%v rem=%v", label, e.hasDL, e.dl.Sub(e.at))
		}
	}

	checkListing := func(name string, evs []rpcEvent) {
		t.Helper()
		firstCount, afterCount, listBegins := 0, 0, 0
		var listTxnID []byte
		for _, e := range evs {
			if e.kind != "sql" || !strings.Contains(e.sql, "FROM tr_lease") {
				continue
			}
			if e.tag != tag(censusOp) || e.priority != spannerpb.RequestOptions_PRIORITY_LOW {
				t.Fatalf("%s: listing query missing tag or PRIORITY_LOW: %+v", name, e)
			}
			if !strings.Contains(e.sql, "FORCE_INDEX=tr_lease_by_retirement") || !strings.Contains(e.sql, "LIMIT @limit") {
				t.Fatalf("%s: listing query missing index hint or limit: %+v", name, e)
			}
			if strings.Contains(e.sql, "workspace_id > @w") {
				afterCount++
			} else {
				firstCount++
			}
			if e.txn.GetSingleUse() != nil {
				t.Fatalf("%s: listing query used single-use txn: %+v", name, e)
			}
			if e.txn.GetBegin() != nil {
				if e.txn.GetBegin().GetReadOnly() == nil {
					t.Fatalf("%s: listing query did not begin read-only txn: %+v", name, e)
				}
				listBegins++
			} else if len(e.txn.GetId()) > 0 {
				if len(listTxnID) == 0 {
					listTxnID = e.txn.GetId()
				} else if !bytes.Equal(listTxnID, e.txn.GetId()) {
					t.Fatalf("%s: listing used multiple read-only txns: %x vs %x", name, listTxnID, e.txn.GetId())
				}
			}
		}
		if firstCount != 3 || afterCount != 2 || listBegins > 1 || len(listTxnID) == 0 {
			t.Fatalf("%s: expected 3 first + 2 after listing reads in one txn, got first=%d after=%d begins=%d id=%x",
				name, firstCount, afterCount, listBegins, listTxnID)
		}
	}

	// Dry run issues zero updates, zero commits, and seeks via index Read in
	// each lease's bounded read-only transaction (with PageSize 1 to cover both
	// listing page SQL variants).
	take()
	if _, err := s.LeaseCensus(parentCtx, LeaseCensusOptions{T: anchor, Now: anchor.Add(2 * time.Hour), Apply: false, PageSize: 1}); err != nil {
		t.Fatal(err)
	}
	dryEvs := take()
	checkListing("dry run", dryEvs)
	drySeen := map[string]bool{}
	dryLeaseReads := 0
	for _, e := range dryEvs {
		if e.kind == "commit" && e.txnTag == tag(censusOp) {
			t.Fatalf("dry run committed: %+v", e)
		}
		if e.kind == "sql" {
			if strings.Contains(e.sql, "UPDATE") || e.txn.GetBegin().GetReadWrite() != nil {
				t.Fatalf("dry run wrote: %+v", e)
			}
			if strings.Contains(e.sql, authByLeaseIndex) {
				t.Fatalf("dry run used ExecuteSql for seek: %+v", e)
			}
		}
		if e.kind == "read:tr_lease" {
			if e.tag != tag(censusOp) || e.priority != spannerpb.RequestOptions_PRIORITY_LOW {
				t.Fatalf("dry run lease read missing tag or PRIORITY_LOW: %+v", e)
			}
			if e.txn.GetSingleUse() != nil {
				t.Fatalf("dry run lease read used single-use txn: %+v", e)
			}
			checkDL("dry read:tr_lease", e)
			dryLeaseReads++
		}
		if e.kind == "read:tr_gateway_authorization" {
			if e.tag != tag(censusOp) {
				t.Fatalf("dry run seek missing tag: %+v", e)
			}
			checkDL("dry seek", e)
			drySeen[assertSeekRead("dry run", e)] = true
		}
	}
	if dryLeaseReads != 2 || len(drySeen) != 2 {
		t.Fatalf("dry run: leaseReads=%d seen=%v", dryLeaseReads, drySeen)
	}

	// Apply: listing runs in one read-only txn covering both page variants; each
	// lease's floor raise + index Read seek share one LOW-priority read-write
	// txn (including LOW commit priority) with raise first and a bounded deadline.
	take()
	if _, err := s.LeaseCensus(parentCtx, LeaseCensusOptions{T: anchor, Now: anchor.Add(2 * time.Hour), Apply: true, PageSize: 1}); err != nil {
		t.Fatal(err)
	}
	evs := take()
	checkListing("apply", evs)
	raiseIdxByTxn := map[string]int{}
	applySeen := map[string]bool{}
	commitCount := 0
	for i, e := range evs {
		switch e.kind {
		case "commit":
			if e.txnTag != tag(censusOp) {
				continue
			}
			commitCount++
			if e.priority != spannerpb.RequestOptions_PRIORITY_LOW {
				t.Fatalf("apply commit missing PRIORITY_LOW: %+v", e)
			}
			checkDL("apply commit", e)
		case "sql":
			if e.tag != tag(censusOp) || e.priority != spannerpb.RequestOptions_PRIORITY_LOW {
				t.Fatalf("apply sql missing tag or PRIORITY_LOW: %+v", e)
			}
			if strings.Contains(e.sql, authByLeaseIndex) {
				t.Fatalf("apply used ExecuteSql for seek: %+v", e)
			}
			if strings.Contains(e.sql, "UPDATE tr_lease SET admit_floor") {
				if e.txn.GetSingleUse() != nil || e.txn.GetBegin() != nil || len(e.txn.GetId()) == 0 {
					t.Fatalf("apply raise transaction selector = %v, want existing txn id", e.txn)
				}
				checkDL("apply raise", e)
				raiseIdxByTxn[string(e.txn.GetId())] = i
			}
		case "read:tr_lease":
			if e.tag != tag(censusOp) || e.priority != spannerpb.RequestOptions_PRIORITY_LOW {
				t.Fatalf("apply lease read missing tag or PRIORITY_LOW: %+v", e)
			}
			checkDL("apply read:tr_lease", e)
		case "read:tr_gateway_authorization":
			if e.tag != tag(censusOp) {
				t.Fatalf("apply seek missing tag: %+v", e)
			}
			checkDL("apply seek", e)
			id := assertSeekRead("apply", e)
			rIdx, ok := raiseIdxByTxn[string(e.txn.GetId())]
			if !ok || rIdx >= i {
				t.Fatalf("apply seek for %s (idx %d, txn %x) did not follow raise in same txn (%v)", id, i, e.txn.GetId(), raiseIdxByTxn)
			}
			applySeen[id] = true
		}
	}
	if len(raiseIdxByTxn) != 2 || len(applySeen) != 2 || commitCount != 2 {
		t.Fatalf("apply: raises=%d seen=%v commits=%d", len(raiseIdxByTxn), applySeen, commitCount)
	}
}

func TestLeaseCensusNotFoundPropagatesAndErrorsSanitized(t *testing.T) {
	ctx := context.Background()
	anchor := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	now := anchor.Add(2 * time.Hour)
	ws := "ws-secret-census-999"
	lease := NewLeaseID()

	assertCleanErr := func(t *testing.T, err error, wantCode codes.Code, wantLease bool) {
		t.Helper()
		if err == nil {
			t.Fatalf("expected %v error, got nil", wantCode)
		}
		if errors.Is(err, spanner.ErrRowNotFound) {
			t.Fatalf("generic error matched spanner.ErrRowNotFound: %v", err)
		}
		if got := spanner.ErrCode(err); got != wantCode {
			t.Fatalf("ErrCode = %v, want %v (err=%v)", got, wantCode, err)
		}
		msg := err.Error()
		for _, forbidden := range []string{ws, "[" + ws} {
			if strings.Contains(msg, forbidden) {
				t.Fatalf("error leaked %q: %s", forbidden, msg)
			}
		}
		if wantLease && !strings.Contains(msg, lease) {
			t.Fatalf("error %q missing lease id %q", msg, lease)
		}
		if !strings.Contains(msg, wantCode.String()) {
			t.Fatalf("error %q missing code %q", msg, wantCode.String())
		}
	}

	for _, apply := range []bool{false, true} {
		name := "dry_notfound_lease"
		if apply {
			name = "apply_notfound_lease"
		}
		t.Run(name, func(t *testing.T) {
			sctx, cancel := context.WithTimeout(ctx, 30*time.Second)
			defer cancel()
			s, rawDB, _ := interceptedStore(t, "cennf", nil, func(_ context.Context, _ string, msg any) error {
				if r, ok := msg.(*spannerpb.ReadRequest); ok && r.GetTable() == "tr_lease" {
					return status.Errorf(codes.NotFound, "database not found for [%s, %s]", ws, lease)
				}
				return nil
			})
			seedLeaseState(t, rawDB, ws, lease, "open", nil, nil)
			_, err := s.LeaseCensus(sctx, LeaseCensusOptions{T: anchor, Now: now, Apply: apply})
			assertCleanErr(t, err, codes.NotFound, true)
		})
	}

	t.Run("list_error_sanitized", func(t *testing.T) {
		sctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		s, _, _ := interceptedStore(t, "cenlisterr", nil, func(_ context.Context, _ string, msg any) error {
			if r, ok := msg.(*spannerpb.ExecuteSqlRequest); ok && strings.Contains(r.GetSql(), "tr_lease") {
				return status.Errorf(codes.PermissionDenied, "denied on [%s]", ws)
			}
			return nil
		})
		_, err := s.LeaseCensus(sctx, LeaseCensusOptions{T: anchor, Now: now, Apply: false})
		assertCleanErr(t, err, codes.PermissionDenied, false)
	})

	t.Run("per_lease_txn_timeout_enforced", func(t *testing.T) {
		s, rawDB, _ := interceptedStore(t, "centmo", nil, func(ictx context.Context, _ string, msg any) error {
			if r, ok := msg.(*spannerpb.ReadRequest); ok && r.GetTable() == "tr_gateway_authorization" {
				<-ictx.Done()
				return status.FromContextError(ictx.Err()).Err()
			}
			return nil
		})
		seedLeaseState(t, rawDB, ws, lease, "open", nil, nil)
		parentCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		began := time.Now()
		_, err := s.LeaseCensus(parentCtx, LeaseCensusOptions{
			T:          anchor,
			Now:        now,
			Apply:      true,
			TxnTimeout: 80 * time.Millisecond,
		})
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("expected DeadlineExceeded, got %v", err)
		}
		if took := time.Since(began); took > 5*time.Second {
			t.Fatalf("per-lease timeout took too long: %v", took)
		}
		assertCleanErr(t, err, codes.DeadlineExceeded, true)
	})
}
