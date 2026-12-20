package frontdoor

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"net/http"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// fakeGrants is the store as an owner's top-ups see it: each grant granted,
// to expire at expiry, and kept. These tests make no other call of it.
type fakeGrants struct {
	owner.Spanner
	expiry time.Time
	mu     sync.Mutex
	asked  []store.GrantRequest
}

func (f *fakeGrants) Grant(_ context.Context, req store.GrantRequest) (store.GrantResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.asked = append(f.asked, req)
	return store.GrantResult{Expiry: f.expiry}, nil
}

func (f *fakeGrants) all() []store.GrantRequest {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]store.GrantRequest(nil), f.asked...)
}

// granted is the grant of a lease.
func (f *fakeGrants) granted(lease string) (store.GrantRequest, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, g := range f.asked {
		if g.LeaseID == lease {
			return g, true
		}
	}
	return store.GrantRequest{}, false
}

// fakeLog is the settle log, acknowledging each record at once, or once
// hold is closed, when it is set.
type fakeLog struct {
	mu      sync.Mutex
	records map[string][][]byte
	hold    chan struct{}
}

type acked struct{ hold chan struct{} }

func (a acked) Wait(ctx context.Context) (string, error) {
	if a.hold != nil {
		select {
		case <-a.hold:
		case <-ctx.Done():
			return "", ctx.Err()
		}
	}
	return "id", nil
}

func (f *fakeLog) Publish(lease string, data []byte) owner.Waiter {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.records[lease] = append(f.records[lease], data)
	return acked{f.hold}
}

// fakeRecordTopic is the record topic as an owner publishes the full
// records of its reaps and releases to it: it takes each at once.
type fakeRecordTopic struct{}

func (fakeRecordTopic) Publish(string, string, []byte) owner.Waiter { return acked{} }

// kinds are the kinds of the records published for the lease, by
// authorization, in order.
func (f *fakeLog) kinds(t *testing.T, lease string) map[string][]record.Kind {
	t.Helper()
	f.mu.Lock()
	defer f.mu.Unlock()
	out := map[string][]record.Kind{}
	for _, data := range f.records[lease] {
		r, err := record.Decode(data)
		if err != nil {
			t.Fatal(err)
		}
		if r.Auth != "" {
			out[r.Auth] = append(out[r.Auth], r.Kind)
		}
	}
	return out
}

func (f *fakeLog) published(lease string) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.records[lease])
}

func (f *fakeLog) Resume(string) {}

type clock struct {
	mu  sync.Mutex
	now time.Time
	// gate, when set, holds every reading until it closes.
	gate chan struct{}
}

