package frontdoor

import (
	"bytes"
	"cmp"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

var key = bytes.Repeat([]byte{7}, MinKeySize)

var start = time.Date(2026, 10, 8, 12, 0, 0, 0, time.UTC)

func endsWithinAMinute(t *testing.T) {
	guard := time.AfterFunc(time.Minute, func() { panic(t.Name() + " is not over after a minute") })
	t.Cleanup(func() { guard.Stop() })
}

var errInjected = errors.New("a failure the test injected")

// events is what the fakes did, in order, so a test can hold the front
// door to an order: "publish <auth>", "owner <address> <what>", "append
// <record ID> <cause>", "disposition <auth>".
type events struct {
	mu   sync.Mutex
	list []string
}

func (e *events) add(format string, args ...any) {
	e.mu.Lock()
	defer e.mu.Unlock()
	e.list = append(e.list, fmt.Sprintf(format, args...))
}

func (e *events) all() []string {
	e.mu.Lock()
	defer e.mu.Unlock()
	return append([]string(nil), e.list...)
}

// fakeOwners answers as each address's owner is set to: unreachable,
// holding the call until its context ends, or with the answer set for it
// (an authorize's by shard).
type fakeOwners struct {
	ev          *events
	unreachable map[string]bool
	holding     map[string]bool
	// pinging, when set, hears of each ping, which then waits for pingGate.
	pinging    chan string
	pingGate   chan struct{}
	admitted   map[int64]OwnerAdmitted
	heartbeat  HeartbeatAnswer
	terminal   OwnerTerminalAnswer
	decided    OwnerTerminalAnswer
	heartbeats []OwnerHeartbeat
	terminals  []OwnerTerminal
	authorizes []OwnerAuthorize
}

func (f *fakeOwners) reach(ctx context.Context, address string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if f.holding[address] {
		<-ctx.Done()
		return ctx.Err()
	}
	if f.unreachable[address] {
		return ErrUnreachable
	}
	return nil
}

func (f *fakeOwners) Authorize(ctx context.Context, address string, req OwnerAuthorize) (OwnerAdmitted, error) {
	f.ev.add("owner %s authorize %d", address, req.Shard)
	f.authorizes = append(f.authorizes, req)
	if err := f.reach(ctx, address); err != nil {
		return OwnerAdmitted{}, err
	}
	return f.admitted[req.Shard], nil
}

func (f *fakeOwners) Heartbeat(ctx context.Context, address string, req OwnerHeartbeat) (HeartbeatAnswer, error) {
	f.ev.add("owner %s heartbeat", address)
	f.heartbeats = append(f.heartbeats, req)
	if err := f.reach(ctx, address); err != nil {
		return HeartbeatAnswer{}, err
	}
	return f.heartbeat, nil
}

func (f *fakeOwners) Decided(ctx context.Context, address string, req OwnerDecided) (OwnerTerminalAnswer, error) {
	f.ev.add("owner %s decided %s %s", address, req.Lease, req.Auth)
	if err := f.reach(ctx, address); err != nil {
		return OwnerTerminalAnswer{}, err
	}
	return f.decided, nil
}

func (f *fakeOwners) Ping(ctx context.Context, address string) error {
	f.ev.add("owner %s ping", address)
	if f.pinging != nil {
		f.pinging <- address
		<-f.pingGate
	}
	return f.reach(ctx, address)
}

func (f *fakeOwners) Terminal(ctx context.Context, address string, req OwnerTerminal) (OwnerTerminalAnswer, error) {
	f.ev.add("owner %s %s", address, req.Kind)
	f.terminals = append(f.terminals, req)
	if err := f.reach(ctx, address); err != nil {
		return OwnerTerminalAnswer{}, err
	}
	return f.terminal, nil
}

type fakeStore struct {
	ev          *events
	appended    []store.DrainTerminal
	refuse      bool
	hadRow      bool
	failAppend  bool
	disposition store.Disposition
	failDisp    bool
	written     store.Disposition
	failWritten bool
	// holdDisp holds each disposition read until its context ends.
	holdDisp   bool
	failRevoke int
	// With a gate, a revocation tells revoking, waits for its context to
	// end, closes canceled, waits for the gate, and tells revoked.
	// onRevoke runs in each.
	gate, canceled    chan struct{}
	cancelOnce        sync.Once
	revoking, revoked chan string
	onRevoke          func()
}

func (f *fakeStore) Append(_ context.Context, t store.DrainTerminal) (store.AppendResult, error) {
	f.ev.add("append %s %s", t.RecordID, t.Cause)
	if f.failAppend {
		return store.AppendResult{}, errInjected
	}
	f.appended = append(f.appended, t)
	if f.refuse {
		return store.AppendResult{Refused: store.RefusedClosed, HadRow: f.hadRow}, nil
	}
	return store.AppendResult{CommitTS: start, HadRow: f.hadRow}, nil
}

func (f *fakeStore) Revoke(ctx context.Context, ref store.LeaseRef) (bool, time.Time, error) {
	if f.gate != nil {
		f.revoking <- ref.LeaseID
		<-ctx.Done()
		if f.canceled != nil {
			f.cancelOnce.Do(func() { close(f.canceled) })
		}
		<-f.gate
		defer func() { f.revoked <- ref.LeaseID }()
	}
	if f.onRevoke != nil {
		f.onRevoke()
	}
	f.ev.add("revoke %s", ref.LeaseID)
	if f.failRevoke > 0 {
		f.failRevoke--
		return false, time.Time{}, errInjected
	}
	return true, start, nil
}

func (f *fakeStore) Disposition(ctx context.Context, authorization string) (store.Disposition, error) {
	f.ev.add("disposition %s", authorization)
	if f.holdDisp {
		<-ctx.Done()
		return store.Disposition{}, ctx.Err()
	}
	if err := ctx.Err(); err != nil || f.failDisp {
		return store.Disposition{}, cmp.Or(err, errInjected)
	}
	return f.disposition, nil
}

func (f *fakeStore) WrittenDisposition(_ context.Context, authorization string) (store.Disposition, error) {
	f.ev.add("written %s", authorization)
	if f.failWritten {
		return store.Disposition{}, errInjected
	}
	return f.written, nil
}

type answered struct{ err error }

func (a answered) Wait(context.Context) (string, error) { return "id", a.err }

type waitFunc func()

func (f waitFunc) Wait(context.Context) (string, error) { f(); return "id", nil }

// fakeRecords is the record topic: it keeps what it is handed, the slice
// itself, as a publisher does until its publish ends; and fails each, or
// holds its acknowledgement until the wait for it ends.
type fakeRecords struct {
	ev        *events
	fail      bool
	holding   bool
	published [][]byte
	origins   []string
	onPublish func()
	onWait    func()
	// slow, when set, is how long each acknowledgement takes, unless the
	// wait for it ends first.
	slow time.Duration
	// acks, when set, has each slow acknowledgement kept as an event too.
	acks bool
}

type held struct{}

func (held) Wait(ctx context.Context) (string, error) {
	<-ctx.Done()
	return "", ctx.Err()
}

// slowAck is an acknowledgement that takes its time, told of as it comes.
type slowAck struct {
	takes time.Duration
	came  func()
}

func (a slowAck) Wait(ctx context.Context) (string, error) {
	select {
	case <-time.After(a.takes):
		a.came()
		return "id", nil
	case <-ctx.Done():
		return "", ctx.Err()
	}
}

func (f *fakeRecords) Publish(authorization, kind, origin string, data []byte) Waiter {
	f.ev.add("publish %s %s", authorization, kind)
	if f.fail {
		return answered{errInjected}
	}
	f.published = append(f.published, data)
	f.origins = append(f.origins, origin)
	if f.onPublish != nil {
		f.onPublish()
	}
	if f.holding {
		return held{}
	}
	if f.onWait != nil {
		return waitFunc(f.onWait)
	}
	if f.slow > 0 {
		return slowAck{f.slow, func() {
			if f.acks {
				f.ev.add("acknowledged %s %s", authorization, kind)
			}
		}}
	}
	return answered{}
}

type fakeMembers struct{ view ring.View }

func (f fakeMembers) View() (ring.View, time.Time) { return f.view, f.view.ReadAt }

// owners is a view of live serving owners at the addresses.
func owners(addresses ...string) ring.View {
	v := ring.View{ReadAt: start}
	for _, a := range addresses {
		v.Members = append(v.Members, store.Member{Address: a, Epoch: 1, Roles: []string{ring.OwnerRole},
			State: store.Serving, Live: true})
	}
	return v
}

type doorFixture struct {
	ev      *events
	owners  *fakeOwners
	store   *fakeStore
	records *fakeRecords
	view    ring.View
	shards  int64
	door    *FrontDoor
}

func newDoor(t *testing.T, shards int64) *doorFixture {
	t.Helper()
	ev := &events{}
	f := &doorFixture{ev: ev, owners: &fakeOwners{ev: ev, unreachable: map[string]bool{}, admitted: map[int64]OwnerAdmitted{}},
		store: &fakeStore{ev: ev}, records: &fakeRecords{ev: ev}, view: owners("node-a", "node-b", "node-c"), shards: shards}
	door, err := New(Config{Enabled: everyWorkspace, Owners: f.owners, Store: f.store, Records: f.records, Members: fakeMembers{f.view}, Key: key,
		Shards: func(string) int64 { return f.shards }, OwnerWait: time.Second, PublishWait: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	f.door = door
	return f
}

// envelope is a sealed envelope for a hold at node-b.
func envelope(t *testing.T) (Envelope, string) {
	t.Helper()
	e := Envelope{Auth: "gwa-1", Workspace: "ws-1", Lease: "lease-1", Owner: "node-b", Estimate: 40, Stream: true,
		EndOfLife: start.Add(time.Hour)}
	sealed, err := Seal(key, e)
	if err != nil {
		t.Fatal(err)
	}
	return e, sealed
}

func (f *doorFixture) ownerOf(shard int64) string {
	m, ok := f.view.Owner(ring.ShardKey("ws-1", shard))
	if !ok {
		panic("no owner")
	}
	return m.Address
}

func checkEvents(t *testing.T, ev *events, want ...string) {
	t.Helper()
	if got := ev.all(); !reflect.DeepEqual(got, want) {
		t.Fatalf("events:\n%q\nwant\n%q", got, want)
	}
}

// TestAnAuthorizeGoesToItsShardsOwner: a request's own hash picks its
// workspace's shard, and the shard's owner by rendezvous hashing gets it,
// with all the authorize says of the hold: its estimate, whether it streams,
// its boot binding, and whether that boot declares the heartbeat at stream
// open.
func TestAnAuthorizeGoesToItsShardsOwner(t *testing.T) {
	bubble.Test(t, testAnAuthorizeGoesToItsShardsOwner)
}

func testAnAuthorizeGoesToItsShardsOwner(t *testing.T) {
	e, sealed := envelope(t)
	for _, k := range []int64{1, 4} {
		for _, open := range []bool{false, true} {
			f := newDoor(t, k)
			shard := pick("request-1", k)
			f.owners.admitted[shard] = OwnerAdmitted{Status: Admitted, Envelope: sealed, EndOfLife: start.Add(time.Hour)}
			got := f.door.Authorize(context.Background(), AuthorizeOf{Workspace: "ws-1", Request: "request-1",
				Estimate: 40, Stream: open, Boot: []byte("boot"), OpenHeartbeat: open})
			if want := (Authorized{Status: Admitted, Envelope: sealed, EndOfLife: start.Add(time.Hour), Lease: e.Lease}); got != want {
				t.Fatalf("K=%d: %+v, want %+v", k, got, want)
			}
			checkEvents(t, f.ev, fmt.Sprintf("owner %s authorize %d", f.ownerOf(shard), shard))
			want := []OwnerAuthorize{{Workspace: "ws-1", Shard: shard, Estimate: 40, Stream: open, Boot: []byte("boot"),
				OpenHeartbeat: open}}
			if !reflect.DeepEqual(f.owners.authorizes, want) {
				t.Fatalf("K=%d: the owner was sent %+v, want %+v", k, f.owners.authorizes, want)
			}
		}
	}
	seen := map[int64]bool{}
	for i := 0; i < 64; i++ {
		seen[pick(fmt.Sprint("request-", i), 4)] = true
	}
	if len(seen) != 4 {
		t.Fatalf("64 requests picked shards %v of 4", seen)
	}
}

// TestAShardWithoutRoomTriesOneOtherShard: a sharded workspace's request
// that its shard's owner cannot take, having no lease with room or not
// answering, goes to one other shard's owner, and then is Busy (§4.4).
func TestAShardWithoutRoomTriesOneOtherShard(t *testing.T) {
	bubble.Test(t, testAShardWithoutRoomTriesOneOtherShard)
}

func testAShardWithoutRoomTriesOneOtherShard(t *testing.T) {
	ctx := context.Background()
	a := AuthorizeOf{Workspace: "ws-1", Request: "request-1", Estimate: 40, Boot: []byte("boot")}
	shard := pick(a.Request, 4)
	other := (shard + 1) % 4

	_, sealed := envelope(t)

	f := newDoor(t, 4)
	f.owners.admitted[shard] = OwnerAdmitted{Status: Busy}
	f.owners.admitted[other] = OwnerAdmitted{Status: Admitted, Envelope: sealed}
	if got := f.door.Authorize(ctx, a); got.Status != Admitted || got.Envelope != sealed {
		t.Fatalf("the other shard's owner admitted it: %+v", got)
	}
	checkEvents(t, f.ev, fmt.Sprintf("owner %s authorize %d", f.ownerOf(shard), shard),
		fmt.Sprintf("owner %s authorize %d", f.ownerOf(other), other))

	f = newDoor(t, 4)
	f.owners.admitted[shard] = OwnerAdmitted{Status: Busy}
	f.owners.admitted[other] = OwnerAdmitted{Status: Busy}
	if got := f.door.Authorize(ctx, a); got.Status != Busy {
		t.Fatalf("two shards without room: %+v", got)
	}
	if n := len(f.ev.all()); n != 2 {
		t.Fatalf("%d owners asked, want 2: %q", n, f.ev.all())
	}

	f = newDoor(t, 4)
	f.owners.unreachable[f.ownerOf(shard)] = true
	f.owners.admitted[other] = OwnerAdmitted{Status: Admitted, Envelope: sealed}
	if f.ownerOf(shard) == f.ownerOf(other) {
		t.Fatal("the test needs the two shards at different owners")
	}
	if got := f.door.Authorize(ctx, a); got.Status != Admitted {
		t.Fatalf("an owner not reached, then the other shard's: %+v", got)
	}

	f = newDoor(t, 1)
	f.owners.admitted[0] = OwnerAdmitted{Status: Busy}
	if got := f.door.Authorize(ctx, a); got.Status != Busy {
		t.Fatalf("an unsharded workspace: %+v", got)
	}

	// A declared stream's request goes to the other shard's owner with its
	// declaration, after a busy owner and after one not reached.
	declared := a
	declared.Stream, declared.OpenHeartbeat = true, true
	for _, reached := range []bool{true, false} {
		d := newDoor(t, 4)
		if reached {
			d.owners.admitted[shard] = OwnerAdmitted{Status: Busy}
		} else {
			d.owners.unreachable[d.ownerOf(shard)] = true
		}
		d.owners.admitted[other] = OwnerAdmitted{Status: Admitted, Envelope: sealed}
		if got := d.door.Authorize(ctx, declared); got.Status != Admitted {
			t.Fatalf("a declared request at the other shard, the first reached %v: %+v", reached, got)
		}
		want := []OwnerAuthorize{
			{Workspace: "ws-1", Shard: shard, Estimate: 40, Stream: true, Boot: []byte("boot"), OpenHeartbeat: true},
			{Workspace: "ws-1", Shard: other, Estimate: 40, Stream: true, Boot: []byte("boot"), OpenHeartbeat: true},
		}
		if !reflect.DeepEqual(d.owners.authorizes, want) {
			t.Fatalf("the first reached %v: the owners were sent %+v, want %+v", reached, d.owners.authorizes, want)
		}
	}
	if n := len(f.ev.all()); n != 1 {
		t.Fatalf("an unsharded workspace asked %d owners: %q", n, f.ev.all())
	}

	f = newDoor(t, 4)
	f.owners.admitted[shard] = OwnerAdmitted{Status: Invalid}
	if got := f.door.Authorize(ctx, a); got.Status != Invalid {
		t.Fatalf("an authorize its owner cannot take: %+v", got)
	}
	if n := len(f.ev.all()); n != 1 {
		t.Fatalf("an authorize its owner cannot take went to %d owners", n)
	}

	f = newDoor(t, 4)
	f.view = ring.View{ReadAt: start}
	door, err := New(Config{Enabled: everyWorkspace, Owners: f.owners, Store: f.store, Records: f.records, Members: fakeMembers{f.view}, Key: key,
		Shards: func(string) int64 { return 4 }, OwnerWait: time.Second, PublishWait: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	if got := door.Authorize(ctx, a); got.Status != Busy || len(f.ev.all()) != 0 {
		t.Fatalf("no owners: %+v, %q", got, f.ev.all())
	}
}

// TestAHeartbeatGoesToItsEnvelopesOwner: a heartbeat goes to the owner and
// lease its envelope names; one whose owner does not answer gets Retry; one
// whose envelope's seal does not hold goes nowhere.
func TestAHeartbeatGoesToItsEnvelopesOwner(t *testing.T) {
	bubble.Test(t, testAHeartbeatGoesToItsEnvelopesOwner)
}

func testAHeartbeatGoesToItsEnvelopesOwner(t *testing.T) {
	ctx := context.Background()
	e, sealed := envelope(t)
	hb := HeartbeatOf{Envelope: sealed, GatewaySeq: 3, Hash: []byte("hash"), Usage: 7, Running: 12,
		Echoed: start.Add(time.Minute), Basis: []byte("basis")}

	f := newDoor(t, 1)
	f.owners.heartbeat = HeartbeatAnswer{Status: Accepted, Deadline: start.Add(2 * time.Minute)}
	if got := f.door.Heartbeat(ctx, hb); got != f.owners.heartbeat {
		t.Fatalf("the owner's answer: %+v", got)
	}
	want := OwnerHeartbeat{Lease: e.Lease, Auth: e.Auth, GatewaySeq: 3, Hash: []byte("hash"), Usage: 7, Running: 12,
		Echoed: start.Add(time.Minute), Basis: []byte("basis")}
	if len(f.owners.heartbeats) != 1 || !reflect.DeepEqual(f.owners.heartbeats[0], want) {
		t.Fatalf("forwarded %+v, want %+v", f.owners.heartbeats, want)
	}
	checkEvents(t, f.ev, "owner node-b heartbeat")

	f = newDoor(t, 1)
	f.owners.unreachable["node-b"] = true
	if got := f.door.Heartbeat(ctx, hb); got.Status != Retry {
		t.Fatalf("an owner not reached: %+v", got)
	}

	f = newDoor(t, 1)
	bad := hb
	bad.Envelope = sealed[:len(sealed)-2] + "AA"
	if got := f.door.Heartbeat(ctx, bad); got.Status != Invalid || len(f.ev.all()) != 0 {
		t.Fatalf("an envelope whose seal does not hold: %+v, %q", got, f.ev.all())
	}
}

// settle is the tests' settle of 55 under the envelope.
func settle(sealed string) SettleOf {
	return SettleOf{Envelope: sealed, Charge: 55, Full: []byte(`{"full":"record"}`), Money: []byte(`{"cost":55}`)}
}

func digestOf(b []byte) []byte {
	d := sha256.Sum256(b)
	return d[:]
}

// TestASettlesFullRecordIsPublishedFirst: a settle's full record goes to
// the record topic, keyed by its authorization, and only once that is
// acknowledged does the settle go on, with the record's digest; the owner's
// winner is the answer. A publish that fails sends nothing on.
func TestASettlesFullRecordIsPublishedFirst(t *testing.T) {
	bubble.Test(t, testASettlesFullRecordIsPublishedFirst)
}

func testASettlesFullRecordIsPublishedFirst(t *testing.T) {
	ctx := context.Background()
	e, sealed := envelope(t)
	s := settle(sealed)

	f := newDoor(t, 1)
	f.owners.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
	if got := f.door.Settle(ctx, s); !reflect.DeepEqual(got, TerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}) {
		t.Fatalf("the owner's winner: %+v", got)
	}
	checkEvents(t, f.ev, "publish gwa-1 "+settlelog.FullRecord, "owner node-b settle")
	want := OwnerTerminal{Lease: e.Lease, Auth: e.Auth, Kind: record.Settle, Charge: 55, Digest: digestOf(s.Full)}
	if !reflect.DeepEqual(f.owners.terminals, []OwnerTerminal{want}) {
		t.Fatalf("forwarded %+v, want %+v", f.owners.terminals, want)
	}
	if !reflect.DeepEqual(f.records.published, [][]byte{s.Full}) {
		t.Fatalf("published %q", f.records.published)
	}

	f = newDoor(t, 1)
	f.records.fail = true
	if got := f.door.Settle(ctx, s); got.Status != Failed {
		t.Fatalf("a full record not published: %+v", got)
	}
	checkEvents(t, f.ev, "publish gwa-1 "+settlelog.FullRecord)

	// A publish that outlives its request publishes what the request
	// stated, though the caller then reuses its buffer.
	{
		f := newDoor(t, 1)
		f.records.holding = true
		reused := settle(sealed)
		wctx, cancel := context.WithTimeout(ctx, 20*time.Millisecond)
		began := time.Now()
		got := f.door.Settle(wctx, reused)
		cancel()
		copy(reused.Full, "xxxxxxxxxxxxxxxxx")
		if got.Status != Failed || time.Since(began) != 20*time.Millisecond || len(f.records.published) != 1 || string(f.records.published[0]) != `{"full":"record"}` {
			t.Fatalf("a publish past its wait: %+v after %v, published %q", got, time.Since(began), f.records.published)
		}
	}

	for _, bad := range []SettleOf{{Envelope: "v1.x.y", Charge: 1, Full: s.Full, Money: s.Money},
		{Envelope: sealed, Charge: -1, Full: s.Full, Money: s.Money}, {Envelope: sealed, Charge: 1, Money: s.Money},
		{Envelope: sealed, Charge: 1, Full: s.Full}} {
		f = newDoor(t, 1)
		if got := f.door.Settle(ctx, bad); got.Status != Invalid || len(f.ev.all()) != 0 {
			t.Fatalf("%+v: %+v, %q", bad, got, f.ev.all())
		}
	}
}

// TestATerminalTheOwnerDoesNotTakeGoesToTheDrainLog: a terminal whose owner
// cannot be reached, or answers that it may never publish it, is appended
// to its lease's drain log at once, with the estimate its envelope carries
// and the cause, and answered Recorded (§4.3, §4.5). The owner's other
// answers are the answer, and append nothing.
func TestATerminalTheOwnerDoesNotTakeGoesToTheDrainLog(t *testing.T) {
	bubble.Test(t, testATerminalTheOwnerDoesNotTakeGoesToTheDrainLog)
}

func testATerminalTheOwnerDoesNotTakeGoesToTheDrainLog(t *testing.T) {
	ctx := context.Background()
	e, sealed := envelope(t)
	s := settle(sealed)
	id := rowID(OwnerTerminal{Kind: record.Settle, Charge: 55, Digest: digestOf(s.Full)}, s.Money)
	if !strings.HasPrefix(id, "settle-") || len(id) != len("settle-")+32 {
		t.Fatalf("a settle's row ID %q", id)
	}
	row := func(cause string) store.DrainTerminal {
		return store.DrainTerminal{Ref: store.LeaseRef{Workspace: e.Workspace, LeaseID: e.Lease},
			AuthorizationID: e.Auth, RecordID: id, Kind: "settle", Charge: 55, Estimate: 40,
			Digest: digestOf(s.Full), Money: s.Money, Cause: cause,
			PublishBegan: start, PublishAcked: start}
	}

	f := newDoor(t, 1)
	f.door.cfg.Clock = func() time.Time { return start }
	f.owners.unreachable["node-b"] = true
	if got := f.door.Settle(ctx, s); got.Status != Recorded {
		t.Fatalf("an owner not reached: %+v", got)
	}
	checkEvents(t, f.ev, "publish gwa-1 "+settlelog.FullRecord, "owner node-b settle", "append "+id+" unreachable")
	if !reflect.DeepEqual(f.store.appended, []store.DrainTerminal{row("unreachable")}) {
		t.Fatalf("appended %+v, want %+v", f.store.appended, row("unreachable"))
	}

	f = newDoor(t, 1)
	f.door.cfg.Clock = func() time.Time { return start }
	f.owners.terminal = OwnerTerminalAnswer{Status: PastCutoff}
	if got := f.door.Settle(ctx, s); got.Status != Recorded {
		t.Fatalf("an owner past its cutoff: %+v", got)
	}
	if !reflect.DeepEqual(f.store.appended, []store.DrainTerminal{row("past_cutoff")}) {
		t.Fatalf("appended %+v, want %+v", f.store.appended, row("past_cutoff"))
	}

	for _, answer := range []Status{Recorded, Failed, Invalid} {
		f = newDoor(t, 1)
		f.owners.terminal = OwnerTerminalAnswer{Status: answer}
		if got := f.door.Settle(ctx, s); got.Status != answer || len(f.store.appended) != 0 {
			t.Fatalf("the owner's %s: %+v, appended %+v", answer, got, f.store.appended)
		}
	}

	// A retry of the settle names the same row, through any front door;
	// a settle that differs in anything it states names its own.
	f = newDoor(t, 1)
	f.owners.unreachable["node-b"] = true
	f.door.Settle(ctx, s)
	f.door.Settle(ctx, s)
	other := s
	other.Money = []byte(`{"cost":56}`)
	f.door.Settle(ctx, other)
	other = s
	other.Charge = 56
	f.door.Settle(ctx, other)
	other = s
	other.Full = []byte(`{"full":"compacted"}`)
	f.door.Settle(ctx, other)
	ids := map[string]int{}
	for _, row := range f.store.appended {
		ids[row.RecordID]++
	}
	if len(f.store.appended) != 5 || len(ids) != 4 || ids[id] != 2 {
		t.Fatalf("a retried settle and three others: %+v", ids)
	}
}

// TestASettleAskedOfItsOwnerAloneIsNeverInTheDrainLog: SettleByOwner publishes
// the full record and asks the owner as Settle does, and gives the same answers.
// Where Settle would write the drain log, it writes nothing, and answers Failed
// and why.
func TestASettleAskedOfItsOwnerAloneIsNeverInTheDrainLog(t *testing.T) {
	bubble.Test(t, testASettleAskedOfItsOwnerAloneIsNeverInTheDrainLog)
}

func testASettleAskedOfItsOwnerAloneIsNeverInTheDrainLog(t *testing.T) {
	synctest.Wait()
	ctx := context.Background()
	_, sealed := envelope(t)
	s := settle(sealed)
	won := OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
	for name, c := range map[string]struct {
		owner       OwnerTerminalAnswer
		unreachable bool
		holding     bool
		want        TerminalAnswer
		cause       string
	}{
		"its win":            {owner: won, want: TerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}},
		"another's win":      {owner: OwnerTerminalAnswer{Status: Won, Kind: record.Refund}, want: TerminalAnswer{Status: Won, Kind: record.Refund}},
		"recorded":           {owner: OwnerTerminalAnswer{Status: Recorded}, want: TerminalAnswer{Status: Recorded}},
		"failed":             {owner: OwnerTerminalAnswer{Status: Failed}, want: TerminalAnswer{Status: Failed}},
		"past its cutoff":    {owner: OwnerTerminalAnswer{Status: PastCutoff}, want: TerminalAnswer{Status: Failed}, cause: "past_cutoff"},
		"an owner not there": {unreachable: true, want: TerminalAnswer{Status: Failed}, cause: "unreachable"},
		"an owner holding":   {holding: true, want: TerminalAnswer{Status: Failed}, cause: "unreachable"},
	} {
		f := newDoor(t, 1)
		f.owners.terminal, f.owners.unreachable["node-b"] = c.owner, c.unreachable
		if c.holding {
			f.owners.holding = map[string]bool{"node-b": true}
		}
		got, cause := f.door.SettleByOwner(ctx, s)
		if !reflect.DeepEqual(got, c.want) || cause != c.cause {
			t.Errorf("%s: %+v because %q, want %+v because %q", name, got, cause, c.want, c.cause)
		}
		checkEvents(t, f.ev, "publish gwa-1 "+settlelog.FullRecord, "owner node-b settle")
		if len(f.store.appended) != 0 {
			t.Errorf("%s: the drain log has %+v", name, f.store.appended)
		}
	}

	f := newDoor(t, 1)
	f.records.fail = true
	if got, cause := f.door.SettleByOwner(ctx, s); got.Status != Failed || cause != "" {
		t.Errorf("a full record not published: %+v because %q", got, cause)
	}
	checkEvents(t, f.ev, "publish gwa-1 "+settlelog.FullRecord)
	f = newDoor(t, 1)
	if got, cause := f.door.SettleByOwner(ctx, SettleOf{Envelope: sealed, Charge: 1, Full: s.Full}); got.Status != Invalid || cause != "" {
		t.Errorf("a settle without its money: %+v because %q", got, cause)
	}
	checkEvents(t, f.ev)
}

// TestARefundGoesToTheDrainLogWithoutAFullRecord: a refund publishes no full
// record, and its row is named for its kind.
func TestARefundGoesToTheDrainLogWithoutAFullRecord(t *testing.T) {
	bubble.Test(t, testARefundGoesToTheDrainLogWithoutAFullRecord)
}

func testARefundGoesToTheDrainLogWithoutAFullRecord(t *testing.T) {
	ctx := context.Background()
	e, sealed := envelope(t)
	f := newDoor(t, 1)
	f.owners.unreachable["node-b"] = true
	if got := f.door.Refund(ctx, RefundOf{Envelope: sealed, Money: []byte(`{"cost":0}`)}); got.Status != Recorded {
		t.Fatalf("a refund whose owner is not reached: %+v", got)
	}
	id := rowID(OwnerTerminal{Kind: record.Refund}, []byte(`{"cost":0}`))
	if !strings.HasPrefix(id, "refund-") || id == rowID(OwnerTerminal{Kind: record.Refund}, []byte(`{"cost":1}`)) {
		t.Fatalf("a refund's row ID %q", id)
	}
	checkEvents(t, f.ev, "owner node-b refund", "append "+id+" unreachable")
	want := store.DrainTerminal{Ref: store.LeaseRef{Workspace: e.Workspace, LeaseID: e.Lease}, AuthorizationID: e.Auth,
		RecordID: id, Kind: "refund", Estimate: 40, Money: []byte(`{"cost":0}`), Cause: "unreachable"}
	if !reflect.DeepEqual(f.store.appended, []store.DrainTerminal{want}) {
		t.Fatalf("appended %+v, want %+v", f.store.appended, want)
	}
	if got := f.door.Refund(ctx, RefundOf{Envelope: sealed}); got.Status != Invalid {
		t.Fatalf("a refund without money fields: %+v", got)
	}
}

// TestAClosedLeasesTerminalIsAnsweredFromItsDisposition: the drain log
// refuses a closed lease's terminal, and the authorization's disposition
// answers, as today's already_settled does (§4.5). An append or a
// disposition that fails is an error the gateway retries.
func TestAClosedLeasesTerminalIsAnsweredFromItsDisposition(t *testing.T) {
	bubble.Test(t, testAClosedLeasesTerminalIsAnsweredFromItsDisposition)
}

func testAClosedLeasesTerminalIsAnsweredFromItsDisposition(t *testing.T) {
	ctx := context.Background()
	_, sealed := envelope(t)
	f := newDoor(t, 1)
	f.owners.unreachable["node-b"] = true
	f.store.refuse = true
	f.store.disposition = store.Disposition{Outcome: "reaped_snapshot", Cost: spanner.NullInt64{Int64: 31, Valid: true},
		From: "winner"}
	want := TerminalAnswer{Status: Settled, Outcome: "reaped_snapshot", Cost: 31, CostKnown: true}
	if got := f.door.Settle(ctx, settle(sealed)); !reflect.DeepEqual(got, want) {
		t.Fatalf("a closed lease: %+v, want %+v", got, want)
	}
	if last := f.ev.all()[len(f.ev.all())-1]; last != "disposition gwa-1" {
		t.Fatalf("last %q", last)
	}
	f.store.disposition = store.Disposition{Outcome: "pending", From: "nowhere"}
	if got := f.door.Settle(ctx, settle(sealed)); !reflect.DeepEqual(got, TerminalAnswer{Status: Settled, Outcome: "pending"}) {
		t.Fatalf("a closed lease with no winner known: %+v", got)
	}
	f.store.failDisp = true
	if got := f.door.Settle(ctx, settle(sealed)); got.Status != Failed {
		t.Fatalf("a disposition that failed: %+v", got)
	}
	f.store.failAppend = true
	if got := f.door.Settle(ctx, settle(sealed)); got.Status != Failed {
		t.Fatalf("an append that failed: %+v", got)
	}
}

// TestAGatewayThatStoppedWaitingAppendsNothing: a terminal whose request
// ended before its owner answered is not appended; the gateway retries it.
func TestAGatewayThatStoppedWaitingAppendsNothing(t *testing.T) {
	bubble.Test(t, testAGatewayThatStoppedWaitingAppendsNothing)
}

func testAGatewayThatStoppedWaitingAppendsNothing(t *testing.T) {
	_, sealed := envelope(t)
	f := newDoor(t, 1)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if got := f.door.Refund(ctx, RefundOf{Envelope: sealed, Money: []byte(`{}`)}); got.Status != Failed {
		t.Fatalf("an ended request: %+v", got)
	}
	if len(f.store.appended) != 0 {
		t.Fatalf("appended %+v", f.store.appended)
	}
}

// TestAWorkspaceNotEnabledIsOff: an authorize for a workspace the switch has
// not enabled is Off and reaches no owner, while one for an enabled
// workspace is taken as before.
func TestAWorkspaceNotEnabledIsOff(t *testing.T) {
	bubble.Test(t, testAWorkspaceNotEnabledIsOff)
}

func testAWorkspaceNotEnabledIsOff(t *testing.T) {
	ctx := context.Background()
	f := newDoor(t, 1)
	f.door.cfg.Enabled = func(ws string) bool { return ws == "ws-1" }
	_, sealed := envelope(t)
	f.owners.admitted[pick("request-1", 1)] = OwnerAdmitted{Status: Admitted, Envelope: sealed,
		EndOfLife: start.Add(time.Hour)}
	off := f.door.Authorize(ctx, AuthorizeOf{Workspace: "ws-2", Request: "request-1", Estimate: 40, Boot: []byte("boot")})
	if off != (Authorized{Status: Off}) {
		t.Fatalf("a workspace not enabled: %+v", off)
	}
	checkEvents(t, f.ev)
	on := f.door.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "request-1", Estimate: 40, Boot: []byte("boot")})
	if on.Status != Admitted {
		t.Fatalf("an enabled workspace: %+v", on)
	}
}

// rotated is the key a rotation moves to from key.
var rotated = bytes.Repeat([]byte{9}, MinKeySize)

// third is a key a rotation after the next moves to.
var third = bytes.Repeat([]byte{11}, MinKeySize)

// TestOpenWithTakesEitherKeyOfARotation: an envelope sealed with any key
// given opens with them, the last of three too, and one sealed with a key
// not given does not.
func TestOpenWithTakesEitherKeyOfARotation(t *testing.T) {
	e, _ := envelope(t)
	for _, sealer := range [][]byte{key, rotated, third} {
		sealed, err := Seal(sealer, e)
		if err != nil {
			t.Fatal(err)
		}
		if got, err := OpenWith([][]byte{key, rotated, third}, sealed); err != nil || got != e {
			t.Fatalf("sealed with %x: %+v %v", sealer[0], got, err)
		}
	}
	other, err := Seal(bytes.Repeat([]byte{8}, MinKeySize), e)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := OpenWith([][]byte{key, rotated}, other); err != ErrSeal {
		t.Fatalf("a key not given: %v", err)
	}
}

// TestARotationsPhasesOverlap: in a rotation's first phase a node seals with
// the old key and accepts the new, in its second it seals with the new and
// accepts the old, and in a deploy's overlap a node of either phase takes
// the other's envelopes; a node that accepts no other key refuses one sealed
// with it. And a closed lease's terminal, sealed before the rotation and
// retried after it, is answered from its disposition, not refused.
func TestARotationsPhasesOverlap(t *testing.T) {
	bubble.Test(t, testARotationsPhasesOverlap)
}

func testARotationsPhasesOverlap(t *testing.T) {
	ctx := context.Background()
	e, _ := envelope(t)
	sealedWith := func(k []byte) string {
		t.Helper()
		s, err := Seal(k, e)
		if err != nil {
			t.Fatal(err)
		}
		return s
	}
	door := func(seal []byte, accept ...[]byte) *doorFixture {
		t.Helper()
		f := newDoor(t, 1)
		f.door.cfg.Key, f.door.cfg.Accept = seal, accept
		f.owners.unreachable["node-b"] = true
		return f
	}
	first, second, both := door(key, rotated), door(rotated, key), door(third, key, rotated)
	for name, c := range map[string]struct {
		f      *doorFixture
		sealer []byte
	}{"the first phase takes the second's": {first, rotated}, "the second phase takes the first's": {second, key},
		"a node accepting two keys takes the second's": {both, rotated}} {
		// The envelope's owner is unreachable: a settle and a refund go to
		// the drain log, and a heartbeat is answered Retry, none refused.
		sealed := sealedWith(c.sealer)
		if got := c.f.door.Settle(ctx, settle(sealed)); got.Status != Recorded {
			t.Errorf("%s, a settle: %+v", name, got)
		}
		if got := c.f.door.Refund(ctx, RefundOf{Envelope: sealed, Money: []byte(`{"cost":0}`)}); got.Status != Recorded {
			t.Errorf("%s, a refund: %+v", name, got)
		}
		if got := c.f.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 1}); got.Status != Retry {
			t.Errorf("%s, a heartbeat: %+v", name, got)
		}
	}
	unrotated := door(rotated)
	sealed := sealedWith(key)
	if got := unrotated.door.Settle(ctx, settle(sealed)); got.Status != Invalid {
		t.Errorf("a node that accepts no other key took the old one's settle: %+v", got)
	}
	if got := unrotated.door.Refund(ctx, RefundOf{Envelope: sealed, Money: []byte(`{"cost":0}`)}); got.Status != Invalid {
		t.Errorf("a node that accepts no other key took the old one's refund: %+v", got)
	}
	if got := unrotated.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 1}); got.Status != Invalid {
		t.Errorf("a node that accepts no other key took the old one's heartbeat: %+v", got)
	}
	late := door(rotated, key)
	late.store.refuse = true
	late.store.disposition = store.Disposition{Outcome: "settled", Cost: spanner.NullInt64{Int64: 55, Valid: true},
		From: "winner"}
	want := TerminalAnswer{Status: Settled, Outcome: "settled", Cost: 55, CostKnown: true}
	if got := late.door.Settle(ctx, settle(sealedWith(key))); !reflect.DeepEqual(got, want) {
		t.Errorf("a closed lease's late retry, sealed before the rotation: %+v, want %+v", got, want)
	}
}

