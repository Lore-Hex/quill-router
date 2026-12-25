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
	"google.golang.org/genproto/googleapis/rpc/errdetails"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/durationpb"
)

func terminal(ref LeaseRef, a, record string, charge, estimate int64) DrainTerminal {
	return DrainTerminal{Ref: ref, AuthorizationID: a, RecordID: record, Kind: "settle", Charge: charge, Estimate: estimate,
		Digest: []byte("digest-" + record), Money: []byte(`{"cost":1}`), Cause: "test"}
}

func appendOK(t *testing.T, s *Store, d DrainTerminal) AppendResult {
	t.Helper()
	got, err := s.Append(context.Background(), d)
	if err != nil || got.Refused != "" {
		t.Fatalf("append %s: %+v %v", d.RecordID, got, err)
	}
	return got
}

func ids(rows []DrainRow) []string {
	out := make([]string, len(rows))
	for i, r := range rows {
		out[i] = r.RecordID
	}
	return out
}

func TestAnAppendWithinItsEstimateRaisesNothing(t *testing.T) {
	s := spikeStore(t)
	ref := grantLease(t, s, 30, 100)
	got := appendOK(t, s, terminal(ref, "a1", "r1", 4, 10))
	if got.Raise != 0 || readLease(t, s, ref).Allocation != 30 {
		t.Fatalf("an append within its estimate: %+v", got)
	}
	rows, _, err := s.ReadDrainSince(context.Background(), ref, time.Time{})
	if err != nil || len(rows) != 1 || !rows[0].CommitTS.Equal(got.CommitTS) || rows[0].Charge != 4 {
		t.Fatalf("the log: %+v %v", rows, err)
	}
	identityHolds(t, s, ref.Workspace)
}

// TestAnAppendAboveItsEstimateRaisesTheLease answers CreditDebt's mutant
// front-door-appends-without-the-raise.
func TestAnAppendAboveItsEstimateRaisesTheLease(t *testing.T) {
	s := spikeStore(t)
	ref := grantLease(t, s, 30, 100)
	got := appendOK(t, s, terminal(ref, "a1", "r1", 15, 10))
	l := readLease(t, s, ref)
	if got.Raise != 5 || l.Allocation != 35 || l.DoorRaised != 5 || reserved(readRows(t, ref.Workspace))[0] != 35 {
		t.Fatalf("an append 5 above its estimate: %+v, allocation %d, raised %d", got, l.Allocation, l.DoorRaised)
	}
	identityHolds(t, s, ref.Workspace)
}

// TestAnAppendToAClosedLeaseIsRefused answers TerminalOrder's mutant
// append-after-close.
func TestAnAppendToAClosedLeaseIsRefused(t *testing.T) {
	s := spikeStore(t)
	ref := grantLease(t, s, 30, 100)
	execLease(t, ref, closeIt)
	before := readLease(t, s, ref)
	got, err := s.Append(context.Background(), terminal(ref, "a1", "r1", 15, 10))
	if err != nil || got.Refused != RefusedClosed {
		t.Fatalf("an append to a closed lease: %+v %v", got, err)
	}
	rows, _, _ := s.ReadDrainSince(context.Background(), ref, time.Time{})
	if len(rows) != 0 || readLease(t, s, ref) != before || reserved(readRows(t, ref.Workspace))[0] != 30 {
		t.Fatalf("the refused append wrote rows %v or a raise", rows)
	}
}

func TestAnAppendRetriedFindsItsRow(t *testing.T) {
	s := spikeStore(t)
	ref := grantLease(t, s, 30, 100)
	first := appendOK(t, s, terminal(ref, "a1", "r1", 15, 10))
	again := appendOK(t, s, terminal(ref, "a1", "r1", 15, 10))
	if first.HadRow || !again.HadRow || again.Raise != first.Raise || !again.CommitTS.Equal(first.CommitTS) ||
		again.Refused != "" || readLease(t, s, ref).DoorRaised != 5 {
		t.Fatalf("the retry: %+v, first %+v", again, first)
	}
	other := terminal(ref, "a1", "r1", 20, 10)
	if _, err := s.Append(context.Background(), other); err == nil {
		t.Fatal("another terminal with the record ID is taken")
	}
	// Another record for the authorization is a second row, after the first.
	appendOK(t, s, terminal(ref, "a1", "r0", 3, 10))
	rows, _, err := s.ReadHoldDrainRows(context.Background(), ref, "a1")
	if err != nil || !slices.Equal(ids(rows), []string{"r1", "r0"}) {
		t.Fatalf("a1's rows: %v %v", ids(rows), err)
	}
	identityHolds(t, s, ref.Workspace)
}