func (c *clock) Now() time.Time {
	c.mu.Lock()
	gate := c.gate
	c.mu.Unlock()
	if gate != nil {
		<-gate
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.now
}

// hold holds the clock's readings until the function it returns is called.
func (c *clock) hold() func() {
	c.mu.Lock()
	defer c.mu.Unlock()
	gate := make(chan struct{})
	c.gate = gate
	return func() {
		c.mu.Lock()
		c.gate = nil
		c.mu.Unlock()
		close(gate)
	}
}

func (c *clock) advance(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.now = c.now.Add(d)
}

// ownerConfig is an owner at node-a whose shards ask for leases of 1,000 as
// they need them, each expiring a minute from the start.
func ownerConfig(c *clock, sp owner.Spanner) owner.Config {
	return owner.Config{Epoch: 1, Skew: 2 * time.Second, AnswerWait: time.Second, HoldLife: time.Hour,
		HeartbeatEvery: 30 * time.Second, NewAuthorization: store.NewAuthorizationID, Clock: c.Now, Enabled: everyWorkspace,
		Spanner: sp, Node: "node-a", RenewEvery: time.Hour, Window: 30 * time.Second,
		TopUps: owner.TopUps{LowWater: 10, Cooldown: time.Millisecond, Horizon: time.Minute, Min: 1000, Max: 1000,
			IdleAfter: time.Hour, MaxLife: time.Hour}}
}

type localFixture struct {
	clock  *clock
	log    *fakeLog
	grants *fakeGrants
	owner  *owner.Owner
	local  *Local
	// minting, when set, holds each authorization minted until it closes;
	// minted are the authorizations minted, in order.
	minting chan struct{}
	minted  []string
	mu      sync.Mutex
}

func newLocal(t *testing.T) *localFixture {
	t.Helper()
	return newLocalWith(t, nil)
}

// newLocalWith is newLocal with its owner's configuration changed by set.
func newLocalWith(t *testing.T, set func(*owner.Config)) *localFixture {
	t.Helper()
	f := &localFixture{clock: &clock{now: start}, log: &fakeLog{records: map[string][][]byte{}},
		grants: &fakeGrants{expiry: start.Add(time.Minute)}}
	cfg := ownerConfig(f.clock, f.grants)
	cfg.NewAuthorization = func(lease string) (string, error) {
		f.mu.Lock()
		gate := f.minting
		f.mu.Unlock()
		if gate != nil {
			<-gate
		}
		auth, err := store.NewAuthorizationID(lease)
		f.mu.Lock()
		f.minted = append(f.minted, auth)
		f.mu.Unlock()
		return auth, err
	}
	if set != nil {
		set(&cfg)
	}
	o, err := owner.New(cfg, f.log)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(o.Stop)
	l, err := NewLocal(o, "node-a", "us-central1", key)
	if err != nil {
		t.Fatal(err)
	}
	f.owner, f.local = o, l
	return f
}

// held is what the shard 0 leases of ws-1 hold.
func (f *localFixture) held(t *testing.T) int64 {
	t.Helper()
	var held int64
	for _, g := range f.grants.all() {
		if l, ok := f.owner.Lease(g.LeaseID); ok && g.Workspace == "ws-1" && g.WorkspaceShard == 0 {
			held += l.Books().Held
		}
	}
	return held
}

// admit authorizes until a lease the shard's top-up asked for admits it.
// Callers run inside a synctest bubble.
func (f *localFixture) admit(t *testing.T, req OwnerAuthorize) (OwnerAdmitted, Envelope) {
	t.Helper()
	got := f.local.Authorize(req)
	if got.Status == Busy {
		synctest.Wait()
		got = f.local.Authorize(req)
	}
	if got.Status != Admitted {
		t.Fatalf("an authorize: %+v", got)
	}
	e, err := Open(key, got.Envelope)
	if err != nil {
		t.Fatal(err)
	}
	return got, e
}

// TestTheOwnerSealsWhatItAdmits: an authorize is held under a lease of its
// shard, and the envelope names the owner, the lease, the hold and its end
// of life; one the owner cannot take is Invalid.
func TestTheOwnerSealsWhatItAdmits(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newLocal(t)
		got, e := f.admit(t, OwnerAuthorize{Workspace: "ws-1", Shard: 2, Estimate: 40, Stream: true, Boot: []byte("boot")})
		if lease, err := store.LeaseOfAuthorization(e.Auth); err != nil || lease != e.Lease {
			t.Fatalf("the authorization %q of lease %q: %v", e.Auth, e.Lease, err)
		}
		want := Envelope{Auth: e.Auth, Workspace: "ws-1", Lease: e.Lease, Owner: "node-a", Estimate: 40, Stream: true,
			EndOfLife: start.Add(time.Hour)}
		if e != want || !got.EndOfLife.Equal(want.EndOfLife) {
			t.Fatalf("the envelope %+v, want %+v; answered %v", e, want, got.EndOfLife)
		}
		if l, ok := f.owner.Lease(e.Lease); !ok || l.Books().Held != 40 {
			t.Fatalf("the hold under its lease: %v", ok)
		}
		if g, ok := f.grants.granted(e.Lease); !ok || g.Workspace != "ws-1" || g.WorkspaceShard != 2 || g.Region != "us-central1" {
			t.Fatalf("the lease's grant: %+v %v", g, ok)
		}
		_, other := f.admit(t, OwnerAuthorize{Workspace: "ws-1", Shard: 0, Estimate: 40, Boot: []byte("boot")})
		if g, ok := f.grants.granted(other.Lease); other.Lease == e.Lease || !ok || g.WorkspaceShard != 0 {
			t.Fatalf("shard 0's lease %s, granted %+v; shard 2's %s", other.Lease, g, e.Lease)
		}
		for _, bad := range []OwnerAuthorize{{Workspace: "ws-1", Estimate: -1, Boot: []byte("boot")},
			{Workspace: "ws-1", Estimate: 1}} {
			if got := f.local.Authorize(bad); got.Status != Invalid {
				t.Fatalf("%+v: %+v", bad, got)
			}
		}
	})
}

