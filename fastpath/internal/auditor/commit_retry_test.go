package auditor

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/genproto/googleapis/rpc/errdetails"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/durationpb"
	"google.golang.org/protobuf/types/known/structpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

type fakeDonorRow struct {
	shard    int64
	alloc    int64
	consumed int64
}

type fakeLeaseEntry struct {
	lease  store.Lease
	donors []fakeDonorRow
}

type fakeAuditorDB struct {
	mu                 sync.Mutex
	fake               *storetest.FakeSpanner
	client             *spanner.Client
	leases             map[store.LeaseRef]*fakeLeaseEntry
	creditShards       map[string]int
	commitCalls        int
	readLeaseCalls     int
	donorQueryCalls    int
	leaseUpdateSQLs    []string
	explicitBeginTxIDs []string
	inlineBeginTxIDs   []string
	commitTags         []string

	onReadLease  func(call int, ref store.LeaseRef, req *sppb.ReadRequest) error
	onDonorQuery func(call int, ref store.LeaseRef, req *sppb.ExecuteSqlRequest) ([]fakeDonorRow, error)
	onCommit     func(call int, req *sppb.CommitRequest) (*sppb.CommitResponse, error)
}

func (db *fakeAuditorDB) Commits() []*sppb.CommitRequest {
	return db.fake.Commits()
}

type txCaptureStream struct {
	grpc.ClientStream
	onTxID func([]byte)
	once   sync.Once
}

func (s *txCaptureStream) RecvMsg(m any) error {
	err := s.ClientStream.RecvMsg(m)
	if err == nil {
		if prs, ok := m.(*sppb.PartialResultSet); ok {
			if id := prs.GetMetadata().GetTransaction().GetId(); len(id) > 0 {
				s.once.Do(func() { s.onTxID(id) })
			}
		}
	}
	return err
}

func newFakeAuditorStore(t testing.TB, extra ...option.ClientOption) (*fakeAuditorDB, *store.Store) {
	t.Helper()
	db := &fakeAuditorDB{
		leases:       map[store.LeaseRef]*fakeLeaseEntry{},
		creditShards: map[string]int{},
	}
	unary := func(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn,
		invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
		err := invoker(ctx, method, req, reply, cc, opts...)
		if err == nil {
			switch method {
			case sppb.Spanner_BeginTransaction_FullMethodName:
				if id := reply.(*sppb.Transaction).GetId(); len(id) > 0 {
					db.mu.Lock()
					db.explicitBeginTxIDs = append(db.explicitBeginTxIDs, string(id))
					db.mu.Unlock()
				}
			case sppb.Spanner_Commit_FullMethodName:
				if creq, ok := req.(*sppb.CommitRequest); ok {
					db.mu.Lock()
					db.commitTags = append(db.commitTags, creq.GetRequestOptions().GetTransactionTag())
					db.mu.Unlock()
				}
			}
		}
		return err
	}
	stream := func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn, method string,
		streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
		cs, err := streamer(ctx, desc, cc, method, opts...)
		if err != nil {
			return nil, err
		}
		return &txCaptureStream{
			ClientStream: cs,
			onTxID: func(id []byte) {
				db.mu.Lock()
				db.inlineBeginTxIDs = append(db.inlineBeginTxIDs, string(id))
				db.mu.Unlock()
			},
		}, nil
	}
	opts := append([]option.ClientOption{
		option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(unary)),
		option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(stream)),
	}, extra...)
	fake, client := storetest.StartFakeSpanner(t, opts...)
	db.fake = fake
	db.client = client
	fake.SetHandlers(storetest.FakeHandlers{
		StreamingRead:       db.handleStreamingRead,
		ExecuteStreamingSql: db.handleExecuteStreamingSQL,
		ExecuteSql:          db.handleExecuteSQL,
		Commit:              db.handleCommit,
	})
	s, err := store.New(client, store.Config{
		LiveFor:         time.Hour,
		Window:          30 * time.Second,
		Skew:            2 * time.Second,
		PublishDeadline: 5 * time.Second,
		MaxLife:         5 * time.Minute,
		Grace:           time.Minute,
		Allowance:       1_000_000,
		RequiredTier:    3,
	})
	if err != nil {
		t.Fatalf("store.New: %v", err)
	}
	return db, s
}

func addFakeLease(db *fakeAuditorDB, ref store.LeaseRef, l store.Lease, donors []fakeDonorRow, creditShards int) {
	db.mu.Lock()
	defer db.mu.Unlock()
	l.Ref = ref
	if l.Expiry.IsZero() {
		l.Expiry = time.Date(2026, 12, 16, 2, 0, 0, 0, time.UTC)
	}
	db.leases[ref] = &fakeLeaseEntry{lease: l, donors: slices.Clone(donors)}
	if creditShards > 0 {
		db.creditShards[ref.Workspace] = creditShards
	}
}

func abortedWithRetryInfo(d time.Duration) error {
	st, err := status.New(codes.Aborted, "injected abort").WithDetails(&errdetails.RetryInfo{
		RetryDelay: durationpb.New(d),
	})
	if err != nil {
		panic(err)
	}
	return st.Err()
}

func fakeLeaseCol(l store.Lease, name string) (sppb.TypeCode, *structpb.Value) {
	nullI64 := func(v spanner.NullInt64) *structpb.Value {
		if !v.Valid {
			return storetest.NullVal()
		}
		return storetest.Int64Val(v.Int64)
	}
	switch name {
	case "state":
		return sppb.TypeCode_STRING, storetest.StrVal(l.State)
	case "allocation":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.Allocation)
	case "consumed":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.Consumed)
	case "shortfall_total":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.ShortfallTotal)
	case "returned":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.Returned)
	case "fault_usage":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.FaultUsage)
	case "commit_version":
		return sppb.TypeCode_INT64, storetest.Int64Val(l.CommitVersion)
	case "audit_fault_seq":
		return sppb.TypeCode_INT64, nullI64(l.AuditFaultSeq)
	case "gap_seq":
		return sppb.TypeCode_INT64, nullI64(l.GapSeq)
	case "boundary_seq":
		return sppb.TypeCode_INT64, nullI64(l.BoundarySeq)
	default:
		panic("unexpected fakeLeaseCol: " + name)
	}
}

