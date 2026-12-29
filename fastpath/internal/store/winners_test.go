package store

import (
	"context"
	"fmt"
	"regexp"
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
	"google.golang.org/protobuf/types/known/structpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// TestTheWinnersOfTheLeasesNamed, on the emulator: of a workspace's leases, an
// open one and a closed one whose packs agree with their rows, one closed and
// retired whose row books more than they charge, one that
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
	closedMore, bare := booked(ws, 20), booked(ws)
	elsewhere := booked(seedWorkspace(t, 1000), 1, 1)
	execLease(t, closed, closeIt)
	execLease(t, closedMore, closeIt)
	// Its work is done as well, so its row may go: it has closed and retired
	// between two passes, and its packs are there to be checked all the same.
	if ok, err := s.MarkPackDone(ctx, closedMore, 1); err != nil || !ok {
		t.Fatalf("its pack marked: %v %v", ok, err)
	}
	var retiredAt spanner.NullTime
	row, err := shared.Single().ReadRow(ctx, "tr_lease", closedMore.key(), []string{"retire_at"})
	if err == nil {
		err = row.Column(0, &retiredAt)
	}
	if err != nil || !retiredAt.Valid {
		t.Fatalf("the closed lease with its work done: retired at %v, %v", retiredAt, err)
	}
	execLease(t, closedMore, `UPDATE tr_lease SET consumed = consumed + 1 WHERE workspace_id = @w AND lease_id = @l`)
	execLease(t, more, `UPDATE tr_lease SET consumed = consumed + 2 WHERE workspace_id = @w AND lease_id = @l`)
	// A lease that books, and has no pack at all.
	execLease(t, bare, `UPDATE tr_lease SET consumed = 3 WHERE workspace_id = @w AND lease_id = @l`)
	// Each problem by what it must name: its lease, and the authorization
	// decided twice, or what the packs charge and the row books.
	twiceProblem, moreProblem := []string{twice.LeaseID, "auth", "1", "2"}, []string{more.LeaseID, "5", "7"}
	closedMoreProblem, bareProblem := []string{closedMore.LeaseID, "20", "21"}, []string{bare.LeaseID, "0", "3"}
	tells := func(got []string, want ...[]string) bool {
		word := func(text, name string) bool {
			return regexp.MustCompile(`(^|[^\w-])` + regexp.QuoteMeta(name) + `($|[^\w-])`).MatchString(text)
		}
		for _, names := range want {
			if !slices.ContainsFunc(got, func(text string) bool {
				return !slices.ContainsFunc(names, func(name string) bool { return !word(text, name) })
			}) {
				return false
			}
		}
		return len(got) == len(want)
	}
	for _, tc := range []struct {
		name string
		of   []string
		want [][]string
	}{
		{"none", nil, nil},
		{"the open one", []string{open.LeaseID}, nil},
		{"the closed one", []string{closed.LeaseID}, nil},
		{"both that agree", []string{closed.LeaseID, open.LeaseID}, nil},
		{"the one that decides twice", []string{twice.LeaseID}, [][]string{twiceProblem}},
		{"the one that books more", []string{more.LeaseID}, [][]string{moreProblem}},
		{"the closed one that books more", []string{closedMore.LeaseID}, [][]string{closedMoreProblem}},
		{"the one that books without a pack", []string{bare.LeaseID}, [][]string{bareProblem}},
		{"it and one that agrees", []string{more.LeaseID, open.LeaseID}, [][]string{moreProblem}},
		{"one of no lease", []string{NewLeaseID(), closed.LeaseID}, nil},
		{"another workspace's", []string{elsewhere.LeaseID}, nil},
		{"all, and that one", []string{more.LeaseID, elsewhere.LeaseID, twice.LeaseID, open.LeaseID, closed.LeaseID, closedMore.LeaseID, bare.LeaseID},
			[][]string{twiceProblem, moreProblem, closedMoreProblem, bareProblem}},
	} {
		got, err := s.CheckLeaseWinners(ctx, ws, tc.of)
		if err != nil || !tells(got, tc.want...) {
			t.Errorf("%s: %q %v, want %q", tc.name, got, err, tc.want)
		}
	}
	if all, err := s.CheckWinners(ctx, ws); err != nil || !tells(all, twiceProblem, moreProblem, closedMoreProblem, bareProblem) {
		t.Errorf("CheckWinners: %q %v, want %q, %q, %q and %q", all, err, twiceProblem, moreProblem, closedMoreProblem, bareProblem)
	}

	// The rows it is told which leases to name from: the workspace's own,
	// by their ID, a draining one not closed.
	execLease(t, twice, drainIt)
	execLease(t, more, `UPDATE tr_lease SET fault_usage = 6 WHERE workspace_id = @w AND lease_id = @l`)
	want := []LeaseBooking{
		{LeaseID: open.LeaseID, Version: 1, Consumed: 7},
		{LeaseID: closed.LeaseID, Closed: true, Version: 1, Consumed: 9},
		{LeaseID: closedMore.LeaseID, Closed: true, Version: 1, Consumed: 21},
		{LeaseID: twice.LeaseID, Version: 2, Consumed: 7},
		{LeaseID: more.LeaseID, Version: 1, Consumed: 7, FaultUsage: 6},
		{LeaseID: bare.LeaseID, Consumed: 3},
	}
	slices.SortFunc(want, func(a, b LeaseBooking) int { return strings.Compare(a.LeaseID, b.LeaseID) })
	if got, err := s.LeaseBookings(ctx, ws); err != nil || !slices.Equal(got, want) {
		t.Errorf("LeaseBookings: %+v %v, want %+v", got, err, want)
	}
	// All of a workspace that has more of them than a read of winners names,
	// each closed and with nothing booked: it is checked all the same.
	many := seedWorkspace(t, 5000)
	want = nil
	for range 21 {
		ref := booked(many)
		execLease(t, ref, closeIt)
		want = append(want, LeaseBooking{LeaseID: ref.LeaseID, Closed: true})
	}
	slices.SortFunc(want, func(a, b LeaseBooking) int { return strings.Compare(a.LeaseID, b.LeaseID) })
	if got, err := s.LeaseBookings(ctx, many); err != nil || !slices.Equal(got, want) {
		t.Errorf("LeaseBookings of 21 that booked nothing: %+v %v, want %+v", got, err, want)
	}
	if got, err := s.LeaseBookings(ctx, storetest.UniqueID("none")); err != nil || len(got) != 0 {
		t.Errorf("LeaseBookings of a workspace without leases: %+v %v", got, err)
	}
}

