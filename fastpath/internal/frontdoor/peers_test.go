package frontdoor

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"runtime"
	"slices"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// fakePeers are the other front doors: each reaches the owners not in
// unreachable, answering as set, or, holding, waits for its context to
// end.
type fakePeers struct {
	ev          *events
	unreachable map[string]bool
	holding     bool
	heartbeat   HeartbeatAnswer
	terminal    OwnerTerminalAnswer
	// onCall, when set, runs at each call, as the time it takes.
	onCall func()
}

func (f *fakePeers) Heartbeat(ctx context.Context, peer, owner string, _ OwnerHeartbeat) (HeartbeatAnswer, error) {
	f.ev.add("peer %s heartbeat to %s", peer, owner)
	if f.onCall != nil {
		f.onCall()
	}
	if f.holding {
		<-ctx.Done()
		return HeartbeatAnswer{}, ctx.Err()
	}
	if f.unreachable[owner] {
		return HeartbeatAnswer{}, ErrUnreachable
	}
	return f.heartbeat, nil
}

func (f *fakePeers) Terminal(ctx context.Context, peer, owner string, _ OwnerTerminal) (OwnerTerminalAnswer, error) {
	f.ev.add("peer %s %s", peer, owner)
	if f.onCall != nil {
		f.onCall()
	}
	if f.holding {
		<-ctx.Done()
		return OwnerTerminalAnswer{}, ctx.Err()
	}
	if f.unreachable[owner] {
		return OwnerTerminalAnswer{}, ErrUnreachable
	}
	return f.terminal, nil
}

// fakeNode is this node's row: the states written to it, in order. With a
// gate, a write tells began and waits for the gate or its context to end;
// when its context ends first, it closes canceled and waits for the gate,
// and then tells ended.
type fakeNode struct {
	mu           sync.Mutex
	states       []string
	gate         chan struct{}
	canceled     chan struct{}
	markCanceled func()
	began, ended chan string
}

func (f *fakeNode) SetState(ctx context.Context, state string) error {
	f.mu.Lock()
	gate, markCanceled := f.gate, f.markCanceled
	f.mu.Unlock()
	if gate != nil {
		f.began <- state
		select {
		case <-gate:
		case <-ctx.Done():
			markCanceled()
			<-gate
		}
		defer func() { f.ended <- state }()
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.states = append(f.states, state)
	return ctx.Err()
}

// gated makes the node's writes wait for the gate.
func (f *fakeNode) gated() {
	f.mu.Lock()
	defer f.mu.Unlock()
	canceled := make(chan struct{})
	f.gate, f.canceled = make(chan struct{}), canceled
	f.markCanceled = sync.OnceFunc(func() { close(canceled) })
	f.began, f.ended = make(chan string, 8), make(chan string, 8)
}

func (f *fakeNode) written() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.states)
}

type peersFixture struct {
	*doorFixture
	peers *fakePeers
	node  *fakeNode
	now   time.Time
	mu    sync.Mutex
	// slowAt, once set, is the read of the clock, counted from then, that
	// takes the time it reads and then waits for slow, telling slowed.
	slowAt, reads int
	slow, slowed  chan struct{}
}

func (f *peersFixture) clock() time.Time {
	f.mu.Lock()
	now := f.now
	if f.slowAt > 0 {
		if f.reads++; f.reads == f.slowAt {
			f.mu.Unlock()
			close(f.slowed)
			<-f.slow
			return now
		}
	}
	f.mu.Unlock()
	return now
}

func (f *peersFixture) advance(d time.Duration) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.now = f.now.Add(d)
}

// newPeers is a front door at node-a among node-b to node-e, with peers, a
// row in the ring, a withdrawal window of five seconds, and revocations
// after ten seconds, one a minute.
func newPeers(t *testing.T) *peersFixture {
	t.Helper()
	f := &peersFixture{doorFixture: newDoor(t, 1), now: start, node: &fakeNode{}}
	f.peers = &fakePeers{ev: f.ev, unreachable: map[string]bool{}}
	f.view = owners("node-a", "node-b", "node-c", "node-d", "node-e")
	door, err := New(Config{Enabled: everyWorkspace, Owners: f.owners, Store: f.store, Records: f.records, Members: fakeMembers{f.view}, Key: key,
		Shards: func(string) int64 { return 1 }, OwnerWait: time.Second, PublishWait: time.Second,
		Self: "node-a", Peers: f.peers, PeerWait: 50 * time.Millisecond, Node: f.node, WithdrawWithin: 5 * time.Second,
		ProbeEvery: time.Hour, RevokeAfter: 10 * time.Second, RevokeEvery: time.Minute, HoldLife: 3 * time.Hour,
		Clock: f.clock})
	if err != nil {
		t.Fatal(err)
	}
	f.door = door
	return f
}

// sealedAt is a sealed envelope of a hold under lease at owner, whose life
// ends an hour after the test's start.
func sealedAt(t *testing.T, owner, lease, auth string) string {
	t.Helper()
	return sealedUntil(t, owner, lease, auth, start.Add(time.Hour))
}

// sealedUntil is sealedAt with the hold's end of life.
func sealedUntil(t *testing.T, owner, lease, auth string, eol time.Time) string {
	t.Helper()
	sealed, err := Seal(key, Envelope{Auth: auth, Workspace: "ws-1", Lease: lease, Owner: owner, Estimate: 40,
		Stream: true, EndOfLife: eol})
	if err != nil {
		t.Fatal(err)
	}
	return sealed
}

// TestARequestWhoseOwnerIsNotReachedGoesThroughAPeer: a terminal or a
// heartbeat whose owner this front door cannot reach goes through a peer,
// neither this node nor the owner and the same for the authorization each
// time, and the owner's answer through it is the answer; only when the
// peer cannot reach the owner either does the terminal go to the drain log
// and the heartbeat get Retry (§4.3).
func TestARequestWhoseOwnerIsNotReachedGoesThroughAPeer(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.owners.unreachable["node-b"] = true
	f.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
	sealed := sealedAt(t, "node-b", "lease-1", "gwa-1")
	for range 10 {
		if got := f.door.Settle(ctx, settle(sealed)); !reflect.DeepEqual(got, TerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}) {
			t.Fatalf("a settle through a peer: %+v", got)
		}
	}
	var peers []string
	for _, e := range f.ev.all() {
		var peer, owner string
		if n, _ := fmt.Sscanf(e, "peer %s %s", &peer, &owner); n == 2 {
			peers = append(peers, peer)
		}
	}
	if len(peers) != 10 || peers[0] == "node-a" || peers[0] == "node-b" {
		t.Fatalf("the peers: %v", peers)
	}
	for _, p := range peers {
		if p != peers[0] {
			t.Fatalf("one authorization's retries went through peers %v", peers)
		}
	}
	if len(f.store.appended) != 0 {
		t.Fatalf("appended %+v", f.store.appended)
	}
	f.peers.heartbeat = HeartbeatAnswer{Status: Accepted, Deadline: start.Add(time.Minute)}
	if got := f.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 1}); got != f.peers.heartbeat {
		t.Fatalf("a heartbeat through a peer: %+v", got)
	}

	f.peers.terminal = OwnerTerminalAnswer{Status: PastCutoff}
	if got := f.door.Settle(ctx, settle(sealed)); got.Status != Recorded || f.store.appended[0].Cause != "past_cutoff" {
		t.Fatalf("an owner past its cutoff, through a peer: %+v, %+v", got, f.store.appended)
	}
	f.peers.unreachable["node-b"] = true
	if got := f.door.Settle(ctx, settle(sealed)); got.Status != Recorded || f.store.appended[1].Cause != "unreachable" {
		t.Fatalf("an owner no one reaches: %+v, %+v", got, f.store.appended)
	}
	if got := f.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 2}); got.Status != Retry {
		t.Fatalf("a heartbeat no one delivers: %+v", got)
	}

	// With no member but this node and the owner, there is no peer.
	f = newPeers(t)
	f.door.cfg.Members = fakeMembers{owners("node-a", "node-b")}
	f.owners.unreachable["node-b"] = true
	if got := f.door.Settle(ctx, settle(sealed)); got.Status != Recorded {
		t.Fatalf("a settle with no peer: %+v", got)
	}
	for _, e := range f.ev.all() {
		if strings.HasPrefix(e, "peer ") {
			t.Fatalf("a peer with none to be: %q", f.ev.all())
		}
	}
}

// TestAHeartbeatTriesItsPeerWithinItsCap: a peer that does not answer
// holds a heartbeat up only PeerWait, not the owner's wait.
func TestAHeartbeatTriesItsPeerWithinItsCap(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newPeers(t)
		f.owners.unreachable["node-b"] = true
		f.peers.holding = true
		began := time.Now()
		got := f.door.Heartbeat(context.Background(), HeartbeatOf{Envelope: sealedAt(t, "node-b", "lease-1", "gwa-1"),
			GatewaySeq: 1})
		if got.Status != Retry || time.Since(began) != f.door.cfg.PeerWait {
			t.Fatalf("a heartbeat whose peer holds it: %+v after %v", got, time.Since(began))
		}
	})
}

// budgeted is newPeers with an answer budget of half a second, which a
// settle's publish of 100 ms, an owner's wait of 200 ms, a peer's of 100 ms
// and the append's 50 ms fit in, as New checks.
func budgeted(t *testing.T) *peersFixture {
	t.Helper()
	f := newPeers(t)
	f.door.cfg.OwnerWait, f.door.cfg.PeerWait, f.door.cfg.PublishWait = 200*time.Millisecond,
		100*time.Millisecond, 100*time.Millisecond
	f.door.cfg.AnswerWithin, f.door.cfg.AppendWithin = 500*time.Millisecond, 50*time.Millisecond
	if _, err := New(f.door.cfg); err != nil {
		t.Fatal(err)
	}
	f.owners.holding = map[string]bool{}
	return f
}

// withinBudget fails the test if an answer took longer than the budget.
// Callers run inside a synctest bubble.
func withinBudget(t *testing.T, what string, began time.Time, f *peersFixture) {
	t.Helper()
	if took := time.Since(began); took > f.door.cfg.AnswerWithin {
		t.Fatalf("%s answered after %v, past the budget of %v", what, took, f.door.cfg.AnswerWithin)
	}
}

// evidence is what the front door kept against owners and leases: the
// owners whose calls failed here, and the leases failing.
func (f *peersFixture) evidence() (here []string, failing int) {
	f.door.mu.Lock()
	defer f.door.mu.Unlock()
	for o := range f.door.here {
		here = append(here, o)
	}
	return here, len(f.door.failing)
}