func (db *fakeAuditorDB) handleStreamingRead(req *sppb.ReadRequest, stream sppb.Spanner_StreamingReadServer) error {
	vals := req.GetKeySet().GetKeys()[0].GetValues()
	ref := store.LeaseRef{Workspace: vals[0].GetStringValue(), LeaseID: vals[1].GetStringValue()}
	db.mu.Lock()
	db.readLeaseCalls++
	call := db.readLeaseCalls
	hook := db.onReadLease
	entry := db.leases[ref]
	var l store.Lease
	if entry != nil {
		l = entry.lease
	}
	db.mu.Unlock()
	if hook != nil {
		if err := hook(call, ref, req); err != nil {
			return err
		}
	}
	fields := make([]*sppb.StructType_Field, len(req.GetColumns()))
	row := make([]*structpb.Value, len(req.GetColumns()))
	for i, col := range req.GetColumns() {
		tc, v := fakeLeaseCol(l, col)
		fields[i] = storetest.Field(col, tc)
		row[i] = v
	}
	meta := db.fake.BeginMetadata(req.GetTransaction(), fields)
	if entry == nil {
		return storetest.SendRows(stream, meta, nil, nil)
	}
	return storetest.SendRows(stream, meta, [][]*structpb.Value{row}, nil)
}

func (db *fakeAuditorDB) handleExecuteStreamingSQL(req *sppb.ExecuteSqlRequest, stream sppb.Spanner_ExecuteStreamingSqlServer) error {
	sql := req.GetSql()
	params := req.GetParams().GetFields()
	ws := params["w"].GetStringValue()
	switch {
	case strings.Contains(sql, "FROM tr_lease_donor"):
		ref := store.LeaseRef{Workspace: ws, LeaseID: params["l"].GetStringValue()}
		db.mu.Lock()
		db.donorQueryCalls++
		call := db.donorQueryCalls
		hook := db.onDonorQuery
		var donors []fakeDonorRow
		if e := db.leases[ref]; e != nil {
			donors = slices.Clone(e.donors)
		}
		db.mu.Unlock()
		if hook != nil {
			var err error
			donors, err = hook(call, ref, req)
			if err != nil {
				return err
			}
		}
		fields := []*sppb.StructType_Field{
			storetest.Field("credit_shard", sppb.TypeCode_INT64),
			storetest.Field("allocation", sppb.TypeCode_INT64),
			storetest.Field("consumed", sppb.TypeCode_INT64),
		}
		rows := make([][]*structpb.Value, 0, len(donors))
		for _, d := range donors {
			rows = append(rows, []*structpb.Value{
				storetest.Int64Val(d.shard),
				storetest.Int64Val(d.alloc),
				storetest.Int64Val(d.consumed),
			})
		}
		return storetest.SendRows(stream, db.fake.BeginMetadata(req.GetTransaction(), fields), rows, nil)

	case strings.Contains(sql, "UPDATE tr_lease"):
		ref := store.LeaseRef{Workspace: ws, LeaseID: params["l"].GetStringValue()}
		readVer, _ := strconv.ParseInt(params["read"].GetStringValue(), 10, 64)
		db.mu.Lock()
		db.leaseUpdateSQLs = append(db.leaseUpdateSQLs, sql)
		state := "open"
		if e := db.leases[ref]; e != nil {
			state = e.lease.State
		}
		db.mu.Unlock()
		fields := []*sppb.StructType_Field{
			storetest.Field("state", sppb.TypeCode_STRING),
			storetest.Field("commit_version", sppb.TypeCode_INT64),
		}
		one := int64(1)
		return storetest.SendRows(stream, db.fake.BeginMetadata(req.GetTransaction(), fields),
			[][]*structpb.Value{{storetest.StrVal(state), storetest.Int64Val(readVer + 1)}}, &one)

	case strings.Contains(sql, "UPDATE tr_credit_balance"):
		fields := []*sppb.StructType_Field{storetest.Field("headroom", sppb.TypeCode_INT64)}
		one := int64(1)
		return storetest.SendRows(stream, db.fake.BeginMetadata(req.GetTransaction(), fields),
			[][]*structpb.Value{{storetest.Int64Val(100_000)}}, &one)

	case strings.Contains(sql, "FROM tr_credit_balance"):
		db.mu.Lock()
		n := db.creditShards[ws]
		db.mu.Unlock()
		if n == 0 {
			n = 1
		}
		fields := []*sppb.StructType_Field{
			storetest.Field("shard", sppb.TypeCode_INT64),
			storetest.Field("headroom", sppb.TypeCode_INT64),
			storetest.Field("in_debt", sppb.TypeCode_BOOL),
			storetest.Field("trust_tier", sppb.TypeCode_INT64),
			storetest.Field("latched", sppb.TypeCode_BOOL),
			storetest.ArrayField("billing_pause_causes", sppb.TypeCode_STRING),
		}
		rows := make([][]*structpb.Value, 0, n)
		for i := range n {
			rows = append(rows, []*structpb.Value{
				storetest.Int64Val(int64(i)),
				storetest.Int64Val(100_000),
				storetest.BoolVal(false),
				storetest.Int64Val(3),
				storetest.BoolVal(false),
				storetest.NullVal(),
			})
		}
		return storetest.SendRows(stream, db.fake.BeginMetadata(req.GetTransaction(), fields), rows, nil)
	default:
		return fmt.Errorf("unexpected ExecuteStreamingSql: %s", sql)
	}
}

func (db *fakeAuditorDB) handleExecuteSQL(_ context.Context, req *sppb.ExecuteSqlRequest) (*sppb.ResultSet, error) {
	return storetest.DMLResult(1, db.fake.BeginMetadata(req.GetTransaction(), nil)), nil
}

func (db *fakeAuditorDB) handleCommit(_ context.Context, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
	db.mu.Lock()
	db.commitCalls++
	call := db.commitCalls
	hook := db.onCommit
	db.mu.Unlock()
	if hook != nil {
		return hook(call, req)
	}
	return &sppb.CommitResponse{
		CommitTimestamp: timestamppb.New(time.Now().UTC()),
		CommitStats:     &sppb.CommitResponse_CommitStats{MutationCount: 40},
	}, nil
}

