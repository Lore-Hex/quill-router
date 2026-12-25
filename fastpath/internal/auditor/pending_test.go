package auditor

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/protobuf/types/known/structpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// fakeTopic is the record topic: it keeps what is published, in order, and
// fails the publishes of the authorizations in failAuth. events, when set,
// hears of each.
type fakeTopic struct {
	mu       sync.Mutex
	failAuth map[string]bool
	sent     []string
	data     [][]byte
	events   *[]string
}

type published struct{ err error }

func (p published) Wait(context.Context) (string, error) { return "m", p.err }

func (f *fakeTopic) Publish(authorization, kind string, data []byte) Waiter {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.events != nil {
		*f.events = append(*f.events, "publish "+authorization)
	}
	if f.failAuth[authorization] {
		return published{errors.New("the record topic failed")}
	}
	f.sent = append(f.sent, authorization+"/"+kind)
	f.data = append(f.data, slices.Clone(data))
	return published{}
}

// fakeStaged is a record topic message.
type fakeStaged struct {
	auth, kind, origin string
	id                 string
	data               []byte
	acked              int
	nacked             int
}

func (m *fakeStaged) Authorization() string { return m.auth }
func (m *fakeStaged) Kind() string          { return m.kind }
func (m *fakeStaged) Origin() string        { return m.origin }
func (m *fakeStaged) Data() []byte          { return m.data }
func (m *fakeStaged) ID() string {
	if m.id != "" {
		return m.id
	}
	return "msg-" + m.auth
}
func (m *fakeStaged) Published() time.Time { return start }
func (m *fakeStaged) Ack()                 { m.acked++ }
func (m *fakeStaged) Nack()                { m.nacked++ }