// TestASlowOwnerAndPeerAreAnsweredWithinTheBudget: a heartbeat or a
// terminal whose owner holds it for the owner's full wait still goes
// through its peer, which holds it for the peer's full wait, and is
// answered within the answer budget, before the control plane's own budget
// for the call ends: the heartbeat Retry, the terminal Recorded in the
// drain log, from the time the budget kept for the append (2026-11-02: an
// owner past its wait and then a peer's answered after the control plane
// had stopped waiting). Each call ran to its own wait, so each is evidence:
// the owner failed here, and the lease is failing.
func TestASlowOwnerAndPeerAreAnsweredWithinTheBudget(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := budgeted(t)
		f.owners.holding["node-b"] = true
		f.peers.holding = true
		sealed := sealedAt(t, "node-b", "lease-1", "gwa-1")

		began := time.Now()
		if got := f.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 1}); got.Status != Retry {
			t.Fatalf("a heartbeat whose owner and peer hold it: %+v", got)
		}
		withinBudget(t, "a heartbeat", began, f)
		both := f.door.cfg.OwnerWait + f.door.cfg.PeerWait
		waited := func(what string, want time.Duration) {
			t.Helper()
			if took := time.Since(began); took != want {
				t.Fatalf("%s was answered after %v, want %v", what, took, want)
			}
		}
		waited("a heartbeat", both)

		began = time.Now()
		if got := f.door.Settle(ctx, settle(sealed)); got.Status != Recorded {
			t.Fatalf("a settle whose owner and peer hold it: %+v", got)
		}
		withinBudget(t, "a settle", began, f)
		waited("a settle", both)
		began = time.Now()
		if got := f.door.Refund(ctx, RefundOf{Envelope: sealed, Money: []byte("{}")}); got.Status != Recorded {
			t.Fatalf("a refund whose owner and peer hold it: %+v", got)
		}
		withinBudget(t, "a refund", began, f)
		waited("a refund", both)
		if len(f.store.appended) != 2 || f.store.appended[0].Cause != "unreachable" ||
			f.store.appended[1].Cause != "unreachable" {
			t.Fatalf("appended %+v", f.store.appended)
		}
		// Each request went to its peer after its owner's full wait.
		var peers int
		for _, e := range f.ev.all() {
			if strings.HasPrefix(e, "peer ") {
				peers++
			}
		}
		if peers != 3 {
			t.Fatalf("%d requests tried a peer: %q", peers, f.ev.all())
		}
		if here, failing := f.evidence(); !slices.Equal(here, []string{"node-b"}) || failing != 1 {
			t.Fatalf("calls that ran to their own waits kept as evidence: here %v, %d leases failing", here, failing)
		}

		// A settle whose publish holds is Failed at the publish's own wait,
		// within the budget too: the control plane retries it.
		f.records.holding = true
		began = time.Now()
		if got := f.door.Settle(ctx, settle(sealed)); got.Status != Failed {
			t.Fatalf("a settle whose publish holds: %+v", got)
		}
		withinBudget(t, "a settle whose publish holds", began, f)
		waited("a settle whose publish holds", f.door.cfg.publishMax())
	})
}

// TestACallTheBudgetCutsIsNoEvidence: a call the answer budget ends before
// its own wait, as a scheduler running late can leave it, says nothing of
// whom it called. A peer left 50 ms of its 200 ms counts toward no lease's
// revocation, whether it holds the request or would have answered in 80 ms;
// an owner a slow publish left less than its wait is not failed here, nor
// tried through a peer. Each request is still answered within the budget,
// a terminal Recorded with the cause budget, not unreachable.
func TestACallTheBudgetCutsIsNoEvidence(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		sealed := sealedAt(t, "node-b", "lease-1", "gwa-1")
		// The waits set past what New takes: the owner's full 200 ms leaves a
		// peer 50 ms of the hops' 250 ms.
		tight := func(t *testing.T) *peersFixture {
			f := budgeted(t)
			f.door.cfg.OwnerWait, f.door.cfg.PeerWait = 200*time.Millisecond, 200*time.Millisecond
			f.door.cfg.AnswerWithin, f.door.cfg.AppendWithin = 300*time.Millisecond, 50*time.Millisecond
			f.owners.holding["node-b"] = true
			return f
		}
		for _, peerTakes := range []time.Duration{0, 80 * time.Millisecond} {
			f := tight(t)
			if peerTakes == 0 {
				f.peers.holding = true
			} else {
				f.peers.onCall = func() { time.Sleep(peerTakes) }
				f.peers.unreachable["node-b"] = true
			}
			began := time.Now()
			if got := f.door.Refund(ctx, RefundOf{Envelope: sealed, Money: []byte("{}")}); got.Status != Recorded ||
				len(f.store.appended) != 1 || f.store.appended[0].Cause != "budget" {
				t.Fatalf("a refund whose peer the budget cut (%v): %+v, %+v", peerTakes, got, f.store.appended)
			}
			// The owner's 200 ms, then what the peer took: its 50 ms when it
			// minds its context.
			want := 200*time.Millisecond + cmp.Or(peerTakes, 50*time.Millisecond)
			if took := time.Since(began); took != want {
				t.Fatalf("a refund whose peer the budget cut (%v) answered after %v, want %v", peerTakes, took, want)
			}
			if peerTakes == 0 {
				if got := f.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 1}); got.Status != Retry {
					t.Fatalf("a heartbeat whose peer the budget cut: %+v", got)
				}
			}
			// The owner ran to its own wait: it failed here. The peer did not.
			if here, failing := f.evidence(); !slices.Equal(here, []string{"node-b"}) || failing != 0 {
				t.Fatalf("a peer the budget cut (%v) kept as evidence: here %v, %d leases failing", peerTakes, here,
					failing)
			}
		}

		f := tight(t)
		f.peers.holding = true
		// A publish allowed past what New takes acknowledges after 200 ms,
		// leaving the owner 50 ms of its 200.
		f.door.cfg.PublishWait, f.records.slow = 250*time.Millisecond, 200*time.Millisecond
		began := time.Now()
		if got := f.door.Settle(ctx, settle(sealed)); got.Status != Recorded || len(f.store.appended) != 1 ||
			f.store.appended[0].Cause != "budget" {
			t.Fatalf("a settle whose publish left its owner too little: %+v, %+v", got, f.store.appended)
		}
		withinBudget(t, "a settle whose publish left its owner too little", began, f)
		if here, failing := f.evidence(); len(here) != 0 || failing != 0 {
			t.Fatalf("an owner the budget cut kept as evidence: here %v, %d leases failing", here, failing)
		}
		for _, e := range f.ev.all() {
			if strings.HasPrefix(e, "peer ") {
				t.Fatalf("an owner the budget cut sent to a peer: %q", f.ev.all())
			}
		}
	})
}

// TestAnAuthorizeIsAnsweredWithinTheBudget: an authorize whose shard's
// owner holds it for the owner's full wait asks the other shard's owner
// for no more than the budget leaves, and is Busy within it; the second
// owner, cut at the budget, is no evidence.
func TestAnAuthorizeIsAnsweredWithinTheBudget(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := budgeted(t)
		f.door.cfg.OwnerWait = 400 * time.Millisecond
		f.door.cfg.Shards = func(string) int64 { return 2 }
		for _, o := range []string{"node-a", "node-b", "node-c", "node-d", "node-e"} {
			f.owners.holding[o] = true
		}
		began := time.Now()
		if got := f.door.Authorize(context.Background(), AuthorizeOf{Workspace: "ws-1", Request: "gwa-1", Estimate: 40,
			Boot: []byte("boot")}); got.Status != Busy {
			t.Fatalf("an authorize whose owners hold it: %+v", got)
		}
		withinBudget(t, "an authorize", began, f)
		// The first owner's 400 ms, and what the hops' time leaves the second.
		if took := time.Since(began); took != 500*time.Millisecond || len(f.owners.authorizes) != 2 {
			t.Fatalf("an authorize asked %d owners, and was answered after %v", len(f.owners.authorizes), took)
		}
		if here, _ := f.evidence(); len(here) != 1 {
			t.Fatalf("owners failed here: %v", here)
		}
	})
}

// TestADispositionIsAnsweredWithinTheBudget: a disposition read that holds
// is Failed within the budget.
func TestADispositionIsAnsweredWithinTheBudget(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := budgeted(t)
		f.store.holdDisp = true
		began := time.Now()
		if got := f.door.Disposition(context.Background(), DispositionOf{Envelope: sealedAt(t, "node-b", "lease-1",
			"gwa-1")}); got.Status != Failed {
			t.Fatalf("a disposition whose read holds: %+v", got)
		}
		withinBudget(t, "a disposition", began, f)
	})
}

// TestAnAnswerBudgetLeavesRoomForItsSteps: New takes an answer budget only
// with time kept for a terminal's append, and room in it for a publish's,
// an owner's and a peer's full waits and the append's.
func TestAnAnswerBudgetLeavesRoomForItsSteps(t *testing.T) {
	bubble.Test(t, testAnAnswerBudgetLeavesRoomForItsSteps)
}

func testAnAnswerBudgetLeavesRoomForItsSteps(t *testing.T) {
	f := newDoor(t, 1)
	cfg := f.door.cfg // a publish's and an owner's wait of a second each, no peers
	for _, c := range []struct{ answer, append, peer time.Duration }{
		{-time.Second, 0, 0}, {0, -time.Second, 0}, {3 * time.Second, 0, 0},
		{2*time.Second + 200*time.Millisecond, 200 * time.Millisecond, 0},
		{2*time.Second + 300*time.Millisecond, 200 * time.Millisecond, 100 * time.Millisecond},
		{time.Second, 100 * time.Millisecond, 0},
	} {
		cfg.AnswerWithin, cfg.AppendWithin, cfg.PeerWait = c.answer, c.append, c.peer
		if _, err := New(cfg); err == nil {
			t.Fatalf("an answer budget of %v keeping %v, with a peer's wait of %v", c.answer, c.append, c.peer)
		}
	}
	cfg.AnswerWithin, cfg.AppendWithin, cfg.PeerWait = 2*time.Second+201*time.Millisecond, 200*time.Millisecond, 0
	if _, err := New(cfg); err != nil {
		t.Fatal(err)
	}
}