// TestTheWinnersOfLeasesNamedAreReadInOneSnapshot, without a database: the
// packs and the rows are asked for in one strong read-only transaction, at
// low priority, each for the workspace and the leases named and those alone;
// and with none named nothing is asked.
func TestTheWinnersOfLeasesNamedAreReadInOneSnapshot(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), guard)
	defer cancel()
	fake, client := storetest.StartFakeSpanner(t)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	// began are the options of each transaction begun, by its ID, by a call
	// of its own or with the first query.
	var mu sync.Mutex
	began := map[string]*spannerpb.TransactionOptions{}
	begin := func(options *spannerpb.TransactionOptions) *spannerpb.Transaction {
		mu.Lock()
		defer mu.Unlock()
		id := fmt.Sprintf("transaction %d", len(began)+1)
		began[id] = options
		return &spannerpb.Transaction{Id: []byte(id), ReadTimestamp: timestamppb.New(time.Unix(1, 0))}
	}
	fake.SetHandlers(storetest.FakeHandlers{
		BeginTransaction: func(_ context.Context, req *spannerpb.BeginTransactionRequest) (*spannerpb.Transaction, error) {
			return begin(req.GetOptions()), nil
		},
		ExecuteStreamingSql: func(req *spannerpb.ExecuteSqlRequest, stream spannerpb.Spanner_ExecuteStreamingSqlServer) error {
			meta := &spannerpb.ResultSetMetadata{RowType: &spannerpb.StructType{}}
			if options := req.GetTransaction().GetBegin(); options != nil {
				meta.Transaction = begin(options)
				req.Transaction.Selector = &spannerpb.TransactionSelector_Id{Id: meta.Transaction.Id}
			}
			return storetest.SendRows(stream, meta, nil, nil)
		},
	})
	if got, err := s.CheckLeaseWinners(ctx, "ws", nil); err != nil || len(got) != 0 || len(fake.StreamingSQLs()) != 0 {
		t.Fatalf("no lease named: %v %v, %d queries", got, err, len(fake.StreamingSQLs()))
	}
	if got, err := s.CheckLeaseWinners(ctx, "ws", []string{"l-2", "l-1"}); err != nil || len(got) != 0 {
		t.Fatalf("CheckLeaseWinners: %v %v", got, err)
	}
	asked := fake.StreamingSQLs()
	if len(asked) != 2 || len(began) != 1 {
		t.Fatalf("%d queries in %d transactions, want the packs' and the rows' in one", len(asked), len(began))
	}
	for id, options := range began {
		if !options.GetReadOnly().GetStrong() {
			t.Errorf("the transaction %q was begun as %v, want a strong read-only one", id, options)
		}
		for i, req := range asked {
			if string(req.GetTransaction().GetId()) != id {
				t.Errorf("query %d ran in %v, want %q", i, req.GetTransaction(), id)
			}
			if p := req.GetRequestOptions().GetPriority(); p != spannerpb.RequestOptions_PRIORITY_LOW {
				t.Errorf("query %d has priority %v", i, p)
			}
			var asks []string
			for _, value := range req.GetParams().AsMap() {
				if leases, ok := value.([]any); ok {
					slices.SortFunc(leases, func(a, b any) int { return strings.Compare(fmt.Sprint(a), fmt.Sprint(b)) })
				}
				asks = append(asks, fmt.Sprint(value))
			}
			slices.Sort(asks)
			if want := []string{"[l-1 l-2]", "ws"}; !slices.Equal(asks, want) {
				t.Errorf("query %d asks for %q, want %q", i, asks, want)
			}
		}
	}
}