// TestAStreamsCeilingReachesItsOwner: an authorize's ceiling reaches the
// owner over the network and in the process
// (docs/design/fast-admission-streams.md section 12). A stream's ceiling
// above its hold is admitted, with the hold alone under the lease and in the
// envelope; one below the hold, or on a hold that is not a stream, the owner
// refuses, Invalid.
func TestAStreamsCeilingReachesItsOwner(t *testing.T) {
	for _, network := range []bool{true, false} {
		t.Run(fmt.Sprint("network=", network), func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				ctx := context.Background()
				f := newLocal(t)
				var owners Owners = Direct{"node-a": f.local}
				address := "node-a"
				if network {
					mesh := &meshTransport{handlers: map[string]http.Handler{address: Handler(nil, f.local)}}
					owners = HTTPOwners{Client: &http.Client{Transport: mesh}, Scheme: "http"}
				}
				authorize := func(req OwnerAuthorize) OwnerAdmitted {
					t.Helper()
					got, err := owners.Authorize(ctx, address, req)
					if err != nil {
						t.Fatal(err)
					}
					if got.Status == Busy {
						synctest.Wait()
						if got, err = owners.Authorize(ctx, address, req); err != nil {
							t.Fatal(err)
						}
					}
					return got
				}
				// And what the row is admitted with, which the owner seals.
				admitted := strings.Repeat("a1", 32)
				got := authorize(OwnerAuthorize{Workspace: "ws-1", Estimate: 40, Stream: true, Boot: []byte("boot"),
					Ceiling: 90, Admission: admitted})
				if got.Status != Admitted {
					t.Fatalf("a stream with a ceiling above its hold: %+v", got)
				}
				e, err := Open(key, got.Envelope)
				if err != nil || e.Estimate != 40 || !e.Stream || e.Admission != admitted {
					t.Fatalf("the envelope %+v: %v", e, err)
				}
				if l, ok := f.owner.Lease(e.Lease); !ok || l.Books().Held != 40 {
					t.Fatalf("the hold under its lease: %v", ok)
				}
				for _, bad := range []OwnerAuthorize{
					{Workspace: "ws-1", Estimate: 40, Stream: true, Boot: []byte("boot"), Admission: "a1"},
					{Workspace: "ws-1", Estimate: 40, Stream: true, Boot: []byte("boot"), Ceiling: 39},
					{Workspace: "ws-1", Estimate: 40, Boot: []byte("boot"), Ceiling: 90},
					{Workspace: "ws-1", Estimate: 40, Stream: true, Boot: []byte("boot"), Ceiling: -1},
				} {
					if got := authorize(bad); got.Status != Invalid {
						t.Fatalf("%+v: %+v", bad, got)
					}
				}
				if l, _ := f.owner.Lease(e.Lease); l.Books().Held != 40 {
					t.Fatalf("held %d after the refused", l.Books().Held)
				}
			})
		})
	}
}

// TestALeaseTheOwnerDoesNotHoldIsPastItsCutoff: a request naming a lease
// the owner does not hold is answered as one past its cutoff (§4.3).
func TestALeaseTheOwnerDoesNotHoldIsPastItsCutoff(t *testing.T) {
	bubble.Test(t, testALeaseTheOwnerDoesNotHoldIsPastItsCutoff)
}

