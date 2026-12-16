package store

import (
	"context"
	"errors"
	"io"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

type streamFault func(method string, msg any) error

// notFoundInjector injects a gRPC status error on matching StreamingRead or
// ExecuteStreamingSql requests without forwarding matched requests to the
// emulator (so an inline-begun read-write transaction is never left open there).
type notFoundInjector struct {
	mu    sync.Mutex
	fault streamFault
	hits  int
}

func (inj *notFoundInjector) set(f streamFault) {
	inj.mu.Lock()
	defer inj.mu.Unlock()
	inj.fault = f
	inj.hits = 0
}

func (inj *notFoundInjector) count() int {
	inj.mu.Lock()
	defer inj.mu.Unlock()
	return inj.hits
}

func (inj *notFoundInjector) active() bool {
	inj.mu.Lock()
	defer inj.mu.Unlock()
	return inj.fault != nil
}

func (inj *notFoundInjector) match(method string, msg any) error {
	inj.mu.Lock()
	f := inj.fault
	inj.mu.Unlock()
	if f == nil {
		return nil
	}
	err := f(method, msg)
	if err != nil {
		inj.mu.Lock()
		inj.hits++
		inj.mu.Unlock()
	}
	return err
}

func (inj *notFoundInjector) interceptor() grpc.StreamClientInterceptor {
	return func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn, method string,
		streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
		if !inj.active() || (method != spannerpb.Spanner_StreamingRead_FullMethodName &&
			method != spannerpb.Spanner_ExecuteStreamingSql_FullMethodName) {
			return streamer(ctx, desc, cc, method, opts...)
		}
		return &notFoundStream{
			ctx:    ctx,
			inj:    inj,
			method: method,
			open: func() (grpc.ClientStream, error) {
				return streamer(ctx, desc, cc, method, opts...)
			},
		}, nil
	}
}

// notFoundStream delivers an injected status error from RecvMsg rather than
// SendMsg, matching how Spanner delivers server-side streaming errors and
// avoiding client-side inline-begin translation to codes.Internal.
type notFoundStream struct {
	ctx    context.Context
	inj    *notFoundInjector
	method string
	open   func() (grpc.ClientStream, error)

	mu  sync.Mutex
	st  grpc.ClientStream
	err error
}

func (s *notFoundStream) Header() (metadata.MD, error) {
	s.mu.Lock()
	st, err := s.st, s.err
	s.mu.Unlock()
	if err != nil || st == nil {
		return nil, nil
	}
	return st.Header()
}

func (s *notFoundStream) Trailer() metadata.MD {
	s.mu.Lock()
	st := s.st
	s.mu.Unlock()
	if st == nil {
		return nil
	}
	return st.Trailer()
}

func (s *notFoundStream) CloseSend() error {
	s.mu.Lock()
	st, err := s.st, s.err
	s.mu.Unlock()
	if err != nil || st == nil {
		return nil
	}
	return st.CloseSend()
}

func (s *notFoundStream) Context() context.Context {
	s.mu.Lock()
	st := s.st
	s.mu.Unlock()
	if st == nil {
		return s.ctx
	}
	return st.Context()
}

func (s *notFoundStream) SendMsg(m any) error {
	if err := s.inj.match(s.method, m); err != nil {
		s.mu.Lock()
		s.err = err
		s.mu.Unlock()
		return nil
	}
	s.mu.Lock()
	st := s.st
	s.mu.Unlock()
	if st == nil {
		var err error
		st, err = s.open()
		if err != nil {
			return err
		}
		s.mu.Lock()
		s.st = st
		s.mu.Unlock()
	}
	return st.SendMsg(m)
}

func (s *notFoundStream) RecvMsg(m any) error {
	s.mu.Lock()
	st, err := s.st, s.err
	s.mu.Unlock()
	if err != nil {
		return err
	}
	if st == nil {
		return io.EOF
	}
	return st.RecvMsg(m)
}

func notFoundStoreOn(t *testing.T, ctx context.Context, dbName string) (*Store, *spanner.Client, *notFoundInjector) {
	t.Helper()
	inj := &notFoundInjector{}
	c, err := emulator.Client(ctx, dbName,
		option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(inj.interceptor())))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(c.Close)
	s, err := New(c, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	return s, c, inj
}