// TestARequestThisNodeOwnsGoesThroughNoPeer: a heartbeat or a terminal
// whose owner is this node, and is not answered here, is not sent through a
// peer, which could only relay it back to this process: the heartbeat gets
// Retry and the terminal goes to the drain log, each within OwnerWait, not
// OwnerWait and a peer's wait more.
func TestARequestThisNodeOwnsGoesThroughNoPeer(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.owners.unreachable["node-a"] = true
	f.peers.heartbeat = HeartbeatAnswer{Status: Accepted, Deadline: start.Add(time.Minute)}
	f.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
	sealed := sealedAt(t, "node-a", "lease-1", "gwa-1")
	if got := f.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 1}); got.Status != Retry {
		t.Fatalf("a heartbeat this node owns, not answered here: %+v", got)
	}
	if got := f.door.Settle(ctx, settle(sealed)); got.Status != Recorded || len(f.store.appended) != 1 ||
		f.store.appended[0].Cause != "unreachable" {
		t.Fatalf("a settle this node owns, not answered here: %+v, %+v", got, f.store.appended)
	}
	for _, e := range f.ev.all() {
		if strings.HasPrefix(e, "peer ") {
			t.Fatalf("a request this node owns went through a peer: %q", f.ev.all())
		}
	}
}

// TestAnOwnerInAnotherRegionIsAskedOnceAndIsNoEvidence: one that answers is as
// any owner. One that does not leaves a heartbeat to its retry and a terminal to
// the drain log, and nothing else comes of it, however often and long it is.
func TestAnOwnerInAnotherRegionIsAskedOnceAndIsNoEvidence(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := budgeted(t)
		f.door.cfg.Elsewhere = func(owner string) bool { return owner != "node-d" }
		f.peers.heartbeat = HeartbeatAnswer{Status: Accepted, Deadline: start.Add(time.Minute)}
		f.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
		f.owners.heartbeat, f.owners.terminal = f.peers.heartbeat, OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 54}
		beat := func(owner string) HeartbeatAnswer {
			return f.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealedAt(t, owner, "l-"+owner, "gwa-"+owner), GatewaySeq: 1})
		}
		end := func(owner string) TerminalAnswer {
			return f.door.Settle(ctx, settle(sealedAt(t, owner, "l-"+owner, "gwa-"+owner)))
		}
		if got, won := beat("node-b"), end("node-b"); got.Status != Accepted || won.Status != Won || won.Charge != 54 {
			t.Fatalf("an owner of another region that answers: %+v, %+v", got, won)
		}
		// node-b answers nothing, which one call waits out, and node-c refuses.
		f.owners.holding["node-b"], f.owners.unreachable["node-c"], f.owners.unreachable["node-d"] = true, true, true
		for range 3 {
			for owner, wait := range map[string]time.Duration{"node-b": f.door.cfg.OwnerWait, "node-c": 0} {
				began := time.Now()
				if got := beat(owner); got.Status != Retry || time.Since(began) != wait {
					t.Fatalf("a heartbeat for %s: %+v after %v", owner, got, time.Since(began))
				}
				began, f.store.appended = time.Now(), nil
				if got := end(owner); got.Status != Recorded || time.Since(began) != wait {
					t.Fatalf("a settle for %s: %+v after %v", owner, got, time.Since(began))
				}
				if rows := f.store.appended; len(rows) != 1 || rows[0].Ref.LeaseID != "l-"+owner ||
					rows[0].AuthorizationID != "gwa-"+owner || rows[0].Cause != "unreachable" {
					t.Fatalf("the drain log for %s: %+v, want its settle once", owner, rows)
				}
				if _, err := f.door.RelayHeartbeat(ctx, owner, OwnerHeartbeat{}); err == nil {
					t.Fatalf("a peer's heartbeat for %s was answered", owner)
				}
				f.door.write(ctx)
			}
			f.advance(10 * time.Second)
		}
		for _, e := range f.ev.all() {
			if strings.HasPrefix(e, "peer ") || strings.HasPrefix(e, "revoke ") {
				t.Errorf("an owner of another region: %q", e)
			}
		}
		if here, failing := f.evidence(); f.door.Withdrawn() || len(here) != 0 || failing != 0 {
			t.Errorf("held against owners of another region: %q, %d leases, withdrawn %v", here, failing, f.door.Withdrawn())
		}
		// One of this region goes through its peer as ever, and is evidence, a
		// peer's call to it too.
		_, _ = f.door.RelayHeartbeat(ctx, "node-d", OwnerHeartbeat{})
		if here, _ := f.evidence(); !slices.Equal(here, []string{"node-d"}) {
			t.Errorf("held against %q after a relay, want this region's", here)
		}
		f.door.mu.Lock()
		clear(f.door.here)
		f.door.mu.Unlock()
		if got, won := beat("node-d"), end("node-d"); got.Status != Accepted || won.Status != Won || won.Charge != 55 {
			t.Fatalf("an owner of this region through a peer: %+v, %+v", got, won)
		}
		if here, _ := f.evidence(); !slices.Equal(here, []string{"node-d"}) {
			t.Errorf("held against %q, want this region's", here)
		}
	})
}

// TestAFrontDoorCutOffFromTwoOwnersWithdraws: calls to two owners that fail
// here while a peer reaches them, within the window, withdraw the front
// door: its row says so, and it takes no new request. It serves again once
// it reaches each of them that is still a member.
func TestAFrontDoorCutOffFromTwoOwnersWithdraws(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund}
	refund := func(owner string) {
		t.Helper()
		got := f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, owner, "lease-"+owner, "gwa-"+owner), Money: []byte("{}")})
		if got.Status != Won {
			t.Fatalf("a refund through a peer: %+v", got)
		}
	}
	f.owners.unreachable["node-b"], f.owners.unreachable["node-c"] = true, true
	refund("node-b")
	f.advance(6 * time.Second)
	refund("node-c")
	f.door.write(ctx)
	if f.door.Withdrawn() || len(f.node.written()) != 0 {
		t.Fatalf("two owners six seconds apart: withdrawn %v, %v", f.door.Withdrawn(), f.node.written())
	}
	f.advance(time.Second)
	refund("node-b")
	if len(f.node.written()) != 0 {
		t.Fatalf("a request wrote the row: %v", f.node.written())
	}
	f.door.write(ctx)
	if !f.door.Withdrawn() || !slices.Equal(f.node.written(), []string{store.Withdrawn}) {
		t.Fatalf("two owners within the window: withdrawn %v, %v", f.door.Withdrawn(), f.node.written())
	}
	n := len(f.ev.all())
	if got := f.door.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "r", Estimate: 1, Boot: []byte("b")}); got.Status != Busy ||
		len(f.ev.all()) != n {
		t.Fatalf("an authorize at a withdrawn front door: %+v, %q", got, f.ev.all()[n:])
	}
	f.door.probe(ctx)
	if !f.door.Withdrawn() {
		t.Fatal("served again with its owners still not reached")
	}
	f.owners.unreachable["node-b"] = false
	f.view.Members = slices.DeleteFunc(f.view.Members, func(m store.Member) bool { return m.Address == "node-c" })
	f.door.cfg.Members = fakeMembers{f.view}
	f.door.probe(ctx)
	f.door.write(ctx)
	if f.door.Withdrawn() || !slices.Equal(f.node.written(), []string{store.Withdrawn, store.Serving}) {
		t.Fatalf("its one live owner reached again: withdrawn %v, %v", f.door.Withdrawn(), f.node.written())
	}
	_, sealed := envelope(t)
	f.owners.admitted[pick("r", 1)] = OwnerAdmitted{Status: Admitted, Envelope: sealed}
	if got := f.door.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "r", Estimate: 1, Boot: []byte("b")}); got.Status != Admitted {
		t.Fatalf("an authorize after serving again: %+v", got)
	}
}

// lostTopic is a topic that takes the node's records or not, as set last. A
// probe tells began, if there is one, and then waits for its answer; one whose
// context ended ends with stopping.
type lostTopic struct {
	mu      sync.Mutex
	lost    error
	changed func()
	probes  int
	began   chan struct{}
	answer  chan error

	stopping chan struct{}
}

var errTopic = errors.New("no answer")

func (l *lostTopic) Watch(changed func()) { l.changed = changed }

func (l *lostTopic) Lost() error {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.lost
}

// set has the topic take records or not, as its publisher learns it.
func (l *lostTopic) set(lost error) {
	l.mu.Lock()
	l.lost = lost
	l.mu.Unlock()
	l.changed()
}

func (l *lostTopic) Probe(ctx context.Context) error {
	l.mu.Lock()
	l.probes++
	l.mu.Unlock()
	if l.began == nil {
		return errTopic
	}
	l.began <- struct{}{}
	select {
	case err := <-l.answer:
		if err == nil {
			l.set(nil)
		}
		return err
	case <-ctx.Done():
		<-l.stopping
		return ctx.Err()
	}
}

func (l *lostTopic) probed() int {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.probes
}

// withTopics gives f's front door two topics, as New does.
func (f *peersFixture) withTopics(t *testing.T) (settle, records *lostTopic) {
	t.Helper()
	settle, records = &lostTopic{}, &lostTopic{}
	cfg := f.door.cfg
	cfg.Topics = []Topic{settle, records}
	door, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	f.door = door
	return settle, records
}

// TestAFrontDoorWithdrawsWhileATopicIsLost: either of its topics, or its owners
// too. Its row says so and it takes no new request, until it has all of them.
func TestAFrontDoorWithdrawsWhileATopicIsLost(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newPeers(t)
		settle, records := f.withTopics(t)
		_, sealed := envelope(t)
		f.owners.admitted[pick("r", 1)] = OwnerAdmitted{Status: Admitted, Envelope: sealed}
		var row []string
		check := func(when string, withdrawn bool) {
			t.Helper()
			f.door.write(ctx)
			status, state := Admitted, store.Serving
			if withdrawn {
				status, state = Busy, store.Withdrawn
			}
			if n := len(row); n == 0 && withdrawn || n > 0 && row[n-1] != state {
				row = append(row, state)
			}
			got := f.door.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "r", Estimate: 1, Boot: []byte("b")})
			if f.door.Withdrawn() != withdrawn || got.Status != status || !slices.Equal(f.node.written(), row) {
				t.Errorf("%s: withdrawn %v, an authorize %s, the row %q; want %v, %s, %q", when, f.door.Withdrawn(), got.Status,
					f.node.written(), withdrawn, status, row)
			}
		}
		check("both topics take records", false)
		settle.set(errTopic)
		check("the settle log lost", true)
		records.set(errTopic)
		check("both lost", true)
		settle.set(nil)
		check("the records lost", true)
		records.set(nil)
		check("both back", false)
		// Two owners that only a peer reaches, and a topic: it serves with neither.
		f.door.unreachedHere("node-b")
		f.door.unreachedHere("node-c")
		settle.set(errTopic)
		check("owners and a topic lost", true)
		settle.set(nil)
		check("the topic back, the owners not", true)
		settle.set(errTopic)
		f.door.probe(ctx)
		check("the owners back, the topic not", true)
		settle.set(nil)
		check("both back", false)
	})
}

