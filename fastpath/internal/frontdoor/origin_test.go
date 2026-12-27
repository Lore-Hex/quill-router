package frontdoor

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

func TestSettleOriginValidationAndRowID(t *testing.T) {
	bubble.Test(t, testSettleOriginValidationAndRowID)
}

func testSettleOriginValidationAndRowID(t *testing.T) {
	ctx := context.Background()
	e, sealed := envelope(t)
	s := settle(sealed)

	for _, bad := range []string{"Sync", "async-v1", "a.b", "a b", strings.Repeat("x", 33), "caf\u00e9"} {
		f := newDoor(t, 1)
		req := s
		req.Origin = bad
		if got := f.door.Settle(ctx, req); got.Status != Invalid || len(f.ev.all()) != 0 {
			t.Errorf("origin %q: got %+v, events %q", bad, got, f.ev.all())
		}
		// Also via POST /v1/settle.
		body, _ := json.Marshal(req)
		rec := httptest.NewRecorder()
		hreq := httptest.NewRequest(http.MethodPost, "/v1/settle", bytes.NewReader(body))
		Handler(f.door, nil).ServeHTTP(rec, hreq)
		var ans TerminalAnswer
		_ = json.NewDecoder(rec.Body).Decode(&ans)
		if rec.Code != http.StatusOK || ans.Status != Invalid || len(f.ev.all()) != 0 {
			t.Errorf("HTTP origin %q: status %d ans %+v events %q", bad, rec.Code, ans, f.ev.all())
		}
	}

	// Custom valid origin passes and is handed to RecordLog; empty origin passes as "".
	for _, origin := range []string{"", "route_2"} {
		f := newDoor(t, 1)
		f.owners.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
		req := s
		req.Origin = origin
		if got := f.door.Settle(ctx, req); got.Status != Won {
			t.Fatalf("origin %q: %+v", origin, got)
		}
		if !slices.Equal(f.records.origins, []string{origin}) {
			t.Fatalf("origin %q: record origins %q", origin, f.records.origins)
		}
	}

	// rowID ignores Origin, PublishBegan and PublishAcked.
	began := time.Date(2026, 10, 8, 12, 0, 1, 0, time.UTC)
	acked := time.Date(2026, 10, 8, 12, 0, 2, 0, time.UTC)
	base := rowID(OwnerTerminal{Lease: e.Lease, Auth: e.Auth, Kind: record.Settle, Charge: 55, Digest: testDigestSettle}, s.Money)
	const wantID = "settle-8fa8da40f4c5cd718df686574060d9fc"
	withOrigin := rowID(OwnerTerminal{Lease: e.Lease, Auth: e.Auth, Kind: record.Settle, Charge: 55, Digest: testDigestSettle,
		Origin: "edge", PublishBegan: began, PublishAcked: acked}, s.Money)
	withOther := rowID(OwnerTerminal{Lease: e.Lease, Auth: e.Auth, Kind: record.Settle, Charge: 55, Digest: testDigestSettle,
		Origin: "sync", PublishBegan: began.Add(time.Minute), PublishAcked: acked.Add(time.Minute)}, s.Money)
	if base != wantID {
		t.Fatalf("rowID = %q, want %q", base, wantID)
	}
	if withOrigin != base || withOther != base {
		t.Fatalf("rowID changed with origin/interval: base=%q edge=%q sync=%q", base, withOrigin, withOther)
	}
}

func TestSettlePublishIntervalAndFailure(t *testing.T) {
	bubble.Test(t, testSettlePublishIntervalAndFailure)
}

func testSettlePublishIntervalAndFailure(t *testing.T) {
	ctx := context.Background()
	_, sealed := envelope(t)
	s := settle(sealed)
	s.Origin = "async_v1"

	// Injected clock in a non-UTC zone: advances in Publish and again while its Wait runs.
	plus3 := time.FixedZone("UTC+3", 3*3600)
	t1 := time.Date(2026, 10, 8, 15, 0, 10, 250_000_000, plus3)
	t2 := time.Date(2026, 10, 8, 15, 0, 11, 750_000_000, plus3)
	wantBegan := time.Date(2026, 10, 8, 12, 0, 10, 250_000_000, time.UTC)
	wantAcked := time.Date(2026, 10, 8, 12, 0, 11, 750_000_000, time.UTC)
	cur := t1
	f := newDoor(t, 1)
	f.door.cfg.SendOrigin = true
	f.door.cfg.Clock = func() time.Time { return cur }
	f.records.onPublish = func() { cur = t1.Add(time.Second) }
	f.records.onWait = func() { cur = t2 }
	f.owners.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
	if got := f.door.Settle(ctx, s); got.Status != Won {
		t.Fatalf("settle: %+v", got)
	}
	if len(f.owners.terminals) != 1 {
		t.Fatalf("terminals=%d, want 1", len(f.owners.terminals))
	}
	got := f.owners.terminals[0]
	if got.Origin != "async_v1" || !got.PublishBegan.Equal(wantBegan) || !got.PublishAcked.Equal(wantAcked) {
		t.Fatalf("got origin=%q began=%v acked=%v, want async_v1 %v %v", got.Origin, got.PublishBegan, got.PublishAcked, wantBegan, wantAcked)
	}
	if got.PublishBegan.Location() != time.UTC || got.PublishAcked.Location() != time.UTC {
		t.Fatalf("times not UTC: %v, %v", got.PublishBegan.Location(), got.PublishAcked.Location())
	}

	// Clock stepping backward clears both times instead of failing the settle.
	cur = t2
	fBack := newDoor(t, 1)
	fBack.door.cfg.SendOrigin = true
	fBack.door.cfg.Clock = func() time.Time { return cur }
	fBack.records.onWait = func() { cur = t1 }
	fBack.owners.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
	if ans := fBack.door.Settle(ctx, s); ans.Status != Won {
		t.Fatalf("backward clock settle: %+v", ans)
	}
	if gb := fBack.owners.terminals[0]; gb.Origin != "async_v1" || !gb.PublishBegan.IsZero() || !gb.PublishAcked.IsZero() {
		t.Fatalf("backward clock: %+v, want zero interval", gb)
	}

	// Publish failure and publish timeout carry nothing to owner or drain log.
	fFail := newDoor(t, 1)
	fFail.door.cfg.SendOrigin = true
	fFail.records.fail = true
	if ans := fFail.door.Settle(ctx, s); ans.Status != Failed {
		t.Fatalf("failed publish: %+v", ans)
	}
	if len(fFail.owners.terminals) != 0 || len(fFail.store.appended) != 0 {
		t.Fatalf("failed publish forwarded: owners=%+v appended=%+v", fFail.owners.terminals, fFail.store.appended)
	}
	fHold := newDoor(t, 1)
	fHold.door.cfg.SendOrigin = true
	fHold.records.holding = true
	wctx, cancel := context.WithTimeout(ctx, 10*time.Millisecond)
	defer cancel()
	if ans := fHold.door.Settle(wctx, s); ans.Status != Failed {
		t.Fatalf("timed-out publish: %+v", ans)
	}
	if len(fHold.owners.terminals) != 0 || len(fHold.store.appended) != 0 {
		t.Fatalf("timed-out publish forwarded: owners=%+v appended=%+v", fHold.owners.terminals, fHold.store.appended)
	}
}

