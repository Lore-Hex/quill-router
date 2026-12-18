package frontdoor

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

type frontdoorBaseline struct {
	Source string                    `json:"source"`
	Flows  map[string][]recordedHTTP `json:"flows"`
}

type recordedHTTP struct {
	Host     string `json:"host"`
	Path     string `json:"path"`
	Request  string `json:"request"`
	Status   int    `json:"status"`
	Response string `json:"response"`
}

type meshTransport struct {
	mu       sync.Mutex
	handlers map[string]http.Handler
	refuse   map[string]bool
	log      []recordedHTTP
}

func (m *meshTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.URL.Scheme != "http" {
		return nil, fmt.Errorf("unexpected scheme %q", req.URL.Scheme)
	}
	if m.refuse[req.URL.Host] {
		return nil, fmt.Errorf("%s unreachable", req.URL.Host)
	}
	h := m.handlers[req.URL.Host]
	if h == nil {
		return nil, fmt.Errorf("unknown host %s", req.URL.Host)
	}
	var reqBody []byte
	if req.Body != nil {
		var err error
		reqBody, err = io.ReadAll(req.Body)
		if err != nil {
			return nil, err
		}
		req.Body.Close()
	}
	clone := req.Clone(req.Context())
	clone.Body = io.NopCloser(bytes.NewReader(reqBody))
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, clone)
	resp := rec.Result()
	respBody, err := io.ReadAll(resp.Body)
	resp.Body.Close()
	if err != nil {
		return nil, err
	}
	resp.Body = io.NopCloser(bytes.NewReader(respBody))
	m.mu.Lock()
	m.log = append(m.log, recordedHTTP{
		Host:     req.URL.Host,
		Path:     req.URL.Path,
		Request:  string(reqBody),
		Status:   resp.StatusCode,
		Response: string(respBody),
	})
	m.mu.Unlock()
	return resp, nil
}

func (m *meshTransport) take() []recordedHTTP {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := append([]recordedHTTP(nil), m.log...)
	m.log = nil
	return out
}