// leaseRecords are the records the pending work wrote for an
// authorization, by kind.
func leaseRecords(t *testing.T, db *spanner.Client, auth string) map[string]store.LeaseRecord {
	t.Helper()
	out := map[string]store.LeaseRecord{}
	err := db.Single().Query(context.Background(), spanner.Statement{
		SQL: `SELECT kind, workspace_id, lease_id, outcome, cost, winner_digest, boot_binding, body
		        FROM tr_lease_record WHERE authorization_id = @a`,
		Params: map[string]any{"a": auth},
	}).Do(func(row *spanner.Row) error {
		r := store.LeaseRecord{AuthorizationID: auth}
		if err := row.Columns(&r.Kind, &r.Ref.Workspace, &r.Ref.LeaseID, &r.Outcome, &r.Cost, &r.WinnerDigest,
			&r.BootBinding, &r.Body); err != nil {
			return err
		}
		out[r.Kind] = r
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return out
}

// TestAPacksWorkIsDoneOnceItsFullRecordIsStaged: a commit's pack, a settle
// and a refund, has its outcomes published by the first sweep, which then
// waits for the settle's staged record; once it is staged, the next sweep
// writes the settle's generation and activity records and the refund's
// disposition record, marks the pack done, and drops the staged record. A
// record staged again stays while its lease is open, and goes at the first
// drop of retired leases' records once the lease has retired.
func TestAPacksWorkIsDoneOnceItsFullRecordIsStaged(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	// The sweep reads every lease's packs: the test's database is its own.
	db, err := emulator.Database(ctx, storetest.UniqueID("pending")[:20], nil)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	f := newRuntimeFixtureOn(t, db)
	a, err := store.NewAuthorizationID(f.ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	b, err := store.NewAuthorizationID(f.ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	rt := f.runtime()
	// The settle's full record, which states the request's boot binding.
	body := encoded(map[string]any{"a": a, "boot": boot})
	settled2 := settle(2, a, 40, 0)
	settled2.Digest = sum(string(body))
	handleAll(rt, on(t, f.ref, hb(1, a, 1, 10)), on(t, f.ref, settled2), on(t, f.ref, refund(3, b)))
	round(rt)
	topic := &fakeTopic{}
	var alerts []string
	clock := start
	p, err := NewPending(PendingConfig{Store: f.s, Records: topic, Every: time.Hour, Limit: 1, Wait: time.Second,
		Alert: func(auth, what string) { alerts = append(alerts, what) }, Clock: func() time.Time { return clock }})
	if err != nil {
		t.Fatal(err)
	}
	pack := func() store.Pack {
		packs, _, err := f.s.LoadWinners(ctx, f.ref)
		if err != nil || len(packs) < 1 {
			t.Fatalf("the lease's packs: %+v %v", packs, err)
		}
		return packs[0]
	}
	p.sweep(ctx)
	if pk := pack(); pk.WorkDoneAt.Valid || len(leaseRecords(t, db, a)) != 0 || len(leaseRecords(t, db, b)) != 0 ||
		len(topic.sent) != 0 {
		t.Fatalf("work done with the settle's full record not staged: %+v, published %v", pk, topic.sent)
	}

	stager, err := NewStager(f.s, func(auth, what string) { alerts = append(alerts, what) })
	if err != nil {
		t.Fatal(err)
	}
	full := &fakeStaged{auth: a, kind: settlelog.FullRecord, data: body}
	stager.Handle(ctx, full)
	if full.acked != 1 {
		t.Fatalf("the full record staged, acknowledged %d", full.acked)
	}
	p.sweep(ctx)
	if pk := pack(); !pk.WorkDoneAt.Valid {
		t.Fatalf("the pack after its full record was staged: %+v", pk)
	}
	if !slices.Equal(topic.sent, []string{a + "/outcome", b + "/outcome"}) {
		t.Fatalf("the outcomes published: %v", topic.sent)
	}
	var settled, refunded OutcomeRecord
	if json.Unmarshal(topic.data[0], &settled) != nil || json.Unmarshal(topic.data[1], &refunded) != nil {
		t.Fatalf("the outcomes: %q", topic.data)
	}
	if want := (OutcomeRecord{V: 1, Auth: a, Outcome: "settled", Cost: 40, Boot: boot, Digest: sum(string(body))}); !reflect.DeepEqual(settled, want) {
		t.Fatalf("the settle's outcome %+v, want %+v", settled, want)
	}
	if want := (OutcomeRecord{V: 1, Auth: b, Outcome: "refunded", Boot: boot}); !reflect.DeepEqual(refunded, want) {
		t.Fatalf("the refund's outcome %+v, want %+v", refunded, want)
	}
	cost := spanner.NullInt64{Int64: 40, Valid: true}
	for _, kind := range []string{"generation", "activity"} {
		want := store.LeaseRecord{AuthorizationID: a, Kind: kind, Ref: f.ref, Outcome: "settled", Cost: cost,
			WinnerDigest: sum(string(body)), BootBinding: boot, Body: body}
		if got := leaseRecords(t, db, a)[kind]; !reflect.DeepEqual(got, want) {
			t.Fatalf("the settle's %s record %+v, want %+v", kind, got, want)
		}
	}
	disposition, err := json.Marshal(DispositionRecord{V: 1, Auth: b, Outcome: "refunded", Boot: boot})
	if err != nil {
		t.Fatal(err)
	}
	want := store.LeaseRecord{AuthorizationID: b, Kind: "disposition", Ref: f.ref, Outcome: "refunded",
		Cost: spanner.NullInt64{Valid: true}, BootBinding: boot, Body: disposition}
	if got := leaseRecords(t, db, b); len(got) != 1 || !reflect.DeepEqual(got["disposition"], want) {
		t.Fatalf("the refund's records %+v, want %+v", got, want)
	}
	if _, ok, err := f.s.ReadStaged(ctx, a, sum(string(body))); ok || err != nil {
		t.Fatalf("the staged record after its pack was done: %v %v", ok, err)
	}
	if len(alerts) != 0 {
		t.Fatalf("told %v", alerts)
	}
	n := len(topic.sent)
	p.sweep(ctx)
	if len(topic.sent) != n {
		t.Fatalf("a sweep with every pack done published %v", topic.sent[n:])
	}

	// Two more commits, two packs: a sweep a pack a page does both.
	c, err := store.NewAuthorizationID(f.ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	d, err := store.NewAuthorizationID(f.ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	handleAll(rt, on(t, f.ref, refund(4, c)))
	round(rt)
	handleAll(rt, on(t, f.ref, refund(5, d)))
	round(rt)
	p.sweep(ctx)
	packs, _, err := f.s.LoadWinners(ctx, f.ref)
	if err != nil || len(packs) != 3 {
		t.Fatalf("the lease's packs: %d %v", len(packs), err)
	}
	for _, pk := range packs {
		if !pk.WorkDoneAt.Valid {
			t.Fatalf("pack %d after the sweep: not done", pk.CommitVersion)
		}
	}
	if len(leaseRecords(t, db, c)) != 1 || len(leaseRecords(t, db, d)) != 1 {
		t.Fatalf("the later refunds' records: %v and %v", leaseRecords(t, db, c), leaseRecords(t, db, d))
	}

	// The settle's full record delivered again, its acknowledgement lost: it
	// is staged again, and stays while its lease is open; once the lease has
	// retired, the sweep drops it.
	stager.Handle(ctx, full)
	staged := func() bool {
		t.Helper()
		_, ok, err := f.s.ReadStaged(ctx, a, sum(string(body)))
		if err != nil {
			t.Fatal(err)
		}
		return ok
	}
	// A sweep that drops retired leases' records, DropEvery past the last.
	clock = clock.Add(DefaultDropEvery)
	if p.sweep(ctx); !staged() {
		t.Fatal("a record staged again went while its lease was open")
	}
	if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL: `UPDATE tr_lease SET state = 'closed', closed_at = CURRENT_TIMESTAMP(), close_kind = 'auditor',
			             drained_by = 'owner', fence_time = TIMESTAMP_ADD(expiry, INTERVAL 1 SECOND),
			             retire_at = CURRENT_TIMESTAMP()
			       WHERE workspace_id = @w AND lease_id = @l`,
			Params: map[string]any{"w": f.ref.Workspace, "l": f.ref.LeaseID}})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	// The next sweep, before DropEvery has passed, drops nothing; the one
	// at DropEvery drops it.
	clock = clock.Add(DefaultDropEvery - time.Second)
	if p.sweep(ctx); !staged() {
		t.Fatal("a record staged again went before DropEvery had passed since the last drop")
	}
	clock = clock.Add(time.Second)
	if p.sweep(ctx); staged() {
		t.Fatal("a record staged again stayed once its lease retired")
	}
}

// TestADrainLogRefundsWorkIsDoneFromItsHoldsBootBinding: a refund the drain
// log decides, for a hold the heartbeats alone made, has no full record to
// read a boot binding from and none is staged for it: its work carries the
// hold's, so the first sweep publishes its outcome, writes its disposition
// record and marks its pack done, with no alert. A settle the drain log
// decides still waits for its staged full record, and finishes from it.
func TestADrainLogRefundsWorkIsDoneFromItsHoldsBootBinding(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID("drainrefund")[:20], nil)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	f := newRuntimeFixtureOn(t, db)
	a, err := store.NewAuthorizationID(f.ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	b, err := store.NewAuthorizationID(f.ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	rt := f.runtime()
	first := hb(1, a, 1, 10)
	first.Boot = boot
	handleAll(rt, on(t, f.ref, first))
	round(rt)
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	money := []byte(`{}`)
	appendRow := func(term store.DrainTerminal) {
		t.Helper()
		term.Ref, term.Money = f.ref, money
		if got, err := f.s.Append(ctx, term); err != nil || got.Refused != "" {
			t.Fatalf("the front door's append of %s: %+v %v", term.RecordID, got, err)
		}
	}
	// The front door's refund of a, its owner unreachable: no full record.
	appendRow(store.DrainTerminal{AuthorizationID: a, RecordID: "refund-a", Kind: "refund", Estimate: 100,
		Cause: "unreachable"})
	n := int64(0)
	tickAt := func(at time.Time) {
		n++
		handleAll(rt, on(t, f.ref, tick(n, at)))
		round(rt)
	}
	tickAt(row.FenceTime.Time.Add(2 * time.Second)) // the fence tick: S
	tickAt(row.FenceTime.Time.Add(3 * time.Second)) // a's refund applied: its winner, in a pack of its own
	// A settle of b, which the member never saw as a hold, in a later pack.
	body := encoded(map[string]any{"a": b, "boot": []byte("boot-2")})
	appendRow(store.DrainTerminal{AuthorizationID: b, RecordID: "settle-b", Kind: "settle", Charge: 5, Estimate: 100,
		Digest: sum(string(body)), Cause: "past_cutoff"})
	tickAt(row.FenceTime.Time.Add(4 * time.Second)) // b's settle applied
	done := func() map[string]bool {
		t.Helper()
		packs, _, err := f.s.LoadWinners(ctx, f.ref)
		if err != nil {
			t.Fatal(err)
		}
		out := map[string]bool{}
		for _, p := range packs {
			for _, w := range p.Winners {
				out[w.AuthorizationID] = p.WorkDoneAt.Valid
			}
		}
		return out
	}
	won := map[string]store.Winner{}
	packs, _, err := f.s.LoadWinners(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range packs {
		for _, w := range p.Winners {
			won[w.AuthorizationID] = w
		}
	}
	wantA := store.Winner{AuthorizationID: a, Kind: "refund", FromDrain: true, RecordID: "refund-a",
		Work: encoded(Work{V: 1, Estimate: 100, Boot: boot, Money: money, Cause: "unreachable"})}
	wantB := store.Winner{AuthorizationID: b, Kind: "settle", Charge: 5, FromDrain: true, RecordID: "settle-b",
		Work: encoded(Work{V: 1, Estimate: 100, Digest: sum(string(body)), Money: money, Cause: "past_cutoff"})}
	if len(won) != 2 || !reflect.DeepEqual(won[a], wantA) || !reflect.DeepEqual(won[b], wantB) {
		t.Fatalf("the winners %+v, want %+v and %+v", won, wantA, wantB)
	}
	if rows, _, err := f.s.ReadHoldDrainRows(ctx, f.ref, a); err != nil || len(rows) != 1 {
		t.Fatalf("a's drain-log rows: %+v %v", rows, err)
	}

	topic := &fakeTopic{}
	var alerts []string
	p, err := NewPending(PendingConfig{Store: f.s, Records: topic, Every: time.Hour, Limit: 1, Wait: time.Second,
		Alert: func(auth, what string) { alerts = append(alerts, auth+": "+what) }})
	if err != nil {
		t.Fatal(err)
	}
	// The first sweep: the refund's pack is done, nothing staged; the
	// settle's waits for its full record.
	p.sweep(ctx)
	if got := done(); !got[a] || got[b] || len(alerts) != 0 {
		t.Fatalf("after the first sweep: done %v, told %v", got, alerts)
	}
	if !slices.Equal(topic.sent, []string{a + "/outcome"}) {
		t.Fatalf("the outcomes published: %v", topic.sent)
	}
	var refunded OutcomeRecord
	if err := json.Unmarshal(topic.data[0], &refunded); err != nil {
		t.Fatal(err)
	}
	if want := (OutcomeRecord{V: 1, Auth: a, Outcome: "refunded", Boot: boot}); !reflect.DeepEqual(refunded, want) {
		t.Fatalf("the refund's outcome %+v, want %+v", refunded, want)
	}
	disposition, err := json.Marshal(DispositionRecord{V: 1, Auth: a, Outcome: "refunded", Boot: boot})
	if err != nil {
		t.Fatal(err)
	}
	want := store.LeaseRecord{AuthorizationID: a, Kind: "disposition", Ref: f.ref, Outcome: "refunded",
		Cost: spanner.NullInt64{Valid: true}, BootBinding: boot, Body: disposition}
	if got := leaseRecords(t, db, a); len(got) != 1 || !reflect.DeepEqual(got["disposition"], want) {
		t.Fatalf("the refund's records %+v, want %+v", got, want)
	}
	if got := leaseRecords(t, db, b); len(got) != 0 {
		t.Fatalf("the settle's records before its full record was staged: %+v", got)
	}
	// Another sweep, the settle's record still not staged: nothing more.
	p.sweep(ctx)
	if got := done(); got[b] || len(alerts) != 0 || len(topic.sent) != 1 {
		t.Fatalf("after the second sweep: done %v, told %v, published %v", got, alerts, topic.sent)
	}
	// The settle's full record staged: the next sweep finishes it from it.
	stager, err := NewStager(f.s, func(auth, what string) { alerts = append(alerts, auth+": "+what) })
	if err != nil {
		t.Fatal(err)
	}
	stager.Handle(ctx, &fakeStaged{auth: b, kind: settlelog.FullRecord, data: body})
	p.sweep(ctx)
	if got := done(); !got[b] || len(alerts) != 0 {
		t.Fatalf("after the settle's full record was staged: done %v, told %v", got, alerts)
	}
	if !slices.Equal(topic.sent, []string{a + "/outcome", b + "/outcome"}) {
		t.Fatalf("the outcomes published: %v", topic.sent)
	}
	var settled OutcomeRecord
	if err := json.Unmarshal(topic.data[1], &settled); err != nil {
		t.Fatal(err)
	}
	if want := (OutcomeRecord{V: 1, Auth: b, Outcome: "settled", Cost: 5, Boot: []byte("boot-2"),
		Digest: sum(string(body))}); !reflect.DeepEqual(settled, want) {
		t.Fatalf("the settle's outcome %+v, want %+v", settled, want)
	}
	cost := spanner.NullInt64{Int64: 5, Valid: true}
	for _, kind := range []string{"generation", "activity"} {
		want := store.LeaseRecord{AuthorizationID: b, Kind: kind, Ref: f.ref, Outcome: "settled", Cost: cost,
			WinnerDigest: sum(string(body)), BootBinding: []byte("boot-2"), Body: body}
		if got := leaseRecords(t, db, b)[kind]; !reflect.DeepEqual(got, want) {
			t.Fatalf("the settle's %s record %+v, want %+v", kind, got, want)
		}
	}
}

// fakePending is a store whose writes the test sees in order, and can
// fail. Its staged records' bodies are body, or one that states a boot
// binding.
type fakePending struct {
	PendingStore
	events                        *[]string
	staged                        bool
	body                          []byte
	failWrite, failMark, failDrop bool
	failRead, perAuth             bool
	found                         []store.PendingPack
	missing                       map[string]bool
	reads                         []int
	written                       [][]store.LeaseRecord
	retired                       [][]store.StagedKey
}

// ReadStagedBatch answers each key's record, unless staged is unset or its
// authorization is missing, in the order opposite to the keys', since the
// store promises none.
func (f *fakePending) PendingPacks(_ context.Context, after store.PendingPack, _ int) ([]store.PendingPack, error) {
	if after != (store.PendingPack{}) {
		return nil, nil
	}
	return f.found, nil
}

func (f *fakePending) LoadWinners(context.Context, store.LeaseRef) ([]store.Pack, time.Time, error) {
	return nil, time.Time{}, nil
}

func (f *fakePending) ReadStagedBatch(_ context.Context, keys ...store.StagedKey) ([]store.StagedRecord, error) {
	e := "read"
	for _, k := range keys {
		e += " " + k.AuthorizationID
	}
	*f.events = append(*f.events, e)
	f.reads = append(f.reads, len(keys))
	if f.failRead {
		return nil, errors.New("the read failed")
	}
	body := f.body
	if body == nil {
		body = []byte(`{"boot":"Ym9vdC0x"}`)
	}
	var out []store.StagedRecord
	for _, k := range slices.Backward(keys) {
		if f.staged && !f.missing[k.AuthorizationID] {
			b := body
			if f.perAuth {
				b = encoded(map[string]any{"boot": boot, "a": k.AuthorizationID})
			}
			out = append(out, store.StagedRecord{AuthorizationID: k.AuthorizationID, Digest: k.Digest, Body: b})
		}
	}
	return out, nil
}

func (f *fakePending) WriteRecords(_ context.Context, records []store.LeaseRecord) error {
	*f.events = append(*f.events, "write")
	if f.failWrite {
		return errors.New("the write failed")
	}
	f.written = append(f.written, records)
	return nil
}

func (f *fakePending) MarkPackDone(context.Context, store.LeaseRef, int64) (bool, error) {
	*f.events = append(*f.events, "mark")
	if f.failMark {
		return false, errors.New("the mark failed")
	}
	return true, nil
}

func (f *fakePending) DropStaged(_ context.Context, keys ...store.StagedKey) error {
	e := "drop"
	for _, k := range keys {
		e += " " + k.AuthorizationID
	}
	*f.events = append(*f.events, e)
	if f.failDrop {
		return errors.New("the drop failed")
	}
	return nil
}

// RetiredStaged reads the pages of retired, one a call.
func (f *fakePending) RetiredStaged(context.Context, int) ([]store.StagedKey, error) {
	*f.events = append(*f.events, "retired")
	if len(f.retired) == 0 {
		return nil, nil
	}
	page := f.retired[0]
	f.retired = f.retired[1:]
	return page, nil
}

// TestAPacksWorkIsDoneInItsOrder: a settle's and a reap's staged full
// records are read first, for their boot binding; every outcome is then
// published, and only once each is acknowledged are the records written, in
// batches; the pack is marked done after, and its winners' staged records
// dropped after that, in batches too. A step that fails ends the work
// there, and the pack waits for the next sweep, but for the drop, which
// leaves the pack done. A winner whose work cannot be read, or whose boot
// binding no record states, is told.
func TestAPacksWorkIsDoneInItsOrder(t *testing.T) {
	ctx := context.Background()
	pack := store.Pack{CommitVersion: 4, Winners: []store.Winner{
		{AuthorizationID: "a", Kind: "settle", Charge: 40, Work: encoded(Work{V: 1, Digest: sum("a")})},
		{AuthorizationID: "b", Kind: "reap", Charge: 9, Work: encoded(Work{V: 1, Digest: sum("b"), SnapshotSeq: 3})},
		{AuthorizationID: "c", Kind: "release", Work: encoded(Work{V: 1, Boot: boot})}}}
	run := func(change func(*fakePending, *fakeTopic)) (bool, []string, []string, *fakePending, *fakeTopic) {
		var events, alerts []string
		s := &fakePending{events: &events, staged: true}
		topic := &fakeTopic{events: &events, failAuth: map[string]bool{}}
		change(s, topic)
		p, err := NewPending(PendingConfig{Store: s, Records: topic, Every: time.Hour, Limit: 1, Wait: time.Second,
			Alert: func(auth, what string) { alerts = append(alerts, auth+": "+what) }})
		if err != nil {
			t.Fatal(err)
		}
		done, _ := p.Do(ctx, store.LeaseRef{Workspace: "ws", LeaseID: "l"}, pack)
		return done, events, alerts, s, topic
	}
	done, events, alerts, s, topic := run(func(*fakePending, *fakeTopic) {})
	want := []string{"read a b", "publish a", "publish b", "publish c", "write", "mark", "drop a b"}
	if !done || !slices.Equal(events, want) || len(alerts) != 0 {
		t.Fatalf("done %v, %v, told %v; want %v", done, events, alerts, want)
	}
	for i, wantBoot := range [][]byte{[]byte("boot-1"), []byte("boot-1"), boot} {
		var out OutcomeRecord
		if err := json.Unmarshal(topic.data[i], &out); err != nil || !bytes.Equal(out.Boot, wantBoot) {
			t.Fatalf("outcome %d: %+v %v, want the boot binding %q", i, out, err, wantBoot)
		}
	}
	for _, r := range s.written[0] {
		if len(r.BootBinding) == 0 {
			t.Fatalf("a record with no boot binding: %+v", r)
		}
	}
	upToOutcomes := []string{"read a b", "publish a", "publish b", "publish c"}
	for name, c := range map[string]struct {
		change func(*fakePending, *fakeTopic)
		want   []string
		wrote  int
	}{
		"a full record not staged": {func(s *fakePending, _ *fakeTopic) { s.staged = false }, []string{"read a b"}, 0},
		"b's full record not staged": {func(s *fakePending, _ *fakeTopic) { s.missing = map[string]bool{"b": true} },
			[]string{"read a b"}, 0},
		"a read that failed": {func(s *fakePending, _ *fakeTopic) { s.failRead = true }, []string{"read a b"}, 0},
		"a's outcome not acknowledged": {func(_ *fakePending, tp *fakeTopic) { tp.failAuth["a"] = true },
			upToOutcomes, 0},
		"b's outcome not acknowledged": {func(_ *fakePending, tp *fakeTopic) { tp.failAuth["b"] = true },
			upToOutcomes, 0},
		"c's outcome not acknowledged": {func(_ *fakePending, tp *fakeTopic) { tp.failAuth["c"] = true },
			upToOutcomes, 0},
		"a write that failed": {func(s *fakePending, _ *fakeTopic) { s.failWrite = true },
			append(slices.Clone(upToOutcomes), "write"), 0},
		"a mark that failed": {func(s *fakePending, _ *fakeTopic) { s.failMark = true },
			append(slices.Clone(upToOutcomes), "write", "mark"), 1},
	} {
		done, events, _, s, _ := run(c.change)
		if done || !slices.Equal(events, c.want) || len(s.written) != c.wrote {
			t.Fatalf("%s: done %v, %v, %d batches written; want %v and %d", name, done, events, len(s.written), c.want,
				c.wrote)
		}
	}
	if done, events, _, _, _ := run(func(s *fakePending, _ *fakeTopic) { s.failDrop = true }); !done ||
		!slices.Equal(events, want) {
		t.Fatalf("a drop that failed: done %v, %v; want %v", done, events, want)
	}
	// Full records that state no boot binding are told, and hold up nothing:
	// every winner's records are written, theirs without one.
	done, events, alerts, s, _ = run(func(s *fakePending, _ *fakeTopic) { s.body = []byte("not json") })
	if told := []string{"a: " + AlertNoBootBinding, "b: " + AlertNoBootBinding}; !done || !slices.Equal(events, want) ||
		!slices.Equal(alerts, told) {
		t.Fatalf("full records that state no boot binding: done %v, %v, told %v", done, events, alerts)
	}
	for _, r := range s.written[0] {
		if stated := r.AuthorizationID == "c"; (len(r.BootBinding) > 0) != stated {
			t.Fatalf("%s's record has the boot binding %q", r.AuthorizationID, r.BootBinding)
		}
	}

	// The records go in batches each within its bounds.
	saved := recordBatch
	recordBatch.bytes, recordBatch.rows = 40, 3
	done, _, _, s, _ = run(func(s *fakePending, _ *fakeTopic) {
		s.body = []byte(`{"boot":"Ym9vdC0x","pad":"0123456789"}`)
	})
	recordBatch = saved
	var sizes []int
	n := 0
	for _, batch := range s.written {
		size := 0
		for _, r := range batch {
			size += len(r.Body)
		}
		if len(batch) > 3 || (len(batch) > 1 && size > 40) {
			t.Fatalf("a batch of %d records, %d bytes", len(batch), size)
		}
		sizes = append(sizes, len(batch))
		n += len(batch)
	}
	if !done || n != 5 || len(s.written) < 2 {
		t.Fatalf("the batches: %v, done %v", sizes, done)
	}
	// Small records the byte bound would take all at once go a row bound's
	// worth at a time; the staged records too.
	recordBatch.rows, stagedBatch = 2, 1
	done, events, _, s, _ = run(func(*fakePending, *fakeTopic) {})
	recordBatch, stagedBatch = saved, store.MaxDropStaged
	sizes = nil
	for _, batch := range s.written {
		sizes = append(sizes, len(batch))
	}
	if !done || !slices.Equal(sizes, []int{2, 2, 1}) || !slices.Equal(events[len(events)-2:], []string{"drop a", "drop b"}) {
		t.Fatalf("batches of two rows: %v, done %v, then %v", sizes, done, events)
	}

	pack.Winners = append(pack.Winners, store.Winner{AuthorizationID: "d", Kind: "settle",
		Work: encoded(map[string]any{"v": 2, "digest": sum("d")})})
	if done, events, alerts, _, _ := run(func(*fakePending, *fakeTopic) {}); done || len(events) != 0 ||
		!slices.Equal(alerts, []string{"d: " + AlertUnreadableWork}) {
		t.Fatalf("a winner whose work cannot be read: done %v, %v, told %v", done, events, alerts)
	}
	pack.Winners[3].Work = encoded(Work{V: 1})
	if done, _, alerts, _, _ := run(func(*fakePending, *fakeTopic) {}); done || !slices.Equal(alerts, []string{"d: " + AlertUnreadableWork}) {
		t.Fatalf("a settle with no digest: done %v, told %v", done, alerts)
	}
	pack.WorkDoneAt = spanner.NullTime{Time: start, Valid: true}
	if done, events, _, _, _ := run(func(*fakePending, *fakeTopic) {}); !done || len(events) != 0 {
		t.Fatalf("a pack done already: %v %v", done, events)
	}
}

// TestPendingDoSkipsACompletedPack checks that Pending.Do refuses to work a
// pack whose work_done_at is already set even when its winners are valid.
func TestPendingDoSkipsACompletedPack(t *testing.T) {
	ctx := context.Background()
	pack := store.Pack{
		CommitVersion: 4,
		WorkDoneAt:    spanner.NullTime{Time: start, Valid: true},
		Winners: []store.Winner{
			{AuthorizationID: "a", Kind: "settle", Charge: 40, Work: encoded(Work{V: 1, Digest: sum("a")})},
		},
	}
	var events []string
	s := &fakePending{events: &events, staged: true}
	topic := &fakeTopic{events: &events, failAuth: map[string]bool{}}
	p, err := NewPending(PendingConfig{
		Store: s, Records: topic, Every: time.Hour, Limit: 1, Wait: time.Second,
		Alert: func(auth, what string) { t.Errorf("unexpected alert %s: %s", auth, what) },
	})
	if err != nil {
		t.Fatal(err)
	}
	done, err := p.Do(ctx, store.LeaseRef{Workspace: "ws", LeaseID: "l"}, pack)
	if len(events) != 0 {
		t.Fatalf("completed pack was worked again: %v", events)
	}
	if !done || err != nil {
		t.Fatalf("completed pack: done=%v err=%v", done, err)
	}
}

// TestTheSweepDropsWhatRetiredLeasesStaged: after the packs' work, the
// sweep drops the staged records of leases that have retired, a page at a
// time, until a page is short or a drop fails.
func TestTheSweepDropsWhatRetiredLeasesStaged(t *testing.T) {
	ctx := context.Background()
	saved := stagedBatch
	stagedBatch = 2
	defer func() { stagedBatch = saved }()
	keys := func(auths ...string) []store.StagedKey {
		var out []store.StagedKey
		for _, a := range auths {
			out = append(out, store.StagedKey{AuthorizationID: a, Digest: sum(a)})
		}
		return out
	}
	for name, c := range map[string]struct {
		retired  [][]store.StagedKey
		failDrop bool
		want     []string
	}{
		"none":               {nil, false, []string{"retired", "drop"}},
		"pages":              {[][]store.StagedKey{keys("a", "b"), keys("c")}, false, []string{"retired", "drop a b", "retired", "drop c"}},
		"full pages":         {[][]store.StagedKey{keys("a", "b"), keys("c", "d")}, false, []string{"retired", "drop a b", "retired", "drop c d", "retired", "drop"}},
		"a drop that failed": {[][]store.StagedKey{keys("a", "b"), keys("c")}, true, []string{"retired", "drop a b"}},
	} {
		var events []string
		s := &fakePending{events: &events, retired: c.retired, failDrop: c.failDrop}
		p, err := NewPending(PendingConfig{Store: s, Records: &fakeTopic{}, Every: time.Hour, Limit: 1, Wait: time.Second,
			Alert: func(string, string) {}})
		if err != nil {
			t.Fatal(err)
		}
		p.dropRetired(ctx)
		if !slices.Equal(events, c.want) {
			t.Fatalf("%s: %v, want %v", name, events, c.want)
		}
	}
}

// droppings is a pending store with no pack pending, which counts the
// sweeps' reads of retired leases' staged records.
type droppings struct {
	PendingStore
	retired int
	fail    bool
}

func (d *droppings) PendingPacks(context.Context, store.PendingPack, int) ([]store.PendingPack, error) {
	return nil, nil
}

func (d *droppings) RetiredStaged(context.Context, int) ([]store.StagedKey, error) {
	d.retired++
	if d.fail {
		return nil, errors.New("the scan failed")
	}
	return nil, nil
}

func (d *droppings) DropStaged(context.Context, ...store.StagedKey) error { return nil }

// TestTheSweepDropsRetiredRecordsEveryDropEvery: the first sweep drops
// what retired leases staged, and a later one only once DropEvery, a
// minute by default, has passed by the sweep's clock since the last drop
// began, though that drop failed; a clock that went back drops at once.
func TestTheSweepDropsRetiredRecordsEveryDropEvery(t *testing.T) {
	ctx := context.Background()
	if DefaultDropEvery != time.Minute {
		t.Fatalf("the default drop interval %v, want a minute", DefaultDropEvery)
	}
	for _, every := range []time.Duration{0, 10 * time.Second} {
		want := every
		if want == 0 {
			want = DefaultDropEvery
		}
		clock := start
		d := &droppings{}
		p, err := NewPending(PendingConfig{Store: d, Records: &fakeTopic{}, Every: time.Second, Limit: 1,
			Wait: time.Second, Alert: func(string, string) {}, Clock: func() time.Time { return clock },
			DropEvery: every})
		if err != nil {
			t.Fatal(err)
		}
		for _, step := range []struct {
			at    time.Duration
			drops int
			fail  bool
		}{
			{0, 1, false},
			{time.Second, 1, false},
			{want / 2, 1, false},
			{want - time.Nanosecond, 1, false},
			{want, 2, true}, // the drop fails
			{want + time.Second, 2, false},
			{2*want - time.Nanosecond, 2, false},
			{2 * want, 3, false},
			{5 * want, 4, false},
			{5*want + time.Second, 4, false},
			{want, 5, false}, // the clock went back
			{want + time.Second, 5, false},
		} {
			clock = start.Add(step.at)
			d.fail = step.fail
			p.sweep(ctx)
			if d.retired != step.drops {
				t.Fatalf("every %v: at %v, %d drops, want %d", every, step.at, d.retired, step.drops)
			}
		}
	}
	if _, err := NewPending(PendingConfig{Store: &droppings{}, Records: &fakeTopic{}, Every: time.Second, Limit: 1,
		Wait: time.Second, Alert: func(string, string) {}, DropEvery: -time.Second}); err == nil {
		t.Fatal("a negative drop interval is taken")
	}
}

// TestTheStagerStagesFullRecords: a full record is staged under its
// authorization and digest with its lease, and acknowledged; an outcome is
// acknowledged and not staged; a message no retry stages is told and
// acknowledged; a read or a write that fails asks for it again.
func TestTheStagerStagesFullRecords(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	a, err := store.NewAuthorizationID(f.ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	var alerts []string
	stager, err := NewStager(f.store, func(auth, what string) { alerts = append(alerts, what) })
	if err != nil {
		t.Fatal(err)
	}
	full := &fakeStaged{auth: a, kind: settlelog.FullRecord, data: []byte("the record")}
	stager.Handle(ctx, full)
	got, ok, err := f.s.ReadStaged(ctx, a, sum("the record"))
	if err != nil || !ok || full.acked != 1 || full.nacked != 0 {
		t.Fatalf("the full record: staged %v %v, acknowledged %d, again %d", ok, err, full.acked, full.nacked)
	}
	if want := (store.StagedRecord{AuthorizationID: a, Digest: sum("the record"), Ref: f.ref, Body: []byte("the record"),
		MessageID: "msg-" + a, PublishTime: start}); !reflect.DeepEqual(got, want) {
		t.Fatalf("staged %+v, want %+v", got, want)
	}
	outcome := &fakeStaged{auth: a, kind: settlelog.Outcome, data: []byte("an outcome")}
	stager.Handle(ctx, outcome)
	if _, ok, _ := f.s.ReadStaged(ctx, a, sum("an outcome")); ok || outcome.acked != 1 {
		t.Fatalf("an outcome: staged %v, acknowledged %d", ok, outcome.acked)
	}
	gone, err := store.NewAuthorizationID(store.NewLeaseID())
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct {
		m    *fakeStaged
		want string
	}{{&fakeStaged{auth: a, kind: "settle", data: []byte("x")}, AlertUnknownRecordKind},
		{&fakeStaged{auth: "gwa-not-a-lease", kind: settlelog.FullRecord, data: []byte("x")}, AlertNoLeaseAuth},
		{&fakeStaged{auth: gone, kind: settlelog.FullRecord, data: []byte("x")}, AlertFullRecordNoLease},
		{&fakeStaged{auth: a, kind: settlelog.FullRecord}, AlertNoLeaseAuth}} {
		alerts = nil
		stager.Handle(ctx, c.m)
		if c.m.acked != 1 || !slices.Equal(alerts, []string{c.want}) {
			t.Fatalf("%+v: acknowledged %d, told %v, want %q", c.m, c.m.acked, alerts, c.want)
		}
	}
	f.store.failFind = 1
	again := &fakeStaged{auth: a, kind: settlelog.FullRecord, data: []byte("again")}
	stager.Handle(ctx, again)
	if again.acked != 0 || again.nacked != 1 {
		t.Fatalf("a read that failed: acknowledged %d, again %d", again.acked, again.nacked)
	}
	f.store.failStage = 1
	stager.Handle(ctx, again)
	if again.acked != 0 || again.nacked != 2 {
		t.Fatalf("a write that failed: acknowledged %d, again %d", again.acked, again.nacked)
	}
	stager.Handle(ctx, again)
	if again.acked != 1 {
		t.Fatalf("staged at last: acknowledged %d", again.acked)
	}
	// Once the lease has retired, a record is acknowledged, staged for no
	// one and told to no one: a redelivery, or a copy no winner names.
	if _, err := f.db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{SQL: `UPDATE tr_lease SET retire_at = CURRENT_TIMESTAMP()
		       WHERE workspace_id = @w AND lease_id = @l`, Params: map[string]any{"w": f.ref.Workspace, "l": f.ref.LeaseID}})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	alerts = nil
	late := &fakeStaged{auth: a, kind: settlelog.FullRecord, data: []byte("late")}
	stager.Handle(ctx, late)
	if _, ok, err := f.s.ReadStaged(ctx, a, sum("late")); ok || err != nil || late.acked != 1 || late.nacked != 0 ||
		len(alerts) != 0 {
		t.Fatalf("a record for a lease retired: staged %v %v, acknowledged %d, again %d, told %v", ok, err, late.acked,
			late.nacked, alerts)
	}
	// A lease's row that goes between the stager finding it and staging,
	// seven days after it retired, is told and acknowledged, as one never
	// found.
	f.store.staging, f.store.staged = make(chan struct{}, 1), make(chan struct{})
	vanished := &fakeStaged{auth: a, kind: settlelog.FullRecord, data: []byte("gone")}
	alerts = nil
	handled := make(chan struct{})
	go func() {
		defer close(handled)
		stager.Handle(ctx, vanished)
	}()
	<-f.store.staging
	if _, err := f.db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{SQL: `DELETE FROM tr_lease WHERE workspace_id = @w AND lease_id = @l`,
			Params: map[string]any{"w": f.ref.Workspace, "l": f.ref.LeaseID}})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	close(f.store.staged)
	<-handled
	if _, ok, err := f.s.ReadStaged(ctx, a, sum("gone")); ok || err != nil || vanished.acked != 1 || vanished.nacked != 0 ||
		!slices.Equal(alerts, []string{AlertFullRecordNoLease}) {
		t.Fatalf("a record whose lease went while it was staged: staged %v %v, acknowledged %d, again %d, told %v", ok,
			err, vanished.acked, vanished.nacked, alerts)
	}
}

// TestAPackPendingTooLongIsTold: a pack whose work is still not done
// longer than Overdue after the sweep first saw it is told of once, at the
// first sweep past that, and again an hour after; once its work is done, it is
// forgotten.
func TestAPackPendingTooLongIsTold(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID("overdue")[:20], nil)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	f := newRuntimeFixtureOn(t, db)
	a, err := store.NewAuthorizationID(f.ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	rt := f.runtime()
	body := encoded(map[string]any{"a": a, "boot": boot})
	settled2 := settle(2, a, 40, 0)
	settled2.Digest = sum(string(body))
	handleAll(rt, on(t, f.ref, hb(1, a, 1, 10)), on(t, f.ref, settled2))
	round(rt)
	clock := start
	var alerts []string
	p, err := NewPending(PendingConfig{Store: f.s, Records: &fakeTopic{}, Every: time.Hour, Limit: 1, Wait: time.Second,
		Overdue: 10 * time.Minute, Clock: func() time.Time { return clock },
		Alert: func(subject, what string) { alerts = append(alerts, subject+": "+what) }})
	if err != nil {
		t.Fatal(err)
	}
	key := fmt.Sprintf("%s/%s@%d", f.ref.Workspace, f.ref.LeaseID, 1)
	p.sweep(ctx) // first seen
	clock = start.Add(10 * time.Minute)
	p.sweep(ctx) // exactly the allowance: not past it
	if len(alerts) != 0 {
		t.Fatalf("told within the allowance: %v", alerts)
	}
	clock = start.Add(10*time.Minute + time.Second)
	p.sweep(ctx)
	p.sweep(ctx)
	if want := []string{key + ": " + AlertPendingWorkOverdue}; !slices.Equal(alerts, want) {
		t.Fatalf("told %v, want %v once", alerts, want)
	}
	for _, c := range []struct {
		after time.Duration
		told  int
	}{{time.Hour - time.Second, 1}, {time.Hour, 2}, {2*time.Hour - time.Second, 2}, {2 * time.Hour, 3}} {
		clock = start.Add(10*time.Minute + time.Second + c.after)
		p.sweep(ctx)
		if len(alerts) != c.told || alerts[c.told-1] != alerts[0] {
			t.Fatalf("%v after it was told: told %v, want %d", c.after, alerts, c.told)
		}
	}
	stager, err := NewStager(f.s, func(string, string) {})
	if err != nil {
		t.Fatal(err)
	}
	stager.Handle(ctx, &fakeStaged{auth: a, kind: settlelog.FullRecord, data: body})
	p.sweep(ctx) // the work done
	p.sweep(ctx) // the pack gone from the pending ones: forgotten
	if len(p.firstSaw) != 0 || len(p.told) != 0 || len(alerts) != 3 {
		t.Fatalf("after the work was done: first saw %v, told %v, alerts %v", p.firstSaw, p.told, alerts)
	}
}

// failingPacks is a pending store whose read of the packs fails while
// fail is set.
type failingPacks struct {
	PendingStore
	mu   sync.Mutex
	fail bool
}

func (f *failingPacks) PendingPacks(ctx context.Context, after store.PendingPack, limit int) ([]store.PendingPack, error) {
	f.mu.Lock()
	fail := f.fail
	f.mu.Unlock()
	if fail {
		return nil, errors.New("a failure the test injected")
	}
	return f.PendingStore.PendingPacks(ctx, after, limit)
}

// pendingFixture is a lease with one or more packs whose work is not done,
// each a settle whose full record is not staged, on a database of its own.
func pendingFixture(t *testing.T, settles int) *runtimeFixture {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID("pending")[:20], nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	f := newRuntimeFixtureOn(t, db)
	rt := f.runtime()
	for i := range settles {
		a, err := store.NewAuthorizationID(f.ref.LeaseID)
		if err != nil {
			t.Fatal(err)
		}
		seq := int64(2*i + 1)
		settled := settle(seq+1, a, 40, 0)
		settled.Digest = sum(a)
		handleAll(rt, on(t, f.ref, hb(seq, a, 1, 10)), on(t, f.ref, settled))
		round(rt) // a commit, so a pack, per settle
	}
	return f
}

// TestAPackPendingTooLongIsToldThoughASweepFailed: a sweep whose read of
// the packs fails forgets nothing: a pack first seen before it is still
// told of at the allowance from then, and one told of is not told of
// again after such a sweep.
func TestAPackPendingTooLongIsToldThoughASweepFailed(t *testing.T) {
	f := pendingFixture(t, 1)
	ctx := context.Background()
	clock := start
	st := &failingPacks{PendingStore: f.s}
	var alerts []string
	p, err := NewPending(PendingConfig{Store: st, Records: &fakeTopic{}, Every: time.Hour, Limit: 1, Wait: time.Second,
		Overdue: 10 * time.Minute, Clock: func() time.Time { return clock },
		Alert: func(subject, what string) { alerts = append(alerts, what) }})
	if err != nil {
		t.Fatal(err)
	}
	p.sweep(ctx) // first seen
	st.fail = true
	clock = start.Add(9 * time.Minute)
	p.sweep(ctx) // fails: forgets nothing
	st.fail = false
	clock = start.Add(11 * time.Minute)
	p.sweep(ctx)
	if !slices.Equal(alerts, []string{AlertPendingWorkOverdue}) {
		t.Fatalf("told %v after a sweep that failed", alerts)
	}
	st.fail = true
	clock = start.Add(12 * time.Minute)
	p.sweep(ctx)
	st.fail = false
	clock = start.Add(13 * time.Minute)
	p.sweep(ctx)
	if len(alerts) != 1 {
		t.Fatalf("told %v: again after a sweep that failed", alerts)
	}
}

// TestAPackIsFirstSeenWhenItsPageIsRead: a pack on a later page of a sweep
// is first seen when that page is read, not when the sweep began, so a
// sweep whose earlier pages took long does not make it overdue at once.
func TestAPackIsFirstSeenWhenItsPageIsRead(t *testing.T) {
	f := pendingFixture(t, 2)
	ctx := context.Background()
	// The clock as the sweeps read it: the first sweep's first page at
	// start, its second eleven minutes later (and its empty last page, and
	// its look at when it last dropped retired leases' records); the
	// second sweep a second after that.
	reads := []time.Duration{0, 11 * time.Minute, 11 * time.Minute, 11 * time.Minute}
	calls := 0
	clock := func() time.Time {
		calls++
		if calls <= len(reads) {
			return start.Add(reads[calls-1])
		}
		return start.Add(11*time.Minute + time.Second)
	}
	var alerts []string
	p, err := NewPending(PendingConfig{Store: f.s, Records: &fakeTopic{}, Every: time.Hour, Limit: 1, Wait: time.Second,
		Overdue: 10 * time.Minute, Clock: clock, Alert: func(subject, what string) { alerts = append(alerts, subject) }})
	if err != nil {
		t.Fatal(err)
	}
	p.sweep(ctx)
	if calls != 4 || len(alerts) != 0 {
		t.Fatalf("the first sweep read the clock %d times and told %v", calls, alerts)
	}
	p.sweep(ctx)
	if want := []string{fmt.Sprintf("%s/%s@%d", f.ref.Workspace, f.ref.LeaseID, 1)}; !slices.Equal(alerts, want) {
		t.Fatalf("told %v, want the first pack alone, %v", alerts, want)
	}
}

// TestARefundsBootBinding: a refund's records state the boot its work does,
// else the one its money fields do, as the control plane and the edge write
// it; one with neither holds up no other winner, and is told, once its records
// are written and before its pack is done, and only once if that fails.
func TestARefundsBootBinding(t *testing.T) {
	money := func(m string) []byte { return encoded(Work{V: 1, Money: []byte(m), Cause: "unreachable"}) }
	stated := `{"boot":"Ym9vdC1k","charge":0,"estimate":100}`
	pack := store.Pack{CommitVersion: 4, Winners: []store.Winner{
		{AuthorizationID: "work", Kind: "refund", FromDrain: true,
			Work: encoded(Work{V: 1, Boot: boot, Money: []byte(stated)})},
		{AuthorizationID: "money", Kind: "refund", FromDrain: true, Work: money(stated)},
		{AuthorizationID: "neither", Kind: "refund", FromDrain: true, Work: money(`{"charge":0,"estimate":100}`)},
		{AuthorizationID: "empty", Kind: "refund", FromDrain: true, Work: money(`{"boot":"","charge":0}`)},
		{AuthorizationID: "unreadable", Kind: "refund", FromDrain: true, Work: money(`{"boot":7}`)},
		{AuthorizationID: "release", Kind: "release", Work: encoded(Work{V: 1, Boot: boot})}}}
	want := map[string][]byte{"work": boot, "money": []byte("boot-d"), "release": boot}
	var events, alerts []string
	s := &fakePending{events: &events, staged: true, failWrite: true}
	topic := &fakeTopic{events: &events, failAuth: map[string]bool{}}
	p, err := NewPending(PendingConfig{Store: s, Records: topic, Every: time.Hour, Limit: 1, Wait: time.Second,
		Alert: func(auth, what string) {
			alerts, events = append(alerts, auth+": "+what), append(events, "alert")
		}})
	if err != nil {
		t.Fatal(err)
	}
	do := func() bool {
		events, topic.data, s.written = nil, nil, nil
		done, _ := p.Do(context.Background(), store.LeaseRef{Workspace: "ws", LeaseID: "l"}, pack)
		return done
	}
	if do() || len(alerts) != 0 {
		t.Fatalf("a write that failed: told %v", alerts)
	}
	s.failWrite, s.failMark = false, true
	told := []string{"neither: " + AlertNoBootBinding, "empty: " + AlertNoBootBinding, "unreadable: " + AlertNoBootBinding}
	if do() || !slices.Equal(alerts, told) || !slices.Equal(events[len(events)-5:],
		[]string{"write", "alert", "alert", "alert", "mark"}) {
		t.Fatalf("a mark that failed: told %v, want %v; %v", alerts, told, events)
	}
	s.failMark = false
	if !do() || !slices.Equal(alerts, told) {
		t.Fatalf("told %v, want %v once", alerts, told)
	}
	// A pack that is done is not kept.
	bound := store.Pack{CommitVersion: 5, Winners: []store.Winner{pack.Winners[0], pack.Winners[1]}}
	if done, _ := p.Do(context.Background(), store.LeaseRef{Workspace: "ws", LeaseID: "l"}, bound); !done {
		t.Fatal("a bound pack not done")
	}
	if _, kept := p.under.Load(packKey(store.LeaseRef{Workspace: "ws", LeaseID: "l"}, 5)); kept {
		t.Fatal("a pack that is done is kept")
	}
	// A sweep forgets the packs it no longer finds, and only those.
	if s.failMark = true; do() {
		t.Fatal("done with a mark that failed")
	}
	alerts = slices.Clone(told)
	for _, found := range []bool{true, false} {
		s.found = nil
		if found {
			s.found = []store.PendingPack{{Ref: store.LeaseRef{Workspace: "ws", LeaseID: "l"}, CommitVersion: 4}}
		}
		p.sweepPacks(context.Background())
		want := told
		if !found {
			want = slices.Concat(told, told)
		}
		if do() || !slices.Equal(alerts, want) {
			t.Fatalf("a sweep that found the pack %v: told %v, want %v", found, alerts, want)
		}
	}
	if s.failMark = false; !do() {
		t.Fatal("not done")
	}
	if len(topic.data) != len(pack.Winners) || len(s.written) != 1 || len(s.written[0]) != len(pack.Winners) {
		t.Fatalf("published %d, wrote %d batches", len(topic.data), len(s.written))
	}
	for i, w := range pack.Winners {
		var out OutcomeRecord
		var body DispositionRecord
		if err := json.Unmarshal(topic.data[i], &out); err != nil || !bytes.Equal(out.Boot, want[w.AuthorizationID]) {
			t.Fatalf("%s: the outcome %+v %v, want the boot binding %q", w.AuthorizationID, out, err,
				want[w.AuthorizationID])
		}
		r := s.written[0][i]
		if err := json.Unmarshal(r.Body, &body); err != nil || r.AuthorizationID != w.AuthorizationID ||
			!bytes.Equal(body.Boot, want[w.AuthorizationID]) || !bytes.Equal(r.BootBinding, want[w.AuthorizationID]) ||
			(len(r.BootBinding) == 0 && r.BootBinding != nil) { // Spanner's NULL, not its empty bytes.
			t.Fatalf("%s: the record %+v, want the boot binding %q", w.AuthorizationID, r, want[w.AuthorizationID])
		}
	}
}

// TestAReapsWorkReadsNoBootBindingFromABasis: a pack of one reap winner
// whose staged full record states no boot binding is told, and its outcome
// and its records state none, whatever the record's basis, the gateway's,
// contains.
func TestAReapsWorkReadsNoBootBindingFromABasis(t *testing.T) {
	ctx := context.Background()
	pack := store.Pack{CommitVersion: 4, Winners: []store.Winner{
		{AuthorizationID: "b", Kind: "reap", Charge: 9, Work: encoded(Work{V: 1, Digest: sum("b"), SnapshotSeq: 3})}}}
	var events, alerts []string
	s := &fakePending{events: &events, staged: true,
		body: []byte(`{"v":1,"a":"b","basis":"eyJib290IjoiWW05dmRDMHkifQ=="}`)}
	topic := &fakeTopic{events: &events, failAuth: map[string]bool{}}
	p, err := NewPending(PendingConfig{Store: s, Records: topic, Every: time.Hour, Limit: 1, Wait: time.Second,
		Alert: func(auth, what string) { alerts = append(alerts, auth+": "+what) }})
	if err != nil {
		t.Fatal(err)
	}
	done, _ := p.Do(ctx, store.LeaseRef{Workspace: "ws", LeaseID: "l"}, pack)
	if !done || !slices.Equal(events, []string{"read b", "publish b", "write", "mark", "drop b"}) ||
		!slices.Equal(alerts, []string{"b: " + AlertNoBootBinding}) || len(s.written) != 1 || len(topic.data) != 1 {
		t.Fatalf("a reap whose record states no boot binding: done %v, %v, told %v, wrote %d, published %d", done, events,
			alerts, len(s.written), len(topic.data))
	}
	var out OutcomeRecord
	if err := json.Unmarshal(topic.data[0], &out); err != nil || len(out.Boot) != 0 {
		t.Fatalf("the outcome %+v %v, want no boot binding", out, err)
	}
	for _, r := range s.written[0] {
		if len(r.BootBinding) != 0 {
			t.Fatalf("a record took the boot binding %q from the basis", r.BootBinding)
		}
	}
}

// widePack is a pack of n settles, w0 to w(n-1), and two releases.
func widePack(n int) store.Pack {
	pack := store.Pack{CommitVersion: 7}
	for i := range n {
		a := fmt.Sprintf("w%d", i)
		pack.Winners = append(pack.Winners, store.Winner{AuthorizationID: a, Kind: "settle", Charge: 4,
			Work: encoded(Work{V: 1, Digest: sum(a)})})
	}
	for _, a := range []string{"r0", "r1"} {
		pack.Winners = append(pack.Winners, store.Winner{AuthorizationID: a, Kind: "release",
			Work: encoded(Work{V: 1, Boot: boot})})
	}
	return pack
}

// TestAPacksStagedRecordsAreReadInFewCalls: a pack's staged full records
// are read readBatch at a time, not one a winner, and each winner's records
// carry its own staged record, in whatever order the store answers; once a
// read finds one not staged, no more are read and nothing is published.
func TestAPacksStagedRecordsAreReadInFewCalls(t *testing.T) {
	ctx := context.Background()
	const n = 200
	run := func(change func(*fakePending)) (bool, *fakePending, *fakeTopic) {
		var events []string
		s := &fakePending{events: &events, staged: true, perAuth: true}
		change(s)
		topic := &fakeTopic{failAuth: map[string]bool{}}
		p, err := NewPending(PendingConfig{Store: s, Records: topic, Every: time.Hour, Limit: 1, Wait: time.Second,
			Alert: func(auth, what string) { t.Errorf("told %s: %s", auth, what) }})
		if err != nil {
			t.Fatal(err)
		}
		done, _ := p.Do(ctx, store.LeaseRef{Workspace: "ws", LeaseID: "l"}, widePack(n))
		return done, s, topic
	}
	done, s, topic := run(func(*fakePending) {})
	if !done || !slices.Equal(s.reads, []int{n}) || len(topic.sent) != n+2 {
		t.Fatalf("done %v, reads of %v keys, %d published; want one read of %d keys", done, s.reads, len(topic.sent), n)
	}
	records := 0
	for _, batch := range s.written {
		for _, r := range batch {
			records++
			if r.Kind == "disposition" {
				continue
			}
			var full struct {
				A string `json:"a"`
			}
			if err := json.Unmarshal(r.Body, &full); err != nil || full.A != r.AuthorizationID ||
				!bytes.Equal(r.WinnerDigest, sum(r.AuthorizationID)) {
				t.Fatalf("%s's %s record carries %q's staged record (%v)", r.AuthorizationID, r.Kind, full.A, err)
			}
		}
	}
	if records != 2*n+2 {
		t.Fatalf("%d records written, want %d", records, 2*n+2)
	}

	saved := readBatch
	defer func() { readBatch = saved }()
	readBatch = 64
	if done, s, _ := run(func(*fakePending) {}); !done || !slices.Equal(s.reads, []int{64, 64, 64, 8}) {
		t.Fatalf("readBatch 64: done %v, reads of %v keys", done, s.reads)
	}
	// w70 is the second read's: no third, and nothing published or written.
	if done, s, topic := run(func(s *fakePending) { s.missing = map[string]bool{"w70": true} }); done ||
		!slices.Equal(s.reads, []int{64, 64}) || len(topic.sent) != 0 || len(s.written) != 0 {
		t.Fatalf("w70 not staged: done %v, reads of %v keys, %d published, %d written", done, s.reads,
			len(topic.sent), len(s.written))
	}
}

// sweepStore is a pending store of leases' packs, each of winners settles
// (one when 0), whose every call takes latency, and whose marks the test
// watches: how many are under way at once, of all leases and of each, and
// in what order they come. The first marks wait until want are under way
// or two seconds have passed, so a sweep that works fewer leases at once
// than it should is seen to, and every mark is held a little after.
type sweepStore struct {
	PendingStore
	rows       []store.PendingPack
	want       int
	winners    int
	latency    time.Duration
	failPage   int // the PendingPacks call, counted from 1, that fails; 0 is none
	unreadable bool

	mu      sync.Mutex
	pages   int
	reads   int
	loads   map[store.LeaseRef]int
	under   int
	peak    int
	underOf map[store.LeaseRef]int
	overlap bool
	marked  []store.PendingPack
	gate    chan struct{}
	opened  sync.Once
	timer   *time.Timer
}

func newSweepStore(leases, packs, want int) *sweepStore {
	s := &sweepStore{want: want, loads: map[store.LeaseRef]int{}, underOf: map[store.LeaseRef]int{},
		gate: make(chan struct{})}
	for l := range leases {
		ref := store.LeaseRef{Workspace: "ws", LeaseID: fmt.Sprintf("lease-%02d", l)}
		for v := 1; v <= packs; v++ {
			s.rows = append(s.rows, store.PendingPack{Ref: ref, CommitVersion: int64(v)})
		}
	}
	return s
}

// keyAfter is whether a comes after b in the packs' key order.
func keyAfter(a, b store.PendingPack) bool {
	if a.Ref.Workspace != b.Ref.Workspace {
		return a.Ref.Workspace > b.Ref.Workspace
	}
	if a.Ref.LeaseID != b.Ref.LeaseID {
		return a.Ref.LeaseID > b.Ref.LeaseID
	}
	return a.CommitVersion > b.CommitVersion
}

func (s *sweepStore) PendingPacks(_ context.Context, after store.PendingPack, limit int) ([]store.PendingPack, error) {
	time.Sleep(s.latency)
	s.mu.Lock()
	defer s.mu.Unlock()
	s.pages++
	if s.pages == s.failPage {
		return nil, errors.New("a failure the test injected")
	}
	var page []store.PendingPack
	for _, r := range s.rows {
		if keyAfter(r, after) && len(page) < limit {
			page = append(page, r)
		}
	}
	return page, nil
}

func (s *sweepStore) LoadWinners(_ context.Context, ref store.LeaseRef) ([]store.Pack, time.Time, error) {
	time.Sleep(s.latency)
	s.mu.Lock()
	s.loads[ref]++
	s.mu.Unlock()
	var packs []store.Pack
	for _, r := range s.rows {
		if r.Ref != ref {
			continue
		}
		pack := store.Pack{CommitVersion: r.CommitVersion}
		for i := range max(s.winners, 1) {
			a := fmt.Sprintf("%s/%d/%d", ref.LeaseID, r.CommitVersion, i)
			work := encoded(Work{V: 1, Digest: sum(a)})
			if s.unreadable {
				work = []byte("not json")
			}
			pack.Winners = append(pack.Winners, store.Winner{AuthorizationID: a, Kind: "settle", Charge: 4, Work: work})
		}
		packs = append(packs, pack)
	}
	return packs, time.Time{}, nil
}

func (s *sweepStore) ReadStagedBatch(_ context.Context, keys ...store.StagedKey) ([]store.StagedRecord, error) {
	time.Sleep(s.latency)
	s.mu.Lock()
	s.reads++
	s.mu.Unlock()
	out := make([]store.StagedRecord, 0, len(keys))
	for _, k := range keys {
		out = append(out, store.StagedRecord{AuthorizationID: k.AuthorizationID, Digest: k.Digest,
			Body: []byte(`{"boot":"Ym9vdC0x"}`)})
	}
	return out, nil
}

func (s *sweepStore) WriteRecords(context.Context, []store.LeaseRecord) error {
	time.Sleep(s.latency)
	return nil
}

func (s *sweepStore) DropStaged(context.Context, ...store.StagedKey) error {
	time.Sleep(s.latency)
	return nil
}

func (s *sweepStore) open() { s.opened.Do(func() { close(s.gate) }) }

func (s *sweepStore) MarkPackDone(_ context.Context, ref store.LeaseRef, v int64) (bool, error) {
	time.Sleep(s.latency)
	s.mu.Lock()
	s.under++
	s.peak = max(s.peak, s.under)
	s.underOf[ref]++
	s.overlap = s.overlap || s.underOf[ref] > 1
	s.marked = append(s.marked, store.PendingPack{Ref: ref, CommitVersion: v})
	if s.timer == nil {
		s.timer = time.AfterFunc(2*time.Second, s.open)
	}
	if s.under >= s.want {
		s.open()
	}
	s.mu.Unlock()
	<-s.gate
	// Held a little past the gate, so work started past the bound would
	// be seen under way with it.
	time.Sleep(5 * time.Millisecond)
	s.mu.Lock()
	s.under--
	s.underOf[ref]--
	s.mu.Unlock()
	return true, nil
}

// sweepWith is a sweep of s's packs, Limit 4 a page, with workers workers.
func sweepWith(t testing.TB, s *sweepStore, workers int, alert func(string, string)) {
	t.Helper()
	if alert == nil {
		alert = func(auth, what string) { t.Errorf("told %s: %s", auth, what) }
	}
	p, err := NewPending(PendingConfig{Store: s, Records: &fakeTopic{}, Every: time.Hour, Limit: 4, Wait: time.Second,
		Workers: workers, Alert: alert})
	if err != nil {
		t.Fatal(err)
	}
	p.sweepPacks(context.Background())
}

// TestASweepWorksLeasesAtOnceEachInItsOrder: a sweep works Workers leases'
// packs at once, never more, and never two packs of one lease at once; it
// works each lease's packs once each, in commit order, reading them once
// though they run on from one page to the next; and it returns once every
// pack's work is done. One worker works them in the order the sweep read
// them, as the sweep did before it had workers. A lease the sweep held for
// the next page, whose read then failed, is still worked.
func TestASweepWorksLeasesAtOnceEachInItsOrder(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		const leases, packs, workers = 6, 3, 3
		s := newSweepStore(leases, packs, workers)
		sweepWith(t, s, workers, nil)
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.peak != workers || s.overlap {
			t.Fatalf("%d packs worked at once at most, want %d; two of one lease at once: %v", s.peak, workers, s.overlap)
		}
		if len(s.marked) != leases*packs {
			t.Fatalf("the sweep returned with %d packs done of %d", len(s.marked), leases*packs)
		}
		byLease := map[store.LeaseRef][]int64{}
		for _, m := range s.marked {
			byLease[m.Ref] = append(byLease[m.Ref], m.CommitVersion)
		}
		for ref, versions := range byLease {
			if !slices.Equal(versions, []int64{1, 2, 3}) || s.loads[ref] != 1 {
				t.Fatalf("%s: packs worked %v, its packs read %d times; want [1 2 3], once", ref.LeaseID, versions,
					s.loads[ref])
			}
		}
		if len(byLease) != leases {
			t.Fatalf("%d leases worked, want %d", len(byLease), leases)
		}

		one := newSweepStore(leases, packs, 1)
		sweepWith(t, one, 1, nil)
		if !slices.Equal(one.marked, one.rows) || one.peak != 1 {
			t.Fatalf("one worker: %v at most %d at once, want %v", one.marked, one.peak, one.rows)
		}

		failing := newSweepStore(leases, packs, 1)
		failing.failPage = 2
		sweepWith(t, failing, workers, nil)
		slices.SortFunc(failing.marked, func(a, b store.PendingPack) int {
			if keyAfter(a, b) {
				return 1
			}
			return -1
		})
		if !slices.Equal(failing.marked, failing.rows[:4]) {
			t.Fatalf("the second page's read failed: %v worked, want the first page's, %v", failing.marked, failing.rows[:4])
		}
	})
}

// busyPackStore holds the first worker on target inside MarkPackDone until
// releaseFirst closes, and records whether a second worker enters for target
// while the first is still running.
type busyPackStore struct {
	PendingStore
	pages        [][]store.PendingPack
	target       store.LeaseRef
	firstEntered chan struct{}
	releaseFirst chan struct{}
	enteredOnce  sync.Once

	mu       sync.Mutex
	pageIdx  int
	inFlight int
	overlap  bool
}

func (s *busyPackStore) PendingPacks(_ context.Context, after store.PendingPack, _ int) ([]store.PendingPack, error) {
	if after != (store.PendingPack{}) {
		return nil, nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	idx := min(s.pageIdx, len(s.pages)-1)
	s.pageIdx++
	return s.pages[idx], nil
}

func (s *busyPackStore) LoadWinners(_ context.Context, ref store.LeaseRef) ([]store.Pack, time.Time, error) {
	var packs []store.Pack
	for _, v := range []int64{1, 2} {
		packs = append(packs, store.Pack{
			CommitVersion: v,
			Winners: []store.Winner{
				{AuthorizationID: fmt.Sprintf("%s/%d", ref.LeaseID, v), Kind: "refund", Work: encoded(Work{V: 1, Boot: boot})},
			},
		})
	}
	return packs, time.Time{}, nil
}

func (s *busyPackStore) WriteRecords(context.Context, []store.LeaseRecord) error { return nil }
func (s *busyPackStore) DropStaged(context.Context, ...store.StagedKey) error    { return nil }

func (s *busyPackStore) MarkPackDone(_ context.Context, ref store.LeaseRef, _ int64) (bool, error) {
	if ref != s.target {
		return true, nil
	}
	s.mu.Lock()
	s.inFlight++
	first := s.inFlight == 1
	if s.inFlight > 1 {
		s.overlap = true
	}
	s.mu.Unlock()
	if first {
		s.enteredOnce.Do(func() { close(s.firstEntered) })
		<-s.releaseFirst
	}
	s.mu.Lock()
	s.inFlight--
	s.mu.Unlock()
	return true, nil
}

// TestSweepDoesNotTakeBusyPackTwice checks that one node never works a busy
// lease concurrently, either when the same lease appears twice in one sweep or
// when a second sweep runs before an earlier sweep's worker finishes.
func TestSweepDoesNotTakeBusyPackTwice(t *testing.T) {
	l1 := store.LeaseRef{Workspace: "ws", LeaseID: "l1"}
	l2 := store.LeaseRef{Workspace: "ws", LeaseID: "l2"}

	t.Run("within_sweep", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			s := &busyPackStore{
				pages:        [][]store.PendingPack{{{Ref: l1, CommitVersion: 1}, {Ref: l2, CommitVersion: 1}, {Ref: l1, CommitVersion: 2}}},
				target:       l1,
				firstEntered: make(chan struct{}),
				releaseFirst: make(chan struct{}),
			}
			p, err := NewPending(PendingConfig{
				Store: s, Records: &fakeTopic{}, Every: time.Hour, Limit: 10, Wait: time.Second, Workers: 3,
				Alert: func(auth, what string) { t.Errorf("unexpected alert %s: %s", auth, what) },
			})
			if err != nil {
				t.Fatal(err)
			}
			sweepDone := make(chan struct{})
			go func() {
				defer close(sweepDone)
				p.sweepPacks(context.Background())
			}()
			<-s.firstEntered
			synctest.Wait()
			close(s.releaseFirst)
			<-sweepDone
			s.mu.Lock()
			overlap := s.overlap
			s.mu.Unlock()
			if overlap {
				t.Fatal("busy lease was taken by a second worker within the same sweep")
			}
		})
	})

	t.Run("across_sweeps", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			s := &busyPackStore{
				pages:        [][]store.PendingPack{{{Ref: l1, CommitVersion: 1}}},
				target:       l1,
				firstEntered: make(chan struct{}),
				releaseFirst: make(chan struct{}),
			}
			p, err := NewPending(PendingConfig{
				Store: s, Records: &fakeTopic{}, Every: time.Hour, Limit: 10, Wait: time.Second, Workers: 2,
				Alert: func(auth, what string) { t.Errorf("unexpected alert %s: %s", auth, what) },
			})
			if err != nil {
				t.Fatal(err)
			}
			sweep1Done := make(chan struct{})
			go func() {
				defer close(sweep1Done)
				p.sweepPacks(context.Background())
			}()
			<-s.firstEntered
			synctest.Wait()
			var sweep2Done chan struct{}
			select {
			case <-sweep1Done:
				sweep2Done = make(chan struct{})
				go func() {
					defer close(sweep2Done)
					p.sweepPacks(context.Background())
				}()
				synctest.Wait()
			default:
			}
			close(s.releaseFirst)
			<-sweep1Done
			if sweep2Done != nil {
				<-sweep2Done
			}
			synctest.Wait()
			s.mu.Lock()
			overlap := s.overlap
			s.mu.Unlock()
			if overlap {
				t.Fatal("busy pack was taken by a second sweep before the earlier worker finished")
			}
		})
	})
}