// TestRunFollowsATopicAtOnce: the row says that the node withdrew, and that it
// serves again, the moment that a topic turns, though a probe is out. Each
// ProbeEvery the topic is probed while it is lost, and only then; and Run ends
// once its probes have.
func TestRunFollowsATopicAtOnce(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newPeers(t)
		settle, records := f.withTopics(t)
		for _, topic := range []*lostTopic{settle, records} {
			topic.began, topic.answer, topic.stopping = make(chan struct{}), make(chan error), make(chan struct{})
		}
		ctx, cancel := context.WithCancel(context.Background())
		ran := make(chan struct{})
		go func() {
			defer close(ran)
			_ = f.door.Run(ctx)
		}()
		time.Sleep(3 * f.door.cfg.ProbeEvery)
		synctest.Wait()
		if settle.probed()+records.probed() != 0 || len(f.node.written()) != 0 {
			t.Errorf("both topics take records: %d and %d probes, the row %q", settle.probed(), records.probed(), f.node.written())
		}
		want := []string{}
		row := func(when, state string) {
			t.Helper()
			now := time.Now()
			synctest.Wait()
			if want = append(want, state); !slices.Equal(f.node.written(), want) || !time.Now().Equal(now) {
				t.Errorf("%s: the row %q, want %q", when, f.node.written(), want)
			}
		}
		// Its first probe is not answered, and its second is.
		settle.set(errTopic)
		row("the settle log lost", store.Withdrawn)
		lost := time.Now()
		<-settle.began
		if at := time.Since(lost); at != f.door.cfg.ProbeEvery {
			t.Errorf("probed after %v", at)
		}
		settle.answer <- errTopic
		synctest.Wait()
		if !f.door.Withdrawn() || len(f.node.written()) != len(want) {
			t.Errorf("a probe that was not answered: withdrawn %v, the row %q", f.door.Withdrawn(), f.node.written())
		}
		<-settle.began
		settle.answer <- nil
		row("its probe answered", store.Serving)
		// A record is answered while a probe is out, and the other topic is lost
		// meanwhile.
		settle.set(errTopic)
		row("the settle log lost again", store.Withdrawn)
		<-settle.began
		settle.set(nil)
		row("back by itself, its probe out", store.Serving)
		records.set(errTopic)
		row("the records lost, the settle log's probe out", store.Withdrawn)
		<-records.began
		// A tick waits for each as Run ends, and has it probe no more.
		time.Sleep(f.door.cfg.ProbeEvery)
		cancel()
		for _, topic := range []*lostTopic{settle, records} {
			synctest.Wait()
			select {
			case <-ran:
				t.Error("Run ended with a probe out")
			default:
			}
			close(topic.stopping)
		}
		<-ran
		if settle.probed() != 3 || records.probed() != 1 {
			t.Errorf("%d and %d probes, want 3 and 1", settle.probed(), records.probed())
		}
	})
}

// TestAnOwnerThatCannotPublishAdmitsNothingForAPeer: it is Busy, so the front
// door that asked goes on. One that only cannot reach the owners admits.
func TestAnOwnerThatCannotPublishAdmitsNothingForAPeer(t *testing.T) {
	bubble.Test(t, testAnOwnerThatCannotPublishAdmitsNothingForAPeer)
}

func testAnOwnerThatCannotPublishAdmitsNothingForAPeer(t *testing.T) {
	f := newPeers(t)
	settle, records := f.withTopics(t)
	lf := newLocal(t)
	lf.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 1, Boot: []byte("b")}) // its lease is there
	handler := Handler(f.door, lf.local)
	ask := func(when string, want Status) {
		t.Helper()
		var got OwnerAdmitted
		held := lf.held(t)
		body := posted(t, handler, "/owner/authorize", `{"Workspace":"ws-1","Shard":0,"Estimate":1,"Boot":"Yg=="}`)
		if err := json.Unmarshal([]byte(body), &got); err != nil || got.Status != want || (lf.held(t) != held) != (want == Admitted) {
			t.Errorf("%s: %q (%v), held %d after %d; want %s", when, body, err, lf.held(t), held, want)
		}
	}
	ask("both topics take records", Admitted)
	for _, topic := range []*lostTopic{settle, records} {
		topic.set(errTopic)
		ask("a topic lost", Busy)
		topic.set(nil)
		ask("and back", Admitted)
	}
	f.door.unreachedHere("node-b")
	f.door.unreachedHere("node-c")
	if ask("two owners out of its reach", Admitted); !f.door.Withdrawn() {
		t.Error("the front door is not withdrawn")
	}
}

// TestTopicsNeedARow: without one the node could not say that it withdrew.
func TestTopicsNeedARow(t *testing.T) {
	cfg := newPeers(t).door.cfg
	cfg.Topics = []Topic{&lostTopic{}}
	if _, err := New(cfg); err != nil {
		t.Error(err)
	}
	cfg.Node = nil
	if _, err := New(cfg); err == nil {
		t.Error("a front door with topics and no row was made")
	}
}

// TestALeaseWhoseOwnerNoOneReachesIsRevoked: a lease whose owner neither
// this front door nor its peer has reached for RevokeAfter is revoked,
// once; one lease a RevokeEvery; one reached meanwhile starts over; and a
// withdrawn front door revokes none.
func TestALeaseWhoseOwnerNoOneReachesIsRevoked(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	fail := func(lease string) {
		t.Helper()
		f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, "node-b", lease, "gwa-"+lease), Money: []byte("{}")})
		f.door.write(ctx)
	}
	revoked := func() []string {
		var out []string
		for _, e := range f.ev.all() {
			var lease string
			if n, _ := fmt.Sscanf(e, "revoke %s", &lease); n == 1 {
				out = append(out, lease)
			}
		}
		return out
	}
	fail("l1")
	fail("l2")
	f.advance(10*time.Second - time.Microsecond)
	fail("l1")
	if got := revoked(); len(got) != 0 {
		t.Fatalf("revoked before ten seconds: %v", got)
	}
	f.advance(time.Microsecond)
	fail("l1")
	fail("l2")
	fail("l1")
	if got := revoked(); !slices.Equal(got, []string{"l1"}) {
		t.Fatalf("revoked at ten seconds, one a minute: %v", got)
	}
	f.advance(time.Minute)
	fail("l2")
	fail("l1")
	if got := revoked(); !slices.Equal(got, []string{"l1", "l2"}) {
		t.Fatalf("revoked a minute later: %v", got)
	}
	f.advance(time.Minute)
	fail("l1")
	if got := revoked(); !slices.Equal(got, []string{"l1", "l2"}) {
		t.Fatalf("a lease revoked again: %v", got)
	}

	// A revocation that failed is tried again, at the rate's next turn.
	f = newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	f.store.failRevoke = 1
	fail("l5")
	f.advance(10 * time.Second)
	fail("l5")
	f.advance(time.Minute)
	fail("l5")
	if got := revoked(); !slices.Equal(got, []string{"l5", "l5"}) {
		t.Fatalf("a revocation that failed, then again: %v", got)
	}

	f = newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	fail("l3")
	f.advance(11 * time.Second)
	f.owners.unreachable["node-b"] = false
	f.owners.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund}
	fail("l3")
	f.owners.unreachable["node-b"] = true
	fail("l3")
	f.advance(9 * time.Second)
	fail("l3")
	if got := revoked(); len(got) != 0 {
		t.Fatalf("a lease reached meanwhile: revoked %v", got)
	}

	f = newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	f.door.mu.Lock()
	f.door.withdrawn = true
	f.door.mu.Unlock()
	fail("l4")
	f.advance(10 * time.Second) // its holds alive still
	fail("l4")
	if got := revoked(); len(got) != 0 {
		t.Fatalf("a withdrawn front door revoked %v", got)
	}

	f = newPeers(t)
	settle, _ := f.withTopics(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	settle.set(errTopic)
	fail("l6")
	f.advance(10 * time.Second)
	fail("l6")
	if got := revoked(); len(got) != 0 {
		t.Fatalf("a front door withdrawn for a topic revoked %v", got)
	}
	settle.set(nil)
	fail("l6")
	if got := revoked(); !slices.Equal(got, []string{"l6"}) {
		t.Fatalf("back, it revoked %v", got)
	}
}

// TestACheckIsNoEvidence: whatever becomes of a check, on whose answer no
// stream's life depends, the front door holds nothing against an owner, its leases
// or itself, and nothing is forgotten of what it held. No peer is asked.
func TestACheckIsNoEvidence(t *testing.T) { bubble.Test(t, testACheckIsNoEvidence) }