func failTableRead(table string) streamFault {
	return func(method string, msg any) error {
		if method != spannerpb.Spanner_StreamingRead_FullMethodName {
			return nil
		}
		req, ok := msg.(*spannerpb.ReadRequest)
		if !ok || req.GetTable() != table {
			return nil
		}
		return status.Errorf(codes.NotFound, "Table not found: %s (injected)", table)
	}
}

func failWildcardDecideRead() streamFault {
	return func(method string, msg any) error {
		if method != spannerpb.Spanner_StreamingRead_FullMethodName {
			return nil
		}
		req, ok := msg.(*spannerpb.ReadRequest)
		if !ok || req.GetTable() != "tr_fastpath_edge_decide" {
			return nil
		}
		keys := req.GetKeySet().GetKeys()
		if len(keys) == 1 && len(keys[0].GetValues()) > 0 && keys[0].GetValues()[0].GetStringValue() == DecideWildcard {
			return status.Error(codes.NotFound, "Table not found: tr_fastpath_edge_decide (injected)")
		}
		return nil
	}
}

func failTableQuery(table string) streamFault {
	needle := "FROM " + table
	return func(method string, msg any) error {
		if method != spannerpb.Spanner_ExecuteStreamingSql_FullMethodName {
			return nil
		}
		req, ok := msg.(*spannerpb.ExecuteSqlRequest)
		if !ok || !strings.Contains(req.GetSql(), needle) {
			return nil
		}
		return status.Errorf(codes.NotFound, "Table not found: %s (injected)", table)
	}
}

func failFindLeaseQuery() streamFault {
	return func(method string, msg any) error {
		if method != spannerpb.Spanner_ExecuteStreamingSql_FullMethodName {
			return nil
		}
		req, ok := msg.(*spannerpb.ExecuteSqlRequest)
		if !ok || !strings.Contains(req.GetSql(), "tr_lease_by_id") {
			return nil
		}
		return status.Error(codes.NotFound, "Index not found: tr_lease_by_id (injected)")
	}
}

func assertNonRowNotFound(t *testing.T, err error, inj *notFoundInjector) {
	t.Helper()
	if err == nil {
		t.Fatalf("got nil error, want non-row codes.NotFound (injected %d times)", inj.count())
	}
	if errors.Is(err, spanner.ErrRowNotFound) {
		t.Fatalf("got ErrRowNotFound (%v), want non-row codes.NotFound", err)
	}
	if spanner.ErrCode(err) != codes.NotFound {
		t.Fatalf("got code %v (%v), want codes.NotFound", spanner.ErrCode(err), err)
	}
	if inj.count() == 0 {
		t.Fatalf("interceptor did not match any call, yet got error: %v", err)
	}
}

func testDeadline(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	t.Cleanup(cancel)
	return ctx
}