// TestTheDefaultIsTwoWorkers: a sweep with Workers 0 works two leases'
// packs at once, never more, though more leases wait: pack work spreads out
// rather than bursting into Spanner beside the live settles.
func TestTheDefaultIsTwoWorkers(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		if DefaultPendingWorkers != 2 {
			t.Fatalf("the default workers %d, want 2", DefaultPendingWorkers)
		}
		const leases = 6
		// The gate opens once every lease is under way, or two seconds after
		// the first mark: so more workers than two would all be seen at once.
		s := newSweepStore(leases, 1, leases)
		sweepWith(t, s, 0, nil)
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.peak != 2 || len(s.marked) != leases {
			t.Fatalf("the default: %d packs worked at once at most, %d done; want 2, %d", s.peak, len(s.marked), leases)
		}
	})
}

// TestWorkersTellOneAtATime: workers that each tell of a winner whose work
// cannot be read are heard one at a time, as one sweep was.
func TestWorkersTellOneAtATime(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		s := newSweepStore(4, 1, 1)
		s.unreadable = true
		var in, told atomic.Int32
		var overlap atomic.Bool
		var first sync.Once
		sweepWith(t, s, 4, func(_, what string) {
			if what != AlertUnreadableWork {
				t.Errorf("told %s", what)
			}
			if in.Add(1) > 1 {
				overlap.Store(true)
			}
			// The first is heard until the other three wait to be, or are
			// heard with it.
			first.Do(func() {
				for !overlap.Load() && lockWaiters("auditor.NewPending.") < 3 {
					runtime.Gosched()
				}
			})
			in.Add(-1)
			told.Add(1)
		})
		if overlap.Load() || told.Load() != 4 {
			t.Fatalf("told %d times, two at once: %v", told.Load(), overlap.Load())
		}
	})
}