// TestAProblemIsToldThoughTheNextReadFails, without a database: what the
// packs alone show, an authorization decided twice, is returned with the
// error of the rows' read, and with that of a later pack that does not
// decode. A read that fails is an error too when the packs show nothing: they
// were held to no row.
func TestAProblemIsToldThoughTheNextReadFails(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), guard)
	defer cancel()
	fake, client := storetest.StartFakeSpanner(t)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	const pack = `{"v":1,"winners":[{"a":"a-77","kind":"settle","charge":5,"record_id":"o1"}]}`
	for _, tc := range []struct {
		name  string
		packs []string
		rows  error
		want  int
	}{
		{"the rows' read", []string{pack, pack}, status.Error(codes.PermissionDenied, "no"), 1},
		{"a later pack", []string{pack, pack, "not a pack"}, nil, 1},
		{"the rows' read, the packs with nothing wrong,", []string{pack}, status.Error(codes.PermissionDenied, "no"), 0},
		{"a later pack, the first with nothing wrong,", []string{pack, "not a pack"}, nil, 0},
	} {
		fake.SetHandlers(storetest.FakeHandlers{
			ExecuteStreamingSql: func(req *spannerpb.ExecuteSqlRequest, stream spannerpb.Spanner_ExecuteStreamingSqlServer) error {
				if !strings.Contains(req.GetSql(), "tr_lease_winners") {
					return tc.rows
				}
				meta := fake.BeginMetadata(req.GetTransaction(), []*spannerpb.StructType_Field{
					storetest.Field("lease_id", spannerpb.TypeCode_STRING),
					storetest.Field("commit_version", spannerpb.TypeCode_INT64),
					storetest.Field("pack", spannerpb.TypeCode_BYTES),
					storetest.Field("winner_count", spannerpb.TypeCode_INT64),
				})
				var rows [][]*structpb.Value
				for i, body := range tc.packs {
					rows = append(rows, []*structpb.Value{storetest.StrVal("l-1"), storetest.Int64Val(int64(i + 1)),
						storetest.BytesVal([]byte(body)), storetest.Int64Val(1)})
				}
				return storetest.SendRows(stream, meta, rows, nil)
			},
		})
		got, err := s.CheckLeaseWinners(ctx, "ws", []string{"l-1"})
		if err == nil || len(got) != tc.want || tc.want > 0 && (!strings.Contains(got[0], "l-1") || !strings.Contains(got[0], "a-77")) {
			t.Errorf("%s failed: %q %v, want the error and %d authorizations decided twice", tc.name, got, err, tc.want)
		}
		// The audit names a failure by its code.
		if tc.rows != nil && spanner.ErrCode(err) != codes.PermissionDenied {
			t.Errorf("%s failed: %v has the code %v", tc.name, err, spanner.ErrCode(err))
		}
	}
}

