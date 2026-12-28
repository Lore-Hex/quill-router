package storetest

import (
	"context"
	"encoding/base64"
	"fmt"
	"net"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/test/bufconn"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/emptypb"
	"google.golang.org/protobuf/types/known/structpb"
	"google.golang.org/protobuf/types/known/timestamppb"
)

const (
	// fakeMaxMsgBytes lets tests drive 4 MiB, 10 MiB, and 64 MiB base64-encoded
	// commit payloads past gRPC's 4 MiB default server receive limit.
	fakeMaxMsgBytes = 128 << 20
	fakeBufSize     = 1 << 20
	fakeDatabase    = "projects/fastpath-test/instances/fake/databases/db"
)

// FakeHandlers overrides individual RPCs on a FakeSpanner server. Any nil
// field uses the default handler, which records the request and returns an
// empty success response (with a non-nil CommitTimestamp on Commit).
type FakeHandlers struct {
	BeginTransaction    func(context.Context, *sppb.BeginTransactionRequest) (*sppb.Transaction, error)
	StreamingRead       func(*sppb.ReadRequest, sppb.Spanner_StreamingReadServer) error
	ExecuteStreamingSql func(*sppb.ExecuteSqlRequest, sppb.Spanner_ExecuteStreamingSqlServer) error
	ExecuteSql          func(context.Context, *sppb.ExecuteSqlRequest) (*sppb.ResultSet, error)
	Commit              func(context.Context, *sppb.CommitRequest) (*sppb.CommitResponse, error)
	Rollback            func(context.Context, *sppb.RollbackRequest) error
}

// FakeSpanner is an in-process bufconn sppb.SpannerServer shared by store and
// auditor tests without importing either package.
type FakeSpanner struct {
	sppb.UnimplementedSpannerServer

	nextSession atomic.Int64
	nextTx      atomic.Int64

	mu             sync.Mutex
	handlers       FakeHandlers
	commitTS       time.Time
	commitStats    *sppb.CommitResponse_CommitStats
	reads          []*sppb.ReadRequest
	streamingSQLs  []*sppb.ExecuteSqlRequest
	sqls           []*sppb.ExecuteSqlRequest
	commits        []*sppb.CommitRequest
	rollbacks      []*sppb.RollbackRequest
	beginCount     int
	createSessions int
}

// StartFakeSpanner starts an in-process FakeSpanner over bufconn and returns a
// real spanner.Client wired to it. It clears SPANNER_EMULATOR_HOST via
// t.Setenv so tests run offline without an emulator, and closes the client,
// server, and listener in t.Cleanup.
func StartFakeSpanner(t testing.TB, extra ...option.ClientOption) (*FakeSpanner, *spanner.Client) {
	t.Helper()
	t.Setenv("SPANNER_EMULATOR_HOST", "")
	lis := bufconn.Listen(fakeBufSize)
	srv := grpc.NewServer(
		grpc.MaxRecvMsgSize(fakeMaxMsgBytes),
		grpc.MaxSendMsgSize(fakeMaxMsgBytes),
	)
	fake := &FakeSpanner{}
	sppb.RegisterSpannerServer(srv, fake)
	go func() {
		_ = srv.Serve(lis)
	}()

	opts := []option.ClientOption{
		option.WithEndpoint("passthrough:///bufnet"),
		option.WithoutAuthentication(),
		option.WithGRPCDialOption(grpc.WithTransportCredentials(insecure.NewCredentials())),
		option.WithGRPCDialOption(grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) {
			return lis.DialContext(ctx)
		})),
		option.WithGRPCDialOption(grpc.WithDefaultCallOptions(
			grpc.MaxCallRecvMsgSize(fakeMaxMsgBytes),
			grpc.MaxCallSendMsgSize(fakeMaxMsgBytes),
		)),
	}
	opts = append(opts, extra...)
	client, err := spanner.NewClientWithConfig(context.Background(), fakeDatabase, spanner.ClientConfig{
		DisableNativeMetrics: true,
		NumChannels:          1,
	}, opts...)
	if err != nil {
		srv.Stop()
		_ = lis.Close()
		t.Fatalf("open fake spanner client: %v", err)
	}
	t.Cleanup(func() {
		client.Close()
		srv.Stop()
		_ = lis.Close()
	})
	return fake, client
}

