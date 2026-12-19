package frontdoor

import (
	"bytes"
	"context"
	"crypto/sha256"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

var (
	// Literal 32-byte digest whose standard base64 contains + and /.
	testDigestStd = []byte{
		0xfb, 0xff, 0xfe, 0x00, 0x01, 0x02, 0x03, 0x04,
		0x05, 0x06, 0x07, 0x08, 0x09, 0x0a, 0x0b, 0x0c,
		0x0d, 0x0e, 0x0f, 0x10, 0x11, 0x12, 0x13, 0x14,
		0x15, 0x16, 0x17, 0x18, 0x19, 0x1a, 0x1b, 0x1c,
	}
	// Literal SHA-256 of `{"full":"record"}` (settle() helper body).
	testDigestSettle = []byte{
		0x5b, 0x4d, 0x46, 0xf3, 0x3a, 0x48, 0xd8, 0xab,
		0x4f, 0x94, 0xb9, 0x90, 0xfd, 0x29, 0xb7, 0xd4,
		0x5c, 0x52, 0xea, 0xed, 0xd4, 0xcc, 0x2d, 0x78,
		0x51, 0xb8, 0x2c, 0x16, 0x72, 0x6f, 0x1c, 0x17,
	}
)

const (
	testDigestStdB64    = "+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="
	testDigestSettleB64 = "W01G8zpI2KtPlLmQ/Sm31FxS6u3UzC14UbgsFnJvHBc="
)

type captureRecords struct {
	mu     sync.Mutex
	bodies map[string][]byte
}

func (c *captureRecords) Publish(auth, kind string, data []byte) owner.Waiter {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.bodies == nil {
		c.bodies = map[string][]byte{}
	}
	c.bodies[auth+"/"+kind] = slices.Clone(data)
	return acked{}
}

func TestAnswerDigestOverHTTPAndPeer(t *testing.T) {
	endsWithinAMinute(t)
	ctx := context.Background()

	run := func(t *testing.T, ownerNode, peerNode, directDoor, relayDoor, peerOff, doorViaOff *node, client *http.Client, oldAddr string) {
		t.Helper()
		ownerNode.door.cfg.AnswerDigest = true
		leaseID := store.NewLeaseID()
		lease, err := ownerNode.owner.Take(leaseID, "ws-1", 1000, start.Add(time.Hour))
		if err != nil {
			t.Fatal(err)
		}
		admit := func(t *testing.T) string {
			t.Helper()
			a, err := lease.Admit(owner.Admission{Estimate: 40, Boot: []byte("boot")})
			if err != nil {
				t.Fatal(err)
			}
			return sealedAt(t, ownerNode.addr, leaseID, a.Auth)
		}
		peerNode.door.cfg.OwnerWait = time.Hour
		peerNode.door.cfg.AnswerDigest = true
		directDoor.door.cfg.OwnerWait, directDoor.door.cfg.PublishWait = time.Hour, time.Hour
		directDoor.door.cfg.AnswerDigest = true
		relayDoor.door.cfg.OwnerWait, relayDoor.door.cfg.PeerWait, relayDoor.door.cfg.PublishWait = time.Hour, time.Hour, time.Hour
		relayDoor.door.cfg.Members = fakeMembers{owners(relayDoor.addr, ownerNode.addr, peerNode.addr)}
		relayDoor.door.cfg.AnswerDigest = true

		gwDirect := Gateway{Client: client, Base: directDoor.url}
		gwRelay := Gateway{Client: client, Base: relayDoor.url}
		for _, tc := range []struct {
			name string
			gw   Gateway
		}{
			{"direct", gwDirect},
			{"peer", gwRelay},
		} {
			t.Run(tc.name, func(t *testing.T) {
				sealed := admit(t)
				want := TerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55, Digest: testDigestSettle}
				got, err := tc.gw.Settle(ctx, settle(sealed))
				if err != nil || !reflect.DeepEqual(got, want) {
					t.Fatalf("winning settle: %+v %v, want %+v", got, err, want)
				}
				other := SettleOf{Envelope: sealed, Charge: 99, Full: []byte(`{"full":"other"}`), Money: []byte(`{"cost":99}`)}
				if got, err := tc.gw.Settle(ctx, other); err != nil || !reflect.DeepEqual(got, want) {
					t.Fatalf("second settle: %+v %v, want %+v", got, err, want)
				}
				if got, err := tc.gw.Refund(ctx, RefundOf{Envelope: sealed, Money: []byte(`{"cost":0}`)}); err != nil || !reflect.DeepEqual(got, want) {
					t.Fatalf("refund after settle: %+v %v, want %+v", got, err, want)
				}
				refSealed := admit(t)
				wantRef := TerminalAnswer{Status: Won, Kind: record.Refund}
				if got, err := tc.gw.Refund(ctx, RefundOf{Envelope: refSealed, Money: []byte(`{"cost":0}`)}); err != nil || !reflect.DeepEqual(got, wantRef) {
					t.Fatalf("winning refund: %+v %v, want %+v", got, err, wantRef)
				}
			})
		}

		// Peer with AnswerDigest off drops Digest on relay, even when owner and door have it on.
		peerOff.door.cfg.OwnerWait = time.Hour
		doorViaOff.door.cfg.OwnerWait, doorViaOff.door.cfg.PeerWait, doorViaOff.door.cfg.PublishWait = time.Hour, time.Hour, time.Hour
		doorViaOff.door.cfg.Members = fakeMembers{owners(doorViaOff.addr, ownerNode.addr, peerOff.addr)}
		doorViaOff.door.cfg.AnswerDigest = true
		if got := doorViaOff.door.Settle(ctx, settle(admit(t))); got.Status != Won || got.Digest != nil {
			t.Fatalf("relay through peer with switch off: %+v", got)
		}

		// Owner of the release before (omits Digest) is accepted when AnswerDigest is on.
		gotOld, err := gwDirect.Settle(ctx, settle(sealedAt(t, oldAddr, "lease-old", "gwa-old")))
		if err != nil || !reflect.DeepEqual(gotOld, TerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}) {
			t.Fatalf("release-before owner: %+v %v", gotOld, err)
		}
	}

	oldMux := http.NewServeMux()
	oldMux.HandleFunc("POST /owner/terminal", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"Status":"won","Kind":"settle","Charge":55}`)
	})

	t.Run("mesh", func(t *testing.T) {
		mesh := &meshTransport{handlers: map[string]http.Handler{"old-owner": oldMux}, refuse: map[string]bool{}}
		client := &http.Client{Transport: mesh}
		// Real time passes here too (run starts subtests, which a bubble cannot):
		// no wait of a node's ends before the test does.
		newMeshNode := func(t *testing.T, addr string, withOwner bool, client *http.Client, peers Peers) *node {
			n := initNode(t, addr, "http://"+addr, withOwner, client, peers, time.Hour)
			mesh.handlers[addr] = Handler(n.door, n.local)
			return n
		}
		ownerNode := newMeshNode(t, "owner-a:8080", true, client, nil)
		cutOff := &http.Client{Transport: &meshTransport{handlers: mesh.handlers, refuse: map[string]bool{ownerNode.addr: true}}}
		peers := HTTPPeers{Client: client, Scheme: "http"}
		run(t,
			ownerNode,
			newMeshNode(t, "peer-a:8080", false, client, nil),
			newMeshNode(t, "door-a:8080", false, client, nil),
			newMeshNode(t, "relay-a:8080", false, cutOff, peers),
			newMeshNode(t, "peer-off:8080", false, client, nil),
			newMeshNode(t, "relay-off:8080", false, cutOff, peers),
			client, "old-owner",
		)
	})

	t.Run("tcp", func(t *testing.T) {
		httpClient := &http.Client{Timeout: time.Minute}
		ownerNode := newNode(t, true, httpClient, nil)
		cutOff := &http.Client{Timeout: time.Minute, Transport: refusing{ownerNode.addr}}
		peers := HTTPPeers{Client: httpClient, Scheme: "http"}
		oldSrv := httptest.NewServer(oldMux)
		t.Cleanup(oldSrv.Close)
		run(t,
			ownerNode,
			newNode(t, false, httpClient, nil),
			newNode(t, false, httpClient, nil),
			newNode(t, false, cutOff, peers),
			newNode(t, false, httpClient, nil),
			newNode(t, false, cutOff, peers),
			httpClient, oldSrv.Listener.Addr().String(),
		)
	})

	// Reap digest flows from owner through FrontDoor when AnswerDigest is on.
	for _, full := range []bool{false, true} {
		bubble.Test(t, func(t *testing.T) {
			rec := &captureRecords{}
			lf := newLocalWith(t, func(c *owner.Config) {
				c.RecordFullHeartbeat = full
				c.Grace = 10 * time.Second
				c.Records = rec
				c.Spanner = reapSpanner{c.Spanner}
			})
			_, env := lf.admit(t, OwnerAuthorize{Workspace: "ws-1", Shard: 0, Estimate: 100, Stream: true, Boot: []byte("boot")})
			hb := OwnerHeartbeat{Lease: env.Lease, Auth: env.Auth, GatewaySeq: 1,
				Hash: digestOf([]byte("h1")), Usage: 7, Running: 31, Basis: []byte("terms")}
			if full {
				c := sampleCounts()
				hb.Counts, hb.Endpoint = &c, "ep-1"
			}
			if got := lf.local.Heartbeat(ctx, hb); got.Status != Accepted {
				t.Fatalf("full=%t heartbeat: %+v", full, got)
			}
			lf.clock.advance(45 * time.Second)
			if err := lf.owner.Reap(ctx); err != nil {
				t.Fatalf("full=%t reap: %v", full, err)
			}
			rec.mu.Lock()
			body := rec.bodies[env.Auth+"/record"]
			rec.mu.Unlock()
			sum := sha256.Sum256(body)
			f := newDoor(t, 1)
			f.door.cfg.AnswerDigest = true
			f.door.cfg.Owners = Direct{"node-a": lf.local}
			f.door.cfg.Members = fakeMembers{owners("node-a")}
			refund := RefundOf{Envelope: sealedAt(t, "node-a", env.Lease, env.Auth), Money: []byte("{}")}
			want := TerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31, Digest: sum[:]}
			if got := f.door.Refund(ctx, refund); !reflect.DeepEqual(got, want) {
				t.Fatalf("full=%t refund after reap: %+v, want digest %x", full, got, sum)
			}
			// With the heartbeat it charged at, when that is answered too.
			f.door.cfg.AnswerReapSnapshot = true
			if full {
				seq := int64(1)
				want.SnapshotSeq = &seq
				want.Snapshot = &record.ReapSnapshot{Counts: sampleCounts(), Endpoint: "ep-1", Charge: 31}
			}
			if got := f.door.Refund(ctx, refund); !reflect.DeepEqual(got, want) {
				t.Fatalf("full=%t refund after reap with its snapshot: %+v, want %+v", full, got, want)
			}
		})
	}
}

func TestAnswerDigestOffMatchesTodayBytes(t *testing.T) {
	ctx := context.Background()
	// 1. /owner/terminal: off with Handler(doorOff, local) and Handler(nil, local); on control.
	bubble.Test(t, func(t *testing.T) {
		lf := newLocal(t)
		_, env := lf.admit(t, OwnerAuthorize{Workspace: "ws-1", Shard: 0, Estimate: 100, Boot: []byte("boot")})
		if got := lf.local.Terminal(ctx, OwnerTerminal{Lease: env.Lease, Auth: env.Auth, Kind: record.Settle, Charge: 55, Digest: testDigestSettle}); got.Status != Won {
			t.Fatalf("seed settle: %+v", got)
		}
		doorOff := newDoor(t, 1).door
		doorOn := newDoor(t, 1).door
		doorOn.cfg.AnswerDigest = true
		reqBody := `{"Lease":"` + env.Lease + `","Auth":"` + env.Auth + `","Kind":"settle","Charge":55,"Digest":"` + testDigestSettleB64 + `"}`
		const wantOff = `{"Status":"won","Kind":"settle","Charge":55}`
		if got := posted(t, Handler(doorOff, lf.local), "/owner/terminal", reqBody); got != wantOff {
			t.Errorf("/owner/terminal off: got %s, want %s", got, wantOff)
		}
		if got := posted(t, Handler(nil, lf.local), "/owner/terminal", reqBody); got != wantOff {
			t.Errorf("/owner/terminal nil fd: got %s, want %s", got, wantOff)
		}
		const wantOn = `{"Status":"won","Kind":"settle","Charge":55,"Digest":"` + testDigestSettleB64 + `"}`
		if got := posted(t, Handler(doorOn, lf.local), "/owner/terminal", reqBody); got != wantOn {
			t.Errorf("/owner/terminal on: got %s, want %s", got, wantOn)
		}
	})

	// 2. /peer/terminal, /v1/settle, /v1/refund, /v1/disposition.
	ev := &events{}
	stub := &fakeOwners{ev: ev, admitted: map[int64]OwnerAdmitted{}}
	st := &fakeStore{ev: ev}
	makeDoor := func(on bool) http.Handler {
		d, err := New(Config{
			Enabled: everyWorkspace, Owners: stub, Store: st, Records: &fakeRecords{ev: ev},
			Members: fakeMembers{owners("owner-a", "door-a")}, Key: key,
			Shards: func(string) int64 { return 1 }, OwnerWait: time.Minute, PublishWait: time.Minute,
			Self: "door-a", AnswerDigest: on,
		})
		if err != nil {
			t.Fatal(err)
		}
		return Handler(d, nil)
	}
	hOff := makeDoor(false)
	hOn := makeDoor(true)
	sealed := sealedAt(t, "owner-a", "lease-1", "gwa-1")
	relayReq := `{"Owner":"owner-a","Request":{"Lease":"lease-1","Auth":"gwa-1","Kind":"settle","Charge":55,"Digest":"` + testDigestSettleB64 + `"}}`
	settleReq := `{"Envelope":"` + sealed + `","Charge":55,"Full":"eyJmdWxsIjoicmVjb3JkIn0=","Money":"eyJjb3N0Ijo1NX0="}`
	refundReq := `{"Envelope":"` + sealed + `","Money":"eyJjb3N0IjowfQ=="}`
	dispReq := `{"Envelope":"` + sealed + `"}`

	stub.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55, Digest: testDigestStd}
	if got := posted(t, hOff, "/peer/terminal", relayReq); got != `{"Status":"won","Kind":"settle","Charge":55}` {
		t.Errorf("/peer/terminal settle off: %s", got)
	}
	if got := posted(t, hOn, "/peer/terminal", relayReq); got != `{"Status":"won","Kind":"settle","Charge":55,"Digest":"`+testDigestStdB64+`"}` {
		t.Errorf("/peer/terminal settle on: %s", got)
	}
	if got := posted(t, hOff, "/v1/settle", settleReq); got != `{"Status":"won","Kind":"settle","Charge":55,"Outcome":"","Cost":0,"CostKnown":false}` {
		t.Errorf("/v1/settle won settle off: %s", got)
	}
	if got := posted(t, hOn, "/v1/settle", settleReq); got != `{"Status":"won","Kind":"settle","Charge":55,"Outcome":"","Cost":0,"CostKnown":false,"Digest":"`+testDigestStdB64+`"}` {
		t.Errorf("/v1/settle won settle on: %s", got)
	}
	if got := posted(t, hOff, "/v1/refund", refundReq); got != `{"Status":"won","Kind":"settle","Charge":55,"Outcome":"","Cost":0,"CostKnown":false}` {
		t.Errorf("/v1/refund won settle off: %s", got)
	}
	if got := posted(t, hOn, "/v1/refund", refundReq); got != `{"Status":"won","Kind":"settle","Charge":55,"Outcome":"","Cost":0,"CostKnown":false,"Digest":"`+testDigestStdB64+`"}` {
		t.Errorf("/v1/refund won settle on: %s", got)
	}

	stub.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31, Digest: testDigestStd}
	if got := posted(t, hOff, "/peer/terminal", relayReq); got != `{"Status":"won","Kind":"reap","Charge":31}` {
		t.Errorf("/peer/terminal reap off: %s", got)
	}
	if got := posted(t, hOff, "/v1/settle", settleReq); got != `{"Status":"won","Kind":"reap","Charge":31,"Outcome":"","Cost":0,"CostKnown":false}` {
		t.Errorf("/v1/settle won reap off: %s", got)
	}
	stub.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund}
	if got := posted(t, hOff, "/v1/refund", refundReq); got != `{"Status":"won","Kind":"refund","Charge":0,"Outcome":"","Cost":0,"CostKnown":false}` {
		t.Errorf("/v1/refund won refund off: %s", got)
	}

	stub.terminal = OwnerTerminalAnswer{Status: PastCutoff}
	st.refuse = true
	for _, tc := range []struct {
		name       string
		disp       store.Disposition
		wantDisp   string
		wantSettle string
		wantDispOn string
		// wantSettleOn names the stored winner's record, not the asker's.
		wantSettleOn string
	}{
		{
			name:         "settled",
			disp:         store.Disposition{Outcome: "settled", Cost: spanner.NullInt64{Int64: 55, Valid: true}, From: "winner", Digest: testDigestStd},
			wantDisp:     `{"Status":"settled","Outcome":"settled","Cost":55,"CostKnown":true}`,
			wantSettle:   `{"Status":"settled","Kind":"","Charge":0,"Outcome":"settled","Cost":55,"CostKnown":true}`,
			wantDispOn:   `{"Status":"settled","Outcome":"settled","Cost":55,"CostKnown":true,"Digest":"` + testDigestStdB64 + `"}`,
			wantSettleOn: `{"Status":"settled","Kind":"","Charge":0,"Outcome":"settled","Cost":55,"CostKnown":true,"Digest":"` + testDigestStdB64 + `"}`,
		},
		{
			name:         "reaped_snapshot",
			disp:         store.Disposition{Outcome: "reaped_snapshot", Cost: spanner.NullInt64{Int64: 31, Valid: true}, From: "winner", Digest: testDigestStd},
			wantDisp:     `{"Status":"settled","Outcome":"reaped_snapshot","Cost":31,"CostKnown":true}`,
			wantSettle:   `{"Status":"settled","Kind":"","Charge":0,"Outcome":"reaped_snapshot","Cost":31,"CostKnown":true}`,
			wantDispOn:   `{"Status":"settled","Outcome":"reaped_snapshot","Cost":31,"CostKnown":true,"Digest":"` + testDigestStdB64 + `"}`,
			wantSettleOn: `{"Status":"settled","Kind":"","Charge":0,"Outcome":"reaped_snapshot","Cost":31,"CostKnown":true,"Digest":"` + testDigestStdB64 + `"}`,
		},
		{
			name:     "refunded",
			disp:     store.Disposition{Outcome: "refunded", Cost: spanner.NullInt64{Valid: true}, From: "winner"},
			wantDisp: `{"Status":"settled","Outcome":"refunded","CostKnown":true}`,
		},
		{
			name:     "released",
			disp:     store.Disposition{Outcome: "released", Cost: spanner.NullInt64{Valid: true}, From: "closed"},
			wantDisp: `{"Status":"settled","Outcome":"released","CostKnown":true}`,
		},
		{
			name:     "pending",
			disp:     store.Disposition{Outcome: "pending", From: "nowhere"},
			wantDisp: `{"Status":"pending"}`,
		},
	} {
		st.disposition = tc.disp
		if got := posted(t, hOff, "/v1/disposition", dispReq); got != tc.wantDisp {
			t.Errorf("/v1/disposition %s off: got %s, want %s", tc.name, got, tc.wantDisp)
		}
		if tc.wantSettle != "" {
			if got := posted(t, hOff, "/v1/settle", settleReq); got != tc.wantSettle {
				t.Errorf("/v1/settle refused %s off: got %s, want %s", tc.name, got, tc.wantSettle)
			}
		}
		if tc.wantDispOn != "" {
			if got := posted(t, hOn, "/v1/disposition", dispReq); got != tc.wantDispOn {
				t.Errorf("/v1/disposition %s on: got %s, want %s", tc.name, got, tc.wantDispOn)
			}
			if got := posted(t, hOn, "/v1/settle", settleReq); got != tc.wantSettleOn {
				t.Errorf("/v1/settle refused %s on: got %s, want %s", tc.name, got, tc.wantSettleOn)
			}
		}
	}
}

func TestOwnerAndFrontDoorDigestRefusals(t *testing.T) {
	bubble.Test(t, testOwnerAndFrontDoorDigestRefusals)
}

func testOwnerAndFrontDoorDigestRefusals(t *testing.T) {
	ctx := context.Background()
	validOwner := []byte(`{"Status":"won","Kind":"settle","Charge":55,"Digest":"` + testDigestStdB64 + `"}`)
	var okOwner OwnerTerminalAnswer
	if err := readOne(bytes.NewReader(validOwner), &okOwner); err != nil || !bytes.Equal(okOwner.Digest, testDigestStd) {
		t.Fatalf("valid OwnerTerminalAnswer: %+v %v", okOwner, err)
	}
	if err := okOwner.Validate(); err != nil {
		t.Fatalf("valid OwnerTerminalAnswer.Validate: %v", err)
	}

	// Wire refusals on OwnerTerminalAnswer (matching the shared TerminalAnswer/DispositionAnswer cases).
	badToks := []string{
		`null`, `123`, `true`, `[]`, `{}`, `""`,
		`"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBka"`,
		`"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGw=="`,
		`"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwd"`,
		`"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw"`,
		`"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw=="`,
		`"-__-AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="`,
		`"-//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="`,
		`"+_/+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="`,
		`"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxx="`,
		`"+//+AAECAwQFBgcICQoL\nDA0ODxAREhMUFRYXGBkaGxw="`,
		`"+//+AAECAwQFBgcICQoL\r\nDA0ODxAREhMUFRYXGBkaGxw="`,
		`" +//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="`,
		`"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw= "`,
		`"!//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="`,
		`"\u00e9//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="`,
	}
	for _, tok := range badToks {
		raw := `{"Status":"won","Kind":"settle","Charge":55,"Digest":` + tok + `}`
		var a OwnerTerminalAnswer
		if err := readOne(strings.NewReader(raw), &a); err == nil {
			t.Errorf("OwnerTerminalAnswer accepted %s", raw)
		}
	}
	badOwnerRaw := []string{
		`{"Status":"won","Kind":"settle","Charge":55,"digest":"` + testDigestStdB64 + `"}`,
		`{"Status":"won","Kind":"settle","Charge":55,"Dige\u017ft":"` + testDigestStdB64 + `"}`,
		`{"Status":"won","Kind":"settle","Charge":55,"Digest":"` + testDigestStdB64 + `","Digest":"` + testDigestStdB64 + `"}`,
		`{"Status":"won","Kind":"settle","Charge":55,"Digest":"` + testDigestStdB64 + `","\u0044igest":"` + testDigestStdB64 + `"}`,
		`{"Status":"won","Kind":"refund","Charge":0,"Digest":"` + testDigestStdB64 + `"}`,
		`{"Status":"won","Kind":"release","Charge":0,"Digest":"` + testDigestStdB64 + `"}`,
		// An end that charges nothing and tells an amount.
		`{"Status":"won","Kind":"refund","Charge":1}`,
		`{"Status":"won","Kind":"release","Charge":1}`,
		// A winner's kind or charge, with none named.
		`{"Status":"past_cutoff","Kind":"settle","Charge":0}`,
		`{"Status":"recorded","Kind":"","Charge":1}`,
		`{"Status":"won","Kind":"","Charge":0,"Digest":"` + testDigestStdB64 + `"}`,
		`{"Status":"won","Kind":"other","Charge":0,"Digest":"` + testDigestStdB64 + `"}`,
		`{"Status":"recorded","Digest":"` + testDigestStdB64 + `"}`,
		`{"Status":"recorded","Kind":"settle","Digest":"` + testDigestStdB64 + `"}`,
		`{"Status":"past_cutoff","Digest":"` + testDigestStdB64 + `"}`,
		`{"Status":"failed","Digest":"` + testDigestStdB64 + `"}`,
		`{"Status":"invalid","Digest":"` + testDigestStdB64 + `"}`,
		`{"Status":"pending","Digest":"` + testDigestStdB64 + `"}`,
	}
	for _, raw := range badOwnerRaw {
		var a OwnerTerminalAnswer
		if err := readOne(strings.NewReader(raw), &a); err == nil {
			t.Errorf("OwnerTerminalAnswer accepted %s", raw)
		}
	}

	// HTTPOwners.Terminal returns an error on a malformed digest.
	badMux := http.NewServeMux()
	badMux.HandleFunc("POST /owner/terminal", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"Status":"won","Kind":"settle","Charge":55,"Digest":"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGw=="}`)
	})
	mesh := &meshTransport{handlers: map[string]http.Handler{"bad-owner": badMux}}
	if ans, err := (HTTPOwners{Client: &http.Client{Transport: mesh}, Scheme: "http"}).Terminal(ctx, "bad-owner",
		OwnerTerminal{Lease: "lease-1", Auth: "gwa-1", Kind: record.Refund}); err == nil {
		t.Fatalf("HTTPOwners.Terminal accepted 31-byte digest: %+v", ans)
	}

	// Validate refusals across all three answer structs.
	d31 := make([]byte, 31)
	d33 := make([]byte, 33)
	dEmpty := []byte{}
	for _, bad := range []OwnerTerminalAnswer{
		{Status: Won, Kind: record.Settle, Charge: 1, Digest: d31},
		{Status: Won, Kind: record.Settle, Charge: 1, Digest: d33},
		{Status: Won, Kind: record.Settle, Charge: 1, Digest: dEmpty},
		{Status: Won, Kind: record.Refund, Digest: testDigestStd},
		{Status: Won, Kind: record.Release, Digest: testDigestStd},
		{Status: Won, Kind: "", Digest: testDigestStd},
		{Status: Recorded, Digest: testDigestStd},
		{Status: PastCutoff, Digest: testDigestStd},
		{Status: Failed, Digest: testDigestStd},
		{Status: Invalid, Digest: testDigestStd},
		{Status: Won, Kind: record.Refund, Digest: dEmpty},
	} {
		if err := bad.Validate(); err == nil {
			t.Errorf("OwnerTerminalAnswer.Validate accepted %+v", bad)
		}
	}
	for _, bad := range []TerminalAnswer{
		{Status: Won, Kind: record.Settle, Charge: 1, Digest: d31},
		{Status: Won, Kind: record.Settle, Charge: 1, Digest: d33},
		{Status: Won, Kind: record.Settle, Charge: 1, Digest: dEmpty},
		{Status: Won, Kind: record.Refund, Digest: testDigestStd},
		{Status: Won, Kind: record.Release, Digest: testDigestStd},
		{Status: Settled, Outcome: "refunded", Digest: testDigestStd},
		{Status: Settled, Outcome: "released", Digest: testDigestStd},
		{Status: Settled, Outcome: "pending", Digest: testDigestStd},
		{Status: Settled, Outcome: "", Digest: testDigestStd},
		{Status: Recorded, Digest: testDigestStd},
		{Status: Failed, Digest: testDigestStd},
		{Status: Invalid, Digest: testDigestStd},
		{Status: Pending, Digest: testDigestStd},
		{Status: PastCutoff, Digest: testDigestStd},
	} {
		if err := bad.Validate(); err == nil {
			t.Errorf("TerminalAnswer.Validate accepted %+v", bad)
		}
	}
	for _, bad := range []DispositionAnswer{
		{Status: Settled, Outcome: "settled", Digest: d31},
		{Status: Settled, Outcome: "settled", Digest: d33},
		{Status: Settled, Outcome: "settled", Digest: dEmpty},
		{Status: Settled, Outcome: "refunded", Digest: testDigestStd},
		{Status: Settled, Outcome: "released", Digest: testDigestStd},
		{Status: Settled, Outcome: "pending", Digest: testDigestStd},
		{Status: Pending, Digest: testDigestStd},
		{Status: Failed, Digest: testDigestStd},
		{Status: Invalid, Digest: testDigestStd},
	} {
		if err := bad.Validate(); err == nil {
			t.Errorf("DispositionAnswer.Validate accepted %+v", bad)
		}
	}

	// FrontDoor with AnswerDigest on returns Failed for bad-length digest from
	// an in-process stub and omits Digest on non-digest kinds/outcomes.
	_, sealed := envelope(t)
	f := newDoor(t, 1)
	f.door.cfg.AnswerDigest = true
	for _, d := range [][]byte{d31, d33, dEmpty} {
		f.owners.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55, Digest: d}
		if got := f.door.Settle(ctx, settle(sealed)); got.Status != Failed {
			t.Errorf("FrontDoor.Settle bad stub digest len %d: %+v, want Failed", len(d), got)
		}
	}
	f.owners.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Refund, Digest: testDigestStd}
	if got := f.door.Refund(ctx, RefundOf{Envelope: sealed, Money: []byte("{}")}); !reflect.DeepEqual(got, TerminalAnswer{Status: Won, Kind: record.Refund}) {
		t.Errorf("FrontDoor.Refund stub digest: %+v", got)
	}
	f.owners.terminal = OwnerTerminalAnswer{Status: PastCutoff}
	f.store.refuse = true
	for _, d := range [][]byte{d31, d33, dEmpty} {
		f.store.disposition = store.Disposition{Outcome: "settled", Digest: d}
		if got := f.door.Settle(ctx, settle(sealed)); got.Status != Failed {
			t.Errorf("FrontDoor.appendTerminal bad store digest len %d: %+v, want Failed", len(d), got)
		}
		if got := f.door.Disposition(ctx, DispositionOf{Envelope: sealed}); got.Status != Failed {
			t.Errorf("FrontDoor.Disposition bad store digest len %d: %+v, want Failed", len(d), got)
		}
	}
	for _, outcome := range []string{"refunded", "released"} {
		f.store.disposition = store.Disposition{Outcome: outcome, Digest: testDigestStd}
		if got := f.door.Disposition(ctx, DispositionOf{Envelope: sealed}); !reflect.DeepEqual(got, DispositionAnswer{Status: Settled, Outcome: outcome}) {
			t.Errorf("FrontDoor.Disposition %s stub digest: %+v", outcome, got)
		}
	}
}

// posted is what a handler answers a request's body with.
func posted(t *testing.T, h http.Handler, path, body string) string {
	t.Helper()
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("POST %s: status %d body %q", path, rec.Code, rec.Body.String())
	}
	return rec.Body.String()
}