func TestADrainingLeaseTakesAppends(t *testing.T) {
	s := spikeStore(t)
	ref := grantLease(t, s, 30, 100)
	execLease(t, ref, drainIt)
	appendOK(t, s, terminal(ref, "a1", "r1", 12, 10))
	identityHolds(t, s, ref.Workspace)
}

// TestTheDrainCursorSkipsNothing: read in the log's order, each read's
// timestamp is the next read's cursor, and two rows that share a commit
// timestamp come together, in record-ID order.
func TestTheDrainCursorSkipsNothing(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 30, 100)
	appendOK(t, s, terminal(ref, "a1", "r1", 1, 10))
	rows, cursor, err := s.ReadDrainSince(ctx, ref, time.Time{})
	if err != nil || !slices.Equal(ids(rows), []string{"r1"}) {
		t.Fatalf("the first read: %v %v", ids(rows), err)
	}
	if rows, cursor, err = s.ReadDrainSince(ctx, ref, cursor); err != nil || len(rows) != 0 {
		t.Fatalf("a read with nothing new: %v %v", ids(rows), err)
	}
	// Two rows committed together, inserted in the reverse of their order.
	_, err = shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL: `INSERT INTO tr_lease_drain (workspace_id, lease_id, authorization_id, record_id, kind, charge, estimate,
			        money, cause, commit_ts)
			      VALUES (@w, @l, 'a3', 'r3', 'refund', 0, 10, b'{}', 'test', PENDING_COMMIT_TIMESTAMP()),
			             (@w, @l, 'a2', 'r2', 'refund', 0, 10, b'{}', 'test', PENDING_COMMIT_TIMESTAMP())`,
			Params: ref.params(),
		})
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	appendOK(t, s, terminal(ref, "a4", "r4", 1, 10))
	rows, _, err = s.ReadDrainSince(ctx, ref, cursor)
	if err != nil || !slices.Equal(ids(rows), []string{"r2", "r3", "r4"}) || !rows[0].CommitTS.Equal(rows[1].CommitTS) {
		t.Fatalf("the read after: %v %v", ids(rows), err)
	}
}

// TestAnAppendRetriedAfterTheLeaseClosedIsRefused: a terminal retried once
// its lease is closed finds its row and is refused all the same, so the
// front door answers it from the authorization's disposition instead of
// `recorded` for as long as the row lives.
func TestAnAppendRetriedAfterTheLeaseClosedIsRefused(t *testing.T) {
	s := spikeStore(t)
	ref := grantLease(t, s, 30, 100)
	first := appendOK(t, s, terminal(ref, "a1", "r1", 15, 10))
	execLease(t, ref, closeIt)
	before := readLease(t, s, ref)
	got, err := s.Append(context.Background(), terminal(ref, "a1", "r1", 15, 10))
	if err != nil || got.Refused != RefusedClosed || got.Raise != first.Raise {
		t.Fatalf("the retry after close: %+v %v, first %+v", got, err, first)
	}
	rows, _, _ := s.ReadDrainSince(context.Background(), ref, time.Time{})
	if len(rows) != 1 || readLease(t, s, ref) != before {
		t.Fatalf("the refused retry wrote rows %v or changed the lease", rows)
	}
}