// lockWaiters is how many goroutines wait for a mutex in a function whose
// name holds fn.
func lockWaiters(fn string) int {
	buf := make([]byte, 1<<20)
	held := runtime.Stack(buf, true)
	for held == len(buf) {
		buf = make([]byte, 2*len(buf))
		held = runtime.Stack(buf, true)
	}
	n := 0
	for g := range strings.SplitSeq(string(buf[:held]), "\n\n") {
		header, frames, _ := strings.Cut(g, "\n")
		if strings.Contains(header, "[sync.Mutex.Lock") && strings.Contains(frames, fn) {
			n++
		}
	}
	return n
}

// BenchmarkASweep sweeps 8 leases' packs, two each of 100 settles, through
// a store whose every call takes a millisecond: as the sweep did before,
// a staged record read a winner and one pack at a time; with the reads
// batched; and with the default workers too. store-reads/pack is the
// staged records' reads a pack.
func BenchmarkASweep(b *testing.B) {
	for _, c := range []struct {
		name           string
		batch, workers int
	}{{"a-read-a-winner/one-worker", 1, 1}, {"batched/one-worker", store.MaxReadStaged, 1},
		{"batched/default-workers", store.MaxReadStaged, 0}} {
		b.Run(c.name, func(b *testing.B) {
			saved := readBatch
			readBatch = c.batch
			defer func() { readBatch = saved }()
			reads, packs := 0, 0
			for b.Loop() {
				s := newSweepStore(8, 2, 1)
				s.winners, s.latency = 100, time.Millisecond
				sweepWith(b, s, c.workers, nil)
				reads, packs = reads+s.reads, packs+len(s.marked)
			}
			b.ReportMetric(float64(reads)/float64(packs), "store-reads/pack")
		})
	}
}