func newOfflineRuntime(t *testing.T, st Store, clock *fakeClock, changes ...func(*Config)) (*Runtime, *[]alertEntry, *sync.Mutex) {
	t.Helper()
	var alerts []alertEntry
	var mu sync.Mutex
	cfg := Config{
		Store:       st,
		Skew:        2 * time.Second,
		CommitEvery: time.Hour,
		MaxBatch:    100,
		Retry:       time.Millisecond,
		ForgetAfter: time.Hour,
		Grace:       time.Minute,
		MaxLife:     5 * time.Minute,
		Records:     &fakeRecords{},
		Wait:        time.Second,
		Clock:       clock.now,
		calls:       newInFlight(),
		Alert: func(subject, what string) {
			mu.Lock()
			alerts = append(alerts, alertEntry{subject: subject, what: what})
			mu.Unlock()
		},
	}
	for _, fn := range changes {
		fn(&cfg)
	}
	rt, err := New(cfg)
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	return rt, &alerts, &mu
}

type alertEntry struct {
	subject string
	what    string
}

func makeHeldLease(t *testing.T, r store.LeaseRef, l store.Lease, recs ...record.Record) (*held, []*fakeDelivery) {
	t.Helper()
	l.Ref = r
	mem, err := Load(r, store.Loaded{Lease: l}, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if err := mem.LoadWinners(l, nil); err != nil {
		t.Fatal(err)
	}
	h := &held{id: r.LeaseID, ref: r, lease: mem}
	var ds []*fakeDelivery
	for _, rec := range recs {
		rec.Lease = r.LeaseID
		if out, err := mem.Apply(rec, start); err != nil || out != Applied {
			t.Fatalf("Apply(%+v) = (%v, %v)", rec, out, err)
		}
		d := on(t, r, rec)
		ds = append(ds, d)
		h.pending = append(h.pending, &handled{d: d, r: rec, receivedAt: start})
		h.applied++
	}
	return h, ds
}

func TestPinnedClientCommitRetriesAndExecutedReturnsReset(t *testing.T) {
	t.Run("abort at commit then success resets ExecutedReturns", func(t *testing.T) {
		db, s := newFakeAuditorStore(t)
		r := store.LeaseRef{Workspace: "ws-r1", LeaseID: "lease-r1"}
		addFakeLease(db, r, store.Lease{State: "open", Allocation: 100, Granted: 100},
			[]fakeDonorRow{{shard: 0, alloc: 100}}, 1)

		commitTS := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
		db.onCommit = func(call int, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
			if got := req.GetRequestOptions().GetTransactionTag(); got != "fastpath-commit-v2" {
				t.Errorf("Commit call %d TransactionTag = %q, want fastpath-commit-v2", call, got)
			}
			if !req.GetReturnCommitStats() {
				t.Errorf("Commit call %d ReturnCommitStats = false", call)
			}
			if call == 1 {
				return nil, abortedWithRetryInfo(time.Millisecond)
			}
			return &sppb.CommitResponse{
				CommitTimestamp: timestamppb.New(commitTS),
				CommitStats:     &sppb.CommitResponse_CommitStats{MutationCount: 40},
			}, nil
		}

		// Run once directly on s with sink spy to verify ExecutedReturns == 3 (not 6).
		var sawStats []store.CommitStat
		var statMu sync.Mutex
		wrap := &funcStore{Store: s}
		h0, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 100, Granted: 100},
			ckpt(1, record.CheckpointOf{Return: 10, KeyStatus: 7}),
			ckpt(2, record.CheckpointOf{Return: 10, KeyStatus: 7}),
			ckpt(3, record.CheckpointOf{Return: 10, KeyStatus: 7}))
		req := h0.lease.Request()
		spyCtx := store.WithCommitStatSink(context.Background(), func(st store.CommitStat) {
			statMu.Lock()
			sawStats = append(sawStats, st)
			statMu.Unlock()
		})
		if _, _, err := s.Commit(spyCtx, []store.CommitRequest{req}); err != nil {
			t.Fatalf("spy s.Commit: %v", err)
		}
		if len(sawStats) != 1 || sawStats[0].ExecutedReturns != 3 {
			t.Fatalf("spy stats = %+v, want 1 stat with ExecutedReturns=3", sawStats)
		}
		db.mu.Lock()
		if db.commitCalls != 2 || db.readLeaseCalls != 2 {
			t.Fatalf("spy retry counts: commits=%d reads=%d, want 2/2", db.commitCalls, db.readLeaseCalls)
		}
		db.commitCalls = 0
		db.readLeaseCalls = 0
		db.mu.Unlock()
		db.fake.Reset()

		// Now drive through Runtime.runCommit.
		clock := &fakeClock{t: commitTS}
		rt, _, _ := newOfflineRuntime(t, wrap, clock)
		rt.InitTally(commitTS.Add(-10 * time.Second))
		h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 100, Granted: 100},
			ckpt(1, record.CheckpointOf{Return: 10, KeyStatus: 7}),
			ckpt(2, record.CheckpointOf{Return: 10, KeyStatus: 7}),
			ckpt(3, record.CheckpointOf{Return: 10, KeyStatus: 7}))
		out := rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
			func(h *held) int { return h.applied })
		if out.err != nil || out.committed != 1 {
			t.Fatalf("runCommit = %+v", out)
		}
		db.mu.Lock()
		cc, rc := db.commitCalls, db.readLeaseCalls
		db.mu.Unlock()
		if cc != 2 || rc != 2 {
			t.Fatalf("runtime retry counts: commits=%d reads=%d, want 2/2", cc, rc)
		}
		tl := rt.TakeTally(minuteEnd(commitTS), commitTS.Add(time.Minute), 50, false)
		if tl.Attempts != 1 || tl.Successes != 1 || tl.StatsCallbacks != 1 || tl.ShapeReturnHeavy != 0 || tl.ActualMutMax != 40 {
			t.Fatalf("tally = %+v", tl)
		}

		// Verify ExecutedReturns resets to the winning attempt's lower count when
		// state shrinks on retry (5 on attempt 1 -> 2 on attempt 2, so shape_return_heavy == 0).
		db.mu.Lock()
		db.commitCalls = 0
		db.mu.Unlock()
		db.onCommit = func(call int, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
			if call == 1 {
				addFakeLease(db, r, store.Lease{State: "open", Allocation: 20, Granted: 20},
					[]fakeDonorRow{{shard: 0, alloc: 20}}, 1)
				return nil, abortedWithRetryInfo(time.Millisecond)
			}
			return &sppb.CommitResponse{
				CommitTimestamp: timestamppb.New(commitTS.Add(time.Minute)),
				CommitStats:     &sppb.CommitResponse_CommitStats{MutationCount: 40},
			}, nil
		}
		addFakeLease(db, r, store.Lease{State: "open", Allocation: 100, Granted: 100},
			[]fakeDonorRow{{shard: 0, alloc: 100}}, 1)
		h5, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 100, Granted: 100},
			ckpt(1, record.CheckpointOf{Return: 10, KeyStatus: 7}),
			ckpt(2, record.CheckpointOf{Return: 10, KeyStatus: 7}),
			ckpt(3, record.CheckpointOf{Return: 10, KeyStatus: 7}),
			ckpt(4, record.CheckpointOf{Return: 10, KeyStatus: 7}),
			ckpt(5, record.CheckpointOf{Return: 10, KeyStatus: 7}))
		out5 := rt.runCommit(context.Background(), []*held{h5}, []store.CommitRequest{h5.lease.Request()},
			func(h *held) int { return h.applied })
		if out5.err != nil || out5.committed != 1 {
			t.Fatalf("runCommit 5->2 = %+v", out5)
		}
		tl5 := rt.TakeTally(minuteEnd(commitTS.Add(time.Minute)), commitTS.Add(2*time.Minute), 60, true)
		if tl5.ShapeReturnHeavy != 0 || tl5.Successes != 1 {
			t.Fatalf("5->2 tally = %+v, want ShapeReturnHeavy=0", tl5)
		}
		// Verify explicit BeginTransaction interceptor ran and captured an ID.
		db.mu.Lock()
		explicitCount := len(db.explicitBeginTxIDs)
		db.mu.Unlock()
		if explicitCount == 0 {
			// Verify explicit BeginTransaction on a fresh read-only-body transaction with no abort.
			db.onCommit = nil
			tctx, tcancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer tcancel()
			_, err := db.client.ReadWriteTransactionWithOptions(tctx,
				func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					_, err := txn.ReadRow(ctx, "tr_lease", spanner.Key{r.Workspace, r.LeaseID}, []string{"state"})
					return err
				},
				spanner.TransactionOptions{BeginTransactionOption: spanner.ExplicitBeginTransaction})
			if err != nil {
				t.Fatalf("explicit begin tx: %v", err)
			}
			db.mu.Lock()
			explicitCount = len(db.explicitBeginTxIDs)
			db.mu.Unlock()
			if explicitCount == 0 {
				t.Fatal("expected unary interceptor to capture explicit BeginTransaction tx id")
			}
		}
	})

	t.Run("abort before commit on donor query then success", func(t *testing.T) {
		db, s := newFakeAuditorStore(t)
		r := store.LeaseRef{Workspace: "ws-r2", LeaseID: "lease-r2"}
		addFakeLease(db, r, store.Lease{State: "open", Allocation: 100, Granted: 100},
			[]fakeDonorRow{{shard: 0, alloc: 100}}, 1)

		var commitsAtAbort int
		var sawDonorTxID []byte
		db.onDonorQuery = func(call int, ref store.LeaseRef, req *sppb.ExecuteSqlRequest) ([]fakeDonorRow, error) {
			if call == 1 {
				sawDonorTxID = slices.Clone(req.GetTransaction().GetId())
				db.mu.Lock()
				commitsAtAbort = db.commitCalls
				db.mu.Unlock()
				return nil, abortedWithRetryInfo(time.Millisecond)
			}
			return []fakeDonorRow{{shard: 0, alloc: 100}}, nil
		}
		commitTS := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
		db.onCommit = func(call int, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
			if got := req.GetRequestOptions().GetTransactionTag(); got != "fastpath-commit-v2" {
				t.Errorf("TransactionTag = %q, want fastpath-commit-v2", got)
			}
			return &sppb.CommitResponse{
				CommitTimestamp: timestamppb.New(commitTS),
				CommitStats:     &sppb.CommitResponse_CommitStats{MutationCount: 38},
			}, nil
		}

		clock := &fakeClock{t: commitTS}
		rt, _, _ := newOfflineRuntime(t, s, clock)
		rt.InitTally(commitTS.Add(-10 * time.Second))
		h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 100, Granted: 100},
			refund(1, "a1"))
		out := rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
			func(h *held) int { return h.applied })
		if out.err != nil || out.committed != 1 {
			t.Fatalf("runCommit = %+v", out)
		}
		if len(sawDonorTxID) == 0 {
			t.Fatal("aborted donor ExecuteStreamingSql had empty transaction ID")
		}
		if commitsAtAbort != 0 {
			t.Fatalf("commits before donor abort = %d, want 0", commitsAtAbort)
		}
		db.mu.Lock()
		cc, rc := db.commitCalls, db.readLeaseCalls
		db.mu.Unlock()
		if cc != 1 || rc != 2 {
			t.Fatalf("commits=%d reads=%d, want 1/2", cc, rc)
		}
		tl := rt.TakeTally(minuteEnd(commitTS), commitTS.Add(time.Minute), 50, false)
		if tl.Attempts != 1 || tl.Successes != 1 || tl.StatsCallbacks != 1 {
			t.Fatalf("tally = %+v", tl)
		}
	})

	t.Run("retry crossing 10-minute bucket boundary", func(t *testing.T) {
		db, s := newFakeAuditorStore(t)
		r := store.LeaseRef{Workspace: "ws-r3", LeaseID: "lease-r3"}
		addFakeLease(db, r, store.Lease{State: "open", Allocation: 100, Granted: 100},
			[]fakeDonorRow{{shard: 0, alloc: 100}}, 1)

		t0 := time.Date(2026, 12, 16, 1, 9, 59, 0, time.UTC)
		t1 := time.Date(2026, 12, 16, 1, 10, 1, 0, time.UTC)
		clock := &fakeClock{t: t0}
		db.onCommit = func(call int, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
			if call == 1 {
				clock.mu.Lock()
				clock.t = t1
				clock.mu.Unlock()
				return nil, abortedWithRetryInfo(time.Millisecond)
			}
			return &sppb.CommitResponse{
				CommitTimestamp: timestamppb.New(t1),
				CommitStats:     &sppb.CommitResponse_CommitStats{MutationCount: 38},
			}, nil
		}

		rt, _, _ := newOfflineRuntime(t, s, clock)
		rt.InitTally(t0.Add(-9 * time.Second))
		h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 100, Granted: 100},
			refund(1, "a1"))
		out := rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
			func(h *held) int { return h.applied })
		if out.err != nil || out.committed != 1 {
			t.Fatalf("runCommit = %+v", out)
		}
		tlEarly := rt.TakeTally(time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 10, 20, 0, time.UTC), 10, false)
		tlLate := rt.TakeTally(time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 11, 20, 0, time.UTC), 60, true)
		if tlEarly.Attempts != 0 || tlEarly.Successes != 0 {
			t.Fatalf("01:10:00Z bucket = %+v, want 0 attempts", tlEarly)
		}
		if tlLate.Attempts != 1 || tlLate.Successes != 1 || tlLate.StatsCallbacks != 1 || tlLate.LateAttempts != 0 || tlLate.LateTotal != 0 {
			t.Fatalf("01:11:00Z bucket = %+v, want 1 clean attempt", tlLate)
		}
	})
}