func checkLeaseAndDonors(t *testing.T, s *Store, ref LeaseRef, wantAlloc, wantRaised, wantDonor0, wantDonor1 int64,
	wantReserved []int64) {
	t.Helper()
	l := readLease(t, s, ref)
	if l.Allocation != wantAlloc || l.DoorRaised != wantRaised {
		t.Fatalf("lease %v: allocation %d, door_raised %d; want %d, %d", ref, l.Allocation, l.DoorRaised,
			wantAlloc, wantRaised)
	}
	d := donorsOf(t, ref)
	if len(d) != 2 || d[0].Shard != 0 || d[0].Allocation != wantDonor0 || d[1].Shard != 1 || d[1].Allocation != wantDonor1 {
		t.Fatalf("lease %v donors: %+v; want shard 0=%d, shard 1=%d", ref, d, wantDonor0, wantDonor1)
	}
	if r := reserved(readRows(t, ref.Workspace)); !slices.Equal(r, wantReserved) {
		t.Fatalf("workspace %s reserved: %v; want %v", ref.Workspace, r, wantReserved)
	}
	identityHolds(t, s, ref.Workspace)
}

func closeWithWinners(t *testing.T, s *Store, ref LeaseRef, winners ...Winner) {
	t.Helper()
	ctx := context.Background()
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
		t.Fatalf("drain %v: %v %v", ref, ok, err)
	}
	var money []MoneyOp
	for _, w := range winners {
		money = append(money, Book(w.Charge, 0))
	}
	listed := int64(0)
	bound := commitOne(t, s, CommitRequest{Ref: ref, Boundary: &Boundary{S: 0, T: time.Now().UTC()},
		HoldsListedSeq: &listed})
	if bound.Refused != "" {
		t.Fatalf("commit boundary: %+v", bound)
	}
	won := commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: bound.NewVersion, Money: money, Winners: winners})
	if won.Refused != "" {
		t.Fatalf("commit winners: %+v", won)
	}
	_, read, err := s.ReadDrainSince(ctx, ref, time.Time{})
	if err != nil {
		t.Fatal(err)
	}
	closed, err := s.CloseLease(ctx, ref, won.NewVersion, read, readLease(t, s, ref).Expiry)
	if err != nil || closed.Refused != "" {
		t.Fatalf("close %v: %+v %v", ref, closed, err)
	}
}

func TestAppendSameIDRetried(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 50, 40, 100)

	// Retry a row that raised the lease.
	raised := DrainTerminal{Ref: ref, AuthorizationID: "a1", RecordID: "r1", Kind: "settle", Charge: 15, Estimate: 10,
		Digest: []byte("digest-same"), Money: []byte(`{"cost":15}`), Cause: "first"}
	first := appendOK(t, s, raised)
	if first.Raise != 5 || first.HadRow || first.CommitTS.IsZero() {
		t.Fatalf("first append: %+v", first)
	}
	for i := range 2 {
		retry := raised
		retry.Cause = "retry"
		got := appendOK(t, s, retry)
		if got.Raise != 5 || !got.HadRow || !got.CommitTS.Equal(first.CommitTS) {
			t.Fatalf("retry %d: %+v, first %+v", i+1, got, first)
		}
	}
	rows, _, err := s.ReadHoldDrainRows(ctx, ref, "a1")
	if err != nil || len(rows) != 1 || rows[0].RecordID != "r1" || rows[0].Kind != "settle" ||
		rows[0].Charge != 15 || rows[0].Estimate != 10 || rows[0].DoorRaise != 5 ||
		!bytes.Equal(rows[0].Digest, []byte("digest-same")) || !bytes.Equal(rows[0].Money, []byte(`{"cost":15}`)) ||
		!rows[0].CommitTS.Equal(first.CommitTS) {
		t.Fatalf("a1 drain rows: %+v %v", rows, err)
	}
	checkLeaseAndDonors(t, s, ref, 55, 5, 45, 10, []int64{45, 10})

	// Retry a first row that did not raise (within estimate).
	within := DrainTerminal{Ref: ref, AuthorizationID: "a2", RecordID: "r2", Kind: "settle", Charge: 8, Estimate: 10,
		Digest: []byte("digest-within"), Money: []byte(`{"cost":8}`), Cause: "first"}
	wFirst := appendOK(t, s, within)
	if wFirst.Raise != 0 || wFirst.HadRow || wFirst.CommitTS.IsZero() {
		t.Fatalf("within first: %+v", wFirst)
	}
	if got := appendOK(t, s, within); got.Raise != 0 || !got.HadRow || !got.CommitTS.Equal(wFirst.CommitTS) {
		t.Fatalf("within retry: %+v, first %+v", got, wFirst)
	}
	if rows, _, err = s.ReadHoldDrainRows(ctx, ref, "a2"); err != nil || len(rows) != 1 ||
		rows[0].RecordID != "r2" || rows[0].DoorRaise != 0 {
		t.Fatalf("a2 drain rows: %+v %v", rows, err)
	}

	// Retry a later row whose raise was suppressed.
	later := DrainTerminal{Ref: ref, AuthorizationID: "a1", RecordID: "r3", Kind: "settle", Charge: 22, Estimate: 10,
		Digest: []byte("digest-later"), Money: []byte(`{"cost":22}`), Cause: "later"}
	lFirst := appendOK(t, s, later)
	if lFirst.Raise != 0 || !lFirst.HadRow || !lFirst.CommitTS.After(first.CommitTS) {
		t.Fatalf("later first: %+v, raised %+v", lFirst, first)
	}
	if got := appendOK(t, s, later); got.Raise != 0 || !got.HadRow || !got.CommitTS.Equal(lFirst.CommitTS) {
		t.Fatalf("later retry: %+v, first %+v", got, lFirst)
	}
	if rows, _, err = s.ReadHoldDrainRows(ctx, ref, "a1"); err != nil || len(rows) != 2 ||
		rows[0].RecordID != "r1" || rows[0].DoorRaise != 5 || rows[1].RecordID != "r3" || rows[1].DoorRaise != 0 {
		t.Fatalf("a1 drain rows after later retry: %+v %v", rows, err)
	}
	checkLeaseAndDonors(t, s, ref, 55, 5, 45, 10, []int64{45, 10})
}