// goodCounts is a valid counts field, so that only the endpoint beside it is bad.
const goodCounts = `"counts":{"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"input_tokens":1,"output_tokens":0,"price_tier_input_tokens":0,"reasoning_tokens":0},`

func TestPendingWorkIsolationOffline(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), guard)
	defer cancel()
	leaseID := store.NewLeaseID()
	pRef := store.LeaseRef{Workspace: "ws-iso", LeaseID: leaseID}
	aBad, err := store.NewAuthorizationID(leaseID)
	if err != nil {
		t.Fatal(err)
	}
	aGood, err := store.NewAuthorizationID(leaseID)
	if err != nil {
		t.Fatal(err)
	}
	aLater, err := store.NewAuthorizationID(leaseID)
	if err != nil {
		t.Fatal(err)
	}

	bodyBad := append([]byte(`{"v":1,"lease":"`+leaseID+`","a":"`+aBad+`","est":100,"charge":5,"at":"2026-10-08T12:05:00Z","snap":1,"boot":"`+base64.StdEncoding.EncodeToString(boot)+`","endpoint":"bad`), 0xff, '"', '}')
	dBad := sha256.Sum256(bodyBad)
	bodyGood := encoded(map[string]any{"a": aGood, "boot": boot})
	dGood := sha256.Sum256(bodyGood)
	bodyLater := encoded(map[string]any{"a": aLater, "boot": boot})
	dLater := sha256.Sum256(bodyLater)

	b64Bad := base64.StdEncoding.EncodeToString(dBad[:])
	b64Good := base64.StdEncoding.EncodeToString(dGood[:])
	b64Later := base64.StdEncoding.EncodeToString(dLater[:])

	workRawFF := append([]byte(`{"v":1,"est":100,"digest":"`+b64Bad+`","snap":1,`+goodCounts+`"endpoint":"bad`), 0xff, '"', '}')
	workLoneSurr := []byte(`{"v":1,"est":100,"digest":"` + b64Bad + `","snap":1,` + goodCounts + `"endpoint":"\uD800"}`)
	workBadCounts := []byte(`{"v":1,"est":100,"digest":"` + b64Bad + `","snap":1,"counts":"bad","endpoint":"ep-1"}`)
	workNegCounts := []byte(`{"v":1,"est":100,"digest":"` + b64Bad + `","snap":1,"counts":{"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"input_tokens":-1,"output_tokens":0,"price_tier_input_tokens":0,"reasoning_tokens":0},"endpoint":"ep-1"}`)
	workBadSnap := []byte(`{"v":1,"est":100,"digest":"` + b64Bad + `","snap":"bad"}`)

	// Control: unmarshaling malformed counts or snap into Work fails (proving pendingWork is required).
	for _, raw := range [][]byte{workBadCounts, workNegCounts, workBadSnap} {
		var w Work
		if err := json.Unmarshal(raw, &w); err == nil {
			t.Fatalf("control: json.Unmarshal(%s) into Work unexpectedly succeeded", raw)
		}
	}

	runVariant := func(t *testing.T, badWork []byte, wantV1Done bool) {
		t.Helper()
		pack1 := append([]byte(`{"v":1,"winners":[{"a":"`+aBad+`","kind":"reap","charge":5,"record_id":"o2","work":`), badWork...)
		pack1 = append(pack1, []byte(`},{"a":"`+aGood+`","kind":"settle","charge":10,"record_id":"o3","work":{"v":1,"est":100,"digest":"`+b64Good+`"}}]}`)...)
		pack2 := []byte(`{"v":1,"winners":[{"a":"` + aLater + `","kind":"settle","charge":20,"record_id":"o4","work":{"v":1,"est":100,"digest":"` + b64Later + `"}}]}`)

		type rowPack struct {
			version int64
			body    []byte
			count   int64
			done    bool
		}
		var mu sync.Mutex
		packs := []*rowPack{{1, pack1, 2, false}, {2, pack2, 1, false}}
		staged := map[string][]byte{aBad: bodyBad, aGood: bodyGood, aLater: bodyLater}
		written := map[string][]byte{} // auth+"/"+kind -> body

		fake, client := storetest.StartFakeSpanner(t)
		s, err := store.New(client, store.Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
			PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000, RequiredTier: 3})
		if err != nil {
			t.Fatal(err)
		}
		fake.SetHandlers(storetest.FakeHandlers{
			StreamingRead: func(req *sppb.ReadRequest, stream sppb.Spanner_StreamingReadServer) error {
				mu.Lock()
				defer mu.Unlock()
				switch req.GetTable() {
				case "tr_lease":
					meta := fake.BeginMetadata(req.GetTransaction(), []*sppb.StructType_Field{storetest.Field("state", sppb.TypeCode_STRING)})
					return storetest.SendRows(stream, meta, [][]*structpb.Value{{storetest.StrVal("draining")}}, nil)
				case "tr_lease_staged":
					fields := []*sppb.StructType_Field{
						storetest.Field("authorization_id", sppb.TypeCode_STRING),
						storetest.Field("record_digest", sppb.TypeCode_BYTES),
						storetest.Field("workspace_id", sppb.TypeCode_STRING),
						storetest.Field("lease_id", sppb.TypeCode_STRING),
						storetest.Field("body", sppb.TypeCode_BYTES),
						storetest.Field("message_id", sppb.TypeCode_STRING),
						storetest.Field("publish_time", sppb.TypeCode_TIMESTAMP),
						{Name: "origins", Type: &sppb.Type{Code: sppb.TypeCode_ARRAY, ArrayElementType: &sppb.Type{Code: sppb.TypeCode_STRING}}},
					}
					meta := fake.BeginMetadata(req.GetTransaction(), fields)
					var rows [][]*structpb.Value
					for _, k := range req.GetKeySet().GetKeys() {
						auth := k.GetValues()[0].GetStringValue()
						if b, ok := staged[auth]; ok {
							sumB := sha256.Sum256(b)
							rows = append(rows, []*structpb.Value{
								storetest.StrVal(auth), storetest.BytesVal(sumB[:]),
								storetest.StrVal(pRef.Workspace), storetest.StrVal(pRef.LeaseID),
								storetest.BytesVal(b), storetest.StrVal("m-" + auth),
								storetest.StrVal(start.Format(time.RFC3339Nano)), storetest.NullVal(),
							})
						}
					}
					return storetest.SendRows(stream, meta, rows, nil)
				default:
					return fmt.Errorf("unexpected read table %s", req.GetTable())
				}
			},
			ExecuteStreamingSql: func(req *sppb.ExecuteSqlRequest, stream sppb.Spanner_ExecuteStreamingSqlServer) error {
				mu.Lock()
				defer mu.Unlock()
				sql := req.GetSql()
				meta := fake.BeginMetadata(req.GetTransaction(), nil)
				if meta.Transaction != nil {
					meta.Transaction.ReadTimestamp = timestamppb.New(start)
				} else if req.GetTransaction().GetSingleUse() != nil {
					meta.Transaction = &sppb.Transaction{ReadTimestamp: timestamppb.New(start)}
				}
				switch {
				case strings.Contains(sql, "FROM tr_lease_winners"):
					meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
						storetest.Field("commit_version", sppb.TypeCode_INT64),
						storetest.Field("pack", sppb.TypeCode_BYTES),
						storetest.Field("winner_count", sppb.TypeCode_INT64),
						storetest.Field("work_done_at", sppb.TypeCode_TIMESTAMP),
					}}
					var rows [][]*structpb.Value
					for _, pk := range packs {
						doneVal := storetest.NullVal()
						if pk.done {
							doneVal = storetest.StrVal(start.Format(time.RFC3339Nano))
						}
						rows = append(rows, []*structpb.Value{
							storetest.Int64Val(pk.version), storetest.BytesVal(pk.body), storetest.Int64Val(pk.count), doneVal,
						})
					}
					return storetest.SendRows(stream, meta, rows, nil)
				case strings.Contains(sql, "FROM tr_lease@{FORCE_INDEX=tr_lease_by_id}"):
					meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
						storetest.Field("workspace_id", sppb.TypeCode_STRING),
						storetest.Field("state", sppb.TypeCode_STRING),
						storetest.Field("close_kind", sppb.TypeCode_STRING),
					}}
					return storetest.SendRows(stream, meta, [][]*structpb.Value{{
						storetest.StrVal(pRef.Workspace), storetest.StrVal("draining"), storetest.NullVal(),
					}}, nil)
				default:
					return fmt.Errorf("unexpected SQL: %s", sql)
				}
			},
			ExecuteSql: func(_ context.Context, req *sppb.ExecuteSqlRequest) (*sppb.ResultSet, error) {
				mu.Lock()
				defer mu.Unlock()
				if strings.Contains(req.GetSql(), "UPDATE tr_lease_winners SET work_done_at") {
					v, err := strconv.ParseInt(req.GetParams().GetFields()["v"].GetStringValue(), 10, 64)
					if err != nil {
						return nil, err
					}
					var n int64
					for _, pk := range packs {
						if pk.version == v && !pk.done {
							pk.done = true
							n = 1
						}
					}
					return storetest.DMLResult(n, fake.BeginMetadata(req.GetTransaction(), nil)), nil
				}
				return nil, fmt.Errorf("unexpected ExecuteSql: %s", req.GetSql())
			},
			Commit: func(_ context.Context, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
				mu.Lock()
				defer mu.Unlock()
				for _, m := range req.GetMutations() {
					if iu := m.GetInsertOrUpdate(); iu != nil && iu.GetTable() == "tr_lease_record" {
						cols := iu.GetColumns()
						colIdx := map[string]int{}
						for i, c := range cols {
							colIdx[c] = i
						}
						for _, vals := range iu.GetValues() {
							auth := vals.GetValues()[colIdx["authorization_id"]].GetStringValue()
							kind := vals.GetValues()[colIdx["kind"]].GetStringValue()
							body, err := base64.StdEncoding.DecodeString(vals.GetValues()[colIdx["body"]].GetStringValue())
							if err != nil {
								return nil, err
							}
							written[auth+"/"+kind] = body
						}
					}
				}
				return &sppb.CommitResponse{CommitTimestamp: timestamppb.New(start)}, nil
			},
		})

		var alerts []string
		p, err := NewPending(PendingConfig{
			Store: s, Records: &fakeTopic{}, Every: time.Hour, Limit: 10, Wait: time.Second,
			Alert: func(auth, what string) { alerts = append(alerts, auth+":"+what) },
		})
		if err != nil {
			t.Fatal(err)
		}
		p.work(ctx, leaseWork{ref: pRef, versions: []int64{1, 2}})

		mu.Lock()
		v1Done, v2Done := packs[0].done, packs[1].done
		mu.Unlock()
		if v1Done != wantV1Done || !v2Done {
			t.Fatalf("done=(v1:%v, v2:%v), want (%v, true); alerts=%v", v1Done, v2Done, wantV1Done, alerts)
		}
		if wantV1Done {
			if len(alerts) != 0 {
				t.Fatalf("unexpected alerts: %v", alerts)
			}
			for _, pair := range []struct {
				auth string
				body []byte
			}{{aBad, bodyBad}, {aGood, bodyGood}, {aLater, bodyLater}} {
				for _, kind := range []string{"generation", "activity"} {
					if got := written[pair.auth+"/"+kind]; !bytes.Equal(got, pair.body) {
						t.Errorf("written %s/%s mismatch", pair.auth, kind)
					}
				}
			}
		} else {
			if !slices.Equal(alerts, []string{aBad + ":" + AlertUnreadableWork}) {
				t.Fatalf("alerts = %v, want [%s:%s]", alerts, aBad, AlertUnreadableWork)
			}
			for _, kind := range []string{"generation", "activity"} {
				if got := written[aLater+"/"+kind]; !bytes.Equal(got, bodyLater) {
					t.Errorf("written %s/%s mismatch", aLater, kind)
				}
			}
		}

		// Disposition fails closed for aBad only; succeeds for aGood and aLater.
		if d, err := s.Disposition(ctx, aBad); err == nil {
			t.Fatalf("Disposition(aBad) unexpectedly succeeded: %+v", d)
		}
		if d, err := s.Disposition(ctx, aGood); err != nil || d.Outcome != "settled" || d.Cost.Int64 != 10 {
			t.Fatalf("Disposition(aGood) = %+v %v", d, err)
		}
		if d, err := s.Disposition(ctx, aLater); err != nil || d.Outcome != "settled" || d.Cost.Int64 != 20 {
			t.Fatalf("Disposition(aLater) = %+v %v", d, err)
		}
	}

	t.Run("raw_0xff_endpoint", func(t *testing.T) { runVariant(t, workRawFF, true) })
	t.Run("lone_surrogate_endpoint", func(t *testing.T) { runVariant(t, workLoneSurr, true) })
	t.Run("bad_counts_string", func(t *testing.T) { runVariant(t, workBadCounts, true) })
	t.Run("neg_counts", func(t *testing.T) { runVariant(t, workNegCounts, true) })
	t.Run("bad_snap_type", func(t *testing.T) { runVariant(t, workBadSnap, true) })
	t.Run("work_null", func(t *testing.T) { runVariant(t, []byte("null"), false) })
}