func testALeaseTheOwnerDoesNotHoldIsPastItsCutoff(t *testing.T) {
	f := newLocal(t)
	ctx := context.Background()
	if got := f.local.Terminal(ctx, OwnerTerminal{Lease: "another", Auth: "a", Kind: record.Refund}); got.Status != PastCutoff {
		t.Fatalf("a terminal: %+v", got)
	}
	if got := f.local.Heartbeat(ctx, OwnerHeartbeat{Lease: "another", Auth: "a", GatewaySeq: 1}); got.Status != Retry {
		t.Fatalf("a heartbeat: %+v", got)
	}
}

// hash is a heartbeat snapshot's hash the tests name by s.
func hash(s string) []byte { return digestOf([]byte(s)) }

// TestTheOwnersAnswersToATerminal: the winner, once acknowledged, answers a
// terminal and every later one; a hold the lease never had is Invalid; past
// the cutoff the answer is PastCutoff.
func TestTheOwnersAnswersToATerminal(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newLocal(t)
		ctx := context.Background()
		_, e := f.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 40, Boot: []byte("boot")})
		settled := OwnerTerminal{Lease: e.Lease, Auth: e.Auth, Kind: record.Settle, Charge: 30, Digest: hash("full")}
		if got := f.local.Terminal(ctx, settled); !reflect.DeepEqual(got, OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 30, Digest: hash("full")}) {
			t.Fatalf("a settle: %+v", got)
		}
		refund := OwnerTerminal{Lease: e.Lease, Auth: e.Auth, Kind: record.Refund}
		if got := f.local.Terminal(ctx, refund); !reflect.DeepEqual(got, OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 30, Digest: hash("full")}) {
			t.Fatalf("a refund after the settle: %+v", got)
		}
		never, err := store.NewAuthorizationID(e.Lease)
		if err != nil {
			t.Fatal(err)
		}
		if got := f.local.Terminal(ctx, OwnerTerminal{Lease: e.Lease, Auth: never, Kind: record.Refund}); got.Status != Invalid {
			t.Fatalf("a hold the lease never had: %+v", got)
		}
		if got := f.local.Terminal(ctx, OwnerTerminal{Lease: e.Lease, Auth: e.Auth, Kind: record.Reap}); got.Status != Invalid {
			t.Fatalf("a reap from a front door: %+v", got)
		}
		_, open := f.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 40, Boot: []byte("boot")})
		for name, bad := range map[string]OwnerTerminal{
			"a short digest":    {Lease: open.Lease, Auth: open.Auth, Kind: record.Settle, Charge: 1, Digest: []byte("short")},
			"a negative charge": {Lease: open.Lease, Auth: open.Auth, Kind: record.Settle, Charge: -1, Digest: hash("full")},
		} {
			if got := f.local.Terminal(ctx, bad); got.Status != Invalid {
				t.Fatalf("%s: %+v", name, got)
			}
		}
		_, other := f.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 40, Boot: []byte("boot")})
		f.clock.advance(59 * time.Second)
		if got := f.local.Terminal(ctx, OwnerTerminal{Lease: other.Lease, Auth: other.Auth, Kind: record.Refund}); got.Status != PastCutoff {
			t.Fatalf("a refund past the cutoff: %+v", got)
		}
	})
}