func TestAppendSecondBodyRaisesNothing(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 50, 40, 100)
	t1 := DrainTerminal{Ref: ref, AuthorizationID: "a1", RecordID: "r1", Kind: "settle", Charge: 15, Estimate: 10,
		Digest: []byte("digest-1"), Money: []byte(`{"cost":15}`), Cause: "first"}
	t2 := DrainTerminal{Ref: ref, AuthorizationID: "a1", RecordID: "r2", Kind: "settle", Charge: 23, Estimate: 10,
		Digest: []byte("digest-2"), Money: []byte(`{"cost":23}`), Cause: "second"}

	first := appendOK(t, s, t1)
	if first.Raise != 5 || first.HadRow {
		t.Fatalf("first: %+v", first)
	}
	second := appendOK(t, s, t2)
	if second.Raise != 0 || !second.HadRow || !second.CommitTS.After(first.CommitTS) {
		t.Fatalf("second: %+v, first %+v", second, first)
	}
	rows, _, err := s.ReadHoldDrainRows(ctx, ref, "a1")
	if err != nil || len(rows) != 2 || rows[0].RecordID != "r1" || rows[0].DoorRaise != 5 || rows[0].Charge != 15 ||
		rows[1].RecordID != "r2" || rows[1].DoorRaise != 0 || rows[1].Charge != 23 {
		t.Fatalf("drain rows: %+v %v", rows, err)
	}
	checkLeaseAndDonors(t, s, ref, 55, 5, 45, 10, []int64{45, 10})

	// Another record ID with the same body is another row, still raising nothing.
	t3 := t1
	t3.RecordID, t3.Cause = "r3", "new-id"
	third := appendOK(t, s, t3)
	if third.Raise != 0 || !third.HadRow || !third.CommitTS.After(second.CommitTS) {
		t.Fatalf("same body new ID: %+v, second %+v", third, second)
	}
	if rows, _, err = s.ReadHoldDrainRows(ctx, ref, "a1"); err != nil || len(rows) != 3 ||
		rows[2].RecordID != "r3" || rows[2].DoorRaise != 0 {
		t.Fatalf("drain rows after third: %+v %v", rows, err)
	}
	checkLeaseAndDonors(t, s, ref, 55, 5, 45, 10, []int64{45, 10})
}

