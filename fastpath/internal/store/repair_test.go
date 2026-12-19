package store

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
)

// repairBed is a database of its own with a lease and its pack of winners a to d,
// whose digests are their ids.
func repairBed(t *testing.T) (s *Store, db *spanner.Client, ref LeaseRef, winners []UnstagedWinner) {
	t.Helper()
	s, db = isolatedCompareStore(t)
	ref = LeaseRef{"ws-1", "lease-1"}
	var in []Winner
	for _, id := range []string{"a", "b", "c", "d"} {
		w := Winner{AuthorizationID: id, Kind: "settle", Charge: 4, Work: []byte(`{"v":1}`)}
		in = append(in, w)
		winners = append(winners, UnstagedWinner{Winner: w, Digest: testDigest32(id)})
	}
	apply(t, db, spanner.InsertMap("tr_lease", leaseRow(ref.Workspace, ref.LeaseID, time.Now().Add(time.Hour))),
		spanner.InsertMap("tr_lease_winners", map[string]any{"workspace_id": ref.Workspace, "lease_id": ref.LeaseID,
			"commit_version": int64(7), "pack": encodeTestPack(t, in), "winner_count": int64(len(in))}))
	return s, db, ref, winners
}

// entries are the rows of tr_lease_quarantine, each id's reason.
func entries(t *testing.T, s *Store) map[string]string {
	t.Helper()
	got, err := s.ReadQuarantine(context.Background(), "", MaxRepair)
	if err != nil {
		t.Fatal(err)
	}
	out := map[string]string{}
	for _, e := range got {
		out[e.ID] = e.Reason
	}
	return out
}

// Of a pack's winners, those go to the table whose own record is not staged; an entry
// that is there keeps its reason; and none goes of a pack whose work is done.
func TestQuarantineUnstagedKeepsWhatHasNoRecord(t *testing.T) {
	s, db, ref, winners := repairBed(t)
	ctx := context.Background()
	staged := []StagedRecord{{AuthorizationID: "a", Digest: testDigest32("a"), Ref: ref, Body: []byte("{}"), MessageID: "1"},
		// Another record of b's, which is not what it won with.
		{AuthorizationID: "b", Digest: testDigest32("other"), Ref: ref, Body: []byte("{}"), MessageID: "2"}}
	if errs, err := s.StageRecords(ctx, staged); err != nil || slices.ContainsFunc(errs, func(err error) bool { return err != nil }) {
		t.Fatal(errs, err)
	}
	m, err := quarantineEntry(ref, winners[2].Winner, QuarantineReservation, []byte("its record"))
	if err != nil {
		t.Fatal(err)
	}
	apply(t, db, m)
	before := time.Now()
	for range 2 {
		kept, err := s.QuarantineUnstaged(ctx, ref, 7, winners)
		if err != nil || !slices.Equal(kept, []string{"b", "c", "d"}) {
			t.Fatalf("kept %v, %v", kept, err)
		}
	}
	got, err := s.ReadQuarantine(ctx, "", MaxRepair)
	if err != nil {
		t.Fatal(err)
	}
	for i, want := range []struct{ id, reason string }{{"b", QuarantineMissing}, {"c", QuarantineReservation}, {"d", QuarantineMissing}} {
		if len(got) != 3 || got[i].ID != want.id || got[i].Reason != want.reason || got[i].Ref != ref ||
			!reflect.DeepEqual(got[i].Winner, winners[i+1].Winner) || got[i].At.Before(before.Add(-time.Minute)) {
			t.Fatalf("the entries %+v", got)
		}
	}
	// A pack that is not there is an error, and one that is done has nothing to keep.
	if _, err := s.QuarantineUnstaged(ctx, ref, 8, winners); err == nil {
		t.Error("a pack that is not there had its winners kept")
	}
	if err := s.ClearMissing(ctx, []string{"b", "c", "d"}); err != nil {
		t.Fatal(err)
	}
	apply(t, db, spanner.UpdateMap("tr_lease_winners", map[string]any{"workspace_id": ref.Workspace, "lease_id": ref.LeaseID,
		"commit_version": int64(7), "work_done_at": time.Now()}))
	if kept, err := s.QuarantineUnstaged(ctx, ref, 7, winners); err != nil || len(kept) != 0 {
		t.Errorf("kept %v of a pack that is done, %v", kept, err)
	}
	if got := entries(t, s); !maps.Equal(got, map[string]string{"c": QuarantineReservation}) {
		t.Errorf("the entries %v", got)
	}
}