func TestS45RejectedCheckpointGateHold(t *testing.T) {
	db, s := newFakeAuditorStore(t)
	r := store.LeaseRef{Workspace: "ws-s45", LeaseID: "lease-s45"}
	addFakeLease(db, r, store.Lease{State: "open", Allocation: 100, Granted: 100, Consumed: 0},
		[]fakeDonorRow{{shard: 0, alloc: 100}}, 1)
	commitTS := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
	db.onCommit = func(call int, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
		return &sppb.CommitResponse{
			CommitTimestamp: timestamppb.New(commitTS),
			CommitStats:     &sppb.CommitResponse_CommitStats{MutationCount: 38},
		}, nil
	}

	var observedStat store.CommitStat
	var sawStat atomic.Bool
	var observedRes []store.CommitResult
	wrap := &funcStore{
		Store: s,
		commit: func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
			// Observe the exact CommitStat without swallowing the runtime's sink:
			// run the real store directly and inspect results, while Runtime's own
			// context sink captures stats cleanly (we also verify via a direct call).
			res, ts, err := s.Commit(ctx, reqs)
			observedRes = slices.Clone(res)
			return res, ts, err
		},
	}

	clock := &fakeClock{t: commitTS}
	rt, alerts, alertsMu := newOfflineRuntime(t, wrap, clock)
	rt.InitTally(time.Date(2026, 12, 16, 0, 59, 30, 0, time.UTC))
	// Rejected checkpoint: Return=500 > allocation(100) - consumed(0), AuditFaultSeq unset.
	h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 100, Granted: 100},
		ckpt(1, record.CheckpointOf{Return: 500, OpenSum: 0, KeyStatus: 7}))
	req := h.lease.Request()
	out := rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{req},
		func(h *held) int { return h.applied })
	if out.err != nil || out.committed != 1 {
		t.Fatalf("runCommit = %+v", out)
	}
	if len(observedRes) != 1 || observedRes[0].AuditFault == nil || *observedRes[0].AuditFault != 1 {
		t.Fatalf("results = %+v, want AuditFault=1", observedRes)
	}
	// Confirm SQL carried revoked = TRUE.
	db.mu.Lock()
	sqls := slices.Clone(db.leaseUpdateSQLs)
	db.mu.Unlock()
	if len(sqls) != 1 || !strings.Contains(sqls[0], "revoked = TRUE") {
		t.Fatalf("lease update SQLs = %q, want revoked = TRUE", sqls)
	}
	// Confirm ExecutedReturns == 0 via direct sink call on same request.
	if _, _, err := s.Commit(store.WithCommitStatSink(context.Background(), func(st store.CommitStat) {
		observedStat = st
		sawStat.Store(true)
	}), []store.CommitRequest{req}); err != nil {
		t.Fatal(err)
	}
	if !sawStat.Load() || observedStat.ExecutedReturns != 0 || observedStat.Committed != 1 {
		t.Fatalf("observedStat = %+v", observedStat)
	}

	tl := rt.TakeTally(time.Date(2026, 12, 16, 1, 6, 0, 0, time.UTC),
		time.Date(2026, 12, 16, 1, 6, 20, 0, time.UTC), 60, true)
	if tl.Successes != 1 || tl.Failures != 0 || tl.Malformed != 0 || tl.Underestimates != 0 ||
		tl.Refusals != 0 || tl.StatsCallbacks != 1 || tl.StatsNil != 0 {
		t.Fatalf("tally = %+v", tl)
	}
	alertsMu.Lock()
	gotAlerts := slices.Clone(*alerts)
	alertsMu.Unlock()
	if len(gotAlerts) != 1 || gotAlerts[0].what != AlertAuditFault || AlertKind(gotAlerts[0].what) != "audit_fault" {
		t.Fatalf("alerts = %+v, want single AlertAuditFault", gotAlerts)
	}

	// Build a complete reconciled gate sequence [01:00:00Z, 01:10:00Z) carrying tl
	// at 01:06:00Z and a sibling active minute at 01:02:00Z with both required
	// live-gate shapes. Verify audit_fault, fault_usage, and gap hold while the
	// alert-free control clears.
	in := buildEligibleGateInput(t, map[time.Time]Tally{
		tl.WindowEnd: tl,
	})
	if res := evalCanaryGate(in); !res.cleared {
		t.Fatalf("alert-free control did not clear: %v", res.reasons)
	}
	for _, kind := range []string{"audit_fault", "fault_usage", "gap"} {
		withAlert := in
		withAlert.alertKinds = []string{kind}
		if res := evalCanaryGate(withAlert); res.cleared {
			t.Fatalf("gate cleared despite %s alert", kind)
		}
	}
}

