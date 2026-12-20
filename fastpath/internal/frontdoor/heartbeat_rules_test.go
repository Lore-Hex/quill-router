package frontdoor

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// TestHeartbeatHoldAnswersAcrossAllPaths checks Tell, Check and Hold across
// in-process calls, direct HTTP and peer relay for every heartbeat status.
func TestHeartbeatHoldAnswersAcrossAllPaths(t *testing.T) {
	for _, path := range []string{"in_process", "http", "peer_relay"} {
		t.Run(path, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				ctx := context.Background()
				lf := newLocalWith(t, func(c *owner.Config) {
					c.RecordFullHeartbeat = true
				})
				mesh := &meshTransport{handlers: map[string]http.Handler{}}
				client := &http.Client{Transport: mesh}
				ownerAddr := "node-a"
				var ownersImpl Owners
				var peersImpl Peers
				members := []string{"door-a"}
				switch path {
				case "in_process":
					ownersImpl = Direct{ownerAddr: lf.local}
					members = append(members, ownerAddr)
				case "http":
					mesh.handlers[ownerAddr] = Handler(nil, lf.local)
					ownersImpl = HTTPOwners{Client: client, Scheme: "http"}
					members = append(members, ownerAddr)
				case "peer_relay":
					mesh.handlers[ownerAddr] = Handler(nil, lf.local)
					peerDoor, err := New(Config{
						Enabled:     everyWorkspace,
						Owners:      HTTPOwners{Client: client, Scheme: "http"},
						Store:       &fakeStore{ev: &events{}},
						Records:     &fakeRecords{ev: &events{}},
						Members:     fakeMembers{owners(ownerAddr)},
						Key:         key,
						Shards:      func(string) int64 { return 1 },
						OwnerWait:   time.Second,
						PublishWait: time.Second,
					})
					if err != nil {
						t.Fatal(err)
					}
					mesh.handlers["peer-a"] = Handler(peerDoor, nil)
					cutOff := &http.Client{Transport: &meshTransport{handlers: mesh.handlers, refuse: map[string]bool{ownerAddr: true}}}
					ownersImpl = HTTPOwners{Client: cutOff, Scheme: "http"}
					peersImpl = HTTPPeers{Client: client, Scheme: "http"}
					members = append(members, ownerAddr, "peer-a")
				}
				door, err := New(Config{
					Enabled:     everyWorkspace,
					Owners:      ownersImpl,
					Store:       &fakeStore{ev: &events{}},
					Records:     &fakeRecords{ev: &events{}},
					Members:     fakeMembers{owners(members...)},
					Key:         key,
					Shards:      func(string) int64 { return 1 },
					OwnerWait:   time.Second,
					PublishWait: time.Second,
					Self:        "door-a",
					Peers:       peersImpl,
					PeerWait:    time.Second,
				})
				if err != nil {
					t.Fatal(err)
				}
				mesh.handlers["door-a"] = Handler(door, nil)
				gw := Gateway{Client: client, Base: "http://door-a"}

				ask := func(gw Gateway, hb HeartbeatOf) HeartbeatAnswer {
					t.Helper()
					ans, err := gw.Heartbeat(ctx, hb)
					if err != nil {
						t.Fatalf("gateway heartbeat: %v", err)
					}
					return ans
				}
				call := func(hb HeartbeatOf) HeartbeatAnswer {
					t.Helper()
					switch {
					case path == "in_process":
						return door.Heartbeat(ctx, hb)
					case path == "peer_relay" && hb.Check:
						// A check goes to the owner alone, so one put to the front
						// door that cannot reach it is unanswered.
						if ans := ask(gw, hb); ans.Status != Invalid && !reflect.DeepEqual(ans, HeartbeatAnswer{Status: Retry}) {
							t.Fatalf("a check whose owner is not reached: %+v", ans)
						}
						return ask(Gateway{Client: client, Base: "http://peer-a"}, hb)
					}
					return ask(gw, hb)
				}
				admit := func(stream bool) (string, Envelope) {
					t.Helper()
					_, e := lf.admit(t, OwnerAuthorize{Workspace: "ws-1", Shard: 0, Estimate: 100, Stream: stream, Boot: []byte("boot")})
					return sealedAt(t, ownerAddr, e.Lease, e.Auth), e
				}

				c1 := sampleCounts()
				c2 := c1
				c2.OutputTokens += 5
				cLow := c1
				cLow.ReasoningTokens--

				sealed, env := admit(true)

				// First heartbeat not seq 1 -> rejected with endpoint_mismatch, Before: 0.
				for _, tc := range []struct {
					name        string
					tell, check bool
				}{{"tell", true, false}, {"check", false, true}} {
					got := call(HeartbeatOf{
						Envelope: sealed, GatewaySeq: 2, Hash: digestOf([]byte("b2")), Usage: 7, Running: 0,
						Counts: c1.Clone(), Endpoint: "ep-1", Tell: tc.tell, Check: tc.check,
					})
					want := HeartbeatAnswer{Status: Rejected, Hold: &HeartbeatHold{Before: 0, Rule: owner.RuleEndpointMismatch}}
					if !reflect.DeepEqual(got, want) {
						t.Fatalf("first seq 2 (%s): got %+v, want %+v", tc.name, got, want)
					}
				}

				// Non-rule refusal (missing basis on seq 1) -> rejected with Hold{Before: 0} and no Rule.
				got := call(HeartbeatOf{
					Envelope: sealed, GatewaySeq: 1, Hash: digestOf([]byte("h1")), Usage: 7, Running: 12,
					Counts: c1.Clone(), Endpoint: "ep-1", Tell: true,
				})
				if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Rejected, Hold: &HeartbeatHold{Before: 0}}) {
					t.Fatalf("missing basis: got %+v", got)
				}

				// Accepted check on fresh hold -> accepted with zero deadline and Hold{Before: 0}.
				got = call(HeartbeatOf{
					Envelope: sealed, GatewaySeq: 1, Hash: digestOf([]byte("h1")), Usage: 7, Running: 0,
					Counts: c1.Clone(), Endpoint: "ep-1", Check: true,
				})
				if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Accepted, Hold: &HeartbeatHold{Before: 0}}) {
					t.Fatalf("fresh check: got %+v", got)
				}

				// Accepted seq 1 with Tell -> accepted with deadline, Before: 0, Counts, Endpoint.
				hb1 := call(HeartbeatOf{
					Envelope: sealed, GatewaySeq: 1, Hash: digestOf([]byte("h1")), Usage: 7, Running: 12,
					Basis: []byte("terms"), Counts: c1.Clone(), Endpoint: "ep-1", Tell: true,
				})
				want1 := HeartbeatAnswer{
					Status:   Accepted,
					Deadline: start.Add(30 * time.Second),
					Hold:     &HeartbeatHold{Before: 0, Counts: c1.Clone(), Endpoint: "ep-1"},
				}
				if !reflect.DeepEqual(hb1, want1) {
					t.Fatalf("seq 1: got %+v, want %+v", hb1, want1)
				}

				// Accepted replay with Tell -> same deadline, Before: 1, Counts, Endpoint.
				got = call(HeartbeatOf{
					Envelope: sealed, GatewaySeq: 1, Hash: digestOf([]byte("h1")), Usage: 7, Running: 12,
					Counts: c1.Clone(), Endpoint: "ep-1", Tell: true,
				})
				wantReplay := HeartbeatAnswer{
					Status:   Accepted,
					Deadline: hb1.Deadline,
					Hold:     &HeartbeatHold{Before: 1, Counts: c1.Clone(), Endpoint: "ep-1"},
				}
				if !reflect.DeepEqual(got, wantReplay) {
					t.Fatalf("replay: got %+v, want %+v", got, wantReplay)
				}

				// Accepted check on seq 2 (with and without Tell) -> accepted with zero deadline, Before: 1, no Counts/Endpoint.
				for _, tell := range []bool{false, true} {
					got = call(HeartbeatOf{
						Envelope: sealed, GatewaySeq: 2, Hash: digestOf([]byte("h2")), Usage: 12, Running: 0,
						EchoGranted: true, Counts: c2.Clone(), Endpoint: "ep-1", Tell: tell, Check: true,
					})
					if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Accepted, Hold: &HeartbeatHold{Before: 1}}) {
						t.Fatalf("check seq 2 tell=%v: got %+v", tell, got)
					}
				}

				// Stale (same seq diff hash), endpoint mismatch, usage regression -> Tell and Check.
				for _, tc := range []struct {
					name   string
					hb     HeartbeatOf
					status Status
					rule   string
				}{
					{"stale_seq", HeartbeatOf{Envelope: sealed, GatewaySeq: 1, Hash: digestOf([]byte("other")), Usage: 7, Running: 0, Counts: c1.Clone(), Endpoint: "ep-1"}, Stale, owner.RuleStaleSeq},
					{"endpoint_mismatch", HeartbeatOf{Envelope: sealed, GatewaySeq: 2, Hash: digestOf([]byte("h2")), Usage: 12, Running: 0, EchoGranted: true, Counts: c2.Clone(), Endpoint: "ep-2"}, Rejected, owner.RuleEndpointMismatch},
					{"usage_regression", HeartbeatOf{Envelope: sealed, GatewaySeq: 2, Hash: digestOf([]byte("h2")), Usage: 7, Running: 0, EchoGranted: true, Counts: cLow.Clone(), Endpoint: "ep-1"}, Rejected, owner.RuleUsageRegression},
				} {
					for _, check := range []bool{false, true} {
						req := tc.hb
						req.Tell, req.Check = !check, check
						got := call(req)
						want := HeartbeatAnswer{Status: tc.status, Hold: &HeartbeatHold{Before: 1, Rule: tc.rule}}
						if !reflect.DeepEqual(got, want) {
							t.Fatalf("%s check=%v: got %+v, want %+v", tc.name, check, got, want)
						}
					}
				}

				// Non-rule refusals on open hold with Tell: charge above hold and short hash.
				for _, tc := range []struct {
					name string
					hb   HeartbeatOf
				}{
					{"charge_above_hold", HeartbeatOf{Envelope: sealed, GatewaySeq: 2, Hash: digestOf([]byte("h2")), Usage: 12, Running: 101, EchoGranted: true, Counts: c2.Clone(), Endpoint: "ep-1", Tell: true}},
					{"short_hash", HeartbeatOf{Envelope: sealed, GatewaySeq: 2, Hash: []byte("short"), Usage: 12, Running: 12, EchoGranted: true, Counts: c2.Clone(), Endpoint: "ep-1", Tell: true}},
				} {
					got := call(tc.hb)
					want := HeartbeatAnswer{Status: Rejected, Hold: &HeartbeatHold{Before: 1}}
					if !reflect.DeepEqual(got, want) {
						t.Fatalf("non-rule %s: got %+v, want %+v", tc.name, got, want)
					}
				}

				// Accepted heartbeat without counts/endpoint and with all-zero counts.
				noCountsSealed, _ := admit(true)
				got = call(HeartbeatOf{
					Envelope: noCountsSealed, GatewaySeq: 1, Hash: digestOf([]byte("nc1")), Usage: 5, Running: 5,
					Basis: []byte("terms"), Tell: true,
				})
				if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Accepted, Deadline: start.Add(30 * time.Second), Hold: &HeartbeatHold{Before: 0}}) {
					t.Fatalf("no counts accepted: got %+v", got)
				}
				zeroSealed, _ := admit(true)
				zeroC := record.Counts{}
				got = call(HeartbeatOf{
					Envelope: zeroSealed, GatewaySeq: 1, Hash: digestOf([]byte("z1")), Usage: 0, Running: 0,
					Basis: []byte("terms"), Counts: zeroC.Clone(), Endpoint: "ep-zero", Tell: true,
				})
				if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Accepted, Deadline: start.Add(30 * time.Second), Hold: &HeartbeatHold{Before: 0, Counts: zeroC.Clone(), Endpoint: "ep-zero"}}) {
					t.Fatalf("zero counts accepted: got %+v", got)
				}

				// Non-stream open hold -> rejected with Hold{Before: 0} and no Rule.
				plainSealed, _ := admit(false)
				got = call(HeartbeatOf{
					Envelope: plainSealed, GatewaySeq: 1, Hash: digestOf([]byte("p1")), Usage: 1, Running: 0,
					Check: true,
				})
				if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Rejected, Hold: &HeartbeatHold{Before: 0}}) {
					t.Fatalf("non-stream check: got %+v", got)
				}

				// Unknown hold -> rejected with NO Hold.
				unknownSealed := sealedAt(t, ownerAddr, env.Lease, "gwa-missing")
				for _, check := range []bool{false, true} {
					got := call(HeartbeatOf{
						Envelope: unknownSealed, GatewaySeq: 1, Hash: digestOf([]byte("u")), Usage: 1, Running: 0,
						Basis: []byte("terms"), Tell: !check, Check: check,
					})
					if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Rejected}) {
						t.Fatalf("unknown hold check=%v: got %+v", check, got)
					}
				}

				// Invalid envelope and mismatched Row -> invalid with NO Hold.
				for _, check := range []bool{false, true} {
					got := call(HeartbeatOf{
						Envelope: "bad-envelope", GatewaySeq: 1, Hash: digestOf([]byte("x")), Usage: 1, Running: 0,
						Tell: !check, Check: check,
					})
					if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Invalid}) {
						t.Fatalf("invalid envelope check=%v: got %+v", check, got)
					}
					got = call(HeartbeatOf{
						Envelope: sealed, Row: &RowOf{Admission: "wrong", Lease: env.Lease, EndOfLife: env.EndOfLife},
						GatewaySeq: 1, Hash: digestOf([]byte("x")), Usage: 1, Running: 0,
						Tell: !check, Check: check,
					})
					if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Invalid}) {
						t.Fatalf("invalid row check=%v: got %+v", check, got)
					}
				}

				// DeadlinePassed -> NO Hold.
				dlSealed, _ := admit(true)
				dl1 := call(HeartbeatOf{
					Envelope: dlSealed, GatewaySeq: 1, Hash: digestOf([]byte("dl1")), Usage: 1, Running: 1,
					Basis: []byte("terms"), Tell: true,
				})
				if dl1.Status != Accepted {
					t.Fatalf("dl1: %+v", dl1)
				}
				hold := make(chan struct{})
				lf.log.mu.Lock()
				lf.log.hold = hold
				lf.log.mu.Unlock()
				done := make(chan HeartbeatAnswer, 1)
				go func() {
					done <- call(HeartbeatOf{
						Envelope: dlSealed, GatewaySeq: 2, Hash: digestOf([]byte("dl2")), Usage: 2, Running: 2,
						Echoed: dl1.Deadline, Tell: true,
					})
				}()
				synctest.Wait()
				// Advance past echoed deadline (30s) while staying before cutoff (58s), then ack.
				lf.clock.advance(35 * time.Second)
				lf.log.mu.Lock()
				lf.log.hold = nil
				lf.log.mu.Unlock()
				close(hold)
				if got := <-done; !reflect.DeepEqual(got, HeartbeatAnswer{Status: DeadlinePassed}) {
					t.Fatalf("deadline_passed: got %+v", got)
				}

				// Decided -> NO Hold.
				if got := lf.local.Terminal(ctx, OwnerTerminal{Lease: env.Lease, Auth: env.Auth, Kind: record.Refund}); got.Status != Won {
					t.Fatalf("refund: %+v", got)
				}
				for _, check := range []bool{false, true} {
					got := call(HeartbeatOf{
						Envelope: sealed, GatewaySeq: 2, Hash: digestOf([]byte("h2")), Usage: 12, Running: 0,
						Tell: !check, Check: check,
					})
					if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Decided}) {
						t.Fatalf("decided check=%v: got %+v", check, got)
					}
				}

				// Retry (past cutoff, and restarted owner without the lease) -> NO Hold.
				lf.clock.advance(time.Minute)
				for _, check := range []bool{false, true} {
					got := call(HeartbeatOf{
						Envelope: zeroSealed, GatewaySeq: 2, Hash: digestOf([]byte("z2")), Usage: 1, Running: 0,
						EchoGranted: true, Tell: !check, Check: check,
					})
					if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Retry}) {
						t.Fatalf("past cutoff retry check=%v: got %+v", check, got)
					}
				}
				// Restart: a fresh owner with a new epoch does not hold the old lease.
				restarted := newLocalWith(t, func(c *owner.Config) {
					c.Epoch = 2
					c.RecordFullHeartbeat = true
				})
				if path == "in_process" {
					door.cfg.Owners = Direct{ownerAddr: restarted.local}
				} else {
					mesh.handlers[ownerAddr] = Handler(nil, restarted.local)
				}
				for _, check := range []bool{false, true} {
					got := call(HeartbeatOf{
						Envelope: zeroSealed, GatewaySeq: 2, Hash: digestOf([]byte("z2")), Usage: 1, Running: 0,
						Tell: !check, Check: check,
					})
					if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Retry}) {
						t.Fatalf("after restart check=%v: got %+v", check, got)
					}
				}
				// Unreachable owner -> Retry with NO Hold.
				unreachableSealed := sealedAt(t, "node-gone", env.Lease, env.Auth)
				for _, check := range []bool{false, true} {
					got := call(HeartbeatOf{
						Envelope: unreachableSealed, GatewaySeq: 1, Hash: digestOf([]byte("u1")), Usage: 1, Running: 0,
						Tell: !check, Check: check,
					})
					if !reflect.DeepEqual(got, HeartbeatAnswer{Status: Retry}) {
						t.Fatalf("unreachable owner check=%v: got %+v", check, got)
					}
				}
			})
		})
	}
}