func TestOwnerTerminalRefusalsOverHTTPAndLocal(t *testing.T) {
	bubble.Test(t, testOwnerTerminalRefusals)
}

func testOwnerTerminalRefusals(t *testing.T) {
	ctx := context.Background()
	lf := newLocalWith(t, nil)
	leaseID := store.NewLeaseID()
	lease, err := lf.owner.Take(leaseID, "ws-1", 1000, start.Add(time.Hour))
	if err != nil {
		t.Fatal(err)
	}
	adm, err := lease.Admit(owner.Admission{Estimate: 100, Boot: []byte("boot")})
	if err != nil {
		t.Fatal(err)
	}
	f := newDoor(t, 1)
	f.owners.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
	handler := Handler(f.door, lf.local)

	baseSettle := `{"Lease":"` + leaseID + `","Auth":"` + adm.Auth + `","Kind":"settle","Charge":55,"Digest":"` + testDigestSettleB64 + `"`
	baseRefund := `{"Lease":"` + leaseID + `","Auth":"` + adm.Auth + `","Kind":"refund","Charge":0,"Digest":null`
	baseReap := `{"Lease":"` + leaseID + `","Auth":"` + adm.Auth + `","Kind":"reap","Charge":10,"Digest":"` + testDigestSettleB64 + `"`
	const b = "2026-10-08T12:00:01Z"
	const a = "2026-10-08T12:00:02Z"

	badBodies := map[string]string{
		"refund with origin":          baseRefund + `,"Origin":"sync"}`,
		"refund with began":           baseRefund + `,"PublishBegan":"` + b + `"}`,
		"refund with interval":        baseRefund + `,"PublishBegan":"` + b + `","PublishAcked":"` + a + `"}`,
		"reap with origin":            baseReap + `,"Origin":"sync"}`,
		"empty origin":                baseSettle + `,"Origin":""}`,
		"uppercase origin":            baseSettle + `,"Origin":"SYNC"}`,
		"hyphen origin":               baseSettle + `,"Origin":"async-v1"}`,
		"long origin":                 baseSettle + `,"Origin":"` + strings.Repeat("a", 33) + `"}`,
		"null origin":                 baseSettle + `,"Origin":null}`,
		"int origin":                  baseSettle + `,"Origin":123}`,
		"only began":                  baseSettle + `,"PublishBegan":"` + b + `"}`,
		"only acked":                  baseSettle + `,"PublishAcked":"` + a + `"}`,
		"acked before began":          baseSettle + `,"PublishBegan":"` + a + `","PublishAcked":"` + b + `"}`,
		"began +02:00":                baseSettle + `,"PublishBegan":"2026-10-08T14:00:01+02:00","PublishAcked":"` + a + `"}`,
		"began +00:00":                baseSettle + `,"PublishBegan":"2026-10-08T12:00:01+00:00","PublishAcked":"` + a + `"}`,
		"began -00:00":                baseSettle + `,"PublishBegan":"2026-10-08T12:00:01-00:00","PublishAcked":"` + a + `"}`,
		"began lowercase z":           baseSettle + `,"PublishBegan":"2026-10-08T12:00:01z","PublishAcked":"` + a + `"}`,
		"acked +02:00":                baseSettle + `,"PublishBegan":"` + b + `","PublishAcked":"2026-10-08T14:00:02+02:00"}`,
		"zero times":                  baseSettle + `,"PublishBegan":"0001-01-01T00:00:00Z","PublishAcked":"0001-01-01T00:00:00Z"}`,
		"null began":                  baseSettle + `,"PublishBegan":null,"PublishAcked":"` + a + `"}`,
		"null acked":                  baseSettle + `,"PublishBegan":"` + b + `","PublishAcked":null}`,
		"wrong case origin":           baseSettle + `,"origin":"sync"}`,
		"wrong case began":            baseSettle + `,"publishBegan":"` + b + `","PublishAcked":"` + a + `"}`,
		"duplicate origin":            baseSettle + `,"Origin":"sync","Origin":"edge"}`,
		"refund with endpoint":        baseRefund + `,"Endpoint":"ep-a"}`,
		"reap with endpoint":          baseReap + `,"Endpoint":"ep-a"}`,
		"empty endpoint":              baseSettle + `,"Endpoint":""}`,
		"null endpoint":               baseSettle + `,"Endpoint":null}`,
		"int endpoint":                baseSettle + `,"Endpoint":123}`,
		"invalid utf8 endpoint":       baseSettle + `,"Endpoint":"ep-` + "\xff" + `"}`,
		"unpaired surrogate endpoint": baseSettle + `,"Endpoint":"\uD800"}`,
		"wrong case endpoint":         baseSettle + `,"endpoint":"ep-a"}`,
		"duplicate endpoint":          baseSettle + `,"Endpoint":"ep-a","Endpoint":"ep-b"}`,
		"unknown field":               baseSettle + `,"Extra":1}`,
	}
	for name, body := range badBodies {
		for _, ep := range []struct {
			path    string
			payload string
		}{
			{"/owner/terminal", body},
			{"/peer/terminal", `{"Owner":"node-b","Request":` + body + `}`},
		} {
			rec := httptest.NewRecorder()
			hreq := httptest.NewRequest(http.MethodPost, ep.path, strings.NewReader(ep.payload))
			handler.ServeHTTP(rec, hreq)
			if rec.Code != http.StatusBadRequest {
				t.Errorf("%s %s: status %d, want 400", name, ep.path, rec.Code)
			}
		}
	}
	if len(f.owners.terminals) != 0 {
		t.Fatalf("peer relay forwarded invalid request: %+v", f.owners.terminals)
	}

	// Valid non-empty UTF-8 endpoints outside heartbeat limits (over 128 chars
	// or whitespace-padded) are accepted by OwnerTerminal decode over HTTP.
	ep129 := "made-up/" + strings.Repeat("m", 106) + "@openai/prepaid"
	if len(ep129) != 129 {
		t.Fatalf("len(ep129) = %d, want 129", len(ep129))
	}
	for _, ep := range []string{ep129, " ep-a "} {
		var dec OwnerTerminal
		body := baseSettle + `,"Endpoint":"` + ep + `"}`
		if err := json.Unmarshal([]byte(body), &dec); err != nil || dec.Endpoint != ep {
			t.Errorf("OwnerTerminal UnmarshalJSON %q: got %q err=%v", ep, dec.Endpoint, err)
		}
		rec := httptest.NewRecorder()
		hreq := httptest.NewRequest(http.MethodPost, "/peer/terminal", strings.NewReader(`{"Owner":"node-b","Request":`+body+`}`))
		handler.ServeHTTP(rec, hreq)
		if rec.Code != http.StatusOK {
			t.Errorf("/peer/terminal %q: status %d, want 200", ep, rec.Code)
		}
	}

	// Direct Local.Terminal refusals (in-process caller bypassing HTTP).
	tb := time.Date(2026, 10, 8, 12, 0, 1, 0, time.UTC)
	ta := time.Date(2026, 10, 8, 12, 0, 2, 0, time.UTC)
	plus2 := time.FixedZone("UTC+2", 2*3600)
	for name, req := range map[string]OwnerTerminal{
		"refund with origin":    {Lease: leaseID, Auth: adm.Auth, Kind: record.Refund, Origin: "sync"},
		"refund with interval":  {Lease: leaseID, Auth: adm.Auth, Kind: record.Refund, PublishBegan: tb, PublishAcked: ta},
		"reap with origin":      {Lease: leaseID, Auth: adm.Auth, Kind: record.Reap, Charge: 1, Digest: testDigestSettle, Origin: "sync"},
		"bad origin":            {Lease: leaseID, Auth: adm.Auth, Kind: record.Settle, Charge: 1, Digest: testDigestSettle, Origin: "BAD"},
		"only began":            {Lease: leaseID, Auth: adm.Auth, Kind: record.Settle, Charge: 1, Digest: testDigestSettle, PublishBegan: tb},
		"only acked":            {Lease: leaseID, Auth: adm.Auth, Kind: record.Settle, Charge: 1, Digest: testDigestSettle, PublishAcked: ta},
		"acked before began":    {Lease: leaseID, Auth: adm.Auth, Kind: record.Settle, Charge: 1, Digest: testDigestSettle, PublishBegan: ta, PublishAcked: tb},
		"non-UTC":               {Lease: leaseID, Auth: adm.Auth, Kind: record.Settle, Charge: 1, Digest: testDigestSettle, PublishBegan: tb.In(plus2), PublishAcked: ta},
		"refund with endpoint":  {Lease: leaseID, Auth: adm.Auth, Kind: record.Refund, Endpoint: "ep-a"},
		"invalid utf8 endpoint": {Lease: leaseID, Auth: adm.Auth, Kind: record.Settle, Charge: 1, Digest: testDigestSettle, Endpoint: "ep-\xff"},
	} {
		if got := lf.local.Terminal(ctx, req); got.Status != Invalid {
			t.Errorf("Local.Terminal %s: %+v, want Invalid", name, got)
		}
	}
}