func TestRealShardCap65DonorLocalVs65CreditNonLocal(t *testing.T) {
	t.Run("65-donor readLeaseMoney isolates and quarantines B", func(t *testing.T) {
		db, s := newFakeAuditorStore(t)
		ts := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
		db.onCommit = func(call int, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
			return &sppb.CommitResponse{
				CommitTimestamp: timestamppb.New(ts),
				CommitStats:     &sppb.CommitResponse_CommitStats{MutationCount: 38},
			}, nil
		}
		donors65 := make([]fakeDonorRow, 65)
		for i := range 65 {
			donors65[i] = fakeDonorRow{shard: int64(i), alloc: 10}
		}
		ids := []string{"A1", "A2", "B", "C"}
		clock := &fakeClock{t: ts}
		rt, alerts, alertsMu := newOfflineRuntime(t, s, clock)
		var batch []*held
		var reqs []store.CommitRequest
		deliveries := map[string]*fakeDelivery{}
		for _, id := range ids {
			ref := store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}
			donors := []fakeDonorRow{{shard: 0, alloc: 100}}
			if id == "B" {
				donors = donors65
			}
			addFakeLease(db, ref, store.Lease{State: "open", Allocation: 100, Granted: 100}, donors, 1)
			h, ds := makeHeldLease(t, ref, store.Lease{State: "open", Allocation: 100, Granted: 100}, refund(1, "a1"))
			deliveries[id] = ds[0]
			batch = append(batch, h)
			reqs = append(reqs, h.lease.Request())
		}
		invoked := rt.commit(context.Background(), batch, reqs)
		if invoked != 5 { // 1 primary + 4 solo fallbacks
			t.Fatalf("invoked = %d, want 5", invoked)
		}
		for _, id := range []string{"A1", "A2", "C"} {
			if deliveries[id].acked() != 1 {
				t.Errorf("healthy sibling %s acked = %d, want 1", id, deliveries[id].acked())
			}
		}
		if deliveries["B"].acked() != 0 {
			t.Errorf("B acked = %d, want 0", deliveries["B"].acked())
		}
		if !batch[2].quarantined {
			t.Fatal("B was not quarantined")
		}
		alertsMu.Lock()
		got := slices.Clone(*alerts)
		alertsMu.Unlock()
		if len(got) != 1 || got[0].what != AlertLeaseQuarantined || got[0].subject != "lease=B code=local" {
			t.Fatalf("alerts = %+v, want [lease=B code=local]", got)
		}
	})

	t.Run("65-shard readCreditRows drops with no fanout and no quarantine", func(t *testing.T) {
		db, s := newFakeAuditorStore(t)
		ts := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
		refA := store.LeaseRef{Workspace: "ws-bad65", LeaseID: "A1"}
		refB := store.LeaseRef{Workspace: "ws-ok", LeaseID: "B1"}
		addFakeLease(db, refA, store.Lease{State: "open", Allocation: 100, Granted: 100},
			[]fakeDonorRow{{shard: 0, alloc: 100}}, 65)
		addFakeLease(db, refB, store.Lease{State: "open", Allocation: 100, Granted: 100},
			[]fakeDonorRow{{shard: 0, alloc: 100}}, 1)
		clock := &fakeClock{t: ts}
		rt, alerts, alertsMu := newOfflineRuntime(t, s, clock)
		hA, dA := makeHeldLease(t, refA, store.Lease{State: "open", Allocation: 100, Granted: 100},
			ckpt(1, record.CheckpointOf{Return: 10, KeyStatus: 7}))
		hB, dB := makeHeldLease(t, refB, store.Lease{State: "open", Allocation: 100, Granted: 100},
			refund(1, "b1"))
		invoked := rt.commit(context.Background(), []*held{hA, hB}, []store.CommitRequest{hA.lease.Request(), hB.lease.Request()})
		if invoked != 1 {
			t.Fatalf("invoked = %d, want 1 (no solo fanout)", invoked)
		}
		if dA[0].acked() != 0 || dB[0].acked() != 0 || hA.quarantined || hB.quarantined {
			t.Fatalf("unexpected ack/quarantine: dA=%d dB=%d qA=%v qB=%v", dA[0].acked(), dB[0].acked(), hA.quarantined, hB.quarantined)
		}
		alertsMu.Lock()
		got := slices.Clone(*alerts)
		alertsMu.Unlock()
		if len(got) != 0 {
			t.Fatalf("alerts = %+v, want none", got)
		}
		tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
		if tl.Failures != 1 || tl.FailureClasses["other"] != 1 {
			t.Fatalf("tally = %+v, want Failures=1 other=1", tl)
		}
	})
}