// TestLocalTerminalRefundsOnlyRefundKind checks that Local.Terminal decides a
// refund only for a refund terminal, leaving open holds untouched on other
// kinds or malformed settles.
func TestLocalTerminalRefundsOnlyRefundKind(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newLocal(t)
		ctx := context.Background()
		_, open := f.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 40, Boot: []byte("boot")})
		if got := f.local.Terminal(ctx, OwnerTerminal{Lease: open.Lease, Auth: open.Auth, Kind: record.Settle, Charge: 1,
			Digest: []byte("short")}); got.Status != Invalid {
			t.Fatalf("malformed settle on open hold answered %+v, want Invalid", got)
		}
		if got := f.local.Terminal(ctx, OwnerTerminal{Lease: open.Lease, Auth: open.Auth, Kind: record.Reap}); got.Status != Invalid {
			t.Fatalf("reap terminal on open hold answered %+v, want Invalid", got)
		}
		if got := f.local.Decided(ctx, OwnerDecided{Lease: open.Lease, Auth: open.Auth}); got.Status != Pending {
			t.Fatalf("open hold was decided after non-refund terminals: %+v", got)
		}
	})
}

// TestAWinnerAcknowledgedPastTheCutoffIsRecorded: a terminal whose record
// the log acknowledges after the owner's cutoff is Recorded, and the
// lease's order decides it (§4.5).
func TestAWinnerAcknowledgedPastTheCutoffIsRecorded(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newLocal(t)
		ctx := context.Background()
		_, e := f.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 40, Boot: []byte("boot")})
		n := f.log.published(e.Lease)
		hold := make(chan struct{})
		openHold := sync.OnceFunc(func() { close(hold) })
		defer openHold()
		f.log.mu.Lock()
		f.log.hold = hold
		f.log.mu.Unlock()
		answer := make(chan OwnerTerminalAnswer, 1)
		go func() {
			answer <- f.local.Terminal(ctx, OwnerTerminal{Lease: e.Lease, Auth: e.Auth, Kind: record.Refund})
		}()
		synctest.Wait()
		if f.log.published(e.Lease) == n {
			t.Fatal("refund record was not published")
		}
		f.clock.advance(59 * time.Second)
		synctest.Wait()
		select {
		case got := <-answer:
			t.Fatalf("a refund answered before its record was acknowledged: %+v", got)
		default:
		}
		openHold()
		synctest.Wait()
		select {
		case got := <-answer:
			if got.Status != Recorded {
				t.Fatalf("a refund acknowledged past the cutoff: %+v", got)
			}
		default:
			t.Fatal("the refund did not return after acknowledgement")
		}
	})
}

// TestTheOwnersAnswersToAHeartbeat: today's heartbeat answers (§4.5), and
// Retry past the cutoff.
func TestTheOwnersAnswersToAHeartbeat(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newLocal(t)
		ctx := context.Background()
		_, e := f.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 40, Stream: true, Boot: []byte("boot")})
		first := OwnerHeartbeat{Lease: e.Lease, Auth: e.Auth, GatewaySeq: 1, Hash: hash("h1"), Usage: 4, Running: 8,
			Basis: []byte("terms")}
		got := f.local.Heartbeat(ctx, first)
		if got.Status != Accepted || !got.Deadline.Equal(start.Add(30*time.Second)) {
			t.Fatalf("a first heartbeat: %+v", got)
		}
		second := OwnerHeartbeat{Lease: e.Lease, Auth: e.Auth, GatewaySeq: 2, Hash: hash("h2"), Usage: 5, Running: 10,
			Echoed: got.Deadline}
		if got = f.local.Heartbeat(ctx, second); got.Status != Accepted || !got.Deadline.Equal(start.Add(30*time.Second)) {
			t.Fatalf("a second heartbeat: %+v", got)
		}
		for _, c := range []struct {
			name string
			hb   OwnerHeartbeat
			want Status
		}{
			{"an earlier sequence", OwnerHeartbeat{Lease: e.Lease, Auth: e.Auth, GatewaySeq: 1, Hash: hash("h1"), Usage: 5,
				Running: 10, Echoed: got.Deadline}, Stale},
			{"a running charge past the hold", OwnerHeartbeat{Lease: e.Lease, Auth: e.Auth, GatewaySeq: 3, Hash: hash("h3"),
				Usage: 5, Running: 41, Echoed: got.Deadline}, Rejected},
		} {
			if got := f.local.Heartbeat(ctx, c.hb); got.Status != c.want {
				t.Fatalf("%s: %+v, want %s", c.name, got, c.want)
			}
		}
		_, plain := f.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 40, Boot: []byte("boot")})
		if got := f.local.Heartbeat(ctx, OwnerHeartbeat{Lease: plain.Lease, Auth: plain.Auth, GatewaySeq: 1, Hash: hash("p"),
			Basis: []byte("terms")}); got.Status != Rejected {
			t.Fatalf("a heartbeat of a request that does not stream: %+v", got)
		}
		if got := f.local.Terminal(ctx, OwnerTerminal{Lease: e.Lease, Auth: e.Auth, Kind: record.Refund}); got.Status != Won {
			t.Fatalf("the stream's refund: %+v", got)
		}
		if got := f.local.Heartbeat(ctx, OwnerHeartbeat{Lease: e.Lease, Auth: e.Auth, GatewaySeq: 4, Hash: hash("h4"), Usage: 6,
			Running: 11, Echoed: start.Add(30 * time.Second)}); got.Status != Decided {
			t.Fatalf("a heartbeat after the refund: %+v", got)
		}
		_, s := f.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 40, Stream: true, Boot: []byte("boot")})
		f.clock.advance(59 * time.Second)
		if got := f.local.Heartbeat(ctx, OwnerHeartbeat{Lease: s.Lease, Auth: s.Auth, GatewaySeq: 1, Hash: hash("s1"),
			Basis: []byte("terms")}); got.Status != Retry {
			t.Fatalf("a heartbeat past the cutoff: %+v", got)
		}
	})
}