func testACheckIsNoEvidence(t *testing.T) {
	ctx := context.Background()
	send := func(f *peersFixture, owner string, check bool) HeartbeatAnswer {
		t.Helper()
		got := f.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealedAt(t, owner, "l-"+owner, "gwa-"+owner), GatewaySeq: 2,
			Hash: digestOf([]byte("h2")), Check: check})
		f.door.write(ctx)
		return got
	}

	// Two owners out of reach here and not at the peer, and a lease whose owner
	// no one reaches for longer than it takes to revoke one.
	f := newPeers(t)
	for _, owner := range []string{"node-b", "node-c"} {
		f.owners.unreachable[owner] = true
		for range 3 {
			if got := send(f, owner, true); got.Status != Retry || got.Hold != nil {
				t.Fatalf("a check whose owner is not reached: %+v", got)
			}
		}
	}
	f.peers.unreachable["node-b"] = true
	for range 3 {
		f.advance(10 * time.Second)
		send(f, "node-b", true)
	}
	for _, e := range f.ev.all() {
		if !strings.HasPrefix(e, "owner node-") {
			t.Errorf("a check did %q", e)
		}
	}
	if f.door.Withdrawn() || len(f.door.failing) != 0 || len(f.door.unreached) != 0 || f.door.TakeTally() != (Tally{}) ||
		f.door.seq != 0 || len(f.door.here) != 0 || len(f.door.reachedAt) != 0 {
		t.Errorf("checks are held against %v and %v", f.door.failing, f.door.unreached)
	}

	// Nor does one that a peer relays, answered or not.
	f = newPeers(t)
	relay := func(owner string, reached bool) {
		t.Helper()
		f.owners.heartbeat = HeartbeatAnswer{Status: Rejected, Hold: &HeartbeatHold{Before: 7, Rule: "usage_regression"}}
		seq, here, at := f.door.seq, len(f.door.here), len(f.door.reachedAt)
		req := OwnerHeartbeat{Lease: "l-" + owner, Auth: "gwa-" + owner, GatewaySeq: 2, Hash: digestOf([]byte("h2")), Check: true}
		got, err := f.door.RelayHeartbeat(ctx, owner, req)
		if (err == nil) != reached || reached && !reflect.DeepEqual(got, f.owners.heartbeat) {
			t.Fatalf("a check relayed to %s: %+v %v, want reached %v", owner, got, err, reached)
		}
		if sent := f.owners.heartbeats[len(f.owners.heartbeats)-1]; !reflect.DeepEqual(sent, req) {
			t.Errorf("a check was relayed as %+v", sent)
		}
		if f.door.seq != seq || len(f.door.here) != here || len(f.door.reachedAt) != at {
			t.Errorf("a check relayed to %s, reached %v, was kept: here %v, reached %v", owner, reached, f.door.here, f.door.reachedAt)
		}
	}
	for _, owner := range []string{"node-b", "node-c"} {
		f.owners.unreachable[owner] = true
		relay(owner, false)
	}
	if f.door.Withdrawn() || len(f.door.failing) != 0 {
		t.Errorf("relayed checks are held against %v", f.door.failing)
	}
	f = newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	send(f, "node-b", false)
	f.owners.unreachable["node-b"] = false
	relay("node-b", true)
	f.owners.unreachable["node-b"] = true
	f.advance(10 * time.Second)
	send(f, "node-b", false)
	if !slices.Contains(f.ev.all(), "revoke l-node-b") {
		t.Errorf("a relayed check's answer made the lease's owner reached: %q", f.ev.all())
	}

	// What a heartbeat found stands after a check is answered.
	f = newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	send(f, "node-b", false)
	f.owners.unreachable["node-b"] = false
	send(f, "node-b", true)
	f.owners.unreachable["node-b"] = true
	f.advance(10 * time.Second)
	send(f, "node-b", false)
	if !slices.Contains(f.ev.all(), "revoke l-node-b") {
		t.Errorf("a check's answer made the lease's owner reached: %q", f.ev.all())
	}
}

// TestPeersInTheProcess: a front door that cannot reach an owner has its
// peer in the process relay the terminal to it, and the owner's winner is
// the answer.
func TestPeersInTheProcess(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newLocal(t) // the owner, at node-a
		_, e := f.admit(t, OwnerAuthorize{Workspace: "ws-1", Estimate: 40, Boot: []byte("boot")})
		sealed, err := Seal(key, e)
		if err != nil {
			t.Fatal(err)
		}
		ev := &events{}
		view := owners("node-x", "node-a", "node-c")
		door := func(self string, to Owners, peers Peers) *FrontDoor {
			d, err := New(Config{Enabled: everyWorkspace, Owners: to, Store: &fakeStore{ev: ev}, Records: &fakeRecords{ev: ev},
				Members: fakeMembers{view}, Key: key, Shards: func(string) int64 { return 1 }, OwnerWait: time.Second,
				PublishWait: time.Second, Self: self, Peers: peers, PeerWait: time.Second})
			if err != nil {
				t.Fatal(err)
			}
			return d
		}
		c := door("node-c", Direct{"node-a": f.local}, nil)
		x := door("node-x", Direct{}, DirectPeers{"node-c": c})
		got := x.Settle(ctx, settle(sealed))
		if !reflect.DeepEqual(got, TerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}) {
			t.Fatalf("a settle relayed through node-c: %+v", got)
		}
		if _, err := (DirectPeers{}).Terminal(ctx, "node-y", "node-a", OwnerTerminal{}); !errors.Is(err, ErrUnreachable) {
			t.Fatalf("a peer not in the process: %v", err)
		}
	})
}

// TestAPeersAnswerStartsALeaseOver: a lease whose owner a peer reached is
// not failing: its time to revocation starts again at its next failure.
func TestAPeersAnswerStartsALeaseOver(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	f.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund}
	refund := func() {
		t.Helper()
		f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, "node-b", "l1", "gwa-l1"), Money: []byte("{}")})
		f.door.write(ctx)
	}
	refund()
	f.advance(9 * time.Second)
	f.peers.unreachable["node-b"] = false
	refund() // through the peer
	f.peers.unreachable["node-b"] = true
	f.advance(time.Second)
	refund()
	f.advance(9 * time.Second)
	refund()
	for _, e := range f.ev.all() {
		if strings.HasPrefix(e, "revoke ") {
			t.Fatalf("revoked nine seconds after a peer reached its owner: %q", f.ev.all())
		}
	}
	f.advance(time.Second)
	refund()
	if !slices.Contains(f.ev.all(), "revoke l1") {
		t.Fatalf("not revoked ten seconds after its last failure began: %q", f.ev.all())
	}
}

// withdrawn withdraws the fixture's front door: calls to node-b and node-c
// fail here while a peer reaches them.
func (f *peersFixture) withdrawn(t *testing.T) {
	t.Helper()
	f.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund}
	f.owners.unreachable["node-b"], f.owners.unreachable["node-c"] = true, true
	for _, o := range []string{"node-b", "node-c"} {
		f.door.Refund(context.Background(), RefundOf{Envelope: sealedAt(t, o, "lease-"+o, "gwa-"+o), Money: []byte("{}")})
	}
	if !f.door.Withdrawn() {
		t.Fatal("not withdrawn")
	}
}

// TestTheRowGetsTheStatesInTheOrderWanted: the row is written the latest
// state wanted when Run writes, unless it says so already, and a state wanted
// while a write is under way is written after it, so the row ends at the latest.
func TestTheRowGetsTheStatesInTheOrderWanted(t *testing.T) {
	endsWithinAMinute(t)
	ctx := context.Background()
	f := newPeers(t)
	f.door.cfg.OwnerWait = time.Minute
	f.withdrawn(t)
	f.owners.unreachable["node-b"], f.owners.unreachable["node-c"] = false, false
	f.door.probe(ctx)
	f.door.write(ctx)
	if got := f.node.written(); len(got) != 0 {
		t.Fatalf("withdrawn and serving again before Run wrote, with a row that says serving: %v", got)
	}

	f = newPeers(t)
	f.door.cfg.OwnerWait = time.Minute
	f.withdrawn(t)
	f.node.gated()
	nodeGate := f.node.gate
	openGate := sync.OnceFunc(func() { close(nodeGate) })
	defer openGate()
	wrote := make(chan struct{})
	go func() {
		f.door.write(ctx)
		close(wrote)
	}()
	if got := <-f.node.began; got != store.Withdrawn {
		t.Fatalf("the first write: %s", got)
	}
	f.owners.unreachable["node-b"], f.owners.unreachable["node-c"] = false, false
	f.door.probe(ctx)
	openGate()
	<-wrote
	if got := f.node.written(); !slices.Equal(got, []string{store.Withdrawn, store.Serving}) {
		t.Fatalf("the row's writes: %v", got)
	}
}

// TestARequestWaitsForNoWrite: a heartbeat that withdraws the front door,
// or that makes a lease due for revocation, answers without the write,
// which Run makes.
func TestARequestWaitsForNoWrite(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newPeers(t)
		f.node.gated()
		f.peers.heartbeat = HeartbeatAnswer{Status: Accepted}
		f.owners.unreachable["node-b"], f.owners.unreachable["node-c"] = true, true
		beat := func(owner, lease string) HeartbeatAnswer {
			t.Helper()
			return f.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealedAt(t, owner, lease, "gwa-"+lease), GatewaySeq: 1})
		}
		began := time.Now()
		beat("node-b", "l1")
		beat("node-c", "l2")
		if !f.door.Withdrawn() || time.Since(began) != 0 {
			t.Fatalf("withdrawn %v after %v", f.door.Withdrawn(), time.Since(began))
		}
		select {
		case got := <-f.node.began:
			t.Fatalf("a request wrote the row: %s", got)
		default:
		}

		g := newPeers(t)
		g.owners.unreachable["node-b"], g.peers.unreachable["node-b"] = true, true
		g.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealedAt(t, "node-b", "l3", "gwa-l3"), GatewaySeq: 1})
		g.advance(10 * time.Second)
		g.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealedAt(t, "node-b", "l3", "gwa-l3"), GatewaySeq: 1})
		if slices.Contains(g.ev.all(), "revoke l3") {
			t.Fatalf("a request revoked: %q", g.ev.all())
		}
		g.door.write(ctx)
		if !slices.Contains(g.ev.all(), "revoke l3") {
			t.Fatalf("Run did not revoke: %q", g.ev.all())
		}
	})
}