// TestAnAcceptedKeyIsAWholeKey: a key accepted beside the fleet's is at
// least as long as the fleet's must be.
func TestAnAcceptedKeyIsAWholeKey(t *testing.T) {
	bubble.Test(t, testAnAcceptedKeyIsAWholeKey)
}

func testAnAcceptedKeyIsAWholeKey(t *testing.T) {
	f := newDoor(t, 1)
	cfg := f.door.cfg
	cfg.Accept = [][]byte{rotated, rotated[:MinKeySize-1]}
	if _, err := New(cfg); err == nil {
		t.Fatal("a short accepted key is taken")
	}
	cfg.Accept = [][]byte{rotated}
	if _, err := New(cfg); err != nil {
		t.Fatalf("a whole accepted key: %v", err)
	}
}

// TestAuthorizeReturnsLeaseFromEnvelope verifies that FrontDoor.Authorize
// returns the lease id carried inside the owner's sealed envelope (sealed
// with either the primary key or an accepted rotated key), omits Lease for
// non-admitted statuses, and answers Failed (never Admitted without a lease,
// counted under Failures.AdmitEnvelope) when OpenWith fails.
//
// This replaces the earlier expectation that an unopenable envelope answered
// Admitted with an empty Lease: an upgraded front door must never emit an
// unguarded admission whose envelope it cannot open, or Python would write a
// NULL lease_id row after every writer upgraded and defeat section 4.1's
// backfill guarantee.
func TestAuthorizeReturnsLeaseFromEnvelope(t *testing.T) {
	bubble.Test(t, testAuthorizeReturnsLeaseFromEnvelope)
}