// TestDirectReachesItsOwners: an address with no owner in the process is
// not reached, nor is any once the request has ended, nor one whose answer
// takes longer than the request waits.
func TestDirectReachesItsOwners(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newLocal(t)
		d := Direct{"node-a": f.local}
		f.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 1, Boot: []byte("boot")})
		minting := make(chan struct{})
		openMint := sync.OnceFunc(func() { close(minting) })
		defer openMint()
		f.mu.Lock()
		f.minting = minting
		f.mu.Unlock()
		wctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
		began := time.Now()
		_, err := d.Authorize(wctx, "node-a", OwnerAuthorize{Workspace: "ws-1", Estimate: 1, Boot: []byte("boot")})
		cancel()
		if !errors.Is(err, context.DeadlineExceeded) || time.Since(began) != 20*time.Millisecond {
			t.Fatalf("an admission held past the wait: %v after %v", err, time.Since(began))
		}
		openMint()
		// The admission the wait gave up on lands now: two holds of 1.
		synctest.Wait()
		if f.held(t) != 2 {
			t.Fatalf("the admission past the wait never landed: %d held", f.held(t))
		}
		if _, err := d.Terminal(context.Background(), "node-b", OwnerTerminal{}); !errors.Is(err, ErrUnreachable) {
			t.Fatalf("another node: %v", err)
		}
		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		if _, err := d.Heartbeat(ctx, "node-a", OwnerHeartbeat{}); !errors.Is(err, context.Canceled) {
			t.Fatalf("an ended request: %v", err)
		}
		// An ended request starts nothing at the owner: no hold is admitted.
		before := f.held(t)
		if _, err := d.Authorize(ctx, "node-a", OwnerAuthorize{Workspace: "ws-1", Estimate: 7, Boot: []byte("boot")}); !errors.Is(err, context.Canceled) {
			t.Fatalf("an ended authorize: %v", err)
		}
		time.Sleep(50 * time.Millisecond)
		synctest.Wait()
		if after := f.held(t); after != before {
			t.Fatalf("an ended authorize held %d, before %d", after, before)
		}
		if got, err := d.Terminal(context.Background(), "node-a", OwnerTerminal{Lease: "another", Kind: record.Refund}); err != nil ||
			got.Status != PastCutoff {
			t.Fatalf("node-a's owner: %+v %v", got, err)
		}
	})
}