func TestSendOriginSwitchAcrossPaths(t *testing.T) {
	ctx := context.Background()
	began := time.Date(2026, 10, 8, 12, 0, 1, 125_000_000, time.UTC)
	acked := time.Date(2026, 10, 8, 12, 0, 1, 375_000_000, time.UTC)

	type wireCall struct {
		host string
		path string
		body string
	}
	var mu sync.Mutex
	var calls []wireCall
	recordWrap := func(host string, next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			b, _ := io.ReadAll(r.Body)
			mu.Lock()
			calls = append(calls, wireCall{host: host, path: r.URL.Path, body: string(b)})
			mu.Unlock()
			r.Body = io.NopCloser(bytes.NewReader(b))
			next.ServeHTTP(w, r)
		})
	}
	takeCalls := func() []wireCall {
		mu.Lock()
		defer mu.Unlock()
		out := slices.Clone(calls)
		calls = nil
		return out
	}

	makeClock := func(rec *fakeRecords) func() time.Time {
		cur := began
		rec.onWait = func() { cur = acked }
		return func() time.Time { return cur }
	}
	settleBody := func(lease, auth string, withOrigin bool) string {
		if !withOrigin {
			return `{"Lease":"` + lease + `","Auth":"` + auth + `","Kind":"settle","Charge":55,"Digest":"` + testDigestSettleB64 + `"}`
		}
		return `{"Lease":"` + lease + `","Auth":"` + auth + `","Kind":"settle","Charge":55,"Digest":"` + testDigestSettleB64 + `",` +
			`"Origin":"async_v1","PublishBegan":"2026-10-08T12:00:01.125Z","PublishAcked":"2026-10-08T12:00:01.375Z"}`
	}

	// Owner and peer over HTTP (mesh transport), testing SendOrigin off and on,
	// plus a caller with SendOrigin on relaying through a peer with SendOrigin off,
	// plus a refund with SendOrigin on.
	for _, tc := range []struct {
		name      string
		doorOn    bool
		peerOn    bool
		wantPeer  bool
		wantOwner bool
	}{
		{"both_off", false, false, false, false},
		{"both_on", true, true, true, true},
		{"door_on_peer_off", true, false, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				mesh := &meshTransport{handlers: map[string]http.Handler{}, refuse: map[string]bool{}}
				client := &http.Client{Transport: mesh}
				ownerNode := newMeshNode(t, mesh, "owner-a:8080", true, client, nil)
				peerNode := newMeshNode(t, mesh, "peer-a:8080", false, client, nil)
				mesh.handlers[ownerNode.addr] = recordWrap(ownerNode.addr, mesh.handlers[ownerNode.addr])
				mesh.handlers[peerNode.addr] = recordWrap(peerNode.addr, mesh.handlers[peerNode.addr])

				peerNode.door.cfg.SendOrigin = tc.peerOn
				peerNode.door.cfg.OwnerWait = time.Minute

				leaseID := store.NewLeaseID()
				lease, err := ownerNode.owner.Take(leaseID, "ws-1", 1000, start.Add(time.Hour))
				if err != nil {
					t.Fatal(err)
				}
				admit := func() (string, string) {
					a, err := lease.Admit(owner.Admission{Estimate: 40, Boot: []byte("boot")})
					if err != nil {
						t.Fatal(err)
					}
					return a.Auth, sealedAt(t, ownerNode.addr, leaseID, a.Auth)
				}

				// Direct owner path.
				directRec := &fakeRecords{ev: &events{}}
				directDoor, err := New(Config{
					Enabled: everyWorkspace, Owners: HTTPOwners{Client: client, Scheme: "http"},
					Store: &fakeStore{ev: &events{}}, Records: directRec,
					Members: fakeMembers{owners("door-a:8080", ownerNode.addr, peerNode.addr)},
					Key:     key, Shards: func(string) int64 { return 1 },
					OwnerWait: time.Minute, PublishWait: time.Minute,
					Self: "door-a:8080", SendOrigin: tc.doorOn, Clock: makeClock(directRec),
				})
				if err != nil {
					t.Fatal(err)
				}
				auth1, sealed1 := admit()
				s1 := settle(sealed1)
				s1.Origin = "async_v1"
				takeCalls()
				if got := directDoor.Settle(ctx, s1); got.Status != Won {
					t.Fatalf("direct settle: %+v", got)
				}
				gotCalls := takeCalls()
				wantDirect := []wireCall{{ownerNode.addr, "/owner/terminal", settleBody(leaseID, auth1, tc.doorOn)}}
				if !slices.Equal(gotCalls, wantDirect) {
					t.Fatalf("direct wire:\ngot  %+v\nwant %+v", gotCalls, wantDirect)
				}
				if !slices.Equal(directRec.origins, []string{"async_v1"}) {
					t.Fatalf("direct record origins: %q", directRec.origins)
				}

				// Peer relay path.
				cutOff := &http.Client{Transport: &meshTransport{handlers: mesh.handlers, refuse: map[string]bool{ownerNode.addr: true}}}
				relayRec := &fakeRecords{ev: &events{}}
				relayDoor, err := New(Config{
					Enabled: everyWorkspace, Owners: HTTPOwners{Client: cutOff, Scheme: "http"},
					Peers: HTTPPeers{Client: client, Scheme: "http"},
					Store: &fakeStore{ev: &events{}}, Records: relayRec,
					Members: fakeMembers{owners("relay-a:8080", ownerNode.addr, peerNode.addr)},
					Key:     key, Shards: func(string) int64 { return 1 },
					OwnerWait: time.Minute, PeerWait: time.Minute, PublishWait: time.Minute,
					Self: "relay-a:8080", SendOrigin: tc.doorOn, Clock: makeClock(relayRec),
				})
				if err != nil {
					t.Fatal(err)
				}
				auth2, sealed2 := admit()
				s2 := settle(sealed2)
				s2.Origin = "async_v1"
				takeCalls()
				if got := relayDoor.Settle(ctx, s2); got.Status != Won {
					t.Fatalf("peer settle: %+v", got)
				}
				gotCalls = takeCalls()
				wantRelay := []wireCall{
					{peerNode.addr, "/peer/terminal", `{"Owner":"` + ownerNode.addr + `","Request":` + settleBody(leaseID, auth2, tc.wantPeer) + `}`},
					{ownerNode.addr, "/owner/terminal", settleBody(leaseID, auth2, tc.wantOwner)},
				}
				if !slices.Equal(gotCalls, wantRelay) {
					t.Fatalf("peer wire:\ngot  %+v\nwant %+v", gotCalls, wantRelay)
				}

				// Refund with SendOrigin on never sends the three fields.
				if tc.doorOn && tc.peerOn {
					auth3, sealed3 := admit()
					takeCalls()
					if got := directDoor.Refund(ctx, RefundOf{Envelope: sealed3, Money: []byte(`{"cost":0}`)}); got.Status != Won {
						t.Fatalf("refund: %+v", got)
					}
					wantRef := []wireCall{{ownerNode.addr, "/owner/terminal",
						`{"Lease":"` + leaseID + `","Auth":"` + auth3 + `","Kind":"refund","Charge":0,"Digest":null}`}}
					if gotCalls = takeCalls(); !slices.Equal(gotCalls, wantRef) {
						t.Fatalf("refund wire:\ngot  %+v\nwant %+v", gotCalls, wantRef)
					}
				}
			})
		})
	}

	// In-process owner (Direct -> Local -> owner.Owner with RecordOrigin on):
	// FrontDoor strips the three while SendOrigin is off, forwards them when on;
	// calling Local.Terminal directly always forwards them (receiving needs no switch).
	for _, sendOn := range []bool{false, true} {
		bubble.Test(t, func(t *testing.T) {
			lf := newLocalWith(t, func(c *owner.Config) { c.RecordOrigin = true })
			rec := &fakeRecords{ev: &events{}}
			door, err := New(Config{
				Enabled: everyWorkspace, Owners: Direct{"node-a": lf.local},
				Store: &fakeStore{ev: &events{}}, Records: rec,
				Members: fakeMembers{owners("node-a")}, Key: key,
				Shards:    func(string) int64 { return 1 },
				OwnerWait: time.Minute, PublishWait: time.Minute,
				Self: "node-a", SendOrigin: sendOn, Clock: makeClock(rec),
			})
			if err != nil {
				t.Fatal(err)
			}
			leaseID := store.NewLeaseID()
			lease, err := lf.owner.Take(leaseID, "ws-1", 1000, start.Add(time.Hour))
			if err != nil {
				t.Fatal(err)
			}
			adm1, err := lease.Admit(owner.Admission{Estimate: 40, Boot: []byte("boot")})
			if err != nil {
				t.Fatal(err)
			}
			s := settle(sealedAt(t, "node-a", leaseID, adm1.Auth))
			s.Origin = "edge"
			if got := door.Settle(ctx, s); got.Status != Won {
				t.Fatalf("in-process sendOn=%v: %+v", sendOn, got)
			}
			lf.log.mu.Lock()
			raw := string(lf.log.records[leaseID][len(lf.log.records[leaseID])-1])
			lf.log.mu.Unlock()
			want := `{"v":1,"lease":"` + leaseID + `","epoch":1,"seq":1,"kind":"settle","a":"` + adm1.Auth + `","est":40,"charge":55,"digest":"` + testDigestSettleB64 + `"}`
			if sendOn {
				want = `{"v":1,"lease":"` + leaseID + `","epoch":1,"seq":1,"kind":"settle","a":"` + adm1.Auth + `","est":40,"charge":55,"digest":"` + testDigestSettleB64 + `",` +
					`"origin":"edge","began":"2026-10-08T12:00:01.125Z","acked":"2026-10-08T12:00:01.375Z"}`
			}
			if raw != want {
				t.Fatalf("in-process sendOn=%v:\ngot  %s\nwant %s", sendOn, raw, want)
			}
			if !sendOn {
				// Direct Local.Terminal call receives origin/interval without a switch.
				adm2, err := lease.Admit(owner.Admission{Estimate: 40, Boot: []byte("boot")})
				if err != nil {
					t.Fatal(err)
				}
				if got := lf.local.Terminal(ctx, OwnerTerminal{
					Lease: leaseID, Auth: adm2.Auth, Kind: record.Settle, Charge: 55, Digest: testDigestSettle,
					Origin: "edge", PublishBegan: began, PublishAcked: acked,
				}); got.Status != Won {
					t.Fatalf("direct Local.Terminal: %+v", got)
				}
				lf.log.mu.Lock()
				raw2 := string(lf.log.records[leaseID][len(lf.log.records[leaseID])-1])
				lf.log.mu.Unlock()
				want2 := `{"v":1,"lease":"` + leaseID + `","epoch":1,"seq":2,"kind":"settle","a":"` + adm2.Auth + `","est":40,"charge":55,"digest":"` + testDigestSettleB64 + `",` +
					`"origin":"edge","began":"2026-10-08T12:00:01.125Z","acked":"2026-10-08T12:00:01.375Z"}`
				if raw2 != want2 {
					t.Fatalf("direct Local.Terminal:\ngot  %s\nwant %s", raw2, want2)
				}
			}
		})
	}

	// Drain log always receives origin and publish interval, with SendOrigin off and on,
	// while the failed owner call obeys SendOrigin.
	for _, sendOn := range []bool{false, true} {
		_, sealed := envelope(t)
		s := settle(sealed)
		s.Origin = "drain"
		f := newDoor(t, 1)
		f.door.cfg.SendOrigin = sendOn
		f.door.cfg.Clock = makeClock(f.records)
		f.owners.unreachable["node-b"] = true
		if got := f.door.Settle(ctx, s); got.Status != Recorded {
			t.Fatalf("drain sendOn=%v: %+v", sendOn, got)
		}
		if len(f.store.appended) != 1 {
			t.Fatalf("drain sendOn=%v: appended %d", sendOn, len(f.store.appended))
		}
		app := f.store.appended[0]
		if app.Origin != "drain" || !app.PublishBegan.Equal(began) || !app.PublishAcked.Equal(acked) {
			t.Fatalf("drain sendOn=%v: %+v", sendOn, app)
		}
		if gotOwner := f.owners.terminals[0]; sendOn {
			if gotOwner.Origin != "drain" || !gotOwner.PublishBegan.Equal(began) || !gotOwner.PublishAcked.Equal(acked) {
				t.Fatalf("drain owner sendOn=true: %+v", gotOwner)
			}
		} else {
			if gotOwner.Origin != "" || !gotOwner.PublishBegan.IsZero() || !gotOwner.PublishAcked.IsZero() {
				t.Fatalf("drain owner sendOn=false: %+v", gotOwner)
			}
		}
		if !slices.Equal(f.records.origins, []string{"drain"}) || settlelog.OriginAttr != "origin" {
			t.Fatalf("drain record origins: %q", f.records.origins)
		}
	}
}

