package auditor

import (
	"bytes"
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/spanner"
	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/timestamppb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// The runtime's tests run on the Spanner emulator, as the store's own do
// (fastpath/README.md); without it they skip, and the member's tests run.
var (
	emulator *storetest.Emulator
	skipped  string
	shared   *spanner.Client
)

func TestMain(m *testing.M) {
	ctx := context.Background()
	var err error
	if emulator, skipped, err = storetest.Start(ctx); err != nil {
		fmt.Fprintln(os.Stderr, "auditor tests:", err)
		os.Exit(1)
	}
	if emulator != nil {
		if shared, err = emulator.Database(ctx, "spike", nil); err != nil {
			fmt.Fprintln(os.Stderr, "auditor tests:", err)
			_ = emulator.Close(ctx)
			os.Exit(1)
		}
	}
	code := m.Run()
	if emulator != nil {
		shared.Close()
		if err := emulator.Close(ctx); err != nil {
			fmt.Fprintln(os.Stderr, "auditor tests: deleting the emulator's instance:", err)
			code = 1
		}
	}
	os.Exit(code)
}

var grantee = store.Owner{Node: "owner-1", Epoch: 3}

// flaky is the store, with failures the tests ask for: a call that fails
// before it reaches Spanner, or a commit that lands and then answers an
// error.
type flaky struct {
	*store.Store
	mu                             sync.Mutex
	failFind, failLoad, failCommit int
	lostCommits, lostStops         int
	lostCloses                     int
	commitErr                      error
	// gone makes ReadLease find no lease.
	gone      bool
	failStage int
	commits   [][]store.CommitRequest
	// staging, when set, is told of each StageRecords, which then waits for
	// staged to close, whatever its context.
	staging, staged chan struct{}
	onLoad          func(error)
}

func (f *flaky) take(n *int) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	if *n > 0 {
		*n--
		return true
	}
	return false
}

var errInjected = errors.New("a failure the test injected")

func (f *flaky) FindLease(ctx context.Context, id string) (store.LeaseRef, error) {
	if f.take(&f.failFind) {
		return store.LeaseRef{}, errInjected
	}
	return f.Store.FindLease(ctx, id)
}

func (f *flaky) ReadLease(ctx context.Context, ref store.LeaseRef) (store.Lease, time.Time, error) {
	f.mu.Lock()
	gone := f.gone
	f.mu.Unlock()
	if gone {
		return store.Lease{}, time.Time{}, store.ErrNoLease
	}
	return f.Store.ReadLease(ctx, ref)
}

func (f *flaky) StageRecords(ctx context.Context, rs []store.StagedRecord) ([]error, error) {
	if f.staging != nil {
		select {
		case f.staging <- struct{}{}:
		default:
		}
		<-f.staged
	}
	if f.take(&f.failStage) {
		return nil, errInjected
	}
	return f.Store.StageRecords(ctx, rs)
}

func (f *flaky) Load(ctx context.Context, ref store.LeaseRef) (store.Loaded, error) {
	if f.take(&f.failLoad) {
		return store.Loaded{}, errInjected
	}
	got, err := f.Store.Load(ctx, ref)
	if f.onLoad != nil {
		f.onLoad(err)
	}
	return got, err
}

func (f *flaky) StopForGap(ctx context.Context, ref store.LeaseRef, version, seq int64) (bool, time.Time, error) {
	ok, at, err := f.Store.StopForGap(ctx, ref, version, seq)
	if err == nil && f.take(&f.lostStops) {
		return false, time.Time{}, errInjected
	}
	return ok, at, err
}

func (f *flaky) nextCommitErr() error {
	f.mu.Lock()
	err := f.commitErr
	f.mu.Unlock()
	if err != nil {
		return err
	}
	return errInjected
}

func (f *flaky) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	f.mu.Lock()
	f.commits = append(f.commits, slices.Clone(reqs))
	f.mu.Unlock()
	if f.take(&f.failCommit) {
		return nil, time.Time{}, f.nextCommitErr()
	}
	got, at, err := f.Store.Commit(ctx, reqs)
	if err == nil && f.take(&f.lostCommits) {
		return nil, time.Time{}, f.nextCommitErr()
	}
	return got, at, err
}

func (f *flaky) CloseLease(ctx context.Context, ref store.LeaseRef, version int64, drainRead, now time.Time) (store.CloseResult, error) {
	got, err := f.Store.CloseLease(ctx, ref, version, drainRead, now)
	if err == nil && f.take(&f.lostCloses) {
		return store.CloseResult{}, errInjected
	}
	return got, err
}

func (f *flaky) commitCalls() [][]store.CommitRequest {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.commits)
}

// fakeDelivery is a record the test delivers; acks counts its
// acknowledgements.
type fakeDelivery struct {
	lease string
	data  []byte
	at    time.Time
	mu    sync.Mutex
	acks  int
	left  int
	onAck func()
}

func (d *fakeDelivery) Leave() {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.left++
}

func (d *fakeDelivery) Lease() string        { return d.lease }
func (d *fakeDelivery) Data() []byte         { return d.data }
func (d *fakeDelivery) Published() time.Time { return d.at }
func (d *fakeDelivery) Ack() {
	d.mu.Lock()
	d.acks++
	cb := d.onAck
	d.mu.Unlock()
	if cb != nil {
		cb()
	}
}

func (d *fakeDelivery) acked() int {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.acks
}

// runtimeFixture is a runtime on the emulator's store, and a lease of 1,000
// it granted.
type runtimeFixture struct {
	t       *testing.T
	db      *spanner.Client
	s       *store.Store
	store   *flaky
	records *fakeRecords
	ref     store.LeaseRef
	alerts  []string
	mu      sync.Mutex
}

// fakeRecords is the record topic, which keeps what is published to it;
// failing fails that many publishes.
type fakeRecords struct {
	mu      sync.Mutex
	failing int
	got     []string // authorization/kind
	data    [][]byte
}

type answered struct {
	id  string
	err error
}

func (a answered) Wait(context.Context) (string, error) { return a.id, a.err }

func (r *fakeRecords) Publish(authorization, kind string, data []byte) Waiter {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.failing > 0 {
		r.failing--
		return answered{err: errInjected}
	}
	r.got = append(r.got, authorization+"/"+kind)
	r.data = append(r.data, slices.Clone(data))
	return answered{id: fmt.Sprintf("m%d", len(r.got))}
}

func (r *fakeRecords) published() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return slices.Clone(r.got)
}

func newRuntimeFixture(t *testing.T) *runtimeFixture {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	return newRuntimeFixtureOn(t, shared)
}

// newRuntimeFixtureOn is the fixture on a database of its own, for a test
// that reads every lease's rows, as a sweep does.
func newRuntimeFixtureOn(t *testing.T, db *spanner.Client) *runtimeFixture {
	t.Helper()
	s, err := store.New(db, store.Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000,
		RequiredTier: 3})
	if err != nil {
		t.Fatal(err)
	}
	f := &runtimeFixture{t: t, db: db, s: s, store: &flaky{Store: s}, records: &fakeRecords{}}
	f.ref = f.grant()
	return f
}

func (f *runtimeFixture) grant() store.LeaseRef {
	f.t.Helper()
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	if _, err := f.db.Apply(ctx, []*spanner.Mutation{storetest.Enabled(ws), storetest.Member(grantee.Node, grantee.Epoch),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(100_000), "trust_tier": int64(3)})}); err != nil {
		f.t.Fatal(err)
	}
	id := store.NewLeaseID()
	got, err := f.s.Grant(ctx, store.GrantRequest{Workspace: ws, LeaseID: id, Region: "us-central1", Owner: grantee,
		Amount: 1000, KeyStatusVersion: 7})
	if err != nil || got.Refused != "" {
		f.t.Fatalf("the grant: %+v %v", got, err)
	}
	return store.LeaseRef{Workspace: ws, LeaseID: id}
}

func (f *runtimeFixture) runtime(changes ...func(*Config)) *Runtime {
	f.t.Helper()
	cfg := Config{Store: f.store, Region: "us-central1", Skew: 2 * time.Second, CommitEvery: time.Hour, MaxBatch: 10, Retry: time.Millisecond,
		ForgetAfter: time.Hour, Grace: time.Minute, MaxLife: 5 * time.Minute, Records: f.records, Wait: time.Second,
		Alert: func(lease, what string) {
			f.mu.Lock()
			defer f.mu.Unlock()
			f.alerts = append(f.alerts, what)
		}}
	for _, change := range changes {
		change(&cfg)
	}
	rt, err := New(cfg)
	if err != nil {
		f.t.Fatal(err)
	}
	return rt
}

func (f *runtimeFixture) alerted() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.alerts)
}

// on is a record of the fixture's lease, delivered.
func on(t *testing.T, ref store.LeaseRef, r record.Record) *fakeDelivery {
	t.Helper()
	r.Lease = ref.LeaseID
	data, err := record.Encode(r)
	if err != nil {
		t.Fatalf("the test's record %+v: %v", r, err)
	}
	return &fakeDelivery{lease: ref.LeaseID, data: data, at: start}
}

// round is one round of commits, and the reads again it leads to.
func round(rt *Runtime) {
	rt.commitAll(context.Background())
	rt.workers.Wait()
}

func handleAll(rt *Runtime, ds ...*fakeDelivery) {
	for _, d := range ds {
		rt.handle(context.Background(), d)
	}
}

func acks(ds ...*fakeDelivery) []int {
	out := make([]int, len(ds))
	for i, d := range ds {
		out[i] = d.acked()
	}
	return out
}

func (f *runtimeFixture) loaded() store.Loaded {
	f.t.Helper()
	l, err := f.s.Load(context.Background(), f.ref)
	if err != nil {
		f.t.Fatal(err)
	}
	return l
}

// TestTheRuntimeAcknowledgesWhatACommitMadeDurable: records are applied as
// they come and acknowledged once the commit that books them lands; a
// redelivery is acknowledged with no commit.
func TestTheRuntimeAcknowledgesWhatACommitMadeDurable(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	ds := []*fakeDelivery{on(t, f.ref, hb(1, "a", 1, 10)), on(t, f.ref, settle(2, "a", 40, 0)),
		on(t, f.ref, ckpt(3, record.CheckpointOf{Consumed: 40, KeyStatus: 7}))}
	handleAll(rt, ds...)
	if got := acks(ds...); !slices.Equal(got, []int{0, 0, 0}) {
		t.Fatalf("acknowledged before the commit: %v", got)
	}
	round(rt)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1, 1}) {
		t.Fatalf("acknowledged after the commit: %v", got)
	}
	l := f.loaded()
	if l.Lease.AppliedSeq != 3 || l.Lease.AuditOsum != 40 || l.Lease.Consumed != 40 || l.Lease.CommitVersion != 1 ||
		len(l.Holds) != 0 {
		t.Fatalf("the lease after the commit: %+v", l)
	}
	again := on(t, f.ref, settle(2, "a", 40, 0))
	handleAll(rt, again)
	round(rt)
	if again.acked() != 1 || len(f.store.commitCalls()) != 1 {
		t.Fatalf("a redelivery: acknowledged %d, %d commits", again.acked(), len(f.store.commitCalls()))
	}
}

// TestARefusedCommitAppliesTheRecordsAgain: a member whose commit another
// member's refused reads the lease again and applies its records again;
// what the other committed it skips, and nothing is booked twice.
func TestARefusedCommitAppliesTheRecordsAgain(t *testing.T) {
	f := newRuntimeFixture(t)
	a, b := f.runtime(), f.runtime()
	r1, r2, r3 := settle(1, "a", 40, 0), settle(2, "b", 7, 0), settle(3, "c", 5, 0)
	b1 := on(t, f.ref, r1)
	handleAll(b, b1) // b reads the lease at version 0
	handleAll(a, on(t, f.ref, r1), on(t, f.ref, r2))
	round(a)
	b2, b3 := on(t, f.ref, r2), on(t, f.ref, r3)
	handleAll(b, b2, b3)
	round(b) // refused: read again, 1 and 2 skipped, 3 applied
	if got := acks(b1, b2, b3); !slices.Equal(got, []int{0, 0, 0}) {
		t.Fatalf("acknowledged after a refused commit: %v", got)
	}
	round(b)
	if got := acks(b1, b2, b3); !slices.Equal(got, []int{1, 1, 1}) {
		t.Fatalf("acknowledged after the commit: %v", got)
	}
	if l := f.loaded(); l.Lease.AppliedSeq != 3 || l.Lease.Consumed != 52 || l.Lease.CommitVersion != 2 {
		t.Fatalf("the lease: %+v", l.Lease)
	}
}

// TestACommitWhoseAnswerIsLost: the runtime reads the lease again; the
// commit had landed, so its records are skipped, and acknowledged at the
// next round with nothing booked twice.
func TestACommitWhoseAnswerIsLost(t *testing.T) {
	f := newRuntimeFixture(t)
	f.store.lostCommits = 1
	rt := f.runtime()
	ds := []*fakeDelivery{on(t, f.ref, settle(1, "a", 40, 0)), on(t, f.ref, settle(2, "b", 7, 0))}
	handleAll(rt, ds...)
	round(rt)
	if got := acks(ds...); !slices.Equal(got, []int{0, 0}) {
		t.Fatalf("acknowledged when the commit's answer was lost: %v", got)
	}
	round(rt)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1}) || len(f.store.commitCalls()) != 1 {
		t.Fatalf("acknowledged %v after %d commits", got, len(f.store.commitCalls()))
	}
	if l := f.loaded(); l.Lease.AppliedSeq != 2 || l.Lease.Consumed != 47 {
		t.Fatalf("the lease: %+v", l.Lease)
	}
}

// TestAGapStopsTheLease: what came before the gap is committed, then the
// lease is stopped at the gap's record; every record of it is acknowledged,
// those to come too, and a person is told.
func TestAGapStopsTheLease(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	ds := []*fakeDelivery{on(t, f.ref, settle(1, "a", 40, 0)), on(t, f.ref, settle(3, "c", 5, 0))}
	handleAll(rt, ds...)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1}) {
		t.Fatalf("acknowledged at the gap: %v", got)
	}
	l := f.loaded()
	if l.Lease.AppliedSeq != 1 || l.Lease.Consumed != 40 || l.Lease.GapSeq != (spanner.NullInt64{Int64: 3, Valid: true}) {
		t.Fatalf("the lease stopped at the gap: %+v", l.Lease)
	}
	later := on(t, f.ref, settle(4, "d", 1, 0))
	handleAll(rt, later)
	if later.acked() != 1 || !slices.Contains(f.alerted(), "a gap in the lease's records stopped it") {
		t.Fatalf("a record after the gap: acknowledged %d, alerts %v", later.acked(), f.alerted())
	}
}

// TestTheRuntimesFenceTickStoresS: a member that loaded the lease open reads the
// fence when the tick comes, and its commit stores S.
func TestTheRuntimesFenceTickStoresS(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(1, "a", 40, 0)))
	ctx := context.Background()
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil || !row.FenceTime.Valid {
		t.Fatalf("the drained lease: %+v %v", row, err)
	}
	d := on(t, f.ref, tick(1, row.FenceTime.Time.Add(2*time.Second)))
	handleAll(rt, d)
	rt.commitAll(ctx)
	if l := f.loaded(); l.Lease.BoundarySeq != (spanner.NullInt64{Int64: 1, Valid: true}) || d.acked() != 1 {
		t.Fatalf("S after the fence tick: %+v, acknowledged %d", l.Lease, d.acked())
	}
}

// TestAManifestReadsTheWinnersFirst: a member that loaded an open lease
// reads its winners before a manifest lists the holds, and does not put
// back a hold another member's commit decided.
func TestAManifestReadsTheWinnersFirst(t *testing.T) {
	f := newRuntimeFixture(t)
	a := f.runtime()
	handleAll(a, on(t, f.ref, settle(1, "a", 40, 0)))
	round(a)
	held := []record.HeldHold{{Auth: "a", Estimate: 100, Deadline: deadline, Boot: boot},
		{Auth: "b", Estimate: 50, Deadline: deadline, Boot: boot}}
	b := f.runtime()
	handleAll(b, on(t, f.ref, chunkRec(2, held...)), on(t, f.ref, manifestRec(3, digestOf(t, held...), 2)))
	round(b)
	l := f.loaded()
	if len(l.Holds) != 1 || l.Holds[0].AuthorizationID != "b" || !l.Holds[0].Listed ||
		l.Lease.HoldsListedSeq != (spanner.NullInt64{Int64: 3, Valid: true}) || len(l.Chunks) != 0 {
		t.Fatalf("the listing: %+v", l)
	}
}

// TestRecordsOfNoLease are acknowledged as they come, and a person told.
func TestRecordsOfNoLease(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	none := store.LeaseRef{Workspace: "ws", LeaseID: store.NewLeaseID()}
	ds := []*fakeDelivery{on(t, none, settle(1, "a", 40, 0)), on(t, none, settle(2, "b", 7, 0))}
	handleAll(rt, ds...)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1}) ||
		!slices.Contains(f.alerted(), "a record of a lease the store does not have") {
		t.Fatalf("records of no lease: acknowledged %v, alerts %v", got, f.alerted())
	}
}

// TestARecordNoMemberCanRead is never applied: a person is told, it is
// acknowledged with the commit after it, and an owner record after it is
// a gap.
func TestARecordNoMemberCanRead(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	bad := &fakeDelivery{lease: f.ref.LeaseID, data: []byte(`{"v":1,`), at: start}
	ds := []*fakeDelivery{on(t, f.ref, settle(1, "a", 40, 0)), bad}
	handleAll(rt, ds...)
	round(rt)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1}) ||
		!slices.Contains(f.alerted(), "a record the auditor cannot read") {
		t.Fatalf("a record no member can read: acknowledged %v, alerts %v", got, f.alerted())
	}
	handleAll(rt, on(t, f.ref, settle(3, "c", 5, 0)))
	if l := f.loaded(); l.Lease.GapSeq != (spanner.NullInt64{Int64: 3, Valid: true}) {
		t.Fatalf("the record after it: %+v", l.Lease)
	}
}

// TestFailedReadsAreTriedAgain: the runtime waits and reads again until the
// store answers.
func TestFailedReadsAreTriedAgain(t *testing.T) {
	f := newRuntimeFixture(t)
	f.store.failFind, f.store.failLoad = 2, 2
	rt := f.runtime()
	d := on(t, f.ref, settle(1, "a", 40, 0))
	handleAll(rt, d)
	round(rt)
	if l := f.loaded(); l.Lease.AppliedSeq != 1 || d.acked() != 1 {
		t.Fatalf("after failed reads: %+v, acknowledged %d", l.Lease, d.acked())
	}
}

// TestCommitsAreBatched: one commit carries at most MaxBatch leases.
func TestCommitsAreBatched(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime(func(c *Config) { c.MaxBatch = 2 })
	refs := []store.LeaseRef{f.ref, f.grant(), f.grant()}
	for _, ref := range refs {
		handleAll(rt, on(t, ref, settle(1, "a", 40, 0)))
	}
	round(rt)
	calls := f.store.commitCalls()
	if len(calls) != 2 || len(calls[0]) != 2 || len(calls[1]) != 1 {
		t.Fatalf("the commits: %d, of %v", len(calls), calls)
	}
}

// TestABusyLeaseWaitsForTheNextRound: a lease whose handler holds it is
// left to the next round, which commits it.
func TestABusyLeaseWaitsForTheNextRound(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	d := on(t, f.ref, settle(1, "a", 40, 0))
	handleAll(rt, d)
	h := rt.held(f.ref.LeaseID)
	h.mu.Lock()
	round(rt)
	h.mu.Unlock()
	if len(f.store.commitCalls()) != 0 || d.acked() != 0 {
		t.Fatal("a busy lease was committed")
	}
	round(rt)
	if d.acked() != 1 {
		t.Fatal("the next round did not commit it")
	}
}

// fakeSource delivers its records in order, then waits for ctx.
type fakeSource struct{ ds []*fakeDelivery }

func (s fakeSource) Receive(ctx context.Context, handle func(context.Context, Delivery)) error {
	for _, d := range s.ds {
		handle(ctx, d)
	}
	<-ctx.Done()
	return nil
}

// TestRunCommitsOnItsOwn: Run commits every CommitEvery, and returns once
// ctx ends.
func TestRunCommitsOnItsOwn(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		rt, _, refs := offline(t, 1, func(c *Config) { c.CommitEvery = 5 * time.Millisecond })
		ds := []*fakeDelivery{on(t, refs[0], settle(1, "a", 40, 0)), on(t, refs[0], settle(2, "b", 7, 0))}
		later := on(t, refs[0], settle(3, "c", 7, 0))
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		go func() { done <- rt.Run(ctx, fakeSource{ds}) }()
		acked := func(at string, want ...int) {
			t.Helper()
			synctest.Wait()
			if got := acks(append(ds, later)...); !slices.Equal(got, want) {
				t.Fatalf("acknowledged %s: %v, want %v", at, got, want)
			}
		}
		time.Sleep(5*time.Millisecond - 1)
		acked("before the first round", 0, 0, 0)
		time.Sleep(1)
		acked("at the first round", 1, 1, 0)
		handleAll(rt, later)
		time.Sleep(5*time.Millisecond - 1)
		acked("before the second round", 1, 1, 0)
		time.Sleep(1)
		acked("at the second round", 1, 1, 1)
		cancel()
		if err := atOnce(t, "Run, its context ended", done); err != nil {
			t.Fatal(err)
		}
	})
}

// TestACommitsFaultsAreTold: a person is told of an audit fault, and of a
// charge past the allocation, once the commit that stores it lands.
func TestACommitsFaultsAreTold(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(1, "a", 1500, 0)), on(t, f.ref, ckpt(2, record.CheckpointOf{Consumed: 9,
		KeyStatus: 7})))
	if len(f.alerted()) != 0 {
		t.Fatalf("told before the commit: %v", f.alerted())
	}
	round(rt)
	if got := f.alerted(); !slices.Contains(got, "a charge past the lease's allocation") ||
		!slices.Contains(got, "an audit fault: the owner's checkpoint disagrees with its records") {
		t.Fatalf("the alerts: %v", got)
	}
}

// TestAGapAfterARefusedCommitBooksWhatCameBefore: a member's commit before a
// gap is refused, so it reads the lease again and applies every record it
// kept: those another member committed it skips, and the rest it commits
// before it stops the lease.
func TestAGapAfterARefusedCommitBooksWhatCameBefore(t *testing.T) {
	f := newRuntimeFixture(t)
	a, b := f.runtime(), f.runtime()
	r1, r2, r4 := settle(1, "a", 40, 0), settle(2, "b", 7, 0), settle(4, "d", 1, 0)
	handleAll(a, on(t, f.ref, r1), on(t, f.ref, r2)) // a reads the lease at version 0
	handleAll(b, on(t, f.ref, r1))
	round(b)
	handleAll(a, on(t, f.ref, r4)) // the gap: a's commit is refused, it reads again, and commits 2
	l := f.loaded()
	if l.Lease.AppliedSeq != 2 || l.Lease.Consumed != 47 || l.Lease.GapSeq != (spanner.NullInt64{Int64: 4, Valid: true}) {
		t.Fatalf("the lease stopped at the gap: %+v", l.Lease)
	}
}

// TestALeaseStoppedAtAGapIsDone: a runtime that reads a lease stopped at a
// gap acknowledges its records as they come.
func TestALeaseStoppedAtAGapIsDone(t *testing.T) {
	f := newRuntimeFixture(t)
	handleAll(f.runtime(), on(t, f.ref, settle(1, "a", 40, 0)), on(t, f.ref, settle(3, "c", 5, 0)))
	d := on(t, f.ref, settle(4, "d", 1, 0))
	rt := f.runtime()
	handleAll(rt, d)
	if d.acked() != 1 || rt.held(f.ref.LeaseID).lease != nil {
		t.Fatalf("a record of a stopped lease: acknowledged %d", d.acked())
	}
}

// TestAFailedReadAgainHoldsUpOnlyItsLease: a lease whose commit was refused,
// and whose reads then keep failing, leaves the round to commit the other
// leases, and is read again once Spanner answers.
func TestAFailedReadAgainHoldsUpOnlyItsLease(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		var failing atomic.Pointer[store.LeaseRef]
		var failed atomic.Int32
		rt, ms, refs := offline(t, 3, func(c *Config) {
			s := c.Store
			c.MaxBatch = 2
			c.Store = &funcStore{Store: s, load: func(ctx context.Context, ref store.LeaseRef) (store.Loaded, error) {
				if f := failing.Load(); f != nil && *f == ref {
					failed.Add(1)
					return store.Loaded{}, errInjected
				}
				return s.Load(ctx, ref)
			}}
		})
		other, _, _ := newOfflineRuntime(t, ms, &fakeClock{}, func(c *Config) { c.Clock = ms.now })
		a1 := on(t, refs[0], settle(1, "a", 40, 0))
		handleAll(rt, a1) // rt reads lease A at version 0
		handleAll(other, on(t, refs[0], settle(1, "a", 40, 0)))
		round(other) // A at version 1: rt's commit of it will be refused
		a2, b1, c1 := on(t, refs[0], settle(2, "b", 7, 0)), on(t, refs[1], settle(1, "a", 40, 0)), on(t, refs[2], settle(1, "a", 40, 0))
		handleAll(rt, a2, b1, c1)
		failing.Store(&refs[0])
		noTime(t, "the round", func() { rt.commitAll(context.Background()) })
		if got := acks(a1, a2, b1, c1); !slices.Equal(got, []int{0, 0, 1, 1}) {
			t.Fatalf("the round acknowledged %v, want the other leases' records alone", got)
		}
		synctest.Wait()
		if failed.Load() == 0 {
			t.Fatal("lease A was not read again")
		}
		failing.Store(nil)
		rt.workers.Wait()
		round(rt)
		if got := acks(a1, a2); !slices.Equal(got, []int{1, 1}) {
			t.Fatalf("lease A's records once read again: acknowledged %v", got)
		}
		if l, _, money, _ := ms.snapshot(refs[0]); l.AppliedSeq != 2 || l.CommitVersion != 2 ||
			!slices.Equal(money, []store.MoneyOp{{Book: true, Charge: 40}, {Book: true, Charge: 7}}) {
			t.Fatalf("lease A: %+v, its money %+v", l, money)
		}
	})
}

// TestALostCommitStillTells: a commit that stored a fault, and whose answer
// was lost, is told of when the member reads the lease again.
func TestALostCommitStillTells(t *testing.T) {
	f := newRuntimeFixture(t)
	f.store.lostCommits = 1
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(1, "a", 1500, 0)), on(t, f.ref, ckpt(2, record.CheckpointOf{Consumed: 9,
		KeyStatus: 7})))
	round(rt)
	if got := f.alerted(); !slices.Contains(got, "a charge past the lease's allocation") ||
		!slices.Contains(got, "an audit fault: the owner's checkpoint disagrees with its records") {
		t.Fatalf("the alerts after a lost commit: %v", got)
	}
}

// TestALostGapStopStillTells: a stop at a gap whose answer was lost is told
// of when the member reads the lease again, and finds it stopped.
func TestALostGapStopStillTells(t *testing.T) {
	f := newRuntimeFixture(t)
	f.store.lostStops = 1
	rt := f.runtime()
	ds := []*fakeDelivery{on(t, f.ref, settle(1, "a", 40, 0)), on(t, f.ref, settle(3, "c", 5, 0))}
	handleAll(rt, ds...)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1}) ||
		!slices.Contains(f.alerted(), "a gap in the lease's records stopped it") {
		t.Fatalf("after a lost stop: acknowledged %v, alerts %v", got, f.alerted())
	}
}

// TestADoneLeaseStaysKnown: for ForgetAfter, a lease that is done has its
// later records acknowledged without being read again, and is not told of
// again; then it is forgotten, and read again if a record of it comes.
func TestADoneLeaseStaysKnown(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(1, "a", 40, 0)), on(t, f.ref, settle(3, "c", 5, 0)))
	round(rt)
	later := on(t, f.ref, settle(4, "d", 1, 0))
	handleAll(rt, later)
	gaps := func() (n int) {
		for _, a := range f.alerted() {
			if a == "a gap in the lease's records stopped it" {
				n++
			}
		}
		return n
	}
	if later.acked() != 1 || gaps() != 1 {
		t.Fatalf("a record of a lease done: acknowledged %d, %d gap alerts", later.acked(), gaps())
	}
	rt.cfg.ForgetAfter = 0
	round(rt)
	handleAll(rt, on(t, f.ref, settle(5, "e", 1, 0)))
	if gaps() != 2 {
		t.Fatalf("a lease forgotten and read again: %d gap alerts", gaps())
	}
}

// TestAClosedLeasesRecordsAreAcknowledged as they come: none is booked.
func TestAClosedLeasesRecordsAreAcknowledged(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.UpdateMap("tr_lease", map[string]any{
		"workspace_id": f.ref.Workspace, "lease_id": f.ref.LeaseID, "state": "closed",
		"closed_at": time.Now(), "close_kind": "operator"})}); err != nil {
		t.Fatal(err)
	}
	rt := f.runtime()
	d := on(t, f.ref, settle(1, "a", 40, 0))
	handleAll(rt, d)
	if l := f.loaded(); d.acked() != 1 || l.Lease.AppliedSeq != 0 {
		t.Fatalf("a record of a closed lease: acknowledged %d, the lease %+v", d.acked(), l.Lease)
	}
}

// TestARecoveryNeverWaitsForTheLease: the round that starts a lease's read
// again returns at once, though a handler holds the lease; the worker reads
// it once the handler lets it go.
func TestARecoveryNeverWaitsForTheLease(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		rt, _, refs := offline(t, 1)
		d := on(t, refs[0], settle(1, "a", 40, 0))
		handleAll(rt, d)
		h := rt.held(refs[0].LeaseID)
		h.mu.Lock()
		release := sync.OnceFunc(h.mu.Unlock)
		defer release()                   // for the worker, if the test fails
		h.lease, h.recovering = nil, true // as the round leaves a lease whose commit was refused
		// A worker that waits for the lease keeps the clock still, so a call
		// that waited for its worker would never return.
		noTime(t, "starting a lease's read again", func() { rt.recover(context.Background(), h) })
		release()
		rt.workers.Wait()
		round(rt)
		if d.acked() != 1 {
			t.Fatalf("the lease read again: acknowledged %d", d.acked())
		}
	})
}

// TestADoneLeasesReadTellsItsRow: a member that reads a lease stopped at a
// gap, or closed, tells what its row holds: the gap, an audit fault, a
// charge past the allocation.
func TestADoneLeasesReadTellsItsRow(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	got, _, err := f.s.Commit(ctx, []store.CommitRequest{{Ref: f.ref, AppliedSeq: 2, AuditOsum: 1500,
		Money: []store.MoneyOp{store.Book(1500, 0)}, AuditFault: ptr(int64(2)),
		Winners: []store.Winner{{AuthorizationID: "a", Kind: "settle", Charge: 1500, RecordID: "o1"}}}})
	if err != nil || len(got) != 1 || got[0].Refused != "" {
		t.Fatalf("the commit: %+v %v", got, err)
	}
	if ok, _, err := f.s.StopForGap(ctx, f.ref, got[0].NewVersion, 4); err != nil || !ok {
		t.Fatalf("the stop: %v %v", ok, err)
	}
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(3, "c", 5, 0)))
	alerts := f.alerted()
	for _, want := range []string{"a gap in the lease's records stopped it",
		"an audit fault: the owner's checkpoint disagrees with its records", "a charge past the lease's allocation"} {
		if !slices.Contains(alerts, want) {
			t.Fatalf("the alerts %v, without %q", alerts, want)
		}
	}
}

// leftSource is a source whose Receive returns once ctx ends, though a
// handler it started still runs, as the client library's can after its
// shutdown timeout.
type leftSource struct{ d Delivery }

func (s leftSource) Receive(ctx context.Context, handle func(context.Context, Delivery)) error {
	go handle(ctx, s.d)
	<-ctx.Done()
	return nil
}

// TestRunWaitsForItsHandlers: Run returns only once a handler its source
// left running has ended. The handler is held in a read that does not end
// with ctx; Run waits for it past ctx's end, however long, and returns as it
// ends.
func TestRunWaitsForItsHandlers(t *testing.T) {
	for _, runs := range []time.Duration{0, time.Hour} {
		t.Run(runs.String(), func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				held := &heldFind{finding: make(chan struct{}), found: make(chan struct{})}
				rt, ms, refs := offline(t, 1, func(c *Config) {
					c.stall = 2 * time.Hour
					held.Store, c.Store = c.Store, held
				})
				ctx, cancel := context.WithCancel(context.Background())
				done := make(chan error, 1)
				go func() { done <- rt.Run(ctx, leftSource{d: on(t, refs[0], settle(1, "a", 40, 0))}) }()
				<-held.finding
				cancel()
				time.Sleep(runs)
				synctest.Wait()
				select {
				case err := <-done:
					t.Fatalf("Run returned %v while its handler ran", err)
				default:
				}
				close(held.found)
				synctest.Wait()
				select {
				case err := <-done:
					if err != nil {
						t.Fatal(err)
					}
				default:
					t.Fatal("Run did not return as its handler ended")
				}
				if n := ms.getLoadCalls(); n != 0 {
					t.Fatalf("the lease was loaded %d times after its read failed", n)
				}
			})
		})
	}
}

// heldFind is a store whose one FindLease closes finding, then waits for
// found to close, whatever its context, and fails if that has ended.
type heldFind struct {
	Store
	finding, found chan struct{}
}

func (h *heldFind) FindLease(ctx context.Context, id string) (store.LeaseRef, error) {
	close(h.finding)
	<-h.found
	if err := ctx.Err(); err != nil {
		return store.LeaseRef{}, err
	}
	return h.Store.FindLease(ctx, id)
}

// TestABehindReadTellsWhatTheRowHolds: a member that read the lease open
// and then needs its row, for a tick, tells what another member stored
// there since, and a lease that member stopped at a gap is done; so is one
// the store no longer has, which is told.
func TestABehindReadTellsWhatTheRowHolds(t *testing.T) {
	f := newRuntimeFixture(t)
	a, b := f.runtime(), f.runtime()
	handleAll(a, on(t, f.ref, settle(1, "a", 40, 0)))
	round(a) // a has the lease, open, at version 1
	handleAll(b, on(t, f.ref, settle(2, "b", 1500, 0)), on(t, f.ref, ckpt(3, record.CheckpointOf{Consumed: 9,
		KeyStatus: 7})))
	round(b)
	handleAll(b, on(t, f.ref, settle(5, "d", 1, 0))) // the gap: b stops the lease
	if l := f.loaded().Lease; !l.GapSeq.Valid || !l.AuditFaultSeq.Valid || l.FaultUsage == 0 {
		t.Fatalf("the row b wrote: %+v", l)
	}
	f.mu.Lock()
	f.alerts = nil
	f.mu.Unlock()
	tk := on(t, f.ref, tick(1, start))
	handleAll(a, tk)
	got := f.alerted()
	for _, want := range []string{"a gap in the lease's records stopped it",
		"an audit fault: the owner's checkpoint disagrees with its records", "a charge past the lease's allocation"} {
		if !slices.Contains(got, want) {
			t.Fatalf("a's alerts %v lack %q", got, want)
		}
	}
	if tk.acked() != 1 {
		t.Fatalf("the tick of a lease a found stopped: acknowledged %d", tk.acked())
	}
	later := on(t, f.ref, settle(6, "e", 1, 0))
	handleAll(a, later)
	if later.acked() != 1 {
		t.Fatalf("a later record of the lease a found stopped: acknowledged %d", later.acked())
	}

	f = newRuntimeFixture(t)
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(1, "a", 40, 0)))
	round(rt)
	f.store.mu.Lock()
	f.store.gone = true
	f.store.mu.Unlock()
	tk = on(t, f.ref, tick(1, start))
	handleAll(rt, tk)
	if tk.acked() != 1 || !slices.Contains(f.alerted(), "a record of a lease the store does not have") {
		t.Fatalf("a lease the store no longer has: acknowledged %d, alerts %v", tk.acked(), f.alerted())
	}
}

// TestADrainedLeaseIsBookedReapedAndClosed: once its fence tick has stored
// S, a draining lease's ticks apply its drain log after its owner records,
// reap a hold past its deadline plus the grace at the tick, its full record
// on the record topic first, and close the lease at a tick published after
// the end held; every record is acknowledged.
func TestADrainedLeaseIsBookedReapedAndClosed(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	var clock time.Time // the member's, which says when it saw the end
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })
	ds := []*fakeDelivery{on(t, f.ref, hb(1, "a", 1, 10)), on(t, f.ref, settle(2, "b", 40, 0))}
	handleAll(rt, ds...)
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	if got, err := f.s.Append(ctx, store.DrainTerminal{Ref: f.ref, AuthorizationID: "c", RecordID: "dc", Kind: "settle",
		Charge: 5, Estimate: 10, Digest: sum("c"), Money: []byte(`{}`), Cause: "past_cutoff"}); err != nil || got.Refused != "" {
		t.Fatalf("the front door's append: %+v %v", got, err)
	}
	n := int64(0)
	tickAt := func(at time.Time) *fakeDelivery {
		n++
		d := on(t, f.ref, tick(n, at))
		ds = append(ds, d)
		handleAll(rt, d)
		return d
	}
	tickAt(row.FenceTime.Time.Add(2 * time.Second)) // the fence tick: S
	round(rt)
	// A microsecond before a's deadline plus the grace: nothing is reaped.
	tickAt(deadline.Add(time.Minute - time.Microsecond))
	if got := f.records.published(); len(got) != 0 {
		t.Fatalf("a reap before its hold was due: %v", got)
	}
	round(rt)
	// Past a's deadline plus the grace, and past the expiry plus MaxLife and
	// the grace, since the lease's holds were never listed.
	late := row.Expiry
	if deadline.After(late) {
		late = deadline
	}
	late = late.Add(time.Hour)
	clock = late
	f.records.mu.Lock()
	f.records.failing = 1
	f.records.mu.Unlock()
	tickAt(late) // a's full record is not published: no reap
	if rows, _, err := f.s.ReadHoldDrainRows(ctx, f.ref, "a"); err != nil || len(rows) != 0 {
		t.Fatalf("a reap whose full record the topic refused: %+v %v", rows, err)
	}
	tickAt(late) // a reaped
	if got := f.records.published(); !slices.Equal(got, []string{"a/record"}) {
		t.Fatalf("the record topic: %v", got)
	}
	// The reap's full record states the hold's basis and, the basis being
	// terms that state none, no boot binding; the pending work then alerts,
	// as the record topic's consumer would see.
	var full reapRecord
	f.records.mu.Lock()
	body := f.records.data[0]
	f.records.mu.Unlock()
	if err := json.Unmarshal(body, &full); err != nil || !bytes.Equal(full.Basis, []byte("terms")) || len(full.Boot) != 0 {
		t.Fatalf("the reap's full record: %+v %v", full, err)
	}
	if rows, _, err := f.s.ReadHoldDrainRows(ctx, f.ref, "a"); err != nil || len(rows) != 1 || rows[0].RecordID != "reap-a" {
		t.Fatalf("the reap's row: %+v %v", rows, err)
	}
	round(rt)
	tickAt(late.Add(time.Second)) // the reap's row applied: a's winner
	round(rt)
	tickAt(late.Add(3 * time.Second)) // the end seen, at the member's clock: late
	if l := f.loaded(); l.Lease.State != "draining" {
		t.Fatalf("closed at the tick that saw the end: %+v", l.Lease)
	}
	tickAt(late.Add(2*time.Second - time.Microsecond)) // published within the skew allowance of it
	if l := f.loaded(); l.Lease.State != "draining" {
		t.Fatalf("closed at a tick within the skew allowance of the end: %+v", l.Lease)
	}
	tickAt(late.Add(2 * time.Second)) // the close
	l := f.loaded()
	if l.Lease.State != "closed" || l.Lease.Consumed != 55 || l.Lease.AppliedSeq != 2 || len(l.Holds) != 0 {
		t.Fatalf("the closed lease: %+v", l)
	}
	won := map[string]string{}
	for _, p := range l.Packs {
		for _, w := range p.Winners {
			won[w.AuthorizationID] = w.RecordID
		}
	}
	if !reflect.DeepEqual(won, map[string]string{"a": "reap-a", "b": "o2", "c": "dc"}) {
		t.Fatalf("the winners: %v", won)
	}
	for i, d := range ds {
		if d.acked() != 1 {
			t.Fatalf("record %d acknowledged %d times", i, d.acked())
		}
	}
}

// TestARejectedTickReapsNothing: a tick the member cannot apply, one that
// names another lease under this lease's key, drains nothing, though its
// time is past a hold's deadline plus the grace.
func TestARejectedTickReapsNothing(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, hb(1, "a", 1, 10)))
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	handleAll(rt, on(t, f.ref, tick(1, row.FenceTime.Time.Add(2*time.Second)))) // the fence tick: S
	round(rt)
	other := tick(2, deadline.Add(time.Hour))
	other.Lease = "lease-2"
	data, err := record.Encode(other)
	if err != nil {
		t.Fatal(err)
	}
	f.alerts = nil
	handleAll(rt, &fakeDelivery{lease: f.ref.LeaseID, data: data, at: start})
	if got := f.alerted(); !slices.Contains(got, "a record the auditor cannot apply") {
		t.Fatalf("the alerts: %v", got)
	}
	if got := f.records.published(); len(got) != 0 {
		t.Fatalf("a reap at a tick the member rejected: %v", got)
	}
	if rows, _, err := f.s.ReadHoldDrainRows(ctx, f.ref, "a"); err != nil || len(rows) != 0 {
		t.Fatalf("a reap's row at a tick the member rejected: %+v %v", rows, err)
	}
	handleAll(rt, on(t, f.ref, tick(2, deadline.Add(time.Hour))))
	if got := f.records.published(); !slices.Equal(got, []string{"a/record"}) {
		t.Fatalf("the record topic at the next tick: %v", got)
	}
}

// closing drains the fixture's lease, a settle its one record, to its end:
// the fence tick and S, then a tick at which the member sees the end. It
// returns the delivered ticks and the time a tick closes the lease at.
func closing(t *testing.T, f *runtimeFixture, rt *Runtime, clock *time.Time) ([]*fakeDelivery, time.Time) {
	t.Helper()
	ctx := context.Background()
	handleAll(rt, on(t, f.ref, settle(1, "b", 40, 0)))
	round(rt)
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	late := row.Expiry.Add(time.Hour) // past the expiry plus MaxLife and the grace: no list is needed
	*clock = late
	ds := []*fakeDelivery{on(t, f.ref, tick(1, row.FenceTime.Time.Add(2*time.Second)))} // the fence tick: S
	handleAll(rt, ds[0])
	round(rt)
	ds = append(ds, on(t, f.ref, tick(2, late))) // the end seen
	handleAll(rt, ds[1])
	return ds, late.Add(2 * time.Second)
}

// doneHeld reports whether the runtime holds the lease done, its member
// dropped.
func doneHeld(rt *Runtime, id string) bool {
	rt.mu.Lock()
	h := rt.leases[id]
	rt.mu.Unlock()
	if h == nil {
		return false
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.done && h.lease == nil
}

// TestACloseWhoseAnswerIsLostIsReadAgain: a close that lands but loses its
// answer drops the member; the next round of commits reads the lease
// again, finds it closed, and its member done, with no tick to come.
func TestACloseWhoseAnswerIsLostIsReadAgain(t *testing.T) {
	f := newRuntimeFixture(t)
	var clock time.Time
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })
	ds, at := closing(t, f, rt, &clock)
	f.store.mu.Lock()
	f.store.lostCloses = 1
	f.store.mu.Unlock()
	d := on(t, f.ref, tick(3, at))
	handleAll(rt, d)
	if l := f.loaded(); l.Lease.State != "closed" {
		t.Fatalf("the close did not land: %+v", l.Lease)
	}
	round(rt)
	if !doneHeld(rt, f.ref.LeaseID) {
		t.Fatal("a lease closed with its answer lost is not done")
	}
	for i, d := range append(ds, d) {
		if d.acked() != 1 {
			t.Fatalf("tick %d acknowledged %d times", i, d.acked())
		}
	}
}

// TestARefusedCloseIsReadAgainWithNoTick: a close refused since another
// member closed the lease first drops the member; the next round of commits
// reads the lease again, with no tick to come, and acknowledges its ticks.
func TestARefusedCloseIsReadAgainWithNoTick(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	var clock time.Time
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })
	ds, at := closing(t, f, rt, &clock)
	l := f.loaded()
	if got, err := f.s.CloseLease(ctx, f.ref, l.Lease.CommitVersion, time.Now(), at); err != nil || got.Refused != "" {
		t.Fatalf("another member's close: %+v %v", got, err)
	}
	d := on(t, f.ref, tick(3, at))
	handleAll(rt, d)
	if d.acked() != 0 {
		t.Fatal("a tick acknowledged at a refused close")
	}
	round(rt)
	if !doneHeld(rt, f.ref.LeaseID) {
		t.Fatal("a lease another member closed is not done")
	}
	for i, d := range append(ds, d) {
		if d.acked() != 1 {
			t.Fatalf("tick %d acknowledged %d times", i, d.acked())
		}
	}
}

// fakeLog is the settle log, which keeps the ticks published to it;
// failing fails that many publishes.
type fakeLog struct {
	mu      sync.Mutex
	failing int
	ticks   map[string][]record.Record
	resumed []string
}

func (l *fakeLog) Publish(lease string, data []byte) Waiter {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.failing > 0 {
		l.failing--
		return answered{err: errInjected}
	}
	r, err := record.Decode(data)
	if err != nil {
		return answered{err: err}
	}
	l.ticks[lease] = append(l.ticks[lease], r)
	return answered{id: "t"}
}

func (l *fakeLog) Resume(lease string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.resumed = append(l.resumed, lease)
}

// TestTheTickerDrainsAndTicks: it marks a lease whose expiry passed
// draining, and publishes a tick carrying its clock's time under each
// draining lease of its region; a lease whose tick failed has its key
// resumed.
func TestTheTickerDrainsAndTicks(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	now := time.Now().Add(time.Hour).UTC().Truncate(time.Microsecond)
	log := &fakeLog{ticks: map[string][]record.Record{}}
	tk, err := NewTicker(TickerConfig{Store: f.s, Log: log, Region: "us-central1", Every: time.Hour, Limit: 1000,
		Wait: time.Second, Clock: func() time.Time { return now }})
	if err != nil {
		t.Fatal(err)
	}
	tk.round(ctx)
	if row, _, err := f.s.ReadLease(ctx, f.ref); err != nil || row.State != "draining" || row.DrainedBy.StringVal != "auditor" {
		t.Fatalf("the expired lease: %+v %v", row, err)
	}
	got := log.ticks[f.ref.LeaseID]
	if len(got) != 1 || got[0].Kind != record.Tick || !got[0].TickAt.Equal(now) || got[0].TickNumber != now.UnixMicro() {
		t.Fatalf("the lease's ticks: %+v", got)
	}
	log.failing = 1000
	tk.round(ctx)
	if !slices.Contains(log.resumed, f.ref.LeaseID) {
		t.Fatalf("a failed tick's key was not resumed: %v", log.resumed)
	}
	// A page at a time: every draining lease is ticked, whatever the page.
	other := f.grant()
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, other); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	log.failing, log.ticks = 0, map[string][]record.Record{}
	tk.cfg.Limit = 1
	tk.round(ctx)
	if len(log.ticks[f.ref.LeaseID]) != 1 || len(log.ticks[other.LeaseID]) != 1 {
		t.Fatalf("ticks a page at a time: %d and %d", len(log.ticks[f.ref.LeaseID]), len(log.ticks[other.LeaseID]))
	}
}

// TestALeaseOfAnotherRegionIsItsOwnAuditorsAlone: a ticker neither drains
// an expired one nor ticks a draining one, and a runtime that gets its
// records books none, acknowledges none and tells a person once, so that the
// lease's own region's runtime books them.
func TestALeaseOfAnotherRegionIsItsOwnAuditorsAlone(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	log := &fakeLog{ticks: map[string][]record.Record{}}
	now := time.Now().Add(time.Hour).UTC().Truncate(time.Microsecond)
	tk, err := NewTicker(TickerConfig{Store: f.s, Log: log, Region: "us-east4", Every: time.Hour, Limit: 1000,
		Wait: time.Second, Clock: func() time.Time { return now }})
	if err != nil {
		t.Fatal(err)
	}
	draining := f.grant()
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, draining); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	tk.round(ctx)
	if row, _, err := f.s.ReadLease(ctx, f.ref); err != nil || row.State != "open" || len(log.ticks[f.ref.LeaseID]) != 0 ||
		len(log.ticks[draining.LeaseID]) != 0 {
		t.Fatalf("another region's ticker: %+v %v, ticks %v", row, err, log.ticks)
	}
	elsewhere := f.runtime(func(c *Config) { c.Region = "us-east4" })
	first, second := on(t, f.ref, settle(1, "a", 40, 0)), on(t, f.ref, settle(2, "b", 7, 0))
	handleAll(elsewhere, first, second)
	round(elsewhere)
	if got := acks(first, second); !slices.Equal(got, []int{0, 0}) || first.left != 1 || second.left != 1 || elsewhere.pendingCount.Load() != 0 || elsewhere.pendingBytes.Load() != 0 {
		t.Fatalf("acknowledged: %v, want none; left %d and %d times, want once; kept %d records, %d bytes", got, first.left, second.left, elsewhere.pendingCount.Load(), elsewhere.pendingBytes.Load())
	}
	if got := f.alerted(); !slices.Equal(got, []string{AlertOtherRegion}) {
		t.Fatalf("alerts = %v, want %q once", got, AlertOtherRegion)
	}
	if row, _, err := f.s.ReadLease(ctx, f.ref); err != nil || row.CommitVersion != 0 || row.State != "open" {
		t.Fatalf("the lease after another region's runtime: %+v %v", row, err)
	}
	own := f.runtime()
	handleAll(own, first, second)
	round(own)
	if row, _, err := f.s.ReadLease(ctx, f.ref); err != nil || row.CommitVersion != 1 || row.Consumed != 47 ||
		!slices.Equal(acks(first, second), []int{1, 1}) || first.left != 1 || second.left != 1 {
		t.Fatalf("the lease after its own region's runtime: %+v %v, acknowledged %v", row, err, acks(first, second))
	}
	tk.cfg.Region = "us-central1"
	tk.round(ctx)
	if len(log.ticks[draining.LeaseID]) != 1 {
		t.Fatalf("its own region's ticker: ticks %v, want one of %s", log.ticks, draining.LeaseID)
	}
}

// TestAMemberReadAgainReadsTheDrainLogFromItsFirstRow: rows a dropped
// member applied and never committed are applied again by the member read
// in its place, the first for an authorization winning still.
func TestAMemberReadAgainReadsTheDrainLogFromItsFirstRow(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(1, "b", 40, 0)))
	round(rt)
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	n := int64(0)
	tickAt := func(at time.Time) {
		n++
		handleAll(rt, on(t, f.ref, tick(n, at)))
	}
	tickAt(row.FenceTime.Time.Add(2 * time.Second)) // the fence tick: S
	round(rt)
	appendRow := func(id string, charge int64) {
		t.Helper()
		if got, err := f.s.Append(ctx, store.DrainTerminal{Ref: f.ref, AuthorizationID: "a", RecordID: id,
			Kind: "settle", Charge: charge, Estimate: 10, Digest: sum(id), Money: []byte(`{}`),
			Cause: "past_cutoff"}); err != nil || got.Refused != "" {
			t.Fatalf("the append of %s: %+v %v", id, got, err)
		}
	}
	appendRow("d7", 7)
	tickAt(row.FenceTime.Time.Add(3 * time.Second)) // d7 applied
	f.store.mu.Lock()
	f.store.failCommit = 1
	f.store.mu.Unlock()
	round(rt) // the commit fails: the member is read again
	appendRow("d11", 11)
	tickAt(row.FenceTime.Time.Add(4 * time.Second))
	round(rt)
	won := map[string]store.Winner{}
	for _, p := range f.loaded().Packs {
		for _, w := range p.Winners {
			won[w.AuthorizationID] = w
		}
	}
	if w := won["a"]; w.RecordID != "d7" || w.Charge != 7 {
		t.Fatalf("a's winner: %+v", w)
	}
}

// TestAnUnlistedLeaseClosesOnlyOnceItsHoldsCouldHaveEnded: a lease whose
// holds no list named ends no sooner than its expiry plus their maximum
// life plus the grace, and closes at a tick published the skew allowance
// after the member saw that.
func TestAnUnlistedLeaseClosesOnlyOnceItsHoldsCouldHaveEnded(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	var clock time.Time
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })
	handleAll(rt, on(t, f.ref, settle(1, "b", 40, 0)))
	round(rt)
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	n := int64(0)
	tickAt := func(at time.Time) {
		n++
		clock = at
		handleAll(rt, on(t, f.ref, tick(n, at)))
		round(rt)
	}
	tickAt(row.FenceTime.Time.Add(2 * time.Second)) // the fence tick: S
	end := row.Expiry.Add(5*time.Minute + time.Minute)
	for _, at := range []time.Time{end.Add(-time.Minute), end, end.Add(2*time.Second - time.Microsecond)} {
		tickAt(at)
		if l := f.loaded(); l.Lease.State != "draining" {
			t.Fatalf("closed at %v, its holds' end %v: %+v", at, end, l.Lease)
		}
	}
	tickAt(end.Add(2 * time.Second))
	if l := f.loaded(); l.Lease.State != "closed" {
		t.Fatalf("not closed the skew allowance after its holds' end: %+v", l.Lease)
	}
}

// TestADrainStillGoingPastEveryHoldsTimeIsTold: a lease still draining once
// its expiry plus a hold's longest life, the grace and the allowance has
// passed, as one whose reaps the record topic keeps refusing, is told of
// once, at the first tick past that, and not before; with no allowance,
// never.
func TestADrainStillGoingPastEveryHoldsTimeIsTold(t *testing.T) {
	for _, allowance := range []time.Duration{10 * time.Minute, 0} {
		f := newRuntimeFixture(t)
		ctx := context.Background()
		rt := f.runtime(func(c *Config) { c.DrainOverdue = allowance })
		handleAll(rt, on(t, f.ref, hb(1, "a", 1, 10)))
		if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
			t.Fatalf("the draining write: %v %v", ok, err)
		}
		row, _, err := f.s.ReadLease(ctx, f.ref)
		if err != nil {
			t.Fatal(err)
		}
		f.records.mu.Lock()
		f.records.failing = 1 << 20 // every reap's full record refused: the drain never ends
		f.records.mu.Unlock()
		n := int64(0)
		tickAt := func(at time.Time) {
			n++
			handleAll(rt, on(t, f.ref, tick(n, at)))
			round(rt)
		}
		told := func() int {
			c := 0
			for _, a := range f.alerted() {
				if a == AlertDrainOverdue {
					c++
				}
			}
			return c
		}
		tickAt(row.FenceTime.Time.Add(2 * time.Second))                     // the fence tick: S
		due := row.Expiry.Add(5*time.Minute + time.Minute + 10*time.Minute) // MaxLife, the grace, the allowance
		tickAt(due.Add(-time.Microsecond))
		if told() != 0 {
			t.Fatalf("allowance %v: told before the drain was overdue", allowance)
		}
		want := 1
		if allowance == 0 {
			want = 0
		}
		tickAt(due)
		if got := told(); got != want {
			t.Fatalf("allowance %v: told %d times at the bound", allowance, got)
		}
		tickAt(due.Add(time.Hour))
		if got := told(); got != want {
			t.Fatalf("allowance %v: told %d times after", allowance, got)
		}
		if l := f.loaded(); l.Lease.State != "draining" {
			t.Fatalf("the lease: %+v", l.Lease)
		}
	}
}

// TestADrainOverdueIsToldThoughItsBoundaryIsNotStored: a draining lease
// whose boundary commit keeps failing, so its drain cannot move, is told
// of once past the bound all the same.
func TestADrainOverdueIsToldThoughItsBoundaryIsNotStored(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	rt := f.runtime(func(c *Config) { c.DrainOverdue = 10 * time.Minute })
	handleAll(rt, on(t, f.ref, hb(1, "a", 1, 10)))
	round(rt)
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	f.store.mu.Lock()
	f.store.failCommit = 1 << 20 // every commit, the boundary's included, fails
	f.store.mu.Unlock()
	n := int64(1)
	tickAt := func(at time.Time) {
		n++
		handleAll(rt, on(t, f.ref, tick(n, at)))
		round(rt)
	}
	told := func() int {
		c := 0
		for _, a := range f.alerted() {
			if a == AlertDrainOverdue {
				c++
			}
		}
		return c
	}
	due := row.Expiry.Add(5*time.Minute + time.Minute + 10*time.Minute)
	tickAt(due.Add(-time.Microsecond))
	if told() != 0 {
		t.Fatal("told before the bound")
	}
	tickAt(due)
	if told() != 1 {
		t.Fatalf("told %d times at the bound", told())
	}
	tickAt(due.Add(time.Minute))
	if told() != 1 {
		t.Fatalf("told %d times after", told())
	}
	if l, _, err := f.s.ReadLease(ctx, f.ref); err != nil || l.BoundarySeq.Valid {
		t.Fatalf("the boundary was stored, so the commits did not fail: %+v %v", l, err)
	}
}

// TestAReapStatesTheBootBindingTheOwnerStated: a hold whose first
// heartbeat record states the authorization's boot binding is reaped with
// a full record that states it, which the pending work reads, so the
// reap's work can be done.
func TestAReapStatesTheBootBindingTheOwnerStated(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	var clock time.Time
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })
	first := hb(1, "a", 1, 10)
	first.Boot = []byte("boot-1")
	handleAll(rt, on(t, f.ref, first), on(t, f.ref, settle(2, "b", 40, 0)))
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	n := int64(0)
	tickAt := func(at time.Time) {
		n++
		handleAll(rt, on(t, f.ref, tick(n, at)))
	}
	tickAt(row.FenceTime.Time.Add(2 * time.Second))
	round(rt)
	if l := f.loaded(); len(l.Holds) != 1 || !bytes.Equal(l.Holds[0].Boot, []byte("boot-1")) {
		t.Fatalf("the hold's row: %+v", l.Holds)
	}
	late := row.Expiry
	if deadline.After(late) {
		late = deadline
	}
	late = late.Add(time.Hour)
	clock = late
	tickAt(late)
	if got := f.records.published(); !slices.Equal(got, []string{"a/record"}) {
		t.Fatalf("the record topic: %v", got)
	}
	var full reapRecord
	f.records.mu.Lock()
	body := f.records.data[0]
	f.records.mu.Unlock()
	if err := json.Unmarshal(body, &full); err != nil || !bytes.Equal(full.Boot, []byte("boot-1")) ||
		!bytes.Equal(bootOf(body), []byte("boot-1")) {
		t.Fatalf("the reap's full record: %+v %v", full, err)
	}
}

// TestAReapReadsNoBootBindingFromABasis: a hold whose first heartbeat
// record states no boot binding, as an owner before the record carried one
// published it, is reaped with a full record whose boot binding is empty,
// whatever its basis, the gateway's, contains: the basis is nobody's
// statement of the authorization's boot.
func TestAReapReadsNoBootBindingFromABasis(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	var clock time.Time
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })
	first := hb(1, "a", 1, 10)
	first.Basis = []byte(`{"boot":"Ym9vdC0y","model":"m"}`)
	handleAll(rt, on(t, f.ref, first), on(t, f.ref, settle(2, "b", 40, 0)))
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	n := int64(0)
	tickAt := func(at time.Time) {
		n++
		handleAll(rt, on(t, f.ref, tick(n, at)))
	}
	tickAt(row.FenceTime.Time.Add(2 * time.Second))
	round(rt)
	if l := f.loaded(); len(l.Holds) != 1 || len(l.Holds[0].Boot) != 0 {
		t.Fatalf("the hold's row: %+v", l.Holds)
	}
	late := row.Expiry
	if deadline.After(late) {
		late = deadline
	}
	late = late.Add(time.Hour)
	clock = late
	tickAt(late)
	if got := f.records.published(); !slices.Equal(got, []string{"a/record"}) {
		t.Fatalf("the record topic: %v", got)
	}
	var full reapRecord
	f.records.mu.Lock()
	body := f.records.data[0]
	f.records.mu.Unlock()
	if err := json.Unmarshal(body, &full); err != nil || len(full.Boot) != 0 || !bytes.Equal(full.Basis, first.Basis) ||
		len(bootOf(body)) != 0 {
		t.Fatalf("the reap's full record: %+v %v", full, err)
	}
}

func failLeaseLoadInterceptor(fail *atomic.Bool) grpc.StreamClientInterceptor {
	return func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn, method string,
		streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
		if !fail.Load() || method != spannerpb.Spanner_StreamingRead_FullMethodName {
			return streamer(ctx, desc, cc, method, opts...)
		}
		return &failLoadStream{
			ctx:  ctx,
			fail: fail,
			open: func() (grpc.ClientStream, error) {
				return streamer(ctx, desc, cc, method, opts...)
			},
		}, nil
	}
}

type failLoadStream struct {
	ctx  context.Context
	fail *atomic.Bool
	open func() (grpc.ClientStream, error)

	mu  sync.Mutex
	st  grpc.ClientStream
	err error
}

func (s *failLoadStream) Header() (metadata.MD, error) {
	s.mu.Lock()
	st, err := s.st, s.err
	s.mu.Unlock()
	if err != nil || st == nil {
		return nil, nil
	}
	return st.Header()
}

func (s *failLoadStream) Trailer() metadata.MD {
	s.mu.Lock()
	st := s.st
	s.mu.Unlock()
	if st == nil {
		return nil
	}
	return st.Trailer()
}

func (s *failLoadStream) CloseSend() error {
	s.mu.Lock()
	st, err := s.st, s.err
	s.mu.Unlock()
	if err != nil || st == nil {
		return nil
	}
	return st.CloseSend()
}

func (s *failLoadStream) Context() context.Context {
	s.mu.Lock()
	st := s.st
	s.mu.Unlock()
	if st == nil {
		return s.ctx
	}
	return st.Context()
}

func (s *failLoadStream) SendMsg(m any) error {
	if s.fail.Load() {
		if req, ok := m.(*spannerpb.ReadRequest); ok && req.GetTable() == "tr_lease" &&
			req.GetRequestOptions().GetRequestTag() == "fastpath-load" {
			s.mu.Lock()
			s.err = status.Error(codes.NotFound, "Table not found: tr_lease (injected)")
			s.mu.Unlock()
			return nil
		}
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

func (s *failLoadStream) RecvMsg(m any) error {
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

// TestRecoveryLoadNonRowNotFound checks that after a commit fails without
// committing, a non-row NotFound from Store.Load during recovery retains
// pending deliveries unacknowledged until a later load succeeds and the next
// commit acknowledges them in order, while a genuinely absent lease row still
// finishes and acknowledges them.
func TestRecoveryLoadNonRowNotFound(t *testing.T) {
	t.Run("non-row NotFound retains deliveries", func(t *testing.T) {
		if emulator == nil {
			t.Skip(skipped)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		var failLoad atomic.Bool
		client, err := emulator.Client(ctx, "spike",
			option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(failLeaseLoadInterceptor(&failLoad))))
		if err != nil {
			cancel()
			t.Fatal(err)
		}
		t.Cleanup(client.Close)
		f := newRuntimeFixtureOn(t, client)
		var loadMu sync.Mutex
		var loadErrs []error
		loadFailed := make(chan struct{}, 16)
		f.store.onLoad = func(err error) {
			if err == nil {
				return
			}
			loadMu.Lock()
			loadErrs = append(loadErrs, err)
			loadMu.Unlock()
			select {
			case loadFailed <- struct{}{}:
			default:
			}
		}
		rt := f.runtime()
		defer rt.workers.Wait()
		defer cancel()
		defer failLoad.Store(false)

		var ackMu sync.Mutex
		var ackOrder []int
		track := func(seq int, d *fakeDelivery) *fakeDelivery {
			d.onAck = func() {
				ackMu.Lock()
				ackOrder = append(ackOrder, seq)
				ackMu.Unlock()
			}
			return d
		}
		ds := []*fakeDelivery{
			track(1, on(t, f.ref, settle(1, "a", 40, 0))),
			track(2, on(t, f.ref, settle(2, "b", 7, 0))),
			track(3, on(t, f.ref, settle(3, "c", 5, 0))),
		}
		for _, d := range ds {
			rt.handle(ctx, d)
		}
		if got := acks(ds...); !slices.Equal(got, []int{0, 0, 0}) {
			t.Fatalf("acknowledged before commit: %v", got)
		}
		f.store.failCommit = 1
		failLoad.Store(true)
		rt.commitAll(ctx)
		for i := range 3 {
			select {
			case <-loadFailed:
			case <-ctx.Done():
				t.Fatalf("timed out waiting for failed recovery load %d: %v", i+1, ctx.Err())
			}
		}
		if got := acks(ds...); !slices.Equal(got, []int{0, 0, 0}) {
			t.Fatalf("acknowledged while recovery load saw non-row NotFound: %v", got)
		}
		if alerts := f.alerted(); len(alerts) != 0 {
			t.Fatalf("unexpected alerts while recovery load saw non-row NotFound: %v", alerts)
		}
		loadMu.Lock()
		seenErrs := slices.Clone(loadErrs)
		loadMu.Unlock()
		for _, err := range seenErrs {
			if spanner.ErrCode(err) != codes.NotFound || errors.Is(err, store.ErrNoLease) || errors.Is(err, spanner.ErrRowNotFound) {
				t.Fatalf("recovery load error = %v (code %v), want non-row codes.NotFound", err, spanner.ErrCode(err))
			}
		}
		checkStore, err := store.New(shared, store.Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
			PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000,
			RequiredTier: 3})
		if err != nil {
			t.Fatal(err)
		}
		if before, err := checkStore.Load(ctx, f.ref); err != nil || before.Lease.AppliedSeq != 0 ||
			before.Lease.Consumed != 0 || before.Lease.CommitVersion != 0 {
			t.Fatalf("lease changed despite failed commit: %+v %v", before.Lease, err)
		}

		failLoad.Store(false)
		rt.workers.Wait()
		h := rt.held(f.ref.LeaseID)
		h.mu.Lock()
		pending, done, hasLease := len(h.pending), h.done, h.lease != nil
		h.mu.Unlock()
		if pending != 3 || done || !hasLease {
			t.Fatalf("after recovery load: pending=%d done=%v hasLease=%v, want 3 false true", pending, done, hasLease)
		}
		if got := acks(ds...); !slices.Equal(got, []int{0, 0, 0}) {
			t.Fatalf("acknowledged before the replayed commit landed: %v", got)
		}
		rt.commitAll(ctx)
		rt.workers.Wait()
		if got := acks(ds...); !slices.Equal(got, []int{1, 1, 1}) {
			t.Fatalf("acknowledged after recovery commit: %v", got)
		}
		ackMu.Lock()
		gotOrder := slices.Clone(ackOrder)
		ackMu.Unlock()
		if !slices.Equal(gotOrder, []int{1, 2, 3}) {
			t.Fatalf("acknowledgement order = %v, want [1 2 3]", gotOrder)
		}
		if after := f.loaded().Lease; after.AppliedSeq != 3 || after.Consumed != 52 || after.CommitVersion != 1 {
			t.Fatalf("lease after recovery commit: %+v", after)
		}
	})

	t.Run("absent lease still finishes", func(t *testing.T) {
		f := newRuntimeFixture(t)
		ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		rt := f.runtime()
		defer rt.workers.Wait()
		defer cancel()

		ds := []*fakeDelivery{
			on(t, f.ref, settle(1, "a", 40, 0)),
			on(t, f.ref, settle(2, "b", 7, 0)),
			on(t, f.ref, settle(3, "c", 5, 0)),
		}
		for _, d := range ds {
			rt.handle(ctx, d)
		}
		if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    `DELETE FROM tr_lease WHERE workspace_id = @w AND lease_id = @l`,
				Params: map[string]any{"w": f.ref.Workspace, "l": f.ref.LeaseID},
			})
			return err
		}); err != nil {
			t.Fatal(err)
		}
		f.store.failCommit = 1
		rt.commitAll(ctx)
		rt.workers.Wait()
		if got := acks(ds...); !slices.Equal(got, []int{1, 1, 1}) {
			t.Fatalf("acknowledged for genuinely absent lease: %v, want [1 1 1]", got)
		}
		if alerts := f.alerted(); !slices.Contains(alerts, AlertNoSuchLease) {
			t.Fatalf("alerts = %v, want %q", alerts, AlertNoSuchLease)
		}
		h := rt.held(f.ref.LeaseID)
		h.mu.Lock()
		done, pending := h.done, len(h.pending)
		h.mu.Unlock()
		if !done || pending != 0 {
			t.Fatalf("held lease state: done=%v pending=%d, want true 0", done, pending)
		}
	})
}

type memLease struct {
	lease  store.Lease
	tooOld bool
	holds  map[string]store.HoldRow
	chunks map[int64]store.Chunk
	packs  []store.Pack
	drain  []store.DrainRow
	money  []store.MoneyOp
}

// memStore is an offline Store fake for runtime orchestration tests. It records
// accepted MoneyOp slices and advances ShortfallTotal (which Load reads),
// without executing donor allocation, credit settlement, or fault accounting;
// real accounting is verified against store.Store on the emulator.
type memStore struct {
	mu               sync.Mutex
	leases           map[store.LeaseRef]*memLease
	byID             map[string]store.LeaseRef
	now              func() time.Time
	commitCalls      [][]store.CommitRequest
	loadCalls        int
	readDrainCalls   int
	stopForGapCalls  int
	stopForAgeCalls  int
	loadWinnersCalls int
	reapCalls        int
	closeCalls       int
	onCommit         func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool)
	onStopForGap     func(ctx context.Context, ref store.LeaseRef, ver, seq int64) (bool, time.Time, error, bool)
	onStopForAge     func(ctx context.Context, ref store.LeaseRef, ver int64) (bool, time.Time, error, bool)
	onReadDrain      func(ctx context.Context, ref store.LeaseRef, cursor time.Time) ([]store.DrainRow, time.Time, error, bool)
}

func newMemStore() *memStore {
	return &memStore{
		leases: map[store.LeaseRef]*memLease{},
		byID:   map[string]store.LeaseRef{},
		now:    func() time.Time { return start.Add(time.Second) },
	}
}

func (m *memStore) addLease(l store.Lease) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if l.Expiry.IsZero() {
		l.Expiry = start.Add(time.Hour)
	}
	l.Region = cmp.Or(l.Region, "us-central1")
	m.leases[l.Ref] = &memLease{
		lease:  l,
		holds:  map[string]store.HoldRow{},
		chunks: map[int64]store.Chunk{},
	}
	m.byID[l.Ref.LeaseID] = l.Ref
}

func (m *memStore) addDrain(ref store.LeaseRef, rows ...store.DrainRow) {
	m.mu.Lock()
	defer m.mu.Unlock()
	ml := m.leases[ref]
	for _, r := range rows {
		if r.CommitTS.IsZero() {
			r.CommitTS = m.now().Add(time.Duration(len(ml.drain)+1) * time.Millisecond)
		}
		ml.drain = append(ml.drain, r)
	}
}

func (m *memStore) getCommits() [][]store.CommitRequest {
	m.mu.Lock()
	defer m.mu.Unlock()
	return slices.Clone(m.commitCalls)
}

func (m *memStore) getLoadCalls() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.loadCalls
}

func (m *memStore) getReadDrainCalls() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.readDrainCalls
}

func (m *memStore) getStopForGapCalls() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.stopForGapCalls
}

func (m *memStore) getStopForAgeCalls() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.stopForAgeCalls
}

func (m *memStore) snapshot(ref store.LeaseRef) (store.Lease, []store.Pack, []store.MoneyOp, []store.Chunk) {
	m.mu.Lock()
	defer m.mu.Unlock()
	ml := m.leases[ref]
	if ml == nil {
		return store.Lease{}, nil, nil, nil
	}
	chunks := make([]store.Chunk, 0, len(ml.chunks))
	for _, c := range ml.chunks {
		chunks = append(chunks, c)
	}
	slices.SortFunc(chunks, func(a, b store.Chunk) int {
		if a.Seq < b.Seq {
			return -1
		}
		if a.Seq > b.Seq {
			return 1
		}
		return 0
	})
	return ml.lease, slices.Clone(ml.packs), slices.Clone(ml.money), chunks
}

func (m *memStore) FindLease(_ context.Context, leaseID string) (store.LeaseRef, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	ref, ok := m.byID[leaseID]
	if !ok {
		return store.LeaseRef{}, store.ErrNoLease
	}
	return ref, nil
}

func (m *memStore) Load(_ context.Context, ref store.LeaseRef) (store.Loaded, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.loadCalls++
	ml, ok := m.leases[ref]
	if !ok {
		return store.Loaded{}, store.ErrNoLease
	}
	out := store.Loaded{Lease: ml.lease}
	for _, h := range ml.holds {
		out.Holds = append(out.Holds, h)
	}
	for _, c := range ml.chunks {
		out.Chunks = append(out.Chunks, c)
	}
	if ml.lease.State == "draining" {
		out.Packs = slices.Clone(ml.packs)
	}
	return out, nil
}

func (m *memStore) ReadLease(_ context.Context, ref store.LeaseRef) (store.Lease, time.Time, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	ml, ok := m.leases[ref]
	if !ok {
		return store.Lease{}, time.Time{}, store.ErrNoLease
	}
	return ml.lease, m.now(), nil
}

func (m *memStore) LoadWinners(_ context.Context, ref store.LeaseRef) ([]store.Pack, time.Time, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.loadWinnersCalls++
	ml, ok := m.leases[ref]
	if !ok {
		return nil, time.Time{}, store.ErrNoLease
	}
	return slices.Clone(ml.packs), m.now(), nil
}

func (m *memStore) applyCommitLocked(reqs []store.CommitRequest) ([]store.CommitResult, time.Time) {
	ts := m.now().UTC()
	out := make([]store.CommitResult, len(reqs))
	for i, r := range reqs {
		res := store.CommitResult{Ref: r.Ref}
		ml, ok := m.leases[r.Ref]
		if !ok {
			res.Refused = store.RefusedClosed
			out[i] = res
			continue
		}
		switch {
		case ml.lease.CommitVersion != r.ReadVersion:
			res.Refused = store.RefusedVersion
		case ml.lease.State == "closed":
			res.Refused = store.RefusedClosed
		case ml.lease.GapSeq.Valid:
			res.Refused = store.RefusedGap
		case ml.lease.BoundarySeq.Valid && ml.lease.BoundarySeq.Int64 != r.AppliedSeq:
			res.Refused = store.RefusedBoundary
		case !ml.lease.BoundarySeq.Valid && ml.tooOld:
			res.Refused = store.RefusedTooOld
		}
		if res.Refused != "" {
			out[i] = res
			continue
		}
		ml.lease.CommitVersion++
		ml.lease.AppliedSeq = r.AppliedSeq
		ml.lease.LastTick = r.LastTick
		ml.lease.AuditOsum = r.AuditOsum
		if r.Boundary != nil && !ml.lease.BoundarySeq.Valid {
			ml.lease.BoundarySeq = spanner.NullInt64{Int64: r.Boundary.S, Valid: true}
			ml.lease.BoundaryPublishTime = spanner.NullTime{Time: r.Boundary.T, Valid: true}
		}
		if r.HoldsListedSeq != nil {
			ml.lease.HoldsListedSeq = spanner.NullInt64{Int64: *r.HoldsListedSeq, Valid: true}
		}
		if r.AuditFault != nil && !ml.lease.AuditFaultSeq.Valid {
			ml.lease.AuditFaultSeq = spanner.NullInt64{Int64: *r.AuditFault, Valid: true}
			ml.lease.Revoked = true
			res.AuditFault = r.AuditFault
		}
		for _, op := range r.Money {
			if op.Book && !op.Check && op.ShortfallTotal > ml.lease.ShortfallTotal {
				ml.lease.ShortfallTotal = op.ShortfallTotal
			}
		}
		ml.money = append(ml.money, r.Money...)
		for _, h := range r.PutHolds {
			ml.holds[h.AuthorizationID] = h
		}
		for _, w := range r.Winners {
			delete(ml.holds, w.AuthorizationID)
		}
		if r.DropChunks {
			ml.chunks = map[int64]store.Chunk{}
		}
		for _, c := range r.PutChunks {
			ml.chunks[c.Seq] = c
		}
		if len(r.Winners) > 0 {
			ml.packs = append(ml.packs, store.Pack{CommitVersion: ml.lease.CommitVersion, Winners: slices.Clone(r.Winners)})
		}
		res.NewVersion = ml.lease.CommitVersion
		res.State = ml.lease.State
		out[i] = res
	}
	return out, ts
}

func (m *memStore) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	m.mu.Lock()
	m.commitCalls = append(m.commitCalls, slices.Clone(reqs))
	hook := m.onCommit
	m.mu.Unlock()
	if hook != nil {
		if res, ts, err, handled := hook(ctx, reqs); handled {
			return res, ts, err
		}
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	res, ts := m.applyCommitLocked(reqs)
	return res, ts, nil
}

func (m *memStore) StopForGap(ctx context.Context, ref store.LeaseRef, ver, seq int64) (bool, time.Time, error) {
	m.mu.Lock()
	m.stopForGapCalls++
	hook := m.onStopForGap
	m.mu.Unlock()
	if hook != nil {
		if ok, ts, err, handled := hook(ctx, ref, ver, seq); handled {
			return ok, ts, err
		}
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	ml, ok := m.leases[ref]
	if !ok || ml.lease.CommitVersion != ver || ml.lease.GapSeq.Valid {
		return false, m.now(), nil
	}
	ml.lease.GapSeq = spanner.NullInt64{Int64: seq, Valid: true}
	return true, m.now(), nil
}

func (m *memStore) StopForAge(ctx context.Context, ref store.LeaseRef, ver int64) (bool, time.Time, error) {
	m.mu.Lock()
	m.stopForAgeCalls++
	hook := m.onStopForAge
	m.mu.Unlock()
	if hook != nil {
		if ok, ts, err, handled := hook(ctx, ref, ver); handled {
			return ok, ts, err
		}
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	ml, ok := m.leases[ref]
	if !ok || ml.lease.CommitVersion != ver || ml.lease.State == "closed" ||
		ml.lease.GapSeq.Valid || ml.lease.BoundarySeq.Valid || !ml.tooOld {
		return false, m.now(), nil
	}
	ml.lease.GapSeq = spanner.NullInt64{Int64: ml.lease.AppliedSeq + 1, Valid: true}
	return true, m.now(), nil
}

func (m *memStore) ReadDrainSince(ctx context.Context, ref store.LeaseRef, cursor time.Time) ([]store.DrainRow, time.Time, error) {
	m.mu.Lock()
	m.readDrainCalls++
	hook := m.onReadDrain
	m.mu.Unlock()
	if hook != nil {
		if rows, ts, err, handled := hook(ctx, ref, cursor); handled {
			return rows, ts, err
		}
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	ml, ok := m.leases[ref]
	if !ok {
		return nil, time.Time{}, store.ErrNoLease
	}
	var out []store.DrainRow
	read := cursor
	for _, r := range ml.drain {
		if r.CommitTS.After(cursor) {
			out = append(out, r)
		}
		if r.CommitTS.After(read) {
			read = r.CommitTS
		}
	}
	slices.SortFunc(out, func(a, b store.DrainRow) int {
		if c := a.CommitTS.Compare(b.CommitTS); c != 0 {
			return c
		}
		return strings.Compare(a.RecordID, b.RecordID)
	})
	if read.IsZero() {
		read = m.now()
	}
	return out, read, nil
}

func (m *memStore) Reap(context.Context, store.LeaseRef, int64, time.Time, store.ReapRow) (store.Refusal, time.Time, error) {
	m.mu.Lock()
	m.reapCalls++
	m.mu.Unlock()
	return "", m.now(), nil
}
func (m *memStore) CloseLease(context.Context, store.LeaseRef, int64, time.Time, time.Time) (store.CloseResult, error) {
	m.mu.Lock()
	m.closeCalls++
	m.mu.Unlock()
	return store.CloseResult{Refused: store.RefusedTooSoon}, nil
}
func (m *memStore) ScanUnretired(context.Context, store.LeaseRef, int) ([]store.LeaseRef, error) {
	return nil, nil
}
func (m *memStore) RetireLease(context.Context, store.LeaseRef) (store.RetireResult, error) {
	return store.RetireResult{}, nil
}

type lapsingDelivery struct {
	msgID    string
	attempt  int
	lease    string
	data     []byte
	at       time.Time
	lapsed   atomic.Bool
	acked    atomic.Int64
	lateAcks atomic.Int64
	onAck    func()
	onAnyAck func(*lapsingDelivery, bool)
}

func (d *lapsingDelivery) Lease() string        { return d.lease }
func (d *lapsingDelivery) Data() []byte         { return d.data }
func (d *lapsingDelivery) Published() time.Time { return d.at }
func (d *lapsingDelivery) Leave()               {}
func (d *lapsingDelivery) Ack() {
	if d.lapsed.Load() {
		d.lateAcks.Add(1)
		if d.onAnyAck != nil {
			d.onAnyAck(d, true)
		}
		return
	}
	d.acked.Add(1)
	if d.onAnyAck != nil {
		d.onAnyAck(d, false)
	}
	if d.onAck != nil {
		d.onAck()
	}
}

type redeliveringSource struct {
	mu        sync.Mutex
	msgs      map[string][]*lapsingDelivery
	ch        chan *lapsingDelivery
	closed    bool
	closeCh   chan struct{}
	onHandled func(*lapsingDelivery)
	onAnyAck  func(*lapsingDelivery, bool)
}

func newRedeliveringSource() *redeliveringSource {
	return &redeliveringSource{
		msgs:    map[string][]*lapsingDelivery{},
		ch:      make(chan *lapsingDelivery, 256),
		closeCh: make(chan struct{}),
	}
}

func (s *redeliveringSource) send(msgID, lease string, data []byte, at time.Time) *lapsingDelivery {
	s.mu.Lock()
	d := &lapsingDelivery{msgID: msgID, attempt: 1, lease: lease, data: data, at: at, onAnyAck: s.onAnyAck}
	s.msgs[msgID] = append(s.msgs[msgID], d)
	closed := s.closed
	s.mu.Unlock()
	if !closed {
		s.ch <- d
	}
	return d
}

func (s *redeliveringSource) lapse(msgID string) *lapsingDelivery {
	return s.lapseTo(msgID, s)
}

func (s *redeliveringSource) lapseTo(msgID string, dst *redeliveringSource) *lapsingDelivery {
	s.mu.Lock()
	list := s.msgs[msgID]
	last := list[len(list)-1]
	if last.acked.Load() > 0 {
		s.mu.Unlock()
		panic("redeliveringSource: lapsed already-acknowledged delivery " + msgID)
	}
	last.lapsed.Store(true)
	next := &lapsingDelivery{msgID: last.msgID, attempt: len(list) + 1, lease: last.lease, data: last.data, at: last.at}
	s.msgs[msgID] = append(list, next)
	s.mu.Unlock()
	dst.mu.Lock()
	next.onAnyAck = dst.onAnyAck
	closed := dst.closed
	dst.mu.Unlock()
	if !closed {
		dst.ch <- next
	}
	return next
}

func (s *redeliveringSource) stop() {
	s.mu.Lock()
	if !s.closed {
		s.closed = true
		close(s.closeCh)
	}
	s.mu.Unlock()
}

// returnsAtOnce is for a bubble: a Run whose source has returned ends with no
// time gone by.
func returnsAtOnce(t *testing.T, done <-chan error) {
	t.Helper()
	synctest.Wait()
	select {
	case err := <-done:
		if err != nil {
			t.Errorf("Run: %v", err)
		}
	default:
		t.Fatal("Run did not return as its source did")
	}
}

func (s *redeliveringSource) Receive(ctx context.Context, handle func(context.Context, Delivery)) error {
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-s.closeCh:
			return nil
		case d := <-s.ch:
			handle(ctx, d)
			if s.onHandled != nil {
				s.onHandled(d)
			}
		}
	}
}

func TestRuntimeConfigBudgetBounds(t *testing.T) {
	base := func() Config {
		return Config{
			Store: &blocking{}, Region: "us-central1", CommitEvery: time.Hour, MaxBatch: 1, Retry: time.Millisecond,
			MaxLife: time.Minute, Records: &fakeRecords{}, Wait: time.Second,
		}
	}
	rt, err := New(base())
	if err != nil {
		t.Fatal(err)
	}
	if rt.cfg.maxPackBytes != store.MaxPackBytes || rt.cfg.maxPackCellBytes != store.MaxPackCellBytes ||
		rt.cfg.maxCommitBytes != store.MaxCommitBytes || rt.cfg.maxCommitMutations != store.MaxCommitMutations {
		t.Fatalf("defaults mismatch: %+v", rt.cfg)
	}
	bads := []func(*Config){
		func(c *Config) { c.Region = "" },
		func(c *Config) { c.maxPackBytes = -1 },
		func(c *Config) { c.maxPackBytes = store.MaxPackBytes + 1 },
		func(c *Config) { c.maxPackCellBytes = -1 },
		func(c *Config) { c.maxPackCellBytes = store.MaxPackCellBytes + 1 },
		func(c *Config) { c.maxPackCellBytes = 500 }, // default maxPackBytes (4 MiB) > 500
		func(c *Config) { c.maxPackBytes = 600; c.maxPackCellBytes = 500 },
		func(c *Config) { c.maxCommitBytes = -1 },
		func(c *Config) { c.maxCommitBytes = store.MaxCommitBytes + 1 },
		func(c *Config) { c.maxCommitMutations = -1 },
		func(c *Config) { c.maxCommitMutations = store.MaxCommitMutations + 1 },
	}
	for i, fn := range bads {
		cfg := base()
		fn(&cfg)
		if _, err := New(cfg); err == nil {
			t.Errorf("case %d: expected New error", i)
		}
	}
}

func TestUnderestimateAlertsShapesAndTallyLine(t *testing.T) {
	db, s := newFakeAuditorStore(t)
	ts := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
	r := store.LeaseRef{Workspace: "ws-secret-1", LeaseID: "lease-u1"}
	addFakeLease(db, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000},
		[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)

	var nextStats *spannerpb.CommitResponse_CommitStats
	var dropSink, dupSink bool
	corruptIdx := -1
	var wrapCalls int
	db.onCommit = func(call int, req *spannerpb.CommitRequest) (*spannerpb.CommitResponse, error) {
		return &spannerpb.CommitResponse{
			CommitTimestamp: timestamppb.New(ts),
			CommitStats:     nextStats,
		}, nil
	}
	wrap := &funcStore{
		Store: s,
		commit: func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
			wrapCalls++
			if dropSink {
				ctx = store.WithCommitStatSink(ctx, nil)
			}
			res, cts, err := s.Commit(ctx, reqs)
			if dupSink && err == nil {
				_, _, _ = s.Commit(ctx, reqs)
			}
			if corruptIdx >= 0 && err == nil && corruptIdx < len(res) {
				res[corruptIdx].State = "bogus"
			}
			return res, cts, err
		},
	}

	runOne := func(t *testing.T, rt *Runtime, recs ...record.Record) {
		t.Helper()
		h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, recs...)
		accountPending(rt, h)
		rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
			func(h *held) int { return h.applied })
	}

	// (1) Nil CommitStats -> no underestimate alert, stats_nil == 1, est_bytes/est_mut recorded.
	clock := &fakeClock{t: ts}
	rt, alerts, alertsMu := newOfflineRuntime(t, wrap, clock)
	rt.InitTally(ts.Add(-10 * time.Second))
	nextStats = nil
	runOne(t, rt, refund(1, "a1"))
	tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 50, false)
	if tl.StatsNil != 1 || tl.StatsCallbacks != 1 || tl.Underestimates != 0 || tl.EstBytesSum <= 0 || tl.EstMutSum <= 0 || tl.Successes != 1 {
		t.Fatalf("nil stats tally = %+v", tl)
	}
	alertsMu.Lock()
	if len(*alerts) != 0 {
		t.Fatalf("unexpected alert on nil stats: %+v", *alerts)
	}
	alertsMu.Unlock()

	// (2) Missing callback -> no alert, stats_missing_callbacks == 1, stats_nil == 0.
	ts = ts.Add(time.Minute)
	dropSink = true
	nextStats = &spannerpb.CommitResponse_CommitStats{MutationCount: 999999}
	runOne(t, rt, refund(1, "a1"))
	dropSink = false
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.StatsMissingCallbacks != 1 || tl.StatsCallbacks != 0 || tl.StatsNil != 0 || tl.Successes != 1 {
		t.Fatalf("missing callback tally = %+v", tl)
	}
	alertsMu.Lock()
	if len(*alerts) != 0 {
		t.Fatalf("unexpected alert on missing callback: %+v", *alerts)
	}
	alertsMu.Unlock()

	// (3) Duplicate callback -> stats_callbacks == 2, successes == 1.
	ts = ts.Add(time.Minute)
	dupSink = true
	nextStats = &spannerpb.CommitResponse_CommitStats{MutationCount: 39}
	runOne(t, rt, refund(1, "a1"))
	dupSink = false
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.StatsCallbacks != 2 || tl.Successes != 1 {
		t.Fatalf("dup callback tally = %+v", tl)
	}

	// (4) Exact equality ActualMutations == EstMutations -> no alert, underestimates == 0.
	ts = ts.Add(time.Minute)
	hEq, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a1"))
	accountPending(rt, hEq)
	est := hEq.lease.Request().WriteMutations()
	nextStats = &spannerpb.CommitResponse_CommitStats{MutationCount: int64(est)}
	rt.runCommit(context.Background(), []*held{hEq}, []store.CommitRequest{hEq.lease.Request()},
		func(h *held) int { return h.applied })
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.Underestimates != 0 || tl.ActualMutMax != int64(est) {
		t.Fatalf("exact equality tally = %+v", tl)
	}
	alertsMu.Lock()
	if len(*alerts) != 0 {
		t.Fatalf("unexpected alert on exact equality: %+v", *alerts)
	}
	alertsMu.Unlock()

	// (5) Underestimate ActualMutations > EstMutations -> alert with counts, no workspace ID.
	ts = ts.Add(time.Minute)
	nextStats = &spannerpb.CommitResponse_CommitStats{MutationCount: int64(est) + 7}
	runOne(t, rt, refund(1, "a1"))
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.Underestimates != 1 || tl.ActualMutMax != int64(est)+7 {
		t.Fatalf("underestimate tally = %+v", tl)
	}
	alertsMu.Lock()
	if len(*alerts) != 1 || (*alerts)[0].what != AlertCommitMutationUnderestimate ||
		(*alerts)[0].subject != fmt.Sprintf("lease=%s committed=1 estimated=%d actual=%d", r.LeaseID, est, est+7) ||
		strings.Contains((*alerts)[0].subject, "ws-secret") {
		t.Fatalf("underestimate alert = %+v", *alerts)
	}
	*alerts = nil
	alertsMu.Unlock()

	// (6) Underestimate when Committed == 0 (wholly refused) with ActualMutations > 0.
	ts = ts.Add(time.Minute)
	addFakeLease(db, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000, CommitVersion: 5},
		[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
	nextStats = &spannerpb.CommitResponse_CommitStats{MutationCount: 3}
	runOne(t, rt, refund(1, "a1"))
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.Refusals != 1 || tl.Underestimates != 1 {
		t.Fatalf("wholly refused underestimate tally = %+v", tl)
	}
	alertsMu.Lock()
	if len(*alerts) != 1 || (*alerts)[0].what != AlertCommitMutationUnderestimate ||
		(*alerts)[0].subject != "lease= committed=0 estimated=0 actual=3" {
		t.Fatalf("wholly refused underestimate alert = %+v", *alerts)
	}
	*alerts = nil
	alertsMu.Unlock()

	// (7) Mixed 2-lease batch: valid sibling commits and acks while malformed sibling drops,
	// no solo fanout occurs, and underestimate still alerts when valid CommitStat arrived.
	ts = ts.Add(time.Minute)
	rSib := store.LeaseRef{Workspace: "ws-secret-sib", LeaseID: "lease-u1-sib"}
	addFakeLease(db, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000, CommitVersion: 0},
		[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
	addFakeLease(db, rSib, store.Lease{State: "open", Allocation: 1000, Granted: 1000, CommitVersion: 0},
		[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
	hOk, dOk := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a1"))
	hBad, dBad := makeHeldLease(t, rSib, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "b1"))
	accountPending(rt, hOk, hBad)
	reqOk, reqBad := hOk.lease.Request(), hBad.lease.Request()
	estPair := reqOk.WriteMutations() + reqBad.WriteMutations()
	corruptIdx = 1
	wrapCalls = 0
	nextStats = &spannerpb.CommitResponse_CommitStats{MutationCount: int64(estPair) + 9}
	hOk.mu.Lock()
	hBad.mu.Lock()
	inv := rt.commit(context.Background(), []*held{hOk, hBad}, []store.CommitRequest{reqOk, reqBad})
	hOk.mu.Unlock()
	hBad.mu.Unlock()
	corruptIdx = -1
	if inv != 1 || wrapCalls != 1 {
		t.Fatalf("malformed sibling triggered fanout: inv=%d calls=%d", inv, wrapCalls)
	}
	if hOk.lease == nil || hOk.lease.version != 1 || dOk[0].acked() != 1 || hOk.quarantined {
		t.Fatalf("valid sibling not preserved: lease=%v ack=%d q=%v", hOk.lease, dOk[0].acked(), hOk.quarantined)
	}
	if hBad.lease != nil || dBad[0].acked() != 0 || hBad.quarantined {
		t.Fatalf("malformed sibling not cleanly dropped: lease=%v ack=%d q=%v", hBad.lease, dBad[0].acked(), hBad.quarantined)
	}
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.AcceptedEntries != 2 || tl.CommittedLeases != 1 || tl.Refusals != 0 || tl.Malformed != 1 ||
		tl.Failures != 1 || !reflect.DeepEqual(tl.FailureClasses, map[string]int64{"malformed": 1}) ||
		tl.Successes != 0 || tl.StatsCallbacks != 0 || tl.Underestimates != 0 {
		t.Fatalf("malformed sibling tally = %+v", tl)
	}
	alertsMu.Lock()
	wantSub := fmt.Sprintf("lease=%s committed=2 estimated=%d actual=%d", r.LeaseID, estPair, estPair+9)
	if len(*alerts) != 1 || (*alerts)[0].what != AlertCommitMutationUnderestimate ||
		(*alerts)[0].subject != wantSub || strings.Contains((*alerts)[0].subject, "ws-secret") {
		t.Fatalf("malformed sibling underestimate alert = %+v, want %q", *alerts, wantSub)
	}
	*alerts = nil
	alertsMu.Unlock()

	// (8) Shape classification: MaxManifestHolds 99 vs 100 (final ckpt 0), ChargedWinners 0 vs 1, ExecutedReturns 4 vs 5.
	makeManifest := func(n int) []record.Record {
		hh := make([]record.HeldHold, n)
		for i := range n {
			hh[i] = record.HeldHold{Auth: fmt.Sprintf("m%03d", i), Estimate: 1, Deadline: deadline, Boot: boot}
		}
		return []record.Record{chunkRec(1, hh...), manifestRec(2, digestOf(t, hh...), 1)}
	}
	nextStats = nil // also verifies shapes record even when CommitStats == nil
	ts = ts.Add(time.Minute)
	runOne(t, rt, makeManifest(99)...)
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.ShapeManifest100 != 0 {
		t.Fatalf("99 holds: ShapeManifest100 = %d, want 0", tl.ShapeManifest100)
	}
	ts = ts.Add(time.Minute)
	runOne(t, rt, makeManifest(100)...)
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.ShapeManifest100 != 1 {
		t.Fatalf("100 holds: ShapeManifest100 = %d, want 1", tl.ShapeManifest100)
	}
	ts = ts.Add(time.Minute)
	runOne(t, rt, ckpt(1, record.CheckpointOf{Final: true, KeyStatus: 7}))
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.ShapeManifest100 != 0 {
		t.Fatalf("final ckpt 0 holds: ShapeManifest100 = %d, want 0", tl.ShapeManifest100)
	}
	ts = ts.Add(time.Minute)
	runOne(t, rt, settle(1, "c0", 0, 0))
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.ShapeChargedAccounting != 0 {
		t.Fatalf("charge 0: ShapeChargedAccounting = %d, want 0", tl.ShapeChargedAccounting)
	}
	ts = ts.Add(time.Minute)
	runOne(t, rt, settle(1, "c1", 1, 0))
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.ShapeChargedAccounting != 1 {
		t.Fatalf("charge 1: ShapeChargedAccounting = %d, want 1", tl.ShapeChargedAccounting)
	}
	// 4 vs 5 executed returns summed across 2 accepted leases.
	r2 := store.LeaseRef{Workspace: "ws-secret-2", LeaseID: "lease-u2"}
	addFakeLease(db, r2, store.Lease{State: "open", Allocation: 1000, Granted: 1000},
		[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
	runReturns := func(n1, n2 int) Tally {
		ts = ts.Add(time.Minute)
		var recs1, recs2 []record.Record
		for i := range n1 {
			recs1 = append(recs1, ckpt(int64(i+1), record.CheckpointOf{Return: 1, KeyStatus: 7}))
		}
		for i := range n2 {
			recs2 = append(recs2, ckpt(int64(i+1), record.CheckpointOf{Return: 1, KeyStatus: 7}))
		}
		h1, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, recs1...)
		h2, _ := makeHeldLease(t, r2, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, recs2...)
		accountPending(rt, h1, h2)
		rt.runCommit(context.Background(), []*held{h1, h2},
			[]store.CommitRequest{h1.lease.Request(), h2.lease.Request()},
			func(h *held) int { return h.applied })
		return rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	}
	if tl := runReturns(2, 2); tl.ShapeReturnHeavy != 0 {
		t.Fatalf("4 returns: ShapeReturnHeavy = %d, want 0", tl.ShapeReturnHeavy)
	}
	if tl := runReturns(2, 3); tl.ShapeReturnHeavy != 1 {
		t.Fatalf("5 returns: ShapeReturnHeavy = %d, want 1", tl.ShapeReturnHeavy)
	}

	// (9) Tally.Line() quiet and active 34-field exact format, plus clamping at math.MaxInt64.
	quiet := Tally{WindowEnd: time.Date(2026, 12, 16, 1, 1, 0, 0, time.UTC), PeriodSeconds: 60, Rounds: 60}
	qLine := quiet.Line()
	if !strings.HasPrefix(qLine, "fastpath auditor: window_end=2026-12-16T01:01:00Z period_s=60 rounds=60 attempts=0 ") ||
		!strings.Contains(qLine, " failure_classes=none ") {
		t.Fatalf("quiet line = %q", qLine)
	}
	parsedQ, err := parseTallyLine(qLine)
	if err != nil || parsedQ.Rounds != 60 || parsedQ.PeriodSeconds != 60 {
		t.Fatalf("parse quiet line: %+v %v", parsedQ, err)
	}
	active := Tally{
		WindowEnd:              time.Date(2026, 12, 16, 1, 2, 0, 0, time.UTC),
		PeriodSeconds:          60,
		Rounds:                 12,
		Attempts:               8,
		Successes:              2,
		Failures:               5,
		Skipped:                1,
		FailureClasses:         map[string]int64{"malformed": 1, "DeadlineExceeded": 2, "local": 1, "InvalidArgument": 1},
		StatsCallbacks:         2,
		StatsMissingCallbacks:  0,
		StatsNil:               0,
		Underestimates:         1,
		LateAttempts:           1,
		LateTotal:              3,
		InFlight:               2,
		AcceptedEntries:        4,
		CommittedLeases:        2,
		Refusals:               1,
		Malformed:              1,
		PendingCount:           5,
		PendingBytes:           2048,
		OldestDeliveryAgeMs:    125,
		MaxBatch:               3,
		MaxBatchMs:             45,
		MaxRoundMs:             90,
		EstBytesSum:            satAdd64(math.MaxInt64-5, 100),
		EstBytesMax:            50000,
		EstMutSum:              1200,
		EstMutMax:              700,
		ActualMutSum:           1100,
		ActualMutMax:           650,
		ShapeManifest100:       1,
		ShapeChargedAccounting: 1,
		ShapeReturnHeavy:       1,
	}
	aLine := active.Line()
	if !strings.Contains(aLine, "failure_classes=DeadlineExceeded:2,InvalidArgument:1,local:1,malformed:1") {
		t.Fatalf("active failure_classes ordering: %q", aLine)
	}
	if strings.Contains(aLine, "ws-secret") || strings.Contains(aLine, "lease-") {
		t.Fatalf("active line leaked identifier: %q", aLine)
	}
	parsedA, err := parseTallyLine(aLine)
	if err != nil {
		t.Fatalf("parse active line: %v", err)
	}
	if parsedA.EstBytesSum != math.MaxInt64 || parsedA.LateTotal != 3 || parsedA.InFlight != 2 {
		t.Fatalf("parsed active = %+v", parsedA)
	}
}

func batchLeaseIDs(calls [][]store.CommitRequest) [][]string {
	out := make([][]string, len(calls))
	for i, call := range calls {
		ids := make([]string, len(call))
		for j, req := range call {
			ids[j] = req.Ref.LeaseID
		}
		out[i] = ids
	}
	return out
}

func measureOpenLease(t *testing.T, r store.LeaseRef, recs ...record.Record) (int, int) {
	t.Helper()
	h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, recs...)
	req := h.lease.Request()
	return req.WriteBytes(h.lease.packBytes()), req.WriteMutations()
}

func heldCommitCost(h *held) (int, int) {
	h.mu.Lock()
	defer h.mu.Unlock()
	req := h.lease.Request()
	return req.WriteBytes(h.lease.packBytes()), req.WriteMutations()
}

func TestBatching101LeaseOversizeSatAddAndBadSuffix(t *testing.T) {
	// (a) 101-lease regression: L000 splits strictly on bytes; the 100-lease suffix
	// L001..L100 (98 tiny refunds + two 250-hold manifests) fits maxCommitBytes and
	// splits strictly on maxCommitMutations between L099 and L100.
	ms := newMemStore()
	clock := &fakeClock{t: start}
	addOpen := func(id string, recs ...record.Record) (store.LeaseRef, []*fakeDelivery) {
		r := store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}
		ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
		var ds []*fakeDelivery
		for _, rec := range recs {
			ds = append(ds, on(t, r, rec))
		}
		return r, ds
	}
	const manifestHolds = 250
	hh250 := make([]record.HeldHold, manifestHolds)
	wantManifestAuths := make([]string, manifestHolds)
	for i := range manifestHolds {
		auth := fmt.Sprintf("h%03d", i)
		hh250[i] = record.HeldHold{Auth: auth, Estimate: 1, Deadline: deadline, Boot: boot}
		wantManifestAuths[i] = auth
	}
	dMan := digestOf(t, hh250...)

	var suffix98Bytes, tiny1Bytes int
	for i := 1; i <= 98; i++ {
		id := fmt.Sprintf("L%03d", i)
		r := store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}
		b, _ := measureOpenLease(t, r, refund(1, "t"))
		if i == 1 {
			tiny1Bytes = b
		}
		suffix98Bytes += b
	}
	r99 := store.LeaseRef{Workspace: "ws-L099", LeaseID: "L099"}
	r100 := store.LeaseRef{Workspace: "ws-L100", LeaseID: "L100"}
	manRecs := []record.Record{chunkRec(1, hh250...), manifestRec(2, dMan, 1)}
	man99Bytes, man99Mut := measureOpenLease(t, r99, manRecs...)
	man100Bytes, man100Mut := measureOpenLease(t, r100, manRecs...)
	suffix100Bytes := suffix98Bytes + man99Bytes + man100Bytes

	r0 := store.LeaseRef{Workspace: "ws-L000", LeaseID: "L000"}
	bigHB := hb(1, "big", 1, 1)
	bigBaseBytes, _ := measureOpenLease(t, r0, bigHB)
	needBasis := suffix100Bytes + 1024 - bigBaseBytes
	if needBasis > 0 {
		bigHB.Basis = bytes.Repeat([]byte("b"), needBasis*3/4+3)
	}
	bigBytes, _ := measureOpenLease(t, r0, bigHB)

	maxB := bigBytes + tiny1Bytes - 1
	maxM := man99Mut + man100Mut - 1
	if maxB > store.MaxCommitBytes || maxM > store.MaxCommitMutations {
		t.Fatalf("scaled caps exceed store limits: maxB=%d/%d maxM=%d/%d",
			maxB, store.MaxCommitBytes, maxM, store.MaxCommitMutations)
	}

	rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
		c.MaxBatch = 100
		c.maxCommitBytes = maxB
		c.maxCommitMutations = maxM
	})
	var allDeliveries []*fakeDelivery
	_, ds0 := addOpen("L000", bigHB)
	allDeliveries = append(allDeliveries, ds0...)
	handleAll(rt, ds0...)
	for i := 1; i <= 98; i++ {
		_, ds := addOpen(fmt.Sprintf("L%03d", i), refund(1, "t"))
		allDeliveries = append(allDeliveries, ds...)
		handleAll(rt, ds...)
	}
	_, ds99 := addOpen("L099", manRecs...)
	_, ds100 := addOpen("L100", manRecs...)
	allDeliveries = append(allDeliveries, ds99...)
	allDeliveries = append(allDeliveries, ds100...)
	handleAll(rt, ds99...)
	handleAll(rt, ds100...)

	// Verify exact isolation preconditions directly on the live held leases before round().
	for i := 0; i <= 100; i++ {
		id := fmt.Sprintf("L%03d", i)
		h := rt.held(id)
		h.mu.Lock()
		dirty, paused := h.lease != nil && h.lease.Dirty(), h.paused
		h.mu.Unlock()
		if !dirty || paused {
			t.Fatalf("lease %s precondition: dirty=%v paused=%v, want true false", id, dirty, paused)
		}
	}
	gotBigB, gotBigM := heldCommitCost(rt.held("L000"))
	gotTiny1B, gotTiny1M := heldCommitCost(rt.held("L001"))
	var got98B, got98M int
	for i := 1; i <= 98; i++ {
		b, m := heldCommitCost(rt.held(fmt.Sprintf("L%03d", i)))
		got98B += b
		got98M += m
	}
	got99B, got99M := heldCommitCost(rt.held("L099"))
	got100B, got100M := heldCommitCost(rt.held("L100"))
	if gotBigB > maxB || gotBigM > maxM {
		t.Fatalf("L000 must fit alone: bytes=%d/%d mut=%d/%d", gotBigB, maxB, gotBigM, maxM)
	}
	if gotBigB+gotTiny1B <= maxB {
		t.Fatalf("L000+L001 must exceed maxB: %d+%d <= %d", gotBigB, gotTiny1B, maxB)
	}
	if gotBigM+gotTiny1M > maxM {
		t.Fatalf("L000+L001 must fit maxM: %d+%d > %d", gotBigM, gotTiny1M, maxM)
	}
	if gotBigM+got98M+got99M > maxM {
		t.Fatalf("L000..L099 must fit maxM so L000 splits strictly on bytes: %d > %d", gotBigM+got98M+got99M, maxM)
	}
	if got98B+got99B+got100B > maxB {
		t.Fatalf("L001..L100 suffix must fit maxB: %d > %d", got98B+got99B+got100B, maxB)
	}
	if got98M+got99M > maxM {
		t.Fatalf("L001..L099 must fit maxM: %d > %d", got98M+got99M, maxM)
	}
	if got98M+got99M+got100M <= maxM || got99M+got100M <= maxM {
		t.Fatalf("L001..L100 and L099+L100 must exceed maxM: suffix=%d pair=%d maxM=%d",
			got98M+got99M+got100M, got99M+got100M, maxM)
	}
	if got99B > maxB || got99M > maxM || got100B > maxB || got100M > maxM {
		t.Fatalf("manifests must fit individually: L099=(%d,%d) L100=(%d,%d) cap=(%d,%d)",
			got99B, got99M, got100B, got100M, maxB, maxM)
	}
	for i, d := range allDeliveries {
		if d.acked() != 0 {
			t.Fatalf("delivery %d acked before round", i)
		}
	}

	round(rt)
	calls := ms.getCommits()
	wantMid := make([]string, 99)
	for i := range 99 {
		wantMid[i] = fmt.Sprintf("L%03d", i+1)
	}
	wantBatches := [][]string{{"L000"}, wantMid, {"L100"}}
	if got := batchLeaseIDs(calls); !reflect.DeepEqual(got, wantBatches) {
		t.Fatalf("batch layout = %v, want 3 batches ([L000], [L001..L099], [L100])", got)
	}
	for _, mc := range []struct {
		id  string
		req store.CommitRequest
	}{
		{"L099", calls[1][98]},
		{"L100", calls[2][0]},
	} {
		if mc.req.Ref.LeaseID != mc.id || mc.req.HoldsListedSeq == nil || *mc.req.HoldsListedSeq != 2 ||
			len(mc.req.PutChunks) != 0 || len(mc.req.PutHolds) != manifestHolds {
			t.Fatalf("%s manifest header mismatch: id=%s listed=%v chunks=%d holds=%d",
				mc.id, mc.req.Ref.LeaseID, mc.req.HoldsListedSeq, len(mc.req.PutChunks), len(mc.req.PutHolds))
		}
		gotAuths := make([]string, len(mc.req.PutHolds))
		for i, hold := range mc.req.PutHolds {
			if !hold.Listed || hold.Estimate != 1 || !bytes.Equal(hold.Boot, boot) {
				t.Fatalf("%s hold %d unexpected: %+v", mc.id, i, hold)
			}
			gotAuths[i] = hold.AuthorizationID
		}
		if !slices.Equal(gotAuths, wantManifestAuths) {
			t.Fatalf("%s manifest auths mismatch", mc.id)
		}
	}
	if len(allDeliveries) != 103 {
		t.Fatalf("expected 103 deliveries, got %d", len(allDeliveries))
	}
	for i, d := range allDeliveries {
		if d.acked() != 1 {
			t.Fatalf("delivery %d acked = %d, want 1", i, d.acked())
		}
	}
	alertsMu.Lock()
	if len(*alerts) != 0 {
		t.Fatalf("unexpected alerts in 101-lease regression: %+v", *alerts)
	}
	alertsMu.Unlock()

	// (b1) Large PutChunks splits batches strictly on maxCommitBytes (not maxCommitMutations).
	msChunk := newMemStore()
	okCRef := store.LeaseRef{Workspace: "ws-okc", LeaseID: "A-ok"}
	chunkRef := store.LeaseRef{Workspace: "ws-chunk", LeaseID: "B-chunk"}
	chunkHolds := []record.HeldHold{{Auth: "ch1", Estimate: 10, Deadline: deadline, Boot: bytes.Repeat([]byte("c"), 16000)}}
	chunkRecord := chunkRec(1, chunkHolds...)
	okCB, okCM := measureOpenLease(t, okCRef, refund(1, "ok"))
	chCB, chCM := measureOpenLease(t, chunkRef, chunkRecord)
	chunkMaxB := chCB + okCB - 1
	chunkMaxM := okCM + chCM + 100
	if okCB > chunkMaxB || chCB > chunkMaxB || okCB+chCB <= chunkMaxB || okCM+chCM > chunkMaxM {
		t.Fatalf("PutChunks split precondition failed: ok=(%d,%d) ch=(%d,%d) cap=(%d,%d)",
			okCB, okCM, chCB, chCM, chunkMaxB, chunkMaxM)
	}
	msChunk.addLease(store.Lease{Ref: okCRef, State: "open", Allocation: 1000, Granted: 1000})
	msChunk.addLease(store.Lease{Ref: chunkRef, State: "open", Allocation: 1000, Granted: 1000})
	rtChunk, alertsChunk, _ := newOfflineRuntime(t, msChunk, clock, func(c *Config) {
		c.maxCommitBytes = chunkMaxB
		c.maxCommitMutations = chunkMaxM
	})
	dOkC := on(t, okCRef, refund(1, "ok"))
	dChC := on(t, chunkRef, chunkRecord)
	handleAll(rtChunk, dOkC, dChC)
	round(rtChunk)
	chCalls := msChunk.getCommits()
	if got := batchLeaseIDs(chCalls); !reflect.DeepEqual(got, [][]string{{"A-ok"}, {"B-chunk"}}) {
		t.Fatalf("PutChunks split batches = %v, want [[A-ok] [B-chunk]]", got)
	}
	wantChunkJSON := encoded(chunkHolds)
	if len(chCalls[1][0].PutChunks) != 1 || chCalls[1][0].PutChunks[0].Seq != 1 ||
		!bytes.Equal(chCalls[1][0].PutChunks[0].Holds, wantChunkJSON) {
		t.Fatalf("PutChunks payload mismatch: %+v", chCalls[1][0].PutChunks)
	}
	if dOkC.acked() != 1 || dChC.acked() != 1 || len(*alertsChunk) != 0 {
		t.Fatalf("PutChunks acks/alerts: ok=%d ch=%d alerts=%+v", dOkC.acked(), dChC.acked(), *alertsChunk)
	}

	// (b1m) Independent mutation-only batch split vs exact fit.
	for _, tc := range []struct {
		name      string
		delta     int
		wantCalls [][]string
	}{
		{"split at cap-1", -1, [][]string{{"A-m1"}, {"B-m2"}}},
		{"fit at exact cap", 0, [][]string{{"A-m1", "B-m2"}}},
	} {
		t.Run("mutation batch "+tc.name, func(t *testing.T) {
			msM := newMemStore()
			r1 := store.LeaseRef{Workspace: "ws-m1", LeaseID: "A-m1"}
			r2 := store.LeaseRef{Workspace: "ws-m2", LeaseID: "B-m2"}
			b1, m1 := measureOpenLease(t, r1, refund(1, "x"))
			b2, m2 := measureOpenLease(t, r2, refund(1, "y"))
			capM := m1 + m2 + tc.delta
			if b1+b2 > store.MaxCommitBytes || m1 > capM || m2 > capM {
				t.Fatalf("precondition failed: b=(%d,%d) m=(%d,%d) capM=%d", b1, b2, m1, m2, capM)
			}
			msM.addLease(store.Lease{Ref: r1, State: "open", Allocation: 1000, Granted: 1000})
			msM.addLease(store.Lease{Ref: r2, State: "open", Allocation: 1000, Granted: 1000})
			rtM, alertsM, _ := newOfflineRuntime(t, msM, clock, func(c *Config) {
				c.maxCommitBytes = store.MaxCommitBytes
				c.maxCommitMutations = capM
			})
			d1, d2 := on(t, r1, refund(1, "x")), on(t, r2, refund(1, "y"))
			handleAll(rtM, d1, d2)
			round(rtM)
			if got := batchLeaseIDs(msM.getCommits()); !reflect.DeepEqual(got, tc.wantCalls) {
				t.Fatalf("batches = %v, want %v", got, tc.wantCalls)
			}
			if d1.acked() != 1 || d2.acked() != 1 || len(*alertsM) != 0 {
				t.Fatalf("acks=[%d %d] alerts=%+v", d1.acked(), d2.acked(), *alertsM)
			}
		})
	}

	// (b2) Solo oversize (byte-only and mutation-only) isolates solo, fires AlertCommitTooLarge
	// once across retries, clears on a smaller commit, and re-fires on the next oversize.
	overHB := hb(1, "o", 1, 1)
	overHB.Basis = bytes.Repeat([]byte("x"), 20000)
	overHB2 := hb(3, "o2", 1, 1)
	overHB2.Basis = bytes.Repeat([]byte("y"), 20000)
	for _, tc := range []struct {
		name     string
		overRec1 record.Record
		overRec2 record.Record
		byteOnly bool
	}{
		{"byte-only", overHB, overHB2, true},
		{"mutation-only", settle(1, "s1", 1, 0), settle(3, "s2", 1, 0), false},
	} {
		t.Run("solo oversize "+tc.name, func(t *testing.T) {
			ms2 := newMemStore()
			okRef := store.LeaseRef{Workspace: "ws-ok", LeaseID: "A-ok"}
			overRef := store.LeaseRef{Workspace: "ws-over", LeaseID: "B-over"}
			okB, okM := measureOpenLease(t, okRef, refund(1, "ok"))
			ovB, ovM := measureOpenLease(t, overRef, tc.overRec1)
			capB, capM := store.MaxCommitBytes, store.MaxCommitMutations
			if tc.byteOnly {
				capB = ovB - 1
				if okB > capB || ovB <= capB || ovM > capM {
					t.Fatalf("byte-only precondition: ok=(%d,%d) ov=(%d,%d) cap=(%d,%d)", okB, okM, ovB, ovM, capB, capM)
				}
			} else {
				capM = ovM - 1
				if okM > capM || ovM <= capM || okB+ovB > capB {
					t.Fatalf("mutation-only precondition: ok=(%d,%d) ov=(%d,%d) cap=(%d,%d)", okB, okM, ovB, ovM, capB, capM)
				}
			}
			rt2, alerts2, alertsMu2 := newOfflineRuntime(t, ms2, clock, func(c *Config) {
				c.maxCommitBytes = capB
				c.maxCommitMutations = capM
			})
			ms2.addLease(store.Lease{Ref: overRef, State: "open", Allocation: 1000, Granted: 1000})
			ms2.addLease(store.Lease{Ref: okRef, State: "open", Allocation: 1000, Granted: 1000})
			dOk := on(t, okRef, refund(1, "ok"))
			dOver := on(t, overRef, tc.overRec1)
			handleAll(rt2, dOk, dOver)
			var failOver atomic.Bool
			failOver.Store(true)
			ms2.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if len(reqs) == 1 && reqs[0].Ref == overRef && failOver.Load() {
					return nil, time.Time{}, status.Error(codes.Unavailable, "retry"), true
				}
				return nil, time.Time{}, nil, false
			}
			round(rt2)
			if got := batchLeaseIDs(ms2.getCommits()); !reflect.DeepEqual(got, [][]string{{"A-ok"}, {"B-over"}}) {
				t.Fatalf("first round batches = %v, want [[A-ok] [B-over]]", got)
			}
			if dOk.acked() != 1 || dOver.acked() != 0 {
				t.Fatalf("after first round: ok=%d over=%d", dOk.acked(), dOver.acked())
			}
			round(rt2) // retry B-over still fails: alert must not repeat
			alertsMu2.Lock()
			if len(*alerts2) != 1 || (*alerts2)[0].what != AlertCommitTooLarge || (*alerts2)[0].subject != overRef.LeaseID {
				t.Fatalf("oversize alerts = %+v, want 1", *alerts2)
			}
			alertsMu2.Unlock()
			failOver.Store(false)
			round(rt2) // B-over succeeds: clears oversizeTold
			if dOver.acked() != 1 {
				t.Fatalf("B-over not acked after recovery")
			}
			handleAll(rt2, on(t, overRef, refund(2, "small")))
			round(rt2)
			dOver2 := on(t, overRef, tc.overRec2)
			handleAll(rt2, dOver2)
			round(rt2)
			if dOver2.acked() != 1 {
				t.Fatalf("second oversize not acked")
			}
			alertsMu2.Lock()
			if len(*alerts2) != 2 || (*alerts2)[1].what != AlertCommitTooLarge || (*alerts2)[1].subject != overRef.LeaseID {
				t.Fatalf("expected oversize alert to re-fire after clearing, got %+v", *alerts2)
			}
			alertsMu2.Unlock()
		})
	}

	// (b3) stopAtGap fires AlertCommitTooLarge independently on byte-only or mutation-only
	// oversize, and stays silent at exact equality on both axes.
	gapHB := hb(1, "gh", 1, 1)
	gapHB.Basis = bytes.Repeat([]byte("g"), 20000)
	for _, tc := range []struct {
		name      string
		rec       record.Record
		mode      string
		wantAlert bool
	}{
		{"byte-only oversize", gapHB, "byte", true},
		{"mutation-only oversize", settle(1, "gs", 1, 0), "mut", true},
		{"exact equality", settle(1, "ge", 1, 0), "exact", false},
	} {
		t.Run("stopAtGap "+tc.name, func(t *testing.T) {
			msG := newMemStore()
			gapRef := store.LeaseRef{Workspace: "ws-gap", LeaseID: "C-gap"}
			recB, recM := measureOpenLease(t, gapRef, tc.rec)
			capB, capM := store.MaxCommitBytes, store.MaxCommitMutations
			switch tc.mode {
			case "byte":
				capB = recB - 1
				if recB <= capB || recM > capM {
					t.Fatalf("byte precondition: (%d,%d) cap=(%d,%d)", recB, recM, capB, capM)
				}
			case "mut":
				capM = recM - 1
				if recB > capB || recM <= capM {
					t.Fatalf("mut precondition: (%d,%d) cap=(%d,%d)", recB, recM, capB, capM)
				}
			case "exact":
				capB, capM = recB, recM
			}
			msG.addLease(store.Lease{Ref: gapRef, State: "open", Allocation: 1000, Granted: 1000})
			rtG, alertsG, alertsMuG := newOfflineRuntime(t, msG, clock, func(c *Config) {
				c.maxCommitBytes = capB
				c.maxCommitMutations = capM
			})
			d1 := on(t, gapRef, tc.rec)
			dGap := on(t, gapRef, refund(3, "gap"))
			handleAll(rtG, d1, dGap)
			if d1.acked() != 1 || dGap.acked() != 1 || msG.stopForGapCalls != 1 {
				t.Fatalf("stopAtGap outcome: d1=%d dGap=%d stopForGap=%d", d1.acked(), dGap.acked(), msG.stopForGapCalls)
			}
			alertsMuG.Lock()
			overCount, gapCount := 0, 0
			for _, a := range *alertsG {
				if a.subject != gapRef.LeaseID {
					t.Fatalf("unexpected alert subject: %+v", a)
				}
				switch a.what {
				case AlertCommitTooLarge:
					overCount++
				case AlertGap:
					gapCount++
				}
			}
			alertsMuG.Unlock()
			wantOver := 0
			if tc.wantAlert {
				wantOver = 1
			}
			if overCount != wantOver || gapCount != 1 {
				t.Fatalf("alerts: over=%d (want %d) gap=%d (want 1)", overCount, wantOver, gapCount)
			}
		})
	}

	// (c) commitBudget (shared by commitAll and Lease.preflight) saturates both
	// byte and mutation totals via store.SatAdd so near-MaxInt sums cannot wrap
	// negative. In commitAll itself, req.WriteMutations() sums CommitRequest slice
	// lengths (largest multiplier is 33 per 56-byte return MoneyOp, so reaching
	// > math.MaxInt/2 on 64-bit requires ~1.40e17 elements), so commitAll is tested
	// directly with near-MaxInt bytes and at the exact default store.MaxCommitMutations
	// boundary (60,000 vs 60,001), while commitBudget proves near-MaxInt saturation
	// for both axes in wouldExceed and add.
	const half = math.MaxInt/2 + 10000
	if got := store.SatAdd(half, half); got != math.MaxInt {
		t.Fatalf("store.SatAdd overflow = %d, want math.MaxInt", got)
	}
	t.Run("commitBudget saturation", func(t *testing.T) {
		if !(commitBudget{mutations: half}).wouldExceed(0, half, math.MaxInt, math.MaxInt-1) {
			t.Fatal("mutation-only saturation did not exceed MaxInt-1")
		}
		if (commitBudget{mutations: half}).wouldExceed(0, half, math.MaxInt, math.MaxInt) {
			t.Fatal("mutation-only saturation exceeded MaxInt")
		}
		if !(commitBudget{bytes: half}).wouldExceed(half, 0, math.MaxInt-1, math.MaxInt) {
			t.Fatal("byte-only saturation did not exceed MaxInt-1")
		}
		if (commitBudget{bytes: half}).wouldExceed(half, 0, math.MaxInt, math.MaxInt) {
			t.Fatal("byte-only saturation exceeded MaxInt")
		}
		if (commitBudget{bytes: 5, mutations: 13}).wouldExceed(5, 7, 10, 20) {
			t.Fatal("exact non-overflow boundary reported exceed")
		}
		if !(commitBudget{bytes: 5, mutations: 13}).wouldExceed(6, 7, 10, 20) {
			t.Fatal("byte boundary +1 did not exceed")
		}
		if !(commitBudget{bytes: 5, mutations: 13}).wouldExceed(5, 8, 10, 20) {
			t.Fatal("mutation boundary +1 did not exceed")
		}
		var bm commitBudget
		bm.add(0, half)
		bm.add(0, half)
		if bm.bytes != 0 || bm.mutations != math.MaxInt {
			t.Fatalf("mutation add saturation = %+v, want {0 %d}", bm, math.MaxInt)
		}
		bm.add(0, 1)
		if bm.mutations != math.MaxInt || !bm.wouldExceed(0, 1, math.MaxInt, math.MaxInt-1) ||
			bm.wouldExceed(0, 0, math.MaxInt, math.MaxInt) {
			t.Fatalf("post-saturation mutation budget = %+v", bm)
		}
		var bb commitBudget
		bb.add(half, 0)
		bb.add(half, 0)
		if bb.bytes != math.MaxInt || bb.mutations != 0 {
			t.Fatalf("byte add saturation = %+v, want {%d 0}", bb, math.MaxInt)
		}
		bb.add(1, 0)
		if bb.bytes != math.MaxInt || !bb.wouldExceed(1, 0, math.MaxInt-1, math.MaxInt) {
			t.Fatalf("post-saturation byte budget = %+v", bb)
		}
	})
	for _, tc := range []struct {
		name      string
		maxB      int
		wantCalls [][]string
	}{
		{"split below MaxInt", math.MaxInt - 10, [][]string{{"S1"}, {"S2"}}},
		{"fit at MaxInt", math.MaxInt, [][]string{{"S1", "S2"}}},
	} {
		t.Run("commitAll byte saturation/"+tc.name, func(t *testing.T) {
			ms3 := newMemStore()
			rt3, alerts3, _ := newOfflineRuntime(t, ms3, clock)
			rt3.cfg.maxCommitBytes = tc.maxB
			rt3.cfg.maxCommitMutations = math.MaxInt
			var satDs []*fakeDelivery
			for _, id := range []string{"S1", "S2"} {
				r := store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}
				ms3.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
				h, ds := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a"))
				h.lease.wonBytes = half * 3 / 4
				req := h.lease.Request()
				if reqB := req.WriteBytes(h.lease.packBytes()); reqB <= math.MaxInt/2 || reqB > rt3.cfg.maxCommitBytes {
					t.Fatalf("unexpected reqB = %d", reqB)
				}
				if reqM := req.WriteMutations(); reqM > math.MaxInt/2 {
					t.Fatalf("unexpected reqM = %d", reqM)
				}
				rt3.leases[id] = h
				accountPending(rt3, h)
				satDs = append(satDs, ds...)
			}
			round(rt3)
			if got := batchLeaseIDs(ms3.getCommits()); !reflect.DeepEqual(got, tc.wantCalls) {
				t.Fatalf("SatAdd batch layout = %v, want %v", got, tc.wantCalls)
			}
			if !slices.Equal(acks(satDs...), []int{1, 1}) || len(*alerts3) != 0 {
				t.Fatalf("SatAdd acks=%v alerts=%+v", acks(satDs...), *alerts3)
			}
		})
	}
	t.Run("commitAll default MaxCommitMutations boundary", func(t *testing.T) {
		makeHolds := func(n int) []record.HeldHold {
			out := make([]record.HeldHold, n)
			for i := range n {
				out[i] = record.HeldHold{Auth: fmt.Sprintf("m%04d", i), Estimate: 1, Deadline: deadline, Boot: boot}
			}
			return out
		}
		hh1, hh2 := makeHolds(1664), makeHolds(1665)
		recs1 := []record.Record{chunkRec(1, hh1...), manifestRec(2, digestOf(t, hh1...), 1)}
		recs2Fit := []record.Record{
			chunkRec(1, hh2...),
			manifestRec(2, digestOf(t, hh2...), 1),
			refund(3, "extra-unknown-1"),
			refund(4, "extra-unknown-2"),
		}
		recs2Over := append(slices.Clone(recs2Fit), refund(5, "extra-unknown-3"))
		for _, tc := range []struct {
			name      string
			recs2     []record.Record
			wantSumM  int
			wantCalls [][]string
		}{
			{"exact 60000", recs2Fit, store.MaxCommitMutations, [][]string{{"M1", "M2"}}},
			{"over 60001", recs2Over, store.MaxCommitMutations + 1, [][]string{{"M1"}, {"M2"}}},
		} {
			t.Run(tc.name, func(t *testing.T) {
				msCap := newMemStore()
				rtCap, alertsCap, _ := newOfflineRuntime(t, msCap, clock)
				r1 := store.LeaseRef{Workspace: "ws-mcap1", LeaseID: "M1"}
				r2 := store.LeaseRef{Workspace: "ws-mcap2", LeaseID: "M2"}
				msCap.addLease(store.Lease{Ref: r1, State: "open", Allocation: 10000, Granted: 10000})
				msCap.addLease(store.Lease{Ref: r2, State: "open", Allocation: 10000, Granted: 10000})
				h1, ds1 := makeHeldLease(t, r1, store.Lease{State: "open", Allocation: 10000, Granted: 10000}, recs1...)
				h2, ds2 := makeHeldLease(t, r2, store.Lease{State: "open", Allocation: 10000, Granted: 10000}, tc.recs2...)
				b1, m1 := heldCommitCost(h1)
				b2, m2 := heldCommitCost(h2)
				if b1+b2 > store.MaxCommitBytes || m1+m2 != tc.wantSumM ||
					m1 > store.MaxCommitMutations || m2 > store.MaxCommitMutations {
					t.Fatalf("cap precondition: M1=(%d,%d) M2=(%d,%d) sumM=%d wantSumM=%d maxB=%d",
						b1, m1, b2, m2, m1+m2, tc.wantSumM, store.MaxCommitBytes)
				}
				rtCap.leases["M1"] = h1
				rtCap.leases["M2"] = h2
				accountPending(rtCap, h1)
				accountPending(rtCap, h2)
				round(rtCap)
				if got := batchLeaseIDs(msCap.getCommits()); !reflect.DeepEqual(got, tc.wantCalls) {
					t.Fatalf("batches = %v, want %v", got, tc.wantCalls)
				}
				for _, d := range append(ds1, ds2...) {
					if d.acked() != 1 {
						t.Fatalf("delivery %s not acked", d.lease)
					}
				}
				if len(*alertsCap) != 0 {
					t.Fatalf("unexpected alerts: %+v", *alertsCap)
				}
			})
		}
	})

	// (d) replay with all-bad trailing suffix sets h.applied == len(h.pending).
	ms4 := newMemStore()
	rt4, _, _ := newOfflineRuntime(t, ms4, clock)
	badRef := store.LeaseRef{Workspace: "ws-bad", LeaseID: "L-bad"}
	ms4.addLease(store.Lease{Ref: badRef, State: "open", Allocation: 1000, Granted: 1000})
	b1 := &fakeDelivery{lease: badRef.LeaseID, data: []byte("{not json"), at: start}
	b2 := &fakeDelivery{lease: badRef.LeaseID, data: []byte("{still bad"), at: start}
	handleAll(rt4, b1, b2)
	hBad := rt4.held(badRef.LeaseID)
	hBad.mu.Lock()
	applied, pend := hBad.applied, len(hBad.pending)
	hBad.mu.Unlock()
	if applied != pend || pend != 2 {
		t.Fatalf("all-bad suffix: applied=%d pending=%d, want 2/2", applied, pend)
	}
}

func TestFanoutQuarantineAndNonLocalFailures(t *testing.T) {
	clock := &fakeClock{t: time.Date(2026, 12, 16, 1, 0, 10, 0, time.UTC)}

	// (a)(i) Batch-shape primary-only store.LocalError -> fans out, all succeed, zero quarantine.
	ms := newMemStore()
	rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock)
	var ds []*fakeDelivery
	for _, id := range []string{"A1", "A2", "B"} {
		r := store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}
		ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
		d := on(t, r, refund(1, "x"))
		ds = append(ds, d)
		handleAll(rt, d)
	}
	ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		if len(reqs) > 1 {
			return nil, time.Time{}, store.LocalError{Err: errors.New("batch-shape")}, true
		}
		return nil, time.Time{}, nil, false
	}
	round(rt)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1, 1}) {
		t.Fatalf("batch-shape acks = %v, want [1 1 1]", got)
	}
	alertsMu.Lock()
	if len(*alerts) != 0 {
		t.Fatalf("batch-shape alerts = %+v, want none", *alerts)
	}
	alertsMu.Unlock()

	// (a)(ii), (b), (c) Recurring local/allow-listed errors on B, quarantine batching, and exit.
	localErrs := []struct {
		name string
		err  error
		code string
	}{
		{"InvalidArgument", status.Error(codes.InvalidArgument, "ws-secret bad"), "InvalidArgument"},
		{"FailedPrecondition", status.Error(codes.FailedPrecondition, "pre"), "FailedPrecondition"},
		{"OutOfRange", status.Error(codes.OutOfRange, "oor"), "OutOfRange"},
		{"LocalError bare", store.LocalError{Err: errors.New("ws-secret local")}, "local"},
		{"LocalError wrapped", fmt.Errorf("wrap: %w", store.LocalError{Err: errors.New("local")}), "local"},
	}
	for _, tc := range localErrs {
		t.Run(tc.name, func(t *testing.T) {
			ms := newMemStore()
			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock)
			refs := map[string]store.LeaseRef{}
			d1 := map[string]*fakeDelivery{}
			for _, id := range []string{"A1", "A2", "B", "C"} {
				r := store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}
				refs[id] = r
				ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
				d1[id] = on(t, r, refund(1, "x1"))
				handleAll(rt, d1[id])
			}
			var failB atomic.Bool
			failB.Store(true)
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if failB.Load() && slices.ContainsFunc(reqs, func(r store.CommitRequest) bool { return r.Ref.LeaseID == "B" }) {
					return nil, time.Time{}, tc.err, true
				}
				return nil, time.Time{}, nil, false
			}
			round(rt)
			for _, id := range []string{"A1", "A2", "C"} {
				if d1[id].acked() != 1 {
					t.Fatalf("%s not acked in same round", id)
				}
			}
			if d1["B"].acked() != 0 {
				t.Fatal("B should not be acked")
			}
			alertsMu.Lock()
			if len(*alerts) != 1 || (*alerts)[0].what != AlertLeaseQuarantined ||
				(*alerts)[0].subject != "lease=B code="+tc.code || strings.Contains((*alerts)[0].subject, "ws-secret") {
				t.Fatalf("alerts = %+v", *alerts)
			}
			alertsMu.Unlock()

			// (b) Quarantine batching across reload: [A1, A2] batch (len 2), [B] solo (1), [C] solo (1).
			ms.mu.Lock()
			ms.commitCalls = nil
			ms.mu.Unlock()
			for _, id := range []string{"A1", "A2", "C"} {
				handleAll(rt, on(t, refs[id], refund(2, "x2")))
			}
			round(rt)
			calls := ms.getCommits()
			if len(calls) != 3 || len(calls[0]) != 2 || len(calls[1]) != 1 || calls[1][0].Ref.LeaseID != "B" ||
				len(calls[2]) != 1 || calls[2][0].Ref.LeaseID != "C" {
				t.Fatalf("quarantine batching calls = %+v", calls)
			}
			alertsMu.Lock()
			if len(*alerts) != 1 {
				t.Fatalf("quarantine alert re-fired: %+v", *alerts)
			}
			alertsMu.Unlock()

			// (c) Repair B -> solo commit succeeds, leaves quarantine, rejoins batch with A1/A2, later fails alert again.
			failB.Store(false)
			round(rt)
			if d1["B"].acked() != 1 || rt.held("B").quarantined {
				t.Fatal("B did not leave quarantine after solo success")
			}
			ms.mu.Lock()
			ms.commitCalls = nil
			ms.mu.Unlock()
			handleAll(rt, on(t, refs["A1"], refund(3, "x3")), on(t, refs["A2"], refund(3, "x3")), on(t, refs["B"], refund(2, "x2")))
			round(rt)
			calls = ms.getCommits()
			if len(calls) != 1 || len(calls[0]) != 3 {
				t.Fatalf("rejoined batch calls = %+v, want 1 call of 3", calls)
			}
			failB.Store(true)
			handleAll(rt, on(t, refs["B"], refund(3, "x3")))
			round(rt)
			alertsMu.Lock()
			if len(*alerts) != 2 {
				t.Fatalf("expected alert to re-fire after re-entering quarantine, got %+v", *alerts)
			}
			alertsMu.Unlock()
		})
	}

	// (d) finish(B) clears quarantine; non-local error drops without fanout/quarantine;
	// solo fallback RefusedVersion/non-local does not quarantine; stopAtGap quarantines only on local.
	msNL := newMemStore()
	clockNL := &fakeClock{t: time.Date(2026, 12, 16, 1, 0, 10, 0, time.UTC)}
	rtNL, alertsNL, alertsMuNL := newOfflineRuntime(t, msNL, clockNL)
	rtNL.TakeTally(rtNL.InitTally(clockNL.now().Add(-10*time.Second)), clockNL.now().Add(time.Minute), 10, false)
	rA := store.LeaseRef{Workspace: "ws-a", LeaseID: "A"}
	rB := store.LeaseRef{Workspace: "ws-b", LeaseID: "B"}
	msNL.addLease(store.Lease{Ref: rA, State: "open", Allocation: 1000, Granted: 1000})
	msNL.addLease(store.Lease{Ref: rB, State: "open", Allocation: 1000, Granted: 1000})
	nonLocalList := []struct {
		err       error
		wantClass string
	}{
		{errors.New("plain"), "other"},
		{fmt.Errorf("wrap: %w", errors.New("plain")), "other"},
		{nilGRPCStatusErr{}, "other"},
		{fmt.Errorf("wrap: %w", nilGRPCStatusErr{}), "other"},
		{store.ErrCreditRowsIncomplete, "other"},
		{store.ErrCreditRowsChanged, "other"},
		{status.Error(codes.Aborted, "a"), "Aborted"},
		{status.Error(codes.Unavailable, "u"), "Unavailable"},
		{status.Error(codes.ResourceExhausted, "r"), "ResourceExhausted"},
		{status.Error(codes.DeadlineExceeded, "d"), "DeadlineExceeded"},
		{status.Error(codes.Canceled, "c"), "Canceled"},
		{status.Error(codes.Internal, "i"), "Internal"},
		{status.Error(codes.Unknown, "uk"), "Unknown"},
		{spanner.ToSpannerError(errors.New("uk2")), "Unknown"},
		{status.Error(codes.PermissionDenied, "p"), "PermissionDenied"},
		{status.Error(codes.Unauthenticated, "ua"), "Unauthenticated"},
		{status.Error(codes.NotFound, "nf"), "NotFound"},
		{status.Error(codes.AlreadyExists, "ae"), "AlreadyExists"},
		{status.Error(codes.DataLoss, "dl"), "DataLoss"},
		{status.Error(codes.Unimplemented, "ui"), "Unimplemented"},
		{okGRPCStatusErr{}, "OK"},
		{context.Canceled, "Canceled"},
		{context.DeadlineExceeded, "DeadlineExceeded"},
		{fmt.Errorf("wrap: %w", context.DeadlineExceeded), "DeadlineExceeded"},
		{spanner.ToSpannerError(context.Canceled), "Canceled"},
	}
	dNLA := on(t, rA, refund(1, "a"))
	dNLB := on(t, rB, refund(1, "b"))
	handleAll(rtNL, dNLA, dNLB)
	for i, tc := range nonLocalList {
		clockNL.advance(time.Minute)
		msNL.mu.Lock()
		msNL.commitCalls = nil
		msNL.mu.Unlock()
		msNL.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return nil, time.Time{}, tc.err, true
		}
		round(rtNL)
		if got := batchLeaseIDs(msNL.getCommits()); !reflect.DeepEqual(got, [][]string{{"A", "B"}}) {
			t.Fatalf("non-local %v batches = %v, want [[A B]]", tc.err, got)
		}
		if dNLA.acked() != 0 || dNLB.acked() != 0 {
			t.Fatalf("non-local %v acked deliveries: [%d %d]", tc.err, dNLA.acked(), dNLB.acked())
		}
		if rtNL.held("A").quarantined || rtNL.held("B").quarantined {
			t.Fatalf("non-local %v quarantined a lease", tc.err)
		}
		tl := rtNL.TakeTally(minuteEnd(clockNL.now()), clockNL.now().Add(time.Minute), 60, true)
		wantClasses := map[string]int64{tc.wantClass: 1}
		if tl.Attempts != 1 || tl.Failures != 1 || tl.Successes != 0 || tl.Skipped != 0 ||
			tl.AcceptedEntries != 0 || tl.Malformed != 0 || !reflect.DeepEqual(tl.FailureClasses, wantClasses) {
			t.Fatalf("non-local %v tally = %+v, want Failures=1 classes=%v", tc.err, tl, wantClasses)
		}
		rtNL.tallyMu.Lock()
		streak := rtNL.failStreak
		rtNL.tallyMu.Unlock()
		if streak != i+1 {
			t.Fatalf("non-local %v streak = %d, want %d", tc.err, streak, i+1)
		}
		alertsMuNL.Lock()
		gotAlerts := slices.Clone(*alertsNL)
		*alertsNL = nil
		alertsMuNL.Unlock()
		if i+1 < SustainedCommitFailurePeriods {
			if len(gotAlerts) != 0 {
				t.Fatalf("non-local %v alerts before threshold = %+v", tc.err, gotAlerts)
			}
		} else {
			wantSub := fmt.Sprintf("periods=%d classes=%s:1", i+1, tc.wantClass)
			if len(gotAlerts) != 1 || gotAlerts[0].what != AlertCommitFailuresRepeated || gotAlerts[0].subject != wantSub {
				t.Fatalf("non-local %v alerts = %+v, want %s (%q)", tc.err, gotAlerts, AlertCommitFailuresRepeated, wantSub)
			}
		}
	}
	// RefusedVersion or Unavailable during solo fallback does not quarantine.
	clockNL.advance(time.Minute)
	msNL.mu.Lock()
	msNL.commitCalls = nil
	msNL.mu.Unlock()
	msNL.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		if len(reqs) == 2 {
			return nil, time.Time{}, status.Error(codes.InvalidArgument, "primary"), true
		}
		if reqs[0].Ref == rA {
			return []store.CommitResult{{Ref: rA, Refused: store.RefusedVersion}}, clockNL.now(), nil, true
		}
		return nil, time.Time{}, status.Error(codes.Unavailable, "solo"), true
	}
	round(rtNL)
	if got := batchLeaseIDs(msNL.getCommits()); !reflect.DeepEqual(got, [][]string{{"A", "B"}, {"A"}, {"B"}}) {
		t.Fatalf("solo fallback batches = %v, want [[A B] [A] [B]]", got)
	}
	if rtNL.held("A").quarantined || rtNL.held("B").quarantined {
		t.Fatal("RefusedVersion/Unavailable during solo fallback quarantined a lease")
	}
	tlSF := rtNL.TakeTally(minuteEnd(clockNL.now()), clockNL.now().Add(time.Minute), 60, false)
	if tlSF.Attempts != 3 || tlSF.Successes != 1 || tlSF.Failures != 2 || tlSF.Refusals != 1 || tlSF.AcceptedEntries != 1 ||
		!reflect.DeepEqual(tlSF.FailureClasses, map[string]int64{"InvalidArgument": 1, "Unavailable": 1}) {
		t.Fatalf("solo fallback tally = %+v", tlSF)
	}
	// finish clears quarantine.
	hA := rtNL.held("A")
	hA.mu.Lock()
	hA.quarantined, hA.cellBlockedTold, hA.oversizeTold = true, true, true
	rtNL.finish(hA)
	if hA.quarantined || hA.cellBlockedTold || hA.oversizeTold {
		t.Fatal("finish did not clear quarantine flags")
	}
	hA.mu.Unlock()

	// Sustained non-local failure streak (AlertCommitFailuresRepeated) driven through the
	// real commit path, firing outside tallyMu.
	msS := newMemStore()
	cS := &fakeClock{t: time.Date(2026, 12, 16, 2, 0, 10, 0, time.UTC)}
	msS.now = cS.now
	var lockFreeDuringAlert bool
	var repAlerts []alertEntry
	var repMu sync.Mutex
	var rtS *Runtime
	rtS, err := New(Config{
		Store: msS, Region: "us-central1", Skew: 2 * time.Second, CommitEvery: time.Hour, MaxBatch: 10, Retry: time.Millisecond,
		ForgetAfter: time.Hour, Grace: time.Minute, MaxLife: 5 * time.Minute, Records: &fakeRecords{},
		Wait: time.Second, Clock: cS.now, calls: newInFlight(),
		Alert: func(subject, what string) {
			if what == AlertCommitFailuresRepeated {
				if rtS.tallyMu.TryLock() {
					lockFreeDuringAlert = true
					rtS.tallyMu.Unlock()
				}
				repMu.Lock()
				repAlerts = append(repAlerts, alertEntry{subject: subject, what: what})
				repMu.Unlock()
			}
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	rS := store.LeaseRef{Workspace: "ws-s", LeaseID: "LS"}
	msS.addLease(store.Lease{Ref: rS, State: "open", Allocation: 1000, Granted: 1000})
	tBase := time.Date(2026, 12, 16, 2, 1, 0, 0, time.UTC)
	rtS.InitTally(tBase.Add(-30 * time.Second))
	nextSeq := int64(1)
	commitOne := func(ctx context.Context, hook func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool)) {
		h := rtS.held(rS.LeaseID)
		h.mu.Lock()
		empty := len(h.pending) == 0
		if !empty && h.lease == nil {
			rtS.replay(context.Background(), h, 0)
		}
		h.mu.Unlock()
		if empty {
			handleAll(rtS, on(t, rS, refund(nextSeq, fmt.Sprintf("s%d", nextSeq))))
			nextSeq++
		}
		msS.mu.Lock()
		msS.onCommit = hook
		msS.mu.Unlock()
		rtS.commitAll(ctx)
		rtS.workers.Wait()
	}
	getStreak := func() int {
		rtS.tallyMu.Lock()
		defer rtS.tallyMu.Unlock()
		return rtS.failStreak
	}
	checkStreak := func(label string, wantStreak, wantAlerts int) {
		t.Helper()
		if got := getStreak(); got != wantStreak {
			t.Fatalf("%s: streak = %d, want %d", label, got, wantStreak)
		}
		repMu.Lock()
		n := len(repAlerts)
		repMu.Unlock()
		if n != wantAlerts {
			t.Fatalf("%s: repAlerts = %d, want %d (%+v)", label, n, wantAlerts, repAlerts)
		}
	}
	failWith := func(e error) func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		return func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return nil, time.Time{}, e, true
		}
	}
	succeedHook := func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		return nil, time.Time{}, nil, false
	}

	// Period 1: non-local failure (streak 1).
	commitOne(context.Background(), failWith(status.Error(codes.Unavailable, "down")))
	tlS := rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	if tlS.Failures != 1 || !reflect.DeepEqual(tlS.FailureClasses, map[string]int64{"Unavailable": 1}) {
		t.Fatalf("period 1 tally = %+v", tlS)
	}
	checkStreak("period 1", 1, 0)

	// Quiet period: streak preserved (1).
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	checkStreak("quiet", 1, 0)

	// Period with recordStreak=false: ignored (still 1).
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), failWith(status.Error(codes.Unavailable, "down")))
	rtS.TakeTally(tBase, tBase.Add(20*time.Second), 30, false)
	checkStreak("recordStreak=false", 1, 0)

	// Mixed period with success + malformed non-local (streak 2).
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), succeedHook)
	commitOne(context.Background(), func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		return []store.CommitResult{{Ref: rS, NewVersion: 2, State: "bogus"}}, cS.now(), nil, true
	})
	tlS = rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	if tlS.Successes != 1 || tlS.Failures != 1 || tlS.Malformed != 1 || !reflect.DeepEqual(tlS.FailureClasses, map[string]int64{"malformed": 1}) {
		t.Fatalf("mixed period tally = %+v", tlS)
	}
	checkStreak("mixed", 2, 0)

	// Shutdown-canceled failure (ctx.Err() != nil -> nonLocal=false): streak stays 2.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	cctx, ccancel := context.WithCancel(context.Background())
	commitOne(cctx, func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		ccancel()
		return nil, time.Time{}, context.Canceled, true
	})
	tlS = rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	if tlS.Failures != 1 || !reflect.DeepEqual(tlS.FailureClasses, map[string]int64{"Canceled": 1}) {
		t.Fatalf("canceled period tally = %+v", tlS)
	}
	checkStreak("canceled", 2, 0)

	// Request-local failure only (InvalidArgument): streak stays 2.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), failWith(status.Error(codes.InvalidArgument, "bad")))
	tlS = rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	if tlS.Failures != 1 || !reflect.DeepEqual(tlS.FailureClasses, map[string]int64{"InvalidArgument": 1}) {
		t.Fatalf("local period tally = %+v", tlS)
	}
	checkStreak("local-only", 2, 0)

	// Period 3 non-local: streak 3 -> alert fires outside tallyMu.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), failWith(status.Error(codes.DeadlineExceeded, "slow")))
	tlS = rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	if tlS.Failures != 1 || !reflect.DeepEqual(tlS.FailureClasses, map[string]int64{"DeadlineExceeded": 1}) {
		t.Fatalf("period 3 tally = %+v", tlS)
	}
	checkStreak("period 3", 3, 1)
	if repAlerts[0].subject != "periods=3 classes=DeadlineExceeded:1" || !lockFreeDuringAlert {
		t.Fatalf("repAlerts[0] = %+v, lockFree=%v", repAlerts[0], lockFreeDuringAlert)
	}

	// Period 4 non-local: alert continues firing.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), failWith(status.Error(codes.Unavailable, "still down")))
	rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	checkStreak("period 4", 4, 2)
	if repAlerts[1].subject != "periods=4 classes=Unavailable:1" {
		t.Fatalf("repAlerts[1] = %+v", repAlerts[1])
	}

	// Success-only period resets streak to 0.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), succeedHook)
	tlS = rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	if tlS.Successes != 1 || tlS.Failures != 0 {
		t.Fatalf("success period tally = %+v", tlS)
	}
	checkStreak("success reset", 0, 2)

	// FlushTally with a non-local failure does not advance streak.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), failWith(status.Error(codes.Unavailable, "flush fail")))
	rtS.FlushTally(tBase.Add(-time.Second), time.Date(2026, 12, 16, 2, 0, 30, 0, time.UTC))
	checkStreak("FlushTally", 0, 2)

	// Next non-local period advances streak to 1 with no new alert.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), failWith(status.Error(codes.Unavailable, "after reset")))
	rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	checkStreak("after reset", 1, 2)
}

func TestCellBlockedAndRestartExit(t *testing.T) {
	clock := &fakeClock{t: start}
	small := refund(1, "a1")
	big := refund(2, "a2")
	big.Boot = bytes.Repeat([]byte("z"), 400)
	probe := load(t, "open")
	cs, _ := probe.recordCost(small)
	cb, _ := probe.recordCost(big)
	cellCap := emptyPackBytes + cs.packBytes + 10
	if emptyPackBytes+cb.packBytes <= cellCap {
		t.Fatal("big winner must exceed cellCap")
	}

	// Owner path with valid prefix + already-quarantined transition -> pack_cell_limit alerts once.
	ms := newMemStore()
	r := store.LeaseRef{Workspace: "ws-cb", LeaseID: "L-cb"}
	ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
	rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
		c.maxPackBytes = cellCap
		c.maxPackCellBytes = cellCap
	})
	h := rt.held(r.LeaseID)
	h.mu.Lock()
	rt.quarantine(h, "InvalidArgument") // already quarantined
	h.mu.Unlock()
	d1 := on(t, r, small)
	d2 := on(t, r, big)
	handleAll(rt, d1, d2)
	if ms.stopForGapCalls != 0 {
		t.Fatalf("cellBlocked called StopForGap")
	}
	h.mu.Lock()
	if !h.cellBlocked || !h.paused || h.pending[1].bad || h.applied != 1 {
		t.Fatalf("owner cellBlocked state: cell=%v paused=%v bad=%v applied=%d",
			h.cellBlocked, h.paused, h.pending[1].bad, h.applied)
	}
	h.mu.Unlock()
	// Repeated dropLease retries of a failing prefix do not re-fire pack_cell_limit.
	var failPrefix atomic.Bool
	failPrefix.Store(true)
	ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		if failPrefix.CompareAndSwap(true, false) {
			return nil, time.Time{}, status.Error(codes.Unavailable, "retry"), true
		}
		return nil, time.Time{}, nil, false
	}
	round(rt) // fails prefix, drops lease, reloads & replays d1 + d2 (hits cellBlocked again without re-alerting)
	// Prefix lands solo and acks d1; d2 remains unacked; pack_cell_limit does not re-fire.
	round(rt)
	if d1.acked() != 1 || d2.acked() != 0 {
		t.Fatalf("after prefix commit: d1=%d d2=%d", d1.acked(), d2.acked())
	}
	round(rt) // clean round with paused lease does not ack d2 or re-alert
	if d2.acked() != 0 {
		t.Fatal("d2 acked while cellBlocked")
	}
	alertsMu.Lock()
	got := slices.Clone(*alerts)
	alertsMu.Unlock()
	if len(got) != 2 || got[1].subject != "lease=L-cb code=pack_cell_limit" {
		t.Fatalf("alerts = %+v, want InvalidArgument then single pack_cell_limit", got)
	}

	// Restart exit after repair (higher cell cap on fresh Runtime).
	rt2, alerts2, _ := newOfflineRuntime(t, ms, clock)
	d2b := on(t, r, big)
	handleAll(rt2, d2b)
	round(rt2)
	if d2b.acked() != 1 || rt2.held(r.LeaseID).quarantined || len(*alerts2) != 0 {
		t.Fatalf("owner restart after repair failed: ack=%d q=%v alerts=%+v",
			d2b.acked(), rt2.held(r.LeaseID).quarantined, *alerts2)
	}

	// Empty prefix owner path + restart exit after external closure.
	rEmpty := store.LeaseRef{Workspace: "ws-cbe", LeaseID: "L-cbe"}
	ms.addLease(store.Lease{Ref: rEmpty, State: "open", Allocation: 1000, Granted: 1000})
	bigFirst := refund(1, "a1")
	bigFirst.Boot = bytes.Repeat([]byte("z"), 400)
	de := on(t, rEmpty, bigFirst)
	handleAll(rt, de)
	ms.mu.Lock()
	ms.commitCalls = nil
	ms.mu.Unlock()
	round(rt)
	if de.acked() != 0 || len(ms.getCommits()) != 0 {
		t.Fatalf("empty prefix cellBlocked: ack=%d commits=%d", de.acked(), len(ms.getCommits()))
	}
	ms.mu.Lock()
	ms.leases[rEmpty].lease.State = "closed"
	ms.mu.Unlock()
	rt3, alerts3, _ := newOfflineRuntime(t, ms, clock)
	de2 := on(t, rEmpty, bigFirst)
	handleAll(rt3, de2)
	round(rt3)
	if de2.acked() != 1 || len(ms.getCommits()) != 0 || len(*alerts3) != 0 {
		t.Fatalf("restart after external close: ack=%d commits=%d alerts=%+v",
			de2.acked(), len(ms.getCommits()), *alerts3)
	}

	// Drain path (1): nonempty prefix + oversized drain row, repeated prefix failure and reload
	// without re-alerting, solo isolation beside a healthy sibling, exact persisted winners,
	// unchanged cursor, tick acks, suppressed reads, and restart after repair.
	dRowSmall := store.DrainRow{AuthorizationID: "d1", RecordID: "rd1", Kind: "refund", Estimate: 1, Money: []byte(`{}`), Cause: "c"}
	dRowBig := store.DrainRow{AuthorizationID: "d2", RecordID: "rd2", Kind: "refund", Estimate: 1, Money: bytes.Repeat([]byte("a"), 500), Cause: "c"}
	drainSmallLen := len(encoded(load(t, "draining").drainWinner(dRowSmall)))
	drainBigLen := len(encoded(load(t, "draining").drainWinner(dRowBig)))
	drainCellCap := emptyPackBytes + drainSmallLen + 10
	if emptyPackBytes+drainBigLen <= drainCellCap {
		t.Fatalf("big drain winner %d must exceed drainCellCap %d", emptyPackBytes+drainBigLen, drainCellCap)
	}
	msD := newMemStore()
	rD := store.LeaseRef{Workspace: "ws-cbd", LeaseID: "L-cbd"}
	rDSib := store.LeaseRef{Workspace: "ws-cbs", LeaseID: "A-cbs"}
	msD.addLease(store.Lease{
		Ref: rD, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
		FenceTime:   spanner.NullTime{Time: fence, Valid: true},
		BoundarySeq: spanner.NullInt64{Int64: 1, Valid: true},
	})
	msD.addLease(store.Lease{Ref: rDSib, State: "open", Allocation: 1000, Granted: 1000})
	msD.addDrain(rD, dRowSmall, dRowBig)
	rtD, alertsD, alertsMuD := newOfflineRuntime(t, msD, clock, func(c *Config) {
		c.maxPackBytes = drainCellCap
		c.maxPackCellBytes = drainCellCap
	})
	var failDrainPrefix atomic.Int32
	failDrainPrefix.Store(2)
	msD.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		if len(reqs) == 1 && reqs[0].Ref == rD && failDrainPrefix.Add(-1) >= 0 {
			return nil, time.Time{}, status.Error(codes.Unavailable, "prefix fail"), true
		}
		return nil, time.Time{}, nil, false
	}
	t1 := on(t, rD, tick(1, fence.Add(3*time.Second)))
	t2 := on(t, rD, tick(2, fence.Add(4*time.Second)))
	handleAll(rtD, t1, t2)
	if msD.getReadDrainCalls() != 1 {
		t.Fatalf("readDrainCalls = %d, want 1", msD.getReadDrainCalls())
	}
	hD := rtD.held(rD.LeaseID)
	hD.mu.Lock()
	if !hD.cellBlocked || !hD.drainPaused || !hD.quarantined || !hD.cursor.IsZero() {
		t.Fatalf("drain cellBlocked state: cell=%v drainPaused=%v q=%v cursor=%v",
			hD.cellBlocked, hD.drainPaused, hD.quarantined, hD.cursor)
	}
	hD.mu.Unlock()
	if t1.acked() != 0 || t2.acked() != 0 {
		t.Fatalf("ticks acked before prefix commit: [%d %d]", t1.acked(), t2.acked())
	}
	// Failure 1 -> dropLease and reload; ticks stay unacked until clean round; no pack persisted.
	round(rtD)
	if t1.acked() != 0 || t2.acked() != 0 || len(msD.leases[rD].packs) != 0 {
		t.Fatalf("after fail 1: t1=%d t2=%d packs=%d", t1.acked(), t2.acked(), len(msD.leases[rD].packs))
	}
	round(rtD) // clean round acks skipped t1, t2 once each
	if t1.acked() != 1 || t2.acked() != 1 {
		t.Fatalf("after fail 1 clean round: t1=%d t2=%d", t1.acked(), t2.acked())
	}
	// Failure 2 -> re-reads drain, hits cellBlocked again without re-alerting, fails and reloads again.
	t3 := on(t, rD, tick(3, fence.Add(5*time.Second)))
	handleAll(rtD, t3)
	if msD.getReadDrainCalls() != 2 {
		t.Fatalf("readDrainCalls = %d, want 2", msD.getReadDrainCalls())
	}
	round(rtD)
	if t3.acked() != 0 || len(msD.leases[rD].packs) != 0 {
		t.Fatalf("after fail 2: t3=%d packs=%d", t3.acked(), len(msD.leases[rD].packs))
	}
	round(rtD)
	if t3.acked() != 1 {
		t.Fatalf("after fail 2 clean round: t3=%d", t3.acked())
	}
	// Third attempt succeeds solo alongside healthy sibling A-cbs.
	msD.mu.Lock()
	msD.commitCalls = nil
	msD.mu.Unlock()
	dSib := on(t, rDSib, refund(1, "sib"))
	t4 := on(t, rD, tick(4, fence.Add(6*time.Second)))
	handleAll(rtD, dSib, t4)
	if msD.getReadDrainCalls() != 3 {
		t.Fatalf("readDrainCalls = %d, want 3", msD.getReadDrainCalls())
	}
	round(rtD)
	if got := batchLeaseIDs(msD.getCommits()); !reflect.DeepEqual(got, [][]string{{"A-cbs"}, {"L-cbd"}}) {
		t.Fatalf("drain prefix isolation batches = %v, want [[A-cbs] [L-cbd]]", got)
	}
	assertPacksWinners(t, "drain persisted prefix", msD.leases[rD].packs, 1, map[string]string{"d1": "rd1"})
	if dSib.acked() != 1 || t4.acked() != 1 {
		t.Fatalf("after prefix persist: sib=%d t4=%d", dSib.acked(), t4.acked())
	}
	hD.mu.Lock()
	if !hD.cellBlocked || !hD.drainPaused || !hD.cursor.IsZero() {
		t.Fatalf("post-prefix state: cell=%v drainPaused=%v cursor=%v", hD.cellBlocked, hD.drainPaused, hD.cursor)
	}
	hD.mu.Unlock()
	t5 := on(t, rD, tick(5, fence.Add(7*time.Second)))
	handleAll(rtD, t5)
	if msD.getReadDrainCalls() != 3 {
		t.Fatalf("subsequent tick read drain: %d, want 3", msD.getReadDrainCalls())
	}
	msD.mu.Lock()
	msD.commitCalls = nil
	msD.mu.Unlock()
	round(rtD)
	if len(msD.getCommits()) != 0 || t5.acked() != 1 {
		t.Fatalf("suppressed tick round: commits=%d t5=%d", len(msD.getCommits()), t5.acked())
	}
	alertsMuD.Lock()
	if len(*alertsD) != 1 || (*alertsD)[0].subject != "lease=L-cbd code=pack_cell_limit" {
		t.Fatalf("drain cellBlocked alerts = %+v, want single pack_cell_limit", *alertsD)
	}
	alertsMuD.Unlock()
	// Restart after repair applies offending d2 without duplicating d1.
	rtD2, alertsD2, _ := newOfflineRuntime(t, msD, clock)
	t6 := on(t, rD, tick(6, fence.Add(8*time.Second)))
	handleAll(rtD2, t6)
	round(rtD2)
	if t6.acked() != 1 || len(*alertsD2) != 0 {
		t.Fatalf("drain restart failed: ack=%d alerts=%+v", t6.acked(), *alertsD2)
	}
	assertPacksWinners(t, "drain after repair", msD.leases[rD].packs, 2, map[string]string{"d1": "rd1", "d2": "rd2"})

	// Drain path (2): empty prefix (only oversized drain row) + restart after external closure.
	msDE := newMemStore()
	rDE := store.LeaseRef{Workspace: "ws-cbde", LeaseID: "L-cbde"}
	msDE.addLease(store.Lease{
		Ref: rDE, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
		FenceTime:   spanner.NullTime{Time: fence, Valid: true},
		BoundarySeq: spanner.NullInt64{Int64: 1, Valid: true},
	})
	msDE.addDrain(rDE, dRowBig)
	rtDE, alertsDE, alertsMuDE := newOfflineRuntime(t, msDE, clock, func(c *Config) {
		c.maxPackBytes = drainCellCap
		c.maxPackCellBytes = drainCellCap
	})
	te1 := on(t, rDE, tick(1, fence.Add(3*time.Second)))
	handleAll(rtDE, te1)
	hDE := rtDE.held(rDE.LeaseID)
	hDE.mu.Lock()
	if !hDE.cellBlocked || !hDE.drainPaused || hDE.lease.Dirty() || !hDE.cursor.IsZero() {
		t.Fatalf("empty drain cellBlocked state: cell=%v drainPaused=%v dirty=%v cursor=%v",
			hDE.cellBlocked, hDE.drainPaused, hDE.lease.Dirty(), hDE.cursor)
	}
	hDE.mu.Unlock()
	round(rtDE)
	if len(msDE.getCommits()) != 0 || len(msDE.leases[rDE].packs) != 0 || te1.acked() != 1 {
		t.Fatalf("empty drain round: commits=%d packs=%d te1=%d",
			len(msDE.getCommits()), len(msDE.leases[rDE].packs), te1.acked())
	}
	te2 := on(t, rDE, tick(2, fence.Add(4*time.Second)))
	handleAll(rtDE, te2)
	round(rtDE)
	if msDE.getReadDrainCalls() != 1 || te2.acked() != 1 || len(msDE.getCommits()) != 0 {
		t.Fatalf("empty drain suppressed tick: reads=%d te2=%d commits=%d",
			msDE.getReadDrainCalls(), te2.acked(), len(msDE.getCommits()))
	}
	alertsMuDE.Lock()
	if len(*alertsDE) != 1 || (*alertsDE)[0].subject != "lease=L-cbde code=pack_cell_limit" {
		t.Fatalf("empty drain alerts = %+v", *alertsDE)
	}
	alertsMuDE.Unlock()
	msDE.mu.Lock()
	msDE.leases[rDE].lease.State = "closed"
	msDE.mu.Unlock()
	rtDE2, alertsDE2, _ := newOfflineRuntime(t, msDE, clock, func(c *Config) {
		c.maxPackBytes = drainCellCap
		c.maxPackCellBytes = drainCellCap
	})
	te3 := on(t, rDE, tick(3, fence.Add(5*time.Second)))
	handleAll(rtDE2, te3)
	round(rtDE2)
	if te3.acked() != 1 || len(msDE.getCommits()) != 0 || len(msDE.leases[rDE].packs) != 0 ||
		len(*alertsDE2) != 0 || !rtDE2.held(rDE.LeaseID).done {
		t.Fatalf("empty drain restart after close: te3=%d commits=%d packs=%d alerts=%+v done=%v",
			te3.acked(), len(msDE.getCommits()), len(msDE.leases[rDE].packs), *alertsDE2, rtDE2.held(rDE.LeaseID).done)
	}

	// Drain path (3): nonempty persisted prefix followed by restart after external closure.
	msDC := newMemStore()
	rDC := store.LeaseRef{Workspace: "ws-cbdc", LeaseID: "L-cbdc"}
	msDC.addLease(store.Lease{
		Ref: rDC, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
		FenceTime:   spanner.NullTime{Time: fence, Valid: true},
		BoundarySeq: spanner.NullInt64{Int64: 1, Valid: true},
	})
	msDC.addDrain(rDC, dRowSmall, dRowBig)
	rtDC, _, _ := newOfflineRuntime(t, msDC, clock, func(c *Config) {
		c.maxPackBytes = drainCellCap
		c.maxPackCellBytes = drainCellCap
	})
	tc1 := on(t, rDC, tick(1, fence.Add(3*time.Second)))
	handleAll(rtDC, tc1)
	round(rtDC)
	assertPacksWinners(t, "drain close prefix", msDC.leases[rDC].packs, 1, map[string]string{"d1": "rd1"})
	msDC.mu.Lock()
	msDC.commitCalls = nil
	msDC.leases[rDC].lease.State = "closed"
	msDC.mu.Unlock()
	rtDC2, alertsDC2, _ := newOfflineRuntime(t, msDC, clock, func(c *Config) {
		c.maxPackBytes = drainCellCap
		c.maxPackCellBytes = drainCellCap
	})
	tc2 := on(t, rDC, tick(2, fence.Add(4*time.Second)))
	handleAll(rtDC2, tc2)
	round(rtDC2)
	if tc2.acked() != 1 || len(msDC.getCommits()) != 0 || len(*alertsDC2) != 0 || !rtDC2.held(rDC.LeaseID).done {
		t.Fatalf("nonempty drain restart after close: tc2=%d commits=%d alerts=%+v done=%v",
			tc2.acked(), len(msDC.getCommits()), *alertsDC2, rtDC2.held(rDC.LeaseID).done)
	}
	assertPacksWinners(t, "drain close unchanged", msDC.leases[rDC].packs, 1, map[string]string{"d1": "rd1"})
}

func TestAcceptCommitResultsAndS41StateValidation(t *testing.T) {
	ts := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
	r := store.LeaseRef{Workspace: "ws-acc", LeaseID: "L-acc"}
	rSib := store.LeaseRef{Workspace: "ws-sib", LeaseID: "L-sib"}
	faultSeq := int64(1)

	type leaseSetup string
	const (
		setupOpen       leaseSetup = "open"
		setupDraining   leaseSetup = "draining"
		setupBoundary   leaseSetup = "boundary"
		setupFromDrain  leaseSetup = "from_drain"
		setupMaxVersion leaseSetup = "max_version"
	)

	makeTarget := func(t *testing.T, ms *memStore, kind leaseSetup, hookErr error) (*held, *fakeDelivery, store.Lease) {
		t.Helper()
		l := store.Lease{Ref: r, State: "open", CommitVersion: 3, Allocation: 100, Granted: 100}
		switch kind {
		case setupDraining, setupBoundary:
			l.State = "draining"
			l.FenceTime = spanner.NullTime{Time: fence, Valid: true}
		case setupFromDrain:
			l.State = "draining"
			l.AppliedSeq = 1
			l.FenceTime = spanner.NullTime{Time: fence, Valid: true}
			l.BoundarySeq = spanner.NullInt64{Int64: 1, Valid: true}
		case setupMaxVersion:
			l.CommitVersion = math.MaxInt64
		}
		ms.addLease(l)
		mem, err := Load(r, store.Loaded{Lease: l}, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		if err := mem.LoadWinners(l, nil); err != nil {
			t.Fatal(err)
		}
		var rec record.Record
		switch kind {
		case setupBoundary:
			rec = tick(1, fence.Add(3*time.Second))
			rec.Lease = r.LeaseID
			if out, err := mem.Apply(rec, start); err != nil || out != Applied {
				t.Fatalf("apply boundary tick: (%v, %v)", out, err)
			}
			if mem.Request().Boundary == nil {
				t.Fatal("expected non-nil Boundary")
			}
			// Clear draining so acceptCommitResults's req.Boundary != nil guard is tested in isolation.
			mem.draining = false
		case setupFromDrain:
			if err := mem.ApplyRow(store.DrainRow{AuthorizationID: "da", RecordID: "dr1", Kind: "refund",
				Estimate: 1, Money: []byte(`{}`), Cause: "c"}); err != nil {
				t.Fatal(err)
			}
			rec = tick(1, fence.Add(3*time.Second))
			rec.Lease = r.LeaseID
			if len(mem.Request().Winners) != 1 || !mem.Request().Winners[0].FromDrain {
				t.Fatal("expected FromDrain winner")
			}
			// Clear draining so acceptCommitResults's FromDrain guard is tested in isolation.
			mem.draining = false
		default:
			rec = refund(l.AppliedSeq+1, "a")
			rec.Lease = r.LeaseID
			if out, err := mem.Apply(rec, start); err != nil || out != Applied {
				t.Fatalf("apply refund: (%v, %v)", out, err)
			}
		}
		if hookErr != nil {
			mem.onCommitted = func(store.CommitResult) error { return hookErr }
		}
		d := on(t, r, rec)
		h := &held{
			id:      r.LeaseID,
			ref:     r,
			lease:   mem,
			pending: []*handled{{d: d, r: rec, receivedAt: start}},
			applied: 1,
		}
		return h, d, l
	}

	malformedCases := []struct {
		name      string
		kind      leaseSetup
		singleRes []store.CommitResult // result slice for a 1-lease request of r
		batchWide bool                 // wrong cardinality or zero commitTs: drops entire batch
		cts       time.Time
		hook      error
	}{
		{"wrong cardinality empty", setupOpen, nil, true, ts, nil},
		{"wrong cardinality extra", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 4, State: "open"}, {}}, true, ts, nil},
		{"zero commitTs", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 4, State: "open"}}, true, time.Time{}, nil},
		{"mismatched ref", setupOpen, []store.CommitResult{{Ref: store.LeaseRef{Workspace: "w", LeaseID: "other"}, NewVersion: 4, State: "open"}}, false, ts, nil},
		{"unrecognized refusal bogus", setupOpen, []store.CommitResult{{Ref: r, Refused: "bogus"}}, false, ts, nil},
		{"unrecognized refusal RefusedNoHold", setupOpen, []store.CommitResult{{Ref: r, Refused: store.RefusedNoHold}}, false, ts, nil},
		{"refusal nonzero NewVersion", setupOpen, []store.CommitResult{{Ref: r, Refused: store.RefusedVersion, NewVersion: 4}}, false, ts, nil},
		{"refusal nonempty State", setupOpen, []store.CommitResult{{Ref: r, Refused: store.RefusedVersion, State: "open"}}, false, ts, nil},
		{"refusal nonempty Faults", setupOpen, []store.CommitResult{{Ref: r, Refused: store.RefusedVersion, Faults: []int64{1}}}, false, ts, nil},
		{"refusal non-nil AuditFault", setupOpen, []store.CommitResult{{Ref: r, Refused: store.RefusedVersion, AuditFault: &faultSeq}}, false, ts, nil},
		{"success state closed", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 4, State: "closed"}}, false, ts, nil},
		{"success state empty", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 4, State: ""}}, false, ts, nil},
		{"success state bogus", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 4, State: "bogus"}}, false, ts, nil},
		{"S41 boundary with open", setupBoundary, []store.CommitResult{{Ref: r, NewVersion: 4, State: "open"}}, false, ts, nil},
		{"S41 FromDrain with open", setupFromDrain, []store.CommitResult{{Ref: r, NewVersion: 4, State: "open"}}, false, ts, nil},
		{"S41 already draining with open", setupDraining, []store.CommitResult{{Ref: r, NewVersion: 4, State: "open"}}, false, ts, nil},
		{"NewVersion 0", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 0, State: "open"}}, false, ts, nil},
		{"NewVersion == ReadVersion", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 3, State: "open"}}, false, ts, nil},
		{"NewVersion == ReadVersion+2", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 5, State: "open"}}, false, ts, nil},
		{"ReadVersion MaxInt64", setupMaxVersion, []store.CommitResult{{Ref: r, NewVersion: math.MinInt64, State: "open"}}, false, ts, nil},
		{"Committed hook error", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 4, State: "open"}}, false, ts, errors.New("boom")},
	}

	// Exercise the full malformed matrix through primary commitAll, solo fallback, and stopAtGap.
	for _, tc := range malformedCases {
		t.Run("primary/"+tc.name, func(t *testing.T) {
			clock := &fakeClock{t: ts}
			ms := newMemStore()
			h, d, _ := makeTarget(t, ms, tc.kind, tc.hook)
			ms.addLease(store.Lease{Ref: rSib, State: "open", CommitVersion: 0, Allocation: 100, Granted: 100})
			hSib, dSibs := makeHeldLease(t, rSib, store.Lease{State: "open", CommitVersion: 0, Allocation: 100, Granted: 100}, refund(1, "s"))
			dSib := dSibs[0]
			var sawRecover, targetDropped, sibDropped bool
			var targetQ, sibQ bool
			var sibVer int64
			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
				c.beforeRecover = func() {
					sawRecover = true
					h.mu.Lock()
					targetDropped, targetQ = h.lease == nil, h.quarantined
					h.mu.Unlock()
					hSib.mu.Lock()
					sibDropped, sibQ = hSib.lease == nil, hSib.quarantined
					if hSib.lease != nil {
						sibVer = hSib.lease.version
					}
					hSib.mu.Unlock()
				}
			})
			rt.leases[r.LeaseID] = h
			rt.leases[rSib.LeaseID] = hSib
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if tc.batchWide && len(tc.singleRes) != 1 {
					if len(tc.singleRes) == 0 {
						return nil, tc.cts, nil, true
					}
					return []store.CommitResult{
						{Ref: r, NewVersion: 4, State: "open"},
						{Ref: rSib, NewVersion: 1, State: "open"},
						{},
					}, tc.cts, nil, true
				}
				return []store.CommitResult{
					tc.singleRes[0],
					{Ref: rSib, NewVersion: 1, State: "open"},
				}, tc.cts, nil, true
			}
			rt.commitAll(context.Background())
			rt.workers.Wait()
			if !sawRecover {
				t.Fatal("expected recovery claim for dropped lease")
			}
			if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, [][]string{{"L-acc", "L-sib"}}) {
				t.Fatalf("primary malformed triggered fanout: %v", got)
			}
			if !targetDropped || targetQ || d.acked() != 0 {
				t.Fatalf("target state: dropped=%v q=%v ack=%d", targetDropped, targetQ, d.acked())
			}
			tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
			if tc.batchWide {
				if !sibDropped || sibQ || dSib.acked() != 0 {
					t.Fatalf("batch-wide malformed did not drop sibling: dropped=%v q=%v ack=%d", sibDropped, sibQ, dSib.acked())
				}
				if tl.AcceptedEntries != 2 || tl.CommittedLeases != 0 || tl.Malformed != 2 {
					t.Fatalf("batch-wide tally = %+v", tl)
				}
			} else {
				if sibDropped || sibQ || sibVer != 1 || dSib.acked() != 1 {
					t.Fatalf("valid sibling not committed independently: dropped=%v q=%v ver=%d ack=%d", sibDropped, sibQ, sibVer, dSib.acked())
				}
				if tl.AcceptedEntries != 2 || tl.CommittedLeases != 1 || tl.Malformed != 1 {
					t.Fatalf("per-entry tally = %+v", tl)
				}
			}
			if tl.Refusals != 0 || tl.Failures != 1 || tl.Successes != 0 || tl.StatsCallbacks != 0 ||
				!reflect.DeepEqual(tl.FailureClasses, map[string]int64{"malformed": 1}) {
				t.Fatalf("primary tally = %+v", tl)
			}
			alertsMu.Lock()
			if len(*alerts) != 0 {
				t.Fatalf("unexpected alerts: %+v", *alerts)
			}
			alertsMu.Unlock()
		})

		t.Run("solo_fallback/"+tc.name, func(t *testing.T) {
			clock := &fakeClock{t: ts}
			ms := newMemStore()
			h, d, _ := makeTarget(t, ms, tc.kind, tc.hook)
			ms.addLease(store.Lease{Ref: rSib, State: "open", CommitVersion: 0, Allocation: 100, Granted: 100})
			hSib, dSibs := makeHeldLease(t, rSib, store.Lease{State: "open", CommitVersion: 0, Allocation: 100, Granted: 100}, refund(1, "s"))
			dSib := dSibs[0]
			var sawRecover, targetDropped, targetQ bool
			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
				c.beforeRecover = func() {
					sawRecover = true
					h.mu.Lock()
					targetDropped, targetQ = h.lease == nil, h.quarantined
					h.mu.Unlock()
				}
			})
			rt.leases[r.LeaseID] = h
			rt.leases[rSib.LeaseID] = hSib
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if len(reqs) == 2 {
					return nil, time.Time{}, status.Error(codes.InvalidArgument, "primary"), true
				}
				if reqs[0].Ref == r {
					return tc.singleRes, tc.cts, nil, true
				}
				return []store.CommitResult{{Ref: rSib, NewVersion: 1, State: "open"}}, ts, nil, true
			}
			rt.commitAll(context.Background())
			rt.workers.Wait()
			if !sawRecover {
				t.Fatal("expected recovery claim in solo fallback")
			}
			if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, [][]string{{"L-acc", "L-sib"}, {"L-acc"}, {"L-sib"}}) {
				t.Fatalf("solo fallback calls = %v", got)
			}
			if !targetDropped || targetQ || d.acked() != 0 || dSib.acked() != 1 || hSib.quarantined {
				t.Fatalf("solo fallback state: dropped=%v q=%v dAck=%d sibAck=%d sibQ=%v",
					targetDropped, targetQ, d.acked(), dSib.acked(), hSib.quarantined)
			}
			tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
			if tl.Attempts != 3 || tl.Successes != 1 || tl.Failures != 2 || tl.AcceptedEntries != 2 ||
				tl.CommittedLeases != 1 || tl.Malformed != 1 || tl.Refusals != 0 ||
				!reflect.DeepEqual(tl.FailureClasses, map[string]int64{"InvalidArgument": 1, "malformed": 1}) {
				t.Fatalf("solo fallback tally = %+v", tl)
			}
			alertsMu.Lock()
			if len(*alerts) != 0 {
				t.Fatalf("unexpected alerts: %+v", *alerts)
			}
			alertsMu.Unlock()
		})

		t.Run("stopAtGap/"+tc.name, func(t *testing.T) {
			clock := &fakeClock{t: ts}
			ms := newMemStore()
			h, d, _ := makeTarget(t, ms, tc.kind, tc.hook)
			gapRec := refund(h.lease.applied+5, "gap")
			gapRec.Lease = r.LeaseID
			dGap := on(t, r, gapRec)
			h.pending = append(h.pending, &handled{d: dGap, r: gapRec, receivedAt: start})
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				return tc.singleRes, tc.cts, nil, true
			}
			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock)
			h.mu.Lock()
			ok := rt.stopAtGap(context.Background(), h, 1)
			dropped, q := h.lease == nil, h.quarantined
			h.mu.Unlock()
			if ok || !dropped || q || ms.getStopForGapCalls() != 0 || d.acked() != 0 || dGap.acked() != 0 {
				t.Fatalf("stopAtGap: ok=%v dropped=%v q=%v stopCalls=%d acks=[%d %d]",
					ok, dropped, q, ms.getStopForGapCalls(), d.acked(), dGap.acked())
			}
			if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, [][]string{{"L-acc"}}) {
				t.Fatalf("stopAtGap commits = %v", got)
			}
			tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
			if tl.Attempts != 1 || tl.Successes != 0 || tl.Failures != 1 || tl.Malformed != 1 ||
				tl.AcceptedEntries != 1 || !reflect.DeepEqual(tl.FailureClasses, map[string]int64{"malformed": 1}) {
				t.Fatalf("stopAtGap tally = %+v", tl)
			}
			alertsMu.Lock()
			if len(*alerts) != 0 {
				t.Fatalf("unexpected alerts: %+v", *alerts)
			}
			alertsMu.Unlock()
		})
	}

	// Positive stopAtGap control: valid prefix commit stops the lease and acks both deliveries.
	t.Run("stopAtGap/valid", func(t *testing.T) {
		clock := &fakeClock{t: ts}
		ms := newMemStore()
		h, d, _ := makeTarget(t, ms, setupOpen, nil)
		gapRec := refund(h.lease.applied+5, "gap")
		gapRec.Lease = r.LeaseID
		dGap := on(t, r, gapRec)
		h.pending = append(h.pending, &handled{d: dGap, r: gapRec, receivedAt: start})
		rt, alerts, _ := newOfflineRuntime(t, ms, clock)
		h.mu.Lock()
		ok := rt.stopAtGap(context.Background(), h, 1)
		h.mu.Unlock()
		if !ok || ms.getStopForGapCalls() != 1 || d.acked() != 1 || dGap.acked() != 1 ||
			len(*alerts) != 1 || (*alerts)[0].what != AlertGap {
			t.Fatalf("valid stopAtGap: ok=%v stopCalls=%d acks=[%d %d] alerts=%+v",
				ok, ms.getStopForGapCalls(), d.acked(), dGap.acked(), *alerts)
		}
	})

	// Mixed 3-lease batch: valid sibling commits, clean refusal drops, malformed drops, no fanout.
	t.Run("mixed batch valid refused malformed", func(t *testing.T) {
		clock := &fakeClock{t: ts}
		ms := newMemStore()
		r1 := store.LeaseRef{Workspace: "w", LeaseID: "L1-ok"}
		r2 := store.LeaseRef{Workspace: "w", LeaseID: "L2-ref"}
		r3 := store.LeaseRef{Workspace: "w", LeaseID: "L3-bad"}
		for _, lr := range []store.LeaseRef{r1, r2, r3} {
			ms.addLease(store.Lease{Ref: lr, State: "open", Allocation: 100, Granted: 100})
		}
		var dropped [3]bool
		var rtM *Runtime
		rtM, alertsM, _ := newOfflineRuntime(t, ms, clock, func(c *Config) {
			c.beforeRecover = func() {
				for i, id := range []string{"L1-ok", "L2-ref", "L3-bad"} {
					hi := rtM.held(id)
					hi.mu.Lock()
					dropped[i] = hi.lease == nil
					hi.mu.Unlock()
				}
			}
		})
		d1, d2, d3 := on(t, r1, refund(1, "a")), on(t, r2, refund(1, "b")), on(t, r3, refund(1, "c"))
		handleAll(rtM, d1, d2, d3)
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return []store.CommitResult{
				{Ref: r1, NewVersion: 1, State: "open"},
				{Ref: r2, Refused: store.RefusedVersion},
				{Ref: r3, NewVersion: 1, State: "bogus"},
			}, ts, nil, true
		}
		rtM.commitAll(context.Background())
		rtM.workers.Wait()
		if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, [][]string{{"L1-ok", "L2-ref", "L3-bad"}}) {
			t.Fatalf("mixed batch calls = %v", got)
		}
		if dropped != [3]bool{false, true, true} || !slices.Equal(acks(d1, d2, d3), []int{1, 0, 0}) {
			t.Fatalf("mixed batch dropped=%v acks=%v", dropped, acks(d1, d2, d3))
		}
		if len(*alertsM) != 0 {
			t.Fatalf("mixed batch alerts = %+v", *alertsM)
		}
		tl := rtM.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
		if tl.AcceptedEntries != 3 || tl.CommittedLeases != 1 || tl.Refusals != 1 || tl.Malformed != 1 ||
			tl.Failures != 1 || tl.Successes != 0 || !reflect.DeepEqual(tl.FailureClasses, map[string]int64{"malformed": 1}) {
			t.Fatalf("mixed batch tally = %+v", tl)
		}
	})

	// Recognized refusals increment refusals, not malformed, through commitAll.
	for _, refCode := range []store.Refusal{store.RefusedVersion, store.RefusedClosed, store.RefusedGap, store.RefusedBoundary} {
		clock := &fakeClock{t: ts}
		ms := newMemStore()
		h, d, _ := makeTarget(t, ms, setupOpen, nil)
		var dropped bool
		rt, _, _ := newOfflineRuntime(t, ms, clock, func(c *Config) {
			c.beforeRecover = func() {
				h.mu.Lock()
				dropped = h.lease == nil
				h.mu.Unlock()
			}
		})
		rt.leases[r.LeaseID] = h
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return []store.CommitResult{{Ref: r, Refused: refCode}}, ts, nil, true
		}
		rt.commitAll(context.Background())
		rt.workers.Wait()
		tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
		if !dropped || d.acked() != 0 || tl.Refusals != 1 || tl.Malformed != 0 || tl.Successes != 1 || tl.Failures != 0 {
			t.Fatalf("refusal %q: dropped=%v ack=%d tl=%+v", refCode, dropped, d.acked(), tl)
		}
	}

	// S41 positive cases through commitAll: open accepts open/draining; draining-only accept draining.
	for _, st := range []string{"open", "draining"} {
		clock := &fakeClock{t: ts}
		ms := newMemStore()
		h, d, _ := makeTarget(t, ms, setupOpen, nil)
		rt, _, _ := newOfflineRuntime(t, ms, clock)
		rt.leases[r.LeaseID] = h
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return []store.CommitResult{{Ref: r, NewVersion: 4, State: st}}, ts, nil, true
		}
		rt.commitAll(context.Background())
		tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
		if tl.CommittedLeases != 1 || tl.Malformed != 0 || d.acked() != 1 {
			t.Fatalf("open -> %s: tl=%+v ack=%d", st, tl, d.acked())
		}
	}
	for _, kind := range []leaseSetup{setupBoundary, setupFromDrain, setupDraining} {
		clock := &fakeClock{t: ts}
		ms := newMemStore()
		h, d, _ := makeTarget(t, ms, kind, nil)
		rt, _, _ := newOfflineRuntime(t, ms, clock)
		rt.leases[r.LeaseID] = h
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return []store.CommitResult{{Ref: r, NewVersion: 4, State: "draining"}}, ts, nil, true
		}
		rt.commitAll(context.Background())
		tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
		if tl.CommittedLeases != 1 || tl.Malformed != 0 || d.acked() != 1 {
			t.Fatalf("S41 %s -> draining: tl=%+v ack=%d", kind, tl, d.acked())
		}
	}
}

type leaseLockWatcher struct {
	mu     sync.Mutex
	events []string
	notify chan struct{}
}

func newLeaseLockWatcher() *leaseLockWatcher {
	return &leaseLockWatcher{notify: make(chan struct{}, 1)}
}

func (w *leaseLockWatcher) hook(caller, leaseID string) {
	w.mu.Lock()
	w.events = append(w.events, caller+":"+leaseID)
	w.mu.Unlock()
	select {
	case w.notify <- struct{}{}:
	default:
	}
}

func (w *leaseLockWatcher) reset() {
	w.mu.Lock()
	w.events = w.events[:0]
	w.mu.Unlock()
}

func (w *leaseLockWatcher) wait(t *testing.T, caller, leaseID string, earlyDone <-chan struct{}, what string) {
	t.Helper()
	key := caller + ":" + leaseID
	timer := time.NewTimer(guard)
	defer timer.Stop()
	for {
		w.mu.Lock()
		for i, ev := range w.events {
			if ev == key {
				w.events = slices.Delete(w.events, i, i+1)
				w.mu.Unlock()
				return
			}
		}
		w.mu.Unlock()
		select {
		case <-w.notify:
		case <-earlyDone:
			t.Fatalf("%s returned before contending on mutex", what)
		case <-timer.C:
			t.Fatalf("%s did not contend on %s", what, key)
		}
	}
}

func assertPacksWinners(t *testing.T, label string, packs []store.Pack, wantPacks int, want map[string]string) {
	t.Helper()
	if len(packs) != wantPacks {
		t.Fatalf("%s: packs = %d, want %d", label, len(packs), wantPacks)
	}
	got := map[string]string{}
	for _, p := range packs {
		for _, w := range p.Winners {
			if prev, dup := got[w.AuthorizationID]; dup {
				t.Fatalf("%s: duplicate winner for %s (%s and %s)", label, w.AuthorizationID, prev, w.RecordID)
			}
			got[w.AuthorizationID] = w.RecordID
		}
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("%s: winners = %v, want %v", label, got, want)
	}
}

func TestDrainCapacityPauseDeterministic(t *testing.T) {
	for _, mode := range []string{"success", "refusal", "lost_reply"} {
		t.Run(mode, bubbled(func(t *testing.T) {
			ms := newMemStore()
			r := store.LeaseRef{Workspace: "ws-dp", LeaseID: "L-dp"}
			ms.addLease(store.Lease{
				Ref: r, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
				FenceTime:   spanner.NullTime{Time: fence, Valid: true},
				BoundarySeq: spanner.NullInt64{Int64: 1, Valid: true},
			})
			row1 := store.DrainRow{AuthorizationID: "a1", RecordID: "d1", Kind: "refund", Estimate: 1, Money: []byte(`{}`), Cause: "c"}
			row2 := store.DrainRow{AuthorizationID: "a2", RecordID: "d2", Kind: "refund", Estimate: 1, Money: []byte(`{}`), Cause: "c"}
			ms.addDrain(r, row1, row2)
			w1Len := len(encoded(load(t, "draining").drainWinner(row1)))
			w2Len := len(encoded(load(t, "draining").drainWinner(row2)))
			packCap := emptyPackBytes + w1Len + 1 // fits 1 winner, not 2
			if emptyPackBytes+w1Len > packCap || emptyPackBytes+w1Len+1+w2Len <= packCap || emptyPackBytes+w2Len > packCap {
				t.Fatalf("packCap precondition: w1=%d w2=%d cap=%d", w1Len, w2Len, packCap)
			}

			clock := &fakeClock{t: start}
			lockW := newLeaseLockWatcher()
			rt, _, _ := newOfflineRuntime(t, ms, clock, func(c *Config) {
				c.maxPackBytes = packCap
				c.onLeaseLockWait = lockW.hook
			})
			t1 := on(t, r, tick(1, fence.Add(3*time.Second)))
			t2 := on(t, r, tick(2, fence.Add(4*time.Second)))
			t3 := on(t, r, tick(3, fence.Add(5*time.Second)))
			t4 := on(t, r, tick(4, fence.Add(6*time.Second)))
			var ackOrder []int
			var ackMu sync.Mutex
			for i, d := range []*fakeDelivery{t1, t2, t3, t4} {
				idx := i + 1
				d.onAck = func() {
					ackMu.Lock()
					ackOrder = append(ackOrder, idx)
					ackMu.Unlock()
				}
			}
			handleAll(rt, t1, t2, t3, t4)
			if ms.getReadDrainCalls() != 1 {
				t.Fatalf("readDrainCalls = %d, want 1", ms.getReadDrainCalls())
			}
			h := rt.held(r.LeaseID)
			h.mu.Lock()
			release := sync.OnceFunc(h.mu.Unlock)
			defer release() // for the round, if the test fails
			if !h.drainPaused || !h.capacityPaused.Load() || !h.cursor.IsZero() || h.applied != 4 {
				t.Fatalf("paused state: drainPaused=%v cap=%v cursor=%v applied=%d",
					h.drainPaused, h.capacityPaused.Load(), h.cursor, h.applied)
			}
			if got := acks(t1, t2, t3, t4); !slices.Equal(got, []int{0, 0, 0, 0}) {
				t.Fatalf("acked before commit: %v", got)
			}

			var injectOnce atomic.Bool
			injectOnce.Store(mode != "success")
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if !injectOnce.CompareAndSwap(true, false) {
					return nil, time.Time{}, nil, false
				}
				if mode == "refusal" {
					// Simulate another member committing a1 (bumping version).
					ms.mu.Lock()
					_, ts := ms.applyCommitLocked(reqs)
					ms.mu.Unlock()
					return []store.CommitResult{{Ref: r, Refused: store.RefusedVersion}}, ts, nil, true
				}
				// lost_reply: lands, returns error.
				ms.mu.Lock()
				_, _ = ms.applyCommitLocked(reqs)
				ms.mu.Unlock()
				return nil, time.Time{}, errInjected, true
			}

			// Force TryLock contention while holding h.mu; wait until commitAll is actually parked
			// on h.mu.Lock() via capacityPaused before releasing h.mu.
			done := make(chan struct{})
			go func() {
				round(rt)
				close(done)
			}()
			noTime(t, "contending", func() { lockW.wait(t, "commitAll", r.LeaseID, done, "contended commitAll") })
			if got := len(ms.getCommits()); got != 0 {
				t.Fatalf("commit ran while h.mu was held: %d calls", got)
			}
			release()
			noTime(t, "contended commitAll", func() { <-done })

			if mode == "success" {
				if !slices.Equal(acks(t1, t2, t3, t4), []int{1, 1, 1, 1}) || !slices.Equal(ackOrder, []int{1, 2, 3, 4}) {
					t.Fatalf("ack order = %v acks = %v, want [1 2 3 4]", ackOrder, acks(t1, t2, t3, t4))
				}
				assertPacksWinners(t, "success prefix", ms.leases[r].packs, 1, map[string]string{"a1": "d1"})
			} else {
				// Immediately after refusal or lost reply, zero ticks may be acknowledged.
				if got := acks(t1, t2, t3, t4); !slices.Equal(got, []int{0, 0, 0, 0}) {
					t.Fatalf("%s acked immediately after %s: %v, want [0 0 0 0]", mode, mode, got)
				}
				assertPacksWinners(t, mode+" prefix", ms.leases[r].packs, 1, map[string]string{"a1": "d1"})
				// Clean round acks skipped T1..T4 after recovery reload.
				round(rt)
				if !slices.Equal(acks(t1, t2, t3, t4), []int{1, 1, 1, 1}) || !slices.Equal(ackOrder, []int{1, 2, 3, 4}) {
					t.Fatalf("%s ack order after clean round = %v acks = %v, want [1 2 3 4]", mode, ackOrder, acks(t1, t2, t3, t4))
				}
			}
			// Next tick T5 advances suffix with ReadDrainSince #2.
			t5 := on(t, r, tick(5, fence.Add(7*time.Second)))
			handleAll(rt, t5)
			if ms.getReadDrainCalls() != 2 {
				t.Fatalf("readDrainCalls after T5 = %d, want 2", ms.getReadDrainCalls())
			}
			round(rt)
			if t5.acked() != 1 {
				t.Fatal("T5 not acked")
			}
			assertPacksWinners(t, mode+" final", ms.leases[r].packs, 2, map[string]string{"a1": "d1", "a2": "d2"})
		}))
	}
}

// TestLostReplyPausedSuffixFIFOOffline exercises ambiguous primary and solo
// replies under deterministically suspended commits with fresh arrivals against
// memStore (verifying FIFO acknowledgements, zero premature acknowledgements,
// exact committed Winners, and MoneyOp slices). Exact donor reservations,
// credit usage, and CheckWinners live in TestM3AmbiguousPrimaryAndSoloRepliesEmulator.
func TestLostReplyPausedSuffixFIFOOffline(t *testing.T) {
	runAmbiguousReplyScenario(t, instant, func(t *testing.T) ambiguousBackend {
		ms := newMemStore()
		rA := store.LeaseRef{Workspace: "ws-a", LeaseID: "A"}
		rB := store.LeaseRef{Workspace: "ws-b", LeaseID: "B"}
		ms.addLease(store.Lease{Ref: rA, State: "open", Granted: 40, Allocation: 40})
		ms.addLease(store.Lease{Ref: rB, State: "open", Granted: 100, Allocation: 100})
		return ambiguousBackend{
			base: ms,
			rA:   rA,
			rB:   rB,
			checkState: func(t *testing.T, label string, wantAMoney []store.MoneyOp, wantAWins map[string]string, wantAPacks int, wantASeq int64, bCommitted bool) {
				t.Helper()
				lA, pA, mA, _ := ms.snapshot(rA)
				if lA.AppliedSeq != wantASeq || !reflect.DeepEqual(mA, wantAMoney) {
					t.Fatalf("%s A: seq=%d money=%+v, want seq=%d money=%+v", label, lA.AppliedSeq, mA, wantASeq, wantAMoney)
				}
				assertPacksWinners(t, label+" A", pA, wantAPacks, wantAWins)
				lB, pB, mB, _ := ms.snapshot(rB)
				if bCommitted {
					if lB.AppliedSeq != 1 || !reflect.DeepEqual(mB, []store.MoneyOp{store.Book(7, 0)}) {
						t.Fatalf("%s B committed: seq=%d money=%+v", label, lB.AppliedSeq, mB)
					}
					assertPacksWinners(t, label+" B", pB, 1, map[string]string{"b1": "o1"})
				} else if lB.AppliedSeq != 0 || len(mB) != 0 || len(pB) != 0 {
					t.Fatalf("%s B uncommitted: seq=%d money=%+v packs=%d", label, lB.AppliedSeq, mB, len(pB))
				}
			},
		}
	})
}

func TestRedeliveryTimingCancellationAndShutdown(t *testing.T) {
	// (a) Slow-success serial split batches exceeding stall while each call is under deadline.
	t.Run("slow-success multi-batch round does not stall", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			ms := newMemStore()
			t0 := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
			clock := &fakeClock{t: t0}
			ms.now = clock.now
			const nLeases = 6
			const perCall = 20 * time.Millisecond
			const stall = 80 * time.Millisecond
			for i := range nLeases {
				r := store.LeaseRef{Workspace: "ws-ss", LeaseID: fmt.Sprintf("L%d", i)}
				ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
			}
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				// Each call finishes in 20ms (< stall=80ms, < deadline=500ms); 6 serial calls = 120ms > stall.
				timer := time.NewTimer(perCall)
				select {
				case <-ctx.Done():
					timer.Stop()
					return nil, time.Time{}, ctx.Err(), true
				case <-timer.C:
				}
				clock.advance(perCall)
				ms.mu.Lock()
				res, ts := ms.applyCommitLocked(reqs)
				ms.mu.Unlock()
				return res, ts, nil, true
			}
			rt, _, _ := newOfflineRuntime(t, ms, clock, func(c *Config) {
				c.CommitEvery = 10 * time.Millisecond
				c.deadline = 500 * time.Millisecond
				c.stall = stall
				c.maxCommitMutations = 50 // force 1 lease per batch
			})
			rt.InitTally(t0.Add(-10 * time.Second))
			ackedCh := make(chan string, nLeases)
			var ds []*lapsingDelivery
			var wantBatches [][]string
			for i := range nLeases {
				id := fmt.Sprintf("L%d", i)
				wantBatches = append(wantBatches, []string{id})
				rec := settle(1, "a", 1, 0)
				rec.Lease = id
				b, _ := record.Encode(rec)
				d := &lapsingDelivery{msgID: id, lease: id, data: b, at: t0, onAck: func() { ackedCh <- id }}
				ds = append(ds, d)
				// Pre-apply synchronously before Run so all 6 leases execute in the same first round.
				rt.handle(context.Background(), d)
			}
			src := newRedeliveringSource()
			ctx, cancel := context.WithCancel(context.Background())
			done := make(chan error, 1)
			began := time.Now()
			go func() { done <- rt.Run(ctx, src) }()
			seenAcks := map[string]bool{}
			within(t, "the acknowledgments", func() {
				for range nLeases {
					seenAcks[<-ackedCh] = true
				}
			})
			// The round begins at the first tick, 10 ms, and is past the limit.
			if took := time.Since(began); took != 130*time.Millisecond {
				t.Fatalf("the records were acknowledged after %v, want 130ms", took)
			}
			synctest.Wait()
			cancel()
			if err := atOnce(t, "Run, its context ended", done); err != nil {
				t.Fatalf("Run returned %v, want nil (no ErrCommitStalled)", err)
			}
			if len(seenAcks) != nLeases {
				t.Fatalf("distinct acked leases = %v, want %d", seenAcks, nLeases)
			}
			for i, d := range ds {
				if d.acked.Load() != 1 {
					t.Fatalf("delivery %d acked %d, want 1", i, d.acked.Load())
				}
			}
			if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, wantBatches) {
				t.Fatalf("commits = %v, want %v", got, wantBatches)
			}
			tl := rt.TakeTally(minuteEnd(t0), t0.Add(time.Minute), 60, false)
			if tl.Attempts != nLeases || tl.Successes != nLeases || tl.Failures != 0 || tl.Skipped != 0 ||
				tl.MaxBatch != 1 || tl.MaxRoundMs != (nLeases*perCall).Milliseconds() {
				t.Fatalf("slow-success tally = %+v", tl)
			}
		})
	})

	// (b) Deterministic repeated lapses on both members with concurrent fresh
	// deliveries while commits are suspended (offline orchestration against
	// memStore; real donor/credit accounting is in TestM3RedeliverySuccessiveLapsesEmulator).
	t.Run("repeated lapses and fresh deliveries no double booking", instant(func(t *testing.T) {
		ms := newMemStore()
		r := store.LeaseRef{Workspace: "ws-redel", LeaseID: "L-redel"}
		ms.addLease(store.Lease{Ref: r, State: "open", Granted: 100, Allocation: 100})
		runRedeliveryLapseRaceScenario(t, ms, r,
			func(t *testing.T) {
				t.Helper()
				l, packs, ops, _ := ms.snapshot(r)
				wantOps := []store.MoneyOp{store.Book(40, 0), store.Book(50, 10)}
				if l.AppliedSeq != 2 || l.CommitVersion != 1 || !reflect.DeepEqual(ops, wantOps) {
					t.Fatalf("mid offline state: seq=%d ver=%d ops=%+v", l.AppliedSeq, l.CommitVersion, ops)
				}
				assertPacksWinners(t, "redel mid", packs, 1, map[string]string{"a1": "o1", "a2": "o2"})
			},
			func(t *testing.T) {
				t.Helper()
				l, packs, ops, _ := ms.snapshot(r)
				wantOps := []store.MoneyOp{
					store.Book(40, 0), store.Book(50, 10), store.Book(15, 10),
					store.Checkpoint(4, 5, 0), store.Book(20, 40),
				}
				if l.AppliedSeq != 5 || l.CommitVersion != 4 || l.ShortfallTotal != 40 ||
					l.AuditOsum != 125 || !reflect.DeepEqual(ops, wantOps) {
					t.Fatalf("final offline state: lease=%+v ops=%+v", l, ops)
				}
				assertPacksWinnerDetails(t, "redel final", packs, 3, map[string]winnerSnap{
					"a1": {recordID: "o1", kind: "settle", charge: 40},
					"a2": {recordID: "o2", kind: "settle", charge: 50},
					"a3": {recordID: "o3", kind: "settle", charge: 15},
					"a5": {recordID: "o5", kind: "settle", charge: 20},
				})
				var gotVers []int64
				for _, p := range packs {
					gotVers = append(gotVers, p.CommitVersion)
				}
				if !slices.Equal(gotVers, []int64{1, 2, 4}) {
					t.Fatalf("redel final pack versions = %v, want [1 2 4]", gotVers)
				}
			},
		)
	}))

	// (c) Preceding-preflush fallback timing fixture (S28, S42) + slow-then-fast round.
	t.Run("preceding-preflush fallback timing and max_round_ms", bubbled(func(t *testing.T) {
		t0 := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
		clock := &fakeClock{t: t0}
		ms := newMemStore()
		ms.now = clock.now
		for _, id := range []string{"A", "B", "W"} {
			ms.addLease(store.Lease{Ref: store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}, State: "open", Allocation: 1000, Granted: 1000})
		}
		lockW := newLeaseLockWatcher()
		rt, _, _ := newOfflineRuntime(t, ms, clock, func(c *Config) {
			c.onLeaseLockWait = lockW.hook
		})
		rt.InitTally(clock.now())
		for _, id := range []string{"A", "B", "W"} {
			handleAll(rt, on(t, store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}, refund(1, "x")))
		}
		// Quarantine W so [A, B] must preflush before W.
		hW := rt.held("W")
		hW.mu.Lock()
		hW.quarantined = true
		hW.mu.Unlock()

		var commitStep atomic.Int32
		barriers := [4]*commitBarrier{newCommitBarrier(), newCommitBarrier(), newCommitBarrier(), newCommitBarrier()}
		for _, b := range barriers {
			defer b.open()
		}
		handleEntered := make(chan struct{})
		handleDone := make(chan struct{})
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			step := int(commitStep.Add(1))
			clock.advance(5 * time.Millisecond)
			if step <= len(barriers) {
				barriers[step-1].enter()
			}
			if step == 1 { // [A, B] primary preflush while W.mu is held
				return nil, time.Time{}, status.Error(codes.InvalidArgument, "preflush"), true
			}
			ms.mu.Lock()
			res, ts := ms.applyCommitLocked(reqs)
			ms.mu.Unlock()
			return res, ts, nil, true
		}

		roundDone := make(chan struct{})
		go func() {
			rt.round(context.Background())
			close(roundDone)
		}()
		noTime(t, "primary preflush [A B]", func() { <-barriers[0].entered })
		// Start concurrent handle on W while W.mu is held by commitAll.
		go func() {
			close(handleEntered)
			rt.handle(context.Background(), on(t, store.LeaseRef{Workspace: "ws-W", LeaseID: "W"}, refund(2, "y")))
			close(handleDone)
		}()
		noTime(t, "handle on W", func() {
			<-handleEntered
			lockW.wait(t, "handle", "W", handleDone, "handle on W during preflush")
		})
		// Advance clock while W.mu is held and check non-destructive PendingSnapshot.
		clock.advance(12 * time.Millisecond)
		_, _, ageMs := rt.PendingSnapshot(clock.now())
		if ageMs <= 0 {
			t.Fatalf("expected oldestAgeMs > 0 while blocked, got %d", ageMs)
		}
		// Prove W.mu stays held and handle stays blocked through primary preflush,
		// both solo retries, and W's own commit.
		phaseNames := [4]string{"primary preflush [A B]", "solo retry [A]", "solo retry [B]", "waiting lease commit [W]"}
		for i, name := range phaseNames {
			if i > 0 {
				noTime(t, name, func() { <-barriers[i].entered })
			}
			if hW.mu.TryLock() {
				hW.mu.Unlock()
				t.Fatalf("W.mu released during %s", name)
			}
			select {
			case <-handleDone:
				t.Fatalf("handle returned while W.mu held during %s", name)
			default:
			}
			barriers[i].open()
		}
		noTime(t, "the round", func() { <-roundDone })
		noTime(t, "handle on W", func() { <-handleDone })
		rt.workers.Wait()
		wantCommits := [][]string{{"A", "B"}, {"A"}, {"B"}, {"W"}}
		if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, wantCommits) {
			t.Fatalf("preflush commits = %v, want %v", got, wantCommits)
		}

		tl := rt.TakeTally(time.Date(2026, 12, 16, 1, 6, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 6, 20, 0, time.UTC), 50, false)
		if tl.Rounds != 1 || tl.Attempts != 4 || tl.Failures != 1 || tl.Successes != 3 || tl.Skipped != 0 ||
			tl.MaxBatch != 2 || tl.MaxBatchMs <= 0 || tl.MaxRoundMs < tl.MaxBatchMs {
			t.Fatalf("preflush tally = %+v", tl)
		}

		// Slow round (20ms) followed by faster round (1ms) in same minute -> rounds=2, max_round_ms=20.
		t1 := time.Date(2026, 12, 16, 1, 6, 10, 0, time.UTC)
		clock.mu.Lock()
		clock.t = t1
		clock.mu.Unlock()
		var roundDur time.Duration
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			clock.advance(roundDur)
			return nil, time.Time{}, nil, false
		}
		roundDur = 20 * time.Millisecond
		handleAll(rt, on(t, store.LeaseRef{Workspace: "ws-A", LeaseID: "A"}, refund(2, "r2")))
		rt.round(context.Background())
		roundDur = 1 * time.Millisecond
		handleAll(rt, on(t, store.LeaseRef{Workspace: "ws-A", LeaseID: "A"}, refund(3, "r3")))
		rt.round(context.Background())
		tl2 := rt.TakeTally(time.Date(2026, 12, 16, 1, 7, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 7, 20, 0, time.UTC), 60, true)
		if tl2.Rounds != 2 || tl2.MaxRoundMs != 20 {
			t.Fatalf("slow-then-fast tally = %+v, want Rounds=2 MaxRoundMs=20", tl2)
		}
	}))

	// (d) Cancellation invariants, queued-handler gap, and beforeRecover spawn gate (S34).
	t.Run("cancellation invariants", func(t *testing.T) {
		t0 := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
		rA := store.LeaseRef{Workspace: "ws-A", LeaseID: "A"}
		rB := store.LeaseRef{Workspace: "ws-B", LeaseID: "B"}
		rC := store.LeaseRef{Workspace: "ws-C", LeaseID: "C"}
		refB, refM := measureOpenLease(t, rA, refund(1, "r"))
		refBB, refBM := measureOpenLease(t, rB, refund(1, "r"))
		setB, setM := measureOpenLease(t, rB, settle(1, "s", 1, 0))
		setCB, setCM := measureOpenLease(t, rC, settle(1, "s", 1, 0))
		if refB != refBB || refM != refBM {
			t.Fatalf("refund cost mismatch: A=(%d,%d) B=(%d,%d)", refB, refM, refBB, refBM)
		}

		for _, mode := range []string{"byte_preflush", "mut_preflush", "oversize_preflush", "solo_fallback", "trailing"} {
			t.Run(mode, bubbled(func(t *testing.T) {
				clock := &fakeClock{t: t0}
				ms := newMemStore()
				ms.now = clock.now
				for _, r := range []store.LeaseRef{rA, rB, rC} {
					ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
				}
				capB, capM := store.MaxCommitBytes, store.MaxCommitMutations
				switch mode {
				case "byte_preflush":
					capB = refB
					if 2*refB <= capB || 3*refM > capM {
						t.Fatalf("byte_preflush precondition failed")
					}
				case "mut_preflush":
					capM = refM
					if 2*refB+setCB > capB || 2*refM <= capM || setCM <= capM {
						t.Fatalf("mut_preflush precondition failed")
					}
				case "oversize_preflush":
					capM = refM
					if refB+setB > capB || setM <= capM {
						t.Fatalf("oversize_preflush precondition failed")
					}
				}
				var recoverCalled atomic.Bool
				var recoverSpawns atomic.Int32
				lockW := newLeaseLockWatcher()
				rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
					c.maxCommitBytes = capB
					c.maxCommitMutations = capM
					c.beforeRecover = func() { recoverCalled.Store(true) }
					c.onRecoverSpawn = func() { recoverSpawns.Add(1) }
					c.onLeaseLockWait = lockW.hook
				})
				recFor := func(id string) record.Record {
					if (mode == "mut_preflush" && id == "C") || (mode == "oversize_preflush" && id == "B") {
						return settle(1, "s", 1, 0)
					}
					return refund(1, "r")
				}
				var ds []*fakeDelivery
				for _, r := range []store.LeaseRef{rA, rB, rC} {
					d := on(t, r, recFor(r.LeaseID))
					ds = append(ds, d)
					handleAll(rt, d)
				}
				if mode == "solo_fallback" {
					hC := rt.held("C")
					hC.mu.Lock()
					hC.quarantined = true
					hC.mu.Unlock()
				}
				loadsBefore := ms.getLoadCalls()
				ctx, cancel := context.WithCancel(context.Background())
				if mode == "trailing" {
					// Hold C while capacity-paused so commitAll buffers [A, B], blocks on
					// C.mu, observes cancellation on wakeup, and exits through the real
					// trailing flushBatch and releaseBatch path.
					hA, hB, hC := rt.held("A"), rt.held("B"), rt.held("C")
					hC.mu.Lock()
					release := sync.OnceFunc(hC.mu.Unlock)
					defer release() // for the round, if the test fails
					hC.setPaused(true, false)
					var inv int
					done := make(chan struct{})
					go func() {
						inv = rt.commitAll(ctx)
						close(done)
					}()
					noTime(t, "contending", func() { lockW.wait(t, "commitAll", "C", done, "trailing commitAll on C") })
					cancel()
					release()
					noTime(t, "trailing commitAll", func() { <-done })
					rt.workers.Wait()
					for _, h := range []*held{hA, hB, hC} {
						if !h.mu.TryLock() {
							t.Fatalf("trailing left %s.mu locked", h.id)
						}
						if h.recovering {
							h.mu.Unlock()
							t.Fatalf("trailing left %s.recovering set", h.id)
						}
						if h != hC && (h.paused || h.drainPaused) {
							h.mu.Unlock()
							t.Fatalf("trailing left %s paused=%v drainPaused=%v", h.id, h.paused, h.drainPaused)
						}
						h.mu.Unlock()
					}
					if inv != 0 || len(ms.getCommits()) != 0 || hA.lease != nil || hB.lease != nil || hC.lease == nil ||
						!slices.Equal(acks(ds...), []int{0, 0, 0}) {
						t.Fatalf("trailing: inv=%d calls=%d nil=[%v %v %v] acks=%v",
							inv, len(ms.getCommits()), hA.lease == nil, hB.lease == nil, hC.lease == nil, acks(ds...))
					}
					if recoverCalled.Load() || recoverSpawns.Load() != 0 || ms.getLoadCalls() != loadsBefore {
						t.Fatalf("trailing spawned recovery: called=%v spawns=%d loads=%d->%d",
							recoverCalled.Load(), recoverSpawns.Load(), loadsBefore, ms.getLoadCalls())
					}
					tl := rt.TakeTally(minuteEnd(t0), t0.Add(time.Minute), 60, true)
					if tl.Attempts != 1 || tl.Skipped != 1 || tl.Successes != 0 || tl.Failures != 0 {
						t.Fatalf("trailing tally = %+v", tl)
					}
					// Also verify flushBatch directly clears all trailing batch accumulators
					// and releases locks without spawning recovery on a canceled context.
					msF := newMemStore()
					var fCalled atomic.Bool
					var fSpawns atomic.Int32
					rtF, _, _ := newOfflineRuntime(t, msF, &fakeClock{t: t0}, func(c *Config) {
						c.beforeRecover = func() { fCalled.Store(true) }
						c.onRecoverSpawn = func() { fSpawns.Add(1) }
					})
					h1, _ := makeHeldLease(t, rA, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "r"))
					h2, _ := makeHeldLease(t, rB, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "r"))
					h1.mu.Lock()
					h2.mu.Lock()
					batch := []*held{h1, h2}
					reqs := []store.CommitRequest{h1.lease.Request(), h2.lease.Request()}
					budget := commitBudget{bytes: 1234, mutations: 56}
					fInv := rtF.flushBatch(ctx, &batch, &reqs, &budget)
					rtF.workers.Wait()
					if fInv != 0 || len(batch) != 0 || len(reqs) != 0 || budget != (commitBudget{}) {
						t.Fatalf("flushBatch reset: inv=%d batch=%d reqs=%d budget=%+v",
							fInv, len(batch), len(reqs), budget)
					}
					if !h1.mu.TryLock() || !h2.mu.TryLock() {
						t.Fatal("flushBatch left mutex locked on canceled flush")
					}
					h1Nil, h2Nil := h1.lease == nil, h2.lease == nil
					h1Rec, h2Rec := h1.recovering, h2.recovering
					h1.mu.Unlock()
					h2.mu.Unlock()
					if !h1Nil || !h2Nil || h1Rec || h2Rec || fCalled.Load() || fSpawns.Load() != 0 {
						t.Fatalf("flushBatch state: nil=[%v %v] rec=[%v %v] called=%v spawns=%d",
							h1Nil, h2Nil, h1Rec, h2Rec, fCalled.Load(), fSpawns.Load())
					}
					return
				}
				var calls int
				ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
					calls++
					if mode == "solo_fallback" {
						if calls == 1 {
							return nil, time.Time{}, status.Error(codes.InvalidArgument, "primary"), true
						}
						cancel() // cancel during first solo fallback; second solo must be skipped
						return nil, time.Time{}, status.Error(codes.Unavailable, "solo1"), true
					}
					cancel()
					return nil, time.Time{}, nil, false
				}
				rt.commitAll(ctx)
				rt.workers.Wait()
				if recoverCalled.Load() || recoverSpawns.Load() != 0 || ms.getLoadCalls() != loadsBefore {
					t.Fatalf("%s spawned recovery: called=%v spawns=%d loads=%d->%d",
						mode, recoverCalled.Load(), recoverSpawns.Load(), loadsBefore, ms.getLoadCalls())
				}
				tl := rt.TakeTally(minuteEnd(t0), t0.Add(time.Minute), 60, true)
				rt.tallyMu.Lock()
				streak := rt.failStreak
				rt.tallyMu.Unlock()
				if mode == "solo_fallback" {
					if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, [][]string{{"A", "B"}, {"A"}}) {
						t.Fatalf("solo_fallback calls = %v, want [[A B] [A]]", got)
					}
					if !slices.Equal(acks(ds...), []int{0, 0, 0}) {
						t.Fatalf("solo_fallback acks = %v, want [0 0 0]", acks(ds...))
					}
					if tl.Attempts != 3 || tl.Failures != 2 || tl.Skipped != 1 || tl.Successes != 0 || streak != 0 ||
						!reflect.DeepEqual(tl.FailureClasses, map[string]int64{"InvalidArgument": 1, "Unavailable": 1}) {
						t.Fatalf("solo_fallback tally = %+v streak=%d", tl, streak)
					}
					for _, id := range []string{"A", "B"} {
						if rt.held(id).lease != nil {
							t.Fatalf("solo_fallback %s lease not dropped", id)
						}
					}
				} else {
					if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, [][]string{{"A"}}) {
						t.Fatalf("%s calls = %v, want [[A]]", mode, got)
					}
					if !slices.Equal(acks(ds...), []int{1, 0, 0}) {
						t.Fatalf("%s acks = %v, want [1 0 0]", mode, acks(ds...))
					}
					if tl.Attempts != 1 || tl.Successes != 1 || tl.Failures != 0 || tl.Skipped != 0 || streak != 0 {
						t.Fatalf("%s tally = %+v streak=%d", mode, tl, streak)
					}
					if rt.held("A").lease == nil {
						t.Fatalf("%s committed A lease unexpectedly nil", mode)
					}
				}
				alertsMu.Lock()
				for _, a := range *alerts {
					if a.what == AlertCommitTooLarge || a.what == AlertLeaseQuarantined {
						t.Fatalf("%s unexpected alert: %+v", mode, a)
					}
				}
				alertsMu.Unlock()
				for _, id := range []string{"A", "B", "C"} {
					h := rt.held(id)
					if !h.mu.TryLock() {
						t.Fatalf("%s mutex left locked", id)
					}
					if h.recovering || h.paused || h.drainPaused {
						t.Fatalf("%s flags: recovering=%v paused=%v drainPaused=%v", id, h.recovering, h.paused, h.drainPaused)
					}
					h.mu.Unlock()
				}
			}))
		}

		// Queued-handler gap fixture: (1) dirty, (2) clean, (3) cancel after dirty commit before StopForGap.
		for _, gmode := range []string{"dirty", "clean", "after_commit"} {
			t.Run("gap/"+gmode, bubbled(func(t *testing.T) {
				clock := &fakeClock{t: t0}
				ms := newMemStore()
				ms.now = clock.now
				r := store.LeaseRef{Workspace: "ws-g", LeaseID: "LG"}
				ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
				lockW := newLeaseLockWatcher()
				rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
					c.maxCommitMutations = 10 // dirty lease would be oversized if alertOversize fired
					c.onLeaseLockWait = lockW.hook
				})
				var d1 *fakeDelivery
				if gmode == "dirty" || gmode == "after_commit" {
					d1 = on(t, r, refund(1, "a1"))
					handleAll(rt, d1)
				} else {
					handleAll(rt, on(t, r, refund(1, "a1")))
					round(rt)
					rt.TakeTally(minuteEnd(t0), t0.Add(time.Minute), 60, false)
					clock.advance(time.Minute)
					alertsMu.Lock()
					*alerts = nil
					alertsMu.Unlock()
				}
				dGap := on(t, r, refund(3, "a3"))
				ctx, cancel := context.WithCancel(context.Background())
				if gmode == "after_commit" {
					ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
						ms.mu.Lock()
						res, ts := ms.applyCommitLocked(reqs)
						ms.mu.Unlock()
						cancel()
						return res, ts, nil, true
					}
					rt.handle(ctx, dGap)
					if d1.acked() != 1 || dGap.acked() != 0 || ms.getStopForGapCalls() != 0 || rt.held(r.LeaseID).lease != nil {
						t.Fatalf("after_commit: d1=%d dGap=%d stopForGap=%d lease=%v",
							d1.acked(), dGap.acked(), ms.getStopForGapCalls(), rt.held(r.LeaseID).lease)
					}
					tl := rt.TakeTally(minuteEnd(clock.now()), clock.now().Add(time.Minute), 60, true)
					if tl.Attempts != 1 || tl.Successes != 1 || tl.Skipped != 0 {
						t.Fatalf("after_commit tally = %+v", tl)
					}
					alertsMu.Lock()
					if slices.ContainsFunc(*alerts, func(a alertEntry) bool { return a.what == AlertGap }) {
						t.Fatalf("after_commit emitted AlertGap: %+v", *alerts)
					}
					alertsMu.Unlock()
					return
				}
				// Start handler while ctx is live, wait until it is actually blocked on h.mu, then cancel.
				h := rt.held(r.LeaseID)
				h.mu.Lock()
				release := sync.OnceFunc(h.mu.Unlock)
				defer release() // for the handler, if the test fails
				done := make(chan struct{})
				go func() {
					rt.handle(ctx, dGap)
					close(done)
				}()
				noTime(t, "contending", func() { lockW.wait(t, "handle", r.LeaseID, done, "queued gap handle") })
				cancel()
				release()
				noTime(t, "gap handle", func() { <-done })
				if !h.mu.TryLock() {
					t.Fatalf("%s left h.mu locked", gmode)
				}
				leaseNil, recov, paused := h.lease == nil, h.recovering, h.paused
				h.mu.Unlock()
				if ms.getStopForGapCalls() != 0 || !leaseNil || recov || paused || dGap.acked() != 0 {
					t.Fatalf("%s: stopForGap=%d leaseNil=%v recov=%v paused=%v dGap=%d",
						gmode, ms.getStopForGapCalls(), leaseNil, recov, paused, dGap.acked())
				}
				alertsMu.Lock()
				if len(*alerts) != 0 {
					t.Fatalf("%s unexpected alerts: %+v", gmode, *alerts)
				}
				alertsMu.Unlock()
				tl := rt.TakeTally(minuteEnd(clock.now()), clock.now().Add(time.Minute), 60, true)
				if gmode == "dirty" {
					if len(ms.getCommits()) != 0 || d1.acked() != 0 || tl.Attempts != 1 || tl.Skipped != 1 || tl.Failures != 0 || tl.Successes != 0 {
						t.Fatalf("dirty gap: commits=%d d1=%d tl=%+v", len(ms.getCommits()), d1.acked(), tl)
					}
				} else {
					if len(ms.getCommits()) != 1 || tl.Attempts != 0 || tl.Skipped != 0 {
						t.Fatalf("clean gap: commits=%d tl=%+v", len(ms.getCommits()), tl)
					}
				}
			}))
		}

		// Cancel between claimRecovery+unlock and rt.recover across every beforeRecover
		// call site, observing worker creation directly with a live positive control.
		for _, site := range []string{"releaseBatch", "clean_member", "dropped_member"} {
			for _, doCancel := range []bool{true, false} {
				label := "beforeRecover/" + site + "/live"
				if doCancel {
					label = "beforeRecover/" + site + "/canceled"
				}
				t.Run(label, func(t *testing.T) {
					clockR := &fakeClock{t: t0}
					msR := newMemStore()
					rR := store.LeaseRef{Workspace: "ws-r", LeaseID: "LR"}
					msR.addLease(store.Lease{Ref: rR, State: "open", Allocation: 1000, Granted: 1000})
					ctxR, cancelR := context.WithCancel(context.Background())
					defer cancelR()
					var hookCalled atomic.Bool
					var recoverSpawns atomic.Int32
					rtR, _, _ := newOfflineRuntime(t, msR, clockR, func(c *Config) {
						c.beforeRecover = func() {
							hookCalled.Store(true)
							if doCancel {
								cancelR()
							}
						}
						c.onRecoverSpawn = func() {
							recoverSpawns.Add(1)
						}
					})
					var dR *fakeDelivery
					switch site {
					case "releaseBatch":
						msR.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
							return nil, time.Time{}, errInjected, true
						}
						dR = on(t, rR, refund(1, "a"))
						handleAll(rtR, dR)
					case "clean_member":
						loaded, err := msR.Load(context.Background(), rR)
						if err != nil {
							t.Fatal(err)
						}
						l, err := Load(rR, loaded, rtR.cfg.Skew)
						if err != nil {
							t.Fatal(err)
						}
						rec := refund(1, "a")
						rec.Lease = rR.LeaseID
						dR = on(t, rR, refund(1, "a"))
						h := &held{id: rR.LeaseID, ref: rR, lease: l, pending: []*handled{{d: dR, r: rec, receivedAt: t0}}}
						rtR.leases[rR.LeaseID] = h
						accountPending(rtR, h)
					case "dropped_member":
						h, ds := makeHeldLease(t, rR, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a"))
						dR = ds[0]
						h.lease = nil
						rtR.leases[rR.LeaseID] = h
						accountPending(rtR, h)
					}
					loadsBeforeR := msR.getLoadCalls()
					rtR.commitAll(ctxR)
					rtR.workers.Wait()
					if !hookCalled.Load() {
						t.Fatal("beforeRecover not called")
					}
					wantSpawns := int32(1)
					if doCancel {
						wantSpawns = 0
					}
					if got := recoverSpawns.Load(); got != wantSpawns {
						t.Fatalf("recovery worker spawns = %d, want %d", got, wantSpawns)
					}
					wantLoads := loadsBeforeR
					if !doCancel && site != "clean_member" {
						wantLoads = loadsBeforeR + 1
					}
					if msR.getLoadCalls() != wantLoads {
						t.Fatalf("loads = %d, want %d (before=%d)", msR.getLoadCalls(), wantLoads, loadsBeforeR)
					}
					if dR.acked() != 0 {
						t.Fatalf("uncommitted delivery acked = %d, want 0", dR.acked())
					}
					if cnt, _, _ := rtR.PendingSnapshot(clockR.now()); cnt != 1 {
						t.Fatalf("pending count = %d, want 1", cnt)
					}
					hR := rtR.held(rR.LeaseID)
					if !hR.mu.TryLock() {
						t.Fatal("hR.mu left locked")
					}
					defer hR.mu.Unlock()
					if hR.recovering || hR.paused || hR.drainPaused || hR.capacityPaused.Load() {
						t.Fatalf("hR flags after recover: recov=%v paused=%v drain=%v cap=%v",
							hR.recovering, hR.paused, hR.drainPaused, hR.capacityPaused.Load())
					}
					if doCancel {
						if site == "clean_member" {
							if hR.lease == nil || hR.lease.Dirty() || hR.applied != 0 {
								t.Fatalf("canceled clean_member state: lease=%v dirty=%v applied=%d",
									hR.lease, hR.lease != nil && hR.lease.Dirty(), hR.applied)
							}
						} else if hR.lease != nil {
							t.Fatalf("canceled %s lease = %v, want nil", site, hR.lease)
						}
					} else if hR.lease == nil || !hR.lease.Dirty() || hR.applied != 1 {
						t.Fatalf("live %s state: lease=%v dirty=%v applied=%d",
							site, hR.lease, hR.lease != nil && hR.lease.Dirty(), hR.applied)
					}
				})
			}
		}
	})

	// (e) Shutdown while paused (owner path; drainPaused covered in TestS1OfflineOpenToDrainingAndPausedEdgeCases).
	t.Run("shutdown while paused", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			clock := &fakeClock{t: start}
			w1Len := len(encoded(load(t, "open").terminalWinner(settle(1, "a1", 10, 0))))
			w2Len := len(encoded(load(t, "open").terminalWinner(settle(2, "a2", 10, 0))))
			packCap := emptyPackBytes + w1Len + 1
			if emptyPackBytes+w1Len > packCap || emptyPackBytes+w1Len+1+w2Len <= packCap {
				t.Fatalf("packCap precondition: w1=%d w2=%d cap=%d", w1Len, w2Len, packCap)
			}
			ms := newMemStore()
			r := store.LeaseRef{Workspace: "ws-sp", LeaseID: "L-sp"}
			ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
			rt, _, _ := newOfflineRuntime(t, ms, clock, func(c *Config) { c.maxPackBytes = packCap })
			src := newRedeliveringSource()
			handled := make(chan string, 4)
			src.onHandled = func(d *lapsingDelivery) { handled <- d.msgID }
			enc := func(seq int64, auth string) []byte {
				rec := settle(seq, auth, 10, 0)
				rec.Lease = r.LeaseID
				b, _ := record.Encode(rec)
				return b
			}
			d1 := src.send("m1", r.LeaseID, enc(1, "a1"), start)
			d2 := src.send("m2", r.LeaseID, enc(2, "a2"), start)
			done := make(chan error, 1)
			go func() { done <- rt.Run(context.Background(), src) }()
			var gotHandled []string
			noTime(t, "both deliveries", func() { gotHandled = []string{<-handled, <-handled} })
			if !slices.Equal(gotHandled, []string{"m1", "m2"}) {
				t.Fatalf("handled = %v, want [m1 m2]", gotHandled)
			}
			h := rt.held(r.LeaseID)
			h.mu.Lock()
			if !h.paused || h.drainPaused || !h.capacityPaused.Load() || h.applied != 1 || len(h.pending) != 2 {
				t.Fatalf("owner paused state before shutdown: paused=%v drain=%v cap=%v applied=%d pending=%d",
					h.paused, h.drainPaused, h.capacityPaused.Load(), h.applied, len(h.pending))
			}
			h.mu.Unlock()
			if len(ms.getCommits()) != 0 {
				t.Fatalf("unexpected commit before shutdown: %d", len(ms.getCommits()))
			}
			src.stop()
			returnsAtOnce(t, done)
			_, packs, money, _ := ms.snapshot(r)
			if d1.acked.Load() != 0 || d2.acked.Load() != 0 || len(ms.getCommits()) != 0 ||
				len(packs) != 0 || len(money) != 0 {
				t.Fatalf("shutdown side effects: acks=[%d %d] commits=%d packs=%d money=%+v",
					d1.acked.Load(), d2.acked.Load(), len(ms.getCommits()), len(packs), money)
			}
			// Fresh Runtime completes on redelivery emitting each winner and MoneyOp once.
			rt2, _, _ := newOfflineRuntime(t, ms, clock)
			d1b := on(t, r, settle(1, "a1", 10, 0))
			d2b := on(t, r, settle(2, "a2", 10, 0))
			handleAll(rt2, d1b, d2b)
			round(rt2)
			_, packs, money, _ = ms.snapshot(r)
			wantMoney := []store.MoneyOp{store.Book(10, 0), store.Book(10, 0)}
			if !slices.Equal(acks(d1b, d2b), []int{1, 1}) || rt2.held(r.LeaseID).paused || !reflect.DeepEqual(money, wantMoney) {
				t.Fatalf("recovery after shutdown: acks=%v paused=%v money=%+v, want %+v",
					acks(d1b, d2b), rt2.held(r.LeaseID).paused, money, wantMoney)
			}
			assertPacksWinners(t, "shutdown paused recovery", packs, 1, map[string]string{"a1": "o1", "a2": "o2"})
		})
	})

	// (g) Shutdown flush ordering & FlushTally never blocks on wedged h.mu.
	t.Run("shutdown flush and wedged h.mu", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedAt := time.Date(2026, 12, 16, 1, 9, 30, 0, time.UTC)
			clock := &fakeClock{t: time.Date(2026, 12, 16, 1, 10, 10, 0, time.UTC)}
			ms := newMemStore()
			r := store.LeaseRef{Workspace: "ws-fl", LeaseID: "L-fl"}
			ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
			rt, _, _ := newOfflineRuntime(t, ms, clock)
			startupEnd := rt.InitTally(startedAt)
			if !startupEnd.Equal(time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC)) {
				t.Fatalf("startupEnd = %v", startupEnd)
			}
			rt.TakeTally(startupEnd, time.Date(2026, 12, 16, 1, 10, 20, 0, time.UTC), 30, false)
			// Commit finishes at 01:10:50Z; shutdown at 01:11:10Z (01:11:00Z is complete-in-grace, 01:12:00Z partial 10s).
			rt.beginAttempt()
			rt.recordAttempt(time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC), attemptRecord{attempts: 1, successes: 1})
			// Lock h.mu permanently to simulate a wedged Store call holding h.mu.
			h := rt.held(r.LeaseID)
			h.mu.Lock()
			defer h.mu.Unlock()
			var flushed []Tally
			noTime(t, "FlushTally while h.mu is locked", func() {
				flushed = rt.FlushTally(time.Date(2026, 12, 16, 1, 11, 10, 0, time.UTC), startedAt)
			})
			if len(flushed) != 2 {
				t.Fatalf("flushed len = %d, want 2", len(flushed))
			}
			if flushed[0].WindowEnd != time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC) || flushed[0].PeriodSeconds != 60 || flushed[0].Successes != 1 {
				t.Fatalf("flushed[0] = %+v", flushed[0])
			}
			if flushed[1].WindowEnd != time.Date(2026, 12, 16, 1, 12, 0, 0, time.UTC) || flushed[1].PeriodSeconds != 10 {
				t.Fatalf("flushed[1] = %+v", flushed[1])
			}
			// Second FlushTally emits nothing (no duplicates).
			if again := rt.FlushTally(time.Date(2026, 12, 16, 1, 11, 10, 0, time.UTC), startedAt); len(again) != 0 {
				t.Fatalf("second FlushTally = %+v, want empty", again)
			}
		})
	})
}

// An attempt that ends after its minute was told goes to the next one, at
// once: it waits neither for the store nor for a later tally, whether or not
// the store gave it the commit's statistics.
func TestAnAttemptThatEndsAfterItsMinuteTakesNoTime(t *testing.T) {
	for _, point := range []string{"after the store", "after the commit"} {
		for _, stats := range []string{"stats", "nil stats", "no callback"} {
			t.Run(point+"/"+stats, instant(func(t *testing.T) {
				r := store.LeaseRef{Workspace: "ws-late", LeaseID: "L-late"}
				lease := store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000}
				clock := &fakeClock{t: time.Date(2026, 12, 16, 1, 9, 59, 0, time.UTC)}
				ms := newMemStore()
				ms.now = clock.now
				ms.addLease(lease)
				paused, resume := make(chan struct{}), make(chan struct{})
				hold := func(at string) {
					if at == point {
						close(paused)
						<-resume
					}
				}
				wrap := &funcStore{
					Store: ms,
					commit: func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
						res, ts, err := ms.Commit(ctx, reqs)
						stat := store.CommitStat{FirstLease: r.LeaseID, Committed: 1, EstBytes: 100, EstMutations: 40,
							ChargedWinners: 1}
						switch stats {
						case "stats":
							stat.StatsPresent, stat.ActualMutations = true, 38
							store.CommitStatSink(ctx)(stat)
						case "nil stats":
							store.CommitStatSink(ctx)(stat)
						}
						hold("after the store")
						return res, ts, err
					},
				}
				rt, _, _ := newOfflineRuntime(t, wrap, clock, func(c *Config) {
					c.afterCommit = func() { hold("after the commit") }
				})
				rt.InitTally(time.Date(2026, 12, 16, 1, 9, 30, 0, time.UTC))
				h, _ := makeHeldLease(t, r, lease, settle(1, "a", 10, 0))
				accountPending(rt, h)
				done := make(chan struct{})
				go func() {
					rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
						func(h *held) int { return h.applied })
					close(done)
				}()
				within(t, "paused", func() { <-paused })
				minute := func(m int) Tally {
					end := time.Date(2026, 12, 16, 1, m, 0, 0, time.UTC)
					return rt.TakeTally(end, end.Add(20*time.Second), 60, m > 10)
				}
				for m := 10; m <= 12; m++ {
					if tl := minute(m); tl.InFlight != 1 || tl.Attempts != 0 || tl.LateAttempts != 0 || tl.LateTotal != 0 {
						t.Fatalf("minute %d, the attempt under way = %+v", m, tl)
					}
				}
				close(resume)
				within(t, "the attempt", func() { <-done })
				tl := minute(13)
				if tl.InFlight != 0 || tl.Attempts != 1 || tl.Successes != 1 || tl.CommittedLeases != 1 || tl.Refusals != 0 ||
					tl.LateAttempts != 1 || tl.LateTotal != 1 {
					t.Fatalf("minute 13, the attempt over = %+v", tl)
				}
				type counts struct{ callbacks, missing, absent, actual, charged int64 }
				want := map[string]counts{
					"stats":       {callbacks: 1, actual: 38, charged: 1},
					"nil stats":   {callbacks: 1, absent: 1, charged: 1},
					"no callback": {missing: 1},
				}[stats]
				got := counts{tl.StatsCallbacks, tl.StatsMissingCallbacks, tl.StatsNil, tl.ActualMutMax, tl.ShapeChargedAccounting}
				if got != want {
					t.Fatalf("minute 13, the statistics = %+v, want %+v", got, want)
				}
			}))
		}
	}
}

func TestTallyRotationAndM29M30DecisionBoundaries(t *testing.T) {
	// (f)(1) Several rotations while attempt is suspended (between sink and Commit return, and in afterCommit).
	for _, point := range []string{"after_sink", "after_commit"} {
		t.Run("suspended/"+point, func(t *testing.T) {
			db, s := newFakeAuditorStore(t)
			r := store.LeaseRef{Workspace: "ws-rot", LeaseID: "L-rot"}
			addFakeLease(db, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000},
				[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
			cts := time.Date(2026, 12, 16, 1, 9, 59, 0, time.UTC)
			db.onCommit = func(call int, req *spannerpb.CommitRequest) (*spannerpb.CommitResponse, error) {
				return &spannerpb.CommitResponse{
					CommitTimestamp: timestamppb.New(cts),
					CommitStats:     &spannerpb.CommitResponse_CommitStats{MutationCount: 40},
				}, nil
			}
			paused := make(chan struct{})
			resume := make(chan struct{})
			wrap := &funcStore{
				Store: s,
				commit: func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
					res, ts, err := s.Commit(ctx, reqs) // sink already invoked synchronously before returning
					if point == "after_sink" {
						close(paused)
						<-resume
					}
					return res, ts, err
				},
			}
			clock := &fakeClock{t: cts}
			rt, _, _ := newOfflineRuntime(t, wrap, clock, func(c *Config) {
				if point == "after_commit" {
					c.afterCommit = func() {
						close(paused)
						<-resume
					}
				}
			})
			rt.InitTally(time.Date(2026, 12, 16, 1, 9, 30, 0, time.UTC))
			h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, settle(1, "a", 10, 0))
			accountPending(rt, h)
			done := make(chan struct{})
			go func() {
				rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
					func(h *held) int { return h.applied })
				close(done)
			}()
			within(t, "paused", func() { <-paused })
			for _, m := range []int{10, 11, 12} {
				end := time.Date(2026, 12, 16, 1, m, 0, 0, time.UTC)
				tl := rt.TakeTally(end, end.Add(20*time.Second), 60, m > 10)
				if tl.Attempts != 0 || tl.Successes != 0 || tl.StatsCallbacks != 0 || tl.InFlight != 1 || tl.LateAttempts != 0 || tl.LateTotal != 0 {
					t.Fatalf("minute %02d while suspended = %+v", m, tl)
				}
			}
			close(resume)
			within(t, "done", func() { <-done })
			tl13 := rt.TakeTally(time.Date(2026, 12, 16, 1, 13, 0, 0, time.UTC),
				time.Date(2026, 12, 16, 1, 13, 20, 0, time.UTC), 60, true)
			if tl13.Attempts != 1 || tl13.Successes != 1 || tl13.StatsCallbacks != 1 || tl13.CommittedLeases != 1 ||
				tl13.ShapeChargedAccounting != 1 || tl13.InFlight != 0 || tl13.LateAttempts != 1 || tl13.LateTotal != 1 {
				t.Fatalf("tl13 = %+v", tl13)
			}
			tl14 := rt.TakeTally(time.Date(2026, 12, 16, 1, 14, 0, 0, time.UTC),
				time.Date(2026, 12, 16, 1, 14, 20, 0, time.UTC), 60, true)
			if tl14.LateAttempts != 0 || tl14.LateTotal != 1 || tl14.InFlight != 0 {
				t.Fatalf("tl14 = %+v", tl14)
			}
			// Second late attempt yields late_total == 2.
			rt.beginAttempt()
			rt.recordAttempt(time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC), attemptRecord{attempts: 1, successes: 1})
			tl15 := rt.TakeTally(time.Date(2026, 12, 16, 1, 15, 0, 0, time.UTC),
				time.Date(2026, 12, 16, 1, 15, 20, 0, time.UTC), 60, true)
			if tl15.LateAttempts != 1 || tl15.LateTotal != 2 {
				t.Fatalf("tl15 = %+v", tl15)
			}
		})
	}

	// (f)(2) InitTally across a minute boundary + within-grace placement + lost reply after sink.
	t.Run("init boundary, within-grace, and lost reply after sink", func(t *testing.T) {
		db, s := newFakeAuditorStore(t)
		r := store.LeaseRef{Workspace: "ws-init", LeaseID: "L-init"}
		addFakeLease(db, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000},
			[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
		cts := time.Date(2026, 12, 16, 1, 9, 59, 500_000_000, time.UTC)
		db.onCommit = func(call int, req *spannerpb.CommitRequest) (*spannerpb.CommitResponse, error) {
			return &spannerpb.CommitResponse{
				CommitTimestamp: timestamppb.New(cts),
				CommitStats:     &spannerpb.CommitResponse_CommitStats{MutationCount: 38},
			}, nil
		}
		var loseReply bool
		wrap := &funcStore{
			Store: s,
			commit: func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
				res, ts, err := s.Commit(ctx, reqs) // sink runs
				if loseReply {
					return nil, time.Time{}, errInjected
				}
				return res, ts, err
			},
		}
		startedAt := time.Date(2026, 12, 16, 1, 9, 59, 0, time.UTC)
		clock := &fakeClock{t: time.Date(2026, 12, 16, 1, 10, 5, 0, time.UTC)}
		rt, _, _ := newOfflineRuntime(t, wrap, clock)
		startupEnd := rt.InitTally(startedAt)
		if !startupEnd.Equal(time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC)) {
			t.Fatalf("startupEnd = %v", startupEnd)
		}
		h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a"))
		accountPending(rt, h)
		rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
			func(h *held) int { return h.applied })
		// Also commit at 01:10:01Z -> lands in 01:11:00Z.
		cts = time.Date(2026, 12, 16, 1, 10, 1, 0, time.UTC)
		h2, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "b"))
		accountPending(rt, h2)
		rt.runCommit(context.Background(), []*held{h2}, []store.CommitRequest{h2.lease.Request()},
			func(h *held) int { return h.applied })
		// Lost reply after sink invocation -> failures == 1, stats_callbacks == 0.
		loseReply = true
		h3, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "c"))
		accountPending(rt, h3)
		rt.runCommit(context.Background(), []*held{h3}, []store.CommitRequest{h3.lease.Request()},
			func(h *held) int { return h.applied })
		loseReply = false

		tl0 := rt.TakeTally(startupEnd, time.Date(2026, 12, 16, 1, 10, 20, 0, time.UTC),
			min(59, max(0, int64(startupEnd.Sub(startedAt).Seconds()))), false)
		if tl0.PeriodSeconds != 1 || tl0.Successes != 1 || tl0.LateAttempts != 0 || tl0.LateTotal != 0 {
			t.Fatalf("tl0 = %+v", tl0)
		}
		tl1 := rt.TakeTally(time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 11, 20, 0, time.UTC), 60, true)
		if tl1.Successes != 1 || tl1.Failures != 1 || tl1.StatsCallbacks != 1 || tl1.LateTotal != 0 {
			t.Fatalf("tl1 = %+v", tl1)
		}
	})

	// (f)(3) Gate completeness & freeze-time decision-boundary rules.
	t.Run("gate completeness rules", func(t *testing.T) {
		okIn := buildEligibleGateInput(t, nil)
		// Explicitly checks COLLECT_UTC.Truncate(1m) > DECISION_UTC while FREEZE_UTC.Truncate(1m) <= DECISION_UTC.
		if res := evalCanaryGate(okIn); !res.cleared {
			t.Fatalf("expected valid sequence to clear: %v", res.reasons)
		}
		dropIdx := func(lines []string, idx int) []string {
			out := slices.Clone(lines)
			return append(out[:idx], out[idx+1:]...)
		}
		// Missing startup-partial line (index 0).
		bad := okIn
		bad.lines = dropIdx(okIn.lines, 0)
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared with missing startup-partial line")
		}
		// Missing pre-window line (01:00:00Z, index 1).
		bad = okIn
		bad.lines = dropIdx(okIn.lines, 1)
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared with missing pre-window line")
		}
		// Missing DECISION_UTC line (last).
		bad = okIn
		bad.lines = dropIdx(okIn.lines, len(okIn.lines)-1)
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared with missing DECISION_UTC line")
		}
		// Missing line strictly between CUTOFF_UTC (01:11) and DECISION_UTC (01:13).
		bad = okIn
		bad.decisionUTC = time.Date(2026, 12, 16, 1, 13, 0, 0, time.UTC)
		bad.collectUTC = time.Date(2026, 12, 16, 1, 14, 0, 0, time.UTC)
		bad.lines = append(dropIdx(okIn.lines, len(okIn.lines)-1),
			Tally{WindowEnd: bad.decisionUTC, PeriodSeconds: 60}.Line())
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared with gap between CUTOFF_UTC and DECISION_UTC")
		}
		// Missing FREEZE_UTC.
		bad = okIn
		bad.freezeUTC = time.Time{}
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared without FREEZE_UTC")
		}
		// DECISION_UTC < FREEZE_UTC.Truncate(1m).
		bad = okIn
		bad.freezeUTC = time.Date(2026, 12, 16, 1, 13, 1, 0, time.UTC)
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared with DECISION_UTC < FREEZE_UTC.Truncate(1m)")
		}
		// Duplicate window_end.
		bad = okIn
		bad.lines = append(slices.Clone(okIn.lines), okIn.lines[2])
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared with duplicate window_end")
		}
	})

	// (f)(4) M29: failed attempt or zero-timestamp malformed attempt finishing during cutoff grace (01:11:05Z).
	for _, kind := range []string{"failed", "zero_ts_malformed"} {
		t.Run("M29/"+kind, func(t *testing.T) {
			clock := &fakeClock{t: time.Date(2026, 12, 16, 1, 10, 30, 0, time.UTC)}
			ms := newMemStore()
			r := store.LeaseRef{Workspace: "ws-m29", LeaseID: "L-m29"}
			ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				clock.mu.Lock()
				clock.t = time.Date(2026, 12, 16, 1, 11, 5, 0, time.UTC) // during 01:11:00Z emission grace
				clock.mu.Unlock()
				if kind == "failed" {
					return nil, time.Time{}, status.Error(codes.Unavailable, "grace fail"), true
				}
				return []store.CommitResult{{Ref: r, NewVersion: 1, State: "open"}}, time.Time{}, nil, true
			}
			rt, _, _ := newOfflineRuntime(t, ms, clock)
			rt.InitTally(time.Date(2026, 12, 16, 0, 58, 30, 0, time.UTC))
			h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a"))
			accountPending(rt, h)
			rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
				func(h *held) int { return h.applied })

			tl11 := rt.TakeTally(time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC),
				time.Date(2026, 12, 16, 1, 11, 20, 0, time.UTC), 60, true)
			if tl11.InFlight != 0 || tl11.LateTotal != 0 || tl11.Failures != 0 || tl11.Malformed != 0 {
				t.Fatalf("01:11:00Z cutoff should be clean: %+v", tl11)
			}
			tl12 := rt.TakeTally(time.Date(2026, 12, 16, 1, 12, 0, 0, time.UTC),
				time.Date(2026, 12, 16, 1, 12, 20, 0, time.UTC), 60, true)
			if tl12.Failures != 1 || tl12.LateAttempts != 0 || tl12.LateTotal != 0 {
				t.Fatalf("01:12:00Z = %+v", tl12)
			}
			if kind == "zero_ts_malformed" && (tl12.Malformed != 1 || tl12.FailureClasses["malformed"] != 1) {
				t.Fatalf("01:12:00Z malformed = %+v", tl12)
			}
			// Gate holds as incomplete through 01:11:00Z, and holds as failed once 01:12:00Z is collected.
			in := buildEligibleGateInput(t, map[time.Time]Tally{tl11.WindowEnd: tl11, tl12.WindowEnd: tl12})
			inIncomplete := in
			inIncomplete.lines = in.lines[:len(in.lines)-1]
			if res := evalCanaryGate(inIncomplete); res.cleared || !res.hasReason("missing line") {
				t.Fatalf("expected incomplete hold: %+v", res)
			}
			if res := evalCanaryGate(in); res.cleared || !res.hasReason("disqualifying failure") {
				t.Fatalf("expected failed hold: %+v", res)
			}
		})
	}

	// (f)(5) M30: post-cutoff decision-minute suspension, resuming at 01:13:01Z (review nit 1)
	// so COLLECT_UTC = 01:13:00Z precedes in-memory publication as well as summary emission.
	t.Run("M30/post-cutoff decision-minute suspension", func(t *testing.T) {
		db, s := newFakeAuditorStore(t)
		r := store.LeaseRef{Workspace: "ws-m30", LeaseID: "L-m30"}
		addFakeLease(db, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000},
			[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
		db.onCommit = func(call int, req *spannerpb.CommitRequest) (*spannerpb.CommitResponse, error) {
			return &spannerpb.CommitResponse{
				CommitTimestamp: timestamppb.New(time.Date(2026, 12, 16, 1, 11, 59, 0, time.UTC)),
				CommitStats:     nil, // StatsPresent == false
			}, nil
		}
		clock := &fakeClock{t: time.Date(2026, 12, 16, 1, 11, 20, 0, time.UTC)}
		paused := make(chan struct{})
		resume := make(chan struct{})
		wrap := &funcStore{
			Store: s,
			commit: func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
				res, ts, err := s.Commit(ctx, reqs)
				clock.mu.Lock()
				clock.t = time.Date(2026, 12, 16, 1, 12, 5, 0, time.UTC)
				clock.mu.Unlock()
				return res, ts, err
			},
		}
		rt, _, _ := newOfflineRuntime(t, wrap, clock, func(c *Config) {
			c.afterCommit = func() {
				close(paused)
				<-resume
			}
		})
		rt.InitTally(time.Date(2026, 12, 16, 0, 58, 30, 0, time.UTC))
		tl11 := rt.TakeTally(time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 11, 20, 0, time.UTC), 60, true)
		if tl11.InFlight != 0 || tl11.LateTotal != 0 || tl11.StatsNil != 0 || tl11.Failures != 0 || tl11.Malformed != 0 {
			t.Fatalf("tl11 = %+v", tl11)
		}

		// Start attempt belonging to decision minute (commitTs=01:11:59Z, returns 01:12:05Z), suspend before publication.
		clock.mu.Lock()
		clock.t = time.Date(2026, 12, 16, 1, 11, 58, 0, time.UTC)
		clock.mu.Unlock()
		h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a"))
		accountPending(rt, h)
		done := make(chan struct{})
		go func() {
			rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
				func(h *held) int { return h.applied })
			close(done)
		}()
		within(t, "paused in afterCommit", func() { <-paused })

		// Emit DECISION_UTC = 01:12:00Z at 01:12:20Z while suspended.
		tl12 := rt.TakeTally(time.Date(2026, 12, 16, 1, 12, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 12, 20, 0, time.UTC), 60, true)
		if tl12.InFlight != 1 || tl12.StatsNil != 0 || tl12.LateAttempts != 0 || tl12.LateTotal != 0 {
			t.Fatalf("tl12 = %+v", tl12)
		}
		// At COLLECT_UTC = 01:13:00Z (BEFORE in-memory publication and summary emission), gate holds solely on in_flight == 1.
		in := buildEligibleGateInput(t, map[time.Time]Tally{tl11.WindowEnd: tl11, tl12.WindowEnd: tl12})
		in.freezeUTC = time.Date(2026, 12, 16, 1, 11, 25, 0, time.UTC)
		in.decisionUTC = time.Date(2026, 12, 16, 1, 12, 0, 0, time.UTC)
		in.collectUTC = time.Date(2026, 12, 16, 1, 13, 0, 0, time.UTC)
		res := evalCanaryGate(in)
		if res.cleared || len(res.reasons) != 1 || !res.hasReason("DECISION_UTC in_flight > 0") {
			t.Fatalf("at 01:13:00Z expected sole hold on in_flight, got %+v", res)
		}

		// Resume at 01:13:01Z (review nit 1) so recordAttempt routes into 01:13:00Z.
		clock.mu.Lock()
		clock.t = time.Date(2026, 12, 16, 1, 13, 1, 0, time.UTC)
		clock.mu.Unlock()
		close(resume)
		within(t, "attempt completed", func() { <-done })

		tl13 := rt.TakeTally(time.Date(2026, 12, 16, 1, 13, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 13, 20, 0, time.UTC), 60, true)
		if tl13.InFlight != 0 || tl13.StatsNil != 1 || tl13.LateAttempts != 1 || tl13.LateTotal != 1 {
			t.Fatalf("tl13 = %+v", tl13)
		}
		in2 := in
		in2.priorDecUTC = in.decisionUTC
		in2.decisionUTC = time.Date(2026, 12, 16, 1, 13, 0, 0, time.UTC)
		in2.freezeUTC = time.Date(2026, 12, 16, 1, 13, 5, 0, time.UTC)
		in2.collectUTC = time.Date(2026, 12, 16, 1, 14, 0, 0, time.UTC)
		in2.lines = append(slices.Clone(in.lines), tl13.Line())
		res2 := evalCanaryGate(in2)
		if res2.cleared || !res2.hasReason("stats_nil") || !res2.hasReason("late_total > 0") {
			t.Fatalf("at 01:14:00Z expected hold on stats_nil and late_total, got %+v", res2)
		}
	})
}

type commitBarrier struct {
	entered     chan struct{}
	release     chan struct{}
	enterOnce   sync.Once
	releaseOnce sync.Once
}

func newCommitBarrier() *commitBarrier {
	return &commitBarrier{
		entered: make(chan struct{}),
		release: make(chan struct{}),
	}
}

func (b *commitBarrier) enter() {
	b.enterOnce.Do(func() { close(b.entered) })
	<-b.release
}

func (b *commitBarrier) wait(t *testing.T, what string) {
	t.Helper()
	within(t, what, func() { <-b.entered })
}

func (b *commitBarrier) open() {
	b.releaseOnce.Do(func() { close(b.release) })
}

type barrierStore struct {
	Store
	mu           sync.Mutex
	onCommit     func(ctx context.Context, call int, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool)
	commits      [][]store.CommitRequest
	results      [][]store.CommitResult
	errs         []error
	loadN        int
	readLeaseN   int
	loadWinnersN int
	readDrainN   int
	stopForGapN  int
	stopForAgeN  int
	reapN        int
	closeN       int
}

func newBarrierStore(base Store) *barrierStore {
	return &barrierStore{Store: base}
}

func (b *barrierStore) setOnCommit(fn func(ctx context.Context, call int, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool)) {
	b.mu.Lock()
	b.onCommit = fn
	b.mu.Unlock()
}

func (b *barrierStore) Load(ctx context.Context, ref store.LeaseRef) (store.Loaded, error) {
	b.mu.Lock()
	b.loadN++
	b.mu.Unlock()
	return b.Store.Load(ctx, ref)
}

func (b *barrierStore) ReadLease(ctx context.Context, ref store.LeaseRef) (store.Lease, time.Time, error) {
	b.mu.Lock()
	b.readLeaseN++
	b.mu.Unlock()
	return b.Store.ReadLease(ctx, ref)
}

func (b *barrierStore) LoadWinners(ctx context.Context, ref store.LeaseRef) ([]store.Pack, time.Time, error) {
	b.mu.Lock()
	b.loadWinnersN++
	b.mu.Unlock()
	return b.Store.LoadWinners(ctx, ref)
}

func (b *barrierStore) ReadDrainSince(ctx context.Context, ref store.LeaseRef, cursor time.Time) ([]store.DrainRow, time.Time, error) {
	b.mu.Lock()
	b.readDrainN++
	b.mu.Unlock()
	return b.Store.ReadDrainSince(ctx, ref, cursor)
}

func (b *barrierStore) StopForGap(ctx context.Context, ref store.LeaseRef, readVersion, seq int64) (bool, time.Time, error) {
	b.mu.Lock()
	b.stopForGapN++
	b.mu.Unlock()
	return b.Store.StopForGap(ctx, ref, readVersion, seq)
}

func (b *barrierStore) StopForAge(ctx context.Context, ref store.LeaseRef, readVersion int64) (bool, time.Time, error) {
	b.mu.Lock()
	b.stopForAgeN++
	b.mu.Unlock()
	return b.Store.StopForAge(ctx, ref, readVersion)
}

func (b *barrierStore) Reap(ctx context.Context, ref store.LeaseRef, readVersion int64, tickAt time.Time, r store.ReapRow) (store.Refusal, time.Time, error) {
	b.mu.Lock()
	b.reapN++
	b.mu.Unlock()
	return b.Store.Reap(ctx, ref, readVersion, tickAt, r)
}

func (b *barrierStore) CloseLease(ctx context.Context, ref store.LeaseRef, readVersion int64, drainRead, now time.Time) (store.CloseResult, error) {
	b.mu.Lock()
	b.closeN++
	b.mu.Unlock()
	return b.Store.CloseLease(ctx, ref, readVersion, drainRead, now)
}

func (b *barrierStore) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	b.mu.Lock()
	b.commits = append(b.commits, slices.Clone(reqs))
	call := len(b.commits)
	hook := b.onCommit
	b.mu.Unlock()

	var (
		res     []store.CommitResult
		ts      time.Time
		err     error
		handled bool
	)
	if hook != nil {
		res, ts, err, handled = hook(ctx, call, reqs)
	}
	if !handled {
		res, ts, err = b.Store.Commit(ctx, reqs)
	}
	b.mu.Lock()
	b.results = append(b.results, slices.Clone(res))
	b.errs = append(b.errs, err)
	b.mu.Unlock()
	return res, ts, err
}

func (b *barrierStore) commitCalls() [][]store.CommitRequest {
	b.mu.Lock()
	defer b.mu.Unlock()
	return slices.Clone(b.commits)
}

func (b *barrierStore) allFaults() []int64 {
	b.mu.Lock()
	defer b.mu.Unlock()
	var out []int64
	for i, resList := range b.results {
		if b.errs[i] != nil {
			continue
		}
		for _, r := range resList {
			if r.Refused == "" {
				out = append(out, r.Faults...)
			}
		}
	}
	return out
}

func (b *barrierStore) firstAuditFault() *int64 {
	b.mu.Lock()
	defer b.mu.Unlock()
	for i, resList := range b.results {
		if b.errs[i] != nil {
			continue
		}
		for _, r := range resList {
			if r.Refused == "" && r.AuditFault != nil {
				v := *r.AuditFault
				return &v
			}
		}
	}
	return nil
}

func (b *barrierStore) refusalCount(want store.Refusal) int {
	b.mu.Lock()
	defer b.mu.Unlock()
	n := 0
	for i, resList := range b.results {
		if b.errs[i] != nil {
			continue
		}
		for _, r := range resList {
			if r.Refused == want {
				n++
			}
		}
	}
	return n
}

func (b *barrierStore) counts() (loads, loadWinners, readDrain, stopGap, reaps, closes int) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.loadN, b.loadWinnersN, b.readDrainN, b.stopForGapN, b.reapN, b.closeN
}

type ackEvent struct {
	member  string
	msgID   string
	attempt int
	lapsed  bool
}

type ackRecorder struct {
	mu     sync.Mutex
	events []ackEvent
}

func (a *ackRecorder) record(member string, d *lapsingDelivery, lapsed bool) {
	a.mu.Lock()
	a.events = append(a.events, ackEvent{member: member, msgID: d.msgID, attempt: d.attempt, lapsed: lapsed})
	a.mu.Unlock()
}

func (a *ackRecorder) count() int {
	a.mu.Lock()
	defer a.mu.Unlock()
	return len(a.events)
}

func (a *ackRecorder) forMember(member string) []ackEvent {
	a.mu.Lock()
	defer a.mu.Unlock()
	var out []ackEvent
	for _, ev := range a.events {
		if ev.member == member {
			out = append(out, ev)
		}
	}
	return out
}

func snapshotAlerts(alerts *[]alertEntry, mu *sync.Mutex) []alertEntry {
	mu.Lock()
	defer mu.Unlock()
	return slices.Clone(*alerts)
}

func trackDelivery(d *fakeDelivery, seq int, mu *sync.Mutex, order *[]int) *fakeDelivery {
	d.onAck = func() {
		mu.Lock()
		*order = append(*order, seq)
		mu.Unlock()
	}
	return d
}

func readOrder(mu *sync.Mutex, order *[]int) []int {
	mu.Lock()
	defer mu.Unlock()
	return slices.Clone(*order)
}

func hbAt(seq int64, auth string, gseq, running int64, dl time.Time) record.Record {
	r := hb(seq, auth, gseq, running)
	r.Snapshot.Deadline = dl.UTC().Truncate(time.Microsecond)
	return r
}

func measureLoadedLease(t *testing.T, ld store.Loaded, recs ...record.Record) (int, int, int) {
	t.Helper()
	l, err := Load(ld.Lease.Ref, ld, 2*time.Second)
	if err != nil {
		t.Fatalf("measureLoadedLease Load: %v", err)
	}
	for _, rec := range recs {
		rec.Lease = ld.Lease.Ref.LeaseID
		out, err := l.Apply(rec, start)
		if err != nil || out != Applied {
			t.Fatalf("measureLoadedLease Apply(kind=%s seq=%d tick=%d) = (%v, %v)", rec.Kind, rec.Seq, rec.TickNumber, out, err)
		}
	}
	req := l.Request()
	pb := l.packBytes()
	return req.WriteBytes(pb), req.WriteMutations(), pb
}

func assertHeldPaused(t *testing.T, h *held, wantPaused bool, wantApplied int, wantLeaseApplied int64, label string) {
	t.Helper()
	h.mu.Lock()
	defer h.mu.Unlock()
	var la int64 = -1
	if h.lease != nil {
		la = h.lease.applied
	}
	if h.paused != wantPaused || h.applied != wantApplied || la != wantLeaseApplied {
		t.Fatalf("%s: paused=%v applied=%d lease.applied=%d, want paused=%v applied=%d lease.applied=%d",
			label, h.paused, h.applied, la, wantPaused, wantApplied, wantLeaseApplied)
	}
}

func assertNoUnexpectedAlerts(t *testing.T, label string, alerts []alertEntry, allowed ...string) {
	t.Helper()
	for _, a := range alerts {
		if !slices.Contains(allowed, a.what) {
			t.Fatalf("%s: unexpected alert %+v (allowed %v)", label, a, allowed)
		}
	}
}

func newIsolatedEmulatorFixture(t *testing.T, prefix string) (*spanner.Client, *runtimeFixture) {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID(prefix), nil)
	if err != nil {
		t.Fatalf("emulator.Database(%s): %v", prefix, err)
	}
	t.Cleanup(db.Close)
	s, err := store.New(db, store.Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000,
		RequiredTier: 3})
	if err != nil {
		t.Fatal(err)
	}
	return db, &runtimeFixture{t: t, db: db, s: s, store: &flaky{Store: s}, records: &fakeRecords{}}
}

func grantSharded(f *runtimeFixture, shardCredits []int64, amount int64) (store.LeaseRef, time.Time) {
	f.t.Helper()
	return grantShardedID(f, store.NewLeaseID(), shardCredits, amount)
}

func grantShardedID(f *runtimeFixture, id string, shardCredits []int64, amount int64) (store.LeaseRef, time.Time) {
	f.t.Helper()
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	muts := make([]*spanner.Mutation, 0, len(shardCredits)+2)
	muts = append(muts, storetest.Enabled(ws), storetest.Member(grantee.Node, grantee.Epoch))
	for i, c := range shardCredits {
		muts = append(muts, spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(i), "total_credits": c, "trust_tier": int64(3),
		}))
	}
	if _, err := f.db.Apply(ctx, muts); err != nil {
		f.t.Fatalf("grantSharded apply: %v", err)
	}
	got, err := f.s.Grant(ctx, store.GrantRequest{Workspace: ws, LeaseID: id, Region: "us-central1", Owner: grantee,
		Amount: amount, KeyStatusVersion: 7})
	if err != nil || got.Refused != "" {
		f.t.Fatalf("grantSharded(%v, %d): %+v %v", shardCredits, amount, got, err)
	}
	return store.LeaseRef{Workspace: ws, LeaseID: id}, got.Expiry.UTC().Truncate(time.Microsecond)
}

type donorSnap struct {
	shard      int64
	allocation int64
	consumed   int64
}

type creditSnap struct {
	shard        int64
	totalCredits int64
	totalUsage   int64
	reserved     int64
	inDebt       bool
}

type winnerSnap struct {
	recordID  string
	kind      string
	charge    int64
	fromDrain bool
}

type leaseAccountSnap struct {
	loaded        store.Loaded
	packs         []store.Pack
	donors        []donorSnap
	credits       []creditSnap
	winners       map[string]winnerSnap
	totalCredits  int64
	totalUsage    int64
	totalReserved int64
	totalHeadroom int64
	marked        bool
	retireAt      spanner.NullTime
}

func assertPacksWinnerDetails(t *testing.T, label string, packs []store.Pack, wantPacks int, want map[string]winnerSnap) {
	t.Helper()
	wantIDs := make(map[string]string, len(want))
	for auth, w := range want {
		wantIDs[auth] = w.recordID
	}
	assertPacksWinners(t, label, packs, wantPacks, wantIDs)
	got := make(map[string]winnerSnap, len(want))
	for _, p := range packs {
		for _, w := range p.Winners {
			got[w.AuthorizationID] = winnerSnap{
				recordID:  w.RecordID,
				kind:      w.Kind,
				charge:    w.Charge,
				fromDrain: w.FromDrain,
			}
		}
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("%s: winner details = %+v, want %+v", label, got, want)
	}
}

func readRetireAt(t *testing.T, db *spanner.Client, ref store.LeaseRef) spanner.NullTime {
	t.Helper()
	row, err := db.Single().ReadRow(context.Background(), "tr_lease",
		spanner.Key{ref.Workspace, ref.LeaseID}, []string{"retire_at"})
	if err != nil {
		t.Fatalf("read retire_at(%v): %v", ref, err)
	}
	var ret spanner.NullTime
	if err := row.Column(0, &ret); err != nil {
		t.Fatalf("scan retire_at(%v): %v", ref, err)
	}
	return ret
}

func readLeaseAccountSnap(t *testing.T, label string, db *spanner.Client, s *store.Store, ref store.LeaseRef) leaseAccountSnap {
	t.Helper()
	ctx := context.Background()
	ld, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatalf("%s: Load: %v", label, err)
	}
	packs, _, err := s.LoadWinners(ctx, ref)
	if err != nil {
		t.Fatalf("%s: LoadWinners: %v", label, err)
	}
	winners := map[string]winnerSnap{}
	for _, p := range packs {
		for _, w := range p.Winners {
			if prev, dup := winners[w.AuthorizationID]; dup {
				t.Fatalf("%s: duplicate winner for %s: %+v vs %+v", label, w.AuthorizationID, prev, w)
			}
			winners[w.AuthorizationID] = winnerSnap{
				recordID:  w.RecordID,
				kind:      w.Kind,
				charge:    w.Charge,
				fromDrain: w.FromDrain,
			}
		}
	}
	var donors []donorSnap
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: `SELECT credit_shard, allocation, consumed FROM tr_lease_donor
		       WHERE workspace_id = @w AND lease_id = @l ORDER BY credit_shard`,
		Params: map[string]any{"w": ref.Workspace, "l": ref.LeaseID},
	}).Do(func(row *spanner.Row) error {
		var d donorSnap
		if err := row.Columns(&d.shard, &d.allocation, &d.consumed); err != nil {
			return err
		}
		donors = append(donors, d)
		return nil
	}); err != nil {
		t.Fatalf("%s: query donors: %v", label, err)
	}
	var credits []creditSnap
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: `SELECT shard, total_credits, total_usage, reserved, COALESCE(in_debt, FALSE)
		        FROM tr_credit_balance WHERE workspace_id = @w ORDER BY shard`,
		Params: map[string]any{"w": ref.Workspace},
	}).Do(func(row *spanner.Row) error {
		var c creditSnap
		if err := row.Columns(&c.shard, &c.totalCredits, &c.totalUsage, &c.reserved, &c.inDebt); err != nil {
			return err
		}
		credits = append(credits, c)
		return nil
	}); err != nil {
		t.Fatalf("%s: query credits: %v", label, err)
	}
	if len(donors) == 0 || len(credits) == 0 {
		t.Fatalf("%s: empty donors (%d) or credits (%d)", label, len(donors), len(credits))
	}
	var dAlloc, dCons int64
	donorByShard := map[int64]donorSnap{}
	for _, d := range donors {
		if d.consumed < 0 || d.consumed > d.allocation {
			t.Fatalf("%s: donor %+v violates 0 <= consumed <= allocation", label, d)
		}
		dAlloc += d.allocation
		dCons += d.consumed
		donorByShard[d.shard] = d
	}
	l := ld.Lease
	if dAlloc != l.Allocation || dCons != l.Consumed {
		t.Fatalf("%s: donor sums (alloc=%d cons=%d) != lease (alloc=%d cons=%d)",
			label, dAlloc, dCons, l.Allocation, l.Consumed)
	}
	if l.Allocation != l.Granted+l.ShortfallTotal+l.DoorRaised-l.Returned {
		t.Fatalf("%s: lease accounting equation broken: %+v", label, l)
	}
	snap := leaseAccountSnap{
		loaded:   ld,
		packs:    packs,
		donors:   donors,
		credits:  credits,
		winners:  winners,
		marked:   credits[0].inDebt,
		retireAt: readRetireAt(t, db, ref),
	}
	for i, c := range credits {
		if c.shard != int64(i) {
			t.Fatalf("%s: non-contiguous credit shard %d at index %d", label, c.shard, i)
		}
		if c.inDebt != snap.marked {
			t.Fatalf("%s: credit shard %d in_debt=%v != shard 0 in_debt=%v", label, c.shard, c.inDebt, snap.marked)
		}
		snap.totalCredits += c.totalCredits
		snap.totalUsage += c.totalUsage
		snap.totalReserved += c.reserved
		d := donorByShard[c.shard]
		wantRes := d.allocation - d.consumed
		if l.State == "closed" {
			wantRes = 0
		}
		if c.reserved != wantRes {
			t.Fatalf("%s: shard %d reserved=%d, want %d (donor=%+v state=%s)", label, c.shard, c.reserved, wantRes, d, l.State)
		}
		wantUsage := d.consumed
		if c.shard == donors[0].shard {
			wantUsage += l.FaultUsage
		}
		if c.totalUsage != wantUsage {
			t.Fatalf("%s: shard %d total_usage=%d, want %d (donor=%+v fault=%d)", label, c.shard, c.totalUsage, wantUsage, d, l.FaultUsage)
		}
	}
	snap.totalHeadroom = snap.totalCredits - snap.totalUsage - snap.totalReserved
	if snap.marked != (snap.totalHeadroom < 0) {
		t.Fatalf("%s: marked=%v, totalHeadroom=%d", label, snap.marked, snap.totalHeadroom)
	}
	if !snap.marked {
		for _, c := range credits {
			if hr := c.totalCredits - c.totalUsage - c.reserved; hr < 0 {
				t.Fatalf("%s: unmarked shard %d has negative headroom %d (%+v)", label, c.shard, hr, c)
			}
		}
	}
	if probs, err := s.CheckIdentity(ctx, ref.Workspace); err != nil || len(probs) != 0 {
		t.Fatalf("%s: CheckIdentity: %v %v", label, probs, err)
	}
	if probs, err := s.CheckBookedUsage(ctx, ref.Workspace); err != nil || len(probs) != 0 {
		t.Fatalf("%s: CheckBookedUsage: %v %v", label, probs, err)
	}
	if probs, err := s.CheckWinners(ctx, ref.Workspace); err != nil || len(probs) != 0 {
		t.Fatalf("%s: CheckWinners: %v %v", label, probs, err)
	}
	sums, err := s.AuditSums(ctx, ref.Workspace)
	if err != nil {
		t.Fatalf("%s: AuditSums: %v", label, err)
	}
	if sums.Credits != snap.totalCredits || sums.Usage != snap.totalUsage || sums.Reserved != snap.totalReserved ||
		sums.Consumed != l.Consumed || sums.FaultUsage != l.FaultUsage {
		t.Fatalf("%s: AuditSums = %+v, want credits=%d usage=%d reserved=%d consumed=%d fault=%d",
			label, sums, snap.totalCredits, snap.totalUsage, snap.totalReserved, l.Consumed, l.FaultUsage)
	}
	return snap
}

type expectedLeaseState struct {
	state         string
	closeKind     string
	granted       int64
	allocation    int64
	consumed      int64
	shortfall     int64
	doorRaised    int64
	returned      int64
	faultUsage    int64
	appliedSeq    int64
	auditOsum     int64
	boundarySeq   *int64
	auditFaultSeq *int64
	revoked       bool
	chunks        int
	holds         []string
	donors        []donorSnap
	winners       map[string]winnerSnap
	totalCredits  int64
	totalUsage    int64
	totalReserved int64
	marked        bool
	faults        []int64
}

// refLedger is an independent pure-Go accounting model used to cross-check
// both unsplit and split emulator execution without invoking store money code.
type refLedger struct {
	granted        int64
	allocation     int64
	consumed       int64
	shortfall      int64
	doorRaised     int64
	returned       int64
	faultUsage     int64
	auditOsum      int64
	initialCredits int64
	auditFaultSeq  *int64
	revoked        bool
	donors         []donorSnap
	winners        map[string]winnerSnap
	faults         []int64
	moneyOps       []store.MoneyOp
}

func newRefLedger(shardCredits []int64, grant int64) *refLedger {
	rl := &refLedger{
		granted:    grant,
		allocation: grant,
		winners:    map[string]winnerSnap{},
	}
	left := grant
	for i, c := range shardCredits {
		rl.initialCredits += c
		if left > 0 && c > 0 {
			take := min(c, left)
			rl.donors = append(rl.donors, donorSnap{shard: int64(i), allocation: take})
			left -= take
		}
	}
	if left != 0 {
		panic("refLedger: insufficient shard credits for grant")
	}
	return rl
}

func (rl *refLedger) setFault(seq int64) {
	if rl.auditFaultSeq == nil {
		s := seq
		rl.auditFaultSeq = &s
		rl.revoked = true
	}
}

func (rl *refLedger) book(charge, shortfall int64) {
	rl.moneyOps = append(rl.moneyOps, store.Book(charge, shortfall))
	if charge == 0 && shortfall == 0 {
		return
	}
	if shortfall > rl.shortfall {
		rise := shortfall - rl.shortfall
		rl.shortfall = shortfall
		rl.allocation += rise
		rl.donors[0].allocation += rise
	}
	left := charge
	for i := range rl.donors {
		room := rl.donors[i].allocation - rl.donors[i].consumed
		take := min(room, left)
		if take > 0 {
			rl.donors[i].consumed += take
			rl.consumed += take
			left -= take
		}
	}
	if left > 0 {
		rl.faultUsage += left
		rl.faults = append(rl.faults, left)
	}
}

func (rl *refLedger) ownerTerminal(seq int64, auth, kind string, charge, shortfall int64) {
	if _, won := rl.winners[auth]; !won {
		rl.winners[auth] = winnerSnap{
			recordID: fmt.Sprintf("o%d", seq),
			kind:     kind,
			charge:   charge,
		}
		rl.book(charge, shortfall)
	} else if shortfall > rl.shortfall {
		rl.book(0, shortfall)
	}
	rl.auditOsum += charge
}

func (rl *refLedger) applyDoorRaise(raise int64) {
	if raise <= 0 {
		return
	}
	rl.doorRaised += raise
	rl.allocation += raise
	rl.donors[0].allocation += raise
}

func (rl *refLedger) drainTerminal(auth, recordID, kind string, charge int64) {
	if _, won := rl.winners[auth]; won {
		return
	}
	rl.winners[auth] = winnerSnap{
		recordID:  recordID,
		kind:      kind,
		charge:    charge,
		fromDrain: true,
	}
	rl.book(charge, 0)
}

func (rl *refLedger) releaseFromTail(amount int64) {
	left := amount
	for i := len(rl.donors) - 1; i >= 0 && left > 0; i-- {
		room := rl.donors[i].allocation - rl.donors[i].consumed
		take := min(room, left)
		if take > 0 {
			rl.donors[i].allocation -= take
			rl.allocation -= take
			rl.returned += take
			left -= take
		}
	}
}

func (rl *refLedger) checkpoint(seq, reportedConsumed, ret, openSum int64) {
	if ret > 0 || openSum > 0 {
		rl.moneyOps = append(rl.moneyOps, store.Checkpoint(seq, ret, openSum))
	}
	if reportedConsumed != rl.auditOsum {
		rl.setFault(seq)
	}
	if ret > rl.allocation-rl.consumed {
		rl.setFault(seq)
	} else if ret > 0 {
		rl.releaseFromTail(ret)
	}
	if rl.allocation-rl.consumed < openSum {
		rl.setFault(seq)
	}
}

func (rl *refLedger) closeLease() {
	rl.releaseFromTail(rl.allocation - rl.consumed)
}

func (rl *refLedger) expected(state, closeKind string, appliedSeq int64, boundarySeq *int64, chunks int, holds []string) expectedLeaseState {
	wins := make(map[string]winnerSnap, len(rl.winners))
	for k, v := range rl.winners {
		wins[k] = v
	}
	usage := rl.consumed + rl.faultUsage
	res := rl.allocation - rl.consumed
	return expectedLeaseState{
		state:         state,
		closeKind:     closeKind,
		granted:       rl.granted,
		allocation:    rl.allocation,
		consumed:      rl.consumed,
		shortfall:     rl.shortfall,
		doorRaised:    rl.doorRaised,
		returned:      rl.returned,
		faultUsage:    rl.faultUsage,
		appliedSeq:    appliedSeq,
		auditOsum:     rl.auditOsum,
		boundarySeq:   boundarySeq,
		auditFaultSeq: rl.auditFaultSeq,
		revoked:       rl.revoked,
		chunks:        chunks,
		holds:         holds,
		donors:        slices.Clone(rl.donors),
		winners:       wins,
		totalCredits:  rl.initialCredits,
		totalUsage:    usage,
		totalReserved: res,
		marked:        rl.initialCredits-usage-res < 0,
		faults:        slices.Clone(rl.faults),
	}
}

func nullIntPtr(v spanner.NullInt64) *int64 {
	if !v.Valid {
		return nil
	}
	x := v.Int64
	return &x
}

func int64PtrEq(a, b *int64) bool {
	if (a == nil) != (b == nil) {
		return false
	}
	return a == nil || *a == *b
}

func assertMatchesExpected(t *testing.T, label string, got leaseAccountSnap, want expectedLeaseState) {
	t.Helper()
	l := got.loaded.Lease
	gotHolds := make([]string, 0, len(got.loaded.Holds))
	for _, h := range got.loaded.Holds {
		gotHolds = append(gotHolds, h.AuthorizationID)
	}
	slices.Sort(gotHolds)
	wantHolds := slices.Clone(want.holds)
	slices.Sort(wantHolds)
	gotCloseKind := ""
	if l.CloseKind.Valid {
		gotCloseKind = l.CloseKind.StringVal
	}
	if l.State != want.state || gotCloseKind != want.closeKind ||
		l.Granted != want.granted || l.Allocation != want.allocation ||
		l.Consumed != want.consumed || l.ShortfallTotal != want.shortfall ||
		l.DoorRaised != want.doorRaised || l.Returned != want.returned ||
		l.FaultUsage != want.faultUsage || l.AppliedSeq != want.appliedSeq ||
		l.AuditOsum != want.auditOsum || l.Revoked != want.revoked ||
		!int64PtrEq(nullIntPtr(l.BoundarySeq), want.boundarySeq) ||
		!int64PtrEq(nullIntPtr(l.AuditFaultSeq), want.auditFaultSeq) ||
		len(got.loaded.Chunks) != want.chunks || !slices.Equal(gotHolds, wantHolds) {
		t.Fatalf("%s: lease mismatch:\ngot:  state=%q closeKind=%q granted=%d alloc=%d cons=%d sf=%d dr=%d ret=%d fault=%d seq=%d osum=%d rev=%v boundary=%v auditFault=%v chunks=%d holds=%v\nwant: state=%q closeKind=%q granted=%d alloc=%d cons=%d sf=%d dr=%d ret=%d fault=%d seq=%d osum=%d rev=%v boundary=%v auditFault=%v chunks=%d holds=%v",
			label,
			l.State, gotCloseKind, l.Granted, l.Allocation, l.Consumed, l.ShortfallTotal, l.DoorRaised, l.Returned, l.FaultUsage, l.AppliedSeq, l.AuditOsum, l.Revoked, l.BoundarySeq, l.AuditFaultSeq, len(got.loaded.Chunks), gotHolds,
			want.state, want.closeKind, want.granted, want.allocation, want.consumed, want.shortfall, want.doorRaised, want.returned, want.faultUsage, want.appliedSeq, want.auditOsum, want.revoked, want.boundarySeq, want.auditFaultSeq, want.chunks, wantHolds)
	}
	if !reflect.DeepEqual(got.donors, want.donors) {
		t.Fatalf("%s: donors = %+v, want %+v", label, got.donors, want.donors)
	}
	if !reflect.DeepEqual(got.winners, want.winners) {
		t.Fatalf("%s: winners = %+v, want %+v", label, got.winners, want.winners)
	}
	if got.totalCredits != want.totalCredits || got.totalUsage != want.totalUsage ||
		got.totalReserved != want.totalReserved || got.marked != want.marked {
		t.Fatalf("%s: credit totals = (credits=%d usage=%d reserved=%d marked=%v), want (%d %d %d %v)",
			label, got.totalCredits, got.totalUsage, got.totalReserved, got.marked,
			want.totalCredits, want.totalUsage, want.totalReserved, want.marked)
	}
}

// assertSplitMatchesUnsplit compares winners, lease fields, donor rows, and
// workspace-wide credit totals (plus per-shard reserved and usage). Per-shard
// total_credits may legitimately differ because settleCreditRows squares
// bookings before applying releases within a commit.
func assertSplitMatchesUnsplit(t *testing.T, label string, split, unsplit leaseAccountSnap) {
	t.Helper()
	sl, ul := split.loaded.Lease, unsplit.loaded.Lease
	if !reflect.DeepEqual(split.winners, unsplit.winners) {
		t.Fatalf("%s: winners differ:\nsplit:   %+v\nunsplit: %+v", label, split.winners, unsplit.winners)
	}
	if sl.State != ul.State || sl.CloseKind != ul.CloseKind ||
		sl.Granted != ul.Granted || sl.Allocation != ul.Allocation ||
		sl.Consumed != ul.Consumed || sl.ShortfallTotal != ul.ShortfallTotal ||
		sl.DoorRaised != ul.DoorRaised || sl.Returned != ul.Returned ||
		sl.FaultUsage != ul.FaultUsage || sl.AppliedSeq != ul.AppliedSeq ||
		sl.AuditOsum != ul.AuditOsum || sl.BoundarySeq != ul.BoundarySeq ||
		sl.AuditFaultSeq != ul.AuditFaultSeq || sl.Revoked != ul.Revoked ||
		sl.HoldsListedSeq != ul.HoldsListedSeq ||
		len(split.loaded.Holds) != len(unsplit.loaded.Holds) ||
		len(split.loaded.Chunks) != len(unsplit.loaded.Chunks) {
		t.Fatalf("%s: lease differs:\nsplit:   %+v (holds=%d chunks=%d)\nunsplit: %+v (holds=%d chunks=%d)",
			label, sl, len(split.loaded.Holds), len(split.loaded.Chunks), ul, len(unsplit.loaded.Holds), len(unsplit.loaded.Chunks))
	}
	if !reflect.DeepEqual(split.donors, unsplit.donors) {
		t.Fatalf("%s: donors differ: split=%+v unsplit=%+v", label, split.donors, unsplit.donors)
	}
	if split.totalCredits != unsplit.totalCredits || split.totalUsage != unsplit.totalUsage ||
		split.totalReserved != unsplit.totalReserved || split.totalHeadroom != unsplit.totalHeadroom ||
		split.marked != unsplit.marked || len(split.credits) != len(unsplit.credits) {
		t.Fatalf("%s: credit totals differ: split=(%d %d %d hr=%d marked=%v n=%d) unsplit=(%d %d %d hr=%d marked=%v n=%d)",
			label, split.totalCredits, split.totalUsage, split.totalReserved, split.totalHeadroom, split.marked, len(split.credits),
			unsplit.totalCredits, unsplit.totalUsage, unsplit.totalReserved, unsplit.totalHeadroom, unsplit.marked, len(unsplit.credits))
	}
	for i := range split.credits {
		if split.credits[i].reserved != unsplit.credits[i].reserved ||
			split.credits[i].totalUsage != unsplit.credits[i].totalUsage ||
			split.credits[i].inDebt != unsplit.credits[i].inDebt {
			t.Fatalf("%s: shard %d reserved/usage/mark differs: split=%+v unsplit=%+v",
				label, i, split.credits[i], unsplit.credits[i])
		}
	}
}

// insertEqualTSDrainRows inserts all given drain rows in one transaction with
// PENDING_COMMIT_TIMESTAMP() so they share an exact commit timestamp. Every row
// must satisfy Charge <= Estimate (door_raise == 0).
func insertEqualTSDrainRows(t *testing.T, db *spanner.Client, s *store.Store, ref store.LeaseRef, after time.Time, rows []store.DrainTerminal) time.Time {
	t.Helper()
	params := map[string]any{"w": ref.Workspace, "l": ref.LeaseID}
	tuples := make([]string, len(rows))
	wantIDs := make([]string, len(rows))
	for i, r := range rows {
		if r.Charge > r.Estimate {
			t.Fatalf("insertEqualTSDrainRows: row %s has charge %d > estimate %d", r.RecordID, r.Charge, r.Estimate)
		}
		tuples[i] = fmt.Sprintf("(@w, @l, @a%d, @r%d, @k%d, @c%d, @e%d, 0, @d%d, @m%d, @u%d, PENDING_COMMIT_TIMESTAMP())",
			i, i, i, i, i, i, i, i)
		params[fmt.Sprintf("a%d", i)] = r.AuthorizationID
		params[fmt.Sprintf("r%d", i)] = r.RecordID
		params[fmt.Sprintf("k%d", i)] = r.Kind
		params[fmt.Sprintf("c%d", i)] = r.Charge
		params[fmt.Sprintf("e%d", i)] = r.Estimate
		params[fmt.Sprintf("d%d", i)] = r.Digest
		params[fmt.Sprintf("m%d", i)] = r.Money
		params[fmt.Sprintf("u%d", i)] = r.Cause
		wantIDs[i] = r.RecordID
	}
	slices.Sort(wantIDs)
	sql := `INSERT INTO tr_lease_drain (workspace_id, lease_id, authorization_id, record_id, kind, charge, estimate,
	        door_raise, record_digest, money, cause, commit_ts) VALUES ` + strings.Join(tuples, ", ")
	ctx := context.Background()
	resp, err := db.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{SQL: sql, Params: params})
		return err
	}, spanner.TransactionOptions{})
	if err != nil {
		t.Fatalf("insertEqualTSDrainRows: %v", err)
	}
	eqTS := resp.CommitTs.UTC()
	if !after.IsZero() && !eqTS.After(after) {
		t.Fatalf("equal drain commit_ts %v not strictly after %v", eqTS, after)
	}
	got, _, err := s.ReadDrainSince(ctx, ref, after)
	if err != nil {
		t.Fatalf("ReadDrainSince after equal-ts insert: %v", err)
	}
	gotIDs := make([]string, len(got))
	for i, g := range got {
		gotIDs[i] = g.RecordID
		if !g.CommitTS.Equal(eqTS) {
			t.Fatalf("drain row %s commit_ts = %v, want equal %v", g.RecordID, g.CommitTS, eqTS)
		}
	}
	if !slices.Equal(gotIDs, wantIDs) {
		t.Fatalf("equal-ts drain order = %v, want %v", gotIDs, wantIDs)
	}
	return eqTS
}

type s1Workload struct {
	shardCredits                                 []int64
	grantAmount                                  int64
	r1, r2, r3, r4, r5, r6, r7, r8, r9, r10, r11 record.Record
	dr0                                          store.DrainTerminal
	eqDrain                                      []store.DrainTerminal
	eqDrainOrder                                 []store.DrainTerminal
}

func buildS1Workload(ref store.LeaseRef, holdDeadline time.Time) s1Workload {
	dl := holdDeadline.UTC().Truncate(time.Microsecond)
	dr0 := store.DrainTerminal{Ref: ref, AuthorizationID: "dr-auth-0", RecordID: "dr-0", Kind: "settle", Charge: 15, Estimate: 10, Digest: sum("dr0"), Money: []byte("{}"), Cause: "past_cutoff"}
	dr1 := store.DrainTerminal{Ref: ref, AuthorizationID: "dr-auth-1", RecordID: "dr-1", Kind: "settle", Charge: 11, Estimate: 20, Digest: sum("dr1"), Money: []byte("{}"), Cause: "past_cutoff"}
	dr2 := store.DrainTerminal{Ref: ref, AuthorizationID: "dr-auth-2", RecordID: "dr-2", Kind: "settle", Charge: 7, Estimate: 10, Digest: sum("dr2"), Money: []byte("{}"), Cause: "past_cutoff"}
	dr3 := store.DrainTerminal{Ref: ref, AuthorizationID: "dr-auth-1", RecordID: "dr-3-dup-1", Kind: "settle", Charge: 19, Estimate: 20, Digest: sum("dr3dup"), Money: []byte("{}"), Cause: "past_cutoff"}
	dr4 := store.DrainTerminal{Ref: ref, AuthorizationID: "a4", RecordID: "dr-4-dup-owner", Kind: "settle", Charge: 9, Estimate: 10, Digest: sum("dr4dup"), Money: []byte("{}"), Cause: "past_cutoff"}
	dr5 := store.DrainTerminal{Ref: ref, AuthorizationID: "dr-auth-3", RecordID: "dr-5", Kind: "refund", Charge: 0, Estimate: 10, Digest: nil, Money: []byte("{}"), Cause: "unreachable"}
	return s1Workload{
		shardCredits: []int64{100, 110, 400},
		grantAmount:  200,
		r1:           hbAt(1, "a1", 1, 10, dl),
		r2:           settle(2, "a1", 40, 0),
		r3:           settle(3, "a2", 0, 0),
		r4:           settle(4, "a3", 80, 15),
		r5:           hbAt(5, "a-open", 1, 25, dl),
		r6:           ckpt(6, record.CheckpointOf{Consumed: 120, Open: 1, OpenSum: 50, LatestEnd: dl, KeyStatus: 7, Return: 20}),
		r7:           ckpt(7, record.CheckpointOf{Consumed: 120, Open: 1, OpenSum: 50, LatestEnd: dl, KeyStatus: 7, Return: 15}),
		r8:           ckpt(8, record.CheckpointOf{Consumed: 120, Open: 1, OpenSum: 50, LatestEnd: dl, KeyStatus: 7, Return: 99}),
		r9:           chunkRec(9, record.HeldHold{Auth: "h-chunk", Estimate: 10, Deadline: dl, Boot: boot}),
		r10:          settle(10, "a-over", 70, 15),
		r11:          settle(11, "a4", 12, 95),
		dr0:          dr0,
		eqDrain:      []store.DrainTerminal{dr5, dr3, dr2, dr4, dr1},
		eqDrainOrder: []store.DrainTerminal{dr1, dr2, dr3, dr4, dr5},
	}
}

func buildS1Expected(w s1Workload) (afterR10, preClose, postClose expectedLeaseState, coreMoneyOps []store.MoneyOp) {
	rl := newRefLedger(w.shardCredits, w.grantAmount)
	rl.ownerTerminal(2, "a1", "settle", 40, 0)
	rl.ownerTerminal(3, "a2", "settle", 0, 0)
	rl.ownerTerminal(4, "a3", "settle", 80, 15)
	rl.checkpoint(6, 120, 20, 50)
	rl.checkpoint(7, 120, 15, 50)
	rl.checkpoint(8, 120, 99, 50)
	rl.ownerTerminal(10, "a-over", "settle", 70, 15)
	afterR10 = rl.expected("draining", "", 10, nil, 1, []string{"a-open"})

	rl.ownerTerminal(11, "a4", "settle", 12, 95)
	rl.applyDoorRaise(w.dr0.Charge - w.dr0.Estimate)
	rl.drainTerminal("dr-auth-0", "dr-0", "settle", 15)
	for _, dt := range w.eqDrainOrder {
		rl.drainTerminal(dt.AuthorizationID, dt.RecordID, dt.Kind, dt.Charge)
	}
	coreMoneyOps = slices.Clone(rl.moneyOps)
	rl.drainTerminal("a-open", "reap-a-open", "reap", 25)
	b11 := int64(11)
	preClose = rl.expected("draining", "", 11, &b11, 0, nil)

	rl.closeLease()
	postClose = rl.expected("closed", "auditor", 11, &b11, 0, nil)
	return afterR10, preClose, postClose, coreMoneyOps
}

func drainRowFromTerminal(dt store.DrainTerminal, commitTS time.Time) store.DrainRow {
	var raise int64
	if dt.Charge > dt.Estimate {
		raise = dt.Charge - dt.Estimate
	}
	return store.DrainRow{
		AuthorizationID: dt.AuthorizationID,
		RecordID:        dt.RecordID,
		Kind:            dt.Kind,
		Charge:          dt.Charge,
		Estimate:        dt.Estimate,
		DoorRaise:       raise,
		Digest:          dt.Digest,
		Money:           dt.Money,
		Cause:           dt.Cause,
		CommitTS:        commitTS,
	}
}

type s1Driver struct {
	ref            store.LeaseRef
	holdDeadline   time.Time
	expiry         time.Time
	baseStore      Store
	records        *fakeRecords
	load           func() store.Loaded
	loadPacks      func() []store.Pack
	markDraining   func() time.Time
	appendDrain    func(store.DrainTerminal) time.Time
	insertEqDrain  func(time.Time, []store.DrainTerminal) time.Time
	assertNoCloseS func(ver int64)
	onAfterR10     func()
	onAfterDrained func(rt *Runtime, obs *barrierStore, clock *fakeClock, fenceTime, eqTS time.Time)
}

type s1CoreResult struct {
	observers []*barrierStore
	alerts    []alertEntry
	fenceTime time.Time
	eqTS      time.Time
	rt        *Runtime
	obs       *barrierStore
	clock     *fakeClock
}

func winnerIDSet(packs []store.Pack) map[string]string {
	out := map[string]string{}
	for _, p := range packs {
		for _, w := range p.Winners {
			out[w.AuthorizationID] = w.RecordID
		}
	}
	return out
}

func runS1Core(t *testing.T, drv s1Driver, w s1Workload, split bool) s1CoreResult {
	t.Helper()
	ref := drv.ref
	ctx := context.Background()
	clock := &fakeClock{t: drv.expiry}
	var allObs []*barrierStore
	var allAlerts []alertEntry
	collectAlerts := func(a *[]alertEntry, mu *sync.Mutex) {
		allAlerts = append(allAlerts, snapshotAlerts(a, mu)...)
	}
	newRT := func(opts ...func(*Config)) (*Runtime, *barrierStore, *[]alertEntry, *sync.Mutex) {
		obs := newBarrierStore(drv.baseStore)
		allObs = append(allObs, obs)
		opts = append([]func(*Config){func(c *Config) { c.Records = drv.records }}, opts...)
		rt, alerts, mu := newOfflineRuntime(t, obs, clock, opts...)
		return rt, obs, alerts, mu
	}

	if !split {
		rt, obs, alerts, mu := newRT()
		ds := []*fakeDelivery{
			on(t, ref, w.r1), on(t, ref, w.r2), on(t, ref, w.r3), on(t, ref, w.r4), on(t, ref, w.r5),
			on(t, ref, w.r6), on(t, ref, w.r7), on(t, ref, w.r8), on(t, ref, w.r9), on(t, ref, w.r10),
		}
		handleAll(rt, ds...)
		round(rt)
		if got := len(obs.commitCalls()); got != 1 {
			t.Fatalf("unsplit r1..r10 commit count = %d, want 1", got)
		}
		for i, d := range ds {
			if d.acked() != 1 {
				t.Fatalf("unsplit r%d acked = %d, want 1", i+1, d.acked())
			}
		}
		fenceTime := drv.markDraining()
		if drv.onAfterR10 != nil {
			drv.onAfterR10()
		}
		dt1 := on(t, ref, tick(1, fenceTime.Add(time.Second)))
		dr11 := on(t, ref, w.r11)
		dt2 := on(t, ref, tick(2, fenceTime.Add(2*time.Second)))
		handleAll(rt, dt1, dr11, dt2)
		round(rt)
		if got := len(obs.commitCalls()); got != 2 {
			t.Fatalf("unsplit drain transition commit count = %d, want 2", got)
		}
		if !slices.Equal(acks(dt1, dr11, dt2), []int{1, 1, 1}) {
			t.Fatalf("unsplit transition acks = %v, want [1 1 1]", acks(dt1, dr11, dt2))
		}
		ts0 := drv.appendDrain(w.dr0)
		eqTS := drv.insertEqDrain(ts0, w.eqDrain)
		dt3 := on(t, ref, tick(3, fenceTime.Add(3*time.Second)))
		handleAll(rt, dt3)
		round(rt)
		if got := len(obs.commitCalls()); got != 3 || dt3.acked() != 1 {
			t.Fatalf("unsplit drain commit count = %d dt3=%d, want 3/1", got, dt3.acked())
		}
		assertPacksWinners(t, "unsplit after drain", drv.loadPacks(), 3, map[string]string{
			"a1": "o2", "a2": "o3", "a3": "o4", "a-over": "o10", "a4": "o11",
			"dr-auth-0": "dr-0", "dr-auth-1": "dr-1", "dr-auth-2": "dr-2", "dr-auth-3": "dr-5",
		})
		if drv.onAfterDrained != nil {
			drv.onAfterDrained(rt, obs, clock, fenceTime, eqTS)
		}
		collectAlerts(alerts, mu)
		return s1CoreResult{observers: allObs, alerts: allAlerts, fenceTime: fenceTime, eqTS: eqTS, rt: rt, obs: obs, clock: clock}
	}

	// Split A (maxPackBytes only): r1..r2 fit; r3 is withheld. Process terminates after durable prefix.
	w2Len := len(encoded(load(t, "open").terminalWinner(w.r2)))
	w3Len := len(encoded(load(t, "open").terminalWinner(w.r3)))
	w4Len := len(encoded(load(t, "open").terminalWinner(w.r4)))
	capPackA := emptyPackBytes + w2Len + 1
	r123B, r123M := measureOpenLease(t, ref, w.r1, w.r2, w.r3)
	if emptyPackBytes+w2Len > capPackA || emptyPackBytes+w2Len+1+w3Len <= capPackA ||
		r123B > store.MaxCommitBytes || r123M > store.MaxCommitMutations {
		t.Fatalf("split A precondition failed: w2=%d w3=%d cap=%d b=%d m=%d", w2Len, w3Len, capPackA, r123B, r123M)
	}
	var rtA *Runtime
	var shiftACalled atomic.Bool
	var shiftAErr string
	var shiftAMu sync.Mutex
	var obsA *barrierStore
	var alertsA *[]alertEntry
	var alertsAMu *sync.Mutex
	rtA, obsA, alertsA, alertsAMu = newRT(func(c *Config) {
		c.maxPackBytes = capPackA
		c.beforeRecover = func() {
			shiftACalled.Store(true)
			hA := rtA.held(ref.LeaseID)
			hA.mu.Lock()
			defer hA.mu.Unlock()
			if hA.applied != 0 || len(hA.pending) != 2 || hA.pending[0].r.Seq != 3 {
				shiftAMu.Lock()
				shiftAErr = fmt.Sprintf("split A shift: applied=%d len=%d", hA.applied, len(hA.pending))
				shiftAMu.Unlock()
			}
		}
	})
	var ordAMu sync.Mutex
	var ordA []int
	dA1 := trackDelivery(on(t, ref, w.r1), 1, &ordAMu, &ordA)
	dA2 := trackDelivery(on(t, ref, w.r2), 2, &ordAMu, &ordA)
	dA3 := trackDelivery(on(t, ref, w.r3), 3, &ordAMu, &ordA)
	dA4 := trackDelivery(on(t, ref, w.r4), 4, &ordAMu, &ordA)
	handleAll(rtA, dA1, dA2, dA3, dA4)
	assertHeldPaused(t, rtA.held(ref.LeaseID), true, 2, 2, "split A paused on r3")
	if got := acks(dA1, dA2, dA3, dA4); !slices.Equal(got, []int{0, 0, 0, 0}) {
		t.Fatalf("split A acked before commit: %v", got)
	}
	round(rtA)
	if !shiftACalled.Load() || shiftAErr != "" {
		t.Fatalf("split A beforeRecover shift: called=%v err=%q", shiftACalled.Load(), shiftAErr)
	}
	if !slices.Equal(acks(dA1, dA2, dA3, dA4), []int{1, 1, 0, 0}) || !slices.Equal(readOrder(&ordAMu, &ordA), []int{1, 2}) {
		t.Fatalf("split A acks=%v order=%v", acks(dA1, dA2, dA3, dA4), readOrder(&ordAMu, &ordA))
	}
	if len(obsA.commitCalls()) != 1 || obsA.commitCalls()[0][0].AppliedSeq != 2 {
		t.Fatalf("split A commits = %+v, want 1 commit at seq 2", obsA.commitCalls())
	}
	if ld := drv.load(); ld.Lease.AppliedSeq != 2 || ld.Lease.CommitVersion != 1 {
		t.Fatalf("split A durable prefix = %+v", ld.Lease)
	}
	assertPacksWinners(t, "split A prefix", drv.loadPacks(), 1, map[string]string{"a1": "o2"})
	collectAlerts(alertsA, alertsAMu)
	// Discard rtA to simulate process termination before r3 and r4 commit.

	// Split B (maxPackBytes only) + lost reply before ack: r3 fits; r4 is withheld.
	capPackB := emptyPackBytes + w3Len + 1
	if emptyPackBytes+w3Len > capPackB || emptyPackBytes+w3Len+1+w4Len <= capPackB {
		t.Fatalf("split B precondition failed: w3=%d w4=%d cap=%d", w3Len, w4Len, capPackB)
	}
	rtB, obsB, alertsB, alertsBMu := newRT(func(c *Config) { c.maxPackBytes = capPackB })
	var ordBMu sync.Mutex
	var ordB []int
	dB3 := trackDelivery(on(t, ref, w.r3), 3, &ordBMu, &ordB)
	dB4 := trackDelivery(on(t, ref, w.r4), 4, &ordBMu, &ordB)
	handleAll(rtB, dB3, dB4)
	assertHeldPaused(t, rtB.held(ref.LeaseID), true, 1, 3, "split B paused on r4")
	obsB.setOnCommit(func(ctx context.Context, call int, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		if call == 1 {
			if _, _, err := drv.baseStore.Commit(ctx, reqs); err != nil {
				return nil, time.Time{}, err, true
			}
			return nil, time.Time{}, errInjected, true
		}
		return nil, time.Time{}, nil, false
	})
	round(rtB)
	if !slices.Equal(acks(dB3, dB4), []int{0, 0}) {
		t.Fatalf("split B acked after lost reply: %v", acks(dB3, dB4))
	}
	if ld := drv.load(); ld.Lease.AppliedSeq != 3 || ld.Lease.CommitVersion != 2 {
		t.Fatalf("split B lost reply did not land r3: %+v", ld.Lease)
	}
	assertHeldPaused(t, rtB.held(ref.LeaseID), false, 2, 4, "split B recovered and applied r4")
	round(rtB)
	if !slices.Equal(acks(dB3, dB4), []int{1, 1}) || !slices.Equal(readOrder(&ordBMu, &ordB), []int{3, 4}) {
		t.Fatalf("split B acks=%v order=%v", acks(dB3, dB4), readOrder(&ordBMu, &ordB))
	}
	if ld := drv.load(); ld.Lease.AppliedSeq != 4 || ld.Lease.CommitVersion != 3 {
		t.Fatalf("split B final = %+v", ld.Lease)
	}
	assertPacksWinners(t, "split B final", drv.loadPacks(), 3, map[string]string{"a1": "o2", "a2": "o3", "a3": "o4"})
	collectAlerts(alertsB, alertsBMu)

	// Split C (maxCommitMutations only): r5 | r6 (first return checkpoint),
	// r6 | r7 (+33), r7 | r8 (+33); competing member wins r7 (RefusedVersion).
	ld4 := drv.load()
	_, r5M, _ := measureLoadedLease(t, ld4, w.r5)
	r56B, r56M, _ := measureLoadedLease(t, ld4, w.r5, w.r6)
	ld5Probe := ld4
	ld5Probe.Lease.AppliedSeq = 5
	_, r6M, _ := measureLoadedLease(t, ld5Probe, w.r6)
	r67B, r67M, _ := measureLoadedLease(t, ld5Probe, w.r6, w.r7)
	capMutC := r6M
	if r5M > capMutC || r56M <= capMutC || r67M != r6M+33 || r67M <= capMutC ||
		r56B > store.MaxCommitBytes || r67B > store.MaxCommitBytes {
		t.Fatalf("split C precondition failed: r5M=%d r56M=%d r6M=%d r67M=%d r56B=%d r67B=%d",
			r5M, r56M, r6M, r67M, r56B, r67B)
	}
	rtC, obsC, alertsC, alertsCMu := newRT(func(c *Config) { c.maxCommitMutations = capMutC })
	var ordCMu sync.Mutex
	var ordC []int
	dC5 := trackDelivery(on(t, ref, w.r5), 5, &ordCMu, &ordC)
	dC6 := trackDelivery(on(t, ref, w.r6), 6, &ordCMu, &ordC)
	dC7 := trackDelivery(on(t, ref, w.r7), 7, &ordCMu, &ordC)
	dC8 := trackDelivery(on(t, ref, w.r8), 8, &ordCMu, &ordC)
	handleAll(rtC, dC5, dC6, dC7, dC8)
	assertHeldPaused(t, rtC.held(ref.LeaseID), true, 1, 5, "split C paused on r6")
	round(rtC)
	if ld := drv.load(); ld.Lease.AppliedSeq != 5 || ld.Lease.CommitVersion != 4 || ld.Lease.Returned != 0 {
		t.Fatalf("split C prefix r5 = %+v", ld.Lease)
	}
	if !slices.Equal(acks(dC5, dC6, dC7, dC8), []int{1, 0, 0, 0}) {
		t.Fatalf("split C after r5 acks = %v", acks(dC5, dC6, dC7, dC8))
	}
	assertHeldPaused(t, rtC.held(ref.LeaseID), true, 1, 6, "split C paused on r7")
	round(rtC)
	if ld := drv.load(); ld.Lease.AppliedSeq != 6 || ld.Lease.CommitVersion != 5 {
		t.Fatalf("split C prefix r6 = %+v", ld.Lease)
	}
	if !slices.Equal(acks(dC5, dC6, dC7, dC8), []int{1, 1, 0, 0}) {
		t.Fatalf("split C after r6 acks = %v", acks(dC5, dC6, dC7, dC8))
	}
	assertHeldPaused(t, rtC.held(ref.LeaseID), true, 1, 7, "split C paused on r8")
	// Competing member wins version 6 with r7 before rtC commits r7.
	rtPeer, _, alertsP, alertsPMu := newRT()
	dP7 := on(t, ref, w.r7)
	handleAll(rtPeer, dP7)
	round(rtPeer)
	if dP7.acked() != 1 {
		t.Fatalf("competing member dP7 acked = %d, want 1", dP7.acked())
	}
	if ld := drv.load(); ld.Lease.AppliedSeq != 7 || ld.Lease.CommitVersion != 6 {
		t.Fatalf("competing member did not advance to seq 7 ver 6: %+v", ld.Lease)
	}
	collectAlerts(alertsP, alertsPMu)
	// rtC gets RefusedVersion, emits zero acks, reloads, skips r7, applies r8.
	round(rtC)
	if obsC.refusalCount(store.RefusedVersion) != 1 {
		t.Fatalf("split C RefusedVersion count = %d, want 1", obsC.refusalCount(store.RefusedVersion))
	}
	if !slices.Equal(acks(dC5, dC6, dC7, dC8), []int{1, 1, 0, 0}) {
		t.Fatalf("split C acked on RefusedVersion: %v", acks(dC5, dC6, dC7, dC8))
	}
	assertHeldPaused(t, rtC.held(ref.LeaseID), false, 2, 8, "split C reloaded and applied r8")
	round(rtC)
	if !slices.Equal(acks(dC5, dC6, dC7, dC8), []int{1, 1, 1, 1}) || !slices.Equal(readOrder(&ordCMu, &ordC), []int{5, 6, 7, 8}) {
		t.Fatalf("split C final acks=%v order=%v", acks(dC5, dC6, dC7, dC8), readOrder(&ordCMu, &ordC))
	}
	if ld := drv.load(); ld.Lease.AppliedSeq != 8 || ld.Lease.CommitVersion != 7 {
		t.Fatalf("split C final = %+v", ld.Lease)
	}
	collectAlerts(alertsC, alertsCMu)

	// Split D (maxCommitBytes only): r9 (handoff chunk) fits; r10 is withheld.
	ld8 := drv.load()
	r9B, r9M, _ := measureLoadedLease(t, ld8, w.r9)
	r910B, r910M, _ := measureLoadedLease(t, ld8, w.r9, w.r10)
	if r910B <= r9B || r910M > store.MaxCommitMutations || r9M > store.MaxCommitMutations {
		t.Fatalf("split D precondition failed: r9=(%d,%d) r910=(%d,%d)", r9B, r9M, r910B, r910M)
	}
	rtD, _, alertsD, alertsDMu := newRT(func(c *Config) { c.maxCommitBytes = r9B })
	dD9 := on(t, ref, w.r9)
	dD10 := on(t, ref, w.r10)
	handleAll(rtD, dD9, dD10)
	assertHeldPaused(t, rtD.held(ref.LeaseID), true, 1, 9, "split D paused on r10")
	round(rtD)
	if !slices.Equal(acks(dD9, dD10), []int{1, 0}) {
		t.Fatalf("split D acks = %v, want [1 0]", acks(dD9, dD10))
	}
	if ld := drv.load(); ld.Lease.AppliedSeq != 9 || ld.Lease.CommitVersion != 8 || len(ld.Chunks) != 1 {
		t.Fatalf("split D durable prefix = %+v chunks=%d", ld.Lease, len(ld.Chunks))
	}
	collectAlerts(alertsD, alertsDMu)
	// Discard rtD before r10 commits.

	// Split E (item 7, open-to-draining LoadWinners -> Full, maxPackBytes only):
	// open lease holds r10 dirty; pre-fence tick Drained leaves winnersLoaded=false;
	// r11 returns Behind -> LoadWinners -> retry returns Full with zero mutation.
	w10Len := len(encoded(load(t, "open").terminalWinner(w.r10)))
	w11Len := len(encoded(load(t, "open").terminalWinner(w.r11)))
	capPackE := emptyPackBytes + w10Len + 1
	if emptyPackBytes+w10Len > capPackE || emptyPackBytes+w10Len+1+w11Len <= capPackE {
		t.Fatalf("split E precondition failed: w10=%d w11=%d cap=%d", w10Len, w11Len, capPackE)
	}
	var rtE *Runtime
	var obsE *barrierStore
	var alertsE *[]alertEntry
	var alertsEMu *sync.Mutex
	var shiftECalled atomic.Bool
	var shiftEErr string
	var shiftEMu sync.Mutex
	rtE, obsE, alertsE, alertsEMu = newRT(func(c *Config) {
		c.maxPackBytes = capPackE
		c.beforeRecover = func() {
			shiftECalled.Store(true)
			hE := rtE.held(ref.LeaseID)
			hE.mu.Lock()
			defer hE.mu.Unlock()
			if hE.applied != 0 || len(hE.pending) != 2 || hE.pending[0].r.Seq != 11 {
				shiftEMu.Lock()
				shiftEErr = fmt.Sprintf("split E shift: applied=%d len=%d", hE.applied, len(hE.pending))
				shiftEMu.Unlock()
			}
		}
	})
	var ordEMu sync.Mutex
	var ordE []int
	dE10 := trackDelivery(on(t, ref, w.r10), 10, &ordEMu, &ordE)
	handleAll(rtE, dE10)
	fenceTime := drv.markDraining()
	dtE1 := trackDelivery(on(t, ref, tick(1, fenceTime.Add(time.Second))), 101, &ordEMu, &ordE)
	handleAll(rtE, dtE1)
	hE := rtE.held(ref.LeaseID)
	hE.mu.Lock()
	if !hE.lease.draining || hE.lease.sKnown || hE.lease.winnersLoaded || hE.lease.lastTick != 1 {
		hE.mu.Unlock()
		t.Fatalf("split E after pre-fence tick: draining=%v sKnown=%v winnersLoaded=%v lastTick=%d",
			hE.lease.draining, hE.lease.sKnown, hE.lease.winnersLoaded, hE.lease.lastTick)
	}
	snapE := cloneLease(hE.lease)
	hE.mu.Unlock()
	_, lwBefore, _, _, _, _ := obsE.counts()
	commitsBeforeE := len(obsE.commitCalls())
	dE11 := on(t, ref, w.r11)
	handleAll(rtE, dE11)
	_, lwAfter, rdE, sgE, _, _ := obsE.counts()
	if lwAfter != lwBefore+1 || len(obsE.commitCalls()) != commitsBeforeE {
		t.Fatalf("split E LoadWinners=%d->%d commits=%d->%d", lwBefore, lwAfter, commitsBeforeE, len(obsE.commitCalls()))
	}
	hE.mu.Lock()
	if !hE.paused || !hE.lease.winnersLoaded || hE.applied != 2 || hE.lease.applied != 10 {
		hE.mu.Unlock()
		t.Fatalf("split E after Full: paused=%v winnersLoaded=%v applied=%d lease.applied=%d",
			hE.paused, hE.lease.winnersLoaded, hE.applied, hE.lease.applied)
	}
	snapE.winnersLoaded = true
	snapE.winners["a1"] = true
	snapE.winners["a2"] = true
	snapE.winners["a3"] = true
	assertLeaseUnchanged(t, "split E item 7 Full", snapE, hE.lease)
	hE.mu.Unlock()
	// A fresh tick arriving while paused must not trigger drain or a false gap.
	dtPaused := on(t, ref, tick(2, fenceTime.Add(3*time.Second)))
	handleAll(rtE, dtPaused)
	_, _, rdE2, sgE2, _, _ := obsE.counts()
	if rdE != 0 || sgE != 0 || rdE2 != 0 || sgE2 != 0 || dE11.acked() != 0 || dtPaused.acked() != 0 {
		t.Fatalf("split E while paused: rd=%d/%d sg=%d/%d acks=%v", rdE, rdE2, sgE, sgE2, acks(dE11, dtPaused))
	}
	round(rtE)
	if !shiftECalled.Load() || shiftEErr != "" {
		t.Fatalf("split E beforeRecover shift: called=%v err=%q", shiftECalled.Load(), shiftEErr)
	}
	if !slices.Equal(acks(dE10, dtE1, dE11, dtPaused), []int{1, 1, 0, 0}) || !slices.Equal(readOrder(&ordEMu, &ordE), []int{10, 101}) {
		t.Fatalf("split E acks=%v order=%v", acks(dE10, dtE1, dE11, dtPaused), readOrder(&ordEMu, &ordE))
	}
	if ld := drv.load(); ld.Lease.AppliedSeq != 10 || ld.Lease.CommitVersion != 9 || ld.Lease.LastTick != 1 || len(ld.Chunks) != 1 {
		t.Fatalf("split E durable prefix = %+v chunks=%d", ld.Lease, len(ld.Chunks))
	}
	if drv.onAfterR10 != nil {
		drv.onAfterR10()
	}
	collectAlerts(alertsE, alertsEMu)
	// Discard rtE before r11 commits.

	// Split F (maxCommitMutations only): r11 fits; fence tick t2 (+1 DropChunks) is withheld.
	ld10 := drv.load()
	t2Rec := tick(2, fenceTime.Add(2*time.Second))
	r11B, r11M, _ := measureLoadedLease(t, ld10, w.r11)
	r11t2B, r11t2M, _ := measureLoadedLease(t, ld10, w.r11, t2Rec)
	if r11t2M != r11M+store.DropChunksWriteMutations || r11t2B != r11B+store.DropChunksWriteBytes(ref) ||
		r11t2B > store.MaxCommitBytes {
		t.Fatalf("split F precondition failed: r11=(%d,%d) r11t2=(%d,%d)", r11B, r11M, r11t2B, r11t2M)
	}
	rtF, obsF, alertsF, alertsFMu := newRT(func(c *Config) { c.maxCommitMutations = r11M })
	dF11 := on(t, ref, w.r11)
	dtF2 := on(t, ref, t2Rec)
	handleAll(rtF, dF11, dtF2)
	hF := rtF.held(ref.LeaseID)
	hF.mu.Lock()
	if !hF.paused || hF.applied != 1 || hF.lease.applied != 11 || hF.lease.lastTick != 1 ||
		hF.lease.sKnown || hF.lease.dropChunks {
		hF.mu.Unlock()
		t.Fatalf("split F paused on fence tick: paused=%v applied=%d lease.applied=%d lastTick=%d sKnown=%v drop=%v",
			hF.paused, hF.applied, hF.lease.applied, hF.lease.lastTick, hF.lease.sKnown, hF.lease.dropChunks)
	}
	hF.mu.Unlock()
	round(rtF)
	if !slices.Equal(acks(dF11, dtF2), []int{1, 0}) {
		t.Fatalf("split F prefix acks = %v, want [1 0]", acks(dF11, dtF2))
	}
	if calls := obsF.commitCalls(); len(calls) != 1 || calls[0][0].DropChunks || calls[0][0].Boundary != nil {
		t.Fatalf("split F prefix commit = %+v", calls)
	}
	ld11 := drv.load()
	if ld11.Lease.AppliedSeq != 11 || ld11.Lease.CommitVersion != 10 || ld11.Lease.BoundarySeq.Valid || len(ld11.Chunks) != 1 {
		t.Fatalf("split F prefix state = %+v chunks=%d", ld11.Lease, len(ld11.Chunks))
	}
	if drv.assertNoCloseS != nil {
		drv.assertNoCloseS(ld11.Lease.CommitVersion)
	}
	round(rtF)
	if dtF2.acked() != 1 {
		t.Fatalf("split F fence tick acked = %d, want 1", dtF2.acked())
	}
	if calls := obsF.commitCalls(); len(calls) != 2 || !calls[1][0].DropChunks ||
		calls[1][0].Boundary == nil || calls[1][0].Boundary.S != 11 {
		t.Fatalf("split F fence commit = %+v", calls)
	}
	if ld := drv.load(); !ld.Lease.BoundarySeq.Valid || ld.Lease.BoundarySeq.Int64 != 11 ||
		ld.Lease.CommitVersion != 11 || ld.Lease.LastTick != 2 || len(ld.Chunks) != 0 {
		t.Fatalf("split F after fence = %+v chunks=%d", ld.Lease, len(ld.Chunks))
	}
	collectAlerts(alertsF, alertsFMu)

	// Drain phase: item 4 (equal commit_ts in one tx, duplicates across split)
	// and item 5 (skipped persisted tick, recover calling replay alone, clean ack, next tick progress).
	ts0 := drv.appendDrain(w.dr0)
	eqTS := drv.insertEqDrain(ts0, w.eqDrain)
	probeDrain := load(t, "draining")
	wDr0 := len(encoded(probeDrain.drainWinner(drainRowFromTerminal(w.dr0, ts0))))
	wDr1 := len(encoded(probeDrain.drainWinner(drainRowFromTerminal(w.eqDrainOrder[0], eqTS))))
	wDr2 := len(encoded(probeDrain.drainWinner(drainRowFromTerminal(w.eqDrainOrder[1], eqTS))))
	wDr5 := len(encoded(probeDrain.drainWinner(drainRowFromTerminal(w.eqDrainOrder[4], eqTS))))
	capPackDrain := emptyPackBytes + max(wDr0, wDr1, wDr2, wDr5)
	for _, pair := range [][2]int{{wDr0, wDr1}, {wDr1, wDr2}, {wDr2, wDr5}} {
		if emptyPackBytes+pair[0] > capPackDrain || emptyPackBytes+pair[1] > capPackDrain ||
			emptyPackBytes+pair[0]+1+pair[1] <= capPackDrain {
			t.Fatalf("drain cap precondition failed: pair=%v cap=%d", pair, capPackDrain)
		}
	}
	rtDrain, obsDrain, alertsDr, alertsDrMu := newRT(func(c *Config) { c.maxPackBytes = capPackDrain })
	tOldRec := tick(2, fenceTime.Add(2*time.Second))
	tOldRec.Lease = ref.LeaseID
	dtOld := on(t, ref, tOldRec)
	hDr := rtDrain.held(ref.LeaseID)
	hDr.mu.Lock()
	hDr.pending = append(hDr.pending, &handled{d: dtOld, r: tOldRec, receivedAt: start})
	accountPending(rtDrain, hDr)
	hDr.recovering = true
	hDr.mu.Unlock()
	rtDrain.recover(ctx, hDr)
	rtDrain.workers.Wait()
	_, _, rd0, _, _, _ := obsDrain.counts()
	if rd0 != 0 || dtOld.acked() != 0 {
		t.Fatalf("skipped tick recover: readDrain=%d acked=%d, want 0/0", rd0, dtOld.acked())
	}
	round(rtDrain)
	if dtOld.acked() != 1 || len(obsDrain.commitCalls()) != 0 {
		t.Fatalf("skipped tick clean ack: acked=%d commits=%d, want 1/0", dtOld.acked(), len(obsDrain.commitCalls()))
	}
	if cnt, byt, _ := rtDrain.PendingSnapshot(clock.now()); cnt != 0 || byt != 0 {
		t.Fatalf("skipped tick pending after clean ack = (%d, %d), want (0, 0)", cnt, byt)
	}

	stepDrain := func(tickNo int64, wantPaused bool, wantCursorZero bool, wantVersions []int64, wantWinners map[string]string) {
		t.Helper()
		dt := on(t, ref, tick(tickNo, fenceTime.Add(time.Duration(tickNo)*time.Second)))
		handleAll(rtDrain, dt)
		hDr.mu.Lock()
		gotPaused, gotZero := hDr.drainPaused, hDr.cursor.IsZero()
		hDr.mu.Unlock()
		if gotPaused != wantPaused || gotZero != wantCursorZero {
			t.Fatalf("drain tick %d: drainPaused=%v cursorZero=%v, want %v/%v",
				tickNo, gotPaused, gotZero, wantPaused, wantCursorZero)
		}
		round(rtDrain)
		if dt.acked() != 1 {
			t.Fatalf("drain tick %d acked = %d, want 1", tickNo, dt.acked())
		}
		packs := drv.loadPacks()
		assertPacksWinners(t, fmt.Sprintf("drain tick %d", tickNo), packs, len(wantVersions), wantWinners)
		var gotVers []int64
		for _, p := range packs {
			gotVers = append(gotVers, p.CommitVersion)
		}
		if !slices.Equal(gotVers, wantVersions) {
			t.Fatalf("drain tick %d: pack versions = %v, want %v", tickNo, gotVers, wantVersions)
		}
	}
	baseW := map[string]string{"a1": "o2", "a2": "o3", "a3": "o4", "a-over": "o10", "a4": "o11"}
	baseW["dr-auth-0"] = "dr-0"
	stepDrain(3, true, true, []int64{1, 2, 3, 9, 10, 12}, mapsClone(baseW))
	baseW["dr-auth-1"] = "dr-1"
	stepDrain(4, true, true, []int64{1, 2, 3, 9, 10, 12, 13}, mapsClone(baseW))
	baseW["dr-auth-2"] = "dr-2"
	stepDrain(5, true, true, []int64{1, 2, 3, 9, 10, 12, 13, 14}, mapsClone(baseW))
	baseW["dr-auth-3"] = "dr-5"
	stepDrain(6, false, false, []int64{1, 2, 3, 9, 10, 12, 13, 14, 15}, mapsClone(baseW))
	_, _, rdFinal, _, _, _ := obsDrain.counts()
	if rdFinal != 4 {
		t.Fatalf("split drain ReadDrainSince count = %d, want 4", rdFinal)
	}
	if drv.onAfterDrained != nil {
		drv.onAfterDrained(rtDrain, obsDrain, clock, fenceTime, eqTS)
	}
	collectAlerts(alertsDr, alertsDrMu)
	return s1CoreResult{observers: allObs, alerts: allAlerts, fenceTime: fenceTime, eqTS: eqTS, rt: rtDrain, obs: obsDrain, clock: clock}
}

func mapsClone(m map[string]string) map[string]string {
	out := make(map[string]string, len(m))
	for k, v := range m {
		out[k] = v
	}
	return out
}

func TestS1SplitBudgetsAndWithheldItemsOffline(t *testing.T) {
	// Cross-check refLedger against independent hand-computed values and exercise
	// every S1 split budget, precondition, withheld item, and runtime transition
	// offline against memStore (which records Winners and MoneyOp slices without
	// executing donor, credit, or fault arithmetic; real accounting is checked in
	// TestS1SplitDifferentialEmulator).
	ref := store.LeaseRef{Workspace: "ws-0123456789abcdef", LeaseID: "lease-0123456789abcdef0123456789"}
	holdDeadline := start.Add(20 * time.Minute)
	w := buildS1Workload(ref, holdDeadline)
	afterR10, preClose, postClose, wantOps := buildS1Expected(w)
	f8 := int64(8)
	b11 := int64(11)
	if afterR10.allocation != 180 || afterR10.consumed != 180 || afterR10.returned != 35 ||
		afterR10.shortfall != 15 || afterR10.faultUsage != 10 || afterR10.auditOsum != 190 ||
		!int64PtrEq(afterR10.auditFaultSeq, &f8) || !afterR10.revoked ||
		!reflect.DeepEqual(afterR10.donors, []donorSnap{{0, 115, 115}, {1, 65, 65}}) ||
		!reflect.DeepEqual(afterR10.faults, []int64{10}) {
		t.Fatalf("afterR10 hand-check mismatch: %+v", afterR10)
	}
	if preClose.allocation != 265 || preClose.consumed != 250 || preClose.returned != 35 ||
		preClose.shortfall != 95 || preClose.doorRaised != 5 || preClose.faultUsage != 10 ||
		preClose.auditOsum != 202 || !int64PtrEq(preClose.boundarySeq, &b11) ||
		preClose.totalCredits != 610 || preClose.totalUsage != 260 || preClose.totalReserved != 15 ||
		preClose.marked || !reflect.DeepEqual(preClose.donors, []donorSnap{{0, 200, 185}, {1, 65, 65}}) {
		t.Fatalf("preClose hand-check mismatch: %+v", preClose)
	}
	if postClose.allocation != 250 || postClose.consumed != 250 || postClose.returned != 50 ||
		postClose.totalReserved != 0 || !reflect.DeepEqual(postClose.donors, []donorSnap{{0, 185, 185}, {1, 65, 65}}) {
		t.Fatalf("postClose hand-check mismatch: %+v", postClose)
	}

	runMem := func(split bool) (store.Lease, []store.Pack, []store.MoneyOp) {
		ms := newMemStore()
		ms.addLease(store.Lease{Ref: ref, State: "open", Granted: w.grantAmount, Allocation: w.grantAmount, Expiry: fence.Add(-7 * time.Second)})
		drv := s1Driver{
			ref:          ref,
			holdDeadline: holdDeadline,
			expiry:       fence.Add(-7 * time.Second),
			baseStore:    ms,
			records:      &fakeRecords{},
			load: func() store.Loaded {
				ld, err := ms.Load(context.Background(), ref)
				if err != nil {
					t.Fatal(err)
				}
				return ld
			},
			loadPacks: func() []store.Pack {
				_, packs, _, _ := ms.snapshot(ref)
				return packs
			},
			markDraining: func() time.Time {
				ms.mu.Lock()
				ms.leases[ref].lease.State = "draining"
				ms.leases[ref].lease.FenceTime = spanner.NullTime{Time: fence, Valid: true}
				ms.mu.Unlock()
				return fence
			},
			appendDrain: func(dt store.DrainTerminal) time.Time {
				ts := fence.Add(2*time.Second + 10*time.Millisecond)
				ms.addDrain(ref, drainRowFromTerminal(dt, ts))
				return ts
			},
			insertEqDrain: func(after time.Time, rows []store.DrainTerminal) time.Time {
				eq := after.Add(10 * time.Millisecond)
				for _, dt := range rows {
					ms.addDrain(ref, drainRowFromTerminal(dt, eq))
				}
				return eq
			},
		}
		res := runS1Core(t, drv, w, split)
		assertNoUnexpectedAlerts(t, fmt.Sprintf("offline split=%v", split), res.alerts)
		l, packs, ops, chunks := ms.snapshot(ref)
		if len(chunks) != 0 {
			t.Fatalf("offline split=%v leftover chunks = %d", split, len(chunks))
		}
		return l, packs, ops
	}
	lu, pu, ou := runMem(false)
	ls, ps, osOps := runMem(true)
	if !reflect.DeepEqual(ou, wantOps) || !reflect.DeepEqual(osOps, wantOps) {
		t.Fatalf("money ops differ:\nwant:    %+v\nunsplit: %+v\nsplit:   %+v", wantOps, ou, osOps)
	}
	if !reflect.DeepEqual(winnerIDSet(pu), winnerIDSet(ps)) ||
		lu.AppliedSeq != ls.AppliedSeq || lu.AuditOsum != ls.AuditOsum ||
		lu.ShortfallTotal != ls.ShortfallTotal || lu.BoundarySeq != ls.BoundarySeq {
		t.Fatalf("offline differential mismatch: unsplit=%+v split=%+v", lu, ls)
	}

	// Byte-only DropChunks fence-tick split offline verification.
	msB := newMemStore()
	rB := store.LeaseRef{Workspace: "ws-byte-drop", LeaseID: "L-byte-drop"}
	msB.addLease(store.Lease{Ref: rB, State: "open", Granted: 100, Allocation: 100, Expiry: fence})
	rtB1, _, _ := newOfflineRuntime(t, msB, &fakeClock{t: start})
	handleAll(rtB1, on(t, rB, chunkRec(1, record.HeldHold{Auth: "hc", Estimate: 10, Deadline: deadline, Boot: boot})))
	round(rtB1)
	msB.mu.Lock()
	msB.leases[rB].lease.State = "draining"
	msB.leases[rB].lease.FenceTime = spanner.NullTime{Time: fence, Valid: true}
	msB.mu.Unlock()
	ld1, err := msB.Load(context.Background(), rB)
	if err != nil {
		t.Fatal(err)
	}
	rec2 := settle(2, "b1", 10, 0)
	tf := tick(1, fence.Add(2*time.Second))
	b2, m2, _ := measureLoadedLease(t, ld1, rec2)
	b2f, m2f, _ := measureLoadedLease(t, ld1, rec2, tf)
	if b2f != b2+store.DropChunksWriteBytes(rB) || m2f > store.MaxCommitMutations || m2 > store.MaxCommitMutations {
		t.Fatalf("byte-only DropChunks precondition: b2=%d b2f=%d m2=%d m2f=%d", b2, b2f, m2, m2f)
	}
	rtB2, _, _ := newOfflineRuntime(t, msB, &fakeClock{t: start}, func(c *Config) { c.maxCommitBytes = b2 })
	d2 := on(t, rB, rec2)
	dtf := on(t, rB, tf)
	handleAll(rtB2, d2, dtf)
	assertHeldPaused(t, rtB2.held(rB.LeaseID), true, 1, 2, "byte-only DropChunks paused")
	round(rtB2)
	lMid, _, _, chMid := msB.snapshot(rB)
	if !slices.Equal(acks(d2, dtf), []int{1, 0}) || lMid.BoundarySeq.Valid || len(chMid) != 1 {
		t.Fatalf("byte-only DropChunks prefix: acks=%v boundary=%v chunks=%d", acks(d2, dtf), lMid.BoundarySeq, len(chMid))
	}
	round(rtB2)
	lEnd, _, _, chEnd := msB.snapshot(rB)
	if dtf.acked() != 1 || !lEnd.BoundarySeq.Valid || lEnd.BoundarySeq.Int64 != 2 || len(chEnd) != 0 {
		t.Fatalf("byte-only DropChunks final: ack=%d boundary=%v chunks=%d", dtf.acked(), lEnd.BoundarySeq, len(chEnd))
	}

	// Verify in-debt split boundaries and M3 refLedger expectations offline.
	msDebt := newMemStore()
	rDebt := store.LeaseRef{Workspace: "ws-debt-off", LeaseID: "L-debt-off"}
	msDebt.addLease(store.Lease{Ref: rDebt, State: "open", Granted: 80, Allocation: 80})
	dRecs := []record.Record{
		settle(1, "f1", 50, 0),
		ckpt(2, record.CheckpointOf{Consumed: 50, Return: 20, KeyStatus: 7}),
		settle(3, "f2", 90, 0),
		settle(4, "f3", 0, 20),
		ckpt(5, record.CheckpointOf{Consumed: 140, Return: 15, KeyStatus: 7}),
		ckpt(6, record.CheckpointOf{Consumed: 140, Return: 99, KeyStatus: 7}),
		ckpt(7, record.CheckpointOf{Consumed: 999, KeyStatus: 7}),
	}
	_, dR1M := measureOpenLease(t, rDebt, dRecs[0])
	rtDebt, _, _ := newOfflineRuntime(t, msDebt, &fakeClock{t: start}, func(c *Config) { c.maxCommitMutations = dR1M })
	for _, rec := range dRecs {
		handleAll(rtDebt, on(t, rDebt, rec))
	}
	hDebt := rtDebt.held(rDebt.LeaseID)
	wantDebtSeqs := []int64{1, 2, 3, 4, 5, 7}
	wantDebtPaused := []bool{true, true, true, true, true, false}
	wantDebtApplied := []int{1, 1, 1, 1, 1, 2}
	for i, seq := range wantDebtSeqs {
		assertHeldPaused(t, hDebt, wantDebtPaused[i], wantDebtApplied[i], seq, fmt.Sprintf("offline in-debt round %d", i+1))
		round(rtDebt)
		ldDebt, _, _, _ := msDebt.snapshot(rDebt)
		if ldDebt.AppliedSeq != seq {
			t.Fatalf("offline in-debt round %d: AppliedSeq=%d, want %d", i+1, ldDebt.AppliedSeq, seq)
		}
	}
	rlDebt := newRefLedger([]int64{40, 60}, 80)
	rlDebt.ownerTerminal(1, "f1", "settle", 50, 0)
	rlDebt.checkpoint(2, 50, 20, 0)
	rlDebt.ownerTerminal(3, "f2", "settle", 90, 0)
	rlDebt.ownerTerminal(4, "f3", "settle", 0, 20)
	rlDebt.checkpoint(5, 140, 15, 0)
	rlDebt.checkpoint(6, 140, 99, 0)
	rlDebt.checkpoint(7, 999, 0, 0)
	wantDebt := rlDebt.expected("open", "", 7, nil, 0, nil)
	if !wantDebt.marked || wantDebt.faultUsage != 80 || wantDebt.returned != 35 || wantDebt.consumed != 60 ||
		wantDebt.allocation != 65 || wantDebt.totalUsage != 140 || wantDebt.totalReserved != 5 ||
		wantDebt.auditFaultSeq == nil || *wantDebt.auditFaultSeq != 6 ||
		!reflect.DeepEqual(wantDebt.donors, []donorSnap{{0, 45, 40}, {1, 20, 20}}) {
		t.Fatalf("offline in-debt refLedger mismatch: %+v", wantDebt)
	}
	rlM3 := newRefLedger([]int64{70, 500}, 100)
	rlM3.ownerTerminal(1, "a1", "settle", 40, 0)
	rlM3.ownerTerminal(2, "a2", "settle", 50, 10)
	midM3 := rlM3.expected("open", "", 2, nil, 0, nil)
	rlM3.ownerTerminal(3, "a3", "settle", 15, 10)
	rlM3.checkpoint(4, 105, 5, 0)
	rlM3.ownerTerminal(5, "a5", "settle", 20, 40)
	finM3 := rlM3.expected("open", "", 5, nil, 0, nil)
	if !reflect.DeepEqual(midM3.donors, []donorSnap{{0, 80, 80}, {1, 30, 10}}) ||
		midM3.totalUsage != 90 || midM3.totalReserved != 20 ||
		!reflect.DeepEqual(finM3.donors, []donorSnap{{0, 110, 100}, {1, 25, 25}}) ||
		finM3.totalUsage != 125 || finM3.totalReserved != 10 || finM3.returned != 5 {
		t.Fatalf("offline M3 redelivery refLedger mismatch: mid=%+v final=%+v", midM3, finM3)
	}
	rlAmb := newRefLedger([]int64{25, 500}, 40)
	rlAmb.ownerTerminal(1, "a1", "settle", 10, 0)
	rlAmb.ownerTerminal(2, "a2", "settle", 20, 5)
	rlAmb.ownerTerminal(3, "a3", "settle", 12, 5)
	finAmb := rlAmb.expected("open", "", 3, nil, 0, nil)
	if !reflect.DeepEqual(finAmb.donors, []donorSnap{{0, 30, 30}, {1, 15, 12}}) ||
		finAmb.totalUsage != 42 || finAmb.totalReserved != 3 || finAmb.allocation != 45 {
		t.Fatalf("offline M3 ambiguous refLedger mismatch: %+v", finAmb)
	}
}

func TestS1SplitDifferentialEmulator(t *testing.T) {
	ctx := context.Background()
	type emuResult struct {
		r10Snap   leaseAccountSnap
		preClose  leaseAccountSnap
		postClose leaseAccountSnap
		retired   leaseAccountSnap
		faults    []int64
		auditSeq  *int64
		alerts    []alertEntry
	}
	runEmu := func(t *testing.T, split bool) (emuResult, expectedLeaseState, expectedLeaseState, expectedLeaseState) {
		t.Helper()
		prefix := "s1u"
		if split {
			prefix = "s1s"
		}
		db, f := newIsolatedEmulatorFixture(t, prefix)
		ref, expiry := grantSharded(f, []int64{100, 110, 400}, 200)
		holdDeadline := expiry.Add(2 * time.Minute)
		w := buildS1Workload(ref, holdDeadline)
		wantR10, wantPre, wantPost, _ := buildS1Expected(w)

		var out emuResult
		var drv s1Driver
		drv = s1Driver{
			ref:          ref,
			holdDeadline: holdDeadline,
			expiry:       expiry,
			baseStore:    f.s,
			records:      f.records,
			load: func() store.Loaded {
				ld, err := f.s.Load(ctx, ref)
				if err != nil {
					t.Fatal(err)
				}
				return ld
			},
			loadPacks: func() []store.Pack {
				packs, _, err := f.s.LoadWinners(ctx, ref)
				if err != nil {
					t.Fatal(err)
				}
				return packs
			},
			markDraining: func() time.Time {
				if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, ref); err != nil || !ok {
					t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
				}
				row, _, err := f.s.ReadLease(ctx, ref)
				if err != nil || !row.FenceTime.Valid {
					t.Fatalf("ReadLease after drain: %+v %v", row, err)
				}
				return row.FenceTime.Time.UTC()
			},
			appendDrain: func(dt store.DrainTerminal) time.Time {
				got, err := f.s.Append(ctx, dt)
				if err != nil || got.Refused != "" || got.Raise != 5 {
					t.Fatalf("Append(%s): %+v %v", dt.RecordID, got, err)
				}
				return got.CommitTS
			},
			insertEqDrain: func(after time.Time, rows []store.DrainTerminal) time.Time {
				return insertEqualTSDrainRows(t, db, f.s, ref, after, rows)
			},
			assertNoCloseS: func(ver int64) {
				cr, err := f.s.CloseLease(ctx, ref, ver, time.Time{}, expiry.Add(time.Hour))
				if err != nil || cr.Refused != store.RefusedNoBoundary {
					t.Fatalf("CloseLease before boundary = %+v %v, want RefusedNoBoundary", cr, err)
				}
			},
			onAfterR10: func() {
				out.r10Snap = readLeaseAccountSnap(t, fmt.Sprintf("split=%v r10", split), db, f.s, ref)
			},
			onAfterDrained: func(rt *Runtime, obs *barrierStore, clock *fakeClock, fenceTime, eqTS time.Time) {
				// No premature reap 1us before holdDeadline + Grace.
				due := holdDeadline.Add(time.Minute)
				setClock := func(ts time.Time) {
					clock.mu.Lock()
					clock.t = ts
					clock.mu.Unlock()
				}
				if got := f.records.published(); len(got) != 0 {
					t.Fatalf("reaped before due tick: %v", got)
				}
				setClock(due.Add(-time.Microsecond))
				dt7 := on(t, ref, tick(7, due.Add(-time.Microsecond)))
				handleAll(rt, dt7)
				if _, _, _, _, reaps, closes := obs.counts(); reaps != 0 || closes != 0 {
					t.Fatalf("premature reap/close at due-1us: reaps=%d closes=%d", reaps, closes)
				}
				if got := f.records.published(); len(got) != 0 {
					t.Fatalf("published reap at due-1us: %v", got)
				}
				ldCur := drv.load()
				if refused, _, err := f.s.Reap(ctx, ref, ldCur.Lease.CommitVersion, due.Add(-time.Microsecond), store.ReapRow{
					AuthorizationID: "a-open", RecordID: "reap-a-open", Charge: 25, Estimate: 100,
					SnapshotOwnerSeq: 5, Digest: sum("early-reap"), Money: []byte("{}"),
				}); err != nil || refused != store.RefusedNotDue {
					t.Fatalf("direct early Reap = %q %v, want RefusedNotDue", refused, err)
				}
				if cr, err := f.s.CloseLease(ctx, ref, ldCur.Lease.CommitVersion, eqTS, expiry.Add(time.Hour)); err != nil || cr.Refused != store.RefusedHoldsOpen {
					t.Fatalf("CloseLease with open hold = %+v %v, want RefusedHoldsOpen", cr, err)
				}
				// Reap at due; apply and commit reap row on next tick.
				setClock(due)
				dt8 := on(t, ref, tick(8, due))
				handleAll(rt, dt8)
				if _, _, _, _, reaps, closes := obs.counts(); reaps != 1 || closes != 0 {
					t.Fatalf("at due: reaps=%d closes=%d, want 1/0", reaps, closes)
				}
				if got := f.records.published(); !slices.Equal(got, []string{"a-open/record"}) {
					t.Fatalf("reap published = %v, want [a-open/record]", got)
				}
				round(rt)
				dt9 := on(t, ref, tick(9, due.Add(time.Second)))
				handleAll(rt, dt9)
				round(rt)
				if !slices.Equal(acks(dt7, dt8, dt9), []int{1, 1, 1}) {
					t.Fatalf("reap tick acks = %v, want [1 1 1]", acks(dt7, dt8, dt9))
				}
				out.preClose = readLeaseAccountSnap(t, fmt.Sprintf("split=%v preClose", split), db, f.s, ref)

				// No premature close before expiry + MaxLife + Grace, at endSeen, or within Skew.
				end := expiry.Add(5*time.Minute + time.Minute)
				setClock(end.Add(-time.Second))
				dt10 := on(t, ref, tick(10, end.Add(-time.Second)))
				handleAll(rt, dt10)
				ldNoHold := drv.load()
				if cr, err := f.s.CloseLease(ctx, ref, ldNoHold.Lease.CommitVersion, ldNoHold.ReadTS, end.Add(-time.Second)); err != nil || cr.Refused != store.RefusedTooSoon {
					t.Fatalf("CloseLease before MaxLife+Grace = %+v %v, want RefusedTooSoon", cr, err)
				}
				setClock(end)
				dt11 := on(t, ref, tick(11, end))
				handleAll(rt, dt11)
				dt12 := on(t, ref, tick(12, end.Add(2*time.Second-time.Microsecond)))
				handleAll(rt, dt12)
				if _, _, _, _, _, closes := obs.counts(); closes != 0 {
					t.Fatalf("premature close attempt count = %d, want 0", closes)
				}
				if ld := drv.load(); ld.Lease.State != "draining" {
					t.Fatalf("closed prematurely: %+v", ld.Lease)
				}
				// Close at end + Skew.
				dt13 := on(t, ref, tick(13, end.Add(2*time.Second)))
				handleAll(rt, dt13)
				if _, _, _, _, _, closes := obs.counts(); closes != 1 {
					t.Fatalf("close attempt count = %d, want 1", closes)
				}
				if !doneHeld(rt, ref.LeaseID) || !slices.Equal(acks(dt10, dt11, dt12, dt13), []int{1, 1, 1, 1}) {
					t.Fatalf("after close: done=%v acks=%v", doneHeld(rt, ref.LeaseID), acks(dt10, dt11, dt12, dt13))
				}
				out.postClose = readLeaseAccountSnap(t, fmt.Sprintf("split=%v postClose", split), db, f.s, ref)
				if out.postClose.retireAt.Valid {
					t.Fatalf("retire_at set while packs pending: %v", out.postClose.retireAt)
				}

				// Retirement lifecycle: blocked by pending packs, then blocked by open row, then completes.
				if _, _, err := f.s.SetWorkspace(ctx, ref.Workspace, false, store.Reason{Kind: store.HoldOperator}); err != nil {
					t.Fatalf("SetWorkspace false: %v", err)
				}
				if c, ok := rt.sweepRetire(ctx); !ok || c.PendingPack != 1 || c.Retired != 0 || c.OpenRow != 0 {
					t.Fatalf("sweepRetire with pending packs = ok=%v %+v", ok, c)
				}
				openAuth, err := store.NewAuthorizationID(ref.LeaseID)
				if err != nil {
					t.Fatal(err)
				}
				if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_gateway_authorization", map[string]any{
					"authorization_id": openAuth, "workspace_id": ref.Workspace, "key_hash": "kh-s1",
					"model_id": "m-s1", "provider": "p-s1", "usage_type": "Credits",
					"estimated_microdollars": int64(1), "created_at": time.Now().UTC(), "lease_id": ref.LeaseID,
				})}); err != nil {
					t.Fatalf("insert open authorization row: %v", err)
				}
				packs := out.postClose.packs
				for _, p := range packs[:len(packs)-1] {
					if ok, err := f.s.MarkPackDone(ctx, ref, p.CommitVersion); err != nil || !ok {
						t.Fatalf("MarkPackDone(%d): %v %v", p.CommitVersion, ok, err)
					}
				}
				if rr, err := f.s.RetireLease(ctx, ref); err != nil || rr.Outcome != store.RetirePendingPack {
					t.Fatalf("RetireLease with last pack pending = %+v %v", rr, err)
				}
				lastPack := packs[len(packs)-1]
				if ok, err := f.s.MarkPackDone(ctx, ref, lastPack.CommitVersion); err != nil || !ok {
					t.Fatalf("MarkPackDone(last %d): %v %v", lastPack.CommitVersion, ok, err)
				}
				if c, ok := rt.sweepRetire(ctx); !ok || c.OpenRow != 1 || c.Retired != 0 || c.PendingPack != 0 {
					t.Fatalf("sweepRetire with open row = ok=%v %+v", ok, c)
				}
				if readRetireAt(t, db, ref).Valid {
					t.Fatal("retire_at set while open authorization row existed")
				}
				if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_gateway_authorization",
					[]string{"authorization_id", "settled"}, []any{openAuth, true})}); err != nil {
					t.Fatalf("settle open authorization row: %v", err)
				}
				if c, ok := rt.sweepRetire(ctx); !ok || c.Retired != 1 || c.OpenRow != 0 || c.PendingPack != 0 {
					t.Fatalf("sweepRetire after settle = ok=%v %+v", ok, c)
				}
				out.retired = readLeaseAccountSnap(t, fmt.Sprintf("split=%v retired", split), db, f.s, ref)
				if !out.retired.retireAt.Valid {
					t.Fatal("retire_at still NULL after retirement")
				}
				wsStatus, err := f.s.WorkspaceStatus(ctx, ref.Workspace)
				if err != nil {
					t.Fatalf("WorkspaceStatus: %v", err)
				}
				if done, why := wsStatus.Done(); !done || len(why) != 0 || wsStatus.Closed != 1 ||
					wsStatus.ClosedUnretired != 0 || wsStatus.LeaseReserved != 0 || wsStatus.CreditReserved != 0 ||
					wsStatus.PendingPacks != 0 {
					t.Fatalf("WorkspaceStatus after retirement = %+v done=%v why=%q", wsStatus, done, why)
				}
			},
		}
		core := runS1Core(t, drv, w, split)
		out.alerts = core.alerts
		for _, obs := range core.observers {
			out.faults = append(out.faults, obs.allFaults()...)
			if out.auditSeq == nil {
				out.auditSeq = obs.firstAuditFault()
			}
		}
		return out, wantR10, wantPre, wantPost
	}

	unsplit, wantR10, wantPre, wantPost := runEmu(t, false)
	split, _, _, _ := runEmu(t, true)

	for _, pair := range []struct {
		name string
		res  emuResult
	}{{"unsplit", unsplit}, {"split", split}} {
		assertMatchesExpected(t, pair.name+" r10", pair.res.r10Snap, wantR10)
		assertMatchesExpected(t, pair.name+" preClose", pair.res.preClose, wantPre)
		assertMatchesExpected(t, pair.name+" postClose", pair.res.postClose, wantPost)
		assertMatchesExpected(t, pair.name+" retired", pair.res.retired, wantPost)
		if !slices.Equal(pair.res.faults, []int64{10}) {
			t.Fatalf("%s CommitResult.Faults = %v, want [10]", pair.name, pair.res.faults)
		}
		if pair.res.auditSeq == nil || *pair.res.auditSeq != 8 {
			t.Fatalf("%s first CommitResult.AuditFault = %v, want 8", pair.name, pair.res.auditSeq)
		}
		assertNoUnexpectedAlerts(t, pair.name, pair.res.alerts, AlertAuditFault, AlertFaultUsage)
		hasAudit := slices.ContainsFunc(pair.res.alerts, func(a alertEntry) bool { return a.what == AlertAuditFault })
		hasFault := slices.ContainsFunc(pair.res.alerts, func(a alertEntry) bool { return a.what == AlertFaultUsage })
		if !hasAudit || !hasFault {
			t.Fatalf("%s missing fault alerts: %+v", pair.name, pair.res.alerts)
		}
	}
	assertSplitMatchesUnsplit(t, "r10", split.r10Snap, unsplit.r10Snap)
	assertSplitMatchesUnsplit(t, "preClose", split.preClose, unsplit.preClose)
	assertSplitMatchesUnsplit(t, "postClose", split.postClose, unsplit.postClose)
	assertSplitMatchesUnsplit(t, "retired", split.retired, unsplit.retired)
	// Confirm per-shard total_credits legitimately diverges at r10 when
	// settleCreditRows squares bookings before releases in the unsplit commit.
	gotU := []int64{unsplit.r10Snap.credits[0].totalCredits, unsplit.r10Snap.credits[1].totalCredits, unsplit.r10Snap.credits[2].totalCredits}
	gotS := []int64{split.r10Snap.credits[0].totalCredits, split.r10Snap.credits[1].totalCredits, split.r10Snap.credits[2].totalCredits}
	if !slices.Equal(gotU, []int64{125, 100, 385}) || !slices.Equal(gotS, []int64{125, 90, 395}) {
		t.Fatalf("r10 per-shard total_credits: unsplit=%v (want [125 100 385]), split=%v (want [125 90 395])", gotU, gotS)
	}
}

func TestS1DebtFaultByteDropChunksAndDrainCloseRefusalEmulator(t *testing.T) {
	ctx := context.Background()

	t.Run("in-debt fault and release while marked", func(t *testing.T) {
		run := func(split bool) (leaseAccountSnap, []int64, *int64, []alertEntry, expectedLeaseState) {
			f := newRuntimeFixture(t)
			ref, _ := grantSharded(f, []int64{40, 60}, 80)
			r1 := settle(1, "f1", 50, 0)
			r2 := ckpt(2, record.CheckpointOf{Consumed: 50, Return: 20, KeyStatus: 7})
			r3 := settle(3, "f2", 90, 0)
			r4 := settle(4, "f3", 0, 20)
			r5 := ckpt(5, record.CheckpointOf{Consumed: 140, Return: 15, KeyStatus: 7})
			r6 := ckpt(6, record.CheckpointOf{Consumed: 140, Return: 99, KeyStatus: 7})
			r7 := ckpt(7, record.CheckpointOf{Consumed: 999, KeyStatus: 7})

			rl := newRefLedger([]int64{40, 60}, 80)
			rl.ownerTerminal(1, "f1", "settle", 50, 0)
			rl.checkpoint(2, 50, 20, 0)
			rl.ownerTerminal(3, "f2", "settle", 90, 0)
			rl.ownerTerminal(4, "f3", "settle", 0, 20)
			rl.checkpoint(5, 140, 15, 0)
			rl.checkpoint(6, 140, 99, 0)
			rl.checkpoint(7, 999, 0, 0)
			want := rl.expected("open", "", 7, nil, 0, nil)

			obs := newBarrierStore(f.s)
			var opts []func(*Config)
			if split {
				_, r1M := measureOpenLease(t, ref, r1)
				r12B, r12M := measureOpenLease(t, ref, r1, r2)
				if r12M <= r1M || r12B > store.MaxCommitBytes {
					t.Fatalf("in-debt precondition: r1M=%d r12M=%d r12B=%d", r1M, r12M, r12B)
				}
				opts = append(opts, func(c *Config) { c.maxCommitMutations = r1M })
			}
			rt, alerts, alertsMu := newOfflineRuntime(t, obs, &fakeClock{t: start}, opts...)
			ds := []*fakeDelivery{
				on(t, ref, r1), on(t, ref, r2), on(t, ref, r3), on(t, ref, r4),
				on(t, ref, r5), on(t, ref, r6), on(t, ref, r7),
			}
			handleAll(rt, ds...)
			if !split {
				round(rt)
				if len(obs.commitCalls()) != 1 {
					t.Fatalf("unsplit commits = %d, want 1", len(obs.commitCalls()))
				}
			} else {
				wantSeqs := []int64{1, 2, 3, 4, 5, 7}
				wantPaused := []bool{true, true, true, true, true, false}
				wantApplied := []int{1, 1, 1, 1, 1, 2}
				h := rt.held(ref.LeaseID)
				for i, seq := range wantSeqs {
					assertHeldPaused(t, h, wantPaused[i], wantApplied[i], seq, fmt.Sprintf("in-debt split before round %d", i+1))
					round(rt)
					ld, err := f.s.Load(ctx, ref)
					if err != nil {
						t.Fatal(err)
					}
					if ld.Lease.AppliedSeq != seq {
						t.Fatalf("split round %d: AppliedSeq = %d, want %d", i+1, ld.Lease.AppliedSeq, seq)
					}
				}
			}
			for i, d := range ds {
				if d.acked() != 1 {
					t.Fatalf("split=%v r%d acked = %d, want 1", split, i+1, d.acked())
				}
			}
			snap := readLeaseAccountSnap(t, fmt.Sprintf("in-debt split=%v", split), f.db, f.s, ref)
			return snap, obs.allFaults(), obs.firstAuditFault(), snapshotAlerts(alerts, alertsMu), want
		}
		su, fu, au, alu, want := run(false)
		ss, fs, as, als, _ := run(true)
		if !want.marked || want.faultUsage != 80 || want.returned != 35 || want.consumed != 60 ||
			want.allocation != 65 || want.totalUsage != 140 || want.totalReserved != 5 ||
			want.auditFaultSeq == nil || *want.auditFaultSeq != 6 ||
			!reflect.DeepEqual(want.donors, []donorSnap{{0, 45, 40}, {1, 20, 20}}) {
			t.Fatalf("in-debt hand-check mismatch: %+v", want)
		}
		assertMatchesExpected(t, "in-debt unsplit", su, want)
		assertMatchesExpected(t, "in-debt split", ss, want)
		assertSplitMatchesUnsplit(t, "in-debt", ss, su)
		if !slices.Equal(fu, []int64{80}) || !slices.Equal(fs, []int64{80}) {
			t.Fatalf("in-debt faults: unsplit=%v split=%v, want [80]", fu, fs)
		}
		if au == nil || *au != 6 || as == nil || *as != 6 {
			t.Fatalf("in-debt audit fault seq: unsplit=%v split=%v, want 6", au, as)
		}
		assertNoUnexpectedAlerts(t, "in-debt unsplit", alu, AlertAuditFault, AlertFaultUsage)
		assertNoUnexpectedAlerts(t, "in-debt split", als, AlertAuditFault, AlertFaultUsage, AlertCommitTooLarge)
	})

	t.Run("byte-only DropChunks fence tick split and equal-ts close refusal", func(t *testing.T) {
		f := newRuntimeFixture(t)
		ref, expiry := grantSharded(f, []int64{100, 100}, 100)
		dl := expiry.Add(2 * time.Minute)
		rt1, _, _ := newOfflineRuntime(t, f.s, &fakeClock{t: expiry})
		handleAll(rt1, on(t, ref, chunkRec(1, record.HeldHold{Auth: "hc", Estimate: 10, Deadline: dl, Boot: boot})))
		round(rt1)
		if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, ref); err != nil || !ok {
			t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
		}
		ld1, err := f.s.Load(ctx, ref)
		if err != nil {
			t.Fatal(err)
		}
		fenceTime := ld1.Lease.FenceTime.Time.UTC()
		r2 := settle(2, "b1", 10, 0)
		tf := tick(1, fenceTime.Add(2*time.Second))
		b2, m2, _ := measureLoadedLease(t, ld1, r2)
		b2f, m2f, _ := measureLoadedLease(t, ld1, r2, tf)
		if b2f != b2+store.DropChunksWriteBytes(ref) || m2f > store.MaxCommitMutations || m2 > store.MaxCommitMutations {
			t.Fatalf("byte-only DropChunks precondition: b2=%d b2f=%d m2=%d m2f=%d", b2, b2f, m2, m2f)
		}
		rt2, _, _ := newOfflineRuntime(t, f.s, &fakeClock{t: expiry}, func(c *Config) { c.maxCommitBytes = b2 })
		d2 := on(t, ref, r2)
		dtf := on(t, ref, tf)
		handleAll(rt2, d2, dtf)
		assertHeldPaused(t, rt2.held(ref.LeaseID), true, 1, 2, "byte-only DropChunks paused")
		round(rt2)
		ldMid, err := f.s.Load(ctx, ref)
		if err != nil {
			t.Fatal(err)
		}
		if !slices.Equal(acks(d2, dtf), []int{1, 0}) || ldMid.Lease.BoundarySeq.Valid || len(ldMid.Chunks) != 1 {
			t.Fatalf("byte-only DropChunks prefix: acks=%v boundary=%v chunks=%d", acks(d2, dtf), ldMid.Lease.BoundarySeq, len(ldMid.Chunks))
		}
		round(rt2)
		ldEnd, err := f.s.Load(ctx, ref)
		if err != nil {
			t.Fatal(err)
		}
		if dtf.acked() != 1 || !ldEnd.Lease.BoundarySeq.Valid || ldEnd.Lease.BoundarySeq.Int64 != 2 || len(ldEnd.Chunks) != 0 {
			t.Fatalf("byte-only DropChunks final: ack=%d boundary=%v chunks=%d", dtf.acked(), ldEnd.Lease.BoundarySeq, len(ldEnd.Chunks))
		}

		u1 := store.DrainTerminal{Ref: ref, AuthorizationID: "au1", RecordID: "u1", Kind: "settle", Charge: 5, Estimate: 10, Digest: sum("u1"), Money: []byte("{}"), Cause: "past_cutoff"}
		u2 := store.DrainTerminal{Ref: ref, AuthorizationID: "au2", RecordID: "u2", Kind: "settle", Charge: 7, Estimate: 10, Digest: sum("u2"), Money: []byte("{}"), Cause: "past_cutoff"}
		eqTS := insertEqualTSDrainRows(t, f.db, f.s, ref, time.Time{}, []store.DrainTerminal{u2, u1})
		probe := load(t, "draining")
		wu1 := len(encoded(probe.drainWinner(drainRowFromTerminal(u1, eqTS))))
		wu2 := len(encoded(probe.drainWinner(drainRowFromTerminal(u2, eqTS))))
		capPack := emptyPackBytes + max(wu1, wu2)
		if emptyPackBytes+wu1+1+wu2 <= capPack {
			t.Fatalf("equal-ts cap precondition: wu1=%d wu2=%d cap=%d", wu1, wu2, capPack)
		}
		rt3, _, _ := newOfflineRuntime(t, f.s, &fakeClock{t: expiry}, func(c *Config) { c.maxPackBytes = capPack })
		dt2 := on(t, ref, tick(2, fenceTime.Add(3*time.Second)))
		handleAll(rt3, dt2)
		round(rt3)
		if dt2.acked() != 1 {
			t.Fatalf("dt2 acked = %d, want 1", dt2.acked())
		}
		ldHalf, err := f.s.Load(ctx, ref)
		if err != nil {
			t.Fatal(err)
		}
		if cr, err := f.s.CloseLease(ctx, ref, ldHalf.Lease.CommitVersion, time.Time{}, expiry.Add(time.Hour)); err != nil || cr.Refused != store.RefusedRowsBeyond {
			t.Fatalf("CloseLease with zero cursor = %+v %v, want RefusedRowsBeyond", cr, err)
		}
		if cr, err := f.s.CloseLease(ctx, ref, ldHalf.Lease.CommitVersion, eqTS, expiry.Add(time.Hour)); err != nil || cr.Refused != store.RefusedUndecided {
			t.Fatalf("CloseLease with eqTS cursor and undecided suffix = %+v %v, want RefusedUndecided", cr, err)
		}
		dt3 := on(t, ref, tick(3, fenceTime.Add(4*time.Second)))
		handleAll(rt3, dt3)
		round(rt3)
		if dt3.acked() != 1 {
			t.Fatalf("dt3 acked = %d, want 1", dt3.acked())
		}
		rl := newRefLedger([]int64{100, 100}, 100)
		rl.ownerTerminal(2, "b1", "settle", 10, 0)
		rl.drainTerminal("au1", "u1", "settle", 5)
		rl.drainTerminal("au2", "u2", "settle", 7)
		b2i := int64(2)
		assertMatchesExpected(t, "equal-ts drain final", readLeaseAccountSnap(t, "equal-ts", f.db, f.s, ref),
			rl.expected("draining", "", 2, &b2i, 0, nil))
	})

	t.Run("prefix and gap FIFO acks", func(t *testing.T) {
		f := newRuntimeFixture(t)
		ref, _ := grantSharded(f, []int64{30, 100}, 50)
		rt, alerts, alertsMu := newOfflineRuntime(t, f.s, &fakeClock{t: start})
		var omu sync.Mutex
		var order []int
		d1 := trackDelivery(on(t, ref, settle(1, "g1", 15, 0)), 1, &omu, &order)
		d2 := trackDelivery(on(t, ref, settle(2, "g2", 20, 0)), 2, &omu, &order)
		d4 := trackDelivery(on(t, ref, settle(4, "g4", 9, 0)), 4, &omu, &order)
		handleAll(rt, d1, d2)
		if !slices.Equal(acks(d1, d2, d4), []int{0, 0, 0}) {
			t.Fatalf("acked before gap commit: %v", acks(d1, d2, d4))
		}
		handleAll(rt, d4)
		if !slices.Equal(acks(d1, d2, d4), []int{1, 1, 1}) || !slices.Equal(readOrder(&omu, &order), []int{1, 2, 4}) {
			t.Fatalf("gap acks=%v order=%v, want [1 1 1] [1 2 4]", acks(d1, d2, d4), readOrder(&omu, &order))
		}
		assertNoUnexpectedAlerts(t, "gap", snapshotAlerts(alerts, alertsMu), AlertGap)
		snap := readLeaseAccountSnap(t, "gap", f.db, f.s, ref)
		if !snap.loaded.Lease.GapSeq.Valid || snap.loaded.Lease.GapSeq.Int64 != 4 {
			t.Fatalf("GapSeq = %v, want 4", snap.loaded.Lease.GapSeq)
		}
		rl := newRefLedger([]int64{30, 100}, 50)
		rl.ownerTerminal(1, "g1", "settle", 15, 0)
		rl.ownerTerminal(2, "g2", "settle", 20, 0)
		assertMatchesExpected(t, "gap final", snap, rl.expected("open", "", 2, nil, 0, nil))
	})
}

func totalTallyRefusals(rt *Runtime) int64 {
	rt.tallyMu.Lock()
	defer rt.tallyMu.Unlock()
	var n int64
	for _, b := range rt.buckets {
		n += b.Refusals
	}
	return n
}

func runRedeliveryLapseRaceScenario(t *testing.T, baseStore Store, ref store.LeaseRef, checkMid, checkFinal func(*testing.T)) {
	t.Helper()
	enc := func(rec record.Record) []byte {
		t.Helper()
		rec.Lease = ref.LeaseID
		b, err := record.Encode(rec)
		if err != nil {
			t.Fatalf("encode %+v: %v", rec, err)
		}
		return b
	}
	b1 := enc(settle(1, "a1", 40, 0))
	b2 := enc(settle(2, "a2", 50, 10))
	b3 := enc(settle(3, "a3", 15, 10))
	b4 := enc(ckpt(4, record.CheckpointOf{Consumed: 105, Return: 5, KeyStatus: 7}))
	b5 := enc(settle(5, "a5", 20, 40))

	clock := &fakeClock{t: start}
	bs1 := newBarrierStore(baseStore)
	bs2 := newBarrierStore(baseStore)
	lockW1 := newLeaseLockWatcher()
	lockW2 := newLeaseLockWatcher()
	rt1, alerts1, alerts1Mu := newOfflineRuntime(t, bs1, clock, func(c *Config) { c.onLeaseLockWait = lockW1.hook })
	rt2, alerts2, alerts2Mu := newOfflineRuntime(t, bs2, clock, func(c *Config) { c.onLeaseLockWait = lockW2.hook })

	acksLog := &ackRecorder{}
	handled1 := make(chan string, 32)
	handled2 := make(chan string, 32)
	src1 := newRedeliveringSource()
	src2 := newRedeliveringSource()
	src1.onAnyAck = func(d *lapsingDelivery, lapsed bool) { acksLog.record("m1", d, lapsed) }
	src2.onAnyAck = func(d *lapsingDelivery, lapsed bool) { acksLog.record("m2", d, lapsed) }
	src1.onHandled = func(d *lapsingDelivery) { handled1 <- d.msgID }
	src2.onHandled = func(d *lapsingDelivery) { handled2 <- d.msgID }

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	run1Done := make(chan error, 1)
	run2Done := make(chan error, 1)
	go func() { run1Done <- rt1.Run(ctx, src1) }()
	go func() { run2Done <- rt2.Run(ctx, src2) }()

	b1Pre := newCommitBarrier()
	b2Pre := newCommitBarrier()
	b2Post := newCommitBarrier()
	defer func() {
		src1.stop()
		src2.stop()
		cancel()
		within(t, "rt1.Run exit", func() {
			if err := <-run1Done; err != nil {
				t.Errorf("rt1.Run: %v", err)
			}
		})
		within(t, "rt2.Run exit", func() {
			if err := <-run2Done; err != nil {
				t.Errorf("rt2.Run: %v", err)
			}
		})
		rt1.workers.Wait()
		rt2.workers.Wait()
	}()
	defer b1Pre.open()
	defer b2Pre.open()
	defer b2Post.open()

	waitHandled := func(ch <-chan string, want ...string) {
		t.Helper()
		for _, id := range want {
			within(t, "handled "+id, func() {
				if got := <-ch; got != id {
					t.Errorf("handled = %q, want %q", got, id)
				}
			})
		}
	}
	syncRound := func(rt *Runtime) {
		rt.commitAll(ctx)
		rt.workers.Wait()
	}

	// Phase 1: suspend rt1 before Commit; lapse msg1 successively onto rt1 and rt2
	// with fresh msg2; suspend rt2 before Commit too; lapse msg1 and msg2 onto rt2
	// with fresh msg3 while both members are suspended.
	d1_1 := src1.send("msg1", ref.LeaseID, b1, start)
	waitHandled(handled1, "msg1")
	if cnt, byt, _ := rt1.PendingSnapshot(start); cnt != 1 || byt != int64(len(b1)) || acksLog.count() != 0 {
		t.Fatalf("after msg1 on rt1: pending=(%d,%d) acks=%d", cnt, byt, acksLog.count())
	}
	bs1.setOnCommit(func(ctx context.Context, call int, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		if call == 1 {
			b1Pre.enter()
		}
		return nil, time.Time{}, nil, false
	})
	r1Done := make(chan struct{})
	go func() {
		syncRound(rt1)
		close(r1Done)
	}()
	b1Pre.wait(t, "rt1 commit 1 pre-barrier")

	lockW1.reset()
	d1_2 := src1.lapse("msg1")
	lockW1.wait(t, "handle", ref.LeaseID, r1Done, "rt1 handle d1_2 during suspended commit 1")
	d1_3 := src1.lapseTo("msg1", src2)
	d2_1 := src2.send("msg2", ref.LeaseID, b2, start)
	waitHandled(handled2, "msg1", "msg2")
	if acksLog.count() != 0 {
		t.Fatalf("premature ack while rt1 suspended: m1=%+v m2=%+v", acksLog.forMember("m1"), acksLog.forMember("m2"))
	}
	if cnt, byt, _ := rt2.PendingSnapshot(start); cnt != 2 || byt != int64(len(b1)+len(b2)) {
		t.Fatalf("rt2 pending = (%d,%d), want (2,%d)", cnt, byt, len(b1)+len(b2))
	}

	bs2.setOnCommit(func(ctx context.Context, call int, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		switch call {
		case 1:
			b2Pre.enter()
			return nil, time.Time{}, nil, false
		case 2:
			res, ts, err := baseStore.Commit(ctx, reqs)
			b2Post.enter()
			return res, ts, err, true
		}
		return nil, time.Time{}, nil, false
	})
	r2Done := make(chan struct{})
	go func() {
		syncRound(rt2)
		close(r2Done)
	}()
	b2Pre.wait(t, "rt2 commit 1 pre-barrier")

	lockW2.reset()
	d1_4 := src1.lapseTo("msg1", src2)
	d2_2 := src2.lapse("msg2")
	d3_1 := src2.send("msg3", ref.LeaseID, b3, start)
	lockW2.wait(t, "handle", ref.LeaseID, r2Done, "rt2 handle d1_4 while both commits suspended")
	if acksLog.count() != 0 {
		t.Fatalf("premature ack while both commits suspended: m1=%+v m2=%+v", acksLog.forMember("m1"), acksLog.forMember("m2"))
	}

	// Release rt2 first: commits [msg1, msg2], calls late Ack on d1_3 and d2_1 in FIFO order.
	b2Pre.open()
	within(t, "rt2 commit 1 done", func() { <-r2Done })
	waitHandled(handled2, "msg1", "msg2", "msg3")
	wantM2 := []ackEvent{
		{member: "m2", msgID: "msg1", attempt: 3, lapsed: true},
		{member: "m2", msgID: "msg2", attempt: 1, lapsed: true},
	}
	if got := acksLog.forMember("m2"); !reflect.DeepEqual(got, wantM2) {
		t.Fatalf("rt2 acks after commit 1 = %+v, want %+v", got, wantM2)
	}
	if len(acksLog.forMember("m1")) != 0 {
		t.Fatalf("rt1 acked while suspended: %+v", acksLog.forMember("m1"))
	}
	if cnt, byt, _ := rt2.PendingSnapshot(start); cnt != 3 || byt != int64(len(b1)+len(b2)+len(b3)) {
		t.Fatalf("rt2 pending after commit 1 = (%d,%d), want (3,%d)", cnt, byt, len(b1)+len(b2)+len(b3))
	}
	if checkMid != nil {
		checkMid(t)
	}

	// Release rt1: RefusedVersion, zero acks, both d1_1 and d1_2 retained (> single attempt),
	// then clean round acks both in FIFO order with zero extra commits.
	b1Pre.open()
	within(t, "rt1 commit 1 done", func() { <-r1Done })
	waitHandled(handled1, "msg1")
	if bs1.refusalCount(store.RefusedVersion) != 1 {
		t.Fatalf("rt1 RefusedVersion = %d, want 1", bs1.refusalCount(store.RefusedVersion))
	}
	if got := acksLog.forMember("m1"); len(got) != 0 {
		t.Fatalf("rt1 acked on RefusedVersion: %+v", got)
	}
	if cnt, byt, _ := rt1.PendingSnapshot(start); cnt != 2 || byt != int64(2*len(b1)) {
		t.Fatalf("rt1 pending after refusal = (%d,%d), want (2,%d)", cnt, byt, 2*len(b1))
	}
	syncRound(rt1)
	if len(bs1.commitCalls()) != 1 {
		t.Fatalf("rt1 clean round issued extra commit: %d calls", len(bs1.commitCalls()))
	}
	wantM1 := []ackEvent{
		{member: "m1", msgID: "msg1", attempt: 1, lapsed: true},
		{member: "m1", msgID: "msg1", attempt: 2, lapsed: true},
	}
	if got := acksLog.forMember("m1"); !reflect.DeepEqual(got, wantM1) {
		t.Fatalf("rt1 acks after clean round = %+v, want %+v", got, wantM1)
	}
	if cnt, byt, _ := rt1.PendingSnapshot(start); cnt != 0 || byt != 0 {
		t.Fatalf("rt1 pending after clean round = (%d,%d), want (0,0)", cnt, byt)
	}

	// Phase 2: suspend rt2 after real Commit of msg3 lands (reply in flight);
	// lapse msg3 onto rt2 and rt1 and send fresh msg4 while reply is suspended.
	r2bDone := make(chan struct{})
	go func() {
		syncRound(rt2)
		close(r2bDone)
	}()
	b2Post.wait(t, "rt2 commit 2 post-barrier")
	if len(acksLog.forMember("m2")) != 2 {
		t.Fatalf("rt2 acked while commit 2 reply suspended: %+v", acksLog.forMember("m2"))
	}
	lockW2.reset()
	d3_2 := src2.lapse("msg3")
	d4_1 := src2.send("msg4", ref.LeaseID, b4, start)
	lockW2.wait(t, "handle", ref.LeaseID, r2bDone, "rt2 handle d3_2 during post-barrier")
	d3_3 := src2.lapseTo("msg3", src1)
	waitHandled(handled1, "msg3")
	if len(acksLog.forMember("m2")) != 2 || len(acksLog.forMember("m1")) != 2 {
		t.Fatalf("premature ack during post-barrier: m1=%+v m2=%+v", acksLog.forMember("m1"), acksLog.forMember("m2"))
	}

	b2Post.open()
	within(t, "rt2 commit 2 done", func() { <-r2bDone })
	waitHandled(handled2, "msg3", "msg4")
	wantM2 = append(wantM2,
		ackEvent{member: "m2", msgID: "msg1", attempt: 4, lapsed: false},
		ackEvent{member: "m2", msgID: "msg2", attempt: 2, lapsed: false},
		ackEvent{member: "m2", msgID: "msg3", attempt: 1, lapsed: true},
	)
	if got := acksLog.forMember("m2"); !reflect.DeepEqual(got, wantM2) {
		t.Fatalf("rt2 acks after commit 2 = %+v, want %+v", got, wantM2)
	}
	if cnt, byt, _ := rt2.PendingSnapshot(start); cnt != 2 || byt != int64(len(b3)+len(b4)) {
		t.Fatalf("rt2 pending after commit 2 = (%d,%d), want (2,%d)", cnt, byt, len(b3)+len(b4))
	}

	// Lapse uncommitted msg4 to rt1 and send fresh msg5 to rt1 before rt2 commits msg4.
	d4_2 := src2.lapseTo("msg4", src1)
	d5_1 := src1.send("msg5", ref.LeaseID, b5, start)
	waitHandled(handled1, "msg4", "msg5")
	if cnt, byt, _ := rt1.PendingSnapshot(start); cnt != 3 || byt != int64(len(b3)+len(b4)+len(b5)) {
		t.Fatalf("rt1 pending before takeover = (%d,%d), want (3,%d)", cnt, byt, len(b3)+len(b4)+len(b5))
	}
	syncRound(rt2)
	wantM2 = append(wantM2,
		ackEvent{member: "m2", msgID: "msg3", attempt: 2, lapsed: true},
		ackEvent{member: "m2", msgID: "msg4", attempt: 1, lapsed: true},
	)
	if got := acksLog.forMember("m2"); !reflect.DeepEqual(got, wantM2) {
		t.Fatalf("rt2 final acks = %+v, want %+v", got, wantM2)
	}
	if cnt, byt, _ := rt2.PendingSnapshot(start); cnt != 0 || byt != 0 {
		t.Fatalf("rt2 final pending = (%d,%d), want (0,0)", cnt, byt)
	}

	// rt1 fails with RefusedVersion (stale version 1 vs 3), emits zero acks,
	// reloads, skips msg3 and msg4, applies msg5, and commits msg5 on next round.
	syncRound(rt1)
	if bs1.refusalCount(store.RefusedVersion) != 2 || len(acksLog.forMember("m1")) != 2 {
		t.Fatalf("rt1 second refusal: refusals=%d acks=%+v", bs1.refusalCount(store.RefusedVersion), acksLog.forMember("m1"))
	}
	syncRound(rt1)
	wantM1 = append(wantM1,
		ackEvent{member: "m1", msgID: "msg3", attempt: 3, lapsed: false},
		ackEvent{member: "m1", msgID: "msg4", attempt: 2, lapsed: false},
		ackEvent{member: "m1", msgID: "msg5", attempt: 1, lapsed: false},
	)
	if got := acksLog.forMember("m1"); !reflect.DeepEqual(got, wantM1) {
		t.Fatalf("rt1 final acks = %+v, want %+v", got, wantM1)
	}
	if cnt, byt, _ := rt1.PendingSnapshot(start); cnt != 0 || byt != 0 {
		t.Fatalf("rt1 final pending = (%d,%d), want (0,0)", cnt, byt)
	}
	for _, d := range []*lapsingDelivery{d1_1, d1_2, d1_3, d2_1, d3_1, d3_2, d4_1} {
		if d.acked.Load() != 0 || d.lateAcks.Load() != 1 {
			t.Fatalf("lapsed %s#%d: acked=%d late=%d, want 0/1", d.msgID, d.attempt, d.acked.Load(), d.lateAcks.Load())
		}
	}
	for _, d := range []*lapsingDelivery{d1_4, d2_2, d3_3, d4_2, d5_1} {
		if d.acked.Load() != 1 || d.lateAcks.Load() != 0 {
			t.Fatalf("active %s#%d: acked=%d late=%d, want 1/0", d.msgID, d.attempt, d.acked.Load(), d.lateAcks.Load())
		}
	}
	assertNoUnexpectedAlerts(t, "rt1", snapshotAlerts(alerts1, alerts1Mu))
	assertNoUnexpectedAlerts(t, "rt2", snapshotAlerts(alerts2, alerts2Mu))
	if checkFinal != nil {
		checkFinal(t)
	}
}

func TestM3RedeliverySuccessiveLapsesEmulator(t *testing.T) {
	f := newRuntimeFixture(t)
	ref, _ := grantSharded(f, []int64{70, 500}, 100)
	rl := newRefLedger([]int64{70, 500}, 100)
	rl.ownerTerminal(1, "a1", "settle", 40, 0)
	rl.ownerTerminal(2, "a2", "settle", 50, 10)
	wantMid := rl.expected("open", "", 2, nil, 0, nil)
	rl.ownerTerminal(3, "a3", "settle", 15, 10)
	rl.checkpoint(4, 105, 5, 0)
	rl.ownerTerminal(5, "a5", "settle", 20, 40)
	wantFinal := rl.expected("open", "", 5, nil, 0, nil)
	if !reflect.DeepEqual(wantMid.donors, []donorSnap{{0, 80, 80}, {1, 30, 10}}) ||
		wantMid.totalUsage != 90 || wantMid.totalReserved != 20 ||
		!reflect.DeepEqual(wantFinal.donors, []donorSnap{{0, 110, 100}, {1, 25, 25}}) ||
		wantFinal.totalUsage != 125 || wantFinal.totalReserved != 10 || wantFinal.returned != 5 {
		t.Fatalf("redelivery hand-check mismatch: mid=%+v final=%+v", wantMid, wantFinal)
	}
	runRedeliveryLapseRaceScenario(t, f.s, ref,
		func(t *testing.T) {
			t.Helper()
			snap := readLeaseAccountSnap(t, "m3 redel mid", f.db, f.s, ref)
			assertMatchesExpected(t, "m3 redel mid", snap, wantMid)
			if snap.loaded.Lease.CommitVersion != 1 {
				t.Fatalf("mid CommitVersion = %d, want 1", snap.loaded.Lease.CommitVersion)
			}
		},
		func(t *testing.T) {
			t.Helper()
			snap := readLeaseAccountSnap(t, "m3 redel final", f.db, f.s, ref)
			assertMatchesExpected(t, "m3 redel final", snap, wantFinal)
			if snap.loaded.Lease.CommitVersion != 4 || len(snap.packs) != 3 {
				t.Fatalf("final version=%d packs=%d, want 4/3", snap.loaded.Lease.CommitVersion, len(snap.packs))
			}
			var gotVers []int64
			for _, p := range snap.packs {
				gotVers = append(gotVers, p.CommitVersion)
			}
			if !slices.Equal(gotVers, []int64{1, 2, 4}) {
				t.Fatalf("final pack versions = %v, want [1 2 4]", gotVers)
			}
		},
	)
}

type ambiguousBackend struct {
	base       Store
	rA, rB     store.LeaseRef
	checkState func(t *testing.T, label string, wantAMoney []store.MoneyOp, wantAWins map[string]string, wantAPacks int, wantASeq int64, bCommitted bool)
}

// subtest is how each subtest runs: in real time against the emulator, or
// instant.
func runAmbiguousReplyScenario(t *testing.T, subtest func(func(*testing.T)) func(*testing.T),
	makeBackend func(*testing.T) ambiguousBackend) {
	t.Helper()
	recA1 := settle(1, "a1", 10, 0)
	recA2 := settle(2, "a2", 20, 5)
	recA3 := settle(3, "a3", 12, 5)
	recB1 := settle(1, "b1", 7, 0)
	probe := load(t, "open")
	w1Len := len(encoded(probe.terminalWinner(recA1)))
	w2Len := len(encoded(probe.terminalWinner(recA2)))
	w3Len := len(encoded(probe.terminalWinner(recA3)))
	packCap := emptyPackBytes + max(w1Len, w2Len, w3Len)
	if emptyPackBytes+w1Len+1+w2Len <= packCap || emptyPackBytes+w2Len+1+w3Len <= packCap {
		t.Fatalf("packCap precondition: w1=%d w2=%d w3=%d cap=%d", w1Len, w2Len, w3Len, packCap)
	}
	moneyA1 := []store.MoneyOp{store.Book(10, 0)}
	moneyA123 := []store.MoneyOp{store.Book(10, 0), store.Book(20, 5), store.Book(12, 5)}
	winsA1 := map[string]string{"a1": "o1"}
	winsA123 := map[string]string{"a1": "o1", "a2": "o2", "a3": "o3"}

	type setupResult struct {
		be       ambiguousBackend
		bs       *barrierStore
		rt       *Runtime
		lockW    *leaseLockWatcher
		alerts   *[]alertEntry
		alertsMu *sync.Mutex
		dA1, dA2 *fakeDelivery
		dA3, dB1 *fakeDelivery
		orderA   *[]int
		orderAMu *sync.Mutex
		ctx      context.Context
		cancel   context.CancelFunc
	}
	setup := func(t *testing.T) setupResult {
		t.Helper()
		be := makeBackend(t)
		if be.rA.LeaseID >= be.rB.LeaseID {
			t.Fatalf("expected rA.LeaseID < rB.LeaseID, got %q >= %q", be.rA.LeaseID, be.rB.LeaseID)
		}
		bA, mA := measureOpenLease(t, be.rA, recA1)
		bB, mB := measureOpenLease(t, be.rB, recB1)
		if bA+bB > store.MaxCommitBytes || mA+mB > store.MaxCommitMutations {
			t.Fatalf("batch precondition failed: A=(%d,%d) B=(%d,%d)", bA, mA, bB, mB)
		}
		bs := newBarrierStore(be.base)
		clock := &fakeClock{t: start}
		lockW := newLeaseLockWatcher()
		rt, alerts, alertsMu := newOfflineRuntime(t, bs, clock, func(c *Config) {
			c.maxPackBytes = packCap
			c.onLeaseLockWait = lockW.hook
		})
		var omu sync.Mutex
		var order []int
		dA1 := trackDelivery(on(t, be.rA, recA1), 1, &omu, &order)
		dA2 := trackDelivery(on(t, be.rA, recA2), 2, &omu, &order)
		dA3 := trackDelivery(on(t, be.rA, recA3), 3, &omu, &order)
		dB1 := on(t, be.rB, recB1)
		handleAll(rt, dA1, dA2, dB1)
		assertHeldPaused(t, rt.held(be.rA.LeaseID), true, 1, 1, "A paused on a2")
		assertHeldPaused(t, rt.held(be.rB.LeaseID), false, 1, 1, "B applied b1")
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		t.Cleanup(cancel)
		return setupResult{be: be, bs: bs, rt: rt, lockW: lockW, alerts: alerts, alertsMu: alertsMu,
			dA1: dA1, dA2: dA2, dA3: dA3, dB1: dB1, orderA: &order, orderAMu: &omu, ctx: ctx, cancel: cancel}
	}
	countQuarantine := func(alerts []alertEntry, leaseID string) int {
		n := 0
		prefix := "lease=" + leaseID + " "
		for _, a := range alerts {
			if a.what == AlertLeaseQuarantined && strings.HasPrefix(a.subject, prefix) {
				n++
			}
		}
		return n
	}

	// (1) Primary lands, reply suspended then lost with InvalidArgument -> solo retries get RefusedVersion.
	t.Run("primary lands lost with InvalidArgument", subtest(func(t *testing.T) {
		s := setup(t)
		post := newCommitBarrier()
		defer post.open()
		s.bs.setOnCommit(func(ctx context.Context, call int, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			if call == 1 {
				if _, _, err := s.be.base.Commit(ctx, reqs); err != nil {
					return nil, time.Time{}, err, true
				}
				post.enter()
				return nil, time.Time{}, status.Error(codes.InvalidArgument, "injected"), true
			}
			return nil, time.Time{}, nil, false
		})
		r1Done := make(chan struct{})
		go func() {
			s.rt.commitAll(s.ctx)
			s.rt.workers.Wait()
			close(r1Done)
		}()
		post.wait(t, "primary post-barrier")
		a3Done := make(chan struct{})
		go func() {
			s.rt.handle(s.ctx, s.dA3)
			close(a3Done)
		}()
		s.lockW.wait(t, "handle", s.be.rA.LeaseID, a3Done, "fresh dA3 during suspended primary")
		if got := acks(s.dA1, s.dA2, s.dA3, s.dB1); !slices.Equal(got, []int{0, 0, 0, 0}) {
			t.Fatalf("acked while primary suspended: %v", got)
		}
		post.open()
		within(t, "round 1 done", func() { <-r1Done })
		within(t, "dA3 handled", func() { <-a3Done })
		if got := acks(s.dA1, s.dA2, s.dA3, s.dB1); !slices.Equal(got, []int{0, 0, 0, 0}) {
			t.Fatalf("acked after ambiguous primary and refused solos: %v", got)
		}
		wantBatches := [][]string{{s.be.rA.LeaseID, s.be.rB.LeaseID}, {s.be.rA.LeaseID}, {s.be.rB.LeaseID}}
		if got := batchLeaseIDs(s.bs.commitCalls()); !reflect.DeepEqual(got, wantBatches) {
			t.Fatalf("batches = %v, want %v", got, wantBatches)
		}
		if s.bs.refusalCount(store.RefusedVersion) != 2 || totalTallyRefusals(s.rt) != 2 {
			t.Fatalf("refusals: store=%d tally=%d, want 2/2", s.bs.refusalCount(store.RefusedVersion), totalTallyRefusals(s.rt))
		}
		assertNoUnexpectedAlerts(t, "primary InvalidArgument", snapshotAlerts(s.alerts, s.alertsMu))
		assertHeldPaused(t, s.rt.held(s.be.rA.LeaseID), true, 2, 2, "A recovered suffix a2 and paused a3")
		if cnt, _, _ := s.rt.PendingSnapshot(start); cnt != 4 {
			t.Fatalf("pending = %d, want 4", cnt)
		}
		s.be.checkState(t, "mid", moneyA1, winsA1, 1, 1, true)

		s.rt.commitAll(s.ctx)
		s.rt.workers.Wait()
		if !slices.Equal(acks(s.dA1, s.dA2, s.dA3, s.dB1), []int{1, 1, 0, 1}) ||
			!slices.Equal(readOrder(s.orderAMu, s.orderA), []int{1, 2}) {
			t.Fatalf("after round 2: acks=%v order=%v", acks(s.dA1, s.dA2, s.dA3, s.dB1), readOrder(s.orderAMu, s.orderA))
		}
		s.rt.commitAll(s.ctx)
		s.rt.workers.Wait()
		if !slices.Equal(acks(s.dA1, s.dA2, s.dA3, s.dB1), []int{1, 1, 1, 1}) ||
			!slices.Equal(readOrder(s.orderAMu, s.orderA), []int{1, 2, 3}) {
			t.Fatalf("after round 3: acks=%v order=%v", acks(s.dA1, s.dA2, s.dA3, s.dB1), readOrder(s.orderAMu, s.orderA))
		}
		if cnt, byt, _ := s.rt.PendingSnapshot(start); cnt != 0 || byt != 0 {
			t.Fatalf("final pending = (%d,%d), want (0,0)", cnt, byt)
		}
		s.be.checkState(t, "final", moneyA123, winsA123, 3, 3, true)
	}))

	// (2) Primary fails before commit with InvalidArgument; solo A lands and reply is
	// suspended then lost (Unavailable or InvalidArgument); solo B fails and is quarantined once.
	for _, tc := range []struct {
		name      string
		soloErr   error
		wantAQuar bool
	}{
		{"Unavailable", status.Error(codes.Unavailable, "lost"), false},
		{"InvalidArgument", status.Error(codes.InvalidArgument, "lost"), true},
	} {
		t.Run("solo A lost with "+tc.name, subtest(func(t *testing.T) {
			s := setup(t)
			post := newCommitBarrier()
			defer post.open()
			var lostA atomic.Bool
			lostA.Store(true)
			s.bs.setOnCommit(func(ctx context.Context, call int, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if len(reqs) == 2 {
					return nil, time.Time{}, status.Error(codes.InvalidArgument, "primary"), true
				}
				if reqs[0].Ref == s.be.rB {
					return nil, time.Time{}, status.Error(codes.InvalidArgument, "b bad"), true
				}
				if reqs[0].Ref == s.be.rA && lostA.CompareAndSwap(true, false) {
					if _, _, err := s.be.base.Commit(ctx, reqs); err != nil {
						return nil, time.Time{}, err, true
					}
					post.enter()
					return nil, time.Time{}, tc.soloErr, true
				}
				return nil, time.Time{}, nil, false
			})
			r1Done := make(chan struct{})
			go func() {
				s.rt.commitAll(s.ctx)
				s.rt.workers.Wait()
				close(r1Done)
			}()
			post.wait(t, "solo A post-barrier")
			a3Done := make(chan struct{})
			go func() {
				s.rt.handle(s.ctx, s.dA3)
				close(a3Done)
			}()
			s.lockW.wait(t, "handle", s.be.rA.LeaseID, a3Done, "fresh dA3 during suspended solo A")
			if got := acks(s.dA1, s.dA2, s.dA3, s.dB1); !slices.Equal(got, []int{0, 0, 0, 0}) {
				t.Fatalf("acked while solo A suspended: %v", got)
			}
			post.open()
			within(t, "round 1 done", func() { <-r1Done })
			within(t, "dA3 handled", func() { <-a3Done })
			if got := acks(s.dA1, s.dA2, s.dA3, s.dB1); !slices.Equal(got, []int{0, 0, 0, 0}) {
				t.Fatalf("acked after ambiguous solo A: %v", got)
			}
			wantBatches := [][]string{{s.be.rA.LeaseID, s.be.rB.LeaseID}, {s.be.rA.LeaseID}, {s.be.rB.LeaseID}}
			if got := batchLeaseIDs(s.bs.commitCalls()); !reflect.DeepEqual(got, wantBatches) {
				t.Fatalf("batches = %v, want %v", got, wantBatches)
			}
			hA, hB := s.rt.held(s.be.rA.LeaseID), s.rt.held(s.be.rB.LeaseID)
			hA.mu.Lock()
			qA := hA.quarantined
			hA.mu.Unlock()
			hB.mu.Lock()
			qB := hB.quarantined
			hB.mu.Unlock()
			if qA != tc.wantAQuar || !qB {
				t.Fatalf("quarantine after round 1: A=%v (want %v) B=%v (want true)", qA, tc.wantAQuar, qB)
			}
			assertHeldPaused(t, hA, true, 2, 2, "A recovered suffix a2 and paused a3")
			s.be.checkState(t, "mid", moneyA1, winsA1, 1, 1, false)

			s.rt.commitAll(s.ctx)
			s.rt.workers.Wait()
			if !slices.Equal(acks(s.dA1, s.dA2, s.dA3, s.dB1), []int{1, 1, 0, 0}) ||
				!slices.Equal(readOrder(s.orderAMu, s.orderA), []int{1, 2}) {
				t.Fatalf("after round 2: acks=%v order=%v", acks(s.dA1, s.dA2, s.dA3, s.dB1), readOrder(s.orderAMu, s.orderA))
			}
			hA.mu.Lock()
			qA2 := hA.quarantined
			hA.mu.Unlock()
			if qA2 {
				t.Fatal("A remained quarantined after suffix commit succeeded")
			}

			s.rt.commitAll(s.ctx)
			s.rt.workers.Wait()
			if !slices.Equal(acks(s.dA1, s.dA2, s.dA3, s.dB1), []int{1, 1, 1, 0}) ||
				!slices.Equal(readOrder(s.orderAMu, s.orderA), []int{1, 2, 3}) {
				t.Fatalf("after round 3: acks=%v order=%v", acks(s.dA1, s.dA2, s.dA3, s.dB1), readOrder(s.orderAMu, s.orderA))
			}
			al := snapshotAlerts(s.alerts, s.alertsMu)
			wantAAlerts := 0
			if tc.wantAQuar {
				wantAAlerts = 1
			}
			if countQuarantine(al, s.be.rB.LeaseID) != 1 || countQuarantine(al, s.be.rA.LeaseID) != wantAAlerts {
				t.Fatalf("quarantine alerts: B=%d (want 1) A=%d (want %d) all=%+v",
					countQuarantine(al, s.be.rB.LeaseID), countQuarantine(al, s.be.rA.LeaseID), wantAAlerts, al)
			}
			s.be.checkState(t, "final", moneyA123, winsA123, 3, 3, false)
		}))
	}

	// (3) Plain errInjected lost reply on [A, B] -> zero solo retries, zero quarantine, FIFO acks.
	t.Run("plain errInjected lost reply", subtest(func(t *testing.T) {
		s := setup(t)
		post := newCommitBarrier()
		defer post.open()
		s.bs.setOnCommit(func(ctx context.Context, call int, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			if call == 1 {
				if _, _, err := s.be.base.Commit(ctx, reqs); err != nil {
					return nil, time.Time{}, err, true
				}
				post.enter()
				return nil, time.Time{}, errInjected, true
			}
			return nil, time.Time{}, nil, false
		})
		r1Done := make(chan struct{})
		go func() {
			s.rt.commitAll(s.ctx)
			s.rt.workers.Wait()
			close(r1Done)
		}()
		post.wait(t, "plain errInjected post-barrier")
		a3Done := make(chan struct{})
		go func() {
			s.rt.handle(s.ctx, s.dA3)
			close(a3Done)
		}()
		s.lockW.wait(t, "handle", s.be.rA.LeaseID, a3Done, "fresh dA3 during suspended errInjected primary")
		if got := acks(s.dA1, s.dA2, s.dA3, s.dB1); !slices.Equal(got, []int{0, 0, 0, 0}) {
			t.Fatalf("acked while errInjected primary suspended: %v", got)
		}
		post.open()
		within(t, "round 1 done", func() { <-r1Done })
		within(t, "dA3 handled", func() { <-a3Done })
		wantBatches := [][]string{{s.be.rA.LeaseID, s.be.rB.LeaseID}}
		if got := batchLeaseIDs(s.bs.commitCalls()); !reflect.DeepEqual(got, wantBatches) {
			t.Fatalf("plain errInjected batches = %v, want %v (zero solo retries)", got, wantBatches)
		}
		if got := acks(s.dA1, s.dA2, s.dA3, s.dB1); !slices.Equal(got, []int{0, 0, 0, 0}) {
			t.Fatalf("acked after lost reply: %v", got)
		}
		assertNoUnexpectedAlerts(t, "plain errInjected", snapshotAlerts(s.alerts, s.alertsMu))
		assertHeldPaused(t, s.rt.held(s.be.rA.LeaseID), true, 2, 2, "A recovered suffix a2 and paused a3")
		s.be.checkState(t, "mid", moneyA1, winsA1, 1, 1, true)

		s.rt.commitAll(s.ctx)
		s.rt.workers.Wait()
		if !slices.Equal(acks(s.dA1, s.dA2, s.dA3, s.dB1), []int{1, 1, 0, 1}) ||
			!slices.Equal(readOrder(s.orderAMu, s.orderA), []int{1, 2}) {
			t.Fatalf("after round 2: acks=%v order=%v", acks(s.dA1, s.dA2, s.dA3, s.dB1), readOrder(s.orderAMu, s.orderA))
		}
		s.rt.commitAll(s.ctx)
		s.rt.workers.Wait()
		if !slices.Equal(acks(s.dA1, s.dA2, s.dA3, s.dB1), []int{1, 1, 1, 1}) ||
			!slices.Equal(readOrder(s.orderAMu, s.orderA), []int{1, 2, 3}) {
			t.Fatalf("after round 3: acks=%v order=%v", acks(s.dA1, s.dA2, s.dA3, s.dB1), readOrder(s.orderAMu, s.orderA))
		}
		if cnt, byt, _ := s.rt.PendingSnapshot(start); cnt != 0 || byt != 0 {
			t.Fatalf("final pending = (%d,%d), want (0,0)", cnt, byt)
		}
		s.be.checkState(t, "final", moneyA123, winsA123, 3, 3, true)
	}))

	// (4) Primary lands, reply suspended then lost with InvalidArgument while a1 and a2
	// lapse to a second member rt2 that commits a2 before rt1's reply returns.
	t.Run("primary lost with peer takeover committing suffix", subtest(func(t *testing.T) {
		be := makeBackend(t)
		bs1 := newBarrierStore(be.base)
		bs2 := newBarrierStore(be.base)
		lockW1 := newLeaseLockWatcher()
		rt1, alerts1, alerts1Mu := newOfflineRuntime(t, bs1, &fakeClock{t: start}, func(c *Config) {
			c.maxPackBytes = packCap
			c.onLeaseLockWait = lockW1.hook
		})
		rt2, alerts2, alerts2Mu := newOfflineRuntime(t, bs2, &fakeClock{t: start})
		var omu sync.Mutex
		var ord1, ord2 []int
		seqOf := map[string]int{"a1": 1, "a2": 2}
		src1 := newRedeliveringSource()
		src2 := newRedeliveringSource()
		src1.onAnyAck = func(d *lapsingDelivery, _ bool) {
			omu.Lock()
			ord1 = append(ord1, seqOf[d.msgID])
			omu.Unlock()
		}
		src2.onAnyAck = func(d *lapsingDelivery, _ bool) {
			omu.Lock()
			ord2 = append(ord2, seqOf[d.msgID])
			omu.Unlock()
		}
		encA := func(r record.Record) []byte {
			r.Lease = be.rA.LeaseID
			b, err := record.Encode(r)
			if err != nil {
				t.Fatal(err)
			}
			return b
		}
		dA1 := src1.send("a1", be.rA.LeaseID, encA(recA1), start)
		dA2 := src1.send("a2", be.rA.LeaseID, encA(recA2), start)
		dA3 := trackDelivery(on(t, be.rA, recA3), 3, &omu, &ord1)
		dB1 := on(t, be.rB, recB1)
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		rt1.handle(ctx, dA1)
		rt1.handle(ctx, dA2)
		rt1.handle(ctx, dB1)
		assertHeldPaused(t, rt1.held(be.rA.LeaseID), true, 1, 1, "rt1 A paused on a2")

		post := newCommitBarrier()
		defer post.open()
		bs1.setOnCommit(func(ctx context.Context, call int, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			if call == 1 {
				if _, _, err := be.base.Commit(ctx, reqs); err != nil {
					return nil, time.Time{}, err, true
				}
				post.enter()
				return nil, time.Time{}, status.Error(codes.InvalidArgument, "injected"), true
			}
			return nil, time.Time{}, nil, false
		})
		r1Done := make(chan struct{})
		go func() {
			rt1.commitAll(ctx)
			rt1.workers.Wait()
			close(r1Done)
		}()
		post.wait(t, "rt1 primary post-barrier")

		dA1_2 := src1.lapseTo("a1", src2)
		dA2_2 := src1.lapseTo("a2", src2)
		rt2.handle(ctx, dA1_2)
		rt2.handle(ctx, dA2_2)
		rt2.commitAll(ctx)
		rt2.workers.Wait()
		if dA1_2.acked.Load() != 1 || dA2_2.acked.Load() != 1 || !slices.Equal(readOrder(&omu, &ord2), []int{1, 2}) {
			t.Fatalf("rt2 peer acks: d1=%d d2=%d order=%v", dA1_2.acked.Load(), dA2_2.acked.Load(), readOrder(&omu, &ord2))
		}
		a3Done := make(chan struct{})
		go func() {
			rt1.handle(ctx, dA3)
			close(a3Done)
		}()
		lockW1.wait(t, "handle", be.rA.LeaseID, a3Done, "fresh dA3 during peer takeover")
		if len(readOrder(&omu, &ord1)) != 0 || dB1.acked() != 0 {
			t.Fatalf("rt1 acked while suspended: ord1=%v dB1=%d", readOrder(&omu, &ord1), dB1.acked())
		}

		post.open()
		within(t, "rt1 round 1 done", func() { <-r1Done })
		within(t, "dA3 handled", func() { <-a3Done })
		wantBatches := [][]string{{be.rA.LeaseID, be.rB.LeaseID}, {be.rA.LeaseID}, {be.rB.LeaseID}}
		if got := batchLeaseIDs(bs1.commitCalls()); !reflect.DeepEqual(got, wantBatches) {
			t.Fatalf("rt1 batches = %v, want %v", got, wantBatches)
		}
		if bs1.refusalCount(store.RefusedVersion) != 2 || len(readOrder(&omu, &ord1)) != 0 || dB1.acked() != 0 {
			t.Fatalf("rt1 after refused solos: refusals=%d ord1=%v dB1=%d",
				bs1.refusalCount(store.RefusedVersion), readOrder(&omu, &ord1), dB1.acked())
		}
		assertHeldPaused(t, rt1.held(be.rA.LeaseID), false, 3, 3, "rt1 skipped a1,a2 and applied a3")
		be.checkState(t, "after peer a2", []store.MoneyOp{store.Book(10, 0), store.Book(20, 5)},
			map[string]string{"a1": "o1", "a2": "o2"}, 2, 2, true)

		rt1.commitAll(ctx)
		rt1.workers.Wait()
		if dA1.lateAcks.Load() != 1 || dA2.lateAcks.Load() != 1 || dA3.acked() != 1 || dB1.acked() != 1 ||
			!slices.Equal(readOrder(&omu, &ord1), []int{1, 2, 3}) {
			t.Fatalf("rt1 final acks: d1.late=%d d2.late=%d d3=%d dB1=%d order=%v",
				dA1.lateAcks.Load(), dA2.lateAcks.Load(), dA3.acked(), dB1.acked(), readOrder(&omu, &ord1))
		}
		if cnt, byt, _ := rt1.PendingSnapshot(start); cnt != 0 || byt != 0 {
			t.Fatalf("rt1 final pending = (%d,%d), want (0,0)", cnt, byt)
		}
		assertNoUnexpectedAlerts(t, "peer takeover rt1", snapshotAlerts(alerts1, alerts1Mu))
		assertNoUnexpectedAlerts(t, "peer takeover rt2", snapshotAlerts(alerts2, alerts2Mu))
		be.checkState(t, "final", moneyA123, winsA123, 3, 3, true)
	}))
}

func TestM3AmbiguousPrimaryAndSoloRepliesEmulator(t *testing.T) {
	realTime := func(f func(*testing.T)) func(*testing.T) { return f }
	runAmbiguousReplyScenario(t, realTime, func(t *testing.T) ambiguousBackend {
		f := newRuntimeFixture(t)
		id1, id2 := store.NewLeaseID(), store.NewLeaseID()
		if id1 > id2 {
			id1, id2 = id2, id1
		}
		rA, _ := grantShardedID(f, id1, []int64{25, 500}, 40)
		rB, _ := grantShardedID(f, id2, []int64{50, 500}, 100)
		return ambiguousBackend{
			base: f.s,
			rA:   rA,
			rB:   rB,
			checkState: func(t *testing.T, label string, _ []store.MoneyOp, _ map[string]string, wantAPacks int, wantASeq int64, bCommitted bool) {
				t.Helper()
				rlA := newRefLedger([]int64{25, 500}, 40)
				if wantASeq >= 1 {
					rlA.ownerTerminal(1, "a1", "settle", 10, 0)
				}
				if wantASeq >= 2 {
					rlA.ownerTerminal(2, "a2", "settle", 20, 5)
				}
				if wantASeq >= 3 {
					rlA.ownerTerminal(3, "a3", "settle", 12, 5)
				}
				snapA := readLeaseAccountSnap(t, label+" A", f.db, f.s, rA)
				assertMatchesExpected(t, label+" A", snapA, rlA.expected("open", "", wantASeq, nil, 0, nil))
				if len(snapA.packs) != wantAPacks {
					t.Fatalf("%s A: packs = %d, want %d", label, len(snapA.packs), wantAPacks)
				}
				rlB := newRefLedger([]int64{50, 500}, 100)
				var bSeq int64
				if bCommitted {
					rlB.ownerTerminal(1, "b1", "settle", 7, 0)
					bSeq = 1
				}
				snapB := readLeaseAccountSnap(t, label+" B", f.db, f.s, rB)
				assertMatchesExpected(t, label+" B", snapB, rlB.expected("open", "", bSeq, nil, 0, nil))
			},
		}
	})
}

func TestS1OfflineOpenToDrainingAndPausedEdgeCases(t *testing.T) {
	clock := &fakeClock{t: start}
	// Item 7: open almost-full lease -> pre-fence tick Behind -> Drained ->
	// owner terminal Behind -> LoadWinners -> retry returns Full with zero mutation.
	ms := newMemStore()
	r := store.LeaseRef{Workspace: "ws-i7", LeaseID: "L-i7"}
	ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
	w1Len := len(encoded(load(t, "open").terminalWinner(settle(1, "a1", 10, 0))))
	packCap := emptyPackBytes + w1Len + 1
	rt, _, _ := newOfflineRuntime(t, ms, clock, func(c *Config) { c.maxPackBytes = packCap })
	d1 := on(t, r, settle(1, "a1", 10, 0))
	handleAll(rt, d1)
	// Lease transitions to draining in Spanner with an existing fence.
	ms.mu.Lock()
	ms.leases[r].lease.State = "draining"
	ms.leases[r].lease.FenceTime = spanner.NullTime{Time: fence, Valid: true}
	ms.mu.Unlock()
	// Pre-fence tick (TickAt < fence + skew) triggers ReadLease -> Drained (sKnown=false, winnersLoaded=false).
	dTick := on(t, r, tick(1, fence.Add(time.Second)))
	handleAll(rt, dTick)
	h := rt.held(r.LeaseID)
	h.mu.Lock()
	if !h.lease.draining || h.lease.sKnown || h.lease.winnersLoaded {
		t.Fatalf("after pre-fence tick: draining=%v sKnown=%v winnersLoaded=%v",
			h.lease.draining, h.lease.sKnown, h.lease.winnersLoaded)
	}
	snap := cloneLease(h.lease)
	h.mu.Unlock()
	// Owner terminal returns Behind -> LoadWinners -> retry returns Full with zero mutation and no commit rejection.
	d2 := on(t, r, settle(2, "a2", 20, 0))
	handleAll(rt, d2)
	ms.mu.Lock()
	lwCalls := ms.loadWinnersCalls
	ms.mu.Unlock()
	if lwCalls != 1 {
		t.Fatalf("loadWinnersCalls = %d, want 1", lwCalls)
	}
	h.mu.Lock()
	if !h.paused || !h.lease.winnersLoaded || h.applied != 2 || h.lease.applied != 1 {
		t.Fatalf("after Full on item 7: paused=%v winnersLoaded=%v h.applied=%d lease.applied=%d",
			h.paused, h.lease.winnersLoaded, h.applied, h.lease.applied)
	}
	snap.winnersLoaded = true
	assertLeaseUnchanged(t, "item 7 Full", snap, h.lease)
	h.mu.Unlock()

	// New owner records and ticks arriving while paused cause no false gap and no premature drain.
	d3 := on(t, r, settle(3, "a3", 5, 0))
	dTick2 := on(t, r, tick(2, fence.Add(3*time.Second)))
	handleAll(rt, d3, dTick2)
	ms.mu.Lock()
	rdCalls := ms.readDrainCalls
	sfgCalls := ms.stopForGapCalls
	ms.mu.Unlock()
	if rdCalls != 0 || sfgCalls != 0 {
		t.Fatalf("while paused: readDrain=%d stopForGap=%d, want 0/0", rdCalls, sfgCalls)
	}
	for range 5 {
		round(rt)
	}
	if d1.acked() != 1 || dTick.acked() != 1 || d2.acked() != 1 || d3.acked() != 1 || dTick2.acked() != 1 {
		t.Fatalf("acks = %v", acks(d1, dTick, d2, d3, dTick2))
	}
	// Offline memStore verifies committed Winners and MoneyOp records; store-side
	// donor/credit/fault accounting is verified on the emulator.
	finalLease, finalPacks, finalMoney, _ := ms.snapshot(r)
	wantMoney := []store.MoneyOp{store.Book(10, 0), store.Book(20, 0), store.Book(5, 0)}
	if finalLease.AuditOsum != 35 || !finalLease.BoundarySeq.Valid || finalLease.BoundarySeq.Int64 != 3 ||
		!reflect.DeepEqual(finalMoney, wantMoney) {
		t.Fatalf("final lease = %+v money=%+v, want %+v", finalLease, finalMoney, wantMoney)
	}
	assertPacksWinners(t, "item 7 offline final", finalPacks, 3, map[string]string{"a1": "o1", "a2": "o2", "a3": "o3"})

	// Shutdown while drainPaused + equal commit_ts straddling commits with duplicates across the split.
	msD := newMemStore()
	rD := store.LeaseRef{Workspace: "ws-eq", LeaseID: "L-eq"}
	eqTS := fence.Add(3 * time.Second)
	msD.addLease(store.Lease{
		Ref: rD, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
		FenceTime:   spanner.NullTime{Time: fence, Valid: true},
		BoundarySeq: spanner.NullInt64{Int64: 1, Valid: true},
	})
	eqR1 := store.DrainRow{AuthorizationID: "x1", RecordID: "r1", Kind: "settle", Charge: 10, Estimate: 10, Digest: sum("r1"), Money: []byte(`{}`), Cause: "c", CommitTS: eqTS}
	eqR2 := store.DrainRow{AuthorizationID: "x2", RecordID: "r2", Kind: "settle", Charge: 20, Estimate: 10, Digest: sum("r2"), Money: []byte(`{}`), Cause: "c", CommitTS: eqTS}
	eqR3Dup := store.DrainRow{AuthorizationID: "x1", RecordID: "r3-dup-x1", Kind: "settle", Charge: 50, Estimate: 10, Digest: sum("r1d"), Money: []byte(`{}`), Cause: "c", CommitTS: eqTS}
	eqR4Dup := store.DrainRow{AuthorizationID: "x2", RecordID: "r4-dup-x2", Kind: "settle", Charge: 70, Estimate: 10, Digest: sum("r2d"), Money: []byte(`{}`), Cause: "c", CommitTS: eqTS}
	msD.addDrain(rD, eqR1, eqR2, eqR3Dup, eqR4Dup)
	// Confirm fake ReadDrainSince uses strict commit_ts > cursor and (commit_ts, record_id) order.
	if rowsEq, _, err := msD.ReadDrainSince(context.Background(), rD, eqTS); err != nil || len(rowsEq) != 0 {
		t.Fatalf("ReadDrainSince(eqTS) = (%d rows, %v), want 0 rows (strict > cursor)", len(rowsEq), err)
	}
	msD.mu.Lock()
	msD.readDrainCalls = 0
	msD.mu.Unlock()
	eqW1Len := len(encoded(load(t, "draining").drainWinner(eqR1)))
	eqW2Len := len(encoded(load(t, "draining").drainWinner(eqR2)))
	drainPackCap := emptyPackBytes + eqW1Len + 1
	if emptyPackBytes+eqW1Len > drainPackCap || emptyPackBytes+eqW1Len+1+eqW2Len <= drainPackCap || emptyPackBytes+eqW2Len > drainPackCap {
		t.Fatalf("drainPackCap precondition: w1=%d w2=%d cap=%d", eqW1Len, eqW2Len, drainPackCap)
	}
	bubble.Test(t, func(t *testing.T) {
		rtD, _, _ := newOfflineRuntime(t, msD, clock, func(c *Config) { c.maxPackBytes = drainPackCap })
		srcD := newRedeliveringSource()
		handledD := make(chan string, 4)
		srcD.onHandled = func(d *lapsingDelivery) { handledD <- d.msgID }
		tb, _ := record.Encode(record.Record{Version: record.Version, Lease: rD.LeaseID, Kind: record.Tick, TickNumber: 1, TickAt: eqTS})
		td1 := srcD.send("t1", rD.LeaseID, tb, start)
		doneD := make(chan error, 1)
		go func() { doneD <- rtD.Run(context.Background(), srcD) }()
		noTime(t, "the tick", func() {
			if id := <-handledD; id != "t1" {
				t.Errorf("handled %q, want t1", id)
			}
		})
		hD := rtD.held(rD.LeaseID)
		hD.mu.Lock()
		if !hD.drainPaused || !hD.capacityPaused.Load() || hD.paused || !hD.cursor.IsZero() || hD.applied != 1 {
			t.Fatalf("drainPaused state before shutdown: drain=%v cap=%v owner=%v cursor=%v applied=%d",
				hD.drainPaused, hD.capacityPaused.Load(), hD.paused, hD.cursor, hD.applied)
		}
		hD.mu.Unlock()
		if msD.getReadDrainCalls() != 1 || len(msD.getCommits()) != 0 {
			t.Fatalf("before shutdown: reads=%d commits=%d", msD.getReadDrainCalls(), len(msD.getCommits()))
		}
		srcD.stop()
		returnsAtOnce(t, doneD)
		if td1.acked.Load() != 0 || len(msD.getCommits()) != 0 || len(msD.leases[rD].packs) != 0 {
			t.Fatalf("drainPaused shutdown side effects: ack=%d commits=%d packs=%d",
				td1.acked.Load(), len(msD.getCommits()), len(msD.leases[rD].packs))
		}
	})
	// Fresh Runtime drains equal-commit_ts rows across two packs; duplicates r3-dup-x1 and r4-dup-x2
	// sit after the split and must not double book or replace r1/r2.
	rtD2, _, _ := newOfflineRuntime(t, msD, clock, func(c *Config) { c.maxPackBytes = drainPackCap })
	dt1 := on(t, rD, tick(1, eqTS))
	handleAll(rtD2, dt1)
	hD2 := rtD2.held(rD.LeaseID)
	hD2.mu.Lock()
	if !hD2.drainPaused || !hD2.cursor.IsZero() {
		t.Fatalf("rtD2 before pack 1: drainPaused=%v cursor=%v", hD2.drainPaused, hD2.cursor)
	}
	hD2.mu.Unlock()
	round(rtD2)
	if dt1.acked() != 1 {
		t.Fatalf("dt1 acked = %d, want 1", dt1.acked())
	}
	hD2.mu.Lock()
	if hD2.drainPaused || !hD2.cursor.IsZero() {
		t.Fatalf("rtD2 after pack 1: drainPaused=%v cursor=%v", hD2.drainPaused, hD2.cursor)
	}
	hD2.mu.Unlock()
	_, packsD1, moneyD1, _ := msD.snapshot(rD)
	assertPacksWinners(t, "equal commit_ts pack 1", packsD1, 1, map[string]string{"x1": "r1"})
	if !reflect.DeepEqual(moneyD1, []store.MoneyOp{store.Book(10, 0)}) {
		t.Fatalf("after pack 1 money = %+v, want [Book(10,0)]", moneyD1)
	}

	dt2 := on(t, rD, tick(2, eqTS.Add(time.Second)))
	handleAll(rtD2, dt2)
	round(rtD2)
	if dt2.acked() != 1 {
		t.Fatalf("dt2 acked = %d, want 1", dt2.acked())
	}
	hD2.mu.Lock()
	if hD2.drainPaused || !hD2.cursor.Equal(eqTS) {
		t.Fatalf("rtD2 after pack 2: drainPaused=%v cursor=%v (want %v)", hD2.drainPaused, hD2.cursor, eqTS)
	}
	hD2.mu.Unlock()
	_, packsD2, moneyD2, _ := msD.snapshot(rD)
	assertPacksWinners(t, "equal commit_ts final", packsD2, 2, map[string]string{"x1": "r1", "x2": "r2"})
	if !reflect.DeepEqual(moneyD2, []store.MoneyOp{store.Book(10, 0), store.Book(20, 0)}) {
		t.Fatalf("equal commit_ts money = %+v, want [Book(10,0) Book(20,0)]", moneyD2)
	}

	dt3 := on(t, rD, tick(3, eqTS.Add(2*time.Second)))
	handleAll(rtD2, dt3)
	round(rtD2)
	if dt3.acked() != 1 || len(msD.leases[rD].packs) != 2 {
		t.Fatalf("post-drain tick: ack=%d packs=%d", dt3.acked(), len(msD.leases[rD].packs))
	}

	// stopAtGap quarantines only on local/allow-listed errors, not non-local.
	for _, tc := range []struct {
		name string
		err  error
		want bool
	}{
		{"local", store.LocalError{Err: errors.New("bad")}, true},
		{"non-local", status.Error(codes.Unavailable, "down"), false},
	} {
		msG := newMemStore()
		rG := store.LeaseRef{Workspace: "ws-sg", LeaseID: "L-sg-" + tc.name}
		msG.addLease(store.Lease{Ref: rG, State: "open", Allocation: 1000, Granted: 1000})
		msG.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return nil, time.Time{}, tc.err, true
		}
		rtG, _, _ := newOfflineRuntime(t, msG, clock)
		handleAll(rtG, on(t, rG, settle(1, "a1", 10, 0)))
		hG := rtG.held(rG.LeaseID)
		hG.mu.Lock()
		if ok := rtG.stopAtGap(context.Background(), hG, 1); ok {
			t.Fatalf("stopAtGap succeeded on error")
		}
		if hG.quarantined != tc.want {
			t.Fatalf("stopAtGap %s quarantined = %v, want %v", tc.name, hG.quarantined, tc.want)
		}
		hG.mu.Unlock()
	}

	// Skipped persisted tick + recover() calling replay() alone (no drain on wasNil) + clean-member ack + next tick progress.
	msT := newMemStore()
	rT := store.LeaseRef{Workspace: "ws-tk", LeaseID: "L-tk"}
	msT.addLease(store.Lease{
		Ref: rT, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1, LastTick: 5,
		FenceTime:   spanner.NullTime{Time: fence, Valid: true},
		BoundarySeq: spanner.NullInt64{Int64: 1, Valid: true},
	})
	msT.addDrain(rT, store.DrainRow{AuthorizationID: "z1", RecordID: "rz1", Kind: "refund", Estimate: 1, Money: []byte(`{}`), Cause: "c"})
	rtT, _, _ := newOfflineRuntime(t, msT, clock)
	tOldRec := tick(5, fence.Add(3*time.Second))
	tOldRec.Lease = rT.LeaseID
	dtOld := on(t, rT, tOldRec)
	hT := rtT.held(rT.LeaseID)
	hT.mu.Lock()
	hT.pending = append(hT.pending, &handled{d: dtOld, r: tOldRec, receivedAt: start})
	rtT.pendingCount.Add(1)
	rtT.pendingBytes.Add(int64(len(dtOld.data)))
	hT.oldestReceivedUnixNano.Store(start.UnixNano())
	hT.recovering = true
	hT.mu.Unlock()
	rtT.recover(context.Background(), hT)
	rtT.workers.Wait()
	msT.mu.Lock()
	if msT.readDrainCalls != 0 {
		t.Fatalf("recover on wasNil called ReadDrainSince %d times", msT.readDrainCalls)
	}
	msT.mu.Unlock()
	round(rtT) // clean member acks skipped tick
	if dtOld.acked() != 1 {
		t.Fatalf("skipped tick acked = %d, want 1", dtOld.acked())
	}
	dtNew := on(t, rT, tick(6, fence.Add(4*time.Second)))
	handleAll(rtT, dtNew)
	round(rtT)
	if dtNew.acked() != 1 {
		t.Fatal("next tick not acked")
	}
	msT.mu.Lock()
	if msT.readDrainCalls != 1 {
		t.Fatalf("readDrainCalls after next tick = %d, want 1", msT.readDrainCalls)
	}
	msT.mu.Unlock()
}

func TestRuntimeReapGuardsAndUnwrap(t *testing.T) {
	wsRef := store.LeaseRef{Workspace: "ws-secret-private", LeaseID: "lease-reap-1"}
	at := start.Add(5 * time.Minute)
	newRT := func() (*Runtime, *captureReapStore, *fakeRecords, *[]string, *sync.Mutex) {
		cs := &captureReapStore{}
		recs := &fakeRecords{}
		var logs []string
		var logMu sync.Mutex
		rt, err := New(Config{
			Store: cs, Region: "us-central1", Skew: 2 * time.Second, CommitEvery: time.Hour, MaxBatch: 1,
			Retry: time.Millisecond, Grace: time.Minute, MaxLife: 5 * time.Minute,
			Records: recs, Wait: time.Second,
			logf: func(format string, args ...any) {
				logMu.Lock()
				logs = append(logs, fmt.Sprintf(format, args...))
				logMu.Unlock()
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		return rt, cs, recs, &logs, &logMu
	}

	// Valid wrapped hold (HTML-significant and 4-byte UTF-8) and zero-cost all-zero counts.
	ep := "ep<a&b>-\U0001F600"
	wantC := sampleCounts(20, 22)
	wrap := mustEncodeUsage(t, &record.Snapshot{Usage: []byte(`{"tokens":42}`), Counts: wantC, Endpoint: ep})
	zeroWrap := mustEncodeUsage(t, &record.Snapshot{Usage: []byte(`{"tokens":0}`), Counts: &record.Counts{}, Endpoint: "ep-z"})
	for _, tc := range []struct {
		name       string
		hold       store.HoldRow
		wantUsage  string
		wantCounts *record.Counts
		wantEP     string
		wantCharge int64
		wantSeq    int64
	}{
		{
			name: "wrapped_unlisted_ok",
			hold: store.HoldRow{
				AuthorizationID: "a1", Estimate: 100, Deadline: deadline, Listed: false,
				SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true}, SnapshotHash: sum("a1"),
				SnapshotUsage: wrap, RunningCharge: spanner.NullInt64{Int64: 15, Valid: true},
				SnapshotOwnerSeq: spanner.NullInt64{Int64: 3, Valid: true}, ReapBasis: []byte("terms"),
			},
			wantUsage: `{"tokens":42}`, wantCounts: wantC, wantEP: ep, wantCharge: 15, wantSeq: 3,
		},
		{
			name: "wrapped_zero_cost_all_zero_counts",
			hold: store.HoldRow{
				AuthorizationID: "a2", Estimate: 100, Deadline: deadline, Listed: true,
				SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum("a2"),
				SnapshotUsage: zeroWrap, RunningCharge: spanner.NullInt64{Int64: 0, Valid: true},
				SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true}, ReapBasis: []byte("terms"),
			},
			wantUsage: `{"tokens":0}`, wantCounts: &record.Counts{}, wantEP: "ep-z", wantCharge: 0, wantSeq: 1,
		},
		{
			name: "zero_reap_listed_with_boot",
			hold: store.HoldRow{AuthorizationID: "a3", Estimate: 100, Deadline: deadline, Listed: true, Boot: boot},
		},
		{
			name: "zero_reap_listed_no_boot",
			hold: store.HoldRow{AuthorizationID: "a4", Estimate: 100, Deadline: deadline, Listed: true},
		},
	} {
		rt, cs, recs, logs, _ := newRT()
		if !rt.reap(context.Background(), &held{id: wsRef.LeaseID, ref: wsRef, lease: &Lease{version: 2}}, tc.hold, at) {
			t.Fatalf("%s: reap returned false", tc.name)
		}
		if len(recs.data) != 1 || len(cs.rows) != 1 || len(*logs) != 0 {
			t.Fatalf("%s: pub=%d rows=%d logs=%v", tc.name, len(recs.data), len(cs.rows), *logs)
		}
		var rr reapRecord
		if err := json.Unmarshal(recs.data[0], &rr); err != nil {
			t.Fatalf("%s: unmarshal: %v", tc.name, err)
		}
		if rr.V != 1 || string(rr.Usage) != tc.wantUsage || !reflect.DeepEqual(rr.Counts, tc.wantCounts) ||
			rr.Endpoint != tc.wantEP || rr.Charge != tc.wantCharge || rr.OwnerSeq != tc.wantSeq {
			t.Errorf("%s: rr=%+v (usage=%q)", tc.name, rr, rr.Usage)
		}
		d := sha256.Sum256(recs.data[0])
		if !bytes.Equal(cs.rows[0].Digest, d[:]) || cs.rows[0].SnapshotOwnerSeq != tc.wantSeq || cs.rows[0].Charge != tc.wantCharge {
			t.Errorf("%s: row=%+v", tc.name, cs.rows[0])
		}
		if tc.wantSeq == 0 {
			var m map[string]any
			_ = json.Unmarshal(recs.data[0], &m)
			for _, k := range []string{"gseq", "hash", "usage", "snap", "basis", "counts", "endpoint"} {
				if _, ok := m[k]; ok {
					t.Errorf("%s: zero reap leaked %q in %s", tc.name, k, recs.data[0])
				}
			}
		}
	}

	// Refused holds: returns true, no publish, no Store.Reap, logs without workspace or payload.
	secret := "SECRET_PAYLOAD_TOKEN"
	badHolds := map[string]store.HoldRow{
		"unlisted_no_snap":    {AuthorizationID: "b1", Estimate: 100, Deadline: deadline, Listed: false},
		"listed_snap_seq":     {AuthorizationID: "b2", Estimate: 100, Deadline: deadline, Listed: true, SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}},
		"listed_running_zero": {AuthorizationID: "b3", Estimate: 100, Deadline: deadline, Listed: true, RunningCharge: spanner.NullInt64{Int64: 0, Valid: true}},
		"listed_hash":         {AuthorizationID: "b4", Estimate: 100, Deadline: deadline, Listed: true, SnapshotHash: []byte(secret)},
		"listed_hash_empty":   {AuthorizationID: "b5", Estimate: 100, Deadline: deadline, Listed: true, SnapshotHash: []byte{}},
		"listed_usage":        {AuthorizationID: "b6", Estimate: 100, Deadline: deadline, Listed: true, SnapshotUsage: []byte(`{"s":"` + secret + `"}`)},
		"listed_usage_empty":  {AuthorizationID: "b7", Estimate: 100, Deadline: deadline, Listed: true, SnapshotUsage: []byte{}},
		"listed_basis":        {AuthorizationID: "b8", Estimate: 100, Deadline: deadline, Listed: true, ReapBasis: []byte(secret)},
		"listed_basis_empty":  {AuthorizationID: "b9", Estimate: 100, Deadline: deadline, Listed: true, ReapBasis: []byte{}},
		"owner_seq_zero":      {AuthorizationID: "b10", Estimate: 100, Deadline: deadline, Listed: true, SnapshotOwnerSeq: spanner.NullInt64{Int64: 0, Valid: true}, SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, RunningCharge: spanner.NullInt64{Int64: 0, Valid: true}},
		"owner_seq_neg":       {AuthorizationID: "b11", Estimate: 100, Deadline: deadline, Listed: true, SnapshotOwnerSeq: spanner.NullInt64{Int64: -1, Valid: true}, SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, RunningCharge: spanner.NullInt64{Int64: 0, Valid: true}},
		"owner_seq_no_gseq":   {AuthorizationID: "b12", Estimate: 100, Deadline: deadline, Listed: true, SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true}, RunningCharge: spanner.NullInt64{Int64: 0, Valid: true}},
		"owner_seq_no_run":    {AuthorizationID: "b13", Estimate: 100, Deadline: deadline, Listed: true, SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}},
	}
	for name, h := range badHolds {
		rt, cs, recs, logs, _ := newRT()
		if !rt.reap(context.Background(), &held{id: wsRef.LeaseID, ref: wsRef, lease: &Lease{version: 2}}, h, at) {
			t.Errorf("%s: reap returned false", name)
		}
		if len(recs.data) != 0 || len(cs.rows) != 0 {
			t.Errorf("%s: expected refusal without publish/reap, got pub=%d rows=%d", name, len(recs.data), len(cs.rows))
		}
		if len(*logs) != 1 || strings.Contains((*logs)[0], wsRef.Workspace) || strings.Contains((*logs)[0], secret) {
			t.Errorf("%s: unexpected logs: %v", name, *logs)
		}
	}

	// Corrupt/undecodable SnapshotUsage: fails closed, omits usage/counts/endpoint, no raw bytes leak.
	corrupts := map[string][]byte{
		"bare_0x01": {0x01},
		"ver_0x02":  append([]byte{0x01, 0x02}, []byte(secret)...),
		"bad_json":  []byte("\x01\x01{" + secret),
		"non_canon": append([]byte{0x01, 0x01}, []byte(`{"counts":{"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"input_tokens":0,"output_tokens":0,"price_tier_input_tokens":0,"reasoning_tokens":0},"endpoint":"\u003c","tokens":0}`)...),
		"letter_u":  []byte("u" + secret),
	}
	for name, raw := range corrupts {
		rt, cs, recs, logs, _ := newRT()
		h := store.HoldRow{
			AuthorizationID: "c1", Estimate: 100, Deadline: deadline,
			SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum("c1"),
			SnapshotUsage: raw, RunningCharge: spanner.NullInt64{Int64: 5, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 4, Valid: true}, ReapBasis: []byte("terms"),
		}
		if !rt.reap(context.Background(), &held{id: wsRef.LeaseID, ref: wsRef, lease: &Lease{version: 2}}, h, at) {
			t.Errorf("%s: reap returned false", name)
		}
		if len(recs.data) != 1 || len(cs.rows) != 1 {
			t.Fatalf("%s: pub=%d rows=%d", name, len(recs.data), len(cs.rows))
		}
		body := recs.data[0]
		var m map[string]any
		if err := json.Unmarshal(body, &m); err != nil {
			t.Fatalf("%s: unmarshal: %v", name, err)
		}
		for _, k := range []string{"usage", "counts", "endpoint"} {
			if _, ok := m[k]; ok {
				t.Errorf("%s: key %q present in %s", name, k, body)
			}
		}
		if bytes.Contains(body, raw) || bytes.Contains(body, []byte(base64.StdEncoding.EncodeToString(raw))) || bytes.Contains(body, []byte(secret)) {
			t.Errorf("%s: raw bytes leaked into reapRecord: %s", name, body)
		}
		if m["snap"] != float64(4) || cs.rows[0].SnapshotOwnerSeq != 4 {
			t.Errorf("%s: snap = %v, row.SnapshotOwnerSeq = %d, want 4", name, m["snap"], cs.rows[0].SnapshotOwnerSeq)
		}
		if len(*logs) != 1 || strings.Contains((*logs)[0], wsRef.Workspace) || strings.Contains((*logs)[0], secret) {
			t.Errorf("%s: unexpected logs: %v", name, *logs)
		}
	}
}

// A drain-log row that cannot be applied stops the drain there: the rows before
// it are booked, none after it is, and a person is told once.
func TestRuntimeDrainStopsAtAnInvalidReapRow(t *testing.T) {
	t0 := start.Add(time.Minute)
	t1 := start.Add(2 * time.Minute)
	late := deadline.Add(10 * time.Minute)
	var alerts, logged []string
	// load has rt hold the lease at r as ms stores it, its drain log read up to t0.
	load := func(rt *Runtime, ms *memStore, r store.LeaseRef) *held {
		ld, err := ms.Load(context.Background(), r)
		if err != nil {
			t.Fatal(err)
		}
		l, err := Load(r, ld, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		h := &held{id: r.LeaseID, ref: r, lease: l, cursor: t0}
		rt.leases[r.LeaseID] = h
		return h
	}
	addLease := func(ms *memStore, r store.LeaseRef, holds []store.HoldRow) {
		ms.addLease(store.Lease{
			Ref: r, State: "draining", Granted: 1000, Allocation: 1000, CommitVersion: 3, AppliedSeq: 2,
			FenceTime: spanner.NullTime{Time: fence, Valid: true}, BoundarySeq: spanner.NullInt64{Int64: 2, Valid: true},
		})
		for _, h := range holds {
			ms.leases[r].holds[h.AuthorizationID] = h
		}
	}
	newSetup := func(holds []store.HoldRow, rows []store.DrainRow) (*Runtime, *memStore, *held, *captureReapStore, *fakeRecords) {
		ms := newMemStore()
		addLease(ms, ref, holds)
		ms.onReadDrain = func(context.Context, store.LeaseRef, time.Time) ([]store.DrainRow, time.Time, error, bool) {
			return rows, t1, nil, true
		}
		cs := &captureReapStore{Store: ms}
		recs := &fakeRecords{}
		rt, err := New(Config{
			Store: cs, Region: "us-central1", Skew: 2 * time.Second, CommitEvery: time.Hour, MaxBatch: 1,
			Retry: time.Millisecond, Grace: time.Minute, MaxLife: 5 * time.Minute,
			Records: recs, Wait: time.Second, Clock: func() time.Time { return late },
			Alert: func(subject, what string) { alerts = append(alerts, subject+": "+what) },
			logf:  func(format string, args ...any) { logged = append(logged, fmt.Sprintf(format, args...)) },
		})
		if err != nil {
			t.Fatal(err)
		}
		return rt, ms, load(rt, ms, ref), cs, recs
	}

	validSettle := store.DrainRow{AuthorizationID: "s1", RecordID: "ds1", Kind: "settle", Charge: 5, Estimate: 10,
		Digest: sum("s1"), Money: []byte(`{}`), Cause: "past_cutoff"}
	listedHold := store.HoldRow{AuthorizationID: "z1", Estimate: 100, Deadline: deadline, Listed: true}
	unlistedHold := store.HoldRow{AuthorizationID: "z1", Estimate: 100, Deadline: deadline, Listed: false}
	validZero := store.DrainRow{AuthorizationID: "z1", RecordID: "reap-z1", Kind: "reap", Estimate: 100, Digest: sum("z"),
		Money: encoded(reapMoney{Estimate: 100}), Cause: "reap", SnapshotOwnerSeq: spanner.NullInt64{Int64: 0, Valid: true}}

	for _, tc := range []struct {
		name  string
		holds []store.HoldRow
		row   store.DrainRow
	}{
		{"null_seq", []store.HoldRow{listedHold}, store.DrainRow{AuthorizationID: "z1", RecordID: "reap-z1", Kind: "reap", Estimate: 100, Digest: sum("z"), Money: encoded(reapMoney{Estimate: 100}), Cause: "reap"}},
		{"neg_seq", []store.HoldRow{listedHold}, store.DrainRow{AuthorizationID: "z1", RecordID: "reap-z1", Kind: "reap", Estimate: 100, Digest: sum("z"), Money: encoded(reapMoney{Estimate: 100}), Cause: "reap", SnapshotOwnerSeq: spanner.NullInt64{Int64: -1, Valid: true}}},
		{"door_raise", []store.HoldRow{listedHold}, store.DrainRow{AuthorizationID: "z1", RecordID: "reap-z1", Kind: "reap", Estimate: 100, DoorRaise: 1, Digest: sum("z"), Money: encoded(reapMoney{Estimate: 100}), Cause: "reap", SnapshotOwnerSeq: spanner.NullInt64{Int64: 0, Valid: true}}},
		{"missing_hold", nil, validZero},
		{"unlisted_hold", []store.HoldRow{unlistedHold}, validZero},
	} {
		later := validSettle
		later.AuthorizationID, later.RecordID = "z1", "ds2"
		alerts, logged = nil, nil
		rows := []store.DrainRow{validSettle, tc.row, later}
		rt, ms, h, cs, recs := newSetup(tc.holds, rows)
		for range 2 {
			rt.drain(context.Background(), h, late)
		}
		if h.lease == nil || !h.cursor.Equal(t0) || h.drainPaused || h.paused || h.cellBlocked || len(cs.rows) != 0 || len(recs.data) != 0 {
			t.Fatalf("%s: lease=%v cursor=%v paused=(%v,%v,%v) reaps=%d pubs=%d",
				tc.name, h.lease != nil, h.cursor, h.paused, h.drainPaused, h.cellBlocked, len(cs.rows), len(recs.data))
		}
		if won := h.lease.Request().Winners; len(won) != 1 || won[0].RecordID != "ds1" {
			t.Errorf("%s: winners = %+v, want the settle before the bad row", tc.name, won)
		}
		if want := []string{ref.LeaseID + ": " + AlertUnappliableRecord}; !slices.Equal(alerts, want) {
			t.Errorf("%s: alerts = %q, want %q", tc.name, alerts, want)
		}
		if len(logged) != 1 || !strings.HasPrefix(logged[0],
			"auditor: the drain of lease "+ref.LeaseID+" stops at a row it cannot apply: auditor: ") {
			t.Errorf("%s: logged %q", tc.name, logged)
		}

		// The settle is committed, the row and its hold are put right, and the
		// lease is loaded again: the settle is not booked twice, and of z1's two
		// terminals the first wins.
		round(rt)
		rows[1], ms.leases[ref].holds["z1"] = validZero, listedHold
		rt.drain(context.Background(), load(rt, ms, ref), late)
		round(rt)
		_, packs, _, _ := ms.snapshot(ref)
		var won []string
		for _, p := range packs {
			for _, w := range p.Winners {
				won = append(won, w.RecordID)
			}
		}
		if want := []string{"ds1", "reap-z1"}; !slices.Equal(won, want) {
			t.Errorf("%s: put right, the lease's winners are %q, want %q", tc.name, won, want)
		}
	}

	// Two leases that stop together are each told.
	alerts, logged = nil, nil
	rt, ms, h, _, _ := newSetup(nil, []store.DrainRow{validZero})
	other := store.LeaseRef{Workspace: ref.Workspace, LeaseID: "lease-2"}
	addLease(ms, other, nil)
	rt.drain(context.Background(), h, late)
	rt.drain(context.Background(), load(rt, ms, other), late)
	if len(alerts) != 2 || len(logged) != 2 || !strings.Contains(logged[1], other.LeaseID) {
		t.Errorf("two leases stopped: alerts %q, logged %q", alerts, logged)
	}

	// Control 1: valid zero reap keeps lease, advances cursor, records winner.
	rt, _, h, _, _ = newSetup([]store.HoldRow{listedHold}, []store.DrainRow{validZero})
	rt.drain(context.Background(), h, late)
	if h.lease == nil || !h.cursor.Equal(t1) || len(h.lease.Request().Winners) != 1 {
		t.Fatalf("control valid zero reap: lease=%v cursor=%v winners=%d", h.lease != nil, h.cursor, len(h.lease.Request().Winners))
	}

	// Control 2: ErrPackFull pauses drain without dropping lease.
	rt2, _, h2, _, _ := newSetup([]store.HoldRow{listedHold}, []store.DrainRow{validSettle, validZero})
	_ = h2.lease.setMaxCommitBytes(1)
	rt2.drain(context.Background(), h2, late)
	if h2.lease == nil || !h2.drainPaused || !h2.cursor.Equal(t0) {
		t.Fatalf("control ErrPackFull: lease=%v drainPaused=%v cursor=%v", h2.lease != nil, h2.drainPaused, h2.cursor)
	}
}

func TestAuditorSnapshotAndLegacyTransitionEmulator(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	newAuth := func(leaseID string) string {
		a, err := store.NewAuthorizationID(leaseID)
		if err != nil {
			t.Fatal(err)
		}
		return a
	}

	aOwnerWrap := newAuth(f.ref.LeaseID)
	aOwnerZeroCost := newAuth(f.ref.LeaseID)
	aDrainWrap := newAuth(f.ref.LeaseID)
	aDrainZeroCost := newAuth(f.ref.LeaseID)
	aDrainZero := newAuth(f.ref.LeaseID)
	aDrainCorrupt := newAuth(f.ref.LeaseID)
	aListedCorrupt := newAuth(f.ref.LeaseID)
	neighborRef := f.grant()
	aNeighbor := newAuth(neighborRef.LeaseID)

	ep := "ep<a&b>-\U0001F600"
	cWrap := sampleCounts(20, 22)
	cZero := &record.Counts{}

	var clock time.Time
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })

	hbOW := hb(1, aOwnerWrap, 1, 15)
	hbOW.Snapshot.Usage, hbOW.Snapshot.Counts, hbOW.Snapshot.Endpoint = []byte(`{"tokens":42}`), cWrap, ep
	hbOZC := hb(2, aOwnerZeroCost, 1, 0)
	hbOZC.Snapshot.Usage, hbOZC.Snapshot.Counts, hbOZC.Snapshot.Endpoint = []byte(`{"tokens":0}`), cZero, "ep-oz"
	hbDW := hb(3, aDrainWrap, 1, 12)
	hbDW.Boot = boot
	hbDW.Snapshot.Usage, hbDW.Snapshot.Counts, hbDW.Snapshot.Endpoint = []byte(`{"tokens":42}`), cWrap, ep
	hbDZC := hb(4, aDrainZeroCost, 1, 0)
	hbDZC.Boot = boot
	hbDZC.Snapshot.Usage, hbDZC.Snapshot.Counts, hbDZC.Snapshot.Endpoint = []byte(`{"tokens":0}`), cZero, "ep-dz"
	hbDC := hb(5, aDrainCorrupt, 1, 5)
	hbDC.Boot = boot
	hbDC.Snapshot.Usage = []byte(`{"tokens":5}`)

	reapOW := owner(6, record.Reap)
	reapOW.Auth, reapOW.Estimate, reapOW.Charge, reapOW.SnapshotSeq, reapOW.Digest = aOwnerWrap, 100, 15, 1, sum("ow")
	reapOZC := owner(7, record.Reap)
	reapOZC.Auth, reapOZC.Estimate, reapOZC.Charge, reapOZC.SnapshotSeq, reapOZC.Digest = aOwnerZeroCost, 100, 0, 2, sum("ozc")

	listZero := []record.HeldHold{{Auth: aDrainZero, Estimate: 100, Deadline: deadline, Boot: boot}}
	ch := chunkRec(8, listZero...)
	mn := manifestRec(9, digestOf(t, listZero...), 8)
	hbLC := hb(10, aListedCorrupt, 2, 10)

	// Apply records to both f.ref and neighborRef and commit together (non-poisoning).
	handleAll(rt,
		on(t, f.ref, hbOW), on(t, f.ref, hbOZC), on(t, f.ref, hbDW), on(t, f.ref, hbDZC), on(t, f.ref, hbDC),
		on(t, f.ref, reapOW), on(t, f.ref, reapOZC), on(t, f.ref, ch), on(t, f.ref, mn), on(t, f.ref, hbLC),
		on(t, neighborRef, hb(1, aNeighbor, 1, 3)),
	)
	round(rt)
	if nld, err := f.s.Load(ctx, neighborRef); err != nil || len(nld.Holds) != 1 || nld.Holds[0].AuthorizationID != aNeighbor {
		t.Fatalf("neighbor hold did not commit alongside wrapped holds: %+v err=%v", nld.Holds, err)
	}
	corruptRaw := []byte{0x01, 0x02, 'b', 'a', 'd'}
	if _, err := f.db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL: `UPDATE tr_lease_hold SET snapshot_usage = @u
			       WHERE workspace_id = @w AND lease_id = @l AND authorization_id IN UNNEST(@a)`,
			Params: map[string]any{"u": corruptRaw, "w": f.ref.Workspace, "l": f.ref.LeaseID, "a": []string{aDrainCorrupt, aListedCorrupt}},
		})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	hh := rt.held(f.ref.LeaseID)
	hh.mu.Lock()
	rt.dropLease(hh)
	hh.mu.Unlock()

	// A chunk older than a stored snapshot that does not decode lists the hold
	// without those bytes, and the neighbor's records commit too.
	older := hb(9, aListedCorrupt, 1, 3)
	listed := record.HeldHold{Auth: aListedCorrupt, Estimate: 100, Deadline: deadline, Boot: boot,
		SnapshotSeq: 9, Basis: []byte("terms"), Snapshot: older.Snapshot}
	handleAll(rt, on(t, f.ref, chunkRec(11, listed)), on(t, f.ref, manifestRec(12, digestOf(t, listed), 11)),
		on(t, neighborRef, hb(2, aNeighbor, 2, 4)))
	round(rt)
	if nld, err := f.s.Load(ctx, neighborRef); err != nil || nld.Lease.AppliedSeq != 2 {
		t.Fatalf("neighbor did not commit: %+v err=%v", nld.Lease, err)
	}
	lld, err := f.s.Load(ctx, f.ref)
	if err != nil || lld.Lease.AppliedSeq != 12 {
		t.Fatalf("manifest over an undecodable snapshot did not commit: %+v err=%v", lld.Lease, err)
	}
	for _, h := range lld.Holds {
		if h.AuthorizationID == aListedCorrupt && (!h.Listed || h.SnapshotUsage != nil || h.SnapshotOwnerSeq.Int64 != 10 ||
			h.RunningCharge.Int64 != 10 || !bytes.Equal(h.SnapshotHash, hbLC.Snapshot.Hash)) {
			t.Fatalf("listed hold = %+v", h)
		}
	}

	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	tickN := int64(0)
	tickAt := func(at time.Time) {
		tickN++
		handleAll(rt, on(t, f.ref, tick(tickN, at)))
	}
	tickAt(row.FenceTime.Time.Add(2 * time.Second))
	round(rt)

	late := max(row.Expiry.UnixNano(), deadline.UnixNano())
	lateT := time.Unix(0, late).UTC().Add(time.Hour)
	clock = lateT
	tickAt(lateT) // reaps aDrainWrap, aDrainZeroCost, aDrainZero, aDrainCorrupt, aListedCorrupt
	round(rt)
	tickAt(lateT.Add(time.Second)) // applies drain rows
	round(rt)

	// Stage all published full records and persist them via Pending.work.
	stager, err := NewStager(f.s, func(string, string) {})
	if err != nil {
		t.Fatal(err)
	}
	f.records.mu.Lock()
	if len(f.records.got) != 5 {
		t.Fatalf("expected 5 published reap records, got %v", f.records.got)
	}
	for i, key := range f.records.got {
		auth, _, _ := strings.Cut(key, "/")
		data := f.records.data[i]
		if auth == aDrainCorrupt || auth == aListedCorrupt {
			if bytes.Contains(data, corruptRaw) || bytes.Contains(data, []byte(base64.StdEncoding.EncodeToString(corruptRaw))) {
				t.Fatalf("corrupt bytes leaked into published reapRecord: %s", data)
			}
			var m map[string]any
			if err := json.Unmarshal(data, &m); err != nil {
				t.Fatal(err)
			}
			for _, k := range []string{"usage", "counts", "endpoint"} {
				if _, ok := m[k]; ok {
					t.Fatalf("corrupt reapRecord kept key %q: %s", k, data)
				}
			}
		}
		if auth == aDrainWrap {
			var rr reapRecord
			if err := json.Unmarshal(data, &rr); err != nil || string(rr.Usage) != `{"tokens":42}` {
				t.Fatalf("wrapped reapRecord usage = %q err=%v", rr.Usage, err)
			}
		}
		msg := &fakeStaged{auth: auth, kind: settlelog.FullRecord, data: data}
		stager.Handle(ctx, msg)
		if msg.acked != 1 {
			t.Fatalf("staged %s acked=%d, want 1", auth, msg.acked)
		}
	}
	f.records.mu.Unlock()

	p, err := NewPending(PendingConfig{Store: f.s, Records: &fakeTopic{}, Every: time.Hour, Limit: 10, Wait: time.Second,
		Alert: func(auth, what string) { t.Errorf("unexpected pending alert %s: %s", auth, what) }})
	if err != nil {
		t.Fatal(err)
	}
	packs, _, err := f.s.LoadWinners(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	var vers []int64
	for _, pk := range packs {
		if !pk.WorkDoneAt.Valid {
			vers = append(vers, pk.CommitVersion)
		}
	}
	// Owner reap winners (aOwnerWrap, aOwnerZeroCost) have synthetic digests not staged; check drain pack directly.
	var drainVer int64
	for _, pk := range packs {
		for _, w := range pk.Winners {
			if w.AuthorizationID == aListedCorrupt && w.Charge != 10 {
				t.Errorf("reap over an undecodable snapshot charged %d, want 10", w.Charge)
			}
			if w.AuthorizationID == aDrainWrap {
				drainVer = pk.CommitVersion
			}
		}
	}
	if drainVer == 0 {
		t.Fatalf("drain pack not found in %+v (vers=%v)", packs, vers)
	}
	p.work(ctx, leaseWork{ref: f.ref, versions: []int64{drainVer}})

	checkDisp := func(phase, auth string, wantSeq int64, wantSnap *record.ReapSnapshot) {
		t.Helper()
		d, err := f.s.Disposition(ctx, auth)
		if err != nil {
			t.Fatalf("%s %s: Disposition err=%v", phase, auth, err)
		}
		if d.Outcome != "reaped_snapshot" || !d.SnapshotSeq.Valid || d.SnapshotSeq.Int64 != wantSeq || !reflect.DeepEqual(d.Snapshot, wantSnap) {
			t.Errorf("%s %s: got %+v, want seq=%d snap=%+v", phase, auth, d, wantSeq, wantSnap)
		}
	}
	checkDisp("winner", aOwnerWrap, 1, &record.ReapSnapshot{Counts: *cWrap, Endpoint: ep, Charge: 15})
	checkDisp("winner", aOwnerZeroCost, 2, &record.ReapSnapshot{Counts: *cZero, Endpoint: "ep-oz", Charge: 0})
	checkDisp("winner", aDrainWrap, 3, &record.ReapSnapshot{Counts: *cWrap, Endpoint: ep, Charge: 12})
	checkDisp("winner", aDrainZeroCost, 4, &record.ReapSnapshot{Counts: *cZero, Endpoint: "ep-dz", Charge: 0})
	checkDisp("winner", aDrainZero, 0, nil)
	checkDisp("winner", aDrainCorrupt, 5, nil)
	checkDisp("winner", aListedCorrupt, 10, nil)

	// Delete tr_lease and verify identical Disposition from tr_lease_record fallback.
	if _, err := f.db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL:    `DELETE FROM tr_lease WHERE workspace_id = @w AND lease_id = @l`,
			Params: map[string]any{"w": f.ref.Workspace, "l": f.ref.LeaseID},
		})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	checkDisp("record", aDrainWrap, 3, &record.ReapSnapshot{Counts: *cWrap, Endpoint: ep, Charge: 12})
	checkDisp("record", aDrainZeroCost, 4, &record.ReapSnapshot{Counts: *cZero, Endpoint: "ep-dz", Charge: 0})
	checkDisp("record", aDrainZero, 0, nil)
	checkDisp("record", aDrainCorrupt, 5, nil)

	// Legacy-to-wrapped transition of 50 listed holds and unchanged manifest preserving holds_listed_seq.
	tRef := f.grant()
	const n = 50
	ld, err := f.s.Load(ctx, tRef)
	if err != nil {
		t.Fatal(err)
	}
	lt, err := Load(tRef, ld, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	_ = lt.LoadWinners(ld.Lease, nil)
	heldLegacy := make([]record.HeldHold, n)
	for i := range n {
		auth := fmt.Sprintf("a-%03d", i)
		r := hb(int64(1+i), auth, 1, 1)
		r.Lease = tRef.LeaseID
		r.Boot = boot
		apply(t, lt, Applied, r)
		heldLegacy[i] = record.HeldHold{Auth: auth, Estimate: 100, Deadline: deadline, Boot: boot,
			SnapshotSeq: int64(1 + i), Basis: []byte("terms"), Snapshot: r.Snapshot}
	}
	chL := chunkRec(int64(1+n), heldLegacy...)
	chL.Lease = tRef.LeaseID
	mnL := manifestRec(int64(2+n), digestOf(t, heldLegacy...), int64(1+n))
	mnL.Lease = tRef.LeaseID
	apply(t, lt, Applied, chL, mnL)
	res, _, err := f.s.Commit(ctx, []store.CommitRequest{lt.Request()})
	if err != nil || len(res) != 1 || res[0].Refused != "" {
		t.Fatalf("commit legacy 50: res=%+v err=%v", res, err)
	}
	if err := lt.Committed(res[0]); err != nil {
		t.Fatal(err)
	}

	heldWrapped := make([]record.HeldHold, n)
	for i := range n {
		auth := fmt.Sprintf("a-%03d", i)
		r := hb(int64(3+n+i), auth, 2, 2)
		r.Lease = tRef.LeaseID
		r.Snapshot.Usage = []byte(`{"tokens":42}`)
		r.Snapshot.Counts, r.Snapshot.Endpoint = cWrap, ep
		apply(t, lt, Applied, r)
		heldWrapped[i] = record.HeldHold{Auth: auth, Estimate: 100, Deadline: deadline, Boot: boot,
			SnapshotSeq: int64(3 + n + i), Basis: []byte("terms"), Snapshot: r.Snapshot}
	}
	wReq := lt.Request()
	if len(wReq.PutHolds) != n {
		t.Fatalf("emulator transition PutHolds = %d, want %d", len(wReq.PutHolds), n)
	}
	res, _, err = f.s.Commit(ctx, []store.CommitRequest{wReq})
	if err != nil || len(res) != 1 || res[0].Refused != "" {
		t.Fatalf("commit wrapped 50: res=%+v err=%v", res, err)
	}
	if err := lt.Committed(res[0]); err != nil {
		t.Fatal(err)
	}

	chW := chunkRec(int64(3+2*n), heldWrapped...)
	chW.Lease = tRef.LeaseID
	mnW := manifestRec(int64(4+2*n), digestOf(t, heldWrapped...), int64(3+2*n))
	mnW.Lease = tRef.LeaseID
	apply(t, lt, Applied, chW, mnW)
	uReq := lt.Request()
	if len(uReq.PutHolds) != 0 || uReq.HoldsListedSeq != nil {
		t.Fatalf("emulator unchanged manifest: PutHolds=%d HoldsListedSeq=%v", len(uReq.PutHolds), uReq.HoldsListedSeq)
	}
	res, _, err = f.s.Commit(ctx, []store.CommitRequest{uReq})
	if err != nil || len(res) != 1 || res[0].Refused != "" {
		t.Fatalf("commit unchanged manifest: res=%+v err=%v", res, err)
	}
	afterLease, _, err := f.s.ReadLease(ctx, tRef)
	if err != nil || !afterLease.HoldsListedSeq.Valid || afterLease.HoldsListedSeq.Int64 != int64(2+n) {
		t.Fatalf("holds_listed_seq not preserved: %+v err=%v", afterLease.HoldsListedSeq, err)
	}
}

// TestStaleGapStopRefusalRereadsLease checks that a clean member whose
// StopForGap is refused by a newer commit version reloads instead of stopping
// the lease or alerting a gap.
func TestStaleGapStopRefusalRereadsLease(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ms := newMemStore()
		r := store.LeaseRef{Workspace: "ws-stale-gap", LeaseID: "L-stale-gap"}
		ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
		rt, alerts, alertsMu := newOfflineRuntime(t, ms, &fakeClock{t: start})

		r1 := settle(1, "a1", 10, 0)
		r1.Lease = r.LeaseID
		handleAll(rt, on(t, r, r1))
		round(rt)

		// Another member advances the stored version and applied sequence past record 2.
		ms.mu.Lock()
		ms.leases[r].lease.CommitVersion = 2
		ms.leases[r].lease.AppliedSeq = 2
		ms.mu.Unlock()

		r3 := settle(3, "a3", 5, 0)
		r3.Lease = r.LeaseID
		d3 := on(t, r, r3)
		handleAll(rt, d3)

		if ms.getStopForGapCalls() != 1 {
			t.Fatalf("stopForGapCalls = %d, want 1", ms.getStopForGapCalls())
		}
		alertsMu.Lock()
		gotAlerts := slices.Clone(*alerts)
		alertsMu.Unlock()
		if len(gotAlerts) != 0 {
			t.Fatalf("unexpected alerts on refused gap stop: %+v", gotAlerts)
		}
		if d3.acked() != 0 {
			t.Fatalf("record 3 acknowledged before its commit: %d", d3.acked())
		}
		round(rt)
		finalLease, _, _, _ := ms.snapshot(r)
		if finalLease.AppliedSeq != 3 || finalLease.CommitVersion != 3 || finalLease.GapSeq.Valid || d3.acked() != 1 {
			t.Fatalf("lease after reload and commit: %+v, ack=%d", finalLease, d3.acked())
		}
	})
}

// TestDrainWaitsForStoredBoundary checks that drain does not apply drain-log
// rows, reap open holds, or call CloseLease before S is stored.
func TestDrainWaitsForStoredBoundary(t *testing.T) {
	t.Run("apply_row", func(t *testing.T) {
		ms := newMemStore()
		r := store.LeaseRef{Workspace: "ws-nos", LeaseID: "L-nos-row"}
		ms.addLease(store.Lease{
			Ref: r, State: "draining", Allocation: 1000, Granted: 1000,
			FenceTime: spanner.NullTime{Time: fence, Valid: true},
		})
		ms.addDrain(r, store.DrainRow{
			AuthorizationID: "a1", RecordID: "d1", Kind: "settle", Charge: 5, Estimate: 10,
			Digest: sum("d1"), Money: []byte(`{}`), Cause: "past_cutoff",
		})
		rt, alerts, alertsMu := newOfflineRuntime(t, ms, &fakeClock{t: fence})
		rec := tick(1, fence.Add(time.Second))
		rec.Lease = r.LeaseID
		handleAll(rt, on(t, r, rec))
		alertsMu.Lock()
		gotAlerts := slices.Clone(*alerts)
		alertsMu.Unlock()
		if ms.getReadDrainCalls() != 0 || len(gotAlerts) != 0 {
			t.Fatalf("drain read before S stored: readDrainCalls=%d alerts=%+v", ms.getReadDrainCalls(), gotAlerts)
		}
	})

	t.Run("reap", func(t *testing.T) {
		ms := newMemStore()
		r := store.LeaseRef{Workspace: "ws-nos", LeaseID: "L-nos-reap"}
		ms.addLease(store.Lease{
			Ref: r, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
			FenceTime: spanner.NullTime{Time: fence, Valid: true},
		})
		ms.mu.Lock()
		ms.leases[r].holds["a1"] = store.HoldRow{
			AuthorizationID: "a1", Estimate: 100, Deadline: deadline,
			SnapshotSeq:      spanner.NullInt64{Int64: 1, Valid: true},
			SnapshotHash:     sum("a1@1"),
			SnapshotUsage:    []byte(`{"tokens":1}`),
			RunningCharge:    spanner.NullInt64{Int64: 10, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true},
			ReapBasis:        []byte("terms"),
		}
		ms.mu.Unlock()
		recs := &fakeRecords{}
		rt, _, _ := newOfflineRuntime(t, ms, &fakeClock{t: fence.Add(time.Hour)}, func(c *Config) {
			c.Records = recs
		})
		rec := tick(1, fence.Add(time.Hour))
		rec.Lease = r.LeaseID
		handleAll(rt, on(t, r, rec))
		ms.mu.Lock()
		reapCalls := ms.reapCalls
		ms.mu.Unlock()
		if reapCalls != 0 || len(recs.published()) != 0 {
			t.Fatalf("reap before S stored: reapCalls=%d published=%v", reapCalls, recs.published())
		}
	})

	t.Run("close", func(t *testing.T) {
		ms := newMemStore()
		r := store.LeaseRef{Workspace: "ws-nos", LeaseID: "L-nos-close"}
		ms.addLease(store.Lease{
			Ref: r, State: "draining", Allocation: 1000, Granted: 1000,
			FenceTime:      spanner.NullTime{Time: fence, Valid: true},
			HoldsListedSeq: spanner.NullInt64{Int64: 1, Valid: true},
		})
		clock := &fakeClock{t: fence.Add(-10 * time.Second)}
		rt, _, _ := newOfflineRuntime(t, ms, clock)
		t1 := tick(1, fence.Add(-5*time.Second))
		t1.Lease = r.LeaseID
		handleAll(rt, on(t, r, t1))
		clock.advance(3 * time.Second)
		t2 := tick(2, fence.Add(-time.Second))
		t2.Lease = r.LeaseID
		handleAll(rt, on(t, r, t2))
		ms.mu.Lock()
		closeCalls := ms.closeCalls
		ms.mu.Unlock()
		if closeCalls != 0 {
			t.Fatalf("CloseLease called %d times before S stored", closeCalls)
		}
	})
}

// TestCloseAtWaitsForOpenHoldsAndCommit checks that closeAt does not call
// CloseLease while an open hold remains or while the member has uncommitted work.
func TestCloseAtWaitsForOpenHoldsAndCommit(t *testing.T) {
	t.Run("open_hold", func(t *testing.T) {
		ms := newMemStore()
		r := store.LeaseRef{Workspace: "ws-close", LeaseID: "L-close-hold"}
		ms.addLease(store.Lease{
			Ref: r, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
			FenceTime:      spanner.NullTime{Time: fence, Valid: true},
			BoundarySeq:    spanner.NullInt64{Int64: 1, Valid: true},
			HoldsListedSeq: spanner.NullInt64{Int64: 1, Valid: true},
		})
		ms.mu.Lock()
		ms.leases[r].holds["a1"] = store.HoldRow{
			AuthorizationID: "a1", Estimate: 100, Deadline: fence.Add(time.Hour), Listed: true,
		}
		ms.mu.Unlock()
		clock := &fakeClock{t: fence.Add(3 * time.Second)}
		rt, _, _ := newOfflineRuntime(t, ms, clock)
		t1 := tick(1, fence.Add(3*time.Second))
		t1.Lease = r.LeaseID
		handleAll(rt, on(t, r, t1))
		clock.advance(3 * time.Second)
		t2 := tick(2, fence.Add(6*time.Second))
		t2.Lease = r.LeaseID
		handleAll(rt, on(t, r, t2))
		ms.mu.Lock()
		closeCalls := ms.closeCalls
		ms.mu.Unlock()
		if closeCalls != 0 {
			t.Fatalf("CloseLease called %d times while a hold is open", closeCalls)
		}
	})

	t.Run("dirty", func(t *testing.T) {
		ms := newMemStore()
		r := store.LeaseRef{Workspace: "ws-close", LeaseID: "L-close-dirty"}
		ms.addLease(store.Lease{
			Ref: r, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
			FenceTime:      spanner.NullTime{Time: fence, Valid: true},
			BoundarySeq:    spanner.NullInt64{Int64: 1, Valid: true},
			HoldsListedSeq: spanner.NullInt64{Int64: 1, Valid: true},
		})
		ms.addDrain(r, store.DrainRow{
			AuthorizationID: "a1", RecordID: "d1", Kind: "settle", Charge: 5, Estimate: 10,
			Digest: sum("d1"), Money: []byte(`{}`), Cause: "past_cutoff",
		})
		clock := &fakeClock{t: fence.Add(3 * time.Second)}
		rt, _, _ := newOfflineRuntime(t, ms, clock)
		t1 := tick(1, fence.Add(3*time.Second))
		t1.Lease = r.LeaseID
		handleAll(rt, on(t, r, t1))
		clock.advance(3 * time.Second)
		t2 := tick(2, fence.Add(6*time.Second))
		t2.Lease = r.LeaseID
		handleAll(rt, on(t, r, t2))
		ms.mu.Lock()
		closeCalls := ms.closeCalls
		ms.mu.Unlock()
		if closeCalls != 0 {
			t.Fatalf("CloseLease called %d times while member is dirty", closeCalls)
		}
	})
}

// TestAGapStopsBeforeAFenceTick checks that replay stops at a gap instead of
// continuing to a fence tick queued behind it and storing S over the hole.
func TestAGapStopsBeforeAFenceTick(t *testing.T) {
	clock := &fakeClock{t: start}
	ms := newMemStore()
	r := store.LeaseRef{Workspace: "ws-gap", LeaseID: "L-gap"}
	ms.addLease(store.Lease{
		Ref: r, State: "draining", Allocation: 1000, Granted: 1000,
		FenceTime: spanner.NullTime{Time: fence, Valid: true},
	})
	wLen := len(encoded(load(t, "draining").terminalWinner(settle(1, "a1", 10, 0))))
	packCap := emptyPackBytes + wLen + 1
	rt, _, _ := newOfflineRuntime(t, ms, clock, func(c *Config) { c.maxPackBytes = packCap })

	// Fill the pack with record 1 so record 2 pauses the lease, then queue a
	// gap (record 4) and a fence tick behind it in pending.
	d1 := on(t, r, settle(1, "a1", 10, 0))
	d2 := on(t, r, settle(2, "a2", 20, 0))
	d4 := on(t, r, settle(4, "a4", 5, 0))
	dt := on(t, r, tick(1, fence.Add(3*time.Second)))
	handleAll(rt, d1, d2, d4, dt)

	round(rt)
	finalLease, _, _, _ := ms.snapshot(r)
	if finalLease.AppliedSeq != 2 || !finalLease.GapSeq.Valid || finalLease.GapSeq.Int64 != 4 ||
		finalLease.BoundarySeq.Valid {
		t.Fatalf("after replay of gap before fence tick: lease=%+v", finalLease)
	}
}

// TestBehindManifestSeesClosedLease checks that a member that loaded an open
// lease stops and loads no winners when a manifest's Behind read finds the
// lease already closed.
func TestBehindManifestSeesClosedLease(t *testing.T) {
	clock := &fakeClock{t: start}
	ms := newMemStore()
	r := store.LeaseRef{Workspace: "ws-closed", LeaseID: "L-closed"}
	ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
	rt, _, _ := newOfflineRuntime(t, ms, clock)

	handleAll(rt, on(t, r, settle(1, "a1", 10, 0)))
	round(rt)
	ms.mu.Lock()
	ms.leases[r].lease.State = "closed"
	ms.mu.Unlock()

	held := []record.HeldHold{{Auth: "b", Estimate: 50, Deadline: deadline, Boot: boot}}
	dm := on(t, r, manifestRec(2, digestOf(t, held...)))
	handleAll(rt, dm)
	ms.mu.Lock()
	lw := ms.loadWinnersCalls
	ms.mu.Unlock()
	if !doneHeld(rt, r.LeaseID) || dm.acked() != 1 || lw != 0 {
		t.Fatalf("manifest on closed lease: done=%v ack=%d loadWinners=%d", doneHeld(rt, r.LeaseID), dm.acked(), lw)
	}
}

// TestReplayLoadsBeforeApplying checks that replay loads persisted lease state
// before applying an owner record or a fence tick on takeover.
func TestReplayLoadsBeforeApplying(t *testing.T) {
	t.Run("owner_record", func(t *testing.T) {
		ms := newMemStore()
		r := store.LeaseRef{Workspace: "ws-load", LeaseID: "L-load-rec"}
		ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000, AppliedSeq: 1, CommitVersion: 1})
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		ms.onStopForGap = func(context.Context, store.LeaseRef, int64, int64) (bool, time.Time, error, bool) {
			cancel()
			return false, time.Time{}, nil, false
		}
		rt, _, _ := newOfflineRuntime(t, ms, &fakeClock{t: start})
		r2 := settle(2, "a2", 10, 0)
		r2.Lease = r.LeaseID
		d2 := on(t, r, r2)
		rt.handle(ctx, d2)
		if calls := ms.getStopForGapCalls(); calls != 0 {
			t.Fatalf("false gap reported on takeover without loading lease: stopForGapCalls=%d", calls)
		}
		round(rt)
		finalLease, _, _, _ := ms.snapshot(r)
		if finalLease.AppliedSeq != 2 || finalLease.CommitVersion != 2 || d2.acked() != 1 {
			t.Fatalf("after takeover owner record: lease=%+v ack=%d", finalLease, d2.acked())
		}
	})

	t.Run("fence_tick", func(t *testing.T) {
		ms := newMemStore()
		r := store.LeaseRef{Workspace: "ws-load", LeaseID: "L-load-tick"}
		ms.addLease(store.Lease{
			Ref:                 r,
			State:               "draining",
			Allocation:          1000,
			Granted:             1000,
			Expiry:              fence,
			AppliedSeq:          1,
			CommitVersion:       1,
			FenceTime:           spanner.NullTime{Time: fence, Valid: true},
			BoundarySeq:         spanner.NullInt64{Int64: 1, Valid: true},
			BoundaryPublishTime: spanner.NullTime{Time: fence, Valid: true},
		})
		rt, _, _ := newOfflineRuntime(t, ms, &fakeClock{t: fence.Add(3 * time.Second)})
		rec := tick(2, fence.Add(3*time.Second))
		rec.Lease = r.LeaseID
		handleAll(rt, on(t, r, rec))
		h := rt.held(r.LeaseID)
		h.mu.Lock()
		defer h.mu.Unlock()
		if h.lease == nil || h.lease.s != 1 || !h.lease.sStored || h.lease.boundary != nil {
			t.Fatalf("fence tick on takeover ignored existing boundary S=1: s=%d sStored=%v boundary=%+v",
				h.lease.s, h.lease.sStored, h.lease.boundary)
		}
	})
}

// TestAuditorTallyLineUnchangedAndDrainSettleSeqLine checks that Tally.Line()
// is byte-for-byte unchanged when drain settle counts are set, and that
// DrainSettleSeqLine formats the exact separate line with no "auditor" token.
func TestAuditorTallyLineUnchangedAndDrainSettleSeqLine(t *testing.T) {
	base := Tally{
		WindowEnd:              time.Date(2026, 12, 16, 1, 2, 0, 0, time.UTC),
		PeriodSeconds:          60,
		Rounds:                 12,
		Attempts:               4,
		Successes:              3,
		Failures:               1,
		FailureClasses:         map[string]int64{"DeadlineExceeded": 1},
		StatsCallbacks:         3,
		AcceptedEntries:        3,
		CommittedLeases:        3,
		PendingCount:           2,
		PendingBytes:           512,
		OldestDeliveryAgeMs:    40,
		MaxBatch:               2,
		MaxBatchMs:             15,
		MaxRoundMs:             25,
		EstBytesSum:            10000,
		EstBytesMax:            6000,
		EstMutSum:              200,
		EstMutMax:              120,
		ActualMutSum:           180,
		ActualMutMax:           110,
		ShapeChargedAccounting: 1,
	}
	before := base.Line()
	withDrain := base
	withDrain.DrainSettleSeq0 = 4
	withDrain.DrainSettleSeq1 = 1
	withDrain.DrainSettleSeq2To9 = 3
	withDrain.DrainSettleSeq10Plus = 2
	after := withDrain.Line()
	if after != before {
		t.Fatalf("Tally.Line() changed:\nbefore: %s\nafter:  %s", before, after)
	}
	if _, err := parseTallyLine(after); err != nil {
		t.Fatalf("parseTallyLine(after): %v", err)
	}

	gotActive := withDrain.DrainSettleSeqLine()
	wantActive := "fastpath drain_settle_seq: window_end=2026-12-16T01:02:00Z period_s=60 seq_0=4 seq_1=1 seq_2_9=3 seq_10p=2"
	if gotActive != wantActive {
		t.Fatalf("active DrainSettleSeqLine:\ngot:  %s\nwant: %s", gotActive, wantActive)
	}
	if strings.Contains(gotActive, "auditor") {
		t.Fatalf("DrainSettleSeqLine must not contain 'auditor': %q", gotActive)
	}

	loc := time.FixedZone("UTC-5", -5*3600)
	quiet := Tally{
		WindowEnd:     time.Date(2026, 12, 16, 1, 1, 0, 0, time.UTC).In(loc),
		PeriodSeconds: 30,
	}
	gotQuiet := quiet.DrainSettleSeqLine()
	wantQuiet := "fastpath drain_settle_seq: window_end=2026-12-16T01:01:00Z period_s=30 seq_0=0 seq_1=0 seq_2_9=0 seq_10p=0"
	if gotQuiet != wantQuiet {
		t.Fatalf("quiet DrainSettleSeqLine:\ngot:  %s\nwant: %s", gotQuiet, wantQuiet)
	}
	if strings.Contains(gotQuiet, "auditor") {
		t.Fatalf("quiet DrainSettleSeqLine must not contain 'auditor': %q", gotQuiet)
	}
}

// TestAuditorRuntimeCountsDrainedSettlesOnce verifies that committed drain-log
// settles are counted once per sequence class even after a refused commit and
// retry, that a reloaded lease forgets uncommitted staged counts, and that
// settles decided by a living owner are never counted by the auditor.
func TestAuditorRuntimeCountsDrainedSettlesOnce(t *testing.T) {
	t.Run("drained_lease_and_refused_commit_retry", func(t *testing.T) {
		ms := newMemStore()
		clk := &fakeClock{t: fence.Add(5 * time.Second)}
		ms.now = clk.now
		r := store.LeaseRef{Workspace: "ws-drain", LeaseID: "L-drain"}
		ms.addLease(store.Lease{
			Ref:        r,
			State:      "draining",
			Allocation: 1000,
			Granted:    1000,
			Expiry:     fence,
			FenceTime:  spanner.NullTime{Time: fence, Valid: true},
		})
		rt, _, _ := newOfflineRuntime(t, ms, clk)
		rt.InitTally(fence)

		// Deliver owner heartbeats for seq 1, 3, and 10 (a0 has no heartbeat),
		// then the fence tick to commit boundary S.
		ownerRecs := []record.Record{
			hb(1, "a1", 1, 10),
			hb(2, "a3", 1, 10),
			hb(3, "a3", 3, 20),
			hb(4, "a10", 1, 10),
			hb(5, "a10", 10, 30),
			tick(1, fence.Add(5*time.Second)),
		}
		var deliveries []*fakeDelivery
		for _, rec := range ownerRecs {
			rec.Lease = r.LeaseID
			deliveries = append(deliveries, on(t, r, rec))
		}
		handleAll(rt, deliveries...)
		round(rt)
		for i, d := range deliveries {
			if d.acked() != 1 {
				t.Fatalf("initial delivery %d acked=%d, want 1", i, d.acked())
			}
		}

		// Append drain-log settles at seq 0, 1, 3, and 10, plus a losing
		// duplicate settle and a refund followed by a losing settle.
		drainSettle := func(auth, id string) store.DrainRow {
			return store.DrainRow{
				AuthorizationID: auth, RecordID: id, Kind: "settle",
				Charge: 10, Estimate: 100, Digest: sum(id),
				Money: []byte(`{"m":1}`), Cause: "past_cutoff",
			}
		}
		ms.addDrain(r,
			drainSettle("a0", "d-a0"),
			drainSettle("a1", "d-a1"),
			drainSettle("a3", "d-a3"),
			drainSettle("a10", "d-a10"),
			drainSettle("a3", "d-a3-dup"),
			store.DrainRow{
				AuthorizationID: "r1", RecordID: "d-r1", Kind: "refund",
				Estimate: 100, Money: []byte(`{"m":1}`), Cause: "past_cutoff",
			},
			drainSettle("r1", "d-r1-lose"),
		)

		// Refuse the first drain-row commit attempt so the lease is dropped
		// and reloaded before retrying.
		refuseOnce := true
		ms.onCommit = func(_ context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			if refuseOnce {
				refuseOnce = false
				res := make([]store.CommitResult, len(reqs))
				for i, req := range reqs {
					res[i] = store.CommitResult{Ref: req.Ref, Refused: store.RefusedVersion}
				}
				return res, clk.now(), nil, true
			}
			return nil, time.Time{}, nil, false
		}

		t2 := tick(2, fence.Add(6*time.Second))
		t2.Lease = r.LeaseID
		d2 := on(t, r, t2)
		handleAll(rt, d2)
		round(rt)
		rt.workers.Wait()

		// The refused commit must count zero drain settles, and reloading must
		// forget what was staged before the refusal.
		h := rt.held(r.LeaseID)
		h.mu.Lock()
		stagedAfterReload := h.lease.drainSettleSeq
		h.mu.Unlock()
		if stagedAfterReload != (drainSeqCounts{}) {
			t.Fatalf("reloaded lease kept staged counts: %+v", stagedAfterReload)
		}
		if d2.acked() != 0 {
			t.Fatalf("refused tick acked=%d, want 0", d2.acked())
		}
		tlRefused := rt.TakeTally(minuteEnd(clk.now()), clk.now().Add(time.Minute), 60, false)
		if tlRefused.Refusals != 1 || tlRefused.CommittedLeases != 1 {
			t.Fatalf("refused minute refusals=%d committed=%d, want 1 and 1",
				tlRefused.Refusals, tlRefused.CommittedLeases)
		}
		if tlRefused.DrainSettleSeq0 != 0 || tlRefused.DrainSettleSeq1 != 0 ||
			tlRefused.DrainSettleSeq2To9 != 0 || tlRefused.DrainSettleSeq10Plus != 0 {
			t.Fatalf("refused minute counted drain settles: (%d, %d, %d, %d)",
				tlRefused.DrainSettleSeq0, tlRefused.DrainSettleSeq1,
				tlRefused.DrainSettleSeq2To9, tlRefused.DrainSettleSeq10Plus)
		}

		// Move to the next minute, deliver tick 3 to drain again on the
		// reloaded lease, and commit.
		clk.advance(time.Minute)
		t3 := tick(3, fence.Add(7*time.Second))
		t3.Lease = r.LeaseID
		d3 := on(t, r, t3)
		handleAll(rt, d3)
		round(rt)
		if d3.acked() != 1 {
			t.Fatalf("committed tick acked=%d, want 1", d3.acked())
		}

		tl := rt.TakeTally(minuteEnd(clk.now()), clk.now().Add(time.Minute), 60, false)
		if tl.Refusals != 0 || tl.CommittedLeases != 1 {
			t.Fatalf("retry minute refusals=%d committed=%d, want 0 and 1", tl.Refusals, tl.CommittedLeases)
		}
		if tl.DrainSettleSeq0 != 1 || tl.DrainSettleSeq1 != 1 || tl.DrainSettleSeq2To9 != 1 || tl.DrainSettleSeq10Plus != 1 {
			t.Fatalf("drain settle seq counts = (%d, %d, %d, %d), want (1, 1, 1, 1)",
				tl.DrainSettleSeq0, tl.DrainSettleSeq1, tl.DrainSettleSeq2To9, tl.DrainSettleSeq10Plus)
		}
		wantLine := fmt.Sprintf("fastpath drain_settle_seq: window_end=%s period_s=60 seq_0=1 seq_1=1 seq_2_9=1 seq_10p=1",
			minuteEnd(clk.now()).UTC().Format(time.RFC3339))
		if gotLine := tl.DrainSettleSeqLine(); gotLine != wantLine {
			t.Fatalf("DrainSettleSeqLine:\ngot:  %s\nwant: %s", gotLine, wantLine)
		}
	})

	t.Run("living_owner_settles_not_counted", func(t *testing.T) {
		ms := newMemStore()
		clk := &fakeClock{t: fence.Add(5 * time.Second)}
		ms.now = clk.now
		r := store.LeaseRef{Workspace: "ws-live", LeaseID: "L-live"}
		ms.addLease(store.Lease{
			Ref:        r,
			State:      "open",
			Allocation: 1000,
			Granted:    1000,
			Expiry:     fence,
		})
		rt, _, _ := newOfflineRuntime(t, ms, clk)
		rt.InitTally(fence)

		adopted := settle(5, "live-adopted", 20, 0)
		adopted.Drain = "d-adopted"
		ownerRecs := []record.Record{
			hb(1, "live-direct", 1, 10),
			hb(2, "live-direct", 3, 20),
			settle(3, "live-direct", 30, 0),
			hb(4, "live-adopted", 1, 10),
			adopted,
		}
		for _, rec := range ownerRecs {
			rec.Lease = r.LeaseID
			handleAll(rt, on(t, r, rec))
		}
		round(rt)

		// Even if the lease later drains and the drain log carries copies of
		// those settles, the owner already decided them so the auditor counts 0.
		ms.mu.Lock()
		ms.leases[r].lease.State = "draining"
		ms.leases[r].lease.FenceTime = spanner.NullTime{Time: fence, Valid: true}
		ms.mu.Unlock()
		ms.addDrain(r,
			store.DrainRow{
				AuthorizationID: "live-adopted", RecordID: "d-adopted", Kind: "settle",
				Charge: 20, Estimate: 100, Digest: sum("full live-adopted"),
				Money: []byte(`{"m":1}`), Cause: "past_cutoff",
			},
			store.DrainRow{
				AuthorizationID: "live-direct", RecordID: "d-direct-late", Kind: "settle",
				Charge: 30, Estimate: 100, Digest: sum("full live-direct"),
				Money: []byte(`{"m":1}`), Cause: "past_cutoff",
			},
		)
		t1 := tick(1, fence.Add(6*time.Second))
		t1.Lease = r.LeaseID
		handleAll(rt, on(t, r, t1))
		round(rt)
		t2 := tick(2, fence.Add(7*time.Second))
		t2.Lease = r.LeaseID
		handleAll(rt, on(t, r, t2))
		round(rt)

		tl := rt.TakeTally(minuteEnd(clk.now()), clk.now().Add(time.Minute), 60, false)
		if tl.DrainSettleSeq0 != 0 || tl.DrainSettleSeq1 != 0 || tl.DrainSettleSeq2To9 != 0 || tl.DrainSettleSeq10Plus != 0 {
			t.Fatalf("auditor counted living-owner settles: (%d, %d, %d, %d)",
				tl.DrainSettleSeq0, tl.DrainSettleSeq1, tl.DrainSettleSeq2To9, tl.DrainSettleSeq10Plus)
		}
	})
}

func TestTooOldLeaseStopsAtGapBeforeAck(t *testing.T) {
	t.Run("record_and_tick_queued_stop_and_ack_after_gap", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			ms := newMemStore()
			clk := &fakeClock{t: fence.Add(10 * time.Second)}
			ms.now = clk.now
			r := store.LeaseRef{Workspace: "ws-old", LeaseID: "L-old-queued"}
			ms.addLease(store.Lease{
				Ref:           r,
				State:         "draining",
				Allocation:    1000,
				Granted:       1000,
				Expiry:        fence.Add(-7 * time.Second),
				CommitVersion: 2,
				AppliedSeq:    3,
				FenceTime:     spanner.NullTime{Time: fence, Valid: true},
			})
			ms.mu.Lock()
			ms.leases[r].tooOld = true
			ms.mu.Unlock()

			var evMu sync.Mutex
			var events []string
			recordEvent := func(e string) {
				evMu.Lock()
				events = append(events, e)
				evMu.Unlock()
			}

			rec := settle(4, "a4", 25, 0)
			rec.Lease = r.LeaseID
			dRec := on(t, r, rec)
			dRec.onAck = func() { recordEvent("ack:record") }

			tk := tick(10, fence.Add(3*time.Second))
			tk.Lease = r.LeaseID
			dTick := on(t, r, tk)
			dTick.onAck = func() { recordEvent("ack:tick") }

			ms.onStopForAge = func(ctx context.Context, ref store.LeaseRef, ver int64) (bool, time.Time, error, bool) {
				if ver != 2 {
					t.Errorf("StopForAge version=%d, want 2", ver)
				}
				if dRec.acked() != 0 || dTick.acked() != 0 {
					t.Errorf("deliveries acked before StopForAge stored gap: %v", acks(dRec, dTick))
				}
				recordEvent("stop_for_age")
				return false, time.Time{}, nil, false
			}

			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clk, func(c *Config) {
				prev := c.Alert
				c.Alert = func(lease, what string) {
					recordEvent("alert:" + what)
					prev(lease, what)
				}
			})
			rt.InitTally(clk.now())

			handleAll(rt, dRec, dTick)
			if got := acks(dRec, dTick); !slices.Equal(got, []int{0, 0}) {
				t.Fatalf("acknowledged before commit round: %v", got)
			}
			round(rt)

			if ms.getStopForAgeCalls() != 1 || ms.getStopForGapCalls() != 0 {
				t.Fatalf("stop calls: age=%d gap=%d, want 1 and 0", ms.getStopForAgeCalls(), ms.getStopForGapCalls())
			}
			snap, packs, _, _ := ms.snapshot(r)
			if snap.GapSeq != (spanner.NullInt64{Int64: 4, Valid: true}) || snap.CommitVersion != 2 ||
				snap.AppliedSeq != 3 || snap.BoundarySeq.Valid || len(packs) != 0 {
				t.Fatalf("lease after StopForAge: %+v packs=%d", snap, len(packs))
			}
			if got := acks(dRec, dTick); !slices.Equal(got, []int{1, 1}) {
				t.Fatalf("acks after StopForAge = %v, want [1 1]", got)
			}
			wantEvents := []string{"stop_for_age", "alert:" + AlertGap, "ack:record", "ack:tick"}
			evMu.Lock()
			gotEvents := slices.Clone(events)
			evMu.Unlock()
			if !slices.Equal(gotEvents, wantEvents) {
				t.Fatalf("event order = %v, want %v", gotEvents, wantEvents)
			}
			alertsMu.Lock()
			gotAlerts := slices.Clone(*alerts)
			alertsMu.Unlock()
			if len(gotAlerts) != 1 || gotAlerts[0] != (alertEntry{subject: r.LeaseID, what: AlertGap}) {
				t.Fatalf("alerts = %v, want one AlertGap", gotAlerts)
			}
			tl := rt.TakeTally(minuteEnd(clk.now()), clk.now().Add(time.Minute), 60, true)
			if tl.Refusals != 1 || tl.Malformed != 0 || tl.Successes != 1 || tl.Failures != 0 {
				t.Fatalf("tally = %+v, want clean refusal", tl)
			}

			// A later delivery on the same member is acknowledged without a second alert or StopForAge.
			dLater := on(t, r, tick(11, fence.Add(4*time.Second)))
			handleAll(rt, dLater)
			if dLater.acked() != 1 || ms.getStopForAgeCalls() != 1 {
				t.Fatalf("later delivery: ack=%d stopForAge=%d", dLater.acked(), ms.getStopForAgeCalls())
			}
			alertsMu.Lock()
			gotAlerts = slices.Clone(*alerts)
			alertsMu.Unlock()
			if len(gotAlerts) != 1 {
				t.Fatalf("alerts after later delivery = %v, want 1", gotAlerts)
			}
		})
	})

	t.Run("clean_member_with_ticks_only_reaches_stop_for_age", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			ms := newMemStore()
			clk := &fakeClock{t: fence.Add(10 * time.Second)}
			ms.now = clk.now
			r := store.LeaseRef{Workspace: "ws-old-tick", LeaseID: "L-old-tick"}
			ms.addLease(store.Lease{
				Ref:           r,
				State:         "draining",
				Allocation:    1000,
				Granted:       1000,
				Expiry:        fence.Add(-7 * time.Second),
				CommitVersion: 1,
				AppliedSeq:    2,
				FenceTime:     spanner.NullTime{Time: fence, Valid: true},
			})
			ms.mu.Lock()
			ms.leases[r].tooOld = true
			ms.mu.Unlock()

			var evMu sync.Mutex
			var events []string
			recordEvent := func(e string) {
				evMu.Lock()
				events = append(events, e)
				evMu.Unlock()
			}
			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clk, func(c *Config) {
				prev := c.Alert
				c.Alert = func(lease, what string) {
					recordEvent("alert:" + what)
					prev(lease, what)
				}
			})

			// A pre-fence tick leaves the lease clean and does not commit or store S.
			pre := tick(5, fence.Add(time.Second))
			pre.Lease = r.LeaseID
			dPre := on(t, r, pre)
			handleAll(rt, dPre)
			round(rt)
			if len(ms.getCommits()) != 0 || dPre.acked() != 1 || ms.getStopForAgeCalls() != 0 {
				t.Fatalf("pre-fence tick: commits=%d ack=%d stopForAge=%d", len(ms.getCommits()), dPre.acked(), ms.getStopForAgeCalls())
			}

			// A fence tick dirties the clean member with Boundary, driving Commit -> RefusedTooOld -> StopForAge.
			ft := tick(6, fence.Add(2*time.Second))
			ft.Lease = r.LeaseID
			dFence := on(t, r, ft)
			dFence.onAck = func() { recordEvent("ack:tick") }
			ms.onStopForAge = func(ctx context.Context, ref store.LeaseRef, ver int64) (bool, time.Time, error, bool) {
				if dFence.acked() != 0 {
					t.Errorf("fence tick acked before StopForAge stored gap")
				}
				recordEvent("stop_for_age")
				return false, time.Time{}, nil, false
			}
			handleAll(rt, dFence)
			if dFence.acked() != 0 {
				t.Fatalf("fence tick acked before commit round")
			}
			round(rt)

			if len(ms.getCommits()) != 1 || ms.getStopForAgeCalls() != 1 || dFence.acked() != 1 {
				t.Fatalf("after fence tick: commits=%d stopForAge=%d ack=%d",
					len(ms.getCommits()), ms.getStopForAgeCalls(), dFence.acked())
			}
			snap, _, _, _ := ms.snapshot(r)
			if snap.GapSeq != (spanner.NullInt64{Int64: 3, Valid: true}) || snap.BoundarySeq.Valid {
				t.Fatalf("lease after fence tick stop: %+v", snap)
			}
			wantEvents := []string{"stop_for_age", "alert:" + AlertGap, "ack:tick"}
			evMu.Lock()
			gotEvents := slices.Clone(events)
			evMu.Unlock()
			if !slices.Equal(gotEvents, wantEvents) {
				t.Fatalf("event order = %v, want %v", gotEvents, wantEvents)
			}
			alertsMu.Lock()
			gotAlerts := slices.Clone(*alerts)
			alertsMu.Unlock()
			if len(gotAlerts) != 1 || gotAlerts[0] != (alertEntry{subject: r.LeaseID, what: AlertGap}) {
				t.Fatalf("alerts = %v, want one AlertGap", gotAlerts)
			}
		})
	})

	t.Run("stop_for_age_error_and_noop_leave_unacked_and_reload", func(t *testing.T) {
		for _, mode := range []string{"error", "stopped_false"} {
			t.Run(mode, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					ms := newMemStore()
					clk := &fakeClock{t: fence.Add(10 * time.Second)}
					ms.now = clk.now
					r := store.LeaseRef{Workspace: "ws-old-fail", LeaseID: "L-old-" + mode}
					ms.addLease(store.Lease{
						Ref:        r,
						State:      "draining",
						Allocation: 1000,
						Granted:    1000,
						Expiry:     fence.Add(-7 * time.Second),
						FenceTime:  spanner.NullTime{Time: fence, Valid: true},
					})
					ms.mu.Lock()
					ms.leases[r].tooOld = true
					ms.mu.Unlock()

					var droppedBeforeRecover bool
					var rt *Runtime
					var alerts *[]alertEntry
					var alertsMu *sync.Mutex
					rt, alerts, alertsMu = newOfflineRuntime(t, ms, clk, func(c *Config) {
						c.beforeRecover = func() {
							h := rt.held(r.LeaseID)
							h.mu.Lock()
							droppedBeforeRecover = h.lease == nil && !h.done
							h.mu.Unlock()
						}
					})
					ms.onStopForAge = func(ctx context.Context, ref store.LeaseRef, ver int64) (bool, time.Time, error, bool) {
						if mode == "error" {
							return false, time.Time{}, errInjected, true
						}
						return false, clk.now(), nil, true
					}

					rec := settle(1, "a1", 20, 0)
					rec.Lease = r.LeaseID
					tk := tick(10, fence.Add(3*time.Second))
					tk.Lease = r.LeaseID
					dRec, dTick := on(t, r, rec), on(t, r, tk)
					handleAll(rt, dRec, dTick)
					loadsBefore := ms.getLoadCalls()
					round(rt)

					if ms.getStopForAgeCalls() != 1 {
						t.Fatalf("stopForAgeCalls = %d, want 1", ms.getStopForAgeCalls())
					}
					if !droppedBeforeRecover {
						t.Fatal("lease was not dropped for recovery after failed/noop StopForAge")
					}
					if ms.getLoadCalls() <= loadsBefore {
						t.Fatalf("Load was not called to re-read lease: before=%d after=%d", loadsBefore, ms.getLoadCalls())
					}
					if got := acks(dRec, dTick); !slices.Equal(got, []int{0, 0}) {
						t.Fatalf("deliveries acked when gap was not stored: %v", got)
					}
					alertsMu.Lock()
					gotAlerts := slices.Clone(*alerts)
					alertsMu.Unlock()
					if len(gotAlerts) != 0 {
						t.Fatalf("unexpected alerts when gap was not stored: %v", gotAlerts)
					}
					snap, _, _, _ := ms.snapshot(r)
					if snap.GapSeq.Valid || snap.BoundarySeq.Valid || snap.CommitVersion != 0 {
						t.Fatalf("lease changed when StopForAge did not store gap: %+v", snap)
					}

					// Once StopForAge succeeds on the next round, the lease stops and deliveries are acked.
					ms.onStopForAge = nil
					round(rt)
					if got := acks(dRec, dTick); !slices.Equal(got, []int{1, 1}) {
						t.Fatalf("deliveries not acked after recovery StopForAge succeeded: %v", got)
					}
					snap, _, _, _ = ms.snapshot(r)
					if snap.GapSeq != (spanner.NullInt64{Int64: 1, Valid: true}) {
						t.Fatalf("lease gap after retry = %v, want 1", snap.GapSeq)
					}
				})
			})
		}
	})

	t.Run("second_member_leaves_stopped_lease_alone", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			ms := newMemStore()
			clk := &fakeClock{t: fence.Add(10 * time.Second)}
			ms.now = clk.now
			r := store.LeaseRef{Workspace: "ws-old-m2", LeaseID: "L-old-m2"}
			ms.addLease(store.Lease{
				Ref:        r,
				State:      "draining",
				Allocation: 1000,
				Granted:    1000,
				Expiry:     fence.Add(-7 * time.Second),
				FenceTime:  spanner.NullTime{Time: fence, Valid: true},
			})
			ms.mu.Lock()
			ms.leases[r].tooOld = true
			ms.mu.Unlock()

			rt1, _, _ := newOfflineRuntime(t, ms, clk)
			rt2, alerts2, alerts2Mu := newOfflineRuntime(t, ms, clk)
			rt3, alerts3, alerts3Mu := newOfflineRuntime(t, ms, clk)
			// A delivery is let go only once the gap is stored and its member has
			// raised the alert.
			watch := func(d *fakeDelivery, alerts *[]alertEntry, mu *sync.Mutex) {
				d.onAck = func() {
					mu.Lock()
					defer mu.Unlock()
					if snap, _, _, _ := ms.snapshot(r); !snap.GapSeq.Valid || len(*alerts) != 1 {
						t.Errorf("acknowledged with the gap %v and the alerts %v", snap.GapSeq, *alerts)
					}
				}
			}

			// Member 2 loads the lease before member 1 stops it.
			r1 := settle(1, "a1", 20, 0)
			r1.Lease = r.LeaseID
			d2Rec := on(t, r, r1)
			watch(d2Rec, alerts2, alerts2Mu)
			handleAll(rt2, d2Rec)

			// Member 1 stops the lease for age.
			d1Rec := on(t, r, r1)
			handleAll(rt1, d1Rec)
			round(rt1)
			stoppedSnap, _, _, _ := ms.snapshot(r)
			if stoppedSnap.GapSeq != (spanner.NullInt64{Int64: 1, Valid: true}) || d1Rec.acked() != 1 {
				t.Fatalf("member 1 did not stop lease: %+v ack=%d", stoppedSnap, d1Rec.acked())
			}

			// Member 2 commits against the already-stopped lease -> RefusedGap -> reloads and finishes without StopForAge.
			commitsBefore := len(ms.getCommits())
			round(rt2)
			if ms.getStopForAgeCalls() != 1 || ms.reapCalls != 0 || ms.closeCalls != 0 || len(ms.getCommits()) != commitsBefore+1 {
				t.Fatalf("member 2 touched stopped lease: stopForAge=%d reap=%d close=%d",
					ms.getStopForAgeCalls(), ms.reapCalls, ms.closeCalls)
			}
			if d2Rec.acked() != 1 {
				t.Fatalf("member 2 did not finish lease after seeing gap: ack=%d", d2Rec.acked())
			}
			alerts2Mu.Lock()
			gotAlerts2 := slices.Clone(*alerts2)
			alerts2Mu.Unlock()
			if len(gotAlerts2) != 1 || gotAlerts2[0] != (alertEntry{subject: r.LeaseID, what: AlertGap}) {
				t.Fatalf("member 2 alerts = %v, want one AlertGap", gotAlerts2)
			}

			// Member 3 loads the lease fresh -> sees gap immediately and makes zero writes.
			commitsBefore = len(ms.getCommits())
			d3Rec := on(t, r, r1)
			tk := tick(10, fence.Add(3*time.Second))
			tk.Lease = r.LeaseID
			d3Tick := on(t, r, tk)
			watch(d3Rec, alerts3, alerts3Mu)
			watch(d3Tick, alerts3, alerts3Mu)
			handleAll(rt3, d3Rec, d3Tick)
			round(rt3)
			if len(ms.getCommits()) != commitsBefore || ms.getStopForAgeCalls() != 1 || ms.reapCalls != 0 || ms.closeCalls != 0 {
				t.Fatalf("member 3 wrote to stopped lease: commits=%d stopForAge=%d reap=%d close=%d",
					len(ms.getCommits())-commitsBefore, ms.getStopForAgeCalls(), ms.reapCalls, ms.closeCalls)
			}
			if got := acks(d3Rec, d3Tick); !slices.Equal(got, []int{1, 1}) {
				t.Fatalf("member 3 acks = %v, want [1 1]", got)
			}
			alerts3Mu.Lock()
			gotAlerts3 := slices.Clone(*alerts3)
			alerts3Mu.Unlock()
			if len(gotAlerts3) != 1 || gotAlerts3[0] != (alertEntry{subject: r.LeaseID, what: AlertGap}) {
				t.Fatalf("member 3 alerts = %v, want one AlertGap", gotAlerts3)
			}
			afterSnap, packs, _, _ := ms.snapshot(r)
			if afterSnap != stoppedSnap || len(packs) != 0 {
				t.Fatalf("second members changed lease: before=%+v after=%+v packs=%d", stoppedSnap, afterSnap, len(packs))
			}
		})
	})

	t.Run("dirty_prefix_before_gap_stops_for_age", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			ms := newMemStore()
			clk := &fakeClock{t: start}
			ms.now = clk.now
			r := store.LeaseRef{Workspace: "ws-old-gap", LeaseID: "L-old-gap"}
			ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
			ms.mu.Lock()
			ms.leases[r].tooOld = true
			ms.mu.Unlock()

			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clk)
			r1 := settle(1, "a1", 20, 0)
			r1.Lease = r.LeaseID
			r3 := settle(3, "a3", 10, 0)
			r3.Lease = r.LeaseID
			d1, d3 := on(t, r, r1), on(t, r, r3)

			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			ms.onCommit = func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if len(ms.getCommits()) > 1 {
					cancel()
					return nil, time.Time{}, context.Canceled, true
				}
				return nil, time.Time{}, nil, false
			}
			ms.onStopForAge = func(ctx context.Context, ref store.LeaseRef, ver int64) (bool, time.Time, error, bool) {
				if d1.acked() != 0 || d3.acked() != 0 {
					t.Errorf("deliveries acked before StopForAge: %v", acks(d1, d3))
				}
				return false, time.Time{}, nil, false
			}
			noTime(t, "dirty prefix stop for age", func() {
				rt.handle(ctx, d1)
				rt.handle(ctx, d3)
			})

			if ms.getStopForAgeCalls() != 1 || ms.getStopForGapCalls() != 0 {
				t.Fatalf("stop calls: age=%d gap=%d, want 1 and 0", ms.getStopForAgeCalls(), ms.getStopForGapCalls())
			}
			if got := acks(d1, d3); !slices.Equal(got, []int{1, 1}) {
				t.Fatalf("acks = %v, want [1 1]", got)
			}
			snap, packs, _, _ := ms.snapshot(r)
			if snap.GapSeq != (spanner.NullInt64{Int64: 1, Valid: true}) || snap.AppliedSeq != 0 || len(packs) != 0 {
				t.Fatalf("lease after stopAtGap RefusedTooOld: %+v packs=%d", snap, len(packs))
			}
			alertsMu.Lock()
			gotAlerts := slices.Clone(*alerts)
			alertsMu.Unlock()
			if len(gotAlerts) != 1 || gotAlerts[0] != (alertEntry{subject: r.LeaseID, what: AlertGap}) {
				t.Fatalf("alerts = %v, want one AlertGap", gotAlerts)
			}
		})
	})

	t.Run("record_1_alone_stores_gap_1", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			ms := newMemStore()
			clk := &fakeClock{t: start}
			ms.now = clk.now
			r := store.LeaseRef{Workspace: "ws-old-one", LeaseID: "L-old-one"}
			ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
			ms.mu.Lock()
			ms.leases[r].tooOld = true
			ms.mu.Unlock()

			d1 := on(t, r, settle(1, "a1", 20, 0))
			ms.onStopForAge = func(ctx context.Context, ref store.LeaseRef, ver int64) (bool, time.Time, error, bool) {
				if ver != 0 {
					t.Errorf("StopForAge version=%d, want 0", ver)
				}
				if d1.acked() != 0 {
					t.Errorf("record 1 acked before StopForAge stored gap")
				}
				return false, time.Time{}, nil, false
			}

			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clk)
			handleAll(rt, d1)
			if d1.acked() != 0 {
				t.Fatalf("record 1 acked before commit round")
			}
			round(rt)

			if ms.getStopForAgeCalls() != 1 || ms.getStopForGapCalls() != 0 || d1.acked() != 1 {
				t.Fatalf("after round: stopForAge=%d stopForGap=%d ack=%d",
					ms.getStopForAgeCalls(), ms.getStopForGapCalls(), d1.acked())
			}
			snap, packs, _, _ := ms.snapshot(r)
			if snap.GapSeq != (spanner.NullInt64{Int64: 1, Valid: true}) || snap.AppliedSeq != 0 ||
				snap.CommitVersion != 0 || len(packs) != 0 {
				t.Fatalf("lease after record 1 age stop: %+v packs=%d", snap, len(packs))
			}
			alertsMu.Lock()
			gotAlerts := slices.Clone(*alerts)
			alertsMu.Unlock()
			if len(gotAlerts) != 1 || gotAlerts[0] != (alertEntry{subject: r.LeaseID, what: AlertGap}) {
				t.Fatalf("alerts = %v, want one AlertGap", gotAlerts)
			}
		})
	})

	t.Run("batch_with_old_lease_between_two_young_ones", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			ms := newMemStore()
			clk := &fakeClock{t: start}
			ms.now = clk.now
			rYoung1 := store.LeaseRef{Workspace: "ws-batch-1", LeaseID: "L-batch-1-young"}
			rOld := store.LeaseRef{Workspace: "ws-batch-2", LeaseID: "L-batch-2-old"}
			rYoung2 := store.LeaseRef{Workspace: "ws-batch-3", LeaseID: "L-batch-3-young"}
			for _, r := range []store.LeaseRef{rYoung1, rOld, rYoung2} {
				ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
			}
			ms.mu.Lock()
			ms.leases[rOld].tooOld = true
			ms.mu.Unlock()

			var evMu sync.Mutex
			var events []string
			recordEvent := func(e string) {
				evMu.Lock()
				events = append(events, e)
				evMu.Unlock()
			}

			dYoung1 := on(t, rYoung1, settle(1, "ay1", 15, 0))
			dOld1 := on(t, rOld, settle(1, "ao1", 20, 0))
			dOld2 := on(t, rOld, settle(2, "ao2", 25, 0))
			dYoung2 := on(t, rYoung2, settle(1, "ay2", 30, 0))
			dOld1.onAck = func() { recordEvent("ack:old1") }
			dOld2.onAck = func() { recordEvent("ack:old2") }

			ms.onStopForAge = func(ctx context.Context, ref store.LeaseRef, ver int64) (bool, time.Time, error, bool) {
				if ref != rOld || ver != 0 {
					t.Errorf("StopForAge(%v, ver=%d), want (%v, 0)", ref, ver, rOld)
				}
				if dOld1.acked() != 0 || dOld2.acked() != 0 {
					t.Errorf("old lease deliveries acked before gap stored: %v", acks(dOld1, dOld2))
				}
				recordEvent("stop_for_age")
				return false, time.Time{}, nil, false
			}

			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clk, func(c *Config) {
				prev := c.Alert
				c.Alert = func(lease, what string) {
					recordEvent("alert:" + what)
					prev(lease, what)
				}
			})
			rt.InitTally(clk.now())

			handleAll(rt, dYoung1, dOld1, dOld2, dYoung2)
			if got := acks(dYoung1, dOld1, dOld2, dYoung2); !slices.Equal(got, []int{0, 0, 0, 0}) {
				t.Fatalf("acknowledged before commit round: %v", got)
			}
			round(rt)

			commits := ms.getCommits()
			if len(commits) != 1 || len(commits[0]) != 3 ||
				commits[0][0].Ref != rYoung1 || commits[0][1].Ref != rOld || commits[0][2].Ref != rYoung2 {
				t.Fatalf("commit batches = %+v, want one batch [young1, old, young2]", commits)
			}
			if got := acks(dYoung1, dOld1, dOld2, dYoung2); !slices.Equal(got, []int{1, 1, 1, 1}) {
				t.Fatalf("acks after round = %v, want [1 1 1 1]", got)
			}

			snapY1, packsY1, _, _ := ms.snapshot(rYoung1)
			if snapY1.CommitVersion != 1 || snapY1.AppliedSeq != 1 || snapY1.AuditOsum != 15 ||
				snapY1.GapSeq.Valid || len(packsY1) != 1 || len(packsY1[0].Winners) != 1 ||
				packsY1[0].Winners[0].Charge != 15 {
				t.Fatalf("first young lease = %+v packs=%+v", snapY1, packsY1)
			}
			snapY2, packsY2, _, _ := ms.snapshot(rYoung2)
			if snapY2.CommitVersion != 1 || snapY2.AppliedSeq != 1 || snapY2.AuditOsum != 30 ||
				snapY2.GapSeq.Valid || len(packsY2) != 1 || len(packsY2[0].Winners) != 1 ||
				packsY2[0].Winners[0].Charge != 30 {
				t.Fatalf("second young lease = %+v packs=%+v", snapY2, packsY2)
			}
			snapOld, packsOld, _, _ := ms.snapshot(rOld)
			if snapOld.CommitVersion != 0 || snapOld.AppliedSeq != 0 || snapOld.AuditOsum != 0 ||
				snapOld.GapSeq != (spanner.NullInt64{Int64: 1, Valid: true}) || len(packsOld) != 0 {
				t.Fatalf("old lease = %+v packs=%d", snapOld, len(packsOld))
			}
			if ms.getStopForAgeCalls() != 1 || ms.getStopForGapCalls() != 0 {
				t.Fatalf("stop calls: age=%d gap=%d, want 1 and 0", ms.getStopForAgeCalls(), ms.getStopForGapCalls())
			}

			wantEvents := []string{"stop_for_age", "alert:" + AlertGap, "ack:old1", "ack:old2"}
			evMu.Lock()
			gotEvents := slices.Clone(events)
			evMu.Unlock()
			if !slices.Equal(gotEvents, wantEvents) {
				t.Fatalf("old lease event order = %v, want %v", gotEvents, wantEvents)
			}
			alertsMu.Lock()
			gotAlerts := slices.Clone(*alerts)
			alertsMu.Unlock()
			if len(gotAlerts) != 1 || gotAlerts[0] != (alertEntry{subject: rOld.LeaseID, what: AlertGap}) {
				t.Fatalf("alerts = %v, want one AlertGap for old lease", gotAlerts)
			}
			tl := rt.TakeTally(minuteEnd(clk.now()), clk.now().Add(time.Minute), 60, true)
			if tl.Successes != 1 || tl.CommittedLeases != 2 || tl.Refusals != 1 || tl.Malformed != 0 || tl.Failures != 0 {
				t.Fatalf("tally = %+v, want 1 success, 2 committed, 1 refusal", tl)
			}
		})
	})
}