// endingCtx is a context that has not ended when first asked and has ended
// every time after: a request whose wait runs out between Direct's look
// and its call's start.
type endingCtx struct {
	context.Context
	mu    sync.Mutex
	asked int
	done  chan struct{}
}

func newEndingCtx() *endingCtx {
	c := &endingCtx{Context: context.Background(), done: make(chan struct{})}
	close(c.done)
	return c
}

func (c *endingCtx) Err() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.asked++; c.asked == 1 {
		return nil
	}
	return context.DeadlineExceeded
}

func (c *endingCtx) Done() <-chan struct{} { return c.done }

// TestDirectStartsNothingPastTheWait: a request whose wait runs out before
// its call to the owner starts admits nothing; and what Direct hands the
// owner is its own copy, so a caller that reuses its buffers once Direct
// returns changes nothing the owner reads.
func TestDirectStartsNothingPastTheWait(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newLocal(t)
		d := Direct{"node-a": f.local}
		f.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 1, Boot: []byte("boot")})
		before := f.held(t)
		if _, err := d.Authorize(newEndingCtx(), "node-a", OwnerAuthorize{Workspace: "ws-1", Estimate: 7,
			Boot: []byte("boot")}); err == nil {
			t.Fatal("a call whose wait ran out answered")
		}
		time.Sleep(50 * time.Millisecond)
		synctest.Wait()
		if after := f.held(t); after != before {
			t.Fatalf("a call whose wait ran out held %d, before %d", after, before)
		}

		minting := make(chan struct{})
		openMint := sync.OnceFunc(func() { close(minting) })
		defer openMint()
		f.mu.Lock()
		f.minting = minting
		mint := len(f.minted)
		f.mu.Unlock()
		boot := []byte("boot")
		wctx, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
		began := time.Now()
		_, err := d.Authorize(wctx, "node-a", OwnerAuthorize{Workspace: "ws-1", Estimate: 1, Boot: boot})
		cancel()
		if !errors.Is(err, context.DeadlineExceeded) || time.Since(began) != 10*time.Millisecond {
			t.Fatalf("an admission held past the wait: %v after %v", err, time.Since(began))
		}
		copy(boot, "BOOT")
		openMint()
		// The hold the wait gave up on has the boot binding the call was given,
		// which its refund's record carries.
		synctest.Wait()
		f.mu.Lock()
		var auth string
		if len(f.minted) > mint {
			auth = f.minted[mint]
		}
		f.mu.Unlock()
		lease, err := store.LeaseOfAuthorization(auth)
		if err != nil {
			t.Fatalf("the hold the wait gave up on never landed: %v", err)
		}
		if got := f.local.Terminal(context.Background(), OwnerTerminal{Lease: lease, Auth: auth,
			Kind: record.Refund}); got.Status != Won {
			t.Fatalf("the hold the wait gave up on: %+v", got)
		}
		f.log.mu.Lock()
		records := f.log.records[lease]
		last, err := record.Decode(records[len(records)-1])
		f.log.mu.Unlock()
		if err != nil || last.Kind != record.Refund || string(last.Boot) != "boot" {
			t.Fatalf("the refund's record: %+v %v", last, err)
		}
	})
}