// TestSettleEndpointThroughFrontDoorAndOldOwner exercises SettleOf.Endpoint
// directly over HTTP through FrontDoor -> Owner (including endpoints outside
// the heartbeat's 128-character and trim limits, invalid UTF-8 refusal, and a
// direct HTTPOwners.Terminal call to an owner from before the Endpoint field,
// whose strict decoder rejects it as unreachable). Peer relay and drain-log
// refusal are covered separately by TestSettleEndpointThroughPeerRelay and
// TestSettleEndpointNeverAppendsToDrainLog.
func TestSettleEndpointThroughFrontDoorAndOldOwner(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		lf := newLocalWith(t, func(c *owner.Config) { c.RecordFullHeartbeat = true })
		mesh := &meshTransport{handlers: map[string]http.Handler{"node-a": Handler(nil, lf.local)}}
		client := &http.Client{Transport: mesh}
		st := &fakeStore{ev: &events{}}
		door, err := New(Config{
			Enabled: everyWorkspace, Owners: HTTPOwners{Client: client, Scheme: "http"},
			Store: st, Records: &fakeRecords{ev: &events{}},
			Members: fakeMembers{owners("node-a")}, Key: key,
			Shards: func(string) int64 { return 1 }, OwnerWait: time.Second, PublishWait: time.Second,
		})
		if err != nil {
			t.Fatal(err)
		}
		mesh.handlers["door-a"] = Handler(door, nil)
		gw := Gateway{Client: client, Base: "http://door-a"}
		c1 := sampleCounts()

		admit := func() (Envelope, string) {
			t.Helper()
			_, e := lf.admit(t, OwnerAuthorize{Workspace: "ws-made-up", Shard: 0, Estimate: 100, Stream: true, Boot: []byte("boot")})
			return e, sealedAt(t, "node-a", e.Lease, e.Auth)
		}

		// 1. Heartbeat on ep-a, then settle naming retired ep-b, a 129-character
		// endpoint, or a whitespace-padded endpoint: EndpointMismatch, nothing
		// decided, nothing appended to the drain log; settling with ep-a wins.
		ep129 := "made-up/" + strings.Repeat("m", 106) + "@openai/prepaid"
		if len(ep129) != 129 {
			t.Fatalf("len(ep129) = %d, want 129", len(ep129))
		}
		_, sealed1 := admit()
		if ans, err := gw.Heartbeat(ctx, HeartbeatOf{
			Envelope: sealed1, GatewaySeq: 1, Hash: digestOf([]byte("h1")), Usage: 7, Running: 10,
			Basis: []byte("terms"), Counts: c1.Clone(), Endpoint: "ep-a",
		}); err != nil || ans.Status != Accepted {
			t.Fatalf("heartbeat ep-a: %+v %v", ans, err)
		}
		// Heartbeats keep their 128-character limit.
		if _, err := gw.Heartbeat(ctx, HeartbeatOf{
			Envelope: sealed1, GatewaySeq: 2, Hash: digestOf([]byte("h2")), Usage: 8, Running: 10,
			EchoGranted: true, Counts: c1.Clone(), Endpoint: ep129,
		}); !errors.Is(err, ErrUnreachable) {
			t.Fatalf("heartbeat 129-char endpoint: err=%v, want ErrUnreachable (400)", err)
		}
		for _, ep := range []string{"ep-b", ep129, " ep-b "} {
			sWrong := settle(sealed1)
			sWrong.Endpoint = ep
			if ans, err := gw.Settle(ctx, sWrong); err != nil || ans.Status != EndpointMismatch {
				t.Fatalf("settle wrong endpoint %q: %+v %v, want EndpointMismatch", ep, ans, err)
			}
			if len(st.appended) != 0 {
				t.Fatalf("EndpointMismatch %q appended to drain log: %+v", ep, st.appended)
			}
		}
		sRight := settle(sealed1)
		sRight.Endpoint = "ep-a"
		if ans, err := gw.Settle(ctx, sRight); err != nil || ans.Status != Won || ans.Charge != 55 {
			t.Fatalf("settle matching endpoint: %+v %v, want Won", ans, err)
		}

		// 2. No heartbeat on the hold: settle naming retired ep-b, ep129, or
		// whitespace-padded valid UTF-8 wins.
		for _, ep := range []string{"ep-b", ep129, " ep-b "} {
			_, sealedNoHb := admit()
			sNoHb := settle(sealedNoHb)
			sNoHb.Endpoint = ep
			if ans, err := gw.Settle(ctx, sNoHb); err != nil || ans.Status != Won || ans.Charge != 55 {
				t.Fatalf("settle %q without heartbeat: %+v %v, want Won", ep, ans, err)
			}
		}

		// 3. Invalid UTF-8 SettleOf.Endpoint is Invalid without calling owner.
		_, sealed3 := admit()
		sBad := settle(sealed3)
		sBad.Endpoint = "ep-\xff"
		mesh.take()
		if ans := door.Settle(ctx, sBad); ans.Status != Invalid {
			t.Fatalf("invalid UTF-8 endpoint settle: %+v, want Invalid", ans)
		}
		for _, rec := range mesh.take() {
			if rec.Path == "/owner/terminal" {
				t.Fatalf("invalid UTF-8 endpoint reached owner: %s", rec.Request)
			}
		}

		// 4. Empty Endpoint is omitted on OwnerTerminal wire JSON; an owner from
		// before Endpoint refuses a settle with Endpoint as unreachable, and
		// accepts one without Endpoint.
		type ownerTerminalBefore struct {
			Lease        string
			Auth         string
			Kind         record.Kind
			Charge       int64
			Digest       []byte
			Origin       string    `json:",omitempty"`
			PublishBegan time.Time `json:",omitzero"`
			PublishAcked time.Time `json:",omitzero"`
		}
		oldMux := http.NewServeMux()
		oldMux.HandleFunc("POST /owner/terminal", serve(func(_ context.Context, req ownerTerminalBefore) (OwnerTerminalAnswer, error) {
			return OwnerTerminalAnswer{Status: Won, Kind: req.Kind, Charge: req.Charge}, nil
		}))
		mesh.handlers["old-a.internal:8080"] = oldMux
		owners := HTTPOwners{Client: client, Scheme: "http"}
		if _, err := owners.Terminal(ctx, "old-a.internal:8080", OwnerTerminal{
			Lease: "lease-1", Auth: "gwa-1", Kind: record.Settle, Charge: 55, Digest: testDigestSettle, Endpoint: "ep-b",
		}); !errors.Is(err, ErrUnreachable) {
			t.Fatalf("old owner with Endpoint: err=%v, want ErrUnreachable", err)
		}
		if got, err := owners.Terminal(ctx, "old-a.internal:8080", OwnerTerminal{
			Lease: "lease-1", Auth: "gwa-1", Kind: record.Settle, Charge: 55, Digest: testDigestSettle,
		}); err != nil || got.Status != Won {
			t.Fatalf("old owner without Endpoint: %+v %v, want Won", got, err)
		}
	})
}