// TestRunEndsWithItsWrites: Run returns once a write under way has ended
// with its context, and once it has, no request writes.
func TestRunEndsWithItsWrites(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newPeers(t)
		f.node.gated()
		nodeGate := f.node.gate
		openNode := sync.OnceFunc(func() { close(nodeGate) })
		ctx, cancel := context.WithCancel(context.Background())
		ran1 := make(chan struct{})
		go func() {
			_ = f.door.Run(ctx)
			close(ran1)
		}()
		defer func() { <-ran1 }()
		defer openNode()
		defer cancel()
		synctest.Wait()
		f.withdrawn(t)
		began := time.Now()
		synctest.Wait()
		select {
		case <-f.node.began:
		default:
			t.Fatal("Run did not begin writing after withdrawal")
		}
		if time.Since(began) != 0 {
			t.Fatalf("write began after %v, want 0", time.Since(began))
		}
		select {
		case <-f.node.canceled:
			t.Fatal("write context ended before the cancel")
		default:
		}
		began = time.Now()
		cancel()
		synctest.Wait()
		select {
		case <-f.node.canceled:
		default:
			t.Fatal("write context did not end on cancel")
		}
		if time.Since(began) != 0 {
			t.Fatalf("write context ended after %v", time.Since(began))
		}
		time.Sleep(100 * time.Millisecond)
		synctest.Wait()
		select {
		case <-ran1:
			t.Fatal("Run ended before its write")
		default:
		}
		began = time.Now()
		openNode()
		synctest.Wait()
		select {
		case <-ran1:
		default:
			t.Fatal("Run did not end")
		}
		if time.Since(began) != 0 {
			t.Fatalf("Run ended %v after its write, want 0", time.Since(began))
		}
		select {
		case <-f.node.ended:
		default:
			t.Fatal("Run ended before its write")
		}
		f.owners.unreachable["node-d"], f.owners.unreachable["node-e"] = true, true
		f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
		for range 2 {
			for _, o := range []string{"node-d", "node-e", "node-b"} {
				f.door.Refund(context.Background(), RefundOf{Envelope: sealedAt(t, o, "lease-"+o, "gwa-"+o), Money: []byte("{}")})
			}
			f.advance(time.Hour)
		}
		select {
		case got := <-f.node.began:
			t.Fatalf("a write after Run ended: %s", got)
		default:
		}
		for _, e := range f.ev.all() {
			if strings.HasPrefix(e, "revoke ") {
				t.Fatalf("a revocation after Run ended: %q", f.ev.all())
			}
		}

		// A revocation under way when Run's context ends.
		g := newPeers(t)
		storeGate := make(chan struct{})
		g.store.gate, g.store.canceled = storeGate, make(chan struct{})
		g.store.revoking, g.store.revoked = make(chan string, 8), make(chan string, 8)
		openStore := sync.OnceFunc(func() { close(storeGate) })
		g.owners.unreachable["node-b"], g.peers.unreachable["node-b"] = true, true
		fail := func(lease string) {
			g.door.Refund(context.Background(), RefundOf{Envelope: sealedAt(t, "node-b", lease, "gwa-"+lease), Money: []byte("{}")})
		}
		ctx2, cancel2 := context.WithCancel(context.Background())
		ran2 := make(chan struct{})
		go func() {
			_ = g.door.Run(ctx2)
			close(ran2)
		}()
		defer func() { <-ran2 }()
		defer openStore()
		defer cancel2()
		synctest.Wait()
		fail("l1")
		fail("l2")
		g.advance(10 * time.Second)
		fail("l1")
		fail("l2")
		began = time.Now()
		synctest.Wait()
		select {
		case <-g.store.revoking:
		default:
			t.Fatal("Run did not begin revoking once due")
		}
		if time.Since(began) != 0 {
			t.Fatalf("revocation began after %v, want 0", time.Since(began))
		}
		select {
		case <-g.store.canceled:
			t.Fatal("revocation context ended before the cancel")
		default:
		}
		began = time.Now()
		cancel2()
		synctest.Wait()
		select {
		case <-g.store.canceled:
		default:
			t.Fatal("revocation context did not end on cancel")
		}
		if time.Since(began) != 0 {
			t.Fatalf("revocation context ended after %v", time.Since(began))
		}
		time.Sleep(100 * time.Millisecond)
		synctest.Wait()
		select {
		case <-ran2:
			t.Fatal("Run ended before its revocation")
		default:
		}
		began = time.Now()
		openStore()
		synctest.Wait()
		select {
		case <-ran2:
		default:
			t.Fatal("Run did not end")
		}
		if time.Since(began) != 0 {
			t.Fatalf("Run ended %v after its revocation, want 0", time.Since(began))
		}
		select {
		case <-g.store.revoked:
		default:
			t.Fatal("Run ended before its revocation")
		}
		g.advance(time.Hour)
		fail("l2")
		time.Sleep(100 * time.Millisecond)
		synctest.Wait()
		select {
		case got := <-g.store.revoking:
			t.Fatalf("a revocation after Run ended: %s", got)
		default:
		}
	})
}

// TestARevocationIsDecidedWhenItIsMade: the writer decides each revocation
// as it makes it, from the failures kept then: a lease whose owner answered
// and that failed again since starts over, however long it had failed
// before; and the leases due go a RevokeEvery apart, however late the
// writer runs.
func TestARevocationIsDecidedWhenItIsMade(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	f.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund}
	refund := func(lease string) {
		t.Helper()
		f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, "node-b", lease, "gwa-"+lease), Money: []byte("{}")})
	}
	refund("l1")
	f.advance(10 * time.Second)
	refund("l1") // due
	f.peers.unreachable["node-b"] = false
	refund("l2") // node-b reached through the peer
	f.peers.unreachable["node-b"] = true
	f.advance(time.Microsecond)
	refund("l1") // failing again, from now
	f.door.write(ctx)
	if slices.Contains(f.ev.all(), "revoke l1") {
		t.Fatalf("revoked from a failure its owner answered since: %q", f.ev.all())
	}
	f.advance(10 * time.Second)
	refund("l1")
	f.door.write(ctx)
	if !slices.Contains(f.ev.all(), "revoke l1") {
		t.Fatalf("not revoked ten seconds after failing again: %q", f.ev.all())
	}

	g := newPeers(t)
	g.owners.unreachable["node-b"], g.peers.unreachable["node-b"] = true, true
	fail := func(lease string) {
		t.Helper()
		g.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, "node-b", lease, "gwa-"+lease), Money: []byte("{}")})
	}
	revoked := func() []string {
		var out []string
		for _, e := range g.ev.all() {
			if lease, ok := strings.CutPrefix(e, "revoke "); ok {
				out = append(out, lease)
			}
		}
		return out
	}
	fail("l1")
	g.advance(10 * time.Second)
	fail("l1") // due, the writer late
	g.advance(50 * time.Second)
	fail("l2")
	g.advance(10 * time.Second)
	fail("l2") // due a minute later
	g.door.write(ctx)
	g.door.write(ctx)
	if got := revoked(); !slices.Equal(got, []string{"l1"}) {
		t.Fatalf("a late writer: revoked %v", got)
	}
	g.advance(time.Minute - time.Microsecond)
	g.door.write(ctx)
	if got := revoked(); !slices.Equal(got, []string{"l1"}) {
		t.Fatalf("within a minute of the last revocation: revoked %v", got)
	}
	g.advance(time.Microsecond)
	g.door.write(ctx)
	if got := revoked(); !slices.Equal(got, []string{"l1", "l2"}) {
		t.Fatalf("a minute after the last revocation: revoked %v", got)
	}
}

// TestTimesAreReadInTheOrderSeen: a failure whose clock is read before an
// answer from its owner and that is numbered after it would start a
// failure period that answer should have ended; read under the front door's
// lock, the time and its number agree, and the lease's next failure starts
// over.
func TestTimesAreReadInTheOrderSeen(t *testing.T) {
	endsWithinAMinute(t)
	ctx := context.Background()
	f := newPeers(t)
	f.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund}
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	refund := func(lease string) {
		f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, "node-b", lease, "gwa-"+lease), Money: []byte("{}")})
	}
	slow := make(chan struct{})
	f.mu.Lock()
	f.slowAt, f.slow, f.slowed = 2, slow, make(chan struct{}) // l1's failure everywhere
	f.mu.Unlock()
	openSlow := sync.OnceFunc(func() { close(slow) })
	defer openSlow()
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		refund("l1") // fails here, at the peer, then reads the clock slowly
	}()
	<-f.slowed
	f.advance(5 * time.Second)
	f.peers.unreachable["node-b"] = false
	l2Done := make(chan struct{})
	go func() {
		defer wg.Done()
		defer close(l2Done)
		refund("l2") // node-b answers through the peer
	}()
	buf := make([]byte, 64<<10)
	for deadline := time.Now().Add(time.Minute); ; runtime.Gosched() {
		select {
		case <-l2Done:
			goto release
		default:
		}
		for {
			n := runtime.Stack(buf, true)
			if n < len(buf) {
				buf = buf[:n]
				break
			}
			buf = make([]byte, len(buf)*2)
		}
		for block := range strings.SplitSeq(string(buf), "\n\n") {
			if strings.Contains(block, "sync.Mutex.Lock") && strings.Contains(block, "(*FrontDoor).failedHere") {
				goto release
			}
		}
		buf = buf[:cap(buf)]
		if time.Now().After(deadline) {
			t.Fatal("l2 did not wait on the front door's lock")
		}
	}
release:
	openSlow()
	wg.Wait()
	f.peers.unreachable["node-b"] = true
	f.advance(5 * time.Second)
	refund("l1")
	f.door.write(ctx)
	if slices.Contains(f.ev.all(), "revoke l1") {
		t.Fatalf("revoked five seconds after its owner answered: %q", f.ev.all())
	}
}

// TestRevocationsAreSpacedFromTheirEnd: a revocation that takes a while
// holds the next a RevokeEvery from when it ended.
func TestRevocationsAreSpacedFromTheirEnd(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	fail := func(lease string) {
		f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, "node-b", lease, "gwa-"+lease), Money: []byte("{}")})
	}
	fail("l1")
	fail("l2")
	f.advance(10 * time.Second)
	fail("l1")
	fail("l2") // both due
	f.store.onRevoke = func() { f.advance(time.Minute) }
	f.door.write(ctx)
	f.store.onRevoke = nil
	revoked := func() int {
		n := 0
		for _, e := range f.ev.all() {
			if strings.HasPrefix(e, "revoke ") {
				n++
			}
		}
		return n
	}
	if n := revoked(); n != 1 {
		t.Fatalf("%d revocations as the first ended a minute after it began", n)
	}
	f.advance(time.Minute - time.Microsecond)
	f.door.write(ctx)
	if n := revoked(); n != 1 {
		t.Fatalf("%d revocations within a minute of the first's end", n)
	}
	f.advance(time.Microsecond)
	f.door.write(ctx)
	if n := revoked(); n != 2 {
		t.Fatalf("%d revocations a minute after the first's end", n)
	}
}

// TestAProbeKeepsAnOwnerThatFailedHereAgain: an owner whose call fails here
// during its probe keeps the front door withdrawn, though the peer could
// not reach it either.
func TestAProbeKeepsAnOwnerThatFailedHereAgain(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.withdrawn(t)
	f.owners.unreachable["node-b"], f.owners.unreachable["node-c"] = false, false
	f.owners.pinging, f.owners.pingGate = make(chan string), make(chan struct{})
	probed := make(chan struct{})
	go func() {
		f.door.probe(ctx)
		close(probed)
	}()
	first := <-f.owners.pinging
	f.owners.unreachable[first], f.peers.unreachable[first] = true, true
	f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, first, "lease-x", "gwa-x"), Money: []byte("{}")})
	f.owners.unreachable[first], f.peers.unreachable[first] = false, false
	close(f.owners.pingGate)
	go func() {
		for range f.owners.pinging {
		}
	}()
	<-probed
	if !f.door.Withdrawn() {
		t.Fatalf("served again with %s's call failing here during its probe", first)
	}

	// An owner that answered its ping, then failed here, at the peer too,
	// or in a relay for a peer, while another's ping was under way.
	for name, fail := range map[string]func(g *peersFixture, owner string){
		"a request": func(g *peersFixture, owner string) {
			g.owners.unreachable[owner], g.peers.unreachable[owner] = true, true
			g.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, owner, "lease-y", "gwa-y"), Money: []byte("{}")})
			g.owners.unreachable[owner], g.peers.unreachable[owner] = false, false
		},
		"a relay": func(g *peersFixture, owner string) {
			g.owners.unreachable[owner] = true
			if _, err := g.door.RelayTerminal(ctx, owner, OwnerTerminal{}); err == nil {
				t.Fatal("a relay to an owner not reached answered")
			}
			g.owners.unreachable[owner] = false
		},
	} {
		g := newPeers(t)
		g.withdrawn(t)
		g.owners.unreachable["node-b"], g.owners.unreachable["node-c"] = false, false
		g.owners.pinging, g.owners.pingGate = make(chan string), make(chan struct{})
		probed := make(chan struct{})
		go func() {
			g.door.probe(ctx)
			close(probed)
		}()
		answered := <-g.owners.pinging
		g.owners.pingGate <- struct{}{}
		<-g.owners.pinging // the other's ping under way
		fail(g, answered)
		g.owners.pingGate <- struct{}{}
		<-probed
		if !g.door.Withdrawn() {
			t.Fatalf("%s: served again with %s failing here after it answered its ping", name, answered)
		}
	}
}