func TestAppendRefundThenSettleRaisesNothing(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 50, 40, 100)
	first := appendOK(t, s, DrainTerminal{Ref: ref, AuthorizationID: "a1", RecordID: "r1", Kind: "refund",
		Charge: 0, Estimate: 10, Money: []byte(`{"cost":0}`), Cause: "refund"})
	if first.Raise != 0 || first.HadRow {
		t.Fatalf("refund: %+v", first)
	}
	second := appendOK(t, s, DrainTerminal{Ref: ref, AuthorizationID: "a1", RecordID: "r2", Kind: "settle",
		Charge: 18, Estimate: 10, Digest: []byte("digest-s"), Money: []byte(`{"cost":18}`), Cause: "settle"})
	if second.Raise != 0 || !second.HadRow {
		t.Fatalf("settle after refund: %+v", second)
	}
	rows, _, err := s.ReadHoldDrainRows(ctx, ref, "a1")
	if err != nil || len(rows) != 2 || rows[0].RecordID != "r1" || rows[0].DoorRaise != 0 ||
		rows[1].RecordID != "r2" || rows[1].DoorRaise != 0 {
		t.Fatalf("drain rows: %+v %v", rows, err)
	}
	checkLeaseAndDonors(t, s, ref, 50, 0, 40, 10, []int64{40, 10})
}

func TestAppendTwoAuthorizationsEachRaised(t *testing.T) {
	s := spikeStore(t)
	ref := grantLease(t, s, 50, 40, 100)
	first := appendOK(t, s, terminal(ref, "a1", "r1", 15, 10))
	if first.Raise != 5 || first.HadRow {
		t.Fatalf("a1: %+v", first)
	}
	second := appendOK(t, s, terminal(ref, "a2", "r2", 17, 10))
	if second.Raise != 7 || second.HadRow {
		t.Fatalf("a2: %+v", second)
	}
	checkLeaseAndDonors(t, s, ref, 62, 12, 52, 10, []int64{52, 10})
}

// abortedOnce is a store whose first commit Spanner aborts, because other
// committed meanwhile. commits counts them.
func abortedOnce(t *testing.T, other func(context.Context)) (s *Store, commits *atomic.Int32) {
	t.Helper()
	commits = new(atomic.Int32)
	client, err := emulator.Client(context.Background(), "spike",
		option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(func(ctx context.Context, method string,
			req, reply any, cc *grpc.ClientConn, invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
			r, ok := req.(*spannerpb.CommitRequest)
			if !ok || commits.Add(1) != 1 {
				return invoker(ctx, method, req, reply, cc, opts...)
			}
			// The emulator has one read-write transaction at a time, so this
			// one ends before the other begins.
			if _, err := spannerpb.NewSpannerClient(cc).Rollback(ctx, &spannerpb.RollbackRequest{
				Session: r.GetSession(), TransactionId: r.GetTransactionId()}); err != nil {
				t.Errorf("the rollback: %v", err)
			}
			other(ctx)
			// As Spanner says it, with the wait: none, so the client does not sleep.
			aborted, err := status.New(codes.Aborted, "another transaction committed first").
				WithDetails(&errdetails.RetryInfo{RetryDelay: durationpb.New(0)})
			if err != nil {
				t.Errorf("the retry's wait: %v", err)
			}
			return aborted.Err()
		})))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	if s, err = New(client, testConfig()); err != nil {
		t.Fatal(err)
	}
	return s, commits
}