// TestALeaseThatBooksWithoutAPackIsAProblem, without a database: a lease kept
// with nothing but its row is held to the packs it does not have.
func TestALeaseThatBooksWithoutAPackIsAProblem(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), guard)
	defer cancel()
	fake, client := storetest.StartFakeSpanner(t)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	fake.SetHandlers(storetest.FakeHandlers{
		ExecuteStreamingSql: func(req *spannerpb.ExecuteSqlRequest, stream spannerpb.Spanner_ExecuteStreamingSqlServer) error {
			if strings.Contains(req.GetSql(), "tr_lease_winners") {
				return storetest.SendRows(stream, fake.BeginMetadata(req.GetTransaction(), nil), nil, nil)
			}
			return storetest.SendRows(stream, fake.BeginMetadata(req.GetTransaction(), []*spannerpb.StructType_Field{
				storetest.Field("lease_id", spannerpb.TypeCode_STRING),
				storetest.Field("consumed", spannerpb.TypeCode_INT64),
				storetest.Field("fault_usage", spannerpb.TypeCode_INT64),
			}), [][]*structpb.Value{
				{storetest.StrVal("l-idle"), storetest.Int64Val(0), storetest.Int64Val(0)},
				{storetest.StrVal("l-bare"), storetest.Int64Val(37), storetest.Int64Val(0)},
			}, nil)
		},
	})
	got, err := s.CheckLeaseWinners(ctx, "ws", []string{"l-idle", "l-bare"})
	if err != nil || len(got) != 1 || !strings.Contains(got[0], "l-bare") || !strings.Contains(got[0], "37") {
		t.Errorf("%q %v, want the problem of the lease that books 37", got, err)
	}
}

// TestAFailedListOfTheLeasesIsNoList, without a database: the list is asked for
// at low priority, and one that fails, at once or after a row, is an error with
// the code it failed with. One that does not is every lease of it, those that
// booked nothing too.
func TestAFailedListOfTheLeasesIsNoList(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), guard)
	defer cancel()
	fake, client := storetest.StartFakeSpanner(t)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	refused := status.Error(codes.PermissionDenied, "no")
	row := []*structpb.Value{storetest.StrVal("l-1"), structpb.NewBoolValue(true), storetest.Int64Val(4),
		storetest.Int64Val(5), storetest.Int64Val(6)}
	var rows [][]*structpb.Value
	var all []LeaseBooking
	for i := range 45 {
		l := LeaseBooking{LeaseID: fmt.Sprintf("l-%02d", i), Closed: i%2 == 0, Version: int64(i % 4),
			Consumed: int64(i % 3), FaultUsage: int64(i % 5)}
		all = append(all, l)
		rows = append(rows, []*structpb.Value{storetest.StrVal(l.LeaseID), structpb.NewBoolValue(l.Closed),
			storetest.Int64Val(l.Version), storetest.Int64Val(l.Consumed), storetest.Int64Val(l.FaultUsage)})
	}
	for _, tc := range []struct {
		name string
		rows [][]*structpb.Value
		err  error
		want []LeaseBooking
	}{
		{"at once", nil, refused, nil},
		{"after a row", [][]*structpb.Value{row}, refused, nil},
		{"not at all", rows, nil, all},
	} {
		fake.SetHandlers(storetest.FakeHandlers{
			ExecuteStreamingSql: func(req *spannerpb.ExecuteSqlRequest, stream spannerpb.Spanner_ExecuteStreamingSqlServer) error {
				if p := req.GetRequestOptions().GetPriority(); p != spannerpb.RequestOptions_PRIORITY_LOW {
					t.Errorf("%s: the list has priority %v", tc.name, p)
				}
				if tc.rows != nil {
					// The rows that came are not all there are. The client keeps
					// them back until it could go on from behind them.
					if err := stream.Send(&spannerpb.PartialResultSet{Last: tc.err == nil, ResumeToken: []byte("1"), Values: slices.Concat(tc.rows...), Metadata: fake.BeginMetadata(req.GetTransaction(), []*spannerpb.StructType_Field{
						storetest.Field("lease_id", spannerpb.TypeCode_STRING),
						storetest.Field("", spannerpb.TypeCode_BOOL),
						storetest.Field("commit_version", spannerpb.TypeCode_INT64),
						storetest.Field("consumed", spannerpb.TypeCode_INT64),
						storetest.Field("fault_usage", spannerpb.TypeCode_INT64),
					})}); err != nil {
						return err
					}
				}
				return tc.err
			},
		})
		got, err := s.LeaseBookings(ctx, "ws")
		if (err != nil) != (tc.err != nil) || !slices.Equal(got, tc.want) {
			t.Errorf("fails %s: %+v %v, want %+v", tc.name, got, err, tc.want)
		}
		if tc.err != nil && spanner.ErrCode(err) != codes.PermissionDenied {
			t.Errorf("fails %s: %v has the code %v", tc.name, err, spanner.ErrCode(err))
		}
	}
}