// SetHandlers replaces the RPC handlers under f's mutex.
func (f *FakeSpanner) SetHandlers(h FakeHandlers) {
	f.mu.Lock()
	f.handlers = h
	f.mu.Unlock()
}

// Configure updates the RPC handlers in place under f's mutex.
func (f *FakeSpanner) Configure(fn func(*FakeHandlers)) {
	f.mu.Lock()
	fn(&f.handlers)
	f.mu.Unlock()
}

// SetCommitResponse sets the timestamp (zero means time.Now().UTC()) and
// optional CommitStats returned by the default Commit handler.
func (f *FakeSpanner) SetCommitResponse(ts time.Time, stats *sppb.CommitResponse_CommitStats) {
	f.mu.Lock()
	f.commitTS = ts
	if stats != nil {
		f.commitStats = proto.Clone(stats).(*sppb.CommitResponse_CommitStats)
	} else {
		f.commitStats = nil
	}
	f.mu.Unlock()
}

// Reset clears all recorded non-session requests and counts.
func (f *FakeSpanner) Reset() {
	f.mu.Lock()
	f.reads = nil
	f.streamingSQLs = nil
	f.sqls = nil
	f.commits = nil
	f.rollbacks = nil
	f.beginCount = 0
	f.mu.Unlock()
}

// NextTxID returns a fresh non-empty transaction ID.
func (f *FakeSpanner) NextTxID() []byte {
	return []byte(fmt.Sprintf("tx-%d", f.nextTx.Add(1)))
}

// Reads returns a shallow copy of recorded StreamingRead requests.
func (f *FakeSpanner) Reads() []*sppb.ReadRequest {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]*sppb.ReadRequest(nil), f.reads...)
}

// StreamingSQLs returns a shallow copy of recorded ExecuteStreamingSql requests.
func (f *FakeSpanner) StreamingSQLs() []*sppb.ExecuteSqlRequest {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]*sppb.ExecuteSqlRequest(nil), f.streamingSQLs...)
}

// SQLs returns a shallow copy of recorded ExecuteSql requests.
func (f *FakeSpanner) SQLs() []*sppb.ExecuteSqlRequest {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]*sppb.ExecuteSqlRequest(nil), f.sqls...)
}

// Commits returns a shallow copy of recorded Commit requests.
func (f *FakeSpanner) Commits() []*sppb.CommitRequest {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]*sppb.CommitRequest(nil), f.commits...)
}

// Rollbacks returns a shallow copy of recorded Rollback requests.
func (f *FakeSpanner) Rollbacks() []*sppb.RollbackRequest {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]*sppb.RollbackRequest(nil), f.rollbacks...)
}

// BeginCount returns the number of recorded BeginTransaction RPCs.
func (f *FakeSpanner) BeginCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.beginCount
}

// CreateSessionCount returns the number of recorded CreateSession RPCs.
func (f *FakeSpanner) CreateSessionCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.createSessions
}

// RPCCount returns the total recorded non-session RPCs since start or Reset.
func (f *FakeSpanner) RPCCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.beginCount + len(f.reads) + len(f.streamingSQLs) + len(f.sqls) + len(f.commits) + len(f.rollbacks)
}

func (f *FakeSpanner) commitTime() time.Time {
	f.mu.Lock()
	ts := f.commitTS
	f.mu.Unlock()
	if ts.IsZero() {
		return time.Now().UTC()
	}
	return ts.UTC()
}

func (f *FakeSpanner) newSession(database string, multiplexed bool) *sppb.Session {
	if database == "" {
		database = fakeDatabase
	}
	return &sppb.Session{
		Name:        fmt.Sprintf("%s/sessions/s-%d", database, f.nextSession.Add(1)),
		Multiplexed: multiplexed,
		CreateTime:  timestamppb.New(time.Now().UTC()),
	}
}

// CreateSession handles regular and multiplexed session creation.
func (f *FakeSpanner) CreateSession(_ context.Context, req *sppb.CreateSessionRequest) (*sppb.Session, error) {
	f.mu.Lock()
	f.createSessions++
	f.mu.Unlock()
	return f.newSession(req.GetDatabase(), req.GetSession().GetMultiplexed()), nil
}