func TestPendingWorkIsolationEmulator(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	runVariant := func(t *testing.T, makeBadWork func(b64Digest string) []byte, wantV1Done bool) {
		t.Helper()
		db, err := emulator.Database(ctx, storetest.UniqueID("piso")[:20], nil)
		if err != nil {
			t.Fatal(err)
		}
		defer db.Close()
		f := newRuntimeFixtureOn(t, db)
		newAuth := func() string {
			a, err := store.NewAuthorizationID(f.ref.LeaseID)
			if err != nil {
				t.Fatal(err)
			}
			return a
		}
		aBad, aGood, aLater := newAuth(), newAuth(), newAuth()
		bodyBad := append([]byte(`{"v":1,"lease":"`+f.ref.LeaseID+`","a":"`+aBad+`","est":100,"charge":5,"at":"2026-10-08T12:05:00Z","snap":1,"boot":"`+base64.StdEncoding.EncodeToString(boot)+`","endpoint":"bad`), 0xff, '"', '}')
		dBad := sha256.Sum256(bodyBad)
		bodyGood := encoded(map[string]any{"a": aGood, "boot": boot})
		dGood := sha256.Sum256(bodyGood)
		bodyLater := encoded(map[string]any{"a": aLater, "boot": boot})
		dLater := sha256.Sum256(bodyLater)

		ld, err := f.s.Load(ctx, f.ref)
		if err != nil {
			t.Fatal(err)
		}
		l, err := Load(f.ref, ld, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		h1 := hb(1, aBad, 1, 5)
		h1.Lease = f.ref.LeaseID
		r1 := owner(2, record.Reap)
		r1.Lease, r1.Auth, r1.Estimate, r1.Charge, r1.SnapshotSeq, r1.Digest = f.ref.LeaseID, aBad, 100, 5, 1, dBad[:]
		s1 := settle(3, aGood, 10, 0)
		s1.Lease, s1.Digest = f.ref.LeaseID, dGood[:]
		apply(t, l, Applied, h1, r1, s1)
		res, _, err := f.s.Commit(ctx, []store.CommitRequest{l.Request()})
		if err != nil || res[0].Refused != "" {
			t.Fatalf("commit v1: %+v %v", res, err)
		}
		_ = l.Committed(res[0])

		s2 := settle(4, aLater, 20, 0)
		s2.Lease, s2.Digest = f.ref.LeaseID, dLater[:]
		apply(t, l, Applied, s2)
		res, _, err = f.s.Commit(ctx, []store.CommitRequest{l.Request()})
		if err != nil || res[0].Refused != "" {
			t.Fatalf("commit v2: %+v %v", res, err)
		}

		// Overwrite pack v1's bytes to embed the malformed work for aBad.
		badWork := makeBadWork(base64.StdEncoding.EncodeToString(dBad[:]))
		pack1 := append([]byte(`{"v":1,"winners":[{"a":"`+aBad+`","kind":"reap","charge":5,"record_id":"o2","work":`), badWork...)
		pack1 = append(pack1, []byte(`},{"a":"`+aGood+`","kind":"settle","charge":10,"record_id":"o3","work":{"v":1,"est":100,"digest":"`+base64.StdEncoding.EncodeToString(dGood[:])+`"}}]}`)...)
		if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    `UPDATE tr_lease_winners SET pack = @p WHERE workspace_id = @w AND lease_id = @l AND commit_version = 1`,
				Params: map[string]any{"p": pack1, "w": f.ref.Workspace, "l": f.ref.LeaseID},
			})
			return err
		}); err != nil {
			t.Fatal(err)
		}

		stager, err := NewStager(f.s, func(string, string) {})
		if err != nil {
			t.Fatal(err)
		}
		for _, pair := range []struct {
			auth string
			body []byte
		}{{aBad, bodyBad}, {aGood, bodyGood}, {aLater, bodyLater}} {
			stager.Handle(ctx, &fakeStaged{auth: pair.auth, kind: settlelog.FullRecord, data: pair.body})
		}

		var alerts []string
		p, err := NewPending(PendingConfig{
			Store: f.s, Records: &fakeTopic{}, Every: time.Hour, Limit: 10, Wait: time.Second,
			Alert: func(auth, what string) { alerts = append(alerts, auth+":"+what) },
		})
		if err != nil {
			t.Fatal(err)
		}
		p.work(ctx, leaseWork{ref: f.ref, versions: []int64{1, 2}})

		packs, _, err := f.s.LoadWinners(ctx, f.ref)
		if err != nil || len(packs) != 2 {
			t.Fatalf("LoadWinners: %+v %v", packs, err)
		}
		if packs[0].WorkDoneAt.Valid != wantV1Done || !packs[1].WorkDoneAt.Valid {
			t.Fatalf("done=(%v,%v), want (%v,true); alerts=%v", packs[0].WorkDoneAt.Valid, packs[1].WorkDoneAt.Valid, wantV1Done, alerts)
		}
		if wantV1Done {
			if len(alerts) != 0 {
				t.Fatalf("unexpected alerts: %v", alerts)
			}
			for _, pair := range []struct {
				auth string
				body []byte
			}{{aBad, bodyBad}, {aGood, bodyGood}, {aLater, bodyLater}} {
				recs := leaseRecords(t, db, pair.auth)
				if !bytes.Equal(recs["generation"].Body, pair.body) || !bytes.Equal(recs["activity"].Body, pair.body) {
					t.Errorf("records for %s not written verbatim", pair.auth)
				}
			}
			// Malformed optional snapshot in v1 does not block CloseLease either.
			if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
				t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
			}
			ldClose, err := f.s.Load(ctx, f.ref)
			if err != nil {
				t.Fatalf("Load for close: %v", err)
			}
			lc, err := Load(f.ref, ldClose, 2*time.Second)
			if err != nil {
				t.Fatal(err)
			}
			ft := tick(1, ldClose.Lease.FenceTime.Time.Add(2*time.Second))
			ft.Lease = f.ref.LeaseID
			if _, err := lc.Apply(ft, start); err != nil {
				t.Fatal(err)
			}
			cres, _, err := f.s.Commit(ctx, []store.CommitRequest{lc.Request()})
			if err != nil || cres[0].Refused != "" {
				t.Fatalf("commit boundary: %+v %v", cres, err)
			}
			_, drainRead, err := f.s.ReadDrainSince(ctx, f.ref, time.Time{})
			if err != nil {
				t.Fatal(err)
			}
			closed, err := f.s.CloseLease(ctx, f.ref, cres[0].NewVersion, drainRead, ldClose.Lease.Expiry.Add(time.Hour))
			if err != nil || closed.Refused != "" {
				t.Fatalf("CloseLease: %+v %v", closed, err)
			}
		} else if !slices.Equal(alerts, []string{aBad + ":" + AlertUnreadableWork}) {
			t.Fatalf("alerts = %v", alerts)
		}
		if d, err := f.s.Disposition(ctx, aBad); err == nil {
			t.Fatalf("Disposition(aBad) unexpectedly succeeded: %+v", d)
		}
		if d, err := f.s.Disposition(ctx, aGood); err != nil || d.Outcome != "settled" || d.Cost.Int64 != 10 {
			t.Fatalf("Disposition(aGood) = %+v %v", d, err)
		}
		if d, err := f.s.Disposition(ctx, aLater); err != nil || d.Outcome != "settled" || d.Cost.Int64 != 20 {
			t.Fatalf("Disposition(aLater) = %+v %v", d, err)
		}
	}

	t.Run("raw_0xff", func(t *testing.T) {
		runVariant(t, func(d string) []byte {
			return append([]byte(`{"v":1,"est":100,"digest":"`+d+`","snap":1,`+goodCounts+`"endpoint":"bad`), 0xff, '"', '}')
		}, true)
	})
	t.Run("lone_surrogate", func(t *testing.T) {
		runVariant(t, func(d string) []byte {
			return []byte(`{"v":1,"est":100,"digest":"` + d + `","snap":1,` + goodCounts + `"endpoint":"\uD800"}`)
		}, true)
	})
	t.Run("bad_counts", func(t *testing.T) {
		runVariant(t, func(d string) []byte {
			return []byte(`{"v":1,"est":100,"digest":"` + d + `","snap":1,"counts":"bad","endpoint":"ep-1"}`)
		}, true)
	})
	t.Run("work_null", func(t *testing.T) {
		runVariant(t, func(string) []byte { return []byte("null") }, false)
	})

	// Corrupt pack boundary: LoadWinners rejects all; CheckWinners rejects decode errors
	// and reports same-length intra-pack duplicate a (matching stage 2 contract).
	t.Run("corrupt_pack_boundary", func(t *testing.T) {
		db, err := emulator.Database(ctx, storetest.UniqueID("pcor")[:20], nil)
		if err != nil {
			t.Fatal(err)
		}
		defer db.Close()
		f := newRuntimeFixtureOn(t, db)
		ld, err := f.s.Load(ctx, f.ref)
		if err != nil {
			t.Fatal(err)
		}
		l, _ := Load(f.ref, ld, 2*time.Second)
		r1 := settle(1, "gwa-1", 10, 0)
		r1.Lease = f.ref.LeaseID
		r2 := settle(2, "gwa-2", 20, 0)
		r2.Lease = f.ref.LeaseID
		apply(t, l, Applied, r1, r2)
		if _, _, err := f.s.Commit(ctx, []store.CommitRequest{l.Request()}); err != nil {
			t.Fatal(err)
		}
		var validPack []byte
		if err := db.Single().Query(ctx, spanner.Statement{
			SQL:    `SELECT pack FROM tr_lease_winners WHERE workspace_id = @w AND lease_id = @l AND commit_version = 1`,
			Params: map[string]any{"w": f.ref.Workspace, "l": f.ref.LeaseID},
		}).Do(func(row *spanner.Row) error { return row.Column(0, &validPack) }); err != nil {
			t.Fatal(err)
		}
		dupPack := bytes.Replace(slices.Clone(validPack), []byte(`"a":"gwa-2"`), []byte(`"a":"gwa-1"`), 1)
		if len(dupPack) != len(validPack) {
			t.Fatalf("dupPack length changed: %d vs %d", len(dupPack), len(validPack))
		}
		cases := []struct {
			name        string
			body        []byte
			count       int64
			checkReport bool
		}{
			{"truncated_work", []byte(`{"v":1,"winners":[{"a":"gwa-1","kind":"settle","charge":10,"record_id":"o1","work":{`), 1, false},
			{"winner_count_mismatch", []byte(`{"v":1,"winners":[]}`), 1, false},
			{"unsupported_kind", []byte(`{"v":1,"winners":[{"a":"gwa-1","kind":"bogus","charge":10,"record_id":"o1"}]}`), 1, false},
			{"same_len_dup_a", dupPack, 2, true},
			{"missing_charge", []byte(`{"v":1,"winners":[{"a":"gwa-1","kind":"settle","record_id":"o1"}]}`), 1, false},
			{"dup_work", []byte(`{"v":1,"winners":[{"a":"gwa-1","kind":"settle","charge":10,"record_id":"o1","work":{},"work":{}}]}`), 1, false},
			{"raw_ff_in_a", append([]byte(`{"v":1,"winners":[{"a":"a`), 0xff, '"', ',', '"', 'k', 'i', 'n', 'd', '"', ':', '"', 's', 'e', 't', 't', 'l', 'e', '"', ',', '"', 'c', 'h', 'a', 'r', 'g', 'e', '"', ':', '0', ',', '"', 'r', 'e', 'c', 'o', 'r', 'd', '_', 'i', 'd', '"', ':', '"', 'o', '1', '"', '}', ']', '}'), 1, false},
			{"raw_ff_outer_key", append([]byte(`{"v":1,"winners":[],"k`), 0xff, '"', ':', '1', '}'), 0, false},
		}
		for _, tc := range cases {
			if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
				_, err := txn.Update(ctx, spanner.Statement{
					SQL:    `UPDATE tr_lease_winners SET pack = @p, winner_count = @c WHERE workspace_id = @w AND lease_id = @l AND commit_version = 1`,
					Params: map[string]any{"p": tc.body, "c": tc.count, "w": f.ref.Workspace, "l": f.ref.LeaseID},
				})
				return err
			}); err != nil {
				t.Fatalf("%s: update: %v", tc.name, err)
			}
			if _, _, err := f.s.LoadWinners(ctx, f.ref); err == nil {
				t.Errorf("%s: LoadWinners unexpectedly succeeded", tc.name)
			}
			probs, err := f.s.CheckWinners(ctx, f.ref.Workspace)
			if tc.checkReport {
				if err != nil || len(probs) == 0 {
					t.Errorf("%s: CheckWinners = (%v, %v), want reported duplicate", tc.name, probs, err)
				}
			} else if err == nil {
				t.Errorf("%s: CheckWinners unexpectedly succeeded (probs=%v)", tc.name, probs)
			}
		}
	})
}