// TestTheAuditsReadsEndWithTheirCaller, without a database: each query of the
// list and of the winners' check has the deadline its caller gave it, and ends
// at the database when the caller gives up while it streams: a read that hangs
// must not hold the audit.
func TestTheAuditsReadsEndWithTheirCaller(t *testing.T) {
	bound, cancel := context.WithTimeout(context.Background(), guard)
	defer cancel()
	// The database is told the time that is left, which is less with every
	// moment on the way: the deadline is held as the client sends the query.
	end, _ := bound.Deadline()
	var sent atomic.Int64
	fake, client := storetest.StartFakeSpanner(t, option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(
		storetest.FaultStreamInterceptor(func(ctx context.Context, _ string, msg any) error {
			if _, ok := msg.(*spannerpb.ExecuteSqlRequest); ok {
				sent.Add(1)
				if until, _ := ctx.Deadline(); !until.Equal(end) {
					return status.Errorf(codes.PermissionDenied, "a query until %v, want the caller's %v", until, end)
				}
			}
			return nil
		}))))
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name string
		// at is which of its queries the caller gives up at.
		at   int
		read func(context.Context) error
	}{
		{"the list", 1, func(ctx context.Context) error {
			_, err := s.LeaseBookings(ctx, "ws")
			return err
		}},
		{"the packs", 1, func(ctx context.Context) error {
			_, err := s.CheckLeaseWinners(ctx, "ws", []string{"l-1"})
			return err
		}},
		{"the rows", 2, func(ctx context.Context) error {
			_, err := s.CheckLeaseWinners(ctx, "ws", []string{"l-1"})
			return err
		}},
	} {
		ctx, giveUp := context.WithCancel(bound)
		fake.Reset()
		// The queries of one read come one after another.
		ended := make(chan struct{}, 1)
		fake.SetHandlers(storetest.FakeHandlers{
			ExecuteStreamingSql: func(req *spannerpb.ExecuteSqlRequest, stream spannerpb.Spanner_ExecuteStreamingSqlServer) error {
				if len(fake.StreamingSQLs()) < tc.at {
					return storetest.SendRows(stream, fake.BeginMetadata(req.GetTransaction(), nil), nil, nil)
				}
				giveUp()
				select {
				case <-stream.Context().Done():
				case <-bound.Done():
					return status.Error(codes.PermissionDenied, "the query went on")
				}
				ended <- struct{}{}
				return stream.Context().Err()
			},
		})
		before := sent.Load()
		err := tc.read(ctx)
		giveUp()
		if spanner.ErrCode(err) != codes.Canceled {
			t.Errorf("%s: %v, want the caller's end", tc.name, err)
			continue
		}
		select {
		case <-ended:
		case <-bound.Done():
			t.Fatalf("%s: its query did not end", tc.name)
		}
		if n := sent.Load() - before; n != int64(tc.at) {
			t.Errorf("%s: %d queries, want %d", tc.name, n, tc.at)
		}
	}
}