// BatchCreateSessions creates the requested count of sessions.
func (f *FakeSpanner) BatchCreateSessions(_ context.Context, req *sppb.BatchCreateSessionsRequest) (*sppb.BatchCreateSessionsResponse, error) {
	n := max(int(req.GetSessionCount()), 1)
	sessions := make([]*sppb.Session, n)
	multiplexed := req.GetSessionTemplate().GetMultiplexed()
	for i := range sessions {
		sessions[i] = f.newSession(req.GetDatabase(), multiplexed)
	}
	return &sppb.BatchCreateSessionsResponse{Session: sessions}, nil
}

// GetSession echoes the named session.
func (f *FakeSpanner) GetSession(_ context.Context, req *sppb.GetSessionRequest) (*sppb.Session, error) {
	return &sppb.Session{Name: req.GetName()}, nil
}

// DeleteSession succeeds without error.
func (f *FakeSpanner) DeleteSession(_ context.Context, _ *sppb.DeleteSessionRequest) (*emptypb.Empty, error) {
	return &emptypb.Empty{}, nil
}

// BeginTransaction records the RPC and delegates to FakeHandlers.BeginTransaction if set.
func (f *FakeSpanner) BeginTransaction(ctx context.Context, req *sppb.BeginTransactionRequest) (*sppb.Transaction, error) {
	f.mu.Lock()
	f.beginCount++
	fn := f.handlers.BeginTransaction
	f.mu.Unlock()
	if fn != nil {
		return fn(ctx, req)
	}
	tx := &sppb.Transaction{Id: f.NextTxID()}
	if ro := req.GetOptions().GetReadOnly(); ro != nil && ro.GetReturnReadTimestamp() {
		tx.ReadTimestamp = timestamppb.New(f.commitTime())
	}
	return tx, nil
}

// StreamingRead records the RPC and delegates to FakeHandlers.StreamingRead if set.
func (f *FakeSpanner) StreamingRead(req *sppb.ReadRequest, stream sppb.Spanner_StreamingReadServer) error {
	f.mu.Lock()
	f.reads = append(f.reads, req)
	fn := f.handlers.StreamingRead
	f.mu.Unlock()
	if fn != nil {
		return fn(req, stream)
	}
	return SendRows(stream, f.BeginMetadata(req.GetTransaction(), nil), nil, nil)
}

// ExecuteStreamingSql records the RPC and delegates to FakeHandlers.ExecuteStreamingSql if set.
func (f *FakeSpanner) ExecuteStreamingSql(req *sppb.ExecuteSqlRequest, stream sppb.Spanner_ExecuteStreamingSqlServer) error {
	f.mu.Lock()
	f.streamingSQLs = append(f.streamingSQLs, req)
	fn := f.handlers.ExecuteStreamingSql
	f.mu.Unlock()
	if fn != nil {
		return fn(req, stream)
	}
	return SendRows(stream, f.BeginMetadata(req.GetTransaction(), nil), nil, nil)
}

// ExecuteSql records the RPC and delegates to FakeHandlers.ExecuteSql if set.
func (f *FakeSpanner) ExecuteSql(ctx context.Context, req *sppb.ExecuteSqlRequest) (*sppb.ResultSet, error) {
	f.mu.Lock()
	f.sqls = append(f.sqls, req)
	fn := f.handlers.ExecuteSql
	f.mu.Unlock()
	if fn != nil {
		return fn(ctx, req)
	}
	return DMLResult(1, f.BeginMetadata(req.GetTransaction(), nil)), nil
}

// Commit records the RPC and delegates to FakeHandlers.Commit if set. The
// default handler always returns a non-nil CommitTimestamp.
func (f *FakeSpanner) Commit(ctx context.Context, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
	f.mu.Lock()
	f.commits = append(f.commits, req)
	fn := f.handlers.Commit
	ts := f.commitTS
	var stats *sppb.CommitResponse_CommitStats
	if f.commitStats != nil {
		stats = proto.Clone(f.commitStats).(*sppb.CommitResponse_CommitStats)
	}
	f.mu.Unlock()
	if fn != nil {
		return fn(ctx, req)
	}
	if ts.IsZero() {
		ts = time.Now().UTC()
	}
	return &sppb.CommitResponse{
		CommitTimestamp: timestamppb.New(ts.UTC()),
		CommitStats:     stats,
	}, nil
}