// TestSettleEndpointNeverAppendsToDrainLog verifies that a settle carrying
// Endpoint is never appended to the drain log on any failure cause (unreachable
// owner, old owner refusing Endpoint, PastCutoff, SettleByOwner, or a direct
// appendTerminal call), returning the retryable Failed status instead, while
// the same settle without Endpoint is appended as usual.
func TestSettleEndpointNeverAppendsToDrainLog(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		type ownerTerminalBefore struct {
			Lease        string
			Auth         string
			Kind         record.Kind
			Charge       int64
			Digest       []byte
			Origin       string    `json:",omitempty"`
			PublishBegan time.Time `json:",omitzero"`
			PublishAcked time.Time `json:",omitzero"`
		}

		// 1. Owner cannot be reached: with Endpoint -> Failed, no Append;
		// without Endpoint -> Recorded, 1 Append.
		{
			_, sealed := envelope(t)
			f := newDoor(t, 1)
			f.owners.unreachable["node-b"] = true
			sWith := settle(sealed)
			sWith.Endpoint = "ep-b"
			if got := f.door.Settle(ctx, sWith); got.Status != Failed || got.Unpublished {
				t.Fatalf("unreachable owner with Endpoint: %+v, want Failed", got)
			}
			if len(f.store.appended) != 0 {
				t.Fatalf("unreachable owner with Endpoint appended: %+v", f.store.appended)
			}
			if tl := f.door.TakeTally(); tl.Failed.Owner != 1 {
				t.Fatalf("unreachable owner with Endpoint tally: %+v, want Failed.Owner=1", tl)
			}
			if got, cause := f.door.SettleByOwner(ctx, sWith); got.Status != Failed || got.Unpublished || cause != "unreachable" || len(f.store.appended) != 0 {
				t.Fatalf("SettleByOwner unreachable with Endpoint: %+v cause=%q appended=%d", got, cause, len(f.store.appended))
			}

			sPlain := settle(sealed)
			if got := f.door.Settle(ctx, sPlain); got.Status != Recorded || len(f.store.appended) != 1 {
				t.Fatalf("unreachable owner without Endpoint: %+v appended=%d, want Recorded and 1", got, len(f.store.appended))
			}
		}

		// 2. Old owner from before Endpoint refuses the message with HTTP 400
		// (ErrUnreachable): with Endpoint -> Failed, no Append; without
		// Endpoint -> Won on the old owner (and if unreachable, appended).
		{
			oldMux := http.NewServeMux()
			oldMux.HandleFunc("POST /owner/terminal", serve(func(_ context.Context, req ownerTerminalBefore) (OwnerTerminalAnswer, error) {
				return OwnerTerminalAnswer{Status: Won, Kind: req.Kind, Charge: req.Charge}, nil
			}))
			mesh := &meshTransport{handlers: map[string]http.Handler{"old-a.internal:8080": oldMux}}
			client := &http.Client{Transport: mesh}
			st := &fakeStore{ev: &events{}}
			door, err := New(Config{
				Enabled: everyWorkspace, Owners: HTTPOwners{Client: client, Scheme: "http"},
				Store: st, Records: &fakeRecords{ev: &events{}},
				Members: fakeMembers{owners("old-a.internal:8080")}, Key: key,
				Shards: func(string) int64 { return 1 }, OwnerWait: time.Second, PublishWait: time.Second,
			})
			if err != nil {
				t.Fatal(err)
			}
			sealed := sealedAt(t, "old-a.internal:8080", "lease-1", "gwa-1")
			sWith := settle(sealed)
			sWith.Endpoint = "ep-b"
			if got := door.Settle(ctx, sWith); got.Status != Failed || got.Unpublished {
				t.Fatalf("old owner with Endpoint: %+v, want Failed", got)
			}
			if len(st.appended) != 0 {
				t.Fatalf("old owner with Endpoint appended: %+v", st.appended)
			}
			sPlain := settle(sealed)
			if got := door.Settle(ctx, sPlain); got.Status != Won || len(st.appended) != 0 {
				t.Fatalf("old owner without Endpoint: %+v appended=%d, want Won and 0", got, len(st.appended))
			}
		}

		// 3. Owner answers PastCutoff (restarted owner without the lease, or
		// lease past its cutoff): with Endpoint -> Failed, no Append; without
		// Endpoint -> Recorded, 1 Append.
		{
			_, sealed := envelope(t)
			f := newDoor(t, 1)
			f.owners.terminal = OwnerTerminalAnswer{Status: PastCutoff}
			sWith := settle(sealed)
			sWith.Endpoint = "ep-b"
			if got := f.door.Settle(ctx, sWith); got.Status != Failed || got.Unpublished {
				t.Fatalf("PastCutoff with Endpoint: %+v, want Failed", got)
			}
			if len(f.store.appended) != 0 {
				t.Fatalf("PastCutoff with Endpoint appended: %+v", f.store.appended)
			}
			if got, cause := f.door.SettleByOwner(ctx, sWith); got.Status != Failed || got.Unpublished || cause != "past_cutoff" || len(f.store.appended) != 0 {
				t.Fatalf("SettleByOwner PastCutoff with Endpoint: %+v cause=%q appended=%d", got, cause, len(f.store.appended))
			}

			sPlain := settle(sealed)
			if got := f.door.Settle(ctx, sPlain); got.Status != Recorded || len(f.store.appended) != 1 {
				t.Fatalf("PastCutoff without Endpoint: %+v appended=%d, want Recorded and 1", got, len(f.store.appended))
			}
		}

		// 4. Direct appendTerminal call with Endpoint refuses to append.
		{
			env, _ := envelope(t)
			f := newDoor(t, 1)
			req := OwnerTerminal{
				Lease: env.Lease, Auth: env.Auth, Kind: record.Settle, Charge: 55,
				Digest: testDigestSettle, Endpoint: "ep-b",
			}
			if got := f.door.appendTerminal(ctx, env, req, "settle-direct", []byte(`{"cost":55}`), "past_cutoff"); got.Status != Failed || got.Unpublished {
				t.Fatalf("direct appendTerminal with Endpoint: %+v, want Failed", got)
			}
			if len(f.store.appended) != 0 {
				t.Fatalf("direct appendTerminal with Endpoint appended: %+v", f.store.appended)
			}
		}
	})
}