// TestAnAppendThatLosesToAnotherRaisesNothing: two appends of one
// authorization at once are ordered by their commits. The first here computes
// its raise, and Spanner aborts it because the other committed meanwhile: its
// second try finds the other's row and raises nothing.
func TestAnAppendThatLosesToAnotherRaisesNothing(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	rival := spikeStore(t)
	ref := grantLease(t, rival, 50, 40, 100)
	var first AppendResult
	s, commits := abortedOnce(t, func(ctx context.Context) {
		var err error
		if first, err = rival.Append(ctx, terminal(ref, "a1", "r-rival", 19, 10)); err != nil {
			t.Errorf("the other append: %v", err)
		}
	})
	second := appendOK(t, s, terminal(ref, "a1", "r-late", 15, 10))
	if n := commits.Load(); n < 2 {
		t.Fatalf("%d commits, want the one aborted and a retry", n)
	}
	if first.Raise != 9 || first.HadRow || first.Refused != "" {
		t.Fatalf("the append that committed first: %+v", first)
	}
	if second.Raise != 0 || !second.HadRow || !second.CommitTS.After(first.CommitTS) {
		t.Fatalf("the aborted append's retry: %+v, after %+v", second, first)
	}
	rows, _, err := rival.ReadHoldDrainRows(context.Background(), ref, "a1")
	if err != nil || len(rows) != 2 || rows[0].RecordID != "r-rival" || rows[0].DoorRaise != 9 ||
		rows[1].RecordID != "r-late" || rows[1].DoorRaise != 0 {
		t.Fatalf("drain rows: %+v %v", rows, err)
	}
	checkLeaseAndDonors(t, rival, ref, 59, 9, 49, 10, []int64{49, 10})
}

func TestAppendReadsPrefixInsideTransactionWithTag(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	var mu sync.Mutex
	var drainReads []*spannerpb.ReadRequest
	var sqls []*spannerpb.ExecuteSqlRequest
	// Each read-write transaction starts the lists again, so they hold the one
	// that committed: the emulator may abort an earlier try.
	begin := func(o *spannerpb.TransactionOptions) {
		if o.GetReadWrite() != nil {
			drainReads, sqls = nil, nil
		}
	}
	record := func(m any) {
		mu.Lock()
		defer mu.Unlock()
		switch r := m.(type) {
		case *spannerpb.BeginTransactionRequest:
			begin(r.GetOptions())
		case *spannerpb.ReadRequest:
			begin(r.GetTransaction().GetBegin())
			if r.GetTable() == "tr_lease_drain" {
				drainReads = append(drainReads, r)
			}
		case *spannerpb.ExecuteSqlRequest:
			begin(r.GetTransaction().GetBegin())
			sqls = append(sqls, r)
		}
	}
	reset := func() {
		mu.Lock()
		defer mu.Unlock()
		drainReads, sqls = nil, nil
	}
	unary := func(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn, invoker grpc.UnaryInvoker,
		opts ...grpc.CallOption) error {
		record(req)
		return invoker(ctx, method, req, reply, cc, opts...)
	}
	stream := func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn, method string,
		streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
		st, err := streamer(ctx, desc, cc, method, opts...)
		if err != nil {
			return st, err
		}
		return &appendCallStream{ClientStream: st, record: record}, nil
	}
	client, err := emulator.Client(context.Background(), "spike",
		option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(unary)),
		option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(stream)))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	ref := grantLease(t, s, 50, 40, 100)
	checkReads := func(label string, wantInsert, wantLeaseUpdate bool) {
		t.Helper()
		mu.Lock()
		defer mu.Unlock()
		if len(drainReads) != 1 {
			t.Fatalf("%s: %d reads of tr_lease_drain in the transaction, want 1", label, len(drainReads))
		}
		for _, r := range drainReads {
			if got := r.GetRequestOptions().GetRequestTag(); got != "fastpath-append" {
				t.Fatalf("%s: request tag %q, want fastpath-append", label, got)
			}
			if r.GetTransaction().GetId() == nil && r.GetTransaction().GetBegin().GetReadWrite() == nil {
				t.Fatalf("%s: tr_lease_drain read ran outside a read-write transaction: %v", label, r.GetTransaction())
			}
			wantCols := []string{"record_id", "kind", "charge", "estimate", "record_digest", "door_raise", "commit_ts"}
			if !slices.Equal(r.GetColumns(), wantCols) {
				t.Fatalf("%s: columns %v, want %v", label, r.GetColumns(), wantCols)
			}
			ranges := r.GetKeySet().GetRanges()
			if len(r.GetKeySet().GetKeys()) != 0 || len(ranges) != 1 {
				t.Fatalf("%s: expected single key-prefix range, got %v", label, r.GetKeySet())
			}
			startVals := ranges[0].GetStartClosed().GetValues()
			endVals := ranges[0].GetEndClosed().GetValues()
			want := []string{ref.Workspace, ref.LeaseID, "a1"}
			for i, w := range want {
				if len(startVals) != 3 || len(endVals) != 3 || startVals[i].GetStringValue() != w ||
					endVals[i].GetStringValue() != w {
					t.Fatalf("%s: prefix range %v..%v, want %v", label, startVals, endVals, want)
				}
			}
		}
		var sawInsert, sawLeaseUpdate bool
		for _, q := range sqls {
			sql := q.GetSql()
			if strings.Contains(sql, "FROM tr_lease_drain") {
				t.Fatalf("%s: unexpected SQL query on tr_lease_drain: %s", label, sql)
			}
			if strings.Contains(sql, "INSERT INTO tr_lease_drain") {
				sawInsert = true
			}
			if strings.Contains(sql, "UPDATE tr_lease ") {
				sawLeaseUpdate = true
			}
		}
		if sawInsert != wantInsert || sawLeaseUpdate != wantLeaseUpdate {
			t.Fatalf("%s: insert=%v updateLease=%v, want %v %v", label, sawInsert, sawLeaseUpdate, wantInsert, wantLeaseUpdate)
		}
	}
	base := DrainTerminal{Ref: ref, AuthorizationID: "a1", RecordID: "r1", Kind: "settle", Charge: 15, Estimate: 10,
		Digest: []byte("d1"), Money: []byte(`{"cost":15}`), Cause: "test"}
	reset()
	appendOK(t, s, base)
	checkReads("first", true, true)

	reset()
	appendOK(t, s, base)
	checkReads("retry", false, false)

	other := base
	other.RecordID, other.Digest, other.Charge = "r2", []byte("d2"), 20
	reset()
	appendOK(t, s, other)
	checkReads("other-body", true, false)
	checkLeaseAndDonors(t, s, ref, 55, 5, 45, 10, []int64{45, 10})
}

