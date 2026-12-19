package frontdoor

import (
	"context"
	"net/http"
	"reflect"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

const (
	askedOwner = "owner node-b decided lease-1 gwa-1"
	readStore  = "disposition gwa-1"
)

// TestADispositionAsksTheOwnerFirstWhenToldTo: the owner's word on what it
// decided is the answer, and the store is not read; without the request's own
// word no owner is asked.
func TestADispositionAsksTheOwnerFirstWhenToldTo(t *testing.T) {
	seq := int64(3)
	snap := &record.ReapSnapshot{Charge: 31, Counts: sampleCounts(), Endpoint: "ep-1"}
	for _, c := range []struct {
		name    string
		decided OwnerTerminalAnswer
		want    DispositionAnswer
		plain   DispositionAnswer
	}{
		{"a settle", OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55, Digest: testDigestStd},
			DispositionAnswer{Status: Settled, Outcome: "settled", Cost: 55, CostKnown: true, Digest: testDigestStd},
			DispositionAnswer{Status: Settled, Outcome: "settled", Cost: 55, CostKnown: true}},
		{"a settle that charged nothing", OwnerTerminalAnswer{Status: Won, Kind: record.Settle},
			DispositionAnswer{Status: Settled, Outcome: "settled", CostKnown: true},
			DispositionAnswer{Status: Settled, Outcome: "settled", CostKnown: true}},
		{"a refund", OwnerTerminalAnswer{Status: Won, Kind: record.Refund},
			DispositionAnswer{Status: Settled, Outcome: "refunded", CostKnown: true},
			DispositionAnswer{Status: Settled, Outcome: "refunded", CostKnown: true}},
		{"a release", OwnerTerminalAnswer{Status: Won, Kind: record.Release},
			DispositionAnswer{Status: Settled, Outcome: "released", CostKnown: true},
			DispositionAnswer{Status: Settled, Outcome: "released", CostKnown: true}},
		{"a reap", OwnerTerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: &seq, Snapshot: snap,
			Digest: testDigestStd},
			DispositionAnswer{Status: Settled, Outcome: "reaped_snapshot", Cost: 31, CostKnown: true, SnapshotSeq: &seq,
				Snapshot: snap, Digest: testDigestStd},
			DispositionAnswer{Status: Settled, Outcome: "reaped_snapshot", Cost: 31, CostKnown: true}},
	} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				_, sealed := envelope(t)
				for _, on := range []bool{true, false} {
					f := newDoor(t, 1)
					f.door.cfg.AnswerDigest, f.door.cfg.AnswerReapSnapshot = on, on
					f.owners.decided = c.decided
					want := c.plain
					if on {
						want = c.want
					}
					if got := f.door.Disposition(context.Background(), DispositionOf{Envelope: sealed, Decided: true}); !reflect.DeepEqual(got, want) {
						t.Fatalf("answers on %v: %+v, want %+v", on, got, want)
					}
					checkEvents(t, f.ev, askedOwner)
				}
			})
		})
	}
	bubble.Test(t, func(t *testing.T) {
		_, sealed := envelope(t)
		f := newDoor(t, 1)
		f.owners.decided = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
		f.store.disposition = store.Disposition{Outcome: "pending", From: "nowhere"}
		for _, c := range []struct{ asked, told string }{
			{`{"Envelope":"` + sealed + `"}`, `{"Status":"pending"}`},
			{`{"Envelope":"` + sealed + `","Decided":true}`, `{"Status":"settled","Outcome":"settled","Cost":55,"CostKnown":true}`},
		} {
			if got := posted(t, Handler(f.door, nil), "/v1/disposition", c.asked); got != c.told {
				t.Fatalf("%s is answered %s, want %s", c.asked, got, c.told)
			}
		}
		checkEvents(t, f.ev, readStore, askedOwner)
	})
}

// TestAnOwnerWithNothingToTellLeavesTheStoresAnswer: an owner that is not
// reached, has nothing to tell, or whose word is none of an owner's is followed
// by the store's read. An owner not reached here is no evidence against it or
// its lease, which terminals and heartbeats alone give.
func TestAnOwnerWithNothingToTellLeavesTheStoresAnswer(t *testing.T) {
	_, sealed := envelope(t)
	stored := DispositionAnswer{Status: Settled, Outcome: "settled", Cost: 12, CostKnown: true}
	for _, c := range []struct {
		name  string
		setUp func(*doorFixture)
	}{
		{"nothing to tell", func(f *doorFixture) { f.owners.decided = OwnerTerminalAnswer{Status: Pending} }},
		{"not reached", func(f *doorFixture) { f.owners.unreachable["node-b"] = true }},
		{"a winner of no kind", func(f *doorFixture) { f.owners.decided = OwnerTerminalAnswer{Status: Won, Charge: 9} }},
		{"a charge below 0", func(f *doorFixture) {
			f.owners.decided = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: -9}
		}},
		{"a refund with a charge", func(f *doorFixture) {
			f.owners.decided = OwnerTerminalAnswer{Status: Won, Kind: record.Refund, Charge: 9}
		}},
		{"a settle with a reap's snapshot", func(f *doorFixture) {
			seq := int64(3)
			f.owners.decided = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 9, SnapshotSeq: &seq}
		}},
		{"a terminal's answer that names no winner", func(f *doorFixture) {
			f.owners.decided = OwnerTerminalAnswer{Status: PastCutoff, Kind: record.Settle, Charge: 9}
		}},
	} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				f := newDoor(t, 1)
				f.door.cfg.RevokeAfter = time.Nanosecond
				c.setUp(f)
				f.store.disposition = store.Disposition{Outcome: "settled", Cost: spanner.NullInt64{Int64: 12, Valid: true}, From: "winner"}
				if got := f.door.Disposition(context.Background(), DispositionOf{Envelope: sealed, Decided: true}); !reflect.DeepEqual(got, stored) {
					t.Fatalf("%+v, want the store's %+v", got, stored)
				}
				checkEvents(t, f.ev, askedOwner, readStore)
				if len(f.door.failing) != 0 || len(f.door.here) != 0 || len(f.door.reachedAt) != 0 {
					t.Fatalf("a question told of the owner: failing %v, here %v, reached %v", f.door.failing, f.door.here, f.door.reachedAt)
				}
			})
		})
	}
}