type funcStore struct {
	Store
	commit func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error)
}

func (f *funcStore) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	if f.commit != nil {
		return f.commit(ctx, reqs)
	}
	return f.Store.Commit(ctx, reqs)
}

// parseTallyLine parses the 34-field single-line output of Tally.Line().
func parseTallyLine(line string) (Tally, error) {
	const prefix = "fastpath auditor: "
	if !strings.HasPrefix(line, prefix) {
		return Tally{}, fmt.Errorf("missing prefix in %q", line)
	}
	if strings.ContainsAny(line, "\r\n") {
		return Tally{}, errors.New("tally line contains newline")
	}
	parts := strings.Split(strings.TrimPrefix(line, prefix), " ")
	if len(parts) != 34 {
		return Tally{}, fmt.Errorf("got %d fields, want 34", len(parts))
	}
	wantOrder := []string{
		"window_end", "period_s", "rounds", "attempts", "successes", "failures", "skipped",
		"failure_classes", "stats_callbacks", "stats_missing_callbacks", "stats_nil", "underestimates",
		"late_attempts", "late_total", "in_flight", "accepted_entries", "committed_leases", "refusals",
		"malformed", "pending_count", "pending_bytes", "oldest_delivery_age_ms", "max_batch", "max_batch_ms",
		"max_round_ms", "est_bytes_sum", "est_bytes_max", "est_mut_sum", "est_mut_max", "actual_mut_sum",
		"actual_mut_max", "shape_manifest_100", "shape_charged_accounting", "shape_return_heavy",
	}
	var out Tally
	for i, part := range parts {
		k, v, ok := strings.Cut(part, "=")
		if !ok || k != wantOrder[i] {
			return Tally{}, fmt.Errorf("field %d is %q, want %s=...", i, part, wantOrder[i])
		}
		switch k {
		case "window_end":
			ts, err := time.Parse(time.RFC3339, v)
			if err != nil {
				return Tally{}, err
			}
			out.WindowEnd = ts.UTC()
		case "failure_classes":
			if v != "none" {
				out.FailureClasses = map[string]int64{}
				for _, entry := range strings.Split(v, ",") {
					ck, cv, ok := strings.Cut(entry, ":")
					if !ok {
						return Tally{}, fmt.Errorf("bad failure_class %q", entry)
					}
					n, err := strconv.ParseInt(cv, 10, 64)
					if err != nil {
						return Tally{}, err
					}
					out.FailureClasses[ck] = n
				}
			}
		default:
			if strings.Contains(v, ".") {
				return Tally{}, fmt.Errorf("float in integer field %s=%s", k, v)
			}
			n, err := strconv.ParseInt(v, 10, 64)
			if err != nil {
				return Tally{}, err
			}
			switch k {
			case "period_s":
				out.PeriodSeconds = n
			case "rounds":
				out.Rounds = n
			case "attempts":
				out.Attempts = n
			case "successes":
				out.Successes = n
			case "failures":
				out.Failures = n
			case "skipped":
				out.Skipped = n
			case "stats_callbacks":
				out.StatsCallbacks = n
			case "stats_missing_callbacks":
				out.StatsMissingCallbacks = n
			case "stats_nil":
				out.StatsNil = n
			case "underestimates":
				out.Underestimates = n
			case "late_attempts":
				out.LateAttempts = n
			case "late_total":
				out.LateTotal = n
			case "in_flight":
				out.InFlight = n
			case "accepted_entries":
				out.AcceptedEntries = n
			case "committed_leases":
				out.CommittedLeases = n
			case "refusals":
				out.Refusals = n
			case "malformed":
				out.Malformed = n
			case "pending_count":
				out.PendingCount = n
			case "pending_bytes":
				out.PendingBytes = n
			case "oldest_delivery_age_ms":
				out.OldestDeliveryAgeMs = n
			case "max_batch":
				out.MaxBatch = n
			case "max_batch_ms":
				out.MaxBatchMs = n
			case "max_round_ms":
				out.MaxRoundMs = n
			case "est_bytes_sum":
				out.EstBytesSum = n
			case "est_bytes_max":
				out.EstBytesMax = n
			case "est_mut_sum":
				out.EstMutSum = n
			case "est_mut_max":
				out.EstMutMax = n
			case "actual_mut_sum":
				out.ActualMutSum = n
			case "actual_mut_max":
				out.ActualMutMax = n
			case "shape_manifest_100":
				out.ShapeManifest100 = n
			case "shape_charged_accounting":
				out.ShapeChargedAccounting = n
			case "shape_return_heavy":
				out.ShapeReturnHeavy = n
			}
		}
	}
	return out, nil
}