type appendCallStream struct {
	grpc.ClientStream
	record func(any)
}

func (s *appendCallStream) SendMsg(m any) error {
	s.record(m)
	return s.ClientStream.SendMsg(m)
}

func TestAppendClosedLeaseRefusesExistingAndNew(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 50, 40, 100)
	t1 := DrainTerminal{Ref: ref, AuthorizationID: "a1", RecordID: "r1", Kind: "settle", Charge: 15, Estimate: 10,
		Digest: []byte("digest-1"), Money: []byte(`{"cost":15}`), Cause: "first"}
	first := appendOK(t, s, t1)
	closeWithWinners(t, s, ref, Winner{AuthorizationID: "a1", Kind: "settle", Charge: 15, FromDrain: true, RecordID: "r1"})

	sameNewID := t1
	sameNewID.RecordID = "r2"
	if got, err := s.Append(ctx, sameNewID); err != nil || got.Refused != RefusedClosed || !got.HadRow ||
		got.Raise != 0 || !got.CommitTS.IsZero() {
		t.Fatalf("closed same body new ID: %+v %v", got, err)
	}
	otherBody := t1
	otherBody.RecordID, otherBody.Digest, otherBody.Charge = "r3", []byte("digest-2"), 25
	if got, err := s.Append(ctx, otherBody); err != nil || got.Refused != RefusedClosed || !got.HadRow ||
		got.Raise != 0 || !got.CommitTS.IsZero() {
		t.Fatalf("closed other body: %+v %v", got, err)
	}
	freshAuth := terminal(ref, "a2", "r4", 25, 10)
	if got, err := s.Append(ctx, freshAuth); err != nil || got.Refused != RefusedClosed || got.HadRow ||
		got.Raise != 0 || !got.CommitTS.IsZero() {
		t.Fatalf("closed fresh auth: %+v %v", got, err)
	}
	if got, err := s.Append(ctx, t1); err != nil || got.Refused != RefusedClosed || !got.HadRow ||
		got.Raise != 5 || !got.CommitTS.Equal(first.CommitTS) {
		t.Fatalf("closed same ID: %+v %v", got, err)
	}
	rows, _, err := s.ReadDrainSince(ctx, ref, time.Time{})
	if err != nil || len(rows) != 1 || rows[0].RecordID != "r1" {
		t.Fatalf("drain rows after close: %+v %v", rows, err)
	}
	checkLeaseAndDonors(t, s, ref, 15, 5, 15, 0, []int64{0, 0})
}