// A heartbeat's request to a front door and to an owner, and its answer, as they
// were before Tell, Check and Hold.
type (
	heartbeatOfBefore struct {
		Envelope    string
		Row         *RowOf `json:",omitempty"`
		GatewaySeq  int64
		Hash        []byte
		Usage       int64
		Running     int64
		Echoed      time.Time
		EchoGranted bool `json:",omitempty"`
		Basis       []byte
		Counts      *record.Counts `json:",omitempty"`
		Endpoint    string         `json:",omitempty"`
	}
	ownerHeartbeatBefore struct {
		Lease, Auth string
		GatewaySeq  int64
		Hash        []byte
		Usage       int64
		Running     int64
		Echoed      time.Time
		EchoGranted bool `json:",omitempty"`
		Basis       []byte
		Counts      *record.Counts `json:",omitempty"`
		Endpoint    string         `json:",omitempty"`
	}
	heartbeatAnswerBefore struct {
		Status   Status
		Deadline time.Time
	}
)

// wantBytesBefore holds that raw is to the letter what a release from before
// those members writes of what it reads there.
func wantBytesBefore(t *testing.T, raw string, into any) {
	t.Helper()
	dec := json.NewDecoder(strings.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(into); err != nil {
		t.Fatalf("%s as %T: %v", raw, into, err)
	}
	if want := mustJSON(t, into); strings.TrimSpace(raw) != string(want) {
		t.Fatalf("%T is sent as\n%s\nand was\n%s", into, raw, want)
	}
}

// TestHeartbeatWireUnchangedWithoutTellOrCheck verifies that requests and
// answers without Tell or Check emit exact legacy bytes, and that older nodes
// accept them and refuse requests carrying Tell or Check.
func TestHeartbeatWireUnchangedWithoutTellOrCheck(t *testing.T) {
	ctx := context.Background()

	// Older front door and owner (without Tell or Check in their schemas) accept
	// requests with neither set and refuse requests with either set.
	before := func(into, answer any) *httptest.Server {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			dec := json.NewDecoder(r.Body)
			dec.DisallowUnknownFields()
			if err := dec.Decode(into); err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(answer)
		}))
		t.Cleanup(srv.Close)
		return srv
	}
	var oldDoorReq heartbeatOfBefore
	var oldOwnerReq ownerHeartbeatBefore
	doorSrv := before(&oldDoorReq, HeartbeatAnswer{Status: Accepted, Deadline: start})
	ownerSrv := before(&oldOwnerReq, HeartbeatAnswer{Status: Accepted, Deadline: start})
	gw := Gateway{Client: doorSrv.Client(), Base: doorSrv.URL}
	httpOwners := HTTPOwners{Client: ownerSrv.Client(), Scheme: "http"}
	for _, tc := range []struct {
		name        string
		tell, check bool
		wantOK      bool
	}{
		{"neither", false, false, true},
		{"tell", true, false, false},
		{"check", false, true, false},
		{"both", true, true, false},
	} {
		got, err := gw.Heartbeat(ctx, HeartbeatOf{
			Envelope: "env", GatewaySeq: 1, Hash: digestOf([]byte("h1")), Usage: 1, Running: 0,
			Tell: tc.tell, Check: tc.check,
		})
		if ok := err == nil && got.Status == Accepted; ok != tc.wantOK {
			t.Fatalf("%s to old door: got %+v %v, want ok=%v", tc.name, got, err, tc.wantOK)
		}
		got, err = httpOwners.Heartbeat(ctx, ownerSrv.Listener.Addr().String(), OwnerHeartbeat{
			Lease: "l", Auth: "a", GatewaySeq: 1, Hash: digestOf([]byte("h1")), Usage: 1, Running: 0,
			Tell: tc.tell, Check: tc.check,
		})
		if ok := err == nil && got.Status == Accepted; ok != tc.wantOK {
			t.Fatalf("%s to old owner: got %+v %v, want ok=%v", tc.name, got, err, tc.wantOK)
		}
	}

	// End-to-end HTTP capture: when neither Tell nor Check is set, no response
	// carries Hold; when Tell or Check is set, Before:0 is always serialized and
	// Counts/Endpoint appear only on accepted non-check heartbeats.
	bubble.Test(t, func(t *testing.T) {
		lf := newLocalWith(t, func(c *owner.Config) { c.RecordFullHeartbeat = true })
		mesh := &meshTransport{handlers: map[string]http.Handler{"node-a": Handler(nil, lf.local)}}
		client := &http.Client{Transport: mesh}
		door, err := New(Config{
			Enabled: everyWorkspace, Owners: HTTPOwners{Client: client, Scheme: "http"},
			Store: &fakeStore{ev: &events{}}, Records: &fakeRecords{ev: &events{}},
			Members: fakeMembers{owners("node-a")}, Key: key,
			Shards: func(string) int64 { return 1 }, OwnerWait: time.Second, PublishWait: time.Second,
		})
		if err != nil {
			t.Fatal(err)
		}
		mesh.handlers["door-a"] = Handler(door, nil)
		gw := Gateway{Client: client, Base: "http://door-a"}
		_, e := lf.admit(t, OwnerAuthorize{Workspace: "ws-1", Shard: 0, Estimate: 100, Stream: true, Boot: []byte("boot")})
		sealed := sealedAt(t, "node-a", e.Lease, e.Auth)
		c1 := sampleCounts()

		// Without Tell or Check, every request and answer is what it was before them.
		mesh.take()
		if ans, err := gw.Heartbeat(ctx, HeartbeatOf{
			Envelope: sealed, GatewaySeq: 2, Hash: digestOf([]byte("b2")), Usage: 7, Running: 12,
			Basis: []byte("terms"), Counts: c1.Clone(), Endpoint: "ep-1",
		}); err != nil || ans.Status != Rejected {
			t.Fatalf("plain rejected: %+v %v", ans, err)
		}
		if ans, err := gw.Heartbeat(ctx, HeartbeatOf{
			Envelope: sealed, GatewaySeq: 1, Hash: digestOf([]byte("h1")), Usage: 7, Running: 12,
			Basis: []byte("terms"), Counts: c1.Clone(), Endpoint: "ep-1",
		}); err != nil || ans.Status != Accepted {
			t.Fatalf("plain accepted: %+v %v", ans, err)
		}
		if ans, err := gw.Heartbeat(ctx, HeartbeatOf{
			Envelope: sealed, GatewaySeq: 1, Hash: digestOf([]byte("diff")), Usage: 7, Running: 12,
			Counts: c1.Clone(), Endpoint: "ep-1",
		}); err != nil || ans.Status != Stale {
			t.Fatalf("plain stale: %+v %v", ans, err)
		}
		sent := mesh.take()
		if len(sent) != 6 {
			t.Fatalf("three heartbeats made %d calls", len(sent))
		}
		for _, rec := range sent {
			if rec.Path == "/v1/heartbeat" {
				wantBytesBefore(t, rec.Request, &heartbeatOfBefore{})
			} else {
				wantBytesBefore(t, rec.Request, &ownerHeartbeatBefore{})
			}
			wantBytesBefore(t, rec.Response, &heartbeatAnswerBefore{})
		}

		// With Tell on seq 1 of a fresh hold: Before:0 is present with Counts and Endpoint.
		_, e2 := lf.admit(t, OwnerAuthorize{Workspace: "ws-1", Shard: 0, Estimate: 100, Stream: true, Boot: []byte("boot")})
		sealed2 := sealedAt(t, "node-a", e2.Lease, e2.Auth)
		mesh.take()
		if ans, err := gw.Heartbeat(ctx, HeartbeatOf{
			Envelope: sealed2, GatewaySeq: 1, Hash: digestOf([]byte("h1")), Usage: 7, Running: 12,
			Basis: []byte("terms"), Counts: c1.Clone(), Endpoint: "ep-1", Tell: true,
		}); err != nil || ans.Status != Accepted {
			t.Fatalf("tell seq 1: %+v %v", ans, err)
		}
		for _, rec := range mesh.take() {
			if !bytes.Contains([]byte(rec.Response), []byte(`"Hold":{"Before":0,"Counts":{`)) ||
				!bytes.Contains([]byte(rec.Response), []byte(`"Endpoint":"ep-1"}`)) ||
				bytes.Contains([]byte(rec.Response), []byte(`"Rule"`)) {
				t.Fatalf("tell seq 1 %s response: %s", rec.Path, rec.Response)
			}
		}

		// With Check on seq 2: Before:1 is present, and Rule/Counts/Endpoint are absent.
		mesh.take()
		if ans, err := gw.Heartbeat(ctx, HeartbeatOf{
			Envelope: sealed2, GatewaySeq: 2, Hash: digestOf([]byte("h2")), Usage: 7, Running: 0,
			Counts: c1.Clone(), Endpoint: "ep-1", Check: true,
		}); err != nil || ans.Status != Accepted {
			t.Fatalf("check seq 2: %+v %v", ans, err)
		}
		for _, rec := range mesh.take() {
			if !bytes.Contains([]byte(rec.Response), []byte(`"Hold":{"Before":1}`)) {
				t.Fatalf("check seq 2 %s response: %s", rec.Path, rec.Response)
			}
		}
	})
}