// TestTheStoresReadKeepsItsTimeWhenTheOwnerIsSlow: an owner that does not
// answer has the owner's wait, and never the time kept for the store's read.
func TestTheStoresReadKeepsItsTimeWhenTheOwnerIsSlow(t *testing.T) {
	for _, c := range []struct {
		name                 string
		wait, within, append time.Duration
		took                 time.Duration
	}{
		{"its own wait", 200 * time.Millisecond, time.Second, 150 * time.Millisecond, 200 * time.Millisecond},
		{"the answer's time less the read's", time.Second, 500 * time.Millisecond, 150 * time.Millisecond, 350 * time.Millisecond},
	} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				_, sealed := envelope(t)
				f := newDoor(t, 1)
				f.door.cfg.OwnerWait, f.door.cfg.AnswerWithin, f.door.cfg.AppendWithin = c.wait, c.within, c.append
				f.owners.holding = map[string]bool{"node-b": true}
				f.store.disposition = store.Disposition{Outcome: "refunded", Cost: spanner.NullInt64{Valid: true}, From: "winner"}
				began := time.Now()
				got := f.door.Disposition(context.Background(), DispositionOf{Envelope: sealed, Decided: true})
				if got.Status != Settled || got.Outcome != "refunded" || time.Since(began) != c.took {
					t.Fatalf("%+v after %v, want the store's after %v", got, time.Since(began), c.took)
				}
			})
		})
	}
}

// TestAnOwnerTellsWhatItDecided: on every way to an owner, in this process and
// over the network, an open hold and a lease it does not hold are Pending, and
// a decided one is the terminal's answer. The winner's digest leaves the node
// only while its front door answers digests.
func TestAnOwnerTellsWhatItDecided(t *testing.T) {
	bubble.Test(t, testAnOwnerTellsWhatItDecided)
}

func testAnOwnerTellsWhatItDecided(t *testing.T) {
	ctx := context.Background()
	lf := newLocal(t)
	_, env := lf.admit(t, OwnerAuthorize{Workspace: "ws-1", Shard: 0, Estimate: 100, Boot: []byte("boot")})
	direct := Direct{"owner-a": lf.local}
	asked := OwnerDecided{Lease: env.Lease, Auth: env.Auth}
	if got, err := direct.Decided(ctx, "owner-a", asked); err != nil || !reflect.DeepEqual(got, OwnerTerminalAnswer{Status: Pending}) {
		t.Fatalf("an open hold: %+v %v", got, err)
	}
	won := lf.local.Terminal(ctx, OwnerTerminal{Lease: env.Lease, Auth: env.Auth, Kind: record.Settle, Charge: 55, Digest: testDigestSettle})
	if won.Status != Won || won.Digest == nil {
		t.Fatalf("the settle: %+v", won)
	}
	if got, err := direct.Decided(ctx, "owner-a", asked); err != nil || !reflect.DeepEqual(got, won) {
		t.Fatalf("a settled one: %+v %v, want %+v", got, err, won)
	}
	if got, err := direct.Decided(ctx, "owner-a", OwnerDecided{Lease: "lease-elsewhere", Auth: env.Auth}); err != nil || got.Status != Pending {
		t.Fatalf("a lease it does not hold: %+v %v", got, err)
	}
	if _, err := direct.Decided(ctx, "owner-b", asked); err == nil {
		t.Fatal("an owner of no address answered")
	}
	door := newDoor(t, 1).door
	door.cfg.AnswerDigest = true
	overNetwork := HTTPOwners{Scheme: "http", Client: &http.Client{Transport: &meshTransport{handlers: map[string]http.Handler{
		"owner-a": Handler(door, lf.local), "older": http.NotFoundHandler()}}}}
	if got, err := overNetwork.Decided(ctx, "owner-a", asked); err != nil || !reflect.DeepEqual(got, won) {
		t.Fatalf("over the network: %+v %v, want %+v", got, err, won)
	}
	if _, err := overNetwork.Decided(ctx, "older", asked); err == nil {
		t.Fatal("a node without the request answered it")
	}
	door.cfg.AnswerDigest = false
	body := `{"Lease":"` + env.Lease + `","Auth":"` + env.Auth + `"}`
	const plain = `{"Status":"won","Kind":"settle","Charge":55}`
	for _, fd := range []*FrontDoor{nil, door} {
		if got := posted(t, Handler(fd, lf.local), "/owner/decided", body); got != plain {
			t.Fatalf("no digests answered: %s, want %s", got, plain)
		}
	}
	door.cfg.AnswerDigest = true
	want := `{"Status":"won","Kind":"settle","Charge":55,"Digest":"` + testDigestSettleB64 + `"}`
	if got := posted(t, Handler(door, lf.local), "/owner/decided", body); got != want {
		t.Fatalf("digests answered: %s, want %s", got, want)
	}
}
