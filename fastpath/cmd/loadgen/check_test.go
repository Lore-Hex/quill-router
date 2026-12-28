package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/edge"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// meshTransport routes HTTP calls in memory to registered handlers without
// opening real sockets, so bubble.Test advances synthetic time cleanly.
type meshTransport struct {
	mu       sync.Mutex
	handlers map[string]http.Handler
	refuse   map[string]bool
	failOnce map[string]int
	calls    map[string]int
}

func (m *meshTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if err := req.Context().Err(); err != nil {
		return nil, err
	}
	m.mu.Lock()
	refused := m.refuse[req.URL.Host]
	key := req.URL.Host + req.URL.Path
	if m.calls == nil {
		m.calls = map[string]int{}
	}
	m.calls[key]++
	failLeft := m.failOnce[key]
	if failLeft > 0 {
		m.failOnce[key] = failLeft - 1
	}
	h := m.handlers[req.URL.Host]
	m.mu.Unlock()
	if refused || failLeft > 0 {
		return nil, fmt.Errorf("mesh: %s unreachable", key)
	}
	if h == nil {
		return nil, fmt.Errorf("mesh: unknown host %s", req.URL.Host)
	}
	var body []byte
	if req.Body != nil {
		var err error
		body, err = io.ReadAll(req.Body)
		req.Body.Close()
		if err != nil {
			return nil, err
		}
	}
	clone := req.Clone(req.Context())
	clone.Body = io.NopCloser(bytes.NewReader(body))
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, clone)
	if err := req.Context().Err(); err != nil {
		return nil, err
	}
	resp := rec.Result()
	respBody, err := io.ReadAll(resp.Body)
	resp.Body.Close()
	if err != nil {
		return nil, err
	}
	resp.Body = io.NopCloser(bytes.NewReader(respBody))
	return resp, nil
}

// checkLine parses the single stdout line written by loadgen -check.
func parseCheckLine(t *testing.T, stdout string) (ok bool, tookMS int64, what *checkReport) {
	t.Helper()
	if !strings.HasSuffix(stdout, "\n") {
		t.Fatalf("stdout does not end with newline: %q", stdout)
	}
	lines := strings.Split(strings.TrimSuffix(stdout, "\n"), "\n")
	if len(lines) != 1 {
		t.Fatalf("expected exactly one line on stdout, got %d: %q", len(lines), stdout)
	}
	line := lines[0]
	const prefix = "fastpath cell check: "
	if !strings.HasPrefix(line, prefix) {
		t.Fatalf("unexpected line prefix: %q", line)
	}
	rest := strings.TrimPrefix(line, prefix)
	switch {
	case strings.HasPrefix(rest, "ok=true took_ms="):
		numStr := strings.TrimPrefix(rest, "ok=true took_ms=")
		n, err := strconv.ParseInt(numStr, 10, 64)
		if err != nil || n < 0 {
			t.Fatalf("bad ok=true line: %q", line)
		}
		return true, n, nil
	case strings.HasPrefix(rest, "ok=false took_ms="):
		after := strings.TrimPrefix(rest, "ok=false took_ms=")
		numStr, whatStr, found := strings.Cut(after, " what=")
		if !found {
			t.Fatalf("ok=false line missing what=: %q", line)
		}
		n, err := strconv.ParseInt(numStr, 10, 64)
		if err != nil || n < 0 {
			t.Fatalf("bad took_ms in ok=false line: %q", line)
		}
		var rep checkReport
		dec := json.NewDecoder(strings.NewReader(whatStr))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&rep); err != nil {
			t.Fatalf("bad what=JSON %q: %v", whatStr, err)
		}
		return false, n, &rep
	default:
		t.Fatalf("malformed check line: %q", line)
		return false, 0, nil
	}
}

// --- Fake front door + edge for testing every failure and retry case --------

type fakeCellServer struct {
	mu           sync.Mutex
	authorizes   []frontdoor.AuthorizeOf
	heartbeats   []frontdoor.HeartbeatOf
	heartbeatAt  []time.Time
	settles      []frontdoor.SettleOf
	refunds      []frontdoor.RefundOf
	healthHits   int
	redirectHits int

	streamAuth   func(frontdoor.AuthorizeOf) frontdoor.Authorized
	refundAuth   func(frontdoor.AuthorizeOf) frontdoor.Authorized
	heartbeat    func(attempt int, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer
	settle       func(attempt int, s frontdoor.SettleOf) frontdoor.TerminalAnswer
	refund       func(attempt int, r frontdoor.RefundOf) frontdoor.TerminalAnswer
	edgeHealth   func(w http.ResponseWriter, r *http.Request)
	envelopeWord string

	hbAttempts     map[int64]int
	settleAttempts int
	refundAttempts int
}

// wonSettle is a front door's answer to a settle that it won.
func wonSettle(req frontdoor.SettleOf, charge int64) frontdoor.TerminalAnswer {
	digest := sha256.Sum256(req.Full)
	return frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Settle, Charge: charge, Digest: digest[:]}
}

func newFakeCellServer() *fakeCellServer {
	s := &fakeCellServer{
		envelopeWord: "ENVELOPE-SECRET-TOKEN-DO-NOT-LEAK",
		hbAttempts:   map[int64]int{},
	}
	s.streamAuth = func(a frontdoor.AuthorizeOf) frontdoor.Authorized {
		return frontdoor.Authorized{
			Status:    frontdoor.Admitted,
			Envelope:  s.envelopeWord + "-stream-" + a.Request,
			EndOfLife: time.Now().Add(time.Hour),
			Lease:     "lease-secret-id",
		}
	}
	s.refundAuth = func(a frontdoor.AuthorizeOf) frontdoor.Authorized {
		return frontdoor.Authorized{
			Status:    frontdoor.Admitted,
			Envelope:  s.envelopeWord + "-refund-" + a.Request,
			EndOfLife: time.Now().Add(time.Hour),
			Lease:     "lease-secret-id",
		}
	}
	s.heartbeat = func(_ int, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
		until := time.Now().Add(time.Hour + time.Duration(hb.GatewaySeq)*time.Second)
		return frontdoor.HeartbeatAnswer{Status: frontdoor.Accepted, Deadline: until,
			Hold: &frontdoor.HeartbeatHold{Before: hb.GatewaySeq - 1, Counts: hb.Counts, Endpoint: hb.Endpoint}}
	}
	s.settle = func(_ int, req frontdoor.SettleOf) frontdoor.TerminalAnswer {
		return wonSettle(req, req.Charge)
	}
	s.refund = func(_ int, _ frontdoor.RefundOf) frontdoor.TerminalAnswer {
		return frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Refund, Charge: 0}
	}
	s.edgeHealth = func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"status":"ok"}`)
	}
	return s
}

func (s *fakeCellServer) frontHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/authorize", func(w http.ResponseWriter, r *http.Request) {
		var req frontdoor.AuthorizeOf
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, "bad json", http.StatusBadRequest)
			return
		}
		s.mu.Lock()
		s.authorizes = append(s.authorizes, req)
		fn := s.refundAuth
		if req.Stream {
			fn = s.streamAuth
		}
		s.mu.Unlock()
		ans := fn(req)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(ans)
	})
	mux.HandleFunc("POST /v1/heartbeat", func(w http.ResponseWriter, r *http.Request) {
		var req frontdoor.HeartbeatOf
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, "bad json", http.StatusBadRequest)
			return
		}
		s.mu.Lock()
		s.heartbeats = append(s.heartbeats, req)
		s.heartbeatAt = append(s.heartbeatAt, time.Now())
		s.hbAttempts[req.GatewaySeq]++
		attempt := s.hbAttempts[req.GatewaySeq]
		fn := s.heartbeat
		s.mu.Unlock()
		ans := fn(attempt, req)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(ans)
	})
	mux.HandleFunc("POST /v1/settle", func(w http.ResponseWriter, r *http.Request) {
		var req frontdoor.SettleOf
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, "bad json", http.StatusBadRequest)
			return
		}
		s.mu.Lock()
		s.settles = append(s.settles, req)
		s.settleAttempts++
		attempt := s.settleAttempts
		fn := s.settle
		s.mu.Unlock()
		ans := fn(attempt, req)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(ans)
	})
	mux.HandleFunc("POST /v1/refund", func(w http.ResponseWriter, r *http.Request) {
		var req frontdoor.RefundOf
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, "bad json", http.StatusBadRequest)
			return
		}
		s.mu.Lock()
		s.refunds = append(s.refunds, req)
		s.refundAttempts++
		attempt := s.refundAttempts
		fn := s.refund
		s.mu.Unlock()
		ans := fn(attempt, req)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(ans)
	})
	return mux
}

func (s *fakeCellServer) edgeHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) {
		s.mu.Lock()
		s.healthHits++
		fn := s.edgeHealth
		s.mu.Unlock()
		fn(w, r)
	})
	mux.HandleFunc("GET /redirected-ok", func(w http.ResponseWriter, _ *http.Request) {
		s.mu.Lock()
		s.redirectHits++
		s.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"status":"ok"}`)
	})
	return mux
}