type canaryBucketStat struct {
	commitAttempts int64
	avgBytes       float64
}

type canaryGateInput struct {
	procStart   time.Time
	startUTC    time.Time
	endUTC      time.Time
	cutoffEmit  time.Time
	freezeUTC   time.Time
	decisionUTC time.Time
	collectUTC  time.Time
	priorDecUTC time.Time
	lines       []string
	buckets     map[time.Time]canaryBucketStat
	alertKinds  []string
}

type canaryGateResult struct {
	cleared bool
	reasons []string
}

func (r canaryGateResult) hasReason(sub string) bool {
	return slices.ContainsFunc(r.reasons, func(s string) bool { return strings.Contains(s, sub) })
}

func evalCanaryGate(in canaryGateInput) canaryGateResult {
	var reasons []string
	fail := func(msg string) { reasons = append(reasons, msg) }
	done := func() canaryGateResult { return canaryGateResult{cleared: len(reasons) == 0, reasons: reasons} }
	if len(in.lines) == 0 {
		fail("missing lines")
		return done()
	}
	if in.freezeUTC.IsZero() {
		fail("missing FREEZE_UTC")
	}
	if !in.decisionUTC.UTC().Equal(in.decisionUTC.UTC().Truncate(time.Minute)) {
		fail("DECISION_UTC not minute-aligned")
	}
	if in.collectUTC.Before(in.decisionUTC.Add(time.Minute)) {
		fail("COLLECT_UTC before DECISION_UTC + 1m")
	}
	if !in.priorDecUTC.IsZero() && in.decisionUTC.Before(in.priorDecUTC.Add(time.Minute)) {
		fail("DECISION_UTC before prior DECISION_UTC + 1m")
	}
	for _, k := range in.alertKinds {
		fail("unresolved alert: " + k)
	}
	parsed := make([]Tally, 0, len(in.lines))
	seen := map[time.Time]bool{}
	for _, line := range in.lines {
		tl, err := parseTallyLine(line)
		if err != nil {
			fail("parse error: " + err.Error())
			return done()
		}
		if seen[tl.WindowEnd] {
			fail("duplicate window_end")
			continue
		}
		seen[tl.WindowEnd] = true
		if tl.Attempts != tl.Successes+tl.Failures+tl.Skipped {
			fail("attempts identity")
		}
		var classSum int64
		for _, v := range tl.FailureClasses {
			classSum += v
		}
		if classSum != tl.Failures {
			fail("failure_classes identity")
		}
		if tl.StatsCallbacks != tl.Successes {
			fail("stats_callbacks identity")
		}
		if tl.StatsMissingCallbacks != 0 || tl.StatsNil != 0 {
			fail("stats_nil or missing callback")
		}
		if tl.AcceptedEntries != tl.CommittedLeases+tl.Refusals+tl.Malformed {
			fail("accepted_entries identity")
		}
		if tl.LateAttempts < 0 || tl.InFlight < 0 {
			fail("negative late or in_flight")
		}
		if tl.Underestimates > 0 || tl.Failures > 0 || tl.Malformed > 0 || tl.Skipped > 0 || tl.Refusals > 0 {
			fail("disqualifying failure or refusal")
		}
		parsed = append(parsed, tl)
	}
	slices.SortFunc(parsed, func(a, b Tally) int { return a.WindowEnd.Compare(b.WindowEnd) })
	l0 := parsed[0]
	if l0.PeriodSeconds < 0 || l0.PeriodSeconds > 59 {
		fail("missing startup-partial line")
	}
	minStart := minuteEnd(in.procStart)
	if l0.WindowEnd.Before(minStart) || l0.WindowEnd.After(in.startUTC) {
		fail("L0 window_end out of range")
	}
	byEnd := map[time.Time]Tally{}
	for i, tl := range parsed {
		if i == 0 {
			if tl.LateTotal != tl.LateAttempts {
				fail("L0 late_total")
			}
		} else if tl.LateTotal != parsed[i-1].LateTotal+tl.LateAttempts {
			fail("late_total monotonicity")
		}
		byEnd[tl.WindowEnd] = tl
	}
	for end := l0.WindowEnd; !end.After(in.decisionUTC); end = end.Add(time.Minute) {
		tl, ok := byEnd[end]
		if !ok {
			fail("missing line " + end.Format(time.RFC3339))
			continue
		}
		if end.After(l0.WindowEnd) && tl.PeriodSeconds != 60 {
			fail("non-startup period_s != 60")
		}
	}
	var cutoff time.Time
	for end := in.endUTC.Add(time.Minute); !end.After(in.decisionUTC); end = end.Add(time.Minute) {
		if tl, ok := byEnd[end]; ok && tl.InFlight == 0 {
			cutoff = end
			break
		}
	}
	if cutoff.IsZero() {
		fail("missing CUTOFF_UTC")
	} else {
		minDec := cutoff.Add(time.Minute)
		if !in.cutoffEmit.IsZero() && minuteEnd(in.cutoffEmit).After(minDec) {
			minDec = minuteEnd(in.cutoffEmit)
		}
		if !in.freezeUTC.IsZero() {
			if ft := in.freezeUTC.UTC().Truncate(time.Minute); ft.After(minDec) {
				minDec = ft
			}
		}
		if in.decisionUTC.Before(minDec) {
			fail("DECISION_UTC below freeze/cutoff bound")
		}
	}
	if dec, ok := byEnd[in.decisionUTC]; ok {
		if dec.InFlight != 0 {
			fail("DECISION_UTC in_flight > 0")
		}
		if dec.LateTotal != 0 {
			fail("late_total > 0")
		}
	}
	var totalSucc, shapeCharged, shapeReturn int64
	for bEnd := in.startUTC.Add(10 * time.Minute); !bEnd.After(in.endUTC); bEnd = bEnd.Add(10 * time.Minute) {
		var bSucc, bInv, bEstBytes int64
		for end := bEnd.Add(-9 * time.Minute); !end.After(bEnd); end = end.Add(time.Minute) {
			tl := byEnd[end]
			bSucc += tl.Successes
			bInv += tl.Attempts - tl.Skipped
			bEstBytes += tl.EstBytesSum
			shapeCharged += tl.ShapeChargedAccounting
			shapeReturn += tl.ShapeReturnHeavy
		}
		totalSucc += bSucc
		st, has := in.buckets[bEnd]
		if bInv == 0 {
			if has && st.commitAttempts != 0 {
				fail("unexpected bucket row")
			}
			continue
		}
		if !has || st.commitAttempts < bSucc || st.commitAttempts > bInv {
			fail("bucket count mismatch")
		}
		if bSucc > 0 && st.avgBytes*float64(bSucc) > float64(bEstBytes) {
			fail("avg_bytes exceeds estimate")
		}
	}
	if totalSucc == 0 {
		fail("zero active buckets")
	}
	if shapeCharged == 0 || shapeReturn == 0 {
		fail("missing live-gate shape")
	}
	return done()
}