// fleetPendingStore is an in-memory PendingStore shared by one or more Pending
// instances in division tests. Each pack has one refund winner so it needs no
// staged record, and MarkPackDone removes the pack from PendingPacks.
type fleetPendingStore struct {
	PendingStore
	mu     sync.Mutex
	rows   []store.PendingPack
	done   map[store.PendingPack]bool
	loads  map[string]int
	marks  map[store.PendingPack][]string
	marked []store.PendingPack
}

func newFleetPendingStore(leases, packs int) *fleetPendingStore {
	s := &fleetPendingStore{
		done:  map[store.PendingPack]bool{},
		loads: map[string]int{},
		marks: map[store.PendingPack][]string{},
	}
	for l := range leases {
		ref := store.LeaseRef{Workspace: "ws", LeaseID: fmt.Sprintf("lease-%02d", l)}
		for v := 1; v <= packs; v++ {
			s.rows = append(s.rows, store.PendingPack{Ref: ref, CommitVersion: int64(v)})
		}
	}
	return s
}

func (s *fleetPendingStore) forMember(name string) PendingStore {
	return memberPendingStore{fleetPendingStore: s, member: name}
}

type memberPendingStore struct {
	*fleetPendingStore
	member string
}

func (m memberPendingStore) PendingPacks(_ context.Context, after store.PendingPack, limit int) ([]store.PendingPack, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	var page []store.PendingPack
	for _, r := range m.rows {
		if m.done[r] {
			continue
		}
		if keyAfter(r, after) && len(page) < limit {
			page = append(page, r)
		}
	}
	return page, nil
}

func (m memberPendingStore) LoadWinners(_ context.Context, ref store.LeaseRef) ([]store.Pack, time.Time, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.loads[m.member+"/"+ref.LeaseID]++
	var packs []store.Pack
	for _, r := range m.rows {
		if r.Ref != ref {
			continue
		}
		packs = append(packs, store.Pack{
			CommitVersion: r.CommitVersion,
			Winners: []store.Winner{{
				AuthorizationID: fmt.Sprintf("%s/%d", ref.LeaseID, r.CommitVersion),
				Kind:            "refund",
				Work:            encoded(Work{V: 1, Boot: boot}),
			}},
		})
	}
	return packs, time.Time{}, nil
}

func (m memberPendingStore) WriteRecords(context.Context, []store.LeaseRecord) error { return nil }
func (m memberPendingStore) DropStaged(context.Context, ...store.StagedKey) error    { return nil }
func (m memberPendingStore) RetiredStaged(context.Context, int) ([]store.StagedKey, error) {
	return nil, nil
}

func (m memberPendingStore) MarkPackDone(_ context.Context, ref store.LeaseRef, v int64) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	pp := store.PendingPack{Ref: ref, CommitVersion: v}
	was := m.done[pp]
	m.done[pp] = true
	m.marks[pp] = append(m.marks[pp], m.member)
	m.marked = append(m.marked, pp)
	return !was, nil
}

func auditorView(addresses ...string) ring.View {
	var v ring.View
	for _, a := range addresses {
		v.Members = append(v.Members, store.Member{
			Address: a, Roles: []string{ring.AuditorRole}, State: store.Serving, Live: true,
		})
	}
	return v
}