func runCheckInMesh(
	ctx context.Context,
	mesh *meshTransport,
	workspace string,
) (string, error) {
	opts := defaultCheckOptions()
	opts.client = &http.Client{Transport: mesh}
	var seed uint64 = 100
	opts.seed = func() uint64 {
		seed++
		return seed
	}
	var out bytes.Buffer
	args := []string{
		"-check",
		"-front", "http://node-front:8080",
		"-edge", "http://node-edge:8081",
		"-workspace", workspace,
	}
	err := runWith(ctx, args, &out, nil, opts)
	return out.String(), err
}

// --- Real frontdoor + owner + edge stubs for an end-to-end cell check -------

type instantWaiter struct{}

func (instantWaiter) Wait(context.Context) (string, error) { return "msg-1", nil }

type stubOwnerPub struct{}

func (stubOwnerPub) Publish(string, []byte) owner.Waiter { return instantWaiter{} }
func (stubOwnerPub) Resume(string)                       {}

type stubRecordLog struct{}

func (stubRecordLog) Publish(string, string, string, []byte) frontdoor.Waiter { return instantWaiter{} }

type stubFrontStore struct{}

func (stubFrontStore) Append(context.Context, store.DrainTerminal) (store.AppendResult, error) {
	return store.AppendResult{}, nil
}
func (stubFrontStore) Disposition(context.Context, string) (store.Disposition, error) {
	return store.Disposition{}, nil
}
func (stubFrontStore) WrittenDisposition(context.Context, string) (store.Disposition, error) {
	return store.Disposition{}, nil
}
func (stubFrontStore) Revoke(context.Context, store.LeaseRef) (bool, time.Time, error) {
	return false, time.Time{}, nil
}

type stubMembers struct{ addr string }

func (m stubMembers) View() (ring.View, time.Time) {
	now := time.Now()
	return ring.View{
		Members: []store.Member{{Address: m.addr, Roles: []string{ring.OwnerRole, "frontdoor"}, State: store.Serving, Live: true}},
		ReadAt:  now,
	}, now
}

type stubOwnerSpanner struct{}

func (s *stubOwnerSpanner) Grant(_ context.Context, req store.GrantRequest) (store.GrantResult, error) {
	now := time.Now()
	return store.GrantResult{
		Expiry:   now.Add(time.Hour),
		Donors:   []store.Donor{{Shard: 0, Allocation: req.Amount}},
		CommitTS: now,
	}, nil
}
func (s *stubOwnerSpanner) Renew(context.Context, store.Owner, []store.LeaseRef) ([]store.RenewResult, time.Time, error) {
	return nil, time.Now(), nil
}
func (s *stubOwnerSpanner) ShortfallWrite(context.Context, store.Owner, store.LeaseRef, int64) (store.ShortfallResult, error) {
	return store.ShortfallResult{}, nil
}
func (s *stubOwnerSpanner) OwnerMarkDraining(context.Context, store.Owner, store.LeaseRef) (bool, time.Time, error) {
	return false, time.Time{}, nil
}
func (s *stubOwnerSpanner) ReadDrainSince(context.Context, store.LeaseRef, time.Time) ([]store.DrainRow, time.Time, error) {
	return nil, time.Now(), nil
}
func (s *stubOwnerSpanner) ReadHoldDrainRows(context.Context, store.LeaseRef, string) ([]store.DrainRow, time.Time, error) {
	return nil, time.Now(), nil
}
func (s *stubOwnerSpanner) InDebt(context.Context, []string) (map[string]bool, error) {
	return map[string]bool{}, nil
}

type stubBoots struct{}

func (stubBoots) Boot(context.Context, string) (edge.Boot, bool, error) {
	return edge.Boot{}, false, nil
}

// TestCellCheckGoodAgainstRealFrontDoorOwnerAndEdge exercises the full check
// against a real frontdoor.FrontDoor, frontdoor.Local, owner.Owner and
// edge.Edge (proxying GET /health with no token or boot signature) using the
// production 1-second heartbeat spacing on synthetic time.
func TestCellCheckGoodAgainstRealFrontDoorOwnerAndEdge(t *testing.T) {
	realCell(t, nil, func(t *testing.T, stdout string, err error, health int) {
		ok, tookMS, what := parseCheckLine(t, stdout)
		if err != nil || !ok || what != nil {
			t.Fatalf("expected ok=true, got err=%v line=%q", err, stdout)
		}
		if tookMS < 1000 || tookMS > 1100 {
			t.Fatalf("took_ms = %d, want the second between two heartbeats and next to nothing else", tookMS)
		}
		if health != 1 {
			t.Fatalf("router /health calls = %d, want 1", health)
		}
	})
}

// A marked request's callers keep the lease and the end of life beside the
// envelope, and the front door refuses them if they are not the envelope's.
func TestCellCheckStatesTheRowThatTheAnswerMakes(t *testing.T) {
	for name, change := range map[string]func(*frontdoor.Authorized){
		"another lease":       func(a *frontdoor.Authorized) { a.Lease += "x" },
		"another end of life": func(a *frontdoor.Authorized) { a.EndOfLife = a.EndOfLife.Add(time.Hour) },
	} {
		t.Run(name, func(t *testing.T) {
			realCell(t, change, func(t *testing.T, stdout string, err error, _ int) {
				ok, _, what := parseCheckLine(t, stdout)
				if !errors.Is(err, errCheckFailed) || ok || what.Stream.Outcome != "heartbeat_failed" ||
					what.Refund.Outcome != "terminal_failed" || what.Refund.Terminal != "invalid" || !what.Edge.OK {
					t.Fatalf("err=%v line=%q", err, stdout)
				}
			})
		})
	}
}