// Tell and Check are read as strictly as the rest of a heartbeat, on all three of
// its routes.
func TestTellAndCheckAreReadStrictly(t *testing.T) {
	var calls atomic.Int64
	mux := http.NewServeMux()
	mux.HandleFunc("POST /owner/heartbeat", serve(func(context.Context, OwnerHeartbeat) (HeartbeatAnswer, error) {
		calls.Add(1)
		return HeartbeatAnswer{Status: Accepted, Deadline: start.Add(time.Minute)}, nil
	}))
	ownerSrv := httptest.NewServer(mux)
	t.Cleanup(ownerSrv.Close)
	ownerAddr := ownerSrv.Listener.Addr().String()
	door, err := New(Config{
		Enabled: everyWorkspace, Owners: HTTPOwners{Client: ownerSrv.Client(), Scheme: "http"},
		Store: &fakeStore{ev: &events{}}, Records: &fakeRecords{ev: &events{}},
		Members: fakeMembers{owners(ownerAddr)}, Key: key,
		Shards: func(string) int64 { return 1 }, OwnerWait: time.Minute, PublishWait: time.Minute,
	})
	if err != nil {
		t.Fatal(err)
	}
	doorSrv := httptest.NewServer(Handler(door, nil))
	t.Cleanup(doorSrv.Close)

	fields := jsonObj{
		{"GatewaySeq", "1"},
		{"Hash", mustJSON(t, digestOf([]byte("h1")))},
		{"Usage", "7"},
		{"Running", "0"},
		{"Counts", string(sampleCountsObj().bytes())},
		{"Endpoint", `"ep-1"`},
	}
	owned := append(jsonObj{{"Lease", `"lease-1"`}, {"Auth", `"gwa-1"`}}, fields...)
	routes := map[string]func(func(jsonObj) jsonObj) []byte{
		doorSrv.URL + "/v1/heartbeat": func(ch func(jsonObj) jsonObj) []byte {
			sealed := mustJSON(t, sealedAt(t, ownerAddr, "lease-1", "gwa-1"))
			return ch(append(jsonObj{{"Envelope", sealed}}, fields...)).bytes()
		},
		doorSrv.URL + "/peer/heartbeat": func(ch func(jsonObj) jsonObj) []byte {
			return jsonObj{{"Owner", mustJSON(t, ownerAddr)}, {"Request", string(ch(owned).bytes())}}.bytes()
		},
		ownerSrv.URL + "/owner/heartbeat": func(ch func(jsonObj) jsonObj) []byte { return ch(owned).bytes() },
	}
	for url, body := range routes {
		for _, tc := range []struct {
			name   string
			change func(jsonObj) jsonObj
			want   int
		}{
			{"tell true", func(o jsonObj) jsonObj { return o.set("Tell", "true") }, http.StatusOK},
			{"check true", func(o jsonObj) jsonObj { return o.set("Check", "true") }, http.StatusOK},
			{"tell null", func(o jsonObj) jsonObj { return o.set("Tell", "null") }, http.StatusBadRequest},
			{"check null", func(o jsonObj) jsonObj { return o.set("Check", "null") }, http.StatusBadRequest},
			{"tell wrong case", func(o jsonObj) jsonObj { return o.set("tell", "true") }, http.StatusBadRequest},
			{"check wrong case", func(o jsonObj) jsonObj { return o.set("check", "true") }, http.StatusBadRequest},
			{"check unicode fold", func(o jsonObj) jsonObj { return o.set(`Chec\u212a`, "true") }, http.StatusBadRequest},
			{"duplicate tell", func(o jsonObj) jsonObj { return o.add("Tell", "true").add("Tell", "true") }, http.StatusBadRequest},
			{"duplicate check", func(o jsonObj) jsonObj { return o.add("Check", "true").add("Check", "false") }, http.StatusBadRequest},
			{"tell non-bool", func(o jsonObj) jsonObj { return o.set("Tell", "1") }, http.StatusBadRequest},
			{"check non-bool", func(o jsonObj) jsonObj { return o.set("Check", `"true"`) }, http.StatusBadRequest},
			{"unknown member", func(o jsonObj) jsonObj { return o.set("Extra", "true") }, http.StatusBadRequest},
		} {
			before := calls.Load()
			resp, err := http.Post(url, "application/json", bytes.NewReader(body(tc.change)))
			if err != nil {
				t.Fatal(err)
			}
			resp.Body.Close()
			if resp.StatusCode != tc.want || (calls.Load() != before) != (tc.want == http.StatusOK) {
				t.Errorf("%s: %s: HTTP %d, want %d; %d calls", url, tc.name, resp.StatusCode, tc.want, calls.Load()-before)
			}
		}
	}
}