// TestSettleEndpointThroughPeerRelay verifies that a front door relaying a
// settle carrying Endpoint through a configured peer sends Endpoint to the
// owner unchanged, returns the owner's EndpointMismatch refusal, appends
// nothing to the drain log, and returns Failed without appending if the peer
// also cannot reach the owner.
func TestSettleEndpointThroughPeerRelay(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		lf := newLocalWith(t, func(c *owner.Config) { c.RecordFullHeartbeat = true })
		const (
			ownerAddr = "owner-a.internal:8080"
			peerAddr  = "peer-a.internal:8080"
			relayAddr = "relay-a.internal:8080"
		)

		type wireCall struct {
			host string
			path string
			body string
		}
		var mu sync.Mutex
		var calls []wireCall
		recordWrap := func(host string, next http.Handler) http.Handler {
			return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				b, _ := io.ReadAll(r.Body)
				mu.Lock()
				calls = append(calls, wireCall{host: host, path: r.URL.Path, body: string(b)})
				mu.Unlock()
				r.Body = io.NopCloser(bytes.NewReader(b))
				next.ServeHTTP(w, r)
			})
		}
		takeCalls := func() []wireCall {
			mu.Lock()
			defer mu.Unlock()
			out := slices.Clone(calls)
			calls = nil
			return out
		}

		peerMesh := &meshTransport{handlers: map[string]http.Handler{}, refuse: map[string]bool{}}
		peerClient := &http.Client{Transport: peerMesh}
		peerDoor, err := New(Config{
			Enabled: everyWorkspace, Owners: HTTPOwners{Client: peerClient, Scheme: "http"},
			Store: &fakeStore{ev: &events{}}, Records: &fakeRecords{ev: &events{}},
			Members: fakeMembers{owners(relayAddr, ownerAddr, peerAddr)}, Key: key,
			Shards: func(string) int64 { return 1 }, OwnerWait: time.Second, PublishWait: time.Second,
			Self: peerAddr,
		})
		if err != nil {
			t.Fatal(err)
		}
		peerMesh.handlers[ownerAddr] = recordWrap(ownerAddr, Handler(nil, lf.local))
		peerMesh.handlers[peerAddr] = recordWrap(peerAddr, Handler(peerDoor, nil))

		// relayDoor cannot reach ownerAddr directly, so it relays through peerAddr.
		cutOff := &http.Client{Transport: &meshTransport{
			handlers: peerMesh.handlers,
			refuse:   map[string]bool{ownerAddr: true},
		}}
		relayStore := &fakeStore{ev: &events{}}
		relayDoor, err := New(Config{
			Enabled: everyWorkspace, Owners: HTTPOwners{Client: cutOff, Scheme: "http"},
			Peers: HTTPPeers{Client: peerClient, Scheme: "http"},
			Store: relayStore, Records: &fakeRecords{ev: &events{}},
			Members: fakeMembers{owners(relayAddr, ownerAddr, peerAddr)}, Key: key,
			Shards:    func(string) int64 { return 1 },
			OwnerWait: time.Second, PeerWait: time.Second, PublishWait: time.Second,
			Self: relayAddr,
		})
		if err != nil {
			t.Fatal(err)
		}

		admit := func() (Envelope, string) {
			t.Helper()
			_, e := lf.admit(t, OwnerAuthorize{Workspace: "ws-made-up", Shard: 0, Estimate: 100, Stream: true, Boot: []byte("boot")})
			return e, sealedAt(t, ownerAddr, e.Lease, e.Auth)
		}

		c1 := sampleCounts()
		ep129 := "made-up/" + strings.Repeat("m", 106) + "@openai/prepaid"
		if len(ep129) != 129 {
			t.Fatalf("len(ep129) = %d, want 129", len(ep129))
		}

		// 1. Heartbeat on ep-a; settle via peer relay naming ep-b and ep129:
		// Endpoint reaches the owner unchanged, EndpointMismatch comes back,
		// and nothing is appended to the drain log.
		_, sealed1 := admit()
		if ans := relayDoor.Heartbeat(ctx, HeartbeatOf{
			Envelope: sealed1, GatewaySeq: 1, Hash: digestOf([]byte("h1")), Usage: 7, Running: 10,
			Basis: []byte("terms"), Counts: c1.Clone(), Endpoint: "ep-a",
		}); ans.Status != Accepted {
			t.Fatalf("relayed heartbeat ep-a: %+v", ans)
		}
		for _, ep := range []string{"ep-b", ep129} {
			takeCalls()
			sWrong := settle(sealed1)
			sWrong.Endpoint = ep
			if got := relayDoor.Settle(ctx, sWrong); got.Status != EndpointMismatch {
				t.Fatalf("relayed settle %q: %+v, want EndpointMismatch", ep, got)
			}
			if len(relayStore.appended) != 0 {
				t.Fatalf("relayed EndpointMismatch %q appended to drain log: %+v", ep, relayStore.appended)
			}
			gotCalls := takeCalls()
			if len(gotCalls) != 2 || gotCalls[0].host != peerAddr || gotCalls[0].path != "/peer/terminal" ||
				gotCalls[1].host != ownerAddr || gotCalls[1].path != "/owner/terminal" {
				t.Fatalf("relayed wire calls for %q: %+v", ep, gotCalls)
			}
			var peerReq relayTerminal
			if err := json.Unmarshal([]byte(gotCalls[0].body), &peerReq); err != nil || peerReq.Request.Endpoint != ep {
				t.Fatalf("peer request endpoint: %q err=%v, want %q", peerReq.Request.Endpoint, err, ep)
			}
			var ownerReq OwnerTerminal
			if err := json.Unmarshal([]byte(gotCalls[1].body), &ownerReq); err != nil || ownerReq.Endpoint != ep {
				t.Fatalf("owner request endpoint: %q err=%v, want %q", ownerReq.Endpoint, err, ep)
			}
		}

		// Matching endpoint through the peer relay wins without appending.
		sRight := settle(sealed1)
		sRight.Endpoint = "ep-a"
		if got := relayDoor.Settle(ctx, sRight); got.Status != Won || got.Charge != 55 || len(relayStore.appended) != 0 {
			t.Fatalf("relayed matching settle: %+v appended=%d", got, len(relayStore.appended))
		}

		// 2. When the peer also cannot reach the owner, a settle with Endpoint
		// answers Failed without appending; the same settle without Endpoint is
		// appended to the drain log.
		_, sealed2 := admit()
		peerMesh.refuse[ownerAddr] = true
		sWith := settle(sealed2)
		sWith.Endpoint = "ep-b"
		if got := relayDoor.Settle(ctx, sWith); got.Status != Failed || len(relayStore.appended) != 0 {
			t.Fatalf("peer-unreachable with Endpoint: %+v appended=%d, want Failed and 0", got, len(relayStore.appended))
		}
		sPlain := settle(sealed2)
		if got := relayDoor.Settle(ctx, sPlain); got.Status != Recorded || len(relayStore.appended) != 1 {
			t.Fatalf("peer-unreachable without Endpoint: %+v appended=%d, want Recorded and 1", got, len(relayStore.appended))
		}
	})
}

