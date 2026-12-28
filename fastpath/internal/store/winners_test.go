package store

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"testing"

	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/structpb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// TestTheWinnersOfTheLeasesNamed, on the emulator: of a workspace's leases, an
// open one and a closed one whose packs agree with their rows, one that
// decides an authorization twice and one whose row books more than its packs
// charge, CheckLeaseWinners finds the problems of those named and no other,
// each whichever others are named with it and in whatever order; none for an
// ID that is no lease's, or is another workspace's; and all of them named,
// what CheckWinners finds.
func TestTheWinnersOfTheLeasesNamed(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ws := seedWorkspace(t, 1000)
	booked := func(workspace string, charges ...int64) LeaseRef {
		t.Helper()
		req := grantOf(workspace, 50)
		if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
			t.Fatalf("the grant: %+v %v", got, err)
		}
		ref := LeaseRef{req.Workspace, req.LeaseID}
		for i, charge := range charges {
			commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: int64(i), AppliedSeq: int64(i + 1),
				Money:   []MoneyOp{Book(charge, 0)},
				Winners: []Winner{{AuthorizationID: "auth", Kind: "settle", Charge: charge, RecordID: fmt.Sprintf("o%d", i)}}})
		}
		return ref
	}
	open, closed, twice, more := booked(ws, 7), booked(ws, 9), booked(ws, 3, 4), booked(ws, 5)
	elsewhere := booked(seedWorkspace(t, 1000), 1, 1)
	execLease(t, closed, closeIt)
	execLease(t, more, `UPDATE tr_lease SET consumed = consumed + 2 WHERE workspace_id = @w AND lease_id = @l`)
	twiceProblem := fmt.Sprintf("lease %s decides authorization auth twice: settle in pack 1 and settle in pack 2", twice.LeaseID)
	moreProblem := fmt.Sprintf("lease %s's retained packs charge 5, and its rows book 7 (7 on the donors and 0 past them)", more.LeaseID)
	for _, tc := range []struct {
		name string
		of   []string
		want []string
	}{
		{"none", nil, nil},
		{"the open one", []string{open.LeaseID}, nil},
		{"the closed one", []string{closed.LeaseID}, nil},
		{"both that agree", []string{closed.LeaseID, open.LeaseID}, nil},
		{"the one that decides twice", []string{twice.LeaseID}, []string{twiceProblem}},
		{"the one that books more", []string{more.LeaseID}, []string{moreProblem}},
		{"it and one that agrees", []string{more.LeaseID, open.LeaseID}, []string{moreProblem}},
		{"one of no lease", []string{NewLeaseID(), closed.LeaseID}, nil},
		{"another workspace's", []string{elsewhere.LeaseID}, nil},
		{"all, and that one", []string{more.LeaseID, elsewhere.LeaseID, twice.LeaseID, open.LeaseID, closed.LeaseID},
			[]string{twiceProblem, moreProblem}},
	} {
		got, err := s.CheckLeaseWinners(ctx, ws, tc.of)
		if err != nil || !slices.Equal(slices.Sorted(slices.Values(got)), slices.Sorted(slices.Values(tc.want))) {
			t.Errorf("%s: %q %v, want %q", tc.name, got, err, tc.want)
		}
	}
	all, err := s.CheckWinners(ctx, ws)
	if want := []string{twiceProblem, moreProblem}; err != nil ||
		!slices.Equal(slices.Sorted(slices.Values(all)), slices.Sorted(slices.Values(want))) {
		t.Errorf("CheckWinners: %q %v, want %q", all, err, want)
	}

	// The rows it is told which leases to name from: the workspace's own,
	// by their ID, a draining one not closed.
	execLease(t, twice, drainIt)
	execLease(t, more, `UPDATE tr_lease SET fault_usage = 6 WHERE workspace_id = @w AND lease_id = @l`)
	want := []LeaseBooking{
		{LeaseID: open.LeaseID, Version: 1, Consumed: 7},
		{LeaseID: closed.LeaseID, Closed: true, Version: 1, Consumed: 9},
		{LeaseID: twice.LeaseID, Version: 2, Consumed: 7},
		{LeaseID: more.LeaseID, Version: 1, Consumed: 7, FaultUsage: 6},
	}
	slices.SortFunc(want, func(a, b LeaseBooking) int { return strings.Compare(a.LeaseID, b.LeaseID) })
	if got, err := s.LeaseBookings(ctx, ws); err != nil || !slices.Equal(got, want) {
		t.Errorf("LeaseBookings: %+v %v, want %+v", got, err, want)
	}
	if got, err := s.LeaseBookings(ctx, storetest.UniqueID("none")); err != nil || len(got) != 0 {
		t.Errorf("LeaseBookings of a workspace without leases: %+v %v", got, err)
	}
}

// TestTheWinnersOfLeasesNamedAreReadInOneSnapshot, without a database: the
// packs and the rows are asked for in one read-only transaction, at low
// priority, each for the workspace and the leases named and those alone; and
// with none named nothing is asked.
func TestTheWinnersOfLeasesNamedAreReadInOneSnapshot(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), guard)
	defer cancel()
	fake, client := storetest.StartFakeSpanner(t)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	tx := []byte("the snapshot")
	fake.SetHandlers(storetest.FakeHandlers{
		ExecuteStreamingSql: func(req *spannerpb.ExecuteSqlRequest, stream spannerpb.Spanner_ExecuteStreamingSqlServer) error {
			meta := &spannerpb.ResultSetMetadata{RowType: &spannerpb.StructType{}}
			if req.GetTransaction().GetBegin() != nil {
				meta.Transaction = &spannerpb.Transaction{Id: tx}
			}
			return storetest.SendRows(stream, meta, nil, nil)
		},
	})
	if got, err := s.CheckLeaseWinners(ctx, "ws", nil); err != nil || got != nil || len(fake.StreamingSQLs()) != 0 {
		t.Fatalf("no lease named: %v %v, %d queries", got, err, len(fake.StreamingSQLs()))
	}
	if got, err := s.CheckLeaseWinners(ctx, "ws", []string{"l-2", "l-1"}); err != nil || len(got) != 0 {
		t.Fatalf("CheckLeaseWinners: %v %v", got, err)
	}
	want, err := structpb.NewStruct(map[string]any{"w": "ws", "leases": []any{"l-2", "l-1"}})
	if err != nil {
		t.Fatal(err)
	}
	asked := fake.StreamingSQLs()
	if len(asked) != 2 {
		t.Fatalf("%d queries, want the packs' and the rows'", len(asked))
	}
	for i, req := range asked {
		if !proto.Equal(req.GetParams(), want) {
			t.Errorf("query %d has the parameters %v, want %v", i, req.GetParams(), want)
		}
		if p := req.GetRequestOptions().GetPriority(); p != spannerpb.RequestOptions_PRIORITY_LOW {
			t.Errorf("query %d has priority %v", i, p)
		}
	}
	begin := asked[0].GetTransaction().GetBegin()
	if begin.GetReadOnly() == nil {
		// The client may begin it by its own call, and name it in both.
		if fake.BeginCount() != 1 || len(asked[0].GetTransaction().GetId()) == 0 ||
			string(asked[0].GetTransaction().GetId()) != string(asked[1].GetTransaction().GetId()) {
			t.Errorf("the queries ran in %v and %v", asked[0].GetTransaction(), asked[1].GetTransaction())
		}
	} else if string(asked[1].GetTransaction().GetId()) != string(tx) {
		t.Errorf("the rows were read in %v, not in the packs' snapshot", asked[1].GetTransaction())
	}
}