// TestPendingDivisionAcrossViews checks that two auditors with the same view
// divide leases without duplicating work, that split views or missing peers
// still finish every lease via take-over at rank * TakeOver, and that a
// negative TakeOver is refused.
func TestPendingDivisionAcrossViews(t *testing.T) {
	if DefaultTakeOver != 2*time.Minute {
		t.Fatalf("DefaultTakeOver = %v, want 2m", DefaultTakeOver)
	}
	ctx := context.Background()

	t.Run("same_view", func(t *testing.T) {
		s := newFleetPendingStore(20, 2)
		v := auditorView("a:1", "b:1")
		clock := start
		newP := func(addr string) *Pending {
			p, err := NewPending(PendingConfig{
				Store: s.forMember(addr), Records: &fakeTopic{}, Every: time.Hour, Limit: 5, Wait: time.Second,
				Workers: 1, Clock: func() time.Time { return clock },
				Alert: func(auth, what string) { t.Errorf("%s told %s: %s", addr, auth, what) },
				Rank:  func(leaseID string) (int, int) { return v.Rank(ring.AuditorRole, addr, leaseID) },
			})
			if err != nil {
				t.Fatal(err)
			}
			return p
		}
		pa, pb := newP("a:1"), newP("b:1")
		// Sweep both before either removes packs? No, sweep sequentially and
		// also check each lease was worked by its own rank-0 process alone.
		pa.sweepPacks(ctx)
		pb.sweepPacks(ctx)
		if len(s.marked) != 40 {
			t.Fatalf("%d packs marked, want 40", len(s.marked))
		}
		counts := map[string]int{}
		for _, r := range s.rows {
			who := s.marks[r]
			if len(who) != 1 {
				t.Fatalf("pack %+v marked by %v, want exactly one process", r, who)
			}
			wantAddr := "a:1"
			if rank, _ := v.Rank(ring.AuditorRole, "a:1", r.Ref.LeaseID); rank != 0 {
				wantAddr = "b:1"
			}
			if who[0] != wantAddr {
				t.Fatalf("pack %+v marked by %s, want rank-0 %s", r, who[0], wantAddr)
			}
			counts[who[0]]++
		}
		if counts["a:1"] == 0 || counts["b:1"] == 0 {
			t.Fatalf("work was not divided between the two processes: %v", counts)
		}
		if len(s.loads) != 20 {
			t.Fatalf("%d lease loads across both processes, want 20", len(s.loads))
		}
	})

	t.Run("same_view_concurrent_sweeps_do_not_duplicate", func(t *testing.T) {
		// Even when both processes read the same pending packs before either
		// marks them done, they work disjoint leases.
		s := newFleetPendingStore(20, 1)
		v := auditorView("a:1", "b:1")
		// Wrap PendingPacks so marks do not hide packs from the second sweep.
		fixed := &readOnlyPending{fleetPendingStore: s}
		clock := start
		newP := func(addr string) *Pending {
			p, err := NewPending(PendingConfig{
				Store: fixedMemberPending{fixed, addr}, Records: &fakeTopic{}, Every: time.Hour, Limit: 5,
				Wait: time.Second, Workers: 1, Clock: func() time.Time { return clock },
				Alert: func(auth, what string) { t.Errorf("%s told %s: %s", addr, auth, what) },
				Rank:  func(leaseID string) (int, int) { return v.Rank(ring.AuditorRole, addr, leaseID) },
			})
			if err != nil {
				t.Fatal(err)
			}
			return p
		}
		newP("a:1").sweepPacks(ctx)
		newP("b:1").sweepPacks(ctx)
		if len(s.marked) != 20 {
			t.Fatalf("%d marks across two sweeps seeing the same page, want 20", len(s.marked))
		}
		for _, r := range s.rows {
			if who := s.marks[r]; len(who) != 1 {
				t.Fatalf("pack %+v worked by %v, want one process alone", r, who)
			}
		}
	})

	t.Run("each_believes_other_is_first", func(t *testing.T) {
		s := newFleetPendingStore(1, 1)
		clock := start
		newP := func(addr string) *Pending {
			p, err := NewPending(PendingConfig{
				Store: s.forMember(addr), Records: &fakeTopic{}, Every: time.Hour, Limit: 5, Wait: time.Second,
				Workers: 1, Clock: func() time.Time { return clock },
				Alert: func(auth, what string) { t.Errorf("%s told %s: %s", addr, auth, what) },
				// Both processes think the other is rank 0, so each is rank 1 of 2.
				Rank: func(string) (int, int) { return 1, 2 },
			})
			if err != nil {
				t.Fatal(err)
			}
			return p
		}
		pa, pb := newP("a:1"), newP("b:1")
		pa.sweepPacks(ctx)
		pb.sweepPacks(ctx)
		if len(s.marked) != 0 {
			t.Fatalf("worked before TakeOver: %v", s.marked)
		}
		clock = start.Add(DefaultTakeOver - time.Nanosecond)
		pa.sweepPacks(ctx)
		pb.sweepPacks(ctx)
		if len(s.marked) != 0 {
			t.Fatalf("worked 1ns before TakeOver: %v", s.marked)
		}
		clock = start.Add(DefaultTakeOver)
		pa.sweepPacks(ctx)
		pb.sweepPacks(ctx)
		if !s.done[s.rows[0]] {
			t.Fatal("pack was not taken over at TakeOver")
		}
	})

	t.Run("one_view_lost_the_other", func(t *testing.T) {
		s := newFleetPendingStore(10, 1)
		both := auditorView("a:1", "b:1")
		onlyB := auditorView("b:1")
		clock := start
		pa, err := NewPending(PendingConfig{
			Store: s.forMember("a:1"), Records: &fakeTopic{}, Every: time.Hour, Limit: 5, Wait: time.Second,
			Workers: 1, Clock: func() time.Time { return clock },
			Alert: func(auth, what string) { t.Errorf("a told %s: %s", auth, what) },
			Rank:  func(leaseID string) (int, int) { return both.Rank(ring.AuditorRole, "a:1", leaseID) },
		})
		if err != nil {
			t.Fatal(err)
		}
		pb, err := NewPending(PendingConfig{
			Store: s.forMember("b:1"), Records: &fakeTopic{}, Every: time.Hour, Limit: 5, Wait: time.Second,
			Workers: 1, Clock: func() time.Time { return clock },
			Alert: func(auth, what string) { t.Errorf("b told %s: %s", auth, what) },
			Rank:  func(leaseID string) (int, int) { return onlyB.Rank(ring.AuditorRole, "b:1", leaseID) },
		})
		if err != nil {
			t.Fatal(err)
		}
		// Only a sweeps first (works only a's rank-0 leases, leaving b's); then
		// b (whose view lost a) works all remaining leases immediately.
		pa.sweepPacks(ctx)
		if len(s.marked) == 0 || len(s.marked) == len(s.rows) {
			t.Fatalf("a marked %d of %d leases, want only its share", len(s.marked), len(s.rows))
		}
		pb.sweepPacks(ctx)
		for _, r := range s.rows {
			if !s.done[r] {
				t.Fatalf("pack %+v left unworked", r)
			}
		}
	})

	t.Run("staggered_takeover_and_oldest_pack", func(t *testing.T) {
		// One lease starts with pack v1 at t=0 and gains pack v2 at t=1m.
		// Rank 1 takes over at 2m (working both in commit order); without rank 1,
		// rank 2 waits until 4m.
		s := newFleetPendingStore(1, 1)
		ref := s.rows[0].Ref
		clock := start
		newAtRank := func(name string, rank int) *Pending {
			p, err := NewPending(PendingConfig{
				Store: s.forMember(name), Records: &fakeTopic{}, Every: time.Hour, Limit: 1, Wait: time.Second,
				Workers: 1, Clock: func() time.Time { return clock },
				Alert: func(auth, what string) { t.Errorf("%s told %s: %s", name, auth, what) },
				Rank:  func(string) (int, int) { return rank, 3 },
			})
			if err != nil {
				t.Fatal(err)
			}
			return p
		}
		p1, p2 := newAtRank("r1", 1), newAtRank("r2", 2)
		p1.sweepPacks(ctx)
		p2.sweepPacks(ctx)

		clock = start.Add(time.Minute)
		s.rows = append(s.rows, store.PendingPack{Ref: ref, CommitVersion: 2})
		p1.sweepPacks(ctx)
		p2.sweepPacks(ctx)
		if len(s.marked) != 0 {
			t.Fatalf("worked at 1m: %v", s.marked)
		}

		// At 2m, rank 2 still waits; rank 1 works both v1 and v2 in commit order
		// because the lease's oldest pack (v1) was first seen 2m ago.
		clock = start.Add(DefaultTakeOver)
		p2.sweepPacks(ctx)
		if len(s.marked) != 0 {
			t.Fatalf("rank 2 worked at 2m: %v", s.marked)
		}
		p1.sweepPacks(ctx)
		want := []store.PendingPack{{Ref: ref, CommitVersion: 1}, {Ref: ref, CommitVersion: 2}}
		if !slices.Equal(s.marked, want) {
			t.Fatalf("rank 1 at 2m marked %v, want %v", s.marked, want)
		}

		// Second lease where rank 0 and rank 1 both stay silent: rank 2 takes
		// over at 2 * TakeOver (4m), not before.
		s2 := newFleetPendingStore(1, 1)
		clock = start
		p2Only, err := NewPending(PendingConfig{
			Store: s2.forMember("r2"), Records: &fakeTopic{}, Every: time.Hour, Limit: 5, Wait: time.Second,
			Workers: 1, Clock: func() time.Time { return clock },
			Alert: func(auth, what string) { t.Errorf("r2 told %s: %s", auth, what) },
			Rank:  func(string) (int, int) { return 2, 3 },
		})
		if err != nil {
			t.Fatal(err)
		}
		p2Only.sweepPacks(ctx)
		clock = start.Add(2*DefaultTakeOver - time.Nanosecond)
		p2Only.sweepPacks(ctx)
		if len(s2.marked) != 0 {
			t.Fatalf("rank 2 worked before 2*TakeOver: %v", s2.marked)
		}
		clock = start.Add(2 * DefaultTakeOver)
		p2Only.sweepPacks(ctx)
		if !s2.done[s2.rows[0]] {
			t.Fatal("rank 2 did not take over at 2*TakeOver")
		}
	})

	t.Run("custom_takeover_and_validation", func(t *testing.T) {
		if _, err := NewPending(PendingConfig{
			Store: &droppings{}, Records: &fakeTopic{}, Every: time.Second, Limit: 1, Wait: time.Second,
			Alert: func(string, string) {}, TakeOver: -time.Second,
		}); err == nil {
			t.Fatal("negative TakeOver was accepted")
		}
		s := newFleetPendingStore(1, 1)
		clock := start
		p, err := NewPending(PendingConfig{
			Store: s.forMember("r1"), Records: &fakeTopic{}, Every: time.Hour, Limit: 5, Wait: time.Second,
			Workers: 1, TakeOver: 30 * time.Second, Clock: func() time.Time { return clock },
			Alert: func(string, string) {}, Rank: func(string) (int, int) { return 1, 2 },
		})
		if err != nil {
			t.Fatal(err)
		}
		p.sweepPacks(ctx)
		clock = start.Add(30*time.Second - time.Nanosecond)
		p.sweepPacks(ctx)
		if len(s.marked) != 0 {
			t.Fatal("worked before custom TakeOver")
		}
		clock = start.Add(30 * time.Second)
		p.sweepPacks(ctx)
		if !s.done[s.rows[0]] {
			t.Fatal("did not take over at custom TakeOver")
		}
		// Rank returning of=0 falls back to working immediately.
		sZero := newFleetPendingStore(1, 1)
		pZero, err := NewPending(PendingConfig{
			Store: sZero.forMember("z"), Records: &fakeTopic{}, Every: time.Hour, Limit: 5, Wait: time.Second,
			Workers: 1, Clock: func() time.Time { return clock },
			Alert: func(string, string) {}, Rank: func(string) (int, int) { return 0, 0 },
		})
		if err != nil {
			t.Fatal(err)
		}
		pZero.sweepPacks(ctx)
		if !sZero.done[sZero.rows[0]] {
			t.Fatal("of=0 did not fall back to working immediately")
		}
	})
}

type readOnlyPending struct {
	*fleetPendingStore
}

type fixedMemberPending struct {
	*readOnlyPending
	member string
}

func (f fixedMemberPending) PendingPacks(_ context.Context, after store.PendingPack, limit int) ([]store.PendingPack, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	var page []store.PendingPack
	for _, r := range f.rows {
		if keyAfter(r, after) && len(page) < limit {
			page = append(page, r)
		}
	}
	return page, nil
}

func (f fixedMemberPending) LoadWinners(ctx context.Context, ref store.LeaseRef) ([]store.Pack, time.Time, error) {
	return f.fleetPendingStore.forMember(f.member).LoadWinners(ctx, ref)
}

func (f fixedMemberPending) WriteRecords(ctx context.Context, rs []store.LeaseRecord) error {
	return f.fleetPendingStore.forMember(f.member).WriteRecords(ctx, rs)
}

func (f fixedMemberPending) DropStaged(ctx context.Context, ks ...store.StagedKey) error {
	return f.fleetPendingStore.forMember(f.member).DropStaged(ctx, ks...)
}

func (f fixedMemberPending) RetiredStaged(ctx context.Context, limit int) ([]store.StagedKey, error) {
	return f.fleetPendingStore.forMember(f.member).RetiredStaged(ctx, limit)
}

func (f fixedMemberPending) MarkPackDone(ctx context.Context, ref store.LeaseRef, v int64) (bool, error) {
	return f.fleetPendingStore.forMember(f.member).MarkPackDone(ctx, ref, v)
}

// TestPendingLeftToOthersKeepsFirstSightAndAlertsOverdue: a pack left to
// another process keeps its time of first sight over sweeps and is still told
// as overdue at Overdue, and again an hour later, without being worked.
func TestPendingLeftToOthersKeepsFirstSightAndAlertsOverdue(t *testing.T) {
	ctx := context.Background()
	s := newFleetPendingStore(1, 1)
	clock := start
	var alerts []string
	// rank 10 with TakeOver 10m means take-over waits 100m, well past Overdue
	// (10m) and the repeat alert (1h10m).
	p, err := NewPending(PendingConfig{
		Store: s.forMember("observer"), Records: &fakeTopic{}, Every: time.Hour, Limit: 5, Wait: time.Second,
		Workers: 1, Overdue: 10 * time.Minute, TakeOver: 10 * time.Minute,
		Clock: func() time.Time { return clock },
		Alert: func(subject, what string) { alerts = append(alerts, subject+": "+what) },
		Rank:  func(string) (int, int) { return 10, 11 },
	})
	if err != nil {
		t.Fatal(err)
	}
	key := packKey(s.rows[0].Ref, s.rows[0].CommitVersion)

	p.sweepPacks(ctx) // first seen at start
	clock = start.Add(5 * time.Minute)
	p.sweepPacks(ctx) // still not worked; firstSaw must remain start
	if got := p.firstSaw[key]; !got.Equal(start) {
		t.Fatalf("firstSaw changed to %v, want %v", got, start)
	}
	clock = start.Add(10 * time.Minute)
	p.sweepPacks(ctx) // exactly Overdue: not yet past it
	if len(alerts) != 0 {
		t.Fatalf("told at Overdue: %v", alerts)
	}
	clock = start.Add(10*time.Minute + time.Second)
	p.sweepPacks(ctx)
	want := []string{key + ": " + AlertPendingWorkOverdue}
	if !slices.Equal(alerts, want) {
		t.Fatalf("told %v, want %v", alerts, want)
	}
	clock = start.Add(time.Hour + 10*time.Minute + time.Second)
	p.sweepPacks(ctx)
	if len(alerts) != 2 || alerts[1] != want[0] {
		t.Fatalf("repeat overdue alert: %v", alerts)
	}
	if len(s.loads) != 0 || len(s.marked) != 0 {
		t.Fatalf("observer worked pack left to others: loads=%v marked=%v", s.loads, s.marked)
	}
	// Once another process finishes the pack, the next sweep forgets it.
	s.done[s.rows[0]] = true
	p.sweepPacks(ctx)
	if len(p.firstSaw) != 0 || len(p.told) != 0 {
		t.Fatalf("pack not forgotten once done: firstSaw=%v told=%v", p.firstSaw, p.told)
	}
}

// TestDropRetiredScalesWithMemberCount: dropRetired runs on the first sweep,
// then each DropEvery times the number of members with the role, adjusting
// when membership changes and dropping at once if the clock moves back.
func TestDropRetiredScalesWithMemberCount(t *testing.T) {
	ctx := context.Background()
	clock := start
	of := 3
	d := &droppings{}
	p, err := NewPending(PendingConfig{
		Store: d, Records: &fakeTopic{}, Every: time.Second, Limit: 1, Wait: time.Second,
		DropEvery: 10 * time.Second, Alert: func(string, string) {},
		Clock: func() time.Time { return clock },
		Rank:  func(string) (int, int) { return 0, of },
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, step := range []struct {
		at    time.Duration
		of    int
		drops int
	}{
		{0, 3, 1},
		{10 * time.Second, 3, 1},
		{20 * time.Second, 3, 1},
		{30*time.Second - time.Nanosecond, 3, 1},
		{30 * time.Second, 3, 2},
		{39 * time.Second, 1, 2}, // shrank to 1 member, 9s < 10s
		{40 * time.Second, 1, 3}, // 10s >= 1*10s
		{50 * time.Second, 0, 4}, // of=0 falls back to 1
		{35 * time.Second, 3, 5}, // clock went back
	} {
		clock = start.Add(step.at)
		of = step.of
		p.sweep(ctx)
		if d.retired != step.drops {
			t.Fatalf("at %v with of=%d: %d drops, want %d", step.at, step.of, d.retired, step.drops)
		}
	}
}