// TestTheWindowIsBetweenThePeersAnswers: a failure here is evidence
// against the front door once a peer answers, and is dated then; evidence
// for two owners within the window of one another withdraws it, however
// far apart the failures here were.
func TestTheWindowIsBetweenThePeersAnswers(t *testing.T) {
	ctx := context.Background()
	for name, c := range map[string]struct {
		slowFirst, slowSecond time.Duration
		apart                 time.Duration
		withdraws             bool
	}{
		"failures 5.05 seconds apart, answers 4.95":     {100 * time.Millisecond, 0, 5050 * time.Millisecond, true},
		"failures 4.95 seconds apart, answers 5.05":     {0, 100 * time.Millisecond, 4950 * time.Millisecond, false},
		"answers exactly the window apart":              {0, 0, 5 * time.Second, true},
		"failures 9.8 seconds apart, answers 4.9":       {4900 * time.Millisecond, 0, 9800 * time.Millisecond, true},
		"failures 4.9 seconds apart, answers 9.8 apart": {0, 4900 * time.Millisecond, 4900 * time.Millisecond, false},
	} {
		f := newPeers(t)
		f.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund}
		f.owners.unreachable["node-b"], f.owners.unreachable["node-c"] = true, true
		refund := func(owner string, slow time.Duration) {
			f.peers.onCall = func() { f.advance(slow) }
			f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, owner, "lease-"+owner, "gwa-"+owner), Money: []byte("{}")})
			f.peers.onCall = nil
		}
		began := f.clock()
		refund("node-b", c.slowFirst)
		f.advance(began.Add(c.apart).Sub(f.clock()))
		refund("node-c", c.slowSecond)
		if f.door.Withdrawn() != c.withdraws {
			t.Fatalf("%s: withdrawn %v", name, f.door.Withdrawn())
		}
	}
}

// TestAnAuthorizeThatFailsHereCounts: an authorize whose owner a call here
// does not reach is a failure here, as a probe reads it; one whose request
// ended is not.
func TestAnAuthorizeThatFailsHereCounts(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	owner, _ := f.view.Owner(ring.ShardKey("ws-1", 0))
	f.owners.unreachable[owner.Address] = true
	ended, cancel := context.WithCancel(ctx)
	cancel()
	authorize := func(ctx context.Context) {
		f.door.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "r", Estimate: 1, Boot: []byte("b")})
	}
	here := func() uint64 {
		f.door.mu.Lock()
		defer f.door.mu.Unlock()
		return f.door.here[owner.Address].seq
	}
	authorize(ended)
	if got := here(); got != 0 {
		t.Fatalf("an ended authorize counted as a failure here: %d", got)
	}
	authorize(ctx)
	if got := here(); got == 0 {
		t.Fatal("an authorize whose owner failed here did not count")
	}
}

// TestARevokedMarkLastsFromTheRevocationsEnd: a revocation that takes a
// while marks its lease from its end, since a renewal may land while it is
// under way, and the lease's holds may live HoldLife from then.
func TestARevokedMarkLastsFromTheRevocationsEnd(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	eol := start.Add(3*time.Hour + 10*time.Minute) // a hold the last renewal, under the revocation, admitted
	fail := func() {
		f.door.Refund(ctx, RefundOf{Envelope: sealedUntil(t, "node-b", "l1", "gwa-l1", eol), Money: []byte("{}")})
		f.door.write(ctx)
	}
	fail()
	f.advance(10 * time.Second)
	f.store.onRevoke = func() { f.advance(time.Minute) }
	fail() // revoked from 10 seconds to 70
	f.store.onRevoke = nil
	f.advance(3*time.Hour - 5*time.Second) // past HoldLife from the revocation's start, not its end
	f.door.forget()
	fail()
	f.advance(10 * time.Second)
	fail()
	n := 0
	for _, e := range f.ev.all() {
		if e == "revoke l1" {
			n++
		}
	}
	if n != 1 {
		t.Fatalf("l1 revoked %d times, its hold alive past HoldLife from the revocation's start", n)
	}
}

// TestAnEndedHoldIsNoEvidence: a request for a hold past its end of life,
// as its envelope states, makes its lease no closer to revocation; and the
// marks of leases revoked go once their holds have all ended.
func TestAnEndedHoldIsNoEvidence(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	fail := func(lease string, eol time.Time) {
		f.door.Refund(ctx, RefundOf{Envelope: sealedUntil(t, "node-b", lease, "gwa-"+lease, eol), Money: []byte("{}")})
		f.door.write(ctx)
	}
	ended := start.Add(-time.Second)
	fail("l1", ended)
	f.advance(10 * time.Second)
	fail("l1", ended)
	if slices.Contains(f.ev.all(), "revoke l1") {
		t.Fatalf("a lease revoked on ended holds' failures: %q", f.ev.all())
	}
	fail("l2", start.Add(time.Hour))
	f.advance(10 * time.Second)
	fail("l2", start.Add(time.Hour))
	if !slices.Contains(f.ev.all(), "revoke l2") {
		t.Fatalf("l2 not revoked: %q", f.ev.all())
	}
	f.advance(3*time.Hour - time.Second)
	f.door.forget()
	f.door.mu.Lock()
	kept := len(f.door.revoked)
	f.door.mu.Unlock()
	if kept != 1 {
		t.Fatalf("%d revoked leases kept within their holds' life", kept)
	}
	f.advance(2 * time.Second)
	f.door.forget()
	f.door.mu.Lock()
	kept = len(f.door.revoked)
	f.door.mu.Unlock()
	if kept != 0 {
		t.Fatalf("%d revoked leases kept past their holds' life", kept)
	}
}

// TestALeaseIsRevokedOnce: a revoked lease whose calls go on failing past
// the hour the front door keeps what it saw is not revoked again.
func TestALeaseIsRevokedOnce(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	eol := start.Add(3 * time.Hour) // within HoldLife of the revocation, as every hold of l1 is
	for range 13 {
		f.door.Refund(ctx, RefundOf{Envelope: sealedUntil(t, "node-b", "l1", "gwa-l1", eol), Money: []byte("{}")})
		f.door.write(ctx)
		f.door.forget()
		f.advance(20 * time.Minute)
	}
	n := 0
	for _, e := range f.ev.all() {
		if e == "revoke l1" {
			n++
		}
	}
	if n != 1 {
		t.Fatalf("l1 revoked %d times over four hours of failures", n)
	}

	// Nor once its calls have stopped for hours, and come again.
	g := newPeers(t)
	g.owners.unreachable["node-b"], g.peers.unreachable["node-b"] = true, true
	fail := func() {
		g.door.Refund(ctx, RefundOf{Envelope: sealedUntil(t, "node-b", "l1", "gwa-l1", eol), Money: []byte("{}")})
		g.door.write(ctx)
	}
	fail()
	g.advance(10 * time.Second)
	fail()
	g.advance(2 * time.Hour)
	g.door.forget()
	fail()
	g.advance(10 * time.Second)
	fail()
	n = 0
	for _, e := range g.ev.all() {
		if e == "revoke l1" {
			n++
		}
	}
	if n != 1 {
		t.Fatalf("l1 revoked %d times, its calls failing again after two quiet hours", n)
	}
}

// TestEveryAnswerIsAReach: an owner that answers a relay for a peer, an
// authorize, or a probe has its leases start over, as one that answers a
// heartbeat or a terminal does.
func TestEveryAnswerIsAReach(t *testing.T) {
	ctx := context.Background()
	for name, reach := range map[string]func(f *peersFixture, owner string){
		"a relay": func(f *peersFixture, owner string) {
			if _, err := f.door.RelayTerminal(ctx, owner, OwnerTerminal{}); err != nil {
				t.Fatal(err)
			}
		},
		"an authorize": func(f *peersFixture, owner string) {
			f.owners.admitted[0] = OwnerAdmitted{Status: Busy}
			f.door.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "r", Estimate: 1, Boot: []byte("b")})
		},
	} {
		f := newPeers(t)
		owner, _ := f.view.Owner(ring.ShardKey("ws-1", 0))
		f.owners.unreachable[owner.Address], f.peers.unreachable[owner.Address] = true, true
		fail := func() {
			t.Helper()
			f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, owner.Address, "l1", "gwa-l1"), Money: []byte("{}")})
			f.door.write(ctx)
		}
		fail()
		f.advance(9 * time.Second)
		f.owners.unreachable[owner.Address] = false
		reach(f, owner.Address)
		f.owners.unreachable[owner.Address] = true
		f.advance(time.Second)
		fail()
		if slices.Contains(f.ev.all(), "revoke l1") {
			t.Fatalf("%s: revoked a second after its owner answered: %q", name, f.ev.all())
		}
	}

	// A probe: node-b and node-c withdraw the front door, then node-b
	// fails everywhere for l1, then a probe reaches both.
	f := newPeers(t)
	f.withdrawn(t)
	f.peers.unreachable["node-b"] = true
	fail := func() {
		t.Helper()
		f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, "node-b", "l1", "gwa-l1"), Money: []byte("{}")})
		f.door.write(ctx)
	}
	fail()
	f.advance(9 * time.Second)
	f.owners.unreachable["node-b"], f.owners.unreachable["node-c"] = false, false
	f.door.probe(ctx)
	if f.door.Withdrawn() {
		t.Fatal("still withdrawn")
	}
	f.owners.unreachable["node-b"] = true
	f.advance(time.Second)
	fail()
	if slices.Contains(f.ev.all(), "revoke l1") {
		t.Fatalf("a probe: revoked a second after its owner answered: %q", f.ev.all())
	}
}