// TestDirectCopiesWhatItHandsTheOwner: a heartbeat's hash, basis and counts and
// a terminal's digest that the caller reuses once Direct has given up on the
// owner reach the owner's records as the call stated them. The wait runs out on
// synctest's clock.
func TestDirectCopiesWhatItHandsTheOwner(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newLocalWith(t, func(c *owner.Config) { c.RecordFullHeartbeat = true })
		d := Direct{"node-a": f.local}
		_, e := f.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 40, Stream: true, Boot: []byte("boot")})
		// last waits for the owner to finish, its record's acknowledgement
		// included, so that nothing holds its locks when the clock is held again.
		last := func(kind record.Kind) record.Record {
			t.Helper()
			synctest.Wait()
			f.log.mu.Lock()
			records := slices.Clone(f.log.records[e.Lease])
			f.log.mu.Unlock()
			for i := len(records) - 1; i >= 0; i-- {
				if r, err := record.Decode(records[i]); err == nil && r.Kind == kind {
					return r
				}
			}
			t.Fatalf("no %s record", kind)
			return record.Record{}
		}
		call := func(f func(context.Context) error) {
			t.Helper()
			ctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			if err := f(ctx); !errors.Is(err, context.DeadlineExceeded) {
				t.Fatalf("a call held past its wait: %v", err)
			}
		}

		h, basis, counts := hash("h1"), []byte("terms"), sampleCounts()
		release := f.clock.hold()
		call(func(ctx context.Context) error {
			_, err := d.Heartbeat(ctx, "node-a", OwnerHeartbeat{Lease: e.Lease, Auth: e.Auth, GatewaySeq: 1, Hash: h,
				Usage: 1, Running: 1, Basis: basis, Counts: &counts, Endpoint: "ep-1"})
			return err
		})
		copy(h, bytes.Repeat([]byte("x"), len(h)))
		copy(basis, "XXXXX")
		counts.InputTokens++
		release()
		if r := last(record.Heartbeat); !bytes.Equal(r.Snapshot.Hash, hash("h1")) || string(r.Basis) != "terms" ||
			r.Snapshot.Counts == nil || *r.Snapshot.Counts != sampleCounts() {
			t.Fatalf("the heartbeat's record: hash %x, basis %q, counts %v", r.Snapshot.Hash, r.Basis, r.Snapshot.Counts)
		}

		digest := hash("full")
		release = f.clock.hold()
		call(func(ctx context.Context) error {
			_, err := d.Terminal(ctx, "node-a", OwnerTerminal{Lease: e.Lease, Auth: e.Auth, Kind: record.Settle,
				Charge: 3, Digest: digest})
			return err
		})
		copy(digest, bytes.Repeat([]byte("y"), len(digest)))
		release()
		if r := last(record.Settle); !bytes.Equal(r.Digest, hash("full")) {
			t.Fatalf("the settle's record: digest %x", r.Digest)
		}
	})
}

// everyWorkspace is a switch that has every workspace enabled, for the tests
// that are about something else.
func everyWorkspace(string) bool { return true }

// TestTheOwnersRouteChecksTheSwitch: the owner's own route admits nothing
// for a workspace its switch does not enable, and asks for no lease for it;
// enabled, it admits. A request that passed the owner's first look and
// stalled, here in minting its authorization, while the switch turned off
// makes no hold: the owner asks the switch again as it makes the hold.
func TestTheOwnersRouteChecksTheSwitch(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		var enabled, offWhileMinting atomic.Bool
		f := newLocalWith(t, func(cfg *owner.Config) {
			cfg.Enabled = func(string) bool { return enabled.Load() }
			mint := cfg.NewAuthorization
			cfg.NewAuthorization = func(lease string) (string, error) {
				if offWhileMinting.Load() {
					enabled.Store(false)
				}
				return mint(lease)
			}
		})
		req := OwnerAuthorize{Workspace: "ws-1", Shard: 0, Estimate: 40, Boot: []byte("boot")}
		if got := f.local.Authorize(req); got != (OwnerAdmitted{Status: Off}) {
			t.Fatalf("a workspace not enabled: %+v", got)
		}
		if held := f.held(t); held != 0 || len(f.grants.all()) != 0 {
			t.Fatalf("a refused authorize left %d held and %d grants", held, len(f.grants.all()))
		}
		enabled.Store(true)
		f.admit(t, req)
		if held := f.held(t); held != 40 {
			t.Fatalf("an enabled workspace's authorize holds %d", held)
		}
		offWhileMinting.Store(true)
		if got := f.local.Authorize(req); got != (OwnerAdmitted{Status: Off}) {
			t.Fatalf("a request that stalled while the switch turned off: %+v", got)
		}
		if held := f.held(t); held != 40 {
			t.Fatalf("a request refused as its hold was made left %d held, want the first's 40", held)
		}
	})
}