func testAuthorizeReturnsLeaseFromEnvelope(t *testing.T) {
	ctx := context.Background()
	leaseID := store.NewLeaseID()
	sealedPrimary, err := Seal(key, Envelope{
		Auth: "gwa-1", Workspace: "ws-1", Lease: leaseID, Owner: "node-a",
		Estimate: 40, EndOfLife: start.Add(time.Hour),
	})
	if err != nil {
		t.Fatal(err)
	}
	f := newDoor(t, 1)
	f.owners.admitted[0] = OwnerAdmitted{Status: Admitted, Envelope: sealedPrimary, EndOfLife: start.Add(time.Hour)}
	got := f.door.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "req-1", Estimate: 40, Boot: []byte("boot")})
	if got.Status != Admitted || got.Lease != leaseID {
		t.Fatalf("primary key envelope: %+v, want lease %q", got, leaseID)
	}

	// Accepted rotated key: an owner still sealing with the previous key
	// still populates Lease in the front door's answer.
	sealedRotated, err := Seal(rotated, Envelope{
		Auth: "gwa-2", Workspace: "ws-1", Lease: leaseID, Owner: "node-a",
		Estimate: 40, EndOfLife: start.Add(time.Hour),
	})
	if err != nil {
		t.Fatal(err)
	}
	cfg := f.door.cfg
	cfg.Accept = [][]byte{rotated}
	rotDoor, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	f.owners.admitted[0] = OwnerAdmitted{Status: Admitted, Envelope: sealedRotated, EndOfLife: start.Add(time.Hour)}
	got = rotDoor.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "req-2", Estimate: 40, Boot: []byte("boot")})
	if got.Status != Admitted || got.Lease != leaseID {
		t.Fatalf("accepted rotated key envelope: %+v, want lease %q", got, leaseID)
	}

	// Unopenable envelope (corrupt string or unknown key) answers Failed,
	// never Admitted without a lease, and counts under Failures.AdmitEnvelope.
	unknownKey := bytes.Repeat([]byte{13}, MinKeySize)
	sealedUnknown, err := Seal(unknownKey, Envelope{
		Auth: "gwa-3", Workspace: "ws-1", Lease: leaseID, Owner: "node-a",
		Estimate: 40, EndOfLife: start.Add(time.Hour),
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, bad := range []struct {
		name string
		env  string
	}{
		{"corrupt", "not-an-envelope"},
		{"unknown key", sealedUnknown},
	} {
		sharded := newDoor(t, 4)
		shard := pick("req-3", 4)
		other := (shard + 1) % 4
		sharded.owners.admitted[shard] = OwnerAdmitted{Status: Admitted, Envelope: bad.env, EndOfLife: start.Add(time.Hour)}
		sharded.owners.admitted[other] = OwnerAdmitted{Status: Admitted, Envelope: sealedPrimary, EndOfLife: start.Add(time.Hour)}
		got = sharded.door.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "req-3", Estimate: 40, Boot: []byte("boot")})
		if got != (Authorized{Status: Failed}) {
			t.Fatalf("%s envelope: %+v, want Failed with empty envelope and lease", bad.name, got)
		}
		if tl := sharded.door.TakeTally(); tl.Failed.AdmitEnvelope != 1 {
			t.Fatalf("%s envelope tally: %+v, want AdmitEnvelope=1", bad.name, tl)
		}
		if n := len(sharded.owners.authorizes); n != 1 {
			t.Fatalf("%s envelope asked %d owners, want 1", bad.name, n)
		}
	}

	// Non-admitted status carries no lease id.
	f.owners.admitted[0] = OwnerAdmitted{Status: Busy}
	got = f.door.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "req-4", Estimate: 40, Boot: []byte("boot")})
	if got.Status != Busy || got.Lease != "" {
		t.Fatalf("busy status: %+v, want empty lease", got)
	}
}