// TestARevocationIsCheckedJustBeforeItIsMade: a lease due for revocation
// is not revoked if, before Run revokes it, the front door withdraws, and
// the row says withdrawn; nor if its owner answers meanwhile, for another
// lease.
func TestARevocationIsCheckedJustBeforeItIsMade(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.owners.unreachable["node-d"], f.peers.unreachable["node-d"] = true, true
	fail := func() {
		t.Helper()
		f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, "node-d", "l1", "gwa-l1"), Money: []byte("{}")})
	}
	fail()
	f.advance(10 * time.Second)
	fail() // l1 due
	f.withdrawn(t)
	f.door.write(ctx)
	if slices.Contains(f.ev.all(), "revoke l1") || !slices.Equal(f.node.written(), []string{store.Withdrawn}) {
		t.Fatalf("a revocation due before a withdrawal: %q, the row %v", f.ev.all(), f.node.written())
	}

	g := newPeers(t)
	g.owners.unreachable["node-d"], g.peers.unreachable["node-d"] = true, true
	g.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund}
	refund := func(lease string) {
		t.Helper()
		g.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, "node-d", lease, "gwa-"+lease), Money: []byte("{}")})
	}
	refund("l1")
	g.advance(10 * time.Second)
	refund("l1") // l1 due
	g.peers.unreachable["node-d"] = false
	refund("l2") // node-d reached through the peer
	g.door.write(ctx)
	if slices.Contains(g.ev.all(), "revoke l1") {
		t.Fatalf("a revocation due before its owner answered: %q", g.ev.all())
	}
}

// TestReachingAnOwnerStartsEachOfItsLeasesOver: an owner a peer reaches for
// one lease is reached for all: another lease's time to revocation starts
// again at its next failure.
func TestReachingAnOwnerStartsEachOfItsLeasesOver(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.owners.unreachable["node-b"], f.peers.unreachable["node-b"] = true, true
	f.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund}
	refund := func(lease string) {
		t.Helper()
		f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, "node-b", lease, "gwa-"+lease), Money: []byte("{}")})
		f.door.write(ctx)
	}
	refund("l1")
	f.advance(9 * time.Second)
	f.peers.unreachable["node-b"] = false
	refund("l2") // node-b reached through the peer
	f.peers.unreachable["node-b"] = true
	f.advance(time.Second)
	refund("l1")
	f.advance(10*time.Second - time.Microsecond)
	refund("l1")
	if slices.Contains(f.ev.all(), "revoke l1") {
		t.Fatalf("l1 revoked within ten seconds of its owner answering: %q", f.ev.all())
	}
	f.advance(time.Microsecond)
	refund("l1")
	if !slices.Contains(f.ev.all(), "revoke l1") {
		t.Fatalf("l1 not revoked ten seconds after its failure began again: %q", f.ev.all())
	}
}

// TestAProbeKeepsWhatItDidNotTry: an owner a request finds unreachable here
// while a probe runs, or finds so again, keeps the front door withdrawn
// until a later probe reaches it; an owner no longer a member is forgotten,
// though another does not answer.
func TestAProbeKeepsWhatItDidNotTry(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund}
	refund := func(owner string) {
		t.Helper()
		f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, owner, "lease-"+owner, "gwa-"+owner), Money: []byte("{}")})
	}
	f.owners.unreachable["node-b"], f.owners.unreachable["node-c"] = true, true
	refund("node-b")
	refund("node-c")
	if !f.door.Withdrawn() {
		t.Fatal("not withdrawn")
	}
	f.owners.unreachable["node-b"], f.owners.unreachable["node-c"] = false, false
	f.owners.pinging, f.owners.pingGate = make(chan string), make(chan struct{})
	probed := make(chan struct{})
	go func() {
		f.door.probe(ctx)
		close(probed)
	}()
	<-f.owners.pinging // the first owner's ping is under way
	f.owners.unreachable["node-d"] = true
	refund("node-d") // found unreachable here during the probe
	close(f.owners.pingGate)
	go func() {
		for range f.owners.pinging {
		}
	}()
	<-probed
	if !f.door.Withdrawn() {
		t.Fatal("served again with an owner found unreachable during the probe")
	}
	f.owners.unreachable["node-d"] = false
	f.door.probe(ctx)
	if f.door.Withdrawn() {
		t.Fatal("still withdrawn with every owner answering")
	}

	// The same owner found unreachable again during its probe, at the same
	// time by the clock, which has not moved.
	h := newPeers(t)
	h.withdrawn(t)
	h.owners.unreachable["node-b"], h.owners.unreachable["node-c"] = false, false
	h.owners.pinging, h.owners.pingGate = make(chan string), make(chan struct{})
	probing := make(chan struct{})
	go func() {
		h.door.probe(ctx)
		close(probing)
	}()
	first := <-h.owners.pinging
	h.owners.unreachable[first] = true
	h.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, first, "lease-"+first, "gwa-"+first), Money: []byte("{}")})
	h.owners.unreachable[first] = false
	close(h.owners.pingGate)
	go func() {
		for range h.owners.pinging {
		}
	}()
	<-probing
	if !h.door.Withdrawn() {
		t.Fatalf("served again with %s found unreachable during its probe", first)
	}

	g := newPeers(t)
	g.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund}
	g.owners.unreachable["node-b"], g.owners.unreachable["node-c"] = true, true
	for _, o := range []string{"node-b", "node-c"} {
		g.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, o, "lease-"+o, "gwa-"+o), Money: []byte("{}")})
	}
	g.view.Members = slices.DeleteFunc(g.view.Members, func(m store.Member) bool { return m.Address == "node-c" })
	g.door.cfg.Members = fakeMembers{g.view}
	g.door.probe(ctx) // node-b still does not answer
	g.door.mu.Lock()
	_, kept := g.door.unreached["node-c"]
	g.door.mu.Unlock()
	if kept || !g.door.Withdrawn() {
		t.Fatalf("a departed owner kept %v; withdrawn %v", kept, g.door.Withdrawn())
	}
}

// TestAnEndedRequestIsNoEvidence: a request that ended before its owner
// answered tries no peer and counts toward neither withdrawing nor
// revoking, though its owners are two within the window and a lease's
// calls span the time to revoke it.
func TestAnEndedRequestIsNoEvidence(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	f.owners.unreachable["node-b"], f.owners.unreachable["node-c"] = true, true
	ended, cancel := context.WithCancel(ctx)
	cancel()
	for _, o := range []string{"node-b", "node-c", "node-b", "node-c"} {
		f.door.Refund(ended, RefundOf{Envelope: sealedAt(t, o, "lease-"+o, "gwa-"+o), Money: []byte("{}")})
		f.door.Heartbeat(ended, HeartbeatOf{Envelope: sealedAt(t, o, "lease-"+o, "gwa-"+o), GatewaySeq: 1})
		f.advance(4 * time.Second)
	}
	f.door.write(ctx)
	for _, e := range f.ev.all() {
		if strings.HasPrefix(e, "peer ") || strings.HasPrefix(e, "revoke ") {
			t.Fatalf("an ended request taken as evidence: %q", f.ev.all())
		}
	}
	f.door.mu.Lock()
	failing, unreached := len(f.door.failing), len(f.door.unreached)
	f.door.mu.Unlock()
	if f.door.Withdrawn() || len(f.node.written()) != 0 || failing != 0 || unreached != 0 {
		t.Fatalf("withdrawn %v, the row %v, %d leases failing, %d owners unreached", f.door.Withdrawn(),
			f.node.written(), failing, unreached)
	}
}

// TestAFrontDoorWhoseOwnersNoOneReachesServes: owners that fail here and
// at the peer too are their own failure, not this front door's: it stays
// serving.
func TestAFrontDoorWhoseOwnersNoOneReachesServes(t *testing.T) {
	ctx := context.Background()
	f := newPeers(t)
	for _, o := range []string{"node-b", "node-c"} {
		f.owners.unreachable[o], f.peers.unreachable[o] = true, true
		f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, o, "lease-"+o, "gwa-"+o), Money: []byte("{}")})
	}
	f.door.write(ctx)
	if f.door.Withdrawn() || len(f.node.written()) != 0 {
		t.Fatalf("withdrawn %v, %v", f.door.Withdrawn(), f.node.written())
	}
}

// TestSettleByOwnerAsksNoPeer: with peers configured, SettleByOwner asks only
// the owner directly. When the owner cannot be reached directly it answers
// Failed with cause unreachable, asks no peer, appends nothing to the drain
// log, and records no lease revocation evidence.
func TestSettleByOwnerAsksNoPeer(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newPeers(t)
		f.owners.unreachable["node-b"] = true
		f.peers.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
		sealed := sealedAt(t, "node-b", "lease-1", "gwa-1")

		got, cause := f.door.SettleByOwner(ctx, settle(sealed))
		if got.Status != Failed || cause != "unreachable" {
			t.Fatalf("SettleByOwner with unreachable owner: %+v cause=%q, want Failed/unreachable", got, cause)
		}
		checkEvents(t, f.ev, "publish gwa-1 "+settlelog.FullRecord, "owner node-b settle")
		if len(f.store.appended) != 0 {
			t.Fatalf("drain log appended: %+v", f.store.appended)
		}

		// Repeated direct failures from SettleByOwner must not revoke the lease
		// because no peer checked whether the owner is reachable elsewhere.
		f.advance(15 * time.Second)
		got, cause = f.door.SettleByOwner(ctx, settle(sealed))
		if got.Status != Failed || cause != "unreachable" {
			t.Fatalf("second SettleByOwner: %+v cause=%q", got, cause)
		}
		f.door.write(ctx)
		f.door.mu.Lock()
		failing := len(f.door.failing)
		f.door.mu.Unlock()
		if failing != 0 {
			t.Fatalf("SettleByOwner recorded %d failing leases", failing)
		}

		// Positive control: regular Settle on the same fixture relays through a
		// peer and returns Won.
		if got := f.door.Settle(ctx, settle(sealed)); !reflect.DeepEqual(got, TerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}) {
			t.Fatalf("Settle through peer on same fixture: %+v", got)
		}
		var peerCalls int
		for _, e := range f.ev.all() {
			if strings.HasPrefix(e, "peer ") {
				peerCalls++
			}
		}
		if peerCalls != 1 {
			t.Fatalf("expected exactly one peer call from Settle alone, got %d in %q", peerCalls, f.ev.all())
		}
	})
}