func buildEligibleGateInput(t *testing.T, overrides map[time.Time]Tally) canaryGateInput {
	t.Helper()
	procStart := time.Date(2026, 12, 16, 0, 58, 30, 0, time.UTC)
	startUTC := time.Date(2026, 12, 16, 1, 0, 0, 0, time.UTC)
	endUTC := time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC)
	cutoffEmit := time.Date(2026, 12, 16, 1, 11, 20, 0, time.UTC)
	freezeUTC := time.Date(2026, 12, 16, 1, 11, 25, 0, time.UTC)
	decisionUTC := time.Date(2026, 12, 16, 1, 12, 0, 0, time.UTC)
	collectUTC := time.Date(2026, 12, 16, 1, 13, 5, 0, time.UTC)
	shapeMinute := time.Date(2026, 12, 16, 1, 2, 0, 0, time.UTC)

	var lines []string
	var bucketSucc int64
	for end := time.Date(2026, 12, 16, 0, 59, 0, 0, time.UTC); !end.After(decisionUTC); end = end.Add(time.Minute) {
		tl := Tally{WindowEnd: end, PeriodSeconds: 60, Rounds: 60}
		if end.Equal(time.Date(2026, 12, 16, 0, 59, 0, 0, time.UTC)) {
			tl.PeriodSeconds = 30
		}
		if end.Equal(shapeMinute) {
			tl.Attempts = 1
			tl.Successes = 1
			tl.StatsCallbacks = 1
			tl.AcceptedEntries = 1
			tl.CommittedLeases = 1
			tl.EstBytesSum = 20_000
			tl.EstBytesMax = 20_000
			tl.EstMutSum = 5000
			tl.EstMutMax = 5000
			tl.ActualMutSum = 200
			tl.ActualMutMax = 200
			tl.ShapeChargedAccounting = 1
			tl.ShapeReturnHeavy = 1
		}
		if ov, ok := overrides[end]; ok {
			tl = ov
		}
		if end.After(startUTC) && !end.After(endUTC) {
			bucketSucc += tl.Successes
		}
		lines = append(lines, tl.Line())
	}
	return canaryGateInput{
		procStart:   procStart,
		startUTC:    startUTC,
		endUTC:      endUTC,
		cutoffEmit:  cutoffEmit,
		freezeUTC:   freezeUTC,
		decisionUTC: decisionUTC,
		collectUTC:  collectUTC,
		lines:       lines,
		buckets:     map[time.Time]canaryBucketStat{endUTC: {commitAttempts: bucketSucc, avgBytes: 100}},
	}
}