// Rollback records the RPC and delegates to FakeHandlers.Rollback if set.
func (f *FakeSpanner) Rollback(ctx context.Context, req *sppb.RollbackRequest) (*emptypb.Empty, error) {
	f.mu.Lock()
	f.rollbacks = append(f.rollbacks, req)
	fn := f.handlers.Rollback
	f.mu.Unlock()
	if fn != nil {
		if err := fn(ctx, req); err != nil {
			return nil, err
		}
	}
	return &emptypb.Empty{}, nil
}

// BeginMetadata builds ResultSetMetadata for fields and attaches transaction
// metadata whenever sel begins a transaction inline or requests a single-use
// read timestamp.
func (f *FakeSpanner) BeginMetadata(sel *sppb.TransactionSelector, fields []*sppb.StructType_Field) *sppb.ResultSetMetadata {
	meta := &sppb.ResultSetMetadata{
		RowType: &sppb.StructType{Fields: fields},
	}
	if sel == nil {
		return meta
	}
	if begin := sel.GetBegin(); begin != nil {
		tx := &sppb.Transaction{Id: f.NextTxID()}
		if ro := begin.GetReadOnly(); ro != nil && ro.GetReturnReadTimestamp() {
			tx.ReadTimestamp = timestamppb.New(f.commitTime())
		}
		meta.Transaction = tx
	} else if su := sel.GetSingleUse(); su != nil {
		if ro := su.GetReadOnly(); ro != nil && ro.GetReturnReadTimestamp() {
			meta.Transaction = &sppb.Transaction{ReadTimestamp: timestamppb.New(f.commitTime())}
		}
	}
	return meta
}

// Field builds a scalar column descriptor.
func Field(name string, code sppb.TypeCode) *sppb.StructType_Field {
	return &sppb.StructType_Field{Name: name, Type: &sppb.Type{Code: code}}
}

// ArrayField builds an array column descriptor.
func ArrayField(name string, elem sppb.TypeCode) *sppb.StructType_Field {
	return &sppb.StructType_Field{
		Name: name,
		Type: &sppb.Type{
			Code:             sppb.TypeCode_ARRAY,
			ArrayElementType: &sppb.Type{Code: elem},
		},
	}
}

// StrVal encodes a STRING value.
func StrVal(s string) *structpb.Value { return structpb.NewStringValue(s) }

// Int64Val encodes an INT64 value as a base-10 decimal string.
func Int64Val(n int64) *structpb.Value { return structpb.NewStringValue(strconv.FormatInt(n, 10)) }

// BoolVal encodes a BOOL value.
func BoolVal(b bool) *structpb.Value { return structpb.NewBoolValue(b) }

// NullVal encodes a SQL NULL value.
func NullVal() *structpb.Value { return structpb.NewNullValue() }

// TimeVal encodes a TIMESTAMP value in RFC3339Nano UTC.
func TimeVal(t time.Time) *structpb.Value {
	return structpb.NewStringValue(t.UTC().Format(time.RFC3339Nano))
}

// BytesVal encodes a BYTES value in standard base64.
func BytesVal(b []byte) *structpb.Value {
	return structpb.NewStringValue(base64.StdEncoding.EncodeToString(b))
}

// ListVal encodes an ARRAY value.
func ListVal(vals ...*structpb.Value) *structpb.Value {
	return structpb.NewListValue(&structpb.ListValue{Values: vals})
}

// SendRows writes rows in a single terminal PartialResultSet message.
func SendRows(stream interface {
	Send(*sppb.PartialResultSet) error
}, meta *sppb.ResultSetMetadata,
	rows [][]*structpb.Value, dmlRows *int64) error {
	var flat []*structpb.Value
	for _, r := range rows {
		flat = append(flat, r...)
	}
	msg := &sppb.PartialResultSet{
		Metadata: meta,
		Values:   flat,
		Last:     true,
	}
	if dmlRows != nil {
		msg.Stats = &sppb.ResultSetStats{
			RowCount: &sppb.ResultSetStats_RowCountExact{RowCountExact: *dmlRows},
		}
	}
	return stream.Send(msg)
}

// DMLResult builds a unary ExecuteSql DML response reporting rows affected.
func DMLResult(rows int64, meta *sppb.ResultSetMetadata) *sppb.ResultSet {
	return &sppb.ResultSet{
		Metadata: meta,
		Stats: &sppb.ResultSetStats{
			RowCount: &sppb.ResultSetStats_RowCountExact{RowCountExact: rows},
		},
	}
}