func TestAppendRecordIDConflictIsAnError(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 50, 40, 100)
	t0 := DrainTerminal{Ref: ref, AuthorizationID: "a1", RecordID: "r0", Kind: "settle", Charge: 12, Estimate: 10,
		Digest: []byte("d0"), Money: []byte(`{"cost":12}`), Cause: "first"}
	t1 := DrainTerminal{Ref: ref, AuthorizationID: "a1", RecordID: "r1", Kind: "settle", Charge: 15, Estimate: 10,
		Digest: []byte("d1"), Money: []byte(`{"cost":15}`), Cause: "second"}
	appendOK(t, s, t0)
	appendOK(t, s, t1)

	conflicts := []DrainTerminal{
		{Ref: ref, AuthorizationID: "a1", RecordID: "r1", Kind: "refund", Charge: 15, Estimate: 10, Digest: []byte("d1"), Money: []byte(`{"cost":15}`), Cause: "c"},
		{Ref: ref, AuthorizationID: "a1", RecordID: "r1", Kind: "settle", Charge: 16, Estimate: 10, Digest: []byte("d1"), Money: []byte(`{"cost":15}`), Cause: "c"},
		{Ref: ref, AuthorizationID: "a1", RecordID: "r1", Kind: "settle", Charge: 15, Estimate: 9, Digest: []byte("d1"), Money: []byte(`{"cost":15}`), Cause: "c"},
		{Ref: ref, AuthorizationID: "a1", RecordID: "r1", Kind: "settle", Charge: 15, Estimate: 10, Digest: []byte("dx"), Money: []byte(`{"cost":15}`), Cause: "c"},
		// Same body as r0 under r1's ID must still error as a conflict on r1.
		{Ref: ref, AuthorizationID: "a1", RecordID: "r1", Kind: "settle", Charge: 12, Estimate: 10, Digest: []byte("d0"), Money: []byte(`{"cost":12}`), Cause: "c"},
	}
	for i, c := range conflicts {
		if got, err := s.Append(ctx, c); err == nil || got != (AppendResult{}) {
			t.Fatalf("conflict %d: got %+v %v, want error", i, got, err)
		}
	}
	checkLeaseAndDonors(t, s, ref, 52, 2, 42, 10, []int64{42, 10})

	closeWithWinners(t, s, ref, Winner{AuthorizationID: "a1", Kind: "settle", Charge: 12, FromDrain: true, RecordID: "r0"})
	if got, err := s.Append(ctx, conflicts[1]); err == nil || got != (AppendResult{}) {
		t.Fatalf("conflict after close: got %+v %v, want error", got, err)
	}
	rows, _, err := s.ReadHoldDrainRows(ctx, ref, "a1")
	if err != nil || !slices.Equal(ids(rows), []string{"r0", "r1"}) {
		t.Fatalf("drain rows: %v %v", ids(rows), err)
	}
	checkLeaseAndDonors(t, s, ref, 12, 2, 12, 0, []int64{0, 0})
}

// TestAppendRejectsNonTerminalKind: Append only takes front-door terminals
// (settle and refund), never a reap or an unknown kind.
func TestAppendRejectsNonTerminalKind(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 30, 100)
	for _, kind := range []string{"reap", "look"} {
		bad := DrainTerminal{Ref: ref, AuthorizationID: "a1", RecordID: "r-" + kind, Kind: kind, Estimate: 10,
			Money: []byte(`{"cost":0}`), Cause: "test"}
		if got, err := s.Append(ctx, bad); err == nil || got != (AppendResult{}) {
			t.Fatalf("append of kind %q: got %+v %v, want error", kind, got, err)
		}
	}
}