// TestAnAppendWithAnEarlierRowAnswersFromItsRecord: an accepted append reads
// no disposition when it is the authorization's first, and after that answers
// from the authorization's written record, never from the read of its whole
// lease, which only a refused append needs.
func TestAnAppendWithAnEarlierRowAnswersFromItsRecord(t *testing.T) {
	ctx := context.Background()
	_, sealed := envelope(t)
	cost := func(c int64) spanner.NullInt64 { return spanner.NullInt64{Int64: c, Valid: true} }
	won := store.Disposition{Outcome: "settled", Cost: cost(55), From: "record", Digest: hash("winner")}
	recorded := TerminalAnswer{Status: Recorded}
	for _, tc := range []struct {
		name              string
		hadRow, snapshots bool
		digests           bool
		written           store.Disposition
		fail              bool
		reads             bool
		want              TerminalAnswer
	}{
		{name: "first row", written: won, want: recorded},
		{name: "pending", hadRow: true, reads: true, written: store.Disposition{Outcome: "pending", From: "nowhere"}, want: recorded},
		{name: "settled", hadRow: true, reads: true, written: won,
			want: TerminalAnswer{Status: Settled, Outcome: "settled", Cost: 55, CostKnown: true}},
		{name: "settled, with its digest", hadRow: true, digests: true, reads: true, written: won,
			want: TerminalAnswer{Status: Settled, Outcome: "settled", Cost: 55, CostKnown: true, Digest: hash("winner")}},
		{name: "refunded", hadRow: true, reads: true, written: store.Disposition{Outcome: "refunded", Cost: cost(0), From: "record"},
			want: TerminalAnswer{Status: Settled, Outcome: "refunded", CostKnown: true}},
		{name: "released", hadRow: true, reads: true, written: store.Disposition{Outcome: "released", Cost: cost(0), From: "record"},
			want: TerminalAnswer{Status: Settled, Outcome: "released", CostKnown: true}},
		{name: "reaped", hadRow: true, snapshots: true, reads: true,
			written: store.Disposition{Outcome: "reaped_snapshot", Cost: cost(31), From: "record", SnapshotSeq: cost(7), Snapshot: sampleSnapshot(31)},
			want: TerminalAnswer{Status: Settled, Outcome: "reaped_snapshot", Cost: 31, CostKnown: true,
				SnapshotSeq: int64Ptr(7), Snapshot: sampleSnapshot(31)}},
		{name: "a snapshot with no sequence", hadRow: true, snapshots: true, reads: true,
			written: store.Disposition{Outcome: "reaped_snapshot", Cost: cost(31), From: "record", Snapshot: sampleSnapshot(31)}, want: recorded},
		{name: "failed read", hadRow: true, reads: true, written: won, fail: true, want: recorded},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				f := newDoor(t, 1)
				f.owners.unreachable["node-b"] = true
				f.door.cfg.AnswerReapSnapshot, f.door.cfg.AnswerDigest = tc.snapshots, tc.digests
				f.store.hadRow, f.store.written, f.store.failWritten = tc.hadRow, tc.written, tc.fail
				// The lease's winners say otherwise, so an answer from them shows.
				f.store.disposition = store.Disposition{Outcome: "settled", Cost: cost(99), From: "winner"}
				if got := f.door.Settle(ctx, settle(sealed)); !reflect.DeepEqual(got, tc.want) {
					t.Fatalf("answer %+v, want %+v", got, tc.want)
				}
				var whole, written int
				for _, ev := range f.ev.all() {
					if strings.HasPrefix(ev, "disposition ") {
						whole++
					}
					if strings.HasPrefix(ev, "written ") {
						written++
					}
				}
				if whole != 0 || (written == 1) != tc.reads || written > 1 {
					t.Fatalf("%d reads of the lease and %d of the record: %q", whole, written, f.ev.all())
				}
				// Failures counts the terminals answered failed, and these are durable.
				if tl := f.door.TakeTally().Failed; tl != (Failures{}) {
					t.Fatalf("tally %+v, want none", tl)
				}
			})
		})
	}

	// A refused append has no row to stand on: it reads the whole disposition,
	// an earlier row or not, and fails when that read does.
	for _, hadRow := range []bool{false, true} {
		f := newDoor(t, 1)
		f.owners.unreachable["node-b"] = true
		f.store.refuse, f.store.hadRow = true, hadRow
		f.store.written = store.Disposition{Outcome: "settled", Cost: cost(99), From: "record"}
		f.store.disposition = store.Disposition{Outcome: "settled", Cost: cost(55), From: "winner"}
		want := TerminalAnswer{Status: Settled, Outcome: "settled", Cost: 55, CostKnown: true}
		if got := f.door.Settle(ctx, settle(sealed)); !reflect.DeepEqual(got, want) {
			t.Fatalf("refused, earlier row %v: %+v, want %+v", hadRow, got, want)
		}
		f.store.failDisp = true
		if got := f.door.Settle(ctx, settle(sealed)); !reflect.DeepEqual(got, TerminalAnswer{Status: Failed}) {
			t.Fatalf("refused with a failed read, earlier row %v: %+v", hadRow, got)
		}
		if tl := f.door.TakeTally().Failed; tl != (Failures{Disposition: 1}) {
			t.Fatalf("refused with a failed read, earlier row %v: tally %+v, want Disposition=1", hadRow, tl)
		}
	}
}