func realCell(t *testing.T, change func(*frontdoor.Authorized), judge func(t *testing.T, stdout string, err error, health int)) {
	bubble.Test(t, func(t *testing.T) {
		const (
			frontAddr = "node-front:8080"
			edgeAddr  = "node-edge:8081"
			routerURL = "http://router-east:8082"
			workspace = "8b682b96-d8ef-4631-b0ee-bbf41816f1f8"
		)
		mesh := &meshTransport{handlers: map[string]http.Handler{}, refuse: map[string]bool{}, failOnce: map[string]int{}}
		client := &http.Client{Transport: mesh}
		key := bytes.Repeat([]byte("k"), frontdoor.MinKeySize)

		o, err := owner.New(owner.Config{
			Epoch:            1,
			Skew:             2 * time.Second,
			AnswerWait:       time.Second,
			HoldLife:         time.Hour,
			HeartbeatEvery:   30 * time.Second,
			NewAuthorization: store.NewAuthorizationID,
			Clock:            time.Now,
			Enabled:          func(ws string) bool { return ws == workspace },
			Spanner:          &stubOwnerSpanner{},
			Node:             frontAddr,
			RenewEvery:       time.Hour,
			Window:           30 * time.Second,
			// As the service has it: an owner says of a heartbeat what it recorded.
			RecordFullHeartbeat: true,
			TopUps: owner.TopUps{
				LowWater:  10,
				Cooldown:  time.Millisecond,
				Horizon:   time.Minute,
				Min:       1000,
				Max:       1000,
				IdleAfter: time.Hour,
				MaxLife:   time.Hour,
			},
		}, stubOwnerPub{})
		if err != nil {
			t.Fatal(err)
		}
		defer o.Stop()

		local, err := frontdoor.NewLocal(o, frontAddr, "us-east4", key)
		if err != nil {
			t.Fatal(err)
		}
		door, err := frontdoor.New(frontdoor.Config{
			Enabled:   func(ws string) bool { return ws == workspace },
			Owners:    frontdoor.HTTPOwners{Client: client, Scheme: "http"},
			Store:     stubFrontStore{},
			Records:   stubRecordLog{},
			Members:   stubMembers{addr: frontAddr},
			Key:       key,
			Shards:    func(string) int64 { return 1 },
			OwnerWait: 2 * time.Second,
			// As internal/service has it.
			AnswerDigest: true,
			PublishWait:  time.Second,
			Self:         frontAddr,
			Clock:        time.Now,
		})
		if err != nil {
			t.Fatal(err)
		}
		mesh.handlers[frontAddr] = frontdoor.Handler(door, local)
		if change != nil {
			mesh.handlers[frontAddr] = changedAuthorize{mesh.handlers[frontAddr], change}
		}

		var routerHealthCalls int
		mesh.handlers["router-east:8082"] = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodGet || r.URL.Path != "/health" {
				http.NotFound(w, r)
				return
			}
			// Verify no gateway token or boot signature was sent.
			if r.Header.Get(edge.TokenHeader) != "" || r.Header.Get(edge.BootHeader) != "" {
				t.Errorf("check sent gateway auth headers on /health: %v", r.Header)
			}
			routerHealthCalls++
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"status":"ok"}`)
		})
		upstream, err := url.Parse(routerURL)
		if err != nil {
			t.Fatal(err)
		}
		e, err := edge.New(edge.Config{
			Token:     "internal-token-never-held-by-check",
			Upstream:  upstream,
			Boots:     stubBoots{},
			Clock:     time.Now,
			Transport: mesh,
		})
		if err != nil {
			t.Fatal(err)
		}
		mesh.handlers[edgeAddr] = e

		// Warm shard 0 so the owner holds a lease before the check runs.
		_ = door.Authorize(context.Background(), frontdoor.AuthorizeOf{
			Workspace: workspace, Request: "warm", Estimate: 4, Boot: []byte("warm"),
		})
		synctest.Wait()

		stdout, err := runCheckInMesh(context.Background(), mesh, workspace)
		judge(t, stdout, err, routerHealthCalls)
	})
}

// changedAuthorize is a front door whose answers to an authorize are changed.
type changedAuthorize struct {
	http.Handler
	change func(*frontdoor.Authorized)
}

func (c changedAuthorize) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	rec := httptest.NewRecorder()
	c.Handler.ServeHTTP(rec, r)
	var got frontdoor.Authorized
	if r.URL.Path == "/v1/authorize" && json.Unmarshal(rec.Body.Bytes(), &got) == nil {
		c.change(&got)
		_ = json.NewEncoder(w).Encode(got)
		return
	}
	w.WriteHeader(rec.Code)
	_, _ = w.Write(rec.Body.Bytes())
}

// TestCellCheckGoodRequestsAndTiming verifies exact request parameters sent by
// loadgen -check: open heartbeat declared, two heartbeats 1s apart echoing the
// granted deadline, settle with charge 2, non-streaming authorize + refund, and
// GET /health.
func TestCellCheckGoodRequestsAndTiming(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		srv := newFakeCellServer()
		mesh := &meshTransport{
			handlers: map[string]http.Handler{
				"node-front:8080": srv.frontHandler(),
				"node-edge:8081":  srv.edgeHandler(),
			},
			refuse:   map[string]bool{},
			failOnce: map[string]int{},
		}
		const ws = "8b682b96-d8ef-4631-b0ee-bbf41816f1f8"
		stdout, err := runCheckInMesh(context.Background(), mesh, ws)
		if err != nil {
			t.Fatalf("good check failed: %v, stdout=%q", err, stdout)
		}
		ok, tookMS, _ := parseCheckLine(t, stdout)
		if !ok || tookMS < 1000 || tookMS > 1100 {
			t.Fatalf("ok=%v took_ms=%d stdout=%q", ok, tookMS, stdout)
		}
		if len(srv.authorizes) != 2 {
			t.Fatalf("authorizes = %d, want 2", len(srv.authorizes))
		}
		aStream, aRefund := srv.authorizes[0], srv.authorizes[1]
		if !aStream.Stream || !aStream.OpenHeartbeat || aStream.Workspace != ws || aStream.Estimate != 4 {
			t.Fatalf("stream authorize = %+v", aStream)
		}
		if aRefund.Stream || aRefund.OpenHeartbeat || aRefund.Workspace != ws || aRefund.Estimate != 4 {
			t.Fatalf("refund authorize = %+v", aRefund)
		}
		// Their hashes pick the shard, so they are drawn anew for each.
		if aStream.Request == aRefund.Request {
			t.Fatalf("both requests are %q", aStream.Request)
		}
		if len(srv.heartbeats) != 2 {
			t.Fatalf("heartbeats = %d, want 2", len(srv.heartbeats))
		}
		if gap := srv.heartbeatAt[1].Sub(srv.heartbeatAt[0]); gap != time.Second {
			t.Fatalf("heartbeat gap = %v, want 1s", gap)
		}
		hb1, hb2 := srv.heartbeats[0], srv.heartbeats[1]
		if hb1.GatewaySeq != 1 || hb1.EchoGranted || !hb1.Echoed.IsZero() || len(hb1.Basis) == 0 {
			t.Fatalf("hb1 = %+v", hb1)
		}
		if hb2.GatewaySeq != 2 || !hb2.EchoGranted || !hb2.Echoed.IsZero() {
			t.Fatalf("hb2 = %+v", hb2)
		}
		// None of the prompt is counted, then ten tokens of an answer.
		for i, hb := range srv.heartbeats {
			tokens := int64(10 * i)
			if !hb.Tell || hb.Check || hb.Endpoint == "" || hb.Usage != tokens || hb.Counts == nil ||
				*hb.Counts != (record.Counts{OutputTokens: tokens}) {
				t.Fatalf("heartbeat %d = %+v", i+1, hb)
			}
		}
		if len(srv.settles) != 1 || srv.settles[0].Charge != 2 || srv.settles[0].Origin != "sync" {
			t.Fatalf("settles = %+v", srv.settles)
		}
		if len(srv.refunds) != 1 {
			t.Fatalf("refunds = %+v", srv.refunds)
		}
		for what, row := range map[string]*frontdoor.RowOf{"hb1": hb1.Row, "hb2": hb2.Row, "settle": srv.settles[0].Row} {
			if row == nil || row.Unmarked || row.Admission == "" || row.Admission != aStream.Admission || row.Lease != "lease-secret-id" {
				t.Fatalf("%s states the row %+v", what, row)
			}
		}
		if row := srv.refunds[0].Row; row == nil || row.Unmarked || row.Admission != aRefund.Admission || row.Lease != "lease-secret-id" {
			t.Fatalf("the refund states the row %+v", row)
		}
		if aStream.Admission == aRefund.Admission {
			t.Fatal("two requests have one admission")
		}
		if srv.healthHits != 1 {
			t.Fatalf("edge /health hits = %d, want 1", srv.healthHits)
		}
		for _, secret := range []string{ws, srv.envelopeWord, "lease-secret-id"} {
			if strings.Contains(stdout, secret) {
				t.Fatalf("stdout leaked %q: %q", secret, stdout)
			}
		}
	})
}

// TestCellCheckRetriesSucceedingOnSecondTryAreGood checks that gateway retries
// on heartbeat 1, heartbeat 2, settle and refund (both status retry/failed and
// transport errors) still end ok=true when the second try succeeds.
func TestCellCheckRetriesSucceedingOnSecondTryAreGood(t *testing.T) {
	cases := []struct {
		name  string
		path  string // the call that is made once more
		setup func(*fakeCellServer, *meshTransport)
	}{
		{
			name: "heartbeat 1 retry then accepted",
			path: "/v1/heartbeat",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				orig := s.heartbeat
				s.heartbeat = func(attempt int, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					if hb.GatewaySeq == 1 && attempt == 1 {
						return frontdoor.HeartbeatAnswer{Status: frontdoor.Retry}
					}
					return orig(attempt, hb)
				}
			},
		},
		{
			name: "heartbeat 2 transport error then accepted",
			path: "/v1/heartbeat",
			setup: func(s *fakeCellServer, m *meshTransport) {
				orig := s.heartbeat
				s.heartbeat = func(attempt int, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					if hb.GatewaySeq == 1 && attempt == 1 {
						m.mu.Lock()
						m.failOnce["node-front:8080/v1/heartbeat"] = 1
						m.mu.Unlock()
					}
					return orig(attempt, hb)
				}
			},
		},
		{
			name: "settle failed then won",
			path: "/v1/settle",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				orig := s.settle
				s.settle = func(attempt int, req frontdoor.SettleOf) frontdoor.TerminalAnswer {
					if attempt == 1 {
						return frontdoor.TerminalAnswer{Status: frontdoor.Failed}
					}
					return orig(attempt, req)
				}
			},
		},
		{
			name: "settle transport error then won",
			path: "/v1/settle",
			setup: func(_ *fakeCellServer, m *meshTransport) {
				m.failOnce["node-front:8080/v1/settle"] = 1
			},
		},
		{
			name: "refund failed then won",
			path: "/v1/refund",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				orig := s.refund
				s.refund = func(attempt int, req frontdoor.RefundOf) frontdoor.TerminalAnswer {
					if attempt == 1 {
						return frontdoor.TerminalAnswer{Status: frontdoor.Failed}
					}
					return orig(attempt, req)
				}
			},
		},
		{
			name: "refund transport error then won",
			path: "/v1/refund",
			setup: func(_ *fakeCellServer, m *meshTransport) {
				m.failOnce["node-front:8080/v1/refund"] = 1
			},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				srv := newFakeCellServer()
				mesh := &meshTransport{
					handlers: map[string]http.Handler{
						"node-front:8080": srv.frontHandler(),
						"node-edge:8081":  srv.edgeHandler(),
					},
					refuse:   map[string]bool{},
					failOnce: map[string]int{},
				}
				tc.setup(srv, mesh)
				stdout, err := runCheckInMesh(context.Background(), mesh, "ws-retry")
				if err != nil {
					t.Fatalf("expected retry to succeed, got %v, stdout=%q", err, stdout)
				}
				ok, _, _ := parseCheckLine(t, stdout)
				if !ok {
					t.Fatalf("expected ok=true, got %q", stdout)
				}
				want := map[string]int{"/v1/authorize": 2, "/v1/heartbeat": 2, "/v1/settle": 1, "/v1/refund": 1}
				want[tc.path]++
				for path, times := range want {
					if got := mesh.calls["node-front:8080"+path]; got != times {
						t.Errorf("%s was called %d times, want %d", path, got, times)
					}
				}
			})
		})
	}
}

// The enclave tries a terminal once and then six times more, 15.5 seconds in all.
func TestCellCheckTakesASettleAtItsLastTry(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		srv := newFakeCellServer()
		won := srv.settle
		var at []time.Time
		srv.settle = func(attempt int, req frontdoor.SettleOf) frontdoor.TerminalAnswer {
			at = append(at, time.Now())
			if attempt < 7 {
				return frontdoor.TerminalAnswer{Status: frontdoor.Failed}
			}
			return won(attempt, req)
		}
		mesh := &meshTransport{handlers: map[string]http.Handler{"node-front:8080": srv.frontHandler(), "node-edge:8081": srv.edgeHandler()}}
		stdout, err := runCheckInMesh(context.Background(), mesh, "ws-last-try")
		if ok, _, _ := parseCheckLine(t, stdout); err != nil || !ok || len(at) != 7 {
			t.Fatalf("err=%v tries=%d line=%q", err, len(at), stdout)
		}
		if took := at[6].Sub(at[0]); took != 15_500*time.Millisecond {
			t.Fatalf("the last try came after %v", took)
		}
	})
}

// TestCellCheckEachPartBadInTurn tests every failure mode across stream,
// refund, and edge, verifies ok=false with one line on stdout and exit error
// errCheckFailed, and verifies no envelope, id or reply body leaks into stdout.
func TestCellCheckEachPartBadInTurn(t *testing.T) {
	const (
		wsSecret    = "WS-SENTINEL-DO-NOT-LEAK"
		replySecret = "REPLY-BODY-SENTINEL-DO-NOT-LEAK"
	)
	cases := []struct {
		name  string
		setup func(*fakeCellServer, *meshTransport)
		check func(t *testing.T, rep *checkReport, srv *fakeCellServer)
	}{
		{
			name: "stream authorize busy",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.streamAuth = func(frontdoor.AuthorizeOf) frontdoor.Authorized {
					return frontdoor.Authorized{Status: frontdoor.Busy}
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "authorize_failed" || rep.Stream.Authorized != "busy" ||
					!rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "stream authorize off",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.streamAuth = func(frontdoor.AuthorizeOf) frontdoor.Authorized {
					return frontdoor.Authorized{Status: frontdoor.Off}
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Authorized != "off" || !rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "stream authorize unknown status does not leak reply body",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.streamAuth = func(frontdoor.AuthorizeOf) frontdoor.Authorized {
					return frontdoor.Authorized{Status: frontdoor.Status(replySecret), Envelope: s.envelopeWord}
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Authorized != "other" {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "refund authorize refused",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.refundAuth = func(frontdoor.AuthorizeOf) frontdoor.Authorized {
					return frontdoor.Authorized{Status: frontdoor.Busy}
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if !rep.Stream.OK || rep.Refund.OK || rep.Refund.Outcome != "authorize_failed" ||
					rep.Refund.Authorized != "busy" || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "first heartbeat refused",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				accept := s.heartbeat
				s.heartbeat = func(attempt int, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					if hb.GatewaySeq == 1 {
						return frontdoor.HeartbeatAnswer{Status: frontdoor.Rejected}
					}
					return accept(attempt, hb)
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "heartbeat_failed" || rep.Stream.Streamed != "refused" ||
					rep.Stream.Heartbeats != 1 ||
					!rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "second heartbeat refused",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				accept := s.heartbeat
				s.heartbeat = func(attempt int, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					if hb.GatewaySeq == 2 {
						return frontdoor.HeartbeatAnswer{Status: frontdoor.Rejected}
					}
					return accept(attempt, hb)
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "heartbeat_failed" || rep.Stream.Streamed != "stopped" ||
					rep.Stream.Heartbeats != 2 ||
					!rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "settle answered with another winner",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.settle = func(_ int, _ frontdoor.SettleOf) frontdoor.TerminalAnswer {
					return frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Refund, Charge: 0}
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "wrong_winner" || rep.Stream.Won != "refund" ||
					!rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "settle answered with reap winner",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.settle = func(_ int, req frontdoor.SettleOf) frontdoor.TerminalAnswer {
					return frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Reap, Charge: req.Charge}
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "wrong_winner" || rep.Stream.Won != "reap" {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "settle answered with another charge",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.settle = func(_ int, req frontdoor.SettleOf) frontdoor.TerminalAnswer {
					return wonSettle(req, req.Charge+7)
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "wrong_charge" || rep.Stream.Won != "settle" ||
					!rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "settle answered recorded instead of won",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.settle = func(_ int, _ frontdoor.SettleOf) frontdoor.TerminalAnswer {
					return frontdoor.TerminalAnswer{Status: frontdoor.Recorded}
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "terminal_failed" || rep.Stream.Terminal != "recorded" {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "stream admitted without an envelope",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				admit := s.streamAuth
				s.streamAuth = func(a frontdoor.AuthorizeOf) frontdoor.Authorized {
					got := admit(a)
					got.Envelope = ""
					return got
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "authorize_failed" || rep.Stream.Authorized != "error" || !rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "stream admitted without a lease",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				admit := s.streamAuth
				s.streamAuth = func(a frontdoor.AuthorizeOf) frontdoor.Authorized {
					got := admit(a)
					got.Lease = ""
					return got
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "authorize_failed" || rep.Stream.Authorized != "error" || !rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "stream admitted without an end of life",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				admit := s.streamAuth
				s.streamAuth = func(a frontdoor.AuthorizeOf) frontdoor.Authorized {
					got := admit(a)
					got.EndOfLife = time.Time{}
					return got
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "authorize_failed" || rep.Stream.Authorized != "error" || !rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "stream admitted with an end of life that is now",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				admit := s.streamAuth
				s.streamAuth = func(a frontdoor.AuthorizeOf) frontdoor.Authorized {
					got := admit(a)
					got.EndOfLife = time.Now()
					return got
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "authorize_failed" || rep.Stream.Authorized != "error" || !rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "first heartbeat accepted without a deadline",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				accept := s.heartbeat
				s.heartbeat = func(n int, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					got := accept(n, hb)
					if hb.GatewaySeq == 1 {
						got.Deadline = time.Time{}
					}
					return got
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "heartbeat_failed" || rep.Stream.Streamed != "refused" || !rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "second heartbeat accepted without a deadline",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				accept := s.heartbeat
				s.heartbeat = func(n int, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					got := accept(n, hb)
					if hb.GatewaySeq == 2 {
						got.Deadline = time.Time{}
					}
					return got
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "heartbeat_failed" || rep.Stream.Streamed != "stopped" || !rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "second heartbeat accepted until now",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				accept := s.heartbeat
				s.heartbeat = func(n int, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					got := accept(n, hb)
					if hb.GatewaySeq == 2 {
						got.Deadline = time.Now()
					}
					return got
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "heartbeat_failed" || rep.Stream.Streamed != "stopped" || !rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "settle won without its digest",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.settle = func(_ int, req frontdoor.SettleOf) frontdoor.TerminalAnswer {
					got := wonSettle(req, req.Charge)
					got.Digest = nil
					return got
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "terminal_failed" || rep.Stream.Terminal != "lost" || !rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "settle won with another digest",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.settle = func(_ int, req frontdoor.SettleOf) frontdoor.TerminalAnswer {
					got := wonSettle(req, req.Charge)
					got.Digest[0] ^= 1
					return got
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "terminal_failed" || rep.Stream.Terminal != "lost" || !rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "settle answered with a status that no one knows",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.settle = func(int, frontdoor.SettleOf) frontdoor.TerminalAnswer {
					return frontdoor.TerminalAnswer{Status: frontdoor.Status(replySecret)}
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "terminal_failed" || rep.Stream.Terminal != "other" || !rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "settle won by a kind that no one knows",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.settle = func(_ int, req frontdoor.SettleOf) frontdoor.TerminalAnswer {
					got := wonSettle(req, req.Charge)
					got.Kind, got.Digest = record.Kind(replySecret), nil
					return got
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Stream.OK || rep.Stream.Outcome != "wrong_winner" || rep.Stream.Won != "other" || !rep.Refund.OK || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "refund answered with a status that no one knows",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.refund = func(int, frontdoor.RefundOf) frontdoor.TerminalAnswer {
					return frontdoor.TerminalAnswer{Status: frontdoor.Status(replySecret)}
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if !rep.Stream.OK || rep.Refund.Outcome != "terminal_failed" || rep.Refund.Terminal != "other" || !rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "refund lost",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.refund = func(_ int, _ frontdoor.RefundOf) frontdoor.TerminalAnswer {
					return frontdoor.TerminalAnswer{Status: frontdoor.Failed}
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if !rep.Stream.OK || rep.Refund.OK || rep.Refund.Outcome != "terminal_failed" ||
					rep.Refund.Terminal != "lost" || rep.Refund.TerminalTries != 7 ||
					!rep.Edge.OK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "refund answered with another winner",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.refund = func(_ int, _ frontdoor.RefundOf) frontdoor.TerminalAnswer {
					return frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Release, Charge: 0}
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if !rep.Stream.OK || rep.Refund.OK || rep.Refund.Outcome != "wrong_winner" || rep.Refund.Won != "release" {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "refund answered recorded instead of won",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.refund = func(_ int, _ frontdoor.RefundOf) frontdoor.TerminalAnswer {
					return frontdoor.TerminalAnswer{Status: frontdoor.Recorded}
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if !rep.Stream.OK || rep.Refund.OK || rep.Refund.Outcome != "terminal_failed" || rep.Refund.Terminal != "recorded" {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "edge answering 503",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.edgeHealth = func(w http.ResponseWriter, _ *http.Request) {
					w.WriteHeader(http.StatusServiceUnavailable)
					_, _ = io.WriteString(w, `{"status":"leaving","detail":"`+replySecret+`"}`)
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if !rep.Stream.OK || !rep.Refund.OK || rep.Edge.OK ||
					rep.Edge.Outcome != "bad_status" || rep.Edge.Status != http.StatusServiceUnavailable {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "edge 200 with status not ok",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.edgeHealth = func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("Content-Type", "application/json")
					_, _ = io.WriteString(w, `{"status":"`+replySecret+`"}`)
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if !rep.Stream.OK || !rep.Refund.OK || rep.Edge.OK ||
					rep.Edge.Outcome != "bad_body" || rep.Edge.Status != http.StatusOK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "edge 200 with uppercase Status key",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.edgeHealth = func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("Content-Type", "application/json")
					_, _ = io.WriteString(w, `{"Status":"ok"}`)
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Edge.OK || rep.Edge.Outcome != "bad_body" || rep.Edge.Status != http.StatusOK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "edge 200 with non-JSON body",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.edgeHealth = func(w http.ResponseWriter, _ *http.Request) {
					_, _ = io.WriteString(w, "ok "+replySecret)
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Edge.OK || rep.Edge.Outcome != "bad_json" || rep.Edge.Status != http.StatusOK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "edge 200 with JSON array",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.edgeHealth = func(w http.ResponseWriter, _ *http.Request) {
					_, _ = io.WriteString(w, `["ok","`+replySecret+`"]`)
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Edge.OK || rep.Edge.Outcome != "bad_json" || rep.Edge.Status != http.StatusOK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "edge 200 with trailing JSON",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.edgeHealth = func(w http.ResponseWriter, _ *http.Request) {
					_, _ = io.WriteString(w, `{"status":"ok"}{"extra":"`+replySecret+`"}`)
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Edge.OK || rep.Edge.Outcome != "bad_json" || rep.Edge.Status != http.StatusOK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "edge 200 with duplicate status key",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.edgeHealth = func(w http.ResponseWriter, _ *http.Request) {
					_, _ = io.WriteString(w, `{"status":"`+replySecret+`","status":"ok"}`)
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Edge.OK || rep.Edge.Outcome != "bad_json" || rep.Edge.Status != http.StatusOK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "edge 200 with a body beyond what is read",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.edgeHealth = func(w http.ResponseWriter, _ *http.Request) {
					_, _ = io.WriteString(w, `{"status":"ok"}`+strings.Repeat(" ", 64<<10)+`{"extra":"`+replySecret+`"}`)
				}
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if rep.Edge.OK || rep.Edge.Outcome != "bad_json" || rep.Edge.Status != http.StatusOK {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "edge not answering",
			setup: func(_ *fakeCellServer, m *meshTransport) {
				m.refuse["node-edge:8081"] = true
			},
			check: func(t *testing.T, rep *checkReport, _ *fakeCellServer) {
				if !rep.Stream.OK || !rep.Refund.OK || rep.Edge.OK ||
					rep.Edge.Outcome != "unreachable" || rep.Edge.Status != 0 {
					t.Fatalf("unexpected report: %+v", rep)
				}
			},
		},
		{
			name: "edge answering with a redirect is not followed",
			setup: func(s *fakeCellServer, _ *meshTransport) {
				s.edgeHealth = func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("Location", "http://node-edge:8081/redirected-ok?s="+replySecret)
					w.WriteHeader(http.StatusFound)
					_, _ = io.WriteString(w, replySecret)
				}
			},
			check: func(t *testing.T, rep *checkReport, srv *fakeCellServer) {
				if !rep.Stream.OK || !rep.Refund.OK || rep.Edge.OK ||
					rep.Edge.Outcome != "redirect" || rep.Edge.Status != http.StatusFound {
					t.Fatalf("unexpected report: %+v", rep)
				}
				if srv.redirectHits != 0 {
					t.Fatalf("redirect target was followed (%d hits)", srv.redirectHits)
				}
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				srv := newFakeCellServer()
				mesh := &meshTransport{
					handlers: map[string]http.Handler{
						"node-front:8080": srv.frontHandler(),
						"node-edge:8081":  srv.edgeHandler(),
					},
					refuse:   map[string]bool{},
					failOnce: map[string]int{},
				}
				tc.setup(srv, mesh)
				stdout, err := runCheckInMesh(context.Background(), mesh, wsSecret)
				if !errors.Is(err, errCheckFailed) {
					t.Fatalf("expected errCheckFailed, got %v, stdout=%q", err, stdout)
				}
				ok, _, rep := parseCheckLine(t, stdout)
				if ok || rep == nil {
					t.Fatalf("expected ok=false with report, got %q", stdout)
				}
				tc.check(t, rep, srv)
				for _, secret := range []string{wsSecret, srv.envelopeWord, replySecret, "lease-secret-id"} {
					if strings.Contains(stdout, secret) {
						t.Fatalf("stdout leaked %q: %q", secret, stdout)
					}
				}
			})
		})
	}
}

// quietContext is one whose time ends without its saying so.
type quietContext struct {
	context.Context
	until time.Time
}

func (c quietContext) Deadline() (time.Time, bool) { return c.until, true }

// slowGateway answers each call as a caller needs it, after a time.
type slowGateway struct {
	takes time.Duration
	hold  func(*frontdoor.HeartbeatHold) *frontdoor.HeartbeatHold
}

func (g slowGateway) Authorize(context.Context, frontdoor.AuthorizeOf) (frontdoor.Authorized, error) {
	time.Sleep(g.takes)
	return frontdoor.Authorized{Status: frontdoor.Admitted, Envelope: "e", Lease: "l", EndOfLife: time.Now().Add(time.Hour)}, nil
}

func (g slowGateway) Heartbeat(_ context.Context, hb frontdoor.HeartbeatOf) (frontdoor.HeartbeatAnswer, error) {
	time.Sleep(g.takes)
	counts := *hb.Counts
	hold := &frontdoor.HeartbeatHold{Before: hb.GatewaySeq - 1, Counts: &counts, Endpoint: hb.Endpoint}
	if g.hold != nil {
		hold = g.hold(hold)
	}
	return frontdoor.HeartbeatAnswer{Status: frontdoor.Accepted, Deadline: time.Now().Add(time.Hour), Hold: hold}, nil
}

func (g slowGateway) Settle(_ context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, error) {
	time.Sleep(g.takes)
	return wonSettle(s, s.Charge), nil
}

func (g slowGateway) Refund(context.Context, frontdoor.RefundOf) (frontdoor.TerminalAnswer, error) {
	time.Sleep(g.takes)
	return frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Refund}, nil
}

// slowBody answers well at once, with a body that takes a time to read.
type slowBody struct{ takes time.Duration }

func (s slowBody) RoundTrip(req *http.Request) (*http.Response, error) {
	return &http.Response{StatusCode: http.StatusOK, Header: http.Header{}, Request: req,
		Body: io.NopCloser(readerFunc(func(p []byte) (int, error) {
			time.Sleep(s.takes)
			return copy(p, `{"status":"ok"}`), io.EOF
		}))}, nil
}

type readerFunc func([]byte) (int, error)

func (f readerFunc) Read(p []byte) (int, error) { return f(p) }

// An answer that comes just before a call's time ends is good, and one that comes
// as it ends is late, though the context doesn't say so yet.
func TestCellCheckTakesNoAnswerAsItsTimeEnds(t *testing.T) {
	const budget = 5 * time.Second
	for _, takes := range []time.Duration{budget - 1, budget} {
		for name, call := range map[string]func(context.Context, *checkedGateway) error{
			"authorize": func(ctx context.Context, g *checkedGateway) error {
				_, err := g.Authorize(ctx, frontdoor.AuthorizeOf{Request: "r"})
				return err
			},
			"heartbeat": func(ctx context.Context, g *checkedGateway) error {
				_, err := g.Heartbeat(ctx, frontdoor.HeartbeatOf{GatewaySeq: 1})
				return err
			},
			"settle": func(ctx context.Context, g *checkedGateway) error {
				_, err := g.Settle(ctx, frontdoor.SettleOf{Charge: 2, Full: []byte("{}")})
				return err
			},
			"refund": func(ctx context.Context, g *checkedGateway) error {
				_, err := g.Refund(ctx, frontdoor.RefundOf{})
				return err
			},
			"health": func(ctx context.Context, _ *checkedGateway) error {
				got := checkEdge(ctx, "http://node-edge:8081", &http.Client{Transport: slowBody{takes}})
				if got.OK == (got.Outcome == "timeout") {
					t.Errorf("health in %v: %+v", takes, got)
				}
				if !got.OK {
					return context.DeadlineExceeded
				}
				return nil
			},
		} {
			bubble.Test(t, func(t *testing.T) {
				ctx := quietContext{context.Background(), time.Now().Add(budget)}
				err := call(ctx, &checkedGateway{Gateway: slowGateway{takes: takes}})
				if takes < budget && err != nil || takes == budget && !errors.Is(err, context.DeadlineExceeded) {
					t.Errorf("%s in %v: %v", name, takes, err)
				}
			})
		}
	}
}

// A call that hangs gives up its own time and no more: 5 seconds for a heartbeat
// with its later tries, 28 for any other call.
func TestCellCheckGivesEachCallItsOwnTime(t *testing.T) {
	for path, want := range map[string]struct {
		own time.Duration
		ok  bool
	}{
		"/v1/authorize": {28 * time.Second, false},
		"/v1/heartbeat": {5 * time.Second, false},
		// The next try is good.
		"/v1/settle": {28 * time.Second, true},
		"/v1/refund": {28 * time.Second, true},
	} {
		bubble.Test(t, func(t *testing.T) {
			srv := newFakeCellServer()
			front, hung := srv.frontHandler(), time.Duration(0)
			mesh := &meshTransport{handlers: map[string]http.Handler{
				"node-edge:8081": srv.edgeHandler(),
				"node-front:8080": http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.URL.Path == path && hung == 0 {
						since := time.Now()
						<-r.Context().Done()
						hung = time.Since(since)
						return
					}
					front.ServeHTTP(w, r)
				}),
			}}
			stdout, _ := runCheckInMesh(context.Background(), mesh, "ws-hung")
			ok, _, rep := parseCheckLine(t, stdout)
			if ok != want.ok || hung != want.own || !ok && (rep.Stream.OK || !rep.Refund.OK || !rep.Edge.OK) {
				t.Errorf("%s hung for %v: %q", path, hung, stdout)
			}
		})
	}
}

// The edge refuses an accepted heartbeat whose hold is not the one it asked with.
func TestCellCheckTakesNoHeartbeatWithoutItsHold(t *testing.T) {
	type hold = frontdoor.HeartbeatHold
	type hearts struct {
		seq    int64
		change func(*hold)
		good   bool
	}
	cases := map[string]hearts{
		"the first":              {1, func(*hold) {}, true},
		"the second":             {2, func(*hold) {}, true},
		"the first, said twice":  {1, func(h *hold) { h.Before = 1 }, true},
		"the second, said twice": {2, func(h *hold) { h.Before = 2 }, true},
		"no hold":                {1, nil, false},
		"a rule":                 {1, func(h *hold) { h.Rule = owner.RuleStaleSeq }, false},
		"before the first":       {1, func(h *hold) { h.Before = -1 }, false},
		"a later one":            {1, func(h *hold) { h.Before = 2 }, false},
		"a later one still":      {2, func(h *hold) { h.Before = 3 }, false},
		"none before the second": {2, func(h *hold) { h.Before = 0 }, false},
		"no counts":              {2, func(h *hold) { h.Counts = nil }, false},
		"no endpoint":            {2, func(h *hold) { h.Endpoint = "" }, false},
		"another endpoint":       {2, func(h *hold) { h.Endpoint += "2" }, false},
	}
	// Each of the counts, at the open heartbeat, which has none, and later.
	for field := range reflect.TypeFor[record.Counts]().NumField() {
		for _, seq := range []int64{1, 2} {
			for _, by := range []int64{-1, 1} {
				cases[fmt.Sprintf("another count %d by %d of %d", field, by, seq)] = hearts{seq, func(h *hold) {
					count := reflect.ValueOf(h.Counts).Elem().Field(field)
					count.SetInt(count.Int() + by)
				}, false}
			}
		}
	}
	for name, tc := range cases {
		gateway := &checkedGateway{Gateway: slowGateway{hold: func(h *hold) *hold {
			if tc.change == nil {
				return nil
			}
			tc.change(h)
			return h
		}}}
		_, err := gateway.Heartbeat(context.Background(), frontdoor.HeartbeatOf{GatewaySeq: tc.seq, Usage: 10 * (tc.seq - 1)})
		if tc.good && err != nil || !tc.good && !errors.Is(err, errUnusable) {
			t.Errorf("%s: %v", name, err)
		}
	}
}

// TestCellCheckDeadlineStopsHungNode verifies the 45-second context deadline
// stops a hung node without real waiting (synthetic clock inside bubble.Test),
// and that an already-cancelled parent context stops immediately too.
func TestCellCheckDeadlineStopsHungNode(t *testing.T) {
	t.Run("hung front door ends at 45s deadline", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			srv := newFakeCellServer()
			hung := http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
				<-r.Context().Done()
			})
			mesh := &meshTransport{
				handlers: map[string]http.Handler{
					"node-front:8080": hung,
					"node-edge:8081":  srv.edgeHandler(),
				},
				refuse:   map[string]bool{},
				failOnce: map[string]int{},
			}
			// CallWait is 28s, so part (a) fails at 28s, then part (b) hangs until
			// the 45s check deadline expires; part (c) sees the expired deadline
			// immediately and never waits.
			stdout, err := runCheckInMesh(context.Background(), mesh, "ws-hung")
			if !errors.Is(err, errCheckFailed) {
				t.Fatalf("expected errCheckFailed, got %v, stdout=%q", err, stdout)
			}
			ok, tookMS, rep := parseCheckLine(t, stdout)
			if ok || rep == nil {
				t.Fatalf("expected ok=false, got %q", stdout)
			}
			if tookMS != int64(45_000) {
				t.Fatalf("took_ms = %d, want %d", tookMS, int64(45_000))
			}
			if rep.Stream.OK || rep.Refund.OK || rep.Edge.OK || rep.Edge.Outcome != "timeout" {
				t.Fatalf("unexpected report: %+v", rep)
			}
		})
	})

	t.Run("hung edge ends at 45s deadline", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			srv := newFakeCellServer()
			srv.edgeHealth = func(_ http.ResponseWriter, r *http.Request) {
				<-r.Context().Done()
			}
			mesh := &meshTransport{
				handlers: map[string]http.Handler{
					"node-front:8080": srv.frontHandler(),
					"node-edge:8081":  srv.edgeHandler(),
				},
				refuse:   map[string]bool{},
				failOnce: map[string]int{},
			}
			stdout, err := runCheckInMesh(context.Background(), mesh, "ws-hung-edge")
			if !errors.Is(err, errCheckFailed) {
				t.Fatalf("expected errCheckFailed, got %v, stdout=%q", err, stdout)
			}
			ok, tookMS, rep := parseCheckLine(t, stdout)
			if ok || rep == nil {
				t.Fatalf("expected ok=false, got %q", stdout)
			}
			if tookMS != int64(45_000) {
				t.Fatalf("took_ms = %d, want %d", tookMS, int64(45_000))
			}
			if !rep.Stream.OK || !rep.Refund.OK || rep.Edge.OK || rep.Edge.Outcome != "timeout" {
				t.Fatalf("unexpected report: %+v", rep)
			}
		})
	})

	t.Run("cancelled parent context stops immediately", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			srv := newFakeCellServer()
			mesh := &meshTransport{
				handlers: map[string]http.Handler{
					"node-front:8080": srv.frontHandler(),
					"node-edge:8081":  srv.edgeHandler(),
				},
				refuse:   map[string]bool{},
				failOnce: map[string]int{},
			}
			ctx, cancel := context.WithCancel(context.Background())
			cancel()
			stdout, err := runCheckInMesh(ctx, mesh, "ws-cancel")
			if !errors.Is(err, errCheckFailed) {
				t.Fatalf("expected errCheckFailed, got %v, stdout=%q", err, stdout)
			}
			ok, tookMS, rep := parseCheckLine(t, stdout)
			if ok || rep == nil || tookMS != 0 {
				t.Fatalf("expected ok=false took_ms=0, got %q", stdout)
			}
			if rep.Stream.Outcome != "cancelled" || rep.Refund.Outcome != "cancelled" || rep.Edge.Outcome != "cancelled" {
				t.Fatalf("unexpected report: %+v", rep)
			}
			if len(srv.authorizes) != 0 || srv.healthHits != 0 {
				t.Fatalf("calls made on cancelled context: authorizes=%d health=%d", len(srv.authorizes), srv.healthHits)
			}
		})
	})
}

// inMemory is a listener whose connections are pipes.
type inMemory struct {
	conns chan net.Conn
	dials int
}

func (l *inMemory) dial(context.Context, string, string) (net.Conn, error) {
	l.dials++
	near, far := net.Pipe()
	l.conns <- far
	return near, nil
}

func (l *inMemory) Accept() (net.Conn, error) {
	conn, ok := <-l.conns
	if !ok {
		return nil, net.ErrClosed
	}
	return conn, nil
}
func (l *inMemory) Close() error   { return nil }
func (l *inMemory) Addr() net.Addr { return &net.TCPAddr{} }

// A connection that is kept is read while it is idle, and the HTTP client writes
// what comes on it then into the log. So the check keeps none.
func TestCellCheckUsesEachConnectionOnce(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		srv := newFakeCellServer()
		listener := &inMemory{conns: make(chan net.Conn)}
		mux := http.NewServeMux()
		mux.Handle("/v1/", srv.frontHandler())
		mux.Handle("/", srv.edgeHandler())
		server := &http.Server{Handler: mux}
		served := make(chan error)
		go func() { served <- server.Serve(listener) }()

		opts := defaultCheckOptions()
		transport := opts.client.Transport.(*http.Transport)
		transport.DialContext = listener.dial
		var out bytes.Buffer
		err := runWith(context.Background(), []string{"-check", "-front", "http://node:8080", "-edge", "http://node:8081",
			"-workspace", "ws-pipes"}, &out, nil, opts)
		if ok, _, _ := parseCheckLine(t, out.String()); err != nil || !ok {
			t.Errorf("err=%v line=%q", err, out.String())
		}
		// Two authorizes, two heartbeats, a settle, a refund and /health.
		if listener.dials != 7 {
			t.Errorf("%d connections, want 7", listener.dials)
		}
		close(listener.conns)
		<-served
		transport.CloseIdleConnections()
		_ = server.Close()
	})
}

// TestCellCheckTakesTheNodesCommand runs what a node of the second region runs each
// minute, after the program's name. The unit that a node writes is held to the same
// file (tests/test_fastpath_cell_check.py), so a release that has the file takes the
// unit's command.
func TestCellCheckTakesTheNodesCommand(t *testing.T) {
	said, err := os.ReadFile("../../testdata/cell_check_command_v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var command []string
	if err := json.Unmarshal(said, &command); err != nil || len(command) == 0 {
		t.Fatalf("no command in the file: %v", err)
	}
	bubble.Test(t, func(t *testing.T) {
		srv := newFakeCellServer()
		mesh := &meshTransport{handlers: map[string]http.Handler{}}
		var edges []string
		for _, word := range command {
			switch _, host, _ := strings.Cut(word, "http://"); {
			case strings.HasSuffix(host, ":8080"):
				mesh.handlers[host] = srv.frontHandler()
			case strings.HasSuffix(host, ":8081"):
				mesh.handlers[host] = srv.edgeHandler()
				edges = append(edges, host)
			}
		}
		opts := defaultCheckOptions()
		opts.client = &http.Client{Transport: mesh}
		var out bytes.Buffer
		if err := runWith(context.Background(), command, &out, nil, opts); err != nil {
			t.Fatalf("err=%v line=%q", err, out.String())
		}
		if ok, _, _ := parseCheckLine(t, out.String()); !ok {
			t.Errorf("line=%q", out.String())
		}
		if len(edges) != 1 || mesh.calls[edges[0]+"/health"] != 1 {
			t.Errorf("the edges %v were asked for %v", edges, mesh.calls)
		}
	})
}

// TestCellCheckFlagsRefusesEveryOtherFlagAndMissingRequired verifies that with
// -check, -front, -edge and -workspace are required, every other declared flag
// is refused by name with no stdout line, and -edge without -check is refused.
func TestCellCheckFlagsRefusesEveryOtherFlagAndMissingRequired(t *testing.T) {
	otherFlags := []struct {
		name string
		arg  []string
	}{
		{"mix", []string{"-mix", "m.json"}},
		{"rate", []string{"-rate", "1"}},
		{"duration", []string{"-duration", "1s"}},
		{"in-flight", []string{"-in-flight", "1"}},
		{"workspaces", []string{"-workspaces", "1"}},
		{"database", []string{"-database", "projects/p/instances/i/databases/d"}},
		{"required-tier", []string{"-required-tier", "1"}},
		{"floor", []string{"-floor", "0"}},
		{"allowance-tier2", []string{"-allowance-tier2", "0"}},
		{"allowance-tier1", []string{"-allowance-tier1", "0"}},
		{"heartbeat", []string{"-heartbeat", "1s"}},
		{"open-heartbeat", []string{"-open-heartbeat"}},
		{"echo-granted", []string{"-echo-granted"}},
		{"ceiling-permill", []string{"-ceiling-permill", "1000"}},
		{"heartbeat-wait", []string{"-heartbeat-wait", "1s"}},
		{"boot", []string{"-boot", "b"}},
		{"enclaves", []string{"-enclaves", "1"}},
		{"retry-delays", []string{"-retry-delays", "0s"}},
		{"retry-queue", []string{"-retry-queue", "1"}},
		{"call-wait", []string{"-call-wait", "1s"}},
		{"key", []string{"-key", "k"}},
		{"seed", []string{"-seed", "1"}},
		{"log", []string{"-log", "l.jsonl"}},
	}
	base := []string{"-check", "-front", "http://127.0.0.1:8080", "-edge", "http://127.0.0.1:8081", "-workspace", "ws-1"}
	for _, other := range otherFlags {
		var out bytes.Buffer
		err := runWith(context.Background(), append(slices.Clone(base), other.arg...), &out, nil, defaultCheckOptions())
		if err == nil || errors.Is(err, errCheckFailed) || !strings.Contains(err.Error(), "-"+other.name) {
			t.Fatalf("flag -%s: got err=%v, want flag error naming -%s", other.name, err, other.name)
		}
		if out.Len() != 0 {
			t.Fatalf("flag -%s wrote to stdout: %q", other.name, out.String())
		}
	}

	// Not only those: what a check takes is a list, and any other name is refused.
	if err := checkFlags([]string{"check", "front", "edge", "workspace", "made-later"}, 0,
		"http://127.0.0.1:8080", "http://127.0.0.1:8081", "ws-1"); err == nil || !strings.Contains(err.Error(), "-made-later") {
		t.Fatalf("a flag made later: got err=%v", err)
	}

	badInvocations := []struct {
		name string
		args []string
		want string
	}{
		{"missing front", []string{"-check", "-edge", "http://127.0.0.1:8081", "-workspace", "ws-1"}, "-front"},
		{"missing edge", []string{"-check", "-front", "http://127.0.0.1:8080", "-workspace", "ws-1"}, "-edge"},
		{"missing workspace", []string{"-check", "-front", "http://127.0.0.1:8080", "-edge", "http://127.0.0.1:8081"}, "-workspace"},
		{"empty front", []string{"-check", "-front", " ", "-edge", "http://127.0.0.1:8081", "-workspace", "ws-1"}, "-front"},
		{"two fronts", []string{"-check", "-front", "http://a:8080,http://b:8080", "-edge", "http://a:8081", "-workspace", "ws-1"}, "-front"},
		{"bad front scheme", []string{"-check", "-front", "ftp://a:8080", "-edge", "http://a:8081", "-workspace", "ws-1"}, "-front"},
		{"front with a path", []string{"-check", "-front", "http://a:8080/x", "-edge", "http://a:8081", "-workspace", "ws-1"}, "-front"},
		{"edge with a query", []string{"-check", "-front", "http://a:8080", "-edge", "http://a:8081?x=1", "-workspace", "ws-1"}, "-edge"},
		{"bad edge url", []string{"-check", "-front", "http://a:8080", "-edge", "not-a-url", "-workspace", "ws-1"}, "-edge"},
		{"two workspaces", []string{"-check", "-front", "http://a:8080", "-edge", "http://a:8081", "-workspace", "ws-1,ws-2"}, "-workspace"},
		{"positional arg", []string{"-check", "-front", "http://a:8080", "-edge", "http://a:8081", "-workspace", "ws-1", "extra"}, "flags alone"},
		{"edge without check", []string{"-edge", "http://a:8081"}, "-edge"},
	}
	for _, tc := range badInvocations {
		var out bytes.Buffer
		err := runWith(context.Background(), tc.args, &out, nil, defaultCheckOptions())
		if err == nil || errors.Is(err, errCheckFailed) || !strings.Contains(err.Error(), tc.want) {
			t.Fatalf("%s: got err=%v, want flag error mentioning %q", tc.name, err, tc.want)
		}
		if out.Len() != 0 {
			t.Fatalf("%s wrote to stdout: %q", tc.name, out.String())
		}
	}
}