func captureLegacyWire(t *testing.T) map[string][]recordedHTTP {
	t.Helper()
	ctx := context.Background()
	ev := &events{}
	stub := &fakeOwners{ev: ev, admitted: map[int64]OwnerAdmitted{}}
	st := &fakeStore{ev: ev}
	recs := &fakeRecords{ev: ev}

	ownerMux := http.NewServeMux()
	ownerMux.HandleFunc("POST /owner/authorize", serve(func(ctx context.Context, req OwnerAuthorize) (OwnerAdmitted, error) {
		return stub.Authorize(ctx, "owner-a", req)
	}))
	ownerMux.HandleFunc("POST /owner/heartbeat", serve(func(ctx context.Context, req OwnerHeartbeat) (HeartbeatAnswer, error) {
		return stub.Heartbeat(ctx, "owner-a", req)
	}))
	ownerMux.HandleFunc("POST /owner/terminal", serve(func(ctx context.Context, req OwnerTerminal) (OwnerTerminalAnswer, error) {
		return stub.Terminal(ctx, "owner-a", req)
	}))

	mesh := &meshTransport{
		handlers: map[string]http.Handler{"owner-a": ownerMux},
		refuse:   map[string]bool{},
	}
	directClient := &http.Client{Transport: mesh}
	peerCfg := Config{
		Enabled:     everyWorkspace,
		Owners:      HTTPOwners{Client: directClient, Scheme: "http"},
		Store:       st,
		Records:     recs,
		Members:     fakeMembers{owners("owner-a", "peer-a", "door-a")},
		Key:         key,
		Shards:      func(string) int64 { return 1 },
		OwnerWait:   time.Second,
		PublishWait: time.Second,
		Self:        "peer-a",
	}
	doorCfg := peerCfg
	doorCfg.Self = "door-a"
	doorCfg.Members = fakeMembers{owners("owner-a")}
	doorCfg.Peers = HTTPPeers{Client: directClient, Scheme: "http"}
	doorCfg.PeerWait = time.Second
	peerDoor, err := New(peerCfg)
	if err != nil {
		t.Fatal(err)
	}
	door, err := New(doorCfg)
	if err != nil {
		t.Fatal(err)
	}
	mesh.handlers["peer-a"] = Handler(peerDoor, nil)
	mesh.handlers["door-a"] = Handler(door, nil)

	gw := Gateway{Client: directClient, Base: "http://door-a"}
	sealed := sealedAt(t, "owner-a", "lease-1", "gwa-1")
	h1 := digestOf([]byte("h1"))
	h2 := digestOf([]byte("h2"))
	deadline := start.Add(30 * time.Second)
	echoed := start.Add(15 * time.Second)

	flows := map[string][]recordedHTTP{}
	recordFlow := func(name string, fn func()) {
		t.Helper()
		mesh.take()
		fn()
		flows[name] = mesh.take()
	}

	stub.admitted[0] = OwnerAdmitted{Status: Admitted, Envelope: sealed, EndOfLife: start.Add(time.Hour)}
	recordFlow("authorize_plain", func() {
		if got, err := gw.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "req-1", Estimate: 40,
			Boot: []byte("boot")}); err != nil || got.Status != Admitted {
			t.Fatalf("authorize_plain: %+v %v", got, err)
		}
	})
	recordFlow("authorize_stream_options", func() {
		if got, err := gw.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "req-2", Estimate: 40,
			Stream: true, Boot: []byte("boot"), OpenHeartbeat: true, Ceiling: 90}); err != nil || got.Status != Admitted {
			t.Fatalf("authorize_stream_options: %+v %v", got, err)
		}
	})
	stub.admitted[0] = OwnerAdmitted{Status: Busy}
	recordFlow("authorize_busy", func() {
		if got, err := gw.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "req-3", Estimate: 40,
			Boot: []byte("boot")}); err != nil || got.Status != Busy {
			t.Fatalf("authorize_busy: %+v %v", got, err)
		}
	})

	stub.heartbeat = HeartbeatAnswer{Status: Accepted, Deadline: deadline}
	recordFlow("heartbeat_seq1", func() {
		if got, err := gw.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 1, Hash: h1, Usage: 10,
			Running: 20, Basis: []byte("terms")}); err != nil || got.Status != Accepted {
			t.Fatalf("heartbeat_seq1: %+v %v", got, err)
		}
	})
	recordFlow("heartbeat_seq2_echoed", func() {
		if got, err := gw.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 2, Hash: h2, Usage: 25,
			Running: 31, Echoed: echoed}); err != nil || got.Status != Accepted {
			t.Fatalf("heartbeat_seq2_echoed: %+v %v", got, err)
		}
	})
	recordFlow("heartbeat_seq2_echo_granted", func() {
		if got, err := gw.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 2, Hash: h2, Usage: 25,
			Running: 31, EchoGranted: true}); err != nil || got.Status != Accepted {
			t.Fatalf("heartbeat_seq2_echo_granted: %+v %v", got, err)
		}
	})
	stub.heartbeat = HeartbeatAnswer{Status: Rejected}
	recordFlow("heartbeat_seq2_nil_hash", func() {
		if got, err := gw.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 2, Usage: 25,
			Running: 31, EchoGranted: true}); err != nil || got.Status != Rejected {
			t.Fatalf("heartbeat_seq2_nil_hash: %+v %v", got, err)
		}
	})

	// Set up peer relay path: door-a cannot reach owner-a directly and relays through peer-a.
	relayMesh := &meshTransport{
		handlers: mesh.handlers,
		refuse:   map[string]bool{"owner-a": true},
	}
	door.cfg.Members = fakeMembers{owners("owner-a", "peer-a", "door-a")}
	door.cfg.Owners = HTTPOwners{Client: &http.Client{Transport: relayMesh}, Scheme: "http"}
	stub.heartbeat = HeartbeatAnswer{Status: Accepted, Deadline: deadline}
	recordFlow("heartbeat_relay", func() {
		if got, err := gw.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 2, Hash: h2, Usage: 25,
			Running: 31, EchoGranted: true}); err != nil || got.Status != Accepted {
			t.Fatalf("heartbeat_relay: %+v %v", got, err)
		}
	})
	stub.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}
	recordFlow("terminal_relay_won_settle", func() {
		if got, err := gw.Settle(ctx, settle(sealed)); err != nil || got.Status != Won {
			t.Fatalf("terminal_relay_won_settle: %+v %v", got, err)
		}
	})
	stub.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31}
	recordFlow("terminal_relay_won_reap", func() {
		if got, err := gw.Settle(ctx, settle(sealed)); err != nil || got.Status != Won {
			t.Fatalf("terminal_relay_won_reap: %+v %v", got, err)
		}
	})
	stub.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Reap, Charge: 0}
	recordFlow("terminal_relay_won_reap_zero", func() {
		if got, err := gw.Settle(ctx, settle(sealed)); err != nil || got.Status != Won {
			t.Fatalf("terminal_relay_won_reap_zero: %+v %v", got, err)
		}
	})

	// Restore direct owner-a path for door-a.
	door.cfg.Owners = HTTPOwners{Client: directClient, Scheme: "http"}
	for _, tc := range []struct {
		name string
		ans  OwnerTerminalAnswer
		want Status
	}{
		{"settle_won_settle", OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}, Won},
		{"settle_won_reap", OwnerTerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31}, Won},
		{"settle_won_reap_zero", OwnerTerminalAnswer{Status: Won, Kind: record.Reap, Charge: 0}, Won},
		{"settle_recorded", OwnerTerminalAnswer{Status: Recorded}, Recorded},
		{"settle_past_cutoff_appended", OwnerTerminalAnswer{Status: PastCutoff}, Recorded},
		{"settle_failed", OwnerTerminalAnswer{Status: Failed}, Failed},
	} {
		stub.terminal = tc.ans
		recordFlow(tc.name, func() {
			if got, err := gw.Settle(ctx, settle(sealed)); err != nil || got.Status != tc.want {
				t.Fatalf("%s: %+v %v", tc.name, got, err)
			}
		})
	}
	recordFlow("settle_invalid", func() {
		if got, err := gw.Settle(ctx, SettleOf{Envelope: "bad"}); err != nil || got.Status != Invalid {
			t.Fatalf("settle_invalid: %+v %v", got, err)
		}
	})
	for _, tc := range []struct {
		name string
		ans  OwnerTerminalAnswer
	}{
		{"refund_won_refund", OwnerTerminalAnswer{Status: Won, Kind: record.Refund}},
		{"refund_won_reap", OwnerTerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31}},
	} {
		stub.terminal = tc.ans
		recordFlow(tc.name, func() {
			if got, err := gw.Refund(ctx, RefundOf{Envelope: sealed, Money: []byte(`{"cost":0}`)}); err != nil || got.Status != Won {
				t.Fatalf("%s: %+v %v", tc.name, got, err)
			}
		})
	}

	stub.terminal = OwnerTerminalAnswer{Status: PastCutoff}
	st.refuse = true
	for _, tc := range []struct {
		name string
		disp store.Disposition
	}{
		{"settle_refused_reaped_snapshot", store.Disposition{Outcome: "reaped_snapshot", Cost: spanner.NullInt64{Int64: 31, Valid: true}, From: "winner"}},
		{"settle_refused_reaped_snapshot_zero", store.Disposition{Outcome: "reaped_snapshot", Cost: spanner.NullInt64{Int64: 0, Valid: true}, From: "winner"}},
		{"settle_refused_reaped_snapshot_unknown", store.Disposition{Outcome: "reaped_snapshot", From: "record"}},
		{"settle_refused_settled_unknown", store.Disposition{Outcome: "settled", From: "record"}},
		{"settle_refused_pending", store.Disposition{Outcome: "pending", From: "nowhere"}},
	} {
		st.disposition = tc.disp
		recordFlow(tc.name, func() {
			if got, err := gw.Settle(ctx, settle(sealed)); err != nil || got.Status != Settled {
				t.Fatalf("%s: %+v %v", tc.name, got, err)
			}
		})
	}

	for _, tc := range []struct {
		name string
		disp store.Disposition
		fail bool
		want Status
	}{
		{"disposition_reaped_snapshot", store.Disposition{Outcome: "reaped_snapshot", Cost: spanner.NullInt64{Int64: 31, Valid: true}, From: "winner"}, false, Settled},
		{"disposition_reaped_snapshot_zero", store.Disposition{Outcome: "reaped_snapshot", Cost: spanner.NullInt64{Int64: 0, Valid: true}, From: "winner"}, false, Settled},
		{"disposition_reaped_snapshot_unknown", store.Disposition{Outcome: "reaped_snapshot", From: "record"}, false, Settled},
		{"disposition_settled_unknown", store.Disposition{Outcome: "settled", From: "record"}, false, Settled},
		{"disposition_released", store.Disposition{Outcome: "released", Cost: spanner.NullInt64{Valid: true}, From: "closed"}, false, Settled},
		{"disposition_pending", store.Disposition{Outcome: "pending", From: "nowhere"}, false, Pending},
		{"disposition_failed", store.Disposition{}, true, Failed},
	} {
		st.disposition = tc.disp
		st.failDisp = tc.fail
		recordFlow(tc.name, func() {
			if got, err := gw.Disposition(ctx, DispositionOf{Envelope: sealed}); err != nil || got.Status != tc.want {
				t.Fatalf("%s: %+v %v", tc.name, got, err)
			}
		})
	}
	st.failDisp = false
	recordFlow("disposition_invalid", func() {
		if got, err := gw.Disposition(ctx, DispositionOf{Envelope: "bad"}); err != nil || got.Status != Invalid {
			t.Fatalf("disposition_invalid: %+v %v", got, err)
		}
	})

	return flows
}

// TestTheWireIsAsItWasWithTheSwitchOff: with no counts sent and
// AnswerReapSnapshot off, every request, relay and answer has the bytes it had
// before the fields existed, captured from that code.
func TestTheWireIsAsItWasWithTheSwitchOff(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("testdata", "baseline_frontdoor_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var want frontdoorBaseline
	if err := json.Unmarshal(raw, &want); err != nil {
		t.Fatal(err)
	}
	got := captureLegacyWire(t)
	if len(want.Flows) == 0 || len(got) != len(want.Flows) {
		t.Fatalf("%d flows, the baseline has %d", len(got), len(want.Flows))
	}
	for name, flow := range want.Flows {
		if !reflect.DeepEqual(got[name], flow) {
			t.Errorf("%s:\n got %+v\nwant %+v", name, got[name], flow)
		}
	}
}