// TestSettleEndpointOverHTTPIsAStrictString checks that /v1/settle refuses an
// Endpoint whose raw token is not a strict JSON string (invalid UTF-8 or an
// unpaired surrogate, under any key the decoder takes for Endpoint) before
// anything reaches the owner, and passes a valid 129-character endpoint and a
// null one through.
func TestSettleEndpointOverHTTPIsAStrictString(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ev := &events{}
		stub := &fakeOwners{ev: ev, admitted: map[int64]OwnerAdmitted{}}
		stub.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
		door, err := New(Config{
			Enabled: everyWorkspace, Owners: stub, Store: &fakeStore{ev: ev}, Records: &fakeRecords{ev: ev},
			Members: fakeMembers{owners("owner-a", "door-a")}, Key: key,
			Shards: func(string) int64 { return 1 }, OwnerWait: time.Minute, PublishWait: time.Minute,
			Self: "door-a",
		})
		if err != nil {
			t.Fatal(err)
		}
		h := Handler(door, nil)
		sealed := sealedAt(t, "owner-a", "lease-1", "gwa-1")
		base := `{"Envelope":"` + sealed + `","Charge":55,"Full":"eyJmdWxsIjoicmVjb3JkIn0=","Money":"eyJjb3N0Ijo1NX0="`
		post := func(body string) int {
			t.Helper()
			req := httptest.NewRequest(http.MethodPost, "/v1/settle", strings.NewReader(body))
			req.Header.Set("Content-Type", "application/json")
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			return rec.Code
		}
		long := strings.Repeat("a", 128)
		for name, body := range map[string]string{
			"invalid byte":       base + `,"Endpoint":"` + long + "\xff" + `"}`,
			"unpaired surrogate": base + `,"Endpoint":"ep-\ud800"}`,
			"lower-case key":     base + `,"endpoint":"` + long + "\xff" + `"}`,
			"later duplicate":    base + `,"Endpoint":"ep-b","endpoint":"ep-\udc00"}`,
			"bad then null":      base + `,"Endpoint":"ep-\ud800","Endpoint":null}`,
			"bad then valid":     base + `,"Endpoint":"` + long + "\xff" + `","Endpoint":"ep-b"}`,
		} {
			if got := post(body); got != http.StatusBadRequest {
				t.Errorf("%s: status %d, want 400", name, got)
			}
		}
		if len(stub.terminals) != 0 {
			t.Fatalf("a refused body reached the owner: %+v", stub.terminals)
		}
		valid := long + "b"
		if got := post(base + `,"Endpoint":"` + valid + `"}`); got != http.StatusOK {
			t.Fatalf("129-character endpoint: status %d, want 200", got)
		}
		if got := post(base + `,"Endpoint":null}`); got != http.StatusOK {
			t.Fatalf("null endpoint: status %d, want 200", got)
		}
		if len(stub.terminals) != 2 || stub.terminals[0].Endpoint != valid || stub.terminals[1].Endpoint != "" {
			t.Fatalf("owner saw %+v, want the 129-character endpoint unchanged, then none", stub.terminals)
		}
	})
}