// TestOnlyRowNotFoundMeansAbsent verifies every single-row read site in store
// (plus FindLease and storetest.RunEnabler): a genuinely absent row keeps its
// absent answer, while a non-row gRPC NotFound status propagates as an error
// instead of being mapped to the absent outcome.
func TestOnlyRowNotFoundMeansAbsent(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	setupCtx, setupCancel := context.WithTimeout(context.Background(), 60*time.Second)
	t.Cleanup(setupCancel)

	base := spikeStore(t)
	s, _, inj := notFoundStoreOn(t, setupCtx, "spike")
	missing := LeaseRef{Workspace: storetest.UniqueID("ws"), LeaseID: NewLeaseID()}

	t.Run("Load", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		if _, err := s.Load(ctx, missing); !errors.Is(err, ErrNoLease) {
			t.Fatalf("absent row: got %v, want ErrNoLease", err)
		}
		inj.set(failTableRead("tr_lease"))
		_, err := s.Load(ctx, missing)
		assertNonRowNotFound(t, err, inj)
		if errors.Is(err, ErrNoLease) {
			t.Fatalf("non-row NotFound mapped to ErrNoLease: %v", err)
		}
		// A non-row NotFound must not evict a cached lease from found.
		inj.set(nil)
		ref := grantLease(t, base, 10, 100)
		if got, err := s.FindLease(ctx, ref.LeaseID); err != nil || got != ref {
			t.Fatalf("FindLease: got %+v %v, want %+v", got, err, ref)
		}
		inj.set(failTableRead("tr_lease"))
		_, err = s.Load(ctx, ref)
		assertNonRowNotFound(t, err, inj)
		inj.set(failFindLeaseQuery())
		if got, err := s.FindLease(ctx, ref.LeaseID); err != nil || got != ref {
			t.Fatalf("FindLease after non-row Load failure: got %+v %v, want cached %+v", got, err, ref)
		}
	})

	t.Run("FindLease", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		if _, err := s.FindLease(ctx, NewLeaseID()); !errors.Is(err, ErrNoLease) {
			t.Fatalf("absent row: got %v, want ErrNoLease", err)
		}
		inj.set(failFindLeaseQuery())
		_, err := s.FindLease(ctx, NewLeaseID())
		assertNonRowNotFound(t, err, inj)
		if errors.Is(err, ErrNoLease) {
			t.Fatalf("non-row NotFound mapped to ErrNoLease: %v", err)
		}
	})

	t.Run("ReadLease", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		if _, _, err := s.ReadLease(ctx, missing); !errors.Is(err, ErrNoLease) {
			t.Fatalf("absent row: got %v, want ErrNoLease", err)
		}
		inj.set(failTableRead("tr_lease"))
		_, _, err := s.ReadLease(ctx, missing)
		assertNonRowNotFound(t, err, inj)
		if errors.Is(err, ErrNoLease) {
			t.Fatalf("non-row NotFound mapped to ErrNoLease: %v", err)
		}
	})

	t.Run("Commit_readLeaseMoney", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		got, _, err := s.Commit(ctx, []CommitRequest{{Ref: missing}})
		if err != nil || len(got) != 1 || got[0].Refused != RefusedClosed {
			t.Fatalf("absent row: got %+v %v, want RefusedClosed", got, err)
		}
		inj.set(failTableRead("tr_lease"))
		got, _, err = s.Commit(ctx, []CommitRequest{{Ref: missing}})
		assertNonRowNotFound(t, err, inj)
		if len(got) != 0 || errors.Is(err, ErrNoLease) {
			t.Fatalf("non-row NotFound: got %+v %v, want nil results and non-ErrNoLease error", got, err)
		}
	})

	t.Run("CloseLease_readLeaseMoney", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		if _, err := s.CloseLease(ctx, missing, 0, time.Time{}, time.Now().UTC()); !errors.Is(err, ErrNoLease) {
			t.Fatalf("absent row: got %v, want ErrNoLease", err)
		}
		inj.set(failTableRead("tr_lease"))
		_, err := s.CloseLease(ctx, missing, 0, time.Time{}, time.Now().UTC())
		assertNonRowNotFound(t, err, inj)
		if errors.Is(err, ErrNoLease) {
			t.Fatalf("non-row NotFound mapped to ErrNoLease: %v", err)
		}
	})

	t.Run("ShortfallWrite", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		got, err := s.ShortfallWrite(ctx, owner, missing, 10)
		if err != nil || got.Refused != RefusedClosed {
			t.Fatalf("absent row: got %+v %v, want RefusedClosed", got, err)
		}
		inj.set(failTableRead("tr_lease"))
		got, err = s.ShortfallWrite(ctx, owner, missing, 10)
		assertNonRowNotFound(t, err, inj)
		if got != (ShortfallResult{}) {
			t.Fatalf("non-row NotFound: got %+v, want zero ShortfallResult", got)
		}
	})

	t.Run("ReadBoot", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		kid := storetest.UniqueID("kid")
		if _, found, err := s.ReadBoot(ctx, kid); err != nil || found {
			t.Fatalf("absent row: got found=%v err=%v, want false nil", found, err)
		}
		inj.set(failTableRead("tr_entities"))
		_, found, err := s.ReadBoot(ctx, kid)
		assertNonRowNotFound(t, err, inj)
		if found {
			t.Fatalf("non-row NotFound: got found=true")
		}
	})

	t.Run("DeleteDecide", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		ws := storetest.UniqueID("ws")
		got, err := s.DeleteDecide(ctx, ws, "gcp", "us-central1", false)
		if err != nil || got.Found || got.Deleted {
			t.Fatalf("absent row: got %+v %v, want Found=false Deleted=false", got, err)
		}
		inj.set(failTableRead("tr_fastpath_edge_decide"))
		got, err = s.DeleteDecide(ctx, ws, "gcp", "us-central1", false)
		assertNonRowNotFound(t, err, inj)
		if got != (DecideDeleted{}) {
			t.Fatalf("non-row NotFound: got %+v, want zero DecideDeleted", got)
		}
	})

	t.Run("Append_drainRow", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		ref := grantLease(t, base, 30, 100)
		got, err := s.Append(ctx, terminal(ref, "a1", "r1", 4, 10))
		if err != nil || got.Refused != "" {
			t.Fatalf("absent drain row: got %+v %v, want accepted append", got, err)
		}
		inj.set(failTableRead("tr_lease_drain"))
		got, err = s.Append(ctx, terminal(ref, "a1", "r2", 4, 10))
		assertNonRowNotFound(t, err, inj)
		if got != (AppendResult{}) {
			t.Fatalf("non-row NotFound: got %+v, want zero AppendResult", got)
		}
		rows, _, err := base.ReadDrainSince(ctx, ref, time.Time{})
		if err != nil || !slices.Equal(ids(rows), []string{"r1"}) {
			t.Fatalf("drain rows after failed append: %v %v, want [r1]", ids(rows), err)
		}
	})

	t.Run("Append_leaseClosed", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		got, err := s.Append(ctx, terminal(missing, "a1", "r1", 4, 10))
		if err != nil || got.Refused != RefusedClosed {
			t.Fatalf("absent lease row: got %+v %v, want RefusedClosed", got, err)
		}
		inj.set(failTableRead("tr_lease"))
		got, err = s.Append(ctx, terminal(missing, "a1", "r1", 4, 10))
		assertNonRowNotFound(t, err, inj)
		if got != (AppendResult{}) {
			t.Fatalf("non-row NotFound: got %+v, want zero AppendResult", got)
		}
	})

	t.Run("Grant_readGranted", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		ws := seedWorkspace(t, 100)
		got, err := s.Grant(ctx, grantOf(ws, 10))
		if err != nil || got.Refused != "" {
			t.Fatalf("absent lease row: got %+v %v, want granted", got, err)
		}
		inj.set(failTableRead("tr_lease"))
		got, err = s.Grant(ctx, grantOf(ws, 10))
		assertNonRowNotFound(t, err, inj)
		if got.Refused != "" {
			t.Fatalf("non-row NotFound: got refusal %q, want empty", got.Refused)
		}
	})

	t.Run("Grant_memberServing", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		ws := seedWorkspace(t, 100)
		req := grantOf(ws, 10)
		req.Owner = Owner{Node: storetest.UniqueID("node"), Epoch: 1}
		got, err := s.Grant(ctx, req)
		if err != nil || got.Refused != RefusedNotServing {
			t.Fatalf("absent member row: got %+v %v, want RefusedNotServing", got, err)
		}
		inj.set(failTableRead("tr_fastpath_member"))
		got, err = s.Grant(ctx, req)
		assertNonRowNotFound(t, err, inj)
		if got.Refused != "" {
			t.Fatalf("non-row NotFound: got refusal %q, want empty", got.Refused)
		}
	})

	t.Run("workspaceEnabled", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		if _, err := shared.Apply(ctx, []*spanner.Mutation{storetest.Member(owner.Node, owner.Epoch)}); err != nil {
			t.Fatal(err)
		}
		wsOff := storetest.UniqueID("ws")
		got, err := s.Grant(ctx, grantOf(wsOff, 10))
		if err != nil || got.Refused != RefusedNotEnabled {
			t.Fatalf("Grant absent workspace row: got %+v %v, want RefusedNotEnabled", got, err)
		}
		inj.set(failTableRead("tr_fastpath_workspace"))
		got, err = s.Grant(ctx, grantOf(wsOff, 10))
		assertNonRowNotFound(t, err, inj)
		if got.Refused != "" {
			t.Fatalf("Grant non-row NotFound: got refusal %q, want empty", got.Refused)
		}
		inj.set(nil)
		refused, err := s.GrantReadiness(ctx, wsOff)
		if err != nil || refused != RefusedNotEnabled {
			t.Fatalf("GrantReadiness absent workspace row: got %q %v, want RefusedNotEnabled", refused, err)
		}
		inj.set(failTableRead("tr_fastpath_workspace"))
		refused, err = s.GrantReadiness(ctx, wsOff)
		assertNonRowNotFound(t, err, inj)
		if refused != "" {
			t.Fatalf("GrantReadiness non-row NotFound: got refusal %q, want empty", refused)
		}
	})

	t.Run("Join", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		epoch, _, err := s.Join(ctx, storetest.UniqueID("member"), []string{"owner"})
		if err != nil || epoch != 1 {
			t.Fatalf("absent member row: got epoch=%d err=%v, want 1 nil", epoch, err)
		}
		inj.set(failTableRead("tr_fastpath_member"))
		epoch, _, err = s.Join(ctx, storetest.UniqueID("member"), []string{"owner"})
		assertNonRowNotFound(t, err, inj)
		if epoch != 0 {
			t.Fatalf("non-row NotFound: got epoch=%d, want 0", epoch)
		}
	})

	t.Run("NodeStatus", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		addr := storetest.UniqueID("member")
		st, err := s.NodeStatus(ctx, addr)
		if err != nil || st.Found {
			t.Fatalf("absent member row: got %+v %v, want Found=false", st, err)
		}
		inj.set(failTableRead("tr_fastpath_member"))
		st, err = s.NodeStatus(ctx, addr)
		assertNonRowNotFound(t, err, inj)
		if st.Found {
			t.Fatalf("non-row NotFound: got Found=true")
		}
	})

	t.Run("Reap_lease", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		refused, _, err := s.Reap(ctx, missing, 0, due, reapOf("a1", 3))
		if !errors.Is(err, ErrNoLease) || refused != "" {
			t.Fatalf("absent lease row: got %q %v, want ErrNoLease", refused, err)
		}
		inj.set(failTableRead("tr_lease"))
		refused, _, err = s.Reap(ctx, missing, 0, due, reapOf("a1", 3))
		assertNonRowNotFound(t, err, inj)
		if errors.Is(err, ErrNoLease) || refused != "" {
			t.Fatalf("non-row NotFound: got %q %v, want non-ErrNoLease error", refused, err)
		}
	})

	t.Run("Reap_hold", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		ref, v := drained(t, base, 100)
		refused, _, err := s.Reap(ctx, ref, v, due, reapOf("missing-auth", 3))
		if err != nil || refused != RefusedNoHold {
			t.Fatalf("absent hold row: got %q %v, want RefusedNoHold", refused, err)
		}
		inj.set(failTableQuery("tr_lease_hold"))
		refused, _, err = s.Reap(ctx, ref, v, due, reapOf("missing-auth", 3))
		assertNonRowNotFound(t, err, inj)
		if refused != "" {
			t.Fatalf("non-row NotFound: got refusal %q, want empty", refused)
		}
	})

	t.Run("ReadStaged", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		auth := storetest.UniqueID("auth")
		if _, found, err := s.ReadStaged(ctx, auth, []byte("digest")); err != nil || found {
			t.Fatalf("absent staged row: got found=%v err=%v, want false nil", found, err)
		}
		inj.set(failTableRead("tr_lease_staged"))
		_, found, err := s.ReadStaged(ctx, auth, []byte("digest"))
		assertNonRowNotFound(t, err, inj)
		if found {
			t.Fatalf("non-row NotFound: got found=true")
		}
	})

	t.Run("RetireLease", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		got, err := s.RetireLease(ctx, missing)
		if err != nil || got.Outcome != RetireNotEligible {
			t.Fatalf("absent lease row: got %+v %v, want RetireNotEligible", got, err)
		}
		inj.set(failTableRead("tr_lease"))
		got, err = s.RetireLease(ctx, missing)
		assertNonRowNotFound(t, err, inj)
		if got.Outcome != "" {
			t.Fatalf("non-row NotFound: got outcome %q, want empty", got.Outcome)
		}
	})

	t.Run("WorkspaceStatus", func(t *testing.T) {
		ctx := testDeadline(t)
		defer inj.set(nil)
		ws := storetest.UniqueID("ws")
		st, err := s.WorkspaceStatus(ctx, ws)
		if err != nil || st.Enabled {
			t.Fatalf("absent workspace row: got %+v %v, want Enabled=false", st, err)
		}
		inj.set(failTableRead("tr_fastpath_workspace"))
		st, err = s.WorkspaceStatus(ctx, ws)
		assertNonRowNotFound(t, err, inj)
		if st.Enabled {
			t.Fatalf("non-row NotFound: got Enabled=true")
		}
	})

	// Hold singletons and wildcard decide rows are scoped to an isolated DB.
	isoName := storetest.UniqueID("nf")
	isoDB, err := emulator.Database(setupCtx, isoName, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(isoDB.Close)
	isoStore, isoClient, isoInj := notFoundStoreOn(t, setupCtx, isoName)

	t.Run("DeleteDecide_wildcard", func(t *testing.T) {
		ctx := testDeadline(t)
		defer isoInj.set(nil)
		ws := storetest.UniqueID("ws")
		if _, err := isoDB.Apply(ctx, []*spanner.Mutation{storetest.Decide(ws, "gcp", "us-central1", false)}); err != nil {
			t.Fatal(err)
		}
		isoInj.set(failWildcardDecideRead())
		got, err := isoStore.DeleteDecide(ctx, ws, "gcp", "us-central1", false)
		assertNonRowNotFound(t, err, isoInj)
		if got != (DecideDeleted{}) {
			t.Fatalf("non-row NotFound: got %+v, want zero DecideDeleted", got)
		}
		isoInj.set(nil)
		got, err = isoStore.DeleteDecide(ctx, ws, "gcp", "us-central1", false)
		if err != nil || !got.Found || !got.Deleted || got.Refused {
			t.Fatalf("absent wildcard row: got %+v %v, want Found=true Deleted=true", got, err)
		}
	})

	t.Run("Release_paused", func(t *testing.T) {
		ctx := testDeadline(t)
		defer isoInj.set(nil)
		ws := storetest.UniqueID("ws")
		got, err := isoStore.Release(ctx, ws)
		if err != nil || got.Paused || got.Released {
			t.Fatalf("absent pause row: got %+v %v, want Paused=false Released=false", got, err)
		}
		isoInj.set(failTableRead("tr_fastpath_workspace_hold"))
		got, err = isoStore.Release(ctx, ws)
		assertNonRowNotFound(t, err, isoInj)
		if got.Paused || got.Released {
			t.Fatalf("non-row NotFound: got %+v, want Paused=false Released=false", got)
		}
	})

	t.Run("present", func(t *testing.T) {
		ctx := testDeadline(t)
		defer isoInj.set(nil)
		ro := isoClient.Single()
		ok, err := present(ctx, ro, storetest.UniqueID("ws"), "test")
		ro.Close()
		if err != nil || ok {
			t.Fatalf("absent hold row: got ok=%v err=%v, want false nil", ok, err)
		}
		isoInj.set(failTableRead("tr_fastpath_workspace_hold"))
		ro = isoClient.Single()
		ok, err = present(ctx, ro, storetest.UniqueID("ws"), "test")
		ro.Close()
		assertNonRowNotFound(t, err, isoInj)
		if ok {
			t.Fatalf("non-row NotFound: got ok=true")
		}
	})

	t.Run("storetest_RunEnabler", func(t *testing.T) {
		ctx := testDeadline(t)
		defer isoInj.set(nil)
		if _, err := isoDB.Apply(ctx, []*spanner.Mutation{holdRow(ArmedRow, holdArmed, "")}); err != nil {
			t.Fatal(err)
		}
		w1 := storetest.UniqueID("ws")
		run, err := storetest.RunEnabler(ctx, isoClient, w1)
		if err != nil || !slices.Equal(run.Enabled, []string{w1}) {
			t.Fatalf("absent switch row: got %+v %v, want enabled [%s]", run, err, w1)
		}
		w2 := storetest.UniqueID("ws")
		isoInj.set(failTableRead("tr_fastpath_workspace"))
		run, err = storetest.RunEnabler(ctx, isoClient, w2)
		assertNonRowNotFound(t, err, isoInj)
		if len(run.Enabled) != 0 {
			t.Fatalf("non-row NotFound: got enabled %v, want empty", run.Enabled)
		}
		if _, err := isoDB.Single().ReadRow(ctx, "tr_fastpath_workspace", spanner.Key{w2}, []string{"enabled"}); !errors.Is(err, spanner.ErrRowNotFound) {
			t.Fatalf("switch row after failed RunEnabler: got %v, want ErrRowNotFound", err)
		}
	})
}