// What is asked of no winner, or of too many, reaches no database.
func TestRepairAsksNothingForNoWinner(t *testing.T) {
	s, ctx := &Store{}, context.Background()
	if kept, err := s.QuarantineUnstaged(ctx, LeaseRef{}, 1, nil); len(kept) != 0 || err != nil {
		t.Errorf("%v, %v", kept, err)
	}
	var local LocalError
	if _, err := s.QuarantineUnstaged(ctx, LeaseRef{}, 1, make([]UnstagedWinner, MaxRepair+1)); !errors.As(err, &local) {
		t.Errorf("%v", err)
	}
	if err := s.ClearMissing(ctx, nil); err != nil {
		t.Error(err)
	}
	if got, err := s.Retired(ctx, nil); len(got) != 0 || err != nil {
		t.Errorf("%v, %v", got, err)
	}
}

// The table is read a page at a time, in the order of the ids, past what cannot be
// read; and only what is there for want of a record is cleared.
func TestQuarantineIsReadInPagesAndClearedByReason(t *testing.T) {
	s, db, ref, winners := repairBed(t)
	ctx := context.Background()
	for i, reason := range []string{QuarantineMissing, QuarantineMissing, QuarantineRefused, QuarantineMissing} {
		m, err := quarantineEntry(ref, winners[i].Winner, reason, nil)
		if err != nil {
			t.Fatal(err)
		}
		apply(t, db, m)
	}
	another := `{"a":"z"}`
	for id, winner := range map[string]string{"b": "{", "d": another} {
		apply(t, db, spanner.UpdateMap("tr_lease_quarantine", map[string]any{"authorization_id": id, "winner": []byte(winner)}))
	}
	var pages []string
	for after := ""; ; {
		page, err := s.ReadQuarantine(ctx, after, 3)
		if err != nil {
			t.Fatal(err)
		}
		if len(page) == 0 {
			break
		}
		var ids string
		for _, e := range page {
			if readable := e.Winner.AuthorizationID == e.ID; readable != (e.ID == "a" || e.ID == "c") ||
				!readable && !reflect.DeepEqual(e.Winner, Winner{}) {
				t.Errorf("%s: its winner %+v", e.ID, e.Winner)
			}
			ids += e.ID
			after = e.ID
		}
		pages = append(pages, ids)
	}
	if !slices.Equal(pages, []string{"abc", "d"}) {
		t.Fatalf("the pages %v", pages)
	}
	if err := s.ClearMissing(ctx, []string{"a", "c", "nobody"}); err != nil {
		t.Fatal(err)
	}
	if got := entries(t, s); !maps.Equal(got, map[string]string{"b": QuarantineMissing, "c": QuarantineRefused, "d": QuarantineMissing}) {
		t.Errorf("the entries %v", got)
	}
}

// A lease has retired once it says so, or is gone.
func TestRetiredTellsWhichLeasesHave(t *testing.T) {
	s, db, open, _ := repairBed(t)
	closed, retired, gone := LeaseRef{"ws-1", "lease-2"}, LeaseRef{"ws-2", "lease-3"}, LeaseRef{"ws-2", "lease-4"}
	for _, ref := range []LeaseRef{closed, retired} {
		apply(t, db, spanner.InsertMap("tr_lease", leaseRow(ref.Workspace, ref.LeaseID, time.Now())))
	}
	const end = `UPDATE tr_lease SET state = 'closed', closed_at = CURRENT_TIMESTAMP(), close_kind = 'auditor', drained_by = 'owner',
		fence_time = TIMESTAMP_ADD(expiry, INTERVAL 1 SECOND)`
	run(t, db, spanner.Statement{SQL: end + ` WHERE workspace_id = 'ws-1' AND lease_id = 'lease-2'`},
		spanner.Statement{SQL: end + `, retire_at = CURRENT_TIMESTAMP() WHERE workspace_id = 'ws-2' AND lease_id = 'lease-3'`})
	got, err := s.Retired(context.Background(), []LeaseRef{open, closed, retired, gone, open})
	if want := map[LeaseRef]bool{open: false, closed: false, retired: true, gone: true}; err != nil || !maps.Equal(got, want) {
		t.Errorf("%v, %v, want %v", got, err, want)
	}
}

// Two nodes that give up on one pack at once make each entry once.
func TestQuarantineUnstagedFromTwoNodesAtOnce(t *testing.T) {
	s, _, ref, winners := repairBed(t)
	type answer struct {
		kept []string
		err  error
	}
	answers := make(chan answer)
	for range 2 {
		go func() {
			kept, err := s.QuarantineUnstaged(context.Background(), ref, 7, winners)
			answers <- answer{kept, err}
		}()
	}
	for range 2 {
		if a := <-answers; a.err != nil || fmt.Sprint(a.kept) != "[a b c d]" {
			t.Errorf("%v, %v", a.kept, a.err)
		}
	}
	if got := entries(t, s); len(got) != 4 {
		t.Errorf("the entries %v", got)
	}
}
